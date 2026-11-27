#!/usr/bin/env python3
"""Generic company-list scraper: give it a URL, get a CSV of companies.

Usage:
    python3 company_scraper.py "https://example.com/companies" [-o out.csv] [--max-pages 50] [--delay 2]
"""

import argparse
import csv
import hashlib
import json
import logging
import os
import re
import sys
import time
from collections import defaultdict
from urllib import robotparser
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

USER_AGENT = "Mozilla/5.0 (compatible; CompanyListScraper/1.0)"
TIMEOUT = 30
FIELDS = ["name", "website", "domain", "profile_url", "email", "phone",
          "category", "location", "description", "details", "source_page"]
SOCIAL_HOSTS = ("facebook.", "twitter.", "x.com", "linkedin.", "instagram.",
                "youtube.", "wa.me", "whatsapp.", "t.me", "pinterest.", "google.")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
PHONE_RE = re.compile(r"\+?\d[\d\s().-]{7,}\d")

log = logging.getLogger("company_scraper")
stats = {"pages": 0, "failed": 0}


def make_session():
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "en"})
    return s


def robots_allows(url):
    parsed = urlparse(url)
    rp = robotparser.RobotFileParser()
    rp.set_url(f"{parsed.scheme}://{parsed.netloc}/robots.txt")
    try:
        rp.read()
    except Exception as e:
        log.warning("Could not read robots.txt (%s); proceeding carefully", e)
        return True
    return rp.can_fetch(USER_AGENT, url)


def fetch_page(session, url, retries=3):
    if not robots_allows(url):
        log.error("robots.txt disallows %s; skipping", url)
        stats["failed"] += 1
        return None
    for attempt in range(1, retries + 1):
        try:
            r = session.get(url, timeout=TIMEOUT)
            if r.status_code == 429:
                wait = int(r.headers.get("Retry-After", 10 * attempt))
                log.warning("Rate limited; waiting %ss", wait)
                time.sleep(wait)
                continue
            r.raise_for_status()
            stats["pages"] += 1
            return r.text
        except requests.RequestException as e:
            log.warning("Attempt %d/%d failed for %s: %s", attempt, retries, url, e)
            time.sleep(2 * attempt)
    stats["failed"] += 1
    return None


def clean(text):
    return re.sub(r"\s+", " ", text or "").strip()


def domain_of(url):
    host = urlparse(url).netloc.lower()
    return host[4:] if host.startswith("www.") else host


def empty_record(page_url):
    rec = dict.fromkeys(FIELDS, "")
    rec["source_page"] = page_url
    return rec


def from_jsonld(soup, page_url):
    """Companies described in schema.org JSON-LD (Organization / ItemList)."""
    records = []

    def visit(node):
        if isinstance(node, list):
            for n in node:
                visit(n)
            return
        if not isinstance(node, dict):
            return
        types = node.get("@type", "")
        types = types if isinstance(types, list) else [types]
        if any(t in ("Organization", "Corporation", "LocalBusiness", "ProfessionalService")
               for t in types) and node.get("name"):
            rec = empty_record(page_url)
            rec["name"] = clean(node.get("name"))
            rec["website"] = node.get("url", "") if isinstance(node.get("url"), str) else ""
            rec["email"] = node.get("email", "") or ""
            rec["phone"] = node.get("telephone", "") or ""
            rec["description"] = clean(node.get("description", ""))
            addr = node.get("address")
            if isinstance(addr, dict):
                rec["location"] = clean(", ".join(str(addr.get(k, "")) for k in
                                        ("addressLocality", "addressRegion", "postalCode") if addr.get(k)))
            records.append(rec)
            return
        if "ItemList" in types:
            for item in node.get("itemListElement", []):
                inner = item.get("item", item) if isinstance(item, dict) else item
                if isinstance(inner, dict) and inner.get("@type") in (None, "ListItem") and inner.get("name"):
                    rec = empty_record(page_url)
                    rec["name"] = clean(inner["name"])
                    if isinstance(inner.get("url"), str):
                        rec["profile_url"] = urljoin(page_url, inner["url"])
                    records.append(rec)
                else:
                    visit(inner)
            return
        for key in ("@graph", "mainEntity", "itemListElement"):
            if key in node:
                visit(node[key])

    for script in soup.find_all("script", type="application/ld+json"):
        try:
            visit(json.loads(script.string or ""))
        except (json.JSONDecodeError, TypeError):
            continue
    return records


def extract_company_details(el, page_url):
    """Pull whatever company fields exist inside one listing element (card or table row)."""
    rec = empty_record(page_url)
    page_host = domain_of(page_url)

    heading = el.find(["h1", "h2", "h3", "h4", "h5", "h6"]) or el.find(["strong", "b"])
    first_link = el.find("a", href=True)
    if heading:
        rec["name"] = clean(heading.get_text(" "))
    elif first_link and clean(first_link.get_text()):
        rec["name"] = clean(first_link.get_text(" "))
    else:
        lines = [l for l in el.get_text("\n").split("\n") if clean(l)]
        rec["name"] = clean(lines[0]) if lines else ""

    for a in el.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith("mailto:"):
            rec["email"] = rec["email"] or href[7:].split("?")[0]
        elif href.startswith("tel:"):
            rec["phone"] = rec["phone"] or href[4:]
        elif href.startswith(("http", "/")):
            full = urljoin(page_url, href)
            host = domain_of(full)
            if host == page_host:
                rec["profile_url"] = rec["profile_url"] or full
            elif not any(s in host for s in SOCIAL_HOSTS):
                rec["website"] = rec["website"] or full

    text = clean(el.get_text(" | "))
    if not rec["email"]:
        m = EMAIL_RE.search(text)
        rec["email"] = m.group(0) if m else ""
    if not rec["phone"]:
        m = PHONE_RE.search(text)
        rec["phone"] = clean(m.group(0)) if m else ""

    paras = [clean(p.get_text(" ")) for p in el.find_all("p")]
    rec["description"] = max(paras, key=len) if paras else ""
    rec["details"] = text
    return rec


def from_tables(soup, page_url):
    """Each data row in a table is treated as one company; columns kept via headers."""
    best = []
    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        if len(rows) < 3:
            continue
        headers = [clean(c.get_text(" ")) for c in rows[0].find_all(["th", "td"])]
        records = []
        for row in rows[1:]:
            cells = row.find_all(["td", "th"])
            if not cells:
                continue
            rec = extract_company_details(row, page_url)
            if not row.find(["h1", "h2", "h3", "h4", "h5", "h6", "strong", "b"]):
                rec["name"] = clean(cells[0].get_text(" "))
            rec["details"] = " | ".join(
                f"{headers[i]}: {clean(c.get_text(' '))}" if i < len(headers) and headers[i]
                else clean(c.get_text(" ")) for i, c in enumerate(cells))
            records.append(rec)
        if len(records) > len(best):
            best = records
    return best


def from_repeated_cards(soup, page_url, min_items=3):
    """Find the largest group of same-structure siblings (cards / list items) that look like listings."""
    for tag in soup(["script", "style", "noscript", "nav", "footer", "header"]):
        tag.decompose()
    best, best_score = [], 0
    for parent in soup.find_all(True):
        groups = defaultdict(list)
        for child in parent.find_all(True, recursive=False):
            groups[(child.name, tuple(sorted(child.get("class", []))))].append(child)
        for (tag, _), items in groups.items():
            if len(items) < min_items or tag in ("option", "br", "span", "a", "td", "th", "tr"):
                continue
            # Real listings carry several pieces of text each, not a single nav label.
            rich = [i for i in items if len(list(i.stripped_strings)) >= 2]
            if len(rich) < min_items:
                continue
            score = len(rich) * min(10, sum(len(list(i.stripped_strings)) for i in rich) / len(rich))
            if score > best_score:
                best, best_score = rich, score
    return [extract_company_details(el, page_url) for el in best]


def parse_companies(html, page_url):
    """Try every strategy and keep whichever yields the most named companies."""
    candidates = [
        ("json-ld", from_jsonld(BeautifulSoup(html, "html.parser"), page_url)),
        ("table", from_tables(BeautifulSoup(html, "html.parser"), page_url)),
        ("cards", from_repeated_cards(BeautifulSoup(html, "html.parser"), page_url)),
    ]
    strategy, records = max(candidates, key=lambda c: len([r for r in c[1] if r["name"]]))
    records = [r for r in records if r["name"]]
    log.info("Parsed %d companies from %s using %s strategy", len(records), page_url, strategy)
    return records


def get_next_page(html, current_url):
    soup = BeautifulSoup(html, "html.parser")
    link = soup.find(["a", "link"], rel=lambda v: v and "next" in v, href=True)
    if not link:
        for a in soup.find_all("a", href=True):
            label = clean(a.get_text(" ")).lower()
            aria = (a.get("aria-label") or "").lower()
            if label in ("next", "next »", "next ›", "»", "›", ">", "next page") or "next" in aria:
                link = a
                break
    if not link:
        link = numbered_page_link(soup, current_url)
    if not link or link["href"].startswith(("#", "javascript:")):
        return None
    nxt = urljoin(current_url, link["href"])
    return nxt if nxt != current_url else None


def numbered_page_link(soup, current_url):
    """For pagers with only page numbers (1 2 3 … 16), find the link to the next number."""
    m = re.search(r"(?:/page/|[?&](?:page|paged|p|pg)=)(\d+)", current_url, re.I)
    want = str(int(m.group(1)) + 1 if m else 2)
    for a in soup.find_all("a", href=True):
        if clean(a.get_text(" ")) == want and want in a["href"]:
            return a
    return None


def dedupe_key(rec):
    if rec["website"]:
        return "d:" + domain_of(rec["website"])
    if rec["profile_url"]:
        return "p:" + rec["profile_url"].rstrip("/").lower()
    return "n:" + rec["name"].lower()


def scrape_all_companies(start_url, max_pages=100, delay=2.0):
    session = make_session()
    url, seen_urls, seen_hashes = start_url, set(), set()
    all_records, unique = [], {}
    while url and len(seen_urls) < max_pages:
        if url in seen_urls:
            break
        seen_urls.add(url)
        log.info("Fetching page %d: %s", len(seen_urls), url)
        html = fetch_page(session, url)
        if html is None:
            break
        digest = hashlib.md5(html.encode()).hexdigest()
        if digest in seen_hashes:
            log.info("Page content repeated; pagination ended")
            break
        seen_hashes.add(digest)

        records = parse_companies(html, url)
        all_records.extend(records)
        for rec in records:
            rec["domain"] = domain_of(rec["website"]) if rec["website"] else ""
            unique.setdefault(dedupe_key(rec), rec)

        url = get_next_page(html, url)
        if url:
            time.sleep(delay)
    return all_records, list(unique.values())


def load_existing(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8-sig") as f:
        # Skip blank rows and header lines repeated by older append-mode runs.
        return [{k: (r.get(k) or "") for k in FIELDS} for r in csv.DictReader(f)
                if r.get("name") and r.get("name") != "name"]


def save_to_csv(records, path):
    """Keep existing rows and add only companies not already in the file. Returns the new ones."""
    existing = load_existing(path)
    seen = {dedupe_key(r) for r in existing}
    new = []
    for rec in records:
        key = dedupe_key(rec)
        if key not in seen:
            seen.add(key)
            new.append(rec)
    tmp = path + ".tmp"
    # utf-8-sig adds a BOM so Excel detects UTF-8 correctly.
    with open(tmp, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(existing)
        writer.writerows(new)
    os.replace(tmp, path)
    return new


def main():
    ap = argparse.ArgumentParser(description="Scrape a list of companies from a URL into CSV.")
    ap.add_argument("url", help="Page that lists companies")
    ap.add_argument("-o", "--output", default="companies.csv", help="CSV file path")
    ap.add_argument("--max-pages", type=int, default=100)
    ap.add_argument("--delay", type=float, default=2.0, help="Seconds between page requests")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    all_records, unique = scrape_all_companies(args.url, args.max_pages, args.delay)
    if not unique:
        log.error("No companies found. The list may be loaded by JavaScript or require login.")
    new = save_to_csv(unique, args.output)

    print("\n--- Summary ---")
    print(f"Total companies scraped : {len(all_records)}")
    print(f"Total unique companies  : {len(unique)}")
    print(f"New companies added     : {len(new)}")
    print(f"Already in CSV (kept)   : {len(unique) - len(new)}")
    print(f"Pages processed         : {stats['pages']}")
    print(f"Failed requests         : {stats['failed']}")
    print(f"CSV file                : {os.path.abspath(args.output)}")
    return 0 if unique else 1


if __name__ == "__main__":
    sys.exit(main())
