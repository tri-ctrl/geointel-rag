"""Run from the project root with Playwright and Chrome. Local dev only.

By default both libraries must be empty. --indexed runs one paid question for
analyst-a against the already indexed PDF. Tokens stay in memory.
"""

import argparse
import hashlib
import json
import re
import subprocess
from pathlib import Path
from time import perf_counter
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright


def compose(*args):
    try:
        return subprocess.check_output(["docker", "compose", *args], text=True).strip()
    except subprocess.CalledProcessError as exc:
        raise SystemExit(f"Compose {args[0]} failed. Browser check stopped.") from exc


def sign_in(page, origin, issuer, name):
    page.goto(origin)
    expect(page.locator("#login")).to_be_enabled()
    page.click("#login")
    page.locator("#username").wait_for(timeout=12000)
    url = urlsplit(page.url)
    assert url.scheme + "://" + url.netloc == issuer
    params = parse_qs(url.query)
    assert params["code_challenge_method"] == ["S256"]
    assert params["response_type"] == ["code"]
    key = name.upper().replace("-", "_") + "_PASSWORD"
    password = re.search(rf"^{key}=(.+)$", Path(".env").read_text(), re.MULTILINE)
    if not password:
        raise SystemExit("Missing local development login")
    page.fill("#username", name)
    page.locator("#password").evaluate(
        "(field,value) => {field.value=value}", password[1]
    )
    with page.expect_response(origin + "/workspaces", timeout=15000) as response:
        page.click("#kc-login")
    assert response.value.ok, response.value.status
    assert response.value.headers.get("cache-control") == "no-store"
    expect(page.locator("#account")).to_contain_text(name)
    expect(page.locator("#workspace option")).to_have_count(2)
    assert page.url == origin + "/"
    scopes = [(r["tenant_id"], r["workspace_id"]) for r in response.value.json()]
    assert scopes[0] == ("development", "main")
    assert scopes[1] == (
        ("development", "review") if name == "analyst-a" else ("secondary", "main")
    )
    assert page.evaluate("localStorage.length + sessionStorage.length") == 0
    print(name, "PKCE sign-in passed", scopes, flush=True)
    return response.value.request.header_value("authorization").removeprefix("Bearer ")


def audit(tokens, mode):
    """Do not expose access tokens in arguments, environment or files."""
    command = ["docker", "compose", "run", "--rm", "--no-deps", "-T"]
    evaluation = mode in ("baseline", "evaluate", "evaluate-indexed")
    module = "tests.storage_probe" if mode == "storage" else "tests.live_report"
    if mode not in ("live", "evaluate-indexed"):
        command.extend(["-e", "OPENAI_API_KEY=", "-e", "FCSC_PROVIDER_ALLOWED=false"])
    if evaluation:
        module = "tests.evaluate"
        command.extend(["-v", f"{Path.cwd()}/data/reviews:/srv/data/reviews:ro"])
        if mode != "evaluate-indexed":
            command.extend(["-e", "PGDATABASE=geo003_test"])
    command.extend(
        [
            "-v",
            f"{Path.cwd()}/tests:/srv/tests:ro",
            "-v",
            f"{Path.cwd()}/data/raw:/srv/data/raw:ro",
            "api",
            "python",
            "-m",
            module,
        ]
    )
    if mode == "baseline":
        command.append("--baseline-only")
    elif mode == "evaluate-indexed":
        command.append("--indexed")
    elif mode not in {"live", "storage", "evaluate"}:
        command.append("--" + mode)
    subprocess.run(command, input=json.dumps(tokens), text=True, check=True)


def indexed_check(page, captures, second):
    """Verify the same report can be reselected without another embedding batch."""
    report = next(
        r
        for r in json.loads(Path("data/sources.json").read_text())
        if r["kind"] == "report"
    )
    pdf = Path("data/raw") / (report["sha256"] + ".pdf")
    assert hashlib.sha256(pdf.read_bytes()).hexdigest() == report["sha256"]
    question = (
        "Compare 2024 annual rainfall at Dubai Airport and Abu Dhabi Airport. "
        "Which had more? Give the March and April monthly means for 2024 "
        "separately. Use mm and cite FCSC chunk IDs for each comparison."
    )

    def capture(name):
        page.screenshot(
            path=captures / f"{name}.png",
            full_page=True,
            mask=[page.locator("#account")],
            mask_color="#102b3b",
        )

    page.click('[data-page="sources"]')
    page.set_input_files("#pdf", pdf)
    with page.expect_response("**/documents", timeout=120000) as upload:
        page.click("#upload")
    assert upload.value.ok, upload.value.status
    data = upload.value.json()
    assert data["sha256"] == report["sha256"]
    assert data["duplicate"] and data["status"] == "COMPLETED"
    assert data["chunks_processed"] == report["pages"]
    expect(page.locator("#uploadStatus")).to_contain_text("Already indexed")
    capture("verified-index")
    page.click('[data-page="research"]')
    page.fill("#question", question)
    with page.expect_response("**/query", timeout=120000) as query:
        start = perf_counter()
        page.click("#ask")
    assert query.value.ok, query.value.status
    result = query.value.json()
    expect(page.locator("#answer")).to_have_text(result["answer"])
    print(
        "Click to answer ms",
        round((perf_counter() - start) * 1000, 2),
        result["metrics"],
    )
    print(question, result["id"], result["answer"], sep="\n")
    capture("research-answer")
    expect(page.locator("#metrics")).to_contain_text("Retrieval")
    details = page.locator("#evidence details")
    expect(details).to_have_count(len(result["evidence"]))
    references = set()
    for group in re.findall(r"\[([^\]]*)\]", result["answer"]):
        references.update(int(n) for n in group.split(","))
    assert references and references <= {e["id"] for e in result["evidence"]}
    assert set(result["metrics"]["cited_ids"]) == references
    assert result["metrics"]["citation_status"] == "validated"
    cited_rainfall = False
    for i, item in enumerate(result["evidence"]):
        assert item["sha"] == report["sha256"] and item["source"] == report["url"]
        link = report["url"] + "#page=" + str(item["page"])
        expect(details.nth(i).locator("a")).to_have_attribute("href", link)
        print("Retrieved", item["id"], link)
        if item["page"] == 34 and item["id"] in references:
            expect(details.nth(i).locator("summary")).to_contain_text("Cited")
            details.nth(i).locator("summary").click()
            expect(details.nth(i).locator(".excerpt")).to_have_text(item["body"])
            capture("cited-rainfall")
            cited_rainfall = True
    assert cited_rainfall, "No citation for the original rainfall page"
    page.click('[data-page="history"]')
    page.click("#historyButton")
    expect(page.locator("#runs")).to_contain_text(question)
    page.select_option("#workspace", index=1)
    expect(page.locator("#runs .tile")).to_have_count(0)
    expect(page.locator("#answer")).to_have_text("No query submitted.")
    expect(details).to_have_count(0)
    page = second
    page.click('[data-page="history"]')
    with page.expect_response("**/history") as history:
        page.click("#historyButton")
    assert history.value.ok
    assert result["id"] not in {row["id"] for row in history.value.json()}
    expect(page.locator("#runs")).not_to_contain_text(question)
    print("Verify every reported measurement and association on the rendered original.")


def history(page):
    page.click('[data-page="history"]')
    with page.expect_response("**/history") as response:
        page.click("#historyButton")
    assert response.value.ok
    assert response.value.headers.get("cache-control") == "no-store"
    rows = response.value.json()
    expect(page.locator("#runs .tile")).to_have_count(len(rows))
    return {r["id"] for r in rows}


def check_denials(page, origin, token, tenant, workspace):
    headers = {
        "Authorization": "Bearer " + token,
        "X-Tenant-ID": tenant,
        "X-Workspace-ID": workspace,
    }
    for result in (
        page.request.get(origin + "/history", headers=headers),
        page.request.post(origin + "/gis/stations", headers=headers, data={}),
        page.request.post(
            origin + "/query", headers=headers, data={"question": "Access check"}
        ),
        page.request.post(
            origin + "/documents",
            headers=headers,
            multipart={
                "file": {
                    "name": "empty.pdf",
                    "mimeType": "application/pdf",
                    "buffer": b"",
                },
                "source": "unregistered",
            },
        ),
    ):
        assert result.status == 403, result.status
        assert result.headers.get("cache-control") == "no-store"


def check_map(page, captures):
    """Exercise the actual local renderer, including its worker and authorization."""
    page.click('[data-page="research"]')
    page.set_viewport_size({"width": 1440, "height": 1000})
    with page.expect_response("**/gis/stations") as initial:
        page.click("#loadMap")
    response = initial.value
    assert response.ok and response.headers["cache-control"] == "no-store"
    data = response.json()
    assert data["source"]["id"] == "fgic-aws-50"
    expect(page.locator("#mapCredit")).to_contain_text("FGIC", timeout=20000)
    expect(page.locator("#stationMap canvas")).to_be_visible()
    assert page.locator("#stationMap canvas").evaluate(
        "node => !!node.getContext('webgl2')"
    )
    assert any(
        worker.url.endswith("/vendor/maplibre/maplibre-gl-worker.mjs")
        for worker in page.workers
    )
    if data["import"] is None:
        assert (
            data["status"] == "INSUFFICIENT_DATA" and not data["collection"]["features"]
        )
        expect(page.locator("#mapStatus")).to_contain_text("INSUFFICIENT_DATA")
    expect(page.locator("#mapCredit a")).to_have_attribute(
        "href", data["source"]["url"]
    )
    page.screenshot(path=captures / "stations-1440.png", full_page=True)
    before = page.locator("#mapBounds").inner_text()
    page.locator("#stationMap .maplibregl-ctrl-zoom-in").click()
    expect(page.locator("#mapBounds")).not_to_have_text(before)
    start, end = data["source"]["metadata"]["time_extent"]
    page.fill("#mapFrom", end)
    page.fill("#mapTo", start)
    page.click("#loadMap")
    expect(page.locator("#mapStatus")).to_contain_text("ordered date range")
    page.fill("#mapFrom", start)
    with page.expect_response("**/gis/stations") as filtered:
        page.click("#loadMap")
    body = filtered.value.request.post_data_json
    assert filtered.value.ok and body["start"] == body["end"] == start
    assert len(body["bbox"]) == 4 and body["bbox"] != data["viewport"]
    page.click("#resetMap")
    expect(page.locator("#mapTo")).to_have_value(end)
    for width in (820, 390, 320):
        page.set_viewport_size({"width": width, "height": 900})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert page.locator("#loadMap").bounding_box()["height"] < 70
        page.locator("#mapFrame").scroll_into_view_if_needed()
        expect(page.locator("#stationMap canvas")).to_be_in_viewport()
        page.screenshot(path=captures / f"stations-{width}.png")
    page.select_option("#workspace", index=1)
    expect(page.locator("#stationMap canvas")).to_have_count(0)
    expect(page.locator("#mapFrom")).to_have_value("")
    expect(page.locator("#mapCredit")).to_be_empty()
    page.select_option("#workspace", index=0)
    page.click("#loadMap")
    expect(page.locator("#clearMap")).to_be_visible(timeout=20000)
    page.click("#clearMap")
    expect(page.locator("#stationMap canvas")).to_have_count(0)
    expect(page.locator("#stationList")).to_be_empty()
    print(
        "MapLibre WebGL, local worker, FGIC attribution, map bounds, dates and session cleanup passed."
    )


def capture_layouts(page, captures, section):
    for width in (1440, 820, 390, 320):
        page.set_viewport_size({"width": width, "height": 900})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.locator("#ask").scroll_into_view_if_needed()
        expect(page.locator("#ask")).to_be_in_viewport()
        # Chrome can omit offscreen backdrop-filter layers in a full-page capture.
        page.evaluate("window.scrollTo(0, 0)")
        height = page.evaluate("document.documentElement.scrollHeight")
        page.set_viewport_size({"width": width, "height": height})
        page.screenshot(path=captures / f"{section}-{width}.png", full_page=True)


def check_refresh(page, captures):
    """Advance only Chrome's clock, then verify a real refresh and scoped history."""
    original = history(page)
    page.clock.fast_forward(285000)
    with page.expect_response("**/protocol/openid-connect/token") as refresh:
        assert history(page) == original
    assert refresh.value.ok
    assert page.evaluate("localStorage.length + sessionStorage.length") == 0
    page.click('[data-page="evaluation"]')
    with page.expect_response("**/history") as response:
        page.click("#evaluationButton")
    assert (
        response.value.ok and response.value.headers.get("cache-control") == "no-store"
    )
    completed = [
        row["metrics"]["citation_status"]
        for row in response.value.json()
        if row["status"] == "COMPLETED"
        and (row["metrics"] or {}).get("retrieval_method") == "hybrid"
    ]
    if completed:
        expect(page.locator("#checks strong")).to_have_text(
            [
                str(completed.count(key))
                for key in ("validated", "rejected", "abstained")
            ]
        )
    else:
        expect(page.locator("#checks")).to_contain_text("No hybrid queries")
    capture_layouts(page, captures, "evaluation")
    page.select_option("#workspace", index=1)
    expect(page.locator("#checks")).to_have_text("Refresh to view citation checks.")
    page.select_option("#workspace", index=0)
    print(
        "Scoped citation checks, workspace reset and responsive evaluation layouts passed."
    )
    page.click('[data-page="research"]')
    capture_layouts(page, captures, "workspace")
    print("Access token refresh, private history and signed-in layouts passed.")


def check_empty(page, second):
    run_ids = []
    for target, question in (
        (
            page,
            "Which rainfall measures does FCSC report for 2024, and what periods do they cover?",
        ),
        (
            second,
            "Does the indexed evidence establish flood depth or inundation extent?",
        ),
    ):
        target.click('[data-page="research"]')
        target.fill("#question", question)
        with target.expect_response("**/query") as response:
            target.click("#ask")
        expect(target.locator("#answer")).to_have_text("INSUFFICIENT_DATA")
        result = response.value.json()
        assert not result["evidence"] and not result["metrics"]["embedding_batches"]
        run_ids.append(result["id"])
        assert result["id"] in history(target)
        expect(target.locator("#runs")).to_contain_text(question)
    assert run_ids[0] not in history(second) and run_ids[1] not in history(page)
    # Hold a real response while switching workspaces.
    held = []
    page.route("**/history", lambda route: held.append((route, route.fetch())))
    page.click("#historyButton")
    expect(page.locator("#historyButton")).to_be_disabled()
    expect(page.locator("#historyStatus")).to_contain_text("Loading")
    for _ in range(100):
        if held:
            break
        page.wait_for_timeout(50)
    assert held
    page.select_option("#workspace", index=1)
    held[0][0].fulfill(response=held[0][1])
    page.unroute("**/history")
    expect(page.locator("#answer")).to_have_text("No query submitted.")
    expect(page.locator("#runs .tile")).to_have_count(0)
    expect(page.locator("#question")).to_have_value("")
    assert run_ids[0] not in history(page)
    second.select_option("#workspace", index=1)
    assert run_ids[1] not in history(second)
    print(
        "Private queries, user, workspace and tenant switches, stale results and loading passed."
    )


def layout(page, captures):
    expect(page.locator("#source option")).to_have_count(1)
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.matches('nav button:focus-visible')")
    for width, height, columns in (
        (1440, 940, 3),
        (820, 1024, 2),
        (390, 844, 1),
        (320, 640, 1),
    ):
        page.set_viewport_size({"width": width, "height": height})
        actual = page.locator("main").evaluate(
            "e => getComputedStyle(e).gridTemplateColumns.split(' ').length"
        )
        assert actual == columns
        for target in ("sources", "history", "analytics", "evaluation", "research"):
            page.click(f'[data-page="{target}"]')
            expect(page.locator("#" + target)).to_be_visible()
            assert page.evaluate(
                "document.documentElement.scrollWidth <= innerWidth"
            ), (width, target)
        page.evaluate("window.scrollTo(0,0)")
        page.screenshot(path=captures / f"{width}.png", full_page=True)
        print(width, "px,", columns, "columns, all sections fit")
    page.set_viewport_size({"width": 1440, "height": 940})
    page.click("#ask")
    expect(page.locator("#askStatus")).to_contain_text("Enter a research question")
    page.click("#example")
    page.click("#ask")
    expect(page.locator("#askStatus")).to_contain_text("Sign in")
    page.click('[data-page="sources"]')
    page.click("#upload")
    expect(page.locator("#uploadStatus")).to_contain_text("Select a report")


def check(mode):
    if not __debug__:
        raise SystemExit("Browser checks require Python assertions.")
    origin = "http://" + compose("port", "api", "8000")
    issuer = "http://" + compose("port", "keycloak", "8080")
    assert all(v.startswith("http://127.0.0.1:") for v in (origin, issuer))
    captures = Path(
        ".venv/screens/live" if mode == "indexed" else ".venv/screens/identity"
    )
    captures.mkdir(parents=True, exist_ok=True)
    if (
        mode == "browser"
        and compose(
            "exec",
            "-T",
            "db",
            "psql",
            "-XAt",
            "-U",
            "postgres",
            "-d",
            "geo",
            "-c",
            "SELECT count(*) FROM chunks WHERE owner IN ('analyst-a','analyst-b')",
        )
        != "0"
    ):
        raise SystemExit("Library is populated. Use --indexed for the billable check.")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        print("Chrome", browser.version)
        pages = [browser.new_page(reduced_motion="reduce") for _ in range(2)]
        errors, external = [], []
        allowed = (origin + "/", issuer + "/")
        for page in pages:
            page.on("pageerror", lambda e: errors.append(e.name))
            page.on(
                "request",
                lambda r: (
                    external.append(True) if not r.url.startswith(allowed) else None
                ),
            )
        first, second = pages
        if mode == "local":
            first.clock.install()
        if mode == "browser":
            assert first.goto(origin).ok
            layout(first, captures)
        tokens = {
            name: sign_in(page, origin, issuer, name)
            for page, name in zip(pages, ("analyst-a", "analyst-b"))
        }
        assert history(first).isdisjoint(history(second))
        if mode in ("browser", "map"):
            check_denials(first, origin, tokens["analyst-a"], "secondary", "main")
            check_denials(second, origin, tokens["analyst-b"], "development", "review")
            print(
                "Cross-tenant and workspace denials passed on all four protected endpoints."
            )
        if mode == "map":
            check_map(first, captures)
        elif mode == "browser":
            first.click('[data-page="research"]')
            first.screenshot(
                path=captures / "workspace.png",
                full_page=True,
            )
            check_empty(first, second)
        elif mode == "indexed":
            audit(tokens, "verify-index")
            indexed_check(first, captures, second)
        else:
            audit(tokens, mode)
            if mode == "local":
                check_refresh(first, captures)
        for page in pages:
            page.click("#logout")
            expect(page.locator("#login")).to_be_enabled()
            expect(page.locator("#account")).to_contain_text("Sign in to access")
            expect(page.locator("#runs .tile")).to_have_count(0)
        assert not errors and not external, (errors, len(external))
        print("Sign-out and loopback-only browser traffic passed.")
        browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    for mode, help_text in (
        ("local", "Read-only PDF and storage audit"),
        ("map", "Verify local MapLibre and scoped station queries without model calls"),
        ("baseline", "Measure the isolated vector baseline with local report TF-IDF"),
        (
            "evaluate",
            "Compare vector and hybrid retrieval in the isolated test database",
        ),
        (
            "evaluate-indexed",
            "Compare using the verified private index and one billable question batch",
        ),
        ("storage", "Check a temporary verified PDF write and read in the app bucket"),
        ("verify-index", "Require a complete persistent index"),
        ("live", "Billable GEO-001 provider check"),
        ("indexed", "One billable browser query against an indexed library"),
    ):
        group.add_argument(
            "--" + mode, dest="mode", action="store_const", const=mode, help=help_text
        )
    check(parser.parse_args().mode or "browser")
