"""Check the chain and hostname, then pin exactly the verified key in an isolated Chromium."""

import sys
import json
import base64
import hashlib
import os
from pathlib import Path
import secrets
import socket
import ssl
import subprocess
from urllib.parse import urlparse
from playwright.sync_api import expect, sync_playwright

url = os.getenv("BASE_URL", "https://localhost:8443")
dashboard = "--grafana" in sys.argv
if dashboard:
    url = "https://localhost:8444"
target = urlparse(url)
assert target.hostname in ("localhost", "127.0.0.1") and target.scheme == "https"
ctx = ssl.create_default_context(cafile=os.getenv("CA_FILE", ".final/ca/root.pem"))
with socket.create_connection((target.hostname, target.port), timeout=4) as raw:
    with ctx.wrap_socket(raw, server_hostname=target.hostname) as sock:
        der = sock.getpeercert(binary_form=True)
        print(sock.version(), sock.getpeercert()["serialNumber"])
key = subprocess.check_output(
    ["openssl", "x509", "-inform", "DER", "-pubkey", "-noout"], input=der
)
spki = subprocess.check_output(
    ["openssl", "pkey", "-pubin", "-outform", "DER"], input=key
)
pin = base64.b64encode(hashlib.sha256(spki).digest()).decode()
with sync_playwright() as pw:
    opts = {"args": ["--ignore-certificate-errors-spki-list=" + pin]}
    if os.getenv("BROWSER"):
        opts["executable_path"] = os.environ["BROWSER"]
    browser = pw.chromium.launch(**opts)
    if dashboard:
        page = browser.new_page(viewport=dict(width=1800, height=1490))
        page.goto(url + "/login", wait_until="domcontentloaded")
        page.locator("input[name=user]").fill("admin")
        page.locator("input[name=password]").fill(
            json.loads(Path(".final/values.json").read_text())["panel"]
        )
        page.locator("button[type=submit]").first.click()
        page.wait_for_url(lambda u: "login" not in u, timeout=16000)
        page.goto(
            url + "/d/hosting/hosting-service?from=now-30m&to=now&kiosk",
            wait_until="domcontentloaded",
        )
        page.get_by_text("Кеш каталога", exact=True).first.wait_for(timeout=30000)
        expect(page.locator("canvas")).to_have_count(12, timeout=30000)
        expect(page.get_by_text("No data", exact=True)).to_have_count(0, timeout=15000)
        page.screenshot(path=".final/grafana.png", full_page=True)
        print(
            "Dashboard",
            page.locator("canvas").count(),
            "canvases",
            page.get_by_text("No data", exact=True).count(),
            "empty panels",
        )
        browser.close()
        sys.exit(0)
    page = browser.new_page(viewport=dict(width=1200, height=780))
    replies = []

    def record(res):
        print(
            res.status,
            urlparse(res.url).path,
            res.headers.get("x-request-id"),
            flush=True,
        )
        replies.append(res.status)

    page.on("response", record)
    errors = []
    page.on("pageerror", lambda e: errors.append(e.name))
    page.goto(url, wait_until="networkidle")
    page.screenshot(path=".final/sign-in.png")
    email = "demo-" + secrets.token_hex(4) + "@hosting.test"
    page.fill("#email", email)
    page.fill("#password", secrets.token_hex(10))
    page.click("#btn-register")
    page.get_by_role("button", name="Order", exact=True).first.click(timeout=6500)
    page.click("#btn-pay")
    page.locator(".status-active").wait_for(timeout=26000)
    print(page.locator("#notification-app").inner_text())
    page.locator("#user-info").evaluate("el=>el.style.visibility='hidden'")
    page.screenshot(path=".final/active.png")
    page.set_viewport_size(dict(width=390, height=844))
    page.screenshot(path=".final/mobile.png", full_page=True)
    assert 0 < len(replies) <= 10 and set(replies) == {200}
    if "--roles" in sys.argv:
        # All local browser windows share the IP seen by the WAF.
        page.set_viewport_size(dict(width=1200, height=780))
        page.wait_for_timeout(61000)
        replies.clear()
        admin = browser.new_page()
        admin.on("response", record)
        admin.on("pageerror", lambda e: errors.append(e.name))
        admin.goto(url)
        admin.fill("#email", "admin@hosting.test")
        admin.fill(
            "#password", json.loads(Path(".final/values.json").read_text())["admin"]
        )
        admin.click("#btn-login")
        admin.select_option("#users", label=email)
        role = "demo_" + secrets.token_hex(4)
        admin.fill("#role-name", role)
        admin.get_by_role("button", name="Create empty role").click()
        expect(admin.locator("#roles option:checked")).to_have_text(role)

        def permission(name, grant):
            box = admin.get_by_role("checkbox", name=name)
            box.click()
            expect(box).to_be_enabled()
            expect(box).to_be_checked(checked=grant)

        permission("servers.read", True)
        permission("servers.control", True)
        admin.click("#assign")
        expect(admin.locator("#notification-app")).to_have_text("Role assigned.")
        page.get_by_role("button", name="Stop", exact=True).click()
        expect(page.locator(".status-stopped")).to_be_visible()
        assert len(replies) <= 10 and set(replies) == {200}
        page.wait_for_timeout(61000)
        replies.clear()
        permission("servers.control", False)
        start = page.get_by_role("button", name="Start", exact=True)
        start.click()
        expect(page.locator("#notification-app")).to_have_text("Permission denied")
        page.get_by_role("button", name="Refresh").click()
        expect(page.locator(".status-stopped")).to_be_visible()
        expect(page.locator("#notification-app")).to_have_text("")
        permission("servers.control", True)
        start.click()
        expect(page.locator(".status-active")).to_be_visible()
        admin.select_option("#roles", label="client")
        admin.click("#assign")
        expect(admin.locator("#notification-app")).to_have_text("Role assigned.")
        assert replies == [200, 403, 200, 200, 200, 200]
        print(
            "PASS browser permissions: revoked, read, granted, active, client restored"
        )
    assert not errors, errors
    browser.close()
