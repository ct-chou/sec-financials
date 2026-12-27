# Proposal: a separate comparison tool

**Design only. Nothing here is built.**

A read-only script, `compare.py`, that puts figures from two filings side by side. It
finds differences. It does not explain them, choose between figures or change any file.
Extraction does not depend on it.

## Use

```
python3 compare.py NFLX ACCESSION_1 ACCESSION_2 --as-of 2026-01-23
```

- It reads `filings.csv` and `output/statements/`. It never goes online.
- `--as-of` is required. A filing accepted after the end of that day, New York time, is
  refused, not skipped quietly. A filing with no acceptance time is refused too.
- Comparing with later evidence on purpose needs `--retrospective`. That goes to a
  separate file whose name says so.

## Matching

Two figures are paired only if the tag, period, `dimensions` and unit are all the same and
each filing has exactly one such figure. Labels are shown but not used to match.

| Result | Meaning |
|---|---|
| `same` | Equal values |
| `differs` | Paired, with different values |
| `only in first`, `only in second` | No figure with the same tag, period, dimensions and unit |
| `ambiguous` | More than one candidate, or a figure with no value; all are shown |

Rounding is not smoothed over: a figure in millions and one in thousands show as `differs`
with both scales.

## Output

One row per pair or unmatched figure: result, tag, period, dimensions and unit; then for
each filing the accession, acceptance time, label, `displayed`, `value`, `filed_value`,
`check_status`, page, row, column and link. A `basis` column quotes the filing's own words
if the agent supplies them. The tool leaves it blank.

It also names each filing's statement pages that were not read, from
`output/inventory.csv`, so that a missing figure is not taken for a dropped one.

## Example: Netflix diluted EPS, third quarter of 2025

| | First | Second |
|---|---|---|
| Filing | 10-Q, 0001065280-25-000406 | Earnings letter (8-K), 0001065280-26-000033 |
| Accepted, New York time | 2025-10-22 16:02:46 | 2026-01-20 16:07:54 |
| Period | 2025-07-01 to 2025-09-30 | Quarter ended 30 September 2025 |
| Diluted EPS | $5.87 | $0.59 |
| Where | R2.htm, row 16, column 1 | Exhibit 99.1, `ex991_q425.htm` |
| Basis, in the filing's words | Not stated on the page | "retroactively adjusted to reflect the ten-for-one forward stock split" effected on November 14, 2025 |

- As of 31 December 2025, only $5.87 exists. The letter is refused.
- As of 23 January 2026, both can be shown.
- The letter has no tagged data, so the tool cannot pair this example by itself. The first
  version would show the 10-Q figure and list the letter as "no extracted figures". The
  agent finds $0.59 with `documents.py find` and records the pairing.

## Who decides

| Tool | Agent | Chris |
|---|---|---|
| Shows both figures, where they are and when they were accepted | Investigates why they differ, picks a basis, records the evidence, the alternative and the effect | Approves standing policies and final conclusions |

## To decide before building

1. Should letters and other untagged documents be compared at all, or only tagged
   statements? The proposal starts with tagged statements.
2. Should a figure that moved to a different tag stay unmatched? The proposal says yes.
