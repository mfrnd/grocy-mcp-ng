# grocy-mcp-ng

[![Python](https://img.shields.io/badge/python-3.12%20%7C%203.13%20%7C%203.14%20%7C%203.15-blue.svg)](pyproject.toml)
[![PyPI](https://img.shields.io/pypi/v/grocy-mcp-ng.svg)](https://pypi.org/project/grocy-mcp-ng/)
[![gate](https://github.com/mfrnd/grocy-mcp-ng/actions/workflows/gate.yml/badge.svg)](https://github.com/mfrnd/grocy-mcp-ng/actions/workflows/gate.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

An MCP server and a command-line tool for [Grocy](https://grocy.info/), the self-hosted household
and pantry manager. An AI agent such as Claude, or a person at a terminal, can check the stock, book
a purchase, plan from recipes, tick off chores and keep shopping lists, by name rather than by
Grocy's numeric IDs.

```text
"What can I cook tonight?"      ->  recipes, checked against the stock
"I bought 2 milk and 6 bananas" ->  stock added, shopping list cleared
"What expires this week?"       ->  expiring and understocked products
```

## Features

- **Stock**: overview, purchases, consumption, transfers, inventory, corrections and expiring
  products
- **Shopping lists**: create, rename and delete lists, add, tick off and remove items, and fill up
  to the minimum stock
- **Products**: create, change, merge duplicates, barcodes and unit conversions
- **Recipes and meal plans**: create, change, check against the stock, consume and shop for them,
  with meal plan sections
- **Chores, tasks, batteries and equipment**: due dates, completion, changes and deleting
  equipment
- **[Workflows](./docs/workflows.md)**: preview, confirm and apply a receipt, a photo or a message
- **Everything else in Grocy**: generic access to its entities, userfields, files, calendar and
  printing

All of it is available as about 130 MCP tools and as the `grocy` command, with `--json` for scripts.

## Install

```bash
uv tool install grocy-mcp-ng
```

With [uv](https://docs.astral.sh/uv/), this installs the MCP server `grocy-mcp` and the command-line
tool `grocy`, as does `pip install grocy-mcp-ng`. Both need Python `3.12` to `3.15`, and Grocy
`v4.4.1` or newer. `uvx --from grocy-mcp-ng grocy-mcp` runs the server without an installation, and
there is also a [container image](#run-as-a-container).

The original project's package `grocy-mcp` installs the same commands, so an environment can hold
only one of the two.

## Configure

Both commands need the base address of Grocy and an API key, which Grocy creates under Settings,
Manage API keys:

```bash
export GROCY_URL="https://grocy.example.com"
export GROCY_API_KEY="grocy-api-key-here"
```

In PowerShell, `$env:GROCY_URL = "https://grocy.example.com"` sets a variable.
[Configuration](./docs/configuration.md) covers the alternatives: a config file, a file that holds
only the key, and command-line arguments.

## Use with an MCP client

A client that starts the server itself, such as Claude Desktop or Claude Code, needs this entry in
its MCP configuration:

```json
{
  "mcpServers": {
    "grocy": {
      "command": "grocy-mcp",
      "args": ["--transport", "stdio", "--grocy-url", "https://grocy.example.com"],
      "env": {
        "GROCY_API_KEY_FILE": "/path/to/grocy-api-key"
      }
    }
  }
}
```

`GROCY_API_KEY_FILE` names a file that holds only the key. `GROCY_API_KEY` can hold the key itself
instead; setting both is refused.

For clients that connect over the network, the server runs over HTTP:

```bash
grocy-mcp --grocy-url https://grocy.example.com --transport streamable-http --auth passthrough
```

It listens on `http://127.0.0.1:8000/mcp`, which only the same machine can reach. `--host 0.0.0.0`
opens the port to other machines.

- **`--auth passthrough`**: each caller sends its own Grocy API key as `Authorization: Bearer <key>`
  and can do what its Grocy user may do. The server holds no key, and refuses to start while
  `GROCY_API_KEY`, `GROCY_API_KEY_FILE` or the config file sets one.
- **`--auth shared`**: every caller acts with the one key that the server holds.

> [!WARNING]
> `--auth shared` does not authenticate its callers: anyone who can reach the port can call every
> tool, including those that change or delete data. Put something in front that authenticates them,
> such as a reverse proxy, before `--host` opens the port to other machines.

`entity_create`, `entity_update`, `entity_delete` and `entity_set_userfields` reach every record in
Grocy, with few checks. A client should ask a person before it calls them, or `--toolsets` can leave
them out: `--toolsets stock,shopping-list,recipe,meal-plan` offers only the tools for a kitchen. A
Grocy user of its own, with only the rights it needs, limits an agent further.

[Configuration](./docs/configuration.md#http-server) has the details of the HTTP server, the
toolsets and the approval of tools.

## Use the CLI

```bash
grocy stock overview
grocy stock add Milk 2
grocy shopping-list view
grocy --json recipe list
```

`grocy --help` and `grocy <group> --help` list every command, and
[Usage examples](./docs/usage.md#command-line) has more of them.

## Run as a container

The image `ghcr.io/mfrnd/grocy-mcp-ng`, for `linux/amd64` and `linux/arm64`, runs the MCP server
with `--auth passthrough` on port 8000 at `/mcp`:

```yaml
services:
  grocy-mcp:
    image: ghcr.io/mfrnd/grocy-mcp-ng:latest
    environment:
      - GROCY_URL=http://grocy:80
    restart: unless-stopped
```

Each caller sends its own Grocy API key, so the container needs none and refuses to start with one.
In this example only containers on the same network reach the server, since no port is published.
[Container image](./docs/container.md) covers the tags, the health check and `--auth shared`.

## Documentation

| | |
| --- | --- |
| [Configuration](./docs/configuration.md) | Address and key, HTTP server, toolsets, approval of tools |
| [Usage examples](./docs/usage.md) | Tool chains for an agent, times, descriptions, the CLI |
| [Workflows](./docs/workflows.md) | Preview and apply: the JSON contracts, examples and prompts |
| [Container image](./docs/container.md) | Tags, default command, build |
| [Troubleshooting](./docs/troubleshooting.md) | Error messages and their solutions |
| [Compatibility and versions](./docs/compatibility.md) | Possible breaking changes, supported versions |
| [Changelog](./CHANGELOG.md) | Changes in each release |
| [Getting help](./SUPPORT.md) | The place for a bug, a question or an idea |
| [Security policy](./SECURITY.md) | Reporting a vulnerability |
| [Contributing](./CONTRIBUTING.md) | Setup, checks and the rules for pull requests |

## Status

In active development toward a stable `1.0`. Until then a release may rename tools, commands and
options; the [changelog](./CHANGELOG.md) marks each such change as "Breaking".

## Origin and credits

This repository is a fork of [attmous/grocy-mcp](https://github.com/attmous/grocy-mcp), the original
project by Moustafa Attia. The fork was named `mfrnd/grocy-mcp` before version 0.3.0 and is not
affiliated with the Grocy project. Its `main` started from Stig Voss's fork at commit `8c20f5b` and
adopts work from other forks, each time with the original author as co-author of the commit:

- Stig Voss, [stigvoss/grocy-mcp](https://github.com/stigvoss/grocy-mcp): the starting point of
  this fork's `main`
- Graeme Foster, [GraemeF/grocy-mcp](https://github.com/GraemeF/grocy-mcp): the `uv.lock`
  dependency lock, parts of the meal-plan shopping, and a parent product's stock counted with its
  child products
- Eugene Archibald, [earchibald/grocy-mcp](https://github.com/earchibald/grocy-mcp): safer
  retries of writes, recipe, stock, chore and task options, Grocy's local time, exact names,
  refusing a recipe with short ingredients, and the meal-plan shopping
- Nikos Koukis, [bergercookie/grocy-mcp](https://github.com/bergercookie/grocy-mcp): the note on
  stock that is added, and moving one stock entry

## License

MIT, see [LICENSE](./LICENSE), like the original project and every fork whose work is adopted here.
