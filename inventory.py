"""List everything in each downloaded filing, and say what was done with it.

    python3 inventory.py [TICKER ...] [--data FOLDER]

Run it after statements.py and documents.py, whose results it reports. Reads only
downloaded files; makes no network calls and changes no other output.

    output/inventory/<ticker>/<accession>.csv   one row per item in the filing
    output/inventory.csv                        one row of counts per filing

The items are every document in the filing's index, every entry in the SEC's list of
rendered pages (FilingSummary.xml), and every table found in the HTML documents. One
disclosure can appear as both a rendered page and a table; both are listed.
"""
import argparse
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict

from documents import MARKER, TextParser, section_titles
from download import (DEFAULT, DOCUMENTS, PERIODIC, STATEMENTS, SUMMARY, Archive,
                      add_data_option, base_form, data_files, filing_documents,
                      filing_folder, filing_url, finish, get_hint, header_name,
                      is_readable, page_selection, read_csv, report_pages, write_csv)
from statements import Filing

ITEM_FIELDS = ["item_id", "ticker", "accession_number", "form", "period_end", "item",
               "parent", "location", "page", "label", "category", "detail", "url",
               "saved_file", "retrieved_at", "sha256", "retrieval", "inspection",
               "tables_inside",
               "rows", "cells", "numbers", "tagged_numbers", "extraction", "extracted",
               "not_extracted", "reason", "related", "output"]
COUNT_FIELDS = ["ticker", "accession_number", "form", "period_end", "documents",
                "documents_saved", "documents_contents_unknown", "summary_entries",
                "statement_pages", "statement_pages_extracted",
                "statement_pages_partial", "statement_pages_not_extracted",
                "statement_pages_not_requested",
                "other_entries_excluded", "entries_without_page", "tables_found",
                "tables_on_a_page_fully", "tables_on_a_page_partly", "note"]
UNKNOWN = "unknown"


class TableParser(TextParser):
    """Finds each outermost visible table in a document, read as for the text copies."""

    def __init__(self, titles):
        super().__init__(titles)
        self.tables, self.images = [], 0

    def handle_starttag(self, tag, attrs):
        depth = self.table_depth
        super().handle_starttag(tag, attrs)
        if self.hidden:
            return
        attrs = dict(attrs)
        if tag == "img":
            self.images += 1
        if self.table_depth > depth and depth == 0:
            before = [l for l in self.lines[-12:] if not MARKER.match(l)]
            self.tables.append(dict(page=self.page, label=" / ".join(before[-2:]),
                                    start=len(self.lines), lines=[], facts=set()))
        elif tag == "ix:nonfraction" and self.table_depth and \
                attrs.get("xsi:nil") != "true":
            self.tables[-1]["facts"].add((attrs["name"].replace(":", "_"),
                                          attrs["contextref"]))

    def handle_endtag(self, tag):
        depth = self.table_depth
        super().handle_endtag(tag)
        if depth == 1 and self.table_depth == 0:
            table = self.tables[-1]
            table["lines"] = [l for l in self.lines[table["start"]:]
                              if not MARKER.match(l)]


def find_tables(source):
    """(tables, number of images) in an HTML document."""
    if source.lstrip().startswith("<DOCUMENT>"):
        source = source.split("<TEXT>", 1)[1]
    parser = TableParser(section_titles(source))
    parser.feed(source)
    parser.finish()
    return parser.tables, parser.images


class Outputs:
    """What statements.py and documents.py made of the filings."""

    def __init__(self, folder):
        self.folder = folder
        path = folder / "documents.csv"
        self.texts = {(r["accession_number"], r["file"]): r
                      for r in (read_csv(path) if path.exists() else [])}

    def statements(self, filing):
        """({page: its value rows}, {page: why it was not read}, why nothing was read)
        or None if statements.py was not run."""
        base = self.folder / "statements" / filing_folder(filing)
        rows, checks = (base.with_name(base.name + end) for end in (".csv", "_checks.csv"))
        if not checks.exists():
            return None
        pages = defaultdict(list)
        for r in read_csv(rows):
            pages[r["page"]].append(r)
        checks = read_csv(checks)
        failed = {c["detail"].split()[0]: c["detail"] for c in checks
                  if c["check"] == "page" and " not read: " in c["detail"]}
        return pages, failed, next((c["detail"] for c in checks if c["detail"].startswith(
            "not extracted without ")), "")


def number_list(rows, limit=12):
    found = list(dict.fromkeys(r["row"] for r in rows))
    return ", ".join(found[:limit]) + (f" and {len(found) - limit} more"
                                       if len(found) > limit else "")


class Inventory:
    def __init__(self, filing, archive, outputs):
        self.filing, self.archive, self.outputs = filing, archive, outputs
        self.folder, self.rows = filing_folder(filing), []
        self.notes = []

    def read(self, name):
        return self.archive.read(f"{self.folder}/{name}")

    def add(self, item, key, name, **values):
        """Add a row for something kept in, or found in, the file called name."""
        accession = self.filing["accession_number"]
        row = dict.fromkeys(ITEM_FIELDS, "")
        row.update({k: self.filing[k] for k in ("ticker", "accession_number", "form",
                                                "period_end")})
        row.update(item_id=f"{accession}/{key}", item=item, retrieval="unavailable")
        if name:
            entry = self.archive.find(f"{self.folder}/{name}")
            row.update(location=name, url=filing_url(self.filing) + name,
                       retrieval=self.archive.status(self.filing, name)[0])
            if entry:
                row.update(saved_file=f"raw/{entry['saved_file']}",
                           retrieved_at=entry["retrieved_at"], sha256=entry["sha256"])
        row.update(values)
        self.rows.append(row)
        return row

    def build(self):
        documents = filing_documents(self.read(header_name(self.filing)))
        self.collected = self.outputs.statements(self.filing)
        reports = self.read_summary(documents)
        self.contexts = self.read_contexts()
        for kind, name, description in documents:
            self.add_document(kind, name, description, documents, reports)
        for number, report in enumerate(reports, 1):
            self.add_report(number, report)
        return self.rows

    def read_summary(self, documents):
        """The entries of FilingSummary.xml; a note if there are none to read."""
        name = SUMMARY
        if name not in {n for _, n, _ in documents}:
            self.notes.append("the filing has no FilingSummary.xml, so the SEC's own "
                              "list of pages does not exist")
        elif not self.archive.held(f"{self.folder}/{name}"):
            self.notes.append(f"{name} is not here, so the SEC's own list of pages is "
                              f"not shown; use {get_hint(self.filing, [name])}")
        else:
            try:
                return report_pages(self.read(name))
            except (OSError, ValueError, ET.ParseError) as error:
                self.notes.append(f"{name} could not be read: {error}")
        return []

    def read_contexts(self):
        """{context ID: (start, end, dimensions)} from the XBRL data, if held."""
        try:
            return Filing(self.filing, self.archive).contexts
        except (AttributeError, OSError, ValueError, KeyError, StopIteration,
                ET.ParseError):
            return {}

    # ------------------------------------------------------------ documents

    def add_document(self, kind, name, description, documents, reports):
        row = self.add("document", name, name, category=kind,
                       label="" if description == kind else description,
                       tables_inside=UNKNOWN)
        pages = {r.get("HtmlFileName") for r in reports}
        if name in pages:
            row.update(inspection="see its summary entry", tables_inside="",
                       reason="a page rendered by the SEC, not part of what was filed")
        elif is_readable(self.filing, kind):
            self.add_contents(row, name)
        elif name in data_files(documents).values():
            row.update(tables_inside="not applicable", inspection=(
                "read as data" if row["retrieval"] == "held" else "not inspected"),
                reason="XBRL data that numbers are checked against")
        elif kind == "GRAPHIC":
            row.update(inspection="not inspected",
                       reason="an image: linked, not downloaded or read")
        elif row["retrieval"] == "held":
            row.update(inspection="read as data", tables_inside="not applicable")
        else:
            row.update(inspection="not inspected",
                       reason=f'type "{kind}" is downloaded only if named')

    def add_contents(self, row, name):
        """Say what became of a readable document, and list the tables in it."""
        if row["retrieval"] in ("available", "failed"):
            asked = self.archive.was_requested(self.filing, name, DEFAULT, DOCUMENTS,
                                               STATEMENTS)
            row.update(inspection="not inspected", reason="not downloaded" if asked
                       else f"not requested; use {get_hint(self.filing, [name])}")
            if row["retrieval"] == "failed":
                row["reason"] = self.archive.status(self.filing, name)[1]
            return
        text = self.outputs.texts.get((self.filing["accession_number"], name))
        if text is None:
            row["extraction"] = "documents.py not run"
        elif text["text_file"]:
            row.update(extraction="text copy", output=text["text_file"],
                       reason=text["note"])
        else:
            row.update(extraction="none", reason=text["note"])
        if row["retrieval"] == "removed":
            row.update(inspection="not inspected",
                       reason="the original was removed since it was downloaded")
            return
        try:
            data = self.read(name)
        except (OSError, ValueError) as error:
            row.update(inspection="failed", reason=str(error))
            return
        if not name.lower().endswith((".htm", ".html")):
            row["inspection"] = "not inspected for tables"
            row["reason"] = "; ".join(filter(None, [
                row["reason"], "tables are found only in HTML documents"]))
            return
        tables, images = find_tables(data.decode("utf-8", "replace"))
        row.update(inspection="inspected", tables_inside=len(tables))
        if images:
            row.update(inspection="inspected, except images",
                       tables_inside=f"{len(tables)} and {images} images not read",
                       reason="; ".join(filter(None, [
                           row["reason"], "images can hold tables or figures"])))
        for number, table in enumerate(tables, 1):
            self.add_table(number, table, row, name)

    def add_table(self, number, table, document, name):
        cells = [c for line in table["lines"] for c in line.split(" | ")]
        row = self.add(
            "table", f"{name}#table-{number}", name, parent=document["item_id"],
            location=f"{name}, table {number}", page=table["page"],
            label=table["label"][:200], detail=" / ".join(table["lines"][:2])[:200],
            inspection="inspected", rows=len(table["lines"]), cells=len(cells),
            numbers=sum(any(c.isdigit() for c in cell) for cell in cells),
            tagged_numbers=len(table["facts"]), extraction=document["extraction"],
            output=document["output"])
        if row["extraction"] == "text copy":
            row["reason"] = "in the text copy only; not extracted as a table"
        if not table["facts"]:
            row["related"] = "unknown: no tagged numbers to match"
        elif not self.collected or not self.contexts:
            row["related"] = "unknown: no statement output to match"
        else:
            self.relate(row, table["facts"])

    def relate(self, row, facts):
        """Which statement pages hold the same tagged numbers as a table."""
        facts = {(tag, *self.contexts.get(c, (c, "", ()))) for tag, c in facts}
        facts = {(tag, start, end, "".join(f"{a}={m};" for a, m in members))
                 for tag, start, end, members in facts}
        held, shared = set(), []
        for page, rows in self.collected[0].items():
            same = facts & {(r["tag"], r["period_start"], r["period_end"],
                             r["dimensions"]) for r in rows if r["row_type"] == "value"}
            held |= same
            if same:
                shared.append((len(same), page))
        row["related"] = "; ".join(f"{page}: {n} of {len(facts)} tagged numbers"
                                   for n, page in sorted(shared, reverse=True)) or \
            "none of its tagged numbers are on a statement page that was read"
        row["_shared"] = "fully" if len(held) == len(facts) else "partly" if held else ""

    # ------------------------------------------------------------ rendered pages

    def add_report(self, number, report):
        page = report.get("HtmlFileName", "")
        wanted, why = page_selection(report)
        row = self.add("summary entry", f"FilingSummary.xml#{number}", page,
                       parent=f"{self.filing['accession_number']}/FilingSummary.xml",
                       label=report.get("LongName") or report.get("ShortName", ""),
                       category=report.get("MenuCategory", ""), reason=why,
                       tables_inside="" if not page else UNKNOWN,
                       extraction="none", inspection="not inspected")
        if not page:
            row["extraction"] = "excluded"
            return
        if not wanted:
            row["extraction"] = "excluded"
            row["reason"] += "; only statement pages are extracted"
        elif base_form(self.filing["form"]) not in PERIODIC:
            row["reason"] += "; statements are extracted only from 10-K and 10-Q"
        elif self.collected and page in self.collected[0]:
            self.add_result(row, self.collected[0][page])
        elif row["retrieval"] != "held":
            asked = self.archive.was_requested(self.filing, page, DEFAULT, STATEMENTS)
            row["_unasked"] = not asked
            row["reason"] += (("" if asked else "; not requested") + "; to fetch it: "
                              + get_hint(self.filing, [page]))
        elif self.collected is None:
            row["extraction"] = "statements.py not run"
        elif page in self.collected[1]:
            row.update(inspection="failed", reason=self.collected[1][page])
        elif self.collected[2]:
            row["reason"] += f"; {self.collected[2]}"
            row["_unasked"] = not self.archive.was_requested(self.filing, "", DEFAULT,
                                                             STATEMENTS)
        else:
            row["reason"] += "; downloaded since statements.py was last run"
        if row["saved_file"] and page in self.archive.requested(self.filing):
            row["reason"] += f"; requested by name, downloaded {row['retrieved_at']}"

    def add_result(self, row, rows):
        values = [r for r in rows if r["row_type"] == "value"]
        blank = [r for r in values if not r["value"]]
        doubtful = [r for r in values if r["value"] and r["check_status"] == "flagged"]
        row.update(inspection="inspected", tables_inside=1, cells=len(values)
                   + sum(r["row_type"] == "text" for r in rows), numbers=len(values),
                   rows=len({r["row"] for r in rows}), extracted=len(values) - len(blank),
                   not_extracted=len(blank), extraction="partial" if blank else "extracted",
                   output=f"output/statements/{self.folder}.csv")
        if blank:
            row["reason"] += (f"; {len(blank)} numbers have no value, only the printed "
                              f"text: rows {number_list(blank)}")
        if doubtful:
            row["reason"] += f"; flagged: rows {number_list(doubtful)}"

    # ------------------------------------------------------------ counts

    def counts(self):
        def count(item, **values):
            return sum(r["item"] == item and all(r[k] == v for k, v in values.items())
                       for r in self.rows)
        entries = [r for r in self.rows if r["item"] == "summary entry"]
        tables = Counter(r.get("_shared", "") for r in self.rows if r["item"] == "table")
        wanted = [r for r in entries if r["extraction"] != "excluded"]
        results = Counter(r["extraction"] for r in wanted)
        without = sum(not r["location"] for r in entries)
        return dict(
            {k: self.filing[k] for k in ("ticker", "accession_number", "form",
                                         "period_end")},
            documents=count("document"),
            documents_saved=count("document", retrieval="held"),
            documents_contents_unknown=sum(
                r["item"] == "document" and (r["tables_inside"] == UNKNOWN
                                             or "images" in str(r["tables_inside"]))
                for r in self.rows),
            summary_entries=len(entries), statement_pages=len(wanted),
            statement_pages_extracted=results["extracted"],
            statement_pages_partial=results["partial"],
            statement_pages_not_extracted=len(wanted) - results["extracted"]
            - results["partial"],
            statement_pages_not_requested=sum(bool(r.get("_unasked")) for r in wanted),
            other_entries_excluded=len(entries) - len(wanted) - without,
            entries_without_page=without, tables_found=count("table"),
            tables_on_a_page_fully=tables["fully"],
            tables_on_a_page_partly=tables["partly"], note="; ".join(self.notes))


def build(data, tickers=(), output=None):
    """Write the inventory of every downloaded filing; return the rows of counts."""
    archive, output = Archive(data), output or data / "output"
    outputs, counts = Outputs(output), []
    for filing in read_csv(data / "filings.csv"):
        if tickers and filing["ticker"] not in tickers or not archive.state(filing):
            continue
        inventory = Inventory(filing, archive, outputs)
        try:
            rows = inventory.build()
        except (OSError, ValueError) as error:
            inventory.notes.append(f"NOT READ: {error}")
            counts.append(inventory.counts())
            continue
        counts.append(inventory.counts())
        target = output / "inventory" / filing_folder(filing)
        write_csv(target.with_name(target.name + ".csv"), ITEM_FIELDS,
                  ({k: r[k] for k in ITEM_FIELDS} for r in rows))
    write_csv(output / "inventory.csv", COUNT_FIELDS, counts)
    return counts


def main():
    parser = argparse.ArgumentParser(description="List everything in each downloaded "
                                                 "filing and what was done with it.")
    parser.add_argument("tickers", nargs="*", metavar="ticker", help="default: all")
    add_data_option(parser)
    options = parser.parse_args()
    finish(options, lambda: show(build(options.data,
                                       {t.upper() for t in options.tickers})))


def show(counts):
    problems = 0
    for c in counts:
        print(f"{c['ticker']} {c['form']} {c['period_end']} {c['accession_number']}")
        print(f"  {c['documents']} documents: {c['documents_saved']} saved, contents of "
              f"{c['documents_contents_unknown']} not fully known")
        if c["summary_entries"]:
            print(f"  {c['summary_entries']} entries in the SEC's list: "
                  f"{c['statement_pages']} statement pages "
                  f"({c['statement_pages_extracted']} extracted, "
                  f"{c['statement_pages_partial']} partial, "
                  f"{c['statement_pages_not_extracted']} not extracted, "
                  f"{c['statement_pages_not_requested']} of them not requested), "
                  f"{c['other_entries_excluded']} other pages not extracted, "
                  f"{c['entries_without_page']} without a page")
        print(f"  {c['tables_found']} tables found in the documents: numbers of "
              f"{c['tables_on_a_page_fully']} fully and {c['tables_on_a_page_partly']} "
              "partly on a statement page that was read")
        if c["note"]:
            print(f"  NOTE: {c['note']}")
        problems += "NOT READ" in c["note"] or base_form(c["form"]) in PERIODIC and \
            c["statement_pages_not_extracted"] > c["statement_pages_not_requested"]
    return counts, f"{problems} filings have statement pages that were not extracted " \
        "or could not be read." if problems else None


if __name__ == "__main__":
    main()
