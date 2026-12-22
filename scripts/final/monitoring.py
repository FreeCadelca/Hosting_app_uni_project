import base64
import collections
import hashlib
import json
import ssl
import urllib.parse
import urllib.request
from pathlib import Path
from cluster import (
    STATE,
    NODE,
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
    ready,
    service,
    until,
    volume,
)
from data import secret


def dashboard():
    panels = []
    definitions = [
        ("Доступность целей", "short", "up", "{{job}} {{instance}}"),
        (
            "CPU Linux внутри Docker",
            "percent",
            '100*(1-avg(rate(node_cpu_seconds_total{mode="idle"}[1m])))',
            "CPU",
        ),
        (
            "Память подов",
            "bytes",
            'sum by(pod) (container_memory_working_set_bytes{namespace="hosting",container!=""})',
            "{{pod}}",
        ),
        (
            "Каталог",
            "reqps",
            'sum by(instance)(rate(hosting_http_requests_total{service="product",route="/api/products/plans"}[1m]))',
            "{{instance}}",
        ),
        (
            "Каталог · p95",
            "s",
            'histogram_quantile(0.95,sum by(instance,le)(rate(hosting_http_request_duration_seconds_bucket{service="product",route="/api/products/plans"}[1m])))',
            "{{instance}}",
        ),
        ("HAProxy", "short", 'haproxy_server_status{state="UP"}', "{{server}}"),
        (
            "Оплаты и выдачи",
            "short",
            '{__name__=~"hosting_orders_paid_total|hosting_servers_provisioned_total"}',
            "{{__name__}}",
        ),
        ("PostgreSQL и Redis", "short", '{__name__=~"pg_up|redis_up"}', "{{instance}}"),
        ("Узлы RabbitMQ", "short", 'up{job="rabbitmq"}', "{{instance}}"),
        ("Очередь", "short", "rabbitmq_queue_messages_ready", "{{instance}}"),
        (
            "Кеш каталога",
            "ops",
            "sum by(result)(rate(hosting_cache_requests_total[1m]))",
            "{{result}}",
        ),
        (
            "Соединения PostgreSQL",
            "short",
            "sum by(instance)(pg_stat_activity_count)",
            "{{instance}}",
        ),
    ]
    for i, (title, unit, expr, legend) in enumerate(definitions):
        panels.append(
            dict(
                id=i + 1,
                title=title,
                type="timeseries",
                gridPos=dict(x=i % 3 * 8, y=i // 3 * 8, w=8, h=8),
                datasource=dict(type="prometheus", uid="hosting"),
                fieldConfig=dict(defaults=dict(unit=unit)),
                targets=[dict(expr=expr, legendFormat=legend, refId="A")],
            )
        )
    return dict(
        uid="hosting",
        title="Hosting Service",
        schemaVersion=39,
        refresh="15s",
        time={"from": "now-30m", "to": "now"},
        panels=panels,
    )


def exporter(name, image, port, **fields):
    c = container(name, image, resources=dict(requests=dict(memory="24Mi")), **fields)
    spec = podspec(c)
    if name == "node":
        for path in ["proc", "sys"]:
            host(spec, path, "/" + path, "/host/" + path)
        spec["containers"][0]["args"] = [
            "--path.procfs=/host/proc",
            "--path.sysfs=/host/sys",
        ]
    service(name, [port])
    deploy(name, "monitoring", spec)


def host(spec, label, source, target):
    spec.setdefault("volumes", []).append(
        dict(name=label, hostPath=dict(path=source, type="Directory"))
    )
    spec["containers"][0].setdefault("volumeMounts", []).append(
        dict(name=label, mountPath=target, readOnly=True)
    )


def install(full):
    values = creds()
    k("apply", "-f", "k8s/prometheus.yaml")
    exporter("node", "prom/node-exporter:v1.9.1", 9100)
    for db in ["pg-a", "pg-b"]:
        name = db + "-metrics"
        secret(
            name,
            dict(
                DATA_SOURCE_NAME=f"postgresql://metrics:{values['metrics']}@{db}/hosting?sslmode=disable"
            ),
        )
        exporter(
            name,
            "prometheuscommunity/postgres-exporter:v0.17.1",
            9187,
            envFrom=[dict(secretRef=dict(name=name))],
        )
    exporter(
        "redis-metrics",
        "oliver006/redis_exporter:v1.74.0",
        9121,
        env=dict(REDIS_ADDR="redis://redis:6379"),
        envFrom=[dict(secretRef=dict(name="redis"))],
    )
    service("edge-metrics", [9113], dict(app="edge"))
    addr = next(
        a["address"]
        for a in get("node", NODE)["status"]["addresses"]
        if a["type"] == "InternalIP"
    )
    prom = Path("monitoring/prometheus.yml").read_text().replace("NODE_IP", addr)
    if full:
        prom += Path("monitoring/fluent-target.yml").read_text()
    apply(obj("ConfigMap", "prometheus", data={"prometheus.yml": prom}))
    spec = podspec(
        container(
            "prometheus",
            "prom/prometheus:v3.5.0",
            args=[
                "--config.file=/cfg/prometheus.yml",
                "--storage.tsdb.path=/prometheus",
                "--storage.tsdb.retention.time=6h",
                "--storage.tsdb.retention.size=768MB",
            ],
            readinessProbe=dict(httpGet=dict(path="/-/ready", port=9090)),
            resources=dict(requests=dict(memory="200Mi", cpu="60m")),
        )
    )
    spec.update(
        serviceAccountName="prometheus",
        automountServiceAccountToken=True,
        securityContext=dict(fsGroup=65534),
    )
    mount(spec, "prometheus", "/cfg")
    volume("prometheus", "2Gi")
    mount(spec, "prometheus", "/prometheus", "persistentVolumeClaim")
    service("prometheus", [9090])
    deploy(
        "prometheus",
        "monitoring",
        spec,
        revision=hashlib.sha256(prom.encode()).hexdigest()[:10],
    )
    config("grafana", ["monitoring/datasource.yaml", "monitoring/provider.yaml"])
    apply(obj("ConfigMap", "dashboard", data={"hosting.json": json.dumps(dashboard())}))
    secret("grafana", dict(GF_SECURITY_ADMIN_PASSWORD=values["panel"]))
    spec = podspec(
        container(
            "grafana",
            "grafana/grafana:12.1.1",
            env=dict(
                GF_SERVER_ROOT_URL="https://localhost:8444/",
                GF_ANALYTICS_REPORTING_ENABLED="false",
                GF_ANALYTICS_CHECK_FOR_UPDATES="false",
                GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES="false",
                GF_PLUGINS_PREINSTALL_DISABLED="true",
                GF_SECURITY_COOKIE_SECURE="true",
            ),
            envFrom=[dict(secretRef=dict(name="grafana"))],
            readinessProbe=dict(httpGet=dict(path="/api/health", port=3000)),
            resources=dict(requests=dict(memory="150Mi", cpu="50m")),
        )
    )
    for group, f in [
        ("datasources", "datasource.yaml"),
        ("dashboards", "provider.yaml"),
    ]:
        mount(spec, "grafana", "/etc/grafana/provisioning/" + group + "/" + f, sub=f)
    mount(spec, "dashboard", "/dashboards")
    service("grafana", [3000])
    deploy("grafana", "monitoring", spec)
    if full:
        import splunk

        splunk.install()
    ready(
        *[
            "deployment/" + name
            for name in [
                "prometheus",
                "grafana",
                "redis-metrics",
                "pg-a-metrics",
                "pg-b-metrics",
                "node",
            ]
        ]
    )


def api(path, port=8445):
    user = "admin" if port == 8444 else "operator"
    auth = base64.b64encode((user + ":" + creds()["panel"]).encode()).decode()
    request = urllib.request.Request(
        f"https://localhost:{port}" + path, headers={"Authorization": "Basic " + auth}
    )
    with urllib.request.urlopen(
        request,
        context=ssl.create_default_context(cafile=str(STATE / "ca/root.pem")),
        timeout=10,
    ) as res:
        return json.load(res)


def query(expr):
    return [
        float(v["value"][1])
        for v in api("/api/v1/query?" + urllib.parse.urlencode(dict(query=expr)))[
            "data"
        ]["result"]
    ]


def metrics(before=None):
    expected = dict(
        linux=1,
        postgres=2,
        redis=1,
        rabbitmq=3,
        nginx=1,
        haproxy=1,
        fastapi=4,
        product=2,
        grafana=1,
        prometheus=1,
        kubelet=1,
        cadvisor=1,
        apiserver=1,
    )
    if (STATE / "mode").read_text() == "full":
        expected["fluent"] = 1

    def targets():
        rows = api("/api/v1/targets")["data"]["activeTargets"]
        counts = collections.Counter(
            r["labels"]["job"] for r in rows if r["health"] == "up"
        )
        if counts == expected and len(rows) == sum(expected.values()):
            print("UP", dict(counts))
            return True
        print(
            "Waiting",
            expected.keys() - counts.keys(),
            [
                (r["scrapeUrl"], r["lastError"][:100])
                for r in rows
                if r["health"] == "down"
            ],
        )

    until(targets, 75)
    for metric, n in [
        ("pg_up", 2),
        ("redis_up", 1),
        ("nginx_up", 1),
        ('haproxy_server_status{state="UP"}', 2),
    ]:
        if query(metric) != [1] * n:
            raise RuntimeError(metric)
    for expr in [
        "node_memory_MemTotal_bytes",
        'container_memory_working_set_bytes{namespace="hosting"}',
        "rabbitmq_queue_messages_ready",
    ]:
        if not query(expr):
            raise RuntimeError(expr)
    if api("/api/dashboards/uid/hosting", 8444)["dashboard"]["uid"] != "hosting":
        raise RuntimeError("Grafana dashboard")

    def counters():
        return [
            sum(query(m))
            for m in ["hosting_orders_paid_total", "hosting_servers_provisioned_total"]
        ] + sorted(
            query(
                'hosting_http_requests_total{route="/api/products/plans",status="200"}'
            )
        )

    if before is not None:
        until(
            lambda: (
                len(counters()) == 4
                and all(v > old for v, old in zip(counters(), before))
            ),
            55,
        )
    values = counters()
    print("payments/provisioned/catalog", values)
    return values + [0] * (4 - len(values))
