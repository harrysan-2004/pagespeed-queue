# PageSpeed queue

A local dashboard that audits every page of a website with Google PageSpeed Insights, on mobile and desktop, and keeps the history.

- Finds a site's pages from its sitemaps and links (or paste the addresses yourself), groups them by section and sub-section, and audits them in the background.
- Scores, lab metrics (FCP, LCP, TBT, CLS, Speed Index), real-user Core Web Vitals and the most common issues, per page and per section.
- Compare a site over time or against another site, group sites by company, and run audits on a schedule.
- **Insights** tab: what to fix first across the whole site, ranked by estimated time saved, with "fix once" issues that a whole section shares. Image checks (broken, stretched, blurry, oversized, old formats, missing sizes or alt text, a lazy or late main image), each shown outlined on a full-page screenshot. Screenshots of every page and charts (score trend and spread, page weight, sections heatmap, top issues).
- CSV downloads per audit: pages (with ratings and page weight), all issues (with savings), fixes and images. They open cleanly in Excel.
- `psi_analyze.py` builds a pandas/matplotlib report from the saved history.

## Run it

Needs Python 3.9+ and nothing else.

- Double-click **PageSpeed.app** (starts the dashboard in the background and opens it), or run `python3 psi_ui.py`.
- Open http://127.0.0.1:8765. **Stop PageSpeed.app** stops it.
- `start_at_login.command` keeps it running at every login so schedules fire; `stop_at_login.command` undoes that.

## API key

Get a free key from Google (PageSpeed Insights API) and paste it in the dashboard, or set `PSI_KEY`. It's saved in `psi_reports/config.json`, which, like all audit data, stays out of git (see `.gitignore`).

Screenshots of each page are about 90% of the space saved audits take. To save space, turn off **Save page screenshots** in Settings. Turning it off also deletes the ones already saved. Scores, issues, image checks and charts don't need them.

## Tests

```bash
python3 -m unittest discover tests -v
```

## Analysis report

```bash
python3 psi_analyze.py --list
python3 psi_analyze.py --out report
```

Needs pandas and matplotlib.

## Licence

MIT, see [LICENSE](LICENSE). `report_template.html` is Google's Lighthouse report viewer and keeps its own Apache 2.0 licence (noted at the top of that file).
