# Contributing to grocy-mcp-ng

Contributions are welcome. The open issues are a good start, and so are missing areas of Grocy, the
usability of the command line and the tools, tests for edge cases, and the documentation.

## Getting started

```bash
git clone https://github.com/mfrnd/grocy-mcp-ng
cd grocy-mcp-ng
uv sync --locked --extra dev
```

This needs [uv](https://docs.astral.sh/uv/). Dependencies are locked in `uv.lock`; CI installs
exactly that tree. Change a dependency in `pyproject.toml` and run
`uv run --frozen --only-group ci uv lock` in the same commit: it updates `uv.lock` with the uv the
lock pins, as CI runs it; another uv may rewrite the lock's format besides the change.

`uv tool install git+https://github.com/mfrnd/grocy-mcp-ng` installs the current `main` without a
clone, to use a change before its release. `@<ref>` appended to the URL pins a commit or a tag.

## Running checks

```bash
uv run --locked ruff check src tests testbed
uv run --locked ruff format --check src tests testbed
uv run --locked mypy
uv run --locked suppression-review lint
bash .github/scripts/check-commit-messages.sh
uv run --locked pytest -n 8
```

The `gate` workflow runs these too, plus a check of the commit messages, the deterministic testbed
suite, the integration tests and the build. Every merge to `main` requires its `gate passed` check.
`-n 8` runs the tests in eight processes; CI leaves it out and runs them one after another.

One test file or one test: `uv run --locked pytest tests/test_stock.py -v`,
`uv run --locked pytest tests/test_stock.py::test_stock_overview -v`. The end-to-end testbed needs
Docker and is described in [testbed/README.md](./testbed/README.md).

## Code

All business logic is in `src/grocy_mcp/core/`, and both the MCP server and the CLI call it. A new
feature gets its logic in `core/`, a tool in `mcp/server.py`, a command in `cli/app.py` and tests in
`tests/`. [AGENTS.md](./AGENTS.md) has the architecture and the naming, for people as well as for
coding agents. `CLAUDE.md` only imports it for Claude Code; change the instructions in `AGENTS.md`,
never in `CLAUDE.md`.

- Python 3.12 to 3.15; write for 3.12, the oldest supported version. Use `str | None`, not
  `Optional`.
- `from __future__ import annotations` at the top of every module.
- Lines of up to 100 characters, snake_case for functions and variables, PascalCase for classes.
- Google-style docstrings on public functions.
- LF line endings and a newline at the end of every text file, as `.gitattributes` and
  `.editorconfig` set them.
- Dead code is removed, not switched off or kept for later, also where other code has to change
  for it.

## Testing

- Unit tests need no Grocy: `respx` or `unittest.mock.AsyncMock` stands in for it. `pytest-asyncio`
  runs async tests by itself.
- The integration tests in `test_integration.py` run the core functions against the testbed's Grocy,
  only with `-m live`. The gate runs them on the newest and the oldest supported Grocy, and
  [testbed/README.md](./testbed/README.md#integration-tests) describes how to run them. A tool that
  relies on something Grocy does by itself gets a test there, as a mock only repeats the belief of
  its author.
- New functionality gets tests of its behavior, or of two places that an ordinary change can make
  disagree, such as a Python version raised in one file only.
- A test that cannot fail for a real reason is left out: one that repeats a settled setting of a
  workflow, the `Dockerfile` or `pyproject.toml`, the wording of a document or a message, or a table
  in the code, and one that only checks that an argument reaches a mock unchanged or that a mock's
  answer comes back. Two adjacent arguments of one type are the exception, as mypy does not see them
  swapped.

## Wording

These rules hold for documentation, comments, docstrings, tool descriptions, help texts, messages,
commits and pull requests. Quotations and names that belong to somebody else keep their own
spelling.

- **American English**: behavior, color, recognize, license.
- **ASCII punctuation, and no dash as punctuation**, neither a long one nor `--` or ` - `. Rewrite
  the sentence, or use a colon, a comma or parentheses. Hyphenated words and options are unaffected.
- **File names, commands and identifiers in backticks**, but not product names.
- **No second person**: no "you", "your" or "yourself". Name whoever is meant, or give the
  instruction in the imperative.
- **No "say" for a thing without a voice.** A rule requires, a name identifies, an error names the
  file.
- **No statement or heading opens with "what", "which", "where", "who", "why" or "how"**, because
  such an opening holds back the subject. "The reply lists the entries left out", not "What was left
  out is in the reply". A question may open that way.
- **A title names the actual change or subject.** Verbs such as "Make", "Give", "Have", "Let" and
  "Tell" hide it, and so does a verb followed by a question word: "Add `--grocy-url` to the server",
  not "Give the server the URL of Grocy".
- **The noun, not "one"**, where a reader would have to look for the noun.
- **A count fits every number there can be**, unless the code allows only that number.
- **A set of cases is listed in one place.** Other places point to the list and give no count.
- **One thing has one name**, in the code, the messages and the documentation.
- **The files describe the present state.** A tool or a setting that was dropped leaves no trace in
  them. The steps for moving to a new version are in `CHANGELOG.md` alone. A former name of the
  project that people still meet may stay.

## Code scanning

The `codeql` workflow analyzes the Python code and the workflows with CodeQL's
`security-and-quality` queries on every pull request, on every push to `main` and once a week. Its
`code scanning passed` check fails on any finding that nothing suppresses, anywhere in the code and
not only on the lines a pull request changes.

- Fix a finding, or suppress it with the reason. The accepted spelling is a comment of its own
  directly above the line of the finding: `# codeql[py/rule-id] reason`. Two findings on one line
  get a marker each in the same comment: `# codeql[py/one] codeql[py/two] reason`.
- `suppression-review lint` refuses every other spelling: a list in one marker, a rule in upper
  case, a marker after code on its line or with a blank line or another comment under it, a missing
  reason, `lgtm` in any form and a `noqa` without codes. The last two suppress more than they appear
  to: CodeQL reads a bare `noqa` as a suppression of every rule on its line, so name the ruff codes
  after it (`# noqa: F401`).
- A pull request that adds, changes or removes a suppression gets a review thread on it from the
  `suppressions` workflow, naming the rule and the reason, and one comment that lists them all.
  Resolve the thread once the suppression is accepted: a pull request with an open thread cannot be
  merged. A thread whose suppression is no longer in the pull request is deleted again, unless
  somebody answered in it or resolved it.
- A suppression under which CodeQL no longer finds anything fails `code scanning passed` too. It is
  removed.
- A finding in a workflow cannot be suppressed, because CodeQL has no suppression query for GitHub
  Actions. It is fixed.
- On `main` and on the weekly run, the alert of every suppressed finding is dismissed in the
  Security tab with the reason from its comment, gets the new reason when that is reworded, and is
  opened again once the code no longer suppresses it.
- A pull request from a fork gets the same review. Its author may resolve the threads too, so on
  such a pull request a resolved thread is no approval: the maintainer reads the comment that lists
  the suppressions before merging.

The two workflows and the lint use
[suppression-review](https://github.com/mfrnd/suppression-review), whose README describes when
exactly a suppression gets a thread.

## Security

A vulnerability is reported in private, not as an issue or a pull request:
see [SECURITY.md](./SECURITY.md).

## Pull requests

- **Target**: `main` of this repository, `mfrnd/grocy-mcp-ng`. GitHub and `gh` offer the repository
  this one was forked from as the target: pass `--repo mfrnd/grocy-mcp-ng` to `gh pr create`, or run
  `gh repo set-default mfrnd/grocy-mcp-ng` once in the clone.
- **One concern, and complete**: a pull request also changes every test, document, comment, setting
  and changelog entry that it makes untrue, so `main` is consistent after every merge.
- **Dependent changes go one at a time.** Open the next pull request when the one before it is
  merged, on a branch rebased onto the new `main`. No pull request targets another one's branch.
- **The template is filled in**, also where the text is sent from a command line, which applies no
  template. The text starts with the problem and its effect, for a reader who has to decide on the
  merge.
- **The text has no wrapped lines.** GitHub shows every line break in the text of a pull request, an
  issue or a comment, so each paragraph and each bullet is a single line. The files of the
  repository and commit messages stay wrapped.
- **Title and text match the content at the merge.** A pull request that gained a commit or changed
  its scope has both corrected before it is merged.
- **Changelog**: an entry in `CHANGELOG.md` under `Unreleased` for anything a user or a contributor
  would notice. A new entry goes at the end of its section. `Unreleased` lists the changes since the
  last release: a change to something that is itself new since then updates that entry instead of
  adding one, and a fix of released behavior goes under `Fixed`.
- **Merging**: with a merge commit; rebase and squash merging are disabled. Rebase the branch onto
  `main` before it is merged (`git rebase main`, then force-push), so the history between merge
  commits stays linear. Do not use GitHub's "Update branch" button: it merges `main` into the
  branch.
- **A release is the maintainer's step** (`RELEASING.md`). Publishing happens only in `release.yml`,
  for a `v*` tag, through PyPI's Trusted Publishing; do not add another way to publish or an API
  token.

### Commits

History is reviewed commit by commit. Each commit is one logical change and passes the checks on
its own.

- Subject: imperative mood, at most 72 characters. Body: wrapped at 72 characters, with the change
  and its reason. The rules under [Wording](#wording) apply to both.
- A file is added by its name, never with `git add -A`, which takes everything in the working tree.
- No link to a session and no footer of a tool, in a commit or in a pull request: no
  `Claude-Session:` line, no link to a session on `claude.ai` and no "Generated with" line, also
  where the tool asks for them. Only one person can open such a link. `Co-Authored-By` stays,
  because it names the author. The gate refuses such a commit message.
- Whoever makes a commit here is its author and committer, also when it adopts work from another
  fork (see below).

### Work from other forks

This fork adopts single changes from other forks of the project. No fork is merged or
fast-forwarded as a whole, including stigvoss/grocy-mcp, from which `main` started. An adopted
change is a new commit here, never a merge or an unchanged cherry-pick of the original:

- The original author is a co-author: the commit ends with a
  `Co-authored-by: Name <ID+login@users.noreply.github.com>` trailer. Use their GitHub noreply
  address, never a personal one (`gh api users/<login> --jq .id` gives the ID).
- The commit message is written here. It describes the effect of the commit in this repository,
  names the original in plain words ("Adopted from commit `<full id>` in owner/repo by Name") and
  lists the changes against it, or states that there are none.
- Nothing is copied from the original message that acts on this repository or on another: no
  `#123`, no closing keyword such as "Fixes", no `@mention`, no `owner/repo#123`, no
  `owner/repo@<id>` and no URL of an issue, a pull request or a commit.
- The Credits section of the pull request names the author and the fork in plain text, and the
  README's [Origin and credits](./README.md#origin-and-credits) list gains the fork if it is new
  there.

Never write an `@mention` or an `owner/repo#123` reference in a pull request, a commit message or a
comment: both notify people who did not ask to be part of this fork's work. For the same reason,
never open a pull request or an issue in another fork, or comment there, as part of work here.
Contacting another fork's author is a deliberate decision, not a side effect.
