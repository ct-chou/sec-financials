# Financial data collector: pilot spec

**Draft 0.4 • 26 December 2026 • Answer key completed. Ready to build the pilot**

## Goal

Collect reported financial data for equity research so that the same saved inputs always give the same output, and nothing wrong passes silently. Expected load is 1-2 companies a day, growing to 10-30 companies in total.

## Decisions

| Data | Source | When |
|---|---|---|
| Whole-company figures | SEC Company Facts (one JSON file per company) | Pilot |
| Segment, region, product and custom-tagged figures | SEC Financial Statement and Notes files (monthly) | Pilot |
| The same breakdowns on filing day | Pinned EdgarTools, provisional until the Notes files confirm them | After the pilot |
| TSMC and similar issuers | Manual entry with a second check | After the pilot |

- Agents read and interpret filings. They never write numbers into the dataset.
- Out of scope for now: scheduling, SQLite, a guidance table, a general historical query tool.

## Rules

1. **Download, then parse.** Save each source file with its URL, retrieval time and SHA-256 checksum. Parsing reads only saved files and makes no network calls.
2. **Never guess.** No fuzzy matching and no AI-chosen values. Two candidate values means `flagged`. No value means `missing`. Never substitute zero.
3. **Mappings are reviewed data.** A person approves every change to `mappings.csv`.
4. **Keep every version of a number.** Later filings add rows; they never overwrite.
5. **Store only what was reported.** Split-adjusted figures are calculated on request and never saved in `observations.csv`.
6. **Few dependencies.** Use the Python standard library for the pilot. Pin and hash anything added later.

## Files

```
raw/                    saved SEC files and manifest.csv
companies.csv           name, CIK, rounding unit (Netflix: thousands, JPMorgan: millions)
mappings.csv            what to extract
splits.csv              company, effective date, ratio, source
answer_key.csv          hand-transcribed figures
output/observations.csv
```

**`mappings.csv`:** company, metric, status (`mapped` / `not_reported`), source, tag, segments, first period, last period.

- `segments` holds the exact text from the Notes files' `segments` field, such as `LegalEntity=Xyz;Scenario=Restated;`. Leave it blank for whole-company figures. Match the full text, not the `dimh` hash.
- Notes rows must have a blank `coreg` (the consolidated company).
- Use `not_reported` when a company does not disclose a metric. Reconfirm it at each new 10-K.

**`observations.csv`:** company, CIK, metric, value, unit, currency, period start (blank for balance sheet items), period end, segments, tag, accession number, form type, filing date, source, source status (`provisional` / `confirmed`), check status (`passed` / `flagged` / `missing` / `not_reported`), formula, input accession numbers, note.

For derived values, fill in the formula and every input's accession number. The row's own accession number and filing date come from the latest input, so cutoffs still work.

**`manifest.csv`:** URL, retrieval time and checksum of the original file. For Notes files, also the checksum of the saved subset and the filter used (`cik in {1065280, 19617}`).

## Split adjustment

Apply a split only when **filing date < split effective date ≤ as-of date**. Divide per-share figures by the ratio and multiply share counts by it. Flag any filing made on the effective date itself. This stops figures that a later filing already restated from being adjusted twice.

## Dates in the Notes files

`ddate` is rounded to a month end. Recover the exact end date from `datp`, the stored offset. Take the start date from the saved Company Facts entries with the same accession number, end date and length. If there is not exactly one match, flag it.

## Checks

| Check | Flag when |
|---|---|
| Period length | Outside 80-100 days (quarter), 170-195 (six months), 260-285 (nine months) or 350-380 (year) |
| Balance sheet | Assets differ from liabilities plus equity and separately presented interests by more than 2 rounding units |
| Share and unit sanity | Diluted EPS × diluted shares differs from net income to common stockholders by more than rounding explains: 0.005 × shares, plus half the shares' last printed digit × EPS |
| Scale | The absolute value moves more than tenfold from the prior comparable period |
| Tag change | The old tag in the earlier filing and the new tag in the later filing disagree for the same period, or no such period exists |
| Recast | First-reported and latest-reported values for one period differ by more than 0.5%. Adjust per-share figures for splits first, and allow 0.005 for rounding |
| Cutoff | A historical view includes anything filed after its cutoff date |

- Do not add a percentage allowance to the balance sheet or share checks. It hides real errors at large companies.
- For the share check, use net income **after** the allocation to participating securities. JPMorgan calls this "net income applicable to common stockholders", not "to common equity".
- The scale check will be noisy near zero. Tune it only after seeing pilot results.
- Growth rates use two periods from the same filing.
- In historical views, ignore the Company Facts `frame` field (it points to the newest filing) and the Notes `prevrpt` field (it reveals later amendments).

## Pilot

Netflix and JPMorgan Chase, one annual and one Q3 filing each.

1. **Commit `answer_key.csv` before any extraction runs.** Chris transcribed it by hand from the original filings. Never edit it to make a test pass; raise any disagreement with Chris.
2. **Connection test.** Download one Company Facts file. Stop here if the SEC refuses the connection.
3. **Core figures.** Extract the same 40 figures by accession number.
4. **Breakdowns.** Extract the two breakdown figures from the Notes files: January 2026 for Netflix, February 2026 for JPMorgan.
5. **Challenge tests.** Run the tests below.
6. **Repeat.** Run twice on the same saved files and compare outputs, excluding run timestamps.

### Challenge tests

| Test | Expected result |
|---|---|
| Netflix 2024 diluted EPS as of 1 December 2025 | Reported 19.83, split-adjusted 1.98 |
| The same figure as of 1 February 2026 | Latest reported 1.98, split-adjusted 1.98. It is not divided again |
| Netflix 2024 diluted EPS, first versus latest filing | Both kept. They agree after split adjustment, so no flag |
| Netflix Q3 operating cash flow | Nine months less six months, matching a hand calculation, with both accession numbers. The nine-month figure is never labeled Q3 |
| JPMorgan share check using net income to common *equity* | Flagged |
| One value multiplied by 1,000 | Flagged |
| A second, conflicting value for one metric | Flagged, with neither chosen |
| A filing dated one day after the cutoff | Excluded |

### Pass or stop

**Pass:** no silent errors, every challenge test behaves as expected, both runs are identical, and every extracted value has an accession number.

**Stop and rethink if** any material error passes silently, or more than 4 of the 40 figures need a manual fix beyond choosing the tag. If only the breakdowns fail, test pinned EdgarTools for that layer alone.

**After a pass:** run Nike without changing the code, only its mappings. It is the first company the code has not been tuned on.

## Running it on Claude Code in the cloud

- Keep credentials and contact details out of the repository. Cloud machines are temporary, so commit and push code, saved inputs and outputs before leaving a session.
- In the cloud environment, set **Network access** to **Limited** and add `data.sec.gov` and `www.sec.gov` under **Allowed domains**. GitHub needs no entry; it uses a separate proxy.
- Set an environment variable, such as `SEC_USER_AGENT`, holding a name and contact email. The SEC asks automated tools to identify themselves. Stay under 10 requests a second.
- Monthly Notes files can exceed 300 MB. Do not commit them. Commit only the rows for covered companies; those rows become the saved input.
- Give the environment no brokerage, AI or Drive credentials.

## Answer key

`answer_key.csv` has 45 rows: 40 core figures and 5 extras. Each has its company, metric, period, filing and unit.

- `value_as_printed` is the number on the page. `value` is the same number in full dollars or shares. Compare against `value`.
- `not_reported` (4 JPMorgan rows) means the filing has no such line. The collector should return `not_reported`, not `missing`.
- **Signs:** purchases of property and equipment are negative here, as printed. Company Facts stores them as positive, so reverse the sign before comparing.
- **History:** a consistency check found 4 figures copied from the wrong column (3 Netflix cash flow figures and JPMorgan's 2025 diluted shares). Chris corrected them from the filings before any code was written.

## References

- [SEC APIs, including Company Facts](https://www.sec.gov/search-filings/edgar-application-programming-interfaces)
- [SEC Financial Statement and Notes files](https://www.sec.gov/data-research/sec-markets-data/financial-statement-notes-data-sets) and [field guide](https://www.sec.gov/files/aqfsn_1.pdf)
- [Netflix FY2025 10-K](https://www.sec.gov/Archives/edgar/data/1065280/000106528026000034/nflx-20251231.htm)
- [JPMorgan FY2025 10-K](https://www.sec.gov/Archives/edgar/data/19617/000162828026008131/jpm-20251231.htm)
- [EdgarTools](https://github.com/dgunning/edgartools), for the later phase
- [Claude Code cloud environments](https://code.claude.com/docs/en/cloud-environments)
