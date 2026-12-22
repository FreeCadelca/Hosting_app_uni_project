"""Offline-format test: real Fluent Bit, isolated synthetic CRI input and stdout."""

import json
from pathlib import Path
import secrets
from cluster import apply, container, k, mount, obj, podspec, until, verify, running


def validate():
    verify()
    files = {
        p.name: p.read_text()
        for p in Path("monitoring").glob("*")
        if p.name in ("fluent-bit.conf", "parsers.conf", "safe.lua")
    }
    source = files["fluent-bit.conf"]
    files["test.conf"] = (
        source.split("[OUTPUT]")[0]
        + """[OUTPUT]
    Name stdout
    Match hosting
    Format json_lines
"""
    )
    files["edge-test_hosting_edge-abcdef.log"] = (
        '2026-12-19T15:00:00.123456789Z stdout F {"request_id":"test","event":"waf_rate","status":429,"password":"DROP_THIS"}\n'
    )
    name = "collector-" + secrets.token_hex(3)
    apply(obj("ConfigMap", name, data=files))

    def agent(name, args):
        return container(
            name, "fluent/fluent-bit:4.0.9", {"HEC_TOKEN": "test-only"}, args=args
        )

    spec = podspec(agent("collector", ["-c", "/cfg/test.conf"]))
    spec["restartPolicy"] = "Never"
    spec["activeDeadlineSeconds"] = 360
    spec["terminationGracePeriodSeconds"] = 2
    mount(spec, name, "/cfg")
    mount(spec, "lab-ca", "/ca")
    mount(spec, name, "/var/log/containers")
    spec["volumes"].append(dict(name="buffer", emptyDir={}))
    paths = spec["containers"][0]["volumeMounts"]
    paths.append(dict(name="buffer", mountPath="/buffer"))
    spec["initContainers"] = [
        agent("validate", ["--dry-run", "-c", "/cfg/fluent-bit.conf"])
        | dict(volumeMounts=paths)
    ]
    try:
        apply(obj("Pod", name, spec=spec))
        until(lambda: running(name) in ("Running", "Failed"), 340)
        print(k("logs", name, "-c", "validate")[-350:])

        def log():
            return k("logs", name, "-c", "collector")

        until(lambda: '"waf_rate"' in log() or running(name) == "Failed", 20)
        output = log()
        print(output[-550:].replace("DROP_THIS", "[fixture]"))
        entries = [
            json.loads(line) for line in output.splitlines() if line.startswith("{")
        ]
        if (
            not any(
                r.get("component") == "edge"
                and r.get("pod") == "edge-test"
                and r.get("event") == "waf_rate"
                and r.get("status") == 429
                for r in entries
            )
            or "DROP_THIS" in output
        ):
            raise RuntimeError("CRI or Lua filter error")
        print("PASS Fluent Bit dry run + CRI and redaction fixture. No HEC delivery.")
    finally:
        k("delete", "pod", name, "--wait=false", "--ignore-not-found")
        k("delete", "configmap", name, "--ignore-not-found")


if __name__ == "__main__":
    validate()
