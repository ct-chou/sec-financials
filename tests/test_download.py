"""Tests for download.py against a pretend SEC that serves the files in tests/data."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from unittest import mock

import download as d

DATA = Path(__file__).parent / "data"
SAVED = d.Archive(DATA)
FILINGS = [f for f in d.read_csv(DATA / "filings.csv") if f["ticker"] == "NFLX"]
OTHER = dict(form="8-K", filing_date="2025-12-05", period_end="2025-12-05", items="1.01",
             accession_number="0001065280-25-000460", url="x/other.htm")

INSIDER = dict(OTHER, form="4/A", items="", accepted="2025-12-05T21:19:32.000Z", accession_number="0001065280-25-000461")


def refused(url, code, **headers):
    message = Message()
    for name, value in headers.items():
        message[name.replace("_", "-")] = value
    return urllib.error.HTTPError(url, code, "refused", message, None)


class PretendSEC:
    def __init__(self, filings):
        self.filings, self.asked, self.broken = filings, [], set()

    def __call__(self, url):
        self.asked.append(url)
        if url in self.broken:
            raise refused(url, 404)
        when = "2026-12-27T00:00:00+00:00"
        if url == d.TICKERS_URL:
            return json.dumps({"0": dict(cik_str=1065280, ticker="NFLX")}).encode(), when
        if url.startswith(d.SUBMISSIONS_URL):
            table = {to: [f.get(key, "") for f in self.filings] for to, key in (
                ("form", "form"), ("filingDate", "filing_date"), ("items", "items"),
                ("reportDate", "period_end"),
                ("acceptanceDateTime", "accepted"), ("accessionNumber", "accession_number"),
                ("primaryDocument", "url"))}
            return json.dumps(dict(name="NETFLIX INC", tickers=["NFLX"], filings=dict(
                recent=table, files=[]))).encode(), when
        for name, entry in SAVED.entries.items():
            if entry["url"] == url:
                return SAVED.read(name.removesuffix(".gz")), when
        raise refused(url, 404)


class Commands(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name) / "anywhere"
        self.sec = PretendSEC(FILINGS + [OTHER, INSIDER])

    def run_command(self, *arguments):
        """(printed text, exit message or None)"""
        printed = io.StringIO()
        with mock.patch.object(d, "fetch_once", self.sec), \
                mock.patch.object(sys, "argv", ["download.py", *arguments, "--data",
                                                str(self.data)]), \
                contextlib.redirect_stdout(printed):
            try:
                d.main()
            except SystemExit as stop:
                return printed.getvalue(), stop.code
        return printed.getvalue(), None

    def held(self):
        return {f["accession_number"] for f in d.read_csv(self.data / "filings.csv")
                if f["downloaded"]}

    def list_from(self, day, *arguments):
        with mock.patch.object(d, "years_ago", return_value=day):
            return self.run_command("list", "NFLX", *arguments)

    def test_list_shows_everything_and_downloads_nothing(self):
        printed, stopped = self.run_command("list", "nflx")
        self.assertIsNone(stopped, printed)
        self.assertFalse((self.data / "raw").exists())
        listed = d.read_csv(self.data / "filings.csv")
        self.assertEqual({f["accession_number"] for f in listed},
                         {f["accession_number"] for f in FILINGS + [OTHER, INSIDER]})
        counts = {line.split()[0]: line.split()[1:5] for line in printed.split("\n")
                  if line.startswith("  ") and "TYPE" not in line}
        self.assertEqual(counts["8-K"], ["3", "0", "3", "0"])
        self.assertEqual(counts["earnings"], ["2", "0", "2", "0"])
        self.assertEqual(counts["4"], ["1", "1", "1", "0"])
        self.assertEqual(counts["standard"], [str(len(FILINGS)), "0", str(len(FILINGS)), "0"])

    def test_list_of_a_type_shows_each_filing(self):
        printed, _ = self.run_command("list", "NFLX", "--types", "4")
        self.assertIn(INSIDER["accession_number"], printed)
        self.assertIn("4/A", printed)
        self.assertIn("accepted 2025-12-05T16:19:32-05:00", printed)
        self.assertNotIn(OTHER["accession_number"], printed)

    def test_get_downloads_only_what_was_asked_for(self):
        self.run_command("list", "NFLX")
        self.run_command("get", "NFLX", "--types", "10-k")
        self.assertEqual(self.held(), {f["accession_number"] for f in FILINGS
                                       if f["form"] == "10-K"})
        printed, stopped = self.run_command("get", "NFLX", "--types", "standard")
        self.assertIsNone(stopped, printed)
        self.assertIn("1 already downloaded", printed)
        self.assertEqual(self.held(), {f["accession_number"] for f in FILINGS})
        new = d.Archive(self.data)
        for name, entry in SAVED.entries.items():
            if name.startswith("NFLX/"):
                self.assertEqual(new.find(name.removesuffix(".gz"))["sha256"],
                                 entry["sha256"])

    def test_later_list_shows_what_is_new_and_get_fetches_only_that(self):
        newest, self.sec.filings = FILINGS[0], FILINGS[1:]
        self.run_command("list", "NFLX")
        self.run_command("get", "NFLX", "--types", "standard")
        self.sec.filings = FILINGS
        companies = self.data / "companies.csv"
        companies.write_text(companies.read_text().rsplit(",", 1)[0]
                             + f",{newest['filing_date']}\n")
        printed, _ = self.run_command("list")
        self.assertRegex(printed, rf"standard +{len(FILINGS)} +0 +1 +{len(FILINGS) - 1} ")
        self.sec.asked = []
        self.run_command("get", "NFLX", "--types", "standard")
        self.assertIn(newest["accession_number"], self.held())
        folder = newest["accession_number"].replace("-", "")
        self.assertTrue(self.sec.asked)
        self.assertTrue(all(folder in url for url in self.sec.asked))

    def test_years_limits_how_far_back(self):
        self.list_from("2026-01-01")
        self.assertTrue(all(f["filing_date"] >= "2026-01-01" for f in
                            d.read_csv(self.data / "filings.csv")))
        self.run_command("list", "NFLX", "--years", "9")  # further back adds older ones
        self.assertEqual(len(d.read_csv(self.data / "filings.csv")), len(FILINGS) + 2)
        with mock.patch.object(d, "years_ago", return_value="2026-01-01"):
            self.run_command("get", "NFLX", "--types", "standard", "--years", "1")
        self.assertEqual(self.held(), {f["accession_number"] for f in FILINGS
                                       if f["filing_date"] >= "2026-01-01"})

    def test_get_by_number_even_if_older_than_the_list(self):
        self.list_from("2026-12-01")
        wanted = next(f for f in FILINGS if f["form"] == "8-K")
        self.run_command("get", "NFLX", "--numbers", wanted["accession_number"])
        self.assertEqual(self.held(), {wanted["accession_number"]})
        row = next(f for f in d.read_csv(self.data / "filings.csv") if f["downloaded"])
        self.assertEqual((row["form"], row["filing_date"], row["period_end"]),
                         ("8-K", wanted["filing_date"], wanted["period_end"]))

    def test_failed_filing_is_reported_and_finished_next_time(self):
        first = min(FILINGS, key=lambda f: f["filing_date"])
        names = [e["url"] for n, e in SAVED.entries.items()
                 if first["accession_number"] in n]
        self.sec.broken = {names[-1]}
        self.run_command("list", "NFLX")
        printed, stopped = self.run_command("get", "NFLX", "--types", "standard")
        self.assertIn("FAILED", printed)
        self.assertIn("1 filings were not downloaded", stopped)
        self.assertEqual(len(self.held()), len(FILINGS) - 1)
        self.sec.broken = set()
        self.assertIsNone(self.run_command("get", "NFLX", "--types", "standard")[1])
        self.assertEqual(len(self.held()), len(FILINGS))

    def test_deleted_file_is_fetched_again(self):
        self.run_command("list", "NFLX")
        self.run_command("get", "NFLX", "--types", "earnings")
        lost = next(self.data.glob("raw/NFLX/*/ex991*"))
        lost.unlink()
        self.run_command("get", "NFLX", "--types", "earnings")
        self.assertTrue(lost.exists())

    def test_large_request_needs_yes(self):
        self.run_command("list", "NFLX")
        self.sec.asked = []
        request = ("get", "NFLX", "--types", "standard")
        with mock.patch.object(d, "MOST_AT_ONCE", len(FILINGS) - 1):
            self.assertIn("add --yes", self.run_command(*request)[1])
            self.assertEqual((self.sec.asked, self.held()), ([], set()))
            self.assertIsNone(self.run_command(*request, "--yes")[1])
            self.assertEqual(len(self.held()), len(FILINGS))
            self.assertIsNone(self.run_command(*request)[1])  # those held do not count

    def test_damaged_file_is_reported_kept_and_replaced(self):
        self.run_command("list", "NFLX")
        self.run_command("get", "NFLX", "--types", "earnings")
        self.assertIsNone(self.run_command("verify")[1])
        path = next(self.data.glob("raw/NFLX/*/ex991*"))
        original = path.read_bytes()
        path.write_bytes(b"damaged")
        printed, stopped = self.run_command("verify")
        self.assertIn(f"damaged: NFLX/{path.parent.name}/{path.name}", printed)
        self.assertTrue(stopped)
        self.assertEqual(path.read_bytes(), b"damaged")  # verify changes nothing
        self.assertIn("damaged", self.run_command("get", "NFLX", "--types", "earnings")[0])
        self.assertEqual(path.read_bytes(), original)
        row, = d.read_csv(self.data / "raw/replaced.csv")
        self.assertEqual((self.data / "raw" / row["kept_as"]).read_bytes(), b"damaged")
        self.assertEqual(row["expected_sha256"], row["new_sha256"])
        self.assertNotIn(row["kept_as"], d.Archive(self.data).entries)
        self.assertIsNone(self.run_command("verify")[1])

    def test_one_more_file_is_fetched_without_the_rest(self):
        annual = next(f for f in FILINGS if f["form"] == "10-K")
        number = annual["accession_number"]
        self.run_command("list", "NFLX")
        request = ("get", "NFLX", "--numbers", number, "--files", "R3.htm")
        self.assertIn("filing itself first", self.run_command(*request)[1])
        self.run_command("get", "NFLX", "--numbers", number)
        path = self.data / "raw/NFLX" / number / "R3.htm"
        archive = d.Archive(self.data)
        path.unlink()
        del archive.entries[f"NFLX/{number}/R3.htm"]
        d.write_csv(self.data / "raw/manifest.csv", d.MANIFEST_FIELDS,
                    archive.entries.values())
        self.sec.asked = []
        self.assertIsNone(self.run_command(*request)[1])
        self.assertTrue(path.exists())
        self.assertEqual([u.rsplit("/", 1)[1] for u in self.sec.asked], ["R3.htm"])
        self.assertEqual([r["saved_file"] for r in d.read_csv(self.data / "raw/added.csv")],
                         [f"NFLX/{number}/R3.htm"])
        self.run_command(*request)
        self.assertEqual(len(self.sec.asked), 1)
        self.assertIn("no file named", self.run_command(*request[:-1], "R999.htm")[1])

    def test_requests_that_cannot_be_met(self):
        self.assertIn("lists no company", self.run_command("list", "ZZZZ")[1])
        self.assertIn("Name one", self.run_command("list")[1])
        self.assertIn("use list first",
                      self.run_command("get", "ZZZZ", "--types", "10-K")[1])
        self.run_command("list", "NFLX")
        self.assertIn("Say what", self.run_command("get", "NFLX")[1])
        printed, stopped = self.run_command("get", "NFLX", "--types", "S-1")
        self.assertIn("no filings of type S-1", printed)
        self.assertIn("Nothing to download", stopped)

    def test_data_folder_is_the_users_choice(self):
        for setting, expected in (("/elsewhere", "/elsewhere"), ("", str(d.ROOT / "data"))):
            with mock.patch.dict(os.environ, SEC_DATA_DIR=setting):
                parser = d.argparse.ArgumentParser()
                d.add_data_option(parser)
                self.assertEqual(str(parser.parse_args([]).data), expected)
                self.assertEqual(str(parser.parse_args(["--data", "/mine"]).data), "/mine")


class AcceptanceTime(unittest.TestCase):
    def test_is_shown_in_new_york_time_in_summer_and_winter(self):
        self.assertEqual(d.new_york_time("2026-07-22T20:15:50.000Z"),
                         "2026-07-22T16:15:50-04:00")
        self.assertEqual(d.new_york_time("2026-11-19T21:19:32.000Z"),
                         "2026-11-19T16:19:32-05:00")
        self.assertEqual(d.new_york_time(""), "")


class Package(unittest.TestCase):
    def test_what_is_in_it(self):
        for form, items, expected in (
                ("10-K", "", "periodic report"), ("10-Q/A", "", "periodic report"),
                ("8-K", "2.02,9.01", "earnings release"), ("8-K", "5.02,9.01", ""),
                ("ARS", "", "annual report"), ("DEF 14A", "", "proxy statement"),
                ("424B2", "", "")):
            self.assertEqual(d.role(dict(form=form, items=items)), expected, form)


class StatementPages(unittest.TestCase):
    def test_either_label_of_the_sec_is_enough(self):
        for category, name, page, expected in (
                ("Statements", "1 - Statement - A", "R2.htm", True),
                ("Uncategorized", "1 - Statement - A", "R2.htm", True),
                ("Statements", "A", "R2.htm", True), ("", "1 - Statement - A", "", False),
                ("Notes", "1 - Disclosure - Statement - A", "R2.htm", False),
                ("Uncategorized", "Statement of operations", "R2.htm", False)):
            selected, reason = d.page_selection(dict(
                MenuCategory=category, LongName=name, HtmlFileName=page))
            self.assertEqual(selected, expected, (category, name))
            self.assertIn(f'"{category}"', reason)


class Requests(unittest.TestCase):
    def attempt(self, *results):
        """(result or error, seconds waited) when requests end in these results."""
        with mock.patch.object(d, "fetch_once", side_effect=results), \
                mock.patch.object(d.time, "sleep") as sleep, \
                contextlib.redirect_stdout(io.StringIO()):
            try:
                result = d.fetch("u")
            except OSError as error:
                result = error
        return result, [c.args[0] for c in sleep.call_args_list]

    def test_too_many_requests_waits_as_asked(self):
        self.assertEqual(self.attempt(refused("u", 429, Retry_After="7"), "ok"), ("ok", [7]))
        self.assertEqual(self.attempt(refused("u", 429), "ok"), ("ok", [60]))

    def test_busy_server_is_retried_and_refusal_is_not(self):
        self.assertEqual(self.attempt(refused("u", 503), OSError(), "ok"), ("ok", [2, 4]))
        error, waits = self.attempt(refused("u", 404))
        self.assertEqual((error.code, waits), (404, []))
        self.assertEqual(self.attempt(*[refused("u", 503)] * 4)[1], [2, 4, 8])

    def test_every_request_keeps_the_gap(self):
        class Response(io.BytesIO):
            headers = {}
        with mock.patch.object(d.urllib.request, "urlopen", lambda *a, **k: Response(b"x")), \
                mock.patch.object(d.time, "monotonic", return_value=100.0), \
                mock.patch.object(d.time, "sleep") as sleep, \
                mock.patch.object(d, "_last_request", 99.95), \
                mock.patch.dict(os.environ, SEC_USER_AGENT="test"):
            d.fetch_once("https://example.com")
            d.fetch_once("https://example.com")
        self.assertAlmostEqual(sleep.call_args_list[0].args[0], d.MIN_GAP - 0.05)
        self.assertAlmostEqual(sleep.call_args_list[1].args[0], d.MIN_GAP)


if __name__ == "__main__":
    unittest.main()
