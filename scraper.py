#!/usr/bin/env python3
"""
Daily Job Digest — Wyatt Yeung
Scrapes multiple ATS platforms + job boards every 24h, deduplicates, sends clean HTML email.
"""

import json
import os
import re
import smtplib
import sys
import time
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import requests
from bs4 import BeautifulSoup

# ── Config ────────────────────────────────────────────────────────────────────

RECIPIENT    = "yw.wyatt@gmail.com"
SENDER       = os.environ.get("GMAIL_USER", "")
APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "")
SEEN_FILE    = "seen_jobs.json"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

# ── Track definitions ─────────────────────────────────────────────────────────

TRACKS = {
    "TA / Recruiter": {
        "title_kws": [
            "talent acquisition", "recruiter", "recruitment consultant",
            "talent partner", "talent specialist", "talent manager",
            "hr manager", "people partner", "hr business partner", "hrbp",
            "sourcing", "headhunter", "staffing",
        ],
        "desc_kws": [
            "talent acquisition", "full.cycle recruit", "sourcing candidates",
            "recruitment process", "talent pipeline",
        ],
    },
    "Sales / BD": {
        "title_kws": [
            "business development", "account executive", "account manager",
            "sales manager", "bd manager", "enterprise sales", "commercial manager",
            "client manager", "relationship manager", "pre-sales", "presales",
            "partnerships manager", "partner manager", "revenue",
        ],
        "desc_kws": [
            "new business", "pipeline", "quota", "revenue target",
            "client acquisition", "b2b sales",
        ],
    },
    "AI Trainer / Enablement": {
        "title_kws": [
            "ai trainer", "ai instructor", "ai educator", "ai coach",
            "ai enablement", "learning specialist", "training specialist",
            "ai facilitator", "digital learning", "l&d", "learning and development",
            "ai adoption", "ai implementation", "workforce ai",
        ],
        "desc_kws": [],  # title-only to avoid false positives
    },
    "Gaming / Esports": {
        "title_kws": [
            "gaming", "esports", "esport", "game producer", "game designer",
            "game developer", "live ops", "community manager", "esports manager",
            "esports operations", "broadcast", "tournament",
        ],
        "desc_kws": [
            "esports", "gaming industry", "game titles",
        ],
    },
}

HK_TERMS   = ["hong kong", "hongkong", "hksar", "kowloon", "hk"]
EXCL_LOCS  = [
    "abu dhabi", "dubai", "london", "new york", "singapore", "tokyo",
    "sydney", "beijing", "shanghai", "berlin", "paris", "toronto",
    "amsterdam", "seoul", "taipei", "mumbai", "bangalore",
]

# ── Classification ────────────────────────────────────────────────────────────

def classify(title: str, description: str = "") -> str:
    title_l = title.lower()
    desc_l  = description.lower()[:1000]
    for track, cfg in TRACKS.items():
        if any(k in title_l for k in cfg["title_kws"]):
            return track
        if cfg["desc_kws"] and any(k in desc_l for k in cfg["desc_kws"]):
            return track
    return "Other"


def is_hk(location: str, company_hk_based: bool = False) -> bool:
    loc = location.lower()
    if any(e in loc for e in EXCL_LOCS):
        return False
    if any(t in loc for t in HK_TERMS):
        return True
    if "remote" in loc or location.strip() == "":
        return True
    return company_hk_based


def make_job(uid, title, company, location, url, track, hk_flag) -> dict:
    return {
        "id": uid, "title": title, "company": company,
        "location": location, "url": url, "track": track, "hk": hk_flag,
    }

# ── Seen-jobs deduplication ───────────────────────────────────────────────────

def load_seen() -> set:
    if os.path.exists(SEEN_FILE):
        with open(SEEN_FILE) as f:
            return set(json.load(f))
    return set()


def save_seen(seen: set):
    with open(SEEN_FILE, "w") as f:
        json.dump(sorted(seen), f, indent=2)

# ── ATS scrapers ──────────────────────────────────────────────────────────────

def fetch_greenhouse(company_id: str, company_name: str, hk_based=False) -> list:
    url = f"https://boards-api.greenhouse.io/v1/boards/{company_id}/jobs?content=true"
    try:
        r = requests.get(url, headers=HEADERS, timeout=15)
        r.raise_for_status()
        out = []
        for j in r.json().get("jobs", []):
            loc   = j.get("location", {}).get("name", "")
            title = j.get("title", "")
            track = classify(title, j.get("content", ""))
            if track == "Other":
                continue
            out.append(make_job(
                f"gh_{company_id}_{j['id']}", title, company_name, loc,
                j.get("absolute_url", ""), track, is_hk(loc, hk_based),
            ))
        return out
    except Exception as e:
        print(f"[WARN] Greenhouse {company_id}: {e}")
        return []


def fetch_lever(company_id: str, company_name: str, hk_based=False) -> list:
    url = f"https://api.lever.co/v0/postings/{company_id}?mode=json&limit=250"
    try:
        r = requests.get(url, headers=HEADERS, timeout=15)
        r.raise_for_status()
        out = []
        for j in r.json():
            loc   = j.get("categories", {}).get("location", "")
            title = j.get("text", "")
            track = classify(title)  # title-only to stay precise
            if track == "Other":
                continue
            out.append(make_job(
                f"lv_{company_id}_{j['id']}", title, company_name, loc,
                j.get("hostedUrl", ""), track, is_hk(loc, hk_based),
            ))
        return out
    except Exception as e:
        print(f"[WARN] Lever {company_id}: {e}")
        return []


def fetch_workable(shortcode: str, company_name: str, hk_based=False) -> list:
    url = f"https://apply.workable.com/api/v3/accounts/{shortcode}/jobs"
    try:
        r = requests.post(url, json={
            "query": "", "location": [], "department": [], "worktype": [], "remote": []
        }, headers=HEADERS, timeout=15)
        r.raise_for_status()
        out = []
        for j in r.json().get("results", []):
            city    = j.get("location", {}).get("city", "")
            country = j.get("location", {}).get("country", "")
            loc     = f"{city}, {country}".strip(", ")
            title   = j.get("title", "")
            track   = classify(title, j.get("description", ""))
            if track == "Other":
                continue
            out.append(make_job(
                f"wk_{shortcode}_{j['shortcode']}", title, company_name, loc,
                f"https://apply.workable.com/{shortcode}/j/{j['shortcode']}/",
                track, is_hk(loc, hk_based),
            ))
        return out
    except Exception as e:
        print(f"[WARN] Workable {shortcode}: {e}")
        return []

# ── Job board scrapers ────────────────────────────────────────────────────────

EFC_HEADERS = {
    **HEADERS,
    "Referer": "https://www.efinancialcareers.hk/",
    "Accept":  "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

# Skip campus / unrelated roles
EXCLUDE_TITLE_TERMS = [
    "campus recruit", "graduate recruit", "trainee", "intern", "internship",
    "secretar", "legal counsel", "compliance", "adjuster", "loss adjuster",
]

EFC_SEARCHES = [
    ("talent acquisition",         "TA / Recruiter"),
    ("recruiter",                  "TA / Recruiter"),
    ("HR manager",                 "TA / Recruiter"),
    ("people partner",             "TA / Recruiter"),
    ("business development",       "Sales / BD"),
    ("account manager fintech",    "Sales / BD"),
    ("account manager crypto",     "Sales / BD"),
    ("sales manager technology",   "Sales / BD"),
    ("AI learning",                "AI Trainer / Enablement"),
    ("digital learning",           "AI Trainer / Enablement"),
    ("esports gaming",             "Gaming / Esports"),
]


def _is_excluded(title: str) -> bool:
    t = title.lower()
    return any(ex in t for ex in EXCLUDE_TITLE_TERMS)


def fetch_efinancial(keyword: str, track_hint: str) -> list:
    """Scrape eFinancialCareers HK — .card-info structure confirmed working."""
    url = f"https://www.efinancialcareers.hk/jobs?q={keyword.replace(' ', '+')}&location=Hong+Kong"
    try:
        r    = requests.get(url, headers=EFC_HEADERS, timeout=20)
        soup = BeautifulSoup(r.text, "lxml")
        out  = []
        for card in soup.select(".card-info"):
            link = card.select_one("a[href*='/jobs-Hong_Kong']")
            if not link:
                continue
            parts   = card.get_text(separator="|", strip=True).split("|")
            title   = parts[0] if parts else ""
            company = parts[3] if len(parts) > 3 else "Unknown"
            href    = link.get("href", "")
            full_url = href if href.startswith("http") else "https://www.efinancialcareers.hk" + href
            # Extract job ID from URL
            job_id  = re.search(r"\.id(\d+)$", href)
            uid     = f"efc_{job_id.group(1)}" if job_id else f"efc_{href[-20:]}"
            if not title or _is_excluded(title):
                continue
            track = classify(title)
            if track == "Other":
                track = track_hint
            out.append(make_job(uid, title, company, "Hong Kong", full_url, track, True))
        return out
    except Exception as e:
        print(f"[WARN] eFinancialCareers '{keyword}': {e}")
        return []


def fetch_hitmarker() -> list:
    """Hitmarker gaming/esports jobs — HK or remote."""
    out = []
    for page_url in [
        "https://hitmarker.net/jobs?location=hong-kong",
        "https://hitmarker.net/jobs?remote=true&category=people-hr",
        "https://hitmarker.net/jobs?remote=true&category=business-development",
    ]:
        try:
            r    = requests.get(page_url, headers=HEADERS, timeout=20)
            soup = BeautifulSoup(r.text, "lxml")
            for card in soup.select("[class*='job'], article, li[class*='listing']"):
                title_el = card.select_one("h2, h3, [class*='title'], [class*='name']")
                link_el  = card.select_one("a[href]")
                loc_el   = card.select_one("[class*='location'], [class*='loc']")
                if not title_el or not link_el:
                    continue
                title    = title_el.get_text(strip=True)
                href     = link_el["href"]
                full_url = href if href.startswith("http") else "https://hitmarker.net" + href
                location = loc_el.get_text(strip=True) if loc_el else "Remote"
                track    = classify(title)
                if track == "Other":
                    track = "Gaming / Esports"
                out.append(make_job(
                    f"hm_{href.strip('/').split('/')[-1]}",
                    title, "via Hitmarker", location, full_url,
                    track, is_hk(location, False),
                ))
        except Exception as e:
            print(f"[WARN] Hitmarker {page_url}: {e}")
    return out


def fetch_microsoft_hk() -> list:
    """Microsoft HK jobs via their search API."""
    url = (
        "https://gcsservices.careers.microsoft.com/search/api/v1/search"
        "?lc=Hong+Kong&pg=1&pgSz=100&o=Recent&flt=true"
    )
    try:
        r   = requests.get(url, headers=HEADERS, timeout=20)
        r.raise_for_status()
        out = []
        for j in r.json().get("operationResult", {}).get("result", {}).get("jobs", []):
            title = j.get("title", "")
            track = classify(title)
            if track == "Other":
                continue
            out.append(make_job(
                f"ms_{j.get('jobId', title)}",
                title, "Microsoft", "Hong Kong",
                f"https://jobs.careers.microsoft.com/global/en/job/{j.get('jobId', '')}",
                track, True,
            ))
        return out
    except Exception as e:
        print(f"[WARN] Microsoft: {e}")
        return []


def fetch_hashkey() -> list:
    url = "https://group.hashkey.com/en/careers"
    try:
        r    = requests.get(url, headers=HEADERS, timeout=15)
        soup = BeautifulSoup(r.text, "lxml")
        out  = []
        for a in soup.select("a[href*='/job/'], a[href*='/careers/']"):
            title = a.get_text(strip=True)
            href  = a.get("href", "")
            if not title or len(title) < 5:
                continue
            full_url = href if href.startswith("http") else "https://group.hashkey.com" + href
            track    = classify(title)
            if track == "Other":
                continue
            out.append(make_job(
                f"hk_{href.strip('/').split('/')[-1]}",
                title, "HashKey Group", "Hong Kong", full_url, track, True,
            ))
        return out
    except Exception as e:
        print(f"[WARN] HashKey: {e}")
        return []


def fetch_osl() -> list:
    url = "https://web3.career/web3-companies/osl"
    try:
        r    = requests.get(url, headers=HEADERS, timeout=15)
        soup = BeautifulSoup(r.text, "lxml")
        out  = []
        for a in soup.select("a[href*='/job/']"):
            title    = a.get_text(strip=True)
            href     = a.get("href", "")
            full_url = href if href.startswith("http") else "https://web3.career" + href
            if not title or len(title) < 5:
                continue
            track = classify(title)
            if track == "Other":
                continue
            out.append(make_job(
                f"osl_{href.strip('/').split('/')[-1]}",
                title, "OSL", "Hong Kong", full_url, track, True,
            ))
        return out
    except Exception as e:
        print(f"[WARN] OSL: {e}")
        return []


def fetch_drw() -> list:
    url = "https://drw.com/work-at-drw/listings"
    try:
        r    = requests.get(url, headers=HEADERS, timeout=15)
        soup = BeautifulSoup(r.text, "lxml")
        out  = []
        for a in soup.select("a[href*='/listings/']"):
            title = a.get_text(strip=True)
            href  = a.get("href", "")
            if not title or len(title) < 5:
                continue
            full_url = href if href.startswith("http") else "https://drw.com" + href
            track    = classify(title)
            if track == "Other":
                continue
            out.append(make_job(
                f"drw_{href.strip('/').split('/')[-1]}",
                title, "DRW / Cumberland", "Multiple", full_url, track, True,
            ))
        return out
    except Exception as e:
        print(f"[WARN] DRW: {e}")
        return []


def fetch_igg() -> list:
    url = "https://jobs.igg.com/public/careers.html"
    try:
        r    = requests.get(url, headers=HEADERS, timeout=15)
        soup = BeautifulSoup(r.text, "lxml")
        out  = []
        for a in soup.select("a[href]"):
            title    = a.get_text(strip=True)
            href     = a.get("href", "")
            full_url = href if href.startswith("http") else "https://jobs.igg.com" + href
            if not title or len(title) < 5 or "jobs.igg.com" not in full_url:
                continue
            track = classify(title)
            if track == "Other":
                continue
            out.append(make_job(
                f"igg_{href.strip('/').split('/')[-1]}",
                title, "IGG", "Hong Kong", full_url, track, True,
            ))
        return out
    except Exception as e:
        print(f"[WARN] IGG: {e}")
        return []


# ── Collect all ───────────────────────────────────────────────────────────────

def collect_all_jobs() -> list:
    all_jobs = []

    # ── Greenhouse (specific companies) ──
    for cid, name, hk in [
        ("icapitalnetwork", "iCapital",        True),
        ("blockchain",      "Blockchain.com",  False),
        ("coinbase",        "Coinbase",        False),
        ("citadel",         "Citadel",         False),
        ("point72",         "Point72",         False),
        ("ripple",          "Ripple",          False),
        ("circle",          "Circle",          False),
    ]:
        all_jobs += fetch_greenhouse(cid, name, hk)
        time.sleep(0.4)

    # ── Lever (specific companies) ──
    for cid, name, hk in [
        ("crypto",          "Crypto.com",      True),
        ("animoca",         "Animoca Brands",  True),
        ("bybit",           "Bybit",           False),
    ]:
        all_jobs += fetch_lever(cid, name, hk)
        time.sleep(0.4)

    # ── Workable ──
    for sc, name, hk in [
        ("zealgroup",       "Zeal Group",      True),
    ]:
        all_jobs += fetch_workable(sc, name, hk)
        time.sleep(0.4)

    # ── eFinancialCareers (confirmed working) ──
    for kw, hint in EFC_SEARCHES:
        all_jobs += fetch_efinancial(kw, hint)
        time.sleep(0.8)

    # ── Company career pages ──
    all_jobs += fetch_microsoft_hk()
    all_jobs += fetch_hashkey()
    all_jobs += fetch_osl()
    all_jobs += fetch_drw()
    all_jobs += fetch_igg()
    all_jobs += fetch_hitmarker()

    return all_jobs

# ── Email builder ─────────────────────────────────────────────────────────────

TRACK_COLORS = {
    "TA / Recruiter":          "#2563eb",
    "Sales / BD":              "#f97316",
    "AI Trainer / Enablement": "#7c3aed",
    "Gaming / Esports":        "#ea580c",
    "Other":                   "#6b7280",
}

TRACK_ICONS = {
    "TA / Recruiter":          "👤",
    "Sales / BD":              "💼",
    "AI Trainer / Enablement": "🤖",
    "Gaming / Esports":        "🎮",
    "Other":                   "🔍",
}


def build_email_html(new_jobs: list, run_date: str) -> str:
    if not new_jobs:
        return f"""
        <div style="font-family:Arial,sans-serif;max-width:640px;margin:auto;padding:32px 24px;color:#111">
          <h2>Daily Job Digest — {run_date}</h2>
          <p style="color:#555">No new relevant jobs found today. Check back tomorrow.</p>
        </div>"""

    by_track: dict = {}
    for job in new_jobs:
        by_track.setdefault(job["track"], []).append(job)

    track_order = ["TA / Recruiter", "Sales / BD", "AI Trainer / Enablement", "Gaming / Esports", "Other"]
    sections = ""

    for track in track_order:
        jobs = by_track.get(track, [])
        if not jobs:
            continue
        color = TRACK_COLORS[track]
        icon  = TRACK_ICONS[track]
        rows  = ""
        for j in jobs:
            loc = f"&nbsp;·&nbsp;<span style='color:#888'>{j['location']}</span>" if j["location"] else ""
            rows += f"""
            <tr>
              <td style="padding:11px 0;border-bottom:1px solid #f0f0f0">
                <a href="{j['url']}" style="color:{color};font-weight:600;text-decoration:none;font-size:14px">{j['title']}</a><br>
                <span style="color:#555;font-size:12px">{j['company']}{loc}</span>
              </td>
            </tr>"""

        sections += f"""
        <div style="margin-bottom:28px">
          <h3 style="color:{color};font-size:15px;margin:0 0 10px;padding-left:10px;border-left:4px solid {color}">
            {icon}&nbsp;{track} <span style="font-weight:400;color:#aaa;font-size:12px">({len(jobs)} new)</span>
          </h3>
          <table style="width:100%;border-collapse:collapse">{rows}</table>
        </div>"""

    return f"""
    <div style="font-family:Arial,sans-serif;max-width:640px;margin:auto;padding:32px 24px;color:#111;background:#fff">
      <div style="background:#111;color:#fff;padding:18px 22px;border-radius:8px;margin-bottom:26px">
        <div style="font-size:11px;color:#aaa;letter-spacing:1px;text-transform:uppercase">Daily Job Digest</div>
        <div style="font-size:21px;font-weight:700;margin-top:4px">Wyatt Yeung</div>
        <div style="font-size:12px;color:#bbb;margin-top:2px">{run_date}&nbsp;·&nbsp;{len(new_jobs)} new role{"s" if len(new_jobs)!=1 else ""}</div>
      </div>
      {sections}
      <div style="margin-top:28px;padding-top:14px;border-top:1px solid #eee;font-size:11px;color:#aaa;text-align:center">
        Sources: eFinancialCareers · iCapital · Blockchain.com · Coinbase · Crypto.com ·
        Zeal Group · OSL · HashKey · DRW · IGG · Hitmarker · Microsoft HK
      </div>
    </div>"""


def build_plain_text(new_jobs: list, run_date: str) -> str:
    if not new_jobs:
        return f"Daily Job Digest — {run_date}\n\nNo new jobs today."
    lines = [f"Daily Job Digest — {run_date}", f"{len(new_jobs)} new role(s)\n"]
    by_track: dict = {}
    for j in new_jobs:
        by_track.setdefault(j["track"], []).append(j)
    for track, jobs in by_track.items():
        lines.append(f"\n── {track} ({len(jobs)}) ──")
        for j in jobs:
            lines.append(f"  {j['title']} @ {j['company']} ({j['location']})")
            lines.append(f"  {j['url']}")
    return "\n".join(lines)

# ── Send email ────────────────────────────────────────────────────────────────

def send_email(new_jobs: list):
    run_date = datetime.now(timezone.utc).strftime("%d %b %Y")
    count    = len(new_jobs)
    subject  = (
        f"[Job Digest] {count} new role{'s' if count!=1 else ''} — {run_date}"
        if count else f"[Job Digest] No new roles today — {run_date}"
    )
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"]    = SENDER
    msg["To"]      = RECIPIENT
    msg.attach(MIMEText(build_plain_text(new_jobs, run_date), "plain"))
    msg.attach(MIMEText(build_email_html(new_jobs, run_date),  "html"))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(SENDER, APP_PASSWORD)
        s.sendmail(SENDER, RECIPIENT, msg.as_string())
    print(f"Email sent: {subject}")

# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    print(f"[{datetime.now().isoformat()}] Starting job scrape...")
    seen     = load_seen()
    all_jobs = collect_all_jobs()
    print(f"Total fetched: {len(all_jobs)}")

    # Deduplicate within this run, filter new + HK-relevant
    seen_this_run: set = set()
    new_jobs: list = []
    for j in all_jobs:
        if j["id"] in seen or j["id"] in seen_this_run or not j["hk"]:
            continue
        if j["track"] == "Other":
            continue
        seen_this_run.add(j["id"])
        new_jobs.append(j)

    # Sort by track then company
    track_order = ["TA / Recruiter", "Sales / BD", "AI Trainer / Enablement", "Gaming / Esports"]
    new_jobs.sort(key=lambda j: (track_order.index(j["track"]) if j["track"] in track_order else 99, j["company"]))

    print(f"New relevant jobs: {len(new_jobs)}")
    by_track: dict = {}
    for j in new_jobs:
        by_track.setdefault(j["track"], []).append(j)
    for t, js in by_track.items():
        print(f"  {t}: {len(js)}")

    seen.update(j["id"] for j in all_jobs)
    save_seen(seen)
    send_email(new_jobs)


if __name__ == "__main__":
    if not SENDER or not APP_PASSWORD:
        print("ERROR: Set GMAIL_USER and GMAIL_APP_PASSWORD environment variables.")
        sys.exit(1)
    main()
