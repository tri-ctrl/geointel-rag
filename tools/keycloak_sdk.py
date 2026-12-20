"""Install the pinned browser adapter and its license in the API image."""

import base64
import hashlib
import io
import ssl
import tarfile
from pathlib import Path
from urllib.request import urlopen

URL = "https://registry.npmjs.org/keycloak-js/-/keycloak-js-26.2.5.tgz"
DIGEST = "iTR3hmYXlGZbBTskgr2PrGIfIzLrts8nwja2+D1gW6Q/S83C487rhM+WvPV9dxqXv81N0QwNG9BJAM60eDQ1Yw=="
ca = Path("/run/secrets/pip_ca")
context = ssl.create_default_context(cafile=ca if ca.is_file() else None)
with urlopen(URL, context=context, timeout=30) as response:
    package = response.read()
if hashlib.sha512(package).digest() != base64.b64decode(DIGEST):
    raise SystemExit("Keycloak JS integrity check failed")
target = Path("vendor")
target.mkdir(exist_ok=True)
with tarfile.open(fileobj=io.BytesIO(package)) as archive:
    for entry in (
        "lib/keycloak.js",
        "lib/deprecations.js",
        "lib/keycloak-dpop.js",
        "LICENSE.txt",
    ):
        (target / Path(entry).name).write_bytes(
            archive.extractfile("package/" + entry).read()
        )
