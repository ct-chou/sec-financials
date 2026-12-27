"""Tests for downloading only some of a filing's files, and what the other scripts then
say about the rest. Uses the pretend SEC of test_download."""
import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import documents
import download as d
import inventory
import statements
from tests.test_download import FILINGS, SAVED, PretendSEC, refused

ANNUAL = next(f for f in FILINGS if f["form"] == "10-K")
NUMBER = ANNUAL["accession_number"]
FOLDER = d.filing_folder(ANNUAL)
HEADER = d.header_name(ANNUAL)
DOCUMENTS = d.filing_documents(SAVED.read(f"{FOLDER}/{HEADER}"))
REPORTS = d.report_pages(SAVED.read(f"{FOLDER}/{d.SUMMARY}"))
PAGES = [r["HtmlFileName"] for r in REPORTS if d.page_selection(r)[0]]
DATA_FILES = d.data_files(DOCUMENTS)
MAIN = next(n for kind, n, _ in DOCUMENTS if kind == "10-K")
EXHIBIT = next(n for kind, n, _ in DOCUMENTS if kind.startswith("EX-31"))


class Selection(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name)
        self.sec = PretendSEC(FILINGS)
        self.run_script(d, "list", "NFLX")
        self.sec.asked = []

    def run_script(self, script, *arguments):
        """(printed text, exit message or None)"""
        printed = io.StringIO()
        with mock.patch.object(d, "fetch_once", self.sec), \
                mock.patch.object(sys, "argv", [script.__name__, *arguments, "--data",
                                                str(self.data)]), \
                contextlib.redirect_stdout(printed), \
                contextlib.redirect_stderr(io.StringIO()):
            try:
                script.main()
            except SystemExit as stop:
                return printed.getvalue(), stop.code or None
        return printed.getvalue(), None

    def result(self, script, *arguments):
        printed, _ = self.run_script(script, *arguments, "--json")
        return json.loads(printed)

    def get(self, *arguments):
        return self.result(d, "get", "NFLX", "--numbers", NUMBER, *arguments)

    def asked(self):
        """The files asked of the SEC since last time."""
        names, self.sec.asked = [u.rsplit("/", 1)[1] for u in self.sec.asked], []
        return names

    def statuses(self):
        filing, = self.result(d, "resources", "NFLX", "--numbers", NUMBER)["result"]
        self.asked()
        return {r["file"] or r["description"]: r["status"] for r in filing["files"]}

    def state(self):
        return next(f["downloaded"] for f in d.read_csv(self.data / "filings.csv")
                    if f["accession_number"] == NUMBER)

    def forget(self, *names):
        """Make a folder as an earlier version left it, without some files."""
        archive = d.Archive(self.data)
        for name in names:
            entry = archive.find(f"{FOLDER}/{name}")
            (archive.raw / entry["saved_file"]).unlink()
            del archive.entries[entry["saved_file"]]
        d.write_csv(archive.raw / "manifest.csv", d.MANIFEST_FIELDS,
                    archive.entries.values())
        (archive.raw / "requests.csv").unlink()

    # -------------------------------------------------- looking inside a filing

    def test_resources_lists_everything_and_downloads_only_the_lists(self):
        filing, = self.result(d, "resources", "NFLX", "--numbers", NUMBER)["result"]
        self.assertEqual(self.asked(), [HEADER, d.SUMMARY, "index.json"])
        files = [r for r in filing["files"] if r["file"]]
        self.assertEqual([r["file"] for r in files], [n for _, n, _ in DOCUMENTS])
        self.assertEqual({r["status"] for r in files if r["file"] != d.SUMMARY},
                         {"available"})
        rest = [r for r in filing["files"] if not r["file"]]
        self.assertEqual(len(rest), sum(not r.get("HtmlFileName") for r in REPORTS))
        self.assertEqual({r["status"] for r in rest}, {"unavailable"} if rest else set())
        self.assertEqual({r["file"] for r in files if "statements" in r["group"].split()},
                         {d.SUMMARY, MAIN, *PAGES, *DATA_FILES.values()})
        self.assertEqual(self.state(), "")  # nothing of the filing itself is held
        self.assertEqual(self.result(statements)["result"], [])

    def test_sizes_are_shown_if_the_sec_gives_them(self):
        pretend = self.sec

        def with_sizes(url):
            if url.endswith("index.json"):
                return json.dumps(dict(directory=dict(item=[
                    dict(name=MAIN, size="123")]))).encode(), ""
            return pretend(url)
        self.sec = with_sizes
        filing, = self.result(d, "resources", "NFLX", "--numbers", NUMBER)["result"]
        self.assertEqual({r["file"]: r["size"] for r in filing["files"]}[MAIN], "123")

    # -------------------------------------------------- choosing files

    def test_a_few_files_are_a_success_and_the_rest_are_available(self):
        answer = self.get("--files", PAGES[0], EXHIBIT)
        self.assertEqual((answer["ok"], answer["problem"]), (True, None))
        self.assertEqual(self.asked(), [HEADER, PAGES[0], EXHIBIT])
        report, = answer["result"]
        self.assertEqual(report["counts"], {"downloaded": 2})
        self.assertEqual(report["not_requested"], dict(available=len(DOCUMENTS) - 2, held=0))
        for row in report["files"]:
            entry = SAVED.find(f"{FOLDER}/{row['file']}")
            self.assertEqual((row["sha256"], row["url"]), (entry["sha256"], entry["url"]))
            self.assertTrue((self.data / row["saved_file"]).exists())
        self.assertEqual(self.state(), "part")
        found = self.statuses()
        self.assertEqual({n for n, s in found.items() if s == "held"},
                         {PAGES[0], EXHIBIT, d.SUMMARY})  # resources fetched the last
        self.assertNotIn("failed", found.values())

    def test_more_can_be_added_without_repeating_anything(self):
        self.get("--files", EXHIBIT)
        self.asked()
        self.assertEqual(self.get("--files", EXHIBIT, PAGES[0])["result"][0]["counts"],
                         {"held": 1, "downloaded": 1})
        self.assertEqual(self.asked(), [PAGES[0]])
        self.get()  # now all that is normally downloaded
        self.assertNotIn(EXHIBIT, names := self.asked())
        self.assertNotIn(PAGES[0], names)
        self.assertEqual(self.state(), "yes")
        self.assertEqual({n.removesuffix(".gz") for n in d.Archive(self.data).entries},
                         {n.removesuffix(".gz") for n in SAVED.folders[FOLDER]})
        self.get()
        self.assertEqual(self.asked(), [])

    def test_group_of_files_already_held_counts_as_requested(self):
        self.get("--files", d.SUMMARY, MAIN, *PAGES, *DATA_FILES.values())
        self.asked()
        self.get("--group", "statements")
        self.assertEqual(self.asked(), [])
        self.assertIn("statements", d.Archive(self.data).requested(ANNUAL))
        size = len(d.read_csv(self.data / "raw/requests.csv"))
        self.get("--group", "statements")
        self.assertEqual(len(d.read_csv(self.data / "raw/requests.csv")), size)

    def test_groups(self):
        self.get("--group", "documents")
        self.assertEqual(set(self.asked()), {HEADER} | {
            n for kind, n, _ in DOCUMENTS if d.is_readable(ANNUAL, kind)})
        self.get("--group", "statements")
        self.assertEqual(set(self.asked()), {d.SUMMARY, *PAGES, *DATA_FILES.values()})
        self.assertEqual(self.run_script(statements)[1], None)

    def test_names_that_are_not_in_the_filing_are_refused(self):
        answer = self.get("--files", "R999.htm", EXHIBIT)
        self.assertFalse(answer["ok"])
        self.assertIn("no file named R999.htm", answer["problem"])
        self.assertEqual(self.asked(), [HEADER])
        self.assertIn("without --group", self.run_script(
            d, "get", "NFLX", "--numbers", NUMBER, "--group", "documents", "--files",
            EXHIBIT)[1])

    # -------------------------------------------------- failures

    def test_failure_is_kept_apart_from_what_was_not_requested(self):
        url = d.filing_url(ANNUAL)
        self.sec.broken = {url + EXHIBIT}
        answer = self.get("--files", EXHIBIT, PAGES[0])
        self.assertFalse(answer["ok"])
        self.assertEqual(answer["result"][0]["counts"], {"failed": 1, "downloaded": 1})
        found = self.statuses()
        self.assertEqual([found[n] for n in (EXHIBIT, PAGES[0], PAGES[1])],
                         ["failed", "held", "available"])
        self.sec.broken = set()
        self.assertTrue(self.get("--files", EXHIBIT)["ok"])
        self.assertEqual(self.statuses()[EXHIBIT], "held")

    def test_refusal_stops_at_once_and_keeps_what_was_saved(self):
        pretend = self.sec

        def refuse(url):
            if url == d.filing_url(ANNUAL) + PAGES[1]:
                pretend.asked.append(url)
                raise refused(url, 403)
            return pretend(url)
        with mock.patch.object(d.time, "sleep"):
            self.sec, asked = refuse, pretend.asked
            printed, stopped = self.run_script(d, "get", "NFLX", "--types", "standard")
        self.assertIn("The SEC is refusing requests", printed)
        self.assertTrue(asked[-1].endswith(PAGES[1]))
        self.assertIn("not downloaded completely", stopped)
        archive = d.Archive(self.data)
        self.assertTrue(archive.held(f"{FOLDER}/{PAGES[0]}"))
        self.assertIn("not tried", archive.status(ANNUAL, PAGES[2])[1])
        self.assertEqual(self.state(), "part")

    def test_interruption_does_not_look_complete(self):
        pretend = self.sec

        def interrupt(url):
            if url.endswith(PAGES[1]):
                raise KeyboardInterrupt
            return pretend(url)
        self.sec = interrupt
        with self.assertRaises(KeyboardInterrupt):
            self.run_script(d, "get", "NFLX", "--numbers", NUMBER)
        self.sec = pretend
        self.asked()
        archive = d.Archive(self.data)
        self.assertEqual(archive.state(ANNUAL), "part")
        self.assertTrue(archive.held(f"{FOLDER}/{PAGES[0]}"))
        self.get()
        self.assertNotIn(PAGES[0], self.asked())
        self.assertEqual(self.state(), "yes")

    def test_page_that_is_not_an_index_is_not_saved(self):
        pretend = self.sec
        self.sec = lambda url: (b"<html>Try later</html>", "") if url.endswith(HEADER) \
            else pretend(url)
        answer = self.get()
        self.assertIn("lists no documents", answer["result"][0]["files"][0]["reason"])
        self.assertFalse((self.data / "raw" / FOLDER / HEADER).exists())

    # -------------------------------------------------- the other scripts

    def test_statements_that_were_not_requested_are_not_errors(self):
        self.get("--group", "documents")
        found, = self.result(statements)["result"]
        self.assertEqual((found["result"], found["problems"]), ("not requested", 0))
        self.assertTrue(self.result(documents)["ok"])
        self.assertTrue(self.result(inventory)["ok"])

    def test_one_page_names_what_else_is_needed_and_is_then_extracted(self):
        printed, _ = self.run_script(d, "get", "NFLX", "--numbers", NUMBER, "--files",
                                     PAGES[1])
        needed = printed.split("also needs: ")[1].split("\n")[0].split()
        self.assertEqual(set(needed), {d.SUMMARY, *(
            n for k, n in DATA_FILES.items() if k != "cal")})
        found, = self.result(statements)["result"]
        self.assertEqual((found["result"], found["problems"]), ("not requested", 0))
        self.assertTrue(self.result(inventory)["ok"])
        self.get("--files", *needed)
        answer = self.result(statements)
        self.assertTrue(answer["ok"])
        found, = answer["result"]
        self.assertEqual(found["result"], "extracted")
        self.assertEqual(found["checks"]["page not requested"], len(PAGES) - 1)
        self.assertEqual(found["checks"]["printed statement not tested"], 1)
        rows = d.read_csv(found["output"])
        self.assertEqual({r["page"] for r in rows}, {PAGES[1]})
        full = statements.process(statements.Filing(ANNUAL, SAVED))[0]
        self.assertEqual([r["value"] for r in rows],
                         [statements.plain(r)["value"] for r in full
                          if r["page"] == PAGES[1]])
        answer = self.result(inventory)
        self.assertTrue(answer["ok"], answer["problem"])
        self.assertEqual(answer["result"][0]["statement_pages_not_requested"],
                         len(PAGES) - 1)

    def test_documents_not_requested_are_named_but_are_not_errors(self):
        self.get("--files", EXHIBIT)
        answer = self.result(documents)
        self.assertTrue(answer["ok"])
        found = {r["file"]: r["status"] for r in answer["result"]}
        self.assertEqual((found[EXHIBIT], found[MAIN]), ("saved", "not requested"))
        search = self.result(documents, "find", "no such words")["result"]
        self.assertIn(MAIN, {r["file"] for r in search["not_searched"]})

    def test_missing_list_of_pages_is_not_taken_for_no_statements(self):
        self.get()
        self.forget(d.SUMMARY)
        printed, stopped = self.run_script(statements)
        self.assertTrue(stopped)
        self.assertIn("MISSING", printed)
        self.assertIn(f"--files {d.SUMMARY}", inventory.build(self.data)[0]["note"])

    def test_gap_in_an_older_download_is_still_missing(self):
        self.get()
        self.forget(PAGES[1])
        self.get("--files", EXHIBIT)  # one more request does not hide the gap
        printed, stopped = self.run_script(statements)
        self.assertTrue(stopped)
        self.assertRegex(printed, f"MISSING: .*--files {PAGES[1]}")
        self.asked()
        self.get()
        self.assertEqual(self.asked(), [PAGES[1]])

    def test_missing_index_page_does_not_stop_the_other_filings(self):
        self.run_script(d, "get", "NFLX", "--types", "standard")
        (self.data / "raw" / FOLDER / HEADER).unlink()
        printed, stopped = self.run_script(documents)
        self.assertTrue(stopped)
        self.assertIn("MISSING", printed)
        rows = d.read_csv(self.data / "output/documents.csv")
        self.assertEqual({r["accession_number"] for r in rows},
                         {f["accession_number"] for f in FILINGS})

    def test_damaged_document_does_not_stop_the_others(self):
        self.get("--files", EXHIBIT, PAGES[0], MAIN)
        path = self.data / "raw" / FOLDER / EXHIBIT
        path.write_bytes(b"damaged")
        answer = self.result(documents)
        self.assertFalse(answer["ok"])
        found = {r["file"]: r["status"] for r in answer["result"]}
        self.assertEqual((found[EXHIBIT], found[MAIN]), ("damaged", "saved"))
        self.assertFalse(self.result(d, "verify")["ok"])
        self.get("--files", EXHIBIT)
        self.assertTrue(self.result(documents)["ok"])

    def test_removed_originals_leave_the_earlier_results_alone(self):
        self.get()
        for script in (statements, documents, inventory):
            self.run_script(script)
        output = self.data / "output"
        before = (output / f"statements/{FOLDER}.csv").read_bytes()
        hits = self.result(documents, "find", "content assets")["result"]["found"]
        (self.data / "raw" / FOLDER / PAGES[1]).unlink()
        (self.data / "raw" / FOLDER / MAIN).unlink()
        self.assertEqual(self.result(statements)["result"][0]["result"], "kept")
        self.assertTrue(self.result(documents)["ok"])
        self.assertTrue(self.result(inventory)["ok"])
        self.assertEqual(self.statuses()[PAGES[1]], "removed")
        shutil.rmtree(self.data / "raw" / FOLDER)
        for script in (statements, documents, inventory):
            self.assertTrue(self.result(script)["ok"], script)
        self.assertEqual((output / f"statements/{FOLDER}.csv").read_bytes(), before)
        again = self.result(documents, "find", "content assets")["result"]["found"]
        self.assertEqual([h["line"] for h in again], [h["line"] for h in hits])
        self.assertTrue(hits)
        self.assertEqual({h["status"] for h in again}, {"removed"})

    def test_any_choice_of_files_is_read_or_said_not_to_be_requested(self):
        parts = [d.SUMMARY, PAGES[0], MAIN, *DATA_FILES.values()]
        choices = [[p] for p in parts] + [[p for p in parts if p != left] for left in parts]
        for chosen in choices + [[d.SUMMARY, PAGES[0]]]:
            with self.subTest(chosen=chosen):
                shutil.rmtree(self.data / "raw", ignore_errors=True)
                shutil.rmtree(self.data / "output", ignore_errors=True)
                self.assertTrue(self.get("--files", *chosen)["ok"])
                answer = self.result(statements)
                self.assertTrue(answer["ok"])
                if chosen == [d.SUMMARY]:  # only the list of pages: nothing is held
                    self.assertEqual(answer["result"], [])
                    continue
                found, = answer["result"]
                enough = {*parts} - {MAIN, DATA_FILES["cal"]} <= {*chosen}
                self.assertEqual(found["result"],
                                 "extracted" if enough else "not requested")

    def test_older_list_of_added_files_is_taken_over_once(self):
        self.get("--files", EXHIBIT)
        raw = self.data / "raw"
        (raw / "requests.csv").unlink()
        d.write_csv(raw / "added.csv", ["retrieved_at", "saved_file"], [
            dict(retrieved_at="2026-01-01", saved_file=f"{FOLDER}/{EXHIBIT}")])
        for _ in range(2):  # added.csv stays where it is
            d.Archive(self.data).save()
            self.assertEqual([r["requested"] for r in d.read_csv(raw / "requests.csv")],
                             [EXHIBIT])

    def test_form_that_is_not_supported_is_not_an_error(self):
        letter = next(f for f in FILINGS if f["form"] == "8-K")["accession_number"]
        self.run_script(d, "get", "NFLX", "--numbers", letter)
        row = dict(inventory.build(self.data)[0], form="20-F",
                   statement_pages_not_extracted=5)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(inventory.show([row])[1])
            self.assertTrue(inventory.show([dict(row, form="10-K")])[1])

    def test_errors_are_json_too(self):
        def no_network(url):
            print("a message")
            raise refused(url, 404)
        self.sec = no_network
        self.assertIn("404", self.result(d, "list", "NFLX")["problem"])
        with mock.patch.object(statements, "build", side_effect=KeyError("x")):
            self.assertIn("KeyError", self.result(statements)["problem"])
        (self.data / "filings.csv").unlink()
        for script in (statements, documents, inventory):
            self.assertIn("filings.csv", self.result(script)["problem"])

    def test_result_is_the_only_thing_printed_with_json(self):
        for arguments in (("list", "NFLX"), ("verify",), ("get", "NFLX"),
                          ("get", "NFLX", "--types", "10-K")):
            self.assertEqual(set(self.result(d, *arguments)), {"ok", "problem", "result"})


if __name__ == "__main__":
    unittest.main()
