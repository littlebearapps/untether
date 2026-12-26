"""Zero-token drift checks against the installed Claude Code CLI (#790).

The CLI bundles the zod schemas for its stream-json SDK messages as plain
text, so the enum lists Untether keys behaviour off can be read straight out
of the installed binary (native build) or ``cli.js`` (npm build) — no model
turn, no tokens. Same posture as the #741 permission-mode drift test in
``test_claude_permission_modes.py``: skip when the CLI is absent or the
minified shape stops matching, fail loudly when the values move.

Hybrid since CLI 2.1.339 (#1514): the native build no longer carries readable
minified JS (its strings sit in an atom table, and npm no longer ships a
``cli.js``), so the probes come in two tiers:

- structural probes (zod enums, emitter shapes, schema windows) take the
  ``js_blob`` fixture, which skips when the ``_JS_SENTINEL`` is absent. On a JS
  build they run and fail exactly as before;
- ``test_bare_word_present`` runs on every build and checks each keyword
  Untether keys behaviour off (schema tags, enum constants, system subtypes) is
  still in the binary as a bare string. It proves presence, not shape.

Probes that only look for a bare literal keep ``cli_blob`` and run everywhere.
"""

from __future__ import annotations

import mmap
import os
import re
import shutil
import subprocess
import tokenize
from collections.abc import Iterator
from pathlib import Path

import pytest

from untether.background_status import COLLECTION_TOOLS
from untether.runners.claude import _SAFEGUARD_NOTICE_MODEL_RE, _SAFEGUARD_NOTICE_RE
from untether.runners.claude import _probe_cli_help as _real_probe_cli_help
from untether.schemas.claude import (
    CLAUDE_ABORTED_TERMINAL_REASONS,
    CLAUDE_OVERAGE_STATUSES,
    CLAUDE_RATE_LIMIT_STATUSES,
    CLAUDE_RATE_LIMIT_TYPES,
)

# Last CLI these constants were re-derived against. The structural (js_blob)
# probes were last run green on 2.1.337, the last build with readable JS.
# 2.1.346: the file is green (JS probes skip on the native build); the flag
# snapshot gained `--allow-account-switch` (#1639). 2.1.354 (2026-12-23): green,
# no new flag, JS probes still skip (#1742).
PROBED_CLI_VERSION = "2.1.354"

# A minified JS identifier character. Names can contain ``$`` (CLI 2.1.301
# names the auto-refusal helper ``$lr``; 2.1.302 names the aborted predicate
# ``$D`` and the command-hook spawner ``$H``), which ``\w`` doesn't match
# (#1148, #1170). Every probe below spells identifiers ``[\w$]``;
# ``test_probes_allow_dollar_identifiers`` keeps it that way.


def test_probes_allow_dollar_identifiers() -> None:
    """#1170: no probe in this file matches a minified name with a bare
    ``\\w`` (which misses ``$``). Bytes literals are the JS probes; a
    character class that already holds it (``[\\w$]``) is fine."""
    source = Path(__file__).read_text(encoding="utf-8")
    bare: list[str] = []
    for tok in tokenize.generate_tokens(iter(source.splitlines(True)).__next__):
        if tok.type != tokenize.STRING:
            continue
        prefix = tok.string[: len(tok.string) - len(tok.string.lstrip("rbRB"))]
        if "b" in prefix.lower() and re.search(r"(?<!\[)\\w", tok.string):
            bare.append(f"line {tok.start[0]}: {tok.string}")
    assert not bare, "probes with a bare \\w identifier class:\n" + "\n".join(bare)


@pytest.mark.parametrize(
    ("pattern", "snippet"),
    [
        pytest.param(
            "_ABORTED_PREDICATE_RE",
            b'function $D(e){return e==="aborted_streaming"||e==="aborted_tools"}',
            id="aborted-predicate-2.1.302",
        ),
        pytest.param(
            "_ABORTED_PREDICATE_RE",
            b'function $D($){return $==="aborted_streaming"||$==="aborted_tools"}',
            id="aborted-predicate-dollar-param",
        ),
        pytest.param(
            "_HOOK_STARTED_EMITTER_RE",
            b'function $me(e,$,r){if(!$pme(r))return;$ki({type:"system",'
            b'subtype:"hook_started"',
            id="hook-emitter-dollar",
        ),
    ],
)
def test_probes_match_dollar_names(pattern: str, snippet: bytes) -> None:
    """#1170: the probes that missed CLI 2.1.302's ``$``-prefixed names
    match synthetic copies of its minified code."""
    assert globals()[pattern].search(snippet) is not None


def test_hook_spawn_call_matches_dollar_spawner() -> None:
    """#1170: the ``$H`` command-hook spawner call site is found."""
    snippet = b";hme(Kr,ot,tt);let gr=await $H("
    m = re.search(_hook_spawn_call_re(re.escape(b"hme")), snippet)
    assert m is not None and m.group(1) == b"$H"


pytestmark = pytest.mark.skipif(
    shutil.which("claude") is None, reason="claude CLI not installed"
)


@pytest.fixture(scope="module")
def cli_blob() -> Iterator[mmap.mmap]:
    """The installed CLI, memory-mapped (the native build is ~240 MB, so it
    is searched in place rather than copied)."""
    claude = shutil.which("claude")
    assert claude is not None
    path = os.path.realpath(claude)
    try:
        fh = open(path, "rb")  # noqa: SIM115 - closed in the finally below
    except OSError as exc:
        pytest.skip(f"cannot read installed CLI at {path}: {exc}")
    try:
        if os.fstat(fh.fileno()).st_size == 0:
            pytest.skip(f"empty CLI file at {path}")
        with mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as mm:
            yield mm
    finally:
        fh.close()


# Every JS build emits its system frames as `{type:"system",subtype:…}` object
# literals (93 sites in 2.1.337), so one stray reformat can't hide them all; a
# single literal such as `subtype:"init"` (1 site) could. The 2.1.339+ native
# build has none of them: its strings sit in an atom table with no JS around them.
_JS_SENTINEL = b'type:"system",subtype:'
# ELF, PE, Mach-O (both byte orders), fat Mach-O: the only CLIs that may lack the sentinel.
_NATIVE_MAGIC = (
    b"\x7fELF",
    b"MZ",
    b"\xcf\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xca\xfe\xba\xbe",
)
_NATIVE_SKIP = (
    "native build has no readable JS (2.1.339+); structural probe skipped — "
    "test_bare_word_present covers presence"
)


@pytest.fixture(scope="module")
def js_blob(cli_blob: mmap.mmap) -> mmap.mmap:
    """``cli_blob`` for the structural (minified-JS) probes: skipped on a
    build with no readable JS, so they still fail loudly on a JS build."""
    if cli_blob.find(_JS_SENTINEL) == -1:
        # Only a native executable may lack the sentinel: a JS build
        # (``cli.js``, node shebang) without it means the shape moved.
        if not bytes(cli_blob[:4]).startswith(_NATIVE_MAGIC):
            pytest.fail(
                f"JS build without {_JS_SENTINEL!r}: the minified shape moved;"
                " re-derive the structural probes"
            )
        pytest.skip(_NATIVE_SKIP)
    return cli_blob


def _distinctive(word: str) -> bool:
    """Compound identifiers only (snake_case or camelCase): a plain word like
    ``allowed`` or ``success`` is in any 300 MB binary and proves nothing.

    shortcut: a plain substring match (the native atom table has no
    delimiters), so a word inside a longer one (``tool_use`` in
    ``server_tool_use``) can't fail alone; the structural probes cover that
    on JS builds."""
    return "_" in word or word[1:] != word[1:].lower()


def _bare_words() -> list[str]:
    import msgspec

    import untether.schemas.claude as schemas
    from untether.runners.claude import _ASK_CLASS_ALL_MODES

    # Every msgspec tag the schemas decode on (message types, control
    # request/response subtypes) plus the enum constants Untether branches on.
    tags = {
        cls.__struct_config__.tag
        for cls in vars(schemas).values()
        if isinstance(cls, type)
        and issubclass(cls, msgspec.Struct)
        and isinstance(cls.__struct_config__.tag, str)
    }
    words = {
        *tags,
        *CLAUDE_ABORTED_TERMINAL_REASONS,
        *CLAUDE_RATE_LIMIT_STATUSES,
        *CLAUDE_RATE_LIMIT_TYPES,
        *CLAUDE_OVERAGE_STATUSES,
        *_ASK_CLASS_ALL_MODES,
        # system subtypes and keys the runner reads, which have no constant;
        # taken from the structural probes below
        "api_retry",
        "retry_delay_ms",
        "model_refusal_fallback",
        "model_refusal_no_fallback",
        "model_fallback",
        "stop_details",
        "terminal_reason",
        "compact_boundary",
        "contextWindow",
        "get_context_usage",
        "hook_started",
        "hook_progress",
        "hook_response",
        "task_started",
        "task_progress",
        "task_updated",
        "task_notification",
        "background_tasks_changed",
        "is_backgrounded",
        "local_agent",
        "permissionMode",
        "pending_permission_requests",
        "auto_mode_settings",
        "safetyCheck",
        "api_error",
        "unifiedWindows",
        "isUsingOverage",
        "TaskOutput",
        "ExitPlanMode",
        "CronCreate",
        "CronDelete",
    }
    return sorted(w for w in words if _distinctive(w))


def test_bare_words_are_distinctive() -> None:
    assert not _distinctive("allowed") and not _distinctive("success")
    assert _distinctive("dontAsk") and _distinctive("api_retry")
    assert len(_bare_words()) >= 50


@pytest.mark.parametrize("word", _bare_words())
def test_bare_word_present(cli_blob: mmap.mmap, word: str) -> None:
    """Runs on every build, native or JS: a keyword Untether keys behaviour
    off is still in the installed CLI as a bare byte string."""
    assert cli_blob.find(word.encode()) != -1, (
        f"{word!r} is gone from the installed CLI — the frame, key or value "
        f"Untether reads was renamed or removed (last green on CLI "
        f"{PROBED_CLI_VERSION})"
    )


def _zod_enum(blob: mmap.mmap, pattern: bytes) -> tuple[str, ...] | None:
    """Values of the first ``<key>:<fn>([...])`` zod enum matching *pattern*.

    Minified function names change every release, so the call name is
    matched loosely (``[\\w$]{1,4}``); the key and the literal list are what
    matter.
    """
    m = re.search(pattern, blob)
    if m is None:
        return None
    return tuple(v.decode() for v in re.findall(rb'"([^"]+)"', m.group(1)))


def _require(values: tuple[str, ...] | None, what: str) -> tuple[str, ...]:
    if values is None:
        pytest.skip(
            f"could not locate the {what} enum in the installed CLI — the "
            f"minified shape moved; re-derive the probe "
            f"(last green on CLI {PROBED_CLI_VERSION})"
        )
    return values


def test_rate_limit_status_enum_matches(js_blob: mmap.mmap) -> None:
    declared = _require(
        _zod_enum(js_blob, rb"status:[\w$]{1,4}\(\[([^\]]*)\]\),resetsAt:"),
        "rate_limit_info.status",
    )
    assert set(declared) == set(CLAUDE_RATE_LIMIT_STATUSES), (
        f"installed CLI declares rate_limit_info.status {declared}; "
        f"CLAUDE_RATE_LIMIT_STATUSES holds {CLAUDE_RATE_LIMIT_STATUSES}. "
        "A new status needs a handling decision in translate_claude_event "
        "(#790) before the constant is widened."
    )


def test_rate_limit_type_enum_matches(js_blob: mmap.mmap) -> None:
    declared = _require(
        _zod_enum(js_blob, rb"rateLimitType:[\w$]{1,4}\(\[([^\]]*)\]\)"),
        "rate_limit_info.rateLimitType",
    )
    assert set(declared) == set(CLAUDE_RATE_LIMIT_TYPES), (
        f"installed CLI declares rateLimitType {declared}; "
        f"CLAUDE_RATE_LIMIT_TYPES holds {CLAUDE_RATE_LIMIT_TYPES}"
    )


def test_overage_status_enum_matches(js_blob: mmap.mmap) -> None:
    declared = _require(
        _zod_enum(js_blob, rb"overageStatus:[\w$]{1,4}\(\[([^\]]*)\]\)"),
        "rate_limit_info.overageStatus",
    )
    assert set(declared) == set(CLAUDE_OVERAGE_STATUSES)


def test_rate_limit_snapshot_keys_present(js_blob: mmap.mmap) -> None:
    """The keys the #790 schema decodes must still exist upstream."""
    for key in (
        b"unifiedWindows",
        b"resetsAt",
        b"isUsingOverage",
        b"credits_required",
        b'"rate_limit_event"',
    ):
        assert js_blob.find(key) != -1, f"{key!r} missing from the installed CLI"


# ---------------------------------------------------------------------------
# #792 — system/api_retry
# ---------------------------------------------------------------------------

API_RETRY_KEYS = (
    "attempt",
    "max_retries",
    "retry_delay_ms",
    "error_status",
    "error",
    "no_response",
    "waited_ms",
    "retry_wait_ms",
)


def test_api_retry_subtype_and_counter_keys_present(js_blob: mmap.mmap) -> None:
    """The keys `_translate_api_retry` reads must still be declared on the
    CLI's ``system/api_retry`` schema."""
    m = re.search(rb'subtype:[\w$]{1,4}\("api_retry"\)', js_blob)
    if m is None:
        pytest.fail(
            'installed CLI no longer declares subtype "api_retry" — #792 '
            f"handling is dead code (last green on CLI {PROBED_CLI_VERSION})"
        )
    # The schema object follows the subtype literal; its describe() strings
    # make it long, so take a generous window and strip them.
    window = re.sub(
        rb'\.describe\("(?:[^"\\]|\\.)*"\)', b"", js_blob[m.end() : m.end() + 4000]
    )
    window = window.split(b"session_id:", 1)[0]
    missing = [k for k in API_RETRY_KEYS if f"{k}:".encode() not in window]
    assert not missing, (
        f"system/api_retry schema lost keys {missing} "
        f"(last green on CLI {PROBED_CLI_VERSION})"
    )


# ---------------------------------------------------------------------------
# #814 — safeguard stops (findings 2026-09-29 §B)
# ---------------------------------------------------------------------------


def _schema_window(blob: mmap.mmap, subtype: str, size: int = 4000) -> bytes:
    """The zod object following ``subtype:<fn>("<subtype>")``, with its
    ``.describe("…")`` strings stripped, up to its ``session_id`` key."""
    m = re.search(rb'subtype:[\w$]{1,4}\("' + subtype.encode() + rb'"\)', blob)
    if m is None:
        pytest.fail(
            f'installed CLI no longer declares system subtype "{subtype}" '
            f"(last green on CLI {PROBED_CLI_VERSION})"
        )
    window = re.sub(
        rb'\.describe\((?:"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\')\)',
        b"",
        blob[m.end() : m.end() + size],
    )
    return window.split(b"session_id:", 1)[0]


def test_informational_notice_present(js_blob: mmap.mmap) -> None:
    """``system/informational`` keeps ``content`` + the ``level`` enum the
    runner branches on, and the safeguard notice text still matches the
    runner's patterns."""
    window = _schema_window(js_blob, "informational")
    assert b"content:" in window
    level = _require(
        _zod_enum(window, rb"level:[\w$]{1,4}\(\[([^\]]*)\]\)"), "informational.level"
    )
    assert set(level) == {"info", "notice", "suggestion", "warning"}, (
        f"informational.level is now {level} — review the row/log-only split "
        "in _translate_informational (D-15)"
    )
    m = re.search(
        rb"`\$\{[\w$]{1,4}\([\w$]{1,4}\)\}('s safeguards stopped the response above"
        rb"[^`]{0,80})`",
        js_blob,
    )
    if m is None:
        pytest.fail(
            "the safeguard notice text moved — _SAFEGUARD_NOTICE_RE no longer "
            f"sees it (last green on CLI {PROBED_CLI_VERSION})"
        )
    notice = "Opus 5.5" + m.group(1).decode("utf-8", "replace")
    assert "continuing once" in notice
    assert _SAFEGUARD_NOTICE_RE.search(notice)
    model = _SAFEGUARD_NOTICE_MODEL_RE.match(notice)
    assert model is not None and model.group(1) == "Opus 5.5"


def test_refusal_stop_details_present(js_blob: mmap.mmap) -> None:
    """The CLI still reads ``stop_reason === "refusal"`` and
    ``stop_details.category`` off the API message it passes through."""
    assert re.search(rb'\.stop_reason==="refusal"', js_blob), (
        'no `stop_reason==="refusal"` check left in the installed CLI '
        f"(last green on CLI {PROBED_CLI_VERSION})"
    )
    assert re.search(rb"stop_details\??\.category", js_blob), (
        "stop_details.category no longer read by the installed CLI"
    )


@pytest.mark.parametrize(
    ("subtype", "keys"),
    [
        (
            "model_refusal_fallback",
            ("original_model", "fallback_model", "api_refusal_category", "content"),
        ),
        (
            "model_refusal_no_fallback",
            ("original_model", "api_refusal_category", "content"),
        ),
        ("model_fallback", ("original_model", "fallback_model", "trigger")),
    ],
)
def test_model_refusal_subtypes_present(
    js_blob: mmap.mmap, subtype: str, keys: tuple[str, ...]
) -> None:
    """The undocumented refusal/fallback subtypes keep the keys the #814
    handlers read."""
    window = _schema_window(js_blob, subtype)
    missing = [k for k in keys if f"{k}:".encode() not in window]
    assert not missing, (
        f"system/{subtype} schema lost keys {missing} "
        f"(last green on CLI {PROBED_CLI_VERSION})"
    )


# ``function $D(e){return e==="aborted_streaming"||e==="aborted_tools"}`` on
# CLI 2.1.302.
_ABORTED_PREDICATE_RE = re.compile(
    rb'function [\w$]{1,4}\(([\w$])\)\{return ((?:\1==="aborted_[a-z_]+"(?:\|\|)?)+)\}'
)


def test_terminal_reason_aborted_values_present(js_blob: mmap.mmap) -> None:
    """#806 (phase 03): the CLI's own "was this turn aborted?" predicate
    names exactly CLAUDE_ABORTED_TERMINAL_REASONS."""
    m = _ABORTED_PREDICATE_RE.search(js_blob)
    if m is None:
        pytest.fail(
            "the CLI's aborted-terminal predicate moved — re-derive the probe "
            f"(last green on CLI {PROBED_CLI_VERSION})"
        )
    declared = {v.decode() for v in re.findall(rb'"([^"]+)"', m.group(2))}
    assert declared == set(CLAUDE_ABORTED_TERMINAL_REASONS), (
        f"installed CLI treats {sorted(declared)} as aborted; "
        f"CLAUDE_ABORTED_TERMINAL_REASONS holds "
        f"{sorted(CLAUDE_ABORTED_TERMINAL_REASONS)}"
    )


def test_taskoutput_in_removed_tools(js_blob: mmap.mmap) -> None:
    """#813 (phase 06): ``TaskOutput`` is still in the CLI's removed-tools
    list, so a wake turn collects a task's output with ``Read`` — which
    COLLECTION_TOOLS must keep treating as read-only."""
    m = re.search(rb'\[((?:"[A-Za-z]+",)*"TaskOutput"(?:,"[A-Za-z]+")*)\]', js_blob)
    if m is None:
        pytest.fail(
            "TaskOutput is no longer in a removed-tools list in the installed "
            f"CLI (last green on CLI {PROBED_CLI_VERSION}) — if it came back, "
            "re-check COLLECTION_TOOLS"
        )
    removed = {v.decode() for v in re.findall(rb'"([^"]+)"', m.group(1))}
    assert {"TaskOutput", "BashOutput", "AgentOutput"} <= removed
    assert "Read" in COLLECTION_TOOLS


def test_hook_event_flag_and_subtypes_present(js_blob: mmap.mmap) -> None:
    """#812: ``--include-hook-events`` is still an option, the three hook
    lifecycle frames still carry the keys the runner pairs on, the
    ``outcome`` enum is unchanged, and a CLI-started turn's result origin is
    still ``task-notification`` (rewake retro-attribution)."""
    if js_blob.find(b'.option("--include-hook-events"') < 0:
        pytest.fail(
            "--include-hook-events is no longer a CLI option — the #812 hold "
            "can't see background hooks; the --help probe will stop passing "
            f"it (last green on CLI {PROBED_CLI_VERSION})"
        )
    started = re.search(
        rb'subtype:"hook_started",hook_id:[\w$]{1,4},hook_name:[\w$]{1,4},'
        rb"hook_event:[\w$]{1,4}",
        js_blob,
    )
    progress = js_blob.find(b'subtype:"hook_progress",hook_id:')
    # The emitter's object literal nests ``{exit_code:…}``, so take a
    # bounded window rather than matching braces.
    response = re.search(rb'subtype:"hook_response",hook_id:[^;]{0,300}', js_blob)
    if started is None or progress < 0 or response is None:
        pytest.fail(
            "the hook_started / hook_progress / hook_response emitters moved "
            "— re-derive _apply_hook_event's pairing (last green on CLI "
            f"{PROBED_CLI_VERSION})"
        )
    body = response.group(0)
    for key in (b"hook_name:", b"hook_event:", b"exit_code:", b"outcome:"):
        assert key in body, f"hook_response lost {key!r}"
    outcome = _require(
        _zod_enum(js_blob, rb'outcome:[\w$]{1,4}\((\[[^\]]*"cancelled"[^\]]*\])\)'),
        "hook_response.outcome",
    )
    assert set(outcome) == {"success", "error", "cancelled"}, (
        f"hook_response.outcome is now {outcome} — review the rewake / "
        "cancelled branches in _apply_hook_event"
    )
    if re.search(rb'kind:[\w$]{1,4}\("task-notification"\)', js_blob) is None:
        pytest.fail(
            "result origin kind 'task-notification' moved — hook_rewake "
            f"retro-attribution is dead code (last green on CLI {PROBED_CLI_VERSION})"
        )


def test_help_probe_detects_hook_events_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """#812: the real ``claude --help`` probe (zero-token — no session) sees
    the flag, so ``_build_args`` passes it. conftest stubs the probe for every
    other test; this one restores the real one (bound at import)."""
    from untether.runners import claude as claude_mod

    monkeypatch.setattr(claude_mod, "_probe_cli_help", _real_probe_cli_help)
    claude_mod._HOOK_EVENTS_SUPPORT.clear()
    assert claude_mod.cli_supports_hook_events("claude") is True, (
        "`claude --help` no longer lists --include-hook-events "
        f"(last green on CLI {PROBED_CLI_VERSION})"
    )


# ``function hme(e,n,r){if(!pme(r))return;ki({type:"system",subtype:
# "hook_started"…`` on CLI 2.1.302.
_HOOK_STARTED_EMITTER_RE = re.compile(
    rb"function ([\w$]+)\([\w$]+,[\w$]+,[\w$]+\)\{if\(![\w$]+\([\w$]+\)\)return;"
    rb'[\w$]+\(\{type:"system",subtype:"hook_started"'
)


def _hook_spawn_call_re(emitter: bytes) -> bytes:
    """An emit-then-await call site of the escaped *emitter*: ``;hme(Kr,ot,tt);
    let gr=await $H(`` on CLI 2.1.302 (``$H`` spawns command hooks)."""
    return (
        rb"[;,{}]" + emitter + rb"\([\w$]+,[\w$]+,[\w$]+\);let [\w$]+=await ([\w$]+)\("
    )


def test_hook_started_precedes_a_detached_hook_spawn(js_blob: mmap.mmap) -> None:
    """#812: the hook-process evidence rests on two CLI facts — the CLI
    emits ``hook_started`` *before* spawning the hook (so a hook's process
    never predates its frame: ``HOOK_START_SLACK_S``), and it spawns command
    hooks ``detached`` off Windows (own process group: the baseline and the
    MCP/LSP-name exemptions only apply to the CLI's own group). If either
    moves, those exemptions could release a running ``asyncRewake`` hook."""
    emitter = _HOOK_STARTED_EMITTER_RE.search(js_blob)
    if emitter is None:
        pytest.skip(
            "hook_started emitter not found — re-derive the probe "
            f"(last green on CLI {PROBED_CLI_VERSION})"
        )
    name = re.escape(emitter.group(1))
    command_spawns: list[tuple[bytes, bytes]] = []
    for call in re.finditer(_hook_spawn_call_re(name), js_blob):
        fn = re.search(rb"async function " + re.escape(call.group(1)) + rb"\(", js_blob)
        if fn is None:
            continue
        window = js_blob[fn.start() : fn.start() + 12000]
        command_spawns.extend(
            (detached, window)
            for detached in set(re.findall(rb"detached:([\w$]+)", window))
        )
    if not command_spawns:
        pytest.skip(
            "no emit-then-spawn hook call site with a spawn option found — "
            f"re-derive the probe (last green on CLI {PROBED_CLI_VERSION})"
        )
    for detached, window in command_spawns:
        # The flag is declared either inside a longer ``let`` list
        # (``…,_n=!Qe,`` up to 2.1.286) or as the head of its own ``let``
        # (``let Jn=!Ze,`` on 2.1.287, where a new hook-cwd early return —
        # ``startsOutsideProject`` → ``spawnFailed`` — split the list).
        assigned = re.search(
            rb"(?:[,;]|let )" + re.escape(detached) + rb"=!([\w$]+)[,;]", window
        )
        assert assigned is not None, (
            f"hook spawn detached:{detached.decode()} is no longer `!<windows>`"
        )
        windows = re.escape(assigned.group(1))
        assert re.search(
            rb"[,;\s]" + windows + rb'=[\w$]+\(\)==="windows"[,;]', window
        ), "the hook spawn's detached flag is no longer `!(platform === windows)`"
        assert re.search(
            windows
            + rb"\?[\w$]+\(\):null;if\("
            + windows
            + rb"&&![\w$]+\)throw Error\("
            rb'`Hook "\$\{[\w$]+\.command\}" requires bash but Git Bash',
            window,
        ), "hook spawn detached flag no longer keyed on the Windows/Git Bash check"


# --- #209: extra_args deny-list stays current with the CLI -------------------

# Long flags the #209 deny-list refuses in `[claude] extra_args`.
_209_BLOCKED = (
    "--dangerously-skip-permissions",
    "--allow-dangerously-skip-permissions",
    "--permission-prompts",
    "--allowedTools",
    "--allowed-tools",
)
_209_MANAGED = (
    "--allow-account-switch",  # #1639 (2.1.346): resume across accounts
    "--print",
    "--output-format",
    "--input-format",
    "--resume",
    "--continue",
    "--permission-mode",
    "--permission-prompt-tool",
)

# Every long flag `claude --help` lists on 2.1.301 (plus the hidden ones in
# _209_HIDDEN, which the parser still accepts), classified for #209.
# Re-snapshotted on 2.1.301 (#1156): no new flag since 2.1.285;
# `--client-data-url` left --help but is still parsed. 2.1.346 adds
# `--allow-account-switch` (#1639), refused as managed.
# blocked  — refused in extra_args (bypass / approval wiring)
# managed  — Untether sets it; refused in extra_args
# allowed  — passes through; documented in docs/how-to/security.md
# d10      — allowed today but replaces/breaks the stream-json run (interactive,
#            cloud, background, TUI); candidates for the v0.36.2 follow-up #851
CLAUDE_FLAGS_CLASSIFIED_2_1_301: dict[str, str] = {
    **dict.fromkeys(_209_BLOCKED, "blocked"),
    **dict.fromkeys(_209_MANAGED, "managed"),
    # allowed (documented; some can't be fully denylisted — security.md)
    "--add-dir": "allowed",  # D4: widening, not a bypass
    "--agent": "allowed",
    "--agents": "allowed",
    "--append-system-prompt": "allowed",
    "--autocompact": "allowed",  # rc15 #819 R15-19e relies on it
    "--bare": "allowed",
    "--betas": "allowed",
    "--brief": "allowed",
    "--chrome": "allowed",
    "--client-data-url": "allowed",  # hidden from --help since 2.1.301 (#1156)
    "--debug": "allowed",
    "--debug-file": "allowed",
    "--disable-slash-commands": "allowed",
    "--disallowed-tools": "allowed",
    "--disallowedTools": "allowed",
    "--effort": "allowed",
    "--exclude-dynamic-system-prompt-sections": "allowed",
    "--fallback-model": "allowed",
    "--file": "allowed",
    "--forward-subagent-text": "allowed",
    "--include-hook-events": "allowed",  # #812: deduped, never reserved
    "--include-partial-messages": "allowed",
    "--json-schema": "allowed",
    "--max-budget-usd": "allowed",
    "--max-turns": "allowed",  # hidden from --help since 2.1.325 (#1124)
    "--mcp-config": "allowed",
    "--model": "allowed",
    "--name": "allowed",
    "--no-chrome": "allowed",
    "--plugin-dir": "allowed",
    "--plugin-url": "allowed",
    "--prompt-suggestions": "allowed",
    "--restricted": "allowed",
    "--safe-mode": "allowed",
    "--setting-sources": "allowed",
    "--settings": "allowed",
    "--strict-mcp-config": "allowed",
    "--system-prompt": "allowed",
    "--system-prompt-snapshot": "allowed",
    "--tools": "allowed",
    "--verbose": "allowed",
    "--ax-screen-reader": "allowed",
    "--help": "allowed",
    "--version": "allowed",
    "--worktree": "allowed",
    # d10: protocol-breaking, not a security bypass (follow-up #851)
    "--background": "d10",
    "--bg": "d10",
    "--cloud": "d10",
    "--desktop": "d10",
    "--environment": "d10",
    "--fork-session": "d10",
    "--from-pr": "d10",
    "--ide": "d10",
    "--no-session-persistence": "d10",
    "--remote-control": "d10",
    "--remote-control-session-name-prefix": "d10",
    "--replay-user-messages": "d10",
    "--session-id": "d10",
    "--teleport": "d10",
    "--tmux": "d10",
}

# Classified flags `claude --help` no longer lists but the parser still
# accepts (so a user's extra_args can still pass them). Each is pinned by
# test_209_hidden_flags_still_parsed: once the parser drops one, drop its row.
_209_HIDDEN = {
    "--permission-prompt-tool": "hidden since before 2.1.228 (#750)",
    "--client-data-url": "hidden since 2.1.301 (#1156)",
    # Still parsed and honoured without -p (probe 8, CLI 2.1.328); #1125
    # builds trigger turn caps on it, so its removal must fail loudly.
    "--max-turns": "hidden since 2.1.325 (#1124 probe 8, gates #1125)",
}

_HELP_FLAG_RE = re.compile(
    r"^  (?:-\w, )?(--[A-Za-z][\w-]*)(?:, (--[A-Za-z][\w-]*))?", re.MULTILINE
)


def _claude_help() -> str:
    text = _real_probe_cli_help(shutil.which("claude") or "claude")
    if not text:
        pytest.skip("`claude --help` could not be run")
    return text


def _probe_env() -> dict[str, str]:
    # Unroutable API base + no nonessential traffic: argv errors only, never a turn.
    return {
        **os.environ,
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:9",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }


def test_209_blocked_flags_listed_in_help() -> None:
    text = _claude_help()
    for flag in (*_209_BLOCKED, "--print", "--output-format", "--input-format"):
        assert flag in text, (
            f"`claude --help` no longer lists {flag} — renamed or removed upstream; "
            f"update the #209 deny-list (last green on CLI {PROBED_CLI_VERSION})"
        )


def _parse_flag_alone(flag: str, tmp_path) -> str:
    """`claude -p <flag>` with no value or prompt: stderr + stdout."""
    claude = shutil.which("claude")
    assert claude is not None
    try:
        proc = subprocess.run(
            [claude, "-p", flag],
            capture_output=True,
            text=True,
            timeout=60,
            stdin=subprocess.DEVNULL,
            cwd=tmp_path,
            env=_probe_env(),
        )
    except subprocess.TimeoutExpired:
        pytest.fail(f"`claude -p {flag}` did not exit within 60 s")
    return f"{proc.stderr}\n{proc.stdout}"


@pytest.mark.parametrize(
    "flag",
    [
        *_209_BLOCKED,
        "--print",
        "--output-format",
        "--input-format",
        "--permission-mode",
        "--permission-prompt-tool",
    ],
)
def test_209_blocked_flags_recognised_by_parser(flag: str, tmp_path) -> None:
    """Known boolean flag → the `-p` input error; known value flag → commander's
    `argument missing`; gone → `unknown option`. Never a prompt (that bills).
    `--resume`/`--continue` are excluded: without a value they look up a
    session instead of failing at parse time."""
    blob = _parse_flag_alone(flag, tmp_path)
    if f"unknown option '{flag}'" in blob:
        pytest.fail(
            f"flag {flag} is gone upstream — drop it from the #209 deny-list or "
            f"it was renamed (last green on CLI {PROBED_CLI_VERSION})"
        )
    if "Input must be provided" in blob or "argument missing" in blob:
        return
    pytest.skip(
        f"unexpected wording for {flag}: {blob.strip()[:200]!r} — re-derive the "
        f"probe (last green on CLI {PROBED_CLI_VERSION})"
    )


def test_209_commander_expands_short_clusters(tmp_path) -> None:
    """Pins extra_args_guard rule 3: `-pv` is `--print --version`, so clusters
    must be walked (`-pc` would otherwise slip a managed flag through)."""
    claude = shutil.which("claude")
    assert claude is not None
    proc = subprocess.run(
        [claude, "-pv"],
        capture_output=True,
        text=True,
        timeout=60,
        stdin=subprocess.DEVNULL,
        cwd=tmp_path,
        env=_probe_env(),
    )
    assert re.search(r"\d+\.\d+\.\d+", proc.stdout), (proc.stdout, proc.stderr)


def test_209_bypass_launch_gate_literal_present(cli_blob: mmap.mmap) -> None:
    """Why `--allow-dangerously-skip-permissions` is blocked too: without it the
    CLI refuses to enter bypassPermissions later in the session."""
    literal = (
        b"Cannot set permission mode to bypassPermissions because the session"
        b" was not launched with --dangerously-skip-permissions"
    )
    if cli_blob.find(literal) == -1:
        pytest.skip(
            "bypass launch-gate literal moved — re-derive (last green on CLI "
            f"{PROBED_CLI_VERSION})"
        )


def test_209_claude_flag_snapshot() -> None:
    """Every long flag in `claude --help` must be classified for #209.

    A new flag fails here until someone decides block / allow (+ document);
    a keyword filter would miss run-replacing flags like `--remote-control`.
    Removals only warn."""
    text = _claude_help().split("\nCommands:")[0]
    listed: set[str] = set()
    for m in _HELP_FLAG_RE.finditer(text):
        listed.update(f for f in m.groups() if f)
    assert listed, "parsed no flags from `claude --help` — the help layout moved"
    unclassified = sorted(listed - CLAUDE_FLAGS_CLASSIFIED_2_1_301.keys())
    assert not unclassified, (
        f"new Claude flag(s) {unclassified} on the installed CLI — classify each "
        "for #209 (block / allow + document in docs/how-to/security.md) and add "
        f"it to CLAUDE_FLAGS_CLASSIFIED_2_1_301 (last green on CLI "
        f"{PROBED_CLI_VERSION})"
    )
    removed = set(CLAUDE_FLAGS_CLASSIFIED_2_1_301.keys() - listed) - _209_HIDDEN.keys()
    if removed:
        import warnings

        warnings.warn(
            f"Claude flags no longer in --help: {sorted(removed)} — check "
            "`claude -p <flag>`: still parsed → add to _209_HIDDEN; `unknown "
            "option` → drop from the snapshot (and the #209 deny-list if "
            f"blocked/managed) (last green on CLI {PROBED_CLI_VERSION})",
            stacklevel=1,
        )


@pytest.mark.parametrize("flag", sorted(_209_HIDDEN))
def test_209_hidden_flags_still_parsed(flag: str, tmp_path) -> None:
    """A flag hidden from --help keeps its classification only while the
    parser still accepts it: extra_args can still pass it, so a `blocked` /
    `managed` one must stay refused and an `allowed` one still reaches the
    CLI (#1156). Once it's gone, a passed one fails at parse time with
    `unknown option`, which the run surfaces as an error."""
    assert flag in CLAUDE_FLAGS_CLASSIFIED_2_1_301
    blob = _parse_flag_alone(flag, tmp_path)
    if f"unknown option '{flag}'" in blob:
        pytest.fail(
            f"hidden flag {flag} is gone from the parser — drop it from "
            "_209_HIDDEN and CLAUDE_FLAGS_CLASSIFIED_2_1_301 (and the #209 "
            f"deny-list if blocked/managed) (last green on CLI {PROBED_CLI_VERSION})"
        )
    if "Input must be provided" in blob or "argument missing" in blob:
        return
    pytest.skip(
        f"unexpected wording for {flag}: {blob.strip()[:200]!r} — re-derive the "
        f"probe (last green on CLI {PROBED_CLI_VERSION})"
    )


def test_1124_spawn_flags_listed_and_bare_not_print_default() -> None:
    """#1124: Untether sends `--fallback-model` (config key) and documents
    `--permission-prompts` as managed, so both must stay in `--help`. `--bare`
    never reads OAuth/keychain: if the CLI ever makes it the `-p` default
    (its help text says so, or a `--no-bare` opt-out appears), the legacy
    `-p` path loses subscription auth — fail loudly instead of assuming."""
    text = _claude_help().split("\nCommands:")[0]
    for flag in ("--fallback-model", "--permission-prompts", "--bare"):
        assert re.search(rf"^  {flag}\b", text, re.MULTILINE), (
            f"{flag} is gone from `claude --help` — re-check #1124 (last green "
            f"on CLI {PROBED_CLI_VERSION})"
        )
    bare = re.search(r"^  --bare\b.*?(?=^  -)", text, re.MULTILINE | re.DOTALL)
    assert bare is not None
    assert "--no-bare" not in text, "a --no-bare opt-out exists: --bare is a default"
    assert not re.search(r"default|--print|\B-p\b", bare.group(0)), (
        "the --bare help text now mentions a default / --print — check whether "
        "the legacy `-p` path still reads OAuth (#1124, #1118)"
    )


def test_209_snapshot_matches_the_deny_list() -> None:
    """The snapshot's blocked/managed rows are exactly what the guard refuses."""
    from untether.runners.claude import find_blocked_claude_args

    for flag, cls in CLAUDE_FLAGS_CLASSIFIED_2_1_301.items():
        refused = bool(find_blocked_claude_args([flag]))
        assert refused is (cls in {"blocked", "managed"}), (flag, cls)


# ── #383: permission-mode edges and the plan re-arm ──────────────────────────


def test_permission_mode_status_frame_present(js_blob: mmap.mmap) -> None:
    """#383 tracks the CLI's effective mode from the `system/status` frame the
    CLI emits on every mode change (plan exit, set_permission_mode)."""
    if js_blob.find(b'subtype:"status",status:null,permissionMode:') == -1:
        pytest.fail(
            "the system/status permissionMode frame literal is gone from the "
            "installed CLI — #383's effective-mode tracking falls back to the "
            f"approval stamps (last green on CLI {PROBED_CLI_VERSION})"
        )


def test_set_permission_mode_subtype_handled(js_blob: mmap.mmap) -> None:
    """#383 re-arms plan mode with the parent-initiated set_permission_mode."""
    for literal in (
        b'subtype==="set_permission_mode"',
        b'subtype:"set_permission_mode"',
    ):
        if js_blob.find(literal) == -1:
            pytest.fail(
                f"{literal.decode()} is gone from the installed CLI — the #383 "
                "plan re-arm would go unanswered; re-derive (last green on CLI "
                f"{PROBED_CLI_VERSION})"
            )


def test_exit_plan_mode_restores_pre_plan_mode(js_blob: mmap.mmap) -> None:
    """Approving ExitPlanMode moves the CLI to ``prePlanMode ?? "default"`` —
    the reason a live session stays out of plan mode (#383)."""
    for literal in (b'prePlanMode??"default"', b'trigger:"exit_plan_mode"'):
        if js_blob.find(literal) == -1:
            pytest.fail(
                f"{literal.decode()} is gone from the installed CLI — re-check "
                "what an approved plan leaves the session in (#383; last green "
                f"on CLI {PROBED_CLI_VERSION})"
            )


_SET_MODE_VALIDATOR_RE = re.compile(
    rb"function [\w$]{1,4}\([\w$],[\w$]\)\{let [\w$]=[\w$]{1,4}\([\w$]\);"
    rb"if\([\w$]===void 0\)"
    rb'return\{ok:!1,error:[\w$]{1,4},code:"invalid_mode"\}(.{0,1500}?)'
    rb"return\{ok:!0,mode:[\w$]\}\}"
)

# The CLI's own list of set_permission_mode refusal codes (the SDK's ``code``
# union), e.g. ``xH=["invalid_mode","bypass_restricted",…]`` on CLI 2.1.301.
# Read first: it doesn't depend on how the validator builds each refusal, which
# is what broke the helper-follow below on 2.1.301 (#1148).
_REFUSAL_CODE_ARRAY_RE = re.compile(
    rb'\[("invalid_mode","bypass_restricted"(?:,"[a-z_]+"){0,30})\]'
)


def _refusal_codes_from_validator(cli_blob: mmap.mmap, body: bytes) -> set[str]:
    """Fallback for a CLI without the code-list array (the 2.1.299 layout):
    the codes the validator body returns, its auto-refusal helper's, and the
    auto-mode reason map's."""
    codes = {"invalid_mode"}
    codes.update(c.decode() for c in re.findall(rb'code:"([a-z_]+)"', body))
    codes.update(c.decode() for c in re.findall(rb'"(auto_mode_[a-z_]+)"', body))
    # Since CLI 2.1.299 the auto refusal is built by a helper the validator
    # returns (``return err(nP())``); read that helper's codes too.
    for helper in set(re.findall(rb"return ([\w$]{1,4})\(", body)):
        helper_re = (
            rb"function "
            + re.escape(helper)
            + rb"\([\w$]\)\{return\{ok:!1,(.{0,300}?)\}\}"
        )
        if helper_match := re.search(helper_re, cli_blob):
            codes.update(
                c.decode() for c in re.findall(rb'"([a-z_]+)"', helper_match.group(1))
            )
    auto_map = re.search(rb'\{settings:"auto_mode_settings",[^}]*\}', cli_blob)
    if auto_map is not None:
        codes.update(
            c.decode() for c in re.findall(rb'"(auto_mode_[a-z_]+)"', auto_map.group(0))
        )
    return codes


def test_set_permission_mode_refusal_codes(js_blob: mmap.mmap) -> None:
    """Guards #383's no-wait FIFO decision (plan §4 alt. 7): the follow-up is
    written right behind the re-arm without waiting for its ack, which is only
    safe while the CLI can't refuse a ``plan`` request."""
    hint = (
        "re-derive; if plan can now be refused, revisit §4 alternative 7 of the "
        f"#383 plan (last green on CLI {PROBED_CLI_VERSION})"
    )
    match = _SET_MODE_VALIDATOR_RE.search(js_blob)
    if match is None:
        pytest.fail(f"set_permission_mode validator not found — {hint}")
    body = match.group(1)
    lists = {
        frozenset(c.decode() for c in re.findall(rb'"([a-z_]+)"', m.group(1)))
        for m in _REFUSAL_CODE_ARRAY_RE.finditer(js_blob)
    }
    if len(lists) > 1:
        pytest.fail(f"{len(lists)} different refusal-code lists — {hint}")
    if lists:
        codes = set(next(iter(lists)))
        # Every code the validator returns inline must be in the list.
        inline = {c.decode() for c in re.findall(rb'code:"([a-z_]+)"', body)}
        if not inline <= codes:
            pytest.fail(
                f"validator codes {sorted(inline - codes)} missing from the "
                f"refusal-code list — {hint}"
            )
    else:
        codes = _refusal_codes_from_validator(js_blob, body)
    expected = {
        "invalid_mode",
        "bypass_restricted",
        "bypass_disabled",
        "bypass_not_launched",
        "auto_mode_settings",
        "auto_mode_circuit_breaker",
        "auto_mode_fast_mode",
        "auto_mode_model",
        "auto_mode_unavailable",
    }
    if codes != expected:
        pytest.fail(f"refusal codes {sorted(codes)} != {sorted(expected)} — {hint}")
    guarded = {m.decode() for m in re.findall(rb'if\([\w$]==="([A-Za-z]+)"', body)}
    if guarded != {"bypassPermissions", "auto"}:
        pytest.fail(f"guarded target modes {sorted(guarded)} — {hint}")


# ── #819: context-window use and compaction ──────────────────────────────────


def test_compaction_frames_present(js_blob: mmap.mmap) -> None:
    """The compaction frames #819's rows and ``% ctx`` reset are built on:
    ``system/status`` (``compacting`` → null + ``compact_result``) and
    ``system/compact_boundary`` + ``compact_metadata``."""
    for literal in (
        b'subtype:"compact_boundary"',
        b"compact_metadata",
        b"pre_tokens:",
        b"post_tokens",
        b"cumulative_dropped_tokens:",
        b'type:"sdk_status",status:"compacting"',
        b"compact_result",
        b"compact_error:",
        b"logical_parent_uuid",
        b"isCompactSummary",
    ):
        if js_blob.find(literal) == -1:
            pytest.fail(
                f"{literal.decode()} is gone from the installed CLI — the #819 "
                "compaction handling reads it; re-derive (last green on CLI "
                f"{PROBED_CLI_VERSION})"
            )
    status = _schema_window(js_blob, "status")
    result = _require(
        _zod_enum(status, rb"compact_result:[\w$]{1,4}\(\[([^\]]*)\]\)"),
        "system/status compact_result",
    )
    assert set(result) == {"success", "failed"}, (
        f"system/status compact_result is now {result} — review the #819 row "
        "outcomes (success / failed / skipped)"
    )
    assert b"permissionMode:" in status, "system/status lost permissionMode (#383)"
    boundary = _schema_window(js_blob, "compact_boundary")
    trigger = _require(
        _zod_enum(boundary, rb"trigger:[\w$]{1,4}\(\[([^\]]*)\]\)"),
        "compact_metadata.trigger",
    )
    assert set(trigger) == {"manual", "auto"}, (
        f"compact_metadata.trigger is now {trigger} — the #819 manual-only "
        "0-turn exemption keys off 'manual'"
    )
    for key in ("pre_tokens:", "post_tokens:", "duration_ms:"):
        assert key.encode() in boundary, (
            f"compact_metadata lost {key!r} (last green on CLI {PROBED_CLI_VERSION})"
        )


def test_context_window_literals_present(js_blob: mmap.mmap) -> None:
    """#819's ``% ctx`` denominator is ``result.modelUsage[<model>]
    .contextWindow``; its numerator is the assistant ``usage`` input side —
    the same parts the CLI's own ``/context`` reads."""
    for literal in (
        b"contextWindow",
        b"rawMaxTokens",
        b"autoCompactThreshold",
        b"% context used",
        b"cache_creation_input_tokens",
        b"cache_read_input_tokens",
    ):
        if js_blob.find(literal) == -1:
            pytest.fail(
                f"{literal.decode()} is gone from the installed CLI — re-check "
                f"the #819 context maths (last green on CLI {PROBED_CLI_VERSION})"
            )
    if not re.search(
        rb"costUSD:[\w$]{1,4}\(\),contextWindow:[\w$]{1,4}\(\)\.int\(\)", js_blob
    ):
        pytest.fail(
            "result.modelUsage no longer declares an int contextWindow — the "
            f"#819 window cache would never learn (last green on CLI "
            f"{PROBED_CLI_VERSION})"
        )


def test_get_context_usage_present(cli_blob: mmap.mmap) -> None:
    """Pins the contract of the #833 follow-up (exact ``/context`` parity via
    the ``get_context_usage`` control request)."""
    for literal in (
        b"get_context_usage",
        b"'summary' answers from the last response",
    ):
        if cli_blob.find(literal) == -1:
            pytest.fail(
                f"{literal.decode()} is gone from the installed CLI — revisit "
                f"#833 (last green on CLI {PROBED_CLI_VERSION})"
            )


def test_compact_heartbeat_interval_present(js_blob: mmap.mmap) -> None:
    """The CLI re-sends ``status: "compacting"`` on a 30 s interval while a
    compaction runs — the #819 liveness latch is sized from it (four missed
    heartbeats)."""
    m = re.search(
        rb"([\w$]{1,4})=(\d+);function [\w$]{1,4}\([\w$]\)\{let [\w$]=setInterval\("
        rb"[\w$]{1,4},\1,[\w$]\);return\(\)=>clearInterval\([\w$]\)\}"
        rb'function [\w$]{1,4}\([\w$]\)\{[^}]{0,80}type:"sdk_status",status:"compacting"',
        js_blob,
    )
    if m is None:
        pytest.skip(
            "the compacting heartbeat's minified shape moved — re-derive the "
            f"probe (last green on CLI {PROBED_CLI_VERSION})"
        )
    assert int(m.group(2)) == 30000, (
        f"compacting heartbeat is now {m.group(2)} ms — resize the #819 "
        "compaction latch"
    )


# ---------------------------------------------------------------------------
# #684: the CLI withdrawing a pending control request
# ---------------------------------------------------------------------------


def test_837_initialize_reply_lists_pending_requests(cli_blob: mmap.mmap) -> None:
    """#837's probe reads ``pending_permission_requests`` off an
    ``initialize`` reply (zero-token probe on CLI 2.1.330). A CLI without it
    only makes the probe answer ``unknown``, but the probe is then useless."""
    if cli_blob.find(b"pending_permission_requests") == -1:
        pytest.fail(
            "pending_permission_requests is gone from the installed CLI — "
            "re-check the initialize reply before trusting #837's probe "
            f"(last green on CLI {PROBED_CLI_VERSION})"
        )


def test_684_control_cancel_request_frame_present(js_blob: mmap.mmap) -> None:
    """#684 retires a request on the CLI's ``control_cancel_request`` frame
    (findings 2026-09-30 Q1 §3, probe Z4). If the frame is gone, withdrawn
    requests would hold a live session until the 4 h cap again."""
    for literal in (
        b'type:"control_cancel_request",request_id:',
        b"enqueueCancelRequest(",
    ):
        if js_blob.find(literal) == -1:
            pytest.fail(
                f"{literal.decode()} is gone from the installed CLI — re-check "
                "how the CLI withdraws a pending permission request before "
                f"trusting #684 (last green on CLI {PROBED_CLI_VERSION})"
            )


def test_684_pending_permission_requests_present(cli_blob: mmap.mmap) -> None:
    """The ``initialize`` re-send cross-check deferred to rc16 (#684 D2,
    #837) reads ``pending_permission_requests`` off the success envelope."""
    if cli_blob.find(b"pending_permission_requests") == -1:
        pytest.fail(
            "pending_permission_requests is gone from the installed CLI — "
            "re-check findings Q1 §7 before building the rc16 cross-check "
            f"(last green on CLI {PROBED_CLI_VERSION})"
        )


def test_684_stdin_close_rejection_text_present(cli_blob: mmap.mmap) -> None:
    """Closing stdin with a request pending rejects it with this text and
    sends no cancel frame (findings Q1 §6, probe Z5) — so registries are
    cleaned at process end, not by a cancel."""
    if cli_blob.find(b"Tool permission stream closed before response received") == -1:
        pytest.fail(
            "the stdin-close permission rejection text is gone from the "
            "installed CLI — re-check Q1 §6 (last green on CLI "
            f"{PROBED_CLI_VERSION})"
        )


def test_init_frame_carries_permission_mode(js_blob: mmap.mmap) -> None:
    """#751: ``system/init`` still declares ``permissionMode`` — the only
    signal of the mode the CLI actually runs (``auto`` on Haiku silently
    runs as ``default``, findings Q3). The runtime mismatch check and its
    stage-6 re-arm depend on it."""
    window = _schema_window(js_blob, "init")
    assert b"permissionMode:" in window, (
        "system/init no longer declares permissionMode "
        f"(last green on CLI {PROBED_CLI_VERSION})"
    )


# --- #872: declared background waits ------------------------------------------


def test_872_background_bash_time_limit_present(js_blob: mmap.mmap) -> None:
    """#872 rests on the CLI enforcing a background command's ``timeout``
    itself: 30 min default, 2 h maximum, then "stopped after reaching its
    background time limit". If the defaults move, the hold's grace and the
    docs (FAQ, troubleshooting) need re-checking."""
    limits = re.search(
        rb"var [\w$]{1,4}=(\d+);function [\w$]{1,4}\(\)\{return "
        rb"Math\.min\(Math\.max\((\d+),",
        js_blob,
    )
    if limits is None:
        pytest.skip(
            "background Bash time-limit constants not found — re-derive the "
            f"probe (last green on CLI {PROBED_CLI_VERSION})"
        )
    assert (limits.group(1), limits.group(2)) == (b"1800000", b"7200000"), (
        "the CLI's background-command default / max time limit moved to "
        f"{limits.group(1).decode()} / {limits.group(2).decode()} ms — review "
        "#872's declared-wait docs"
    )
    if js_blob.find(b"stopped after reaching its background time limit") < 0:
        pytest.fail(
            "the CLI no longer stops background commands at their time limit "
            "(notice text gone) — a declared wait now ends only at Untether's "
            f"grace or live_session_max_s (last green on CLI {PROBED_CLI_VERSION})"
        )


def test_872_schedule_wakeup_clamp_present(cli_blob: mmap.mmap) -> None:
    """ScheduleWakeup stays within [60, 3600] s, so a wake-up the hold waits
    for is bounded well inside ``live_session_max_s``."""
    if cli_blob.find(b"outside [60, 3600]") < 0:
        pytest.fail(
            "ScheduleWakeup's [60, 3600] s clamp moved — a pending wake-up may "
            "now hold a live session longer than an hour (#872; last green on "
            f"CLI {PROBED_CLI_VERSION})"
        )


# --- #828: hook frames carry no async / subagent marker ------------------------

_HOOK_MARKER_KEYS = (
    b"agent_id:",
    b"agent_type:",
    b"parent_tool_use_id:",
    b"async:",
    b"asyncRewake",
    b"rewake:",
)


def test_828_hook_frames_still_carry_no_async_or_agent_marker(
    js_blob: mmap.mmap,
) -> None:
    """#828 tells a background subagent's sync hook from an asyncRewake one
    by *when it started* (it must outlive its turn), because neither frame
    says which it is. If the CLI starts marking hook frames natively, switch
    the heuristic to the marker (native first)."""
    started = re.search(
        rb'subtype:"hook_started",hook_id:[\w$]{1,4},hook_name:[\w$]{1,4},'
        rb"hook_event:[\w$]{1,4}[^}]{0,200}\}",
        js_blob,
    )
    response = re.search(
        rb'subtype:"hook_response",[^;]{0,600}?outcome:[\w$.]+\}\)', js_blob
    )
    if started is None or response is None:
        pytest.skip(
            "hook_started / hook_response emitter literals not found — re-derive "
            f"the probe (last green on CLI {PROBED_CLI_VERSION})"
        )
    for frame, literal in (
        ("hook_started", started.group(0)),
        ("hook_response", response.group(0)),
    ):
        for key in _HOOK_MARKER_KEYS:
            assert key not in literal, (
                f"{frame} now carries {key.decode()!r} — the CLI marks hook "
                "frames natively; switch #828's outlived-turn heuristic to it "
                f"(last green on CLI {PROBED_CLI_VERSION})"
            )


# --- #825 / #876: foreground -> background transitions -------------------------


def test_825_task_updated_patch_reports_is_backgrounded(js_blob: mmap.mmap) -> None:
    """The ``task_updated`` patch differ emits ``is_backgrounded`` when the CLI
    moves a running foreground task to the background — #876's primary
    signal (the snapshot listing and the idle-notification fallback remain)."""
    differ = re.search(
        rb'"isBackgrounded"in [\w$]{1,4}\?[\w$]{1,4}\.isBackgrounded:void 0;'
        rb"if\([\w$]{1,4}!==[\w$]{1,4}&&[\w$]{1,4}!==void 0\)"
        rb"[\w$]{1,4}\.is_backgrounded=[\w$]{1,4}",
        js_blob,
    )
    if differ is None:
        if re.search(rb"[\w$]\.is_backgrounded=[\w$]", js_blob) is None:
            pytest.fail(
                "foreground→background transitions are no longer reported on "
                "task_updated — #876's snapshot / idle-notification fallback is "
                f"the only path (last green on CLI {PROBED_CLI_VERSION})"
            )
        pytest.skip(
            "task_updated patch differ moved — re-derive the probe "
            f"(last green on CLI {PROBED_CLI_VERSION})"
        )


_EFFORT_HELP_RE = re.compile(r"--effort <level>[^(]*\(([^)]*)\)", re.DOTALL)


def test_743_effort_choices_match_untether_levels() -> None:
    """#743: a cron's `reasoning` is validated against Untether's Claude
    levels, which must match the CLI's `--effort` choices (#416 rule: every
    allowed level has a /config button). Zero-token: `claude --help` only."""
    from untether.telegram.engine_overrides import allowed_reasoning_levels

    text = _claude_help()
    match = _EFFORT_HELP_RE.search(text)
    if match is None:
        pytest.skip("`--effort` choices not found in `claude --help`")
    choices = {c.strip() for c in match.group(1).replace("\n", " ").split(",")}
    assert choices == set(allowed_reasoning_levels("claude")), (
        "CLI effort levels changed — update `telegram/engine_overrides.py` and "
        f"the /config reasoning buttons (#416 rule): CLI {sorted(choices)}"
    )


# --- #922 (rc20) ---------------------------------------------------------------
# The #701 action-required cap latch reads the result's `api_error*` fields
# first and the headless cap wording second. Re-derived against CLI 2.1.327
# (#1238).

# The credits builder's templates: `<cap sentence> Switch to another model${K}
# to continue.` — the cap sentence is a literal or a placeholder.
_922_HEADLESS_TEMPLATE_RE = re.compile(
    rb"`([^`]{0,90}?) Switch to another model\$\{[\w$]{1,4}\} to continue\.`"
)
_922_PLACEHOLDER_RE = re.compile(r"\$\{[\w$]{1,4}\}")
# What the builder's placeholders expand to.
_922_CAP_SENTENCES = (
    "You've hit your team's pooled group budget.",
    "You've hit your team's pooled group budget. It resets Dec 1, 9am (UTC).",
    "Opus 5.5 requires usage credits.",
    "You've hit your monthly spend limit.",
    "You've hit your channel's monthly spend limit.",
)
# #1238: the plan-limit path (every other 429) appends the remedy to the shared
# rate-limit head `You've hit your <name> · resets <time>` through a nested
# `${cond?…:""}` template the regex above can't see.
_1238_PLAN_LIMIT_REMEDY = b"`. Switch to another model${"
# Head name -> expected (model, kind); None = never this class.
_1238_PLAN_LIMIT_HEADS = {
    "Fable limit": ("Fable", "model"),
    "team's pooled group budget": ("", "team_budget"),
    "monthly spend limit": ("", "spend"),
    "channel's monthly spend limit": ("", "spend"),
    "individual spend limit": ("", "spend"),
    "org's monthly spend limit": ("", "spend"),
    "channel's monthly usage limit": ("", "usage_limit"),
    "individual usage limit": ("", "usage_limit"),
    "org's monthly usage limit": ("", "usage_limit"),
    "5-hour limit": None,
    "weekly limit": None,
    "Opus limit": None,
    "Sonnet limit": None,
}
_922_CAP_LITERALS = (
    b"team's pooled group budget",
    b" requires usage credits.",
    b"You've hit your monthly spend limit.",
    b"You've hit your channel's monthly spend limit.",
    b'"Fable limit"',
    b"individual spend limit",
    b"org's monthly spend limit",
    b"individual usage limit",
    b"channel's monthly usage limit",
    b"org's monthly usage limit",
    # The CLI's model-family regex; _ACTION_CAP_RE names the same families.
    b"(?:Fable|Haiku|Mythos|Opus|Sonnet)",
)
# `${K}`: empty when the account can't buy credits, else the personal or the
# Team/Enterprise usage URL.
_922_K_VARIANTS = (
    "",
    ", or manage usage credits at "
    "https://claude.ai/settings/usage?from=cc_cli_limit_message,",
    ", or manage usage credits at https://claude.ai/admin-settings/usage,",
)


def _922_render(prefix: str) -> list[str]:
    if _922_PLACEHOLDER_RE.fullmatch(prefix):
        heads = list(_922_CAP_SENTENCES)
    else:
        heads = [_922_PLACEHOLDER_RE.sub("Opus 5.5", prefix)]
    return [
        f"{head} Switch to another model{k} to continue."
        for head in heads
        for k in _922_K_VARIANTS
    ]


def test_922_headless_cap_wording_matches_parser(js_blob: mmap.mmap) -> None:
    """Every headless cap message the CLI can emit must arm the latch. This
    probe FAILS (never skips) when the wording moves — that is the drift it
    exists to catch (#922 review amendment 1)."""
    from untether.runners.claude import (
        _classify_action_required_cap,
        _parse_action_required_cap,
    )

    for literal in _922_CAP_LITERALS:
        assert js_blob.find(literal) != -1, (
            f"cap sentence {literal!r} missing from the installed CLI — the "
            "cap wording moved; re-derive _ACTION_CAP_RE / _ACTION_CAP_CLAUSES"
        )
    templates = [
        m.group(1).decode("utf-8", "replace")
        for m in _922_HEADLESS_TEMPLATE_RE.finditer(js_blob)
    ]
    assert templates, (
        "no `… Switch to another model${K} to continue.` template in the "
        "installed CLI — the headless remedy wording moved; re-derive "
        "_ACTION_REMEDY_RE (#922)"
    )
    unparsed = [
        text
        for prefix in templates
        for text in _922_render(prefix)
        if _parse_action_required_cap(text) is None
    ]
    assert not unparsed, f"cap wording the latch no longer recognises: {unparsed}"

    assert js_blob.find(_1238_PLAN_LIMIT_REMEDY) != -1, (
        "the plan-limit remedy `. Switch to another model${…}` moved — "
        "re-derive _ACTION_REMEDY_RE (#1238)"
    )
    wrong = {}
    for name, expected in _1238_PLAN_LIMIT_HEADS.items():
        for k in _922_K_VARIANTS:
            text = (
                f"You've hit your {name} · resets Nov 25, 5pm "
                f"(Australia/Melbourne). Switch to another model{k} to continue."
            )
            got = _classify_action_required_cap(text)
            if got != (None if expected is None else (*expected, "result_text")):
                wrong[text] = got
    assert not wrong, f"plan-limit heads misclassified: {wrong}"


def test_922_result_schema_carries_api_error_fields(js_blob: mmap.mmap) -> None:
    for key in (b"api_error_status:", b"api_error_code:", b"api_error:"):
        assert js_blob.find(key) != -1, f"{key!r} missing from the installed CLI"
    if (
        re.search(
            rb"api_error_status:[\w$]{1,4}\(\)\.int\(\)\.nullable\(\)\.optional\(\),"
            rb"api_error_code:",
            js_blob,
        )
        is None
        or re.search(rb"\{api_error:[\w$]{1,4}\.api_error\}", js_blob) is None
    ):
        pytest.skip(
            "result api_error_* schema / spread shape moved; re-derive the probe "
            f"(last green on CLI {PROBED_CLI_VERSION})"
        )


def test_922_api_error_enum_keeps_credit_kinds(js_blob: mmap.mmap) -> None:
    from untether.runners.claude import (
        _ACTION_REQUIRED_API_ERRORS,
        _NOT_ACTION_API_ERRORS,
    )

    declared = _require(
        _zod_enum(js_blob, rb"api_error:[\w$]{1,4}\(\[([^\]]*)\]\)"), "api_error"
    )
    missing = (_ACTION_REQUIRED_API_ERRORS | _NOT_ACTION_API_ERRORS) - set(declared)
    assert not missing, (
        f"api_error no longer declares {sorted(missing)} — the #922 structured "
        "cap classification needs re-deriving"
    )


def test_922_cap_builder_tags_api_error(js_blob: mmap.mmap) -> None:
    for literal in (
        b'apiError:"model_requires_usage_credits"',
        b'apiError:"long_context_credits_required"',
    ):
        assert js_blob.find(literal) != -1, f"{literal!r} missing from the CLI"


# --- #929 (rc20) ---------------------------------------------------------------

# Review amendment 1: ``[^}]`` can't cross the ``...r.mcpInfo&&{mcp_server:…}``
# spread between the subtype and the reason fields, so the window is
# ``[\s\S]``. The CLI has several ``can_use_tool`` builders (the sandbox
# network ask carries no ``decision_reason_type``); any occurrence matching is
# enough.
_929_REASON_RE = re.compile(
    rb'subtype:"can_use_tool"[\s\S]{0,1500}?decision_reason_type:'
)
_929_IDS_RE = re.compile(
    rb'subtype:"can_use_tool"[\s\S]{0,1500}?tool_use_id:[\w$]+,agent_id:'
)


def test_929_can_use_tool_carries_agent_and_tool_use_id(js_blob: mmap.mmap) -> None:
    """#929: the stage-6 ``can_use_tool`` request names its own tool call and
    agent (the bridge maps the approval by ``tool_use_id`` and labels the
    standalone approval message by ``agent_id``) and why it asks."""
    assert _929_REASON_RE.search(js_blob) is not None, (
        "can_use_tool no longer sends decision_reason_type — the #929 surface "
        "loses its hook-reason line (last green on CLI "
        f"{PROBED_CLI_VERSION})"
    )
    assert _929_IDS_RE.search(js_blob) is not None, (
        "can_use_tool no longer sends tool_use_id + agent_id together — #929's "
        "per-request mapping falls back to the newest tool_use and the "
        f"surface to its generic copy (last green on CLI {PROBED_CLI_VERSION})"
    )


def test_929_local_agent_task_id_is_agent_id(js_blob: mmap.mmap) -> None:
    """#929 (best-effort): a background agent's task id is its ``agentId``,
    so ``can_use_tool.agent_id`` looks up ``ClaudeStreamState.tasks``. If this
    drifts the surface falls back to the generic label and the latest-turn
    reply anchor."""
    if re.search(rb'type:"local_agent",status:"running",agentId:', js_blob) is None:
        pytest.skip(
            "local_agent task registration shape moved — re-derive the probe "
            f"(last green on CLI {PROBED_CLI_VERSION})"
        )


# --- #923 (rc20) ---


def test_923_async_rewake_exit_2_enqueues_a_next_priority_wake(
    js_blob: mmap.mmap,
) -> None:
    """#923's open-time idle candidate assumes an asyncRewake hook's exit 2
    enqueues the wake as a ``next``-priority task-notification, so the
    parent's turn opens right after the ``hook_response``. ``"Stop hook
    feedback"`` occurs several times (schema ``describe`` strings first), so
    every occurrence is scanned."""
    hits = [m.start() for m in re.finditer(rb'"Stop hook feedback"', js_blob)]
    assert any(
        re.search(rb'priority:"next",stopHookActive:!0', js_blob[pos : pos + 400])
        for pos in hits
    ), (
        "asyncRewake wake delivery changed — re-verify #923's open-time idle "
        f"candidate (last green on CLI 2.1.289; {len(hits)} occurrence(s) scanned)"
    )
    assert js_blob.find(b'mode:"task-notification",agentId:') != -1, (
        "asyncRewake wake delivery changed (no task-notification enqueue with "
        "agentId) — re-verify #923's open-time idle candidate (last green on "
        "CLI 2.1.289)"
    )


# --- #928 (rc20) ---


def test_928_no_query_dispatch_paths_present(cli_blob: mmap.mmap) -> None:
    """#928 absorbs the CLI's empty ``num_turns: 0`` task-notification results.
    They come from the CLI's ``shouldQuery: false`` dispatch paths:
    notification coalescing, the agent hand-back pointer notice and the
    generic route. If those move, the result shape may have too."""
    for literal in (
        b"queryHeldForNextTurn",
        b"print_task_notification_coalesce",
        b"agent_handback_pointer_notice",
    ):
        assert cli_blob.find(literal) != -1, (
            f"{literal.decode()!r} is gone — the CLI changed its no-query "
            "dispatch paths; re-verify #928's `_is_no_query_result` (last green "
            "on CLI 2.1.289)"
        )


# --- #925 (rc20) ---
# Untether owns Loop-mode schedules through SDK PreToolUse hook callbacks
# (`docs/findings/2026-10-04-claude-session-cron-resume-and-host-controls.md`
# F3/F8; live probe G1 on CLI 2.1.289). Zero-token string probes.


def _require_bytes(
    blob: mmap.mmap, needles: tuple[bytes, ...], why: str, last_green: str = "2.1.289"
) -> None:
    missing = [n.decode() for n in needles if blob.find(n) == -1]
    if missing:
        pytest.fail(
            f"installed CLI lost {missing} — {why} "
            f"(last green on CLI {last_green}; see the 2026-10-04 cron findings note)"
        )


def test_925_hook_callback_protocol_present(js_blob: mmap.mmap) -> None:
    """``initialize.hooks`` callback registration, the ``hook_callback``
    request, the PreToolUse deny output and the ``hook error:`` text the
    denied tool_result carries (CLI 2.1.289)."""
    _require_bytes(
        js_blob,
        (
            b"hookCallbackIds",
            b'subtype:"hook_callback"',
            b"permissionDecision",
            b"hook error: ",
        ),
        "#925's CronCreate/CronDelete hooks can no longer decline the job",
    )


def test_925_cron_tools_and_bind_text_present(js_blob: mmap.mmap) -> None:
    """The tools the hooks match by exact name, and the result text
    ``_LOOP_CRON_ID_RE`` binds (CLI 2.1.289)."""
    _require_bytes(
        js_blob,
        (b'"CronCreate"', b'"CronDelete"', b"Scheduled recurring job")
        + (b"Scheduled one-shot task ",),
        "the hook matchers / upstream id binding no longer match the CLI",
    )


def test_925_session_cron_resurrection_present(cli_blob: mmap.mmap) -> None:
    """F3: ``--resume`` resurrects session crons unless a CronDelete marker
    exists. If this disappears the resume behaviour changed — re-evaluate
    #925 D-E and #926's suppression (CLI 2.1.289)."""
    _require_bytes(
        cli_blob,
        (b"resume: resurrected", b"deletedCronIds"),
        "session-cron resurrection on --resume changed",
    )


# --- #926 (rc20) ---


def test_926_disable_cron_env_present(cli_blob: mmap.mmap) -> None:
    """F6: the env var suppressed sessions are resumed with (CLI 2.1.289)."""
    _require_bytes(
        cli_blob,
        (b"CLAUDE_CODE_DISABLE_CRON",),
        "#926's resume suppression no longer switches the CLI scheduler off",
    )


def test_926_recurring_max_age_default(js_blob: mmap.mmap) -> None:
    """The 30-day resurrect window ``loop_scheduler.CLI_CRON_MAX_AGE_S``
    mirrors (#1376: CLI 2.1.330; 2.1.328 and earlier used 7 days, which 30
    covers). Fails loudly if the default moves."""
    from untether.loop_scheduler import CLI_CRON_MAX_AGE_S

    assert CLI_CRON_MAX_AGE_S * 1000 == 2592000000
    _require_bytes(
        js_blob,
        (b"recurringMaxAgeMs:2592000000",),
        "the CLI's session-cron max age moved — update CLI_CRON_MAX_AGE_S",
        last_green="2.1.330",
    )


def test_882_decision_reason_types_and_ask_flags_present(js_blob: mmap.mmap) -> None:
    """#882: the ``can_use_tool`` reason enum and the four ask flags
    ``_autonomous_ask_reason`` reads (CLI 2.1.327). A new reason value is a
    card in plan anyway (fail-closed); this makes the drift visible."""
    from untether.runners.claude import _NEVER_ROUTINE_REASONS

    m = re.search(rb'\[((?:"[A-Za-z]+",)*"safetyCheck"(?:,"[A-Za-z]+")*)\]', js_blob)
    if m is None:
        pytest.fail("the CLI's decision_reason_type enum moved — re-run the #882 probe")
    declared = {v.decode() for v in re.findall(rb'"([^"]+)"', m.group(1))}
    assert declared == {
        "rule",
        "mode",
        "subcommandResults",
        "permissionPromptTool",
        "hook",
        "asyncAgent",
        "sandboxOverride",
        "workingDir",
        "safetyCheck",
        "classifier",
        "other",
    }
    assert declared >= _NEVER_ROUTINE_REASONS
    _require_bytes(
        js_blob,
        (
            b"classifier_approvable",
            b"matched_ask_rule",
            b"requires_user_interaction",
            b"default_to_no",
        ),
        "a #882 ask flag left the can_use_tool schema — re-run the probe",
    )
