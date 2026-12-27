"""See what a company has filed with the SEC, then download what you choose.

    python3 download.py list ABC XYZ --years 10          what is available
    python3 download.py list ABC --types 8-K             each filing of a type
    python3 download.py get ABC XYZ --types 10-K 10-Q    download types from the list
    python3 download.py get ABC --numbers ACCESSION      download particular filings
    python3 download.py get ABC --numbers ACCESSION --files R3.htm
                                                         more files of a held filing
    python3 download.py verify                           check the files for damage

list downloads no filings, and get never downloads one twice.
Add --data FOLDER to choose where files are kept, or set SEC_DATA_DIR. The default is
a folder named data here. The only script that uses the network. In that folder:

    companies.csv      the companies listed so far
    filings.csv        every filing they made, downloaded or not
    raw/               original files, as filed
    raw/manifest.csv   each file's link, time and checksum
    raw/replaced.csv   copies that were damaged or differed, and where they are kept
    raw/added.csv      files fetched after their filing, with get --files
"""
import argparse
import csv
import gzip
import hashlib
import html
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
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
ADDED_FIELDS = ["retrieved_at", "saved_file"]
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
MOST_AT_ONCE = 200  # filings that get downloads without --yes
try:
    NEW_YORK = ZoneInfo("America/New_York")
except ZoneInfoNotFoundError:  # Windows without the tzdata package
    NEW_YORK = timezone.utc
MIN_GAP = 0.2  # seconds between requests; the SEC allows 10 a second
_last_request = 0.0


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
        sys.exit("Set SEC_USER_AGENT to a name and contact email first.")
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

    def has(self, filing):
        """True if a filing was downloaded and all its files are still there. Does not
        read them; see problems."""
        names = self.folders.get(filing_folder(filing), [])
        return bool(names) and all((self.raw / n).exists() for n in names)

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

    def intact(self, filing):
        """True if a filing was downloaded and every file is as it was saved."""
        names = self.folders.get(filing_folder(filing), [])
        found = self.problems(names)
        for name, problem in found:
            print(f"  {problem}: {name}")
        return bool(names) and not found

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

    def record(self, folder, rows):
        """Add one filing's files to the manifest, once all of them are saved."""
        for row in rows:
            old = self.entries.get(row["saved_file"])
            if old and old["sha256"] != row["sha256"]:
                print(f"  note: {row['saved_file']} differs from the copy downloaded on "
                      f"{old['retrieved_at'][:10]}")
            self.entries[row["saved_file"]] = row
        self.folders[folder] = [n for n in self.entries if n.startswith(folder + "/")]
        write_csv(self.raw / "manifest.csv", MANIFEST_FIELDS,
                  [self.entries[n] for n in sorted(self.entries)])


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


def download_filing(archive, filing, only=()):
    """Save a filing's documents and, for a 10-K or 10-Q, its statement pages and the
    XBRL data behind them. Large data files are gzipped. Or save only the files named."""
    folder, rows = filing_folder(filing), []

    def save(name, compress=False):
        url = filing_url(filing) + name
        original, retrieved = fetch(url)
        stored = gzip.compress(original, mtime=0) if compress else original
        saved = f"{folder}/{name}" + (".gz" if compress else "")
        archive.store(saved, stored)
        rows.append(dict(saved_file=saved, url=url, retrieved_at=retrieved,
                         sha256=hashlib.sha256(original).hexdigest(),
                         saved_sha256=hashlib.sha256(stored).hexdigest()))
        return original

    if only:
        data = data_files(filing_documents(archive.read(
            f"{folder}/{header_name(filing)}"))).values()
        for name in only:
            save(name, compress=name in data)
        new = [r for r in rows if r["saved_file"] not in archive.entries]
        archive.record(folder, rows)
        log = archive.raw / "added.csv"
        write_csv(log, ADDED_FIELDS, (read_csv(log) if log.exists() else []) + [
            {k: r[k] for k in ADDED_FIELDS} for r in new])
        return len(rows)
    header = save(header_name(filing))
    if "form" not in filing:  # one that is not in the SEC's list we hold
        filing.update(read_header(header))
    documents = filing_documents(header)
    for kind, name, _ in documents:
        if is_readable(filing, kind):
            save(name)
    if base_form(filing["form"]) in PERIODIC and \
            any(name == "FilingSummary.xml" for _, name, _ in documents):
        pages = statement_pages(save("FilingSummary.xml"))
        for page in pages:
            save(page["HtmlFileName"])
        if pages:
            for name in data_files(documents).values():
                save(name, compress=True)
    archive.record(folder, rows)
    return len(rows)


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
    sys.exit(f"The SEC lists no company with the ticker {name}. Its CIK number also works.")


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
            f["downloaded"] = "yes" if self.archive.has(f) else ""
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

    def download(self, filings, wanted):
        """Download the wanted ones of these filings; return the ones that failed."""
        print(f"{len(filings) - len(wanted)} already downloaded, {len(wanted)} to download")
        failed = []
        for i, f in enumerate(wanted, 1):
            label = f"{f['ticker']} {f['accession_number']}"
            try:
                count = download_filing(self.archive, f)
                print(f"[{i}/{len(wanted)}] {label} {f['form']} filed "
                      f"{f['filing_date']}: {count} files", flush=True)
            except (OSError, ValueError, KeyError, ET.ParseError) as error:
                failed.append(f)
                print(f"[{i}/{len(wanted)}] {label} FAILED: {error}", flush=True)
                if getattr(error, "code", None) in (403, 429):
                    print("The SEC is refusing requests; try again later.")
                    failed += wanted[i:]
                    break
        return failed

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
    print(f"  {'TYPE':14}{'FILINGS':>8}{'AMENDED':>9}{'NEW':>8}{'HELD':>7}  "
          f"{'LATEST':12}WHAT IT IS")
    for name, description, found in rows:
        if found:
            print(f"  {name:14}{len(found):8}"
                  f"{sum(f['form'].endswith('/A') for f in found):9}"
                  f"{sum(f['accession_number'] in new for f in found):8}"
                  f"{sum(bool(f['downloaded']) for f in found):7}  "
                  f"{found[-1]['filing_date']:12}{description}".rstrip())


def list_command(coverage, options):
    companies = coverage.companies
    found = [(n.upper(), companies[n.upper()]["cik"]) if n.upper() in companies
             else find_company(n) for n in options.tickers] or \
        [(t, companies[t]["cik"]) for t in sorted(companies)]
    if not found:
        sys.exit("Name one or more companies.")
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
        print(f"\n{ticker}: {company['name']}, {len(filings)} filings since {start}")
        if not options.types:
            show_types(filings, new)
            continue
        for f in reversed(filings):
            print(f"  {f['accession_number']}  {f['form']:10} filed {f['filing_date']}"
                  + (f"  accepted {f['accepted']}" if f.get("accepted") else "")
                  + (f"  period {f['period_end']}" if f["period_end"] else "")
                  + (f"  items {f['items']}" if f["items"] else "")
                  + ("  held" if f["downloaded"] else "") + f"\n    {f['url']}")
    print(f"\nEvery filing, with its link: {coverage.data / 'filings.csv'}")


def get_command(coverage, options):
    if not options.types and not options.numbers:
        sys.exit("Say what to download, with --types or --numbers.")
    tickers = [t.upper() for t in options.tickers]
    for ticker in tickers:
        if ticker not in coverage.companies:
            sys.exit(f"{ticker} has not been listed yet; use list first.")
    if options.files and (options.types or len(options.numbers) != 1):
        sys.exit("Use --files with one filing, given by --numbers.")
    if options.numbers and len(tickers) > 1:
        sys.exit("Use --numbers with one company at a time.")
    wanted, since = [], years_ago(options.years) if options.years else ""
    for ticker in tickers:
        for kind in options.types:
            if not coverage.select(ticker, [kind], since):
                print(f"{ticker}: no filings of type {kind} in the list")
        if options.types:
            wanted += coverage.select(ticker, options.types, since)
    for number in options.numbers:
        filing = coverage.filings.get(number) or dict(
            ticker=tickers[0], cik=coverage.companies[tickers[0]]["cik"],
            accession_number=number, filing_date="")
        if filing["ticker"] != tickers[0]:
            sys.exit(f"{number} is a {filing['ticker']} filing.")
        if filing not in wanted:
            wanted.append(filing)
    if options.files:
        return get_files(coverage, wanted, options.files)
    if not wanted:
        sys.exit("Nothing to download.")
    needed = [f for f in wanted if not coverage.archive.intact(f)]
    count = len(needed)
    if count > MOST_AT_ONCE and not options.yes:
        sys.exit(f"That is {count:,} filings to download, more than {MOST_AT_ONCE}. "
                 "Nothing was downloaded. Ask for less, or add --yes to go ahead.")
    failed = coverage.download(wanted, needed)
    for f in wanted:
        if f not in failed:
            f.setdefault("url", filing_url(f))
            coverage.filings[f["accession_number"]] = f
    coverage.save()
    if failed:
        sys.exit(f"{len(failed)} filings were not downloaded; run the command again.")
    print(f"Files are in {coverage.archive.raw}")


def get_files(coverage, wanted, names):
    """Fetch particular files of a filing already held, and nothing else."""
    archive, filing = coverage.archive, wanted[0]
    if not archive.has(filing):
        sys.exit("Download the filing itself first.")
    folder = filing_folder(filing)
    listed = {n for _, n, _ in filing_documents(archive.read(
        f"{folder}/{header_name(filing)}"))} | {header_name(filing)}
    if unknown := [n for n in names if n not in listed]:
        sys.exit(f"The filing has no file named {', '.join(unknown)}.")
    needed = [n for n in dict.fromkeys(names) if not archive.find(f"{folder}/{n}")
              or archive.problems([archive.find(f"{folder}/{n}")["saved_file"]])]
    try:
        count = download_filing(archive, filing, needed) if needed else 0
    except (OSError, ValueError) as error:
        sys.exit(f"Not downloaded: {error}")
    print(f"{len(names) - count} already downloaded, {count} downloaded to "
          f"{archive.raw / folder}")


def verify_command(coverage, options):
    """Check every saved file against the manifest. Changes nothing."""
    archive = coverage.archive
    names = sorted(archive.entries)
    found = archive.problems(names)
    for name, problem in found:
        print(f"{problem}: {name}")
    print(f"{len(names)} files in the manifest, {len(names) - len(found)} as they were "
          f"saved, {len(found)} damaged or missing")
    if found:
        sys.exit("Run get again for these filings. Damaged copies are kept aside.")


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
    get = commands.add_parser("get", help="download filings from the list")
    get.add_argument("tickers", nargs="+", metavar="company")
    get.add_argument("--types", nargs="+", default=[], metavar="TYPE", help=types)
    get.add_argument("--numbers", nargs="+", default=[], metavar="ACCESSION",
                     help="particular filings, by accession number")
    get.add_argument("--files", nargs="+", default=[], metavar="FILE",
                     help="only these files of one filing already held, such as R3.htm")
    get.add_argument("--years", type=int, help="only the last so many years")
    get.add_argument("--yes", action="store_true",
                     help=f"allow more than {MOST_AT_ONCE} filings at once")
    verify = commands.add_parser("verify", help="check saved files for damage")
    for command in (listing, get, verify):
        add_data_option(command)
    options = parser.parse_args()
    run = dict(list=list_command, get=get_command, verify=verify_command)
    run[options.command](Coverage(options.data), options)


if __name__ == "__main__":
    main()
