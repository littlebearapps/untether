#!/bin/bash
# release-guard-mcp.sh — PreToolUse hook for GitHub MCP write tools
# Allows merge_pull_request only for dev-targeting PRs; release merges to
# master go through `gh pr merge` so release-guard.sh can check CI and ask.
# Blocks push_files/create_or_update_file/delete_file targeting master/main, and
# update_pull_request changing a PR's base to anything but dev.
# Feature branches are allowed.
# DO NOT MODIFY — protected by release-guard-protect.sh

set -euo pipefail
# Fail closed: an internal error exits 2, which blocks the call (exit 1 would let it through).
trap 'echo "release-guard-mcp.sh: internal error at line $LINENO — blocked to be safe" >&2; exit 2' ERR

INPUT=$(cat)

# Helper: emit the current Claude Code PreToolUse deny shape (2026+).
# Legacy {"decision":"block",...} is silently ignored, so we use the
# hookSpecificOutput / permissionDecision schema. See:
# https://code.claude.com/docs/en/hooks
deny() {
  local reason="$1"
  jq -n --arg r "$reason" '{
    hookSpecificOutput: {
      hookEventName: "PreToolUse",
      permissionDecision: "deny",
      permissionDecisionReason: $r
    }
  }'
  exit 0
}

# ── Composio — reaches GitHub with Nathan's login, past every gh check ──
# Its tools take a tool slug, an endpoint or a shell command. Every string in the
# input is read decoded (JSON held inside a string too), so no field name matters.

TOOL_NAME=$(echo "$INPUT" | jq -r '.tool_name // ""' 2>/dev/null)
if [[ "$TOOL_NAME" == *__COMPOSIO_* ]]; then
  TEXTS='def texts: .. | strings | ., (fromjson? | select(type == "object" or type == "array") | texts); .tool_input // {} | texts'
  # \x1f keeps the strings apart, so `git` in one never meets `push` in the next.
  C_TEXT=$(jq -rj "$TEXTS"' | . + "\u001f"' <<< "$INPUT")
  # Slugs and endpoints are single words; a search query or an email body isn't.
  C_WORDS=$(jq -r "$TEXTS"' | select(test("^\\s*\\S+\\s*$"))' <<< "$INPUT")
  C_TOOLS="$TOOL_NAME $C_WORDS"  # a batch can call the proxy or the remote shell
  C_TOOLS=${C_TOOLS^^}
  SLUG_RE='github_(?!get_|list_|search_)\w*(merge|release|ref(erence)?s?|tag|pull_request|file|contents|commit|graphql)'
  ENDPOINT_RE='/(pulls/\d+(?!\w)|merges|releases|git/(refs|tags)|contents/)|(^|[/\x1f])graphql\b'
  # Anything between the two words counts (options, quotes, redirections), so a
  # `git log --grep=push` is refused too: this shell has no other guard.
  SHELL_RE='\bgit\b[^\x1f]*\bpush\b|\bgh\b[^\x1f]*\b(?:pr|api|release|workflow|alias)\b'
  # grep's exit 2 (a matcher error) is not "no match".
  hit() {
    local RC=0
    grep -qPi "$@" || RC=$?
    [ "$RC" -le 1 ] || deny "🛑 RELEASE GUARD: this Composio call couldn't be checked, so it is blocked."
    return "$RC"
  }
  if hit "^\s*${SLUG_RE}" <<< "$C_WORDS" || \
     { [[ "$C_TOOLS" == *COMPOSIO_PROXY_* ]] && hit "$ENDPOINT_RE" <<< "$C_WORDS"; } || \
     { [[ "$C_TOOLS" == *COMPOSIO_REMOTE_* ]] && {
       hit -z "\b${SLUG_RE}|${ENDPOINT_RE}|${SHELL_RE}" <<< "$C_TEXT" ||
       # A program and its arguments split over fields: {"cmd": "git", "args": ["push"]}
       hit -z "$SHELL_RE" <<< "$C_WORDS"; }; }; then
    deny "🛑 RELEASE GUARD: GitHub pull request, release, ref and file operations through Composio are blocked here.\n\nUse gh instead, so the guard can check the request."
  fi
  echo '{}'
  exit 0
fi

# ── merge_pull_request — allow dev, block master/main ────────────

if [ "$TOOL_NAME" = "mcp__github__merge_pull_request" ]; then
  # The base lookup below is always untether's, so another repo's PR number
  # would be checked against the wrong PR.
  MERGE_REPO=$(echo "$INPUT" | jq -r '[.tool_input.owner, .tool_input.repo] | map(select(. != null)) | join("/") | ascii_downcase' 2>/dev/null) || MERGE_REPO="(unreadable)"
  case "$MERGE_REPO" in
    '' | littlebearapps/untether) ;;
    *) deny "🛑 RELEASE GUARD: Merging a PR in '${MERGE_REPO}' from an Untether session is blocked.\n\nMerge it from that repo's own checkout." ;;
  esac
  PR_NUM=$(echo "$INPUT" | jq -r '.tool_input.pullNumber // .tool_input.pull_number // ""' 2>/dev/null)
  if [ -n "$PR_NUM" ] && [ "$PR_NUM" != "null" ]; then
    PR_BASE=$(gh pr view "$PR_NUM" --repo littlebearapps/untether --json baseRefName -q .baseRefName 2>/dev/null || echo "unknown")
    if [ "$PR_BASE" = "dev" ]; then
      echo '{}'
      exit 0
    fi
  fi
  deny "🛑 RELEASE GUARD: PR merging to master/main via GitHub MCP is blocked.\n\nMerge the dev→master release PR with: gh pr merge <number> --squash --admin\nThe Bash guard checks CI and asks Nathan to confirm the release (#917)."
fi

# ── update_pull_request — no retargeting except onto dev ─────────
# Mirrors release-guard.sh's `gh pr edit --base` / `gh api …/pulls/<n> base=`
# denial (#1242). Title/body/state edits (no `base`) pass.

if [ "$TOOL_NAME" = "mcp__github__update_pull_request" ]; then
  NEW_BASE=$(echo "$INPUT" | jq -r 'if (.tool_input | has("base")) then (.tool_input.base | tostring) else "" end' 2>/dev/null) || NEW_BASE="(unreadable)"
  if [ -z "$NEW_BASE" ] || [ "$NEW_BASE" = "dev" ]; then
    echo '{}'
    exit 0
  fi
  deny "🛑 RELEASE GUARD: Changing a PR's base to '${NEW_BASE}' via GitHub MCP is blocked.\n\nOnly dev is allowed as a new base. Open the dev→master release PR with /pr-main instead."
fi

# Fallback: detect merge by input fields (block if not already handled above)
if echo "$INPUT" | jq -e '.tool_input.pull_number // .tool_input.merge_method' > /dev/null 2>&1; then
  deny "🛑 RELEASE GUARD: PR merging via GitHub MCP is blocked.\n\nUse gh pr merge <number> (dev PRs, or the dev→master release PR with Nathan's approval)."
fi

# ── push_files / create_or_update_file / delete_file — check branch ──

BRANCH=$(echo "$INPUT" | jq -r '.tool_input.branch // ""' 2>/dev/null)

if [ "$BRANCH" = "master" ] || [ "$BRANCH" = "main" ] || [ -z "$BRANCH" ]; then
  DISPLAY="${BRANCH:-default}"
  deny "🛑 RELEASE GUARD: GitHub MCP write to '${DISPLAY}' branch is blocked.\n\nSpecify a feature branch or 'dev' branch instead of master/main."
fi

# Feature branch — allow
echo '{}'
