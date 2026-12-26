"""Step 1: save source files under raw/ and record them in raw/manifest.csv.

The only script that uses the network. Files already in the manifest are kept,
never overwritten, so saved inputs stay fixed.
"""
import csv
import gzip
import hashlib
import html
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RAW = ROOT / "raw"
MANIFEST = RAW / "manifest.csv"
FIELDS = ["saved_file", "url", "retrieved_at", "sha256", "saved_sha256", "filter"]
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{:010d}.json"
NOTES_URL = ("https://www.sec.gov/files/dera/data/"
             "financial-statement-notes-data-sets/{}_notes.zip")
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/"
INDEX_FORMS = ["10-K", "10-K/A", "10-Q", "10-Q/A", "8-K", "8-K/A", "ARS", "DEF 14A"]
INDEX_FIELDS = ["accessionNumber", "filingDate", "reportDate", "form", "items",
                "primaryDocument", "primaryDocDescription"]
STORE_LIMIT = 5_000_000  # bytes; larger PDFs are recorded but not kept


def read_csv(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def fetch(url, out):
    """fetch_once, retried when the server or connection fails (not when refused)."""
    for wait in (2, 4, 8, None):
        try:
            return fetch_once(url, out)
        except OSError as error:
            refused = isinstance(error, urllib.error.HTTPError) and error.code < 500
            if refused or wait is None:
                raise
            time.sleep(wait)
            out.seek(0)
            out.truncate()


def fetch_once(url, out):
    """Stream url into the file object out; return (retrieval time, sha256)."""
    agent = os.environ.get("SEC_USER_AGENT")
    if not agent:
        sys.exit("Set SEC_USER_AGENT to a name and contact email first.")
    request = urllib.request.Request(url, headers={"User-Agent": agent})
    digest = hashlib.sha256()
    retrieved = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with urllib.request.urlopen(request, timeout=120) as response:
        expected = response.headers.get("Content-Length")
        size = 0
        while chunk := response.read(1 << 20):
            digest.update(chunk)
            out.write(chunk)
            size += len(chunk)
    if expected and size != int(expected):
        raise IOError(f"{url}: got {size} of {expected} bytes")
    return retrieved, digest.hexdigest()


def save_file(url, name):
    buffer = io.BytesIO()
    retrieved, sha = fetch(url, buffer)
    (RAW / name).write_bytes(buffer.getvalue())
    return [dict(saved_file=name, url=url, retrieved_at=retrieved, sha256=sha,
                 saved_sha256=sha, filter="")]


def filing_folder(filing):
    """Where a filing's own files are kept, relative to raw/."""
    company = re.sub(r"[^a-z0-9]+", "-", filing["company"].lower()).strip("-")
    return f"{company}/{filing['accession_number']}"


def statement_pages(summary):
    """The reports that FilingSummary.xml (as bytes) lists as financial statements."""
    return [{child.tag: child.text or "" for child in report}
            for report in ET.fromstring(summary).iter("Report")
            if report.findtext("MenuCategory") == "Statements"]


def save_original(url, saved, compress=False):
    """Save one file; return (its bytes, its manifest row).

    Large text files are stored gzipped; sha256 is always that of the SEC's original.
    """
    buffer = io.BytesIO()
    retrieved, sha = fetch(url, buffer)
    original = buffer.getvalue()
    stored = gzip.compress(original, mtime=0) if compress else original
    if len(stored) > STORE_LIMIT:
        raise ValueError(f"{url} is too large to store")
    (RAW / saved).parent.mkdir(parents=True, exist_ok=True)
    (RAW / saved).write_bytes(stored)
    time.sleep(0.15)
    return original, manifest_row(saved, url, retrieved, sha, stored)


def manifest_row(saved, url, retrieved, sha, stored, note=""):
    return dict(saved_file=saved, url=url, retrieved_at=retrieved, sha256=sha,
                saved_sha256=hashlib.sha256(stored).hexdigest(), filter=note)


def save_pdf(url, saved):
    """Save a PDF and its text. A PDF over STORE_LIMIT is not kept, only its link,
    checksum and text."""
    buffer = io.BytesIO()
    retrieved, sha = fetch(url, buffer)
    original = buffer.getvalue()
    if not shutil.which("pdftotext"):
        sys.exit("PDF files need pdftotext (install poppler-utils).")
    version = subprocess.run(["pdftotext", "-v"], capture_output=True,
                             text=True).stderr.split("\n")[0]
    text = gzip.compress(subprocess.run(["pdftotext", "-enc", "UTF-8", "-", "-"],
                                        input=original, capture_output=True,
                                        check=True).stdout, mtime=0)
    (RAW / saved).parent.mkdir(parents=True, exist_ok=True)
    rows, note = [], f"text only, extracted by {version}"
    if len(original) <= STORE_LIMIT:
        (RAW / saved).write_bytes(original)
        rows.append(manifest_row(saved, url, retrieved, sha, original))
    else:
        note += f"; original of {len(original)} bytes not stored"
    (RAW / f"{saved}.txt.gz").write_bytes(text)
    return rows + [manifest_row(f"{saved}.txt.gz", url, retrieved, sha, text, note)]


def filing_url(filing, cik):
    return f"{ARCHIVE_URL}/{cik}/{filing['accession_number'].replace('-', '')}/"


def save_statements(filing, cik):
    """The rendered statement pages and the files that verify them."""
    base, folder = filing_url(filing, cik), filing_folder(filing)
    rows = []

    def save(name, compress=False):
        original, row = save_original(
            base + name, f"{folder}/{name}" + (".gz" if compress else ""), compress)
        rows.append(row)
        return original

    save(f"{filing['accession_number']}-index-headers.html")
    summary = save("FilingSummary.xml")
    main = next(f.text for f in ET.fromstring(summary).iter("File")
                if f.get("doctype") == filing["form_type"])
    stem = main.rsplit(".", 1)[0]
    for name in (main, f"{stem}_htm.xml", f"{stem}_pre.xml", f"{stem}_lab.xml",
                 f"{stem}_cal.xml"):
        save(name, compress=True)
    for page in statement_pages(summary):
        save(page["HtmlFileName"])
    return rows


def filing_documents(header):
    """[(type, file name, description)] from a saved -index-headers.html (bytes)."""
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
    return kind == filing["form_type"] or \
        kind.startswith("EX-") and not kind.startswith("EX-101")


def save_documents(filing, cik, have):
    """The filing itself and all its exhibits."""
    base, folder = filing_url(filing, cik), filing_folder(filing)
    header_name = f"{filing['accession_number']}-index-headers.html"
    rows = []
    if f"{folder}/{header_name}" in have:
        header = (RAW / folder / header_name).read_bytes()
    else:
        header, row = save_original(base + header_name, f"{folder}/{header_name}")
        rows.append(row)
    for kind, name, _ in filing_documents(header):
        saved = f"{folder}/{name}"
        if not is_readable(filing, kind) or \
                {f"{saved}.gz", f"{saved}.txt.gz"} & have:
            continue
        if name.lower().endswith(".pdf"):
            rows += save_pdf(base + name, saved)
        else:
            rows.append(save_original(base + name, f"{saved}.gz", compress=True)[1])
    return rows


def save_index(company, cik, since):
    """The SEC's list of a company's filings: INDEX_FORMS filed on or after since.

    Saved under today's date, so an older list is kept when it is refreshed.
    """
    rows, name, day = [], f"CIK{int(cik):010d}.json", datetime.now(timezone.utc).date()
    folder = filing_folder(dict(company=company, accession_number="index"))
    rule = f"filed on or after {since}; form in {{{', '.join(INDEX_FORMS)}}}"

    def save(name, table):
        out = io.StringIO()
        writer = csv.DictWriter(out, INDEX_FIELDS, lineterminator="\n")
        writer.writeheader()
        for values in zip(*(table[f] for f in INDEX_FIELDS)):
            entry = dict(zip(INDEX_FIELDS, values))
            if entry["form"] in INDEX_FORMS and entry["filingDate"] >= since:
                writer.writerow(entry)
        stored = out.getvalue().encode()
        saved = f"{folder}/{day}_{name.removesuffix('.json')}.csv"
        (RAW / saved).parent.mkdir(parents=True, exist_ok=True)
        (RAW / saved).write_bytes(stored)
        rows.append(manifest_row(saved, SUBMISSIONS_URL + name, retrieved, sha, stored,
                                 rule))

    buffer = io.BytesIO()
    retrieved, sha = fetch(SUBMISSIONS_URL + name, buffer)
    filings = json.loads(buffer.getvalue())["filings"]
    save(name, filings["recent"])
    for older in filings["files"]:
        if older["filingTo"] >= since:
            buffer = io.BytesIO()
            retrieved, sha = fetch(SUBMISSIONS_URL + older["name"], buffer)
            save(older["name"], json.loads(buffer.getvalue()))
            time.sleep(0.15)
    return rows


def read_index(company, manifest):
    """The newest saved filing list for a company, newest filing first."""
    folder = filing_folder(dict(company=company, accession_number="index")) + "/"
    names = [r["saved_file"] for r in manifest if r["saved_file"].startswith(folder)]
    newest = max((n.removeprefix(folder)[:10] for n in names), default="")
    entries = {}
    for name in names:
        if name.startswith(folder + newest):
            for e in read_csv(RAW / name):
                entries[e["accessionNumber"]] = e
    return sorted(entries.values(), reverse=True,
                  key=lambda e: (e["filingDate"], e["accessionNumber"]))


def days_after(day, days):
    return (date.fromisoformat(day) + timedelta(days=days)).isoformat()


def related_filings(filing, index):
    """Filings that belong with a 10-K or 10-Q, found by form and date alone:
    [(role, matching filings)]. An empty list means none was found."""
    end = filing["period_end"]
    wanted = [("earnings release", "8-K", days_after(end, 1), days_after(end, 60))]
    if filing["form_type"] == "10-K":
        wanted.append(("annual report", "ARS", days_after(end, 1), days_after(end, 210)))
    return [(role, [dict(company=filing["company"], form_type=form,
                         accession_number=e["accessionNumber"],
                         filing_date=e["filingDate"], period_end=end)
                    for e in index if e["form"] == form
                    and first <= e["filingDate"] <= last
                    and (form != "8-K" or "2.02" in e["items"].split(","))])
            for role, form, first, last in wanted]


def filter_table(archive, table, out, keep):
    """Copy the header and the rows where keep(row dict) is true, byte for byte."""
    member = next(n for n in archive.namelist() if n.split("/")[-1] == f"{table}.tsv")
    digest = hashlib.sha256()
    kept = []
    with archive.open(member) as source, open(out, "wb") as target:
        header = source.readline()
        names = header.decode("utf-8").rstrip("\r\n").split("\t")
        target.write(header)
        digest.update(header)
        for line in source:
            row = dict(zip(names, line.decode("utf-8").rstrip("\r\n").split("\t")))
            if keep(row):
                target.write(line)
                digest.update(line)
                kept.append(row)
    return kept, digest.hexdigest()


def save_notes(month, ciks):
    """Download one monthly Notes file; keep only the covered companies' rows."""
    url = NOTES_URL.format(month)
    rule = "cik in {" + ", ".join(str(c) for c in ciks) + "}"
    with tempfile.TemporaryFile() as temp:
        retrieved, sha = fetch(url, temp)
        with zipfile.ZipFile(temp) as archive:
            wanted = {str(c) for c in ciks}
            shas = {}
            subs, shas["sub"] = filter_table(
                archive, "sub", RAW / f"notes_{month}_sub.tsv",
                lambda r: r["cik"] in wanted)
            accessions = {r["adsh"] for r in subs}
            nums, shas["num"] = filter_table(
                archive, "num", RAW / f"notes_{month}_num.tsv",
                lambda r: r["adsh"] in accessions)
            hashes = {r["dimh"] for r in nums}
            _, shas["dim"] = filter_table(
                archive, "dim", RAW / f"notes_{month}_dim.tsv",
                lambda r: r["dimhash"] in hashes)
    return [dict(saved_file=f"notes_{month}_{t}.tsv", url=url, retrieved_at=retrieved,
                 sha256=sha, saved_sha256=s, filter=rule) for t, s in shas.items()]


def main():
    RAW.mkdir(exist_ok=True)
    companies = read_csv(ROOT / "companies.csv")
    rows = read_csv(MANIFEST) if MANIFEST.exists() else []
    have = {r["saved_file"] for r in rows}
    ciks = sorted((int(c["cik"]) for c in companies), reverse=True)
    small, large = [], []
    for cik in ciks:
        name = f"companyfacts_{cik}.json"
        if name not in have:
            small.append((FACTS_URL.format(cik), name))
    for split in read_csv(ROOT / "splits.csv"):
        name = "split_" + split["source"].rsplit("/", 1)[-1]
        if name not in have:
            small.append((split["source"], name))
    for month in sorted({f["notes_file"] for f in read_csv(ROOT / "filings.csv")} - {""}):
        if f"notes_{month}_num.tsv" not in have:
            large.append(month)
    for url, name in small:
        rows += save_file(url, name)
        time.sleep(0.2)
    cik_of = {c["company"]: c["cik"] for c in companies}
    covered = [f for f in read_csv(ROOT / "filings.csv") if f["statements"]]
    for filing in covered:
        if f"{filing_folder(filing)}/FilingSummary.xml" not in have:
            rows += save_statements(filing, cik_of[filing["company"]])
    wanted = covered + read_csv(ROOT / "extra_documents.csv")
    for company, cik in cik_of.items():
        ends = [f["period_end"] for f in covered if f["company"] == company]
        if ends and ("--refresh-index" in sys.argv or not read_index(company, rows)):
            rows += save_index(company, cik, min(ends))
        index = read_index(company, rows)
        for filing in covered:
            if filing["company"] == company:
                for _, found in related_filings(filing, index):
                    wanted += found
    for filing in wanted:
        have = {r["saved_file"] for r in rows}
        rows += save_documents(filing, cik_of[filing["company"]], have)
    with ThreadPoolExecutor(2) as pool:
        for result in pool.map(lambda m: save_notes(m, ciks), large):
            rows += result
    rows = sorted({r["saved_file"]: r for r in rows}.values(),
                  key=lambda r: r["saved_file"])
    with open(MANIFEST, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, FIELDS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(f"{len(rows)} saved files in manifest")


if __name__ == "__main__":
    main()
