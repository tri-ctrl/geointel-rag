"""Generate missing local credentials without printing or replacing existing values."""

import os
import re
import secrets
from pathlib import Path

path = Path(".env")
if not path.exists():
    path.touch(mode=0o600)
    path.write_text(Path(".env.example").read_text())
os.chmod(path, 0o600)
config = path.read_text()
for name in (
    "POSTGRES_PASSWORD",
    "APP_DB_PASSWORD",
    "DISPATCH_DB_PASSWORD",
    "REDIS_PASSWORD",
    "S3_SECRET_KEY",
    "KC_DB_PASSWORD",
    "KC_BOOTSTRAP_ADMIN_PASSWORD",
    "ANALYST_A_PASSWORD",
    "ANALYST_B_PASSWORD",
):
    setting = re.compile(rf"^{name}=([^\n]*)$", re.MULTILINE)
    if not setting.search(config):
        config = config.rstrip() + f"\n{name}=\n"
    config = re.sub(
        rf"^{name}=$", f"{name}={secrets.token_hex(32)}", config, flags=re.MULTILINE
    )
if config != path.read_text():
    path.write_text(config)
