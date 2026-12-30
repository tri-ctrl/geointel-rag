"""Run from the project root with Playwright and Chrome. Local dev only.

By default both libraries must be empty. --indexed runs one paid question for
analyst-a against the already indexed PDF. Tokens stay in memory.
"""

import argparse
import csv
import hashlib
import json
import re
import subprocess
from decimal import Decimal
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
        page.request.get(origin + "/analytics/rainfall", headers=headers),
        page.request.post(
            origin + "/analytics/rainfall",
            headers=headers,
            data={
                "indicator": "RAIN_TOTAL",
                "first": {"station": "DUWS", "period": "2024-04"},
                "second": {"station": "ADWS", "period": "2024-04"},
            },
        ),
        page.request.post(origin + "/gis/stations", headers=headers, data={}),
        page.request.get(origin + "/gis/basemap/0/0/0.jpeg", headers=headers),
        page.request.get(origin + "/local/report/34", headers=headers),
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


def check_rainfall(page, other, captures):
    """Compare browser reports with original CSV lines, including real gaps and zeros."""
    source = next(
        s
        for s in json.loads(Path("data/sources.json").read_bytes())
        if s.get("id") == "uaestat-rain-3.7.0"
    )
    digest = source["files"][0]["sha256"]
    raw = Path("data/raw/open") / (digest + ".csv")
    assert hashlib.sha256(raw.read_bytes()).hexdigest() == digest
    with raw.open(encoding="utf-8-sig") as f:
        rows = list(csv.reader(f))
    endpoint = "**/analytics/rainfall"

    def unavailable(client):
        expect(client.locator("#rainStatus")).to_contain_text("INSUFFICIENT_DATA")
        expect(client.locator("#rainForm")).to_be_hidden()
        expect(client.locator("#rainResult")).to_be_empty()
        expect(client.locator("#rainProvenance")).to_be_empty()
        expect(client.locator("#rainAStation option")).to_have_count(0)

    def compare(first, second):
        with page.expect_response(
            lambda r: (
                r.url.endswith("/analytics/rainfall") and r.request.method == "POST"
            )
        ) as response:
            page.click("#rainCompare")
        r = response.value
        assert r.ok and r.headers["cache-control"] == "no-store"
        report = r.json()
        a, b = rows[first - 1], rows[second - 1]
        assert (
            report["source"] == source
            and report["exposure"]["status"] == "INSUFFICIENT_DATA"
        )
        assert Decimal(report["difference"]) == Decimal(a[11]) - Decimal(b[11])
        for key, n in (("first", first), ("second", second)):
            assert (
                report[key]["csv_row"] == n and report[key]["value"] == rows[n - 1][11]
            )
            expect(page.locator("#rainResult")).to_contain_text(f"CSV row {n}")
        expect(page.locator("#rainResult h2")).to_contain_text(report["difference"])
        return report

    before = history(page)
    for p in (page, other):
        p.click('[data-page="analytics"]')
    unavailable(other)
    other.select_option("#workspace", index=1)
    unavailable(other)
    expect(page.locator("#rainAStation option")).to_have_count(8)
    report = compare(1895, 1112)
    page.click("#rainProvenance summary")
    expect(page.locator("#rainProvenance details")).to_contain_text(digest)
    page.click("#rainProvenance summary")
    with page.expect_download() as download:
        page.click("#rainResult button")
    assert json.loads(download.value.path().read_bytes()) == report
    download.value.delete()
    for width in (1440, 820, 390, 320):
        page.set_viewport_size({"width": width, "height": 1040})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert page.locator("#rainForm select:visible").evaluate_all(
            "nodes => nodes.every(el => el.getBoundingClientRect().height >= 44)"
        )
        page.evaluate("window.scrollTo(0,0)")
        page.screenshot(path=captures / f"rainfall-{width}.png", full_page=True)
    page.set_viewport_size({"width": 1440, "height": 1060})
    page.click("#rainSwap")
    expect(page.locator("#rainResult")).to_be_empty()
    compare(1112, 1895)
    page.click("#rainSwap")
    page.select_option("#rainIndicator", "RAINY_DAYS")
    compare(470, 737)
    page.select_option("#rainFrequency", "annual")
    expect(page.locator("#rainAMonth")).to_be_hidden()
    page.select_option("#rainBStation", "DUWS")
    page.click("#rainCompare")
    expect(page.locator("#rainStatus")).to_contain_text("different station or period")
    page.select_option("#rainBYear", "2023")
    compare(2043, 2042)
    expect(page.locator("#rainResult progress")).to_have_count(2)
    page.select_option("#rainIndicator", "RAIN_TOTAL")
    compare(765, 764)
    page.select_option("#rainFrequency", "monthly")
    page.select_option("#rainAStation", "AJWS")
    for side in "AB":
        page.select_option("#rain" + side + "Year", "2021")
    page.click("#rainCompare")
    expect(page.locator("#rainStatus")).to_contain_text("INSUFFICIENT_DATA")
    expect(page.locator("#rainStatus")).to_contain_text("AJWS")
    expect(page.locator("#rainResult")).to_be_empty()
    page.screenshot(path=captures / "rainfall-missing.png", full_page=True)
    page.select_option("#rainIndicator", "RAINY_DAYS")
    compare(563, 434)
    expect(page.locator("#rainResult progress")).to_have_count(0)
    page.route(endpoint, lambda route: route.abort(), times=1)
    page.click("#rainCompare")
    expect(page.locator("#rainStatus")).to_contain_text("Cannot reach")
    expect(page.locator("#rainResult")).to_be_empty()
    compare(563, 434)
    held = []
    page.route(endpoint, lambda route: held.append((route, route.fetch())), times=1)
    page.click("#rainCompare")
    expect(page.locator("#rainCompare")).to_be_disabled()
    expect(page.locator("#rainStatus")).to_contain_text("Comparing")
    for _ in range(100):
        if held:
            break
        page.wait_for_timeout(50)
    assert held
    page.select_option("#workspace", index=1)
    held[0][0].fulfill(response=held[0][1])
    unavailable(page)
    page.select_option("#workspace", index=0)
    compare(1895, 1112)
    assert history(page) == before
    print(
        "Rainfall comparisons, original rows, JSON, gaps, errors, stale response, scope and responsive layout passed."
    )


def check_offline(page, other, captures):
    """Save the verified PDF for analyst-a only and exercise the offline assistant."""
    expect(page.locator("html")).to_have_attribute("data-mode", "offline")
    page.set_viewport_size({"width": 1440, "height": 1600})
    report = next(
        r
        for r in json.loads(Path("data/sources.json").read_bytes())
        if r["kind"] == "report"
    )
    pdf = Path("data/raw") / (report["sha256"] + ".pdf")
    assert hashlib.sha256(pdf.read_bytes()).hexdigest() == report["sha256"]
    page.click('[data-page="sources"]')
    page.set_input_files("#pdf", pdf)
    with page.expect_response("**/local/report", timeout=60000) as saved:
        page.click("#upload")
    assert saved.value.ok and saved.value.json()["sha256"] == report["sha256"]
    expect(page.locator("#uploadStatus")).to_contain_text("0 model tokens")
    page.click("#refreshJobs")
    expect(page.locator("#uploadStatus")).to_contain_text(
        "Verified local PDF", timeout=30000
    )
    page.click('[data-page="research"]')
    before = history(page)
    for question, facts in (
        (
            "Compare annual rainfall at Dubai Airport and Abu Dhabi Airport in 2024.",
            ["299.29 mm", "239.09 mm"],
        ),
        (
            "What were the monthly mean rainfall values for March and April 2024?",
            ["19.3 mm", "102.0 mm"],
        ),
        ("Does the report establish flood depth or inundation extent?", []),
    ):
        page.fill("#question", question)
        with page.expect_response("**/query", timeout=30000) as response:
            page.click("#ask")
        assert response.value.ok
        result = response.value.json()
        metrics = result["metrics"]
        assert metrics["retrieval_method"] == "local"
        assert (
            not metrics["embedding_batches"]
            and not metrics["input_tokens"]
            and not metrics["output_tokens"]
        )
        expect(page.locator("#metrics")).to_contain_text("0 model tokens")
        print(
            "Local query",
            metrics["server_ms"],
            "ms",
            result["answer"].replace("\n", " / "),
        )
        if not facts:
            assert result["answer"] == "INSUFFICIENT_DATA" and not result["evidence"]
            continue
        assert (
            metrics["cited_ids"] == [34]
            and result["evidence"][0]["sha"] == report["sha256"]
        )
        for fact in facts:
            expect(page.locator("#answer")).to_contain_text(fact)
        page.click("#evidence summary")
        page.click("#evidence button")
        expect(page.locator("#pagePreview")).to_be_visible(timeout=30000)
        page.wait_for_function("document.getElementById('pageImage').naturalWidth > 0")
        page.locator("#pagePreview").screenshot(path=captures / "offline-page.png")
        page.click("#pagePreview button")
    added = history(page) - before
    assert len(added) == 3 and added.isdisjoint(history(other))
    page.select_option("#workspace", index=1)
    assert added.isdisjoint(history(page))
    for client in (page, other):
        client.click('[data-page="sources"]')
        client.click("#refreshJobs")
        expect(client.locator("#uploadStatus")).to_contain_text(
            "No local PDF", timeout=20000
        )
    print(
        "Private local PDF, original page, citations, history and cross-user isolation passed."
    )


def check_globe(page, other, origin, tokens, captures):
    """Exercise real NASA tiles, including a populated cache and an outage."""
    registry = page.request.get(origin + "/sources").json()
    source = next(s for s in registry if s.get("id") == "nasa-blue-marble")
    local = page.locator("html").get_attribute("data-mode") == "offline"
    url = origin + "/gis/basemap/0/0/0.jpeg"
    receipts = []
    for token in tokens.values():
        response = page.request.get(
            url,
            headers={
                "Authorization": "Bearer " + token,
                "X-Tenant-ID": "development",
                "X-Workspace-ID": "main",
            },
        )
        assert response.ok and response.headers["content-type"] == "image/jpeg"
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-source-url"] == source["reviewed_tile"]["url"]
        assert (response.headers.get("x-tile-mode") == "offline") == local
        digest = hashlib.sha256(response.body()).hexdigest()
        assert digest == response.headers["x-source-sha256"]
        assert digest == source["reviewed_tile"]["sha256"]
        receipts.append(response.headers["x-acquired-at"])
    assert receipts[0] == receipts[1]
    assert page.request.get(url).status == 401
    check_denials(page, origin, tokens["analyst-a"], "secondary", "main")
    check_denials(other, origin, tokens["analyst-b"], "development", "review")
    print("NASA reference tile digest, cache receipt and access checks passed.")

    levels = set()

    def record(response):
        if "/gis/basemap/" in response.url and response.ok:
            levels.add(int(response.url.split("/gis/basemap/")[1].split("/")[0]))

    page.on("response", record)
    page.set_viewport_size({"width": 1440, "height": 1080})
    page.click('[data-page="research"]')
    page.click("#globeView")
    status = page.locator("#tileStatus")
    stations = page.locator("#stationList button")
    expect(status).to_contain_text("Drag to explore", timeout=40000)
    expect(stations).to_have_count(5)
    expect(page.locator("#tileCredit")).to_be_visible()
    assert levels and max(levels) < 8
    initial = max(levels)
    page.locator("#mapFrame").screenshot(path=captures / "globe.png")
    bounds = page.locator("#mapBounds")
    before = bounds.inner_text()
    canvas = page.locator("#stationMap canvas").bounding_box()
    x = canvas["x"] + canvas["width"] / 2
    y = canvas["y"] + canvas["height"] / 2
    with page.expect_response("**/gis/stations") as rotated:
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x + canvas["width"] / 10, y + canvas["height"] / 8, steps=10)
        page.mouse.up()
    assert rotated.value.ok and bounds.inner_text() != before
    with page.expect_response("**/gis/stations") as restored:
        page.click("#globeView")
    assert restored.value.ok
    expect(bounds).to_have_text(before)
    for direction in ("in", "out"):
        before = bounds.inner_text()
        page.click(".maplibregl-ctrl-zoom-" + direction)
        expect(bounds).not_to_have_text(before)
        expect(stations).to_have_count(5, timeout=10000)
    assert max(levels) > initial
    page.locator("#stationMap canvas").hover()
    for delta in (-360, 360):
        before = bounds.inner_text()
        with page.expect_response("**/gis/stations") as refreshed:
            page.mouse.wheel(0, delta)
        assert refreshed.value.ok
        after = bounds.inner_text()
        assert (float(before.split()[1]) - float(after.split()[1])) * delta > 0
    page.click("#globeView")
    page.click("#resetMap")
    expect(status).to_contain_text("Enlarged imagery", timeout=40000)
    expect(stations).to_have_count(5)
    assert 8 in levels and max(levels) == 8
    stations.first.click()
    expect(page.locator("#selectedStation")).to_contain_text("km geodesic")
    page.locator("#mapFrame").screenshot(path=captures / "globe-uae.png")
    print(
        "Drag, zoom buttons, wheel, full extent and NASA levels passed", sorted(levels)
    )

    page.uncheck("#imagery")
    expect(page.locator("#tileCredit")).to_be_hidden()
    expect(stations).to_have_count(5)
    page.route("**/gis/basemap/**", lambda route: route.fulfill(status=503))
    page.check("#imagery")
    expect(status).to_contain_text("missing" if local else "unavailable", timeout=15000)
    expect(stations).to_have_count(5)
    page.unroute("**/gis/basemap/**")
    page.click("#retryTiles")
    expect(status).to_contain_text("Enlarged imagery", timeout=40000)
    page.select_option("#workspace", index=1)
    expect(page.locator("#stationMap canvas")).to_have_count(0)
    expect(stations).to_have_count(0)
    expect(page.locator("#tileCredit")).to_be_hidden()

    other.set_viewport_size({"width": 390, "height": 844})
    other.click('[data-page="research"]')
    other.click("#globeView")
    expect(other.locator("#tileStatus")).to_contain_text(
        "Drag to explore", timeout=40000
    )
    expect(other.locator("#stationState")).to_have_text("INSUFFICIENT_DATA")
    expect(other.locator("#stationList")).to_be_empty()
    expect(other.locator("#resetMap")).to_be_hidden()
    assert other.evaluate("document.documentElement.scrollWidth <= innerWidth")
    other.locator("#mapFrame").screenshot(path=captures / "globe-mobile.png")
    print("Tile outage, retry, workspace reset and mobile globe isolation passed.")


def check_noaa(page, other, captures):
    """Verify the explicitly published analyst-a / development / main snapshot."""
    review = json.loads(Path("data/reviews/noaa-april-2024.json").read_bytes())
    expected = review["accepted"]
    for client in (page, other):
        client.click('[data-page="research"]')
        expect(client.locator("#mapSource")).to_have_value("noaa-ghcnh-stations")

    def search(client):
        with client.expect_response("**/gis/stations") as result:
            client.click("#loadMap")
        response = result.value
        assert response.ok and response.headers["cache-control"] == "no-store"
        assert response.request.post_data_json["source_id"] == review["source_id"]
        return response.json()

    def denied(client):
        result = search(client)
        assert (
            result["status"] == "INSUFFICIENT_DATA"
            and not result["collection"]["features"]
        )
        assert result["import"] is None and result["viewport"] is None
        expect(client.locator("#stationList")).to_be_empty()
        expect(client.locator("#mapCredit")).to_be_empty()
        expect(client.locator("#stationMap canvas")).to_have_count(0)
        expect(client.locator("#mapStatus")).to_contain_text("INSUFFICIENT_DATA")

    page.set_viewport_size({"width": 1440, "height": 1000})
    result = search(page)
    assert result["status"] == "OK"
    assert [
        f["properties"]["station_id"] for f in result["collection"]["features"]
    ] == expected
    expect(page.locator("#mapCredit")).to_contain_text("NOAA NCEI", timeout=20000)
    expect(page.locator("#mapCredit")).to_contain_text("NOAA NWS")
    expect(page.locator("#stationList button")).to_have_count(len(expected))
    labels = page.locator("#stationMap .station-code")
    expect(labels).to_have_text([code[-4:] for code in expected])
    # The first code sits ten CSS pixels above its source point.
    label = labels.first.bounding_box()
    page.mouse.click(label["x"] + label["width"] / 2, label["y"] + label["height"] + 10)
    expect(page.locator("#selectedStation")).to_contain_text(expected[0])
    page.click("#mapCredit summary")
    expect(page.locator("#mapCredit details")).to_contain_text(
        result["import"]["manifest_sha"]
    )
    page.click("#mapCredit summary")
    item = page.locator("#stationList button").last
    item.press("Enter")
    expect(item).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#selectedStation")).to_contain_text(expected[-1])
    for width in (1440, 820, 390, 320):
        page.set_viewport_size({"width": width, "height": 1000})
        page.locator("#mapFrame").scroll_into_view_if_needed()
        # A narrower canvas crops the same zoom level. Refit before checking all sites.
        if width != 1440:
            page.wait_for_function("""() => {
                const canvas = document.querySelector('#stationMap canvas');
                return canvas.clientWidth === document.querySelector('#stationMap').clientWidth;
            }""")
            page.click("#resetMap")
            refreshed = search(page)
            assert len(refreshed["collection"]["features"]) == len(expected)
            expect(item).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        expect(labels).to_have_count(len(expected))
        expect(page.locator("#stationMap canvas")).to_be_in_viewport()
        page.screenshot(path=captures / f"noaa-{width}.png")
    page.fill("#mapTo", review["period"][0])
    filtered = search(page)
    assert len(filtered["collection"]["features"]) == len(expected)
    for feature in filtered["collection"]["features"]:
        assert feature["properties"]["observed_on"] == review["period"][0]
    page.select_option("#workspace", index=1)
    expect(labels).to_have_count(0)
    expect(page.locator("#selectedStation")).to_be_empty()
    denied(page)
    denied(other)
    other.select_option("#workspace", index=1)
    denied(other)
    page.select_option("#workspace", index=0)
    assert search(page)["status"] == "OK"
    expect(item).to_be_visible(timeout=20000)
    page.select_option("#mapSource", "fgic-aws-50")
    expect(page.locator("#stationList")).to_be_empty()
    expect(page.locator("#stationMap canvas")).to_have_count(0)
    print(
        "NOAA attribution, station selection, report dates and populated isolation passed."
    )


def check_map(page, captures):
    """Exercise the actual local renderer, including its worker and authorization."""
    page.click('[data-page="research"]')
    page.select_option("#mapSource", "fgic-aws-50")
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
        if (
            mode == "browser"
            and first.locator("html").get_attribute("data-mode") == "offline"
        ):
            for client in pages:
                client.click('[data-page="sources"]')
                with client.expect_response("**/local/report") as check_copy:
                    client.click("#refreshJobs")
                assert check_copy.value.ok
                if check_copy.value.json()["available"]:
                    raise SystemExit(
                        "Offline copy present. Use --local for read-only checks."
                    )
        if mode in ("browser", "map", "stations", "rainfall", "offline"):
            check_denials(first, origin, tokens["analyst-a"], "secondary", "main")
            check_denials(second, origin, tokens["analyst-b"], "development", "review")
            print("Cross-tenant and workspace denials passed on protected endpoints.")
        if mode == "offline":
            check_offline(first, second, captures)
        elif mode == "globe":
            check_globe(first, second, origin, tokens, captures)
        elif mode == "rainfall":
            check_rainfall(first, second, captures)
        elif mode in ("map", "stations"):
            for page in pages:
                page.click('[data-page="research"]')
                page.uncheck("#imagery")
            if mode == "stations":
                check_noaa(first, second, captures)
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
            expect(page.locator("#rainResult")).to_be_empty()
            expect(page.locator("#rainAStation option")).to_have_count(0)
        assert not errors and not external, (errors, len(external))
        print("Sign-out and loopback-only browser traffic passed.")
        browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    for mode, help_text in (
        ("local", "Read-only PDF and storage audit"),
        ("map", "Verify local MapLibre and scoped station queries without model calls"),
        ("globe", "Verify NASA tiles, zoom, outage recovery and NOAA isolation"),
        (
            "offline",
            "Save the FCSC PDF privately and run three local questions for analyst-a",
        ),
        ("rainfall", "Compare the published UAE.Stat snapshot and verify isolation"),
        (
            "stations",
            "Check a populated April 2024 NOAA layer and the separate FGIC layer",
        ),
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
