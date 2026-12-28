#!/usr/bin/env bash
# Refuses a commit whose message links to a session or carries the footer of a tool, which
# CONTRIBUTING.md rules out under "Commits". Coding agents add both by default.
#
# It knows the forms of the common agents. Any other is left to review, as is the text of a pull
# request, which is in no commit. It reads the commits since 0.5.0, as some older ones have such a
# line.
set -euo pipefail

since=5a75c5a20bf95c5c17d2d92910448fcd676ec869
unwanted='^[[:space:]]*claude-session:|claude\.ai/(code|chat|share)|chatgpt\.com/codex|^[^a-z0-9]*generated (with|by) (\[|claude|codex|copilot)'

if ! git cat-file -e "$since^{commit}" 2>/dev/null; then
  echo "The commit $since is missing: a shallow clone needs 'git fetch --unshallow'." >&2
  exit 1
fi
found=$(git log --extended-regexp --regexp-ignore-case --grep="$unwanted" --format='%h %s' "$since..HEAD")
if [ -n "$found" ]; then
  echo "These commit messages hold a link to a session or the footer of a tool:" >&2
  echo "$found" >&2
  exit 1
fi
