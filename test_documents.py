"""Phase 2 acceptance tests for documents.py.

Run: python3 -m unittest -v test_documents
"""
import gzip
import hashlib
import html
import re
import unittest

import documents as d
import download

ROWS = d.build()
READABLE = [r for r in ROWS if r["text_file"]]
MANIFEST = d.read_csv(d.ROOT / "raw" / "manifest.csv")
# Section of the filing, company, words to find, and the document they are in.
PHRASES = [
    ("accounting note", "Netflix", "content assets", "10-K"),
    ("accounting note", "JPMorgan", "Allowance for credit losses", "10-K"),
    ("MD&A", "Netflix", "Material cash requirements from known contractual", "10-K"),
    ("MD&A", "JPMorgan", "net interest income excluding Markets", "10-Q"),
    ("risk factors", "Netflix", "If our efforts to attract and retain members", "10-K"),
    ("shareholder letter", "Netflix", "we expect revenue growth of 17%", "EX-99.1"),
    ("earnings release", "JPMorgan", "Jamie Dimon", "EX-99.1"),
    ("supplement", "JPMorgan", "Tangible book value per share", "EX-99.2"),
    ("exhibit", "Netflix", "insider trading", "EX-19.1"),
    ("annual report PDF", "JPMorgan", "Dear Fellow Shareholders", "ARS"),
    ("annual report PDF", "Netflix", "Total content obligations", "ARS"),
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
    return gzip.decompress((d.ROOT / row["saved_original"]).read_bytes()).decode(
        "utf-8", "replace")


def body(row):
    lines = (d.ROOT / row["text_file"]).read_text(encoding="utf-8").split("\n")[6:]
    return [l for l in lines if not d.MARKER.match(l)]


class Originals(unittest.TestCase):
    def test_saved_files_match_the_checksums_of_the_originals(self):
        for e in MANIFEST:
            if e["filter"]:
                continue  # rows or text taken from a larger original
            data = (d.ROOT / "raw" / e["saved_file"]).read_bytes()
            if e["saved_file"].endswith(".gz"):
                data = gzip.decompress(data)
            self.assertEqual(hashlib.sha256(data).hexdigest(), e["sha256"],
                             e["saved_file"])

    def test_every_filing_and_exhibit_is_accounted_for(self):
        filings, absent = d.collected_filings()
        self.assertEqual(absent, [])
        self.assertEqual(len(filings), 21)
        for f in filings:
            header = (d.ROOT / "raw" / d.filing_folder(f) /
                      f"{f['accession_number']}-index-headers.html").read_text()
            listed = set(re.findall(r"^&lt;FILENAME&gt;(.+)$", header, re.M))
            listed = {n for n in listed if re.search(r"\.(htm|pdf|txt|jpg|gif|png)$", n)
                      and not re.fullmatch(r"R\d+\.htm", n)}
            rows = {r["file"] for r in ROWS
                    if r["accession_number"] == f["accession_number"]}
            self.assertEqual(rows, listed, f["accession_number"])

    def test_each_quarter_has_its_earnings_release(self):
        found = {(r["company"], r["filing_date"]) for r in ROWS
                 if r["role"] == "earnings release" and r["document"] == "EX-99.1"}
        self.assertEqual(found, {
            ("Netflix", "2025-10-21"), ("Netflix", "2026-01-20"),
            ("JPMorgan Chase", "2025-10-14"), ("JPMorgan Chase", "2026-01-13"),
            # The June 23 filing gave preliminary results.
            ("Nike", "2026-03-31"), ("Nike", "2026-06-23"), ("Nike", "2026-06-30"),
            ("Walmart", "2025-11-20"), ("Walmart", "2026-02-19")})

    def test_nothing_related_is_reported_as_none(self):
        filing = dict(company="X", form_type="10-K", period_end="2025-12-31")
        self.assertEqual(download.related_filings(filing, []),
                         [("earnings release", []), ("annual report", [])])
        other = dict(form="8-K", items="5.02,9.01", filingDate="2026-01-15",
                     accessionNumber="1")
        self.assertEqual(download.related_filings(filing, [other])[0][1], [])

    def test_large_pdf_keeps_its_link_and_checksum(self):
        row = next(r for r in ROWS if r["status"] == "text only")
        self.assertTrue(row["url"].endswith(".pdf") and len(row["sha256"]) == 64)
        self.assertIn("not stored", row["note"])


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
        self.assertGreater(tested, 40)

    def test_copies_are_labelled_and_name_their_original(self):
        for row in READABLE:
            text = (d.ROOT / row["text_file"]).read_text(encoding="utf-8")
            self.assertTrue(text.startswith("EXTRACTED TEXT FOR SEARCHING - NOT THE "
                                            "ORIGINAL"))
            self.assertIn(row["url"], text)
            self.assertIn(row["sha256"], text)

    def test_scanned_exhibit_is_not_passed_off_as_searchable(self):
        scanned = [r for r in ROWS if r["status"] == "images only"]
        self.assertEqual([(r["company"], r["document"]) for r in scanned],
                         [("JPMorgan Chase", "EX-3.1")])

    def test_garbled_pdf_is_labelled(self):
        garbled = [r for r in ROWS if r["status"] == "garbled"]
        self.assertEqual([(r["company"], r["document"]) for r in garbled],
                         [("Nike", "ARS")])
        text = (d.ROOT / garbled[0]["text_file"]).read_text(encoding="utf-8")
        page = text.split("[[page 8]]\n")[1]
        self.assertTrue(page.startswith("[[warning garbled text"))
        self.assertEqual([r["url"] for r in d.unsearchable("nike")], [garbled[0]["url"]])
        self.assertEqual(d.unsearchable("netflix"), [])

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
                hits = [h for h in d.find(words, company) if h["document"] == document]
                self.assertTrue(hits)
                hit = hits[0]
                line = (d.ROOT / hit["text_file"]).read_text(
                    encoding="utf-8").split("\n")[hit["line"] - 1]
                self.assertEqual(line, hit["text"])
                self.assertTrue(hit["page"])
                if hit["file"].endswith(".pdf"):
                    continue
                source = original(hit)
                self.assertIn(squeeze(line), visible_text(source))
                if "#" in hit["link"]:
                    self.assertIn(f'id="{hit["link"].split("#")[1]}"', source)

    def test_sections_are_named(self):
        hit = next(h for h in d.find("Material cash requirements from known contractual",
                                     "Netflix") if h["document"] == "10-K")
        self.assertIn("Discussion and Analysis", hit["section"])

    def test_words_that_are_not_there(self):
        self.assertEqual(d.find("zzz not in any filing zzz"), [])

    def test_no_company_is_named_in_the_code(self):
        for file in ("documents.py", "download.py"):
            code = (d.ROOT / file).read_text().lower()
            for word in ("netflix", "nflx", "jpm", "morgan", "19617", "1065280"):
                self.assertNotIn(word, code)


if __name__ == "__main__":
    unittest.main()
