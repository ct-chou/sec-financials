"""Step 1: save source files under raw/ and record them in raw/manifest.csv.

The only script that uses the network. Files already in the manifest are kept,
never overwritten, so saved inputs stay fixed.
"""
import csv
import gzip
import hashlib
import io
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RAW = ROOT / "raw"
MANIFEST = RAW / "manifest.csv"
FIELDS = ["saved_file", "url", "retrieved_at", "sha256", "saved_sha256", "filter"]
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{:010d}.json"
NOTES_URL = ("https://www.sec.gov/files/dera/data/"
             "financial-statement-notes-data-sets/{}_notes.zip")
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data"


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


def save_filing(filing, cik):
    """Save one filing's rendered statement pages and the files that verify them.

    Large files are stored gzipped; sha256 is always that of the SEC's original.
    """
    accession = filing["accession_number"]
    base = f"{ARCHIVE_URL}/{cik}/{accession.replace('-', '')}/"
    folder = filing_folder(filing)
    (RAW / folder).mkdir(parents=True, exist_ok=True)
    rows = []

    def save(name, compress=False):
        buffer = io.BytesIO()
        retrieved, sha = fetch(base + name, buffer)
        original = buffer.getvalue()
        stored = gzip.compress(original, mtime=0) if compress else original
        saved = f"{folder}/{name}" + (".gz" if compress else "")
        (RAW / saved).write_bytes(stored)
        rows.append(dict(saved_file=saved, url=base + name, retrieved_at=retrieved,
                         sha256=sha, saved_sha256=hashlib.sha256(stored).hexdigest(),
                         filter=""))
        time.sleep(0.15)
        return original

    save(f"{accession}-index-headers.html")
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
    for filing in read_csv(ROOT / "filings.csv"):
        if filing["statements"] and \
                f"{filing_folder(filing)}/FilingSummary.xml" not in have:
            rows += save_filing(filing, cik_of[filing["company"]])
    with ThreadPoolExecutor(2) as pool:
        for result in pool.map(lambda m: save_notes(m, ciks), large):
            rows += result
    rows.sort(key=lambda r: r["saved_file"])
    with open(MANIFEST, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, FIELDS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(f"{len(rows)} saved files in manifest")


if __name__ == "__main__":
    main()
