"""Cloudflare R2 (S3-compatible) client, shared by map uploads and database backups."""

from __future__ import annotations

import boto3
from botocore.client import Config as BotocoreConfig

from utils.config import Config


def r2_configured() -> bool:
    return bool(Config.R2_ACCOUNT_ID and Config.R2_ACCESS_KEY_ID and Config.R2_SECRET_ACCESS_KEY)


def get_r2_client():
    """A boto3 S3 client pointed at Cloudflare R2, or None when R2 isn't configured."""
    if not r2_configured():
        return None
    return boto3.client(
        "s3",
        endpoint_url=f"https://{Config.R2_ACCOUNT_ID}.r2.cloudflarestorage.com",
        aws_access_key_id=Config.R2_ACCESS_KEY_ID,
        aws_secret_access_key=Config.R2_SECRET_ACCESS_KEY,
        config=BotocoreConfig(signature_version="s3v4"),
        region_name="auto",
    )
