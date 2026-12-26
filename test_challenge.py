"""The pilot's eight challenge tests, then tests of the remaining checks.

Run: python3 -m unittest -v test_challenge
"""
import copy
import unittest
from collections import defaultdict
from decimal import Decimal

import collector as c
import compare

SOURCES = c.Sources()
KEY = compare.read_csv(c.ROOT / "answer_key.csv")
NFLX_10K_2024 = "0001065280-25-000044"
NFLX_Q2 = "0001065280-25-000323"
NFLX_Q3 = "0001065280-25-000406"
NFLX_10K_2025 = "0001065280-26-000034"
JPM_10K_2025 = "0001628280-26-008131"
EPS_2024 = ("Netflix", "diluted_eps", "2024-01-01", "2024-12-31")


def altered():
    """A copy of the saved inputs that a test can change."""
    src = copy.copy(SOURCES)
    src.facts = defaultdict(list, SOURCES.facts)
    src.notes = defaultdict(list, SOURCES.notes)
    src.filings = copy.deepcopy(SOURCES.filings)
    src.mappings = copy.deepcopy(SOURCES.mappings)
    src.splits = copy.deepcopy(SOURCES.splits)
    return src


def change(table, key, test, **values):
    """Change the facts under key that pass test; return how many changed."""
    table[key] = [dict(f, **{k: v(f) for k, v in values.items()}) if test(f) else f
                  for f in table[key]]
    return sum(1 for f in table[key] if test(f))


def pick(rows, metric, accession, start, end, source="company_facts"):
    hits = [r for r in rows if (r["metric"], r["accession_number"], r["period_start"],
            r["period_end"], r["source"]) == (metric, accession, start, end, source)]
    assert len(hits) == 1, f"{len(hits)} rows for {metric} {accession} {end}"
    return hits[0]


def key_value(metric, accession):
    return Decimal(next(k["value"] for k in KEY if k["metric"] == metric
                        and k["accession_number"] == accession and not k["segment"]))


class ChallengeTests(unittest.TestCase):
    def test_1_eps_before_the_restated_filing(self):
        row = c.latest_as_of(SOURCES, *EPS_2024, "2025-12-01")
        self.assertEqual(row["value"], Decimal("19.83"))
        self.assertEqual(c.cents(c.split_adjusted(SOURCES, row, "2025-12-01")),
                         Decimal("1.98"))

    def test_2_eps_is_not_divided_twice(self):
        row = c.latest_as_of(SOURCES, *EPS_2024, "2026-02-01")
        self.assertEqual(row["value"], Decimal("1.98"))
        self.assertEqual(c.split_adjusted(SOURCES, row, "2026-02-01"), Decimal("1.98"))

    def test_3_first_and_latest_eps_both_kept_without_a_flag(self):
        rows = [r for r in c.collect(SOURCES) if (r["company"], r["metric"],
                r["period_start"], r["period_end"]) == EPS_2024]
        self.assertEqual([(r["accession_number"], r["value"]) for r in rows],
                         [(NFLX_10K_2024, Decimal("19.83")),
                          (NFLX_10K_2025, Decimal("1.98"))])
        self.assertEqual({r["check_status"] for r in rows}, {"passed"})

    def test_4_third_quarter_cash_flow(self):
        rows = c.collect(SOURCES)
        row = pick(rows, "operating_cash_flow", NFLX_Q3, "2025-07-01", "2025-09-30",
                   "derived")
        by_hand = key_value("operating_cash_flow", NFLX_Q3) - \
            key_value("operating_cash_flow", NFLX_Q2)
        self.assertEqual(row["value"], by_hand)
        self.assertEqual(row["input_accession_numbers"].split(";"), [NFLX_Q3, NFLX_Q2])
        self.assertEqual(row["check_status"], "passed")
        nine_months = key_value("operating_cash_flow", NFLX_Q3)
        labels = {(r["period_start"], r["period_end"]) for r in rows
                  if r["metric"] == "operating_cash_flow" and r["value"] == nine_months}
        self.assertEqual(labels, {("2025-01-01", "2025-09-30")})

    def test_5_share_check_with_net_income_to_common_equity(self):
        src = altered()
        next(m for m in src.mappings if m["metric"] ==
             "net_income_to_common_stockholders").update(
            source="notes", tag="NetIncomeApplicableToCommonEquity")
        row = pick(c.collect(src), "diluted_eps", JPM_10K_2025, "2025-01-01",
                   "2025-12-31")
        self.assertEqual(row["check_status"], "flagged")
        self.assertIn("EPS x shares", " ".join(row["flags"]))
        row = pick(c.collect(SOURCES), "diluted_eps", JPM_10K_2025, "2025-01-01",
                   "2025-12-31")
        self.assertEqual(row["check_status"], "passed")

    def test_6_any_value_times_1000_is_flagged(self):
        """Every reported answer key figure in turn, not just one."""
        tested = 0
        for key in KEY:
            if key["status"] != "reported":
                continue
            with self.subTest(key["company"], metric=key["metric"],
                              segment=key["segment"], end=key["period_end"]):
                src = altered()
                mapping = next(m for m in src.mappings if m["company"] == key["company"]
                               and m["metric"] == key["metric"]
                               and bool(m["segments"]) == bool(key["segment"]))
                where = key["accession_number"], mapping["tag"]
                table = src.facts
                if mapping["source"] == "notes":
                    table, where = src.notes, (*where, mapping["segments"])
                self.assertGreater(change(
                    table, where, lambda f: (f["start"], f["end"]) ==
                    (key["period_start"], key["period_end"]),
                    value=lambda f: f["value"] * 1000), 0)
                row = pick(c.collect(src), key["metric"], key["accession_number"],
                           key["period_start"], key["period_end"], mapping["source"]) \
                    if not key["segment"] else next(
                        r for r in c.collect(src) if r["segments"]
                        and r["company"] == key["company"]
                        and r["period_end"] == key["period_end"])
                self.assertEqual(row["check_status"], "flagged")
            tested += 1
        self.assertEqual(tested, 41)

    def test_7_conflicting_value_is_flagged_and_not_chosen(self):
        src = altered()
        facts = src.facts[NFLX_10K_2025, "Revenues"]
        current = next(f for f in facts if f["end"] == "2025-12-31"
                       and f["start"] == "2025-01-01")
        src.facts[NFLX_10K_2025, "Revenues"] = facts + [
            dict(current, value=current["value"] + 1)]
        row = pick(c.collect(src), "revenue", NFLX_10K_2025, "2025-01-01", "2025-12-31")
        self.assertEqual(row["check_status"], "flagged")
        self.assertIsNone(row["value"])
        for value in (current["value"], current["value"] + 1):
            self.assertIn(f"{value:f}", " ".join(row["flags"]))

    def test_8_filing_one_day_after_the_cutoff_is_excluded(self):
        filed = next(f["filed"] for f in SOURCES.filings
                     if f["accession_number"] == NFLX_10K_2025)
        self.assertEqual(filed, "2026-01-23")
        before = {r["accession_number"] for r in c.collect(SOURCES, "2026-01-22")}
        self.assertNotIn(NFLX_10K_2025, before)
        self.assertIn(NFLX_Q3, before)
        on_the_day = {r["accession_number"] for r in c.collect(SOURCES, filed)}
        self.assertIn(NFLX_10K_2025, on_the_day)
        leaked = c.extract(SOURCES)
        c.check_cutoff(leaked, "2026-01-22")
        self.assertEqual({r["accession_number"] for r in leaked
                          if r["check_status"] == "flagged"},
                         {NFLX_10K_2025, JPM_10K_2025})


class OtherChecks(unittest.TestCase):
    def status(self, src, metric, accession=NFLX_10K_2025, start="2025-01-01",
               end="2025-12-31"):
        row = pick(c.collect(src), metric, accession, start, end)
        return row["check_status"], " ".join(row["flags"] + row["notes"])

    def test_absent_value_is_missing_not_zero(self):
        src = altered()
        src.facts[NFLX_10K_2025, "OperatingIncomeLoss"] = []
        row = pick(c.collect(src), "operating_income", NFLX_10K_2025, "2025-01-01",
                   "2025-12-31")
        self.assertEqual((row["check_status"], row["value"]), ("missing", None))

    def test_only_prior_year_present_is_still_missing(self):
        src = altered()
        src.facts[NFLX_10K_2025, "Revenues"] = [
            f for f in src.facts[NFLX_10K_2025, "Revenues"] if f["end"] != "2025-12-31"]
        self.assertEqual(self.status(src, "revenue")[0], "missing")

    def test_expired_mapping_is_missing(self):
        src = altered()
        for m in src.mappings:
            m["last_period"] = "2025-09-30"
        status, note = self.status(src, "revenue")
        self.assertEqual(status, "missing")
        self.assertIn("review mappings.csv", note)

    def test_not_reported_is_contradicted_by_a_value(self):
        src = altered()
        src.facts[JPM_10K_2025, "OperatingIncomeLoss"] = [dict(
            start="2025-01-01", end="2025-12-31", value=Decimal(1), unit="USD",
            problem="")]
        self.assertEqual(self.status(src, "operating_income", JPM_10K_2025)[0],
                         "flagged")

    def test_balance_sheet(self):
        for units, expected in ((2, "passed"), (3, "flagged")):
            src = altered()
            change(src.facts, (NFLX_10K_2025, "Liabilities"),
                   lambda f: f["end"] == "2025-12-31",
                   value=lambda f: f["value"] + units * 1000)
            self.assertEqual(self.status(src, "total_assets", start="")[0], expected)

    def test_period_length(self):
        self.assertIsNone(c.length_class("2025-01-01", "2025-05-01"))
        self.assertEqual(c.length_class("2025-01-01", "2025-09-30"), "nine months")
        src = altered()
        change(src.facts, (NFLX_10K_2025, "Revenues"),
               lambda f: f["end"] == "2025-12-31", start=lambda f: "2025-08-01")
        rows = [r for r in c.collect(src) if r["period_start"] == "2025-08-01"]
        self.assertEqual([r["check_status"] for r in rows], ["flagged"])

    def test_unexpected_unit(self):
        src = altered()
        change(src.facts, (NFLX_10K_2025, "Revenues"), lambda f: True,
               unit=lambda f: "EUR")
        self.assertEqual(self.status(src, "revenue")[0], "flagged")

    def test_recast(self):
        for factor, expected in (("1.004", "passed"), ("1.006", "flagged")):
            src = altered()
            change(src.facts, (NFLX_10K_2024, "Revenues"),
                   lambda f: f["end"] == "2024-12-31",
                   value=lambda f: f["value"] * Decimal(factor))
            self.assertEqual(self.status(src, "revenue", NFLX_10K_2025, "2024-01-01",
                                         "2024-12-31")[0], expected)

    def test_tag_change(self):
        def switch(old_values):
            src = altered()
            old = next(m for m in src.mappings if m["company"] == "Netflix"
                       and m["metric"] == "revenue" and not m["segments"])
            src.mappings.append(dict(old, first_period="2025-01-01"))
            old.update(tag="OldRevenue", last_period="2024-12-31")
            src.facts[NFLX_10K_2024, "OldRevenue"] = [
                dict(f, value=old_values(f["value"]))
                for f in src.facts[NFLX_10K_2024, "Revenues"]]
            return src
        self.assertEqual(self.status(switch(lambda v: v), "revenue")[0], "passed")
        self.assertIn("disagree", self.status(switch(lambda v: v * 2), "revenue")[1])
        src = switch(lambda v: v)
        src.facts[NFLX_10K_2024, "OldRevenue"] = []
        self.assertIn("share no period", self.status(src, "revenue")[1])

    def test_filing_on_the_split_date(self):
        src = altered()
        src.splits[0]["effective_date"] = "2026-01-23"
        self.assertIn("effective date", self.status(src, "diluted_eps")[1])

    def test_flagged_input_flags_the_derived_quarter(self):
        src = altered()
        change(src.facts, (NFLX_Q2, "NetCashProvidedByUsedInOperatingActivities"),
               lambda f: (f["start"], f["end"]) == ("2025-01-01", "2025-06-30"),
               value=lambda f: f["value"] * 1000)
        row = pick(c.collect(src), "operating_cash_flow", NFLX_Q3, "2025-07-01",
                   "2025-09-30", "derived")
        self.assertIn("an input is flagged", row["flags"])

    def test_derived_quarter_disagreeing_with_reported_flags_all_four(self):
        src = altered()
        change(src.facts, (NFLX_Q3, "NetCashProvidedByUsedInOperatingActivities"),
               lambda f: (f["start"], f["end"]) == ("2025-01-01", "2025-09-30"),
               value=lambda f: f["value"] * Decimal("1.05"))
        flagged = {(r["period_start"], r["period_end"], r["source"])
                   for r in c.collect(src) if r["check_status"] == "flagged"}
        self.assertEqual(flagged, {
            ("2025-01-01", "2025-09-30", "company_facts"),
            ("2025-01-01", "2025-06-30", "company_facts"),
            ("2025-07-01", "2025-09-30", "company_facts"),
            ("2025-07-01", "2025-09-30", "derived")})

    def test_notes_dates(self):
        self.assertEqual(c.exact_end("20251031", "-14.0"), "2025-11-14")
        self.assertIsNone(c.exact_end("20251031", "-0.0645"))

    def test_every_value_has_an_accession_number(self):
        for r in c.collect(SOURCES):
            self.assertRegex(r["accession_number"], r"^\d{10}-\d{2}-\d{6}$")


if __name__ == "__main__":
    unittest.main()
