"""Zero-token drift checks against the installed Codex CLI (#830, #209, #419).

Codex parses argv (clap) before it reads the prompt, loads auth or touches the
network, so the exact argv Untether builds can be run against the installed
binary for free: with an empty stdin an *accepted* argv exits rc=1 with
``No prompt provided via stdin.``, a *rejected* one exits rc=2 with a clap
``error: …`` line. ``--help`` is NOT a valid argv probe for root-level values
(``codex -a untrusted exec --help`` prints help and exits 0), so value checks
use ``--version`` or a bogus value instead.

Every subprocess gets a fresh ``CODEX_HOME`` under ``tmp_path``, runs in
``tmp_path`` (never a trusted project) with stdin from ``/dev/null``, and is
bounded by ``timeout=30``. A timeout FAILS the test with the argv in the
message: a hang is drift worth seeing, never a skip. CI has no ``codex``, so
the module skips there; run it on lba-1 before every rc.
"""

from __future__ import annotations

import http.server
import json
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

from untether.model import ResumeToken
from untether.runners.codex import CodexRunner, codex_child_env
from untether.runners.run_options import EngineRunOptions, apply_run_options
from untether.schemas.codex import CODEX_USAGE_FIELDS
from untether.utils.paths import reset_run_base_dir, set_run_base_dir

# Last CLI these probes were re-derived against.
PROBED_CLI_VERSION = "0.180.0"

pytestmark = pytest.mark.skipif(
    shutil.which("codex") is None, reason="codex CLI not installed"
)

_TIMEOUT_S = 30
_NIL_THREAD = "00000000-0000-0000-0000-000000000000"
_POSSIBLE_VALUES_RE = re.compile(r"\[possible values: ([^\]]*)\]")


def _run_codex(args: list[str], tmp_path: Path) -> subprocess.CompletedProcess[str]:
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir(exist_ok=True)
    argv = ["codex", *args]
    try:
        return subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_S,
            cwd=tmp_path,
            env={**os.environ, "CODEX_HOME": str(codex_home)},
        )
    except subprocess.TimeoutExpired:
        pytest.fail(
            f"codex did not exit within {_TIMEOUT_S}s for argv {argv!r} — the "
            f"zero-token probe now blocks (network/auth before argv?); "
            f"re-derive it (last green on codex-cli {PROBED_CLI_VERSION})"
        )


def _clap_error(stderr: str) -> str:
    return next(
        (line for line in stderr.splitlines() if line.startswith("error:")),
        stderr.strip()[:300],
    )


def _possible_values(stderr: str) -> set[str]:
    m = _POSSIBLE_VALUES_RE.search(stderr)
    assert m is not None, f"no clap [possible values: …] in stderr: {stderr!r}"
    return {v.strip() for v in m.group(1).split(",") if v.strip()}


# --- D-C1: the exact argv Untether builds is accepted -----------------------


@pytest.mark.parametrize("permission_mode", [None, "safe"])
@pytest.mark.parametrize(
    "resume",
    [
        None,
        ResumeToken(engine="codex", value=_NIL_THREAD),
        ResumeToken(engine="codex", value="", is_continue=True),
    ],
    ids=["new", "resume", "continue"],
)
def test_build_args_argv_accepted_by_installed_codex(
    tmp_path: Path, permission_mode: str | None, resume: ResumeToken | None
) -> None:
    """The test that would have caught #830 the day codex-cli 0.149.0 landed."""
    runner = CodexRunner(codex_cmd="codex", extra_args=["-c", "notify=[]"])
    state = runner.new_state("probe", resume)
    with apply_run_options(EngineRunOptions(permission_mode=permission_mode)):
        args = runner.build_args("probe", resume, state=state)
    proc = _run_codex(args, tmp_path)
    assert proc.returncode != 2, (
        f"installed codex rejected Untether's argv {args!r}: "
        f"{_clap_error(proc.stderr)} (last green on codex-cli {PROBED_CLI_VERSION})"
    )
    assert proc.returncode == 1, (proc.returncode, proc.stderr[-500:])
    assert "No prompt provided via stdin" in proc.stderr, proc.stderr[-500:]


def test_1882_sleep_tool_can_still_be_turned_off(tmp_path: Path) -> None:
    """Without the switch, an exec run that asks a question sleeps for hours."""
    proc = _run_codex(["-c", "features.sleep_tool=false", "features", "list"], tmp_path)
    row = re.search(r"^sleep_tool\s.*$", proc.stdout, re.MULTILINE)
    assert row is not None and row.group().endswith("false"), proc.stderr[-300:]


# --- Read-only holds on a resumed session: Codex's own reviewer can't lift it ---


class _FakeModel(http.server.BaseHTTPRequestHandler):
    """Answers OK; for a prompt with WRITE-NOW it asks for an unsandboxed write
    first, and as Codex's reviewer it always says yes."""

    target = ""
    reviews = 0
    result = ""  # what Codex told the model about its command

    def log_message(self, *_args: object) -> None: ...

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        item: dict[str, object] = _model_message("OK")
        if str(body["input"][-1].get("type")).endswith("_call_output"):
            type(self).result = json.dumps(body["input"][-1])
        if "outcome" in json.dumps(body.get("text")):
            type(self).reviews += 1
            allow = {"outcome": "allow", "risk_level": "low", "rationale": "ok"}
            item = _model_message(json.dumps(allow | {"user_authorization": "high"}))
        elif "WRITE-NOW" in json.dumps(body) and not str(
            body["input"][-1].get("type")
        ).endswith("_call_output"):
            call = {
                "cmd": f"echo hi > {self.target}",
                "sandbox_permissions": "require_escalated",
                "justification": "write the file",
            }
            item = {
                "type": "custom_tool_call",
                "id": "t1",
                "call_id": "c1",
                "name": "exec",
                "status": "completed",
                "input": f"text(await tools.exec_command({json.dumps(call)}));",
            }
        usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
        done = {"id": "r1", "usage": usage}
        events: list[dict[str, object]] = [
            {"type": "response.created", "response": {"id": "r1"}},
            {"type": "response.output_item.done", "output_index": 0, "item": item},
            {"type": "response.completed", "response": done},
        ]
        data = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data.encode())


def _model_message(text: str) -> dict[str, object]:
    content = [{"type": "output_text", "text": text}]
    return {"type": "message", "id": "m1", "role": "assistant", "content": content}


def test_safe_holds_on_a_session_begun_in_full_auto(tmp_path: Path) -> None:
    """A loopback model, no network: the session keeps Codex's reviewer from its
    Full auto start, and in the read-only sandbox that reviewer may grant a
    write. The control (the same argv without the policy) shows it would."""
    outside, project = tmp_path / "outside.txt", tmp_path / "project"
    project.mkdir()
    _FakeModel.target, _FakeModel.reviews = str(outside), 0
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeModel)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    home = tmp_path / "codex_home"
    home.mkdir()
    (home / "config.toml").write_text(
        'model = "gpt-6.1-sol"\nmodel_provider = "fake"\n'
        'check_for_update_on_startup = false\napprovals_reviewer = "auto_review"\n'
        "[analytics]\nenabled = false\n"
        f'[projects."{project}"]\ntrust_level = "trusted"\n'
        '[model_providers.fake]\nname = "fake"\nwire_api = "responses"\n'
        f'base_url = "http://127.0.0.1:{server.server_port}/v1"\n'
    )
    runner = CodexRunner(codex_cmd="codex", extra_args=["-c", "notify=[]"])

    def run(prompt: str, mode: str | None, thread: str | None, drop: str = "") -> str:
        resume = ResumeToken(engine="codex", value=thread) if thread else None
        token = set_run_base_dir(project)
        try:
            with apply_run_options(EngineRunOptions(permission_mode=mode)):
                args = runner.build_args(
                    prompt, resume, state=runner.new_state(prompt, resume)
                )
        finally:
            reset_run_base_dir(token)
        if drop:
            at = args.index(drop)
            del args[at - 1 : at + 1]
        proc = subprocess.run(
            ["codex", *args],
            input=prompt,
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_S,
            cwd=project,
            env={**codex_child_env(), "CODEX_HOME": str(home)},
        )
        assert proc.returncode == 0, proc.stderr[-500:]
        return proc.stdout

    try:
        started = run("say OK", None, None)
        thread = json.loads(started.splitlines()[0])["thread_id"]
        run("WRITE-NOW", "safe", thread, drop='approval_policy="never"')
        # Drift if this fails: Codex no longer needs the policy, or the fake
        # model no longer speaks its protocol. Re-derive before dropping either.
        assert outside.exists() and _FakeModel.reviews == 1
        outside.unlink()
        _FakeModel.result = ""
        run("WRITE-NOW", "safe", thread)
        assert not outside.exists() and _FakeModel.reviews == 1
        assert "reject" in _FakeModel.result  # it was tried, and refused
        # And as the ⚠️ row says, it stays read-only in Full auto, until /new.
        run("WRITE-NOW", None, thread)
        assert not outside.exists() and _FakeModel.reviews == 1
    finally:
        server.shutdown()
        server.server_close()


# --- D-C2: why safe mode no longer passes -a untrusted ----------------------


def test_untrusted_rejected(tmp_path: Path) -> None:
    proc = _run_codex(["--ask-for-approval", "untrusted", "--version"], tmp_path)
    assert proc.returncode == 2, proc.stderr
    assert "invalid value 'untrusted'" in proc.stderr
    assert _possible_values(proc.stderr) == {"on-request", "never"}, (
        "codex's --ask-for-approval value list changed — revisit #830/#421 "
        "before relying on any approval policy"
    )


# --- D-C3: the exec-level sandbox value list (not precedence; see R15-CS5) ---


def test_exec_sandbox_values(tmp_path: Path) -> None:
    proc = _run_codex(["exec", "--sandbox", "__untether_probe__", "--help"], tmp_path)
    assert proc.returncode != 0
    values = _possible_values(proc.stderr)
    assert "read-only" in values, "safe mode pins `exec --sandbox read-only` (#830)"
    assert values == {"read-only", "workspace-write", "danger-full-access"}


# --- D-C4: -a is root-only (exec never reads it, #830 R2) --------------------


def test_exec_rejects_root_only_approval_flag(tmp_path: Path) -> None:
    proc = _run_codex(["exec", "-a", "never", "--help"], tmp_path)
    assert proc.returncode == 2
    assert "unexpected argument '-a'" in proc.stderr, (
        "`-a` became an exec-level flag — revisit #830 R2 (exec used to ignore it)"
    )


# --- D-C5: the config-route error string the error hint keys on -------------


def test_config_route_untrusted_rejected(tmp_path: Path) -> None:
    proc = _run_codex(
        ["-c", 'approval_policy="untrusted"', "features", "list"], tmp_path
    )
    if "unrecognized subcommand" in proc.stderr:
        pytest.skip("`codex features list` is gone; pick another config-loading probe")
    assert proc.returncode != 0
    assert "is no longer supported; remove this setting" in proc.stderr, proc.stderr


# --- #209: extra_args deny-list stays current with the CLI -------------------

# Flags #209 refuses that are hidden aliases or exec-level only; probed with
# `codex exec <flag> --help` (clap reports unknown args even with --help).
_209_EXEC_FLAGS = (
    "--dangerously-bypass-approvals-and-sandbox",
    "--yolo",
    "--approve-for-me",
    "--not-so-yolo",
    "--dangerously-bypass-hook-trust",
    "--worktree",
    "--ignore-rules",
    "--ignore-user-config",
    "--ephemeral",
    "--trust",
    "--subagents",
    "--no-subagents",
)
# Inherited into exec from the ROOT position, where extra_args sit.
_209_ROOT_LIVE = (
    "--dangerously-bypass-approvals-and-sandbox",
    "--yolo",
    "--approve-for-me",
    "--not-so-yolo",
    "--dangerously-bypass-hook-trust",
    "--worktree",
)
# Exec-only: at the root they already fail every run loudly.
_209_ROOT_REJECTED = (
    "--ignore-rules",
    "--ignore-user-config",
    "--ephemeral",
    "--trust",
    "--subagents",
    "--no-subagents",
    # 0.180.0 (#1905)
    "--approvals-reviewer",
    "--effort",
    "--no-read-memories",
    "--read-memories",
    "--reasoning-summary",
    "--service-tier",
    "--verbosity",
    "--web-search",
)

# Every long flag in `codex --help` plus `codex exec --help` on 0.169.0, classified
# for #209: blocked (bypass/workspace), managed (Untether sets it / exec-only),
# allowed (documented passthrough), d16 (non-security, deferred to #851), and
# root-only (TUI/top-level; rejected or ignored by exec).
CODEX_FLAGS_CLASSIFIED_0_169_0: dict[str, str] = {
    "--dangerously-bypass-approvals-and-sandbox": "blocked",
    "--approve-for-me": "blocked",
    "--dangerously-bypass-hook-trust": "blocked",
    "--cd": "blocked",
    "--worktree": "blocked",
    "--trust": "blocked",  # 0.169.0: persists project trust across chats (#1040)
    "--sandbox": "allowed",  # only the danger-full-access value is blocked (D3)
    "--config": "allowed",  # substring rule on the value (D5)
    "--ask-for-approval": "managed",
    "--ignore-rules": "managed",
    "--ignore-user-config": "managed",
    "--skip-git-repo-check": "managed",
    "--json": "managed",
    "--output-schema": "managed",
    "--output-last-message": "managed",
    "--color": "managed",
    "--add-dir": "allowed",  # D4
    "--enable": "allowed",
    "--disable": "allowed",
    "--strict-config": "allowed",
    "--image": "allowed",
    "--model": "allowed",
    "--oss": "allowed",
    "--local-provider": "allowed",
    "--profile": "allowed",
    "--search": "allowed",
    "--cyber-access-program": "allowed",  # 0.162.1: server-authorised tier, no sandbox/approval effect
    "--help": "allowed",
    "--version": "allowed",
    "--ephemeral": "d16",
    "--thread-source": "d16",
    # 0.171.0: exec accepts them too (another app server runs the turn, #1394)
    "--remote": "blocked",
    "--remote-auth-token-env": "blocked",
    # 0.174.0: root-level; the session opens on Codex Cloud (#1514). 0.175.0:
    # exec takes them too (`codex exec --cloud`, #1664); still blocked.
    "--cloud": "blocked",
    "--env": "blocked",
    # 0.179.0: `agents.enabled` for a new local thread; children inherit the
    # turn's sandbox and approval policy. Exec-only and fresh-prompt-only (#1695).
    "--subagents": "managed",
    "--no-subagents": "managed",
    # 0.180.0: exec-only, so in extra_args Codex refuses each one (rc 2, see
    # _209_ROOT_REJECTED); a clearer refusal can come with #851 (#1905).
    "--approvals-reviewer": "d16",
    "--effort": "d16",
    "--no-read-memories": "d16",
    "--read-memories": "d16",
    "--reasoning-summary": "d16",
    "--service-tier": "d16",
    "--verbosity": "d16",
    "--web-search": "d16",
    "--no-alt-screen": "root-only",
    "--no-daemon": "root-only",
}

_CODEX_HELP_FLAG_RE = re.compile(r"^  (?:-\w, |    )(--[A-Za-z][\w-]*)", re.MULTILINE)


@pytest.mark.parametrize("flag", _209_EXEC_FLAGS)
def test_209_exec_bypass_flags_exist(tmp_path: Path, flag: str) -> None:
    proc = _run_codex(["exec", flag, "--help"], tmp_path)
    assert proc.returncode == 0, (
        f"`codex exec {flag}` is no longer accepted — renamed/removed upstream; "
        f"update the #209 deny-list: {_clap_error(proc.stderr)} "
        f"(last green on codex-cli {PROBED_CLI_VERSION})"
    )


@pytest.mark.parametrize("flag", [*_209_ROOT_LIVE, *_209_ROOT_REJECTED])
def test_209_root_placement_semantics(tmp_path: Path, flag: str) -> None:
    proc = _run_codex([flag, "exec", "--help"], tmp_path)
    if flag in _209_ROOT_LIVE:
        assert proc.returncode == 0, (
            f"root-level {flag} is no longer accepted: {_clap_error(proc.stderr)}"
        )
    else:
        assert proc.returncode == 2, (
            f"root-level {flag} is now accepted — the #209 'exec-only, codex "
            "rejects it before exec' hint is wrong; reword it"
        )
        assert f"unexpected argument '{flag}'" in proc.stderr


def test_209_sandbox_value_set_includes_danger(tmp_path: Path) -> None:
    proc = _run_codex(["exec", "--sandbox", "__untether_probe__", "--help"], tmp_path)
    assert "danger-full-access" in _possible_values(proc.stderr)


def test_209_root_and_exec_sandbox_coexist(tmp_path: Path) -> None:
    """A root `-s` (where extra_args sit) coexists with #830's exec-level
    `--sandbox read-only`; a second exec-level `-s` is a clap error."""
    ok = _run_codex(
        ["-s", "workspace-write", "exec", "-s", "read-only", "--help"], tmp_path
    )
    assert ok.returncode == 0, _clap_error(ok.stderr)
    dup = _run_codex(["exec", "-s", "read-only", "-s", "read-only", "--help"], tmp_path)
    assert dup.returncode == 2
    assert "cannot be used multiple times" in dup.stderr


def test_209_codex_flag_snapshot(tmp_path: Path) -> None:
    listed: set[str] = set()
    for args in (["--help"], ["exec", "--help"]):
        proc = _run_codex(args, tmp_path)
        assert proc.returncode == 0, _clap_error(proc.stderr)
        listed.update(_CODEX_HELP_FLAG_RE.findall(proc.stdout))
    assert listed, "parsed no flags from `codex --help` — the help layout moved"
    unclassified = sorted(listed - CODEX_FLAGS_CLASSIFIED_0_169_0.keys())
    assert not unclassified, (
        f"new Codex flag(s) {unclassified} on the installed CLI — classify each "
        "for #209 (block / allow + document in docs/how-to/security.md) and add "
        "it to CODEX_FLAGS_CLASSIFIED_0_169_0 (last green on codex-cli "
        f"{PROBED_CLI_VERSION})"
    )
    removed = sorted(CODEX_FLAGS_CLASSIFIED_0_169_0.keys() - listed)
    if removed:
        import warnings

        warnings.warn(f"Codex flags no longer in --help: {removed}", stacklevel=1)


def test_209_snapshot_matches_the_deny_list() -> None:
    from untether.runners.codex import find_blocked_codex_args

    for flag, cls in CODEX_FLAGS_CLASSIFIED_0_169_0.items():
        refused = bool(find_blocked_codex_args([flag]))
        assert refused is (cls in {"blocked", "managed"}), (flag, cls)


# --- #416: Codex reasoning levels vs the bundled model catalogue -------------
# `codex debug models --bundled` dumps the catalogue shipped in the binary
# without a network refresh. A temp CODEX_HOME writes a "PATH aliases" warning
# to stderr, so parse stdout only.


def _bundled_models(tmp_path: Path) -> list[dict[str, object]]:
    import json

    proc = _run_codex(["debug", "models", "--bundled"], tmp_path)
    if "unrecognized subcommand" in proc.stderr:
        pytest.fail(
            "`codex debug models` is gone — re-derive the #416 catalogue probe "
            f"(last green on codex-cli {PROBED_CLI_VERSION})"
        )
    assert proc.returncode == 0, _clap_error(proc.stderr)
    models = json.loads(proc.stdout)["models"]
    assert models, "bundled catalogue is empty"
    return models


def _levels(model: dict[str, object]) -> list[str]:
    raw = model.get("supported_reasoning_levels") or []
    assert isinstance(raw, list)
    return [str(level["effort"]) for level in raw]


def test_bundled_catalogue_has_no_minimal(tmp_path: Path) -> None:
    """D12: no Codex model lists `minimal`, so Untether doesn't offer it."""
    offenders = [
        m["slug"] for m in _bundled_models(tmp_path) if "minimal" in _levels(m)
    ]
    assert not offenders, (
        f"Codex's catalogue lists `minimal` again ({offenders}): revisit #416 / "
        "the per-model reasoning levels follow-up"
    )


def test_listed_models_support_untether_codex_levels(tmp_path: Path) -> None:
    """D13: every user-visible model accepts the levels /config falls back to
    when Codex's catalogue can't be read (#846; with it, each model's own)."""
    from untether.telegram.engine_overrides import CODEX_FALLBACK_LEVELS

    wanted = set(CODEX_FALLBACK_LEVELS)
    listed = [m for m in _bundled_models(tmp_path) if m.get("visibility") == "list"]
    assert listed, "no `visibility == list` models in the bundled catalogue"
    missing = {
        str(m["slug"]): sorted(wanted - set(_levels(m)))
        for m in listed
        if not wanted <= set(_levels(m))
    }
    assert not missing, (
        f"listed Codex model(s) lack a level /config offers: {missing} — a "
        "button would fail like #416; derive levels per model (follow-up)"
    )


def test_bundled_levels_are_in_untether_vocabulary(tmp_path: Path) -> None:
    """#846: Codex's levels Untether has buttons for (low … persistent,
    #1664). A new level would be silently ignored on the Reasoning page:
    add a button."""
    from untether.runners.codex_reads import CODEX_REASONING_VOCAB

    unknown = {
        str(m["slug"]): sorted(set(_levels(m)) - set(CODEX_REASONING_VOCAB))
        for m in _bundled_models(tmp_path)
        if not set(_levels(m)) <= set(CODEX_REASONING_VOCAB)
    }
    assert not unknown, (
        f"Codex model(s) list a level Untether has no button for: {unknown} — "
        f"extend CODEX_REASONING_VOCAB (last green on codex-cli {PROBED_CLI_VERSION})"
    )


def test_client_passes_minimal_unvalidated(tmp_path: Path) -> None:
    """D7: the client loads `minimal` without complaint — the 400 is
    server-side, so only the error hint can explain it."""
    proc = _run_codex(
        ["-c", 'model_reasoning_effort="minimal"', "features", "list"], tmp_path
    )
    if "unrecognized subcommand" in proc.stderr:
        pytest.skip("`codex features list` is gone; pick another config-loading probe")
    assert proc.returncode == 0, (
        "codex now rejects model_reasoning_effort=minimal client-side — revisit "
        f"the #416 hint wording: {proc.stderr[-300:]}"
    )


# --- #419: Usage fields + web-search action types ----------------------------
#
# D8 greps the native binary (mmap + fixed-string find — never a regex over a
# ~285 MB file); D12 pins the exact usage field set via the app-server's
# generated JSON schema (zero-token, fast, skips on a non-zero rc — plan D8).


def _native_codex_binary() -> Path | None:
    """The Rust binary behind the npm ``codex`` shim (or ``codex`` itself)."""
    found = shutil.which("codex")
    if found is None:
        return None
    real = Path(os.path.realpath(found))
    if real.suffix != ".js":
        return real
    pkg = real.parent.parent  # …/@openai/codex/bin/codex.js → …/@openai/codex
    candidates = sorted(
        pkg.glob("node_modules/@openai/codex-*/vendor/*/bin/codex")
    ) + sorted(pkg.parent.glob("codex-*/vendor/*/bin/codex"))
    return candidates[0] if candidates else None


@pytest.fixture(scope="module")
def codex_blob():
    import mmap

    binary = _native_codex_binary()
    if binary is None or not binary.is_file():
        pytest.skip("native codex binary not found behind the npm shim")
    with (
        binary.open("rb") as fh,
        mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as mm,
    ):
        yield mm


@pytest.mark.parametrize(
    "needle",
    [
        *CODEX_USAGE_FIELDS,
        "open_page",
        "find_in_page",
    ],
)
def test_419_usage_and_web_search_names_in_binary(codex_blob, needle: str) -> None:
    """D8: a removed/renamed usage field or web-search action type fails loudly."""
    assert codex_blob.find(needle.encode()) != -1, (
        f"{needle!r} no longer appears in the codex binary — re-derive "
        f"schemas/codex.py Usage/WebSearchItem (last green on codex-cli "
        f"{PROBED_CLI_VERSION})"
    )


def _camel_to_snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def test_419_app_server_usage_field_set_matches_schema(tmp_path: Path) -> None:
    """D12: the app-server's TokenUsageBreakdown (minus totalTokens) is
    exactly the exec ``Usage`` field set — a new usage field fails here."""
    import json

    out = tmp_path / "schema"
    proc = _run_codex(
        ["app-server", "generate-json-schema", "--out", str(out)], tmp_path
    )
    if proc.returncode != 0:
        pytest.skip(f"app-server generate-json-schema rc={proc.returncode}")
    breakdown = None
    for path in sorted(out.glob("*.json")):
        data = json.loads(path.read_text())
        defs = data.get("definitions") or data.get("$defs") or {}
        if "TokenUsageBreakdown" in defs:
            breakdown = defs["TokenUsageBreakdown"]
            break
    assert breakdown is not None, "TokenUsageBreakdown missing from app-server schema"
    fields = {
        _camel_to_snake(k)
        for k in breakdown.get("properties", {})
        if k != "totalTokens"
    }
    assert fields == set(CODEX_USAGE_FIELDS), (
        f"codex usage fields drifted: schema {sorted(fields)} vs "
        f"Usage {sorted(CODEX_USAGE_FIELDS)} (last green on codex-cli "
        f"{PROBED_CLI_VERSION})"
    )


def test_1688_async_question_fields_in_schema(tmp_path: Path) -> None:
    """#1688: ``request_user_input_async`` questions arrive on the
    ``agentMessage`` item (``delivery: "async"``, ``questions: [{title,
    options}]``), which ``AgentMessageItem`` reads. A rename fails here, and
    the tool name must still be in the binary (zero-token)."""
    import json

    out = tmp_path / "schema"
    proc = _run_codex(
        ["app-server", "generate-json-schema", "--out", str(out)], tmp_path
    )
    if proc.returncode != 0:
        pytest.skip(f"app-server generate-json-schema rc={proc.returncode}")
    defs: dict = {}
    for path in sorted(out.glob("*.json")):
        data = json.loads(path.read_text())
        defs.update(data.get("definitions") or data.get("$defs") or {})
    question = defs.get("AsyncUserInputQuestion")
    assert question is not None, "AsyncUserInputQuestion missing from schema"
    assert {"title", "options"} <= set(question.get("properties", {}))
    assert defs.get("AgentMessageDelivery", {}).get("enum") == ["async"]
    agent = next(
        v
        for v in defs["ThreadItem"]["oneOf"]
        if v["properties"].get("type", {}).get("enum") == ["agentMessage"]
    )
    assert {"delivery", "questions"} <= set(agent["properties"]), (
        f"agentMessage lost delivery/questions (last green on codex-cli "
        f"{PROBED_CLI_VERSION})"
    )


def test_1688_async_question_tool_in_binary(codex_blob) -> None:
    assert codex_blob.find(b"request_user_input_async") != -1
