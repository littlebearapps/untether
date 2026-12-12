from __future__ import annotations

import os
import stat
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import tomli_w

from .logging import get_logger

logger = get_logger(__name__)

HOME_CONFIG_PATH = Path.home() / ".untether" / "untether.toml"


class ConfigError(RuntimeError):
    pass


class MalformedConfigError(ConfigError):
    """The config file isn't valid TOML (or UTF-8) — e.g. caught mid-save.

    ``detail`` is the parser's own message, as logged (#1049/#1050)."""

    def __init__(self, message: str, *, detail: str) -> None:
        super().__init__(message)
        self.detail = detail


def ensure_table(
    config: dict[str, Any],
    key: str,
    *,
    config_path: Path,
    label: str | None = None,
) -> dict[str, Any]:
    value = config.get(key)
    if value is None:
        table: dict[str, Any] = {}
        config[key] = table
        return table
    if not isinstance(value, dict):
        name = label or key
        raise ConfigError(f"Invalid `{name}` in {config_path}; expected a table.")
    return value


def read_config(cfg_path: Path, *, log_toml_errors: bool = True) -> dict:
    """Read and parse ``cfg_path``.

    #1049/#1050: a caller that can fall back to the last good config (the
    config watcher, per-run settings reads) passes ``log_toml_errors=False``
    and logs the :class:`MalformedConfigError` itself, at WARNING while the
    file may just be mid-save. Everyone else gets today's ERROR here.
    """
    if cfg_path.exists() and not cfg_path.is_file():
        logger.error("config.read.not_file", path=str(cfg_path))
        raise ConfigError(f"Config path {cfg_path} exists but is not a file.") from None
    try:
        raw = cfg_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        logger.warning("config.read.missing", path=str(cfg_path))
        raise ConfigError(f"Missing config file {cfg_path}.") from None
    except OSError as e:
        logger.error("config.read.os_error", path=str(cfg_path), error=str(e))
        raise ConfigError(f"Failed to read config file {cfg_path}: {e}") from e
    try:
        return tomllib.loads(raw)
    except tomllib.TOMLDecodeError as e:
        if log_toml_errors:
            logger.error("config.read.toml_error", path=str(cfg_path), error=str(e))
        raise MalformedConfigError(
            f"Malformed TOML in {cfg_path}: {e}", detail=str(e)
        ) from None


def load_or_init_config(path: str | Path | None = None) -> tuple[dict, Path]:
    if path is None:
        env_path = os.environ.get("UNTETHER_CONFIG_PATH")
        if env_path:
            path = env_path
    cfg_path = Path(path).expanduser() if path else HOME_CONFIG_PATH
    if cfg_path.exists() and not cfg_path.is_file():
        raise ConfigError(f"Config path {cfg_path} exists but is not a file.") from None
    if not cfg_path.exists():
        return {}, cfg_path
    return read_config(cfg_path), cfg_path


@dataclass(frozen=True, slots=True)
class ProjectConfig:
    alias: str
    path: Path
    worktrees_dir: Path
    default_engine: str | None = None
    worktree_base: str | None = None
    chat_id: int | None = None

    @property
    def worktrees_root(self) -> Path:
        if self.worktrees_dir.is_absolute():
            return self.worktrees_dir
        return self.path / self.worktrees_dir


@dataclass(frozen=True, slots=True)
class ProjectsConfig:
    projects: dict[str, ProjectConfig]
    default_project: str | None = None
    chat_map: dict[int, str] = field(default_factory=dict)

    def resolve(self, alias: str | None) -> ProjectConfig | None:
        if alias is None:
            if self.default_project is None:
                logger.debug(
                    "config.resolve.failed", alias=alias, reason="no_default_project"
                )
                return None
            result = self.projects.get(self.default_project)
            if result is None:
                logger.debug(
                    "config.resolve.failed",
                    alias=self.default_project,
                    reason="default_project_not_found",
                )
            return result
        result = self.projects.get(alias.lower())
        if result is None:
            logger.debug("config.resolve.failed", alias=alias, reason="alias_not_found")
        return result

    def project_for_chat(self, chat_id: int | str | None) -> str | None:
        if chat_id is None:
            return None
        if isinstance(chat_id, str):
            return None
        return self.chat_map.get(chat_id)

    def project_chat_ids(self) -> tuple[int, ...]:
        return tuple(self.chat_map.keys())


#: #1219: group/other permission bits.
_GROUP_OTHER_BITS = 0o077


def _has_inline_secret(raw: dict[str, Any]) -> bool:
    """The TOML holds the bot token or a webhook ``secret`` itself."""
    telegram = (raw.get("transports") or {}).get("telegram") or {}
    if raw.get("bot_token") or (
        isinstance(telegram, dict) and telegram.get("bot_token")
    ):
        return True
    triggers = raw.get("triggers") or {}
    webhooks = triggers.get("webhooks") if isinstance(triggers, dict) else None
    return isinstance(webhooks, list) and any(
        isinstance(hook, dict) and hook.get("secret") for hook in webhooks
    )


def _readable_by_others(path: Path) -> bool:
    try:
        return bool(stat.S_IMODE(path.stat().st_mode) & _GROUP_OTHER_BITS)
    except OSError:
        return False


def config_permission_fixes(path: Path, raw: dict[str, Any]) -> tuple[str, ...]:
    """#1219: ``chmod`` commands that make the config, its directory and its
    backups private, or ``()`` when nothing needs fixing.

    The file counts only when the TOML holds an inline secret; the directory
    also counts when it holds Untether's state JSON (final answers, loop
    prompts, session ids, #1595), and so do state files readable by others.
    A ``<name>.bak*`` backup always counts (it may hold an older token).
    Never reads or returns a secret value.
    """
    fixes: list[str] = []
    inline_secret = _has_inline_secret(raw)
    try:
        state_files = sorted(path.parent.glob("*.json"))
        backups = sorted(path.parent.glob(f"{path.name}.bak*"))
    except OSError:
        state_files, backups = [], []
    if inline_secret and _readable_by_others(path):
        fixes.append(f"chmod 600 {path}")
    if (inline_secret or state_files) and _readable_by_others(path.parent):
        fixes.append(f"chmod 700 {path.parent}")
    if any(_readable_by_others(state) for state in state_files):
        fixes.append(f"chmod 600 {path.parent}/*.json")
    if any(_readable_by_others(backup) for backup in backups):
        fixes.append(f"chmod 600 {path.parent / path.name}.bak*")
    return tuple(fixes)


def dump_toml(config: dict[str, Any]) -> str:
    try:
        dumped = tomli_w.dumps(config)
    except (TypeError, ValueError) as e:
        raise ConfigError(f"Unsupported config value: {e}") from None
    return dumped


def write_config(config: dict[str, Any], path: Path) -> None:
    """Write ``config`` atomically: temp file in the same directory, fsync,
    ``os.replace``. A reader never sees a half-written file (#1049). The file
    is owner-only: a new one is 0600 (it holds the bot token), an existing
    one keeps its owner bits and loses any group/other bits (#1219), and a
    new directory is 0700."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    payload = dump_toml(config)
    try:
        old_mode: int | None = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        old_mode = None
    mode = old_mode & 0o600 if old_mode is not None else None
    if old_mode is not None and mode != old_mode:
        logger.info(
            "config.file_mode_tightened",
            path=str(path),
            old_mode=oct(old_mode),
            new_mode=oct(mode or 0),
        )
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp_path = Path(tmp.name)
        if mode is not None:
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
        logger.debug("config.written", path=str(path))
    except OSError as e:
        logger.error("config.write.failed", path=str(path), error=str(e))
        raise ConfigError(f"Failed to write config file {path}: {e}") from e
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.debug(
                    "config.write.cleanup_failed",
                    path=str(tmp_path),
                    error=str(exc),
                )
