"""Turn the SEC's rendered statement pages into one CSV per filing, and verify them.

    python3 statements.py [TICKER ...] [--data FOLDER]

Reads only downloaded files; makes no network calls and needs no mappings. Each filled
cell of each page becomes a row that keeps the original label, order, text and sign.

Every number is verified, not searched for: the page layout and the filing's own
presentation file say which tag, period and breakdown a cell must be, and that one
fact is looked up in the filing's XBRL data and compared. A number that differs from
its fact is flagged. A number that does not lead to exactly one fact is ambiguous: it
is shown as printed and left for the reader to look into.

    output/statements/<ticker>/<accession>.csv          the statements
    output/statements/<ticker>/<accession>_checks.csv   what was checked
"""
import argparse
import html
import io
import re
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser

from download import (DEFAULT, PERIODIC, STATEMENTS, SUMMARY, Archive, add_data_option,
                      base_form, data_files, filing_documents, filing_folder, finish,
                      get_hint, header_name, is_readable, lacking_for_statements,
                      read_csv, report_pages, statement_pages, write_csv)

FIELDS = ["ticker", "cik", "accession_number", "form", "filing_date",
          "statement", "page", "row", "column", "row_type", "level", "section",
          "label", "column_heading", "displayed", "value", "unit", "period_start",
          "period_end", "dimensions", "tag", "filed_value", "check_status", "note"]
CHECK_FIELDS = ["accession_number", "check", "statement", "status", "detail"]

XBRLI = "{http://www.xbrl.org/2003/instance}"
XBRLDI = "{http://xbrl.org/2006/xbrldi}"
LINK = "{http://www.xbrl.org/2003/linkbase}"
XLINK = "{http://www.w3.org/1999/xlink}"
XSI_NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"

SCALES = {"Units": 1, "Thousands": 10**3, "Millions": 10**6, "Billions": 10**9,
          "Trillions": 10**12}
CURRENCIES = {"$": "USD", "€": "EUR", "£": "GBP", "¥": "JPY"}
MONTHS = "Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec"
# The SEC's pages write "Feb. 28, 2026" but "May 31, 2026".
DATE = re.compile(rf"\b({MONTHS})\.? (\d{{1,2}}), (\d{{4}})")
AMBIGUOUS = "Ambiguous: shown as printed. Check the original."
# Text the SEC's renderer appends to a company's own label.
ADDED = re.compile(rf" at (?:{MONTHS})\.? \d{{1,2}}, \d{{4}}$| \((?:in|shares|usd)[^()]*\)$",
                   re.IGNORECASE)


# ---------------------------------------------------------------- reading files

def clean(text):
    return re.sub(r"\s+", " ", text).strip()


def comparable(label):
    """A label without the renderer's additions, for matching to the label file."""
    label = clean(label)
    while (shorter := ADDED.sub("", label)) != label:
        label = shorter
    return re.sub(r" \[[A-Za-z ]+\]$", "", label).lower()


class Page(HTMLParser):
    """The first table of a rendered page, as rows of cells."""

    def __init__(self, text):
        super().__init__()
        self.rows, self.depth, self.cell, self.done = [], 0, None, False
        self.feed(text)
        for row in self.rows:
            for cell in row["cells"]:
                cell["parts"] = [p for p in map(clean, cell["parts"]) if p]
                cell["text"] = " ".join(cell["parts"])

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if self.done:
            return
        if tag == "table":
            self.depth += 1
        if self.depth != 1:
            return
        if tag == "tr":
            self.rows.append({"class": attrs.get("class", ""), "cells": []})
        elif tag in ("td", "th"):
            self.cell = {"kind": tag, "class": (attrs.get("class") or "").split(),
                         "colspan": int(attrs.get("colspan", 1)),
                         "rowspan": int(attrs.get("rowspan", 1)),
                         "parts": [""], "tag": ""}
            self.rows[-1]["cells"].append(self.cell)
        elif self.cell is not None:
            if tag in ("div", "br"):
                self.cell["parts"].append("")
            elif tag == "a":
                match = re.search(r"'defref_([^']+)'", attrs.get("onclick", ""))
                self.cell["tag"] = match.group(1) if match else ""

    def handle_endtag(self, tag):
        if tag == "table":
            self.depth -= 1
            self.done = self.depth == 0
        elif tag in ("td", "th") and self.depth == 1:
            self.cell = None

    def handle_data(self, data):
        if self.cell is not None and self.depth == 1:
            self.cell["parts"][-1] += data


def parse_number(text):
    """(number, is a percentage) from a displayed cell; None if it is not one."""
    match = re.fullmatch(
        r"[$€£¥]? ?(\(|-)?[$€£¥]? ?(\d[\d,]*(?:\.\d+)?|\.\d+) ?(\))?(%)?(\))?", text)
    if not match or (match[1] == "(") != bool(match[3] or match[5]):
        return None
    number = Decimal(match[2].replace(",", ""))
    return (-number if match[1] else number), bool(match[4])


class Filing:
    """One filing's saved files."""

    def __init__(self, filing, archive):
        self.info, self.archive = filing, archive
        header = self.read(header_name(filing))
        text = header.decode("utf-8", "replace")
        found = defaultdict(set)
        for field, value in re.findall(r"^<(TYPE|PERIOD|CIK)>(\S+)", text, re.M):
            found[field].add(value)
        wanted = {"TYPE": filing["form"], "CIK": f"{int(filing['cik']):010d}",
                  "PERIOD": filing["period_end"].replace("-", "")}
        for field, value in wanted.items():
            if value not in found[field]:
                raise ValueError(f"{filing['accession_number']}: {field} is "
                                 f"{' '.join(found[field])}, filings.csv has {value}")
        self.pages, self.reports = [], []
        documents = filing_documents(header)
        self.lacks_summary = not self.holds(SUMMARY) and \
            any(name == SUMMARY for _, name, _ in documents)
        if not self.holds(SUMMARY):
            return
        summary = self.read(SUMMARY)
        self.reports, self.pages = report_pages(summary), statement_pages(summary)
        if not self.pages:
            return
        files = data_files(documents)
        # The document and the company's sums are only checked against, so the
        # statements can be read without them.
        main = next(name for kind, name, _ in documents if kind == filing["form"])
        self.not_held = [n for n in (main, files.get("cal")) if n and not self.holds(n)]
        self.document = None if main in self.not_held else \
            self.read(main).decode("utf-8", "replace")
        self._load_facts(self.read(files["instance"]))
        self._load_labels(ET.fromstring(self.read(files["lab"])))
        self._load_presentation(ET.fromstring(self.read(files["pre"])))
        self.sums = defaultdict(lambda: defaultdict(list))
        if "cal" in files and files["cal"] not in self.not_held:
            self._load_calculations(ET.fromstring(self.read(files["cal"])))

    def read(self, name):
        return self.archive.read(f"{filing_folder(self.info)}/{name}")

    def holds(self, name):
        return self.archive.held(f"{filing_folder(self.info)}/{name}")

    def absence(self, name):
        """(check status, words) for a file that is not here: "missing" if it was
        asked for as part of the filing, else "not requested"."""
        state, reason = self.archive.status(self.info, name)
        words = {"removed": "was removed since it was downloaded",
                 "failed": f"was not downloaded ({reason})"}.get(
                     state, "was not downloaded")
        asked = self.archive.was_requested(self.info, name, DEFAULT, STATEMENTS)
        return "missing" if asked else "not requested", words

    def _load_facts(self, data):
        """facts[tag][(start, end, dimensions)] = set of (value, unit, decimals)"""
        prefixes, root = {}, None
        for event, item in ET.iterparse(io.BytesIO(data), ("start-ns", "start")):
            if event == "start-ns":
                prefixes[item[1]] = item[0]
            elif root is None:
                root = item
        self.contexts, units = {}, {}
        for c in root.iter(XBRLI + "context"):
            period = c.find(XBRLI + "period")
            members = [(m.get("dimension"), clean("".join(m.itertext())))
                       for m in c.iter() if m.tag in (XBRLDI + "explicitMember",
                                                      XBRLDI + "typedMember")]
            instant = period.findtext(XBRLI + "instant")
            self.contexts[c.get("id")] = (
                clean(period.findtext(XBRLI + "startDate") or ""),
                clean(instant or period.findtext(XBRLI + "endDate")),
                tuple(sorted(members)))
        for u in root.iter(XBRLI + "unit"):
            names = [clean(m.text).split(":")[-1] for m in u.iter(XBRLI + "measure")]
            units[u.get("id")] = "/".join(names).replace("USD/shares", "USD/share")
        self.facts = defaultdict(lambda: defaultdict(set))
        self.texts = set()  # tags filed as text, not as a number with a unit
        for f in root:
            if f.get("contextRef") and not f.get("unitRef"):
                uri, name = f.tag[1:].split("}")
                self.texts.add(f"{prefixes[uri]}_{name}")
            if f.get("unitRef") and f.get(XSI_NIL) != "true":
                try:
                    value = Decimal(f.text)
                except (TypeError, InvalidOperation):
                    continue  # not a number; what is printed for it stays ambiguous
                uri, name = f.tag[1:].split("}")
                self.facts[f"{prefixes[uri]}_{name}"][
                    self.contexts[f.get("contextRef")]].add(
                    (value, units[f.get("unitRef")], f.get("decimals")))

    @staticmethod
    def _links(root, kind):
        """(role, locators, arcs) of every link of one kind."""
        for link in root.iter(f"{LINK}{kind}Link"):
            locators = {x.get(XLINK + "label"): x.get(XLINK + "href").split("#")[1]
                        for x in link.iter(LINK + "loc")}
            yield link.get(XLINK + "role"), locators, list(link.iter(f"{LINK}{kind}Arc"))

    def _load_labels(self, root):
        """labels[tag][label role] = text"""
        self.labels = defaultdict(dict)
        for link in root.iter(LINK + "labelLink"):
            texts = defaultdict(list)  # one ID covers a tag's labels in every role
            for x in link.iter(LINK + "label"):
                texts[x.get(XLINK + "label")].append(
                    (x.get(XLINK + "role").split("/")[-1], clean(x.text or "")))
            locators = {x.get(XLINK + "label"): x.get(XLINK + "href").split("#")[1]
                        for x in link.iter(LINK + "loc")}
            for a in link.iter(LINK + "labelArc"):
                self.labels[locators[a.get(XLINK + "from")]].update(
                    texts[a.get(XLINK + "to")])

    def _load_presentation(self, root):
        """nodes[role] = [(tag, label role, level)] in presentation order"""
        self.nodes = defaultdict(list)
        for role, locators, arcs in self._links(root, "presentation"):
            children = defaultdict(list)
            for a in arcs:
                children[a.get(XLINK + "from")].append(a)
            tops = set(children) - {a.get(XLINK + "to") for a in arcs}

            def walk(label, label_role, level):
                self.nodes[role].append((locators[label], label_role, level))
                for a in sorted(children[label], key=lambda a: Decimal(a.get("order") or 1)):
                    preferred = a.get("preferredLabel") or "label"
                    walk(a.get(XLINK + "to"), preferred.split("/")[-1], level + 1)
            for top in sorted(tops):
                walk(top, "label", 0)

    def _load_calculations(self, root):
        """sums[role][total tag] = [(part tag, weight)]"""
        self.sums = defaultdict(lambda: defaultdict(list))
        for role, locators, arcs in self._links(root, "calculation"):
            for a in arcs:
                self.sums[role][locators[a.get(XLINK + "from")]].append(
                    (locators[a.get(XLINK + "to")], Decimal(a.get("weight"))))


# ---------------------------------------------------------------- one page

def months_between(start, end):
    """Whole months covered by a period, or None. 52/53-week years count as 12."""
    days = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
    months = round(days / 30.4375)
    return months if abs(days - months * 30.4375) <= 8 else None


def dates_in(text):
    return [datetime.strptime(" ".join(m), "%b %d %Y").date().isoformat()
            for m in DATE.findall(text)]


def day_before(day):
    return (date.fromisoformat(day) - timedelta(days=1)).isoformat()


def day_after(day):
    return (date.fromisoformat(day) + timedelta(days=1)).isoformat()


def read_columns(rows):
    """Column headings as dicts (months, end, members, text), and the body rows."""
    first = rows[0]["cells"]
    count = 2 if first[0]["rowspan"] == 2 else 1
    top = [c for c in first[1:]]
    if count == 2:
        lengths = [c["text"] for c in top for _ in range(c["colspan"])]
        cells = rows[1]["cells"]
        if len(lengths) != len(cells):
            raise ValueError("column headings do not line up")
    else:
        lengths, cells = [""] * len(top), top
    columns = []
    for length, cell in zip(lengths, cells):
        months = re.match(r"(\d+) Months? Ended", length)
        ends = [d for part in cell["parts"] for d in dates_in(part)]
        columns.append(dict(
            months=int(months[1]) if months else None, end=ends[0] if ends else None,
            members=[p for p in cell["parts"] if not dates_in(p)
                     and not re.fullmatch(r"(USD|\$|shares|/|\(\$\)| )+", p)],
            text=clean(f"{length} {' | '.join(cell['parts'])}")))
    return columns, rows[count:]


def read_scales(title):
    """{'USD': 1000, 'shares': 1000} from '... $ in Thousands, shares in Thousands'."""
    scales = {}
    for what, size in re.findall(r"(\S+) in (Units|Thousands|Millions|Billions|"
                                 r"Trillions)\b", title):
        scales[CURRENCIES.get(what, what)] = SCALES[size]
    return scales


def rounding(facts):
    """Half of the last reliable digit of the least precise of these facts."""
    places = [int(d) for _, _, d in facts if d not in (None, "INF")]
    return Decimal(10) ** -min(places) / 2 if places else Decimal(0)


def most_precise(facts):
    return min(sorted(facts, key=str), key=lambda f: rounding([f]))


def conflicting(facts):
    """True if one tag, period and breakdown holds values rounding cannot explain."""
    values = [v for v, _, _ in facts]
    return max(values) - min(values) > rounding(facts) or len({u for _, u, _ in facts}) > 1


def plain_role(role):
    """negatedTerseLabel -> terseLabel; other label roles are unchanged."""
    name = role.removeprefix("negated")
    return name[:1].lower() + name[1:]


class PageReader:
    def __init__(self, filing, report):
        self.filing, self.report = filing, report
        self.nodes = filing.nodes[report["Role"]]
        self.member_labels = defaultdict(set)
        for tag, labels in filing.labels.items():
            for text in labels.values():
                self.member_labels[comparable(text)].add(tag)
        text = filing.read(report["HtmlFileName"]).decode("utf-8")
        table = Page(text).rows
        title = table[0]["cells"][0]["text"]
        # The page's own title; FilingSummary.xml garbles curly apostrophes.
        self.name = clean(title.rsplit(" - ", 1)[0])
        self.scales = read_scales(title)
        self.columns, self.body = read_columns(table)
        self.used = {}  # (tag, context) -> facts, for every verified cell
        self.starts = {}
        self.ambiguous = set()  # tags of the ambiguous cells
        self.lines = defaultdict(list)  # fact -> CSV rows holding it

    def node(self, tag, label):
        """The presentation entries for a row: (label roles, level)."""
        nodes = [n for n in self.nodes if n[0] == tag]
        labels = self.filing.labels[tag]
        named = [n for n in nodes
                 if comparable(label) in {comparable(labels.get(r, ""))
                                          for r in (n[1], plain_role(n[1]))}]
        nodes = named or nodes
        return {n[1] for n in nodes}, (nodes[0][2] if nodes else "")

    def column_start(self, column):
        """The one start date used on this page for a column's length and end."""
        key = column["months"], column["end"]
        if key not in self.starts:
            starts = {c[0] for tag in {n[0] for n in self.nodes}
                      for c in self.filing.facts.get(tag, ())
                      if c[0] and c[1] == column["end"]
                      and months_between(c[0], c[1]) == column["months"]}
            self.starts[key] = starts.pop() if len(starts) == 1 else None
        return self.starts[key]

    def period(self, column, roles, span):
        """(start, end, instant date) a cell must have; None where not known."""
        if column["end"]:
            start = self.column_start(column) if column["months"] else None
            opening = {"eriodStart" in r for r in roles}
            if opening == {True}:
                return start, column["end"], day_before(start) if start else None
            return start, column["end"], column["end"] if opening == {False} else None
        return span

    def matching_contexts(self, tag, period, headings):
        """Contexts of a tag with this period whose breakdown is what is headed."""
        start, end, instant = period
        headings = [h for h in headings if h.lower() != "total"]  # no breakdown
        wanted = [self.member_labels[comparable(h)] for h in headings]
        found = []
        for context in self.filing.facts.get(tag, ()):
            if context[0]:
                if (context[0], context[1]) != (start, end):
                    continue
            elif context[1] != instant:
                continue
            members = {m.replace(":", "_") for _, m in context[2]}
            if all(any(m in w for w in wanted) for m in members):
                unexplained = [h for h, w in zip(headings, wanted) if not members & w]
                found.append((context, unexplained))
        if not found:
            return [], []
        fewest = min(len(u) for _, u in found)
        best = [(c, u) for c, u in found if len(u) == fewest]
        return [c for c, _ in best], best[0][1]

    def verify(self, cell_row, tag, period, headings, roles):
        """Fill in a cell's value from its text, then test it against the filing."""
        problems = []
        parsed = parse_number(cell_row["displayed"])
        if parsed is None:
            return ["unreadable number"]
        number, percent = parsed
        contexts, unexplained = self.matching_contexts(tag, period, headings)
        if len(contexts) != 1 or unexplained:
            return [AMBIGUOUS]
        context = contexts[0]
        facts = self.filing.facts[tag][context]
        unit = sorted({u for _, u, _ in facts})[0]
        scale = 1 if "/" in unit or unit == "pure" else self.scales.get(unit, 1)
        value = number / 100 if percent else number * scale
        negated = {r.startswith("negated") for r in roles}
        cell_row.update(value=value, unit=unit, period_start=context[0],
                        period_end=context[1],
                        dimensions="".join(f"{a}={m};" for a, m in context[2]))
        if len(negated) != 1:
            problems.append("sign rule not found in the presentation file")
        filed = -value if negated == {True} else value
        # A note may repeat the figure rounded ("$5.3 billion"); only the most
        # precise version counts as a match.
        cell_row["filed_value"] = most_precise(facts)[0]
        if filed != cell_row["filed_value"]:
            problems.append("displayed number differs from the filed fact")
        if conflicting(facts):
            problems.append("the filing holds conflicting values: " + " | ".join(
                sorted(f"{v:f}" for v, _, _ in facts)))
        self.used[tag, context] = facts
        return problems

    def spans(self):
        """For equity statements, whose columns are not dates: the period of each
        row, from the dated balance rows around it."""
        dated = [(dates_in(r["cells"][0]["text"]) or [None])[-1] for r in self.body]
        spans = []
        for i, day in enumerate(dated):
            if day:
                spans.append((None, None, day))
                continue
            before = next((d for d in reversed(dated[:i]) if d), None)
            after = next((d for d in dated[i:] if d), None)
            spans.append((day_after(before) if before else None, after, None))
        return spans

    def read(self):
        """Rows for the CSV, one per filled cell (one per row for headings)."""
        output, section = [], ""
        base = dict.fromkeys(FIELDS, "")
        info = self.filing.info
        base.update(ticker=info["ticker"], cik=info["cik"],
                    accession_number=info["accession_number"],
                    form=info["form"], filing_date=info["filing_date"],
                    statement=self.name, page=self.report["HtmlFileName"])
        for number, (row, span) in enumerate(zip(self.body, self.spans()), 1):
            if not row["cells"]:
                continue
            first = row["cells"][0]
            line = dict(base, row=number, column=0, label=first["text"], section=section,
                        tag=first["tag"])
            if "pl" not in first["class"]:
                if text := clean(" ".join(c["text"] for c in row["cells"])):
                    output.append(dict(line, row_type="footnote", label=text, tag=""))
                continue
            if row["class"] == "rh":
                section = first["text"]
                output.append(dict(line, row_type="section", section=section))
                continue
            roles, level = self.node(first["tag"], first["text"])
            line["level"] = level
            cells = [c for c in row["cells"][1:] if {"nump", "num", "text"} &
                     set(c["class"])]
            markers = clean(" ".join(c["text"] for c in row["cells"][1:]
                                     if c not in cells))
            filled = [(i, c) for i, c in enumerate(cells) if c["text"]]
            if not filled:
                output.append(dict(line, row_type="heading", note=markers))
            for i, cell in filled:
                result = dict(line, row_type="value", column=i + 1,
                              displayed=cell["text"], check_status="passed")
                if first["tag"] in self.filing.texts and \
                        parse_number(cell["text"]) is None:
                    output.append(dict(result, row_type="text", check_status="",
                                       note="filed as text, not as a number"))
                    continue
                if len(cells) != len(self.columns):
                    problems = ["cells do not line up with the column headings"]
                else:
                    column = self.columns[i]
                    result["column_heading"] = column["text"]
                    headings = column["members"] + [
                        p for p in section.split(" | ") if p]
                    problems = self.verify(result, first["tag"],
                                           self.period(column, roles, span),
                                           headings, roles)
                if problems:
                    result["check_status"] = ("ambiguous" if problems == [AMBIGUOUS]
                                              else "flagged")
                result["note"] = "; ".join(problems + ([markers] if markers else []))
                output.append(result)
                if result["check_status"] == "ambiguous":
                    self.ambiguous.add(first["tag"])
                if result["period_end"]:
                    self.lines[self.key(result)].append(result)
        return output

    @staticmethod
    def key(row):
        return row["tag"], (row["period_start"], row["period_end"], row["dimensions"])

    def annotate(self, tag, context, text):
        """Add a note to the rows holding one fact."""
        dimensions = "".join(f"{a}={m};" for a, m in context[2])
        for row in self.lines[tag, (context[0], context[1], dimensions)]:
            row["note"] = "; ".join(filter(None, [row["note"], text]))


# ---------------------------------------------------------------- whole filing

def printed_value(attrs, text):
    """The number an inline tag stands for, or None if its text is unreadable."""
    if attrs.get("format", "").endswith(("fixed-zero", "zerodash", "numdash")):
        return Decimal(0)
    if attrs.get("format", "").endswith("numwordsen") and \
            text.lower() in ("no", "none", "zero"):  # the filing says it is a number word
        return Decimal(0)
    try:
        value = Decimal(text.replace(",", "")) * Decimal(10) ** int(attrs.get("scale") or 0)
    except InvalidOperation:
        return None
    return -value if attrs.get("sign") == "-" else value


def printed_tables(filing):
    """The tagged numbers in each table of the filing document:
    [{(tag, context): printed value or None if unreadable}]"""
    tables = []
    for table in re.finditer(r"<table\b.*?</table>", filing.document, re.S):
        found = {}
        open_tags = []  # numbers can be tagged twice, one tag inside the other
        for token in re.split(r"(<[^>]+>)", table[0]):
            if token.startswith("<ix:nonFraction") and not token.endswith("/>"):
                open_tags.append((dict(re.findall(r'([\w:]+)="([^"]*)"', token)), []))
            elif token == "</ix:nonFraction>":
                attrs, text = open_tags.pop()
                if attrs.get("xsi:nil") != "true":
                    key = (attrs["name"].replace(":", "_"),
                           filing.contexts[attrs["contextRef"]])
                    found[key] = printed_value(attrs, clean(html.unescape("".join(text))))
            elif not token.startswith("<"):
                for _, text in open_tags:
                    text.append(token)
        if found:
            tables.append(found)
    return tables


def printed_in_text(filing):
    """(tag, context) of every tagged number anywhere in the document."""
    found = set()
    for tag in re.findall(r"<ix:nonFraction\b[^>]*>", filing.document):
        attrs = dict(re.findall(r'([\w:]+)="([^"]*)"', tag))
        found.add((attrs["name"].replace(":", "_"), filing.contexts[attrs["contextRef"]]))
    return found


def check_printed(filing, readers):
    """Every tagged number printed in the statement tables is on a rendered page,
    with the same value."""
    results = []
    if filing.document is None:
        return [("printed statement", "", "not tested", "the document is not held")]
    tables = printed_tables(filing)
    if not tables:  # before about 2019 the document itself was not tagged
        return [("printed statement", "", "not tested",
                 "the numbers in this document are not tagged")]
    anywhere = printed_in_text(filing)
    collected = {key for r in readers for key in r.used}
    for reader in readers:
        if "(parenthetical)" in reader.name.lower():
            continue  # printed inside the labels of the main statements
        # The statement is the table sharing most facts with the page, plus any
        # neighbouring tables that continue it.
        left, printed = set(reader.used), {}
        own = left.union(*(r.used for r in readers
                           if r.name.lower().startswith(reader.name.lower())))
        best = max(range(len(tables)), key=lambda i: len(left & set(tables[i])),
                   default=None)
        for step in (1, -1):
            i = best if step == 1 else (best or 0) - 1
            while best is not None and 0 <= i < len(tables) and \
                    left & set(tables[i]) and \
                    2 * len(own & set(tables[i])) >= len(tables[i]):
                printed.update(tables[i])
                left -= set(tables[i])
                i += step
        elsewhere = sorted(left & anywhere)
        absent = sorted(set(printed) - collected)
        wrong = sorted(k for k, v in printed.items() if v is None
                       or v not in {f[0] for f in filing.facts[k[0]][k[1]]})
        unclear = [k for k in absent if k[0] in reader.ambiguous]
        results += [("printed statement", reader.name, "ambiguous",
                     f"printed, but no row could be matched to it: {t} {c}")
                    for t, c in unclear]
        problems = [f"printed but not collected: {t} {c}" for t, c in absent
                    if t not in reader.ambiguous]
        problems += [f"printed value differs or is unreadable: {t} {c}"
                     for t, c in wrong]
        problems += [f"collected but not printed in the filing: {t} {c}"
                     for t, c in sorted(left - anywhere)]
        if not printed:
            problems.append("the printed statement was not found")
        for problem in problems:
            results.append(("printed statement", reader.name, "flagged", problem))
        if not problems and not unclear:
            results.append(("printed statement", reader.name, "passed",
                            f"all {len(printed)} tagged numbers collected"))
        for t, c in elsewhere:
            reader.annotate(t, c, "not in the printed statement; printed elsewhere "
                                  "in the filing")
            results.append(("printed statement", reader.name, "information",
                            f"on the SEC's page, but printed elsewhere in the filing: "
                            f"{t} {c}"))
    return results


def check_sums(filing, readers):
    """The company's own stated sums hold for every total on the page."""
    results = []
    for reader in readers:
        for total, parts in filing.sums.get(reader.report["Role"], {}).items():
            for (tag, context), facts in sorted(reader.used.items()):
                if tag != total:
                    continue
                known = [(filing.facts[p][context], w) for p, w in parts
                         if context in filing.facts.get(p, {})]
                absent = [p for p, _ in parts if context not in filing.facts.get(p, {})]
                best = [(most_precise(f), w) for f, w in known]
                target = most_precise(facts)
                gap = target[0] - sum(f[0] * w for f, w in best)
                allowed = rounding([target]) + sum(rounding([f]) for f, _ in best)
                where = f"{total} {context[0]}..{context[1]}"
                if gap == 0:
                    status, detail = "passed", f"{where}: adds up"
                elif absent:
                    status = "not tested"
                    detail = (f"{where}: no filed figure for {', '.join(absent)}; "
                              f"the rest differ by {gap:f}")
                elif abs(gap) <= allowed:
                    status, detail = "passed", f"{where}: off by {gap:f}, within rounding"
                else:
                    status, detail = "flagged", f"{where}: off by {gap:f}"
                results.append(("sum", reader.name, status, detail))
    return results


def process(filing):
    """(statement rows, check results) for one filing."""
    rows, checks, readers = [], [], []
    if not filing.pages:
        checks.append(("page", "", "flagged", "the filing lists no statement pages"))
    accession = filing.info["accession_number"]
    for report in filing.pages:
        name, page = clean(report["ShortName"]), report["HtmlFileName"]
        if not filing.holds(page):
            status, words = filing.absence(page)
            checks.append(("page", name, status, f"{page} is a statement but {words}, so "
                           f"nothing on it was read; use {get_hint(filing.info, [page])}"))
            continue
        try:
            reader = PageReader(filing, report)
            page_rows = reader.read()
        except (OSError, ValueError, IndexError) as error:
            checks.append(("page", name, "flagged", f"{page} not read: {error!r}"))
            continue
        readers.append(reader)
        rows += page_rows
        counts = Counter(r["check_status"] for r in page_rows if r["row_type"] == "value")
        checks.append(("page", name, next(
            (s for s in ("flagged", "ambiguous") if counts[s]), "passed"),
                       f"{page}: {counts['passed']} numbers match the filed data, "
                       f"{counts['flagged']} flagged, {counts['ambiguous']} ambiguous"))
    checks += check_printed(filing, readers) + check_sums(filing, readers)
    for name in filing.not_held:
        status, words = filing.absence(name)
        if status == "missing":
            checks.append(("page", "", "missing", f"{name} {words}, so not everything was "
                           f"checked; use {get_hint(filing.info, [name])}"))
        elif name.endswith("_cal.xml"):
            checks.append(("sum", "", "not tested", f"{name} is not held"))
    checks.append(("coverage", "", "information",
                   f"{len(readers)} of {len(filing.pages)} statement pages read; "
                   f"{len(filing.reports) - len(filing.pages)} other entries in the SEC's "
                   "list were not examined; see inventory.py"))
    return rows, [dict(zip(CHECK_FIELDS, (accession, *c))) for c in checks]


def plain(row):
    """A row with its numbers written out in full."""
    return {k: f"{v:f}" if isinstance(v, Decimal) else v for k, v in row.items()}


def removed_since(info, archive):
    """Files that the statements are read from and that were downloaded, then removed."""
    folder = filing_folder(info)
    try:
        exhibits = {name for kind, name, _ in filing_documents(archive.read(
            f"{folder}/{header_name(info)}")) if is_readable(info, kind)
            and kind != info["form"]}
    except (OSError, ValueError):
        exhibits = set()
    return [n for n in archive.folders.get(folder, []) if not archive.held(n)
            and n.rsplit("/", 1)[1] not in exhibits]


def unreadable(info, archive):
    """(check status, detail) if what statements are read from is not here, or None."""
    filing_name = header_name(info)
    if not archive.held(f"{filing_folder(info)}/{filing_name}"):
        return "missing", f"the filing's index page is not here; use " \
            f"{get_hint(info, [filing_name])}"
    lacking = lacking_for_statements(archive, info)
    if not lacking:
        return None
    asked = archive.was_requested(info, "", DEFAULT, STATEMENTS)
    return "missing" if asked else "not requested", \
        f"not extracted without {', '.join(lacking)}; use download.py get " \
        f"{info['ticker']} --numbers {info['accession_number']} --group statements"


def extract(info, archive, output):
    """Write one filing's statements and checks. Returns {"result": ..., "detail": ...,
    "problems": how many}, with counts if the statements were read."""
    target = output / "statements" / filing_folder(info)
    rows_file, checks_file = (target.with_name(target.name + end)
                              for end in (".csv", "_checks.csv"))

    def result(word, detail="", problems=0, **more):
        return dict(result=word, detail=detail, problems=problems, **more)
    if (gone := removed_since(info, archive)) and rows_file.exists():
        return result("kept", f"{len(gone)} of the files it was read from were removed, so "
                      "the earlier output was kept")
    try:
        absent = unreadable(info, archive)
        filing = None if absent else Filing(info, archive)
        if filing and filing.lacks_summary:
            status, words = filing.absence(SUMMARY)
            absent = status, (f"the SEC's list of pages, {SUMMARY}, {words}; use "
                              f"{get_hint(info, [SUMMARY])}")
        if absent:
            write_csv(rows_file, FIELDS, [])
            write_csv(checks_file, CHECK_FIELDS, [dict(zip(CHECK_FIELDS, (
                info["accession_number"], "page", "", *absent)))])
            return result(*absent, problems=absent[0] == "missing")
        if not filing.pages:
            return result("none", "the SEC has no statement pages for this filing")
        rows, checks = process(filing)
    except (OSError, ValueError, KeyError, StopIteration, ET.ParseError) as error:
        return result("failed", f"not read: {error!r}", 1)
    write_csv(rows_file, FIELDS, map(plain, rows))
    write_csv(checks_file, CHECK_FIELDS, checks)
    numbers = Counter(r["check_status"] for r in rows if r["row_type"] == "value")
    problems = numbers["flagged"] + sum(c["status"] in ("flagged", "missing")
                                        for c in checks)
    return result(
        "extracted" if rows or problems else "not requested",
        next(c["detail"] for c in checks if c["check"] == "coverage"), problems,
        numbers={s: numbers[s] for s in ("passed", "flagged", "ambiguous")},
        checks={f"{check} {status}": n for (check, status), n in sorted(Counter(
            (c["check"], c["status"]) for c in checks).items())},
        missing=[f"{c['statement']}: {c['detail']}" for c in checks
                 if c["status"] == "missing"],
        output=str(rows_file))


def build(data, tickers=(), output=None):
    """Extract the statements of every downloaded 10-K and 10-Q; return the results."""
    archive, output, results = Archive(data), output or data / "output", []
    for info in read_csv(data / "filings.csv"):
        if tickers and info["ticker"] not in tickers or not archive.state(info):
            continue
        found = dict(result="unsupported", problems=0, detail="statements are extracted "
                     "only from 10-K and 10-Q") if base_form(info["form"]) not in PERIODIC \
            else extract(info, archive, output)
        results.append(dict({k: info[k] for k in ("ticker", "accession_number", "form",
                                                  "period_end")}, **found))
        show(results[-1])
    return results


def show(found):
    name = f"{found['ticker']} {found['form']} {found['period_end']}"
    if found["result"] == "extracted":
        numbers = found["numbers"]
        print(f"{name}: {numbers['passed']} numbers passed, {numbers['flagged']} flagged, "
              f"{numbers['ambiguous']} ambiguous")
        print("  " + ", ".join(f"{check}: {n}" for check, n in found["checks"].items()))
        print("  " + found["detail"])
        for text in found["missing"]:
            print(f"  MISSING: {text}")
    elif found["result"] != "unsupported":
        print(f"{name}: " + "MISSING: " * (found["result"] == "missing")
              + found["detail"])


def main():
    parser = argparse.ArgumentParser(description="Collect the financial statements of "
                                                 "every downloaded 10-K and 10-Q.")
    parser.add_argument("tickers", nargs="*", metavar="ticker", help="default: all")
    add_data_option(parser)
    options = parser.parse_args()

    def command():
        results = build(options.data, {t.upper() for t in options.tickers})
        if unread := Counter(r["form"] for r in results if r["result"] == "unsupported"):
            print("Not read, because statements are extracted only from 10-K and 10-Q: "
                  + ", ".join(f"{n} {form}" for form, n in sorted(unread.items())))
        return results, 1 if any(r["problems"] for r in results) else 0
    finish(options, command)


if __name__ == "__main__":
    main()
