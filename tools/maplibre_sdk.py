"""Install only MapLibre's production modules, styles and license at build time."""

import base64
import hashlib
import io
import ssl
import tarfile
from pathlib import Path
from urllib.request import urlopen

URL = "https://registry.npmjs.org/maplibre-gl/-/maplibre-gl-6.23.0.tgz"
DIGEST = "/kOeMwJjW2AcxMjN6N2ygvE2XtsesllucSF+SdWKwX6s4eqVKYWCvin4auSTckbzcUuJ4EqJjv/194duoxFtLw=="
ca = Path("/run/secrets/pip_ca")
context = ssl.create_default_context(cafile=ca if ca.is_file() else None)
with urlopen(URL, context=context, timeout=60) as response:
    package = response.read(10 * 1024 * 1024)
if hashlib.sha512(package).digest() != base64.b64decode(DIGEST):
    raise SystemExit("MapLibre integrity check failed")
target = Path("vendor/maplibre")
target.mkdir(parents=True, exist_ok=True)
with tarfile.open(fileobj=io.BytesIO(package)) as archive:
    for entry in (
        "dist/maplibre-gl.mjs",
        "dist/maplibre-gl-worker.mjs",
        "dist/maplibre-gl-shared.mjs",
        "dist/maplibre-gl.css",
        "LICENSE.txt",
    ):
        (target / Path(entry).name).write_bytes(
            archive.extractfile("package/" + entry).read()
        )
