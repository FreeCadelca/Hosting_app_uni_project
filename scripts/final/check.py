import argparse
import contextlib
import json
import secrets
import time
from pathlib import Path
import policies
import images
from cluster import (
    STATE,
    apply,
    config,
    container,
    execute,
    get,
    k,
    lock,
    mount,
    obj,
    podspec,
    primary,
    ready,
    sql,
    until,
    verify,
    creds,
)


def ensure(ok, *message):
    if not ok:
        raise RuntimeError(" ".join(map(str, message)))


def pods(app):
    return [
        p["metadata"]["name"]
        for p in get("pod", "-l", "app=" + app)["items"]
        if not p["metadata"].get("deletionTimestamp")
        and any(
            c["type"] == "Ready" and c["status"] == "True"
            for c in p["status"].get("conditions", [])
        )
    ]


def ip(name):
    return get("pod", name)["status"]["podIP"]


PLANS = "/api/products/plans"
HELLO = "/api/auth/hello"
HEALTH = "/api/auth/health"
ADMIN = "/api/auth/admin"


def req(path, body=None, token=None, method=None, headers=None):
    headers = dict(headers or {})
    if token:
        headers["Authorization"] = "Bearer " + token
    if isinstance(body, dict):
        headers["Content-Type"] = "application/json"
        body = json.dumps(body)
    return [path, method or ("POST" if body is not None else "GET"), headers, body]


class Client:
    def __init__(self, name):
        self.name = name
        self.count = 0

    def send(self, **params):
        return json.loads(
            execute(self.name, "python", "/test/client.py", data=json.dumps(params))
        )

    def batch(self, requests, workers=1):
        self.count += len(requests)
        return self.send(requests=requests, workers=workers)

    def call(self, path, body=None, token=None, expected=200, **opts):
        code, rid, served, retry, data = self.batch([req(path, body, token, **opts)])[0]
        print(self.name, path, code, rid, served or "")
        ensure(code == expected, path, code, "expected", expected)
        return data


@contextlib.contextmanager
def clients(count=1):
    image = get("deploy", "auth")["spec"]["template"]["spec"]["containers"][0]["image"]
    config("client", ["tests/client.py"])
    tests = []
    try:
        for i in range(count):
            name = "check-" + secrets.token_hex(3)
            spec = podspec(container("client", image, command=["sleep", "5400"]))
            spec.update(restartPolicy="Never", terminationGracePeriodSeconds=2)
            mount(spec, "lab-ca", "/ca")
            mount(spec, "client", "/test")
            pod = obj("Pod", name, spec=spec)
            pod["metadata"]["labels"] = dict(tier="client", app="client")
            apply(pod)
            tests.append(Client(name))
        ready(*(c.name for c in tests))
        time.sleep(3)
        yield tests
    finally:
        if tests:
            k(
                "delete",
                "pod",
                *[c.name for c in tests],
                "--wait=false",
                "--ignore-not-found",
            )


def metric(pod, pattern):
    code = """import urllib.request,sys
for line in urllib.request.urlopen('http://127.0.0.1:9101/metrics'):
 if line.decode().startswith(sys.argv[1]): print(line.decode().strip())
"""
    return execute(pod, "python", "-c", code, pattern)


def counts():
    return {
        p: sum(
            float(line.rsplit(" ", 1)[1])
            for line in metric(p, "hosting_http_requests_total{").splitlines()
            if 'route="/api/products/plans"' in line and 'status="200"' in line
        )
        for p in pods("product")
    }


def scale(name, n):
    k("scale", "deployment/" + name, "--replicas=" + str(n))
    if n:
        ready("deployment/" + name)
    else:
        until(lambda: not get("pods", "-l", "app=" + name)["items"])


def resources():
    print(k("top", "pods"))
    print(execute("pg-a", "df", "-h", "/data"))


def served(c, n):
    replies = c.batch([req(PLANS)] * n)
    print("Catalog:", [(r[0], r[2]) for r in replies])
    ensure(all(r[0] == 200 and len(r[4]) == 3 for r in replies), "Catalog response")
    return {r[2] for r in replies}


def haproxy_addresses(expected):
    import re

    # DNS updates are recorded by HAProxy on startup and when addresses change.
    records = k("logs", "deployment/haproxy")
    changes = re.findall(
        r"catalog/(product[12]): IP changed from '[^']+' to '([^']+)'", records
    )
    live = dict(changes)
    print("HAProxy slots", live)
    ensure(set(live.values()) == set(expected.values()), "HAProxy/DNS mismatch")


def load():
    with clients() as (c,):
        expected = {p: ip(p) for p in pods("product")}
        print("product", expected)
        dns = execute(
            pods("auth")[0],
            "python",
            "-c",
            'import socket;print(*socket.gethostbyname_ex("product-headless")[2])',
        )
        ensure(set(dns.split()) == set(expected.values()) and len(expected) == 2, "DNS")
        ensure(served(c, 4) == set(expected), "Initial HAProxy distribution")
        haproxy_addresses(expected)
    config("load", ["tests/catalog.js"])
    policies.allow("k6", "haproxy", 8080, "allow-load")
    try:
        for vus in [1, 10]:
            name = "load-" + secrets.token_hex(3)
            spec = podspec(
                container(
                    "k6",
                    images.K6,
                    {"VUS": str(vus), "K6_NO_USAGE_REPORT": "true"},
                    args=["run", "--quiet", "/test/catalog.js"],
                )
            )
            mount(spec, "load", "/test")
            # Wait for the new pod IP to enter the network policy before k6 starts.
            spec["initContainers"] = [
                container(
                    "wait",
                    get("deploy", "auth")["spec"]["template"]["spec"]["containers"][0][
                        "image"
                    ],
                    command=[
                        "python",
                        "-c",
                        """import socket,time
for i in range(20):
    try:
        socket.create_connection(('haproxy',8080),2).close()
        break
    except OSError:
        time.sleep(1)
else: raise SystemExit(1)""",
                    ],
                )
            ]
            spec["restartPolicy"] = "Never"
            before = counts()
            apply(
                obj(
                    "Job",
                    name,
                    spec=dict(
                        backoffLimit=0,
                        ttlSecondsAfterFinished=600,
                        template=dict(
                            metadata=dict(labels=dict(app="k6", tier="client")),
                            spec=spec,
                        ),
                    ),
                )
            )
            time.sleep(36)
            resources()
            until(
                lambda: (
                    get("job", name)["status"].get("succeeded")
                    or get("job", name)["status"].get("failed")
                ),
                120,
            )
            output = k("logs", "job/" + name, "-c", "k6")
            delta = {p: v - before[p] for p, v in counts().items()}
            print(vus, output, delta)
            ensure(
                get("job", name)["status"].get("succeeded") == 1
                and len(delta) == 2
                and min(delta.values()) > 0,
                "k6 thresholds",
            )
    finally:
        k("delete", "networkpolicy", "allow-load", "--ignore-not-found")
    try:
        scale("product", 1)
        time.sleep(8)
        with clients() as (c,):
            left = pods("product")
            ensure(len(left) == 1 and served(c, 5) == set(left), "Single backend")
    finally:
        scale("product", 2)
    time.sleep(8)
    with clients() as (c,):
        restored = {p: ip(p) for p in pods("product")}
        print("Restored", restored)
        haproxy_addresses(restored)
        ensure(
            len(restored) == 2
            and set(restored.values()) != set(expected.values())
            and served(c, 6) == set(restored),
            "Recovery",
        )


def save_samples(name, lines):
    # Keep successful and unsuccessful probes even if the pod exited with a traceback.
    rows = []
    summary = None
    for line in lines.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and "sample" in row:
            rows.append(row)
        elif isinstance(row, dict) and "samples" in row:
            summary = row
    suffix = ".jsonl" if summary else "-partial.jsonl"
    path = STATE / (name + suffix)
    with path.open("w") as out:
        for record in rows:
            print(json.dumps(record), file=out)
        if summary:
            print(json.dumps(summary), file=out)
    print(path.name, rows[-1] if rows else "No probes")
    if summary:
        ensure(
            [r["sample"] for r in rows] == list(range(1, summary["samples"] + 1))
            and rows
            and rows[-1]["ok"] == summary["ok"],
            "Missing SLO records",
        )
    return summary


def slo():
    # Keep the entire hour in one pod, even if an interactive exec session drops.
    image = get("deploy", "auth")["spec"]["template"]["spec"]["containers"][0]["image"]
    name = "slo-" + secrets.token_hex(4)
    config("client", ["tests/client.py"])
    spec = podspec(
        container(
            "client", image, command=["python", "/test/client.py", str(args.samples)]
        )
    )
    spec.update(restartPolicy="Never", activeDeadlineSeconds=args.samples * 10 + 120)
    mount(spec, "lab-ca", "/ca")
    mount(spec, "client", "/test")
    pod = obj("Pod", name, spec=spec)
    pod["metadata"]["labels"] = dict(app="client", tier="client")
    apply(pod)
    print("SLO", name, args.samples)
    try:
        try:
            until(
                lambda: get("pod", name)["status"]["phase"] in ("Succeeded", "Failed"),
                args.samples * 10 + 150,
            )
        except (KeyboardInterrupt, TimeoutError):
            save_samples(name, k("logs", name, check=False))
            raise SystemExit("Stopped before completion. Start a new measurement.")
        result = save_samples(name, k("logs", name))
        ensure(result, "Incomplete SLO. Start a new measurement.")
        print(result)
        ensure(
            result["samples"] == args.samples
            and result["seconds"] >= args.samples * 10,
            "Incomplete SLO",
        )
        if args.samples == 360:
            from verify_slo import verify_hour

            rows = (STATE / (name + ".jsonl")).read_text().splitlines()[:-1]
            verify_hour([json.loads(line) for line in rows], result)
        else:
            ensure(result["ok"] / result["samples"] >= 0.99, "SLO sample")
            print("Short run only. Does not verify hourly SLO.")
    finally:
        k("delete", "pod", name, "--wait=false", "--ignore-not-found")


def account():
    return dict(
        email="lab" + secrets.token_hex(6) + "@hosting.test",
        password=secrets.token_hex(10),
    )


def register(c):
    return c.call("/api/auth/register", account())["access_token"]


def order(c, t):
    plan = c.call(PLANS)[0]
    return c.call("/api/products/order", {"plan_id": plan["id"]}, t)


def pay(c, t, o):
    ensure(
        c.call("/api/payment/pay", {"order_id": o["id"]}, t)["status"] == "paid", "pay"
    )


def active(c, t, o):
    rows = c.call("/api/servers/?wait_for=" + str(o["server_id"]), token=t)
    ensure(all("root_password" not in row for row in rows), "password leaked")
    ensure(
        any(
            row["id"] == o["server_id"]
            and row["status"] == "active"
            and row["ip_address"]
            for row in rows
        ),
        "activation",
    )
    print("user/order/server", o["user_id"], o["id"], o["server_id"])


def purchase(c):
    t = register(c)
    o = order(c, t)
    pay(c, t, o)
    active(c, t, o)
    return o


def events(app):
    rows = []
    for pod in pods(app):
        for line in k("logs", pod, "-c", app, "--tail=3000").splitlines():
            if line.startswith("{"):
                rows.append(json.loads(line))
    return rows


def chain(oid):
    return [
        r.get("event")
        for a in ["payment", "provisioning"]
        for r in events(a)
        if r.get("order_id") == oid
    ]


def fingerprint(sid):
    return sql(
        primary(),
        f"select md5(ip_address||':'||root_password) from servers where id={int(sid)}",
    )


def cache_counts():
    return {
        (p, line.split('"')[1]): float(line.split()[-1])
        for p in pods("product")
        for line in metric(p, "hosting_cache_requests_total{").splitlines()
    }


def redis(*args):
    return execute(
        pods("redis")[0],
        "sh",
        "-c",
        'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli "$@"',
        "--",
        *args,
    )


def migration():
    db = "migration_" + secrets.token_hex(4)
    a = primary()
    sql(a, "create database " + db)
    sql(
        a,
        Path("tests/predefense.sql").read_text()
        + "\ninsert into users(email,password_hash) values ('old@hosting.test','test');",
        db,
    )
    for i in range(2):
        sql(a, Path("db/rbac.sql").read_text(), db)
    ensure(
        sql(
            a,
            "select name,(select count(*) from plans) from users join roles on role_id=roles.id",
            db,
        )
        == "client|3",
        "Migration",
    )
    print(db, "two migrations, client and three plans")


def normal():
    if (STATE / "mode").read_text() != "core":
        import monitoring

        baseline = monitoring.metrics()
    else:
        print("core: monitoring skipped")
    migration()
    with clients(2) as (c, b):
        ensure(c.call(HELLO) == dict(message="hello-world"), "hello")
        before = cache_counts()
        redis("DEL", "plans:all")
        replies = c.batch([req(PLANS), req(PLANS)])
        ttl = int(redis("TTL", "plans:all"))
        after = cache_counts()
        print(
            "cache TTL", ttl, "delta", {key: after[key] - before[key] for key in after}
        )
        ensure(
            0 < ttl <= 300
            and len(replies[0][4]) == 3
            and replies[0][4] == replies[1][4]
            and replies[0][2] != replies[1][2],
            "cache",
        )
        for r, result in zip(replies, ["miss", "hit"]):
            key = (r[2], result)
            ensure(after[key] > before[key], "cache metric", key)
        t = register(c)
        o = order(c, t)
        oid, sid = o["id"], o["server_id"]
        path = f"/api/servers/{sid}/"
        c.call(path + "start", token=t, method="POST", expected=409)

        def inject(pair):
            execute(
                pods("payment")[0],
                "python",
                "-",
                str(pair),
                str(sid),
                data=Path("tests/publish.py").read_text(),
            )

        inject(oid + 1000000)
        until(lambda: "invalid_pair" in chain(oid + 1000000))
        ensure(
            sql(primary(), f"select status from servers where id={sid}") == "pending",
            "Invalid delivery accepted",
        )
        pay(c, t, o)
        active(c, t, o)
        first = fingerprint(sid)
        pay(c, t, o)
        steps = chain(oid)
        print("order events", steps)
        ensure(
            first
            and all(
                x in steps for x in ["paid", "published", "received", "active", "ack"]
            ),
            "message path",
        )
        inject(oid)
        until(lambda: chain(oid).count("ack") > steps.count("ack"))
        ensure(
            first == fingerprint(sid) and chain(oid).count("active") == 1,
            "Duplicate delivery",
        )
        for cmd, status in [
            ("stop", "stopped"),
            ("start", "active"),
            ("reboot", "active"),
            ("reset-password", "active"),
        ]:
            result = b.call(path + cmd, token=t, method="POST")
            ensure(result["status"] == status, cmd)
        ensure(result.get("new_password") and fingerprint(sid) != first, "reset")
    if (STATE / "mode").read_text() != "core":
        monitoring.metrics(baseline)


def rbac():
    with clients(3) as (a, b, admin):
        a.call("/api/auth/register", account() | {"role": "admin"}, expected=422)
        ta = register(a)
        a.call(ADMIN + "/users", expected=401)
        a.call(ADMIN + "/users", token=ta, expected=403)
        root = admin.call(
            "/api/auth/login",
            dict(email="admin@hosting.test", password=creds()["admin"]),
        )["access_token"]
        user = account()
        uid = admin.call(ADMIN + "/users", user, root)["id"]
        rights = ["servers.control", "servers.read"]
        rid = admin.call(
            ADMIN + "/roles",
            dict(name="lab" + secrets.token_hex(3), permissions=rights),
            root,
        )["id"]
        ensure(
            any(
                u["id"] == uid and "password_hash" not in u
                for u in admin.call(ADMIN + "/users", token=root)
            ),
            "users",
        )
        ensure(
            any(
                r["id"] == rid and r["permissions"] == rights
                for r in admin.call(ADMIN + "/roles", token=root)
            ),
            "roles",
        )
        tb = b.call("/api/auth/login", user)["access_token"]
        o = order(b, tb)
        a.call("/api/payment/pay", {"order_id": o["id"]}, ta, 403)
        pay(b, tb, o)
        active(b, tb, o)
        url = "/api/servers/" + str(o["server_id"])
        a.call(url + "/stop", token=ta, method="POST", expected=403)
        admin.call(f"{ADMIN}/users/{uid}/role", {"role_id": rid}, root, method="PUT")
        ensure(
            sql(primary(), f"select role_id from users where id={uid}") == str(rid),
            "role update",
        )
        b.call(url + "/stop", token=tb, method="POST")
        control = f"{ADMIN}/roles/{rid}/permissions/servers.control"
        admin.call(control, token=root, method="DELETE")
        ensure(
            sql(
                primary(),
                f"select permission from role_permissions where role_id={rid}",
            )
            == "servers.read",
            "revoke",
        )
        b.call(url + "/start", token=tb, method="POST", expected=403)
        ensure(
            b.call("/api/servers/", token=tb)[0]["status"] == "stopped",
            "read after revoke",
        )
        admin.call(control, token=root, method="PUT")
        b.call(url + "/start", token=tb, method="POST")
        print("RBAC", uid, rid, "same JWT")


def blocked(rows, rule):
    ids = {r[1] for r in rows}
    edge = [r for r in events("edge") if r.get("request_id") in ids]
    ensure(
        len(edge) == len(rows) and all(r["rule_id"] == rule for r in edge),
        "edge log",
        rule,
        [(r["status"], r["rule_id"]) for r in edge],
    )
    for app in ("auth", "product"):
        ensure(
            not any(r.get("request_id") in ids for r in events(app)),
            "WAF forwarded request",
        )
    print(rule, len(ids), "blocked, no backend calls")


def waf():
    with clients(4) as (a, b, c, d):
        start = time.monotonic()
        result = a.batch([req(PLANS), req(HELLO)] * 6 + [req(HELLO)])
        print("rate", [(r[0], r[3]) for r in result])
        ensure(
            [r[0] for r in result] == [200] * 10 + [429] * 3
            and all(0 < int(r[3]) <= 60 for r in result[10:]),
            "rate",
        )
        b.call(HELLO)
        accepted = account()
        b.call("/api/auth/register", accepted)
        b.call(
            "/api/auth/login",
            json.dumps(accepted),
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
        method, media = b.batch(
            [
                req(HELLO, method="PATCH"),
                req("/api/auth/login", "test", headers={"Content-Type": "text/plain"}),
            ]
        )
        print("method/media", method[0], media[0])
        ensure(method[0] == 403 and media[0] == 415, "WAF rules")
        blocked([method], "11001")
        blocked([media], "11002")
        simultaneous = c.batch([req(HELLO)] * 16, workers=16)
        print("concurrent", [r[0] for r in simultaneous])
        ensure(sorted(r[0] for r in simultaneous) == [200] * 10 + [429] * 6, "parallel")
        blocked([r for r in simultaneous if r[0] == 429], "rate_ip")
        purchase(d)
        time.sleep(max(0, start + 53 - time.monotonic()))
        late = a.batch([req(HELLO)])
        ensure(late[0][0] == 429 and time.monotonic() - start < 60, "early release")
        blocked(result[10:] + late, "rate_ip")
        time.sleep(max(0, start + 62 - time.monotonic()))
        a.call(HELLO)


def tcp(source, destination, port, allowed):
    address = ip(destination)
    if source.startswith("edge-"):
        result = execute(
            source,
            "sh",
            "-c",
            'command -v nc >/dev/null || exit 2; nc -w 2 "$1" "$2" </dev/null 2>/dev/null; echo $?',
            "--",
            address,
            str(port),
        )
        ensure(result in ("0", "1"), "nc unavailable")
    else:
        result = execute(
            source,
            "python",
            "-c",
            "import socket,sys; s=socket.socket();s.settimeout(2);print(s.connect_ex((sys.argv[1],int(sys.argv[2]))))",
            address,
            str(port),
        )
        ensure(
            result in ("0", "111", "11", "110", "113"), "unexpected TCP result", result
        )
    print(source, address, port, "open" if result == "0" else "blocked")
    ensure((result == "0") == allowed, source, destination, port)


def network():
    print(k("get", "networkpolicy", "-o", "yaml"))
    print(k("get", "pods", "--show-labels"))
    with clients(2) as (c, b):
        edge = pods("edge")[0]
        auth = pods("auth")[0]
        redis_pod = pods("redis")[0]
        tcp(auth, primary(), 5432, True)
        tcp(edge, primary(), 5432, False)
        tcp(pods("product")[0], redis_pod, 6379, True)
        tcp(pods("management")[0], redis_pod, 6379, False)
        tcp(c.name, edge, 8443, True)
        tcp(edge, auth, 8000, True)
        tcp(c.name, auth, 8000, False)
        credentials = account()
        c.call("/api/auth/register", credentials)
        c.call(HEALTH)
        try:
            k("delete", "networkpolicy", "allow-edge-auth")
            time.sleep(4)
            for _ in range(2):
                response = c.batch([req(HEALTH)])[0]
                print("blocked auth", response[:2])
                ensure(response[0] in (502, 504), "network policy", response[0])
            c.call(PLANS)
            ensure(auth in pods("auth"), "auth not ready")
        finally:
            k("apply", "-f", "k8s/allow-edge-auth.yaml")
            time.sleep(4)
            b.call(HEALTH)
            b.call("/api/auth/login", credentials)
        print("auth restored")


def acl():
    import deploy

    with clients(2) as (a, b):
        first, second = ip(a.name), ip(b.name)
        print("ACL clients", first, second)

        def update(address=None):
            deploy.acl(address)
            pod = pods("edge")[0]
            k(
                "annotate",
                "pod",
                pod,
                "--overwrite",
                "acl-change=" + str(time.time_ns()),
            )
            until(
                lambda: (
                    (address or "No blocked") in execute(pod, "cat", "/acl/deny.conf")
                ),
                150,
            )
            execute(pod, "nginx", "-s", "reload")
            time.sleep(2)

        b.call(HELLO)
        try:
            update(second)
            a.call(HELLO)
            rows = b.batch(
                [
                    req(HELLO),
                    req(HELLO, headers={"X-Forwarded-For": first, "X-Real-IP": first}),
                ]
            )
            ensure(all(r[0] == 403 for r in rows), "ACL")
            blocked(rows, "acl")
        finally:
            update()
        b.call(HELLO)


def tls():
    import os, socket, ssl, urllib.request, urllib.error
    import certs
    from urllib.parse import urlparse

    target = urlparse(os.getenv("BASE_URL", "https://localhost:8443"))
    ensure(
        target.scheme == "https"
        and target.hostname in ["127.0.0.1", "localhost"]
        and target.port == 8443,
        "local HTTPS only",
    )
    ctx = ssl.create_default_context(cafile=os.getenv("CA_FILE", str(certs.ROOT_CERT)))
    ports = range(
        8443,
        {"full": 8447, "metrics": 8446, "core": 8444}[(STATE / "mode").read_text()],
    )

    def peer(context, port, name):
        with socket.create_connection(("127.0.0.1", port), timeout=4) as raw:
            with context.wrap_socket(raw, server_hostname=name) as conn:
                return conn.getpeercert()["serialNumber"]

    def check():
        serial = certs.ssl(
            "x509",
            "-in",
            certs.CA / (certs.CA / "edge").read_text(),
            "-noout",
            "-serial",
        ).split("=")[1]
        for port in ports:

            def match():
                try:
                    return peer(ctx, port, target.hostname) == serial
                except OSError:
                    return False

            until(match, 45)
            print(port, serial)
            with socket.create_connection(("127.0.0.1", port), timeout=4) as plain:
                plain.sendall(b"GET / HTTP/1.0\r\nHost: localhost\r\n\r\n")
                ensure(b" 200 " not in plain.recv(256), "cleartext")
        for context, name in [
            (ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT), "localhost"),
            (ctx, "wrong.test"),
        ]:
            try:
                peer(context, 8443, name)
            except ssl.SSLCertVerificationError:
                continue
            raise RuntimeError("Bad certificate accepted")

    check()
    ensure(
        all(s["spec"]["type"] == "ClusterIP" for s in get("svc")["items"]),
        "unexpected publication",
    )
    ensure(
        not any(
            p.get("hostPort")
            for pod in get("pod")["items"]
            for c in pod["spec"]["containers"]
            for p in c.get("ports", [])
        ),
        "hostPort",
    )
    certs.rotate()
    check()
    with urllib.request.urlopen(
        target.geturl() + HELLO, context=ctx, timeout=8
    ) as response:
        ensure(json.load(response)["message"] == "hello-world", "new TLS")


def security():
    rbac()
    acl()
    tls()
    waf()


def dump(writer):
    import hashlib, stat

    path = STATE / ("dump-" + secrets.token_hex(5) + ".sql")
    raw = execute(
        writer, "pg_dump", "-U", "postgres", "-d", "hosting", "--no-owner", "--no-acl"
    )
    ensure("PostgreSQL database dump complete" in raw, "Incomplete dump")
    path.write_text(raw + "\n")
    checksum = hashlib.sha256(path.read_bytes()).hexdigest()
    path.with_suffix(".sha256").write_text(checksum)
    ensure(
        stat.S_IMODE(path.stat().st_mode) == 0o600 and path.stat().st_size > 1000,
        "unsafe dump",
    )
    print("dump", path.name, path.stat().st_size, checksum)
    return path


def restore(writer, path, db):
    import re, hashlib

    ensure(re.fullmatch("restore_test_[0-9a-f]{10}", db), "Refusing restore target")
    ensure(
        hashlib.sha256(path.read_bytes()).hexdigest()
        == path.with_suffix(".sha256").read_text(),
        "checksum",
    )
    sql(writer, "create database " + db)
    sql(writer, path.read_text(), db)


def backup():
    a = primary()
    ensure(sql(a, "select pg_is_in_recovery()") == "f", "wrong source")
    with clients() as (c,):
        oid = purchase(c)["id"]
    query = f"""select o.id,u.id,s.id,p.id,o.status,s.status,
          (select count(*) from users),(select count(*) from orders),(select count(*) from plans),
          (select count(*) from roles),(select count(*) from servers),(select count(*) from role_permissions)
          from orders o join users u on o.user_id=u.id join servers s on s.id=o.server_id
          join plans p on p.id=o.plan_id where o.id={oid}"""
    # Block writes at the table level, while allowing pg_dump's AccessShareLock.
    import subprocess
    from cluster import K

    with subprocess.Popen(
        [
            *K,
            "exec",
            "-i",
            a,
            "--",
            "psql",
            "-XAtq",
            "-U",
            "postgres",
            "hosting",
            "-v",
            "ON_ERROR_STOP=1",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            proc.stdin.write(
                "begin; lock users,orders,plans,servers,roles,role_permissions in share mode; select 1;\n"
            )
            proc.stdin.flush()
            ensure(proc.stdout.readline().strip() == "1", "DB lock failed")
            expected = sql(a, query)
            path = dump(a)
        finally:
            proc.stdin.close()
    ensure(expected, "control record")
    for n in range(2):
        db = "restore_test_" + secrets.token_hex(5)
        restore(a, path, db)
        actual = sql(a, query, db)
        print(db, actual)
        ensure(actual == expected, "restore comparison")
        if not n:
            sql(a, f"delete from orders where id={int(oid)}", db)
            ensure(not sql(a, query, db), "test delete")
    ensure(sql(a, f"select id from orders where id={oid}") == str(oid), "source")


RECOVERY = STATE / "recovery.json"


def record(**fields):
    temp = STATE / "recovery.tmp"
    temp.write_text(json.dumps(fields))
    temp.replace(RECOVERY)


def endpoints():
    return [
        address["targetRef"]["name"]
        for subset in get("endpoints", "pg-write").get("subsets", [])
        for address in subset.get("addresses", [])
    ]


def replica(a, b):
    ensure(
        endpoints() == [a]
        and sql(a, "select pg_is_in_recovery()") == "f"
        and sql(b, "select pg_is_in_recovery()") == "t",
        "roles",
    )
    until(lambda: sql(a, "select state from pg_stat_replication") == "streaming")
    print(a, b, sql(a, "select state,sent_lsn,replay_lsn from pg_stat_replication"))


def switch(a, b):
    from cluster import running

    ensure(
        running(a) in ("Failed", "Succeeded") and not endpoints(),
        "old writer not fenced",
    )
    ensure(get("pod", a)["spec"]["restartPolicy"] == "Never", "automatic restart")
    if sql(b, "select pg_is_in_recovery()") == "t":
        ensure(sql(b, "select pg_promote(true,30)") == "t", "promotion")
    ensure(sql(b, "select pg_is_in_recovery()") == "f", "promotion failed")
    k(
        "patch",
        "service",
        "pg-write",
        "--type=merge",
        "-p",
        json.dumps(dict(spec=dict(selector=dict(app=b)))),
    )
    until(lambda: endpoints() == [b])


def rebuild(a, b, folder):
    import data
    from cluster import running

    ensure(
        primary() == b and sql(b, "select pg_is_in_recovery()") == "f", "bad new writer"
    )
    if running(a) in ("Failed", "Succeeded", ""):
        dump(b)
        folders = data.folders_now()
        folders[a] = folder
        temp = STATE / "folders.tmp"
        temp.write_text(json.dumps(folders))
        temp.replace(STATE / "folders.json")
        data.postgres(a, b, folder)
    ready(a)
    replica(b, a)


def postgres():
    from cluster import standby, running

    a = primary()
    b = standby(a)
    replica(a, b)
    with clients(3) as (c, d, e):
        control = purchase(c)
        token = register(d)
        query = f"select status from orders where id={control['id']}"
        wal = sql(a, "select pg_current_wal_lsn()")
        until(
            lambda: (
                sql(b, query) == "paid"
                and sql(b, f"select pg_last_wal_replay_lsn()>='{wal}'") == "t"
            )
        )
        print("confirmed WAL", wal)
        dump(a)
        folder = "replica-" + secrets.token_hex(4)
        record(kind="postgres", old=a, new=b, folder=folder)
        print("immediate", a, time.strftime("%FT%T%z"))
        start = time.monotonic()
        execute(
            a,
            "gosu",
            "postgres",
            "pg_ctl",
            "stop",
            "-m",
            "immediate",
            "-D",
            "/data/" + __import__("data").folders_now()[a],
            check=False,
            quiet=True,
        )
        until(lambda: running(a) in ("Failed", "Succeeded") and not endpoints(), 45)
        d.call("/api/products/order", {"plan_id": control["plan_id"]}, token, 503)
        switch(a, b)
        # Wait for the read-only readiness checks. Never automatically retry a POST.
        until(lambda: len(pods("product")) == 2 and len(pods("payment")) == 1, 60)
        until(lambda: e.batch([req(PLANS)])[0][0] == 200, 14)
        new = d.call("/api/products/order", {"plan_id": control["plan_id"]}, token)
        print(
            "write restored",
            time.strftime("%FT%T%z"),
            round(time.monotonic() - start, 2),
            "s",
            new["id"],
        )
        ensure(sql(b, query) == "paid", "control lost")
        pay(d, token, new)
        active(d, token, new)
        rebuild(a, b, folder)
        until(
            lambda: sql(a, f"select status from orders where id={new['id']}") == "paid"
        )
        print("reserve restored", round(time.monotonic() - start, 2), "s")
        RECOVERY.unlink()
        purchase(e)


def queue(node):
    # Discover membership and the leader from any surviving peer.
    raw = execute(
        node,
        "sh",
        "-ec",
        """
        auth=$(printf "%s:%s" "$RABBITMQ_DEFAULT_USER" "$RABBITMQ_DEFAULT_PASS" | base64)
        wget -T 6 -qO- --header="Authorization: Basic $auth" \
          "http://127.0.0.1:15672/api/queues/hosting/provisioning_queue?disable_stats=true&enable_queue_totals=true"
    """,
        quiet=True,
    )
    row = json.loads(raw)
    ensure(row["type"] == "quorum" and len(row["members"]) == 3, "queue type")
    ensure(
        row.get("leader") in row["members"] and row.get("messages_ready") is not None,
        "election in progress",
    )
    from cluster import BROKERS

    leader = row["leader"].split("@")[-1]
    ensure(leader in BROKERS, "unknown leader")
    # Read the current depths on that leader. Management's sampled totals may lag.
    lines = execute(
        leader,
        "rabbitmqctl",
        "-q",
        "list_queues",
        "--local",
        "-p",
        "hosting",
        "name",
        "messages_ready",
        "messages_unacknowledged",
        "--timeout",
        "5",
        quiet=True,
    )
    values = next(
        (x.split() for x in lines.splitlines() if x.startswith("provisioning_queue")),
        None,
    )
    ensure(values, "queue not local yet")
    return leader, len(row["online"]), int(values[1]), int(values[2])


def rabbitmq():
    import data
    from cluster import BROKERS, running

    until(lambda: queue("rmq1")[1:] == (3, 0, 0))
    leader = queue("rmq1")[0]
    ensure(leader in BROKERS, "unknown leader")
    peer = next(b for b in BROKERS if b != leader)
    print("quorum", queue(peer))
    with clients(3) as (c, d, e):
        token = register(c)
        o = order(c, token)
        dump(primary())
        record(kind="rabbitmq", old=leader)
        try:
            scale("provisioning", 0)
            pay(c, token, o)
            until(lambda: "published" in chain(o["id"]))
            scale("payment", 0)
            until(lambda: queue(peer)[2] > 0, 25)
            before = queue(peer)
            print("before", before)
            ensure(
                before[0] == leader and before[2] > 0 and before[3] == 0,
                "no durable message",
            )
            print("halt", time.strftime("%FT%T%z"))
            start = time.monotonic()
            execute(
                leader,
                "rabbitmqctl",
                "eval",
                "erlang:halt(1, [{flush,false}]).",
                check=False,
                quiet=True,
            )
            until(lambda: running(leader) in ("Failed", "Succeeded"), 45)
            until(lambda: queue(peer)[1] == 2, 60)
            after = queue(peer)
            print("after", after)
            ensure(
                after[0] != leader and after[2:] == before[2:], "quorum lost messages"
            )
            scale("provisioning", 1)
            active(c, token, o)
            until(lambda: queue(peer)[2:] == (0, 0))
            ensure("ack" in chain(o["id"]), "missing ACK")
            print(
                "delivery restored",
                time.strftime("%FT%T%z"),
                round(time.monotonic() - start, 2),
                "s",
            )
            first = fingerprint(o["server_id"])
            scale("payment", 1)
            second = purchase(d)
            other = fingerprint(second["server_id"])
        finally:
            for app in ("payment", "provisioning"):
                scale(app, 1)
            data.broker(leader)
            ready(leader)
        until(lambda: queue(peer)[1:] == (3, 0, 0))
        print("full reserve", queue(peer), round(time.monotonic() - start, 2), "s")
        ensure(
            first
            and other
            and first == fingerprint(o["server_id"])
            and other == fingerprint(second["server_id"]),
            "credentials changed",
        )
        RECOVERY.unlink()
        purchase(e)


def recover():
    from cluster import running
    import data

    if RECOVERY.exists():
        state = json.loads(RECOVERY.read_text())
        a = state["old"]
        if state["kind"] == "postgres":
            b = state["new"]
            if primary() == a and running(a) == "Running":
                replica(a, b)
            else:
                if primary() == a:
                    switch(a, b)
                rebuild(a, b, state["folder"])
        else:
            data.broker(a)
            ready(a)
            until(lambda: queue(a)[1] == 3)
        RECOVERY.unlink()
    k("apply", "-f", "k8s/allow-edge-auth.yaml")
    k("delete", "networkpolicy", "allow-load", "--ignore-not-found")
    for app, n in [("product", 2), ("payment", 1), ("provisioning", 1)]:
        scale(app, n)
    import deploy

    deploy.acl()
    k("rollout", "restart", "deployment/edge")
    ready("deployment/edge")
    k("delete", "pod", "-l", "app=client", "--ignore-not-found")


def alerts():
    import splunk

    splunk.alerts(network, waf, ensure)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "task",
        choices=[
            "alerts",
            "backup",
            "postgres",
            "rabbitmq",
            "recover",
            "network",
            "security",
            "acl",
            "tls",
            "load",
            "slo",
            "normal",
            "waf",
            "rbac",
        ],
    )
    parser.add_argument("--samples", type=int, default=360)
    args = parser.parse_args()
    with lock():
        verify()
        print(time.strftime("%FT%T%z"), args.task, flush=True)
        ensure(1 <= args.samples <= 360, "1 to 360 samples")
        ensure(not RECOVERY.exists() or args.task == "recover", "Run recover first")
        globals()[args.task]()
        print("PASS", args.task, time.strftime("%FT%T%z"))
