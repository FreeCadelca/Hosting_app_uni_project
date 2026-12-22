"""One Splunk Enterprise instance. Owner consent checked before any deployment."""

import csv
import io
import json
import os
import time
from pathlib import Path
from cluster import (
    STATE,
    apply,
    config,
    container,
    creds,
    deploy,
    get,
    k,
    mount,
    obj,
    podspec,
    service,
    until,
    volume,
    verify,
)
from data import secret
from monitoring import host


def splunk_spec():
    spec = podspec(
        container(
            "splunk",
            "splunk/splunk:10.0.2",
            env=dict(
                SPLUNK_START_ARGS="--accept-license",
                SPLUNK_GENERAL_TERMS="--accept-sgt-current-at-splunk-com",
                SPLUNK_HOME="/opt/splunk",
                SPLUNK_ROLE="splunk_standalone",
            ),
            envFrom=[dict(secretRef=dict(name="splunk"))],
            resources=dict(requests=dict(cpu="500m", memory="2Gi")),
            readinessProbe=dict(tcpSocket=dict(port=8000), periodSeconds=10),
        )
    )
    spec.update(enableServiceLinks=False, securityContext=dict(fsGroup=41812))
    for folder in ("etc", "var"):
        name = "splunk-" + folder
        mount(spec, name, "/opt/splunk/" + folder, "persistentVolumeClaim")
    mount(spec, "splunk-tls", "/hosting-tls", "secret")
    mount(spec, "splunk-settings", "/hosting-settings", "secret")
    return spec


def fluent_daemon():
    spec = podspec(
        container(
            "fluent",
            "fluent/fluent-bit:4.0.9",
            args=["-c", "/cfg/fluent-bit.conf"],
            envFrom=[dict(secretRef=dict(name="hec"))],
            resources=dict(requests=dict(memory="60Mi", cpu="30m")),
        )
    )
    mount(spec, "fluent", "/cfg")
    mount(spec, "lab-ca", "/ca")
    for folder in ["pods", "containers"]:
        path = "/var/log/" + folder
        host(spec, folder, path, path)
    mount(spec, "fluent", "/buffer", "persistentVolumeClaim")
    labels = dict(app="fluent", tier="monitoring")
    return obj(
        "DaemonSet",
        "fluent",
        spec=dict(
            selector=dict(matchLabels=labels),
            template=dict(metadata=dict(labels=labels), spec=spec),
        ),
    )


def validate():
    # Server-side dry run. No image is started and no license is accepted.
    verify()
    pod = obj("Pod", "splunk-check", spec=splunk_spec())
    for resource in [pod, fluent_daemon()]:
        print(
            k(
                "apply",
                "--server-side",
                "--dry-run=server",
                "--field-manager=hosting",
                "-f",
                "-",
                data=json.dumps(resource),
            )
        )


def install():
    if os.getenv("SPLUNK_ACCEPT_LICENSE") != "yes":
        raise RuntimeError("Splunk terms not accepted")
    values = creds()
    secret("splunk", dict(SPLUNK_PASSWORD="H1!" + values["panel"]))
    secret("hec", dict(HEC_TOKEN=values["hec"]))
    settings = {
        path.name: path.read_text().replace("HEC_TOKEN", values["hec"])
        for path in Path("monitoring/splunk").iterdir()
        if path.suffix in [".conf", ".meta"]
    }
    secret("splunk-settings", settings)
    for folder, size in [("etc", "2Gi"), ("var", "8Gi")]:
        volume("splunk-" + folder, size)
    spec = splunk_spec()
    service("splunk", [8000, 8088])
    deploy("splunk", "monitoring", spec)
    k("rollout", "status", "deployment/splunk", "--timeout=1200s")
    # Populate only our app after the image has initialised its empty etc volume.
    k(
        "exec",
        "deployment/splunk",
        "--",
        "sh",
        "-ec",
        """
        app=/opt/splunk/etc/apps/hosting
        sudo -u splunk mkdir -p "$app/local" "$app/metadata"
        sudo -u splunk cp /hosting-settings/*.conf "$app/local/"
        sudo -u splunk cp /hosting-settings/local.meta "$app/metadata/"
    """,
    )
    k("rollout", "restart", "deployment/splunk")
    k("rollout", "status", "deployment/splunk", "--timeout=900s")
    config(
        "fluent",
        [
            "monitoring/" + name
            for name in ("fluent-bit.conf", "parsers.conf", "safe.lua")
        ],
    )
    volume("fluent", "256Mi")
    apply(fluent_daemon())
    service("fluent", [2020])
    k("rollout", "status", "daemonset/fluent", "--timeout=300s")
    # A running collector alone does not establish that HEC accepts its events.
    until(lambda: search("index=hosting | head 1 | table _time", "-15m"), 180)


def search(query, earliest="-30m"):
    # Local CLI only. Credentials are expanded inside the pod and never returned.
    script = 'exec /opt/splunk/bin/splunk search "$1" -earliest_time "$2" -output csv -auth "admin:$SPLUNK_PASSWORD"'
    output = k(
        "exec",
        "deployment/splunk",
        "--",
        "sh",
        "-ec",
        script,
        "--",
        query,
        earliest,
        quiet=True,
    )
    return list(csv.DictReader(io.StringIO(output)))


def alerts(network, waf, ensure):
    ensure((STATE / "mode").read_text() == "full", "Requires full")
    licenses = search(
        "| rest /services/licenser/licenses | table label expiration_time status quota"
    )
    print("License (expiration UTC epoch)", licenses)
    ensure(licenses, "Check license")
    print(
        "Recent indexed bytes per minute (including the load test)",
        search(
            "index=_internal source=*license_usage.log type=Usage idx=hosting | bin _time span=1m | stats sum(b) as bytes by _time"
        ),
    )
    print(
        "Indexed volume",
        search(
            "index=_internal source=*license_usage.log type=Usage idx=hosting | stats sum(b) as bytes",
            "@d",
        ),
    )
    ensure(search("index=_internal | head 1 | table _time"), "No _internal")
    inventory = search("index=hosting | stats count by component pod", "-24h")
    seen = {(r["component"], r["pod"]) for r in inventory}
    expected = {
        (c["name"], p["metadata"]["name"])
        for p in get("pod")["items"]
        if p["metadata"]["labels"].get("app") != "client"
        for c in p["spec"]["containers"]
    }
    print("Sources", sorted(seen))
    ensure(
        not expected - seen and any(name == "k6" for name, _ in seen),
        "missing sources",
        expected - seen,
    )
    ensure(
        not search(
            # The route /reset-password is public. Match sensitive fields and credential values.
            "index=hosting | where isnotnull(password) OR isnotnull(root_password) "
            "OR isnotnull(authorization) OR isnotnull(access_token) "
            'OR match(_raw, "(?i)(authorization|bearer |password[=:]|access_token|@hosting[.]test|root_password|amqp://|postgresql://)") '
            "| head 1 | table _time",
            "-24h",
        ),
        "possible secret",
    )
    searches = {}
    for line in Path("monitoring/splunk/savedsearches.conf").read_text().splitlines():
        if line.startswith("["):
            name = line[1:-1]
        if line.startswith("search = "):
            searches[name] = line[9:]
    for expr in searches.values():
        ensure(
            not search(expr, "-2m"), "Wait two minutes after previous negative tests"
        )

    def fired():
        return search(
            '| rest /services/alerts/fired_alerts/- | search savedsearch_name IN ("AuthUnavailable","WafBurst") | table savedsearch_name trigger_time severity sid'
        )

    old = {r["sid"] for r in fired()}
    network()
    waf()

    def triggered():
        rows = [r for r in fired() if r["sid"] not in old]
        return rows if set(searches) <= {r["savedsearch_name"] for r in rows} else None

    print("Triggered", until(triggered, 240))
    time.sleep(185)
    for expr in searches.values():
        ensure(not search(expr, "-2m"), "Alert did not clear")
    existing = {r["sid"] for r in fired()}
    time.sleep(70)
    ensure(not {r["sid"] for r in fired()} - existing, "Repeated alert")


if __name__ == "__main__":
    validate()
