"""Build an offline source bundle, never copying the cluster, credentials or dumps."""

from pathlib import Path
import json
import zipfile
from cluster import ROOT, STATE

files = {Path("README.md"), Path(".dockerignore"), Path(".gitignore")}
for glob in (
    "services/*/Dockerfile",
    "services/*/requirements.txt",
    "services/*/app/*.py",
    "services/common.py",
    "nginx/frontend/index.html",
    "nginx/nginx.conf.template",
    "nginx/rate.js",
    "nginx/rules.conf",
    "haproxy/*.cfg",
    "db/init.sql",
    "db/grants.sql",
    "db/rbac.sql",
    "db/first.sh",
    "db/start.sh",
    "rabbitmq/final.conf",
    "monitoring/*.conf",
    "monitoring/*.y*ml",
    "monitoring/*.lua",
    "monitoring/splunk/*.conf",
    "monitoring/splunk/*.meta",
    "k8s/*.yaml",
    "scripts/final/*.py",
    "scripts/final/*.sh",
    "tests/*.py",
    "tests/*.js",
    "tests/predefense.sql",
    "docs/final/*.md",
    "docs/final/evidence/*.png",
    "docs/final/evidence/*.txt",
    "docs/final/evidence/*.csv",
):
    files.update(Path(".").glob(glob))
# Also catch a credential accidentally pasted into a report or test fixture.
values = STATE / "values.json"
private = (
    [v.encode() for v in json.loads(values.read_text()).values()]
    if values.exists()
    else []
)
target = STATE / "hosting-final.zip"
tmp = target.with_suffix(".zip.tmp")
with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as archive:
    for path in sorted(files):
        if not path.is_file() or path.is_symlink() or path.resolve() != ROOT / path:
            raise ValueError(path)
        content = path.read_bytes()
        if any(value in content for value in private) or (
            b"-----BEGIN " + b"PRIVATE KEY-----" in content
        ):
            raise ValueError(f"Private material in {path}")
        archive.writestr("hosting-final/" + str(path), content)
tmp.replace(target)
print(target, len(files), "files")
