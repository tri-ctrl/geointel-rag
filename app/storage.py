"""Private S3 objects. Keys are always derived from the authorized scope."""

import hashlib
import json
import os
from contextlib import closing
from functools import lru_cache

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from app.security import Scope

MAX_BYTES = 20 * 1024 * 1024
BUCKET = "geointel-reports-" + os.environ["PGDATABASE"].replace("_", "-")


@lru_cache(maxsize=1)
def client():
    return boto3.client(
        "s3",
        endpoint_url=os.environ["S3_ENDPOINT"],
        aws_access_key_id="geointel",
        aws_secret_access_key=os.environ["S3_SECRET_KEY"],
        region_name="us-east-1",
        config=Config(
            s3={"addressing_style": "path"},
            connect_timeout=3,
            read_timeout=15,
            retries={"total_max_attempts": 2},
            request_checksum_calculation="when_required",
        ),
    )


def object_key(access: Scope, sha: str, *, local=False):
    namespace = hashlib.sha256(json.dumps(access.params).encode()).hexdigest()
    prefix = "offline" if local else "reports"
    return f"{prefix}/{namespace}/{sha}.pdf"


def store(access, sha, raw, *, local=False):
    s3 = client()
    try:
        s3.head_bucket(Bucket=BUCKET)
    except ClientError as exc:
        if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
            raise
        try:
            s3.create_bucket(Bucket=BUCKET)
        except s3.exceptions.BucketAlreadyOwnedByYou:
            pass
    s3.put_object(
        Bucket=BUCKET,
        Key=object_key(access, sha, local=local),
        Body=raw,
        ContentType="application/pdf",
    )


def read(access, sha, *, local=False):
    response = client().get_object(
        Bucket=BUCKET, Key=object_key(access, sha, local=local)
    )
    with closing(response["Body"]) as stream:
        return stream.read(MAX_BYTES + 1)
