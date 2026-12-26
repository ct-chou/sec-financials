"""Compare output/observations.csv with answer_key.csv. Reads both, changes neither."""
import csv
import sys
from collections import Counter
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent
# Printed as negative in the filings, stored as positive by the SEC.
SIGN_REVERSED = {"purchases_of_property_and_equipment"}


def read_csv(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def find(observations, key):
    """The single reported observation for an answer key row."""
    hits = [o for o in observations if o["source"] != "derived"
            and all(o[f] == key[f] for f in ("cik", "metric", "accession_number",
                                             "period_start", "period_end"))
            and bool(o["segments"]) == bool(key["segment"])]
    return hits[0] if len(hits) == 1 else None


def problem(observation, key):
    """'' when the observation agrees with the answer key, else what differs."""
    if observation is None:
        return "no single matching observation"
    for field in ("unit", "form_type", "filing_date"):
        if observation[field] != key[field]:
            return f"{field}: got {observation[field]}, key {key[field]}"
    status = observation["check_status"]
    if key["status"] == "not_reported":
        return "" if status == "not_reported" else f"got {status}, key not_reported"
    if not observation["value"]:
        return f"got no value ({status}), key {key['value']}"
    value = Decimal(observation["value"])
    if key["metric"] in SIGN_REVERSED:
        value = -value
    if value != Decimal(key["value"]):
        return f"got {value:f}, key {key['value']}"
    return ""


def main():
    observations = read_csv(ROOT / "output" / "observations.csv")
    statuses, failures = Counter(), 0
    keys = read_csv(ROOT / "answer_key.csv")
    for key in keys:
        observation = find(observations, key)
        statuses[observation["check_status"] if observation else "missing"] += 1
        if text := problem(observation, key):
            failures += 1
            print(f"DISAGREES {key['company']} {key['metric']} {key['segment']} "
                  f"{key['period_end']} filing {key['accession_number']}: {text}")
    print(f"{len(keys) - failures} of {len(keys)} answer key rows agree")
    print("  " + ", ".join(f"{s}: {statuses[s]}" for s in
                           ("passed", "flagged", "missing", "not_reported")))
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
