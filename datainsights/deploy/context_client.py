"""
Build boto3 clients for AWS Context with the SDK version this repo pins.

`boto3.client("context")` needs a newer botocore than requirements-aws.txt
pins, but botocore loads extra service models from `AWS_DATA_PATH`. The `context`
model (84 KB, unmodified, Apache-2.0) is vendored under
infra/lambda/marketplace_tools/botocore_data/ -- the same folder the tools
Lambda ships -- so the platform scripts, the Lambda and the tests all use one
copy. See that folder's NOTICE.md.
"""

from __future__ import annotations

import os

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                        "infra", "lambda", "marketplace_tools", "botocore_data")
SERVICE = "context"


def use_vendored_models() -> None:
    """Add the vendored model folder to AWS_DATA_PATH (idempotent). Call before the first boto3 session."""
    parts = [p for p in os.environ.get("AWS_DATA_PATH", "").split(os.pathsep) if p]
    if DATA_DIR not in parts:
        os.environ["AWS_DATA_PATH"] = os.pathsep.join([DATA_DIR, *parts])


def context_client(region: str | None = None, **kw):
    import boto3

    use_vendored_models()
    return boto3.client(SERVICE, region_name=region, **kw)
