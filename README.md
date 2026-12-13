# Company Scraper

## Install dependencies

```bash
python3 -m pip install requests beautifulsoup4 python-dotenv
```

## Run commands

Show the available options for any script:

```bash
python3 company_scraper.py --help
python3 email_scraper.py --help
python3 scrape_pipeline.py --help
python3 email_automation.py --help
```

Scrape company records from a directory page into `companies.csv`:

```bash
python3 company_scraper.py "https://example.com/company-directory"
```

Collect public email addresses from the company websites in `companies.csv`.
Results go to `company_emails.csv`; processing history is saved in
`email_scrape_history.csv`.

```bash
python3 email_scraper.py
```

Run the combined directory and email pipeline. It writes the raw list to
`companies.csv` and results to `companies_with_email.json`. Existing listings
and records are reused; add `--refresh` to scrape the directory again.

```bash
python3 scrape_pipeline.py "https://example.com/company-directory"
python3 scrape_pipeline.py "https://example.com/company-directory" --refresh
```

Preview emails from the JSON file using the default template. Without `--send`,
the sender runs in dry-run mode and does not send email.

```bash
python3 email_automation.py --input companies_with_email.json --template email_template.txt
```

Use the recruiter template for one run instead:

```bash
python3 email_automation.py --input companies_with_email.json --template email_template_recruiter.txt
```

To send for real, add `--send` to the chosen command. For example:

```bash
python3 email_automation.py --input companies_with_email.json --template email_template.txt --send
python3 email_automation.py --input companies_with_email.json --template email_template_recruiter.txt --send
```

Real sending requires `SMTP_EMAIL` and `SMTP_APP_PASSWORD` in `.env`. The
default resume path is `resume.pdf`; set `RESUME_PATH` in `.env` or pass
`--resume /path/to/resume.pdf`. Review recipient eligibility and consent before
sending. The sender records outcomes in `email_log.csv` and skips addresses
already logged as sent.

Common email-sender options:

```bash
python3 email_automation.py --input companies_with_email.json --limit 25
python3 email_automation.py --input companies_with_email.json --delay 2
python3 email_automation.py --input companies_with_email.json --subject "Backend Developer Application"
```

The scrapers check `robots.txt`, use request delays, and do not bypass access
controls. Follow each website's terms and only contact recipients when you have
an appropriate basis to do so.
