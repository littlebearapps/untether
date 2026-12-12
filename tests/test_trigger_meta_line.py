"""Tests for trigger source rendering in the meta footer (#271)."""

from __future__ import annotations

from untether.markdown import format_meta_line


class TestTriggerInFooter:
    def test_trigger_only(self):
        out = format_meta_line({"trigger": "\u23f0 cron:daily-review"})
        assert out == "\u23f0 `cron:daily-review`"  # #1638: id as code

    def test_trigger_with_model(self):
        out = format_meta_line(
            {"trigger": "\u23f0 cron:daily-review", "model": "claude-opus-4-6"}
        )
        assert out is not None
        assert "\u23f0 `cron:daily-review`" in out
        assert "opus" in out.lower()
        # Model must come before trigger in the part order.
        parts = out.split(" \u00b7 ")
        assert parts.index("\u23f0 `cron:daily-review`") == len(parts) - 1

    def test_trigger_webhook(self):
        out = format_meta_line({"trigger": "\u26a1 webhook:github-push"})
        assert out == "\u26a1 `webhook:github-push`"

    def test_no_trigger_ignored(self):
        out = format_meta_line({"model": "claude-opus-4-6"})
        assert out is not None
        assert "cron" not in out
        assert "webhook" not in out

    def test_empty_trigger_ignored(self):
        out = format_meta_line({"trigger": "", "model": "claude-opus-4-6"})
        assert out is not None
        assert "opus" in out.lower()

    def test_non_string_trigger_ignored(self):
        out = format_meta_line({"trigger": 42, "model": "claude-opus-4-6"})
        assert out is not None
        assert "42" not in out


class TestTriggerIdIsCode1638:
    """#1638: a domain-shaped trigger id renders as code, never a link."""

    def test_meta_line_renders_the_id_as_a_code_span(self):
        from untether.markdown import MarkdownParts
        from untether.telegram.render import prepare_telegram

        line = format_meta_line({"trigger": "\u26a1 webhook:incident-example.com"})
        assert line == "\u26a1 `webhook:incident-example.com`"
        text, entities = prepare_telegram(MarkdownParts(header=line))
        token = "webhook:incident-example.com"
        at = len(text[: text.index(token)].encode("utf-16-le")) // 2
        assert {"type": "code", "offset": at, "length": len(token)} in entities
        assert not [e for e in entities if e["type"] in ("url", "text_link")]

    def test_a_backtick_in_the_id_keeps_the_span_closed(self):
        line = format_meta_line({"trigger": "\u23f0 cron:a`b"})
        assert line == "\u23f0 ``cron:a`b``"

    def test_unattended_footer_carries_a_code_entity(self):
        from untether import runner_bridge as rb
        from untether.transport import RenderedMessage

        token = "webhook:incident-example.com"
        footer = rb._unattended_footer({"trigger": token, "denied": {"Write": 1}})
        msg = RenderedMessage(text="answer", extra={"entities": []})
        out = rb._insert_footer_line(msg, footer, code=token)
        at = len(out.text[: out.text.index(token)].encode("utf-16-le")) // 2
        assert {"type": "code", "offset": at, "length": len(token)} in out.extra[
            "entities"
        ]
        assert "`" not in out.text

    def test_footer_code_entity_survives_the_overflow_chunk(self):
        from untether import runner_bridge as rb
        from untether.transport import RenderedMessage

        token = "cron:incident-example.com"
        footer = rb._unattended_footer({"trigger": token, "denied": {"Bash": 2}})
        msg = RenderedMessage(text="x" * 4090, extra={"entities": []})
        out = rb._insert_footer_line(msg, footer, code=token)
        chunk = out.extra["followups"][-1]
        at = len(chunk.text[: chunk.text.index(token)].encode("utf-16-le")) // 2
        assert {"type": "code", "offset": at, "length": len(token)} in chunk.extra[
            "entities"
        ]
