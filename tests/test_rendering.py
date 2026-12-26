import re
import textwrap

import pytest

from untether.telegram.render import (
    _is_telegram_safe_url,
    _sanitise_entities,
    render_markdown,
    split_markdown_body,
)


def test_render_markdown_basic_entities() -> None:
    text, entities = render_markdown("**bold** and `code`")

    assert text == "bold and code"
    assert entities == [
        {"type": "bold", "offset": 0, "length": 4},
        {"type": "code", "offset": 9, "length": 4},
    ]


def test_render_markdown_code_fence_language_is_string() -> None:
    text, entities = render_markdown("```py\nprint('x')\n```")

    assert text == "print('x')"
    assert entities is not None
    assert any(e.get("type") == "pre" and e.get("language") == "py" for e in entities)
    assert any(e.get("type") == "code" for e in entities)


def test_render_markdown_keeps_ordered_numbering_with_unindented_sub_bullets() -> None:
    md = (
        "1. Tune maker\n"
        "- Sweep\n"
        "- Keep data\n"
        "1. Increase\n"
        "- Raise target\n"
        "- Keep\n"
        "1. Train\n"
        "- Start\n"
        "1. Add\n"
        "- Keep exposure\n"
        "1. Run\n"
        "- Target pnl\n"
    )

    text, _ = render_markdown(md)
    numbered = [line for line in text.splitlines() if re.match(r"^\d+\.\s", line)]

    assert numbered == [
        "1. Tune maker",
        "2. Increase",
        "3. Train",
        "4. Add",
        "5. Run",
    ]


def test_render_markdown_clamps_entities_after_strip() -> None:
    """The voice-disabled hint ends with a code block; sulguk entities must
    not overflow the text after rstrip('\\n')."""
    from untether.telegram.voice import VOICE_TRANSCRIPTION_DISABLED_HINT

    text, entities = render_markdown(VOICE_TRANSCRIPTION_DISABLED_HINT)
    text_utf16_len = len(text.encode("utf-16-le")) // 2
    for e in entities:
        end = e.get("offset", 0) + e.get("length", 0)
        assert end <= text_utf16_len, (
            f"entity {e} overflows text (len={text_utf16_len})"
        )


def test_render_markdown_code_block_at_end() -> None:
    """Any markdown ending with a fenced code block should have valid entities."""
    md = "intro\n```\nsome code\n```"
    text, entities = render_markdown(md)
    text_utf16_len = len(text.encode("utf-16-le")) // 2
    for e in entities:
        end = e.get("offset", 0) + e.get("length", 0)
        assert end <= text_utf16_len


def test_render_markdown_preserves_inner_entities() -> None:
    """Code block NOT at the end — entities should be unchanged."""
    md = "```\ncode\n```\n\nafter"
    text, entities = render_markdown(md)
    assert "after" in text
    code_entities = [e for e in entities if e.get("type") in ("pre", "code")]
    assert len(code_entities) > 0
    text_utf16_len = len(text.encode("utf-16-le")) // 2
    for e in entities:
        end = e.get("offset", 0) + e.get("length", 0)
        assert end <= text_utf16_len


def test_prepare_telegram_multi_footer_only_on_last() -> None:
    """Continued messages should NOT repeat the footer — only the last chunk gets it."""
    from untether.telegram.render import MarkdownParts, prepare_telegram_multi

    footer = "\N{LABEL} dir: test | sonnet"
    body = "word " * 200  # Long enough to split
    parts = MarkdownParts(header="done", body=body, footer=footer)

    payloads = prepare_telegram_multi(parts, max_body_chars=200)

    assert len(payloads) > 1, "body should split into multiple messages"
    # Only the last message should contain the footer
    for i, (text, _entities) in enumerate(payloads[:-1]):
        assert "sonnet" not in text, f"message {i + 1} should not have footer"
    last_text, _ = payloads[-1]
    assert "sonnet" in last_text, "last message should have footer"


def test_prepare_telegram_multi_single_message_has_footer() -> None:
    """A single-chunk message should still include the footer."""
    from untether.telegram.render import MarkdownParts, prepare_telegram_multi

    footer = "\N{LABEL} dir: test"
    parts = MarkdownParts(header="done", body="short answer", footer=footer)

    payloads = prepare_telegram_multi(parts)

    assert len(payloads) == 1
    text, _ = payloads[0]
    assert "dir: test" in text


def test_split_markdown_body_closes_and_reopens_fence() -> None:
    body = "```py\n" + ("line\n" * 10) + "```\n\npost"

    chunks = split_markdown_body(body, max_chars=40)

    assert len(chunks) > 1
    assert chunks[0].rstrip().endswith("```")
    assert chunks[1].startswith("```py\n")


def test_render_markdown_linkifies_raw_urls() -> None:
    """Raw URLs should become clickable text_link entities."""
    text, entities = render_markdown("Check https://example.com for details")
    assert "example.com" in text
    link_entities = [e for e in entities if e.get("type") == "text_link"]
    assert len(link_entities) == 1
    assert link_entities[0]["url"] == "https://example.com"


# ---------------------------------------------------------------------------
# URL safety and entity sanitisation tests (#157)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/path",
        "http://example.com",
        "https://sub.domain.co.uk/page?q=1",
        "https://api.github.com/repos/owner/repo",
    ],
)
def test_is_telegram_safe_url_accepts_valid(url: str) -> None:
    assert _is_telegram_safe_url(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:8080",
        "http://localhost",
        "http://127.0.0.1:3000",
        "http://127.0.0.1",
        "http://0.0.0.0:5000",
        "http://::1/path",
        "/Users/foo/docs/file.md",
        "file:///etc/passwd",
        "ftp://example.com/file",
        "http://myserver/path",
        "",
        "not-a-url",
    ],
)
def test_is_telegram_safe_url_rejects_invalid(url: str) -> None:
    assert _is_telegram_safe_url(url) is False


def test_sanitise_entities_preserves_valid_text_link() -> None:
    entities = [
        {"type": "text_link", "offset": 0, "length": 4, "url": "https://example.com"}
    ]
    assert _sanitise_entities(entities) == entities


def test_sanitise_entities_converts_localhost_to_code() -> None:
    entities = [
        {"type": "text_link", "offset": 0, "length": 4, "url": "http://localhost:8080"}
    ]
    result = _sanitise_entities(entities)
    assert result == [{"type": "code", "offset": 0, "length": 4}]


def test_sanitise_entities_converts_file_path_to_code() -> None:
    entities = [
        {"type": "text_link", "offset": 0, "length": 10, "url": "/Users/foo/file.md"}
    ]
    result = _sanitise_entities(entities)
    assert result == [{"type": "code", "offset": 0, "length": 10}]


def test_sanitise_entities_leaves_non_link_entities() -> None:
    entities = [
        {"type": "bold", "offset": 0, "length": 4},
        {"type": "code", "offset": 5, "length": 3},
    ]
    assert _sanitise_entities(entities) == entities


def test_sanitise_entities_empty_list() -> None:
    assert _sanitise_entities([]) == []


def test_render_markdown_sanitises_localhost_link() -> None:
    """Markdown link to localhost should become code, not text_link (#157)."""
    text, entities = render_markdown("[my app](http://localhost:8080)")
    assert "my app" in text
    link_entities = [e for e in entities if e.get("type") == "text_link"]
    assert len(link_entities) == 0
    code_entities = [e for e in entities if e.get("type") == "code"]
    assert len(code_entities) >= 1


def test_render_markdown_keeps_valid_link() -> None:
    """Markdown link to a valid URL should remain a text_link."""
    text, entities = render_markdown("[docs](https://docs.example.com)")
    link_entities = [e for e in entities if e.get("type") == "text_link"]
    assert len(link_entities) == 1
    assert link_entities[0]["url"] == "https://docs.example.com"


# ---------------------------------------------------------------------------
# #1250 — `[label](file:///…)` links (Antigravity answers) show their label
# ---------------------------------------------------------------------------


def test_1250_file_link_renders_label_as_code() -> None:
    text, entities = render_markdown("Created [hello.txt](file:///h/x/hello.txt) ok")

    assert text == "Created hello.txt ok"
    assert entities == [{"type": "code", "offset": 8, "length": 9}]


def test_1250_file_link_with_fragment_and_emphasis() -> None:
    text, entities = render_markdown("**[a b](file:///x/a%20b.py#L3)**")

    assert text == "a b"
    types = sorted(e["type"] for e in entities)
    assert types == ["bold", "code"]
    assert all((e["offset"], e["length"]) == (0, 3) for e in entities)


def test_1250_other_unsafe_schemes_still_unparsed() -> None:
    md = "[x](javascript:alert(1)) [d](data:text/plain,hi) [y](https://e.com/z)"
    text, entities = render_markdown(md)

    assert text.startswith("[x](javascript:alert(1)) [d](data:text/plain,hi) y")
    links = [e for e in entities if e.get("type") == "text_link"]
    assert [e["url"] for e in links] == ["https://e.com/z"]


def test_1250_file_link_in_code_and_bare_untouched() -> None:
    text, _ = render_markdown("`[k](file:///x)` and bare file:///home/x/a.py here")

    assert text == "[k](file:///x) and bare file:///home/x/a.py here"


def test_1250_agy_fixture_answer_has_no_file_scheme() -> None:
    import json
    from pathlib import Path

    fixture = Path(__file__).parent / "fixtures/antigravity/subagent.jsonl"
    line = fixture.read_text(encoding="utf-8").splitlines()[12]
    response = json.loads(line)["result"]["response"]
    assert "](file://" in response  # the fixture still carries agy's link

    text, entities = render_markdown(response)

    assert "file://" not in text
    assert "spawned the subagent to read notes.txt." in text
    assert not any(
        e.get("type") == "text_link" and e.get("url", "").startswith("file:")
        for e in entities
    )


# ---------------------------------------------------------------------------
# #786 — model-emitted <br> renders as a line break, not literally
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tag", ["<br>", "<br/>", "<br />", "<BR>", "<Br />"])
def test_render_markdown_inline_br_becomes_newline(tag: str) -> None:
    text, entities = render_markdown(f"line one{tag}line two")

    assert text == "line one\nline two"
    assert entities == []


def test_render_markdown_br_inside_bold_keeps_entity() -> None:
    text, entities = render_markdown("**a<br>b**")

    assert text == "a\nb"
    assert entities == [{"type": "bold", "offset": 0, "length": 3}]


def test_render_markdown_br_only_paragraph_is_dropped() -> None:
    """The observed #786 shape: a `<br>` spacer paragraph between the
    answer and the footer."""
    text, _ = render_markdown("The agents are still running.\n\n<br>\n\n🏷 footer")

    assert "<br>" not in text
    assert text == "The agents are still running.\n\n🏷 footer"


def test_render_markdown_trailing_br_only_paragraph_dropped() -> None:
    text, _ = render_markdown("answer\n\n<br>")

    assert text == "answer"


def test_render_markdown_br_in_pipe_table_row_becomes_space() -> None:
    """commonmark renders no tables, so a pipe row stays one line of text —
    a space keeps the row readable where a newline would split the cell."""
    text, _ = render_markdown("| a<br>b | c |\n|---|---|\n| d | e |")

    assert "<br>" not in text
    assert "| a b | c |" in text


def test_render_markdown_br_in_code_span_preserved() -> None:
    text, entities = render_markdown("use `a<br>b` here")

    assert text == "use a<br>b here"
    assert {"type": "code", "offset": 4, "length": 6} in entities


def test_render_markdown_br_in_fenced_block_preserved() -> None:
    text, _ = render_markdown("```html\n<p>a<br>b</p>\n```")

    assert text == "<p>a<br>b</p>"


def test_render_markdown_br_in_indented_code_block_preserved() -> None:
    text, _ = render_markdown("para\n\n    a<br>b\n")

    assert text.endswith("a<br>b")


def test_render_markdown_strips_ansi_escape() -> None:
    """#1221: direnv's `\\x1b[m` in tool output made lxml raise ValueError."""
    text, _ = render_markdown("\x1b[mdirenv: loading ~/x/.envrc")

    assert text == "direnv: loading ~/x/.envrc"


@pytest.mark.parametrize(
    ("md", "expected"),
    [
        ("ok \x07 end", "ok end"),  # sulguk collapses HTML whitespace
        ("a\x00b", "ab"),
        ("a\x1bb", "ab"),
        ("a\ud800b", "ab"),
        ("a￾b￿", "ab"),
        ("\x1b[1;31mred\x1b[0m", "red"),
    ],
    ids=["bel", "nul", "stray-esc", "lone-surrogate", "non-characters", "sgr-colour"],
)
def test_render_markdown_drops_xml_illegal_chars(md: str, expected: str) -> None:
    text, _ = render_markdown(md)

    assert text == expected


def test_render_markdown_keeps_tabs_and_newlines() -> None:
    text, _ = render_markdown("```\na\tb\nc\n```")

    assert text == "a\tb\nc"


def test_render_markdown_other_html_still_literal() -> None:
    """#713 posture: only a bare <br> is normalised; every other tag —
    including <br> look-alikes and <br> with attributes — stays text."""
    text, _ = render_markdown('x <b>bold</b> <svg onload=1> <brx> <br class="c"> <br>y')

    assert "<b>bold</b>" in text
    assert "<svg onload=1>" in text
    assert "<brx>" in text
    assert '<br class="c">' in text
    assert text.endswith("\ny")


# ---------------------------------------------------------------------------
# #788 — bare filenames whose extension is a TLD (.md/.sh/.py) are rendered
# as inline code, so neither our linkify nor Telegram turns them into links
# ---------------------------------------------------------------------------


def _code_spans(text: str, entities: list[dict]) -> list[str]:
    """Return the text covered by each `code` entity (UTF-16 offsets are
    safe here because the test strings are ASCII)."""
    return [
        text[e["offset"] : e["offset"] + e["length"]]
        for e in entities
        if e.get("type") == "code"
    ]


def _link_urls(entities: list[dict]) -> list[str]:
    return [e["url"] for e in entities if e.get("type") == "text_link"]


@pytest.mark.parametrize(
    "name",
    [
        "CLAUDE.md",
        "AGENTS.md",
        "README.md",
        "setup.sh",
        "main.py",
        "src/untether/telegram/render.py",
        "~/.claude/CLAUDE.md",
        "docs/how-to/troubleshooting.md",
        "NOTES.MD",
    ],
)
def test_render_markdown_bare_filename_becomes_code(name: str) -> None:
    text, entities = render_markdown(f"Update {name} now")

    assert text == f"Update {name} now"
    assert _code_spans(text, entities) == [name]
    assert _link_urls(entities) == []


def test_render_markdown_filename_at_sentence_end_excludes_period() -> None:
    text, entities = render_markdown("Read CLAUDE.md. Then AGENTS.md, then run.sh!")

    assert _code_spans(text, entities) == ["CLAUDE.md", "AGENTS.md", "run.sh"]
    assert _link_urls(entities) == []


@pytest.mark.parametrize(
    ("md", "expected"),
    [
        ("see render.py:86 for it", ["render.py:86"]),
        ("see src/a.py:12:4 now", ["src/a.py:12:4"]),
        ("Edit CLAUDE.md: add a rule", ["CLAUDE.md"]),
        ("run ./scripts/staging.sh install", ["./scripts/staging.sh"]),
        ("(CLAUDE.md) and 'setup.sh'", ["CLAUDE.md", "setup.sh"]),
    ],
)
def test_render_markdown_filename_edge_shapes(md: str, expected: list[str]) -> None:
    text, entities = render_markdown(md)

    assert text == md
    assert _code_spans(text, entities) == expected
    assert _link_urls(entities) == []


def test_render_markdown_filename_in_bold_is_code_not_link() -> None:
    text, entities = render_markdown("**CLAUDE.md** changed")

    assert text == "CLAUDE.md changed"
    assert _code_spans(text, entities) == ["CLAUDE.md"]
    assert _link_urls(entities) == []


def test_render_markdown_filename_already_in_code_span_not_double_wrapped() -> None:
    text, entities = render_markdown("see `CLAUDE.md` here")

    assert text == "see CLAUDE.md here"
    assert entities == [{"type": "code", "offset": 4, "length": 9}]


def test_render_markdown_filename_in_fenced_block_untouched() -> None:
    text, entities = render_markdown("```\ncat CLAUDE.md\n```")

    assert text == "cat CLAUDE.md"
    assert [e["type"] for e in entities] == ["code", "pre"]


def test_render_markdown_raw_url_ending_in_md_stays_link() -> None:
    text, entities = render_markdown("see https://example.com/docs/a.md for more")

    assert text == "see https://example.com/docs/a.md for more"
    assert _link_urls(entities) == ["https://example.com/docs/a.md"]
    assert _code_spans(text, entities) == []


def test_render_markdown_markdown_link_to_md_file_left_alone() -> None:
    text, entities = render_markdown(
        "[CLAUDE.md](https://github.com/o/r/blob/main/CLAUDE.md)"
    )

    assert text == "CLAUDE.md"
    assert _link_urls(entities) == ["https://github.com/o/r/blob/main/CLAUDE.md"]
    assert _code_spans(text, entities) == []


def test_render_markdown_www_host_with_md_tld_stays_link() -> None:
    """An explicit `www.` host is a deliberate web address, not a file."""
    _, entities = render_markdown("visit www.example.md today")

    assert _link_urls(entities) == ["http://www.example.md"]


def _entity_spans(text: str, entities: list[dict], kind: str) -> list[str]:
    return [
        text[e["offset"] : e["offset"] + e["length"]]
        for e in entities
        if e.get("type") == kind
    ]


@pytest.mark.parametrize(
    ("md", "text_out", "url", "kind"),
    [
        ("**https://x.org/a**: y", "https://x.org/a: y", "https://x.org/a", "bold"),
        ("**https://x.org/a**. y", "https://x.org/a. y", "https://x.org/a", "bold"),
        ("__https://x.org/a__; y", "https://x.org/a; y", "https://x.org/a", "bold"),
        ("_https://x.org/a_, y", "https://x.org/a, y", "https://x.org/a", "italic"),
        ("*https://x.org/a*) y", "https://x.org/a) y", "https://x.org/a", "italic"),
        (
            "See **https://www.iana.org/about**:",
            "See https://www.iana.org/about:",
            "https://www.iana.org/about",
            "bold",
        ),
        (
            "_https://x.org/a_b_c_, y",
            "https://x.org/a_b_c, y",
            "https://x.org/a_b_c",
            "italic",
        ),
        (
            "**https://x.org/a_b**: y",
            "https://x.org/a_b: y",
            "https://x.org/a_b",
            "bold",
        ),
    ],
)
def test_render_markdown_emphasis_wrapped_url_closes_outside_link(
    md: str, text_out: str, url: str, kind: str
) -> None:
    """#1152: the closing emphasis markers (and any punctuation after them)
    are not part of a bare URL that the markers wrap."""
    text, entities = render_markdown(md)

    assert text == text_out
    assert "*" not in text and "__" not in text
    assert _link_urls(entities) == [url]
    assert _entity_spans(text, entities, kind) == [url]
    assert _entity_spans(text, entities, "text_link") == [url]


def test_render_markdown_url_at_end_of_longer_emphasis_closes_outside_link() -> None:
    text, entities = render_markdown("**Source: https://x.org/a**: y")

    assert text == "Source: https://x.org/a: y"
    assert _link_urls(entities) == ["https://x.org/a"]
    assert _entity_spans(text, entities, "bold") == ["Source: https://x.org/a"]


def test_render_markdown_closed_emphasis_does_not_trim_later_url() -> None:
    """An emphasis that already closed before the URL leaves its `_` alone."""
    text, entities = render_markdown("__a__ https://x.org/wiki/Foo_, y")

    assert text == "a https://x.org/wiki/Foo_, y"
    assert _link_urls(entities) == ["https://x.org/wiki/Foo_"]


@pytest.mark.parametrize(
    ("md", "url"),
    [
        ("see https://x.org/a_b_c here", "https://x.org/a_b_c"),
        ("see https://x.org/a_b_c.", "https://x.org/a_b_c"),
        (
            "see https://x.org/snake_case_name/x_y now",
            "https://x.org/snake_case_name/x_y",
        ),
        ("see https://x.org/a*b now", "https://x.org/a*b"),
        (
            "see https://en.wikipedia.org/wiki/Foo_ now",
            "https://en.wikipedia.org/wiki/Foo_",
        ),
        ("see https://x.org/a.", "https://x.org/a"),
        ("see https://x.org/a, then go", "https://x.org/a"),
    ],
)
def test_render_markdown_bare_url_underscores_and_punctuation(
    md: str, url: str
) -> None:
    """#1152: a bare URL not wrapped in emphasis keeps its own `_` / `*`
    characters, and trailing sentence punctuation stays outside the link."""
    text, entities = render_markdown(md)

    assert text == md
    assert _link_urls(entities) == [url]
    assert _entity_spans(text, entities, "italic") == []
    assert _entity_spans(text, entities, "bold") == []


@pytest.mark.parametrize(
    "md",
    [
        "example.com is a domain",
        "docs.rs hosts crate docs",
        "foo.mdx and a.md5 and archive.md.bak",
    ],
)
def test_render_markdown_non_target_names_unchanged(md: str) -> None:
    text, entities = render_markdown(md)

    assert text == md
    assert _code_spans(text, entities) == []


# ---------------------------------------------------------------------------
# #797 — markdown pipe tables keep one row per line (commonmark has no table
# rule, so rows used to collapse into one run-on line of pipes)
# ---------------------------------------------------------------------------


def _bold_spans(text: str, entities: list[dict]) -> list[str]:
    return [
        text[e["offset"] : e["offset"] + e["length"]]
        for e in entities
        if e.get("type") == "bold"
    ]


def test_render_markdown_pipe_table_rows_stay_on_own_lines() -> None:
    """The issue's local repro."""
    text, entities = render_markdown(
        "Intro line.\n\n| A | B |\n|---|---|\n| 1 | 2 |\n| 3 | 4 |\n\nAfter."
    )

    assert text == "Intro line.\n\n| A | B |\n| 1 | 2 |\n| 3 | 4 |\n\nAfter."
    # The separator row carries no content; the header is bolded instead.
    assert _bold_spans(text, entities) == ["| A | B |"]


def test_render_markdown_pipe_table_live_example_research() -> None:
    """nsd-research msg 7736 (#797): a 3-column comparison table."""
    md = (
        "| What the report says | With Search Console + DataForSEO "
        "| DataForSEO only |\n"
        "|---|---|---|\n"
        "| Where you show up today | High: Google's own record "
        "| Directional: estimates |\n"
        "| Pages to build (demand with no page) | High | Medium: modelled |\n"
        "| Pages to improve (ranking but not well) | High: exact | Low: sampled |\n"
        "| Measuring results after changes | Possible | Not possible |"
    )
    text, _ = render_markdown(md)

    lines = text.split("\n")
    assert lines == [
        "| What the report says | With Search Console + DataForSEO | DataForSEO only |",
        "| Where you show up today | High: Google's own record "
        "| Directional: estimates |",
        "| Pages to build (demand with no page) | High | Medium: modelled |",
        "| Pages to improve (ranking but not well) | High: exact | Low: sampled |",
        "| Measuring results after changes | Possible | Not possible |",
    ]
    assert "---" not in text


def test_render_markdown_pipe_table_live_example_answers() -> None:
    """nsd-main msg 10234 (#797): 2 columns, underscores/parens in cells."""
    md = (
        "The four answers:\n\n"
        "| Answer | Meaning |\n"
        "|---|---|\n"
        "| Found them (VERIFIED_RELEVANT_PERSON) | A named person in a deciding role |\n"
        "| Role unclear (ROLE_UNRESOLVED) | Someone found, role not confirmed |\n"
        "| Looked, nobody listed (NOT_FOUND) | Searched, no one listed |\n"
        "| Never looked (NOT_CHECKED, now also NOT_RUN) | Not searched yet |\n\n"
        "Pick one."
    )
    text, entities = render_markdown(md)

    assert text == (
        "The four answers:\n\n"
        "| Answer | Meaning |\n"
        "| Found them (VERIFIED_RELEVANT_PERSON) | A named person in a deciding role |\n"
        "| Role unclear (ROLE_UNRESOLVED) | Someone found, role not confirmed |\n"
        "| Looked, nobody listed (NOT_FOUND) | Searched, no one listed |\n"
        "| Never looked (NOT_CHECKED, now also NOT_RUN) | Not searched yet |\n\n"
        "Pick one."
    )
    assert _bold_spans(text, entities) == ["| Answer | Meaning |"]


def test_render_markdown_pipe_table_inline_code_and_formatting_kept() -> None:
    md = "| Cmd | Effect |\n|:--|--:|\n| `a|b` | **bold** and CLAUDE.md |\n| `x` | y |"
    text, entities = render_markdown(md)

    assert text.split("\n") == [
        "| Cmd | Effect |",
        "| a|b | bold and CLAUDE.md |",
        "| x | y |",
    ]
    assert _code_spans(text, entities) == ["a|b", "CLAUDE.md", "x"]
    assert "bold" in _bold_spans(text, entities)


def test_render_markdown_pipe_table_header_already_bold_not_double_wrapped() -> None:
    text, entities = render_markdown("| **A** | B |\n|---|---|\n| 1 | 2 |")

    assert text == "| A | B |\n| 1 | 2 |"
    assert _bold_spans(text, entities) == ["A"]


def test_render_markdown_pipe_table_br_in_cell_stays_space() -> None:
    """#786 kept: a `<br>` in a cell is a space so the row isn't split."""
    text, _ = render_markdown("| a<br>b | c |\n|---|---|\n| d<br/>e | f |")

    assert text == "| a b | c |\n| d e | f |"


def test_render_markdown_pipe_table_directly_after_paragraph() -> None:
    """No blank line: commonmark folds the table into the paragraph."""
    text, _ = render_markdown(
        "Here is the comparison:\n| A | B |\n|---|---|\n| 1 | 2 |\nThat's it."
    )

    assert text == "Here is the comparison:\n| A | B |\n| 1 | 2 |\nThat's it."


def test_render_markdown_br_before_table_in_same_paragraph_single_break() -> None:
    text, _ = render_markdown("Intro<br>\n| A | B |\n|---|---|\n| 1 | 2 |")

    assert text == "Intro\n| A | B |\n| 1 | 2 |"


def test_render_markdown_pipe_table_without_outer_pipes() -> None:
    text, _ = render_markdown("A | B\n--- | ---\n1 | 2\n3 | 4")

    assert text == "A | B\n1 | 2\n3 | 4"


@pytest.mark.parametrize(
    "md",
    [
        # A pipe in prose: no delimiter row, so not a table.
        "Use a | b to pipe\nand then stop.",
        # A lone pipe-led line.
        "| not a table\nnext line",
        # Pipe-led rows with no delimiter row stay as they always were.
        "| a | b |\n| c | d |",
    ],
)
def test_render_markdown_pipe_lines_without_delimiter_not_a_table(md: str) -> None:
    text, entities = render_markdown(md)

    # #870: short lines keep their breaks; still never a table (no bold).
    assert text == md
    assert _bold_spans(text, entities) == []


def test_render_markdown_pipe_table_in_fenced_block_untouched() -> None:
    md = "```\n| A | B |\n|---|---|\n| 1 | 2 |\n```"
    text, entities = render_markdown(md)

    assert text == "| A | B |\n|---|---|\n| 1 | 2 |"
    assert _bold_spans(text, entities) == []


def test_render_markdown_pipe_table_html_stays_escaped() -> None:
    """#713 posture: only `<br>` is normalised, even inside a table."""
    text, _ = render_markdown("| <b>x</b> | <svg onload=1> |\n|---|---|\n| 1 | 2 |")

    assert text.split("\n")[0] == "| <b>x</b> | <svg onload=1> |"


def test_split_markdown_body_keeps_small_table_in_one_chunk() -> None:
    table = "| A | B |\n|---|---|\n" + "".join(f"| r{i} | v{i} |\n" for i in range(5))
    body = ("x" * 60) + "\n\n" + table + "\nafter"

    chunks = split_markdown_body(body, max_chars=len(table) + 10)

    assert any(table.rstrip("\n") in chunk for chunk in chunks)


def test_split_markdown_body_repeats_table_header_when_table_is_split() -> None:
    header = "| Key | Value |\n|---|---|\n"
    rows = "".join(f"| row{i:02d} | value{i:02d} |\n" for i in range(20))
    chunks = split_markdown_body(header + rows, max_chars=120)

    assert len(chunks) > 1
    for chunk in chunks:
        assert chunk.startswith(header)
    # No row lost or duplicated across chunks.
    seen = [line for chunk in chunks for line in chunk.splitlines() if "row" in line]
    assert seen == rows.splitlines()
    # And each chunk renders as a table.
    for chunk in chunks:
        text, _ = render_markdown(chunk)
        assert "---" not in text
        assert all(line.startswith("|") for line in text.split("\n"))


def test_split_markdown_body_table_in_fence_not_given_header() -> None:
    body = "```\n| A | B |\n|---|---|\n" + "| x | y |\n" * 20 + "```"

    chunks = split_markdown_body(body, max_chars=80)

    assert len(chunks) > 1
    # Continuations reopen the fence but never gain a repeated table header.
    assert sum(chunk.count("| A | B |") for chunk in chunks) == 1


# ---------------------------------------------------------------------------
# #870 — softbreaks: keep author line structure, reflow wrapped prose
# ---------------------------------------------------------------------------
#
# The digest fixtures below are SYNTHETIC: invented, generic content shaped
# like the cron-digest finals described in #870 (short label lines without
# blank lines, ``Key: value`` lines, indented continuation lines, emoji-led
# status lines, lists next to plain lines, and hard-wrapped prose). No real
# user or cron output was copied.

_NB = "\u00a0"

_DIGEST_PROSE = (
    "The import job failed twice overnight because the upstream feed returned "
    "partial data, so the retry window was extended and the job will run again "
    "at the next scheduled slot without any manual intervention from the team "
    "on call this week."
)
SYNTH_NIGHTLY_DIGEST = "\n".join(
    [
        "🗂️ Nightly maintenance digest",
        "Run: 2026-01-15 02:00 UTC",
        "Host: build-01",
        "✅ Backups: 3 of 3 completed",
        "⚠️ Disk: /var at 81% (threshold 85%)",
        "  #101 rotate old log archives",
        "  #102 prune unused container images",
        "🐛 Open bugs (4)",
        "  #2041 login form loses focus on resize",
        "  #2047 export button stays disabled after a refresh",
        textwrap.fill(_DIGEST_PROSE, 74),
        "Next: review the queue depth tomorrow morning",
    ]
)
_STATUS_PROSE = (
    "The queue backlog grew after the deploy changed the batch size, and the "
    "workers have not caught up since then; scaling them out should clear the "
    "backlog within a day without affecting the other services that share the "
    "cluster."
)
SYNTH_SERVICE_STATUS = "\n".join(
    [
        "Service status, weekly summary",
        "Web frontend: healthy (p95 210 ms)",
        "Queue: degraded",
        "    backlog 1,240 jobs",
        "    oldest job 14 min",
        "Database: healthy",
        "🔁 Retries: 12 in the last 24h",
        "→ scale the queue workers from 2 to 4",
        "1. confirm the batch size change",
        "2. watch the backlog for an hour",
        "",
        textwrap.fill(_STATUS_PROSE, 72),
    ]
)
_CHECKLIST_PROSE = (
    "Notes: the migration adds a nullable column and backfills it in batches "
    "of five thousand rows, so it is safe to run during business hours and can "
    "be paused at any point by stopping the worker that drives the backfill loop."
)
SYNTH_RELEASE_CHECKLIST = "\n".join(
    [
        "Release checklist for v2.4.0",
        "[x] changelog updated",
        "[x] version bumped",
        "[ ] tag pushed",
        "(a) staging smoke test passed",
        "(b) production smoke test pending",
        "**Owner:** release team",
        "**Window**: Thursday 10:00 to 12:00",
        textwrap.fill(_CHECKLIST_PROSE, 76),
    ]
)


def test_870_softbreak_digest_keeps_lines() -> None:
    md = "🗂️ Action queue\n🐛 Bugs (47)\n  #3210 a\n  #3239 b\n🧪 Tests (3)\n  #1 one"
    text, _ = render_markdown(md)
    assert text.split("\n") == [
        "🗂️ Action queue",
        "🐛 Bugs (47)",
        f"{_NB * 2}#3210 a",
        f"{_NB * 2}#3239 b",
        "🧪 Tests (3)",
        f"{_NB * 2}#1 one",
    ]


def test_870_synthetic_nightly_digest() -> None:
    text, _ = render_markdown(SYNTH_NIGHTLY_DIGEST)
    assert text.split("\n") == [
        "🗂️ Nightly maintenance digest",
        "Run: 2026-01-15 02:00 UTC",
        "Host: build-01",
        "✅ Backups: 3 of 3 completed",
        "⚠️ Disk: /var at 81% (threshold 85%)",
        f"{_NB * 2}#101 rotate old log archives",
        f"{_NB * 2}#102 prune unused container images",
        "🐛 Open bugs (4)",
        f"{_NB * 2}#2041 login form loses focus on resize",
        f"{_NB * 2}#2047 export button stays disabled after a refresh",
        _DIGEST_PROSE,  # the hard-wrapped paragraph flows, not ragged
        "Next: review the queue depth tomorrow morning",
    ]


def test_870_synthetic_service_status() -> None:
    text, _ = render_markdown(SYNTH_SERVICE_STATUS)
    assert text.split("\n") == [
        "Service status, weekly summary",
        "Web frontend: healthy (p95 210 ms)",
        "Queue: degraded",
        f"{_NB * 4}backlog 1,240 jobs",
        f"{_NB * 4}oldest job 14 min",
        "Database: healthy",
        "🔁 Retries: 12 in the last 24h",
        "→ scale the queue workers from 2 to 4",
        "",  # "1." interrupts the paragraph and starts a real list
        "1. confirm the batch size change",
        "2. watch the backlog for an hour",
        "",
        _STATUS_PROSE,
    ]


def test_870_synthetic_release_checklist() -> None:
    text, entities = render_markdown(SYNTH_RELEASE_CHECKLIST)
    assert text.split("\n") == [
        "Release checklist for v2.4.0",
        "[x] changelog updated",
        "[x] version bumped",
        "[ ] tag pushed",
        "(a) staging smoke test passed",
        "(b) production smoke test pending",
        "Owner: release team",
        "Window: Thursday 10:00 to 12:00",
        _CHECKLIST_PROSE,
    ]
    assert _bold_spans(text, entities) == ["Owner:", "Window"]


def test_870_softbreak_key_value_block() -> None:
    text, _ = render_markdown("Status: green\nVersion: rc16\nNext: rc17")
    assert text == "Status: green\nVersion: rc16\nNext: rc17"


def test_870_softbreak_short_lines_keep_breaks() -> None:
    text, _ = render_markdown("src/a.py\nsrc/b/c.py\ndocs/x.md")
    assert text == "src/a.py\nsrc/b/c.py\ndocs/x.md"
    text, _ = render_markdown("Done.\nTests pass.\nPR opened.")
    assert text == "Done.\nTests pass.\nPR opened."


def test_870_softbreak_unmarked_long_items_case_rule() -> None:
    lines = [
        "Fixed the import order in main and all tests pass now everywhere",
        "Updated the changelog with the new release notes for the team today",
        "Bumped the version to the next release candidate for the next cycle",
        "Opened a pull request against the dev branch for review by the team",
    ]
    text, _ = render_markdown("\n".join(lines))
    assert text.split("\n") == lines


_TCP_PROSE = (
    "The network stack retransmits lost segments after a timeout expires, and "
    "the congestion window shrinks so that the sender backs off politely instead "
    "of flooding an already busy link with even more packets than it can carry, "
    "which keeps the whole path stable for every other flow that shares it, and "
    "once acknowledgements start arriving again the window grows slowly back "
    "towards its previous size until the next loss event or timeout occurs."
)


@pytest.mark.parametrize("width", [60, 72, 80, 100])
def test_870_softbreak_greedy_wrapped_prose_reflows(width: int) -> None:
    wrapped = textwrap.fill(_TCP_PROSE, width)
    assert "\n" in wrapped
    text, _ = render_markdown(wrapped)
    assert text == _TCP_PROSE


def test_870_wrapped_prose_capital_after_punctuation_reflows() -> None:
    prose = (
        "This sentence is long enough to be wrapped by an editor at the margin. "
        "The next sentence starts with a capital letter after a full stop and "
        "keeps going for a while longer."
    )
    text, _ = render_markdown(textwrap.fill(prose, 60))
    assert text == prose


def test_870_wrapped_prose_with_long_url_reflows() -> None:
    url = "https://example.com/a/very/long/path/that/no/wrapper/can/split/index.html"
    prose = (
        "The network stack retransmits lost segments after a timeout expires and "
        "the congestion window shrinks so that the sender backs off politely, see "
        f"{url} for the details of how the algorithm decides when to slow down "
        "and when to speed up again after the loss."
    )
    wrapped = textwrap.fill(prose, 72, break_long_words=False)
    assert any(len(line) > 72 for line in wrapped.split("\n"))
    text, _ = render_markdown(wrapped)
    assert "\n" not in text


def test_870_known_false_break_proper_noun_after_open_clause() -> None:
    # Accepted cost of rule (e) (#870 D1): a wrap that lands between an
    # unpunctuated clause and a capitalised proper noun keeps its break.
    prose = (
        "The pipeline runs on every push to the main branch, which means GitHub "
        "Actions has to start a fresh runner each time and download the cached "
        "dependencies before the tests begin."
    )
    wrapped = textwrap.fill(prose, 72)
    assert wrapped.split("\n")[1].startswith("Actions")
    text, _ = render_markdown(wrapped)
    assert text.count("\n") == 1
    assert text.split("\n")[1].startswith("Actions")


def test_870_softbreak_indent_nbsp_capped() -> None:
    text, _ = render_markdown("a\n" + " " * 12 + "deep")
    assert text == f"a\n{_NB * 8}deep"


def test_870_ordered_item_four_space_continuation_reflows() -> None:
    md = (
        "1. item with a fairly long first line that goes on and on for a while\n"
        "    continuation of the same item that is also long enough to matter"
    )
    text, _ = render_markdown(md)
    assert "\n" not in text
    assert _NB not in text


def test_870_softbreak_in_list_item_and_blockquote() -> None:
    text, _ = render_markdown("- item one\n  short\n  lines")
    assert text.count("\n") == 2
    text, entities = render_markdown("> a\n> b")
    assert text == "a\nb"
    assert [e["type"] for e in entities] == ["blockquote"]


def test_870_softbreak_inside_link_text_stays_space() -> None:
    text, entities = render_markdown(
        "See [the docs\nfor details](https://example.com) now."
    )
    assert text == "See the docs for details now."
    assert [e["type"] for e in entities] == ["text_link"]


def test_870_softbreak_inside_code_span_untouched() -> None:
    text, entities = render_markdown("`a\nb` c")
    assert text == "a b c"
    assert entities == [{"type": "code", "offset": 0, "length": 3}]


def test_870_softbreak_fenced_block_untouched() -> None:
    body = "x " * 60 + "\n" + "y " * 60
    text, entities = render_markdown(f"```\n{body}\n```")
    assert text.rstrip("\n").split("\n")[0] == ("x " * 60)
    assert {e["type"] for e in entities} == {"code", "pre"}


def test_870_pipe_table_after_paragraph_unchanged() -> None:
    text, _ = render_markdown("Intro\n| A | B |\n|---|---|\n| 1 | 2 |")
    assert text == "Intro\n| A | B |\n| 1 | 2 |"


def test_870_br_then_newline_single_break() -> None:
    text, _ = render_markdown("line<br>\nnext")
    assert text == "line\nnext"


def test_870_entity_offsets_after_nbsp_indent() -> None:
    text, entities = render_markdown("🐛 bugs\n  **#1** bold item")
    assert text == f"🐛 bugs\n{_NB * 2}#1 bold item"
    bold = [e for e in entities if e["type"] == "bold"]
    assert len(bold) == 1
    prefix = text[: text.index("#1")]
    assert bold[0]["offset"] == len(prefix.encode("utf-16-le")) // 2
    assert bold[0]["length"] == 2


def test_870_prepare_telegram_multiline_header_keeps_lines() -> None:
    from untether.markdown import MarkdownParts
    from untether.telegram.render import prepare_telegram

    text, _ = prepare_telegram(MarkdownParts(header="a\nb"))
    assert text == "a\nb"


def test_870_progress_multiline_note_title() -> None:
    text, _ = render_markdown("Permission Request [Bash]\n$ rm -rf /tmp/x")
    assert text == "Permission Request [Bash]\n$ rm -rf /tmp/x"


def test_870_code_span_crossing_lines_fallback() -> None:
    text, entities = render_markdown("🐛 one `x\ny` two\n🧪 three")
    assert text == "🐛 one x y two\n🧪 three"
    assert [e["type"] for e in entities] == ["code"]


# ── #886: ordered lists keep their own start number ─────────────────────────


def _utf16_slice(text: str, offset: int, length: int) -> str:
    raw = text.encode("utf-16-le")
    return raw[offset * 2 : (offset + length) * 2].decode("utf-16-le")


def test_886_ordered_list_keeps_start_number() -> None:
    text, _ = render_markdown("42. (first)\n43. second")
    assert text == "42. (first)\n43. second"


def test_886_default_start_unchanged() -> None:
    assert render_markdown("1. a\n2. b")[0] == "1. a\n2. b"
    assert render_markdown("0. zero\n1. one")[0] == "0. zero\n1. one"


def test_886_nested_lists_number_independently() -> None:
    text, _ = render_markdown("7. outer\n   3. inner a\n   4. inner b\n8. next")
    assert text == "7. outer\n\xa03. inner a\n\xa04. inner b\n8. next"
    text, _ = render_markdown("5. outer\n   - bullet\n6. next")
    assert text.splitlines()[0] == "5. outer"
    assert text.splitlines()[-1] == "6. next"


def test_886_entity_offsets_follow_the_real_numbers() -> None:
    text, entities = render_markdown("99. plain\n100. **bold** and `code`")
    assert text == "99. plain\n100. bold and code"
    spans = {e["type"]: _utf16_slice(text, e["offset"], e["length"]) for e in entities}
    assert spans == {"bold": "bold", "code": "code"}


def test_886_continuation_chunk_keeps_numbering() -> None:
    from untether.telegram.render import MarkdownParts, prepare_telegram_multi

    body = "\n".join(f"{n}. item number {n} " + "x" * 40 for n in range(1, 21))
    payloads = prepare_telegram_multi(
        MarkdownParts(header="h", body=body), max_body_chars=400
    )
    assert len(payloads) > 1
    numbers = [
        int(line.split(".", 1)[0])
        for text, _ in payloads
        for line in text.splitlines()
        if re.match(r"^\d+\. item", line)
    ]
    assert numbers == list(range(1, 21))


# ── #1094: loose list items keep their text on the marker's line ────────────


def test_1094_loose_ordered_list_with_code_block() -> None:
    md = "1. First step:\n\n   ```bash\n   ls -la\n   ```\n\n2. Second step\n"
    text, entities = render_markdown(md)
    assert text == "1. First step:\n\n\xa0ls -la\n\n2. Second step"
    pre = [e for e in entities if e["type"] == "pre"]
    assert len(pre) == 1
    assert pre[0]["language"] == "bash"
    assert "ls -la" in _utf16_slice(text, pre[0]["offset"], pre[0]["length"])


def test_1094_loose_bullet_list() -> None:
    assert render_markdown("- alpha\n\n- beta\n\n- gamma")[0] == (
        "- alpha\n- beta\n- gamma"
    )


def test_1094_loose_ordered_list_keeps_start_number() -> None:
    assert render_markdown("3. three\n\n4. four")[0] == "3. three\n4. four"


def test_1094_loose_item_with_nested_paragraph() -> None:
    text, _ = render_markdown("- first\n\n  more about first\n\n- second")
    assert text == "- first\n\n\xa0more about first\n\n- second"


def test_1094_loose_nested_list() -> None:
    text, _ = render_markdown("1. outer\n\n   - inner a\n\n   - inner b\n\n2. next")
    assert text == "1. outer\n\xa0- inner a\n\xa0- inner b\n2. next"


def test_1094_loose_item_formatting_entities() -> None:
    text, entities = render_markdown("- **bold** lead\n\n- `code` lead")
    assert text == "- bold lead\n- code lead"
    spans = {e["type"]: _utf16_slice(text, e["offset"], e["length"]) for e in entities}
    assert spans == {"bold": "bold", "code": "code"}


def test_1094_tight_lists_unchanged() -> None:
    assert render_markdown("- a\n- b")[0] == "- a\n- b"
    assert render_markdown("1. a\n2. b")[0] == "1. a\n2. b"
    assert render_markdown("before\n\n- a\n- b\n\nafter")[0] == (
        "before\n\n- a\n- b\n\nafter"
    )


@pytest.mark.parametrize(
    ("md", "expected"),
    [
        ("**bold** and `code`", "bold and code"),
        (
            "snake_case_name and my_file_v2.py; 5 * 3",
            "snake_case_name and my_file_v2.py; 5 * 3",
        ),
        # a linkified bare URL / domain isn't repeated…
        (
            "see example.com or https://e.com/a_b",
            "see example.com or https://e.com/a_b",
        ),
        # …but a link's URL follows its text (UTF-16 offsets past an emoji)
        ("🎉 [the PR](https://e.com/p/7) is up", "🎉 the PR (https://e.com/p/7) is up"),
        (
            "[a](https://a.com) [b](https://b.com)",
            "a (https://a.com) b (https://b.com)",
        ),
    ],
)
def test_markdown_to_plain(md: str, expected: str) -> None:
    """#891: what the rendered markdown reads, for a plain-text surface."""
    from untether.telegram.render import markdown_to_plain

    assert markdown_to_plain(md) == expected


# ── #1249: an open fence must not swallow the footer ───────────────────────

_FENCE_FOOTER = "\N{LABEL} dir: x | workspace  \n  \n↩️ `agy --conversation abc`"

# Verbatim fence-bearing segment of dev msg 165337 (agy quoting a README in a
# same-length ```markdown fence; the README's own closer ends the outer fence).
_AGY_README_ANSWER = (
    "### Contents of [README.md](file:///tmp/README.md#L1-L9)\n\n"
    "```markdown\n# Hello\n\nA tiny Python project used to try out Antigravity "
    "from Telegram.\n\nRun it with:\n\n```sh\npython hello.py\n```\n```\n\n"
    "## Summary\n### Completed\n- Listed the files.\n\n### Next Steps\n- None."
)


def _footer_ok(text: str, entities: list[dict]) -> bool:
    raw = text.encode("utf-16-le")
    end = len(raw) // 2
    pre_to_end = any(
        e["type"] == "pre" and e["offset"] + e["length"] >= end for e in entities
    )
    codes = [
        raw[2 * e["offset"] : 2 * (e["offset"] + e["length"])].decode("utf-16-le")
        for e in entities
        if e["type"] == "code"
    ]
    return not pre_to_end and "agy --conversation abc" in codes


def _parts(body: str):
    from untether.telegram.render import MarkdownParts

    return MarkdownParts(header="done", body=body, footer=_FENCE_FOOTER)


def _unpatched(body: str):
    """What the renderer produced before #1249 for a body it leaves alone."""
    from untether.markdown import assemble_markdown_parts

    return render_markdown(assemble_markdown_parts(_parts(body)))


def test_1249_agy_readme_quote_closes_before_footer() -> None:
    from untether.telegram.render import prepare_telegram, prepare_telegram_multi

    assert not _footer_ok(*_unpatched(_AGY_README_ANSWER))  # the bug
    assert _footer_ok(*prepare_telegram(_parts(_AGY_README_ANSWER)))
    assert _footer_ok(*prepare_telegram_multi(_parts(_AGY_README_ANSWER))[-1])


@pytest.mark.parametrize(
    "body",
    [
        "```\ncode\n```sh\nmore\n```",  # (a) an info-string line is not a closer
        "```markdown\n# Hi\n```sh\nx\n```",  # (b) inner ```sh, then the closer
        "text\n\n    ```\n    not a fence",  # (c) 4-space indent is indented code
        "ok\n\n```\na\n```\n",  # already closed
        "- item\n\n  ```py\n  x = 1\n  ```",  # list item, closed
        "> ```sh\n> echo",  # blockquote, unclosed (the quote ends the fence)
        "1. a\n\n    ```bash\n    echo\n    ```",  # 4-space fence in a list item
    ],
)
def test_1249_balanced_fences_render_unchanged(body: str) -> None:
    from untether.telegram.render import prepare_telegram, prepare_telegram_multi

    before = _unpatched(body)
    assert _footer_ok(*before)
    assert prepare_telegram(_parts(body)) == before
    assert prepare_telegram_multi(_parts(body)) == [before]


def test_1249_unclosed_list_item_fence_keeps_footer() -> None:
    from untether.telegram.render import prepare_telegram

    # The item's end closes it (#1271).
    assert _footer_ok(*prepare_telegram(_parts("- item\n\n  ```py\n  x = 1")))


@pytest.mark.parametrize(
    "body",
    [
        "1. Run this:\n   ```sh\n   make test",  # the issue's example
        "1. Run this:\n   ```sh\n   make test\nDone.",  # the item ends first
        "- a\n  ```\n  x\nok",
        "> Run this:\n> ```sh\n> make test",
        "> 1. x\n>    ```sh\n>    make",
        "1. a\n   - b\n     ~~~\n     make",
        "1. a\n   ```sh\n   make\n   ```",  # closed nested fence
        "> ```sh\n> make\n> ```\n\nDone.",  # closed in a blockquote
    ],
)
def test_1271_fence_in_a_container_is_left_alone(body: str) -> None:
    from untether.telegram.render import (
        _close_open_fence,
        prepare_telegram,
        prepare_telegram_multi,
    )

    # The container's end closes the fence; a closer added after it would
    # open a new top-level fence and take the footer in.
    assert _close_open_fence(body) == body
    assert _footer_ok(*prepare_telegram(_parts(body)))
    assert _footer_ok(*prepare_telegram_multi(_parts(body))[-1])


def test_1271_top_level_fence_after_a_container_is_closed() -> None:
    from untether.telegram.render import _close_open_fence, prepare_telegram

    body = "> ```\n> x\n```\nDone"  # the quote ends; ``` opens at top level
    assert _close_open_fence(body) == body + "\n```\n"
    assert _footer_ok(*prepare_telegram(_parts(body)))


def test_1249_plain_open_fence_closed_split_and_trim() -> None:
    from untether.telegram.render import (
        MAX_BODY_CHARS,
        prepare_telegram,
        prepare_telegram_multi,
    )

    body = "intro\n\n" + "para " * 60 + "\n\n```sh\n" + "npm i pkg\n" * 40
    payloads = prepare_telegram_multi(_parts(body), max_body_chars=150)
    assert len(payloads) >= 3
    assert _footer_ok(*payloads[-1])

    # trim mode: the cut lands inside the fence
    long_body = "```py\n" + "x = 1\n" * (MAX_BODY_CHARS // 4) + "```\n"
    assert _footer_ok(*prepare_telegram(_parts(long_body)))
    assert _footer_ok(*prepare_telegram(_parts("x\n\n```sh\nnpm i")))


def test_1249_tilde_fence_closed_with_tildes() -> None:
    from untether.telegram.render import _close_open_fence, prepare_telegram

    assert _close_open_fence("~~~~\na\n```\nb") == "~~~~\na\n```\nb\n~~~~\n"
    assert _footer_ok(*prepare_telegram(_parts("~~~~\na\n```\nb")))


def _mdit_fence_open(body: str) -> bool:
    from untether.telegram.render import _MD_RENDERER

    tokens = _MD_RENDERER.parse(body + "\n\nZQX")
    return any(t.type == "fence" and "ZQX" in t.content for t in tokens)


@pytest.mark.parametrize(
    "body",
    [
        "```\na",
        "```\na\n```",
        "```sh\na\n```sh",
        "````\na\n```",
        "````\na\n`````",
        "```\na\n````",
        "~~~\na\n```",
        "~~~\na\n~~~",
        "~~~~ x`y\na",
        "```foo`bar\na",
        "   ```\na\n   ```",
        "    ```\na",
        "```\na\n    ```",
        "\t```\na",
        "```\na\n``` ",
        "```\na\n```\t",
        "```\na\n``` x",
        "  ~~~\na\n ~~~~",
        "```markdown\n# Hi\n```sh\nx\n```\n```",
        "```\n```\n```",
        "``\na",
    ],
)
def test_1249_fence_scanner_matches_markdown_it(body: str) -> None:
    from untether.telegram.render import _scan_fence_state

    assert (_scan_fence_state(body, None) is not None) == _mdit_fence_open(body)


def test_1249_split_list_item_four_space_fence_not_reopened() -> None:
    body = (
        "1. Install:\n\n    ```bash\n" + "    echo line\n" * 300 + "    ```\n\n2. Done."
    )

    chunks = split_markdown_body(body, 1000)

    assert len(chunks) > 1
    assert sum(c.count("```bash") for c in chunks) == 1


@pytest.mark.parametrize(
    ("marker", "label"),
    [
        ("NOTE", "ℹ️ Note"),
        ("TIP", "💡 Tip"),
        ("IMPORTANT", "❗ Important"),
        ("WARNING", "⚠️ Warning"),
        ("CAUTION", "🛑 Caution"),
        ("note", "ℹ️ Note"),
    ],
)
def test_1692_github_alert_marker_becomes_a_bold_label(marker: str, label: str) -> None:
    text, entities = render_markdown(f"> [!{marker}]\n> Keep the backup.")

    assert text == f"{label}\nKeep the backup."
    assert {
        "type": "blockquote",
        "offset": 0,
        "length": len(text.encode("utf-16-le")) // 2,
    } in entities
    bold = [e for e in entities if e["type"] == "bold"]
    assert bold == [
        {"type": "bold", "offset": 0, "length": len(label.encode("utf-16-le")) // 2}
    ]


def test_1692_alert_marker_with_text_on_its_line() -> None:
    text, _ = render_markdown("> [!IMPORTANT] Back up first.")

    assert text == "❗ Important\nBack up first."


@pytest.mark.parametrize(
    "body",
    [
        "```\n> [!NOTE]\n```",  # code block: left as written
        "[!NOTE] not in a quote",
        "> quote first\n> [!NOTE]",  # GitHub only reads the quote's first line
        "> [!UNKNOWN]\n> text",
    ],
)
def test_1692_non_alerts_left_alone(body: str) -> None:
    text, _ = render_markdown(body)

    assert "[!" in text


@pytest.mark.parametrize(
    ("md", "text", "bold"),
    [
        (
            "Made pkg/__init__.py and tests/__main__.py.",
            "Made pkg/__init__.py and tests/__main__.py.",
            [],
        ),
        ("**pkg/__init__.py** done", "pkg/__init__.py done", ["pkg/__init__.py"]),
        ("[__init__.py](https://x.org/a)", "__init__.py", []),
        ("__my_file__.txt", "__my_file__.txt", []),
        ("`__init__.py`", "__init__.py", []),
        ("src/__tests__/app.test.js", "src/__tests__/app.test.js", []),
        ("The __pycache__/ folder", "The __pycache__/ folder", []),
        # still bold
        ("__Done__. Next", "Done. Next", ["Done"]),
        ("__Yes__/__No__", "Yes/No", ["Yes", "No"]),
    ],
)
def test_dunder_file_names_keep_their_underscores_1831(
    md: str, text: str, bold: list[str]
) -> None:
    rendered, entities = render_markdown(md)
    assert rendered == text
    assert [
        rendered[e["offset"] : e["offset"] + e["length"]]
        for e in entities
        if e["type"] == "bold"
    ] == bold
