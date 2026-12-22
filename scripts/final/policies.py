from cluster import APPS, BROKERS, obj, apply, k


def allow(source, targets, port, name=None):
    if isinstance(targets, str):
        targets = [targets]
    if isinstance(source, str):
        source = [source]

    def selector(values):
        return dict(matchExpressions=[dict(key="app", operator="In", values=values)])

    spec = dict(
        podSelector=selector(targets),
        policyTypes=["Ingress"],
        ingress=[
            {
                "from": [dict(podSelector=selector(source))],
                "ports": [
                    dict(protocol="TCP", port=p)
                    for p in ([port] if isinstance(port, int) else port)
                ],
            }
        ],
    )
    apply(
        obj(
            "NetworkPolicy",
            name
            or f"allow-{source[0]}-{targets[0]}-{str(port).strip('[]').split(',')[0]}",
            spec=spec,
        )
    )


def install():
    apply(
        obj(
            "NetworkPolicy",
            "deny-ingress",
            spec=dict(podSelector={}, policyTypes=["Ingress"]),
        )
    )
    k("apply", "-f", "k8s/allow-edge-auth.yaml")
    allow("client", "edge", 8443)
    allow("edge", ["payment", "management"], 8000)
    allow("edge", "haproxy", 8080)
    allow("haproxy", "product", 8000)
    pg = ["pg-a", "pg-b"]
    allow(APPS + pg, pg, 5432)
    allow(["product"], "redis", 6379)
    allow(["payment", "provisioning"], BROKERS, 5672)
    allow(BROKERS, BROKERS, [4369, 25672])
    allow("edge", "grafana", 3000)
    allow(["edge", "grafana"], "prometheus", 9090)
    allow("edge", "splunk", 8000)
    allow("fluent", "splunk", 8088)
    for target, port in [
        (APPS, 9101),
        (BROKERS, 15692),
        ("redis-metrics", 9121),
        (["pg-a-metrics", "pg-b-metrics"], 9187),
        ("node", 9100),
        ("edge", 9113),
        ("haproxy", 8405),
        ("fluent", 2020),
        ("grafana", 3000),
    ]:
        allow("prometheus", target, port)
    for target in pg + ["redis"]:
        allow(target + "-metrics", target, 6379 if target == "redis" else 5432)
