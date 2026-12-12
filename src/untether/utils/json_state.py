from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from untether.logging import get_logger

logger = get_logger(__name__)


def atomic_write_json(
    path: Path,
    payload: Any,
    *,
    indent: int = 2,
    sort_keys: bool = True,
    mode: int = 0o600,
) -> None:
    # #1595: state holds final answers, loop prompts and session ids, so it is
    # owner-only whatever the service umask; a rewrite tightens an old file.
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp_path = path.with_suffix(f"{path.suffix}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8") as handle:
            os.chmod(tmp_path, mode)  # before any content lands
            json.dump(payload, handle, indent=indent, sort_keys=sort_keys)
            handle.write("\n")
    except (TypeError, ValueError, OSError) as exc:
        logger.error(
            "json_state.write.serialize_failed",
            path=str(path),
            error=str(exc),
            error_type=exc.__class__.__name__,
        )
        raise
    try:
        os.replace(tmp_path, path)
    except OSError as exc:
        logger.error(
            "json_state.write.replace_failed",
            path=str(path),
            error=str(exc),
            error_type=exc.__class__.__name__,
        )
        raise
