# SEC financial data collector

Collects reported figures for Netflix and JPMorgan Chase from saved SEC files. Python 3
standard library only. There are three parts:

- **Complete statements** (`statements.py`): every statement in a filing, as reported.
  Needs no mappings.
- **Original documents** (`documents.py`): filings, exhibits, earnings releases and
  annual reports, with searchable text copies.
- **Mapped figures** (`collector.py`): the optional analytical layer from the pilot,
  driven by `mappings.csv`. See [Financial-Data-Pilot.md](Financial-Data-Pilot.md).

```bash
export SEC_USER_AGENT="Your Name you@example.com"
python3 download.py                      # network; keeps files already saved
python3 statements.py                    # raw/ -> output/statements/
python3 documents.py                     # raw/ -> output/text/ and document lists
python3 documents.py find "operating margin of" --company netflix
python3 collector.py                     # raw/ -> output/observations.csv
python3 compare.py                       # observations.csv against answer_key.csv
python3 -m unittest test_challenge test_statements test_documents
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

## Original documents

For each 10-K and 10-Q with `yes` under `statements`, `download.py` also saves its
exhibits, the earnings release (an 8-K with item 2.02 filed within 60 days of the period
end) and, for a 10-K, the annual report to shareholders (form ARS). These are chosen by
form and date only.

- `output/documents.csv` lists every document with its link, checksum and status:
  - `saved`: the original is under `raw/`. Large files are gzipped; the checksum is of
    the original.
  - `text only`: a PDF over 5 MB. The link, checksum and text are kept, not the PDF.
  - `images only`: scanned pages. Its text copy is nearly empty; open the original.
  - `link only`: an image, not saved.
  - `missing`: expected but not found.
- `output/text/` holds the text copies, one line per paragraph or table row, with page
  and section markers. They are for searching. Read and quote the original.
- `output/filings_available.csv` lists the company's other 10-K, 10-Q, 8-K, ARS and proxy
  filings. To collect one, add it to `extra_documents.csv` and run `download.py`.
- `python3 download.py --refresh-index` updates that list. Older lists are kept.

PDF text needs `pdftotext` (poppler-utils) when downloading, and nothing after that.
Investor presentations are included only if filed with the SEC. Earnings call
transcripts are not collected.

## Nike test: not passed

Nike was added to `companies.csv` and `filings.csv` only; no code or tests were changed.
The outputs here are what the frozen code produced.

- **Statements:** 406 numbers passed and 253 were flagged, with their values left blank.
  Every flagged column is dated in May. `statements.py` expects a full stop after the
  month, as in "Feb. 28", and the SEC writes "May 31" without one.
- **Annual report:** 188 of the PDF's 196 pages came out as garbled text, and nothing
  reported it. The PDF is at the link in `output/documents.csv`.
- **Tests:** 5 of 55 fail. Two fail because of the May problem. Three expect lists or
  counts that hold only the pilot companies.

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
