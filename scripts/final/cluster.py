"""Operations restricted to the locally created test namespace."""

import contextlib
import fcntl
import json
import os
from pathlib import Path
import subprocess as sp
import time

ROOT = Path(__file__).resolve().parents[2]
os.chdir(ROOT)
os.umask(0o077)
STATE = ROOT / ".final"
STATE.mkdir(exist_ok=True)
os.environ["PATH"] = str(STATE / "bin") + ":" + os.environ["PATH"]
os.environ["KUBECONFIG"] = str(STATE / "config")
CLUSTER = "hosting-final"
NODE = "k3d-hosting-final-server-0"
K = ["kubectl", "--context", "k3d-hosting-final", "-n", "hosting"]
APPS = "auth product management payment provisioning".split()
BROKERS = ["rmq1", "rmq2", "rmq3"]


def run(*args, data=None, check=True, quiet=False):
    result = sp.run(
        args, input=data, text=True, stdout=sp.PIPE, stderr=sp.PIPE if quiet else None
    )
    if check and result.returncode:
        raise RuntimeError(f"{args[0]} {args[1]} failed ({result.returncode})")
    return result.stdout.strip()


def k(*args, **kw):
    return run(*K, *args, **kw)


def get(kind, *args):
    return json.loads(k("get", kind, *args, "-o", "json"))


def execute(pod, *args, **kw):
    return k("exec", "-i", pod, "--", *args, **kw)


def sql(pod, query, db="hosting"):
    return execute(
        pod,
        "psql",
        "-XAtq",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        "postgres",
        "-d",
        db,
        data=query,
    )


def until(test, seconds=100):
    end = time.monotonic() + seconds
    while True:
        try:
            if value := test():
                return value
        except RuntimeError:
            pass
        if time.monotonic() >= end:
            raise TimeoutError(test.__name__)
        time.sleep(2)


@contextlib.contextmanager
def lock():
    with (STATE / "lock").open("w") as file:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def verify():
    server = k(
        "config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}"
    )
    if server != "https://127.0.0.1:16443":
        raise RuntimeError("Unexpected cluster endpoint")
    uid = get("namespace", "hosting")["metadata"]["uid"]
    if (
        uid != (STATE / "uid").read_text().strip()
        or get("node", NODE)["metadata"]["name"] != NODE
    ):
        raise RuntimeError("Wrong namespace or node")


def create():
    endpoint = run(
        "docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"
    )
    if not endpoint.startswith("unix://") or os.getenv("DOCKER_HOST"):
        raise RuntimeError("Use a local Docker context")
    if not (STATE / "uid").exists():
        if CLUSTER in run("k3d", "cluster", "list") or (STATE / "config").exists():
            raise RuntimeError("Unrecognised cluster or missing local state")
        sp.check_call(
            [
                "k3d",
                "cluster",
                "create",
                CLUSTER,
                "--api-port",
                "127.0.0.1:16443",
                "--no-lb",
                "--kubeconfig-update-default=false",
                "--kubeconfig-switch-context=false",
                "--k3s-arg",
                "--disable=traefik,servicelb@server:0",
                "--timeout",
                "10m",
            ]
        )
        (STATE / "config").write_text(run("k3d", "kubeconfig", "get", CLUSTER) + "\n")
        k("create", "namespace", "hosting")
        (STATE / "uid").write_text(get("namespace", "hosting")["metadata"]["uid"])
    verify()


def obj(kind, name, **fields):
    api = {
        "Deployment": "apps/v1",
        "DaemonSet": "apps/v1",
        "Job": "batch/v1",
        "NetworkPolicy": "networking.k8s.io/v1",
        "ClusterRole": "rbac.authorization.k8s.io/v1",
        "ClusterRoleBinding": "rbac.authorization.k8s.io/v1",
    }
    return dict(
        apiVersion=api.get(kind, "v1"), kind=kind, metadata=dict(name=name), **fields
    )


def apply(resource):
    return k(
        "apply",
        "--server-side",
        "--field-manager=hosting",
        "-f",
        "-",
        data=json.dumps(resource),
    )


def config(name, files):
    apply(
        obj("ConfigMap", name, data={Path(f).name: Path(f).read_text() for f in files})
    )


def service(name, ports, selector=None, headless=False):
    spec = dict(
        selector=selector or dict(app=name),
        ports=[dict(name=f"tcp-{p}", port=p) for p in ports],
    )
    if name in BROKERS:
        spec["publishNotReadyAddresses"] = True
    if headless:
        spec["clusterIP"] = "None"
    apply(obj("Service", name, spec=spec))


def container(name, image, env=None, **fields):
    c = dict(name=name, image=image, imagePullPolicy="IfNotPresent", **fields)
    if env:
        c["env"] = [dict(name=a, value=b) for a, b in env.items()]
    return c


def mount(spec, source, path, kind="configMap", index=0, sub=None):
    key = {
        "configMap": "name",
        "secret": "secretName",
        "persistentVolumeClaim": "claimName",
    }[kind]
    label = "vol" + str(len(spec.setdefault("volumes", [])))
    spec["volumes"].append({"name": label, kind: {key: source}})
    entry = dict(name=label, mountPath=path)
    if sub:
        entry["subPath"] = sub
    spec["containers"][index].setdefault("volumeMounts", []).append(entry)


def podspec(*containers):
    return dict(containers=list(containers), automountServiceAccountToken=False)


def deploy(name, tier, spec, count=1, revision="1"):
    labels = dict(app=name, tier=tier)
    template = dict(
        metadata=dict(labels=labels, annotations=dict(revision=revision)), spec=spec
    )
    apply(
        obj(
            "Deployment",
            name,
            spec=dict(
                replicas=count,
                selector=dict(matchLabels=dict(app=name)),
                strategy=dict(type="Recreate"),
                template=template,
            ),
        )
    )


def ready(*names):
    for name in names:
        print("Waiting:", name, flush=True)
        if name.startswith("deployment/"):
            k("rollout", "status", name, "--timeout=1200s")
        else:
            k("wait", "--for=condition=Ready", "pod/" + name, "--timeout=1200s")


def volume(name, size="1Gi"):
    apply(
        obj(
            "PersistentVolumeClaim",
            name,
            spec=dict(
                accessModes=["ReadWriteOnce"],
                resources=dict(requests=dict(storage=size)),
            ),
        )
    )


def primary():
    name = get("svc", "pg-write")["spec"]["selector"]["app"]
    if name not in ("pg-a", "pg-b"):
        raise RuntimeError("Unknown writer")
    return name


def standby(writer):
    return "pg-b" if writer == "pg-a" else "pg-a"


def running(name):
    return k("get", "pod", name, "--ignore-not-found", "-o", "jsonpath={.status.phase}")


def creds():
    return json.loads((STATE / "values.json").read_text())
