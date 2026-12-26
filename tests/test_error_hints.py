"""Tests for error hint matching."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from untether.error_hints import (
    _HINT_PATTERNS,
    CODEX_ERROR_INFO_HINTS,
    codex_error_info_hint,
    get_error_hint,
)

_FIXTURES = Path(__file__).parent / "fixtures"


def _hint_for(pattern: str) -> str:
    """The hint text registered for ``pattern`` (never a duplicated literal)."""
    return next(hint for pat, hint in _HINT_PATTERNS if pat == pattern)


def _generic_hint() -> str:
    return _hint_for("invalid_request_error")


class TestGetErrorHint:
    def test_codex_token_refresh(self):
        msg = "Your access token could not be refreshed because your refresh token was already used."
        hint = get_error_hint(msg)
        assert hint is not None
        assert "codex login" in hint

    def test_codex_sign_in_again(self):
        hint = get_error_hint("Please log out and sign in again.")
        assert hint is not None
        assert "codex login" in hint

    def test_anthropic_api_key(self):
        hint = get_error_hint("Error: ANTHROPIC_API_KEY is not set")
        assert hint is not None
        assert "ANTHROPIC_API_KEY" in hint

    def test_openai_api_key(self):
        hint = get_error_hint("Error: OPENAI_API_KEY is not set")
        assert hint is not None
        assert "OPENAI_API_KEY" in hint

    def test_google_api_key(self):
        hint = get_error_hint("Error: GOOGLE_API_KEY is not set")
        assert hint is not None
        assert "Google API key" in hint

    def test_rate_limit(self):
        hint = get_error_hint("429 rate limit exceeded")
        assert hint is not None
        assert "send your message again" in hint

    def test_session_not_found(self):
        hint = get_error_hint("Session not found for the given ID")
        assert hint is not None
        assert "/new" in hint

    def test_connection_refused(self):
        hint = get_error_hint("Connection refused on port 8080")
        assert hint is not None
        assert "running" in hint.lower()

    def test_read_timeout(self):
        hint = get_error_hint("ReadTimeout")
        assert hint is not None
        assert "timed out" in hint.lower()

    def test_unknown_error_returns_none(self):
        assert get_error_hint("Something completely unexpected happened") is None

    def test_empty_string(self):
        assert get_error_hint("") is None

    def test_case_insensitive(self):
        hint = get_error_hint("RATE LIMIT exceeded")
        assert hint is not None

    def test_error_during_execution_resumed(self):
        msg = (
            "Claude Code run failed (error_during_execution)\n"
            "session: abcdef12 \N{MIDDLE DOT} resumed \N{MIDDLE DOT} turns: 0 \N{MIDDLE DOT} cost: $0.00"
        )
        hint = get_error_hint(msg)
        assert hint is not None
        assert "/new" in hint

    def test_error_during_execution_new_session(self):
        msg = (
            "Claude Code run failed (error_during_execution)\n"
            "session: abcdef12 \N{MIDDLE DOT} new \N{MIDDLE DOT} turns: 0"
        )
        hint = get_error_hint(msg)
        assert hint is not None
        assert "could not be loaded" in hint.lower()

    # --- Subscription / billing limits ---

    def test_out_of_extra_usage(self):
        msg = (
            "You're out of extra usage \N{MIDDLE DOT} resets 7am (UTC)\n"
            "session: 73fe83ea \N{MIDDLE DOT} resumed \N{MIDDLE DOT} turns: 61 "
            "\N{MIDDLE DOT} cost: $5.77 \N{MIDDLE DOT} api: 583473ms"
        )
        hint = get_error_hint(msg)
        assert hint is not None
        assert "subscription" in hint.lower()
        assert "session is saved" in hint.lower()

    def test_hit_your_limit(self):
        msg = (
            "You've hit your limit \N{MIDDLE DOT} resets 8am (UTC)\n"
            "session: d72e0aca \N{MIDDLE DOT} resumed \N{MIDDLE DOT} turns: 26"
        )
        hint = get_error_hint(msg)
        assert hint is not None
        assert "subscription" in hint.lower()
        assert "session is saved" in hint.lower()

    def test_insufficient_quota(self):
        hint = get_error_hint(
            "Error: insufficient_quota - You exceeded your current quota"
        )
        assert hint is not None
        assert "openai" in hint.lower()

    def test_exceeded_current_quota(self):
        hint = get_error_hint(
            "You exceeded your current quota, please check your plan and billing details"
        )
        assert hint is not None
        assert "openai" in hint.lower()

    def test_billing_hard_limit(self):
        hint = get_error_hint("billing_hard_limit_reached")
        assert hint is not None
        assert "spend limit" in hint.lower()

    def test_resource_exhausted(self):
        hint = get_error_hint(
            "RESOURCE_EXHAUSTED: Quota exceeded for aiplatform.googleapis.com"
        )
        assert hint is not None
        assert "google" in hint.lower()

    # --- API overload / server errors ---

    def test_overloaded_error(self):
        hint = get_error_hint(
            "overloaded_error: Anthropic's API is temporarily overloaded"
        )
        assert hint is not None
        assert "overloaded" in hint.lower()
        assert "session is saved" in hint.lower()

    def test_server_is_overloaded(self):
        hint = get_error_hint("Error: The server is overloaded, please try again later")
        assert hint is not None
        assert "temporary" in hint.lower()

    def test_internal_server_error(self):
        hint = get_error_hint("internal_server_error: An unexpected error occurred")
        assert hint is not None
        assert "internal server error" in hint.lower()

    def test_bad_gateway(self):
        hint = get_error_hint("502 Bad Gateway")
        assert hint is not None
        assert "bad gateway" in hint.lower()

    def test_service_unavailable(self):
        hint = get_error_hint("503 Service Unavailable")
        assert hint is not None
        assert "unavailable" in hint.lower()

    def test_gateway_timeout(self):
        hint = get_error_hint("504 Gateway Timeout")
        assert hint is not None
        assert "gateway timed out" in hint.lower()

    # --- Rate limits (extended) ---

    def test_too_many_requests(self):
        hint = get_error_hint("429 Too Many Requests")
        assert hint is not None
        assert "send your message again" in hint

    # --- Network errors (extended) ---

    def test_connect_timeout(self):
        hint = get_error_hint(
            "ConnectTimeout: timed out connecting to api.anthropic.com"
        )
        assert hint is not None
        assert "connection timed out" in hint.lower()

    def test_dns_failure(self):
        hint = get_error_hint("Name or service not known")
        assert hint is not None
        assert "dns" in hint.lower()

    def test_network_unreachable(self):
        hint = get_error_hint("Network is unreachable")
        assert hint is not None
        assert "internet" in hint.lower()

    # --- Signal errors ---

    def test_sigterm(self):
        hint = get_error_hint("gemini failed (rc=-15 (SIGTERM)).")
        assert hint is not None
        assert "restarted" in hint.lower()
        assert "session is saved" in hint.lower()

    def test_sigkill(self):
        hint = get_error_hint("claude failed (rc=-9 (SIGKILL)).")
        assert hint is not None
        assert "forcefully terminated" in hint.lower()
        assert "session is saved" in hint.lower()

    def test_sigabrt(self):
        hint = get_error_hint("codex exec failed (rc=-6 (SIGABRT)).")
        assert hint is not None
        assert "/new" in hint

    def test_signal_hints_are_engine_agnostic(self):
        """Signal hints should not hardcode a specific engine command."""
        for sig in ("sigterm", "sigkill", "sigabrt"):
            hint = get_error_hint(sig)
            assert hint is not None
            assert "/claude" not in hint, f"{sig} hint should not hardcode /claude"

    # --- Process / session errors ---

    def test_finished_without_result(self):
        hint = get_error_hint("amp finished without a result event")
        assert hint is not None
        assert "exited before producing" in hint.lower()
        assert "session is saved" in hint.lower()

    def test_finished_without_result_cross_engine(self):
        """Pattern matches all engine names."""
        for engine in ("claude code", "codex", "opencode", "pi", "gemini", "amp"):
            msg = f"{engine} finished without a result event"
            hint = get_error_hint(msg)
            assert hint is not None, f"no hint for: {msg}"

    def test_no_session_id(self):
        hint = get_error_hint("opencode finished but no session_id was captured")
        assert hint is not None
        assert "crashed during startup" in hint.lower()

    def test_no_session_id_cross_engine(self):
        """Pattern matches all engine names."""
        for engine in ("claude code", "codex", "gemini", "amp", "opencode"):
            msg = f"{engine} finished but no session_id was captured"
            hint = get_error_hint(msg)
            assert hint is not None, f"no hint for: {msg}"

    # --- Ordering: specific patterns match before generic ones ---

    def test_overloaded_does_not_match_rate_limit(self):
        """overloaded_error should get the overload hint, not rate limit."""
        hint = get_error_hint("overloaded_error")
        assert hint is not None
        assert "overloaded" in hint.lower()
        assert "retry automatically" not in hint.lower()

    def test_subscription_limit_does_not_match_rate_limit(self):
        """'hit your limit' should get subscription hint, not rate limit."""
        hint = get_error_hint("You've hit your limit \N{MIDDLE DOT} resets 10am (UTC)")
        assert hint is not None
        assert "subscription" in hint.lower()

    def test_insufficient_quota_matches_before_exceeded(self):
        """Both patterns present — insufficient_quota should match first."""
        hint = get_error_hint("insufficient_quota: You exceeded your current quota")
        assert hint is not None
        # Both point to OpenAI, so either match is correct
        assert "openai" in hint.lower()


class TestDeprecatedEngineEndOfLife:
    """Both dead engines print a terminal error and exit 1. The hints must be
    ordered ahead of the generic `invalid_request_error` pattern, which AMP's 426
    payload matches — see test_amp_426_outranks_generic_invalid_request_error."""

    def test_gemini_ineligible_tier(self):
        msg = (
            "Error authenticating: IneligibleTierError: This client is no longer"
            " supported for Gemini Code Assist for individuals. To continue using"
            " Gemini, please migrate to the Antigravity suite of products:"
            " https://antigravity.google"
        )
        hint = get_error_hint(msg)
        assert hint is not None
        assert "end-of-life" in hint
        assert "antigravity" in hint.lower()

    def test_gemini_reason_message_variant(self):
        msg = (
            "reasonMessage: 'This client is no longer supported for Gemini Code"
            " Assist for individuals.'"
        )
        hint = get_error_hint(msg)
        assert hint is not None
        assert "antigravity" in hint.lower()

    def test_amp_stale_client_426(self):
        msg = (
            'Error: 426 {"type":"error","error":{"type":"invalid_request_error",'
            '"message":"This version of Amp is no longer supported. Run `amp'
            ' update` to continue."}}'
        )
        hint = get_error_hint(msg)
        assert hint is not None
        assert "amp update" in hint

    def test_amp_426_outranks_generic_invalid_request_error(self):
        """The 426 payload also contains "invalid_request_error"; the specific
        AMP hint must win because it is ordered first."""
        msg = (
            'Error: 426 {"error":{"type":"invalid_request_error","message":"This'
            ' version of Amp is no longer supported."}}'
        )
        hint = get_error_hint(msg)
        assert hint is not None
        assert "amp update" in hint
        # #416: compare against the registered generic text so the assertion
        # can't go vacuous when that wording changes.
        assert hint != _generic_hint()

    def test_generic_unsupported_client_fallback(self):
        """An unrecognised vendor wording still gets an actionable hint."""
        hint = get_error_hint(
            "fatal: this build is no longer supported by the provider"
        )
        assert hint is not None
        assert "no longer supported by its provider" in hint

    def test_unrelated_message_still_unmatched(self):
        assert get_error_hint("everything is fine, supported and happy") is None


class TestCliArgvDrift:
    """#830: a CLI flag removal (Codex `-a untrusted`, 0.149.0) must get an
    actionable hint, and Codex's retired-config-key error must not be read as a
    client end-of-life."""

    def test_clap_invalid_value_hint(self):
        msg = (
            "codex exec failed (rc=2).\n"
            "error: invalid value 'untrusted' for '--ask-for-approval"
            " <APPROVAL_POLICY>'\n  [possible values: on-request, never]"
        )
        hint = get_error_hint(msg)
        assert hint is not None
        assert "rejected a command-line flag" in hint
        assert "Update Untether" in hint

    def test_clap_unexpected_argument_hint(self):
        hint = get_error_hint("error: unexpected argument '--full-auto' found")
        assert hint is not None
        assert "Update Untether" in hint

    def test_clap_value_required_hint(self):
        hint = get_error_hint(
            "error: a value is required for '--sandbox <SANDBOX_MODE>' but none"
            " was supplied"
        )
        assert hint is not None
        assert "rejected a command-line flag" in hint

    def test_codex_config_key_no_longer_supported_hint_outranks_eol(self):
        msg = (
            'Error loading config.toml: approval_policy = "untrusted" is no longer'
            " supported; remove this setting"
        )
        hint = get_error_hint(msg)
        assert hint is not None
        assert "~/.codex/config.toml" in hint
        assert "remove the key" in hint
        assert "no longer supported by its provider" not in hint

    def test_argv_hint_pattern_ignores_prose(self):
        for msg in (
            "the model asked for '--verbose' output",
            "Error: unexpected argument 'foo' in tool call payload",
        ):
            hint = get_error_hint(msg)
            assert hint is None or "command-line flag" not in hint, msg

    def test_openai_invalid_value_prose_not_argv_hint(self):
        msg = (
            "Invalid value: 'minimal'. Supported values are: 'low', 'medium', and"
            " 'high'."
        )
        hint = get_error_hint(msg)
        assert hint is None or "command-line flag" not in hint


class TestReasoningEffortHints:
    """#416: a Codex ``reasoning.effort`` 400 gets a specific hint ahead of
    the generic ``invalid_request_error`` one, which no longer leads with
    "update the CLI"."""

    ISSUE_BODY = (
        '{"type":"error","error":{"type":"invalid_request_error","message":'
        "\"The following tools cannot be used with reasoning.effort 'minimal':"
        ' web_search.","param":"tools"},"status":400}'
    )
    UNSUPPORTED_VALUE = (
        '{"error":{"message":"Unsupported value: \'reasoning.effort\' does not'
        " support 'minimal' with this model. Supported values are: 'low',"
        ' \'medium\', and \'high\'.","type":"invalid_request_error","param":'
        '"reasoning.effort","code":"unsupported_value"}}'
    )

    @property
    def specific(self) -> str:
        return _hint_for("cannot be used with reasoning.effort")

    @property
    def broad(self) -> str:
        return _hint_for("reasoning.effort")

    def test_minimal_web_search_issue_body_verbatim(self):
        hint = get_error_hint(self.ISSUE_BODY)
        assert hint is not None
        assert "web search" in hint
        assert "/config" in hint
        assert "update" not in hint.lower()

    def test_minimal_web_search_outranks_generic_invalid_request_error(self):
        assert get_error_hint(self.ISSUE_BODY) == self.specific

    def test_minimal_web_search_plain_turn_failed_message(self):
        msg = (
            "The following tools cannot be used with reasoning.effort 'minimal':"
            " web_search."
        )
        assert get_error_hint(msg) == self.specific

    def test_minimal_web_search_with_details_suffix(self):
        msg = (
            "The following tools cannot be used with reasoning.effort 'minimal':"
            " web_search. (status 400 Bad Request)"
        )
        assert get_error_hint(msg) == self.specific

    def test_unsupported_effort_value_wording(self):
        hint = get_error_hint(self.UNSUPPORTED_VALUE)
        assert hint == self.broad
        assert hint != _generic_hint()

    def test_reasoning_effort_case_insensitive(self):
        assert (
            get_error_hint("tools CANNOT BE USED WITH REASONING.EFFORT 'minimal'")
            == self.specific
        )
        assert get_error_hint("bad param REASONING.EFFORT") == self.broad

    def test_reasoning_hints_make_no_session_saved_claim(self):
        # A resumed run failing with 0 turns auto-clears the session.
        for hint in (self.specific, self.broad):
            assert "saved" not in hint.lower()

    def test_reasoning_hint_does_not_match_prose(self):
        assert (
            get_error_hint("the model spent more reasoning effort than expected")
            is None
        )

    def test_claude_effort_flag_error_not_matched(self):
        hint = get_error_hint(
            "error: option '--effort <level>' argument 'bogus' is invalid"
        )
        assert hint not in (self.specific, self.broad)

    def test_generic_invalid_request_softened(self):
        hint = get_error_hint(
            '{"type":"invalid_request_error","message":"messages: text content'
            ' blocks must be non-empty"}'
        )
        assert hint == _generic_hint()
        assert "/config" in hint
        assert not hint.startswith("Invalid API request. Try updating")
        assert "update the engine CLI" in hint
        # The CLI update is the last resort, not the lead.
        assert hint.index("/config") < hint.index("update the engine CLI")

    def test_reasoning_hints_are_engine_neutral(self):
        for hint in (self.specific, self.broad):
            assert "/config" in hint
            assert "if this engine offers it" in hint
            assert "~/.codex/config.toml" in hint
            assert "model_reasoning_effort" in hint
            assert "clear the override" not in hint.lower()
            assert "update" not in hint.lower()

    def test_opencode_openai_reasoning_effort_error_gets_neutral_hint(self):
        hint = get_error_hint(
            "AI_APICallError: Unsupported value: 'reasoning.effort' does not"
            " support 'minimal' with this model."
        )
        # Same string as for Codex: no engine-specific branch, and /config is
        # only named conditionally (OpenCode has no Reasoning page).
        assert hint == self.broad
        assert "if this engine offers it" in hint

    def test_codex_minimal_turn_failed_fixture_gets_specific_hint(self):
        """Verbatim codex-cli 0.157.1 capture (U4, 2026-09-30, gpt-5.5): with
        web search on, the tools 400; with it off, the effort is still
        rejected as an unsupported value."""
        from untether.model import CompletedEvent
        from untether.runners.codex import CodexRunner
        from untether.schemas import codex as codex_schema

        runner = CodexRunner(codex_cmd="codex", extra_args=[])
        lines = (
            (_FIXTURES / "codex_turn_failed_minimal_reasoning.jsonl")
            .read_text()
            .splitlines()
        )
        completed: list[CompletedEvent] = []
        for line in lines:
            if not line.strip():
                continue
            state = runner.new_state("hi", None)
            events = runner.translate(
                codex_schema.decode_event(line),
                state=state,
                resume=None,
                found_session=None,
            )
            completed.extend(e for e in events if isinstance(e, CompletedEvent))
        assert len(completed) == 2
        with_search, without_search = completed
        assert with_search.ok is False and with_search.error
        assert get_error_hint(with_search.error) == self.specific
        assert "unsupported_value" in json.dumps(without_search.error)
        assert get_error_hint(without_search.error) == self.broad


class TestAntigravityHints:
    """#558 phase 03: Antigravity (agy) error texts get their own hints."""

    def test_not_signed_in(self):
        from untether.runners.antigravity import AUTH_TEXT

        hint = get_error_hint(AUTH_TEXT) or ""
        assert "GEMINI_API_KEY" in hint and "AGY_ADC_AUTH" in hint

    def test_go_flag_rejection_matches_clap_hint(self):
        hint = get_error_hint("flags provided but not defined: -print-timeout")
        assert hint == _hint_for("' for '--")

    def test_invalid_model(self):
        hint = get_error_hint(
            'invalid model selection (--model "nope" --effort ""): model nope is '
            "not recognized as a known model or custom model in settings"
        )
        assert hint is not None and "agy models" in hint

    def test_pi_unknown_model(self):
        # #1518: Pi 1.7's wording, with the CLI-exit line the runner adds,
        # gets a model hint, not the generic "send it again".
        hint = get_error_hint(
            'Model "nosuchprov/model-x" not found. Use --list-models to see'
            " available models.\npi failed (rc=1)."
        )
        assert hint is not None
        assert "pi --list-models" in hint and "/model clear" in hint

    def test_pi_no_api_key(self):
        # #1687: Pi 1.10's text for a provider with no key or sign-in, as the
        # runner reports it (CLI-exit line first), plus the model-registry
        # variant. Sending again or /new can't help, so not the generic hint.
        for msg in (
            "pi failed (rc=1).\nsession: 01a29235 · resumed\nNo API key found"
            " for mistral.\n\nUse /login to log into a provider via OAuth or"
            " API key. See:\n  [path]/providers.md",
            'No API key found for "mistral"',
        ):
            hint = get_error_hint(msg) or ""
            assert "/login" in hint and "/model clear" in hint, msg
            assert "/new" not in hint, msg

    def test_effort_errors_outrank_invalid_model(self):
        effort_hint = _hint_for('" effort (available:')
        for msg in (
            'invalid model selection (--model "gemini-3.1-pro" --effort "max"): '
            'gemini-3.1-pro has no "max" effort (available: low, high)',
            'invalid model selection (--model "" --effort "bogus"): invalid '
            '--effort "bogus" (valid: low, medium, high, xhigh, max)',
            'invalid model selection (--model "a-high" --effort "max"): --model '
            "a-high conflicts with --effort=max",
        ):
            assert get_error_hint(msg) == effort_hint, msg

    # #1046: a model with no default effort level, run without one.
    _NEEDS_EFFORT = (
        'invalid model selection (--model "gemini-3.8-flash" --effort ""): '
        "--model gemini-3.8-flash requires --effort (available: low, medium, high)"
    )

    def test_model_needing_effort_names_the_levels(self):
        hint = get_error_hint(self._NEEDS_EFFORT) or ""
        assert hint == (
            "That model needs an effort level \N{EM DASH} agy offers low,"
            " medium, high. Set one with `/reasoning set <level>` or in /config"
            " \N{RIGHTWARDS ARROW} Effort, then send your message again."
        )

    def test_model_needing_effort_keeps_agys_order_and_known_names_only(self):
        hint = get_error_hint("x requires --effort (available: high, low)") or ""
        assert "agy offers high, low." in hint
        # Anything outside Untether's level names drops the list, never echoed.
        for text in (
            "x requires --effort (available: low, turbo)",
            "x requires --effort (available: LOW; rm -rf)",
            "x requires --effort (available: )",
            "x requires --effort",
        ):
            hint = get_error_hint(text) or ""
            assert hint.startswith("That model needs an effort level"), text
            assert "agy offers" not in hint, text
            assert "turbo" not in hint and "rm" not in hint, text
            assert "`/reasoning set <level>`" in hint, text

    def test_unknown_model_still_unrecognised(self):
        hint = get_error_hint(
            'invalid model selection (--model "nope" --effort ""): model nope is '
            "not recognized as a known model or custom model in settings"
        )
        assert hint == _hint_for("invalid model selection")
        assert "effort" not in (hint or "")

    def test_status_canceled(self):
        hint = get_error_hint("antigravity ended with status CANCELED: x") or ""
        assert "split the task" in hint
        assert "#902" not in hint  # #1439: no issue numbers on a card

    def test_quota_and_credits_point_at_usage(self):
        from untether.runners.antigravity import CREDITS_TEXT, QUOTA_TEXT

        for text in (QUOTA_TEXT, CREDITS_TEXT):
            assert "/usage" in (get_error_hint(text) or ""), text

    def test_gemini_hints_unchanged(self):
        assert _hint_for("ineligibletiererror").startswith(
            "Gemini CLI is end-of-life for individual and free Google accounts"
        )
        assert get_error_hint("gemini result status: weird") == (
            "Gemini returned an unexpected result. Try a fresh session with /new."
        )


class TestCodexErrorInfoHints:
    """#962: app-server's typed ``codexErrorInfo`` (codex-cli 0.170.0 schema)."""

    @pytest.mark.parametrize(
        "code",
        [
            "usageLimitExceeded",
            "rateLimitExceeded",
            "serverOverloaded",
            "policyCapacityUnavailable",
            "gatewaySpendLimitExceeded",
            "contextWindowExceeded",
            "modelNotFound",
            "unauthorized",
            "cyberPolicy",
            "bioPolicy",
            "inferenceHookDenied",
        ],
    )
    def test_each_code_has_a_hint(self, code: str) -> None:
        hint = codex_error_info_hint(code)
        assert hint
        assert hint == CODEX_ERROR_INFO_HINTS[code]

    def test_specific_wording(self) -> None:
        # #1369: with no model in Codex's config a resumed thread keeps it.
        assert "/model" in (codex_error_info_hint("modelNotFound") or "")
        assert "/new" in (codex_error_info_hint("modelNotFound") or "")
        assert "codex login" in (codex_error_info_hint("unauthorized") or "")
        assert "/new" in (codex_error_info_hint("contextWindowExceeded") or "")

    def test_cap_hit_names_the_reset(self) -> None:
        """#966: the reset comes from Codex's own rate-limit data."""
        import time

        resets = int(time.time()) + 2 * 86400 + 4 * 3600 + 30
        hint = codex_error_info_hint("usageLimitExceeded", resets) or ""
        assert hint == (
            CODEX_ERROR_INFO_HINTS["usageLimitExceeded"] + " It resets in 2d 4h."
        )
        # Only the cap hit, and only with an epoch-seconds int.
        assert (
            codex_error_info_hint("rateLimitExceeded", resets)
            == (CODEX_ERROR_INFO_HINTS["rateLimitExceeded"])
        )
        assert (
            codex_error_info_hint("usageLimitExceeded", "soon")
            == (CODEX_ERROR_INFO_HINTS["usageLimitExceeded"])
        )

    @pytest.mark.parametrize("code", [None, "", "other", 3, {"x": 1}])
    def test_unknown_or_missing_code_has_none(self, code: object) -> None:
        assert codex_error_info_hint(code) is None

    def test_typed_code_outranks_the_text_in_the_run_hint(self) -> None:
        from untether.runner_bridge import _run_error_hint

        # The text alone would match the generic rate-limit hint.
        hint = _run_error_hint(
            "rate limit: usage exceeded",
            usage={"codex_error_info": "usageLimitExceeded"},
            close_reason=None,
        )
        assert hint == CODEX_ERROR_INFO_HINTS["usageLimitExceeded"]
        assert _run_error_hint(
            "rate limit", usage=None, close_reason=None
        ) == get_error_hint("rate limit")


# --- #1380: Claude Code's logged-out result names the host ------------------


def test_claude_logged_out_hint_names_the_host(monkeypatch) -> None:
    import socket

    monkeypatch.setattr(socket, "gethostname", lambda: "lba-1")
    hint = get_error_hint(
        "Not logged in \N{MIDDLE DOT} Please run /login\nsession: 157eda21"
    )
    assert hint is not None
    assert hint.startswith("Claude Code on `lba-1` isn't logged in.")
    assert "send your message again" in hint
    assert "`claude auth login`" in hint and hint.endswith("on `lba-1`.")


def test_claude_logged_out_hint_without_a_hostname(monkeypatch) -> None:
    import socket

    monkeypatch.setattr(socket, "gethostname", lambda: "")
    hint = get_error_hint("Not logged in \N{MIDDLE DOT} Please run /login") or ""
    assert hint.startswith("Claude Code on `the host` isn't logged in.")


# --- #1718: OpenAI-style plain-text provider errors -------------------------


@pytest.mark.parametrize(
    ("raw", "pattern"),
    [
        (
            "Incorrect API key provided: sk-FAKE. You can find your API key at"
            " https://platform.openai.com/account/api-keys.",
            "invalid_api_key",
        ),
        (
            "This model's maximum context length is 8192 tokens. However, your"
            " messages resulted in 9001 tokens.",
            "context_length_exceeded",
        ),
        # The JSON bodies also carry the generic request type.
        (
            '{"type": "invalid_request_error", "message":'
            ' "Incorrect API key provided: sk-FAKE"}',
            "invalid_api_key",
        ),
        (
            '{"type": "invalid_request_error", "message":'
            ' "This model\'s maximum context length is 8192 tokens."}',
            "context_length_exceeded",
        ),
        # Texts that already had a hint keep it.
        (
            "Error: OPENAI_API_KEY is set, but: Incorrect API key provided: sk-FAKE",
            "openai_api_key",
        ),
        (
            "max_tokens is too large: 9000. This model's maximum context length"
            " is 8192 tokens.",
            "max_tokens",
        ),
        ("Rate limit reached. maximum context length is 8192 tokens", "rate limit"),
    ],
)
def test_1718_plain_provider_errors(raw: str, pattern: str) -> None:
    assert get_error_hint(raw) == _hint_for(pattern)


# --- #1783: plan limits, empty accounts and lost connections -----------------


@pytest.mark.parametrize(
    ("raw", "pattern"),
    [
        ("The usage limit has been reached", "usage limit"),
        (
            "You have hit your ChatGPT usage limit (pro plan). Try again in ~120 min.",
            "usage limit",
        ),
        ("Usage limit reached. It will reset in 2 hours", "usage limit"),
        ("5 hour usage limit reached. It will reset in 2 hours", "usage limit"),
        # Waiting a minute doesn't help, so it outranks the plain 429 hint.
        ("429 Too Many Requests: The usage limit has been reached", "usage limit"),
        ("402 Insufficient Balance", "insufficient balance"),
        ("TypeError: fetch failed", "fetch failed"),
        # The live texts: Pi, then OpenCode.
        (
            "Connection error.: connect ECONNREFUSED 127.0.0.1:18978",
            "connect econnrefused",
        ),
        ("Connection error.: getaddrinfo ENOTFOUND api.x", "connection error.: "),
        (
            "Cannot connect to API: ECONNREFUSED: Unable to connect. Is the"
            " computer able to access the url?",
            "econnrefused: unable to connect",
        ),
        ("Cannot connect to API: socket hang up", "cannot connect to api: "),
        ("Forbidden: Forbidden", "forbidden: forbidden"),
        ('529: {"message":"Overloaded","type":"error"}', '"overloaded"'),
        ("503 The model is overloaded", "is overloaded"),
        ("Provider is overloaded", "is overloaded"),
        (
            "The response was blocked by the provider's content filter",
            "content filter",
        ),
        ("403 Forbidden", "403 forbidden"),
        ("Internal Server Error", "internal server error"),
        (
            "Your credit balance is too low to access the API",
            "credit balance is too low",
        ),
        # The hints that were there first still win.
        ("You've hit your limit for the usage limit window", "hit your limit"),
        (
            "Your AI credits balance is too low",
            "ai credits balance is too low",
        ),
        ("You exceeded your current quota", "exceeded your current quota"),
        ("fetch failed: connection refused", "connection refused"),
        ("429 rate limit exceeded", "rate limit"),
    ],
)
def test_1783_limit_balance_and_connection(raw: str, pattern: str) -> None:
    assert get_error_hint(raw) == _hint_for(pattern)


@pytest.mark.parametrize(
    "text",
    [
        "The client raises ConnectionError when the socket is unable to connect.",
        "I handled ECONNREFUSED in the retry loop",
        "This endpoint is forbidden for guests; forbidden words are listed",
        "Fixed the connection error. The API works now.",
    ],
)
def test_1783_ordinary_text_gets_no_connection_or_403_hint(text: str) -> None:
    assert get_error_hint(text) is None
