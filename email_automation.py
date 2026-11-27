#!/usr/bin/env python3
"""Consent-based email automation from a CSV.

Default mode is DRY RUN (no emails are sent). Sending requires --send and
consent=yes for each recipient. It sends one message per recipient, records
results in email_log.csv, and skips recipients previously marked sent.

Input CSV columns: company_name,email,consent (yes/no)
Optional columns: website,contact_name
"""
import argparse
import csv
import mimetypes
import os
import re
import smtplib
import ssl
import time

from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()



EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
INPUT_DEFAULT = "company_emails.csv"
LOG_DEFAULT = "email_log.csv"

LOG_FIELDS = ["timestamp_utc", "company_name", "email", "status", "detail"]


def load_csv(path):
    """Read company_emails.csv and expand its semicolon-separated emails column."""
    expanded = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        for source_row in csv.DictReader(f):
            raw_emails = source_row.get("email", "") or source_row.get("emails", "")
            for address in re.split(r"[;,\s]+", raw_emails):
                address = address.strip().lower()
                if address:
                    row = dict(source_row)
                    row["email"] = address
                    expanded.append(row)
    return expanded



def load_sent(log_path):
    sent = set()
    if not Path(log_path).exists():
        return sent
    with open(log_path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            if row.get("status") == "sent" and row.get("email"):
                sent.add(row["email"].strip().lower())
    return sent



def append_log(log_path, company, email, status, detail=""):
    exists = Path(log_path).exists()
    with open(log_path, "a", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=LOG_FIELDS)
        if not exists:
            writer.writeheader()
        writer.writerow({
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "company_name": company,
            "email": email,
            "status": status,
            "detail": detail,
        })


def build_message(row, sender_name, sender_email, subject, template, attachment=None):
    company = (row.get("company_name") or "there").strip()
    contact = (row.get("contact_name") or "Team").strip()
    website = (row.get("website") or "").strip()
    body = template.format(company_name=company, contact_name=contact, website=website,
                        sender_name=sender_name, sender_email=sender_email)
    msg = EmailMessage()
    msg["From"] = f"{sender_name} <{sender_email}>"
    msg["To"] = row["email"].strip()
    msg["Subject"] = subject
    msg.set_content(body)
    if attachment:
        ctype, _ = mimetypes.guess_type(attachment.name)
        maintype, subtype = (ctype or "application/octet-stream").split("/", 1)
        msg.add_attachment(attachment.read_bytes(), maintype=maintype, subtype=subtype,
                           filename=attachment.name)
    return msg



def main():
    ap = argparse.ArgumentParser(description="Consent-based CSV email sender (dry-run by default).")
    ap.add_argument("--input", default=INPUT_DEFAULT, help="Input CSV path")
    ap.add_argument("--log", default=LOG_DEFAULT, help="Email history CSV")
    ap.add_argument("--send", action="store_true", help="Actually send (otherwise dry-run)")
    ap.add_argument("--limit", type=int, default=5, help="Maximum emails to send in this run")
    ap.add_argument("--delay", type=float, default=10, help="Seconds between emails")
    ap.add_argument("--subject", default=os.getenv("EMAIL_SUBJECT", "Introduction"))
    ap.add_argument("--template", default="email_template.txt")
    ap.add_argument("--resume", default=os.getenv("RESUME_PATH", "resume.pdf"),
                    help="File to attach; pass --resume '' to send without an attachment")
    args = ap.parse_args()

    resume = Path(args.resume) if args.resume else None
    if resume and not resume.is_file():
        raise SystemExit(f"Resume not found: {resume.resolve()} (use --resume PATH or --resume '')")

    sender_email = os.getenv("SMTP_EMAIL", "").strip()
    sender_name = os.getenv("SENDER_NAME", "").strip() or "Your Name"
    smtp_password = os.getenv("SMTP_APP_PASSWORD", "").strip()
    smtp_host = os.getenv("SMTP_HOST", "smtp.gmail.com")
    smtp_port = int(os.getenv("SMTP_PORT", "465"))

    rows = load_csv(args.input)
    sent_before = load_sent(args.log)
    template = Path(args.template).read_text(encoding="utf-8") if Path(args.template).exists() else (
        "Hello {contact_name},\n\nI am reaching out to {company_name} with a brief introduction. "
        "If this is relevant, please let me know; if not, I will not follow up.\n\n"
        "Regards,\n{sender_name}\n{sender_email}\n\n"
        "If you do not wish to receive further messages, reply 'unsubscribe'."
    )

    eligible = []
    for row in rows:
        email = (row.get("email") or "").strip().lower()
        consent = (row.get("consent") or "").strip().lower()
        company = (row.get("company_name") or "").strip()
        if not email or not EMAIL_RE.match(email):
            append_log(args.log, company, email, "skipped", "invalid or missing email")
            continue
        if consent not in ("yes", "true", "1", "approved"):
            append_log(args.log, company, email, "skipped", "recipient consent not marked yes")
            continue
        if email in sent_before:
            append_log(args.log, company, email, "skipped", "already sent previously")
            continue
        eligible.append(row)

    eligible = eligible[:max(0, args.limit)]
    print(f"Eligible recipients: {len(eligible)} | mode={'SEND' if args.send else 'DRY RUN'}")

    if args.send and (not sender_email or not smtp_password):
        raise SystemExit("Set SMTP_EMAIL and SMTP_APP_PASSWORD environment variables before sending.")

    server = None
    if args.send:
        context = ssl.create_default_context()
        server = smtplib.SMTP_SSL(smtp_host, smtp_port, context=context, timeout=30)
        server.login(sender_email, smtp_password)

    try:
        for i, row in enumerate(eligible, 1):
            email = row["email"].strip().lower()
            company = (row.get("company_name") or "").strip()
            msg = build_message(row, sender_name, sender_email, args.subject, template, resume)
            if not args.send:
                print(f"[DRY RUN {i}] To: {email} | Company: {company} | Subject: {args.subject}")
                print(msg.get_body(preferencelist=("plain",)).get_content().strip())
                print(f"Attachment: {resume.name if resume else 'none'}\n---")
                append_log(args.log, company, email, "dry_run", "preview only; not sent")
                continue
            try:
                server.send_message(msg)
                print(f"[{i}/{len(eligible)}] Sent: {email}")
                append_log(args.log, company, email, "sent", "SMTP accepted message")
                sent_before.add(email)
            except Exception as e:
                print(f"[{i}/{len(eligible)}] Failed: {email}: {e}")
                append_log(args.log, company, email, "failed", str(e))
            if i < len(eligible):
                time.sleep(max(0, args.delay))
    finally:
        if server:
            server.quit()

    print(f"Log: {Path(args.log).resolve()}")


if __name__ == "__main__":
    main()
