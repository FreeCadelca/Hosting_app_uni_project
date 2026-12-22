"""Loopback HTTPS fixture. Check the HEC wire format without retaining any log bodies."""

import http.server
import json
import re
import ssl
from collections import Counter

counts = Counter()
events = Counter()
k6 = {}
decoder = json.JSONDecoder()


def check_batch(text):
    while text:
        record, end = decoder.raw_decode(text)
        text = text[end:].lstrip()
        assert record["index"] == "hosting" and record["sourcetype"] == "_json", (
            "destination"
        )
        event = record["event"]
        assert isinstance(event, dict), "format"
        assert (
            not {
                "password",
                "root_password",
                "access_token",
                "authorization",
                "body",
                "log",
                "email",
            }
            & event.keys()
        ), "private field"
        assert not re.search(
            r"(?i)bearer |amqp://|postgresql://|@hosting[.]test", json.dumps(event)
        ), "private value"
        source = event["pod"] + "/" + event["component"]
        counts[source] += 1
        if event["component"] == "k6" and event.get("requests", 0) > 0:
            k6[source] = event["requests"]
        if event["component"] == "edge" and event["event"] in (
            "access",
            "waf_rate",
            "waf_block",
        ):
            events[event["event"]] += 1


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        try:
            assert self.path.rstrip("/") in (
                "/services/collector",
                "/services/collector/event",
            ), "endpoint"
            assert self.headers["Authorization"] == "Splunk test-only", "authorization"
            check_batch(
                self.rfile.read(int(self.headers["Content-Length"])).decode().strip()
            )
        except Exception as error:
            print(
                "REJECT",
                type(error).__name__,
                str(error) if isinstance(error, AssertionError) else "",
                flush=True,
            )
            self.send_error(400)
            return
        print(
            json.dumps(
                dict(tls=self.connection.version(), sources=counts, edge=events, k6=k6)
            ),
            flush=True,
        )
        body = b'{"text":"Success","code":0}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain("/tls/tls.crt", "/tls/tls.key")
server = http.server.HTTPServer(("127.0.0.1", 8088), Handler)
server.socket = context.wrap_socket(server.socket, server_side=True)
server.serve_forever()
