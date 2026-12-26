# SEC financial data collector (pilot)

Collects reported figures for Netflix and JPMorgan Chase from saved SEC files. See
[Financial-Data-Pilot.md](Financial-Data-Pilot.md) for the spec. Python 3 standard
library only.

```bash
export SEC_USER_AGENT="Your Name you@example.com"
python3 download.py                      # network; keeps files already saved
python3 collector.py                     # raw/ -> output/observations.csv
python3 compare.py                       # against answer_key.csv
python3 -m unittest -v test_challenge
```

To add a company, edit `companies.csv`, `filings.csv`, `mappings.csv` and
`splits.csv`, not the code.

## Where this goes beyond the spec

- `filings.csv` lists which filings to read. Two Netflix filings beyond the pilot four
  are there for the split and Q3 cash flow tests. A blank `notes_file` means
  breakdowns are not collected for that filing.
- `companies.csv` has `share_rounding_unit`, because JPMorgan prints shares to 0.1
  million but dollars to 1 million. The share check needs it.
- A `not_reported` mapping names the tag to watch. If a filing uses it, the row is
  flagged.
- The files' `datp` field holds whole days with the opposite sign to the SEC guide's
  description. The code follows the files, and flags any date that does not match
  exactly one Company Facts period.
- Purchases of property and equipment stay positive, as the SEC stores them.
  `compare.py` reverses the sign.
- A check that cannot run (for example, no earlier period) is recorded in `note`.

## Mapping approvals

A person approves every change to `mappings.csv`. Add a row here each time.

| Date | Approved by | Rows | SHA-256 of `mappings.csv` |
|---|---|---|---|
| 2026-12-26 | Chris | All 23 (Netflix 11, JPMorgan Chase 12) | `745303c41dc776539ea95b1104c3f47e088ca3b8209d1567bd4849cab5048dee` |
