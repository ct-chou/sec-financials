# SEC filings downloader

Shows what companies have filed with the SEC, downloads what you choose from that list,
and presents it as it was filed. You also choose where the files are kept.

| Script | What it does |
|---|---|
| `download.py` | Lists what is available and downloads what you choose. The only one that goes online. |
| `statements.py` | Collects every financial statement in each 10-K and 10-Q. |
| `documents.py` | Makes searchable text copies of the documents, and searches them. |
| `inventory.py` | Lists everything in each filing, what was captured, what was not, and why. |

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

**1. See what is available** for one or more companies. This downloads no filings:

```bash
python3 download.py list NKE JPM --years 10
```

It shows each type of filing, how many there are, how many of those are amendments, how
many are new since you last looked, and how many you hold in full or in part. To see each
filing of a type, with its number and link:

```bash
python3 download.py list NKE --types 8-K
```

A filing is never changed once made. A correction is a new filing with its own number and
date, and `/A` after its form type, however many corrections there have been. It may
contain only the part that changed, so read it with the original. A company can also
restate a figure in a later report without an amendment. `accepted` is when the SEC took
the filing in, in New York time.

**2. Download what you want** from the list, by type:

```bash
python3 download.py get NKE JPM --types 10-K 10-Q --years 5
```

Two names stand for groups: `earnings` is the 8-Ks that announce results, and `standard`
is 10-K, 10-Q, earnings, annual reports (ARS) and proxy statements (DEF 14A). Put quotes
round a type with a space in it, such as `"DEF 14A"`. Or ask for single filings by number:

```bash
python3 download.py get NKE --numbers 0000320187-26-000212
```

Or look inside a filing first, and choose files:

```bash
python3 download.py resources NKE --numbers 0000320187-26-000212
```

```bash
python3 download.py get NKE --numbers 0000320187-26-000212 --files R4.htm R2.htm
```

A request for more than 200 filings you do not have stops before downloading and tells
you the number. Add `--yes` to go ahead.

**Later, for updates,** run the same two commands. `list` with no company checks every
company you have listed, and `get` skips whatever you already have.

Then collect the statements, make the text copies, list what was and was not captured, and
search:

```bash
python3 statements.py NKE
python3 documents.py
python3 inventory.py NKE
python3 documents.py find "operating margin" --ticker NKE
```

**Where files go:** the folder in `--data FOLDER`, or in the variable `SEC_DATA_DIR`, or
else `data/` here, which Git ignores. Any folder works, including one that a cloud drive
keeps in sync. Use the same folder each time, because it holds the record of what you
already have.

## What is downloaded

Only what you ask for. `resources` lists every file in a filing with its type, size,
status and link; it downloads only the small pages that list them. `get` takes files by
name with `--files`, or a group with `--group`:

| Group | Files |
|---|---|
| `documents` | The filing itself and its exhibits |
| `statements` | The statement pages, their XBRL data, and the filing itself to check them against |
| `default` | Both for a 10-K or 10-Q, and `documents` for other forms |

Images and other files are downloaded only by name. Asking for a type includes its
amendments. Call transcripts are not collected.

Each file has a status:

| Status | Meaning |
|---|---|
| `available` | The SEC has it; it was not requested or never tried |
| `downloaded` | Downloaded by this command |
| `held` | Already here |
| `removed` | Downloaded before, but no longer in the folder |
| `failed` | Requested, but the download failed; `reason` says why |
| `unavailable` | The SEC lists it but has no page for it |

Choosing 3 files of 20 is a success: 3 `downloaded` and 17 `available`. In `filings.csv`
that filing is `part`; one with everything in the `default` group is `yes`.

A file is never downloaded twice. If some files fail, run the same command again and only
those are tried. If you choose single statement pages, `get` names what else
`statements.py` needs, and downloads it only if you ask.

**What to keep is up to you.** This tool never deletes, moves or expires a file. If you
remove originals, asking by type does not bring them back; naming the filing or the file
does. Statements and text copies already made stay as they are. If you move the files,
move `filings.csv`, `companies.csv` and the lists in `raw/` with them.

To check every saved file for damage, without going online:

```bash
python3 download.py verify
```

`get` also checks the filings you ask for. A damaged file is reported, kept under another
name ending in `.replaced-` and the time, and downloaded again. The scripts read only files
in `manifest.csv`, which never lists the kept copy; `raw/replaced.csv` does.

Ten years of the `standard` group for Nike is 101 filings: about 7 minutes and 290 MB. One
year of JPMorgan Chase is 10 filings: under a minute and 118 MB. Listing takes seconds.

## For agents and programs

Every command takes `--json`. Standard output is then one object, and messages go to
standard error:

```json
{"ok": true, "problem": null, "result": []}
```

`ok` is false, and the exit code 1, if something failed or is missing; `problem` says what.
A mistake in the command itself, such as an unknown option, prints no object and exits
with 2. The same can be
called from Python: once a company has been listed, `Coverage(folder)` in `download.py`
has `refresh`, `select`, `resources` and `get`, and the other scripts have `build(folder)`. A request that cannot
be met raises `RequestError`. An agent needs Python, `SEC_USER_AGENT`, and a network that
allows `www.sec.gov` and `data.sec.gov`.

## The data folder

| File | Contents |
|---|---|
| `companies.csv` | The companies listed, how far back, and when last checked |
| `filings.csv` | Every filing in the period, with a link, and `yes` or `part` if downloaded |
| `raw/<ticker>/<accession>/` | Original files, never edited. XBRL data is gzipped. |
| `raw/manifest.csv` | The link, time and SHA-256 checksum of every original |
| `raw/replaced.csv` | Damaged or different copies that were kept, with checksums |
| `raw/requests.csv` | What was asked for, when, and whether it was downloaded |
| `output/statements/<ticker>/` | One CSV of statements per filing, and one of checks |
| `output/text/<ticker>/` | Text copies, for searching only |
| `output/documents.csv` | Every document, with its link and status |
| `output/inventory/<ticker>/` | One CSV per filing: every document, SEC page and table |
| `output/inventory.csv` | Counts for each filing |

## Statements

The source is the set of statement pages the SEC makes for each 10-K and 10-Q. A page is
used if either of the SEC's two labels, its menu category or the type in its long name,
says it is a statement. Other forms, such as a foreign company's 20-F, are not extracted.

**A clean result covers only the pages that were read.** The `coverage` check says how many
were. A statement page that was asked for, by `--group` or as part of the whole filing,
but is not there is `missing`. One that was never asked for is `not requested`, which is
not an error. Both come with the command to fetch it.

`row_type` says what each row of the CSV is:

| `row_type` | Meaning | `value` and `check_status` |
|---|---|---|
| `value` | A number | Filled in, but `value` is blank if ambiguous or unreadable |
| `text` | A cell the company filed as text, such as the name of an accounting standard | Blank |
| `heading`, `section`, `footnote` | Labels and notes on the page | Blank |

For the numbers:

- `displayed` is the text on the page. `value` is that number in full, with the printed
  sign. `filed_value` is the company's tagged figure, whose sign can differ.
- `check_status` is `passed`, `flagged` (the number differs from the filed data or could
  not be read) or `ambiguous` (it does not lead to exactly one filed figure; `displayed`
  is kept and `value` is blank).
- `row`, `column`, `level`, `section` and `column_heading` keep the layout.
- `dimensions` is blank for whole-company figures. The same tag can appear twice on a
  page, so do not look figures up by tag alone.
- Opening balances carry their own date, not the column's.

`<accession>_checks.csv` lists what was checked:

| `check` | What it covers | `status` can be |
|---|---|---|
| `page` | Each number against the company's tagged data | `passed`, `flagged`, `ambiguous`, `missing`, `not requested` |
| `printed statement` | The page against the printed document | `passed`, `flagged`, `ambiguous`, `information`, `not tested` |
| `sum` | The company's own sums | `passed`, `flagged`, `not tested` |
| `coverage` | How many statement pages were read, and how many other pages were not | `information` |

`statements.py` ends with exit code 1 if anything is `flagged` or `missing`. `information`
marks figures the SEC's page shows but the printed statement does not. `printed but not
collected` means the reverse, so read the original for those rows. `not tested` marks
sums with a missing part, checks whose file is not held, and documents from before about 2019, whose text is not tagged.

Agreement shows that figures were copied correctly, not that the company tagged them
correctly. Labels can carry additions by the SEC, such as "(in shares)".

Many ambiguous numbers in one filing suggest a reading error in the code. Report those.

## Inventory

`output/inventory/<ticker>/<accession>.csv` has a row for each document in the filing, each
entry in the SEC's list of pages, and each table in the HTML documents. `item_id` stays the
same on every run.

- `retrieval` is the status of the file, as above. `inspection` and `extraction` say
  whether an item was looked into and captured. `reason` says why not. `text copy` means searchable text only, not
  figures.
- `not_extracted` counts the numbers on a page that have no value; `reason` names the rows.
- `tables_inside` is `unknown`, never zero, for what cannot be inspected: images, PDFs,
  plain text, spreadsheets and anything not downloaded.
- `related` shows which statement pages hold a table's tagged numbers. With no tagged
  numbers it is `unknown`. The same number can be on several pages, so it is a pointer,
  not proof that two tables are the same.
- Tables include those used only for layout. `rows`, `numbers`, `label` and `detail` (the
  first lines) help to tell them apart. A table inside another is counted with it.

## Documents

Read and quote the original, not the text copy. `status` in `output/documents.csv` is:

- `saved`: downloaded, with a text copy.
- `garbled` or `images only`: the text cannot be searched reliably. Searches name these
  documents, so that nothing found is not taken for nothing there.
- `link only`: an image.
- `no text` or `damaged`: no text could be made, or the file is not as it was saved.
- `missing`: requested, but not downloaded. `not requested`: never asked for.
- `removed`: the original is no longer in the folder. Its text copy is still searched.

## Tests

```bash
python3 -m unittest discover -s tests -t .
```

They run offline on the filings in `tests/data` (12 MB; for new cases add a short extract,
not a whole filing). `tests/answer_key.csv` holds figures
copied by hand from Netflix and JPMorgan Chase filings; never edit it to make a test pass.
[Financial-Data-Pilot.md](Financial-Data-Pilot.md) is the plan for the original pilot,
which this tool has replaced.

## Licence and disclaimer

The [MIT licence](LICENSE) covers this project's own code and documentation. It does not
cover company filings, including those in `tests/data`, which belong to their owners.

This project is not investment advice and may contain errors; check the original filings.
It is not affiliated with or endorsed by the SEC or any company it covers.
