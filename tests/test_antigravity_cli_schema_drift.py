"""Zero-quota drift checks against the installed Antigravity CLI (#558, #976).

Pins the agy surface Untether depends on (flags, the unknown-flag signature,
mode/effort value lists, the ``-p /usage`` / ``/effort`` / ``/model`` payload
shapes, the invalid-model result) so an agy self-update that changes it fails
here before it fails in a chat.

Two tiers (08 §5, REVIEW m1):

- **ungated** — ``agy --version``, ``agy --help`` and the unknown-flag rc 2
  probe parse argv locally, and ``agy plugin validate`` checks the staged
  gate plugin on disk: no network, no sign-in. They run whenever ``agy`` is
  on PATH.
- **gated** (``UNTETHER_AGY_DRIFT=1``) — ``-p /model``, ``/effort``,
  ``/usage`` answer from Google's servers (zero tokens, zero turns, but a
  network round trip on the host's sign-in). A module probe skips them with a
  clear reason when the host isn't signed in or agy doesn't answer in 20 s —
  never a 60 s auth wait.

Every call runs in ``tmp_path`` with stdin from ``/dev/null`` and a 30 s
timeout; a timeout FAILS with the argv (a hang is drift worth seeing). The
real ``HOME`` is used (that is where the sign-in lives); nothing here writes
under ``~/.gemini``. CI has no ``agy``, so the module skips there; run the
gated tier on lba-1 the day of each rc's integration tests.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from untether.antigravity import gate_plugin
from untether.model import ResumeToken
from untether.runners import antigravity as agy
from untether.runners.antigravity import AntigravityRunner
from untether.runners.run_options import EngineRunOptions, apply_run_options
from untether.schemas import antigravity as agy_schema

# Last CLI these probes were re-derived against (the pack was written on
# 1.3.1; lba-1 self-updated to 1.3.2 on 2026-10-09, to 1.3.3 on 2026-10-10,
# to 1.3.4 on 2026-10-13, to 1.3.5 on 2026-10-14, to 1.3.6 and to 1.4.0 on
# 2026-10-16, with no drift here any time; 1.3.4 added the unknown-agent
# refusal pinned below, 1.3.5 the ``auto`` mode, #1091; 1.3.6 changed no
# flag, #1156; 1.4.0 neither, but its ``plugin validate`` now applies the
# loader's own rules, pinned below, #1160; 1.4.10 on 2026-10-30, no flag or
# stream change, only a "no logo" validate note, #1209; 1.5.10 on 2026-11-18,
# no drift, gated tier green, #1254; 1.5.12 on 2026-11-19, gated tier green,
# but the file tools are ``read_file`` / ``write_file`` / ``edit_file`` with
# ``Path`` now, which no zero-token probe shows, #1272; 1.5.18 on 2026-11-27,
# no drift, re-run for #977; 1.6.2 on 2026-12-23, gated tier green, changelog
# read from 1.5.19, #1742; 1.6.4 on 2026-12-24, gated tier green, changelog
# read for 1.6.3 and 1.6.4, #1769).
PROBED_CLI_VERSION = "1.6.4"

pytestmark = pytest.mark.skipif(
    shutil.which("agy") is None, reason="agy (Antigravity CLI) not installed"
)

_TIMEOUT_S = 30
_PROBE_TIMEOUT_S = 20
_GATED = os.environ.get("UNTETHER_AGY_DRIFT") == "1"
_VALID_RE = re.compile(r"\(valid: ([^)]*)\)")
# agy --mode values Untether relies on: accept-edits is what every Workspace
# run passes (without it agy refuses file writes inside the project); 09/15
# use plan.
_UNTETHER_AGY_MODES = {"accept-edits", "plan"}
# Every --mode value agy offers, each one reviewed against Untether's modes
# (#1091: ``auto`` is never passed; see the register in
# docs/reference/runners/antigravity/runner.md). A new value fails here.
_REVIEWED_AGY_MODES = {"accept-edits", "auto", "plan"}
_HELP_MODES_RE = re.compile(r"^\s*--mode\b.*\(([a-z, -]+)\)\s*$", re.MULTILINE)
_REQUIRED_EFFORTS = {"low", "medium", "high"}


def _run_agy(
    args: list[str], tmp_path: Path, *, timeout: float = _TIMEOUT_S
) -> subprocess.CompletedProcess[str]:
    argv = ["agy", *args]
    try:
        return subprocess.run(  # nosec B603 — fixed argv, no shell
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=tmp_path,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(
            f"agy did not exit within {timeout}s for argv {argv!r} — a "
            f"zero-quota probe now blocks; re-derive it (last green on agy "
            f"{PROBED_CLI_VERSION})"
        )


def _events(stdout: str) -> list[dict[str, Any]]:
    """Every stdout line is a JSON object Untether's schema decodes."""
    out: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        if not line.strip():
            continue
        agy_schema.decode_event(line.encode())
        obj = json.loads(line)
        assert isinstance(obj, dict), line[:200]
        out.append(obj)
    return out


def _command_data(stdout: str, name: str) -> dict[str, Any]:
    events = _events(stdout)
    commands = [e for e in events if e.get("event") == "command_result"]
    assert commands, f"no command_result in {stdout[:300]!r}"
    command = commands[0]["command"]
    assert command["name"] == name
    (result,) = [e for e in events if e.get("event") == "result"]
    assert result["result"]["status"] == "SUCCESS"
    assert result["result"].get("num_turns") == 0
    usage = result["result"].get("usage") or {}
    assert usage.get("total_tokens", 0) == 0
    return command["data"]


# ── ungated: argv only, no network ──────────────────────────────────────────


def test_version_at_least_minimum(tmp_path: Path) -> None:
    proc = _run_agy(["--version"], tmp_path)
    assert proc.returncode == 0, proc.stderr[:300]
    parsed = agy.parse_agy_version(proc.stdout)
    assert parsed is not None, proc.stdout[:200]
    assert parsed >= agy._MIN_AGY_VERSION


def _help(tmp_path: Path) -> str:
    proc = _run_agy(["--help"], tmp_path)
    assert proc.returncode == 0
    return proc.stdout + proc.stderr


def _untether_flags() -> set[str]:
    """Every flag the runner's own ``build_args`` emits (Workspace, Full
    access and ``--conversation`` runs; ``/continue`` is one of those since
    #1039)."""
    runner = AntigravityRunner(antigravity_cmd="agy", model="probe-model")
    flags: set[str] = set()
    for mode in ("workspace", "full"):
        with apply_run_options(EngineRunOptions(permission_mode=mode)):
            for resume in (
                None,
                ResumeToken(engine="antigravity", value="0" * 36),
            ):
                args = runner.build_args("p", resume, state=None)
                # Values are joined (``--model=x``): compare the flag name.
                flags.update(a.partition("=")[0] for a in args if a.startswith("--"))
    return flags


def test_help_lists_untether_flags(tmp_path: Path) -> None:
    text = _help(tmp_path)
    built = _untether_flags()
    assert {"--input-format", "--print-timeout", "--disable-slash-commands"} <= built
    # Later phases add --mode (plan, rc3) and --effort (05).
    wanted = built | {"--mode", "--effort", "--model", "--output-format"}
    missing = sorted(
        f for f in wanted if re.search(rf"^\s*{f}\b", text, re.MULTILINE) is None
    )
    assert not missing, f"agy --help no longer lists {missing}"


def test_runner_probed_version_matches() -> None:
    """The runner's ``newer_than_probed`` note and this suite name the same
    agy, so a bump can't update one and forget the other (#1091)."""
    assert agy.PROBED_CLI_VERSION == PROBED_CLI_VERSION


def test_help_mode_values_reviewed(tmp_path: Path) -> None:
    """agy lists its --mode values in --help. Untether passes only its own
    two; every other value has been reviewed native-first (#1091)."""
    match = _HELP_MODES_RE.search(_help(tmp_path))
    assert match, "agy --help no longer lists --mode values in parentheses"
    values = {v.strip() for v in match.group(1).split(",")}
    assert values >= _UNTETHER_AGY_MODES, values
    assert values == _REVIEWED_AGY_MODES, (
        f"agy --mode now offers {sorted(values)}: review the new value against "
        f"Workspace / Ask me / Plan first / Full access and record it in the "
        f"register (last green on agy {PROBED_CLI_VERSION})"
    )


def test_help_print_timeout_default_zero(tmp_path: Path) -> None:
    """Untether passes ``--print-timeout 0`` explicitly; the help still says
    0 waits for the turn (REVIEW m2 — agy's docs still say 5m)."""
    line = next(
        (
            ln
            for ln in _help(tmp_path).splitlines()
            if ln.strip().startswith("--print-timeout")
        ),
        "",
    )
    assert "(default 0s)" in line, line


def test_unknown_flag_rc2_signature(tmp_path: Path) -> None:
    proc = _run_agy(["--untether-drift-probe"], tmp_path)
    assert proc.returncode == 2
    assert "flags provided but not defined" in proc.stderr
    # The stderr-hook/argv diagnostic keys on that wording (phase 03).
    first = proc.stderr.splitlines()[0]
    assert first.startswith("flags provided but not defined")


def test_gate_plugin_passes_plugin_validate(tmp_path: Path) -> None:
    """``untether agy-gate install`` stages the plugin and refuses to install
    it unless ``agy plugin validate`` passes (R3-1). agy 1.4.0 made validate
    apply the loader's own rules and warn about unknown ``plugin.json``
    fields and misplaced files, so pin that the staged gate has no warning
    or error, ``--strict`` included (#1160, #1209). Local only: no network."""
    staged = tmp_path / gate_plugin.PLUGIN_NAME
    staged.mkdir()
    files = gate_plugin.template_files(gate_plugin.DEFAULT_WAIT_S)
    for name, data in files.items():
        (staged / name).write_bytes(data)
    (staged / gate_plugin.MANIFEST_FILE).write_bytes(
        gate_plugin._manifest_bytes(files, gate_plugin.DEFAULT_WAIT_S)
    )
    proc = _run_agy(["plugin", "validate", str(staged)], tmp_path)
    assert proc.returncode == 0, (proc.stdout + proc.stderr)[:500]
    version = agy.parse_agy_version(_run_agy(["--version"], tmp_path).stdout)
    if version is None or version < (1, 4, 0):
        return  # --strict / --json arrived in 1.4.0
    strict = _run_agy(
        ["plugin", "validate", "--strict", "--json", str(staged)], tmp_path
    )
    assert strict.returncode == 0, (strict.stdout + strict.stderr)[:500]
    report = json.loads(strict.stdout)
    assert report["name"] == gate_plugin.PLUGIN_NAME
    # agy 1.4.9 adds a "no logo" note; the gate is never published, so only
    # warnings and errors count (#1209).
    findings = [f for f in report["findings"] if f.get("severity") != "note"]
    assert findings == [], report["findings"]
    assert report["components"]["hooks"] == 1, report["components"]


# ── gated: zero-token network probes ────────────────────────────────────────

gated = pytest.mark.skipif(
    not _GATED, reason="set UNTETHER_AGY_DRIFT=1 to run agy's network probes"
)


@pytest.fixture(scope="module")
def signed_in(tmp_path_factory: pytest.TempPathFactory) -> subprocess.CompletedProcess:
    """One cheap ``-p /model --mode bogus`` call: proves the host is signed
    in (else skip, never a 60 s wait) and doubles as the --mode probe."""
    if not _GATED:
        pytest.skip("set UNTETHER_AGY_DRIFT=1 to run agy's network probes")
    tmp = tmp_path_factory.mktemp("agy-drift")
    argv = ["agy", "-p", "/model", "--mode", "bogus", "--output-format", "stream-json"]
    try:
        proc = subprocess.run(  # nosec B603 — fixed argv, no shell
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_PROBE_TIMEOUT_S,
            cwd=tmp,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.skip(f"agy -p /model didn't answer in {_PROBE_TIMEOUT_S}s")
    if any(
        agy.stderr_kill_kind(line) == "auth" for line in proc.stderr.splitlines()
    ) or ("authentication failed" in proc.stdout):
        pytest.skip("agy isn't signed in on this host")
    return proc


@gated
def test_mode_values_cover_untether_modes(
    signed_in: subprocess.CompletedProcess,
) -> None:
    assert signed_in.returncode == 0
    match = _VALID_RE.search(signed_in.stderr)
    assert "unrecognized --mode value" in signed_in.stderr and match, signed_in.stderr
    values = {v.strip() for v in match.group(1).split(",")}
    assert values >= _UNTETHER_AGY_MODES, values
    assert agy.stderr_kill_kind(signed_in.stderr) is None
    _command_data(signed_in.stdout, "model")


@gated
def test_effort_values_superset(
    signed_in: subprocess.CompletedProcess, tmp_path: Path
) -> None:
    proc = _run_agy(
        ["-p", "/model", "--effort", "bogus", "--output-format", "stream-json"],
        tmp_path,
    )
    assert proc.returncode == 1
    match = _VALID_RE.search(proc.stderr)
    assert "invalid --effort" in proc.stderr and match, proc.stderr[:300]
    values = {v.strip() for v in match.group(1).split(",")}
    assert values >= _REQUIRED_EFFORTS, values  # xhigh / max allowed, not required
    (result,) = _events(proc.stdout)
    assert result["result"]["status"] == "ERROR"


@gated
def test_default_model_efforts(
    signed_in: subprocess.CompletedProcess, tmp_path: Path
) -> None:
    proc = _run_agy(["-p", "/effort", "--output-format", "stream-json"], tmp_path)
    assert proc.returncode == 0, proc.stderr[:300]
    data = _command_data(proc.stdout, "effort")
    assert isinstance(data.get("adjustable"), bool)
    if data["adjustable"]:
        available = data.get("available")
        assert isinstance(available, list) and available
        assert {"low", "high"} <= set(available), available
        assert data.get("current") in available


@gated
def test_joined_flag_values_are_never_parsed_as_flags(
    signed_in: subprocess.CompletedProcess, tmp_path: Path
) -> None:
    """Pins what ``utils/antigravity_argv.py`` relies on (agy 1.3.2): a
    dash-leading token after ``--model`` is parsed as a flag
    (``--model --version`` prints the version), while the joined
    ``--flag=value`` form is always a value. ``--conversation=`` rests on
    the same parser. If the joined form ever stops being a value, the
    validator is the only defence left — fix the runner before shipping."""
    joined = _run_agy(
        ["-p", "/effort", "--output-format", "stream-json", "--model=--version"],
        tmp_path,
    )
    assert joined.returncode == 1, joined.stdout[:300]
    assert "invalid model selection" in joined.stderr, joined.stderr[:300]
    assert '"--version"' in joined.stderr  # read as the model id
    assert not re.fullmatch(r"\d+\.\d+(\.\d+)?", joined.stdout.strip())

    ok = _run_agy(
        ["-p", "/effort", "--output-format", "stream-json", "--effort=high"],
        tmp_path,
    )
    assert "flags provided but not defined" not in ok.stderr, ok.stderr[:300]

    conversation = _run_agy(
        [
            "-p",
            "/effort",
            "--output-format",
            "stream-json",
            "--conversation=--version",
        ],
        tmp_path,
    )
    assert not re.fullmatch(r"\d+\.\d+(\.\d+)?", conversation.stdout.strip())
    assert "flags provided but not defined" not in conversation.stderr


@gated
def test_usage_payload_shape(
    signed_in: subprocess.CompletedProcess, tmp_path: Path
) -> None:
    proc = _run_agy(["-p", "/usage", "--output-format", "stream-json"], tmp_path)
    assert proc.returncode == 0, proc.stderr[:300]
    data = _command_data(proc.stdout, "usage")
    groups = data.get("groups")
    assert isinstance(groups, list) and groups
    for group in groups:
        assert isinstance(group.get("name"), str)
        buckets = group.get("buckets")
        assert isinstance(buckets, list) and buckets
        for bucket in buckets:
            assert isinstance(bucket.get("id"), str)
            assert bucket.get("window") in {"5h", "weekly"}, bucket
            fraction = bucket.get("remaining_fraction")
            assert isinstance(fraction, int | float) and 0 <= fraction <= 1
            reset = bucket.get("reset_time")
            if reset is None:
                # agy 1.6.1 omits reset_time for a window that hasn't started
                # (agy's own text output leaves the column blank), #1691.
                assert "reset_time" not in bucket and fraction == 1, bucket
                continue
            assert isinstance(reset, str)
            assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z", reset)


@gated
def test_invalid_model_shape(
    signed_in: subprocess.CompletedProcess, tmp_path: Path
) -> None:
    proc = _run_agy(
        [
            "-p",
            "/model",
            "--model",
            "does-not-exist-model",
            "--output-format",
            "stream-json",
        ],
        tmp_path,
    )
    assert proc.returncode == 1
    events = _events(proc.stdout)
    assert not any(e.get("event") == "init" for e in events)
    (result,) = events
    assert result["event"] == "result"
    assert result["result"]["status"] == "ERROR"
    assert "invalid model selection" in result["result"]["error"]


@gated
def test_unknown_agent_is_refused(
    signed_in: subprocess.CompletedProcess, tmp_path: Path
) -> None:
    """agy 1.3.4: an ``--agent`` name that matches no agent ends a headless
    run with rc 1 and an ERROR result naming the available agents (1.3.3 and
    older ran the default agent, shell included). Untether passes
    ``--agent=untether-workspace`` only once the file is in place, so this
    is the backstop: a missing Workspace agent can no longer fall back to a
    shell-capable one."""
    version = agy.parse_agy_version(_run_agy(["--version"], tmp_path).stdout)
    if version is None or version < (1, 3, 4):
        pytest.skip(f"agy {version} predates the unknown-agent refusal (1.3.4)")
    proc = _run_agy(
        [
            "-p",
            "/effort",
            "--output-format",
            "stream-json",
            "--agent=untether-drift-probe-missing",
        ],
        tmp_path,
    )
    assert proc.returncode == 1, proc.stdout[:300]
    (result,) = _events(proc.stdout)
    assert result["result"]["status"] == "ERROR"
    assert 'unknown agent "untether-drift-probe-missing"' in result["result"]["error"]
    assert result["result"]["usage"]["total_tokens"] == 0
