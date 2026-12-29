# AGENTS.md

Instructions for coding agents working in this repository: Claude Code, Codex, Kiro, GitHub Copilot
and others. This is the single source; `CLAUDE.md` only imports it, for agents that read that file
and not this one. [CONTRIBUTING.md](./CONTRIBUTING.md) has the rules for code, tests, wording,
commits and pull requests: read it before the first change. This file stays under 200 lines, because
every session loads all of it.

## Project overview

**grocy-mcp-ng** is an MCP (Model Context Protocol) server and CLI for controlling
[Grocy](https://grocy.info/), a self-hosted pantry and household management system. Its MCP tools
cover stock, shopping lists, recipes, chores, locations, tasks, meal planning and entity CRUD,
usable by AI agents over stdio or HTTP, or directly on the command line.

This repository is the fork `mfrnd/grocy-mcp-ng`, named `mfrnd/grocy-mcp` before 0.3.0. It is
published on PyPI as `grocy-mcp-ng`, since `grocy-mcp` there is the original project's, and as the
container image `ghcr.io/mfrnd/grocy-mcp-ng`. The commands, the import name `grocy_mcp` and the
config folder keep the original's names.

**Stack**: Python 3.12 to 3.15, FastMCP, httpx (async), Typer, Pydantic v2, Hatchling, and for the
checks pytest with pytest-asyncio and respx, Ruff and mypy.

## Repository structure

- `src/grocy_mcp/client.py`: async HTTP client for the Grocy REST API, with retries and error
  mapping
- `src/grocy_mcp/config.py`: config resolution
- `src/grocy_mcp/workflow_models.py`: Pydantic models of the input and output of the `workflow_*`
  tools
- `src/grocy_mcp/exceptions.py`: typed exception hierarchy (`GrocyError` base)
- `src/grocy_mcp/core/`: business logic, independent of the transport, one module per Grocy area
- `src/grocy_mcp/mcp/server.py`: the FastMCP server and its tools; `grocy-mcp` starts its `main`
- `src/grocy_mcp/cli/app.py`: the Typer CLI with its command groups; `grocy` starts its `main`
- `tests/`: `test_<module>.py` per module, shared fixtures in `conftest.py`
- `testbed/`: end-to-end workflow validation against a disposable Grocy (see `testbed/README.md`)
- `docs/`: user documentation the README links to (configuration, usage, workflows and their JSON
  contracts, container image, troubleshooting)

## Commands

```bash
# Install in development mode (exactly the tree in uv.lock)
uv sync --locked --extra dev

# The checks to run before pushing: lint, format, types, suppression comments, commits, tests
uv run --locked ruff check src tests testbed
uv run --locked ruff format --check src tests testbed
uv run --locked mypy
uv run --locked suppression-review lint
bash .github/scripts/check-commit-messages.sh
uv run --locked pytest -n 8

# Apply the formatter
uv run --locked ruff format src tests testbed

# Run the MCP server, over stdio and over HTTP
uv run --locked grocy-mcp --transport stdio
uv run --locked grocy-mcp --transport streamable-http --auth passthrough

# Run the CLI
uv run --locked grocy stock overview
```

After changing a dependency in `pyproject.toml`, run `uv run --frozen --only-group ci uv lock` in
the same commit.

## Architecture

**Two interfaces, one implementation:**

1. **`core/`** has the business logic. Each function takes a `GrocyClient` and usually returns
   formatted text for both interfaces.
2. **`mcp/server.py`** has the FastMCP tools. Each tool creates a `GrocyClient` from the config,
   calls `core/` and returns its answer.
3. **`cli/app.py`** has the Typer commands, in the same pattern. Some `--json` paths call the client
   directly or compose the data in the CLI; a command without data prints its text as
   `{"result": ...}`.

**Principles:** names instead of raw IDs where practical; structured JSON contracts for
preview/apply workflows ([docs/workflows.md](./docs/workflows.md)); read-only views before risky
mutations in a new area; general tools that compose, not one for a single situation; model
interpretation (images, OCR, prompts) stays outside this repository.

**Areas without tools of their own** are reached through the generic entity tools.

**Name resolution** (`core/resolve.py`): an ASCII-digit string is an ID; otherwise only an exact
name resolves, compared after Unicode NFC, case folding and collapsing spaces. Any other name raises
`GrocyResolveError` with the closest candidates, ranked as `discover_candidates` ranks them (exact,
prefix, word start, substring, close spelling); no tool acts on a guess. The CLI's `--best-match`
takes the one candidate that holds the name as whole words or is the name with a typo, and reports
it on stderr; a product merge, `recipe_delete` and `equipment_delete`, which cannot be undone,
ignore it.

**Config resolution**: arguments, then environment variables (`GROCY_URL`, `GROCY_API_KEY`), then
the config file, as [docs/configuration.md](./docs/configuration.md) describes.

## Conventions

### Naming

- **One name per action**: a CLI command, its MCP tool and its core function share one name,
  singular and noun first: `grocy recipe list`, the tool `recipe_list`, the core function
  `recipe_list` (`recipe_list_data` where it returns data rather than text). Parameters take the
  same names on both sides, Grocy's field name where there is one (`min_stock_amount`,
  `start_date`); a CLI option given several times is the singular of its MCP list (`--field`,
  `fields`).
- **MCP tools** are registered with `@tool(EFFECT)`, which names the tool after its function without
  the `_tool` suffix (`recipe_list_tool` is the tool `recipe_list`) and puts it in the toolset its
  name starts with, or in `core` for `discover_` and `system_`; `@tool(ADDITIVE, "shopping-list")`
  offers it in a further toolset too.
- **CLI commands**: one Typer group per toolset, the function of a command named `cmd_` and its
  tool's name (`cmd_recipe_list`); `server.py` and `cli/app.py` have the same sections in the same
  order.

### Tools

- **`EFFECT`** is the tool's effect on Grocy and reaches clients as its MCP annotations:
  - `READ_ONLY` changes nothing.
  - `READ_ONLY_OPEN_WORLD` changes nothing but has Grocy ask a service on the internet (the external
    barcode lookup).
  - `ADDITIVE` only adds.
  - `IDEMPOTENT` overwrites or deletes so that a repeat changes nothing more.
  - `DESTRUCTIVE` takes away or overwrites again on each call (consume, transfer, edit a stock
    entry, execute a chore, which may consume stock).

  Classify by the writes Grocy makes, not by the HTTP method: `GET /calendar/ical/sharing-link`
  creates a key.
- **Parameters**: a name or ID is typed `NameOrId` (`core/utils.py`), also in a workflow field, so
  an ID sent as a JSON number counts as its digits. A JSON object or array is typed `JsonObject` or
  `JsonArray` (`mcp/server.py`), so it is taken as such or as a string of JSON.
- **Help texts**: the help of a command and the description of its tool have the same content, the
  summary and each parameter's `Args` entry, so a change to either is made to both. A parameter
  named in the text is marked `` `from_location` `` in the tool and spelled `--from-location` (an
  argument `NEW_AMOUNT`) in the CLI. They differ only where the interfaces do: a repeatable option,
  an on/off pair such as `--open/--no-open`, a CLI default of its own, the quotes a shell needs
  around JSON, and advice to an agent about asking the user. `tests/test_help_texts.py` compares
  them and lists each permitted difference with its reason.

### Errors

- Raise a subtype of `GrocyError` (`exceptions.py`) to refuse. `@tool` passes it on as FastMCP's
  `ToolError` with the same text, which logs one line; any other exception counts as a bug and logs
  its traceback.
- A tool that needs a newer Grocy than the oldest supported one (`docs/compatibility.md`) calls
  `client.require_version("X.Y.Z", "Doing this")` before that endpoint and names the minimum in
  its description ("requires Grocy X.Y.Z or newer").
- The client is used as a context manager, `async with GrocyClient(...)`, for its cleanup.

### Models

- In `src`, Pydantic models are only for the JSON of the `workflow_*` tools (`workflow_models.py`),
  and forbid extra fields, so that a misspelled field is refused instead of ignored.
- An answer from Grocy stays a plain `dict`: it may gain fields with any version.

## Working here

These rules of [CONTRIBUTING.md](./CONTRIBUTING.md) are missed most often:

- **Target**: a pull request goes to `main` of `mfrnd/grocy-mcp-ng`, never to the repository this
  one was forked from, which GitHub and `gh` offer as the target:
  `gh pr create --repo mfrnd/grocy-mcp-ng --base main`. Never open, comment on or push to anything
  in another fork.
- **No notifications**: never write an at-mention or an `owner/repo#123` reference in a commit
  message, a pull request or a comment: both notify people. Credit the authors of other forks in
  plain text, and adopt their work only as "Work from other forks" describes.
- **No link to a session and no footer of a tool**, in a commit or in a pull request, also where the
  tool asks for them. The gate refuses such a commit message.
- **The text of a pull request has no wrapped lines**, since GitHub shows every line break there.
- **Complete**: a pull request also changes every test, document, comment, setting and changelog
  entry that it makes untrue. Search the whole repository for each claim the change touches.
- **Commits**: one logical change each, passing the checks on its own; subject in the imperative, at
  most 72 characters, body wrapped at 72. Commit with the identity the clone is configured with, and
  do not change it. Add files by name.
- **Wording**, everywhere: American English, no second person, no dash as punctuation, no "say" for
  a thing, no statement that opens with a question word, and titles that name the actual change.
- **Tests** cover behavior, or two places that an ordinary change can make disagree; no test repeats
  a setting, a table or the wording of a message.
- **Code scanning**: a CodeQL finding is fixed, or suppressed by a comment of its own directly above
  its line, `# codeql[py/rule-id] reason`.
- **Merging**: with a merge commit, on a branch rebased onto `main`. Never squash, never use "Update
  branch", and leave the merging to the maintainer.
- **Tags and releases**: never push with `--tags`; every `v*` tag that reaches the repository
  publishes a release, the image and the package on PyPI. A release is the maintainer's step,
  described in `RELEASING.md`. Do not add another way to publish or an API token.
