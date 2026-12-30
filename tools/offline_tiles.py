"""Check the local NASA pack. Only --fetch can contact NASA."""

import argparse
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request, build_opener

from app import atlas


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch(key, opener):
    url = f"{atlas.WMTS}/{key}"
    request = Request(url, headers={"Accept": "image/jpeg"})
    with opener.open(request, timeout=15) as response:
        if (
            response.status != 200
            or response.headers.get_content_type() != "image/jpeg"
        ):
            raise ValueError("Expected NASA JPEG")
        raw = response.read(atlas.MAX_BYTES + 1)
    digest = atlas.validate(raw)
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")  # noqa: UP017 - macOS Python 3.9
    target = atlas.ROOT / key
    target.parent.mkdir(exist_ok=True, parents=True)
    with target.open("xb") as tile:
        tile.write(raw)
    return {"url": url, "sha256": digest, "acquired_at": timestamp, "bytes": len(raw)}


def run(download=False):
    source = next(
        s
        for s in json.loads(Path("data/sources.json").read_bytes())
        if s.get("id") == "nasa-blue-marble"
    )
    path = atlas.ROOT / "manifest.json"
    receipts = atlas.manifest() if path.exists() else {}
    if download:
        opener = build_opener(NoRedirect())
    for key in atlas.tiles():
        if key not in receipts:
            if not download:
                raise ValueError(
                    f"Missing tile {key}. Prepare the pack online with --fetch."
                )
            for attempt in range(3):
                try:
                    receipts[key] = fetch(key, opener)
                    break
                except (OSError, ValueError):
                    if attempt == 2 or (atlas.ROOT / key).exists():
                        raise
                    time.sleep(2**attempt)
            record = {
                "source": source["id"],
                "publisher": source["publisher"],
                "terms_url": source["terms_url"],
                "license": source["license"],
                "crs": source["crs"],
                "units": source["units"],
                "observation_period": source["observation_period"],
                "tiles": receipts,
            }
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(record, indent=2) + "\n")
            os.replace(temporary, path)
        atlas.read(key, receipts[key])
    if (
        set(receipts) != set(atlas.tiles())
        or receipts["0/0/0.jpeg"]["sha256"] != source["reviewed_tile"]["sha256"]
    ):
        raise ValueError("Unexpected coverage or changed reference image")
    print(
        len(receipts),
        "NASA tiles verified,",
        sum(item["bytes"] for item in receipts.values()),
        "bytes",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fetch", action="store_true")
    run(parser.parse_args().fetch)
