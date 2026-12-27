"""Download a company's SEC filings, when and as asked.

    python3 download.py add NKE --years 10       start covering a company
    python3 download.py update [NKE ...]         fetch only what is new
    python3 download.py get NKE ACCESSION ...    fetch particular filings

Add --data FOLDER to choose where files are kept, or set SEC_DATA_DIR. The default is
a folder named data here. The only script that uses the network. In that folder:

    companies.csv      the companies covered
    filings.csv        their filings, downloaded or not
    raw/               original files, as filed
    raw/manifest.csv   each file's link, time and checksum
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
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/"
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
COMPANY_FIELDS = ["ticker", "cik", "name", "since", "checked"]
FILING_FIELDS = ["ticker", "cik", "form", "filing_date", "period_end", "items",
                 "accession_number", "downloaded", "url"]
MANIFEST_FIELDS = ["saved_file", "url", "retrieved_at", "sha256", "saved_sha256"]
PERIODIC = ("10-K", "10-KT", "10-Q", "10-QT")
PACKAGE = {**dict.fromkeys(PERIODIC, "periodic report"),
           "ARS": "annual report", "DEF 14A": "proxy statement"}
LISTED = {*PACKAGE, "8-K"}  # forms in filings.csv, with their amendments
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
        """True if a filing was downloaded and all its files are still there."""
        names = self.folders.get(filing_folder(filing), [])
        return bool(names) and all((self.raw / n).exists() for n in names)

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


def statement_pages(summary):
    """The reports that FilingSummary.xml (as bytes) lists as financial statements."""
    return [{child.tag: child.text or "" for child in report}
            for report in ET.fromstring(summary).iter("Report")
            if report.findtext("MenuCategory") == "Statements"]


def download_filing(archive, filing):
    """Save a filing's documents and, for a 10-K or 10-Q, its statement pages and the
    XBRL data behind them. Large data files are gzipped."""
    folder, rows = filing_folder(filing), []

    def save(name, compress=False):
        url = filing_url(filing) + name
        original, retrieved = fetch(url)
        stored = gzip.compress(original, mtime=0) if compress else original
        saved = f"{folder}/{name}" + (".gz" if compress else "")
        path = archive.raw / saved
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(stored)
        rows.append(dict(saved_file=saved, url=url, retrieved_at=retrieved,
                         sha256=hashlib.sha256(original).hexdigest(),
                         saved_sha256=hashlib.sha256(stored).hexdigest()))
        return original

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
                period_end=day(found.get("PERIOD", "")), items="")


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


def list_filings(ticker, cik, since):
    """(company name, the SEC's list of LISTED forms filed on or after since)"""
    entries = []

    def keep(table):
        for form, filed, end, items, accession, main in zip(*(table[f] for f in (
                "form", "filingDate", "reportDate", "items", "accessionNumber",
                "primaryDocument"))):
            if base_form(form) in LISTED and filed >= since:
                entry = dict(ticker=ticker, cik=str(cik), form=form, filing_date=filed,
                             period_end=end, items=items, accession_number=accession)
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
        """Add the SEC's list of filings from since onwards."""
        company = self.companies[ticker]
        today = datetime.now(timezone.utc).date().isoformat()
        company["name"], entries = list_filings(ticker, company["cik"], since)
        for entry in entries:
            self.filings[entry["accession_number"]] = entry
        company["checked"] = today
        self.save()

    def download(self, filings):
        """Download those not already held; return the ones that failed."""
        wanted = [f for f in filings if not self.archive.has(f)]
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

    def package(self, ticker):
        """The standard package, oldest first."""
        since = self.companies[ticker]["since"]
        return sorted((f for f in self.filings.values() if f["ticker"] == ticker
                       and f["filing_date"] >= since and role(f)),
                      key=lambda f: (f["filing_date"], f["accession_number"]))


def years_ago(years):
    today = datetime.now(timezone.utc).date()
    day = min(today.day, 28)
    return today.replace(year=today.year - years, day=day).isoformat()


def main():
    parser = argparse.ArgumentParser(description="Download a company's SEC filings.")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add", help="start covering a company")
    add.add_argument("ticker", help="ticker or CIK number")
    add.add_argument("--years", type=int, default=10, help="how far back (default 10)")
    update = commands.add_parser("update", help="fetch only what is new")
    update.add_argument("tickers", nargs="*", metavar="ticker", help="default: all")
    get = commands.add_parser("get", help="fetch particular filings")
    get.add_argument("ticker")
    get.add_argument("accessions", nargs="+", metavar="accession")
    for command in (add, update, get):
        add_data_option(command)
    options = parser.parse_args()

    coverage = Coverage(options.data)
    companies = coverage.companies

    def covered(name):
        if name.upper() not in companies:
            sys.exit(f"{name} is not covered yet; use add first.")
        return name.upper()

    if options.command == "add":
        ticker, cik = find_company(options.ticker)
        since = years_ago(options.years)
        for c in companies.values():
            if c["cik"] == str(cik):
                ticker = c["ticker"]  # the same company, perhaps by another ticker
        company = companies.setdefault(ticker, dict(
            ticker=ticker, cik=str(cik), name="", since=since, checked=""))
        company["since"] = min(company["since"], since)
        coverage.refresh(ticker, company["since"])
        tickers = [ticker]
    elif options.command == "update":
        tickers = [covered(t) for t in options.tickers] or sorted(companies)
        for ticker in tickers:
            coverage.refresh(ticker, companies[ticker]["checked"])
    if options.command == "get":
        ticker = covered(options.ticker)
        wanted = [coverage.filings.get(a) or dict(
            ticker=ticker, cik=companies[ticker]["cik"], accession_number=a)
            for a in options.accessions]
        for f in wanted:
            f.setdefault("filing_date", "")
        failed = coverage.download(wanted)
        for f in wanted:
            if f not in failed:
                f.setdefault("url", filing_url(f))
                coverage.filings[f["accession_number"]] = f
    else:
        failed = []
        for ticker in tickers:
            print(f"{ticker}: {companies[ticker]['name']}")
            failed += coverage.download(coverage.package(ticker))
    coverage.save()
    if options.command != "get":
        for ticker in tickers:
            mine = [f for f in coverage.filings.values() if f["ticker"] == ticker]
            held = Counter(role(f) or "other" for f in mine if f["downloaded"])
            print(f"{ticker} holds " + (", ".join(
                f"{n} {kind}{'s' if n > 1 else ''}" for kind, n in sorted(held.items()))
                or "nothing") + f"; {sum(not f['downloaded'] for f in mine)} other "
                "filings are listed in filings.csv")
    if failed:
        sys.exit(f"{len(failed)} filings were not downloaded; run the command again.")


if __name__ == "__main__":
    main()
