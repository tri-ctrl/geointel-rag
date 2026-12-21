"""Run against the isolated, provider-disabled API and Celery containers in the runbook."""

import json
import subprocess
from pathlib import Path

from browser import compose, sign_in
from playwright.sync_api import expect, sync_playwright


def check():
    if not __debug__:
        raise SystemExit("Assertions required")
    for name in ("geo004-check-api", "geo004-check-worker"):
        subprocess.run(
            [
                "docker",
                "exec",
                name,
                "python",
                "-c",
                "import os; assert os.environ['PGDATABASE']=='geo004_test' and not os.environ['OPENAI_API_KEY'] and os.environ['FCSC_PROVIDER_ALLOWED']=='false'",
            ],
            check=True,
        )
    port = subprocess.check_output(
        ["docker", "port", "geo004-check-api", "8000"], text=True
    ).strip()
    assert port.startswith("127.0.0.1:")
    target = "http://" + port
    origin = "http://" + compose("port", "api", "8000")
    issuer = "http://" + compose("port", "keycloak", "8080")
    assert all(url.startswith("http://127.0.0.1:") for url in (origin, issuer))
    report = next(
        r
        for r in json.loads(Path("data/sources.json").read_text())
        if r["kind"] == "report"
    )
    pdf = Path("data/raw") / (report["sha256"] + ".pdf")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(reduced_motion="reduce")

        # Preserve the registered OIDC redirect origin and send data operations
        # to the isolated API. The login redirect loads the deployed app shell.
        def forward(route):
            endpoint = target + route.request.url[len(origin) :]
            route.fulfill(response=route.fetch(url=endpoint, timeout=60000))

        page.route(origin + "/**", forward)
        sign_in(page, origin, issuer, "analyst-a")
        page.click('[data-page="sources"]')
        expect(page.locator("#refreshJobs")).to_be_visible()
        page.set_input_files(
            "#pdf",
            {
                "name": pdf.name,
                "mimeType": "application/pdf",
                "buffer": pdf.read_bytes(),
            },
        )
        with page.expect_response("**/documents") as submission:
            page.click("#upload")
        assert submission.value.status == 202, submission.value.status
        job = submission.value.json()
        assert job["sha256"] == report["sha256"]
        expect(page.locator("#uploadStatus")).to_contain_text(
            "not configured", timeout=60000
        )
        expect(page.locator("#retryJob")).to_be_visible()
        with page.expect_response("**/jobs/*/events", timeout=60000) as events:
            page.click("#retryJob")
        assert events.value.headers["content-type"].startswith("text/event-stream")
        assert events.value.headers["cache-control"] == "no-store"
        assert "event: job" in events.value.text()
        expect(page.locator("#uploadStatus")).to_contain_text(
            "not configured", timeout=60000
        )
        with page.expect_response("**/documents") as duplicate:
            page.click("#upload")
        assert (
            duplicate.value.json()["duplicate"]
            and duplicate.value.json()["id"] == job["id"]
        )
        expect(page.locator("#retryJob")).to_be_visible()
        page.screenshot(path=".venv/screens/identity/job-error.png", full_page=True)
        page.select_option("#workspace", index=1)
        expect(page.locator("#retryJob")).to_be_hidden()
        page.click("#refreshJobs")
        expect(page.locator("#uploadStatus")).to_contain_text("No indexing job")
        page.select_option("#workspace", index=0)
        page.click("#refreshJobs")
        expect(page.locator("#uploadStatus")).to_contain_text("not configured")
        page.click("#logout")
        expect(page.locator("#account")).to_contain_text("Sign in to access")
        print(
            "Original PDF, job stream, disabled provider, retry, duplicate, private lookup and logout passed."
        )
        browser.close()


if __name__ == "__main__":
    check()
