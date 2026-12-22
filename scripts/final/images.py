from hashlib import sha256
from pathlib import Path
import subprocess as sp
import os
from cluster import APPS, NODE, run, verify

WAF = "owasp/modsecurity-crs:nginx-alpine@sha256:ca3f39c5032186456ee9ada762977e43ab6351b2409119234da24d0bb8f5cdfe"
HA = "haproxy:3.2-alpine"
K6 = "grafana/k6:1.2.3"


def import_image(image):
    endpoint = run(
        "docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"
    )
    if os.getenv("DOCKER_HOST") or not endpoint.startswith("unix://"):
        raise RuntimeError("Local Docker only")
    if image in run("docker", "exec", NODE, "crictl", "images", "-o", "json"):
        return
    arch = run("docker", "exec", NODE, "uname", "-m")
    platform = {"aarch64": "linux/arm64", "x86_64": "linux/amd64"}[arch]
    if sp.run(
        ["docker", "image", "inspect", image], stdout=sp.DEVNULL, stderr=sp.DEVNULL
    ).returncode:
        sp.check_call(["docker", "pull", image])
    with sp.Popen(
        ["docker", "image", "save", "--platform", platform, image.split("@")[0]],
        stdout=sp.PIPE,
    ) as stream:
        sp.check_call(
            ["docker", "exec", "-i", NODE, "ctr", "images", "import", "-"],
            stdin=stream.stdout,
        )
        if stream.wait():
            raise RuntimeError("Image export failed")


def digest(paths):
    h = sha256()
    for path in sorted(paths):
        h.update(str(path).encode())
        h.update(Path(path).read_bytes())
    return h.hexdigest()[:16]


def build(name):
    folder = Path("services") / name
    version = digest(
        [
            folder / "Dockerfile",
            folder / "requirements.txt",
            Path("services/common.py"),
            *(folder / "app").glob("*.py"),
        ]
    )
    tag = "hosting-" + name + ":" + version
    print(tag, flush=True)
    if sp.run(
        ["docker", "image", "inspect", tag], stdout=sp.DEVNULL, stderr=sp.DEVNULL
    ).returncode:
        sp.check_call(
            [
                "docker",
                "build",
                "--provenance=false",
                "-t",
                tag,
                "-f",
                str(folder / "Dockerfile"),
                ".",
            ]
        )
    import_image(tag)
    return tag


if __name__ == "__main__":
    verify()
    for app in APPS:
        build(app)


def pinned(image):
    ref, digest = image.split("@sha256:")
    local = "hosting-" + ref.split("/")[-1].split(":")[0] + ":" + digest[:16]
    if sp.run(
        ["docker", "image", "inspect", local], stdout=sp.DEVNULL, stderr=sp.DEVNULL
    ).returncode:
        if sp.run(
            ["docker", "image", "inspect", image], stdout=sp.DEVNULL, stderr=sp.DEVNULL
        ).returncode:
            sp.check_call(["docker", "pull", image])
        sp.check_call(["docker", "tag", image, local])
    import_image(local)
    return local
