"""Tests for documents.py, on the filings saved in tests/data."""
import hashlib
import html
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import documents as d

DATA = Path(__file__).parent / "data"
TEMPORARY = tempfile.TemporaryDirectory()
OUTPUT = Path(TEMPORARY.name) / "output"
ROWS = d.build(DATA, OUTPUT)
READABLE = [r for r in ROWS if r["text_file"]]
ARCHIVE = d.Archive(DATA)
# Section of the filing, ticker, words to find, and the document they are in.
PHRASES = [
    ("accounting note", "NFLX", "content assets", "10-K"),
    ("accounting note", "JPM", "Allowance for credit losses", "10-K"),
    ("MD&A", "NFLX", "Material cash requirements from known contractual", "10-K"),
    ("MD&A", "JPM", "net interest income excluding Markets", "10-Q"),
    ("risk factors", "NFLX", "If our efforts to attract and retain members", "10-K"),
    ("shareholder letter", "NFLX", "we expect revenue growth of 17%", "EX-99.1"),
    ("earnings release", "JPM", "Jamie Dimon", "EX-99.1"),
    ("supplement", "JPM", "Tangible book value per share", "EX-99.2"),
    ("exhibit", "NFLX", "insider trading", "EX-19.1"),
]


def squeeze(text):
    """Text with nothing but its characters: no spacing and no cell separators."""
    return re.sub(r"[\s|\u200b]+", "", text)


def visible_text(source):
    """The words of an HTML document, taken out without the code under test."""
    source = re.sub(r"<!--.*?-->|<ix:header\b.*?</ix:header>|<head\b.*?</head>|"
                    r"<(script|style)\b.*?</\1>", "", source, flags=re.S | re.I)
    source = re.sub(r"<(?:DOCUMENT|TYPE|SEQUENCE|FILENAME|DESCRIPTION|TEXT)>[^\n<]*", "",
                    source)
    return squeeze(html.unescape(re.sub(r"<[^>]+>", "", source)))


def original(row):
    return ARCHIVE.read(f"{d.filing_folder(row)}/{row['file']}").decode("utf-8", "replace")


def text_of(row):
    return (OUTPUT.parent / row["text_file"]).read_text(encoding="utf-8")


def body(row):
    lines = text_of(row).split("\n")
    return [l for l in lines[lines.index(d.RULE) + 1:] if not d.MARKER.match(l)]


class Originals(unittest.TestCase):
    def test_saved_files_match_the_checksums_of_the_originals(self):
        for name, entry in ARCHIVE.entries.items():
            data = ARCHIVE.read(name.removesuffix(".gz"))
            self.assertEqual(hashlib.sha256(data).hexdigest(), entry["sha256"], name)

    def test_every_document_in_a_filing_is_accounted_for(self):
        for f in d.read_csv(DATA / "filings.csv"):
            header = ARCHIVE.read(f"{d.filing_folder(f)}/{d.header_name(f)}").decode()
            listed = set(re.findall(r"^&lt;FILENAME&gt;(.+)$", header, re.M))
            listed = {n for n in listed if re.search(r"\.(htm|pdf|txt|jpg|gif|png)$", n)
                      and not re.fullmatch(r"R\d+\.htm", n)}
            rows = [r for r in ROWS if r["accession_number"] == f["accession_number"]]
            self.assertEqual({r["file"] for r in rows}, listed, f["accession_number"])
            for r in rows:
                self.assertEqual(r["status"] in ("missing", "link only"),
                                 ARCHIVE.find(f"{d.filing_folder(f)}/{r['file']}") is None)

    def test_undownloaded_or_damaged_filing_gives_a_clear_error(self):
        filing = dict(ticker="X", cik="1", form="8-K", accession_number="1-2-3")
        filing.update(filing_date="", period_end="")
        row, = d.convert(filing, ARCHIVE, OUTPUT)  # the other filings are still read
        self.assertEqual(row["status"], "missing")
        self.assertIn("has not been downloaded", row["note"])
        name, entry = next(iter(ARCHIVE.entries.items()))
        with mock.patch.dict(ARCHIVE.entries, {name: dict(entry, saved_sha256="0")}):
            with self.assertRaisesRegex(ValueError, "does not match"):
                ARCHIVE.read(name)


class TextCopies(unittest.TestCase):
    def test_no_visible_text_is_lost_or_reordered(self):
        tested = 0
        for row in READABLE:
            if row["file"].endswith(".pdf"):
                continue
            source = original(row)
            hidden = re.findall(r'<(\w+)[^>]*display:\s*none[^>]*(?<!/)>(.*?)</\1>',
                                source.split("</ix:header>")[-1], re.S)
            self.assertEqual({squeeze(html.unescape(re.sub("<[^>]+>", "", t)))
                              for _, t in hidden} - {""}, set(), row["file"])
            self.assertTrue(squeeze("".join(body(row))) == visible_text(source),
                            row["file"])
            tested += 1
        self.assertGreater(tested, 25)

    def test_copies_are_labelled_and_name_their_original(self):
        for row in READABLE:
            text = text_of(row)
            self.assertTrue(text.startswith("EXTRACTED TEXT FOR SEARCHING - NOT THE "
                                            "ORIGINAL"))
            self.assertIn(row["url"], text)
            self.assertIn(row["sha256"], text)

    def test_scanned_exhibit_is_not_passed_off_as_searchable(self):
        scanned = [r for r in ROWS if r["status"] == "images only"]
        self.assertEqual([(r["ticker"], r["document"]) for r in scanned],
                         [("JPM", "EX-3.1")])

    def test_garbled_page_is_labelled(self):
        lines, count = d.mark_garbled(["[[page 1]]", "Our Shareholders", "[[page 2]]",
                                       "MESSAGE 01 22341\u00ffFROM 6780\u00ff8OUR"])
        self.assertEqual(count, 1)
        self.assertTrue(lines[3].startswith("[[warning garbled text"))
        self.assertEqual(d.mark_garbled(["no page marker"]), (["no page marker"], 0))

    def test_searches_name_what_they_cannot_read(self):
        self.assertEqual([(r["ticker"], r["document"]) for r in d.unsearchable(OUTPUT)],
                         [("JPM", "EX-3.1")])
        self.assertEqual(d.unsearchable(OUTPUT, "NFLX"), [])

    @unittest.skipUnless(shutil.which("pdftotext"), "pdftotext is not installed")
    def test_pdf_is_read(self):
        self.assertTrue(d.find(OUTPUT, "Total content obligations", "NFLX"))

    def test_pdf_without_pdftotext_is_labelled(self):
        with mock.patch.object(d.shutil, "which", return_value=None):
            self.assertIsNone(d.read_lines("a.pdf", b""))

    def test_garbled_text_is_told_from_foreign_names_and_symbols(self):
        self.assertTrue(d.is_garbled("MESSAGE 01 22341\u00ffFROM 6780\u00ff8OUR"))
        self.assertFalse(d.is_garbled("Société Générale, Zürich – €1,234 • “Señor” ™ ½"))
        self.assertFalse(d.is_garbled(""))

    def test_table_rows_stay_on_one_line(self):
        lines = d.html_lines("<table><tr><td>Revenue</td><td>$</td><td>1,234</td>"
                             "<td>(56</td><td>)%</td></tr></table>")
        self.assertEqual(lines[1:], ["Revenue | $1,234 | (56)%"])


class Search(unittest.TestCase):
    def test_phrases_are_found_and_traced_to_the_original(self):
        for kind, company, words, document in PHRASES:
            with self.subTest(kind, words=words):
                hits = [h for h in d.find(OUTPUT, words, company) if h["document"] == document]
                self.assertTrue(hits)
                hit = hits[0]
                line = text_of(hit).split("\n")[hit["line"] - 1]
                self.assertEqual(line, hit["text"])
                self.assertTrue(hit["page"])
                if hit["file"].endswith(".pdf"):
                    continue
                source = original(hit)
                self.assertIn(squeeze(line), visible_text(source))
                if "#" in hit["link"]:
                    self.assertIn(f'id="{hit["link"].split("#")[1]}"', source)

    def test_heading_of_a_copy_is_not_searched(self):
        self.assertEqual(d.find(OUTPUT, "NOT THE ORIGINAL DOCUMENT"), [])

    def test_sections_are_named(self):
        hit = next(h for h in d.find(OUTPUT, "Material cash requirements from "
                                     "known contractual", "NFLX") if h["document"] == "10-K")
        self.assertIn("Discussion and Analysis", hit["section"])

    def test_words_that_are_not_there(self):
        self.assertEqual(d.find(OUTPUT, "zzz not in any filing zzz"), [])

    def test_no_company_is_named_in_the_code(self):
        for file in ("documents.py", "download.py"):
            code = (DATA.parents[1] / file).read_text().lower()
            for word in ("netflix", "nflx", "jpm", "morgan", "19617", "1065280"):
                self.assertNotIn(word, code)


if __name__ == "__main__":
    unittest.main()
