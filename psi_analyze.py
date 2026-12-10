#!/usr/bin/env python3
"""Clean the PageSpeed queue history and build a comparison report with charts.

    python3 psi_analyze.py                   latest audit of every site side by side, plus each site's
                                             latest-vs-previous comparison and trend over time
    python3 psi_analyze.py --site HOST       one site: its latest two audits and its trend
    python3 psi_analyze.py --audits 4 9      exactly these audits (the first is the baseline)
    python3 psi_analyze.py --list            list audits in the history

Reads psi_reports/psi.db (written by psi_ui.py). Writes psi_reports/analysis/<time>/ with:
    report.html      one self-contained page (charts embedded), suitable for emailing
    pages_clean.csv  one row per audit, page and device: median of the real runs
    issues_clean.csv one row per audit, page, device and failing Lighthouse audit
    audits.csv       one row per audit with site-level figures
    charts/*.png     every chart as a separate image
Needs pandas and matplotlib:  python3 -m pip install --user pandas matplotlib"""
import argparse, base64, html, io, json, sqlite3, sys
from datetime import datetime, timezone
from pathlib import Path

try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.ticker import PercentFormatter
    import numpy as np
    import pandas as pd
except ImportError as e:
    sys.exit(f"{e.name} is missing. Install it with:  python3 -m pip install --user pandas matplotlib")

HERE = Path(__file__).resolve().parent
CATS = {"performance": "Performance", "accessibility": "Accessibility", "best_practices": "Best practices", "seo": "SEO"}
NOISE = 5  # score points; smaller changes are normal Lighthouse run-to-run variance
# Lighthouse metric limits per device (same as psi_ui.py): good at or under the first, poor over the second
LIMITS = {"mobile": {"fcp": (1800, 3000), "lcp": (2500, 4000), "tbt": (200, 600), "cls": (0.1, 0.25), "si": (3387, 5800)},
          "desktop": {"fcp": (934, 1600), "lcp": (1200, 2400), "tbt": (150, 350), "cls": (0.1, 0.25), "si": (1311, 2300)}}
LAB = {"lcp": "LCP", "tbt": "TBT", "cls": "CLS"}  # the lab Core Web Vitals charted

# palette: categorical slots in fixed order (validated adjacent-pair CVD-safe), status colours reserved for ratings
SERIES = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
GOOD, WARN, BAD = "#0aac23", "#fbb315", "#dc3c3d"
INK, INK2, GRID, BASE = "#191919", "#666666", "#e7e7e7", "#c2c2c2"
plt.rcParams.update({
    "font.family": ["Helvetica Neue", "Helvetica", "Arial", "DejaVu Sans"], "font.size": 10,
    "axes.edgecolor": BASE, "axes.labelcolor": INK2, "axes.titlesize": 12, "axes.titleweight": "bold",
    "axes.titlecolor": INK, "axes.titlelocation": "left", "axes.titlepad": 12, "axes.spines.top": False,
    "axes.spines.right": False, "axes.spines.left": False, "xtick.color": INK2, "ytick.color": INK2,
    "axes.grid": True, "grid.color": GRID, "grid.linewidth": 0.8, "axes.axisbelow": True,
    "legend.frameon": False, "legend.fontsize": 9, "figure.dpi": 110, "savefig.dpi": 160,
    "savefig.bbox": "tight", "figure.facecolor": "white"})


# ---------- load & clean ----------
def load(db):
    if not db.is_file():
        sys.exit(f"No history found at {db}. Run psi_ui.py and finish an audit first.")
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    read = lambda sql: pd.read_sql_query(sql, con)
    data = {t: read(f"SELECT * FROM {t}") for t in ("audits", "results", "issues", "field")}
    con.close()
    return data


def groups(paths):
    """Section (/accounting) and sub-section (/accounting/blog), the same rule as the dashboard:
    a path segment becomes a group when 3+ deeper pages sit under it."""
    parts = paths.str.strip("/").str.split("/")
    below1 = parts[parts.str.len() >= 2].str[0].value_counts()
    below2 = parts[parts.str.len() >= 3].map(lambda p: "/".join(p[:2])).value_counts()
    def one(p):
        if not p[0] or below1.get(p[0], 0) < 3:
            return "Main pages", "Main pages"
        sec = "/" + p[0]
        two = "/".join(p[:2])
        return sec, ("/" + two if len(p) >= 2 and below2.get(two, 0) >= 3 else sec)
    return pd.DataFrame(parts.map(one).tolist(), index=paths.index, columns=["section", "subsection"])


def place(sec, sub):
    nice = lambda v: v.replace("-", " ").replace("_", " ").capitalize()
    if sec == "Main pages":
        return sec
    return nice(sec[1:]) + ("" if sub == sec else " › " + nice(sub.rsplit("/", 1)[1]))


def clean(data, audit_ids):
    """Median of real runs per audit/page/device, with the cleaning steps counted for the report."""
    A = data["audits"].set_index("id").loc[audit_ids].reset_index()
    A["started_dt"] = pd.to_datetime(A["started"].fillna(A["created"]), utc=True).dt.tz_convert(
        datetime.now().astimezone().tzinfo)
    A["label"] = A.apply(lambda r: f"{r.host}, {r.started_dt:%d %b %H:%M}", axis=1)
    if A["label"].duplicated().any():
        A["label"] = A["label"] + " (#" + A["id"].astype(str) + ")"
    R = data["results"][data["results"]["audit"].isin(audit_ids)].copy()
    notes = {"rows": len(R), "errors": int(R["error"].notna().sum()),
             "cached": int(((R["cached"] == 1) & R["error"].isna()).sum())}
    ok = R[R["error"].isna() & (R["cached"] == 0)]
    num = list(CATS) + ["fcp", "lcp", "tbt", "cls", "si"]
    P = ok.groupby(["audit", "url", "device"]).agg(
        runs=("run_no", "nunique"), audited_at=("at", "max"),
        perf_spread=("performance", lambda s: s.max() - s.min()),
        **{c: (c, "median") for c in num}).reset_index()
    failed = R[R["error"].notna()].groupby(["audit", "url", "device"]).size()
    notes["failed_pages"] = int(len(failed.index.difference(P.set_index(["audit", "url", "device"]).index)))
    P["path"] = P["url"].str.replace(r"^https?://[^/]+", "", regex=True).replace("", "/")
    G = pd.concat([groups(g) for _, g in P.groupby("audit")["path"]])
    P[["section", "subsection"]] = G.loc[P.index]
    P["place"] = [place(a_, b_) for a_, b_ in zip(P["section"], P["subsection"])]
    P = P.merge(A[["id", "host", "label", "started_dt"]].rename(columns={"id": "audit"}), on="audit")
    for k in LIMITS["mobile"]:
        lim = P["device"].map(lambda d: LIMITS[d][k])
        good, poor = lim.str[0], lim.str[1]
        P[f"{k}_rating"] = np.select([P[k] <= good, P[k] <= poor, P[k] > poor], ["good", "needs work", "poor"], None)
    P["perf_band"] = pd.cut(P["performance"], [-1, 49.5, 89.5, 101], labels=["poor", "needs work", "good"])
    P["unstable"] = P["perf_spread"] >= 15
    for c in ("fcp", "lcp", "si"):
        P[f"{c}_s"] = (P[c] / 1000).round(2)
    notes["unstable"] = int(P["unstable"].sum())

    I = data["issues"][data["issues"]["audit"].isin(audit_ids)]
    I = I.groupby(["audit", "url", "device", "audit_id"]).agg(
        title=("title", "first"), category=("category", "first"), group=("grp", "first"),
        savings=("savings", "max"), affects=("affects", "max"), score=("score", "min"),
        flagged_runs=("run_no", "nunique")).reset_index()
    I = I.merge(A[["id", "host", "label"]].rename(columns={"id": "audit"}), on="audit")

    F = data["field"][data["field"]["audit"].isin(audit_ids)]
    return A, P, I, F, notes


def audit_summary(A, P, I, F):
    rows = []
    for _, a in A.iterrows():
        for dev in ("mobile", "desktop"):
            p = P[(P.audit == a.id) & (P.device == dev)]
            o = F[(F.audit == a.id) & (F.device == dev) & (F.scope == "origin")]
            r = {"audit": a.id, "site": a.host, "label": a.label, "started": a.started_dt.strftime("%Y-%m-%d %H:%M:%S"),
                 "trigger": a.trigger, "device": dev, "pages_in_audit": len(json.loads(a.urls or "[]")),
                 "pages_with_results": len(p), "site_pages_found": a.site_pages}
            r.update({f"median_{k}": (round(p[k].median()) if len(p) else None) for k in CATS})
            for k, name in LAB.items():
                r[f"{name}_good_pct"] = round(100 * (p[f"{k}_rating"] == "good").mean()) if len(p) else None
            r["median_lcp_s"] = round(p["lcp"].median() / 1000, 2) if len(p) else None
            if len(o):
                o = o.iloc[0]
                r.update({"real_LCP_ms": o.lcp, "real_INP_ms": o.inp, "real_CLS": o.cls,
                          "real_core_web_vitals": {1: "pass", 0: "fail"}.get(o.passes, "not enough data")})
            rows.append(r)
    return pd.DataFrame(rows)


# ---------- charts ----------
def save(fig, out, name, charts):
    path = out / "charts" / f"{name}.png"
    fig.savefig(path)
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    plt.close(fig)
    charts[name] = base64.b64encode(buf.getvalue()).decode()
    return name


def colors_for(labels):
    return {l: SERIES[i % len(SERIES)] for i, l in enumerate(labels)}


def chart_scores(S, out, charts, name, title):
    """Grouped bars: median score per category for each audit, mobile and desktop side by side."""
    labels = list(dict.fromkeys(S["label"]))
    col = colors_for(labels)
    fig, axes = plt.subplots(1, 2, figsize=(10, 1.2 + 0.55 * len(CATS) * max(1, len(labels)) ** 0.6 + 0.6), sharey=True)
    h = 0.8 / len(labels)
    for ax, dev in zip(axes, ("mobile", "desktop")):
        s = S[S.device == dev].set_index("label")
        for i, l in enumerate(labels):
            vals = [s.loc[l, f"median_{k}"] if l in s.index else np.nan for k in CATS]
            y = np.arange(len(CATS)) + (i - (len(labels) - 1) / 2) * h
            ax.barh(y, vals, height=h * 0.86, color=col[l], label=l)
            for yy, v in zip(y, vals):
                if pd.notna(v):
                    ax.text(v + 1, yy, f"{v:.0f}", va="center", fontsize=8.5, color=INK)
        ax.set_yticks(range(len(CATS)), list(CATS.values()))
        ax.set_xlim(0, 108)
        ax.set_xticks([0, 50, 90, 100])
        ax.grid(axis="y", visible=False)
        ax.set_title(dev.capitalize())
        for t in (50, 90):
            ax.axvline(t, color=BASE, lw=0.8, ls=(0, (2, 2)), zorder=0)
    axes[0].invert_yaxis()  # shared y axis: invert once, so Performance is on top
    fig.suptitle(title, x=0.01, ha="left", fontsize=13, fontweight="bold", color=INK, y=1.02)
    if len(labels) > 1:
        axes[0].legend(loc="upper left", bbox_to_anchor=(0, -0.08), ncol=min(3, len(labels)))
    return save(fig, out, name, charts)


def chart_distribution(P, A, out, charts, name, dev="mobile"):
    """Every page's performance score per audit (dots), with the median marked."""
    labels = list(A["label"])
    col = colors_for(labels)
    fig, ax = plt.subplots(figsize=(10, 0.9 + 0.7 * len(labels)))
    rng = np.random.default_rng(7)
    for i, l in enumerate(labels):
        v = P[(P.label == l) & (P.device == dev)]["performance"].dropna()
        if v.empty:
            continue
        ax.scatter(v, i + rng.uniform(-0.22, 0.22, len(v)), s=16, color=col[l], alpha=0.7, edgecolors="white", linewidths=0.5)
        m = v.median()
        ax.plot([m, m], [i - 0.32, i + 0.32], color=INK, lw=2)
        ax.text(m, i - 0.38, f"median {m:.0f}", ha="center", va="bottom", fontsize=8.5, color=INK)
    ax.set_yticks(range(len(labels)), labels)
    ax.invert_yaxis()
    ax.set_xlim(-2, 102)
    for t in (50, 90):
        ax.axvline(t, color=BASE, lw=0.8, ls=(0, (2, 2)), zorder=0)
    ax.grid(axis="y", visible=False)
    ax.set_xlabel(f"Performance score per page, {dev}")
    ax.set_title(f"How performance is spread across pages ({dev})")
    return save(fig, out, name, charts)


def chart_lab(P, A, out, charts, name, dev="mobile"):
    """Share of pages good / needs work / poor on lab LCP, TBT and CLS, per audit."""
    labels = list(A["label"])
    height = 1.6 + 0.55 * len(labels)
    fig, axes = plt.subplots(1, 3, figsize=(11, height), sharey=True, gridspec_kw={"wspace": 0.12})
    for ax, (k, name_) in zip(axes, LAB.items()):
        good, poor = LIMITS[dev][k]
        for i, l in enumerate(labels):
            r = P[(P.label == l) & (P.device == dev)][f"{k}_rating"].value_counts(normalize=True)
            left = 0
            for cat, c in (("good", GOOD), ("needs work", WARN), ("poor", BAD)):
                w = r.get(cat, 0)
                if w:
                    ax.barh(i, w - 0.004, left=left, color=c, height=0.6, label=cat if i == 0 else None)
                left += w
            ax.text(1.03, i, f"{100 * r.get('good', 0):.0f}%\ngood", va="center", fontsize=8, color=INK, linespacing=1.1)
        unit = "" if k == "cls" else (" s" if k == "lcp" else " ms")
        fmt = (lambda v: f"{v / 1000:g}") if k == "lcp" else (lambda v: f"{v:g}")
        ax.set_title(f"{name_}  (good ≤ {fmt(good)}{unit})", fontsize=10.5)
        ax.set_xlim(0, 1.18)
        ax.set_xticks([0, 0.5, 1])
        ax.xaxis.set_major_formatter(PercentFormatter(1, decimals=0))
        ax.grid(axis="y", visible=False)
        ax.spines["bottom"].set_bounds(0, 1)
    axes[0].set_yticks(range(len(labels)), labels)
    axes[0].invert_yaxis()
    axes[0].legend(loc="upper left", bbox_to_anchor=(0, -0.5 / height), ncol=3)
    fig.suptitle(f"Lab Core Web Vitals: share of pages in each rating ({dev})", x=0.01, ha="left",
                 fontsize=13, fontweight="bold", y=1 + 0.45 / height)
    return save(fig, out, name, charts)


def chart_issues(I, P, A, out, charts, name, top=12):
    """Most common failing audits: share of each audit's pages affected (any device)."""
    labels = list(A["label"])
    col = colors_for(labels)
    pages = P.groupby("label")["url"].nunique()
    share = (I.groupby(["label", "title"])["url"].nunique() / pages).rename("share").reset_index()
    order = share.groupby("title")["share"].max().sort_values(ascending=False).head(top).index[::-1]
    if not len(order):
        return None
    fig, ax = plt.subplots(figsize=(10, 0.8 + 0.32 * len(order) * len(labels) ** 0.7))
    h = 0.8 / len(labels)
    for i, l in enumerate(labels):
        s = share[share.label == l].set_index("title")["share"].reindex(order).fillna(0)
        y = np.arange(len(order)) + (i - (len(labels) - 1) / 2) * h
        ax.barh(y, s.values, height=h * 0.86, color=col[l], label=l)
    ax.set_yticks(range(len(order)), [t if len(t) < 60 else t[:57] + "…" for t in order])
    ax.set_xlim(0, 1.0)
    ax.xaxis.set_major_formatter(PercentFormatter(1, decimals=0))
    ax.grid(axis="y", visible=False)
    ax.set_xlabel("Share of audited pages with the issue")
    ax.set_title("Most common issues", pad=12 + 16 * (len(labels) > 1) * ((len(labels) + 1) // 2))
    if len(labels) > 1:
        ax.legend(loc="lower left", bbox_to_anchor=(0, 1.0), ncol=2)
    return save(fig, out, name, charts)


def chart_sections(P, a, out, charts, name, dev="mobile"):
    p = P[(P.audit == a.id) & (P.device == dev)]
    g = p.groupby("place")["performance"].agg(["median", "size"]).sort_values("median")
    if len(g) < 2:
        return None
    fig, ax = plt.subplots(figsize=(10, 0.8 + 0.38 * len(g)))
    colors = [GOOD if v >= 90 else WARN if v >= 50 else BAD for v in g["median"]]
    ax.barh(range(len(g)), g["median"], color=colors, height=0.6)
    for i, (v, n) in enumerate(zip(g["median"], g["size"])):
        ax.text(v + 1, i, f"{v:.0f}  ({n} pages)", va="center", fontsize=8.5, color=INK)
    ax.set_yticks(range(len(g)), g.index)
    ax.set_xlim(0, 112)
    ax.grid(axis="y", visible=False)
    ax.set_xlabel(f"Median performance score, {dev}")
    ax.set_title(f"{a.host}: performance by section and sub-section")
    return save(fig, out, name, charts)


def chart_run_vs_run(P, a, b, out, charts, name, dev="mobile"):
    """Each page's performance before vs after; points off the diagonal by 5+ points really moved."""
    pa = P[(P.audit == a.id) & (P.device == dev)].set_index("url")["performance"]
    pb = P[(P.audit == b.id) & (P.device == dev)].set_index("url")["performance"]
    m = pd.concat([pa.rename("a"), pb.rename("b")], axis=1).dropna()
    if m.empty:
        return None, m
    m["delta"] = m["b"] - m["a"]
    fig, ax = plt.subplots(figsize=(7, 6.4))
    ax.fill_between([0, 100], [-NOISE, 100 - NOISE], [NOISE, 100 + NOISE], color=GRID, alpha=0.6, lw=0,
                    label=f"Within ±{NOISE} (normal variation)")
    ax.plot([0, 100], [0, 100], color=BASE, lw=1)
    up, down = m[m.delta >= NOISE], m[m.delta <= -NOISE]
    same = m[(m.delta > -NOISE) & (m.delta < NOISE)]
    ax.scatter(same.a, same.b, s=22, color="#9a9a9a", edgecolors="white", linewidths=0.6, label="No real change")
    ax.scatter(up.a, up.b, s=34, marker="^", color=GOOD, edgecolors="white", linewidths=0.6, label=f"Better by {NOISE}+ ({len(up)})")
    ax.scatter(down.a, down.b, s=34, marker="v", color=BAD, edgecolors="white", linewidths=0.6, label=f"Worse by {NOISE}+ ({len(down)})")
    for u, r in pd.concat([up, down]).reindex(m.delta.abs().sort_values(ascending=False).index[:5]).dropna().iterrows():
        path = u.split("/", 3)[-1] if u.count("/") >= 3 else u
        ax.annotate("/" + path, (r.a, r.b), xytext=(5, 4), textcoords="offset points", fontsize=8, color=INK)
    ax.set_xlim(0, 101)
    ax.set_ylim(0, 101)
    ax.set_xlabel(f"Before: {a.label}")
    ax.set_ylabel(f"After: {b.label}")
    ax.set_title(f"{a.host}: page performance, before vs after ({dev})")
    ax.legend(loc="upper left")
    ax.set_aspect("equal")
    return save(fig, out, name, charts), m.sort_values("delta")


def chart_trend(S, host, out, charts, name):
    s = S[S.site == host].sort_values("started")
    if s["audit"].nunique() < 2:
        return None
    fig, ax = plt.subplots(figsize=(10, 4))
    for i, dev in enumerate(("mobile", "desktop")):
        d = s[s.device == dev]
        x = pd.to_datetime(d["started"])
        ax.plot(x, d["median_performance"], color=SERIES[i], lw=2, marker="o", ms=6, mec="white", mew=1.5, label=dev.capitalize())
        ax.annotate(dev.capitalize(), (x.iloc[-1], d["median_performance"].iloc[-1]), xytext=(8, 0),
                    textcoords="offset points", va="center", fontsize=9, color=INK)
    ax.set_ylim(0, 102)
    ax.set_ylabel("Median performance score")
    ax.set_title(f"{host}: performance over time")
    ax.legend(loc="lower left")
    fig.autofmt_xdate()
    return save(fig, out, name, charts)


# ---------- report ----------
def esc(s):
    return html.escape(str(s))


def table(df, cols, fmt=None):
    fmt = fmt or {}
    head = "".join(f"<th>{esc(c)}</th>" for c in cols.values())
    body = "".join("<tr>" + "".join(f"<td>{esc(fmt.get(k, lambda v: '' if pd.isna(v) else v)(r[k]))}</td>" for k in cols) + "</tr>"
                   for _, r in df.iterrows())
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def img(charts, name, alt):
    return f'<figure><img src="data:image/png;base64,{charts[name]}" alt="{esc(alt)}"></figure>' if name in charts else ""


def findings(S, comparisons):
    out = []
    m = S[S.device == "mobile"].dropna(subset=["median_performance"])
    if m["site"].nunique() > 1:
        latest = m.sort_values("started").groupby("site").tail(1).sort_values("median_performance", ascending=False)
        best, worst = latest.iloc[0], latest.iloc[-1]
        out.append(f"On mobile, {best.site} has the higher median performance ({best.median_performance:.0f}) "
                   f"and {worst.site} the lower ({worst.median_performance:.0f}).")
    for c in comparisons:
        d = c["moved"]
        if d is None or d.empty:
            continue
        up, down = int((d.delta >= NOISE).sum()), int((d.delta <= -NOISE).sum())
        out.append(f"{c['a'].host}, {c['a'].label.split(', ', 1)[1]} → {c['b'].label.split(', ', 1)[1]}: "
                   f"{up} pages got better and {down} got worse by {NOISE}+ points on mobile; "
                   f"{len(d) - up - down} stayed within normal variation.")
    for _, r in S[(S.device == "mobile") & S.get("real_core_web_vitals", pd.Series(dtype=str)).notna()].drop_duplicates("site", keep="last").iterrows():
        out.append(f"{r.site} real users (mobile, last 28 days): Core Web Vitals {r.real_core_web_vitals}.")
    return out


CSS = """body{margin:0;background:#f4f6f8;color:#191919;font:15px/1.55 -apple-system,'Segoe UI',Helvetica,Arial,sans-serif}
.wrap{max-width:1000px;margin:0 auto;padding:32px 24px 64px}
h1{font-size:28px;margin:0 0 6px}h2{font-size:20px;margin:40px 0 10px}h3{font-size:16px;margin:24px 0 8px}
.sub{color:#666;margin:0 0 20px}
section{background:#fff;border:1px solid #e1e5ea;border-radius:12px;padding:20px 24px;margin:0 0 20px}
figure{margin:12px 0}img{max-width:100%;height:auto;display:block}
table{border-collapse:collapse;width:100%;font-size:13.5px;font-variant-numeric:tabular-nums;margin:8px 0}
th{text-align:left;color:#666;font-weight:600;border-bottom:1px solid #d9dfe6;padding:6px 8px}
td{border-bottom:1px solid #eef1f4;padding:6px 8px;vertical-align:top}
ul{padding-left:20px}li{margin:4px 0}.note{color:#666;font-size:13.5px}"""


def build(args):
    db = Path(args.db)
    data = load(db)
    audits = data["audits"]
    has = set(data["results"].loc[data["results"]["error"].isna(), "audit"])
    usable = audits[audits["id"].isin(has)].copy()
    usable["when"] = usable["started"].fillna(usable["created"])
    usable = usable.sort_values("when")
    if args.list:
        for _, a in usable.iterrows():
            print(f"{a.id:>4}  {a.host:<36} {a.when}  {a.status:<11} {len(json.loads(a.urls or '[]'))} pages")
        return
    if usable.empty:
        sys.exit("No audit has results yet.")

    if args.audits:
        ids = [i for i in args.audits if i in set(usable["id"])]
        if missing := set(args.audits) - set(ids):
            sys.exit(f"No results for audit(s) {sorted(missing)}. See --list.")
        side_by_side, pairs, trend_hosts = ids, [(ids[0], i) for i in ids[1:]], []
    else:
        u = usable[usable["host"] == args.site] if args.site else usable
        if u.empty:
            sys.exit(f"No audits of {args.site}. See --list.")
        latest = u.groupby("host").tail(1)
        side_by_side = list(latest["id"])
        pairs = [tuple(g["id"].tail(2)) for _, g in u.groupby("host") if len(g) >= 2]
        trend_hosts = [h for h, g in u.groupby("host") if len(g) >= 2]
    all_ids = list(dict.fromkeys(side_by_side + [i for p in pairs for i in p]
                                 + list(usable[usable["host"].isin(trend_hosts)]["id"])))

    A, P, I, F, notes = clean(data, all_ids)
    S = audit_summary(A, P, I, F)
    out = Path(args.out) if args.out else db.parent / "analysis" / datetime.now().strftime("%Y%m%d_%H%M%S")
    (out / "charts").mkdir(parents=True, exist_ok=True)
    P.to_csv(out / "pages_clean.csv", index=False)
    I.to_csv(out / "issues_clean.csv", index=False)
    S.to_csv(out / "audits.csv", index=False)

    charts = {}
    Aside = A.set_index("id").loc[side_by_side].reset_index()
    Ss = S[S.audit.isin(side_by_side)]
    sec = []
    title = "Sites side by side" if Aside["host"].nunique() > 1 else ("Audits side by side" if len(Aside) > 1 else "Latest audit")
    chart_scores(Ss, out, charts, "scores", f"{title}: median scores")
    chart_distribution(P[P.audit.isin(side_by_side)], Aside, out, charts, "distribution")
    chart_lab(P[P.audit.isin(side_by_side)], Aside, out, charts, "lab_cwv")
    chart_issues(I[I.audit.isin(side_by_side)], P[P.audit.isin(side_by_side)], Aside, out, charts, "issues")
    sec.append(f"<h2>{esc(title)}</h2><section>"
               + table(Ss, {"label": "Audit", "device": "Device", "pages_with_results": "Pages",
                            **{f"median_{k}": v for k, v in CATS.items()}, "median_lcp_s": "Median LCP (s)",
                            "real_core_web_vitals": "Real-user CWV"})
               + img(charts, "scores", "Median scores per audit") + img(charts, "distribution", "Performance per page")
               + img(charts, "lab_cwv", "Lab Core Web Vitals") + img(charts, "issues", "Most common issues") + "</section>")

    for _, a in Aside.iterrows():
        n = chart_sections(P, a, out, charts, f"sections_{a.id}")
        worst = P[(P.audit == a.id) & (P.device == "mobile")].nsmallest(10, "performance")
        sec.append(f"<h3>{esc(a.label)}</h3><section>{img(charts, n, 'Performance by section') if n else ''}"
                   f"<p class='note'>Ten slowest pages on mobile:</p>"
                   + table(worst, {"path": "Page", "place": "Section", "performance": "Perf", "accessibility": "A11y",
                                   "best_practices": "BP", "seo": "SEO", "lcp_s": "LCP (s)", "tbt": "TBT (ms)"},
                           {"tbt": lambda v: "" if pd.isna(v) else f"{v:.0f}",
                            **{k: (lambda v: "" if pd.isna(v) else f"{v:.0f}") for k in CATS}}) + "</section>")

    comparisons = []
    Aidx = A.set_index("id")
    for ia, ib in pairs:
        a, b = Aidx.loc[ia], Aidx.loc[ib]
        a.id, b.id = ia, ib
        n, moved = chart_run_vs_run(P, a, b, out, charts, f"before_after_{ia}_{ib}")
        comparisons.append({"a": a, "b": b, "moved": moved})
        if n is None:
            continue
        movers = moved[moved.delta.abs() >= NOISE].copy()
        movers["page"] = movers.index.str.replace(r"^https?://[^/]+", "", regex=True)
        ib_iss = set(I[I.audit == ib].set_index(["url", "audit_id"]).index)
        ia_iss = set(I[I.audit == ia].set_index(["url", "audit_id"]).index)
        same_host = a.host == b.host
        new_iss = pd.Series([k[1] for k in ib_iss - ia_iss]).value_counts() if same_host else pd.Series(dtype=int)
        fixed = pd.Series([k[1] for k in ia_iss - ib_iss]).value_counts() if same_host else pd.Series(dtype=int)
        titles = I.drop_duplicates("audit_id").set_index("audit_id")["title"]
        sec.append(f"<h2>{esc(a.label)} → {esc(b.label)}</h2><section>{img(charts, n, 'Before vs after')}"
                   + (table(movers.sort_values("delta").reset_index(), {"page": "Page", "a": "Before", "b": "After", "delta": "Change"},
                            {k: (lambda v: f"{v:+.0f}" if k == 'delta' else f"{v:.0f}") for k in ("a", "b", "delta")})
                      if len(movers) else f"<p>No page moved by {NOISE} points or more on mobile.</p>")
                   + (f"<h3>Issues that appeared</h3><ul>{''.join(f'<li>{esc(titles.get(k, k))}: {v} pages</li>' for k, v in new_iss.head(8).items())}</ul>" if len(new_iss) else "")
                   + (f"<h3>Issues that went away</h3><ul>{''.join(f'<li>{esc(titles.get(k, k))}: {v} pages</li>' for k, v in fixed.head(8).items())}</ul>" if len(fixed) else "")
                   + (f"<p class='note'>{('Same site: real-user (CrUX) data is a 28-day rolling average, so it barely moves between audits on the same day. Lab scores show same-day changes.')}</p>" if same_host else "")
                   + "</section>")

    for h in trend_hosts:
        n = chart_trend(S, h, out, charts, f"trend_{h.replace(':', '_')}")
        if n:
            sec.append(f"<h2>{esc(h)} over time</h2><section>{img(charts, n, 'Trend')}</section>")

    fl = findings(S, comparisons)
    gen = datetime.now().astimezone()
    report = f"""<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>PageSpeed report {gen:%d %b %Y}</title><style>{CSS}</style><body><div class="wrap">
<h1>PageSpeed report</h1><p class="sub">Generated {gen:%A %d %B %Y, %H:%M}. {len(all_ids)} audit(s): {esc(', '.join(A['label']))}.</p>
<section><h3 style="margin-top:0">Key points</h3><ul>{''.join(f'<li>{esc(f)}</li>' for f in fl) or '<li>Not enough data for comparisons yet.</li>'}</ul></section>
{''.join(sec)}
<h2>How the data was cleaned</h2><section class="note"><ul>
<li>{notes['rows']} Lighthouse runs loaded. {notes['errors']} failed runs and {notes['cached']} repeat runs that Google served from its cache were removed.</li>
<li>Each page's score is the median of its remaining runs, per device. {notes['unstable']} page/device results varied by 15+ points between runs (marked <code>unstable</code> in pages_clean.csv).</li>
<li>{notes['failed_pages']} page/device combinations had no successful run and are left out.</li>
<li>Lab ratings use Lighthouse's limits for each device. Mobile: LCP ≤2.5 s good, >4 s poor; TBT ≤200 ms good, >600 ms poor. Desktop: LCP ≤1.2 s good, >2.4 s poor; TBT ≤150 ms good, >350 ms poor. CLS ≤0.1 good, >0.25 poor on both.</li>
<li>Score changes under {NOISE} points are treated as normal run-to-run variation.</li></ul></section>
</div></body></html>"""
    (out / "report.html").write_text(report, encoding="utf-8")
    print(f"Report: {out / 'report.html'}")
    print(f"Clean data: {out / 'pages_clean.csv'}, {out / 'issues_clean.csv'}, {out / 'audits.csv'}")
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=str(HERE / "psi_reports" / "psi.db"))
    ap.add_argument("--out", help="output folder (default psi_reports/analysis/<time>)")
    ap.add_argument("--site", help="only this site (host name, e.g. www.example.com)")
    ap.add_argument("--audits", type=int, nargs="+", help="audit numbers to compare; the first is the baseline")
    ap.add_argument("--list", action="store_true", help="list audits and exit")
    build(ap.parse_args())
