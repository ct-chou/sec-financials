"""Phase 1 acceptance tests for statements.py.

Run: python3 -m unittest -v test_statements
"""
import re
import unittest
from collections import Counter
from decimal import Decimal

import statements as s

KEY = s.read_csv(s.ROOT / "answer_key.csv")
CIKS = {c["company"]: c["cik"] for c in s.read_csv(s.ROOT / "companies.csv")}
INFO = [f for f in s.read_csv(s.ROOT / "filings.csv") if f["statements"]]
FILINGS = {f["accession_number"]: s.Filing(f, CIKS[f["company"]]) for f in INFO}
RESULTS = {a: s.process(f) for a, f in FILINGS.items()}
NFLX = "0001065280-26-000034"
JPM = "0001628280-26-008131"
# Numbers known to be unconfirmed: share counts on rows the SEC's page does not date.
UNDATED = {("0000104169-25-000191", "R5.htm", row, shown) for row, shown in (
    (2, "8,054"), (22, "8,049"), (36, "8,035"), (48, "8,034"), (49, "8,024"),
    (68, "7,986"), (81, "7,975"), (92, "7,972"))}
NOTE = ("Shown as printed. No date was found for this row and column, so it could not "
        "be confirmed. Check the original.")
CELL = re.compile(r'(<td class="nump?">)([^<]*\d[^<]*)')


class Altered:
    """A filing with some of its pages, or its document, replaced."""

    def __init__(self, accession, pages=None, **values):
        self.original, self.pages_text = FILINGS[accession], pages or {}
        self.__dict__.update(values)

    def __getattr__(self, name):
        return getattr(self.original, name)

    def read(self, name):
        text = self.pages_text.get(name)
        if text is None:
            return self.original.read(name)
        if text == "missing":
            raise FileNotFoundError(name)
        return text.encode()


def page_text(accession, name):
    return FILINGS[accession].read(name).decode()


def page_named(accession, words):
    return next(p["HtmlFileName"] for p in FILINGS[accession].pages
                if words in p["ShortName"].lower()
                and "parenthetical" not in p["ShortName"].lower())


def values(rows):
    return [r for r in rows if r["row_type"] == "value"]


def flagged(checks, check):
    return [c["detail"] for c in checks if c["check"] == check and
            c["status"] == "flagged"]


class Reproduction(unittest.TestCase):
    def test_only_known_numbers_are_flagged(self):
        found = set()
        for accession, (rows, checks) in RESULTS.items():
            self.assertGreater(len(values(rows)), 300, accession)
            bad = [r for r in values(rows) if r["check_status"] != "passed"]
            found |= {(accession, r["page"], r["row"], r["displayed"]) for r in bad}
            for r in bad:  # shown as printed, with nothing filled in
                self.assertEqual((r["value"], r["period_end"], r["note"]),
                                 ("", "", NOTE))
            expected = {"0000104169-25-000191": 3}  # one page, two printed figures
            self.assertEqual(len([c for c in checks if c["status"] == "flagged"]),
                             expected.get(accession, 0), accession)
        self.assertEqual(found, UNDATED)

    def test_reason_for_a_flag(self):
        reader = s.PageReader(FILINGS[NFLX], FILINGS[NFLX].pages[0])
        for tag, period, count, words in (
                ("us-gaap_Assets", ("2025-01-01", "2025-12-31", None), 0, "No date"),
                ("us-gaap_Assets", (None, "2030-12-31", "2030-12-31"), 0,
                 "No tagged figure"),
                ("us-gaap_NetIncomeLoss", (None, None, None), 0, "No date"),
                ("us-gaap_NetIncomeLoss", ("2030-01-01", "2030-12-31", None), 0,
                 "No tagged figure"),
                ("us-gaap_Assets", (None, "2025-12-31", "2025-12-31"), 2,
                 "2 tagged figures")):
            self.assertIn(words, reader.unconfirmed(tag, period, count))

    def test_every_page_and_printed_statement_is_covered(self):
        for accession, (rows, checks) in RESULTS.items():
            self.assertEqual({r["page"] for r in rows},
                             {p["HtmlFileName"] for p in FILINGS[accession].pages})
            printed = [c for c in checks if c["check"] == "printed statement"
                       and c["status"] == "passed"]
            unconfirmed = accession in {u[0] for u in UNDATED}  # its equity statement
            self.assertEqual(len(printed), 4 if unconfirmed else 5)

    def test_page_text_can_be_rebuilt_in_order(self):
        """Labels and numbers, in order, exactly as on the SEC's page."""
        for accession, (rows, _) in RESULTS.items():
            for page in {r["page"] for r in rows}:
                expected = []
                body = page_text(accession, page).split('class="report"')[1]
                for row in re.findall(r"<tr class=.*?</tr>", body.split("</table>")[0],
                                      re.S):
                    for cell in re.findall(r"<td class=\"(?:pl|num|text)[^>]*>(.*?)</td>",
                                           row, re.S):
                        text = s.clean(s.html.unescape(re.sub(r"<[^>]+>", " ", cell)))
                        if text:
                            expected.append(text)
                found, last = [], None
                for r in (r for r in rows if r["page"] == page
                          and r["row_type"] != "footnote"):
                    if r["row"] != last:
                        found.append(r["label"])
                        last = r["row"]
                    if r["displayed"]:
                        found.append(r["displayed"])
                self.assertEqual(found, expected, f"{accession} {page}")

    def test_answer_key_figures_with_their_printed_sign(self):
        tags = {(m["company"], m["metric"]): m["tag"] for m in
                s.read_csv(s.ROOT / "mappings.csv") if not m["segments"]}
        tested = 0
        for k in KEY:
            if k["accession_number"] not in RESULTS or k["segment"] or \
                    k["status"] != "reported":
                continue
            hits = {r["value"] for r in RESULTS[k["accession_number"]][0]
                    if r["row_type"] == "value" and not r["dimensions"]
                    and r["tag"].split("_", 1)[1] == tags[k["company"], k["metric"]]
                    and (r["period_start"], r["period_end"]) ==
                    (k["period_start"], k["period_end"])}
            self.assertEqual(hits, {Decimal(k["value"])}, k)
            tested += 1
        self.assertEqual(tested, 38)

    def test_opening_cash_is_dated_to_the_prior_year_end(self):
        for accession in (NFLX, JPM):
            rows = [r for r in values(RESULTS[accession][0])
                    if r["page"] == page_named(accession, "cash flows")
                    and "beginning" in r["label"]]
            self.assertEqual([r["period_end"] for r in rows],
                             ["2024-12-31", "2023-12-31", "2022-12-31"])

    def test_equity_rows_take_their_period_from_the_balances_around_them(self):
        rows = [r for r in values(RESULTS[NFLX][0]) if r["label"] == "Net income"
                and r["page"] == page_named(NFLX, "equity") and r["column"] == 1]
        self.assertEqual([(r["period_start"], r["period_end"]) for r in rows],
                         [(f"{y}-01-01", f"{y}-12-31") for y in (2023, 2024, 2025)])

    def test_same_tag_in_a_breakdown_is_kept_apart(self):
        rows = [r for r in values(RESULTS[JPM][0]) if r["tag"] == "us-gaap_Assets"
                and r["page"] == page_named(JPM, "balance sheets")
                and r["period_end"] == "2025-12-31"]
        self.assertEqual(len(rows), 2)
        self.assertEqual([bool(r["dimensions"]) for r in rows], [False, True])
        self.assertTrue(rows[1]["section"])

    def test_no_company_is_named_in_the_code(self):
        code = (s.ROOT / "statements.py").read_text().lower()
        for word in ("netflix", "nflx", "jpm", "morgan", *CIKS.values()):
            self.assertNotIn(word, code)


class Corruption(unittest.TestCase):
    """Damage the saved inputs and make sure it shows."""

    def every_cell(self, change):
        """Apply change to every number of every page; count what is not flagged."""
        missed, tested = [], 0
        for accession, filing in FILINGS.items():
            pages = {}
            for p in filing.pages:
                name = p["HtmlFileName"]
                pages[name] = CELL.sub(lambda m: m[1] + change(m[2]),
                                       page_text(accession, name))
            before = values(RESULTS[accession][0])
            after = values(s.process(Altered(accession, pages))[0])
            self.assertEqual(len(before), len(after))
            for old, new in zip(before, after):
                if old["displayed"] == new["displayed"]:
                    continue
                tested += 1
                if new["check_status"] == "passed":
                    missed.append((accession, new["page"], new["label"]))
        self.assertGreater(tested, 1500)
        return missed

    def test_last_digit_changed(self):
        self.assertEqual(self.every_cell(lambda t: re.sub(
            r"\d(?=\D*$)", lambda m: str((int(m[0]) + 1) % 10), t)), [])

    def test_sign_flipped(self):
        def flip(text):
            if not re.search("[1-9]", text):
                return text  # zero has no sign
            if "(" in text:
                return re.sub("[()]", "", text)
            return re.sub(r"([\d,.]+)", r"(\1)", text)
        self.assertEqual(self.every_cell(flip), [])

    def test_unreadable_number(self):
        self.assertEqual(self.every_cell(lambda t: t + "x"), [])

    def test_wrong_scale(self):
        page = page_named(NFLX, "balance sheets")
        text = page_text(NFLX, page).replace("$ in Thousands", "$ in Millions")
        rows, checks = s.process(Altered(NFLX, {page: text}))
        self.assertGreater(len([r for r in rows if r["check_status"] == "flagged"]), 40)
        self.assertTrue(flagged(checks, "page"))

    def test_swapped_years(self):
        page = page_named(NFLX, "cash flows")
        text = page_text(NFLX, page)
        for old, new in (("31, 2025<", "31, X<"), ("31, 2024<", "31, 2025<"),
                         ("31, X<", "31, 2024<")):
            text = text.replace(old, new)
        rows, _ = s.process(Altered(NFLX, {page: text}))
        self.assertGreater(len([r for r in rows if r["check_status"] == "flagged"]), 50)

    def test_missing_page(self):
        page = page_named(JPM, "statements of income")
        _, checks = s.process(Altered(JPM, {page: "missing"}))
        self.assertEqual(len(flagged(checks, "page")), 1)

    def test_missing_row(self):
        page = page_named(NFLX, "cash flows")
        text = page_text(NFLX, page)
        row = next(r for r in re.findall(r"<tr class=.*?</tr>", text, re.S)
                   if "AdditionstoStreamingContentAssets" in r)
        _, checks = s.process(Altered(NFLX, {page: text.replace(row, "")}))
        self.assertEqual(len(flagged(checks, "printed statement")), 3)

    def test_printed_number_differs(self):
        document = FILINGS[NFLX].document
        self.assertIn(">55,596,993<", document)
        _, checks = s.process(Altered(
            NFLX, document=document.replace(">55,596,993<", ">55,596,994<")))
        self.assertTrue(flagged(checks, "printed statement"))

    def test_conflicting_filed_values(self):
        facts = s.defaultdict(lambda: s.defaultdict(set), FILINGS[NFLX].facts)
        context = ("", "2025-12-31", ())
        value, unit, decimals = next(iter(facts["us-gaap_Assets"][context]))
        facts["us-gaap_Assets"] = dict(facts["us-gaap_Assets"])
        facts["us-gaap_Assets"][context] = {(value, unit, decimals),
                                            (value + 5000, unit, decimals)}
        rows, _ = s.process(Altered(NFLX, facts=facts))
        notes = [r["note"] for r in rows if r["check_status"] == "flagged"]
        self.assertTrue(any("conflicting values" in n for n in notes))

    def test_sum_that_does_not_add_up(self):
        sums = {role: {t: parts[:-1] + [(parts[-1][0], parts[-1][1] * 2)]
                       for t, parts in totals.items()}
                for role, totals in FILINGS[NFLX].sums.items()}
        _, checks = s.process(Altered(NFLX, sums=sums))
        self.assertGreater(len(flagged(checks, "sum")), 20)

    def test_wrong_filing_details_are_refused(self):
        for field, value in (("form_type", "10-Q"), ("period_end", "2024-12-31")):
            with self.assertRaises(ValueError):
                s.Filing(dict(FILINGS[NFLX].info, **{field: value}), CIKS["Netflix"])

    def test_untested_sums_are_listed(self):
        untested = Counter(a for a, (_, checks) in RESULTS.items() for c in checks
                           if c["status"] == "not tested")
        self.assertEqual(set(untested), {JPM, "0001628280-25-048859",
                                         "0000320187-26-000037",
                                         "0000320187-26-000088"})

    def test_dates_in_every_month_are_read(self):
        for number, month in enumerate(s.MONTHS.split("|"), 1):
            shown = f"{month}{'' if month == 'May' else '.'} 28, 2026"
            self.assertEqual(s.dates_in(shown), [f"2026-{number:02d}-28"])
            self.assertEqual(s.ADDED.sub("", f"Ending balance at {shown}"),
                             "Ending balance")


if __name__ == "__main__":
    unittest.main()
