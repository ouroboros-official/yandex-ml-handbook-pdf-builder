# Runtime data

`handbook discover` creates `manifest.json`, and export commands maintain
`failures.json`. Both files are intentionally ignored by Git: the manifest of a
completed run contains short source-text tails used for PDF completeness checks.

`discovery_report.json` is committed because it contains only structural
research notes and counts needed to explain the discovery strategy.
