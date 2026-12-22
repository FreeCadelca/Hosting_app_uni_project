import json
import secrets
from cluster import (
    APPS,
    BROKERS,
    STATE,
    apply,
    container,
    creds,
    deploy,
    execute,
    get,
    k,
    mount,
    obj,
    podspec,
    primary,
    ready,
    running,
    service,
    sql,
    standby,
    until,
    volume,
)


def secret(name, values):
    apply(obj("Secret", name, stringData=values))


def init():
    path = STATE / "values.json"
    if not path.exists():
        if get("pvc")["items"]:
            raise RuntimeError("Missing credentials for existing volumes")
        values = {
            a: secrets.token_hex(24)
            for a in APPS
            + " metrics replica migrator postgres redis broker amqp cookie jwt admin panel".split()
        }
        values["hec"] = str(__import__("uuid").uuid4())
        path.write_text(json.dumps(values))
    v = creds()
    secret(
        "pg-init",
        {"DB_" + a: v[a] for a in APPS + ["metrics", "replica", "migrator"]}
        | {"POSTGRES_PASSWORD": v["postgres"]},
    )
    secret(
        "broker",
        dict(
            RABBITMQ_DEFAULT_USER="operator",
            RABBITMQ_DEFAULT_PASS=v["broker"],
            RABBITMQ_ERLANG_COOKIE=v["cookie"],
        ),
    )
    secret("redis", dict(REDIS_PASSWORD=v["redis"]))
    for a in APPS:
        env = dict(DATABASE_URL=f"postgresql+asyncpg://{a}:{v[a]}@pg-write/hosting")
        if a != "provisioning":
            env["JWT_SECRET"] = v["jwt"]
        if a == "product":
            env["REDIS_URL"] = f"redis://:{v['redis']}@redis:6379"
        if a in ["payment", "provisioning"]:
            env["RABBITMQ_URLS"] = ",".join(
                f"amqp://app:{v['amqp']}@{b}:5672/hosting" for b in BROKERS
            )
        if a == "auth":
            env["ADMIN_PASSWORD"] = v["admin"]
        secret(a, env)
    config_files()


def config_files():
    from cluster import config

    config(
        "pg",
        [
            "db/" + f
            for f in ["start.sh", "init.sql", "first.sh", "rbac.sql", "grants.sql"]
        ],
    )
    config("rabbit", ["rabbitmq/final.conf"])


def persistent(name, c, path):
    spec = podspec(c)
    spec.update(restartPolicy="Never", hostname=name, enableServiceLinks=False)
    mount(spec, name, path, "persistentVolumeClaim")
    pod = obj("Pod", name, spec=spec)
    pod["metadata"]["labels"] = dict(app=name, tier="data")
    return pod


def replace(pod):
    name = pod["metadata"]["name"]
    phase = running(name)
    if phase in ["Failed", "Succeeded"]:
        k("delete", "pod", name)
    elif phase:
        return
    apply(pod)


def postgres(name, source=None, folder="main"):
    env = dict(PGDATA="/data/" + folder, POSTGRES_DB="hosting")
    if source:
        env["SOURCE"] = source
    c = container(
        name,
        "postgres:16-alpine",
        env,
        command=["sh", "/config/start.sh"],
        envFrom=[dict(secretRef=dict(name="pg-init"))],
        readinessProbe=dict(tcpSocket=dict(port=5432), periodSeconds=2),
        resources=dict(requests=dict(memory="90Mi")),
    )
    pod = persistent(name, c, "/data")
    mount(pod["spec"], "pg", "/config")
    mount(pod["spec"], "pg", "/docker-entrypoint-initdb.d/first.sh", sub="first.sh")
    replace(pod)


def broker(name):
    env = dict(
        RABBITMQ_NODENAME="rabbit@" + name,
        RABBITMQ_SERVER_ADDITIONAL_ERL_ARGS="+S 2:2 +sbwt none +sbwtdcpu none +sbwtdio none",
        ERL_FLAGS="+S 2:2",
    )
    c = container(
        name,
        "rabbitmq:4.2-management-alpine",
        env,
        envFrom=[dict(secretRef=dict(name="broker"))],
        command=[
            "sh",
            "-ec",
            """umask 077
echo "$RABBITMQ_ERLANG_COOKIE" > /var/lib/rabbitmq/.erlang.cookie
chown rabbitmq:rabbitmq /var/lib/rabbitmq/.erlang.cookie
echo '[rabbitmq_management,rabbitmq_prometheus].' > /etc/rabbitmq/enabled_plugins
exec docker-entrypoint.sh rabbitmq-server""",
        ],
        readinessProbe=dict(tcpSocket=dict(port=5672), periodSeconds=3),
        resources=dict(requests=dict(memory="200Mi")),
    )
    pod = persistent(name, c, "/var/lib/rabbitmq")
    mount(
        pod["spec"], "rabbit", "/etc/rabbitmq/conf.d/50-hosting.conf", sub="final.conf"
    )
    replace(pod)


def ctl(name, *args):
    return execute(name, "rabbitmqctl", "-q", *args)


def start():
    for name in ["pg-a", "pg-b"] + BROKERS:
        volume(name)
        service(name, [5432] if name.startswith("pg") else [4369, 25672, 5672, 15692])
    if not k("get", "svc", "pg-write", "--ignore-not-found", "-o", "name"):
        if running("pg-a") or running("pg-b"):
            raise RuntimeError("Missing writer selector")
        service("pg-write", [5432], dict(app="pg-a"))
    a = primary()
    b = standby(a)
    folders = folders_now()
    for name in BROKERS:
        broker(name)
    service("redis", [6379])
    deploy(
        "redis",
        "data",
        podspec(
            container(
                "redis",
                "redis:7-alpine",
                envFrom=[dict(secretRef=dict(name="redis"))],
                command=[
                    "sh",
                    "-c",
                    'exec redis-server --requirepass "$REDIS_PASSWORD" --save ""',
                ],
            )
        ),
    )
    postgres(a, folder=folders[a])
    ready(a)
    if sql(a, "select pg_is_in_recovery()") != "f":
        raise RuntimeError("Writer in recovery")
    postgres(b, a, folders[b])
    ready(b)
    if sql(b, "select pg_is_in_recovery()") != "t":
        raise RuntimeError("Unexpected second primary")
    until(lambda: sql(a, "select state from pg_stat_replication") == "streaming")
    ready(*BROKERS)
    nodes = ctl("rmq1", "eval", "nodes().")
    if not all("rabbit@" + n in nodes for n in BROKERS[1:]):
        raise RuntimeError("RabbitMQ cluster incomplete")
    if "hosting" not in ctl("rmq1", "list_vhosts", "name").splitlines():
        ctl("rmq1", "add_vhost", "hosting")
    if not any(
        row.startswith("app\t") for row in ctl("rmq1", "list_users").splitlines()
    ):
        execute("rmq1", "rabbitmqctl", "add_user", "app", data=creds()["amqp"] + "\n")
    rule = "^(orders|provisioning_queue)$"
    ctl("rmq1", "set_permissions", "-p", "hosting", "app", rule, rule, rule)


def folders_now():
    p = STATE / "folders.json"
    return json.loads(p.read_text()) if p.exists() else {"pg-a": "main", "pg-b": "main"}
