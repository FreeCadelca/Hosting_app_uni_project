"""Test the Fluent Bit output with a local HTTPS receiver, without running Splunk."""

import argparse
import json
from pathlib import Path
import secrets
from cluster import apply, container, get, k, lock, mount, obj, podspec, until, verify
from monitoring import host


def validate(include_load):
    verify()
    name = "transport-" + secrets.token_hex(4)
    expected = {
        p["metadata"]["name"] + "/" + c["name"]
        for p in get("pod")["items"]
        if p["status"]["phase"] == "Running"
        and p["metadata"]["labels"].get("app") != "client"
        for c in p["spec"]["containers"]
    }
    if include_load:
        jobs = {
            p["metadata"]["name"] + "/k6"
            for p in get("pod", "-l", "app=k6")["items"]
            if p["status"]["phase"] == "Succeeded"
        }
        if len(jobs) < 2:
            raise RuntimeError(
                "Run check.py load first. Both completed k6 pods must still exist."
            )
        expected.update(jobs)
    files = {
        f: Path("monitoring", f).read_text()
        for f in ["fluent-bit.conf", "parsers.conf", "safe.lua"]
    }
    # Avoid reading messages from this temporary receiver back into itself.
    files["fluent-bit.conf"] = files["fluent-bit.conf"].replace(
        "    Path_Key filename",
        f"    Exclude_Path /var/log/containers/{name}_hosting_*.log\n    Path_Key filename",
    )
    files["hec_receiver.py"] = Path("tests/hec_receiver.py").read_text()
    image = get("deploy", "auth")["spec"]["template"]["spec"]["containers"][0]["image"]
    fluent = container(
        "sender",
        "fluent/fluent-bit:4.0.9",
        {"HEC_TOKEN": "test-only"},
        args=["-c", "/cfg/fluent-bit.conf"],
    )
    receiver = container("receiver", image, command=["python", "/test/hec_receiver.py"])
    spec = podspec(fluent, receiver)
    spec.update(
        restartPolicy="Never",
        activeDeadlineSeconds=150,
        terminationGracePeriodSeconds=2,
        hostAliases=[dict(ip="127.0.0.1", hostnames=["splunk"])],
    )
    mount(spec, name, "/cfg")
    mount(spec, "lab-ca", "/ca")
    for folder in ("pods", "containers"):
        path = "/var/log/" + folder
        host(spec, folder, path, path)
    spec["volumes"].append(dict(name="buffer", emptyDir={}))
    fluent["volumeMounts"].append(dict(name="buffer", mountPath="/buffer"))
    mount(spec, name, "/test", index=1)
    mount(spec, "splunk-tls", "/tls", "secret", index=1)
    apply(obj("ConfigMap", name, data=files))
    seen = set()

    def report():
        logs = k("logs", name, "-c", "receiver", check=False, quiet=True)
        if "REJECT" in logs:
            raise ValueError(
                [line for line in logs.splitlines() if line.startswith("REJECT")][:2]
            )
        if logs:
            data = json.loads(logs.splitlines()[-1])
            seen.update(data["sources"])
            if expected <= seen and (not include_load or jobs <= set(data["k6"])):
                return data

    try:
        pod = obj("Pod", name, spec=spec)
        pod["metadata"]["labels"] = {"app": "client", "tier": "client"}
        apply(pod)
        data = until(report, 70)
        print(data["tls"], "edge", data["edge"], "k6 requests", data["k6"])
        for src in sorted(expected):
            print(src, data["sources"][src])
        print(
            "PASS",
            len(expected),
            "sources. Local HEC fixture only, no Splunk indexing.",
        )
    finally:
        if expected - seen:
            print("Missing sources", sorted(expected - seen))
        k("delete", "pod", name, "--ignore-not-found")
        k("delete", "configmap", name, "--ignore-not-found")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--k6", action="store_true", help="Require both recent k6 summaries"
    )
    args = parser.parse_args()
    with lock():
        validate(args.k6)
