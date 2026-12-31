"""AWS Lambda entry point: the same FastAPI app (server.py) behind a Lambda Function URL.

Cold start: secrets are read from SSM Parameter Store (SSM_PREFIX, e.g. /ai-caller/prod/) into the
environment, then the app is built once per Lambda instance. A scheduled "warmup" event keeps one
instance warm so the first caller doesn't wait for a cold start.
"""

from __future__ import annotations

import os

from loguru import logger

if os.environ.get("SSM_PREFIX"):
    from app.cloud import load_ssm_secrets

    logger.info("Loaded {} secrets from SSM", load_ssm_secrets(os.environ["SSM_PREFIX"]))

from mangum import Mangum  # noqa: E402

import server  # noqa: E402

_asgi = Mangum(server.app, lifespan="off")


def handler(event, context):
    if event.get("source") == "aws.events" or event.get("warmup"):
        phone = server.get_phone()
        return {"warm": True, "products": len(phone.kb)}
    return _asgi(event, context)
