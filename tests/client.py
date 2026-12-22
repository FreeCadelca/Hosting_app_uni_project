"""Small HTTPS client executed inside temporary client pods. No access to Kubernetes API."""

import concurrent.futures
import json
import ssl
import sys
import time
import urllib.request
import urllib.error

ctx = ssl.create_default_context(cafile="/ca/root.pem")


def request(args):
    path, method, headers, body = args
    req = urllib.request.Request(
        "https://edge:8443" + path,
        method=method,
        headers=headers,
        data=body.encode() if body is not None else None,
    )
    try:
        res = urllib.request.urlopen(req, timeout=32, context=ctx)
    except urllib.error.HTTPError as error:
        res = error
    with res:
        try:
            data = json.load(res)
        except ValueError:
            data = None
        return [
            res.status,
            res.headers.get("X-Request-ID"),
            res.headers.get("X-Served-By"),
            res.headers.get("Retry-After"),
            data,
        ]


args = {"samples": int(sys.argv[1])} if len(sys.argv) > 1 else json.load(sys.stdin)
if "samples" in args:
    time.sleep(4)  # let the new client NetworkPolicy take effect
    start = time.monotonic()
    ok = 0
    for i in range(args["samples"]):
        try:
            code, _, _, _, data = request(["/api/products/plans", "GET", {}, None])
            if code == 200 and len(data) == 3:
                ok += 1
        except Exception:
            pass
        print(
            json.dumps(
                dict(sample=i + 1, ok=ok, elapsed=round(time.monotonic() - start, 1))
            ),
            flush=True,
        )
        time.sleep(max(0, start + (i + 1) * 10 - time.monotonic()))
    print(
        json.dumps(
            dict(samples=i + 1, ok=ok, seconds=round(time.monotonic() - start, 1))
        )
    )
else:
    with concurrent.futures.ThreadPoolExecutor(max_workers=args["workers"]) as pool:
        print(json.dumps(list(pool.map(request, args["requests"]))))
