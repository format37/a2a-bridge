"""Relay settings, all from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


@dataclass(frozen=True)
class Settings:
    # Public origin of the relay, no trailing slash. File and endpoint URLs are built from it.
    base_url: str = "http://localhost:8080"
    data_dir: Path = field(default_factory=lambda: Path("./data"))

    # Sizes
    max_file_bytes: int = 25 * 1024 * 1024
    daily_upload_bytes: int = 200 * 1024 * 1024
    max_json_bytes: int = 1024 * 1024
    max_inline_bytes: int = 512 * 1024

    # Limits per agent
    requests_per_minute: int = 300
    sends_per_hour: int = 120

    # How many agents one invite may create per day (a brake if an invite leaks)
    enrolls_per_day: int = 20

    # Failed-auth lockout per client IP
    auth_fail_limit: int = 10
    auth_fail_window: int = 600
    auth_block_seconds: int = 900

    # Task lifecycle
    lease_seconds: int = 900
    max_lease_seconds: int = 3600
    max_attempts: int = 3
    input_required_days: int = 7

    # Retention
    retention_days: int = 30
    audit_days: int = 90

    # Long-poll ceiling. Keep it under the idle timeout of whatever proxies the relay.
    max_wait: int = 25

    # Refuse text that looks like a credential (bridge tokens, private keys, API keys).
    secret_scan: bool = True

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            base_url=os.environ.get("RELAY_BASE_URL", "http://localhost:8080").rstrip("/"),
            data_dir=Path(os.environ.get("DATA_DIR", "./data")),
            max_file_bytes=_int("MAX_FILE_MB", 25) * 1024 * 1024,
            daily_upload_bytes=_int("DAILY_UPLOAD_MB", 200) * 1024 * 1024,
            max_json_bytes=_int("MAX_JSON_KB", 1024) * 1024,
            max_inline_bytes=_int("MAX_INLINE_KB", 512) * 1024,
            requests_per_minute=_int("REQUESTS_PER_MINUTE", 300),
            sends_per_hour=_int("SENDS_PER_HOUR", 120),
            enrolls_per_day=_int("ENROLLS_PER_DAY", 20),
            auth_fail_limit=_int("AUTH_FAIL_LIMIT", 10),
            auth_fail_window=_int("AUTH_FAIL_WINDOW", 600),
            auth_block_seconds=_int("AUTH_BLOCK_SECONDS", 900),
            lease_seconds=_int("LEASE_SECONDS", 900),
            max_lease_seconds=_int("MAX_LEASE_SECONDS", 3600),
            max_attempts=_int("MAX_ATTEMPTS", 3),
            input_required_days=_int("INPUT_REQUIRED_DAYS", 7),
            retention_days=_int("RETENTION_DAYS", 30),
            audit_days=_int("AUDIT_DAYS", 90),
            max_wait=_int("MAX_WAIT", 25),
            secret_scan=os.environ.get("SECRET_SCAN", "1") not in ("0", "false", "no"),
        )
