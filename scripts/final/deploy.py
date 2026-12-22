import argparse
import os
import platform
from pathlib import Path
import certs
import data
import images
import policies
from cluster import (
    APPS,
    STATE,
    create,
    config,
    container,
    mount,
    service,
    podspec,
    apply,
    obj,
    k,
    ready,
    deploy,
    lock,
    run,
    creds,
)


def applications():
    for name in APPS:
        image = images.build(name)
        c = container(
            name,
            image,
            dict(SERVICE=name),
            envFrom=[dict(secretRef=dict(name=name))],
            readinessProbe=dict(
                httpGet=dict(path="/ready", port=8000),
                periodSeconds=4,
                timeoutSeconds=4,
            ),
            livenessProbe=dict(
                httpGet=dict(path="/health", port=8000),
                periodSeconds=12,
                timeoutSeconds=4,
                initialDelaySeconds=15,
            ),
            resources=dict(requests=dict(memory="70Mi", cpu="20m")),
            securityContext=dict(
                runAsNonRoot=True,
                allowPrivilegeEscalation=False,
                capabilities=dict(drop=["ALL"]),
            ),
        )
        c["imagePullPolicy"] = "Never"
        count = 2 if name == "product" else 1
        service(
            name if count == 1 else "product-headless",
            [8000, 9101],
            dict(app=name),
            count == 2,
        )
        deploy(name, "app", podspec(c), count)
    ready(*["deployment/" + a for a in APPS])
    k("exec", "deployment/auth", "--", "python", "-m", "app.bootstrap")


def haproxy():
    files = ["haproxy/haproxy.cfg"]
    config("haproxy", files)
    spec = podspec(
        container("haproxy", images.HA, readinessProbe=dict(tcpSocket=dict(port=8080)))
    )
    mount(spec, "haproxy", "/usr/local/etc/haproxy")
    deploy("haproxy", "edge", spec, revision=images.digest(files))
    service("haproxy", [8080, 8405])
    ready("deployment/haproxy")
    if "Prometheus" not in k("exec", "deployment/haproxy", "--", "haproxy", "-vv"):
        raise RuntimeError("Prometheus exporter missing")


def acl(address=None):
    apply(
        obj(
            "ConfigMap",
            "acl",
            data={
                "deny.conf": f"{address} 1;\n" if address else "# No blocked clients\n"
            },
        )
    )


def edge(full, metrics=False):
    files = [
        "nginx/frontend/index.html",
        "nginx/rate.js",
        "nginx/rules.conf",
        "nginx/nginx.conf.template",
    ]
    fields = {Path(f).name: Path(f).read_text() for f in files}
    fields["panels.conf"] = ""
    if full or metrics:
        files.append("monitoring/panels.conf")
        fields["panels.conf"] = Path(files[-1]).read_text()
    if full:
        files.append("monitoring/splunk-web.conf")
        fields["panels.conf"] += Path(files[-1]).read_text()
    apply(obj("ConfigMap", "edge", data=fields))
    acl()
    env = dict(
        MODSEC_AUDIT_ENGINE="Off",
        MODSEC_RULE_ENGINE="On",
        MODSEC_RESP_BODY_ACCESS="Off",
        ALLOWED_METHODS="GET HEAD PUT POST DELETE",
        NGINX_WORKER_PROCESSES="1",
    )
    spec = podspec(
        container(
            "edge",
            images.pinned(images.WAF),
            env,
            readinessProbe=dict(tcpSocket=dict(port=8443), periodSeconds=2),
        )
    )
    mount(spec, "edge", "/hosting")
    mount(
        spec,
        "edge",
        "/etc/nginx/templates/nginx.conf.template",
        sub="nginx.conf.template",
    )
    mount(spec, "acl", "/acl")
    mount(spec, "edge-tls", "/tls", "secret")
    if full or metrics:
        data.secret(
            "basic",
            {
                "htpasswd": "operator:"
                + run(
                    "openssl", "passwd", "-apr1", "-stdin", data=creds()["panel"] + "\n"
                )
                + "\n"
            },
        )
        mount(spec, "basic", "/basic", "secret")
        spec["containers"].append(
            container(
                "nginx-exporter",
                "nginx/nginx-prometheus-exporter:1.4.2",
                args=["--nginx.scrape-uri=http://127.0.0.1:8081/status"],
            )
        )
    service("edge", [8443])
    deploy("edge", "edge", spec, revision=images.digest(files))
    ready("deployment/edge")
    k("exec", "deployment/edge", "-c", "edge", "--", "nginx", "-t")
    (STATE / "mode").write_text("full" if full else "metrics" if metrics else "core")


def main(mode):
    full = mode == "full"
    if full and (
        platform.machine() != "x86_64" or os.getenv("SPLUNK_ACCEPT_LICENSE") != "yes"
    ):
        raise SystemExit(
            "Full requires x86-64 and explicit SPLUNK_ACCEPT_LICENSE=yes from the owner"
        )
    with lock():
        create()
        if (STATE / "recovery.json").exists():
            raise SystemExit("Run check.py recover first")
        if (
            not full
            and (STATE / "mode").exists()
            and (STATE / "mode").read_text() == "full"
        ):
            raise SystemExit("Use full to preserve monitoring")
        policies.install()
        k("delete", "networkpolicy", "allow-auth-redis-6379", "--ignore-not-found")
        data.init()
        certs.init()
        data.start()
        applications()
        haproxy()
        if mode != "core":
            import monitoring

            monitoring.install(full)
        edge(full, mode == "metrics")
        print(k("get", "pods,svc,pvc", "-o", "wide"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["core", "metrics", "full"])
    try:
        main(parser.parse_args().mode)
    except (TimeoutError, RuntimeError):
        if (STATE / "uid").exists():
            print(k("get", "pods", "-o", "wide", check=False))
            print(
                k(
                    "get",
                    "events",
                    "--field-selector",
                    "type=Warning",
                    "--sort-by=.lastTimestamp",
                    check=False,
                )[-1400:]
            )
        raise
