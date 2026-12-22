"""Recheck one uninterrupted hour from a saved probe log, without a cluster."""

import argparse
import json
import math
from pathlib import Path


def verify_hour(rows, summary):
    if (
        len(rows) != 360
        or summary["samples"] != 360
        or not math.isfinite(summary["seconds"])
        or summary["seconds"] < 3600
    ):
        raise ValueError("An hour requires 360 probes and 3600 seconds")
    previous = 0
    for i, row in enumerate(rows, 1):
        if row["sample"] != i or row["ok"] - previous not in (0, 1):
            raise ValueError(f"Missing probe or inconsistent counter at {i}")
        # elapsed is the time of the response, measured from the first scheduled request.
        if not (i - 1) * 10 <= row["elapsed"] < i * 10:
            raise ValueError(
                f"Probe {i} outside its ten-second interval. Review timing."
            )
        previous = row["ok"]
    if previous != summary["ok"] or previous < 357:
        raise ValueError(f"SLO failed or inconsistent: {previous}/360")
    print(f"PASS SLO: {previous}/360 ({previous / 360:.2%}), {summary['seconds']} s")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    try:
        records = [
            json.loads(line)
            for line in parser.parse_args().file.read_text().splitlines()
        ]
        verify_hour(records[:-1], records[-1])
    except (ValueError, KeyError, TypeError, IndexError) as error:
        raise SystemExit(f"Cannot confirm SLO: {error}")
