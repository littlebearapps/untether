"""Token redaction processor coverage (#213, prior bot-token work).

The structlog `_redact_event_dict` processor must strip:
- Telegram bot tokens (`123456789:ABCdef...` and `bot123:...`)
- OpenAI API keys (`sk-...`)
- OpenAI project keys (`sk-proj-...`) — distinct char set from generic sk- (#213)
- GitHub tokens (`ghp_`, `ghs_`, `gho_`, `github_pat_`)
- #800: `Authorization:`/`Bearer` credentials, JWTs, `api_key=`/`token=`/
  `secret=`/`password=` values — without touching token counts
- #841: URL userinfo (`scheme://user:pass@host`) in any string field
"""

from __future__ import annotations

import time
from collections.abc import Callable

import pytest

from untether.logging import _redact_event_dict, _redact_text, _redact_value


def _assert_linear(redactor: Callable[[str], str], make: Callable[[int], str]) -> None:
    """Four times the input may cost about four times the CPU, not sixteen.

    #1642: a ratio of this thread's CPU time, not a wall-clock limit, so a
    busy or slow host can't fail it. Noise only ever adds time, so the best
    of up to ten samples decides. #1935: with five of about 1 ms, one lucky
    small sample against disturbed large ones still did."""

    def cost(text: str) -> float:
        start = time.thread_time()
        redactor(text)
        return time.thread_time() - start

    small_text, large_text = make(4), make(16)
    small = large = float("inf")
    for _ in range(10):
        small = min(small, cost(small_text))
        large = min(large, cost(large_text))
        if large < small * 9:
            return
    pytest.fail(f"{redactor.__name__}: {small:.4f} s, then {large:.4f} s for 4x")


class TestRedactText:
    def test_redacts_telegram_bot_token(self) -> None:
        out = _redact_text("token=123456789:ABCdefGHIjklMNOpqrsTUVwxyz")
        assert "ABCdef" not in out
        assert "[REDACTED_TOKEN]" in out

    def test_redacts_telegram_with_bot_prefix(self) -> None:
        out = _redact_text(
            "https://api.telegram.org/bot123456789:abcXYZ_token-value/getMe"
        )
        assert "abcXYZ_token" not in out
        assert "bot[REDACTED]" in out

    def test_redacts_openai_classic_key(self) -> None:
        out = _redact_text("OPENAI_API_KEY=sk-abcdefghij1234567890ABCDEF")
        assert "sk-abcdefghij" not in out
        assert "[REDACTED_KEY]" in out

    def test_redacts_openai_project_key(self) -> None:
        # #213: sk-proj- variant uses underscore/hyphen, missed by the
        # generic [A-Za-z0-9] sk- pattern.
        out = _redact_text("key=sk-proj-AbC_dEf-GhI_jKl-MnO_pQr-StU_vWx-YzAbCdEfGh")
        assert "sk-proj-AbC_dEf" not in out
        assert "[REDACTED_KEY]" in out

    def test_redacts_github_pat(self) -> None:
        out = _redact_text("token github_pat_11ABCDE0_supersecretvalue123")
        assert "supersecret" not in out
        assert "[REDACTED_TOKEN]" in out

    def test_preserves_unmatched_text(self) -> None:
        text = "Just a normal log line without any secrets at all."
        assert _redact_text(text) == text


class TestRedactEventDict:
    def test_redacts_string_values(self) -> None:
        out = _redact_event_dict(
            None, "info", {"event": "ok", "key": "sk-abc1234567890ABCDEFGH"}
        )
        assert "sk-abc" not in out["key"]
        assert "[REDACTED_KEY]" in out["key"]

    def test_redacts_nested_dict(self) -> None:
        ed = {
            "event": "error",
            "details": {"api_key": "sk-proj-aaa_bbb-ccc_ddd-eee_fff-ggg_hhh"},
        }
        out = _redact_event_dict(None, "info", ed)
        assert "sk-proj-aaa" not in out["details"]["api_key"]
        # #1599: masked whole by its key name
        assert out["details"]["api_key"] == "[REDACTED]"

    def test_redacts_list_items(self) -> None:
        ed = {
            "event": "headers",
            "items": ["X-Foo: bar", "Authorization: sk-abc1234567890ABCDEFGH"],
        }
        out = _redact_event_dict(None, "info", ed)
        assert all("sk-abc" not in item for item in out["items"])

    def test_redacts_bytes_value(self) -> None:
        ed = {"event": "raw", "blob": b"telegram_token=987654321:UnSafe_value-xyz"}
        out = _redact_event_dict(None, "info", ed)
        assert (
            b"UnSafe_value" not in out["blob"].encode()
            if isinstance(out["blob"], str)
            else True
        )
        assert "[REDACTED_TOKEN]" in out["blob"]


# ── #800: generic bearer / JWT / key=value shapes ───────────────────────────

_FAKE_HEX = "FAKEFAKEFAKE0123456789abcdef0123"
_FAKE_JWT = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJmYWtlIn0.c2lnbmF0dXJl"


class TestRedactGenericSecrets:
    def test_redacts_authorization_bearer_header_no_space(self) -> None:
        out = _redact_text(f"mcp --header Authorization:Bearer {_FAKE_HEX}")
        assert "FAKEFAKE" not in out
        assert out == "mcp --header Authorization:Bearer [REDACTED]"

    def test_redacts_authorization_bearer_header_with_spaces(self) -> None:
        out = _redact_text(f"authorization: bearer {_FAKE_HEX[:11]}")
        assert "FAKEFAKE" not in out
        assert out == "authorization: bearer [REDACTED]"

    def test_redacts_authorization_basic_header(self) -> None:
        out = _redact_text("Authorization: Basic dXNlcjpwYXNz")
        assert "dXNlcjpwYXNz" not in out
        assert out == "Authorization: Basic [REDACTED]"

    def test_redacts_standalone_bearer_token(self) -> None:
        out = _redact_text(f"sending Bearer {_FAKE_HEX} upstream")
        assert "FAKEFAKE" not in out
        assert out == "sending Bearer [REDACTED] upstream"

    def test_redacts_truncated_bearer_prefix(self) -> None:
        # The nsd evidence: an 80-char cut left ~11 chars of a hex token.
        out = _redact_text("--header Authorization:Bearer 3f9a0c1b2d4")
        assert "3f9a0c1b2d4" not in out

    def test_redacts_jwt(self) -> None:
        out = _redact_text(f"got {_FAKE_JWT} back")
        assert "eyJhbGci" not in out
        assert out == "got [REDACTED_JWT] back"

    def test_redacts_truncated_jwt(self) -> None:
        # Header + partial payload, no second dot (cut by a max_len).
        out = _redact_text("id eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiO")
        assert "eyJhbGci" not in out
        assert out == "id [REDACTED_JWT]"

    def test_redacts_key_value_assignments(self) -> None:
        for text, secret in [
            ("api_key=abcd1234efgh", "abcd1234efgh"),
            ("GROQ_API_KEY=gsk_live_abc123", "gsk_live_abc123"),
            ("apikey: zyx987wvu", "zyx987wvu"),
            ("api-key=zyx987wvu", "zyx987wvu"),
            ("access_token=ya29.a0AfH6SMB", "ya29.a0AfH6SMB"),
            ("client_secret='s3cr3t-value'", "s3cr3t-value"),
            ('"password": "hunter2"', "hunter2"),
            ("password=hunter2", "hunter2"),
            ("password=correcthorse", "correcthorse"),
            ("https://x.example/sse?token=abcdef123456&x=1", "abcdef123456"),
        ]:
            out = _redact_text(text)
            assert secret not in out, (text, out)
            assert "[REDACTED]" in out, (text, out)

    def test_key_value_keeps_the_key_and_trailing_text(self) -> None:
        out = _redact_text("https://x.example/sse?token=abcdef123456&x=1")
        assert out == "https://x.example/sse?token=[REDACTED]&x=1"

    def test_redacts_every_url_query_value(self) -> None:
        """#1065: not only ``token=`` — ``state=``, ``code=`` and any other
        query value long enough to be a credential is masked."""
        out = _redact_text(
            "expected https://example.invalid/cb?token=SECRETX1&state=STATEY12"
            "&code=4/0AbCdEf&page=2&x=1&flag#frag ok"
        )
        assert out == (
            "expected https://example.invalid/cb?token=[REDACTED]"
            "&state=[REDACTED]&code=[REDACTED]&page=2&x=1&flag#frag ok"
        )
        # A URL's query in a structured field, and any scheme.
        assert _redact_text("wss://h/x?sig=abcdef12") == "wss://h/x?sig=[REDACTED]"
        # No query string: untouched.
        assert _redact_text("https://h/a?") == "https://h/a?"
        assert _redact_text("is it? x=abcdef") == "is it? x=abcdef"

    def test_does_not_double_redact_specific_patterns(self) -> None:
        out = _redact_text("token=123456789:ABCdefGHIjklMNOpqrsTUVwxyz")
        assert out == "token=[REDACTED_TOKEN]"

    def test_preserves_token_counts_and_usage_fields(self) -> None:
        for text in [
            "usage.total_tokens=52000",
            "total_tokens=52000",
            "token_count=123",
            "input_tokens: 4096 output_tokens: 812",
            "max_tokens=8192",
            "max_token=4096",
            "cache_read_input_tokens=100",
            "tokens=12",
            "keyboard=inline",
            "monkey=banana",
            "secret=None",
            "password: null",
            "token=true",
        ]:
            assert _redact_text(text) == text, text

    def test_preserves_prose_mentioning_tokens(self) -> None:
        for text in [
            "Invalid bearer token",
            "bearer token expired",
            "Authorization failed for user",
            "token: expired",
            "context window token budget exceeded",
            "catalog.refresh_sent request_id=ut_catalog_refresh_abc_1",
            "session.summary peak_idle_seconds=12.5",
        ]:
            assert _redact_text(text) == text, text

    def test_redacts_close_grace_children_structure(self) -> None:
        # Through the structlog processor, shaped like the
        # claude.live_session.close_grace_expired event.
        ed = {
            "event": "claude.live_session.close_grace_expired",
            "child_count": 2,
            "children": [
                {"pid": 1, "wchan": "ep_poll", "cmd": "npm exec firecrawl-mcp"},
                {
                    "pid": 2,
                    "wchan": None,
                    "cmd": f"mcp --header Authorization:Bearer {_FAKE_JWT[:40]}",
                },
            ],
        }
        out = _redact_event_dict(None, "warning", ed)
        assert out["children"][0]["cmd"] == "npm exec firecrawl-mcp"
        assert "eyJhbGci" not in out["children"][1]["cmd"]
        assert out["child_count"] == 2


def test_no_log_call_passes_a_level_field() -> None:
    """structlog's ``add_log_level`` writes the log level into ``level``, so a
    ``level=`` field on a log call is silently overwritten (rc15 integration
    finding: ``run.reasoning.unsupported_level_ignored`` lost its value)."""
    import ast
    from pathlib import Path

    src = Path(__file__).resolve().parents[1] / "src" / "untether"
    methods = {"debug", "info", "warning", "warn", "error", "exception", "critical"}
    offenders = [
        f"{path.relative_to(src)}:{node.lineno}"
        for path in src.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in methods
        and isinstance(node.func.value, ast.Name)
        and "log" in node.func.value.id.lower()
        and any(kw.arg == "level" for kw in node.keywords)
    ]
    assert offenders == []


class TestRedactUrlUserinfo:
    """#841: credentials embedded in a URL's userinfo are masked everywhere."""

    def test_masks_user_and_password(self) -> None:
        assert (
            _redact_text("https://alice:s3cretPass@whisper.example.com/v1")
            == "https://[REDACTED]@whisper.example.com/v1"
        )

    def test_masks_username_only_token(self) -> None:
        out = _redact_text("https://ghp_FAKEabcdefghijklmnop12@github.com/o/r.git")
        assert "ghp_FAKE" not in out
        assert out.endswith("@github.com/o/r.git")
        assert _redact_text("http://u@h/x") == "http://[REDACTED]@h/x"

    def test_masks_password_with_unescaped_at(self) -> None:
        out = _redact_text("https://u:p@ss@host/v1")
        assert out == "https://[REDACTED]@host/v1"
        assert "p@ss" not in out
        assert "ss@" not in out

    def test_masks_other_schemes_and_case(self) -> None:
        assert _redact_text("postgres://a:b@db:5432/x") == (
            "postgres://[REDACTED]@db:5432/x"
        )
        assert _redact_text("redis://:pw@h:6379") == "redis://[REDACTED]@h:6379"
        assert _redact_text("HTTPS://U:P@H/") == "HTTPS://[REDACTED]@H/"

    def test_masks_inside_longer_text_and_containers(self) -> None:
        assert _redact_text("fetch failed for url 'https://u:p@h/x'") == (
            "fetch failed for url 'https://[REDACTED]@h/x'"
        )
        nested = {
            "a": ["https://u:pw1@h/x", {"b": "ftp://v:pw2@h"}],
            "c": b"https://w:pw3@h/",
        }
        out = _redact_value(nested, memo={})
        assert "pw1" not in str(out)
        assert "pw2" not in str(out)
        assert "pw3" not in str(out)
        # processor-level: trigger fetch/action logs carry url= verbatim
        event = _redact_event_dict(
            None,
            "info",
            {"event": "triggers.fetch.ok", "url": "https://u:p@api.example/x"},
        )
        assert event["url"] == "https://[REDACTED]@api.example/x"

    def test_idempotent(self) -> None:
        once = _redact_text("see https://u:p@h/x and redis://:pw@r")
        assert _redact_text(once) == once

    def test_preserves_already_masked_userinfo(self) -> None:
        # the #679 / voice ``***@`` "credentials configured" marker survives
        assert _redact_text("https://***@h/v1") == "https://***@h/v1"
        assert _redact_text("http://***@host:8000/v1, next") == (
            "http://***@host:8000/v1, next"
        )
        # ...but a real userinfo hiding behind a fake marker does not
        out = _redact_text("https://***@evil:pw@host/")
        assert "pw" not in out

    def test_voice_endpoint_marker_survives_the_processor(self) -> None:
        from untether.telegram.voice import _log_endpoint

        endpoint = _log_endpoint("https://u:pw@stt.example.com/v1?sig=abc")
        event = _redact_event_dict(
            None,
            "error",
            {"event": "openai.transcribe.error", "endpoint": endpoint},
        )
        assert event["endpoint"] == "https://***@stt.example.com/v1"

    def test_preserves_urls_without_userinfo(self) -> None:
        for text in (
            "https://api.groq.com/openai/v1",
            "http://[::1]:8000/v1",
            "https://www.npmjs.com/package/@scope/pkg",
            "https://medium.com/@user/post",
            "user@example.com",
            "git@github.com:org/repo.git",
            "mailto:a@b.c",
            "see a@b and https://x.example/",
            '{"u":"https://h","e":"a@b"}',
            "https://x.example/?x=1@y",
            "https://x.example/#frag@x",
            "openai-default",
        ):
            assert _redact_text(text) == text, text

    def test_documented_over_redaction_url_run_into_email(self) -> None:
        # ``,`` and ``;`` are legal userinfo sub-delims, so a URL that runs
        # straight into an email with no whitespace is masked. Log-only and
        # accepted (#841 review finding 2).
        assert _redact_text("https://a.example,team@corp.com") == (
            "https://[REDACTED]@corp.com"
        )

    def test_no_quadratic_blowup(self) -> None:
        for make in (
            lambda k: "a" * 5_000 * k + "://" + "b" * 5_000 * k,
            lambda k: "://" * 2_500 * k,
            lambda k: ("://" + "x" * 600) * 12 * k,
            # #1065: the query-string pass
            lambda k: "a" * 5_000 * k + "://" + "b" * 5_000 * k + "?",
            lambda k: "://" * 2_500 * k + "?",
            lambda k: ("://" + "x" * 600 + "?") * 12 * k,
            lambda k: ("a" * 20 + "://?") * 500 * k,
            lambda k: "https://h/?" + "a" * 10_000 * k,
            lambda k: "https://h/?" + "a=bcdefgh&" * 1_000 * k,
            # URL_RE's bounded scheme: a long word that is not a URL
            lambda k: "https://h/?x " + "a" * 5_000 * k,
        ):
            _assert_linear(_redact_text, make)


# #1579: tracebacks never print frame locals and go through the redactor


@pytest.mark.parametrize("log_format", ["console", "json"])
def test_traceback_omits_locals_and_is_redacted(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    log_format: str,
) -> None:
    from untether.logging import get_logger, setup_logging

    monkeypatch.setenv("TAKOPI_LOG_FORMAT", log_format)
    monkeypatch.setenv("TAKOPI_LOG_COLOR", "0")
    setup_logging()
    oauth = "-".join(["sk", "ant", "oat01", "FAKEOAUTHSECRET" * 4])  # #1599 shape
    gh = "ghp_" + "F" * 36
    forged = '{"event": "approval.ingress", "sender_id": 1}'

    def _fails(token: str) -> None:
        headers = {"Authorization": f"Bearer {token}"}
        raise ValueError(f"boom {gh}\n{forged}") from KeyError(len(headers))

    try:
        _fails(oauth)
    except ValueError:
        get_logger("t1579").exception("t1579.failed")
    out = capsys.readouterr().out

    assert "t1579.failed" in out
    assert "_fails" in out  # the traceback is still there
    assert "FAKEOAUTHSECRET" not in out
    assert gh not in out
    assert not any(
        line.startswith('{"event": "approval.ingress"') for line in out.splitlines()
    )


# #1599: one pattern set for the log and the card / export redactors.
# Fake values, built at runtime so no literal looks like a live credential.
_F = "FAKE" * 6
_SECRET_CORPUS = {
    "anthropic api key": ("Invalid key sk-ant-api03-" + _F, _F),
    "anthropic oauth json": ('{"ANTHROPIC_API_KEY":"sk-ant-oat01-' + _F + '"}', _F),
    "openrouter": ("key sk-or-v1-" + _F.lower(), _F.lower()),
    "openai project": ("sk-proj-" + _F + "_x", _F),
    "cli flag": ("node mcp.js --api-key s3cr3t" + _F, _F),
    "cli flag token": ("gh --auth-token " + _F + "9", _F),
    "x-api-key json": ('{"headers":{"X-Api-Key":"abc' + _F + '"}}', _F),
    "telegram": ("bot token 123456789:AAH" + _F + "xyzabcdf", _F),
    "telegram url-encoded": ("https://h/x/bot123456789%3AAAH" + _F + "/getMe", _F),
    "github pat": ("github_pat_11ABC" + _F + "_abc", _F),
    "github classic": ("ghp_" + _F + "abcdefghijkl", _F),
    "authorization basic": ("Authorization: Basic dXNl" + _F + "==", _F),
    "bearer": ("sending Bearer abc" + _F + " upstream", _F),
    "groq": ("gsk_" + _F + "abcdef", _F),
    "gitlab": ("glpat-" + _F, _F),
    "slack": ("xoxb-1234567890-" + _F, _F),
    "npm": ("npm_" + _F + "abcdefgh", _F),
    "aws access key id": ("AKIA" + "IOSFODNN7EXAMPLE" + " in use", "IOSFODNN7EXAMPLE"),
    "aws secret by name": ("aws_secret_access_key=wJalr/" + _F, _F),
    "env dump": ("GROQ_API_KEY=live" + _F + " CLOUDFLARE_API_TOKEN=cf" + _F, _F),
    "oauth camelCase": ('{"accessToken":"a' + _F + '","refreshToken":"r1"}', _F),
    "id token": ('{"idToken": "x' + _F + '"}', _F),
    "jwt": ("got eyJhbGciOiJIUzI1NiJ9." + _F + " back", _F),
    "numeric password": ("password=73519842", "73519842"),
    "url userinfo": ("fetch https://alice:" + _F + "@h.example/v1", _F),
    "url query": ("https://h.example/cb?code=" + _F + "&x=1", _F),
}
# Ordinary text both redactors must leave alone.
_PLAIN_CORPUS = [
    "session 0f8b6c1e-3a2d-4c5b-9e7f-1a2b3c4d5e6f resumed",
    "commit 25739248c1a4e5f60718293a4b5c6d7e8f901234 on dev",
    "/home/u/project/.worktrees/feature-x/file.py",
    "usage.total_tokens=52000 max_token=4096 token_count=3",
    "Invalid bearer token",
    "use --token to authenticate",
    "thread_abc123 finished in 12.5s",
    "risk-assessment-framework-document",
]


@pytest.mark.parametrize("name", sorted(_SECRET_CORPUS))
def test_both_redactors_mask_every_shape(name: str) -> None:
    from untether.utils.error_display import redact_error_secrets, user_safe_error

    text, secret = _SECRET_CORPUS[name]
    for redactor in (_redact_text, redact_error_secrets):
        assert secret not in redactor(text), (redactor.__name__, text)
    assert secret not in user_safe_error(text, fallback="x", max_chars=500)


@pytest.mark.parametrize("text", _PLAIN_CORPUS)
def test_both_redactors_keep_ordinary_text(text: str) -> None:
    from untether.utils.error_display import redact_error_secrets

    assert _redact_text(text) == text
    assert redact_error_secrets(text) == text


def test_mode_specific_ordinary_text() -> None:
    from untether.utils.error_display import redact_error_secrets

    # A card keeps a ``file:line:`` reference (a bot id has 6+ digits); the
    # log masks it, as it always did.
    ref = "see src/untether/runner_bridge.py:8734:shown_error_line_value"
    assert redact_error_secrets(ref) == ref
    # The log reads ``token: expired`` as prose; a card masks every pair, as
    # it always did.
    assert _redact_text("token: expired") == "token: expired"
    assert redact_error_secrets("token: expired") == "token: [secret]"


def test_each_redactor_keeps_its_marker() -> None:
    from untether.utils.error_display import redact_error_secrets

    text = "key sk-ant-api03-" + _F
    assert _redact_text(text) == "key [REDACTED_KEY]"
    assert redact_error_secrets(text) == "key [secret]"
    # idempotent: a second pass leaves the markers alone
    assert redact_error_secrets(redact_error_secrets("token=" + _F)) == (
        "token=[secret]"
    )


def test_log_masks_values_under_secret_keys_and_other_containers() -> None:
    class _Obj:
        def __str__(self) -> str:
            return "cfg api_key=" + _F

    out = _redact_event_dict(
        None,
        "info",
        {
            "event": "x",
            "env": {"OPENAI_API_KEY": "plain" + _F, "PATH": "/usr/bin"},
            "creds": {"accessToken": "a1", "max_tokens": "4096"},
            "frozen": frozenset({"token=" + _F}),
            "obj": _Obj(),
            "count": 3,
            "path": None,
        },
    )
    assert out["env"] == {"OPENAI_API_KEY": "[REDACTED]", "PATH": "/usr/bin"}
    assert out["creds"] == {"accessToken": "[REDACTED]", "max_tokens": "4096"}
    assert out["frozen"] == frozenset({"token=[REDACTED]"})
    assert out["obj"] == "cfg api_key=[REDACTED]"
    assert out["count"] == 3 and out["path"] is None


def test_agy_redactor_uses_the_shared_shapes() -> None:
    from untether.utils.antigravity_redact import redact_agy_text

    out = redact_agy_text("failed with sk-ant-api03-" + _F + " and ghp_" + _F)
    assert _F not in out


@pytest.mark.parametrize(
    "make",
    [
        lambda k: "sk-" + "a" * 5_000 * k,
        lambda k: "--api-key " * 500 * k,
        lambda k: "--a-" * 1_250 * k + "token",
        lambda k: "token" + "=" * 5_000 * k,
        lambda k: "123456789:" * 500 * k,
        lambda k: "Authorization: " * 325 * k,
        lambda k: "Bearer " * 700 * k,
        lambda k: "api_key" * 700 * k + "=",
        lambda k: "eyJ" + "a." * 2_500 * k,
        lambda k: "xoxb-" + "1-" * 2_500 * k,
        lambda k: "accessToken" * 450 * k,
        lambda k: "token=" + "a[" * 2_500 * k,
        lambda k: "token=" + "[REDACTED]" * 500 * k,
        lambda k: "task-sk-" * 625 * k,
    ],
)
def test_shared_redaction_stays_linear(make: Callable[[int], str]) -> None:
    from untether.utils.error_display import redact_error_secrets

    for redactor in (_redact_text, redact_error_secrets):
        _assert_linear(redactor, make)


# #1599 review: the shared set never masks less than the redactor it replaced.
# Frozen copies of the v0.36.3-dev token patterns (``origin/dev`` cfd1dd54)
# are the reference; each new redactor must remove every value its old one did.
import re as _re  # noqa: E402

_OLD_CARD_RE = _re.compile(
    r"(?i)\b(?:"
    r"sk-[A-Za-z0-9_-]{16,}"
    r"|bearer\s+[A-Za-z0-9._~+/=-]{8,}"
    r"|(?:api[_-]?key|access[_-]?token|auth[_-]?token|secret|token|password)"
    r"\s*[:=]\s*[^\s,'\"}\]]+"
    r")"
)
_OLD_MARKER_VALUE_RE = _re.compile(r"[:=]\s*\[REDACTED")


def _old_card(text: str) -> str:
    from untether.utils.error_display import redact_url_secrets

    return _OLD_CARD_RE.sub(
        lambda m: m.group(0) if _OLD_MARKER_VALUE_RE.search(m.group(0)) else "[secret]",
        redact_url_secrets(text),
    )


def _old_log(text: str) -> str:
    def credential(v: str) -> bool:
        return not v.startswith("[REDACTED") and not (v.isalpha() and len(v) < 16)

    def auth(m: _re.Match[str]) -> str:
        if m.group(3).startswith("[REDACTED") or (
            m.group(2) is None and not credential(m.group(3))
        ):
            return m.group(0)
        return f"{m.group(1)}{m.group(2) or ''}[REDACTED]"

    def pair(m: _re.Match[str]) -> str:
        name, sep, sep_char, value = m.groups()
        if (
            value.startswith("[REDACTED")
            or value.lower() in {"none", "null", "true", "false", "***"}
            or value.isdigit()
            or (sep_char == ":" and not credential(value))
        ):
            return m.group(0)
        return f"{name}{sep}[REDACTED]"

    for pattern, repl in (
        (r"bot\d+:[A-Za-z0-9_-]+", "bot[REDACTED]"),
        (r"\b\d+:[A-Za-z0-9_-]{10,}\b", "[REDACTED_TOKEN]"),
        (r"\bsk-proj-[A-Za-z0-9_-]{20,}\b", "[REDACTED_KEY]"),
        (r"\bsk-[A-Za-z0-9]{20,}\b", "[REDACTED_KEY]"),
        (r"\b(ghp_|ghs_|gho_|github_pat_)[A-Za-z0-9_]{10,}\b", "[REDACTED_TOKEN]"),
        (r"\beyJ[A-Za-z0-9_-]{10,}(?:\.[A-Za-z0-9_-]*){0,2}", "[REDACTED_JWT]"),
    ):
        text = _re.sub(pattern, repl, text)
    text = _re.sub(
        r"(?i)\b(authorization\s*[:=]\s*)(?:((?:bearer|basic|token|digest)\s*[:=]?\s*))?"
        r"([^\s\"',;}\]]+)",
        auth,
        text,
    )
    text = _re.sub(
        r"(?i)\b(bearer(?:\s+|\s*[:=]\s*))([A-Za-z0-9._~+/=-]+)",
        lambda m: f"{m.group(1)}[REDACTED]" if credential(m.group(2)) else m.group(0),
        text,
    )
    return _re.sub(
        r"(?i)(?<![A-Za-z0-9])(api[-_]?key|token|secret|password|passwd)"
        r"([\"']?\s*([=:])\s*[\"']?)([^\s\"',;&}\])]+)",
        pair,
        text,
    )


_REGRESSION_CORPUS = [
    "password=abc;def&ghi)jkl",
    "token=a1b2;c3d4",
    "api_key=xyz(123)",
    "secret: expired",
    "token: hunter",
    "password: hunter",
    "Bearer abcdefgh",
    "Bearer abcdefghij then",
    "bearer token expired",
    "auth_token=123456",
    "access_token: 987654321",
    "session_token=424242",
    "token=123456",
    "secret=None",
    "token=true",
    "SK-ANT-API03-ABCDEFGHIJKLMNOPQRS",
    "12345:ABCDEFGHIJKLmnop",
    "bot123:ABC_def-ghi",
    "Authorization: Basic Zm9vOmJhcg== ; next",
    "Authorization: abc123def",
    "x token=[REDACTED] y",
    "password=actual-secret[REDACTED]",
    "https://h/x?token=abcdef123456&x=1",
    "ghp_ABCDEFGHIJ1234567890abcdef",
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.sig",
    "ok text with no secrets, max_token=4096",
]
_WORD_RE = _re.compile(r"[A-Za-z0-9_\-.+/=~;&()]{3,}")


# The old card replaced the key name too; a name is not a secret.
_NAME_RE = _re.compile(
    r"(?i)(?:api[_-]?key|(?:access|auth|session)[_-]?token|secret|token"
    r"|password|passwd|bearer|authorization)[:=]?"
)


def _removed(raw: str, out: str) -> set[str]:
    return {
        w for w in _WORD_RE.findall(raw) if w not in out and not _NAME_RE.fullmatch(w)
    }


# #1599 review 2: no over-redaction of operator fields.
_SK_ANT = "sk-ant-api03-" + _F


def test_by_key_rule_keeps_operator_fields() -> None:
    out = _redact_event_dict(
        None,
        "info",
        {
            "event": "runner.completed",
            "token_delta_source": "engine_run",
            "token_source": "ledger",
            "token_engine": "codex",
            "token_fingerprint": "abc123def456",
            "resume_token": "0f8b6c1e-3a2d-4c5b-9e7f-1a2b3c4d5e6f",
            "credentials_path": "/home/u/.aws/credentials",
            "loop": "ut_loop_1a2b3c4d",
            "input_tokens": 1234,
            "cost_usd": 0.12,
        },
    )
    assert out["token_delta_source"] == "engine_run"
    assert out["token_source"] == "ledger"
    assert out["token_engine"] == "codex"
    assert out["token_fingerprint"] == "abc123def456"
    assert out["resume_token"] == "0f8b6c1e-3a2d-4c5b-9e7f-1a2b3c4d5e6f"
    assert out["credentials_path"] == "/home/u/.aws/credentials"
    assert out["loop"] == "ut_loop_1a2b3c4d"
    # a real secret shape under a descriptor key is still masked by pattern
    masked = _redact_event_dict(None, "info", {"token_source": _SK_ANT})
    assert _F not in masked["token_source"]


@pytest.mark.parametrize(
    "key",
    [
        "token",
        "bot_token",
        "access_token",
        "accessToken",
        "api_key",
        "client_secret",
        "password",
        "Authorization",
        "X-Api-Key",
    ],
)
def test_credential_keys_still_masked_whole(key: str) -> None:
    out = _redact_event_dict(None, "info", {"event": "x", key: "plainvalue"})
    assert out[key] == "[REDACTED]"


def test_token_counts_kept_in_both_modes() -> None:
    from untether.utils.error_display import redact_error_secrets

    line = (
        "runner.completed engine=claude input_token=1234 output_token=56"
        " cache_read_input_token=100 max_token=4096 num_turns=3"
    )
    assert _redact_text(line) == line
    assert redact_error_secrets(line) == line
    for text in ("password=73519842", "auth_token=123456", "client_secret=424242"):
        assert _redact_text(text).endswith("=[REDACTED]"), text
        assert redact_error_secrets(text).endswith("=[secret]"), text


@pytest.mark.parametrize(
    "text",
    ["job task-sk-0123456789abcdef0 done", "model sk-learn-model-version-123"],
)
def test_log_keeps_hyphenated_sk_ids(text: str) -> None:
    assert _redact_text(text) == text


def test_card_keeps_epoch_pairs_but_masks_a_bot_token() -> None:
    from untether.utils.error_display import redact_error_secrets

    epochs = "window 1735689600:1735689700:1735689800 elapsed"
    assert redact_error_secrets(epochs) == epochs
    token = "123456789:AAH" + "x" * 32
    assert redact_error_secrets(f"bot {token} x") == "bot [secret] x"


def test_stderr_excerpt_redacts_before_sanitising() -> None:
    from untether.runner import _stderr_excerpt

    out = _stderr_excerpt(["fatal: token=https://h.example/x?a=b failed"])
    assert out is not None and "]]" not in out and "h.example" not in out


# A frozen copy of this PR's first commit (672dc0c0) pattern set: both paths
# ran it, the card with ``[secret]`` and no stricter card mode.
def _first(text: str, marker: str | None = None) -> str:
    m = marker or "[REDACTED]"

    def credential(v: str) -> bool:
        return not v.startswith(("[REDACTED", "[secret", "[redacted")) and not (
            v.isalpha() and len(v) < 16
        )

    def auth(x: _re.Match[str]) -> str:
        if x.group(3).startswith(("[REDACTED", "[secret")) or (
            x.group(2) is None and not credential(x.group(3))
        ):
            return x.group(0)
        return f"{x.group(1)}{x.group(2) or ''}{m}"

    def flag(x: _re.Match[str]) -> str:
        return f"{x.group(1)}{m}" if credential(x.group(2)) else x.group(0)

    def pair(x: _re.Match[str]) -> str:
        name, sep, sep_char, value = x.groups()
        if (
            value.startswith(("[REDACTED", "[secret", "[redacted"))
            or value.lower() in {"none", "null", "true", "false", "***"}
            or (value.isdigit() and name.lower().endswith("token"))
            or (sep_char == ":" and not credential(value))
        ):
            return x.group(0)
        return f"{name}{sep}{m}"

    for pattern, repl in (
        (r"bot\d+(?::|%3[Aa])[A-Za-z0-9_-]+", f"bot{m}" if marker is None else m),
        (r"\b\d{6,}(?::|%3[Aa])[A-Za-z0-9_-]{10,}\b", marker or "[REDACTED_TOKEN]"),
        (r"\bsk-[A-Za-z0-9_-]{16,}", marker or "[REDACTED_KEY]"),
        (
            r"\b(?:(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{10,}|gsk_[A-Za-z0-9]{20,}"
            r"|glpat-[A-Za-z0-9_-]{20,}|xox[abposr]-[A-Za-z0-9-]{10,}"
            r"|npm_[A-Za-z0-9]{30,}|(?:AKIA|ASIA)[0-9A-Z]{16})\b",
            marker or "[REDACTED_TOKEN]",
        ),
        (
            r"\beyJ[A-Za-z0-9_-]{10,}(?:\.[A-Za-z0-9_-]*){0,2}",
            marker or "[REDACTED_JWT]",
        ),
    ):
        text = _re.sub(pattern, repl, text)
    text = _re.sub(
        r"(?i)\b(authorization\s*[:=]\s*)(?:((?:bearer|basic|token|digest)\s*[:=]?\s*))?"
        r"([^\s\"',;}\]]+)",
        auth,
        text,
    )
    text = _re.sub(r"(?i)\b(bearer(?:\s+|\s*[:=]\s*))([A-Za-z0-9._~+/=-]+)", flag, text)
    text = _re.sub(
        r"(?i)(?<![\w-])(--(?:[a-z0-9]+-){0,4}"
        r"(?:api-?key|access-?key|token|secret|password|passwd)\s+)([^\s\"'-][^\s\"']*)",
        flag,
        text,
    )
    return _re.sub(
        r"(?i)(?<![A-Za-z0-9])(api[-_]?key|access[-_]?key|private[-_]?key"
        r"|(?:access|refresh|id|auth|session)?[-_]?token"
        r"|secret(?:[-_]?(?:access[-_]?)?key)?|password|passwd)"
        r"([\"']?\s*([=:])\s*[\"']?)([^\s\"',;&}\])]+)",
        pair,
        text,
    )


def _first_log(text: str) -> str:
    return _first(text)


def _first_card(text: str) -> str:
    from untether.utils.error_display import redact_url_secrets

    return _first(redact_url_secrets(text), "[secret]")


_REGRESSION_CORPUS += [
    "password=ab[cdefghijklmnop more",
    "secret=x[y]z[0123456789abcdef",
    "key %3Dsk-ant-api03-" + "Q" * 24,
    "cfg =sk-ant-api03-" + "Q" * 24,
    "line\nsk-ant-api03-" + "Q" * 24,
    "new sk-newvendor-" + "Z" * 24,
    "bare sk-" + "a1" * 10,
    "classic sk-abcdefghij1234567890ABCDEF",
    "short sk-abcdefghijklmnop12",
]


@pytest.mark.parametrize("text", _REGRESSION_CORPUS)
def test_shared_set_masks_at_least_what_each_old_redactor_did(text: str) -> None:
    from untether.utils.error_display import redact_error_secrets

    for old, new in (
        (_old_log, _redact_text),
        (_old_card, redact_error_secrets),
        (_first_log, _redact_text),
        (_first_card, redact_error_secrets),
    ):
        new_out = new(text)
        kept = {w for w in _removed(text, old(text)) if w in new_out}
        assert not kept, (old.__name__, text, new_out)


@pytest.mark.parametrize(
    "text",
    [
        "key %3Dsk-ant-api03-" + "Q" * 24,
        "cfg =sk-ant-api03-" + "Q" * 24,
        "line\nsk-ant-api03-" + "Q" * 24,
        "new sk-newvendor-" + "Z" * 24,
    ],
)
def test_sk_keys_masked_in_any_left_context(text: str) -> None:
    from untether.utils.error_display import redact_error_secrets

    for redactor in (_redact_text, redact_error_secrets):
        out = redactor(text)
        assert "Q" * 24 not in out and "Z" * 24 not in out, (redactor.__name__, out)


def test_card_value_keeps_a_lone_bracket_inside() -> None:
    from untether.utils.error_display import redact_error_secrets

    out = redact_error_secrets("password=ab[cdefghijklmnop more")
    assert out == "password=[secret] more"


@pytest.mark.parametrize(
    "key",
    [
        "secret_key",
        "token_value",
        "api_key_hash",
        "access_token_value",
        "password_hash",
        "credentials_json",
        "bot_token",
        "GITHUB_TOKEN",
    ],
)
def test_by_key_masks_every_key_the_first_commit_did(key: str) -> None:
    from untether.logging import SECRET_KEY_NAME_RE

    assert SECRET_KEY_NAME_RE.search(key)  # the first commit's rule
    out = _redact_event_dict(None, "info", {"event": "x", key: "plainvalue"})
    assert out[key] == "[REDACTED]"


# Every key some earlier commit of this branch masked by key: 672dc0c0 used
# SECRET_KEY_NAME_RE, d601cba1 an end-anchored camelCase / any-separator rule
# (``authorization`` as a suffix too). The rule must stay their union, minus
# the descriptor allowlist, so a future narrowing fails here.
_EARLIER_BY_KEY = [
    "secret_key",
    "token_value",
    "api_key_hash",
    "access_token_value",
    "password_hash",
    "credentials_json",
    "bot_token",
    "GITHUB_TOKEN",
    "OPENAI_API_KEY",
    "X-Api-Key",
    "clientSecret",
    "githubToken",
    "dbPassword",
    "accessToken",
    "secretAccessKey",
    "Authorization",
    "proxy_authorization",
    "Proxy-Authorization",
    "x-authorization",
    "proxyAuthorization",
    "client_secret",
    "password",
    "token",
]


@pytest.mark.parametrize("key", _EARLIER_BY_KEY)
def test_by_key_masks_at_least_what_each_earlier_commit_did(key: str) -> None:
    out = _redact_event_dict(None, "info", {"event": "x", key: "plainvalue"})
    assert out[key] == "[REDACTED]", key


@pytest.mark.parametrize(
    "key",
    [
        "token_source",
        "token_delta_source",
        "token_engine",
        "token_fingerprint",
        "token_len",
        "token_count",
        "credentials_path",
        "credentials_file",
        "private_key_path",
        "resume_token",
    ],
)
def test_by_key_allowlist_keeps_descriptor_values(key: str) -> None:
    out = _redact_event_dict(None, "info", {"event": "x", key: "engine_run"})
    assert out[key] == "engine_run"
    # still pattern-redacted
    masked = _redact_event_dict(None, "info", {key: _SK_ANT})
    assert _F not in masked[key]


# --- #1807: Codex Auto-review's "authorization" level is not a credential ----


def _card(text: str) -> str:
    from untether.utils.error_display import redact_error_secrets

    return redact_error_secrets(text)


@pytest.mark.parametrize("redact", [_redact_text, _card])
@pytest.mark.parametrize("level", ["unknown", "low", "medium", "high"])
def test_1807_auto_review_level_stays_readable(
    redact: Callable[[str], str], level: str
) -> None:
    line = (
        f"Automatic approval review approved (risk: low, authorization: {level}): "
        "Auto-review returned a low-risk decision."
    )
    assert redact(line) == line


@pytest.mark.parametrize("redact", [_redact_text, _card])
@pytest.mark.parametrize(
    ("before", "secret", "after"),
    [
        ("(Authorization: ", _FAKE_HEX, "): x"),
        ("(Authorization: ", "hunter2", "): x"),
        # Letters only, and words that merely start or end like a level.
        ("(authorization: ", "swordfish", "): x"),
        ("(authorization: ", "highland", "): x"),
        ("(authorization: ", "low-key", "): x"),
        ("(risk: low, authorization: ", "high5", "): x"),
        ("(risk: low, authorization: ", "high)" + _FAKE_HEX, ": x"),
        # After a scheme the value is a credential, whatever it says.
        ("(authorization: Basic ", "high", "): x"),
        ("(authorization: bearer ", "medium", "): x"),
    ],
)
def test_1807_real_authorization_values_stay_masked(
    redact: Callable[[str], str], before: str, secret: str, after: str
) -> None:
    out = redact(before + secret + after)
    assert secret not in out
    assert "[REDACTED]" in out or "[secret]" in out


@pytest.mark.parametrize("name", ["PGPASSWORD", "MYSQL_PWD"])
def test_1816_database_password_variables_are_masked(name: str) -> None:
    from untether.logging import redact_secrets

    for marker in (None, "[secret]"):
        shown = redact_secrets(f"{name}=hunter2x psql -h db", marker=marker)
        assert "hunter2x" not in shown and shown.endswith("psql -h db")
        assert redact_secrets(f"{name} is unset", marker=marker) == f"{name} is unset"


_SCHEMED = "abc123def456ghi789"


@pytest.mark.parametrize("marker", [None, "[secret]"])
@pytest.mark.parametrize(
    "header",
    [
        "Authorization: Negotiate ",
        "Authorization: ApiKey ",
        "Authorization: Api-Key: ",
        "Proxy-Authorization: NTLM ",
        "authorization=Splunk ",
        "Authorization: Basic: ",
        "Authorization: Custom = ",
    ],
)
def test_1816_the_word_after_any_scheme_is_masked(
    header: str, marker: str | None
) -> None:
    from untether.logging import redact_secrets

    out = redact_secrets(f"sent {header}{_SCHEMED} to it", marker=marker)
    assert out == f"sent {header}{marker or '[REDACTED]'} to it"


@pytest.mark.parametrize("marker", [None, "[secret]"])
@pytest.mark.parametrize(
    "text",
    [
        "authorization is required for abc123def456ghi789",
        "authorization: required for the next step",
        "authorization: approved 2026-12-26 by nathan",
        "authorization: see docs/how-to/config-2.md first",
        "authorization: ticket ABC-12345 is open",
        "authorization: failed (401)",
        "authorization: refused internationalization",
    ],
)
def test_1816_a_sentence_about_authorization_stays_readable(
    text: str, marker: str | None
) -> None:
    from untether.logging import redact_secrets

    assert redact_secrets(text, marker=marker) == text


def test_1816_a_bare_credential_is_never_taken_for_a_scheme() -> None:
    from untether.logging import redact_secrets

    out = redact_secrets(f"Authorization: hunter2x {_SCHEMED}")
    assert "hunter2x" not in out


@pytest.mark.parametrize(
    "unit", ["authorization: x ", "authorization: xx" + " " * 9, "authorization: xx a1"]
)
def test_1816_the_scheme_match_is_linear(unit: str) -> None:
    from untether.logging import AUTHORIZATION_RE

    def took(text: str) -> float:
        started = time.perf_counter()
        AUTHORIZATION_RE.sub("", text)
        return time.perf_counter() - started

    for grown in (
        lambda n: unit * n,
        lambda n: unit + " " * n,
        lambda n: unit + "-a" * n,
    ):
        assert took(grown(20000)) < 3 * took(grown(10000)) + 0.05
