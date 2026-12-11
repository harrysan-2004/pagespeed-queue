# Insights tab, image checks and better CSVs: design

Approved 11 Dec 2026.

## Why
The user and their developers need to know what to fix first across a whole site, including whether images render properly and how much they slow pages down. Today the dashboard shows scores per page but no site-wide fix list, no image view, and the CSVs are awkward in Excel.

## Goals
- Image inspection, from data PageSpeed already returns:
  - Rendering problems: broken image requests (HTTP 4xx/5xx), stretched images (`image-aspect-ratio`), low resolution (`image-size-responsive`), no width/height set (`unsized-images`), missing alt (`image-alt`).
  - Performance problems: wasted bytes per image and the reasons (`image-delivery-insight`), the page's LCP image and its loading checks (`lcp-discovery-insight`: lazy-loaded, not discoverable, no fetchpriority).
  - Image bytes per page (`resource-summary`).
- A rendered screenshot of every audited page (`final-screenshot`), with an image's position outlined (`node.boundingRect`).
- A new **Insights** tab for any audit, work list first:
  - A card strip: median Performance (mobile and desktop), Core Web Vitals pass, median page weight, heavy, broken and unsized images.
  - **Fixes** (default): every issue across the site, ranked by impact. Shows pages and sections affected, total estimated savings, and a "fix once" mark when 80%+ of a section's audited pages share the issue. Rows expand to list pages; filters for device, category, section.
  - **Images:** one row per image URL (deduplicated across pages) with thumbnail, shown vs downloaded size, file size, KB wasted, problem tags and pages using it. Click to see a page's screenshot with the image outlined.
  - **Screenshots:** a grid of rendered pages with scores, to spot blank or broken pages.
  - **Charts:** score trend across this site's audits, score distribution, median score by section, page weight by resource type, top 10 issues.
- CSVs:
  - Rounded numbers, rating columns (good / needs work / poor), and numeric savings columns (`savings_ms`, `savings_kib`) instead of text.
  - A UTF-8 BOM so Excel shows characters correctly.
  - New `images.csv` and `fixes.csv`, written into the audit folder and downloadable from the tab.

## Non-goals
- No new audits and no extra requests to audited sites from the server. Thumbnails load in the user's browser straight from the site.
- The `psi_analyze.py` report is unchanged.

## Anti-goals
- Opening the tab must not re-read 100+ compressed reports each time.
- Existing views, CSV column names and order must not break. New columns go at the end.

## Approaches considered
- Charts: Apache ECharts 5.5.1 loaded in the page from jsDelivr (chosen after the user asked for a real chart library: interactive hover, zoom, treemap and heatmap), vs matplotlib PNGs from the server (static, adds a server dependency), vs hand-drawn SVG (the first plan, dropped). matplotlib stays in psi_analyze.py. If the CDN can't load, each chart shows a short note instead of breaking the page.
- Image data: stored in SQLite at audit time, plus a one-off backfill from saved reports (chosen: fast) vs reading `.json.gz` on every request (slow).

## Decided
- New tables `images` (one row per audit, page, device, image) and `weights` (per audit, page, device and resource type: bytes and requests). They're filled when a result is stored, and backfilled in the background at startup for audits whose reports exist but have no image rows.
- Screenshots come from the saved report on demand: `GET /api/shot?audit&url&device&full=1`. The full-page screenshot (`fullPageScreenshot`, e.g. 412x9795) is used to outline an image by its `boundingRect`; the viewport shot (`final-screenshot`) is used for the grid.
- Savings come from Lighthouse's numeric fields (`metricSavings`, `details.overallSavingsMs/Bytes`).
- Device-aware thresholds as elsewhere (`LAB_LIMITS`).

## Left to the builder
Exact card wording, chart sizes, and how the Fixes rows expand.
