# Quota window matrix

The approved comparison table is the default Limits view. Native windows remain
separate: 5h, week and month are column labels only when the source states that
duration or names it explicitly. Other positive durations and untyped windows
keep their own names. A missing Codex slot without a metric or reset contributes
an explicit incomplete-observation note rather than an invented 5h window.

Independent Google groups and Codex limit buckets have distinct rows. Multiple
monthly windows, such as Kimi total/code, stay separately labelled in one cell.
The nearest reset above the table uses fresh exact timestamps or reported ranges.
Past resets require a new observation. Unknown resets stay unknown, Factory
values retain their approximation marker, and stale/error/offline values have
no active meter or positive color.

Each observed window has two aligned scales in the requested order: remaining
percentage, quota scale, reset text, time scale. The time scale is the fraction
of the native window remaining until reset (4h out of 5h = 80%), not a prediction
of how much quota can be used. It counts down on the existing presentation
refresh. A reported reset range has a solid guaranteed part and a translucent
uncertainty interval. Missing native duration, unknown reset, expired reset,
inconsistent timing or stale observation gets a neutral dashed track with an
accessible explanation. Monthly durations are never assumed to be 30 days.
Both quota and time scales also remain visible for each monthly sub-window.

Day/week/month are horizons of 24h/7d/30d, highlighting known resets in that
period. They do not create quota buckets or predict future remaining balances.
The existing common timeline remains selectable as Graph. Period and view are
stored separately from the three design styles. Presentation changes do not
request account reads; manual refresh and source details retain their behavior.

Validation is on the working tree based on HEAD
0629e8be26831f2b53efe868dce9a0c92cb406cf. Node matrix/presentation/timeline checks,
36 matrix style/width/period combinations, matrix persistence/touch tests,
the existing timeline tests and four UsageView regressions passed. Publication
evidence, screenshots and exact file hashes belong to INF-98's attached report.
