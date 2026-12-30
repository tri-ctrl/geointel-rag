"""Static NASA WMTS footprint. Coordinates are tile matrix addresses, never sites."""

import hashlib
import json
import math
from pathlib import Path

ROOT = Path("data/offline")
WMTS = (
    "https://gibs.earthdata.nasa.gov/wmts/epsg3857/best/"
    "BlueMarble_ShadedRelief_Bathymetry/default/GoogleMapsCompatible_Level8"
)
MAX_BYTES = 256 * 1024
WORLD = 2
DETAIL = 8
# Half-open regional tile window around the reviewed UAE GoogleMapsCompatible view.
LEFT, TOP, RIGHT, BOTTOM = 164, 107, 170, 112


def bounds():
    width = 2**DETAIL

    def latitude(row):
        return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * row / width))))

    return [
        LEFT * 360 / width - 180,
        latitude(BOTTOM),
        RIGHT * 360 / width - 180,
        latitude(TOP),
    ]


def tiles():
    for z in range(DETAIL + 1):
        scale = 2 ** (DETAIL - z)
        xs = (
            range(2**z)
            if z <= WORLD
            else range(LEFT // scale, (RIGHT - 1) // scale + 1)
        )
        ys = (
            range(2**z)
            if z <= WORLD
            else range(TOP // scale, (BOTTOM - 1) // scale + 1)
        )
        for x in xs:
            for y in ys:
                yield f"{z}/{y}/{x}.jpeg"


def validate(raw):
    if not (
        len(raw) <= MAX_BYTES
        and raw.startswith(b"\xff\xd8\xff")
        and raw.endswith(b"\xff\xd9")
    ):
        raise ValueError("Invalid NASA JPEG")
    return hashlib.sha256(raw).hexdigest()


def manifest():
    return json.loads((ROOT / "manifest.json").read_bytes())["tiles"]


def read(key, receipt):
    with (ROOT / key).open("rb") as image:
        raw = image.read(MAX_BYTES + 1)
    if validate(raw) != receipt["sha256"] or receipt["url"] != f"{WMTS}/{key}":
        raise ValueError("Offline tile does not match its receipt")
    return raw
