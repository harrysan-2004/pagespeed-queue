"""Image checks, page weight, fix ranking and CSV helpers for the PageSpeed queue (stdlib only).

Everything here works on plain dicts (a Lighthouse result, or rows from the database), so it can be tested
without the server. psi_ui.py stores what extract() returns and builds the Insights tab from the rest.
"""
import re
from collections import defaultdict
from urllib.parse import urljoin

# Image problem tags, in the order the dashboard lists them. Plain-English names for CSVs and the UI.
TAGS = {
    "broken": "Broken (doesn't load)",
    "stretched": "Stretched or squashed",
    "low_res": "Too low resolution (blurry)",
    "unsized": "No width/height set (page jumps)",
    "too_big": "Bigger than shown",
    "old_format": "Old format or weak compression",
    "animated": "Animated GIF (use video)",
    "no_alt": "No alt text",
    "lcp_lazy": "Main image is lazy-loaded",
    "lcp_late": "Main image found late",
    "lcp_no_priority": "Main image not prioritised",
}
LCP_CHECKS = {"eagerlyLoaded": "lcp_lazy", "requestDiscoverable": "lcp_late", "priorityHinted": "lcp_no_priority"}

_SIZE = re.compile(r"\((\d+)\s*x\s*(\d+)\)")
_SRC = re.compile(r"""\ssrc=["']([^"']+)["']""", re.I)


def _items(audits, key):
    a = audits.get(key) or {}
    return (a.get("details") or {}).get("items") or []


def _wh(text):
    """'56 x 70' -> (56, 70); anything else -> (None, None)."""
    m = re.match(r"\s*(\d+(?:\.\d+)?)\s*x\s*(\d+(?:\.\d+)?)", str(text or ""))
    return (round(float(m[1])), round(float(m[2]))) if m else (None, None)


def _src(snippet, page_url):
    m = _SRC.search(snippet or "")
    return urljoin(page_url, m[1]) if m and not m[1].startswith("data:") else None


def extract(lr, page_url):
    """Images (merged by URL, with problem tags), page weight by resource type, and the LCP image checks."""
    audits = (lr or {}).get("audits") or {}
    imgs = {}

    def get(url, nd=None):
        im = imgs.get(url)
        if im is None:
            im = imgs[url] = {"image_url": url, "tags": [], "shown_w": None, "shown_h": None, "natural_w": None,
                              "natural_h": None, "bytes": None, "wasted": 0, "is_lcp": False, "selector": None,
                              "snippet": None, "rect": None, "status": None}
        nd = nd or {}
        if nd.get("boundingRect") and not im["rect"]:
            r = nd["boundingRect"]
            im["rect"] = {k: r.get(k) for k in ("top", "left", "width", "height")}
            im["shown_w"] = im["shown_w"] or round(r.get("width") or 0) or None
            im["shown_h"] = im["shown_h"] or round(r.get("height") or 0) or None
        im["selector"] = im["selector"] or nd.get("selector")
        im["snippet"] = im["snippet"] or (nd.get("snippet") or "")[:300] or None
        return im

    def tag(im, t):
        if t not in im["tags"]:
            im["tags"].append(t)

    for r in _items(audits, "network-requests"):
        if r.get("resourceType") == "Image" and (r.get("statusCode") or 0) >= 400:
            im = get(r["url"])
            im["status"] = r["statusCode"]
            tag(im, "broken")
    for it in _items(audits, "image-delivery-insight"):
        if not it.get("url"):
            continue
        im = get(it["url"], it.get("node"))
        im["bytes"] = it.get("totalBytes") or im["bytes"]
        im["wasted"] = max(im["wasted"], it.get("wastedBytes") or 0)
        for s in (it.get("subItems") or {}).get("items") or []:
            reason = s.get("reason") or ""
            if "larger than it needs to be" in reason:
                tag(im, "too_big")
                sizes = _SIZE.findall(reason)
                if sizes:
                    im["natural_w"], im["natural_h"] = int(sizes[0][0]), int(sizes[0][1])
                if len(sizes) > 1:
                    im["shown_w"], im["shown_h"] = int(sizes[1][0]), int(sizes[1][1])
            elif "animated" in reason.lower() or "video" in reason.lower():
                tag(im, "animated")
            elif "format" in reason or "compression" in reason:
                tag(im, "old_format")
    for it in _items(audits, "image-aspect-ratio"):
        if it.get("url"):
            tag(get(it["url"], it.get("node")), "stretched")
    for it in _items(audits, "image-size-responsive"):
        if it.get("url"):
            im = get(it["url"], it.get("node"))
            tag(im, "low_res")
            im["natural_w"], im["natural_h"] = _wh(it.get("actualSize")) if im["natural_w"] is None else (im["natural_w"], im["natural_h"])
    for it in _items(audits, "unsized-images"):
        if it.get("url"):
            tag(get(it["url"], it.get("node")), "unsized")
    for it in _items(audits, "image-alt"):
        nd = it.get("node") or {}
        url = it.get("url") or _src(nd.get("snippet"), page_url) or nd.get("selector")
        if url:
            tag(get(url, nd), "no_alt")

    lcp = None
    li = _items(audits, "lcp-discovery-insight")
    check = next((i for i in li if i.get("type") == "checklist"), None)
    nd = next((i for i in li if i.get("type") == "node" or i.get("snippet")), None)
    if check or nd:
        checks = {k: bool((v or {}).get("value")) for k, v in ((check or {}).get("items") or {}).items()}
        lcp = {"selector": (nd or {}).get("selector"), "snippet": ((nd or {}).get("snippet") or "")[:300] or None,
               "checks": checks}
        url = _src((nd or {}).get("snippet"), page_url)
        match = next((im for im in imgs.values() if nd and nd.get("selector") and im["selector"] == nd.get("selector")),
                     None) or (imgs.get(url) if url else None) or (get(url, nd) if url else None)
        if match:
            match["is_lcp"] = True
            for k, t in LCP_CHECKS.items():
                if k in checks and not checks[k]:
                    tag(match, t)

    weights = [{"kind": r.get("resourceType"), "bytes": r.get("transferSize") or 0, "requests": r.get("requestCount") or 0}
               for r in _items(audits, "resource-summary") if r.get("resourceType")]
    return {"images": list(imgs.values()), "weights": weights, "lcp": lcp}


def savings_of(audit):
    """(estimated ms saved, bytes saved) for one Lighthouse audit, or None where it doesn't say."""
    det = audit.get("details") or {}
    ms = det.get("overallSavingsMs")
    if ms is None:
        vals = [v for k, v in (audit.get("metricSavings") or {}).items() if k != "CLS" and isinstance(v, (int, float))]
        ms = max(vals) if vals else None
    by = det.get("overallSavingsBytes")
    if by is None:
        w = [i.get("wastedBytes") for i in det.get("items") or [] if isinstance(i, dict) and isinstance(i.get("wastedBytes"), (int, float))]
        by = sum(w) if w else None
    return (ms if ms else None), (round(by) if by else None)


# ---------- site-wide aggregation ----------
def rank_fixes(rows, section_of, audited, share=0.8, min_pages=3):
    """One entry per (issue, device) across all pages, biggest estimated time saving first.

    rows: issue rows {url, device, audit_id, title, category, savings_ms, savings_bytes}
    section_of: {url: section name}; audited: {section: pages audited in it}
    'fix_once' lists sections with min_pages+ audited pages where share+ of them have the issue: usually one
    shared template or component, so fixing it once fixes them all."""
    acc = {}
    for r in rows:
        k = (r["audit_id"], r["device"])
        e = acc.get(k)
        if e is None:
            e = acc[k] = {"audit_id": r["audit_id"], "device": r["device"], "title": r["title"],
                          "category": r["category"], "urls": set(), "savings_ms_total": 0, "savings_bytes_total": 0}
        if r["url"] in e["urls"]:
            continue
        e["urls"].add(r["url"])
        e["savings_ms_total"] += r.get("savings_ms") or 0
        e["savings_bytes_total"] += r.get("savings_bytes") or 0
    out = []
    for e in acc.values():
        secs = defaultdict(int)
        for u in e["urls"]:
            secs[section_of.get(u, "Main pages")] += 1
        e["sections"] = dict(sorted(secs.items(), key=lambda kv: -kv[1]))
        e["fix_once"] = [s for s, n in e["sections"].items()
                         if audited.get(s, 0) >= min_pages and n / audited[s] >= share]
        e["pages"] = len(e["urls"])
        e["urls"] = sorted(e["urls"])
        e["savings_ms_total"] = round(e["savings_ms_total"])
        e["savings_kib_total"] = round(e.pop("savings_bytes_total") / 1024)
        out.append(e)
    return sorted(out, key=lambda e: (-e["savings_ms_total"], -e["pages"], -e["savings_kib_total"], e["title"]))


def group_images(rows):
    """Images deduplicated by URL across pages (broken first, then by bytes wasted x pages using it)."""
    import json
    acc = {}
    for r in rows:
        e = acc.get(r["image_url"])
        if e is None:
            e = acc[r["image_url"]] = {"image_url": r["image_url"], "tags": [], "wasted": 0, "bytes": None,
                                       "shown_w": None, "shown_h": None, "natural_w": None, "natural_h": None,
                                       "status": None, "is_lcp": False, "pages": [], "devices": set(), "shot": None}
        for t in (r.get("tags") or "").split(","):
            if t and t not in e["tags"]:
                e["tags"].append(t)
        e["wasted"] = max(e["wasted"], r.get("wasted") or 0)
        for k in ("bytes", "shown_w", "shown_h", "natural_w", "natural_h", "status"):
            if r.get(k) is not None and e[k] is None:
                e[k] = r[k]
        e["is_lcp"] = e["is_lcp"] or bool(r.get("is_lcp"))
        if r["url"] not in e["pages"]:
            e["pages"].append(r["url"])
        e["devices"].add(r["device"])
        rect = json.loads(r["rect"]) if r.get("rect") else None
        if e["shot"] is None or (rect and not e["shot"]["rect"]):
            e["shot"] = {"url": r["url"], "device": r["device"], "rect": rect}
    out = list(acc.values())
    for e in out:
        e["devices"] = sorted(e["devices"])
        e["tags"].sort(key=lambda t: list(TAGS).index(t) if t in TAGS else 99)
    return sorted(out, key=lambda e: ("broken" not in e["tags"], -(e["wasted"] * len(e["pages"])), e["image_url"]))


# ---------- CSV helpers ----------
SCORES = ("performance", "accessibility", "best_practices", "seo")


def rating(key, v, dev, limits):
    """'good' / 'needs work' / 'poor' by Lighthouse's limits for the device ('' when unknown)."""
    if v is None:
        return ""
    if key in SCORES:
        return "good" if v >= 90 else "needs work" if v >= 50 else "poor"
    lim = (limits.get(dev) or {}).get(key)
    if not lim:
        return ""
    return "good" if v <= lim[0] else "needs work" if v <= lim[1] else "poor"


def roundv(key, v):
    """Readable numbers: whole ms and scores, CLS to 3 decimals."""
    if v is None or v == "":
        return None
    if "cls" in key.lower():
        return round(float(v), 3)
    if key in SCORES or key.endswith("_ms") or key in ("fcp", "lcp", "tbt", "si"):
        return int(round(float(v)))
    return round(float(v), 2)


SHOT_AUDITS = ("final-screenshot", "screenshot-thumbnails")


def strip_screenshots(lr):
    """A copy of a Lighthouse result without its page pictures (about 90% of a saved report's size).
    Scores, metrics, issues and the image checks don't use them."""
    out = {k: v for k, v in lr.items() if k != "fullPageScreenshot"}
    out["audits"] = dict(lr.get("audits") or {})
    for k in SHOT_AUDITS:
        if k in out["audits"]:
            out["audits"][k] = {a: v for a, v in out["audits"][k].items() if a != "details"}
    return out


def has_screenshots(lr):
    return "fullPageScreenshot" in lr or any("details" in ((lr.get("audits") or {}).get(k) or {}) for k in SHOT_AUDITS)
