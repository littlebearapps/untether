"""Tests for utils/error_display.py (C.1 of #195-#204 bundle).

Exercises user_safe_error() across the exception shapes encountered by
voice.py (#200), dispatch.py (#201), and auth.py (#199).
"""

from __future__ import annotations

import pytest

from untether.utils.error_display import user_safe_error


def test_strips_absolute_paths() -> None:
    msg = "failed to open /home/nathan/secrets/token.txt"
    assert "/home/nathan" not in user_safe_error(msg, fallback="x")
    assert "[path]" in user_safe_error(msg, fallback="x")


def test_strips_urls() -> None:
    msg = "request to https://api.openai.com/v1/audio/transcriptions failed"
    assert "https://" not in user_safe_error(msg, fallback="x")
    assert "[url]" in user_safe_error(msg, fallback="x")


def test_strips_multiple_paths_and_urls() -> None:
    msg = (
        "AuthenticationError: POST https://api.openai.com/v1/chat "
        "couldn't read /home/user/.openai/key — check /etc/openai.conf"
    )
    out = user_safe_error(msg, fallback="x")
    assert "https://" not in out
    assert "/home/user" not in out
    assert "/etc/openai" not in out


def test_empty_message_returns_fallback() -> None:
    assert user_safe_error("", fallback="operation failed") == "operation failed"
    assert user_safe_error("   ", fallback="oops") == "oops"


def test_caps_length() -> None:
    long = "x" * 500
    out = user_safe_error(long, fallback="f", max_chars=50)
    assert len(out) == 50
    assert out.endswith("…")


def test_accepts_exception_instance() -> None:
    exc = RuntimeError("connection to https://example.com timed out")
    out = user_safe_error(exc, fallback="timeout")
    assert "https://" not in out
    assert "[url]" in out


def test_no_class_name_leak() -> None:
    """str(exc) is used — not repr(exc) — so class name doesn't appear."""

    class _InternalErrorName(Exception):
        pass

    out = user_safe_error(_InternalErrorName("something broke"), fallback="x")
    assert "_InternalErrorName" not in out
    assert "something broke" in out


def test_bare_openai_auth_error_scrubbed() -> None:
    """Realistic OpenAI-client exception shape."""
    msg = (
        "Error code: 401 - {'error': {'message': 'Incorrect API key provided: sk-XXX', "
        "'type': 'invalid_request_error', 'param': null, 'code': 'invalid_api_key'}}"
    )
    out = user_safe_error(msg, fallback="auth failed")
    # No URLs or paths in this message — should pass through trimmed.
    assert "Incorrect API key" in out
    assert len(out) <= 200


def test_strips_long_sk_secret() -> None:
    """sk- prefixed keys with realistic length should be redacted."""
    msg = "Auth failed for sk-proj-abcdef0123456789ZYXWvutsrqpo"
    out = user_safe_error(msg, fallback="x")
    assert "sk-proj-abcdef" not in out
    assert "[secret]" in out


def test_strips_bearer_token() -> None:
    msg = "request rejected: Authorization: Bearer ey0.aBcDeFgHiJkLmNoP"
    out = user_safe_error(msg, fallback="x")
    assert "ey0.aBcDeFgHiJkLmNoP" not in out
    assert "[secret]" in out


def test_strips_inline_token_assignment() -> None:
    msg = "config error: api_key=ABCDEF123456 is invalid"
    out = user_safe_error(msg, fallback="x")
    assert "ABCDEF123456" not in out
    assert "[secret]" in out


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "Invalid `codex.extra_args` in /home/alice/.untether/untether.toml;"
            " see docs/how-to/security.md#engine-cli-flags-extra_args.",
            "Invalid `codex.extra_args` in [path];"
            " see docs/how-to/security.md#engine-cli-flags-extra_args.",
        ),
        (
            "see docs/reference/runners/claude/runner.md.",
            "see docs/reference/runners/claude/runner.md.",
        ),
        # Everything else is masked as before #1740.
        ("open /home/alice/a.txt", "open [path]"),
        ("open '/home/alice/a.txt'", "open '[path]'"),
        ("open (/home/alice/a.txt)", "open ([path])"),
        ("--dir=/home/alice/a", "--dir=[path]"),
        ("PATH=/usr/local/bin:/home/alice/bin", "PATH=[path]:[path]"),
        ("/home/alice/docs/how-to/a.md", "[path]"),
        ("~/docs/how-to/a.md", "~[path]"),
        ("cwd/home/alice/a", "cwd[path]"),
        ("docs/how-to/a.md/home/alice/a", "docs[path]"),
        ("docs/how-to/../../home/alice/a.md", "docs[path]"),
        ("docs/private/alice/a.md", "docs[path]"),
        ("../../home/alice/a", "..[path]"),
        ("src/untether/telegram/loop.py", "src[path]"),
    ],
)
def test_1740_only_our_own_docs_paths_are_kept(text: str, expected: str) -> None:
    assert user_safe_error(text, fallback="x") == expected


@pytest.mark.parametrize(
    "text",
    [
        "x`password: hunter2`",
        "user\u200bpassword: hunter2",
        "user\\u200bpassword: hunter2",
        "**token:** hunter2",
        "pass**word**: hunter2",
        "a~~password~~: hunter2",
        "API\\_KEY=hunter2",
        "sk-ant-api03-" + "a1B2" * 5 + "*hunter2" + "a1B2" * 5 + "*",
        "sk-*ant-api03-hunter2" + "a1B2" * 5 + "*",
        "x`sk-ant-api03-hunter2" + "a1B2" * 5 + "`",
    ],
)
def test_1816_a_value_masked_in_any_reading_stays_masked(text: str) -> None:
    from untether.utils.error_display import redact_marked_up_secrets

    shown = redact_marked_up_secrets(f"see {text} now")
    assert "hunter2" not in shown and "a1B2" not in shown
    assert "[secret]" in shown
    assert shown.startswith("see ") and shown.endswith(" now")
    assert redact_marked_up_secrets(shown) == shown


@pytest.mark.parametrize(
    "text",
    [
        "use `Bash(rm *)` in **my_file** and _this_ one: ok",
        "a ~~struck~~ path C:\\\\tmp and __init__.py = fine",
        "family \U0001f468\u200d\U0001f469 here",
    ],
)
def test_1816_ordinary_markup_is_left_alone(text: str) -> None:
    from untether.utils.error_display import redact_marked_up_secrets

    assert redact_marked_up_secrets(text) == text


@pytest.mark.parametrize("unit", ["_", "*", "* ", "`a`", ":_", "\\_", "[secret]*"])
def test_1816_masking_long_markup_is_linear(unit: str) -> None:
    """20,000 underscores took 37 seconds: every start tried every length."""
    import time

    from untether.utils.error_display import redact_marked_up_secrets

    started = time.monotonic()
    redact_marked_up_secrets(unit * 20000)
    assert time.monotonic() - started < 5
