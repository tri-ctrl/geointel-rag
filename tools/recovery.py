"""Private logical backups and a restore drill that cannot target Compose volumes."""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

ROOT = Path(".backups")
LIVE = ["docker", "compose", "exec", "-T", "db"]
TABLES = {
    "geo": (
        "alembic_version",
        "tenants",
        "workspaces",
        "principals",
        "memberships",
        "queries",
        "chunks",
        "ingestion_jobs",
        "station_imports",
        "station_features",
        "rainfall_observations",
    ),
    "keycloak": ("realm", "client", "user_entity", "credential"),
}
DIGEST = r"[0-9a-f]{64}"


def run(args, **kwargs):
    # Keep role, object and database contents off the terminal even on failure.
    return subprocess.run(
        args,
        check=True,
        stderr=subprocess.PIPE,
        stdout=kwargs.pop("stdout", subprocess.PIPE),
        **kwargs,
    ).stdout


def sql(target, db, statement):
    return (
        run(
            [
                *target,
                "psql",
                "-XAtq",
                "-v",
                "ON_ERROR_STOP=1",
                "-U",
                "postgres",
                "-d",
                db,
                "-c",
                statement,
            ]
        )
        .decode()
        .strip()
    )


def fingerprint(target):
    result = {}
    for db, tables in TABLES.items():
        # Hash sorted row digests to avoid depending on physical order.
        query = " UNION ALL ".join(
            f"""
            SELECT '{name}', count(*), encode(sha256(convert_to(coalesce(
                string_agg(h,'' ORDER BY h),''),'UTF8')),'hex') FROM (
                SELECT encode(sha256(convert_to(to_jsonb(t)::text,'UTF8')),'hex') AS h
                FROM public.{name} t) rows
            """
            for name in tables
        )
        result[db] = sql(target, db, query).splitlines()
    return result


def references(target):
    rows = sql(
        target,
        "geo",
        """SELECT json_build_array(owner,tenant_id,workspace_id,sha256)
             FROM ingestion_jobs ORDER BY id""",
    )
    for row in rows.splitlines():
        owner, tenant, workspace, sha = json.loads(row)
        if not re.fullmatch(DIGEST, sha):
            raise ValueError("Invalid object hash")
        namespace = hashlib.sha256(
            json.dumps([owner, tenant, workspace]).encode()
        ).hexdigest()
        yield f"reports/{namespace}/{sha}.pdf", sha


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def private(path):
    info = path.lstat()
    if path.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Unsafe backup permissions")


def inventory(path):
    files = {}
    private(path)
    for item in sorted(path.rglob("*")):
        private(item)
        if item.is_dir() or item == path / "manifest.json":
            continue
        if not item.is_file():
            raise ValueError("Unexpected backup entry")
        files[item.relative_to(path).as_posix()] = digest(item)
    return files


def backup():
    ROOT.mkdir(mode=0o700, exist_ok=True)
    private(ROOT)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")  # noqa: UP017 (host Python 3.9)
    path = ROOT / (stamp + "-" + uuid4().hex[:8])
    path.mkdir(mode=0o700)
    print("Private directory", path.name, flush=True)
    state = fingerprint(LIVE)
    for db in TABLES:
        print("Backing up", db, flush=True)
        with (path / f"{db}.dump").open("xb") as file:
            run(
                [*LIVE, "pg_dump", "-U", "postgres", "-Fc", "--create", "-d", db],
                stdout=file,
            )
    print("Checking retained sources and referenced S3 objects", flush=True)
    raw = Path("data/raw")
    if not raw.is_dir() or raw.is_symlink():
        raise ValueError("Original directory unavailable")
    for source in raw.rglob("*"):
        if source.is_symlink():
            raise ValueError("Linked source")
        if source.is_dir():
            continue
        if not source.is_file() or not re.fullmatch(DIGEST, source.stem):
            raise ValueError("Unexpected file under data/raw")
        target = path / source
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        if digest(target) != source.stem:
            raise ValueError("Original digest mismatch")
    for key, sha in references(LIVE):
        target = path / key
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as file:
            run(
                [
                    "docker",
                    "compose",
                    "exec",
                    "-T",
                    "api",
                    "python",
                    "-c",
                    """from app.storage import client, BUCKET, MAX_BYTES
import sys
body = client().get_object(Bucket=BUCKET, Key=sys.stdin.read())["Body"]
sys.stdout.buffer.write(body.read(MAX_BYTES+1))""",
                ],
                input=key.encode(),
                stdout=file,
            )
        if digest(target) != sha:
            raise ValueError("Private object mismatch")
    if state != fingerprint(LIVE):
        raise ValueError("Changes during snapshot")
    manifest = {"timestamp_utc": stamp, "tables": state, "files": inventory(path)}
    index = path / "manifest.json"
    index.write_text(json.dumps(manifest, sort_keys=True, indent=2))
    print("Files", len(manifest["files"]))
    print("Rehearse with python3 -m tools.recovery rehearse", path.name, digest(index))


def verify(name, expected):
    if not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}", name):
        raise ValueError("Invalid snapshot name")
    path = ROOT / name
    private(ROOT)
    private(path)
    index = path / "manifest.json"
    private(index)
    if not index.is_file() or digest(index) != expected:
        raise ValueError("Untrusted manifest")
    manifest = json.loads(index.read_bytes())
    if inventory(path) != manifest["files"]:
        raise ValueError("File mismatch")
    return path, manifest


def image(service):
    value = run(["docker", "compose", "images", "-q", service]).decode().strip()
    if not re.fullmatch(DIGEST, value):
        raise ValueError("Missing or ambiguous local image")
    try:
        run(["docker", "image", "inspect", "--format", "{{.Id}}", value])
    except subprocess.CalledProcessError:
        raise ValueError(
            f"The running {service} image is unavailable locally"
        ) from None
    return value


@contextmanager
def isolated(service, mount, command):
    container = (
        run(
            [
                "docker",
                "run",
                "--pull=never",
                "--rm",
                "-d",
                "--network=none",
                "--tmpfs",
                mount,
                "--entrypoint",
                "/bin/sh",
                image(service),
                "-ec",
                command,
            ]
        )
        .decode()
        .strip()
    )
    if not re.fullmatch(DIGEST, container):
        raise ValueError("Invalid ephemeral container")
    try:
        yield container
    finally:
        run(["docker", "stop", "-t", "5", container])


def wait_for(container, *probe):
    for _ in range(60):
        try:
            run(["docker", "exec", container, *probe])
            return
        except subprocess.CalledProcessError:
            time.sleep(1)
    raise ValueError("Recovery service unavailable")


# The helper shares only the disposable store's loopback. No live credentials,
# mounts, Compose network or published ports are available during the drill.
REPLAY = """
import hashlib, os, sys
os.environ.update(PGDATABASE="geo", S3_ENDPOINT="http://127.0.0.1:8333",
                  S3_SECRET_KEY=sys.stdin.buffer.readline().decode().strip())
from app.storage import BUCKET, client
s3 = client()
s3.create_bucket(Bucket=BUCKET)
for line in sys.stdin.buffer:
    key, size, sha = line.decode().split()
    payload = sys.stdin.buffer.read(int(size))
    s3.put_object(Bucket=BUCKET, Key=key, Body=payload, ContentType="application/pdf")
    result = s3.get_object(Bucket=BUCKET, Key=key)
    if hashlib.sha256(result["Body"].read()).hexdigest() != sha:
        sys.exit(1)
"""


def restore_objects(path, objects):
    if not objects:
        return
    with isolated(
        "storage",
        "/data",
        """umask 077
        cat /proc/sys/kernel/random/uuid > /data/drill
        printf '{"identities":[{"name":"drill","credentials":[{"accessKey":"geointel","secretKey":"%s"}],"actions":["Admin","Read","Write","List"]}]}' "$(cat /data/drill)" > /data/s3.json
        exec weed server -dir=/data -ip=127.0.0.1 -ip.bind=127.0.0.1 \
        -master.volumeSizeLimitMB=64 -volume.max=8 -s3 -s3.ip.bind=127.0.0.1 -s3.config=/data/s3.json""",
    ) as store:
        wait_for(store, "nc", "-z", "127.0.0.1", "8333")
        helper = [
            "docker",
            "run",
            "--pull=never",
            "--rm",
            "-i",
            "--network=container:" + store,
            "--entrypoint",
            "python",
            image("api"),
            "-c",
            REPLAY,
        ]
        with subprocess.Popen(
            helper,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as process:
            process.stdin.write(run(["docker", "exec", store, "cat", "/data/drill"]))
            for key, sha in objects:
                file = path / key
                if digest(file) != sha:
                    raise ValueError("Referenced object mismatch")
                process.stdin.write(f"{key} {file.stat().st_size} {sha}\n".encode())
                with file.open("rb") as stream:
                    shutil.copyfileobj(stream, process.stdin)
            process.stdin.close()
            if process.wait() != 0:
                raise ValueError("Object restore failed")


def rehearse(snapshot, expected):
    path, manifest = verify(snapshot, expected)
    print("SHA-256 checks passed for", len(manifest["files"]), "files", flush=True)
    with isolated(
        "db",
        "/var/lib/postgresql/data",
        """export POSTGRES_PASSWORD=$(cat /proc/sys/kernel/random/uuid)
        exec docker-entrypoint.sh postgres""",
    ) as container:
        wait_for(container, "pg_isready", "-h", "127.0.0.1", "-U", "postgres")
        db = ["docker", "exec", "-i", container]
        sql(
            db,
            "postgres",
            "CREATE ROLE geo_app; CREATE ROLE geo_dispatch; CREATE ROLE geo_keycloak",
        )
        for name in TABLES:
            print("Restoring isolated", name, flush=True)
            with (path / f"{name}.dump").open("rb") as stream:
                run(
                    [
                        *db,
                        "pg_restore",
                        "-U",
                        "postgres",
                        "--exit-on-error",
                        "--create",
                        "-d",
                        "postgres",
                    ],
                    stdin=stream,
                )
        if fingerprint(db) != manifest["tables"]:
            raise ValueError("Restored rows differ")
        check = sql(
            db,
            "geo",
            """SET ROLE geo_app;
            SELECT count(*) FROM pg_class WHERE relnamespace='public'::regnamespace
                AND relforcerowsecurity AND row_security_active(oid);
            SELECT count(*) FROM memberships;
            SELECT count(*) FROM queries;
            SELECT count(*) FROM chunks;
            SET ROLE geo_dispatch;
            SELECT has_table_privilege('pending_ingestions','SELECT'),
                   has_table_privilege('chunks','SELECT');
            RESET ROLE;
            SELECT count(*) FROM pg_extension WHERE extname IN ('vector','postgis');
            SELECT count(*) FROM pg_index WHERE NOT indisvalid""",
        )
        if check.splitlines() != ["10", "0", "0", "0", "t|f", "2", "0"]:
            raise ValueError("Restored policy or index check failed")
        objects = list(references(db))
        print(
            "Row fingerprints, roles, RLS, extensions and index checks passed",
            flush=True,
        )
        print("Restoring isolated S3 objects", len(objects), flush=True)
        restore_objects(path, objects)
    print("Restore drill passed. Disposable containers stopped.")


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("backup")
    drill = commands.add_parser("rehearse")
    drill.add_argument("snapshot")
    drill.add_argument("manifest_sha256")
    args = parser.parse_args()
    if args.action == "backup":
        backup()
    else:
        rehearse(args.snapshot, args.manifest_sha256)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        reason = str(exc) if type(exc) is ValueError else type(exc).__name__
        raise SystemExit(
            f"Recovery check stopped ({reason}). Treat incomplete snapshots as unusable."
        ) from None
