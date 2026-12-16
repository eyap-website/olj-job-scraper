"""
OnlineJobs.ph new-job scraper.

Scrapes the public job board (https://www.onlinejobs.ph/jobseekers/jobsearch),
which lists jobs newest-first, 30 per page, paginated by offset (/jobsearch/30, /60 ...).
It remembers which job IDs it has already seen (seen_jobs.json), so every run
only reports jobs posted since the last run.

Usage:
    python scraper.py                         # new jobs since last run (first run: 3 pages)
    python scraper.py --keyword "virtual assistant"
    python scraper.py --details               # also fetch each job page (hours/week, full description)
    python scraper.py --watch 15              # keep running, check every 15 minutes
    python scraper.py --match "wordpress,seo" --watch 15
                                              # email you new jobs that mention WordPress or SEO
                                              # in the title, tags or summary (see email_config.json)
    python scraper.py --test-email            # check your email settings
"""

import argparse
import csv
import json
import os
import re
import smtplib
import sys
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from html import escape
from pathlib import Path

import requests
from bs4 import BeautifulSoup

BASE = "https://www.onlinejobs.ph"
SEARCH = BASE + "/jobseekers/jobsearch"
PAGE_SIZE = 30
CRAWL_DELAY = 5  # seconds, from the site's robots.txt (Crawl-delay: 5)

HERE = Path(__file__).parent
SEEN_FILE = HERE / "seen_jobs.json"
RECENT_FILE = HERE / "recent_jobs.json"  # rolling list of matched jobs for esy-hub (GitHub Actions only)
RECENT_DAYS = 7
MAX_DETAILS = 40  # most job pages opened per check (5 s apart); a rare burst beyond that is matched on its card only
DESC_MAX = 12000  # characters of each post kept in esy-hub's 7-day list
CSV_FILE = HERE / "jobs.csv"
EMAIL_CONFIG = HERE / "email_config.json"
FIELDS = ["job_id", "title", "type", "posted", "wage", "hours_per_week",
          "tags", "url", "summary", "description", "scraped_at"]

session = requests.Session()
session.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/130.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
})
_last_request = 0.0


def fetch(url, params=None):
    """GET a page, honouring the crawl delay between requests."""
    global _last_request
    wait = CRAWL_DELAY - (time.time() - _last_request)
    if wait > 0:
        time.sleep(wait)
    resp = session.get(url, params=params, timeout=30)
    _last_request = time.time()
    resp.raise_for_status()
    return BeautifulSoup(resp.content, "html.parser")


def clean(text):
    return re.sub(r"\s+", " ", text or "").strip()


BLOCKS = {"p", "div", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "table", "blockquote", "pre", "section"}


def post_text(el):
    """A job post as readable plain text: line breaks only at paragraphs, list items and <br>
    (links and bold words stay inside their sentence), list items as "- ", at most one blank line."""
    out = []

    def walk(node):
        for c in node.children:
            name = getattr(c, "name", None)
            if name is None:
                out.append(re.sub(r"\s+", " ", str(c)))
            elif name == "br":
                out.append("\n")
            elif name in ("script", "style"):
                continue
            elif name in BLOCKS:
                out.append("\n" + ("- " if name == "li" else ""))
                walk(c)
                out.append("\n")
            else:
                walk(c)

    walk(el)
    lines = [l.strip() for l in "".join(out).replace("\xa0", " ").split("\n")]
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return re.sub(r"^- (- |• |\* )", r"- ", text, flags=re.M)  # lists that already had their own bullet


def parse_listing(soup):
    """Extract job cards from a search-results page."""
    jobs = []
    for card in soup.select("div.jobpost-cat-box"):
        link = card.find_parent("a", href=True)
        if not link or "/jobseekers/job/" not in link["href"]:
            continue
        url = BASE + link["href"] if link["href"].startswith("/") else link["href"]
        m = re.search(r"-(\d+)$", url)
        h4 = card.find("h4")
        badge = h4.find("span", class_="badge") if h4 else None
        job_type = clean(badge.get_text()) if badge else ""
        if badge:
            badge.extract()
        posted = card.find("p", attrs={"data-temp": True})
        wage = card.select_one("dl dd.col")
        desc = card.select_one("div.desc")
        if desc:
            for a in desc.find_all("a"):  # drop the "See More" link
                a.extract()
        jobs.append({
            "job_id": m.group(1) if m else url,
            "title": clean(h4.get_text()) if h4 else "",
            "type": job_type,
            "posted": posted["data-temp"] if posted else "",
            "wage": clean(wage.get_text()) if wage else "",
            "tags": ", ".join(clean(a.get_text()) for a in card.select("div.job-tag a")),
            "url": url,
            "summary": clean(desc.get_text(" ")).rstrip("…") if desc else "",
        })
    return jobs


def fetch_details(job):
    """Fill in fields only shown on the job's own page."""
    soup = fetch(job["url"])
    for h3 in soup.find_all("h3"):
        label = clean(h3.get_text()).upper()
        value = h3.find_next_sibling("p")
        if value and label == "HOURS PER WEEK":
            job["hours_per_week"] = clean(value.get_text())
    desc = soup.find(id="job-description")
    if desc:
        job["description"] = post_text(desc)
        # links in the post (an outside application form, a Loom request page, a test task): esy-hub's quick reply lists them
        links = []
        for a in desc.find_all("a", href=True):
            href = a["href"].strip()
            if href.startswith("http") and href not in links:
                links.append(href)
        for href in re.findall(r"https?://[^\s<>()\[\]\"']+", job["description"]):
            href = href.rstrip(".,;:!?")
            if href not in links:
                links.append(href)
        job["links"] = links[:12]
    return job


def load_seen():
    if SEEN_FILE.exists():
        return set(json.loads(SEEN_FILE.read_text()))
    return set()


def save_seen(seen):
    SEEN_FILE.write_text(json.dumps(sorted(seen)))


def append_csv(jobs):
    new_file = not CSV_FILE.exists()
    with CSV_FILE.open("a", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        if new_file:
            w.writeheader()
        w.writerows(jobs)


def scrape_new(keyword=None, max_pages=10, first_run_pages=3, details=False):
    seen = load_seen()
    first_run = not seen
    limit = first_run_pages if first_run else max_pages
    params = {"jobkeyword": keyword} if keyword else None

    new_jobs = []
    for page in range(limit):
        url = SEARCH if page == 0 else f"{SEARCH}/{page * PAGE_SIZE}"
        cards = parse_listing(fetch(url, params))
        if not cards:
            break
        fresh = [j for j in cards if j["job_id"] not in seen]
        new_jobs.extend(fresh)
        print(f"page {page + 1}: {len(cards)} jobs, {len(fresh)} new", file=sys.stderr)
        if not first_run and len(fresh) < len(cards):
            break  # reached jobs we already have; everything older is known

    now = datetime.now().isoformat(timespec="seconds")
    for i, job in enumerate(new_jobs):
        job["scraped_at"] = now
        if details and i < MAX_DETAILS:  # the full post, so matching and esy-hub's quick reply see all of it
            try:
                fetch_details(job)
            except requests.RequestException as e:  # e.g. 410 Gone: the employer already took the post down
                print(f"could not open {job['url']}: {e}", file=sys.stderr)

    if new_jobs:
        append_csv(new_jobs)
        seen.update(j["job_id"] for j in new_jobs)
        save_seen(seen)
    return new_jobs


def matched_terms(job, terms):
    """The terms that appear as a whole word in the job's title, tags or text."""
    text = " ".join(job.get(k, "") or "" for k in ("title", "tags", "summary", "description"))
    return [t for t in terms if re.search(rf"\b{re.escape(t)}\b", text, re.I)]


def matches(job, terms):
    """True if any term appears as a whole word in the job's title, tags or text."""
    return bool(matched_terms(job, terms))


def load_email_config():
    """Read SMTP settings from email_config.json (see email_config.example.json),
    or from SMTP_* / EMAIL_TO environment variables (used by GitHub Actions)."""
    if EMAIL_CONFIG.exists():
        cfg = json.loads(EMAIL_CONFIG.read_text(encoding="utf-8"))
    elif os.environ.get("SMTP_PASSWORD"):
        cfg = {
            "smtp_host": os.environ.get("SMTP_HOST") or "smtp.gmail.com",
            "smtp_port": os.environ.get("SMTP_PORT") or 587,
            "username": os.environ.get("SMTP_USERNAME"),
            "password": os.environ.get("SMTP_PASSWORD"),
            "to": os.environ.get("EMAIL_TO") or os.environ.get("SMTP_USERNAME"),
        }
    else:
        sys.exit(f"Missing {EMAIL_CONFIG.name}. Copy email_config.example.json to "
                 f"{EMAIL_CONFIG.name} and fill in your email settings.")
    missing = [k for k in ("smtp_host", "smtp_port", "username", "password", "to")
               if not cfg.get(k) or str(cfg[k]).startswith("YOUR_")]
    if missing:
        sys.exit(f"{EMAIL_CONFIG.name}: please fill in {', '.join(missing)}")
    return cfg


def send_email(cfg, subject, text, html):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg.get("from") or cfg["username"]
    msg["To"] = cfg["to"]
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")
    port = int(cfg["smtp_port"])
    if port == 465:
        server = smtplib.SMTP_SSL(cfg["smtp_host"], port, timeout=30)
    else:
        server = smtplib.SMTP(cfg["smtp_host"], port, timeout=30)
        server.starttls()
    with server:
        server.login(cfg["username"], cfg["password"])
        server.send_message(msg)


def email_jobs(cfg, jobs, terms):
    """Send one email listing all the new matching jobs."""
    s = "s" if len(jobs) != 1 else ""
    subject = f"{len(jobs)} new OnlineJobs.ph job{s}: {jobs[0]['title']}"
    if len(jobs) > 1:
        subject += f" + {len(jobs) - 1} more"

    def post(j, n=3000):
        d = (j.get("description") or j.get("summary") or "").strip()
        return d[:n] + ("…" if len(d) > n else "")

    text = "\n\n".join(
        f"{j['title']} [{j['type']}]\n{j['wage']}" + (f" · {j['hours_per_week']} h/week" if j.get("hours_per_week") else "") +
        f"\nPosted {j['posted']}\nSkills: {j['tags']}\n{j['url']}\n\n{post(j)}"
        for j in jobs)

    cards = "".join(f"""
      <div style="border:1px solid #ddd;border-radius:6px;padding:12px 14px;margin:0 0 12px">
        <a href="{escape(j['url'])}" style="font-size:16px;font-weight:bold;color:#1a56db">{escape(j['title'])}</a>
        <div style="color:#444;margin:4px 0">{escape(j['type'])} &middot; {escape(j['wage'])}
             {('&middot; ' + escape(j['hours_per_week']) + ' h/week') if j.get('hours_per_week') else ''}
             &middot; posted {escape(j['posted'])}</div>
        <div style="color:#666;font-size:13px">{escape(j['tags'])}</div>
        <div style="color:#333;font-size:14px;margin:8px 0 0;white-space:pre-wrap">{escape(post(j))}</div>
      </div>""" for j in jobs)
    html = f"""<div style="font-family:Arial,sans-serif;max-width:640px">
      <p>New jobs matching <b>{escape(', '.join(terms))}</b>:</p>{cards}
      <p style="color:#888;font-size:12px">Sent by your OnlineJobs.ph scraper.</p></div>"""

    send_email(cfg, subject, text, html)


def update_recent(jobs, terms):
    """Add this check's matched jobs to the rolling RECENT_DAYS list (newest first) and return it."""
    now = datetime.now(timezone.utc)
    try:
        recent = json.loads(RECENT_FILE.read_text(encoding="utf-8")) if RECENT_FILE.exists() else []
    except (OSError, ValueError):
        recent = []
    fresh = [{**{k: j.get(k) for k in ("job_id", "title", "url", "posted", "type", "wage", "hours_per_week", "tags", "summary")},
              "description": (j.get("description") or "")[:DESC_MAX], "links": j.get("links") or [],
              "terms": matched_terms(j, terms), "at": now.isoformat(timespec="seconds")} for j in jobs]
    urls = {j["url"] for j in fresh}
    cutoff = (now - timedelta(days=RECENT_DAYS)).isoformat(timespec="seconds")
    recent = fresh + [j for j in recent if j.get("url") not in urls and str(j.get("at", "")) >= cutoff]
    recent = recent[:500]
    RECENT_FILE.write_text(json.dumps(recent, ensure_ascii=False), encoding="utf-8")
    return recent


def report_to_github(jobs, terms):
    """In GitHub Actions only: expose the result so esy-hub can show it.

    - step output `matched`: number of matching jobs emailed this check (the workflow names a tiny
      artifact after it, which esy-hub reads in one API call)
    - result.json: the matched jobs, plus `recent`: every job matched in the last RECENT_DAYS days with the
      terms it matched (esy-hub's "Matched jobs" list reads it from the newest result only)
    - job summary: the matched jobs as a list on the run's page
    Never raises: reporting must not break the alerts themselves.
    """
    try:
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as fh:
                fh.write(f"matched={len(jobs)}\n")
            recent = update_recent(jobs, terms)
            Path("result.json").write_text(json.dumps(
                {"matched": len(jobs), "terms": terms, "recent_days": RECENT_DAYS, "recent": recent,
                 "jobs": [{**{k: j.get(k) for k in ("title", "url", "posted", "type", "wage")},
                           "terms": matched_terms(j, terms)} for j in jobs]},
                ensure_ascii=False, indent=1), encoding="utf-8")
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            lines = [f"### {len(jobs)} new matching job{'s' if len(jobs) != 1 else ''} emailed" if jobs
                     else "### No new matching jobs this check"]
            lines += [f"- [{j['title']}]({j['url']}) · {j.get('type') or ''} · {j.get('wage') or ''}" for j in jobs]
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
    except Exception as e:  # noqa: BLE001
        print(f"could not write GitHub report: {e}", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser(description="Scrape new jobs from OnlineJobs.ph")
    ap.add_argument("--keyword", help="search keyword, e.g. 'virtual assistant'")
    ap.add_argument("--pages", type=int, default=10, help="max pages per run (30 jobs/page)")
    ap.add_argument("--first-run-pages", type=int, default=3,
                    help="pages to grab when there's no history yet")
    ap.add_argument("--details", action="store_true",
                    help="open each new job page for hours/week and full description (slower)")
    ap.add_argument("--match", metavar="TERMS",
                    help="comma-separated words; get an email when a new job "
                         "mentions any of them, e.g. 'wordpress,seo' (entries starting with # are headings)")
    ap.add_argument("--watch", type=float, metavar="MINUTES",
                    help="repeat every N minutes until stopped with Ctrl+C")
    ap.add_argument("--test-email", action="store_true",
                    help="send a test email using email_config.json and exit")
    ap.add_argument("--alert", metavar="TEXT",
                    help="email this notice and exit (first line = subject); esy-hub uses it when a link "
                         "you send to clients (CV, portfolio) stops working")
    args = ap.parse_args()
    # entries starting with "#" are section headings for esy-hub's Match terms card (e.g. "#Meta"), not terms
    terms = [t.strip() for t in args.match.split(",") if t.strip() and not t.strip().startswith("#")] if args.match else []

    if args.test_email:
        cfg = load_email_config()
        send_email(cfg, "Test: OnlineJobs.ph job alerts",
                   "Your email settings work. You'll get job alerts at this address.",
                   "<p>Your email settings work. You'll get job alerts at this address.</p>")
        print("Test email sent")
        return
    if args.alert:
        cfg = load_email_config()
        subject, _, body = args.alert.strip().partition("\n")
        body = body.strip() or subject
        html = "".join(f"<p>{escape(p).replace(chr(10), '<br>')}</p>" for p in body.split("\n\n"))
        send_email(cfg, subject[:150], body, f'<div style="font:15px/1.5 Arial,sans-serif;color:#222">{html}</div>')
        print("Alert email sent")
        return
    cfg = load_email_config() if terms else None

    unsent = []  # matching jobs whose email failed; retried next round
    while True:
        try:
            jobs = scrape_new(args.keyword, args.pages, args.first_run_pages, args.details)
        except requests.RequestException as e:
            if not args.watch:
                raise
            print(f"request failed, will retry next round: {e}", file=sys.stderr)
            jobs = []
        if terms:
            jobs = unsent + [j for j in jobs if matches(j, terms)]
            if jobs:
                try:
                    email_jobs(cfg, jobs, terms)
                    unsent = []
                except (smtplib.SMTPException, OSError) as e:
                    if not args.watch:
                        # Un-mark these jobs so the next run finds and emails them again.
                        save_seen(load_seen() - {j["job_id"] for j in jobs})
                        raise
                    print(f"email failed, will retry next round: {e}", file=sys.stderr)
                    unsent = jobs
        label = f"new job(s) matching {', '.join(terms)}" if terms else "new job(s)"
        print(f"\n[{datetime.now():%Y-%m-%d %H:%M}] {len(jobs)} {label}")
        for j in jobs:
            print(f"  {j['posted']}  {j['title']}  [{j['type']}]  {j['wage']}\n    {j['url']}")
        if not args.watch:
            report_to_github(jobs, terms)
            break
        time.sleep(args.watch * 60)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
