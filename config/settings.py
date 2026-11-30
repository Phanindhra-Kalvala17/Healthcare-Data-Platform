"""Runtime settings. Everything comes from environment variables, so nothing secret lives in code or images.

Sources, highest priority first:
1. Real environment variables (Lambda configuration, your shell).
2. A local .env file (development only, gitignored).
3. SSM Parameter Store, when HDP_SSM_PREFIX is set (e.g. "/hdp-dev/"): each parameter under the prefix
   becomes an env var named after its last path segment, e.g. /hdp-dev/HDP_QUALITY_THRESHOLD.

The pseudonymization key comes from HDP_PSEUDONYMIZATION_KEY (local) or, on AWS, from Secrets Manager
via HDP_PSEUDONYMIZATION_KEY_SECRET_ID. It is fetched only when Gold is built and is never logged.
"""
import functools
import os
from pathlib import Path

from config.errors import ConfigError

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path = ROOT / ".env") -> None:
    # shortcut: minimal KEY=VALUE parser without quoting/escapes; switch to python-dotenv if .env grows
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


def _load_ssm_parameters(prefix: str) -> None:
    from config import aws
    pages = aws.client("ssm").get_paginator("get_parameters_by_path").paginate(Path=prefix, WithDecryption=True)
    for page in pages:
        for param in page["Parameters"]:
            os.environ.setdefault(param["Name"].rsplit("/", 1)[-1], param["Value"])


_load_dotenv()
if os.environ.get("HDP_SSM_PREFIX"):
    _load_ssm_parameters(os.environ["HDP_SSM_PREFIX"])

# A local folder, or s3://bucket[/prefix] on AWS (see config/storage.py)
DATA_DIR = os.environ.get("HDP_DATA_DIR") or ROOT / "data"
QUALITY_THRESHOLD = float(os.environ.get("HDP_QUALITY_THRESHOLD", "0.85"))
ALERT_TOPIC_ARN = os.environ.get("HDP_ALERT_TOPIC_ARN", "")
MIN_CELL_SIZE = 5  # aggregates below this are suppressed to limit re-identification


@functools.lru_cache(maxsize=4)
def _secret_value(secret_id: str) -> str:
    from config import aws
    return aws.client("secretsmanager").get_secret_value(SecretId=secret_id)["SecretString"].strip()


def pseudonymization_key() -> bytes:
    key = os.environ.get("HDP_PSEUDONYMIZATION_KEY", "")
    secret_id = os.environ.get("HDP_PSEUDONYMIZATION_KEY_SECRET_ID", "")
    if not key and secret_id:
        key = _secret_value(secret_id)
    if len(key) < 32:
        raise ConfigError(
            "The pseudonymization key must be at least 32 characters. Set HDP_PSEUDONYMIZATION_KEY locally "
            "or HDP_PSEUDONYMIZATION_KEY_SECRET_ID on AWS "
            '(generate one with: python -c "import secrets; print(secrets.token_hex(32))")'
        )
    return key.encode()
