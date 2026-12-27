"""See what a company has filed with the SEC, then download what you choose.

    python3 download.py list ABC XYZ --years 10          what is available
    python3 download.py list ABC --types 8-K             each filing of a type
    python3 download.py get ABC XYZ --types 10-K 10-Q    download types from the list
    python3 download.py get ABC --numbers ACCESSION      download particular filings
    python3 download.py resources ABC --numbers ACCESSION
                                                         what is inside a filing
    python3 download.py get ABC --numbers ACCESSION --files R3.htm ex99.htm
                                                         only these files of it
    python3 download.py get ABC --types 10-K --group statements
                                                         only a group of files
    python3 download.py verify                           check the files for damage

list and resources download no documents, and get never downloads a file twice.
Add --data FOLDER to choose where files are kept, or set SEC_DATA_DIR. The default is
a folder named data here. Add --json for a result that a program can read. The only
script that uses the network. In that folder:

    companies.csv      the companies listed so far
    filings.csv        every filing they made, downloaded or not
    raw/               original files, as filed
    raw/manifest.csv   each file's link, time and checksum
    raw/requests.csv   what was asked for, and whether it was downloaded
    raw/replaced.csv   copies that were damaged or differed, and where they are kept
"""
import argparse
import contextlib
import csv
import gzip
import hashlib
import html
import json
import os
import re
import sys
import time
import traceback
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ROOT = Path(__file__).resolve().parent
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/"
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
COMPANY_FIELDS = ["ticker", "cik", "name", "since", "checked"]
FILING_FIELDS = ["ticker", "cik", "form", "filing_date", "accepted", "period_end",
                 "items", "accession_number", "downloaded", "url"]
REQUEST_FIELDS = ["requested_at", "file", "requested", "result", "reason"]
RESOURCE_FIELDS = ["file", "type", "description", "group", "read_by", "size", "status",
                   "reason", "url", "saved_file", "retrieved_at", "sha256"]
REPLACED_FIELDS = ["replaced_at", "saved_file", "kept_as", "expected_sha256",
                   "found_sha256", "new_sha256"]
MANIFEST_FIELDS = ["saved_file", "url", "retrieved_at", "sha256", "saved_sha256"]
PERIODIC = ("10-K", "10-KT", "10-Q", "10-QT")
PACKAGE = {**dict.fromkeys(PERIODIC, "periodic report"),
           "ARS": "annual report", "DEF 14A": "proxy statement"}
DESCRIPTIONS = {  # shown by list; a form not named here is shown without one
    "10-K": "annual report, with financial statements",
    "10-Q": "quarterly report, with financial statements",
    "8-K": "announcement of an event", "ARS": "annual report to shareholders",
    "DEF 14A": "proxy statement", "DEFA14A": "additional proxy material",
    "11-K": "employee stock plan report", "SD": "conflict minerals report",
    "3": "insider's first holdings report", "4": "insider trade",
    "5": "insider's yearly report", "144": "notice of planned insider sale",
    "SC 13G": "large shareholding report", "SCHEDULE 13G": "large shareholding report",
    "SC 13D": "large or activist shareholding report",
    "SCHEDULE 13D": "large or activist shareholding report",
    "13F-HR": "the company's own share holdings", "S-3": "registration of securities",
    "S-8": "registration of employee shares", "424B2": "prospectus for securities sold",
    "424B3": "prospectus for securities sold", "424B5": "prospectus for securities sold",
    "FWP": "marketing of securities sold", "CORRESP": "letter to the SEC",
    "UPLOAD": "letter from the SEC"}
EARNINGS, STANDARD = "earnings", "standard"  # types that are not SEC forms
DEFAULT, DOCUMENTS, STATEMENTS = "default", "documents", "statements"  # groups of files
SUMMARY = "FilingSummary.xml"
MOST_AT_ONCE = 200  # filings that get downloads without --yes
try:
    NEW_YORK = ZoneInfo("America/New_York")
except ZoneInfoNotFoundError:  # Windows without the tzdata package
    NEW_YORK = timezone.utc
MIN_GAP = 0.2  # seconds between requests; the SEC allows 10 a second
_last_request = 0.0


class RequestError(Exception):
    """A request that cannot be met, said in words for the person who made it."""


def read_csv(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def write_csv(path, fields, rows):
    """Replace a file in one step, so that an interrupted run leaves the old one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".partial")
    with open(partial, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    os.replace(partial, path)


def add_data_option(parser):
    parser.add_argument("--data", type=Path, metavar="FOLDER",
                        default=Path(os.environ.get("SEC_DATA_DIR") or ROOT / "data"),
                        help="where files are kept (default: SEC_DATA_DIR, or ./data)")
    parser.add_argument("--json", action="store_true",
                        help="print the result as JSON, and messages to standard error")


def finish(options, command):
    """Run a command that returns (its result, None or what went wrong), and exit."""
    messages = contextlib.redirect_stdout(sys.stderr) if options.json else \
        contextlib.nullcontext()
    try:
        with messages:
            result, problem = command()
    except (RequestError, OSError) as error:  # OSError: no network, or no such file
        result, problem = None, str(error)
    except Exception as error:
        if not options.json:
            raise
        traceback.print_exc()
        result, problem = None, f"unexpected error: {error!r}"
    if options.json:
        print(json.dumps(dict(ok=not problem, problem=problem or None, result=result),
                         indent=1, default=str))
    sys.exit(problem)


# ---------------------------------------------------------------- network

def fetch(url):
    """(bytes, retrieval time), retried if the SEC is busy or the connection fails."""
    for wait in (2, 4, 8, None):
        try:
            return fetch_once(url)
        except OSError as error:
            code = getattr(error, "code", None)
            if wait is None or code and code < 500 and code != 429:
                raise
            if code == 429:  # too many requests
                asked = (error.headers or {}).get("Retry-After") or ""
                wait = min(int(asked), 600) if asked.isdigit() else 60
                print(f"  the SEC asked for a pause; waiting {wait} seconds")
            time.sleep(wait)


def fetch_once(url):
    global _last_request
    agent = os.environ.get("SEC_USER_AGENT")
    if not agent:
        raise RequestError("Set SEC_USER_AGENT to a name and contact email first.")
    time.sleep(max(0, _last_request + MIN_GAP - time.monotonic()))
    _last_request = time.monotonic()
    request = urllib.request.Request(url, headers={"User-Agent": agent})
    retrieved = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with urllib.request.urlopen(request, timeout=120) as response:
        data = response.read()
        expected = response.headers.get("Content-Length")
    if expected and len(data) != int(expected):
        raise OSError(f"{url}: got {len(data)} of {expected} bytes")
    return data, retrieved


# ---------------------------------------------------------------- saved files

class Archive:
    """The raw/ folder and its manifest."""

    def __init__(self, data):
        self.raw = data / "raw"
        path = self.raw / "manifest.csv"
        self.entries = {e["saved_file"]: e for e in read_csv(path)} \
            if path.exists() else {}
        self.folders = {}
        for name in self.entries:
            self.folders.setdefault(name.rsplit("/", 1)[0], []).append(name)
        path, older = self.raw / "requests.csv", self.raw / "added.csv"
        self.requests = {}  # {filing folder: its rows of requests.csv}
        if path.exists():
            self.log(read_csv(path))
        elif older.exists():  # an earlier version's list of files requested by name
            self.log(dict(requested_at=r["retrieved_at"], file=r["saved_file"],
                          requested=r["saved_file"].rsplit("/", 1)[1], result="downloaded",
                          reason="") for r in read_csv(older))

    def log(self, rows):
        for row in rows:
            self.requests.setdefault(row["file"].rsplit("/", 1)[0], []).append(row)

    def find(self, name):
        """The manifest entry for a file, stored as it is or gzipped, or None."""
        return self.entries.get(name) or self.entries.get(name + ".gz")

    def read(self, name):
        """A saved original's bytes, checked against the manifest."""
        entry = self.find(name)
        if entry is None:
            raise FileNotFoundError(f"{name} has not been downloaded")
        data = (self.raw / entry["saved_file"]).read_bytes()
        if hashlib.sha256(data).hexdigest() != entry["saved_sha256"]:
            raise ValueError(f"{entry['saved_file']} does not match manifest.csv")
        return gzip.decompress(data) if entry["saved_file"].endswith(".gz") else data

    def held(self, name):
        """True if a file was downloaded and is still there. Does not check it."""
        entry = self.find(name)
        return bool(entry) and (self.raw / entry["saved_file"]).exists()

    def predates_requests(self, filing):
        """True for a filing downloaded before requests.csv existed. It was requested
        as a whole, so what is not there counts as missing."""
        folder = filing_folder(filing)
        header = f"{folder}/{header_name(filing)}"
        return folder in self.folders and \
            all(r["file"] != header for r in self.requests.get(folder, []))

    def requested(self, filing):
        """The groups, and the files by name, that were ever asked for."""
        found = {r["requested"] for r in self.requests.get(filing_folder(filing), [])}
        return found | {DEFAULT} if self.predates_requests(filing) else found

    def was_requested(self, filing, name, *groups):
        """Whether a file was asked for, by name or in one of these groups."""
        return not self.requested(filing).isdisjoint({name, *groups})

    def status(self, filing, name):
        """(status, reason) of one file that the SEC lists for a filing."""
        name = f"{filing_folder(filing)}/{name}"
        if self.held(name):
            return "held", ""
        if self.find(name):
            return "removed", "downloaded before, but no longer in the folder"
        last = [r for r in self.requests.get(filing_folder(filing), [])
                if r["file"] == name][-1:]
        if last and last[0]["result"] == "failed":
            return "failed", last[0]["reason"]
        return "available", ""

    def state(self, filing):
        """"yes" if all that is normally downloaded is there, "part" if only some
        files are, "" if none are. Files that only list the filing do not count."""
        folder = filing_folder(filing)
        names = self.folders.get(folder, [])
        there = [n for n in names if (self.raw / n).exists()]
        if all(n.rsplit("/", 1)[1] in (header_name(filing), SUMMARY) for n in there):
            return ""
        failed = any(self.status(filing, n)[0] == "failed" for n in
                     {r["file"].rsplit("/", 1)[1] for r in self.requests.get(folder, [])})
        return "yes" if DEFAULT in self.requested(filing) and not failed and \
            len(there) == len(names) else "part"

    def problems(self, names):
        """[(file, "missing" or "damaged")] for manifest files that are not as saved."""
        found = []
        for name in names:
            path, entry = self.raw / name, self.entries[name]
            if not path.exists():
                found.append((name, "missing"))
                continue
            data = path.read_bytes()
            good = hashlib.sha256(data).hexdigest() == entry["saved_sha256"]
            if good and name.endswith(".gz"):
                good = hashlib.sha256(gzip.decompress(data)).hexdigest() == entry["sha256"]
            if not good:
                found.append((name, "damaged"))
        return found

    def store(self, name, stored):
        """Write a file. A different copy already there is kept under another name."""
        path = self.raw / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and name in self.entries and path.read_bytes() != stored:
            now = datetime.now(timezone.utc)
            kept = f"{name}.replaced-{now:%Y%m%dT%H%M%S%f}"
            old = hashlib.sha256(path.read_bytes()).hexdigest()
            os.replace(path, self.raw / kept)
            log = self.raw / "replaced.csv"
            write_csv(log, REPLACED_FIELDS, (read_csv(log) if log.exists() else []) + [
                dict(replaced_at=now.isoformat(timespec="seconds"), saved_file=name,
                     kept_as=kept, expected_sha256=self.entries[name]["saved_sha256"],
                     found_sha256=old, new_sha256=hashlib.sha256(stored).hexdigest())])
            print(f"  the earlier copy of {name} is kept as {kept}")
        path.write_bytes(stored)

    def add(self, row):
        """Enter a saved file in the manifest; save writes it."""
        name, old = row["saved_file"], self.entries.get(row["saved_file"])
        if old and old["sha256"] != row["sha256"]:
            print(f"  note: {name} differs from the copy downloaded on "
                  f"{old['retrieved_at'][:10]}")
        if not old:
            self.folders.setdefault(name.rsplit("/", 1)[0], []).append(name)
        self.entries[name] = row

    def save(self):
        write_csv(self.raw / "manifest.csv", MANIFEST_FIELDS,
                  [self.entries[n] for n in sorted(self.entries)])
        write_csv(self.raw / "requests.csv", REQUEST_FIELDS, sorted(
            (r for rows in self.requests.values() for r in rows),
            key=lambda r: r["requested_at"]))


def filing_folder(filing):
    """Where a filing's files are kept, relative to raw/."""
    return f"{filing['ticker']}/{filing['accession_number']}"


def filing_url(filing):
    accession = filing["accession_number"].replace("-", "")
    return f"{ARCHIVE_URL}/{int(filing['cik'])}/{accession}/"


# ---------------------------------------------------------------- one filing

def base_form(form):
    return form.removesuffix("/A")


def role(filing):
    """What a filing is in the standard package, or "" if it is not part of it."""
    form = base_form(filing["form"])
    if form == "8-K" and "2.02" in filing["items"].split(","):
        return "earnings release"
    return PACKAGE.get(form, "")


def is_type(filing, name):
    """Whether a filing is of a type that list shows, amendments included."""
    if name.lower() == STANDARD:
        return bool(role(filing))
    if name.lower() == EARNINGS:
        return role(filing) == "earnings release"
    return base_form(filing["form"]) == base_form(name.upper())


def header_name(filing):
    return f"{filing['accession_number']}-index-headers.html"


def filing_documents(header):
    """[(type, file name, description)] from a -index-headers.html page (bytes)."""
    text = html.unescape(header.decode("utf-8", "replace"))
    found = []
    for block in text.split("<DOCUMENT>")[1:]:
        fields = dict(re.findall(r"^<(TYPE|FILENAME|DESCRIPTION)>(.*)$", block, re.M))
        if "TYPE" in fields and "FILENAME" in fields:
            found.append((fields["TYPE"].strip(), fields["FILENAME"].strip(),
                          fields.get("DESCRIPTION", "").strip()))
    return found


def is_readable(filing, kind):
    """The filing itself and its exhibits, not data files or images."""
    return kind == filing["form"] or \
        kind.startswith("EX-") and not kind.startswith("EX-101")


def data_files(documents):
    """{"instance", "pre", "lab", "cal": file name} for a filing's XBRL data."""
    found = {}
    for kind, name, _ in documents:
        if kind == "EX-101.INS" or kind == "XML" and name.endswith("_htm.xml"):
            found["instance"] = name
        elif kind in ("EX-101.PRE", "EX-101.LAB", "EX-101.CAL"):
            found[kind[-3:].lower()] = name
    return found


def report_pages(summary):
    """Every report that FilingSummary.xml (as bytes) lists, in order."""
    return [{child.tag: child.text or "" for child in report}
            for report in ET.fromstring(summary).iter("Report")]


def page_selection(report):
    """(whether a report is collected as a financial statement, the reason).
    The SEC's page says what a report is in two places, which can disagree: its menu
    category, and the type in its long name, "1001 - Statement - Balance Sheets"."""
    category = report.get("MenuCategory", "")
    kind = re.match(r"\S+ - (\w+) - ", report.get("LongName", ""))
    kind = kind[1] if kind else ""
    labels = f'menu category "{category}", type "{kind}"'
    if not report.get("HtmlFileName"):
        return False, f"the SEC lists no page for this entry ({labels})"
    if category == "Statements" or kind == "Statement":
        return True, f"a statement by {labels}"
    return False, f"not a statement by {labels}"


def statement_pages(summary):
    """The reports in FilingSummary.xml (as bytes) that are financial statements."""
    return [r for r in report_pages(summary) if page_selection(r)[0]]


def group_files(filing, documents, reports, group):
    """The files in a group, in the order they are downloaded. reports is None if the
    SEC's list of pages has not been read, which leaves out the statement pages."""
    readable = [n for kind, n, _ in documents if is_readable(filing, kind)]
    pages = [r["HtmlFileName"] for r in reports or [] if page_selection(r)[0]]
    data = list(data_files(documents).values()) if pages else []
    summary = [SUMMARY] if any(n == SUMMARY for _, n, _ in documents) else []
    if group == STATEMENTS:  # the document itself is what the pages are checked against
        main = [n for kind, n, _ in documents if kind == filing["form"]][:1]
        return summary + (main + pages + data if pages else [])
    if group == DEFAULT and base_form(filing["form"]) in PERIODIC:
        return readable + summary + pages + data
    return readable


def resource_rows(archive, filing, documents, reports, sizes=None):
    """Every file the SEC lists for a filing, and what is known of it here. Entries in
    the SEC's list of pages that have no page are "unavailable"."""
    pages = {r.get("HtmlFileName"): r for r in reports or []}
    groups = {g: set(group_files(filing, documents, reports, g))
              for g in (DOCUMENTS, STATEMENTS)}
    extracted = groups[STATEMENTS] if base_form(filing["form"]) in PERIODIC else ()
    rows = []
    for kind, name, description in documents:
        status, reason = archive.status(filing, name)
        entry = archive.find(f"{filing_folder(filing)}/{name}") or {}
        rows.append(dict(
            file=name, type=kind,
            description=pages[name].get("LongName", "") if name in pages else
            "" if description == kind else description,
            group=" ".join(g for g in groups if name in groups[g]),
            read_by=" ".join(["documents.py"] * is_readable(filing, kind)
                             + ["statements.py"] * (name in extracted)),
            size=(sizes or {}).get(name, ""), status=status, reason=reason,
            url=filing_url(filing) + name,
            saved_file=f"raw/{entry['saved_file']}" if entry else "",
            retrieved_at=entry.get("retrieved_at", ""), sha256=entry.get("sha256", "")))
    for report in reports or []:
        if not report.get("HtmlFileName"):
            rows.append(dict(dict.fromkeys(RESOURCE_FIELDS, ""), status="unavailable",
                             description=report.get("LongName")
                             or report.get("ShortName", ""),
                             reason="the SEC lists no page for this entry"))
    return rows


def check_header(data):
    if not filing_documents(data):
        raise ValueError("the SEC's index page lists no documents")
    read_header(data)


def get_hint(filing, names):
    """The command that downloads particular files."""
    return (f"download.py get {filing['ticker']} --numbers {filing['accession_number']} "
            f"--files {' '.join(names)}")


class Retrieval:
    """One request for some of a filing's files: a group, or files by name. again says
    whether to download files that were removed since they were downloaded."""

    def __init__(self, archive, filing, group="", files=(), again=True):
        self.archive, self.filing, self.group = archive, filing, group
        self.files, self.again = list(dict.fromkeys(files)), again
        self.folder = filing_folder(filing)
        self.whole = archive.predates_requests(filing)
        self.documents, self.reports = [], None
        self.results, self.log, self.refused = {}, [], False

    def condition(self, name):
        """"held", "removed", "damaged" or "" if it was never downloaded"""
        entry = self.archive.find(f"{self.folder}/{name}")
        if not entry:
            return ""
        found = self.archive.problems([entry["saved_file"]])
        return {"missing": "removed", "damaged": "damaged"}[found[0][1]] \
            if found else "held"

    def read_index(self):
        """Take in the index page and the SEC's list of pages, if they are held."""
        def held(name):
            try:
                return self.archive.read(f"{self.folder}/{name}")
            except (OSError, ValueError):
                return None
        if header := held(header_name(self.filing)):
            self.documents = filing_documents(header)
            if "form" not in self.filing:  # not in the SEC's list we hold
                self.filing.update(read_header(header))
        if summary := held(SUMMARY):
            with contextlib.suppress(ET.ParseError):
                self.reports = report_pages(summary)

    def names(self):
        return self.files or group_files(self.filing, self.documents, self.reports,
                                         self.group)

    def is_needed(self):
        """Whether anything would be downloaded."""
        self.read_index()
        names = [header_name(self.filing)] + (self.names() if self.documents else [])
        states = {n: self.condition(n) for n in names}
        if states[names[0]] == "removed" and not self.again:
            return False  # nothing is known of the filing without its index page
        return any(s in ("", "damaged") or s == "removed" and self.again
                   for s in states.values())

    def fetch(self, name, requested, check=None):
        """Get one file, unless it is held, and note the result."""
        if name in self.results:
            return
        state, reason = self.condition(name), ""
        if state in ("damaged", "removed"):
            print(f"  {state}: {self.folder}/{name}")
        if state == "held" or state == "removed" and not self.again:
            result = state
        elif self.refused:
            result, reason = "failed", "not tried: the SEC is refusing requests"
        else:
            try:
                self.save(name, check)
                result = "downloaded"
            except (OSError, ValueError, KeyError, ET.ParseError) as error:
                result, reason = "failed", str(error)
                self.refused = getattr(error, "code", None) in (403, 429)
                print(f"  FAILED: {self.folder}/{name}: {error}")
        self.results[name] = (result, reason)
        if result in ("downloaded", "failed") or \
                requested == self.group and not self.known_group:
            self.note(name, requested, result, reason)

    def note(self, name, requested, result, reason):
        self.log.append(dict(
            requested_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            file=f"{self.folder}/{name}", requested=requested, result=result,
            reason=reason))

    def save(self, name, check):
        url = filing_url(self.filing) + name
        original, retrieved = fetch(url)
        if check:
            check(original)
        compress = name in data_files(self.documents).values()  # these are large
        stored = gzip.compress(original, mtime=0) if compress else original
        saved = f"{self.folder}/{name}" + (".gz" if compress else "")
        self.archive.store(saved, stored)
        self.archive.add(dict(saved_file=saved, url=url, retrieved_at=retrieved,
                              sha256=hashlib.sha256(original).hexdigest(),
                              saved_sha256=hashlib.sha256(stored).hexdigest()))

    def run(self):
        """Download what is needed. What was saved is kept even if something fails."""
        self.known_group = self.group in self.archive.requested(self.filing)
        names = []
        try:
            self.fetch(header_name(self.filing), DEFAULT if self.whole else "index",
                       check_header)
            self.read_index()
            if not self.documents:
                if self.results[header_name(self.filing)][0] == "removed":
                    for name in self.archive.folders[self.folder]:
                        if not (self.archive.raw / name).exists():
                            self.results[name.rsplit("/", 1)[1]] = ("removed", "")
                return self
            listed = {n for _, n, _ in self.documents} | {header_name(self.filing)}
            if unknown := [n for n in self.files if n not in listed]:
                raise RequestError(f"The filing has no file named {', '.join(unknown)}.")
            if self.group == "index" and SUMMARY in listed or SUMMARY in self.names():
                self.fetch(SUMMARY, self.group or SUMMARY, report_pages)
                self.read_index()
            names = [] if self.group == "index" else self.names()
            for name in names:
                self.fetch(name, self.group or name)
        finally:
            for name in names:
                if name not in self.results:
                    self.note(name, self.group or name, "failed", "interrupted")
            if self.log:
                self.archive.log(self.log)
                self.archive.save()
        return self

    def failed(self):
        return any(result == "failed" for result, _ in self.results.values())

    def rows(self):
        """What became of each file asked for, as resource_rows describes it."""
        rows = {r["file"]: r for r in resource_rows(self.archive, self.filing,
                                                    self.documents, self.reports)}
        header = header_name(self.filing)
        return [dict(rows.get(n) or dict(dict.fromkeys(RESOURCE_FIELDS, ""), file=n,
                                         url=filing_url(self.filing) + n),
                     status=result, reason=reason)
                for n, (result, reason) in self.results.items()
                if n != header or result == "failed" or header in self.files]

    def report(self):
        """The result of the request, as get returns it."""
        rows = self.rows()
        asked = {r["file"] for r in rows}
        rest = Counter(r["status"] for r in resource_rows(
            self.archive, self.filing, self.documents, self.reports)
            if r["file"] and r["file"] not in asked)
        return dict({k: self.filing.get(k, "") for k in (
            "ticker", "accession_number", "form", "filing_date")},
            counts=dict(Counter(r["status"] for r in rows)),
            not_requested=dict(available=rest["available"], held=rest["held"]),
            files=rows)


def read_header(header):
    """A filing's form and dates, from its header page."""
    found = dict(re.findall(r"^<(TYPE|PERIOD|FILING-DATE)>(\S.*)$",
                            header.decode("utf-8", "replace").split("<DOCUMENT>")[0],
                            re.M))

    def day(text):
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}" if text else ""
    return dict(form=found["TYPE"].strip(), filing_date=day(found["FILING-DATE"]),
                accepted="", period_end=day(found.get("PERIOD", "")), items="")


# ---------------------------------------------------------------- companies

def find_company(name):
    """(ticker, CIK) for a ticker or a CIK number."""
    if name.isdigit():
        cik = int(name)
        tickers = json.loads(fetch(SUBMISSIONS_URL + f"CIK{cik:010d}.json")[0])["tickers"]
        return (tickers[0].upper() if tickers else f"CIK{cik}"), cik
    wanted = name.upper().replace(".", "-")
    for entry in json.loads(fetch(TICKERS_URL)[0]).values():
        if entry["ticker"].upper() == wanted:
            return wanted, entry["cik_str"]
    raise RequestError(f"The SEC lists no company with the ticker "
                       f"{name}. Its CIK number also works.")


def new_york_time(text):
    """The SEC's acceptance time, which it lists in UTC, as New York time."""
    if not text:
        return ""
    time_utc = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return time_utc.astimezone(NEW_YORK).isoformat(timespec="seconds")


def list_filings(ticker, cik, since):
    """(company name, the SEC's list of every filing made on or after since)"""
    entries = []

    def keep(table):
        for form, filed, accepted, end, items, accession, main in zip(*(
                table[f] for f in ("form", "filingDate", "acceptanceDateTime",
                                   "reportDate", "items", "accessionNumber",
                                   "primaryDocument"))):
            if filed >= since:
                entry = dict(ticker=ticker, cik=str(cik), form=form, filing_date=filed,
                             accepted=new_york_time(accepted), period_end=end,
                             items=items, accession_number=accession)
                entries.append(dict(entry, url=filing_url(entry) + main))

    listing = json.loads(fetch(SUBMISSIONS_URL + f"CIK{int(cik):010d}.json")[0])
    keep(listing["filings"]["recent"])
    for older in listing["filings"]["files"]:
        if older["filingTo"] >= since:
            keep(json.loads(fetch(SUBMISSIONS_URL + older["name"])[0]))
    return listing["name"], entries


class Coverage:
    """companies.csv and filings.csv in the data folder."""

    def __init__(self, data):
        self.data, self.archive = data, Archive(data)

        def load(name):
            return read_csv(data / name) if (data / name).exists() else []
        self.companies = {c["ticker"]: c for c in load("companies.csv")}
        self.filings = {f["accession_number"]: f for f in load("filings.csv")}

    def save(self):
        for f in self.filings.values():
            f["downloaded"] = self.archive.state(f)
        write_csv(self.data / "companies.csv", COMPANY_FIELDS,
                  [self.companies[t] for t in sorted(self.companies)])
        write_csv(self.data / "filings.csv", FILING_FIELDS, sorted(
            self.filings.values(), reverse=True,
            key=lambda f: (f["ticker"], f["filing_date"], f["accession_number"])))

    def refresh(self, ticker, since):
        """Add the SEC's list of filings from since onwards; return the numbers of
        those that were not listed before."""
        company = self.companies[ticker]
        today = datetime.now(timezone.utc).date().isoformat()
        company["name"], entries = list_filings(ticker, company["cik"], since)
        new = {e["accession_number"] for e in entries} - set(self.filings)
        for entry in entries:
            self.filings[entry["accession_number"]] = entry
        company["checked"] = today
        self.save()
        return new

    def filing(self, ticker, number):
        """A company's filing by its number, even if it is older than the list."""
        if ticker not in self.companies:
            raise RequestError(f"{ticker} has not been listed yet; use list first.")
        found = self.filings.get(number) or dict(
            ticker=ticker, cik=self.companies[ticker]["cik"], accession_number=number,
            filing_date="")
        if found["ticker"] != ticker:
            raise RequestError(f"{number} is a {found['ticker']} filing.")
        return found

    def keep(self, retrieval):
        """Add a filing that was not in the list, once its index page was read."""
        filing = retrieval.filing
        if "form" in filing:
            filing.setdefault("url", filing_url(filing))
            self.filings[filing["accession_number"]] = filing

    def resources(self, ticker, number):
        """Every file in one filing, with its status. Downloads only what lists them."""
        retrieval = Retrieval(self.archive, self.filing(ticker, number), "index").run()
        if not retrieval.documents:
            raise RequestError(f"{number}: " + "; ".join(
                reason for _, reason in retrieval.results.values() if reason))
        self.keep(retrieval)
        self.save()
        try:
            listing = json.loads(fetch(filing_url(retrieval.filing) + "index.json")[0])
            sizes = {i["name"]: i["size"] for i in listing["directory"]["item"]}
        except (OSError, ValueError, KeyError) as error:
            print(f"  sizes are not known: {error}")
            sizes = {}
        return resource_rows(self.archive, retrieval.filing, retrieval.documents,
                             retrieval.reports, sizes)

    def get(self, filings, group=DEFAULT, files=(), again=True, most=None):
        """Download a group of files, or files by name, from these filings. Returns a
        report for each filing. most is how many filings may need downloads."""
        wanted = [Retrieval(self.archive, f, "" if files else group, files, again)
                  for f in filings]
        needed = [r for r in wanted if r.is_needed()]
        if most is not None and len(needed) > most:
            raise RequestError(
                f"That is {len(needed):,} filings to download, more than {most}. "
                "Nothing was downloaded. Ask for less, or add --yes to go ahead.")
        print(f"{len(wanted) - len(needed)} already downloaded, {len(needed)} to download")
        reports, refused, count = [], False, 0
        try:
            for retrieval in wanted:
                retrieval.refused = refused
                reports.append(retrieval.run().report())
                self.keep(retrieval)
                refused = retrieval.refused
                count += retrieval in needed
                show_report(reports[-1], f"[{count}/{len(needed)}] "
                            if retrieval in needed else "")
        finally:
            self.save()
        if refused:
            print("The SEC is refusing requests; try again later.")
        return reports

    def select(self, ticker, types=(), since=""):
        """A company's listed filings of these types (default: all), oldest first."""
        return sorted((f for f in self.filings.values() if f["ticker"] == ticker
                       and f["filing_date"] >= since
                       and (not types or any(is_type(f, t) for t in types))),
                      key=lambda f: (f["filing_date"], f["accession_number"]))


def years_ago(years):
    today = datetime.now(timezone.utc).date()
    day = min(today.day, 28)
    return today.replace(year=today.year - years, day=day).isoformat()


def show_types(filings, new):
    """Print how many filings of each type there are."""
    groups = {}
    for f in filings:
        groups.setdefault(base_form(f["form"]), []).append(f)
    rows = []
    for form, found in sorted(groups.items(), key=lambda g: (
            not any(map(role, g[1])), -len(g[1]))):
        rows.append((form, DESCRIPTIONS.get(form, ""), found))
        if form == "8-K":
            rows.append((EARNINGS, "those 8-Ks that announce results",
                         [f for f in found if role(f)]))
    rows.append((STANDARD, "10-K, 10-Q, earnings, ARS and DEF 14A",
                 [f for f in filings if role(f)]))
    print(f"  {'TYPE':14}{'FILINGS':>8}{'AMENDED':>9}{'NEW':>8}{'HELD':>7}"
          f"{'PART':>6}  "
          f"{'LATEST':12}WHAT IT IS")
    for name, description, found in rows:
        if found:
            print(f"  {name:14}{len(found):8}"
                  f"{sum(f['form'].endswith('/A') for f in found):9}"
                  f"{sum(f['accession_number'] in new for f in found):8}"
                  f"{sum(f['downloaded'] == 'yes' for f in found):7}"
                  f"{sum(f['downloaded'] == 'part' for f in found):6}  "
                  f"{found[-1]['filing_date']:12}{description}".rstrip())


def show_report(report, start=""):
    """Print what became of one filing's request, naming what is not there."""
    counts = report["counts"]
    if not start and set(counts) <= {"held"}:
        return
    print(f"{start}{report['ticker']} {report['accession_number']} {report['form']} filed "
          f"{report['filing_date']}: "
          + ", ".join(f"{counts[s]} {s}" for s in ("downloaded", "held", "removed", "failed")
                      if s in counts)
          + f"; {report['not_requested']['available']} more available", flush=True)
    if counts.get("removed"):
        print("  Removed files are downloaded again only if you name the filing with "
              "--numbers.")


def list_command(coverage, options):
    companies, result = coverage.companies, []
    found = [(n.upper(), companies[n.upper()]["cik"]) if n.upper() in companies
             else find_company(n) for n in options.tickers] or \
        [(t, companies[t]["cik"]) for t in sorted(companies)]
    if not found:
        raise RequestError("Name one or more companies.")
    for ticker, cik in found:
        for c in companies.values():
            if c["cik"] == str(cik):
                ticker = c["ticker"]  # the same company, perhaps by another ticker
        since = years_ago(options.years or 10)
        company = companies.get(ticker)
        if company and (options.years is None or company["since"] <= since):
            new = coverage.refresh(ticker, company["checked"])
        else:
            company = companies.setdefault(ticker, dict(ticker=ticker, cik=str(cik)))
            company["since"] = since
            new = coverage.refresh(ticker, since)
        start = since if options.years else company["since"]
        filings = coverage.select(ticker, options.types, start)
        result.append(dict(ticker=ticker, name=company["name"], since=start, filings=[
            dict(f, new=f["accession_number"] in new) for f in reversed(filings)]))
        print(f"\n{ticker}: {company['name']}, {len(filings)} filings since {start}")
        if not options.types:
            show_types(filings, new)
            continue
        for f in reversed(filings):
            print(f"  {f['accession_number']}  {f['form']:10} filed {f['filing_date']}"
                  + (f"  accepted {f['accepted']}" if f.get("accepted") else "")
                  + (f"  period {f['period_end']}" if f["period_end"] else "")
                  + (f"  items {f['items']}" if f["items"] else "")
                  + {"yes": "  held", "part": "  part held"}.get(f["downloaded"], "")
                  + f"\n    {f['url']}")
    print(f"\nEvery filing, with its link: {coverage.data / 'filings.csv'}")
    return result, None


def resources_command(coverage, options):
    ticker, result = options.ticker.upper(), []
    for number in options.numbers:
        rows = coverage.resources(ticker, number)
        filing = coverage.filings[number]
        result.append(dict({k: filing.get(k, "") for k in (
            "ticker", "accession_number", "form", "filing_date")}, files=rows))
        print(f"\n{ticker} {number} {filing['form']} filed {filing['filing_date']}")
        print(f"  {'STATUS':12}{'BYTES':>11}  {'TYPE':12}{'GROUP':22}FILE")
        for r in rows:
            if r["file"]:
                print(f"  {r['status']:12}{r['size']:>11}  {r['type']:12}{r['group']:22}"
                      f"{r['file']}" + (f"  {r['description']}" if r["description"]
                                        else "")
                      + (f"  ({r['reason']})" if r["reason"] else ""))
        counts = Counter(r["status"] for r in rows)
        print("  " + ", ".join(f"{n} {status}" for status, n in sorted(counts.items())))
    return result, None


def get_command(coverage, options):
    if not options.types and not options.numbers:
        raise RequestError("Say what to download, with --types or --numbers.")
    tickers = [t.upper() for t in options.tickers]
    for ticker in tickers:
        if ticker not in coverage.companies:
            raise RequestError(f"{ticker} has not been listed yet; use list first.")
    if options.files and (options.types or options.group or len(options.numbers) != 1):
        raise RequestError("Use --files with one filing, given by --numbers, and "
                           "without --group.")
    if options.numbers and len(tickers) > 1:
        raise RequestError("Use --numbers with one company at a time.")
    since = years_ago(options.years) if options.years else ""
    named = [coverage.filing(tickers[0], n) for n in dict.fromkeys(options.numbers)]
    listed = []
    for ticker in tickers:
        for kind in options.types:
            if not coverage.select(ticker, [kind], since):
                print(f"{ticker}: no filings of type {kind} in the list")
        if options.types:
            listed += [f for f in coverage.select(ticker, options.types, since)
                       if f not in named]
    if not named and not listed:
        raise RequestError("Nothing to download.")
    most, reports = None if options.yes else MOST_AT_ONCE, []
    # Files removed on purpose come back only if the filing is named.
    for filings, again in ((named, True), (listed, False)):
        if filings:
            reports += coverage.get(filings, options.group or DEFAULT, options.files,
                                    again, most)
    for ticker, number in ((r["ticker"], r["accession_number"]) for r in reports
                           if options.files):
        show_needs(coverage, coverage.filings.get(number))
    failed = sum("failed" in r["counts"] for r in reports)
    print(f"Files are in {coverage.archive.raw}")
    return reports, f"{failed} filings were not downloaded completely; run the command " \
        "again." if failed else None


def show_needs(coverage, filing):
    """After a statement page was asked for by name: what else statements.py needs."""
    if not filing or base_form(filing["form"]) not in PERIODIC or \
            not coverage.archive.held(f"{filing_folder(filing)}/{header_name(filing)}"):
        return
    if lacking := lacking_for_statements(coverage.archive, filing):
        print("  To extract statements from this filing, statements.py also needs: "
              + " ".join(lacking))


def lacking_for_statements(archive, filing):
    """The files statements.py cannot do without that are not held, if any statement
    page or XBRL data file is. The document and the file of sums are for checks."""
    folder = filing_folder(filing)
    documents = filing_documents(archive.read(f"{folder}/{header_name(filing)}"))
    data = data_files(documents)
    data.pop("cal", None)
    needed = [SUMMARY, *data.values()]
    held = [n for _, n, _ in documents if archive.held(f"{folder}/{n}")
            and (n in needed or re.fullmatch(r"R\d+\.(htm|xml)", n))]
    return [n for n in needed if n not in held] if held else []


def verify_command(coverage, options):
    """Check every saved file against the manifest. Changes nothing."""
    archive = coverage.archive
    names = sorted(archive.entries)
    found = archive.problems(names)
    words = dict(missing="removed", damaged="damaged")
    for name, problem in found:
        print(f"{words[problem]}: {name}")
    counts = Counter(words[problem] for _, problem in found)
    print(f"{len(names)} files in the manifest, {len(names) - len(found)} as they were "
          f"saved, {counts['damaged']} damaged, {counts['removed']} removed")
    result = dict(files=len(names), damaged=[n for n, p in found if p == "damaged"],
                  removed=[n for n, p in found if p == "missing"])
    return result, "Run get again for the damaged files. Damaged copies are kept " \
        "aside." if counts["damaged"] else None


def main():
    parser = argparse.ArgumentParser(description="See what companies have filed with the "
                                                 "SEC, then download what you choose.")
    commands = parser.add_subparsers(dest="command", required=True)
    types = f"form types as list shows them, or {EARNINGS} or {STANDARD}"
    listing = commands.add_parser("list", help="show what is available")
    listing.add_argument("tickers", nargs="*", metavar="company",
                         help="tickers or CIK numbers (default: all listed before)")
    listing.add_argument("--years", type=int, help="how far back (default 10)")
    listing.add_argument("--types", nargs="+", default=[], metavar="TYPE",
                         help="show each filing of these types: " + types)
    inside = commands.add_parser("resources", help="show the files inside a filing")
    inside.add_argument("ticker", metavar="company")
    inside.add_argument("--numbers", nargs="+", required=True, metavar="ACCESSION",
                        help="filings, by accession number")
    get = commands.add_parser(
        "get", help="download filings from the list", description="Download filings, or "
        "some of their files. Files already held are not downloaded again. Files that "
        "were removed from the folder are skipped with --types, and downloaded again with "
        "--numbers.")
    get.add_argument("tickers", nargs="+", metavar="company")
    get.add_argument("--types", nargs="+", default=[], metavar="TYPE", help=types)
    get.add_argument("--numbers", nargs="+", default=[], metavar="ACCESSION",
                     help="particular filings, by accession number")
    get.add_argument("--files", nargs="+", default=[], metavar="FILE",
                     help="only these files of one filing, as resources shows them")
    get.add_argument("--group", choices=[DEFAULT, DOCUMENTS, STATEMENTS],
                     help="which files of each filing. documents: the filing itself and "
                          "its exhibits. statements: the statement pages, their XBRL data "
                          "and the filing itself. default, if not given: both for a 10-K "
                          "or 10-Q, documents for other forms")
    get.add_argument("--years", type=int, help="only the last so many years")
    get.add_argument("--yes", action="store_true",
                     help=f"allow more than {MOST_AT_ONCE} filings at once")
    verify = commands.add_parser("verify", help="check saved files for damage")
    for command in (listing, inside, get, verify):
        add_data_option(command)
    options = parser.parse_args()
    run = dict(list=list_command, resources=resources_command, get=get_command,
               verify=verify_command)[options.command]
    finish(options, lambda: run(Coverage(options.data), options))


if __name__ == "__main__":
    main()
