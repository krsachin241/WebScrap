#!/usr/bin/env python3
"""One command: scrape companies from a directory URL, find their emails, and add them to companies_with_email.json.

Usage:
    python3 scrape_pipeline.py "https://example.com/members/"
    python3 scrape_pipeline.py "https://example.com/members/" --max-pages 20 --email-pages 5 --delay 2

Existing entries (and any consent values you edited) are kept; only new companies are processed.
Progress is saved after every company, so an interrupted run can simply be restarted.
"""

import argparse
import json
import logging
import os
import re
import time
from urllib.parse import urlparse

import company_scraper as cs
import email_scraper as es

log = logging.getLogger("scrape_pipeline")
# Inboxes that won't read a job application.
SKIP_PREFIXES = ("privacy", "dpo", "legal", "abuse", "billing", "datadelete", "dataprivacy",
                 "infosec", "noreply", "no-reply", "unsubscribe")


def load_json(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def entry_keys(name, website):
    keys = set()
    domain = es.get_domain(es.normalize_url(website)) if website else ""
    if domain:
        keys.add("d:" + domain)
    if name:
        keys.add("n:" + es.clean(name).lower())
    return keys


def same_listing(page_url, start_url):
    a, b = urlparse(page_url), urlparse(start_url)
    return a.netloc.lower() == b.netloc.lower() and a.path.rstrip("/") == b.path.rstrip("/")


def saved_companies(csv_path, start_url):
    """Companies already scraped from this listing in a previous run (pagination may add query params)."""
    return [r for r in cs.load_existing(csv_path) if same_listing(r.get("source_page", ""), start_url)]


def split_emails(raw_emails):
    """Fix scraped artefacts and separate usable addresses from ones to skip."""
    keep, excluded = [], []
    for e in raw_emails:
        e = re.sub(r"^(u003e|u00a0)+", "", e.strip().lower())
        if not e or "@" not in e:
            continue
        (excluded if e.split("@")[0].startswith(SKIP_PREFIXES) else keep).append(e)
    return sorted(set(keep)), sorted(set(excluded) - set(keep))


def build_entry(company, result, source_url):
    emails, excluded = split_emails(result["emails"].split(";") if result["emails"] else [])
    entry = {
        "company_name": result["company_name"],
        "city": company.get("location", ""),
        "website": result["website"],
        "source_url": source_url,
        "emails": emails,
        "phones": [company["phone"]] if company.get("phone") else [],
        "scraping_status": result["scraping_status"],
        "consent": "yes" if emails else "no",
    }
    if excluded:
        entry["excluded_emails"] = excluded
    return entry


def main():
    ap = argparse.ArgumentParser(description="Scrape companies from a URL and collect their emails into JSON.")
    ap.add_argument("url", help="Directory/listing page with companies")
    ap.add_argument("-o", "--output", default="companies_with_email.json")
    ap.add_argument("--companies-csv", default="companies.csv", help="Also keep the raw company list here")
    ap.add_argument("--max-pages", type=int, default=100, help="Max listing pages to follow")
    ap.add_argument("--email-pages", type=int, default=5, help="Max pages to check per company website")
    ap.add_argument("--delay", type=float, default=2.0, help="Seconds between requests")
    ap.add_argument("--refresh", action="store_true",
                    help="Re-scrape the listing pages even if this URL was scraped before")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", force=True)

    # Step 1: company list (reused from companies.csv when this URL was scraped before)
    start_url = args.url
    companies = [] if args.refresh else saved_companies(args.companies_csv, start_url)
    if companies:
        log.info("Step 1 skipped: reusing %d companies saved from %s (use --refresh to re-scrape)",
                 len(companies), start_url)
    else:
        _, companies = cs.scrape_all_companies(start_url, args.max_pages, args.delay)
        cs.save_to_csv(companies, args.companies_csv)
        log.info("Step 1 done: %d companies found on %s", len(companies), start_url)

    # Step 2: emails for companies not already in the JSON
    data = load_json(args.output)
    done = set()
    for item in data:
        done |= entry_keys(item.get("company_name"), item.get("website"))
    todo = [c for c in companies if not entry_keys(c.get("name"), c.get("website")) & done]
    log.info("Step 2: %d already in %s, %d new to process", len(companies) - len(todo), args.output, len(todo))

    session = es.make_session()
    added = with_email = 0
    for i, company in enumerate(todo, 1):
        name = company.get("name") or "Unknown company"
        log.info("[%d/%d] %s", i, len(todo), name)
        try:
            result = es.scrape_company(session, company, args.email_pages, args.delay)
        except Exception:
            log.exception("Failed on %s", name)
            continue
        entry = build_entry(company, result, start_url)
        data.append(entry)
        done |= entry_keys(entry["company_name"], entry["website"])
        save_json(args.output, data)
        added += 1
        with_email += bool(entry["emails"])
        log.info("%s: %d email(s), %s", name, len(entry["emails"]), result["scraping_status"])
        time.sleep(args.delay)

    print("\n--- Summary ---")
    print(f"Companies found on page(s): {len(companies)}")
    print(f"Already in {args.output}: {len(companies) - len(todo)}")
    print(f"New companies added: {added}  (with emails: {with_email}, consent=yes)")
    print(f"Total companies in {args.output}: {len(data)}")
    print(f"Next: python3 email_automation.py --input {args.output}   (preview), then add --send")


if __name__ == "__main__":
    main()
