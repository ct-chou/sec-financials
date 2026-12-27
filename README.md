# SEC filings downloader

Downloads what a company filed with the SEC, when you ask, and presents it as it was
filed. You choose the company, how far back to go and where the files are kept.

| Script | What it does |
|---|---|
| `download.py` | Downloads filings and records what you have. The only one that goes online. |
| `statements.py` | Collects every financial statement in each 10-K and 10-Q. |
| `documents.py` | Makes searchable text copies of the documents, and searches them. |

**Principle:** present what was filed, as it was filed. If something is ambiguous, label
it `ambiguous` and stop there: no diagnosis, no company-specific rule, no guess. An agent
or analyst looks into it and notes the conclusion. Change the code only for errors in
reading, not to interpret a company's layout.

## Use

Needs Python 3 and nothing else, except `pdftotext` (poppler-utils) to search PDFs.
The SEC asks for a name and contact email with each request:

```bash
export SEC_USER_AGENT="Your Name you@example.com"
```

Start covering a company, going back ten years unless you say otherwise:

```bash
python3 download.py add NKE --years 10
```

Later, fetch only what is new, for one company or for all of them:

```bash
python3 download.py update NKE
```

Fetch a filing outside the standard package, using its number from `filings.csv`:

```bash
python3 download.py get NKE 0000320187-26-000112
```

Then collect the statements, make the text copies and search:

```bash
python3 statements.py NKE
python3 documents.py
python3 documents.py find "operating margin" --ticker NKE
```

**Where files go:** the folder in `--data FOLDER`, or in the variable `SEC_DATA_DIR`, or
else `data/` here, which Git ignores. Any folder works, including one that a cloud drive
keeps in sync. Use the same folder each time, because it holds the record of what you
already have.

## What is downloaded

- 10-Ks and 10-Qs with their exhibits, statement pages and XBRL data
- Earnings releases (8-Ks with item 2.02) with their exhibits
- Annual reports to shareholders and proxy statements
- Amendments to any of these

Every other filing in the period you chose, of any type, is listed in `filings.csv` with
a link, and downloaded only with `get`. Images are linked,
not downloaded. Call transcripts are not collected.

A filing is never downloaded twice. If a download is interrupted, or a file is deleted,
run the same command again and only the missing filings are fetched.

Ten years of Nike is 101 filings: about 7 minutes and 290 MB. One year of JPMorgan Chase
is 10 filings: under a minute and 118 MB. An update with nothing new takes a second.

## The data folder

| File | Contents |
|---|---|
| `companies.csv` | The companies covered, how far back, and when last checked |
| `filings.csv` | Every filing in the period, with a link, and `yes` if downloaded |
| `raw/<ticker>/<accession>/` | Original files, never edited. XBRL data is gzipped. |
| `raw/manifest.csv` | The link, time and SHA-256 checksum of every original |
| `output/statements/<ticker>/` | One CSV of statements per filing, and one of checks |
| `output/text/<ticker>/` | Text copies, for searching only |
| `output/documents.csv` | Every document, with its link and status |

## Statements

The source is the set of statement pages the SEC makes for each filing. Each filled cell
is a row:

- `displayed` is the text on the page. `value` is that number in full, with the printed
  sign. `filed_value` is the company's tagged figure, whose sign can differ.
- `check_status` is `passed`, `flagged` (the number differs from the filed data or could
  not be read) or `ambiguous` (it does not lead to exactly one filed figure; `displayed`
  is kept and `value` is blank).
- `row`, `column`, `level`, `section` and `column_heading` keep the layout.
- `dimensions` is blank for whole-company figures. The same tag can appear twice on a
  page, so do not look figures up by tag alone.
- Opening balances carry their own date, not the column's.

`<accession>_checks.csv` lists what was checked: each number against the company's tagged
data, the page against the printed document, and the company's own sums. `information`
marks figures the SEC's page shows but the printed statement does not. `printed but not
collected` means the reverse, so read the original for those rows. `not tested` marks
sums with a missing part, and documents from before about 2019, whose text is not tagged.

Agreement shows that figures were copied correctly, not that the company tagged them
correctly. Labels can carry additions by the SEC, such as "(in shares)".

Many ambiguous numbers in one filing suggest a reading error in the code. Report those.

## Documents

Read and quote the original, not the text copy. `status` in `output/documents.csv` is:

- `saved`: downloaded, with a text copy.
- `garbled` or `images only`: the text cannot be searched reliably. Searches name these
  documents, so that nothing found is not taken for nothing there.
- `link only`: an image.
- `no text` or `missing`: no text could be made, or the file was not downloaded.

## Tests

```bash
python3 -m unittest discover -s tests -t .
```

They run offline on the filings in `tests/data`. `tests/answer_key.csv` holds figures
copied by hand from Netflix and JPMorgan Chase filings; never edit it to make a test pass.
[Financial-Data-Pilot.md](Financial-Data-Pilot.md) is the plan for the original pilot,
which this tool has replaced.

## Licence and disclaimer

The [MIT licence](LICENSE) covers this project's own code and documentation. It does not
cover company filings, including those in `tests/data`, which belong to their owners.

This project is not investment advice and may contain errors; check the original filings.
It is not affiliated with or endorsed by the SEC or any company it covers.
