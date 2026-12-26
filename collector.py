"""Steps 2-3: read saved files, extract mapped figures, check them, write the output.

Makes no network calls. Every value comes from a saved SEC file through a row in
mappings.csv. Two candidate values are flagged and neither is chosen; no value is
reported as missing.
"""
import csv
import hashlib
import json
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "output" / "observations.csv"
FIELDS = ["company", "cik", "metric", "value", "unit", "currency", "period_start",
          "period_end", "segments", "tag", "accession_number", "form_type",
          "filing_date", "source", "source_status", "check_status", "formula",
          "input_accession_numbers", "note"]

# How each metric behaves: (kind, unit).
#   instant = balance sheet date; period = the filing's own quarter or year;
#   ytd = cash flow lines, which 10-Qs report for the year to date.
METRICS = {
    "revenue": ("period", "USD"),
    "net_revenue": ("period", "USD"),
    "operating_income": ("period", "USD"),
    "net_income": ("period", "USD"),
    "net_income_to_common_stockholders": ("period", "USD"),
    "diluted_eps": ("period", "USD/share"),
    "diluted_shares": ("period", "shares"),
    "total_assets": ("instant", "USD"),
    "total_liabilities": ("instant", "USD"),
    "total_equity": ("instant", "USD"),
    "separately_presented_interests": ("instant", "USD"),
    "operating_cash_flow": ("ytd", "USD"),
    "purchases_of_property_and_equipment": ("ytd", "USD"),
}
UNITS = {"USD/shares": "USD/share"}  # SEC spelling -> ours
LENGTHS = {"quarter": (80, 100), "six months": (170, 195),
           "nine months": (260, 285), "year": (350, 380)}
QTRS = {"1": "quarter", "2": "six months", "3": "nine months", "4": "year"}
HALF_CENT = Decimal("0.005")
RECAST_LIMIT = Decimal("0.005")  # 0.5%


# ---------------------------------------------------------------- saved files

def read_csv(path, delimiter=","):
    quoting = csv.QUOTE_NONE if delimiter == "\t" else csv.QUOTE_MINIMAL
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f, delimiter=delimiter, quoting=quoting))


def length_class(start, end):
    """'instant', a name from LENGTHS, or None when the length is not allowed."""
    if not start:
        return "instant"
    days = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
    for name, (low, high) in LENGTHS.items():
        if low <= days <= high:
            return name
    return None


def exact_end(ddate, datp):
    """Undo the month-end rounding of a Notes date.

    The SEC guide calls datp a fraction of a month with the sign of (actual -
    rounded). The files hold whole days with the opposite sign, so follow the
    files. Returns None unless datp is a whole number.
    """
    offset = Decimal(datp or "0")
    if offset != offset.to_integral_value():
        return None
    rounded = date(int(ddate[:4]), int(ddate[4:6]), int(ddate[6:]))
    return (rounded - timedelta(days=int(offset))).isoformat()


class Sources:
    """The saved inputs, limited to the filings listed in filings.csv.

    facts[(accession, tag)] and notes[(accession, tag, segments)] hold lists of
    fact dicts: start, end, value, unit, problem.
    """

    def __init__(self, root=ROOT):
        self.companies = {c["company"]: c for c in read_csv(root / "companies.csv")}
        self.filings = read_csv(root / "filings.csv")
        self.mappings = read_csv(root / "mappings.csv")
        self.splits = read_csv(root / "splits.csv")
        self.facts = defaultdict(list)
        self.notes = defaultdict(list)
        self.raw = root / "raw"
        for m in self.mappings:
            if m["metric"] not in METRICS or m["company"] not in self.companies or \
                    m["status"] not in ("mapped", "not_reported") or \
                    m["source"] not in ("company_facts", "notes"):
                raise ValueError(f"bad mapping row: {m}")
        self._verify_checksums()
        for name, company in self.companies.items():
            self._load_facts(name, company["cik"])
        for month in sorted({f["notes_file"] for f in self.filings} - {""}):
            self._load_notes(month)

    def _verify_checksums(self):
        for entry in read_csv(self.raw / "manifest.csv"):
            data = (self.raw / entry["saved_file"]).read_bytes()
            if hashlib.sha256(data).hexdigest() != entry["saved_sha256"]:
                raise ValueError(f"{entry['saved_file']} does not match manifest.csv")

    def _load_facts(self, company, cik):
        wanted = {f["accession_number"]: f for f in self.filings
                  if f["company"] == company}
        text = (self.raw / f"companyfacts_{cik}.json").read_text(encoding="utf-8")
        data = json.loads(text, parse_float=Decimal, parse_int=Decimal)
        for tags in data["facts"].values():
            for tag, body in tags.items():
                for unit, entries in body["units"].items():
                    for e in entries:
                        filing = wanted.get(e["accn"])
                        if filing is None:
                            continue
                        if filing.setdefault("filed", e["filed"]) != e["filed"] or \
                                filing["form_type"] != e["form"]:
                            raise ValueError(f"filing details disagree: {e}")
                        self.facts[e["accn"], tag].append(dict(
                            start=e.get("start", ""), end=e["end"], value=e["val"],
                            unit=UNITS.get(unit, unit), problem=""))
        for accession, filing in wanted.items():
            if "filed" not in filing:
                raise ValueError(f"{accession} is not in Company Facts")

    def _load_notes(self, month):
        wanted = {f["accession_number"]: f for f in self.filings
                  if f["notes_file"] == month}
        table = {t: read_csv(self.raw / f"notes_{month}_{t}.tsv", "\t")
                 for t in ("sub", "num", "dim")}
        filed = {s["adsh"]: s["filed"] for s in table["sub"]}
        for accession, filing in wanted.items():
            if filed.get(accession) != filing["filed"].replace("-", ""):
                raise ValueError(f"{accession} missing or misdated in Notes {month}")
        segments = {d["dimhash"]: d["segments"] for d in table["dim"]}
        periods = defaultdict(set)  # (accession, end, length) -> start dates
        for (accession, _), facts in self.facts.items():
            for f in facts:
                key = accession, f["end"], length_class(f["start"], f["end"])
                periods[key].add(f["start"])
        for r in table["num"]:
            if r["adsh"] not in wanted or r["coreg"] or not r["value"]:
                continue
            end = exact_end(r["ddate"], r["datp"])
            length = "instant" if r["qtrs"] == "0" else QTRS.get(r["qtrs"])
            starts = periods.get((r["adsh"], end, length), set())
            problem = ""
            if len(starts) != 1:
                problem = (f"period not confirmed: {len(starts)} matching start dates "
                           "in Company Facts")
            rounded = f"{r['ddate'][:4]}-{r['ddate'][4:6]}-{r['ddate'][6:]}"
            self.notes[r["adsh"], r["tag"], segments[r["dimh"]]].append(dict(
                start="" if problem else next(iter(starts)), end=end or rounded,
                value=Decimal(r["value"]).normalize(),
                unit=UNITS.get(r["uom"], r["uom"]), problem=problem))

    def candidates(self, accession, mapping):
        if mapping["source"] == "notes":
            return self.notes.get((accession, mapping["tag"], mapping["segments"]), [])
        return self.facts.get((accession, mapping["tag"]), [])


# ---------------------------------------------------------------- extraction

def covers(mapping, end):
    return mapping["first_period"] <= end <= mapping["last_period"]


def new_row(src, filing, metric, segments, **values):
    unit = METRICS[metric][1]
    row = dict.fromkeys(FIELDS, "")
    row.update(
        company=filing["company"], cik=src.companies[filing["company"]]["cik"],
        metric=metric, value=None, unit=unit, segments=segments,
        currency="USD" if unit.startswith("USD") else "",
        accession_number=filing["accession_number"], form_type=filing["form_type"],
        filing_date=filing["filed"], source_status="confirmed", check_status="passed",
        flags=[], notes=[])
    row.update(values)
    return row


def flag(row, reason):
    row["check_status"] = "flagged"
    if reason not in row["flags"]:
        row["flags"].append(reason)


def expected_period(src, filing, metric):
    """(length, start) the filing should report for a metric at its period end."""
    kind = METRICS[metric][0]
    if kind == "instant":
        return "instant", ""
    tags = {m["tag"] for m in src.mappings if m["company"] == filing["company"]
            and m["source"] == "company_facts"}
    starts = defaultdict(set)
    for tag in tags:
        for f in src.facts.get((filing["accession_number"], tag), []):
            length = length_class(f["start"], f["end"])
            if f["end"] == filing["period_end"] and length not in ("instant", None):
                starts[length].add(f["start"])
    if filing["form_type"].startswith("10-K"):
        length = "year"
    elif kind == "period":
        length = "quarter"
    else:
        length = max(starts, key=list(LENGTHS).index, default="quarter")
    found = starts.get(length, set())
    return length, next(iter(found)) if len(found) == 1 else ""


def extract_series(src, filing, metric, segments, mappings):
    """Rows for one metric (and segment) in one filing."""
    end = filing["period_end"]
    accession = filing["accession_number"]
    rows, found = [], defaultdict(list)
    for m in mappings:
        for f in src.candidates(accession, m):
            if covers(m, f["end"]):
                found[f["start"], f["end"], f["problem"]].append((m, f))
    for (start, period_end, problem), hits in sorted(found.items()):
        tags = sorted({m["tag"] for m, _ in hits})
        row = new_row(src, filing, metric, segments, period_start=start,
                      period_end=period_end, tag=";".join(tags),
                      source=hits[0][0]["source"])
        values = sorted({f["value"] for _, f in hits})
        units = sorted({f["unit"] for _, f in hits})
        if len(values) == 1 and len(units) == 1:
            row["value"] = values[0]
        else:
            flag(row, "conflicting values, none chosen: " + " | ".join(
                sorted({f"{f['value']:f} {f['unit']}" for _, f in hits})))
        if units != [row["unit"]]:
            flag(row, f"unexpected unit {', '.join(units)}")
        if problem:
            flag(row, problem)
        if any(m["status"] == "not_reported" for m, _ in hits):
            flag(row, "mapped as not_reported, but the filing has a value")
        rows.append(row)

    length, start = expected_period(src, filing, metric)
    if any(r["period_end"] == end and length_class(r["period_start"], end) == length
           or r["period_end"] == end and r["check_status"] == "flagged" for r in rows):
        return rows
    current = [m for m in mappings if covers(m, end)]
    absent = bool(current) and all(m["status"] == "not_reported" for m in current)
    note = "" if current else "no mapping covers this period; review mappings.csv"
    rows.append(new_row(
        src, filing, metric, segments, period_start=start, period_end=end,
        tag="" if absent else ";".join(m["tag"] for m in current),
        source=mappings[0]["source"],
        check_status="not_reported" if absent else "missing",
        notes=[note] if note else []))
    return rows


def extract(src, cutoff=None):
    rows = []
    for filing in src.filings:
        if cutoff and filing["filed"] > cutoff:
            continue
        series = defaultdict(list)
        for m in src.mappings:
            if m["company"] == filing["company"] and \
                    (m["source"] == "company_facts" or filing["notes_file"]):
                series[m["metric"], bool(m["segments"]), m["segments"]].append(m)
        for (metric, _, segments), mappings in series.items():
            rows += extract_series(src, filing, metric, segments, mappings)
    return rows


def derive_third_quarter(src, rows):
    """Q3 cash flow = nine months less six months, naming both filings."""
    derived = []
    ytd = [r for r in rows if METRICS[r["metric"]][0] == "ytd" and r["period_start"]
           and r["check_status"] != "not_reported"]
    for nine in ytd:
        if length_class(nine["period_start"], nine["period_end"]) != "nine months":
            continue
        match = [r for r in ytd if r["company"] == nine["company"]
                 and r["metric"] == nine["metric"] and r["segments"] == nine["segments"]
                 and r["period_start"] == nine["period_start"]
                 and r["filing_date"] <= nine["filing_date"]
                 and length_class(r["period_start"], r["period_end"]) == "six months"]
        if not match:
            nine["notes"].append("Q3 alone not derived: no saved six-month figure")
            continue
        six = max(match, key=lambda r: (r["filing_date"], r["accession_number"]))
        start = date.fromisoformat(six["period_end"]) + timedelta(days=1)
        row = dict(nine, period_start=start.isoformat(), source="derived",
                   value=None, check_status="passed", flags=[], notes=[],
                   formula=f"nine months to {nine['period_end']} less "
                           f"six months to {six['period_end']}",
                   input_accession_numbers=";".join(
                       [nine["accession_number"], six["accession_number"]]))
        if nine["value"] is not None and six["value"] is not None:
            row["value"] = nine["value"] - six["value"]
        for reported in rows:
            if reported["source"] != "derived" and same_series(reported, row) and \
                    reported["accession_number"] == row["accession_number"] and \
                    reported["period_start"] == row["period_start"] and \
                    reported["period_end"] == row["period_end"] and \
                    None not in (reported["value"], row["value"]):
                unit = Decimal(src.companies[row["company"]]["rounding_unit"])
                if abs(reported["value"] - row["value"]) > 2 * unit:
                    for r in (reported, row, nine, six):
                        flag(r, "derived and reported quarter disagree")
        row["inputs"] = [nine, six]
        derived.append(row)
    return derived


# ---------------------------------------------------------------- splits

def split_ratio(src, company, filed, as_of):
    ratio = Decimal(1)
    for s in src.splits:
        if s["company"] == company and filed < s["effective_date"] <= as_of:
            ratio *= Decimal(s["ratio"])
    return ratio


def split_adjusted(src, row, as_of):
    """Calculated on request only; never written to observations.csv."""
    ratio = split_ratio(src, row["company"], row["filing_date"], as_of)
    if row["unit"] == "USD/share":
        return row["value"] / ratio
    if row["unit"] == "shares":
        return row["value"] * ratio
    return row["value"]


def cents(value):
    return value.quantize(Decimal("0.01"), ROUND_HALF_UP)


# ---------------------------------------------------------------- checks

def same_series(a, b):
    return all(a[k] == b[k] for k in ("company", "metric", "segments"))


def check_period_length(src, rows):
    for r in rows:
        if r["value"] is not None and r["period_start"] and \
                length_class(r["period_start"], r["period_end"]) is None:
            flag(r, "period length outside the allowed ranges")
        if r["value"] is not None and not r["period_start"] and \
                METRICS[r["metric"]][0] != "instant":
            flag(r, "period start unknown")


def by_filing_period(rows):
    """{(company, accession, start, end): {metric: row}} for whole-company figures."""
    groups = defaultdict(dict)
    for r in rows:
        if r["value"] is not None and not r["segments"] and r["source"] != "derived":
            key = (r["company"], r["accession_number"], r["period_start"],
                   r["period_end"])
            groups[key][r["metric"]] = r
    return groups


def check_balance_sheet(src, rows):
    needed = ("total_assets", "total_liabilities", "total_equity")
    for (company, *_), group in by_filing_period(rows).items():
        present = [group[m] for m in needed if m in group]
        if len(present) == 3:
            assets, liabilities, equity = (r["value"] for r in present)
            other = group.get("separately_presented_interests")
            gap = assets - liabilities - equity - (other["value"] if other else 0)
            if abs(gap) > 2 * Decimal(src.companies[company]["rounding_unit"]):
                for r in present + ([other] if other else []):
                    flag(r, f"balance sheet does not balance by {gap:f}")
        else:
            for r in present:
                r["notes"].append("balance sheet not checked: incomplete for this date")


def check_shares(src, rows, income_metric=None):
    """EPS x shares against net income after the allocation to participating
    securities. Uses that line if the company has it mapped, else net income."""
    mapped = {(m["company"], m["metric"]) for m in src.mappings}
    for (company, *_), group in by_filing_period(rows).items():
        metric = income_metric or "net_income_to_common_stockholders"
        if (company, metric) not in mapped and income_metric is None:
            metric = "net_income"
        trio = [group.get(m) for m in ("diluted_eps", "diluted_shares", metric)]
        if None in trio:
            for r in trio:
                if r:
                    r["notes"].append("share check not run: a figure is absent")
            continue
        eps, shares, income = (r["value"] for r in trio)
        last_digit = Decimal(src.companies[company]["share_rounding_unit"])
        allowed = HALF_CENT * shares + last_digit / 2 * abs(eps)
        gap = eps * shares - income
        if abs(gap) > allowed:
            for r in trio:
                flag(r, f"EPS x shares differs from {metric} by {gap:.0f}, "
                        f"allowed {allowed:.0f}")


def prior_comparable(row, rows):
    """Same series and filing: the previous balance sheet date, or the same
    length of period ending a year earlier."""
    end = date.fromisoformat(row["period_end"])
    length = length_class(row["period_start"], row["period_end"])
    best = None
    for r in rows:
        if r["value"] is None or not same_series(r, row) or \
                r["accession_number"] != row["accession_number"] or \
                (r["source"] == "derived") != (row["source"] == "derived") or \
                length_class(r["period_start"], r["period_end"]) != length:
            continue
        gap = (end - date.fromisoformat(r["period_end"])).days
        if (gap > 0 if length == "instant" else 350 <= gap <= 380) and \
                (best is None or r["period_end"] > best["period_end"]):
            best = r
    return best


def check_scale(src, rows):
    for r in rows:
        if r["value"] is None:
            continue
        prior = prior_comparable(r, rows)
        if prior is None:
            r["notes"].append("scale not checked: no earlier period in this filing")
            continue
        new, old = abs(r["value"]), abs(prior["value"])
        if new > 10 * old or old > 10 * new:
            flag(r, f"moved more than tenfold from {prior['value']:f} "
                    f"at {prior['period_end']}")


def check_tag_change(src, rows, cutoff=None):
    series = defaultdict(list)
    for m in src.mappings:
        if m["status"] == "mapped":
            series[m["company"], m["metric"], m["source"], m["segments"]].append(m)
    for (company, metric, _, segments), maps in series.items():
        maps.sort(key=lambda m: m["first_period"])
        for old, new in zip(maps, maps[1:]):
            if old["tag"] == new["tag"]:
                continue
            filings = [f for f in src.filings if f["company"] == company
                       and not (cutoff and f["filed"] > cutoff)]
            shared, agree = 0, True
            for early in filings:
                for late in filings:
                    if early["filed"] >= late["filed"]:
                        continue
                    for a in src.candidates(early["accession_number"], old):
                        for b in src.candidates(late["accession_number"], new):
                            if (a["start"], a["end"]) != (b["start"], b["end"]):
                                continue
                            shared += 1
                            agree &= not differs(src, company, a["unit"],
                                                 a["value"], early["filed"],
                                                 b["value"], late["filed"])
            if shared and agree:
                continue
            reason = "disagree" if shared else "share no period to compare"
            for r in rows:
                if (r["company"], r["metric"], r["segments"]) == \
                        (company, metric, segments) and r["tag"] == new["tag"]:
                    flag(r, f"tag change: {old['tag']} and {new['tag']} {reason}")


def differs(src, company, unit, first, first_filed, latest, latest_filed):
    """True if two reports of one figure differ by more than 0.5% after splits."""
    ratio = split_ratio(src, company, first_filed, latest_filed)
    if unit == "USD/share":
        first = first / ratio
    elif unit == "shares":
        first = first * ratio
    allowed = RECAST_LIMIT * abs(first)
    if unit == "USD/share":
        allowed += HALF_CENT
    return abs(latest - first) > allowed


def check_recast(src, rows):
    groups = defaultdict(list)
    for r in rows:
        if r["value"] is not None and r["source"] != "derived":
            groups[r["company"], r["metric"], r["segments"], r["period_start"],
                   r["period_end"]].append(r)
    for versions in groups.values():
        versions.sort(key=lambda r: (r["filing_date"], r["accession_number"]))
        first, latest = versions[0], versions[-1]
        if first is not latest and differs(
                src, first["company"], first["unit"], first["value"],
                first["filing_date"], latest["value"], latest["filing_date"]):
            for r in (first, latest):
                flag(r, f"recast: first reported {first['value']:f}, "
                        f"latest {latest['value']:f}")


def check_split_day(src, rows):
    for r in rows:
        for s in src.splits:
            if r["company"] == s["company"] and r["unit"] in ("USD/share", "shares") \
                    and r["filing_date"] == s["effective_date"]:
                flag(r, "filed on a split's effective date; basis unclear")


def check_cutoff(rows, cutoff):
    for r in rows:
        if cutoff and r["filing_date"] > cutoff:
            flag(r, f"filed after the cutoff {cutoff}")


# ---------------------------------------------------------------- pipeline

def collect(src, cutoff=None):
    """All observations, using only filings made on or before the cutoff."""
    rows = extract(src, cutoff)
    derived = derive_third_quarter(src, rows)
    rows += derived
    check_period_length(src, rows)
    check_balance_sheet(src, rows)
    check_shares(src, rows)
    check_scale(src, rows)
    check_tag_change(src, rows, cutoff)
    check_recast(src, rows)
    check_split_day(src, rows)
    check_cutoff(rows, cutoff)
    for r in derived:  # last, so that a problem found in an input carries over
        if any(i["check_status"] != "passed" for i in r.pop("inputs")):
            flag(r, "an input is flagged")
    order = list(METRICS)
    companies = list(src.companies)
    rows.sort(key=lambda r: (companies.index(r["company"]), r["filing_date"],
                             r["accession_number"], order.index(r["metric"]),
                             r["segments"], r["period_end"], r["period_start"],
                             r["source"]))
    return rows


def latest_as_of(src, company, metric, start, end, as_of):
    """The most recent whole-company figure on file at as_of, or None."""
    hits = [r for r in collect(src, as_of) if (r["company"], r["metric"], r["segments"],
            r["period_start"], r["period_end"]) == (company, metric, "", start, end)
            and r["source"] != "derived"]
    return max(hits, key=lambda r: r["filing_date"], default=None)


def write(rows, path=OUTPUT):
    path.parent.mkdir(exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, FIELDS, lineterminator="\n", extrasaction="ignore")
        writer.writeheader()
        for r in rows:
            value = "" if r["value"] is None else f"{r['value']:f}"
            writer.writerow(dict(r, value=value, note="; ".join(r["flags"] + r["notes"])))


def main():
    rows = collect(Sources())
    write(rows)
    counts = Counter(r["check_status"] for r in rows)
    print(f"{len(rows)} observations written to {OUTPUT.relative_to(ROOT)}")
    for status in ("passed", "flagged", "missing", "not_reported"):
        print(f"  {status}: {counts[status]}")


if __name__ == "__main__":
    main()
