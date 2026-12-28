# Configuration

Both commands, the MCP server `grocy-mcp` and the command-line tool `grocy`, find Grocy in the same
way. The sections after [Address and key](#address-and-key) concern the server alone.

## Address and key

| | Argument | Environment variable | Config file |
| --- | --- | --- | --- |
| Address of Grocy | `--grocy-url` (`grocy-mcp`), `--url` (`grocy`) | `GROCY_URL` | `url` |
| API key | `--api-key` (`grocy` only) | `GROCY_API_KEY` or `GROCY_API_KEY_FILE` | `api_key` |

Arguments take precedence over environment variables, and environment variables over the config
file.

- **The address** is the base address of Grocy, such as `https://grocy.example.com`, not the address
  of its API.
- **`GROCY_API_KEY_FILE`** names a file that holds only the key. Setting it together with
  `GROCY_API_KEY` is refused.
- **The server takes no key as an argument**, because other users of a machine can often see the
  arguments of a running process. An address that holds a password belongs in `GROCY_URL` or the
  config file for the same reason.

- **An agent should have a Grocy user of its own**, with only the rights it needs, and a key that
  expires: a Grocy key is long-lived and has all rights of its user.

In PowerShell, a variable is set with `$env:GROCY_URL = "https://grocy.example.com"`.

### Config file

```toml
[grocy]
url = "https://grocy.example.com"
api_key = "grocy-api-key-here"
```

| Platform | Path |
| --- | --- |
| Linux | `~/.config/grocy-mcp/config.toml` |
| macOS | `~/Library/Application Support/grocy-mcp/config.toml` |
| Windows | `%LOCALAPPDATA%\grocy-mcp\grocy-mcp\config.toml` |

## Local server over stdio

`--transport stdio` is the default. A local client starts the server itself, so the key is that
client's own. The server checks the key against Grocy before it answers, and exits with one line on
stderr if Grocy refuses it.

## HTTP server

`--transport streamable-http` needs an `--auth` mode, also given as `GROCY_MCP_AUTH`. The server
listens on `http://127.0.0.1:8000/mcp`, which `--host`, `--port` and `--path` change.

| `--auth` | Access to Grocy | Key held by the server |
| --- | --- | --- |
| `passthrough` | each caller, with its own Grocy API key sent as `Authorization: Bearer <key>` on every request | none: the server refuses to start with a key in `GROCY_API_KEY`, `GROCY_API_KEY_FILE` or the config file |
| `shared` | everyone who reaches the port, with the server's key | one, checked against Grocy at start |

- **`passthrough`** checks every request with Grocy (`GET /api/user`). A request without a key that
  Grocy accepts gets `401` with `WWW-Authenticate: Bearer`.
- **`shared`** does not authenticate its callers. The warning in the
  [README](../README.md#use-with-an-mcp-client) applies.

`GET /healthz` answers `200` without authentication and without calling Grocy, for health checks.

### Host names

The server checks the `Host` header of a request as a guard against DNS rebinding, and answers
`421 Misdirected Request` to a name it does not accept.

- **By default**, on a loopback `--host`, it accepts `127.0.0.1`, `localhost`, `::1` and the bind
  address. At any other `--host` there is no check.
- **`--allowed-hosts`**, or `GROCY_MCP_ALLOWED_HOSTS`, adds further names, separated by commas, such
  as the public name that a reverse proxy passes on: `--allowed-hosts grocy.example.com`. The check
  then applies at any `--host`, so the list needs every other name the clients use. The address
  at which a direct connection arrives is always accepted.
- **`*` and `?` are wildcards**, as in `*.example.com`. `*` alone accepts any name, and the `Origin`
  that a browser sends is still checked.
- **A name with a port, a scheme or a path** stops the server at start.

## Toolsets

The server offers about 120 tools, all of them by default. `--toolsets`, or `GROCY_MCP_TOOLSETS`,
limits it to the sets named, separated by commas, for a client that copes badly with so many. An
unknown name stops the server at start.

There is one set for each command group: `stock`, `product`, `location`, `shopping-list`, `recipe`,
`meal-plan`, `chore`, `task`, `battery`, `equipment`, `calendar`, `file`, `print`, `catalog`,
`workflow` and `entity`, which has the generic entity tools and the userfields. System information,
the list of users and the discover tools are always on.

Some sets also bring tools of other groups that work on them:

| Set | Further tools |
| --- | --- |
| `stock` | the product and location tools, the stock workflows, `catalog_list`, `catalog_create`, `file_upload` |
| `product` | `catalog_list`, `catalog_create`, `file_upload` |
| `shopping-list` | the tools that add a recipe or the meal plan to a list, the shopping workflows, `catalog_list` |
| `meal-plan` | its workflow, `catalog_list` |
| `recipe`, `equipment` | `file_upload` |
| `task` | `catalog_list` |

`catalog_list` gives the IDs of stores, units, shopping lists, meal plan sections and task
categories, `catalog_create` makes the stores and unit conversions a product needs, and
`file_upload` stores pictures and manuals.

## Approval of tools

Each tool declares its effect on Grocy to clients through the MCP tool annotations, so a client can
run the tools that only read without asking:

- **`readOnlyHint`** is on the tools that only read: the lists, details, views, previews and
  discover tools.
- **`destructiveHint` and `idempotentHint`** describe the others.
- **`openWorldHint`** is on `product_barcode_lookup` only, whose request Grocy passes on to the
  internet.

Claude Code approves MCP tools through its permission rules, such as `mcp__grocy__stock_overview`
for one tool or `mcp__grocy` for all, with the server's name in its MCP configuration. The tools
that most need a question to a person are the four `entity_*` tools that write, which the
[README](../README.md#use-with-an-mcp-client) names.
