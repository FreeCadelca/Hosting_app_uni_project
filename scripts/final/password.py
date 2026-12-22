"""Show one local training credential on a terminal. Do not pipe this into test logs."""
import argparse
import sys
from cluster import creds

parser = argparse.ArgumentParser()
parser.add_argument("service", choices=["admin", "grafana", "prometheus", "splunk"])
name = parser.parse_args().service
if not sys.stdout.isatty():
    raise SystemExit("Use a private terminal, not a pipe or a file")
values = creds()
if name == "admin":
    print(values["admin"])
elif name == "splunk":
    print("H1!" + values["panel"])
else:
    print(values["panel"])
