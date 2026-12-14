"""Live-forecasting gate for the competition bot (no third-party imports, offline-testable).

Live mode is on when EITHER the env var PRAXIS_LIVE_ENABLED is "true" (case-insensitive)
OR the repo flag file competition/LIVE_ENABLED exists and its content is exactly "true"
(surrounding whitespace ignored). To pause the bot, change the file to "false" (or delete it).
"""
import os
from pathlib import Path
from typing import Mapping, Optional

DEFAULT_FLAG_FILE = Path(__file__).resolve().parent / "LIVE_ENABLED"


def live_enabled(env: Optional[Mapping[str, str]] = None, flag_file: Optional[Path] = None) -> bool:
    env = os.environ if env is None else env
    if str(env.get("PRAXIS_LIVE_ENABLED", "")).strip().lower() == "true":
        return True
    path = Path(flag_file) if flag_file is not None else DEFAULT_FLAG_FILE
    try:
        return path.read_text(encoding="utf-8").strip() == "true"
    except (OSError, UnicodeDecodeError):
        return False
