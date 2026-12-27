"""Tests for inventory.py: nothing in a filing is left out without saying so."""
import contextlib
import hashlib
import io
import shutil
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from unittest import mock

import documents
import download
import inventory
import statements

DATA = Path(__file__).parent / "data"
ANNUAL, EARNINGS = "0001065280-26-000034", "0001065280-26-000033"
AMBIGUOUS = "0000104169-25-000191"
KEEP = {ANNUAL, EARNINGS, AMBIGUOUS, "0001193125-26-159306"}


class Folder:
    """A copy of some of the test filings that can be altered."""

    def __init__(self, test, keep=KEEP):
        folder = tempfile.TemporaryDirectory()
        test.addCleanup(folder.cleanup) if isinstance(test, unittest.TestCase) else \
            test.addClassCleanup(folder.cleanup)
        self.data = Path(folder.name)
        entries = [e for e in download.read_csv(DATA / "raw/manifest.csv")
                   if e["saved_file"].split("/")[1] in keep]
        for e in entries:
            target = self.data / "raw" / e["saved_file"]
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(DATA / "raw" / e["saved_file"], target)
        self.entries = {e["saved_file"]: e for e in entries}
        self.save()
        download.write_csv(self.data / "filings.csv", download.FILING_FIELDS, (
            {k: f.get(k, "") for k in download.FILING_FIELDS}
            for f in download.read_csv(DATA / "filings.csv")
            if f["accession_number"] in keep))

    def save(self):
        download.write_csv(self.data / "raw/manifest.csv", download.MANIFEST_FIELDS,
                           self.entries.values())

    def change(self, name, old, new):
        path = self.data / "raw" / name
        data = path.read_bytes()
        assert data.count(old) == 1, (name, old)
        path.write_bytes(data.replace(old, new))
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        self.entries[name].update(sha256=digest, saved_sha256=digest)
        self.save()

    def remove(self, name):
        (self.data / "raw" / name).unlink()
        del self.entries[name]
        self.save()

    def statements(self):
        """(what statements.py prints, its exit code)"""
        printed = io.StringIO()
        with mock.patch.object(sys, "argv", ["s", "--data", str(self.data)]), \
                contextlib.redirect_stdout(printed):
            try:
                statements.main()
            except SystemExit as stop:
                return printed.getvalue(), stop.code

    def inventory(self):
        """({accession: its counts}, {item ID: row})"""
        counts = inventory.build(self.data)
        rows = [r for f in sorted((self.data / "output/inventory").glob("*/*.csv"))
                for r in download.read_csv(f)]
        return {c["accession_number"]: c for c in counts}, {r["item_id"]: r for r in rows}


class Normal(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = Folder(cls)
        cls.folder.statements()
        documents.build(cls.folder.data)
        cls.counts, cls.rows = cls.folder.inventory()

    def items(self, accession, item):
        return [r for r in self.rows.values() if r["accession_number"] == accession
                and r["item"] == item]

    def test_every_document_and_summary_entry_is_listed(self):
        archive = download.Archive(self.folder.data)
        for f in download.read_csv(self.folder.data / "filings.csv"):
            accession, folder = f["accession_number"], download.filing_folder(f)
            listed = [n for _, n, _ in download.filing_documents(
                archive.read(f"{folder}/{download.header_name(f)}"))]
            self.assertEqual([r["location"] for r in self.items(accession, "document")],
                             listed)
            if archive.find(f"{folder}/FilingSummary.xml"):
                entries = list(ET.fromstring(archive.read(
                    f"{folder}/FilingSummary.xml")).iter("Report"))
                rows = self.items(accession, "summary entry")
                self.assertEqual([r["label"] for r in rows],
                                 [e.findtext("LongName") or e.findtext("ShortName")
                                  for e in entries])
                c = self.counts[accession]
                self.assertEqual(len(rows), c["statement_pages"]
                                 + c["other_entries_excluded"] + c["entries_without_page"])
            self.assertTrue(all(r["reason"] for r in
                                self.items(accession, "summary entry")))

    def test_ids_are_unique_and_stay_the_same(self):
        written = sum(len(download.read_csv(f)) for f in
                      (self.folder.data / "output/inventory").glob("*/*.csv"))
        self.assertEqual(len(self.rows), written)
        self.assertEqual(list(self.folder.inventory()[1]), list(self.rows))

    def test_tables_are_matched_to_pages_by_their_tagged_numbers(self):
        tables = self.items(ANNUAL, "table")
        source = download.Archive(self.folder.data).read(tables[0]["saved_file"][4:]
                                                         .removesuffix(".gz")).decode()
        first = [r for r in tables if r["saved_file"] == tables[0]["saved_file"]]
        self.assertEqual(len(first), source.count("<table"))
        self.assertGreater(self.counts[ANNUAL]["tables_on_a_page_fully"], 2)
        self.assertTrue(any(r["related"].startswith("R3.htm: ") for r in tables))
        self.assertTrue(all(r["related"] for r in tables))
        self.assertTrue(all(r["extraction"] == "text copy" for r in tables))

    def test_partial_page_says_how_many_numbers_and_which_rows(self):
        partial = [r for r in self.items(AMBIGUOUS, "summary entry")
                   if r["extraction"] == "partial"]
        self.assertEqual([r["not_extracted"] for r in partial], ["8"])
        self.assertEqual(int(partial[0]["extracted"]) + 8, int(partial[0]["numbers"]))
        self.assertRegex(partial[0]["reason"], r"8 numbers have no value.*rows \d+")

    def test_what_cannot_be_inspected_is_unknown_not_zero(self):
        rows = [r for r in self.rows.values() if r["item"] == "document"]
        images = [r for r in rows if r["category"] == "GRAPHIC"]
        pdfs = [r for r in rows if r["location"].endswith(".pdf")]
        self.assertTrue(images and pdfs)
        self.assertEqual({r["tables_inside"] for r in images + pdfs}, {"unknown"})
        missing = [r for r in rows if r["accession_number"] == AMBIGUOUS
                   and r["category"].startswith("EX-3")]
        for r in missing:
            self.assertEqual((r["retrieval"], r["tables_inside"]),
                             ("not downloaded", "unknown"))

    def test_filing_without_a_summary_says_so(self):
        self.assertIn("FilingSummary.xml", self.counts[EARNINGS]["note"])
        self.assertGreater(self.counts[EARNINGS]["tables_found"], 0)


class Failures(unittest.TestCase):
    def omit_page(self):
        """A statement the SEC filed under another menu category, and which an earlier
        version of download.py therefore left out."""
        folder = Folder(self, {ANNUAL})
        name = f"NFLX/{ANNUAL}/FilingSummary.xml"
        text = (folder.data / "raw" / name).read_text()
        report = next(r for r in text.split("<Report ") if "<MenuCategory>Statements" in r)
        folder.change(name, report.encode(), report.replace(
            "<MenuCategory>Statements", "<MenuCategory>Uncategorized").encode())
        return folder, report.split("<HtmlFileName>")[1].split("<")[0]

    def test_statement_in_another_category_is_still_collected(self):
        folder, page = self.omit_page()
        printed, code = folder.statements()
        self.assertEqual(code, 0, printed)
        self.assertNotIn("MISSING", printed)

    def test_statement_that_was_never_downloaded_is_not_silent(self):
        folder, page = self.omit_page()
        folder.remove(f"NFLX/{ANNUAL}/{page}")
        printed, code = folder.statements()
        self.assertIn(" 0 flagged, 0 ambiguous", printed)  # all that was read is fine
        self.assertEqual(code, 1)
        self.assertRegex(printed, rf"MISSING: .*--files {page}")
        self.assertIn("6 of 7 statement pages read", printed)
        counts, rows = folder.inventory()
        self.assertEqual(counts[ANNUAL]["statement_pages_not_extracted"], 1)
        row = next(r for r in rows.values() if r["item"] == "summary entry"
                   and r["location"] == page)
        self.assertEqual((row["category"], row["retrieval"], row["extraction"]),
                         ("Uncategorized", "not downloaded", "none"))
        self.assertIn(f"--files {page}", row["reason"])

    def test_damaged_document_is_reported(self):
        folder = Folder(self, {EARNINGS})
        name = next(n for n in folder.entries if "ex99" in n)
        path = folder.data / "raw" / name
        path.write_bytes(path.read_bytes() + b" ")
        rows = [r for r in folder.inventory()[1].values() if r["location"] in name
                and r["item"] == "document" and r["saved_file"] == f"raw/{name}"]
        self.assertEqual([r["inspection"] for r in rows], ["failed"])
        self.assertEqual(rows[0]["tables_inside"], "unknown")
        self.assertIn("does not match", rows[0]["reason"])


class Tables(unittest.TestCase):
    def test_layout_and_nested_tables_and_images(self):
        tables, images = inventory.find_tables(
            "<p>Sales</p><p>by region</p><table><tr><td>Asia</td><td>$</td><td>5</td></tr>"
            "<tr><td><table><tr><td>inner 7</td></tr></table></td></tr></table>"
            "<div style='display:none'><table><tr><td>hidden</td></tr></table></div>"
            "<table><tr><td></td></tr></table><img src='chart.jpg'>")
        self.assertEqual([t["label"] for t in tables][0], "Sales / by region")
        self.assertEqual([len(t["lines"]) for t in tables], [2, 0])
        self.assertEqual(images, 1)


if __name__ == "__main__":
    unittest.main()
