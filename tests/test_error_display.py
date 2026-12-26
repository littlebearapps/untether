"""Tests for utils/error_display.py (C.1 of #195-#204 bundle).

Exercises user_safe_error() across the exception shapes encountered by
voice.py (#200), dispatch.py (#201), and auth.py (#199).
"""

from __future__ import annotations

import random
import string
import time
from collections.abc import Callable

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
        # The second half starts like a key too, and a word follows.
        "xoxb-hunter2W~~XOXa1B2a1B2a1B27**\\_old",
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


_UNITS = [
    "authorization: ",
    "authorization:_",
    "a\u200bu",
    "_",
    "\\_",
    "*",
    "`",
    "\u200b",
    "a_",
    "password_",
    "* ",
    ":_",
    "[secret]*",
    "-`",
]


def _best_of(times: int, call: Callable[[], object]) -> float:
    took = []
    for _ in range(times):
        started = time.perf_counter()
        call()
        took.append(time.perf_counter() - started)
    return min(took)


@pytest.mark.parametrize("last", ["", "x"], ids=["run", "run-then-word"])
@pytest.mark.parametrize("unit", _UNITS)
def test_1816_masking_long_markup_is_linear(unit: str, last: str) -> None:
    """A match tried from every character of a run took seconds, on the event
    loop. Twice the text may take about twice as long, not four times."""
    from untether.utils.error_display import _mask_with_rest, _readings

    def read(count: int) -> float:
        text = unit * count + last
        return _best_of(3, lambda: _readings(text, _mask_with_rest))

    # 30 ms of slack for a busy host; a quadratic one took 500 ms longer.
    assert read(10000) < 3 * read(5000) + 0.03


@pytest.mark.parametrize("unit", _UNITS)
def test_1816_a_long_text_is_bounded_before_it_is_read(unit: str) -> None:
    from untether.utils.error_display import redact_marked_up_secrets

    text = unit * 10000 + "x"
    # About 5 to 25 ms; the slack is for a busy host.
    assert _best_of(3, lambda: redact_marked_up_secrets(text)) < 0.25


def test_1816_the_bound_never_leaves_half_a_key() -> None:
    from untether.interactive.preview import plain_reason
    from untether.utils.error_display import MARKED_UP_MAX, redact_marked_up_secrets

    key = "ghp_" + "a1B2c3D4e5" * 4
    for start in range(MARKED_UP_MAX - 60, MARKED_UP_MAX + 5):
        shown = redact_marked_up_secrets("w " * (start // 2) + f"{key} tail")
        assert "ghp_" not in shown and "a1B" not in shown
    # One word longer than the bound isn't shown at all.
    assert redact_marked_up_secrets("x" * 5000 + key) == "…"
    assert plain_reason("x" * 5000) == "…(5000 more characters not shown)"
    assert plain_reason("ab " + "x" * 5000) == "ab…(5001 more characters not shown)"
    # A reason still says how much is missing.
    assert plain_reason("word " * 2000).endswith("…(9399 more characters not shown)")


@pytest.mark.parametrize(
    "secret",
    [
        "gsk_" + "a1B2c3D4" * 4,
        "AKIA" + "ABCD1234" * 2,
        "123456789:" + "a1B2c3D" * 5,
        "npm_" + "a1B2c3D4" * 5,
    ],
)
@pytest.mark.parametrize("after", ["\\_old", "\u200b_x", "`_x", ""])
def test_1816_a_first_mask_is_never_undone(secret: str, after: str) -> None:
    """Without its markup the word after a key joined it, and nothing matched."""
    from untether.utils.error_display import redact_marked_up_secrets

    shown = redact_marked_up_secrets(f"rotate {secret}{after} today")
    assert secret[4:14] not in shown and "[secret]" in shown
    assert shown.startswith("rotate ") and shown.endswith(" today")


class _SecretsInMarkup:
    """Fake secrets of each kind, with random markup, escapes and invisible
    characters around and inside them."""

    alnum = string.ascii_letters + string.digits
    marks = ("*", "**", "***", "`", "``", "~~")
    invisible = ("\u200b", "\u200d", "\u2060", "\u202e", "\ufeff", "\\u200b")

    def __init__(self, seed: int) -> None:
        self.rnd = random.Random(seed)

    def _body(self, length: int, chars: str = alnum) -> str:
        # Ends in a digit: a short all-letter value is taken for prose.
        return "".join(self.rnd.choice(chars) for _ in range(length - 1)) + "7"

    def _letters(self, length: int) -> str:
        return "".join(self.rnd.choice(string.ascii_letters) for _ in range(length))

    def _secret(self) -> tuple[str, str]:
        """(what names it, the value)."""
        body, any_of = self._body, self.rnd.choice
        wide = self.alnum + "-_"
        return any_of(
            [
                lambda: ("", "gsk_" + body(32)),
                lambda: ("", "ghp_" + body(36)),
                lambda: ("", "npm_" + body(36)),
                lambda: ("", "glpat-" + body(24)),
                lambda: ("", "xoxb-" + body(24)),
                lambda: ("", "sk-" + body(32)),
                lambda: ("", "sk-ant-api03-" + body(40, wide)),
                lambda: ("", "AKIA" + body(16, string.ascii_uppercase)),
                lambda: ("", f"eyJ{body(24)}.{body(24)}.{body(24)}"),
                lambda: ("", f"{self.rnd.randint(10**8, 10**10)}:A{body(33, wide)}x"),
                lambda: (any_of(["GROQ_API_KEY=", "password=", "token: "]), body(12)),
                lambda: (any_of(["Bearer ", "Authorization: Basic "]), body(30)),
                lambda: (
                    any_of(["Authorization: ", "Proxy-Authorization:"])
                    + any_of(["Basic ", "Bearer ", "Token ", "Digest "]),
                    self._letters(any_of([12, 30])),
                ),
                lambda: (any_of(["password=", "token: "]), self._letters(12)),
                lambda: ("Bearer ", self._letters(20)),
                lambda: (
                    any_of(["Authorization: ", "Proxy-Authorization: "])
                    + any_of(["Negotiate ", "ApiKey ", "NTLM: ", "Custom "]),
                    "a1B2c3D4e5F6" + body(18),
                ),
                lambda: ("--password ", body(14)),
                lambda: ("https://h.example/cb?code=", body(20)),
            ]
        )()

    def _wrap(self, text: str) -> str:
        mark = self.rnd.choice((*self.marks, "_", "__"))
        return mark + text + mark

    def _escape(self, text: str) -> str:
        return "".join(
            f"\\{ch}" if ch in "_-*.:=/~`" and self.rnd.random() < 0.6 else ch
            for ch in text
        )

    def _split(self, text: str) -> str:
        # Right to left, so no cut lands inside an earlier insert.
        cuts = [self.rnd.randint(0, len(text)) for _ in range(self.rnd.randint(1, 3))]
        for at in sorted(cuts, reverse=True):
            mark = self.rnd.choice(self.marks + self.invisible)
            text = text[:at] + mark + text[at:]
        return text

    def case(self) -> tuple[str, str]:
        """(the secret value, a text holding it)."""
        name, value = self._secret()
        label = name.rstrip()
        hidden = self.rnd.choice(
            [
                lambda: name + value,
                lambda: self._wrap(name + value),
                lambda: self._escape(name + value),
                lambda: self._split(name + value),
                lambda: name + self._wrap(value),
                lambda: (
                    (self._wrap(label) + name[len(label) :] if name else "") + value
                ),
                lambda: self._split(self._wrap(self._escape(name + value))),
            ]
        )()
        glued = "x" + self.rnd.choice(self.marks + self.invisible)
        before = self.rnd.choice(["Use ", "see (", glued, "'", "\n", "", "key is "])
        after = self.rnd.choice([" ok?", "", " ", "\\_old", "`", "\n", ") now", ", so"])
        return value, before + hidden + after

    @staticmethod
    def longest_shown(value: str, shown: str) -> int:
        plain = "".join(
            ch for ch in shown.replace("\\u200b", "") if ch.isalnum() or ch in "-_.:"
        )
        best = 0
        for start in range(len(value)):
            while (
                start + best < len(value) and value[start : start + best + 1] in plain
            ):
                best += 1
        return best


def test_1816_random_markup_never_uncovers_a_secret() -> None:
    from untether.utils.error_display import redact_marked_up_secrets

    cases = _SecretsInMarkup(1816)
    for _ in range(10000):
        value, text = cases.case()
        shown = redact_marked_up_secrets(text)
        assert cases.longest_shown(value, shown) <= 5, (text, shown)


@pytest.mark.parametrize("scheme", ["Basic", "Bearer", "Token", "Digest"])
@pytest.mark.parametrize("mark", ["**", "`", "\u200b", "\\u200b"])
def test_1816_a_cut_scheme_name_never_uncovers_the_credential(
    scheme: str, mark: str
) -> None:
    from untether.utils.error_display import redact_marked_up_secrets

    cut = scheme[:2] + mark + scheme[2:]
    for header in (f"Authorization: {cut}", f"Autho{mark}rization: {cut}"):
        shown = redact_marked_up_secrets(f"sent {header} dXNlcjpwYXNz to it")
        assert "dXNlcjpwYXNz" not in shown and "[secret] to it" in shown
    if scheme != "Bearer":  # any long word after a bare one is masked
        prose = f"see {cut} settings for it"
        assert "settings for it" in redact_marked_up_secrets(prose)


@pytest.mark.parametrize(
    "header",
    [
        "Authorization: Nego**tiate**",
        "Authorization: Api**Key**",
        "Authorization: Ba**sic**:",
        "Authorization: `Custom`",
        "Authorization: Negotiate",
    ],
)
def test_1816_any_scheme_name_can_be_cut(header: str) -> None:
    from untether.utils.error_display import redact_marked_up_secrets

    for secret in ("YIIabc123def456ghi", "abc123def456ghi789"):
        shown = redact_marked_up_secrets(f"sent {header} {secret} to it")
        assert secret not in shown and shown.endswith("[secret] to it")


def test_1816_a_sentence_with_marks_about_authorization_stays() -> None:
    from untether.utils.error_display import redact_marked_up_secrets

    for text in (
        "**authorization**: required for `the next` step",
        "authorization: **approved** 2026-12-26",
    ):
        assert redact_marked_up_secrets(text).replace("*", "") == text.replace("*", "")
