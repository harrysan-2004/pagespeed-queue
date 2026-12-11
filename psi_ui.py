#!/usr/bin/env python3
"""PageSpeed queue: audit every page of a website with Google PageSpeed Insights, on demand or on a schedule.

Run:   python3 psi_ui.py            then open http://127.0.0.1:8765
Needs only Python 3 (standard library). Keep dashboard.html and report_template.html next to this file.
API key: --key KEY, the PSI_KEY environment variable, or paste it in the dashboard (kept in psi_reports/config.json).

Every audit is stored in psi_reports/psi.db (SQLite) and gets its own folder psi_reports/<time>_<site>/ with
summary.csv, insights.csv and compressed Lighthouse reports. psi_analyze.py turns the history into charts."""
import argparse, base64, calendar, csv, gzip, html, io, json, os, random, re, sqlite3, ssl, statistics as st, threading, time, \
    urllib.error, urllib.parse, urllib.request, webbrowser
from collections import Counter, OrderedDict, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time as dtime, timedelta, timezone
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urldefrag, urljoin, urlparse, urlunparse

import psi_insights as pi

API = os.environ.get("PSI_API_URL", "https://www.googleapis.com/pagespeedonline/v5/runPagespeed")  # override for tests
PSI_CATS = ("PERFORMANCE", "ACCESSIBILITY", "BEST_PRACTICES", "SEO")
COLS = {"performance": "performance", "accessibility": "accessibility", "best-practices": "best_practices", "seo": "seo"}
METRICS = {"first-contentful-paint": "fcp", "largest-contentful-paint": "lcp", "total-blocking-time": "tbt",
           "cumulative-layout-shift": "cls", "speed-index": "si"}
NUM = list(COLS.values()) + list(METRICS.values())
FIELD = {"LCP": "LARGEST_CONTENTFUL_PAINT_MS", "INP": "INTERACTION_TO_NEXT_PAINT",
         "CLS": "CUMULATIVE_LAYOUT_SHIFT_SCORE", "FCP": "FIRST_CONTENTFUL_PAINT_MS",
         "TTFB": "EXPERIMENTAL_TIME_TO_FIRST_BYTE"}
# CrUX thresholds (good, poor), used when only raw values are known (older imported runs)
FIELD_LIMITS = {"LCP": (2500, 4000), "INP": (200, 500), "CLS": (0.1, 0.25), "FCP": (1800, 3000), "TTFB": (800, 1800)}
DEV = ("mobile", "desktop")
# Lighthouse metric thresholds per device (where a metric scores 0.9 and 0.5): good at or under the first
# number, poor over the second. The dashboard has the same table (LAB in dashboard.html).
LAB_LIMITS = {"mobile": {"fcp": (1800, 3000), "lcp": (2500, 4000), "tbt": (200, 600), "cls": (0.1, 0.25), "si": (3387, 5800)},
              "desktop": {"fcp": (934, 1600), "lcp": (1200, 2400), "tbt": (150, 350), "cls": (0.1, 0.25), "si": (1311, 2300)}}
LAB_KEYS = ("fcp", "lcp", "tbt", "cls", "si")
NOISE = 5            # score points: smaller run-to-run differences are normal Lighthouse variance
# PSI serves a cached result for a repeat request; wait this long and ask again (env override for tests)
CACHE_WAITS = tuple(int(v) for v in os.environ.get("PSI_CACHE_WAITS", "150,300").split(","))
MAX_429_TRIES = 7

ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
ap.add_argument("--port", type=int, default=8765)
ap.add_argument("--key", default=os.environ.get("PSI_KEY", ""), help="Google API key (free)")
ap.add_argument("--workers", type=int, default=4, help="PageSpeed requests at once, 1-8 (default 4)")
ap.add_argument("--crawl-workers", type=int, default=4, help="pages fetched at once while finding pages (default 4)")
ap.add_argument("--max-pages", type=int, default=5000, help="safety cap on pages found per site (default 5000)")
ap.add_argument("--out", default="psi_reports", help="folder for the database and reports")
ap.add_argument("--no-open", action="store_true")
a = ap.parse_args()
a.workers = max(1, min(8, a.workers))
a.crawl_workers = max(1, min(8, a.crawl_workers))

HERE = Path(__file__).resolve().parent
ROOT = (Path(a.out) if Path(a.out).is_absolute() else HERE / a.out).resolve()
ROOT.mkdir(parents=True, exist_ok=True)
TPL, DASH, CONFIG = HERE / "report_template.html", HERE / "dashboard.html", ROOT / "config.json"
TEMPLATE = TPL.read_text(encoding="utf-8") if TPL.is_file() else None


def ssl_context():
    """python.org's macOS Python has no CA certificates until 'Install Certificates.command' is run, so every
    HTTPS request fails. Fall back to certifi or the OS bundle; certificate checks stay on."""
    p = ssl.get_default_verify_paths()
    if p.cafile or p.capath:
        return ssl.create_default_context()
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        pass
    for f in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt"):
        if os.path.isfile(f):
            return ssl.create_default_context(cafile=f)
    return ssl.create_default_context()


SSL = ssl_context()


def load_config():
    try:
        return json.loads(CONFIG.read_text())
    except Exception:
        return {}


def save_config(c):
    CONFIG.write_text(json.dumps(c))
    os.chmod(CONFIG, 0o600)


cfg = load_config()
settings = {"key": a.key.strip() or cfg.get("key", ""), "workers": int(cfg.get("workers", a.workers)),
            "keep_shots": bool(cfg.get("keep_shots", True))}


def now_iso(t=None):
    return datetime.fromtimestamp(t or time.time(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


# ---------- database ----------
db = sqlite3.connect(ROOT / "psi.db", check_same_thread=False, isolation_level=None)
db.row_factory = sqlite3.Row
dbl = threading.RLock()  # lock order: engine `lock` may be held when taking `dbl`, never the reverse
with dbl:
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS sites(host TEXT PRIMARY KEY, root TEXT, selected TEXT, runs INTEGER DEFAULT 2,
        saved_at TEXT, discovered TEXT, discovered_at TEXT, previous TEXT);
    CREATE TABLE IF NOT EXISTS audits(id INTEGER PRIMARY KEY, host TEXT, root TEXT, created TEXT, started TEXT,
        finished TEXT, status TEXT, trigger TEXT, runs INTEGER, urls TEXT, site_pages INTEGER, folder TEXT, note TEXT);
    CREATE TABLE IF NOT EXISTS results(audit INTEGER, url TEXT, device TEXT, run_no INTEGER, at TEXT, fetch_time TEXT,
        cached INTEGER DEFAULT 0, error TEXT, performance REAL, accessibility REAL, best_practices REAL, seo REAL,
        fcp REAL, lcp REAL, tbt REAL, cls REAL, si REAL, report TEXT);
    CREATE INDEX IF NOT EXISTS results_audit ON results(audit, url);
    CREATE TABLE IF NOT EXISTS field(audit INTEGER, url TEXT, device TEXT, scope TEXT, lcp REAL, inp REAL, cls REAL,
        fcp REAL, ttfb REAL, lcp_cat TEXT, inp_cat TEXT, cls_cat TEXT, fcp_cat TEXT, ttfb_cat TEXT, passes INTEGER,
        PRIMARY KEY(audit, url, device));
    CREATE TABLE IF NOT EXISTS issues(audit INTEGER, url TEXT, device TEXT, run_no INTEGER, audit_id TEXT, title TEXT,
        category TEXT, grp TEXT, savings TEXT, affects TEXT, score REAL);
    CREATE INDEX IF NOT EXISTS issues_audit ON issues(audit, url);
    CREATE TABLE IF NOT EXISTS schedules(id INTEGER PRIMARY KEY, host TEXT, every TEXT, at TEXT, weekday INTEGER,
        hours INTEGER, runs INTEGER, enabled INTEGER, last_run TEXT, next_run TEXT, last_audit INTEGER, note TEXT);
    """)
    db.execute("CREATE TABLE IF NOT EXISTS companies(id INTEGER PRIMARY KEY, name TEXT UNIQUE COLLATE NOCASE, "
               "created TEXT, problems TEXT)")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS images(audit INTEGER, url TEXT, device TEXT, image_url TEXT, tags TEXT, shown_w INTEGER,
        shown_h INTEGER, natural_w INTEGER, natural_h INTEGER, bytes INTEGER, wasted INTEGER, is_lcp INTEGER,
        selector TEXT, snippet TEXT, rect TEXT, status INTEGER);
    CREATE INDEX IF NOT EXISTS images_audit ON images(audit, url);
    CREATE TABLE IF NOT EXISTS weights(audit INTEGER, url TEXT, device TEXT, kind TEXT, bytes INTEGER, requests INTEGER);
    CREATE INDEX IF NOT EXISTS weights_audit ON weights(audit, url);
    CREATE TABLE IF NOT EXISTS backfilled(report TEXT PRIMARY KEY);
    """)
    for sql in ("ALTER TABLE schedules ADD COLUMN rule TEXT", "ALTER TABLE schedules ADD COLUMN name TEXT",
                "ALTER TABLE audits ADD COLUMN schedule INTEGER", "ALTER TABLE sites ADD COLUMN company INTEGER",
                "ALTER TABLE issues ADD COLUMN savings_ms REAL", "ALTER TABLE issues ADD COLUMN savings_bytes INTEGER",
                "ALTER TABLE results ADD COLUMN noshot INTEGER"):
        try:
            db.execute(sql)
        except sqlite3.OperationalError:  # column already there
            pass


def q(sql, args=(), one=False):
    with dbl:
        rows = [dict(r) for r in db.execute(sql, args).fetchall()]
    return (rows[0] if rows else None) if one else rows


def x(sql, args=()):
    with dbl:
        return db.execute(sql, args).lastrowid


def xmany(sql, seq):
    seq = list(seq)
    if not seq:
        return
    with dbl:
        db.execute("BEGIN")
        try:
            db.executemany(sql, seq)
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise


# ---------- URLs ----------
SKIP = re.compile(r"\.(pdf|jpe?g|png|gif|svg|webp|avif|ico|css|js|json|xml|gz|zip|mp4|webm|mp3|woff2?|ttf|txt|docx?|xlsx?)$", re.I)


def norm(u):  # drop #fragments and ?queries, unify trailing slash
    p = urlparse(urldefrag(u)[0].strip())
    return urlunparse((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/") or "/", "", "", ""))


def path_of(u):
    return urlparse(u).path or "/"


def groups(urls):
    """Two levels: {url: (section, group)}. A section is a first path segment with 3+ pages below it
    (/accounting); a group is a second segment with 3+ pages below it (/accounting/blog). Pages that fit
    no group sit in their section's own group (group == section); the rest are 'Main pages'."""
    parts = {u: path_of(u).strip("/").split("/") for u in urls}
    below1 = defaultdict(int)
    below2 = defaultdict(int)
    for p in parts.values():
        if len(p) >= 2:
            below1[p[0]] += 1
        if len(p) >= 3:
            below2[tuple(p[:2])] += 1
    out = {}
    for u, p in parts.items():
        if p[0] and below1[p[0]] >= 3:
            sec = "/" + p[0]
            grp = "/" + "/".join(p[:2]) if len(p) >= 2 and below2[tuple(p[:2])] >= 3 else sec
        else:
            sec = grp = "Main pages"
        out[u] = (sec, grp)
    return out


def sections(urls):
    return {u: s for u, (s, _) in groups(urls).items()}


def fetch(u, limit=5_000_000):
    req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0 (pagespeed-queue page finder)"})
    with urllib.request.urlopen(req, timeout=20, context=SSL) as r:
        body = r.read(limit)
        if u.endswith(".gz") or body[:2] == b"\x1f\x8b":
            body = gzip.decompress(body)
        return body.decode("utf-8", "replace"), r.headers.get("Content-Type", ""), r.geturl()


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "a" and (h := dict(attrs).get("href")):
            self.links.append(h)


def sitemap_urls(root):
    todo, seen, out = [urljoin(root, "/sitemap.xml")], set(), []
    try:
        todo += [s.strip() for s in re.findall(r"(?im)^\s*sitemap:\s*(\S+)", fetch(urljoin(root, "/robots.txt"))[0])]
    except Exception:
        pass
    while todo and len(seen) < 200:
        sm = todo.pop(0)  # in order: /sitemap.xml, then robots.txt's sitemaps as listed
        if sm in seen:
            continue
        seen.add(sm)
        try:
            xml = fetch(sm, 50_000_000)[0]
        except Exception:
            continue
        locs = [html.unescape(v) for v in re.findall(r"<loc>\s*(.*?)\s*</loc>", xml, re.S)]
        (todo if "<sitemapindex" in xml else out).extend(locs)
    return out


discovery = {"status": "idle", "site": "", "host": "", "msg": "", "found": 0, "checked": 0, "started": None,
             "origin": "", "waiting": [], "recent": []}
# Sites waiting to have their pages found, one at a time: {"site", "follow", "company", "origin"}
disc_q = deque()
disc_cv = threading.Condition()


def check_page(u):
    """Fetch a page: (links on it, note). The note says why it shouldn't be audited (broken, redirect, not HTML)."""
    try:
        body, ctype, final = fetch(u)
    except urllib.error.HTTPError as e:
        return [], f"returns HTTP {e.code}"
    except Exception as e:
        return [], f"couldn't load ({e.__class__.__name__})"
    note = ""
    if norm(final) != u:
        note = f"redirects to {path_of(norm(final)) if urlparse(final).netloc == urlparse(u).netloc else final}"
    if "html" not in ctype:
        return [], note or "not a web page"
    p = Links()
    try:
        p.feed(body)
    except Exception:
        pass
    return [norm(urljoin(final, h)) for h in p.links], note


def discover(site, follow=True, progress=lambda **k: None):
    """Find every page of a site: all sitemap URLs, then (if follow) every same-site link on every page."""
    site = site.strip()
    if "://" not in site:
        site = "https://" + site
    try:
        root = norm(fetch(site)[2])  # follow redirects (e.g. to www.)
    except Exception as e:
        why = str(getattr(e, "reason", e))
        hint = ""
        if isinstance(e, urllib.error.HTTPError) and e.code in (401, 403, 429, 503) or re.search(
                r"timed out|closed connection|reset by peer|EOF occurred", why, re.I):
            hint = (". The site may block automated tools like this page finder; you can paste its page "
                    "addresses yourself instead, and PageSpeed can still audit them")
        raise RuntimeError(f"couldn't open {site} ({why}){hint}")
    host = urlparse(root).netloc
    ok = lambda u: urlparse(u).netloc == host and urlparse(u).scheme in ("http", "https") \
        and not SKIP.search(urlparse(u).path)
    progress(host=host, msg="Reading sitemaps")
    found = {root: {"src": "home", "note": ""}}
    for u in map(norm, sitemap_urls(root)):
        if ok(u) and u not in found and len(found) < a.max_pages:
            found[u] = {"src": "sitemap", "note": ""}
    progress(found=len(found), msg=f"{len(found) - 1} pages in the sitemaps")
    if follow:
        frontier, checked = list(found), 0
        with ThreadPoolExecutor(a.crawl_workers) as ex:
            while frontier:
                batch, frontier = frontier[:32], frontier[32:]
                for u, (links, note) in zip(batch, ex.map(check_page, batch)):
                    checked += 1
                    found[u]["note"] = note
                    for v in links:
                        if ok(v) and v not in found and len(found) < a.max_pages:
                            found[v] = {"src": "link", "note": ""}
                            frontier.append(v)
                progress(found=len(found), checked=checked,
                         msg=f"Checking pages for links: {checked} of {len(found)} checked")
    capped = len(found) >= a.max_pages
    return root, host, [{"url": u, **v} for u, v in found.items()], capped


def save_discovery(root, host, pages):
    old = q("SELECT * FROM sites WHERE host=?", (host,), one=True)
    if old:
        x("UPDATE sites SET root=?, previous=discovered, discovered=?, discovered_at=? WHERE host=?",
          (root, json.dumps(pages), now_iso(), host))
    else:
        x("INSERT INTO sites(host, root, discovered, discovered_at) VALUES(?,?,?,?)",
          (host, root, json.dumps(pages), now_iso()))


def enqueue_discovery(site, follow=True, company=None, origin="new"):
    """Queue a site to have its pages found. Returns False if it's already waiting or being read."""
    site = str(site).strip()
    with disc_cv:
        busy = {j["site"].lower() for j in disc_q} | ({discovery["site"].lower()} if discovery["status"] == "running" else set())
        if not site or site.lower() in busy:
            return False
        disc_q.append({"site": site, "follow": bool(follow), "company": company, "origin": origin})
        discovery["waiting"] = [j["site"] for j in disc_q]
        disc_cv.notify()
    bump()
    return True


def discovery_worker():
    while True:
        with disc_cv:
            while not disc_q:
                disc_cv.wait()
            job = disc_q.popleft()
            discovery.update(status="running", site=job["site"], host="", msg="Opening the site", found=0, checked=0,
                             started=now_iso(), origin=job["origin"], waiting=[j["site"] for j in disc_q])
        bump()
        run_discovery(job)


def note_problem(company, site, msg):
    """Keep a company's failed websites (so a bulk add shows what didn't work); msg None clears it."""
    if not company:
        return
    c = q("SELECT problems FROM companies WHERE id=?", (company,), one=True)
    if not c:
        return
    probs = [x_ for x_ in json.loads(c["problems"] or "[]") if x_["site"].lower() != site.lower()]
    if msg:
        probs.append({"site": site, "msg": msg, "at": now_iso()})
    x("UPDATE companies SET problems=? WHERE id=?", (json.dumps(probs), company))


def run_discovery(job):
    def progress(**k):
        discovery.update(k)
    site, company = job["site"], job.get("company")
    try:
        root, host, pages, capped = discover(site, job["follow"], progress)
        save_discovery(root, host, pages)
        if company:
            x("UPDATE sites SET company=? WHERE host=?", (company, host))
        note_problem(company, site, None)
        msg = f"Found {len(pages)} pages" + (f" (stopped at the {a.max_pages}-page safety cap)" if capped else "")
        discovery.update(status="done", host=host, found=len(pages), msg=msg)
    except Exception as e:
        host, msg = "", str(e)
        note_problem(company, site, msg)
        discovery.update(status="error", msg=msg)
    discovery["recent"] = ([{"site": site, "host": host, "ok": bool(host), "msg": msg, "at": now_iso(),
                             "company": company}] + discovery["recent"])[:40]
    bump()


def add_manual(text, company=None):
    """Save page addresses typed or pasted by the user (for sites that refuse the page finder).
    They're added to whatever was found before, grouped by site."""
    by = {}
    for u in re.findall(r"https?://[^\s,;<>\"']+", str(text))[:20000]:
        u = norm(u)
        if not SKIP.search(urlparse(u).path):
            by.setdefault(urlparse(u).netloc, []).append(u)
    out = []
    for host, urls in by.items():
        old = q("SELECT discovered, selected FROM sites WHERE host=?", (host,), one=True)
        pages = json.loads(old["discovered"] or "[]") if old else []
        have = {p_["url"] for p_ in pages}
        new = [u for u in dict.fromkeys(urls) if u not in have]
        pages += [{"url": u, "src": "manual", "note": ""} for u in new]
        save_discovery(f"https://{host}/", host, pages)
        if old and old["selected"]:  # a saved list exists: tick the new pages in it too
            x("UPDATE sites SET selected=? WHERE host=?", (json.dumps(json.loads(old["selected"]) + new), host))
        if company:
            x("UPDATE sites SET company=? WHERE host=?", (company, host))
        note_problem(company, f"https://{host}/", None)
        out.append({"host": host, "added": len(new), "total": len(pages)})
    bump()
    return out


# ---------- companies ----------
DOMAINISH = re.compile(r"^(https?://)?(([a-z0-9-]+\.)+[a-z]{2,}|\d{1,3}(\.\d{1,3}){3}|localhost)(:\d+)?(/\S*)?$", re.I)


def name_from_site(site):
    h = urlparse(site if "://" in site else "https://" + site).hostname or site
    h = re.sub(r"^www\d?\.", "", h)
    return h.split(".")[0].replace("-", " ").title() if not re.fullmatch(r"[\d.]+", h) else h


def company_id(name):
    name = re.sub(r"\s+", " ", str(name)).strip()[:80]
    if not name:
        return None
    c = q("SELECT id FROM companies WHERE name=? COLLATE NOCASE", (name,), one=True)
    return c["id"] if c else x("INSERT INTO companies(name, created) VALUES(?,?)", (name, now_iso()))


def add_companies(text, follow=True):
    """One company per line: a name and/or websites, separated by commas, tabs, semicolons or |.
    'Acme, acme.com, shop.acme.com' or just 'acme.com' (the name then comes from the address)."""
    made, sites = set(), 0
    for line in str(text).splitlines()[:2000]:
        parts = [v.strip() for v in re.split(r"[,\t;|]", line) if v.strip()]
        if not parts:
            continue
        webs = [v for v in parts if DOMAINISH.match(v)]
        name = " ".join(v for v in parts if v not in webs) or name_from_site(webs[0])
        cid = company_id(name)
        if not cid:
            continue
        made.add(cid)
        for w in webs[:30]:
            sites += enqueue_discovery(w, follow, cid, "bulk")
    bump()
    return {"companies": len(made), "sites": sites}


def latest_audits():
    out = {}
    for a_ in audits_list():  # newest first
        out.setdefault(a_["host"], a_)
    return out


def companies_list():
    last = latest_audits()
    waiting = {}
    for j in list(disc_q) + ([{"site": discovery["site"], "company": None, "running": True}]
                             if discovery["status"] == "running" else []):
        waiting.setdefault(j.get("company"), []).append(j["site"])
    running_site = discovery["site"] if discovery["status"] == "running" else ""

    def info(s):
        sel = json.loads(s["selected"]) if s["selected"] else None
        la = last.get(s["host"])
        return {"host": s["host"], "root": s["root"], "found": len(json.loads(s["discovered"] or "[]")),
                "selected": len(sel) if sel is not None else None, "saved_at": s["saved_at"],
                "discovered_at": s["discovered_at"],
                "last": {k: la[k] for k in ("id", "status", "started", "created", "finished", "pages", "devices")} if la else None}
    sites = q("SELECT * FROM sites ORDER BY host")
    comps = []
    for c in q("SELECT * FROM companies ORDER BY name COLLATE NOCASE"):
        comps.append({"id": c["id"], "name": c["name"], "created": c["created"],
                      "problems": json.loads(c["problems"] or "[]"),
                      "finding": waiting.get(c["id"], []), "sites": [info(s) for s in sites if s["company"] == c["id"]]})
    ids = {c["id"] for c in comps}
    return {"companies": comps, "loose": [info(s) for s in sites if s["company"] not in ids],
            "running": running_site, "waiting": discovery["waiting"], "recent": discovery["recent"][:15]}


def queue_saved(host, trigger="manual"):
    """Audit a site's saved page list (or, if none was saved, every page found that works)."""
    sp = site_pages(host)
    if not sp:
        raise ValueError(f"find the pages of {host} first")
    urls = [p_["url"] for p_ in sp["pages"] if p_["selected"]] + sp.get("extra", [])
    if not urls:
        raise ValueError(f"no pages are selected for {host}")
    return queue_audit(host, urls, sp["runs"], trigger, len(sp["pages"]))


def site_pages(host):
    """Discovered pages with selection state, sections and new/missing flags for the review list."""
    s = q("SELECT * FROM sites WHERE host=?", (host,), one=True)
    if not s:
        return None
    pages = json.loads(s["discovered"] or "[]")
    urls = [p["url"] for p in pages]
    saved = json.loads(s["selected"]) if s["selected"] else None
    prev = {p["url"] for p in json.loads(s["previous"] or "[]")}
    grp = groups(urls)
    sel = set(saved) if saved is not None else {p["url"] for p in pages if not p["note"]}
    out = [{**p, "path": path_of(p["url"]), "section": grp[p["url"]][0], "group": grp[p["url"]][1],
            "selected": p["url"] in sel,
            "new": bool(prev or saved) and p["url"] not in prev and (saved is None or p["url"] not in saved)}
           for p in pages]
    missing = [u for u in (saved or []) if u not in set(urls)]
    return {"host": host, "root": s["root"], "discovered_at": s["discovered_at"], "saved_at": s["saved_at"],
            "runs": s["runs"] or 2, "has_saved": saved is not None, "pages": out, "missing": missing,
            "extra": [u for u in (saved or []) if u not in set(urls)]}


# ---------- PageSpeed Insights ----------
lock = threading.RLock()
cond = threading.Condition(lock)
throttle = {"until": 0.0, "msg": ""}


def next_pacific_midnight():
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("America/Los_Angeles")
    except Exception:
        tz = timezone(timedelta(hours=-8))
    n = datetime.now(tz)
    return (n + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0).timestamp()


def wait_turn(abort):
    """Block while Google has rate-limited us. False if the audit was stopped meanwhile."""
    while True:
        with lock:
            left = throttle["until"] - time.time()
            if left <= 0:
                throttle["msg"] = ""
                return True
        if abort():
            return False
        time.sleep(min(left, 2))


def http_error(e):
    msg, daily = f"HTTP {e.code}", False
    try:
        err = json.loads(e.read())["error"]
        msg = err.get("message") or msg
        meta = " ".join(json.dumps(d.get("metadata", {})) for d in err.get("details", []) if isinstance(d, dict))
        daily = "per day" in msg.lower() or "PerDay" in meta
    except Exception:
        pass
    try:
        retry_after = float(e.headers.get("Retry-After"))
    except (TypeError, ValueError):
        retry_after = None
    return msg, daily, retry_after


def call_psi(url, dev, abort):
    params = [("url", url), ("strategy", dev)] + [("category", c) for c in PSI_CATS]
    if settings["key"]:
        params.append(("key", settings["key"]))
    req = urllib.request.Request(API + "?" + urllib.parse.urlencode(params), headers={"User-Agent": "pagespeed-queue"})
    n429 = n5xx = nnet = 0
    while True:
        if not wait_turn(abort):
            return None, "stopped"
        try:
            with urllib.request.urlopen(req, timeout=180, context=SSL) as r:
                return json.load(r), ""
        except urllib.error.HTTPError as e:
            msg, daily, retry_after = http_error(e)
            if e.code == 429 and daily and settings["key"]:
                # Out of quota for today: hold the whole queue until the quota resets, then carry on by itself.
                with lock:
                    throttle["until"] = max(throttle["until"], next_pacific_midnight())
                    throttle["msg"] = "Google's daily PageSpeed quota for this key is used up. " \
                                      "The audit waits and continues after midnight Pacific time"
                continue
            if e.code == 429:
                n429 += 1
                if n429 >= MAX_429_TRIES:
                    return None, ("Google's limit for requests without an API key was hit. Add a free API key."
                                  if not settings["key"] else
                                  "Still rate-limited by Google (HTTP 429) after ~35 minutes of retries.")
                delay = retry_after or min(600, 60 * 2 ** (n429 - 1))
                delay *= 1 + random.random() * 0.2  # jitter so workers don't resume in lockstep
                with lock:
                    throttle["until"] = max(throttle["until"], time.time() + delay)
                    throttle["msg"] = ("No API key: " if not settings["key"] else "") + \
                        "Google is rate-limiting requests (HTTP 429). All requests are paused"
                continue
            if e.code >= 500 and n5xx < 2:  # Google-side hiccup; Lighthouse page errors come back as 4xx
                n5xx += 1
                time.sleep(20 * n5xx)
                continue
            return None, msg
        except Exception as e:
            if nnet < 2:
                nnet += 1
                time.sleep(10)
                continue
            return None, f"couldn't reach PageSpeed Insights ({e.__class__.__name__})"


def field_of(le, cats=None):
    """Real-user (Chrome UX Report) p75 values; None if Google has no data."""
    if cats is None:
        if not le or not le.get("metrics"):
            return None
        out = {}
        for k, key in FIELD.items():
            m = le["metrics"].get(key)
            if m and m.get("percentile") is not None:
                out[k] = {"v": m["percentile"] / 100 if k == "CLS" else m["percentile"], "cat": m.get("category", "")}
    else:
        out = cats
    if not out:
        return None
    # Google's rule: pass if LCP, INP and CLS are all good at p75. If INP has too little data, LCP and
    # CLS decide alone. If LCP or CLS is missing there is no assessment (None).
    if "LCP" in out and "CLS" in out:
        out["passes"] = all(out[k]["cat"] == "FAST" for k in ("LCP", "INP", "CLS") if k in out)
    else:
        out["passes"] = None
    return out


def field_cat(k, v):
    good, poor = FIELD_LIMITS[k]
    return "FAST" if v <= good else "AVERAGE" if v <= poor else "SLOW"


def issues_of(lr):
    """Failed audits/insights as Lighthouse's report shows them (title + 'Est savings' text)."""
    ref = {r["id"]: (c, r.get("group") or "") for c, v in lr["categories"].items() for r in v["auditRefs"]}
    out = []
    for aid, au in lr["audits"].items():
        if aid not in ref:
            continue
        cat, grp = ref[aid]
        s, mode = au.get("score"), au.get("scoreDisplayMode")
        # Lighthouse shows an audit as passed at score >= 0.9 (ReportUtils.showAsPassed)
        if s is None or s >= 0.9 or mode in ("informative", "manual", "notApplicable", "error") \
                or grp in ("metrics", "hidden"):
            continue
        ms, by = pi.savings_of(au)
        out.append({"id": aid, "title": au.get("title", aid), "category": cat, "group": grp,
                    "savings": (au.get("displayValue") or "").replace("\xa0", " "), "score": s,
                    "affects": ",".join(k for k, v in (au.get("metricSavings") or {}).items() if v),
                    "savings_ms": ms, "savings_bytes": by})
    return out


def parse_lhr(lr):
    if not lr or not lr.get("categories"):
        raise ValueError("PageSpeed returned no Lighthouse result")
    rte = lr.get("runtimeError") or {}
    if rte.get("code"):  # e.g. NO_FCP: HTTP 200 but every score is null
        raise ValueError(f"Lighthouse error: {rte.get('message') or rte['code']}")
    row = {COLS[c]: None if v.get("score") is None else round(v["score"] * 100)
           for c, v in lr["categories"].items() if c in COLS}
    row.update({k: lr["audits"][m].get("numericValue") for m, k in METRICS.items() if m in lr["audits"]})
    return row, issues_of(lr), lr.get("fetchTime")


# ---------- audit engine ----------
# One audit runs at a time; others wait their turn. Its tasks are (page, device, run number), ordered in
# rounds (every page's run 1, then every page's run 2) so repeat requests for a page are far apart and
# PSI's result cache has expired. A cached repeat is detected by its fetchTime and asked for again later.
eng = {"audit": None, "host": "", "tasks": deque(), "inflight": {}, "paused": False, "stopping": False,
       "done": 0, "failed": 0, "cached": 0, "total": 0, "times": deque(maxlen=40), "fetch": defaultdict(set),
       "pages": {}, "folder": None, "started": 0.0, "since_csv": 0}
ver = {"n": 0}


def bump():
    ver["n"] += 1


def start_next_locked():
    nxt = q("SELECT * FROM audits WHERE status='queued' ORDER BY id LIMIT 1", one=True)
    if not nxt:
        return
    aid, urls, runs = nxt["id"], json.loads(nxt["urls"]), nxt["runs"]
    x("DELETE FROM results WHERE audit=? AND error IS NOT NULL", (aid,))  # retry failures when continuing
    have = {(r["url"], r["device"], r["run_no"]) for r in
            q("SELECT url, device, run_no FROM results WHERE audit=?", (aid,))}
    tasks = deque({"url": u, "dev": d, "run": i, "tries": 0, "nb": 0.0}
                  for i in range(1, runs + 1) for u in urls for d in DEV if (u, d, i) not in have)
    fetch_seen = defaultdict(set)
    for r in q("SELECT url, device, fetch_time FROM results WHERE audit=? AND fetch_time IS NOT NULL", (aid,)):
        fetch_seen[(r["url"], r["device"])].add(r["fetch_time"])
    folder = nxt["folder"]
    if not folder:
        folder = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{re.sub(r'[^A-Za-z0-9.-]+', '_', nxt['host'])}"
        x("UPDATE audits SET folder=? WHERE id=?", (folder, aid))
    (ROOT / folder / "reports").mkdir(parents=True, exist_ok=True)
    left = defaultdict(int)
    for t in tasks:
        left[t["url"]] += 1
    eng.update(audit=aid, host=nxt["host"], tasks=tasks, inflight={}, stopping=False, done=len(have), failed=0,
               cached=0, total=len(have) + len(tasks), fetch=fetch_seen, folder=ROOT / folder,
               pages={u: {"left": left[u], "running": 0} for u in urls}, started=time.time(), since_csv=0)
    x("UPDATE audits SET status='running', started=COALESCE(started, ?) WHERE id=?", (now_iso(), aid))
    bump()


def finish_locked():
    aid = eng["audit"]
    ok = q("SELECT COUNT(*) n FROM results WHERE audit=? AND error IS NULL", (aid,), one=True)["n"]
    status = "stopped" if eng["stopping"] else ("done" if ok else "failed")
    x("UPDATE audits SET status=?, finished=? WHERE id=?", (status, now_iso(), aid))
    write_csvs(aid)
    eng.update(audit=None, host="", tasks=deque(), stopping=False, pages={}, folder=None)
    if not settings["keep_shots"]:
        threading.Thread(target=strip_saved_shots, daemon=True).start()
    bump()


def next_task_locked():
    if eng["audit"] is None and not eng["paused"]:
        start_next_locked()
    if eng["audit"] is None:
        return None
    if not eng["stopping"] and not eng["paused"]:
        now = time.time()
        for i, t in enumerate(eng["tasks"]):
            if t["nb"] <= now:
                del eng["tasks"][i]
                return t
    if (not eng["tasks"] or eng["stopping"]) and not eng["inflight"]:
        finish_locked()
        return next_task_locked() if not eng["paused"] else None
    return None


def slug(u):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", path_of(u).strip("/") or "home")[:80]


def run_task(aid, t, folder):
    abort = lambda: eng["audit"] != aid or eng["stopping"]
    d, err = call_psi(t["url"], t["dev"], abort)
    if d is None and err == "stopped":
        return "stopped"
    at = now_iso()
    try:
        if d is None:
            raise ValueError(err)
        lr = d.get("lighthouseResult")
        row, iss, ft = parse_lhr(lr)
    except ValueError as e:
        x("INSERT INTO results(audit, url, device, run_no, at, error) VALUES(?,?,?,?,?,?)",
          (aid, t["url"], t["dev"], t["run"], at, str(e)[:500]))
        return "error"
    with lock:
        seen = eng["fetch"][(t["url"], t["dev"])]
        dup = bool(ft) and ft in seen
        if dup and t["tries"] < len(CACHE_WAITS) and not abort():
            t["nb"] = time.time() + CACHE_WAITS[t["tries"]]
            t["tries"] += 1
            eng["tasks"].append(t)
            return "requeued"
        if ft:
            seen.add(ft)
    report = None
    if not dup:
        name = f"{slug(t['url'])}_{abs(hash(t['url'])) % 10**6:06d}_{t['dev']}_{t['run']}.json.gz"
        with gzip.open(folder / "reports" / name, "wt", encoding="utf-8", compresslevel=5) as f:
            json.dump(lr if settings["keep_shots"] else pi.strip_screenshots(lr), f)
        report = f"{folder.name}/reports/{name}"
    x(f"INSERT INTO results(audit, url, device, run_no, at, fetch_time, cached, report, noshot, {', '.join(NUM)}) "
      f"VALUES(?,?,?,?,?,?,?,?,?,{','.join('?' * len(NUM))})",
      (aid, t["url"], t["dev"], t["run"], at, ft, int(dup), report,
       None if settings["keep_shots"] or not report else 1, *[row.get(k) for k in NUM]))
    if not dup:
        xmany("INSERT INTO issues(audit, url, device, run_no, audit_id, title, category, grp, savings, affects, score, "
              "savings_ms, savings_bytes) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
              [(aid, t["url"], t["dev"], t["run"], i["id"], i["title"], i["category"], i["group"], i["savings"],
                i["affects"], i["score"], i["savings_ms"], i["savings_bytes"]) for i in iss])
        store_extras(aid, t["url"], t["dev"], lr)
        x("INSERT OR IGNORE INTO backfilled VALUES(?)", (report,))
    page = d.get("loadingExperience") or {}
    for url, scope, f in ((t["url"], "page", None if page.get("origin_fallback") else field_of(page)),
                          ("", "origin", field_of(d.get("originLoadingExperience")))):
        if f:
            vals = [f.get(k, {}).get("v") for k in FIELD] + [f.get(k, {}).get("cat") for k in FIELD]
            x("INSERT OR REPLACE INTO field VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
              (aid, url, t["dev"], scope, *vals, None if f["passes"] is None else int(f["passes"])))
    return "cached" if dup else "ok"


def store_extras(aid, url, dev, lr):
    """Save a page's images and page weight, once per audit/page/device (the first stored run wins)."""
    if q("SELECT 1 FROM weights WHERE audit=? AND url=? AND device=? LIMIT 1", (aid, url, dev), one=True):
        return
    e = pi.extract(lr, url)
    xmany("INSERT INTO images VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
          [(aid, url, dev, i["image_url"], ",".join(i["tags"]), i["shown_w"], i["shown_h"], i["natural_w"],
            i["natural_h"], i["bytes"], i["wasted"], int(i["is_lcp"]), i["selector"], i["snippet"],
            json.dumps(i["rect"]) if i["rect"] else None, i["status"]) for i in e["images"]])
    xmany("INSERT INTO weights VALUES(?,?,?,?,?,?)",
          [(aid, url, dev, w["kind"], w["bytes"], w["requests"]) for w in e["weights"]]
          or [(aid, url, dev, "none", 0, 0)])  # marker: this page was looked at


def backfill():
    """One-off, in the background: image data and numeric savings for reports saved before this existed."""
    rows = q("SELECT audit, url, device, run_no, report FROM results WHERE report IS NOT NULL AND error IS NULL "
             "AND report NOT IN (SELECT report FROM backfilled) ORDER BY audit, run_no")
    done = 0
    for r in rows:
        try:
            with gzip.open(ROOT / r["report"], "rt", encoding="utf-8") as f:
                lr = json.load(f)
            store_extras(r["audit"], r["url"], r["device"], lr)
            ups = []
            for i in q("SELECT audit_id FROM issues WHERE audit=? AND url=? AND device=? AND run_no=? "
                       "AND savings_ms IS NULL AND savings_bytes IS NULL", (r["audit"], r["url"], r["device"], r["run_no"])):
                ms, by = pi.savings_of((lr.get("audits") or {}).get(i["audit_id"]) or {})
                if ms or by:
                    ups.append((ms, by, r["audit"], r["url"], r["device"], r["run_no"], i["audit_id"]))
            xmany("UPDATE issues SET savings_ms=?, savings_bytes=? WHERE audit=? AND url=? AND device=? AND run_no=? "
                  "AND audit_id=?", ups)
            done += 1
        except Exception as e:
            print(f"couldn't read {r['report']} for Insights: {e}")
        x("INSERT OR IGNORE INTO backfilled VALUES(?)", (r["report"],))
    if done:
        print(f"Insights: read {done} saved reports")
        bump()


shot_lock = threading.Lock()


def strip_saved_shots():
    """When "Save page screenshots" is off: remove the pictures from reports already saved (finished audits only)."""
    if settings["keep_shots"] or not shot_lock.acquire(blocking=False):
        return
    try:
        done = 0
        for r in q("SELECT DISTINCT report FROM results WHERE report IS NOT NULL AND noshot IS NULL AND audit IS NOT ?",
                   (eng["audit"],)):
            path = ROOT / r["report"]
            try:
                with gzip.open(path, "rt", encoding="utf-8") as f:
                    lr = json.load(f)
                if pi.has_screenshots(lr):
                    tmp = path.with_name(path.name + ".tmp")
                    with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=5) as f:
                        json.dump(pi.strip_screenshots(lr), f)
                    os.replace(tmp, path)  # all-or-nothing: a reader never sees half a file
                    done += 1
            except FileNotFoundError:
                pass
            except Exception as e:
                print(f"couldn't remove screenshots from {r['report']}: {e}")
                continue
            x("UPDATE results SET noshot=1 WHERE report=?", (r["report"],))
            if settings["keep_shots"]:
                break  # switched back on part-way: stop deleting
        _shots.clear()
        if done:
            print(f"Screenshots: removed from {done} saved reports")
            bump()
    finally:
        shot_lock.release()


def after_start():
    backfill()
    strip_saved_shots()


def worker(idx):
    while True:
        with cond:
            while True:
                t = next_task_locked() if idx < settings["workers"] else None
                if t:
                    break
                cond.wait(2)
            aid, folder = eng["audit"], eng["folder"]
            eng["inflight"][id(t)] = t
            eng["pages"][t["url"]]["running"] += 1
            bump()
        t0 = time.time()
        try:
            outcome = run_task(aid, t, folder)
        except Exception as e:  # never let one bad page kill a worker
            outcome = "error"
            x("INSERT INTO results(audit, url, device, run_no, at, error) VALUES(?,?,?,?,?,?)",
              (aid, t["url"], t["dev"], t["run"], now_iso(), f"internal error: {e}"[:500]))
        with cond:
            eng["inflight"].pop(id(t), None)
            if eng["audit"] == aid:
                pg = eng["pages"][t["url"]]
                pg["running"] -= 1
                if outcome in ("ok", "cached", "error"):
                    pg["left"] -= 1
                    eng["done" if outcome != "error" else "failed"] += 1
                    eng["since_csv"] += 1
                if outcome == "cached":
                    eng["cached"] += 1
                if outcome == "ok":
                    eng["times"].append(time.time() - t0)
                if eng["since_csv"] >= 20:
                    eng["since_csv"] = 0
                    threading.Thread(target=write_csvs, args=(aid,), daemon=True).start()
            bump()
            cond.notify_all()


def control(action, aid=None):
    with cond:
        if action == "pause":
            eng["paused"] = True
        elif action == "resume":
            eng["paused"] = False
        elif action == "stop" and eng["audit"] is not None and (aid is None or aid == eng["audit"]):
            eng["stopping"] = True
            eng["tasks"].clear()
            if not eng["inflight"]:
                finish_locked()
        elif action == "cancel" and aid is not None:
            x("UPDATE audits SET status='cancelled', finished=? WHERE id=? AND status='queued'", (now_iso(), aid))
        elif action == "continue" and aid is not None:
            x("UPDATE audits SET status='queued', finished=NULL WHERE id=? AND status IN "
              "('stopped','interrupted','failed')", (aid,))
        bump()
        cond.notify_all()


def queue_audit(host, urls, runs, trigger="manual", site_pages_n=None, schedule=None):
    s = q("SELECT root, discovered FROM sites WHERE host=?", (host,), one=True) or {}
    n = site_pages_n or len(json.loads(s.get("discovered") or "[]")) or len(urls)
    aid = x("INSERT INTO audits(host, root, created, status, trigger, runs, urls, site_pages, schedule) "
            "VALUES(?,?,?,?,?,?,?,?,?)", (host, s.get("root"), now_iso(), "queued", trigger, runs, json.dumps(urls), n, schedule))
    with cond:
        bump()
        cond.notify_all()
    return aid


# ---------- aggregation ----------
def med(vals):
    v = [x_ for x_ in vals if x_ is not None]
    return None if not v else round(st.median(v), 4)


def audit_meta(r):
    return {k: r.get(k) for k in ("id", "host", "root", "created", "started", "finished", "status", "trigger", "runs",
                                  "site_pages", "folder", "schedule")} | {"pages": len(json.loads(r["urls"] or "[]"))}


def page_rows(aid):
    """{url: {device: {...medians}}} from non-cached, non-error runs, plus run/error/cached counts."""
    out = defaultdict(lambda: {d: {"runs": [], "errors": [], "cached": 0, "last": None} for d in DEV})
    for r in q("SELECT * FROM results WHERE audit=? ORDER BY run_no", (aid,)):
        e = out[r["url"]][r["device"]]
        e["last"] = max(e["last"] or "", r["at"] or "")
        if r["error"]:
            e["errors"].append(r["error"])
        elif r["cached"]:
            e["cached"] += 1
        else:
            e["runs"].append(r)
    res = {}
    for u, devs in out.items():
        res[u] = {}
        for d, e in devs.items():
            res[u][d] = {"n": len(e["runs"]), "cached": e["cached"], "errors": e["errors"][-1:], "last": e["last"],
                         "med": {k: med(r[k] for r in e["runs"]) for k in NUM} if e["runs"] else {},
                         "reports": [r["report"] for r in e["runs"] if r["report"]],
                         "shots": any(r["report"] and not r["noshot"] for r in e["runs"])}
    return res


def field_rows(aid):
    out = {}
    for f in q("SELECT * FROM field WHERE audit=?", (aid,)):
        d = {k: {"v": f[k.lower()], "cat": f[k.lower() + "_cat"]} for k in FIELD if f[k.lower()] is not None}
        d["passes"] = None if f["passes"] is None else bool(f["passes"])
        out[(f["url"], f["device"])] = d
    return out


def issue_rows(aid):
    return q("""SELECT url, device, audit_id, title, category, grp, MAX(savings) savings, MAX(affects) affects,
                MAX(savings_ms) savings_ms, MAX(savings_bytes) savings_bytes,
                MIN(score) score, COUNT(DISTINCT run_no) runs FROM issues WHERE audit=? GROUP BY url, device, audit_id""",
             (aid,))


def audit_detail(aid):
    a_ = q("SELECT * FROM audits WHERE id=?", (aid,), one=True)
    if not a_:
        return None
    urls = json.loads(a_["urls"] or "[]")
    pr, fr, ir = page_rows(aid), field_rows(aid), issue_rows(aid)
    grp = groups(urls)
    live = eng["pages"] if eng["audit"] == aid else {}
    n_issues = defaultdict(set)
    for i in ir:
        n_issues[i["url"]].add(i["audit_id"])
    pages = []
    for u in urls:
        p = pr.get(u, {d: {"n": 0, "cached": 0, "errors": [], "last": None, "med": {}, "reports": []} for d in DEV})
        lv = live.get(u)
        any_ok = any(p[d]["n"] or p[d]["cached"] for d in DEV)
        if lv and lv["running"]:
            state = "running"
        elif lv and lv["left"]:
            state = "partial" if any_ok else "waiting"
        elif any_ok:
            state = "done"
        elif any(p[d]["errors"] for d in DEV):
            state = "failed"
        else:
            state = "waiting" if a_["status"] in ("queued", "running") else "skipped"
        last = max([p[d]["last"] or "" for d in DEV]) or None
        pages.append({"url": u, "path": path_of(u), "section": grp[u][0], "group": grp[u][1], "state": state, "last": last,
                      "issues": len(n_issues[u]),
                      "dev": {d: {**p[d], "field": fr.get((u, d))} for d in DEV}})
    # site summary: average of page medians, lab CWV buckets, real-user origin data, most common issues
    summ = {}
    for d in DEV:
        meds = [p["dev"][d]["med"] for p in pages if p["dev"][d]["n"]]
        summ[d] = {"pages": len(meds),
                   "avg": {k: (round(sum(m[k] for m in meds if m.get(k) is not None) /
                                     max(1, sum(1 for m in meds if m.get(k) is not None)), 1)
                               if any(m.get(k) is not None for m in meds) else None) for k in COLS.values()},
                   "lab_med": {k: med(m.get(k) for m in meds) for k in LAB_KEYS},
                   "lab": lab_buckets(meds, d), "origin": fr.get(("", d))}
    common = defaultdict(lambda: {"pages": set(), "devices": set()})
    for i in ir:
        c = common[i["audit_id"]]
        c.update(title=i["title"], category=i["category"], group=i["grp"])
        c["pages"].add(i["url"])
        c["devices"].add(i["device"])
    audited = sum(1 for p in pages if any(p["dev"][d]["n"] for d in DEV))
    top = sorted(({"id": k, "title": v["title"], "category": v["category"], "group": v["group"],
                   "pages": len(v["pages"]), "devices": sorted(v["devices"])} for k, v in common.items()),
                 key=lambda v: -v["pages"])[:12]
    c = q("SELECT c.name FROM sites s JOIN companies c ON c.id = s.company WHERE s.host=?", (a_["host"],), one=True)
    return {"audit": audit_meta(a_) | {"company": c["name"] if c else None}, "pages": pages, "summary": summ,
            "common": top, "audited": audited}


IMG_HEAVY = {"too_big", "old_format", "animated"}


def insights(aid):
    """Everything the Insights tab shows: cards, ranked fixes, images, per-page rows and chart data."""
    d = audit_detail(aid)
    if not d:
        return None
    done = [p for p in d["pages"] if any(p["dev"][x]["n"] for x in DEV)]
    sec_of = {p["url"]: p["section"] for p in d["pages"]}
    audited = Counter(p["section"] for p in done)
    rows = q("SELECT url, device, audit_id, MAX(title) title, MAX(category) category, MAX(grp) grp, MAX(savings) savings, "
             "MAX(savings_ms) savings_ms, MAX(savings_bytes) savings_bytes FROM issues WHERE audit=? "
             "GROUP BY url, device, audit_id", (aid,))
    fixes = pi.rank_fixes(rows, sec_of, audited)
    extra = {(r["audit_id"], r["device"]): r for r in rows}
    for f in fixes:
        f["group"] = extra[(f["audit_id"], f["device"])]["grp"]
    images = pi.group_images(q("SELECT * FROM images WHERE audit=?", (aid,)))
    wt = defaultdict(dict)
    for w in q("SELECT url, device, kind, bytes, requests FROM weights WHERE audit=?", (aid,)):
        wt[(w["url"], w["device"])][w["kind"]] = (w["bytes"], w["requests"])
    probs = Counter((r["url"], r["device"]) for r in q("SELECT url, device FROM images WHERE audit=?", (aid,)))
    pages = []
    for p in done:
        for dev in DEV:
            e = p["dev"][dev]
            if not e["n"]:
                continue
            w = wt.get((p["url"], dev), {})
            kib = lambda k: round(w[k][0] / 1024) if k in w else None
            pages.append({"url": p["url"], "path": p["path"], "section": p["section"], "group": p["group"],
                          "device": dev, **{k: pi.roundv(k, e["med"].get(k)) for k in NUM},
                          "weight_kib": kib("total"), "image_kib": kib("image"), "script_kib": kib("script"),
                          "requests": w["total"][1] if "total" in w else None,
                          "image_problems": probs.get((p["url"], dev), 0), "has_shot": bool(e.get("shots"))})
    by_dev = lambda dev: [p for p in pages if p["device"] == dev]
    has = lambda im, tags: bool(set(im["tags"]) & tags)
    cards = {"pages": len(done), "devices": {}, "images": len(images),
             "heavy_images": sum(has(i, IMG_HEAVY) for i in images),
             "broken_images": sum("broken" in i["tags"] for i in images),
             "unsized_images": sum("unsized" in i["tags"] for i in images),
             "stretched_images": sum(has(i, {"stretched", "low_res"}) for i in images),
             "lcp_image_issues": sum(has(i, {"lcp_lazy", "lcp_late", "lcp_no_priority"}) for i in images),
             "image_wasted_kib": round(sum(i["wasted"] for i in images) / 1024),
             "fix_once": len({f["audit_id"] for f in fixes if f["fix_once"]}), "issues": len({f["audit_id"] for f in fixes})}
    for dev in DEV:
        ps = by_dev(dev)
        o = d["summary"][dev]["origin"] or {}
        cards["devices"][dev] = {"perf": med(p["performance"] for p in ps), "weight_kib": med(p["weight_kib"] for p in ps),
                                 "cwv": o.get("passes"), "pages": len(ps)}
    # charts
    hist = [r["id"] for r in q("SELECT id FROM audits WHERE host=? AND status != 'cancelled' AND id <= ? "
                               "ORDER BY id DESC LIMIT 20", (d["audit"]["host"], aid))][::-1]
    trend = []
    if hist:
        per = defaultdict(list)
        for r in q(f"SELECT audit, device, url, AVG(performance) p FROM results WHERE audit IN ({','.join('?' * len(hist))}) "
                   "AND error IS NULL AND cached=0 GROUP BY audit, device, url", hist):
            per[(r["audit"], r["device"])].append(r["p"])
        meta = {r["id"]: r for r in q(f"SELECT id, started, created FROM audits WHERE id IN ({','.join('?' * len(hist))})", hist)}
        trend = [{"audit": h, "at": meta[h]["started"] or meta[h]["created"],
                  **{dev: med(per.get((h, dev), [])) for dev in DEV}} for h in hist if any(per.get((h, x)) for x in DEV)]
    places = defaultdict(lambda: defaultdict(list))
    for p in pages:
        places[(p["section"], p["group"])][p["device"]].append(p)
    by_section = sorted(({"section": s_, "group": g_, "pages": max(len(v) for v in dv.values()),
                          **{dev: {k: med(p[k] for p in dv.get(dev, [])) for k in ("performance", "lcp", "tbt", "cls", "weight_kib")}
                             for dev in DEV}} for (s_, g_), dv in places.items()), key=lambda r: -r["pages"])
    kinds = ("image", "script", "stylesheet", "font", "document", "media", "other")
    weight = {dev: {k: med(round(wt[(p["url"], dev)][k][0] / 1024) if k in wt.get((p["url"], dev), {}) else 0
                           for p in by_dev(dev)) for k in kinds} for dev in DEV}
    charts = {"trend": trend, "by_section": by_section, "weight": weight,
              "top_issues": sorted(fixes, key=lambda f: -f["pages"])[:10]}
    return {"audit": d["audit"], "cards": cards, "fixes": fixes, "images": images, "pages": pages, "charts": charts,
            "tags": pi.TAGS}


_shots = OrderedDict()


def screenshot(aid, url, dev, full=False):
    """(image bytes, media type) of a page's rendered screenshot from its saved report, or None."""
    r = q("SELECT report FROM results WHERE audit=? AND url=? AND device=? AND report IS NOT NULL AND error IS NULL "
          "AND noshot IS NULL ORDER BY run_no LIMIT 1", (aid, url, dev), one=True)
    if not r:
        return None
    key = (r["report"], bool(full))
    if key not in _shots:
        try:
            with gzip.open(ROOT / r["report"], "rt", encoding="utf-8") as f:
                lr = json.load(f)
            data = ((lr.get("fullPageScreenshot") or {}).get("screenshot") or {}).get("data") if full else \
                ((lr.get("audits") or {}).get("final-screenshot", {}).get("details") or {}).get("data")
        except Exception:
            data = None
        m = re.match(r"data:(image/[a-z+]+);base64,", data or "")
        _shots[key] = (base64.b64decode(data[m.end():]), m[1]) if m else None
        while len(_shots) > 80:
            _shots.popitem(last=False)
    _shots.move_to_end(key)
    return _shots[key]


def lab_buckets(meds, dev="mobile"):
    """Pages good / needs work / poor on each lab metric (Lighthouse thresholds for the device)."""
    out = {}
    for k, (g, p) in LAB_LIMITS[dev].items():
        v = [m[k] for m in meds if m.get(k) is not None]
        out[k] = {"good": sum(1 for z in v if z <= g), "average": sum(1 for z in v if g < z <= p),
                  "poor": sum(1 for z in v if z > p)}
    return out


def page_detail(aid, url):
    ir = [i for i in issue_rows(aid) if i["url"] == url]
    pr = page_rows(aid).get(url)
    if pr is None:
        return {"url": url, "issues": [], "dev": {}}
    merged = {}
    for i in ir:
        e = merged.setdefault(i["audit_id"], {"id": i["audit_id"], "title": i["title"], "category": i["category"],
                                              "group": i["grp"], "savings": i["savings"], "affects": i["affects"],
                                              "score": i["score"], "runs": {}})
        e["runs"][i["device"]] = f"{i['runs']}/{pr[i['device']]['n']}"
        e["score"] = min(e["score"], i["score"])
        e["savings"] = e["savings"] or i["savings"]
    return {"url": url, "issues": sorted(merged.values(), key=lambda v: v["score"]),
            "dev": {d: {"reports": pr[d]["reports"], "errors": pr[d]["errors"], "cached": pr[d]["cached"]} for d in DEV}}


def compare(a_id, b_id):
    A, B = audit_detail(a_id), audit_detail(b_id)
    if not A or not B:
        return None
    same = A["audit"]["host"] == B["audit"]["host"]
    key = (lambda p: p["url"]) if same else (lambda p: p["path"])
    has = lambda p: any(p["dev"][d]["n"] for d in DEV)  # only pages with results; unreached pages don't count
    pa, pb = {key(p): p for p in A["pages"] if has(p)}, {key(p): p for p in B["pages"] if has(p)}
    rows = []
    for k in [k for k in pa if k in pb]:
        r = {"key": k, "url_a": pa[k]["url"], "url_b": pb[k]["url"], "section": pb[k]["section"],
             "group": pb[k]["group"], "dev": {}}
        for d in DEV:
            ma, mb = pa[k]["dev"][d]["med"], pb[k]["dev"][d]["med"]
            r["dev"][d] = {c: {"a": ma.get(c), "b": mb.get(c),
                               "delta": None if ma.get(c) is None or mb.get(c) is None else round(mb[c] - ma[c], 3)}
                           for c in NUM}
        r["moved"] = max((abs(r["dev"][d]["performance"]["delta"] or 0) for d in DEV), default=0)
        rows.append(r)
    rows.sort(key=lambda r: -r["moved"])
    ia, ib = defaultdict(set), defaultdict(set)
    titles = {}
    for aid, acc in ((a_id, ia), (b_id, ib)):
        for i in issue_rows(aid):
            acc[i["audit_id"]].add(key({"url": i["url"], "path": path_of(i["url"])}))
            titles[i["audit_id"]] = (i["title"], i["category"])
    na, nb = max(1, A["audited"]), max(1, B["audited"])
    iss = sorted(({"id": k, "title": titles[k][0], "category": titles[k][1], "a": len(ia[k]), "b": len(ib[k]),
                   "share_a": round(100 * len(ia[k]) / na), "share_b": round(100 * len(ib[k]) / nb),
                   "new_pages": len(ib[k] - ia[k]) if same else None, "fixed_pages": len(ia[k] - ib[k]) if same else None}
                  for k in set(ia) | set(ib)), key=lambda v: -(abs(v["share_b"] - v["share_a"]) * 1000 + v["b"]))
    brief = lambda X: [{"url": p["url"], "path": p["path"], "section": p["section"], "group": p["group"],
                        "dev": {d: p["dev"][d]["med"] for d in DEV}} for p in X["pages"] if any(p["dev"][d]["n"] for d in DEV)]
    return {"a": {"audit": A["audit"], "summary": A["summary"], "audited": A["audited"], "pages": brief(A)},
            "b": {"audit": B["audit"], "summary": B["summary"], "audited": B["audited"], "pages": brief(B)},
            "same_site": same, "noise": NOISE, "pages": rows,
            "only_a": [p["url"] for k, p in pa.items() if k not in pb],
            "only_b": [p["url"] for k, p in pb.items() if k not in pa], "issues": iss}


# ---------- CSV export ----------
def to_csv(rows, keys=None):
    keys = keys or list(dict.fromkeys(k for r in rows for k in r)) or ["url"]
    buf = io.StringIO()
    buf.write("\ufeff")  # byte-order mark: Excel then reads the file as UTF-8 (’, é, › show correctly)
    w = csv.DictWriter(buf, keys, extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue()


def field_cols(f):
    f = f or {}
    units = {"LCP": "_ms", "INP": "_ms", "CLS": "", "FCP": "_ms", "TTFB": "_ms"}
    return {"real_users": "yes" if f else "no data",
            **{f"real_{k}{units[k]}": (pi.roundv(k, f[k]["v"]) if k in f else None) for k in FIELD},
            "real_core_web_vitals": {True: "pass", False: "fail", None: "not enough data"}[f.get("passes")] if f else None}


def summary_csv(aid):
    d = audit_detail(aid)
    if not d:
        return ""
    au = d["audit"]
    wt = defaultdict(dict)
    for w in q("SELECT url, device, kind, bytes FROM weights WHERE audit=?", (aid,)):
        wt[(w["url"], w["device"])][w["kind"]] = round(w["bytes"] / 1024)
    probs = Counter((r["url"], r["device"]) for r in q("SELECT url, device FROM images WHERE audit=?", (aid,)))
    rows = []
    for p in d["pages"]:
        for dev in DEV:
            e = p["dev"][dev]
            m = e["med"]
            rows.append({"audit": aid, "site": au["host"], "url": p["url"], "section": p["section"],
                         "subsection": p["group"], "device": dev,
                         "state": p["state"], "audited_at": e["last"], "runs": e["n"], "cached_runs": e["cached"],
                         "error": (e["errors"] or [""])[0],
                         **{k: pi.roundv(k, m.get(k)) for k in COLS.values()},
                         "fcp_ms": pi.roundv("fcp", m.get("fcp")), "lcp_ms": pi.roundv("lcp", m.get("lcp")),
                         "tbt_ms": pi.roundv("tbt", m.get("tbt")), "cls": pi.roundv("cls", m.get("cls")),
                         "speed_index_ms": pi.roundv("si", m.get("si")), **field_cols(e["field"]),
                         **({"performance_rating": pi.rating("performance", m.get("performance"), dev, LAB_LIMITS),
                             "lcp_rating": pi.rating("lcp", m.get("lcp"), dev, LAB_LIMITS),
                             "tbt_rating": pi.rating("tbt", m.get("tbt"), dev, LAB_LIMITS),
                             "cls_rating": pi.rating("cls", m.get("cls"), dev, LAB_LIMITS),
                             "page_weight_kib": wt[(p["url"], dev)].get("total"),
                             "image_kib": wt[(p["url"], dev)].get("image"),
                             "image_problems": probs.get((p["url"], dev), 0)} if e["n"] else {})})
    for dev in DEV:
        o = d["summary"][dev]["origin"]
        if o:
            rows.append({"audit": aid, "site": au["host"], "url": f"{au['host']} (whole site, real users)",
                         "device": dev, **field_cols(o)})
    return to_csv(rows, SUMMARY_COLS)


SUMMARY_COLS = ["audit", "site", "url", "section", "subsection", "device", "state", "audited_at", "runs", "cached_runs",
                "error", "performance", "accessibility", "best_practices", "seo", "fcp_ms", "lcp_ms", "tbt_ms", "cls",
                "speed_index_ms", "real_users", "real_LCP_ms", "real_INP_ms", "real_CLS", "real_FCP_ms", "real_TTFB_ms",
                "real_core_web_vitals", "performance_rating", "lcp_rating", "tbt_rating", "cls_rating",
                "page_weight_kib", "image_kib", "image_problems"]


def images_csv(aid):
    """One row per page, device and image with a problem."""
    a_ = q("SELECT host, urls FROM audits WHERE id=?", (aid,), one=True)
    if not a_:
        return ""
    grp = groups(json.loads(a_["urls"] or "[]"))
    rows = []
    for r in q("SELECT * FROM images WHERE audit=? ORDER BY url, device, wasted DESC", (aid,)):
        tags = [t for t in (r["tags"] or "").split(",") if t]
        rows.append({"audit": aid, "site": a_["host"], "page": r["url"], "section": grp.get(r["url"], ("", ""))[0],
                     "subsection": grp.get(r["url"], ("", ""))[1], "device": r["device"], "image": r["image_url"],
                     "problems": "; ".join(pi.TAGS.get(t, t) for t in tags), "problem_codes": " ".join(tags),
                     "is_main_image": "yes" if r["is_lcp"] else "", "shown_size": f"{r['shown_w']}x{r['shown_h']}" if r["shown_w"] else "",
                     "file_size": f"{r['natural_w']}x{r['natural_h']}" if r["natural_w"] else "",
                     "file_kib": round(r["bytes"] / 1024) if r["bytes"] else None,
                     "wasted_kib": round(r["wasted"] / 1024) if r["wasted"] else 0,
                     "http_status": r["status"], "element": r["selector"]})
    return to_csv(rows, ["audit", "site", "page", "section", "subsection", "device", "image", "problems", "problem_codes",
                         "is_main_image", "shown_size", "file_size", "file_kib", "wasted_kib", "http_status", "element"])


def fixes_csv(aid):
    """Every issue across the site, one row per issue and device, biggest estimated time saving first."""
    d = insights(aid)
    if not d:
        return ""
    rows = [{"audit": aid, "site": d["audit"]["host"], "rank": n + 1, "issue": f["title"], "issue_id": f["audit_id"],
             "category": f["category"], "device": f["device"], "pages": f["pages"],
             "sections": "; ".join(f"{k} ({v})" for k, v in f["sections"].items()),
             "fix_once_sections": "; ".join(f["fix_once"]), "est_time_saved_ms_total": f["savings_ms_total"],
             "est_data_saved_kib_total": f["savings_kib_total"], "pages_list": " ".join(f["urls"])}
            for n, f in enumerate(d["fixes"])]
    return to_csv(rows, list(rows[0]) if rows else ["audit", "issue"])


def insights_csv(aid):
    a_ = q("SELECT host FROM audits WHERE id=?", (aid,), one=True)
    pr = page_rows(aid)
    return to_csv([{"audit": aid, "site": a_["host"] if a_ else "", "url": i["url"], "device": i["device"],
                    "category": i["category"], "group": i["grp"], "issue": i["title"], "issue_id": i["audit_id"],
                    "est_savings": i["savings"], "affects": i["affects"], "score": i["score"],
                    "flagged_in_runs": f"{i['runs']}/{pr.get(i['url'], {}).get(i['device'], {}).get('n', 0)}",
                    "savings_ms": pi.roundv("savings_ms", i["savings_ms"]),
                    "savings_kib": round(i["savings_bytes"] / 1024) if i["savings_bytes"] else None}
                   for i in issue_rows(aid)],
                  ["audit", "site", "url", "device", "category", "group", "issue", "issue_id", "est_savings",
                   "affects", "score", "flagged_in_runs", "savings_ms", "savings_kib"])


def write_csvs(aid):
    try:
        a_ = q("SELECT folder FROM audits WHERE id=?", (aid,), one=True)
        if a_ and a_["folder"] and (ROOT / a_["folder"]).is_dir():
            (ROOT / a_["folder"] / "summary.csv").write_text(summary_csv(aid), encoding="utf-8")
            (ROOT / a_["folder"] / "insights.csv").write_text(insights_csv(aid), encoding="utf-8")
            (ROOT / a_["folder"] / "images.csv").write_text(images_csv(aid), encoding="utf-8")
            (ROOT / a_["folder"] / "fixes.csv").write_text(fixes_csv(aid), encoding="utf-8")
    except Exception as e:
        print("couldn't write CSVs:", e)


# ---------- schedules ----------
# A schedule's rule (JSON in schedules.rule):
#   every: "daily" | "weekly" | "monthly" | "hours"
#   times: ["09:00", "17:00"]           daily / weekly / monthly: start at each of these local times
#   weekdays: [0..6]                    weekly: Monday = 0
#   month_mode: "date" | "nth"          monthly: on a day of the month, or on e.g. the first Monday
#   monthday: 1..31 or -1 (last day)    a day the month doesn't have means its last day (31 -> 30 Apr)
#   nth: 1..4 or -1 (last), nth_weekday: 0..6
#   hours: 1..168                       hours: every N hours from the last start
#   skip_busy: true                     skip a start while this site's previous audit is still queued or running
def clean_rule(d):
    d = d if isinstance(d, dict) else {}
    num = lambda k, lo, hi, dflt: max(lo, min(hi, int(d.get(k) if d.get(k) not in (None, "") else dflt)))
    times = sorted({f"{int(t.split(':')[0]):02d}:{t.split(':')[1]}" for t in map(str, d.get("times") or [])
                    if re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", t)})[:12] or ["09:00"]
    wds = sorted({int(w) for w in d.get("weekdays") or [] if str(w).lstrip("-").isdigit() and 0 <= int(w) <= 6}) or [0]
    md = int(d.get("monthday") or 1)
    nth = int(d.get("nth") or 1)
    return {"every": d.get("every") if d.get("every") in ("daily", "weekly", "monthly", "hours") else "daily",
            "times": times, "weekdays": wds, "month_mode": "nth" if d.get("month_mode") == "nth" else "date",
            "monthday": md if md == -1 or 1 <= md <= 31 else 1, "nth": nth if nth in (1, 2, 3, 4, -1) else 1,
            "nth_weekday": num("nth_weekday", 0, 6, 0), "hours": num("hours", 1, 168, 24),
            "skip_busy": bool(d.get("skip_busy", True))}


def rule_of(s):
    try:
        r = json.loads(s.get("rule") or "null")
    except ValueError:
        r = None
    if not isinstance(r, dict):  # schedules saved by the first version: every/at/weekday/hours columns
        r = {"every": s.get("every"), "times": [s.get("at") or "09:00"], "weekdays": [s.get("weekday") or 0],
             "hours": s.get("hours")}
    return clean_rule(r)


def day_matches(r, d):
    if r["every"] == "weekly":
        return d.weekday() in r["weekdays"]
    if r["every"] == "monthly":
        last = calendar.monthrange(d.year, d.month)[1]
        if r["month_mode"] == "nth":
            return d.weekday() == r["nth_weekday"] and (d.day + 7 > last if r["nth"] == -1 else (d.day - 1) // 7 + 1 == r["nth"])
        return d.day == (last if r["monthday"] == -1 else min(r["monthday"], last))
    return True


def compute_next(r, base=None):
    """Next start after base, as an aware local datetime (DST-safe: walks local calendar days)."""
    base = (base or datetime.now().astimezone()).astimezone().replace(tzinfo=None)
    if r["every"] == "hours":
        return (base + timedelta(hours=r["hours"])).astimezone()
    for i in range(0, 800):
        d = base.date() + timedelta(days=i)
        if day_matches(r, d):
            for t in r["times"]:
                cand = datetime.combine(d, dtime(*map(int, t.split(":"))))
                if cand > base:
                    return cand.astimezone()
    return None


def upcoming(r, n=5, base=None):
    out, t = [], base
    for _ in range(n):
        t = compute_next(r, t)
        if t is None:
            break
        out.append(now_iso(t.timestamp()))
    return out


def fire_schedule(s):
    """Re-read the site's pages (so new ones get flagged), then audit the saved page list."""
    r = rule_of(s)
    busy = q("SELECT id FROM audits WHERE host=? AND status IN ('queued','running')", (s["host"],), one=True)
    if busy and r["skip_busy"]:
        x("UPDATE schedules SET note=? WHERE id=?",
          (f"Skipped the {datetime.now().strftime('%d %b %H:%M')} start: audit {busy['id']} of this site was still "
           "running", s["id"]))
        bump()
        return
    note = ""
    site = (q("SELECT root FROM sites WHERE host=?", (s["host"],), one=True) or {}).get("root") or s["host"]
    try:
        root, host, pages, _ = discover(site, follow=True)
        save_discovery(root, host, pages)
    except Exception as e:
        note = f"couldn't re-read the site's pages: {e}"
        host = s["host"]
    sp = site_pages(host) or {"pages": [], "runs": s["runs"]}
    urls = [p["url"] for p in sp["pages"] if p["selected"]] + sp.get("extra", [])
    if not urls:
        x("UPDATE schedules SET note=? WHERE id=?", (note or "no pages to audit", s["id"]))
        return
    aid = queue_audit(host, urls, s["runs"] or sp["runs"], "schedule", len(sp["pages"]), s["id"])
    x("UPDATE schedules SET last_audit=?, note=? WHERE id=?", (aid, note, s["id"]))


def scheduler():
    while True:
        try:
            for s in q("SELECT * FROM schedules WHERE enabled=1"):
                if s["next_run"] and s["next_run"] <= now_iso():
                    nxt = compute_next(rule_of(s))
                    x("UPDATE schedules SET last_run=?, next_run=? WHERE id=?",
                      (now_iso(), now_iso(nxt.timestamp()) if nxt else None, s["id"]))
                    threading.Thread(target=fire_schedule, args=(s,), daemon=True).start()
                    bump()
        except Exception as e:
            print("scheduler:", e)
        time.sleep(20)


def schedules_list():
    out = []
    for s in q("SELECT * FROM schedules ORDER BY id"):
        r = rule_of(s)
        out.append({**{k: s[k] for k in ("id", "host", "name", "runs", "enabled", "last_run", "next_run",
                                         "last_audit", "note")}, "rule": r,
                    "upcoming": upcoming(r, 3) if s["enabled"] else []})
    return out


def save_schedule(d):
    r = clean_rule(d.get("rule") if isinstance(d.get("rule"), dict) else d)
    runs = max(1, min(5, int(d.get("runs") or 2)))
    enabled = 1 if d.get("enabled", True) else 0
    name = str(d.get("name") or "").strip()[:60]
    nxt = compute_next(r)
    nxt = now_iso(nxt.timestamp()) if nxt else None
    if d.get("id"):
        x("UPDATE schedules SET every=?, rule=?, name=?, runs=?, enabled=?, next_run=?, note=NULL WHERE id=?",
          (r["every"], json.dumps(r), name, runs, enabled, nxt, int(d["id"])))
    else:
        if not q("SELECT host FROM sites WHERE host=?", (str(d.get("host", "")),), one=True):
            raise ValueError("save the site's page list first")
        x("INSERT INTO schedules(host, every, rule, name, runs, enabled, next_run) VALUES(?,?,?,?,?,?,?)",
          (str(d["host"]), r["every"], json.dumps(r), name, runs, enabled, nxt))
    bump()


# ---------- older runs (psi_reports/<timestamp>/ folders from the previous version) ----------
def import_legacy():
    known = {r["folder"] for r in q("SELECT folder FROM audits WHERE folder IS NOT NULL")}
    for d in sorted(p for p in ROOT.iterdir() if p.is_dir() and p.name not in known):
        reps = sorted(d.glob("*.report.json"))
        if not reps or not re.fullmatch(r"\d{8}_\d{6}", d.name):
            continue
        try:
            loaded = []
            for f in reps:
                m = re.search(r"_(desktop|mobile)_(\d+)\.report\.json$", f.name)
                if not m:
                    continue
                lr = json.loads(f.read_text(encoding="utf-8"))
                loaded.append((norm(lr.get("requestedUrl") or lr.get("finalUrl")), m[1], int(m[2]), lr, f))
            if not loaded:
                continue
            urls = list(dict.fromkeys(u for u, *_ in loaded))
            host = urlparse(urls[0]).netloc
            started = datetime.strptime(d.name, "%Y%m%d_%H%M%S").astimezone().timestamp()
            fts = sorted(lr.get("fetchTime", "") for *_, lr, _ in loaded)
            aid = x("INSERT INTO audits(host, root, created, started, finished, status, trigger, runs, urls, site_pages,"
                    " folder, note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (host, f"https://{host}/", now_iso(started), now_iso(started),
                     fts[-1][:19] + "Z" if fts and fts[-1] else None, "done", "imported",
                     max(n for _, _, n, *_ in loaded), json.dumps(urls), None, d.name,
                     "Imported from an earlier version of this tool"))
            seen = defaultdict(set)
            for u, dev, n, lr, f in sorted(loaded, key=lambda v: (v[0], v[1], v[2])):
                try:
                    row, iss, ft = parse_lhr(lr)
                except ValueError as e:
                    x("INSERT INTO results(audit, url, device, run_no, at, error) VALUES(?,?,?,?,?,?)",
                      (aid, u, dev, n, ft if (ft := lr.get("fetchTime")) else None, str(e)))
                    continue
                dup = ft in seen[(u, dev)]
                seen[(u, dev)].add(ft)
                x(f"INSERT INTO results(audit, url, device, run_no, at, fetch_time, cached, report, {', '.join(NUM)}) "
                  f"VALUES(?,?,?,?,?,?,?,?,{','.join('?' * len(NUM))})",
                  (aid, u, dev, n, (ft or "")[:19] + "Z", ft, int(dup), f"{d.name}/{f.name}", *[row.get(k) for k in NUM]))
                if not dup:
                    xmany("INSERT INTO issues(audit, url, device, run_no, audit_id, title, category, grp, savings, "
                          "affects, score, savings_ms, savings_bytes) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          [(aid, u, dev, n, i["id"], i["title"], i["category"], i["group"], i["savings"],
                            i["affects"], i["score"], i["savings_ms"], i["savings_bytes"]) for i in iss])
            with open(d / "summary.csv", newline="", encoding="utf-8-sig") as fh:
                for r in csv.DictReader(fh):
                    cats = {k: {"v": float(r[f"real_{k}"]), "cat": field_cat(k, float(r[f"real_{k}"]))}
                            for k in FIELD if r.get(f"real_{k}")}
                    f = field_of(None, cats) if cats else None
                    if not f:
                        continue
                    whole = "whole site" in r["url"]
                    vals = [f.get(k, {}).get("v") for k in FIELD] + [f.get(k, {}).get("cat") for k in FIELD]
                    x("INSERT OR REPLACE INTO field VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (aid, "" if whole else norm(r["url"]), r["device"], "origin" if whole else "page", *vals,
                       None if f["passes"] is None else int(f["passes"])))
            print(f"imported older run {d.name}: {len(urls)} pages")
        except Exception as e:
            print(f"couldn't import {d.name}: {e}")
    bump()


# ---------- HTTP ----------
def state():
    with lock:
        cur = None
        if eng["audit"] is not None:
            au = q("SELECT * FROM audits WHERE id=?", (eng["audit"],), one=True)
            left = len(eng["tasks"]) + len(eng["inflight"])
            avg = st.mean(eng["times"]) if eng["times"] else 35.0
            par = max(1, min(settings["workers"], left))
            cur = {**audit_meta(au), "done": eng["done"], "failed": eng["failed"], "cached": eng["cached"],
                   "total": eng["total"], "left": left, "avg_task_s": round(avg, 1),
                   "eta_s": round(left * avg / par), "stopping": eng["stopping"],
                   "waiting_cache": sum(1 for t in eng["tasks"] if t["nb"] > time.time()),
                   "running": [{"url": t["url"], "device": t["dev"], "run": t["run"]} for t in eng["inflight"].values()]}
        queued = [audit_meta(r) for r in q("SELECT * FROM audits WHERE status='queued' ORDER BY id")]
        nxt = q("SELECT host, next_run FROM schedules WHERE enabled=1 ORDER BY next_run LIMIT 1", one=True)
        return {"now": now_iso(), "version": ver["n"], "has_key": bool(settings["key"]), "workers": settings["workers"],
                "keep_shots": settings["keep_shots"],
                "paused": eng["paused"], "throttle": throttle["msg"] if throttle["until"] > time.time() else "",
                "throttle_until": now_iso(throttle["until"]) if throttle["until"] > time.time() else None,
                "discovery": discovery, "current": cur, "queued": queued, "next_schedule": nxt}


def audits_list():
    rows = q("SELECT * FROM audits WHERE status != 'cancelled' ORDER BY id DESC")
    stats = {(r["audit"], r["device"]): r for r in q(
        "SELECT audit, device, COUNT(DISTINCT url) pages, AVG(performance) perf, AVG(accessibility) a11y, "
        "AVG(best_practices) bp, AVG(seo) seo FROM results WHERE error IS NULL AND cached=0 GROUP BY audit, device")}
    names = {s["id"]: s["name"] or "" for s in q("SELECT id, name FROM schedules")}
    comp = {r["host"]: r["name"] for r in q("SELECT s.host, c.name FROM sites s JOIN companies c ON c.id = s.company")}
    out = []
    for r in rows:
        m = audit_meta(r)
        m["note"] = r["note"]
        m["schedule_name"] = names.get(r["schedule"]) if r["schedule"] else None
        m["company"] = comp.get(r["host"])
        m["devices"] = {d: {k: (round(v) if isinstance(v, float) else v) for k, v in stats[(r["id"], d)].items()
                            if k not in ("audit", "device")} if (r["id"], d) in stats else None for d in DEV}
        out.append(m)
    return out


def render_report(rel):
    f = (ROOT / rel).resolve()
    if ROOT not in f.parents or not f.is_file() or not (f.name.endswith(".json") or f.name.endswith(".json.gz")):
        return None
    data = gzip.decompress(f.read_bytes()).decode("utf-8") if f.name.endswith(".gz") else f.read_text(encoding="utf-8")
    if not TEMPLATE:
        return data.encode(), "application/json"
    return TEMPLATE.replace("%%LIGHTHOUSE_JSON%%", data.replace("<", "\\u003c"), 1).encode(), "text/html; charset=utf-8"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *x_):
        pass

    def send(self, body, ctype="application/json", code=200, extra=None):
        b = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)

    def j(self, obj, code=200):
        self.send(json.dumps(obj), code=code)

    def allowed(self):  # blocks DNS-rebinding: only answer requests addressed to this local server
        return self.headers.get("Host", "") in (f"127.0.0.1:{a.port}", f"localhost:{a.port}")

    def do_GET(self):
        if not self.allowed():
            return self.send("forbidden", "text/plain", 403)
        u = urlparse(self.path)
        qs = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        p = u.path
        try:
            if p == "/":
                return self.send(DASH.read_bytes() if DASH.is_file() else b"dashboard.html is missing",
                                 "text/html; charset=utf-8")
            if p == "/api/state":
                return self.j(state())
            if p == "/api/audits":
                return self.j(audits_list())
            if m := re.fullmatch(r"/api/audit/(\d+)", p):
                d = audit_detail(int(m[1]))
                return self.j(d) if d else self.j({"error": "no such audit"}, 404)
            if p == "/api/insights":
                d = insights(int(qs["audit"]))
                return self.j(d) if d else self.j({"error": "no such audit"}, 404)
            if p == "/api/shot":
                img = screenshot(int(qs["audit"]), qs["url"], qs.get("device", "mobile"), qs.get("full") == "1")
                if not img:
                    return self.send("no screenshot", "text/plain", 404)
                return self.send(img[0], img[1])
            if p == "/api/page":
                return self.j(page_detail(int(qs["audit"]), qs["url"]))
            if p == "/api/compare":
                d = compare(int(qs["a"]), int(qs["b"]))
                return self.j(d) if d else self.j({"error": "pick two audits"}, 404)
            if p == "/api/companies":
                return self.j(companies_list())
            if p == "/api/sites":
                cn = {c["id"]: c["name"] for c in q("SELECT id, name FROM companies")}
                return self.j([{"host": s["host"], "root": s["root"], "saved_at": s["saved_at"], "runs": s["runs"],
                                "company": cn.get(s["company"]), "company_id": s["company"] if s["company"] in cn else None,
                                "discovered_at": s["discovered_at"], "found": len(json.loads(s["discovered"] or "[]")),
                                "selected": len(json.loads(s["selected"])) if s["selected"] else None}
                               for s in q("SELECT * FROM sites ORDER BY host")])
            if p == "/api/pages":
                d = site_pages(qs.get("host", ""))
                return self.j(d) if d else self.j({"error": "find the site's pages first"}, 404)
            if p == "/api/schedules":
                return self.j(schedules_list())
            if m := re.fullmatch(r"/export/(\d+)/(summary|insights|images|fixes)\.csv", p):
                body = {"summary": summary_csv, "insights": insights_csv, "images": images_csv,
                        "fixes": fixes_csv}[m[2]](int(m[1]))
                return self.send(body, "text/csv; charset=utf-8",
                                 extra={"Content-Disposition": f'attachment; filename="audit{m[1]}_{m[2]}.csv"'})
            if p.startswith("/r/"):
                r = render_report(urllib.parse.unquote(p[3:]))
                return self.send(*r) if r else self.send("not found", "text/plain", 404)
            self.send("not found", "text/plain", 404)
        except (KeyError, ValueError) as e:
            self.j({"error": f"bad request: {e}"}, 400)

    def do_POST(self):
        # JSON content-type check blocks other websites from posting to this local server
        if not self.allowed() or self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            return self.send("bad request", "text/plain", 400)
        try:
            d = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            p = self.path
            if str(d.get("key", "")).strip():
                settings["key"] = str(d["key"]).strip()
                cfg["key"] = settings["key"]
                save_config(cfg)
            if p == "/api/key":
                return self.j({"has_key": bool(settings["key"])})
            if p == "/api/screenshots":
                settings["keep_shots"] = cfg["keep_shots"] = bool(d.get("keep"))
                save_config(cfg)
                if not settings["keep_shots"]:
                    threading.Thread(target=strip_saved_shots, daemon=True).start()
                return self.j({"keep_shots": settings["keep_shots"]})
            if p == "/api/workers":
                settings["workers"] = max(1, min(8, int(d["workers"])))
                cfg["workers"] = settings["workers"]
                save_config(cfg)
                with cond:
                    cond.notify_all()
                return self.j({"workers": settings["workers"]})
            if p == "/api/discover":
                cid = company_id(d["company"]) if str(d.get("company") or "").strip() else None
                if not enqueue_discovery(str(d["site"]), bool(d.get("follow", True)), cid, "new"):
                    return self.j({"error": "that site is already waiting to be read"}, 409)
                return self.j({"ok": True, "waiting": len(disc_q)})
            if p == "/api/site/manual":
                cid = company_id(d["company"]) if str(d.get("company") or "").strip() else None
                r = add_manual(d.get("text", ""), cid)
                return self.j({"sites": r} if r else {"error": "no page addresses found: each must start with https://"}, 200 if r else 400)
            if p == "/api/companies/add":
                return self.j(add_companies(d.get("text", ""), bool(d.get("follow", True))))
            if p == "/api/company/rename":
                name = re.sub(r"\s+", " ", str(d.get("name", ""))).strip()[:80]
                if not name:
                    return self.j({"error": "enter a name"}, 400)
                other = q("SELECT id FROM companies WHERE name=? COLLATE NOCASE", (name,), one=True)
                if other and other["id"] != int(d["id"]):
                    return self.j({"error": f"there is already a company called {name}"}, 409)
                x("UPDATE companies SET name=? WHERE id=?", (name, int(d["id"])))
                bump()
                return self.j({"ok": True})
            if p == "/api/company/delete":  # only removes the grouping; sites, page lists and audits stay
                x("UPDATE sites SET company=NULL WHERE company=?", (int(d["id"]),))
                x("DELETE FROM companies WHERE id=?", (int(d["id"]),))
                bump()
                return self.j({"ok": True})
            if p == "/api/company/clear-problems":
                x("UPDATE companies SET problems=NULL WHERE id=?", (int(d["id"]),))
                bump()
                return self.j({"ok": True})
            if p == "/api/site/company":
                c = d.get("company")
                cid = int(c) if str(c).isdigit() else company_id(c) if c else None
                x("UPDATE sites SET company=? WHERE host=?", (cid, str(d["host"])))
                bump()
                return self.j({"ok": True, "company": cid})
            if p == "/api/site/delete":  # removes the saved site and its schedules; its audits stay in History
                x("DELETE FROM schedules WHERE host=?", (str(d["host"]),))
                x("DELETE FROM sites WHERE host=?", (str(d["host"]),))
                bump()
                return self.j({"ok": True})
            if p == "/api/site/audit":
                return self.j({"audit": queue_saved(str(d["host"]))})
            if p == "/api/company/audit":
                ids, errs = [], []
                for s_ in q("SELECT host FROM sites WHERE company=? ORDER BY host", (int(d["id"]),)):
                    try:
                        ids.append(queue_saved(s_["host"]))
                    except ValueError as e:
                        errs.append(str(e))
                return self.j({"audits": ids, "skipped": errs})
            if p in ("/api/pagelist", "/api/start"):
                host = str(d["host"])
                urls = [norm(u) for u in d.get("urls", []) if str(u).lower().startswith(("http://", "https://"))]
                urls = list(dict.fromkeys(urls))
                runs = max(1, min(5, int(d.get("runs", 2))))
                if not q("SELECT host FROM sites WHERE host=?", (host,), one=True):
                    x("INSERT INTO sites(host, root) VALUES(?,?)", (host, f"https://{host}/"))
                x("UPDATE sites SET selected=?, runs=?, saved_at=? WHERE host=?", (json.dumps(urls), runs, now_iso(), host))
                if p == "/api/start":
                    if not urls:
                        return self.j({"error": "select at least one page"}, 400)
                    return self.j({"audit": queue_audit(host, urls, runs)})
                return self.j({"saved": len(urls)})
            if p in ("/api/pause", "/api/resume", "/api/stop", "/api/cancel", "/api/continue"):
                control(p.rsplit("/", 1)[1], d.get("id"))
                return self.j({"ok": True})
            if p == "/api/delete":
                aid = int(d["id"])
                if eng["audit"] == aid:
                    return self.j({"error": "stop this audit before deleting it"}, 409)
                au = q("SELECT folder FROM audits WHERE id=?", (aid,), one=True)
                for t in ("results", "field", "issues", "images", "weights"):
                    x(f"DELETE FROM {t} WHERE audit=?", (aid,))
                if au and au["folder"]:
                    x("DELETE FROM backfilled WHERE report LIKE ?", (au["folder"] + "/%",))
                    for k in [k for k in list(_shots) if k[0].startswith(au["folder"] + "/")]:
                        _shots.pop(k, None)
                x("DELETE FROM audits WHERE id=?", (aid,))
                if au and au["folder"]:
                    folder = (ROOT / au["folder"]).resolve()
                    if ROOT in folder.parents and folder.is_dir():
                        import shutil
                        shutil.rmtree(folder, ignore_errors=True)
                bump()
                return self.j({"ok": True})
            if p == "/api/schedule":
                save_schedule(d)
                return self.j({"ok": True})
            if p == "/api/schedule/preview":
                r = clean_rule(d.get("rule") or d)
                return self.j({"rule": r, "upcoming": upcoming(r, 6)})
            if p == "/api/schedule/delete":
                x("DELETE FROM schedules WHERE id=?", (int(d["id"]),))
                return self.j({"ok": True})
            if p == "/api/schedule/run":
                s = q("SELECT * FROM schedules WHERE id=?", (int(d["id"]),), one=True)
                if s:
                    x("UPDATE schedules SET last_run=? WHERE id=?", (now_iso(), s["id"]))
                    threading.Thread(target=fire_schedule, args=(s,), daemon=True).start()
                return self.j({"ok": bool(s)})
            self.send("not found", "text/plain", 404)
        except (KeyError, ValueError, TypeError) as e:
            self.j({"error": f"bad request: {e}"}, 400)


def main():
    # an audit that was running when the app last closed can be continued from the History tab
    x("UPDATE audits SET status='interrupted' WHERE status='running'")
    threading.Thread(target=import_legacy, daemon=True).start()
    for i in range(8):  # idle threads beyond settings["workers"] just wait; changing workers needs no restart
        threading.Thread(target=worker, args=(i,), daemon=True).start()
    threading.Thread(target=scheduler, daemon=True).start()
    threading.Thread(target=discovery_worker, daemon=True).start()
    threading.Thread(target=after_start, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    srv.daemon_threads = True
    url = f"http://127.0.0.1:{a.port}"
    print(f"Dashboard: {url}   (data in {ROOT})   Ctrl-C to stop")
    if not a.no_open:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
