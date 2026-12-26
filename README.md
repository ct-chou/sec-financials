# SEC financial data collector

Collects reported figures for Netflix and JPMorgan Chase from saved SEC files. Python 3
standard library only. There are two layers:

- **Complete statements** (`statements.py`): every statement in a filing, as reported.
  Needs no mappings.
- **Mapped figures** (`collector.py`): the optional analytical layer from the pilot,
  driven by `mappings.csv`. See [Financial-Data-Pilot.md](Financial-Data-Pilot.md).

```bash
export SEC_USER_AGENT="Your Name you@example.com"
python3 download.py                      # network; keeps files already saved
python3 statements.py                    # raw/ -> output/statements/
python3 collector.py                     # raw/ -> output/observations.csv
python3 compare.py                       # observations.csv against answer_key.csv
python3 -m unittest test_challenge test_statements
```

To add a company, edit `companies.csv` and `filings.csv` (put `yes` under `statements`),
not the code. The analytical layer also needs `mappings.csv` and `splits.csv`.

## Complete statements

The source is the set of statement pages the SEC renders for each filing (`R2.htm` and
so on). `output/statements/<company>/<accession>.csv` has one row per filled cell:

- `displayed` is the text on the page. `value` is that number in full, with the
  printed sign. `filed_value` is the XBRL fact, whose sign can differ.
- `row`, `column`, `level`, `section` and `column_heading` keep the layout. Headings
  have `row_type` `heading` or `section` and no value.
- `dimensions` is blank for whole-company figures. The same tag can appear twice on a
  page, so do not look figures up by tag alone.
- Opening balances carry their own date, not the column's.

`<accession>_checks.csv` lists what was checked: each number against the filed XBRL
fact for its tag, period and breakdown; the printed statement against the page, in both
directions; and the company's own sums. `information` marks figures that the SEC's
page shows but the printed statement does not. `not tested` lists sums with a part the
company did not file.

All three sources come from one company document, so agreement shows that the figures
were copied correctly, not that the company tagged them correctly. Labels can carry
additions by the SEC, such as "(in shares)"; quote from the original filing.

## Where the pilot goes beyond its spec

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
