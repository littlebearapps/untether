# Claude Code: which model a resumed session uses (#1445)

Date: 2026-11-29 · Claude Code 2.1.332 (native binary, ~/.local/share/claude/versions/2.1.332) · Untether dev d7d811c4 (0.36.2rc7)

## Question

After `/model clear`, does a resumed Claude session (`--resume <id>`, no `--model`) keep its old model, or go back
to the default? And should Untether fix this in code, or only explain it?

## Evidence

1. **Official docs** (code.claude.com/docs/en/model-config, section "Which model a resumed session uses", fetched
   2026-11-29): "A session you resume with claude --resume or --continue keeps the model it was saved on". The
   exceptions (retired or excluded model, mistyped ID and similar) fall back to the normal priority order.
2. **`claude --help` (2.1.332)**: `--model <model>  Model for the current session`. It says nothing about resume.
   No CHANGELOG ships with the native binary.
3. **Empirical test, 2026-11-29, /tmp/r1445, 2.1.332**:
   - `claude -p --model haiku "say hi" --output-format stream-json --verbose` gave init `model=claude-haiku-5-5`,
     session 45e17a14-….
   - `claude -p --resume 45e17a14-… "say hi" …` with no `--model` gave init `model=claude-haiku-5-5`, and
     `modelUsage` was haiku only. Nothing else sets a model here (no `model` in ~/.claude/settings.json and
     `ANTHROPIC_MODEL` unset), so the session kept the model it was saved with.
4. **Untether code**:
   - `src/untether/runners/claude.py:10585` (`_build_args`): `--resume=<id>` (around line 10633), then
     `--model=` only if `self.model` or `run_options.model` is set (10643–10648). With no override and no
     `[engines.claude] model`, a resumed run gets no `--model`. That matches the issue.
   - `src/untether/telegram/commands/model.py:255-327` (`/model clear`): clears the override, then
     `_remaining_model()` (around line 45) and `_after_clear_line()` (line 82). If no model remains, the reply already
     says: "Untether no longer chooses a model for `claude`, and a resumed session may stay on the model it was
     using. Run `/new` to start a fresh session on the engine's default." (lines 94-98, #998, shipped in 0.36.1).
     If a configured model remains, it adds `_NEW_SESSION_HINT` (line 79, #1155).
   - The Codex wording is in `src/untether/error_hints.py:549`: "`/model clear` to use Codex's default (then `/new`
     if this …". `/model set` and `/model clear` share `_NEW_SESSION_HINT` for every engine.
   - Test: `tests/test_telegram_bridge.py:2790` asserts the "resumed session may stay" line.
   - Neither ~/.untether-dev nor ~/.untether config sets a Claude model. So the rc7 run took the no-model branch,
     which already prints the `/new` hint.

## Conclusion

The behaviour is native and documented: Claude Code keeps a resumed session's saved model. #1445 is not a bug. The
`/model clear` reply already tells the user to run `/new` (since 0.36.1, #998).

A code fix (pass a default `--model` on resume) would go against native-first. Untether does not know the account's
default model, which depends on the plan or settings. It would also override documented engine behaviour.

Optional wording tidy-up (trivial):
- `model.py:94-98`: now that the docs confirm it, "may stay" can become "a resumed session stays".
- The comment at `model.py:76-78` names only Pi. Add Claude Code (docs: model-config, "Which model a resumed
  session uses").
- Then close #1445 as by-design.
