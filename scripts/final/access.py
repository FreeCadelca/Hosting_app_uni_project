import subprocess
import time
import ssl
import socket
from cluster import K, STATE, k, verify

verify()
while True:
    ports = ["8443"]
    mode = (STATE / "mode").read_text()
    if mode != "core":
        ports.extend(["8444", "8445"])
    if mode == "full":
        ports.append("8446")
    uid = k(
        "get",
        "endpoints",
        "edge",
        "-o",
        "jsonpath={.subsets[0].addresses[0].targetRef.uid}",
        check=False,
    )
    proc = subprocess.Popen(
        [*K, "port-forward", "--address", "127.0.0.1", "deployment/edge", *ports]
    )
    try:
        time.sleep(1)
        if proc.poll() is None:
            ctx = ssl.create_default_context(cafile=str(STATE / "ca/root.pem"))
            with socket.create_connection(("127.0.0.1", 8443), timeout=4) as sock:
                with ctx.wrap_socket(sock, server_hostname="localhost") as https:
                    print(
                        "https://localhost:8443",
                        https.version(),
                        https.getpeercert()["serialNumber"],
                    )
            while proc.poll() is None and mode == (STATE / "mode").read_text():
                time.sleep(3)
                current = k(
                    "get",
                    "endpoints",
                    "edge",
                    "-o",
                    "jsonpath={.subsets[0].addresses[0].targetRef.uid}",
                    check=False,
                )
                if current != uid:
                    break
    except (ConnectionError, TimeoutError, ssl.SSLEOFError):
        pass
    finally:
        proc.terminate()
        proc.wait()
    time.sleep(2)
