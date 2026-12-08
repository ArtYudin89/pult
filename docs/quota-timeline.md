# Shared quota timeline

Scope: extend the existing Limits route, retaining all three selectable styles.
Mode: Operate. Visual truth is the existing Pult typography, tokens and controls.

The chart aligns each native subscription window on one time scale, with its
current percentage beside that row. Day/week/month are forward-looking horizons
of 24 hours, 7 days and 30 days, not invented daily/weekly/monthly quota buckets.
There is no projection of future spending, repeated resets or a pooled balance.

Use aligned rows rather than a scatter plot: overlapping near-full values and
nearby resets must stay legible at phone widths. The percentage column and reset
timeline are distinct dimensions of one chart. Mobile rows keep the label and
percentage beside the time lane, with a sticky shared axis while scrolling.
Native meters and SVG presentation
attributes respect the existing CSP; no inline styles or external chart library.

Exact reset timestamps use a point. A reported interval uses a band. Resets beyond
the selected horizon use an explicit arrow and their full date, never a false
in-range point. Missing reset times are stated without a marker; original reset
text remains available. Past resets require a new observation, not an assumed
full balance. Stale/error/offline data are marked as last-known and cannot show
an active remaining meter. Independent Google groups and multiple sources remain
separate, even when their visible model names coincide.

The period selection is local to the browser and survives page refreshes. Changing
it repaints the chart without requesting another account read. Source details and
the pre-existing summary remain available below the chart.

Validation on the working tree based on `0629e8be26831f2b53efe868dce9a0c92cb406cf`:
`node tests/quota_timeline.cjs`, `node tests/quota_presentation.cjs`,
`ui_quota_timeline.QuotaTimelineView` (2 tests, 36 style/width/period combinations)
and `ui_global_usage.UsageView` (4 regression tests) passed. Chrome checks include
320/390/760/1280px widths, all styles and horizons, dark mode, sticky mobile axis,
touch, focus, reload persistence and zero account-read POSTs on period changes.
The production page also passed 18 style/width/period combinations at 390/1280px,
with no console/page errors. The static release manifest and bounded deployment
evidence are attached to INF-97; the existing style picker remains available.
