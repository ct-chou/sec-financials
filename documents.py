"""Make searchable text copies of the downloaded documents.

    python3 documents.py                      write the text copies and the list
    python3 documents.py find "some words"    search them (add --ticker ABC)

Add --data FOLDER as for download.py. Reads only downloaded files; makes no network
calls. The copies are for finding things. The original is what to read and quote.

    output/text/<ticker>/<accession>/<file>.txt    text copies
    output/documents.csv                           every document in every filing
"""
import argparse
import re
import shutil
import subprocess
import unicodedata
from collections import Counter
from html.parser import HTMLParser

from download import (DEFAULT, DOCUMENTS, STATEMENTS, Archive, RequestError,
                      add_data_option, filing_documents, filing_folder, filing_url,
                      finish, get_hint, header_name, is_readable, read_csv, role,
                      write_csv)

DOCUMENT_FIELDS = ["ticker", "form", "role", "filing_date", "period_end",
                   "accession_number", "document", "description", "file", "status",
                   "characters", "pages", "text_file", "saved_original", "url", "sha256",
                   "note"]
RULE = "-" * 72  # ends the heading of each text copy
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
        if line.startswith("[[page ") or not pages:
            pages.append([])
        pages[-1].append(line)
    for page in pages:
        if is_garbled("".join(l for l in page if not MARKER.match(l))):
            page.insert(1, "[[warning garbled text; open the original]]")
            count += 1
    return [line for page in pages for line in page], count


# ---------------------------------------------------------------- all documents

def pdf_text(data):
    """A PDF's text, or None if pdftotext (poppler-utils) is not installed."""
    if not shutil.which("pdftotext"):
        return None
    return subprocess.run(["pdftotext", "-enc", "UTF-8", "-", "-"], input=data,
                          capture_output=True, check=True).stdout.decode("utf-8")


def read_lines(name, data):
    """A document's text as lines, or None if it cannot be extracted here."""
    if name.lower().endswith(".pdf"):
        text = pdf_text(data)
        return None if text is None else pdf_lines(text)
    text = data.decode("utf-8", "replace")
    if name.lower().endswith(".txt"):
        return ["[[page 1]]"] + [l for l in map(clean, text.split("\n")) if l]
    return html_lines(text)


def mark_removed(row, earlier):
    """A document that was removed since it was downloaded. Its text copy stays."""
    kept = {k: earlier[k] for k in ("characters", "pages", "text_file", "saved_original",
                                    "sha256")} if earlier else {}
    note = "the original was removed since it was downloaded"
    old = earlier["note"].removeprefix(note).removeprefix("; ") if earlier else ""
    row.update(kept, status="removed", note=note + (f"; {old}" if old else ""))
    return row


def convert(filing, archive, output, earlier=None):
    """Write one filing's text copies; return its rows for documents.csv. earlier is
    {file: its row} from the last run."""
    folder, earlier = filing_folder(filing), earlier or {}
    try:
        header = archive.read(f"{folder}/{header_name(filing)}")
    except (OSError, ValueError) as error:
        if archive.status(filing, header_name(filing))[0] == "removed" and earlier:
            return [mark_removed(dict(r), r) if archive.status(filing, name)[0]
                    == "removed" else r for name, r in earlier.items()]
        row = dict.fromkeys(DOCUMENT_FIELDS, "")
        row.update({k: filing[k] for k in ("ticker", "form", "filing_date", "period_end",
                                           "accession_number")})
        return [dict(row, status="missing", note=f"no document was read: {error}; use "
                     + get_hint(filing, [header_name(filing)]))]
    rows = []
    for kind, name, description in filing_documents(header):
        if not is_readable(filing, kind) and kind != "GRAPHIC":
            continue
        row = dict.fromkeys(DOCUMENT_FIELDS, "")
        row.update({k: filing[k] for k in ("ticker", "form", "filing_date", "period_end",
                                           "accession_number")})
        row.update(role=role(filing), document=kind, file=name,
                   description="" if description == kind else description,
                   url=filing_url(filing) + name, status="link only")
        rows.append(row)
        if kind == "GRAPHIC":
            row["note"] = "image; not saved"
            continue
        entry = archive.find(f"{folder}/{name}")
        state, reason = archive.status(filing, name)
        if state == "removed":
            mark_removed(row, earlier.get(name))
            continue
        if state != "held":
            groups = [DEFAULT, DOCUMENTS] + [STATEMENTS] * (kind == filing["form"])
            row.update(status="missing", note=reason or "not downloaded") if \
                archive.was_requested(filing, name, *groups) else \
                row.update(status="not requested", note="use "
                           + get_hint(filing, [name]))
            continue
        row.update(status="saved", saved_original=f"raw/{entry['saved_file']}",
                   sha256=entry["sha256"])
        try:
            lines = read_lines(name, archive.read(f"{folder}/{name}"))
        except (OSError, ValueError) as error:
            row.update(status="damaged", note=f"{error}; use "
                       + get_hint(filing, [name]))
            continue
        if lines is None:
            row.update(status="no text", note="install pdftotext (poppler-utils)")
            continue
        lines, garbled = mark_garbled(lines)
        words = sum(len(l) for l in lines if not MARKER.match(l))
        images = sum(l.startswith("[[image ") for l in lines)
        row.update(characters=words, pages=sum(l.startswith("[[page ") for l in lines),
                   text_file=f"output/text/{folder}/{name}.txt")
        if words < 200 * row["pages"] and images >= row["pages"] / 2:
            row.update(status="images only", note=f"{images} page images; the text "
                       "cannot be searched, so open the original")
        elif not words:
            row.update(status="no text", note="nothing readable was extracted")
        elif garbled:
            row.update(status="garbled", note=f"{garbled} of {row['pages']} pages are "
                       "garbled and cannot be searched reliably, so open the original")
        top = ["EXTRACTED TEXT FOR SEARCHING - NOT THE ORIGINAL DOCUMENT",
               f"{filing['ticker']} {filing['form']} filed {filing['filing_date']}, "
               f"document {kind}, accession number {filing['accession_number']}",
               f"Original: {row['url']}", f"SHA-256 of original: {entry['sha256']}",
               "Pages are counted from the start of the file. Section markers end with "
               "the anchor to add to the link.", RULE]
        path = output / "text" / folder / f"{name}.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(top + lines) + "\n", encoding="utf-8")
    return rows


def build(data, output=None):
    """Convert every downloaded filing; return the rows of documents.csv."""
    archive, output = Archive(data), output or data / "output"
    rows, earlier = [], {}
    if (output / "documents.csv").exists():
        for r in read_csv(output / "documents.csv"):
            if r["file"]:
                earlier.setdefault(r["accession_number"], {})[r["file"]] = r
    for filing in read_csv(data / "filings.csv"):
        before = earlier.get(filing["accession_number"])
        if archive.state(filing) or before:
            rows += convert(filing, archive, output, before)
    write_csv(output / "documents.csv", DOCUMENT_FIELDS, rows)
    return rows


def find(output, phrase, ticker=""):
    """Where a phrase appears: document, page, section, line and link. Ignores case,
    spacing, curly quotes and long dashes."""
    def plain(text):
        text = text.translate(str.maketrans("‘’“”–—\xa0", "''\"\"-- "))
        return clean(text).lower()
    wanted, hits = plain(phrase), []
    for row in read_csv(output / "documents.csv"):
        if not row["text_file"] or ticker.upper() not in ("", row["ticker"]):
            continue
        page, section, anchor = "", "", ""
        lines = (output.parent / row["text_file"]).read_text(
            encoding="utf-8").split("\n")
        start = lines.index(RULE) + 1
        for number, line in enumerate(lines, 1):
            if marker := MARKER.match(line):
                if marker[1] == "page":
                    page = marker[2]
                elif marker[1] == "section":
                    section, _, anchor = marker[2].rpartition(" #")
                continue
            if number > start and wanted in plain(line):
                hits.append(dict(row, page=page, section=section, line=number,
                                 text=line, link=row["url"] + (
                                     f"#{anchor}" if anchor else "")))
    return hits


def unsearchable(output, ticker=""):
    """Documents that a search can miss words in."""
    return [r for r in read_csv(output / "documents.csv")
            if (r["status"] in ("garbled", "images only", "no text", "damaged")
                or r["status"] == "removed" and (
                    not r["text_file"] or "cannot be searched" in r["note"]))
            and ticker.upper() in ("", r["ticker"])]


def not_held(output, ticker=""):
    """Documents that are not searched because they were never downloaded."""
    return [r for r in read_csv(output / "documents.csv")
            if r["status"] in ("missing", "not requested")
            and ticker.upper() in ("", r["ticker"])]


def main():
    parser = argparse.ArgumentParser(description="Make and search text copies of the "
                                                 "downloaded documents.")
    parser.add_argument("command", nargs="?", choices=["find"], help="search the copies")
    parser.add_argument("words", nargs="*", help="words to find, as a phrase")
    parser.add_argument("--ticker", default="", help="search one company only")
    add_data_option(parser)
    options = parser.parse_intermixed_args()
    output = options.data / "output"

    def search():
        if not options.words:
            raise RequestError("Give the words to find.")
        if not (output / "documents.csv").exists():
            raise RequestError("There are no text copies yet; run documents.py first.")
        hits = find(output, " ".join(options.words), options.ticker)
        for h in hits:
            if h["status"] == "garbled":
                print("WARNING: garbled document; open the original")
            print(f"{h['ticker']} {h['form']} {h['document']} filed "
                  f"{h['filing_date']}, page {h['page']}"
                  + (f", {h['section']}" if h["section"] else ""))
            print(f"  {h['text'][:300]}{'...' if len(h['text']) > 300 else ''}")
            print(f"  {h['text_file']}:{h['line']}\n  {h['link']}\n")
        print(f"{len(hits)} found")
        unread = unsearchable(output, options.ticker)
        for r in unread:
            print(f"Not reliably searched: {r['ticker']} {r['form']} "
                  f"{r['document']} filed {r['filing_date']} ({r['note']})\n  {r['url']}")
        absent = not_held(output, options.ticker)
        for (ticker, form, filed), count in Counter(
                (r["ticker"], r["form"], r["filing_date"]) for r in absent).items():
            print(f"Not searched: {count} documents of {ticker} {form} filed {filed}, "
                  "which are not downloaded")
        return dict(found=hits, not_reliably_searched=unread, not_searched=absent), None

    def convert_all():
        rows = build(options.data)
        counts = Counter(r["status"] for r in rows)
        print(f"{sum(counts.values())} documents: " + ", ".join(
            f"{n} {status}" for status, n in sorted(counts.items())))
        for r in rows:
            if r["status"] in ("missing", "damaged"):
                print(f"{r['status'].upper()}: {r['ticker']} {r['form']} filed {r['filing_date']} "
                      f"{r['file']}: {r['note']}")
        return rows, 1 if counts["missing"] or counts["damaged"] \
            or counts["no text"] else 0
    finish(options, search if options.command == "find" else convert_all)


if __name__ == "__main__":
    main()
