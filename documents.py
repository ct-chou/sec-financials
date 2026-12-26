"""Make searchable text copies of the saved original documents.

    python3 documents.py                      write the text copies and the two lists
    python3 documents.py find "some words"    search them (add --company NAME)

Reads only saved files; makes no network calls. The copies are for finding things.
The saved original, or its link at the SEC, is what to read and quote.

    output/text/<company>/<accession>/<file>.txt   text copies
    output/documents.csv                           every document, saved or not
    output/filings_available.csv                   what else the company has filed
"""
import csv
import gzip
import hashlib
import re
import sys
import unicodedata
from collections import defaultdict
from html.parser import HTMLParser
from pathlib import Path

from download import (filing_documents, filing_folder, filing_url, is_readable,
                      read_csv, read_index, related_filings)

ROOT = Path(__file__).resolve().parent
TEXT = ROOT / "output" / "text"
DOCUMENT_FIELDS = ["company", "form_type", "role", "filing_date", "accession_number",
                   "document", "description", "file", "status", "characters", "pages",
                   "text_file", "saved_original", "url", "sha256", "note"]
AVAILABLE_FIELDS = ["company", "form", "filing_date", "report_date", "items",
                    "accession_number", "collected", "url"]
BLOCKS = {"p", "div", "tr", "table", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5",
          "h6", "hr", "title", "body"}
VOID = {"br", "hr", "img", "meta", "link", "input", "col"}
MARKER = re.compile(r"^\[\[(page|section|image|warning) (.*)\]\]$")


def clean(text):
    return re.sub(r"\s+", " ", text).strip()


def section_titles(source):
    """{anchor: title} from the document's own table of contents: the text of the
    first run of links to each anchor, leaving out page numbers."""
    titles, last = {}, None
    for anchor, body in re.findall(r'<a\b[^>]*href="#([^"]+)"[^>]*>(.*?)</a>', source,
                                   re.S | re.I):
        parser = TextParser({})
        parser.feed(body)
        text = clean(" ".join(parser.finish()))
        if anchor != last and anchor in titles:
            last = None  # a later cross-reference, not the table of contents
            continue
        last = anchor
        titles.setdefault(anchor, [])
        if re.search("[A-Za-z]", text) and text not in titles[anchor]:
            titles[anchor].append(text)
    return {a: " ".join(t) for a, t in titles.items() if t}


class TextParser(HTMLParser):
    """HTML to lines: one per paragraph or table row, cells separated by ' | '."""

    def __init__(self, titles):
        super().__init__()
        self.titles, self.lines, self.line, self.cells = titles, [], [], None
        self.page, self.hidden, self.table_depth = 1, None, 0

    def finish(self):
        self.close()
        self.end_line()
        return self.lines

    def end_line(self):
        text = clean("".join(self.line))
        self.line = []
        if text:
            self.lines.append(text)

    def marker(self, kind, text):
        """Put a marker on its own line, without splitting a table row."""
        if self.cells is None:
            self.end_line()
        self.lines.append(f"[[{kind} {text}]]")

    def new_page(self):
        self.page += 1
        self.marker("page", self.page)

    def handle_starttag(self, tag, attrs):
        attrs = {k: v or "" for k, v in attrs}
        if self.hidden:
            if tag == self.hidden[0]:
                self.hidden[1] += 1
            return
        style = attrs.get("style", "").replace(" ", "").lower()
        if tag not in VOID and ("display:none" in style or
                                tag in ("ix:header", "script", "style", "head")):
            self.hidden = [tag, 1]
            return
        breaks = re.search(r"(?:page-)?break-(before|after):(?:always|page)", style)
        if breaks and breaks[1] == "before":
            self.new_page()
        anchor = attrs.get("id") or attrs.get("name")
        if anchor in self.titles:
            self.marker("section", f"{self.titles.pop(anchor)} #{anchor}")
        if tag == "table":
            self.table_depth += 1
        if tag == "tr" and self.table_depth == 1:
            self.end_line()
            self.cells = []
        elif tag in ("td", "th") and self.cells is not None:
            if self.table_depth == 1:
                self.line = []
        elif tag == "br" or tag in BLOCKS:
            if self.cells is None:
                self.end_line()
            else:
                self.line.append(" ")
        if tag == "img":
            self.marker("image", clean(f"{attrs.get('src', '')} {attrs.get('alt', '')}"))
        if breaks and breaks[1] == "after":
            self.new_page()

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden[0]:
                self.hidden[1] -= 1
                if not self.hidden[1]:
                    self.hidden = None
            return
        if tag in ("td", "th") and self.cells is not None and self.table_depth == 1:
            if text := clean("".join(self.line)):
                self.add_cell(text)
            self.line = []
        elif tag == "tr" and self.cells is not None and self.table_depth == 1:
            self.line, cells = [], self.cells
            self.cells = None
            if cells:
                self.lines.append(" | ".join(cells))
        elif tag in BLOCKS:
            if self.cells is None:
                self.end_line()
            else:
                self.line.append(" ")
        if tag == "table":
            self.table_depth = max(0, self.table_depth - 1)

    def add_cell(self, text):
        """Filings put '$', ')' and '%' in cells of their own; rejoin them."""
        if self.cells and re.fullmatch(r"\)?%?\)?", text):
            self.cells[-1] += text
        elif self.cells and re.fullmatch(r"[$€£¥]", self.cells[-1]):
            self.cells[-1] += text
        else:
            self.cells.append(text)

    def handle_data(self, data):
        if not self.hidden:
            self.line.append(data)


def html_lines(source):
    if source.lstrip().startswith("<DOCUMENT>"):
        source = source.split("<TEXT>", 1)[1]  # the SEC's wrapper, not the document
    parser = TextParser(section_titles(source))
    parser.feed(source)
    return ["[[page 1]]"] + parser.finish()


def pdf_lines(text):
    """pdftotext output to lines: one per paragraph, with page markers."""
    lines = []
    for number, page in enumerate(text.removesuffix("\f").split("\f"), 1):
        lines.append(f"[[page {number}]]")
        lines += filter(None, map(clean, re.split(r"\n\s*\n", page)))
    return lines


def is_garbled(text):
    """True if over 2% of the characters never belong in English text. A PDF that does
    not record which letters its shapes stand for comes out this way."""
    characters = [c for c in text if not c.isspace()]
    strange = sum(c in "\u00ff\ufffd" or unicodedata.category(c) in ("Cc", "Co", "Cn")
                  for c in characters)
    return strange > 0.02 * len(characters)


def mark_garbled(lines):
    """(lines with a warning under each garbled page's marker, number of them)"""
    pages, count = [], 0
    for line in lines:
        if line.startswith("[[page "):
            pages.append([])
        pages[-1].append(line)
    for page in pages:
        if is_garbled("".join(l for l in page if not MARKER.match(l))):
            page.insert(1, "[[warning garbled text; open the original]]")
            count += 1
    return [line for page in pages for line in page], count


# ---------------------------------------------------------------- all documents

def collected_filings():
    """Every filing whose documents are wanted, with the role it was chosen for,
    and a list of (filing, role) for related filings that were not found."""
    manifest = read_csv(ROOT / "raw" / "manifest.csv")
    covered = [f for f in read_csv(ROOT / "filings.csv") if f["statements"]]
    filings, absent = [], []
    for filing in covered:
        index = read_index(filing["company"], manifest)
        filings.append(dict(filing, role="periodic report"))
        for role, found in related_filings(filing, index):
            filings += [dict(f, role=role) for f in found]
            if not found:
                absent.append((filing, role))
    filings += [dict(f, role=f["reason"]) for f in
                read_csv(ROOT / "extra_documents.csv")]
    return filings, absent


def saved_text(entry):
    data = (ROOT / "raw" / entry["saved_file"]).read_bytes()
    if hashlib.sha256(data).hexdigest() != entry["saved_sha256"]:
        raise ValueError(f"{entry['saved_file']} does not match manifest.csv")
    return gzip.decompress(data).decode("utf-8", "replace")


def convert(filing, cik, manifest):
    """Write one filing's text copies; return its rows for documents.csv."""
    folder = filing_folder(filing)
    header = (ROOT / "raw" / folder /
              f"{filing['accession_number']}-index-headers.html").read_bytes()
    filed = re.search(rb"^<FILING-DATE>(\d{4})(\d\d)(\d\d)", header, re.M)
    filed = b"-".join(filed.groups()).decode()
    rows = []
    for kind, name, description in filing_documents(header):
        if not is_readable(filing, kind) and kind != "GRAPHIC":
            continue
        url = filing_url(filing, cik) + name
        row = dict.fromkeys(DOCUMENT_FIELDS, "")
        row.update(company=filing["company"], form_type=filing["form_type"],
                   role=filing["role"], filing_date=filed,
                   accession_number=filing["accession_number"], document=kind,
                   description="" if description == kind else description,
                   file=name, url=url, status="link only")
        rows.append(row)
        if kind == "GRAPHIC":
            row["note"] = "image; not saved"
            continue
        is_pdf = name.lower().endswith(".pdf")
        entry = manifest.get(f"{folder}/{name}" + (".txt.gz" if is_pdf else ".gz"))
        if entry is None:
            row.update(status="missing", note="run download.py")
            continue
        text = saved_text(entry)
        lines = pdf_lines(text) if is_pdf else html_lines(text)
        lines, garbled = mark_garbled(lines)
        original = entry if not is_pdf else manifest.get(f"{folder}/{name}")
        words = sum(len(l) for l in lines if not MARKER.match(l))
        row.update(status="saved" if original else "text only", characters=words,
                   pages=sum(l.startswith("[[page ") for l in lines),
                   text_file=f"output/text/{folder}/{name}.txt", sha256=entry["sha256"],
                   saved_original=f"raw/{original['saved_file']}" if original else "",
                   note="" if original else entry["filter"])
        images = sum(l.startswith("[[image ") for l in lines)
        if words < 200 * row["pages"] and images >= row["pages"] / 2:
            row.update(status="images only", note=f"{images} page images; the text "
                       "cannot be searched, so open the original")
        elif not words:
            row.update(status="no text", note="nothing readable was extracted")
        elif garbled:
            row.update(status="garbled", note="; ".join(filter(None, [
                f"{garbled} of {row['pages']} pages are garbled and cannot be searched "
                "reliably, so open the original", row["note"]])))
        top = ["EXTRACTED TEXT FOR SEARCHING - NOT THE ORIGINAL DOCUMENT",
               f"{filing['company']} {filing['form_type']} filed {filed}, "
               f"document {kind}, accession number {filing['accession_number']}",
               f"Original: {url}", f"SHA-256 of original: {entry['sha256']}",
               "Pages are counted from the start of the file. Section markers end with "
               "the anchor to add to the link.", "-" * 72]
        path = TEXT / folder / f"{name}.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(top + lines) + "\n", encoding="utf-8")
    return rows


def write_csv(path, fields, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def build():
    companies = {c["company"]: c["cik"] for c in read_csv(ROOT / "companies.csv")}
    entries = read_csv(ROOT / "raw" / "manifest.csv")
    manifest = {e["saved_file"]: e for e in entries}
    filings, absent = collected_filings()
    rows = []
    for filing in filings:
        rows += convert(filing, companies[filing["company"]], manifest)
    for filing, role in absent:
        rows.append(dict(dict.fromkeys(DOCUMENT_FIELDS, ""), company=filing["company"],
                         role=role, status="missing",
                         note=f"none found for the {filing['form_type']} to "
                              f"{filing['period_end']}; try download.py "
                              "--refresh-index"))
    write_csv(ROOT / "output" / "documents.csv", DOCUMENT_FIELDS, rows)
    collected = {f["accession_number"] for f in filings}
    available = []
    for company, cik in companies.items():
        for e in read_index(company, entries):
            link = filing_url(dict(accession_number=e["accessionNumber"]), cik)
            available.append(dict(
                company=company, form=e["form"], filing_date=e["filingDate"],
                report_date=e["reportDate"], items=e["items"],
                accession_number=e["accessionNumber"], url=link + e["primaryDocument"],
                collected="yes" if e["accessionNumber"] in collected else ""))
    write_csv(ROOT / "output" / "filings_available.csv", AVAILABLE_FIELDS, available)
    return rows


def find(phrase, company=""):
    """Where a phrase appears: document, page, section, line and link. Ignores case,
    spacing, curly quotes and long dashes."""
    def plain(text):
        text = text.translate(str.maketrans("‘’“”–—\xa0", "''\"\"-- "))
        return clean(text).lower()
    wanted, hits = plain(phrase), []
    for row in read_csv(ROOT / "output" / "documents.csv"):
        if not row["text_file"] or company.lower() not in row["company"].lower():
            continue
        page, section, anchor = "", "", ""
        lines = (ROOT / row["text_file"]).read_text(encoding="utf-8").split("\n")
        for number, line in enumerate(lines, 1):
            if marker := MARKER.match(line):
                if marker[1] == "page":
                    page = marker[2]
                elif marker[1] == "section":
                    section, _, anchor = marker[2].rpartition(" #")
                continue
            if number > 6 and wanted in plain(line):
                hits.append(dict(row, page=page, section=section, line=number,
                                 text=line, link=row["url"] + (
                                     f"#{anchor}" if anchor else "")))
    return hits


def unsearchable(company=""):
    """Documents that a search can miss words in."""
    return [r for r in read_csv(ROOT / "output" / "documents.csv")
            if r["status"] in ("garbled", "images only", "no text")
            and company.lower() in r["company"].lower()]


def main():
    arguments = sys.argv[1:]
    if arguments[:1] == ["find"]:
        company = ""
        if "--company" in arguments:
            i = arguments.index("--company")
            company = arguments[i + 1]
            del arguments[i:i + 2]
        hits = find(" ".join(arguments[1:]), company)
        for h in hits:
            at = clean(h["text"])
            if h["status"] == "garbled":
                print("WARNING: garbled document; open the original")
            print(f"{h['company']} {h['form_type']} {h['document']} filed "
                  f"{h['filing_date']}, page {h['page']}"
                  + (f", {h['section']}" if h["section"] else ""))
            print(f"  {at[:300]}{'...' if len(at) > 300 else ''}")
            print(f"  {h['text_file']}:{h['line']}\n  {h['link']}\n")
        print(f"{len(hits)} found")
        for r in unsearchable(company):
            print(f"Not reliably searched: {r['company']} {r['form_type']} "
                  f"{r['document']} filed {r['filing_date']} ({r['note']})\n  {r['url']}")
        return
    rows = build()
    counts = defaultdict(int)
    for r in rows:
        counts[r["status"]] += 1
    print(f"{len(rows)} documents: " + ", ".join(
        f"{n} {status}" for status, n in sorted(counts.items())))
    sys.exit(1 if counts["missing"] or counts["no text"] else 0)


if __name__ == "__main__":
    main()
