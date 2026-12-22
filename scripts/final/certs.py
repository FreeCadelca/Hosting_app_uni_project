"""Private teaching CA. All private material stays under .final."""

import secrets
from cluster import STATE, run, k, ready
from data import secret

CA = STATE / "ca"
ROOT_CERT = CA / "root.pem"
CRL = CA / "root.crl"


def ssl(*args):
    return run("openssl", *map(str, args))


def ca(*args):
    return ssl("ca", "-batch", "-config", CA / "openssl.cnf", *args)


def issue(name):
    prefix = CA / (name + "-" + secrets.token_hex(5))
    key = prefix.with_suffix(".key")
    csr = prefix.with_suffix(".csr")
    crt = prefix.with_suffix(".pem")
    ssl(
        "req",
        "-new",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        key,
        "-out",
        csr,
        "-subj",
        "/CN=" + name,
    )
    ca("-extensions", name, "-in", csr, "-out", crt, "-notext")
    host = "localhost" if name == "edge" else name
    print(ssl("verify", "-CAfile", ROOT_CERT, "-verify_hostname", host, crt))
    if ssl("pkey", "-in", key, "-pubout") != ssl(
        "x509", "-in", crt, "-pubkey", "-noout"
    ):
        raise ValueError("Key mismatch")
    return crt


def install(name, crt):
    key = crt.with_suffix(".key")
    fields = {"tls.crt": crt.read_text(), "tls.key": key.read_text()}
    if name == "splunk":
        fields["hec.pem"] = crt.read_text() + key.read_text() + ROOT_CERT.read_text()
    secret(name + "-tls", fields)
    (CA / name).write_text(crt.name)


def init():
    CA.mkdir(exist_ok=True)
    if not ROOT_CERT.exists():
        (CA / "index").touch()
        (CA / "serial").write_text("1000\n")
        (CA / "openssl.cnf").write_text(f"""[ ca ]
default_ca = local
[ local ]
dir = "{CA}"
database = $dir/index
new_certs_dir = $dir
certificate = $dir/root.pem
private_key = $dir/root.key
serial = $dir/serial
default_md = sha256
default_days = 180
default_crl_days = 30
unique_subject = no
policy = names
[ names ]
commonName = supplied
[ edge ]
subjectAltName = DNS:localhost,IP:127.0.0.1,DNS:edge,DNS:edge.hosting.svc.cluster.local
basicConstraints = critical,CA:false
extendedKeyUsage = serverAuth
[ splunk ]
subjectAltName = DNS:splunk,DNS:splunk.hosting.svc.cluster.local
basicConstraints = critical,CA:false
extendedKeyUsage = serverAuth
""")
        ssl(
            "req",
            "-new",
            "-x509",
            "-newkey",
            "rsa:3072",
            "-nodes",
            "-days",
            "730",
            "-subj",
            "/CN=Hosting lab CA",
            "-addext",
            "basicConstraints=critical,CA:true",
            "-addext",
            "keyUsage=critical,keyCertSign,cRLSign",
            "-keyout",
            CA / "root.key",
            "-out",
            ROOT_CERT,
        )
    for name in ["edge", "splunk"]:
        f = CA / name
        install(name, CA / f.read_text() if f.exists() else issue(name))
    from cluster import config

    config("lab-ca", [ROOT_CERT])


def rotate():
    old = CA / (CA / "edge").read_text()
    new = issue("edge")
    for path in (old, new):
        print(
            ssl(
                "x509",
                "-in",
                path,
                "-noout",
                "-serial",
                "-dates",
                "-ext",
                "subjectAltName",
            )
        )
    install("edge", new)
    k("rollout", "restart", "deployment/edge")
    ready("deployment/edge")
    ca("-revoke", old, "-crl_reason", "superseded")
    ca("-gencrl", "-out", CRL)
    import subprocess

    args = [
        "openssl",
        "verify",
        "-CAfile",
        ROOT_CERT,
        "-CRLfile",
        CRL,
        "-crl_check",
        "-verify_hostname",
        "localhost",
    ]
    result = subprocess.run(args + [old], capture_output=True, text=True)
    if not result.returncode or "certificate revoked" not in result.stderr.lower():
        raise RuntimeError("CRL verification failed")
    print("Old certificate revoked", run(*args, new))
