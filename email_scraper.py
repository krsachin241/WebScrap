#!/usr/bin/env python3
"""Collect publicly published business email addresses from company websites in companies.csv.

Usage:
    pip install requests beautifulsoup4
    python3 email_scraper.py
    python3 email_scraper.py -i companies.csv -o company_emails.csv --max-pages 5 --delay 1.5

This script only visits public pages, respects robots.txt, and does not bypass access controls.
"""

import argparse
import csv
import logging
import os
import re
import time
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse, unquote
from urllib.robotparser import RobotFileParser



import requests
from bs4 import BeautifulSoup


USER_AGENT = "Mozilla/5.0 (compatible; PublicCompanyEmailCollector/1.0; +https://example.org/bot-info)"
TIMEOUT = 20
EMAIL_RE = re.compile(r"(?i)\b[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}\b")
CONTACT_KEYWORDS = ("contact", "about", "team", "support", "career", "company", "reach", "sales", "enquiry", "inquiry")
SKIP_HOST_PARTS = ("facebook.com", "instagram.com", "linkedin.com", "twitter.com", "x.com", "youtube.com", "tiktok.com", "pinterest.com")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("email_scraper")



def clean(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()



def normalize_url(value):
    value = clean(value)
    if not value:
        return ""
    if value.startswith("mailto:"):
        return ""
    if not re.match(r"^https?://", value, re.I):
        value = "https://" + value
    parsed = urlparse(value)
    if not parsed.netloc or "." not in parsed.netloc:
        return ""
    return value.rstrip("/")



def get_domain(url):
    host = urlparse(url).netloc.lower().split(":")[0]
    return host[4:] if host.startswith("www.") else host



def make_session():
    session = requests.Session()
    session.headers.update({
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.8",
    })
    return session



def robots_allows(url, user_agent=USER_AGENT):
    parsed = urlparse(url)
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    rp = RobotFileParser()
    rp.set_url(robots_url)
    try:
        rp.read()
        return rp.can_fetch(user_agent, url)
    except Exception as exc:
        log.debug("Could not read robots.txt for %s: %s; skipping robots check", parsed.netloc, exc)
        return True



def fetch(session, url):
    if not robots_allows(url):
        log.info("robots.txt disallows: %s", url)
        return None
    try:
        response = session.get(url, timeout=TIMEOUT, allow_redirects=True)
        if response.status_code in (401, 403, 429):
            log.warning("Access restricted (%s): %s", response.status_code, url)
            return None
        response.raise_for_status()
        content_type = response.headers.get("Content-Type", "")
        if "html" not in content_type.lower() and "text" not in content_type.lower():
            return None
        return response.text, response.url
    except requests.RequestException as exc:
        log.warning("Request failed for %s: %s", url, exc)
        return None



def discover_contact_pages(soup, base_url, max_pages):
    """Return same-site homepage plus likely contact/about pages, with no duplicates."""
    base_host = get_domain(base_url)
    found = [base_url]
    candidates = []
    for anchor in soup.find_all("a", href=True):
        label = clean(anchor.get_text(" ")).lower()
        href = anchor.get("href", "").strip()
        full_url = urljoin(base_url, href)
        parsed = urlparse(full_url)
        host = parsed.netloc.lower()
        if parsed.scheme not in ("http", "https") or not host:
            continue
        if get_domain(full_url) != base_host:
            continue
        if any(part in host for part in SKIP_HOST_PARTS):
            continue
        path = parsed.path.lower()
        if any(word in path or word in label for word in CONTACT_KEYWORDS):
            candidates.append(full_url.split("#")[0].rstrip("/"))
    # Keep first-seen ordering; homepage counts as a page.
    for url in candidates:
        if url not in found:
            found.append(url)
        if len(found) >= max_pages:
            break
    return found[:max_pages]


def extract_emails(html, soup, company_domain):
    """Extract unique emails from page content, retaining same-domain emails only."""
    text_parts = [html, soup.get_text(" ", strip=True)]
    for link in soup.select('a[href^="mailto:"]'):
        text_parts.append(unquote(link.get("href", "")).replace("mailto:", "", 1).split("?")[0])
    emails = set()
    for part in text_parts:
        for email in EMAIL_RE.findall(part):
            email = email.lower().strip(".,;:()[]{}<>\"'")
            domain = email.rsplit("@", 1)[-1]
            # Keep addresses on the company's own domain or its subdomains.
            if domain == company_domain or domain.endswith("." + company_domain):
                emails.add(email)
    return emails


def find_website(session, company_name):
    """Try a lightweight public search result page to find the official website.
    Returns a URL only when a plausible result URL can be parsed; it does not guess email addresses.
    """
    query = requests.utils.quote(company_name + " official website")
    search_url = "https://html.duckduckgo.com/html/?q=" + query
    try:
        response = session.get(search_url, timeout=TIMEOUT)
        response.raise_for_status()
        soup = BeautifulSoup(response.text, "html.parser")
        for anchor in soup.select("a.result__a[href], a[data-testid='result-title-a'][href]"):
            href = anchor.get("href", "")
            if href.startswith("http") and not any(part in href.lower() for part in SKIP_HOST_PARTS):
                parsed = urlparse(href)
                if parsed.netloc and "." in parsed.netloc:
                    return normalize_url(href)
    except requests.RequestException as exc:
        log.warning("Website lookup failed for %s: %s", company_name, exc)
    return ""


def load_companies(path):
    with open(path, newline="", encoding="utf-8-sig") as file:
        return list(csv.DictReader(file))


def scrape_company(session, company, max_pages=5, delay=1.5):
    name = clean(company.get("name") or company.get("company_name")) or "Unknown company"
    website = normalize_url(company.get("website") or company.get("domain"))
    if not website:
        log.info("No website/domain for %s; trying public website search", name)
        website = find_website(session, name)
    domain = get_domain(website) if website else ""
    emails = set()
    pages_checked = []
    status = "no_website"
    if not website:
        return {
            "company_name": name, "website": "", "domain": "", "emails": "", "email_count": 0,
            "contact_pages_checked": "", "scraping_status": status,
        }

    homepage_result = fetch(session, website)
    if not homepage_result:
        return {
            "company_name": name, "website": website, "domain": domain, "emails": "", "email_count": 0,
            "contact_pages_checked": "", "scraping_status": "website_unavailable_or_blocked",
        }
    homepage_html, final_home_url = homepage_result
    homepage_soup = BeautifulSoup(homepage_html, "html.parser")
    pages = discover_contact_pages(homepage_soup, final_home_url, max_pages)
    status = "completed"

    # Homepage was already fetched, so use its content without requesting it again.
    pages_checked.append(final_home_url)
    emails.update(extract_emails(homepage_html, homepage_soup, domain))
    for page_url in pages[1:]:
        time.sleep(delay)
        result = fetch(session, page_url)
        if not result:
            continue
        html, actual_url = result
        pages_checked.append(actual_url)
        page_soup = BeautifulSoup(html, "html.parser")
        emails.update(extract_emails(html, page_soup, domain))
    if emails:
        status = "emails_found"
    elif len(pages_checked) < len(pages):
        status = "partial_or_pages_blocked_no_email"
    else:
        status = "no_email_found"
    return {
        "company_name": name,
        "website": website,
        "domain": domain,
        "emails": ";".join(sorted(emails)),
        "email_count": len(emails),
        "contact_pages_checked": ";".join(pages_checked),
        "scraping_status": status,
    }


EMAIL_FIELDS = ["company_name", "website", "domain", "emails", "email_count", "consent"]
HISTORY_FIELDS = ["company_name", "website", "domain", "emails", "email_count",
                  "contact_pages_checked", "scraping_status", "processed_at"]


def read_rows(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8-sig") as file:
        return list(csv.DictReader(file))


def company_keys(row):
    """Identifiers used to recognise a company that was already processed."""
    keys = set()
    domain = clean(row.get("domain")) or (get_domain(normalize_url(row.get("website"))) if row.get("website") else "")
    if domain:
        keys.add("d:" + domain.lower())
    name = clean(row.get("name") or row.get("company_name"))
    if name and name.lower() != "name":
        keys.add("n:" + name.lower())
    return keys


def write_atomic(path, fields, rows):
    tmp = path + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    os.replace(tmp, path)


def append_results(results, output_path, history_path):
    """Keep existing rows (including consent edits) and add only the new results."""
    now = datetime.now(timezone.utc).isoformat()
    write_atomic(history_path, HISTORY_FIELDS,
                 read_rows(history_path) + [{**r, "processed_at": now} for r in results])
    existing = read_rows(output_path)
    seen = set().union(*(company_keys(r) for r in existing)) if existing else set()
    # Consent is left blank on purpose; mark "yes" manually for recipients you choose.
    new_rows = [{**r, "consent": ""} for r in results if r["emails"] and not company_keys(r) & seen]
    write_atomic(output_path, EMAIL_FIELDS, existing + new_rows)
    return new_rows


def main():
    parser = argparse.ArgumentParser(description="Collect public company emails from official websites listed in a CSV.")
    parser.add_argument("-i", "--input", default="companies.csv", help="Input companies CSV")
    parser.add_argument("-o", "--output", default="company_emails.csv", help="Output email CSV")
    parser.add_argument("--max-pages", type=int, default=5, help="Maximum same-site pages to check per company")
    parser.add_argument("--delay", type=float, default=1.5, help="Delay between page requests in seconds")
    parser.add_argument("--history", default="email_scrape_history.csv",
                        help="Record of companies already processed (with or without emails)")
    args = parser.parse_args()

    done = set()
    for row in read_rows(args.history) + read_rows(args.output):
        done |= company_keys(row)
    all_companies = [c for c in load_companies(args.input) if company_keys(c)]
    companies = [c for c in all_companies if not company_keys(c) & done]
    log.info("%d companies in %s, %d already processed, %d new to process",
             len(all_companies), args.input, len(all_companies) - len(companies), len(companies))
    session = make_session()
    results = []
    for index, company in enumerate(companies, 1):
        name = clean(company.get("name") or company.get("company_name")) or "Unknown company"
        log.info("[%d/%d] Processing %s", index, len(companies), name)
        try:
            result = scrape_company(session, company, args.max_pages, args.delay)
        except Exception:
            log.exception("Unexpected error while processing %s", name)
            result = {
                "company_name": name, "website": clean(company.get("website")), "domain": clean(company.get("domain")),
                "emails": "", "email_count": 0, "contact_pages_checked": "", "scraping_status": "error",
            }
        results.append(result)
        log.info("%s: %s", name, result["scraping_status"])
        time.sleep(args.delay)

    new_rows = append_results(results, args.output, args.history)
    found_companies = sum(bool(row["emails"]) for row in results)
    total_emails = len({email for row in results for email in row["emails"].split(";") if email})
    failed = sum(row["scraping_status"] in ("error", "website_unavailable_or_blocked") for row in results)
    print("\n--- Summary ---")
    print(f"Skipped (already processed): {len(all_companies) - len(companies)}")
    print(f"New companies processed : {len(results)}")
    print(f"Companies with emails: {found_companies}")
    print(f"Unique emails collected: {total_emails}")
    print(f"Companies with no email: {len(results) - found_companies}")
    print(f"Failed websites: {failed}")
    print(f"Rows added to {args.output}: {len(new_rows)}")
    print(f"Output CSV: {args.output}")


if __name__ == "__main__":
    main()
