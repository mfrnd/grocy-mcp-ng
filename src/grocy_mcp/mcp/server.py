"""MCP server exposing Grocy tools via FastMCP."""

from __future__ import annotations

import argparse
import asyncio
import functools
import json
import logging
import os
import re
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Any

import fastmcp
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AccessToken, TokenVerifier
from fastmcp.server.dependencies import get_access_token
from mcp.types import ToolAnnotations
from pydantic import BeforeValidator, WithJsonSchema
from starlette.requests import Request
from starlette.responses import PlainTextResponse

from grocy_mcp import __version__
from grocy_mcp.client import GrocyClient
from grocy_mcp.config import Config, configured_key_sources, load_config, load_url, url_to_show
from grocy_mcp.core.batteries import (
    battery_charge,
    battery_create,
    battery_details_data,
    battery_due_data,
    battery_history_data,
    battery_list_data,
    battery_overdue_data,
    battery_undo_cycle,
    battery_update,
)
from grocy_mcp.core.calendar import calendar_ical, calendar_summary_data
from grocy_mcp.core.chores import (
    chore_create,
    chore_details,
    chore_execute,
    chore_list,
    chore_overdue,
    chore_undo,
    chore_update,
)
from grocy_mcp.core.descriptions import (
    LIST_DESCRIPTION_LENGTH,
    DescriptionFormat,
    DescriptionLength,
)
from grocy_mcp.core.equipment import (
    equipment_create,
    equipment_delete,
    equipment_details_data,
    equipment_list_data,
    equipment_update,
)
from grocy_mcp.core.files import (
    file_delete,
    file_download_data,
    file_upload_data,
    print_battery_label,
    print_chore_label,
    print_product_label,
    print_recipe_label,
    print_shopping_list_thermal,
    print_stock_entry_label,
)
from grocy_mcp.core.locations import location_create, location_list, location_update
from grocy_mcp.core.meal_plan import (
    meal_plan_add,
    meal_plan_add_to_shopping_list,
    meal_plan_list,
    meal_plan_remove,
    meal_plan_section_create,
    meal_plan_section_delete,
    meal_plan_summary_data,
    meal_plan_update,
    workflow_meal_plan_shopping_preview_data,
)
from grocy_mcp.core.product_merge import product_merge, product_merge_preview
from grocy_mcp.core.products import (
    product_add_barcode,
    product_barcode_lookup,
    product_copy_data,
    product_create_data,
    product_details,
    product_list_data,
    product_remove_barcode,
    product_remove_unit_conversion,
    product_set_unit_conversion,
    product_update,
)
from grocy_mcp.core.recipes import (
    recipe_add_ingredient,
    recipe_add_to_shopping_list,
    recipe_add_to_shopping_list_preview_data,
    recipe_consume,
    recipe_consume_preview,
    recipe_copy,
    recipe_create,
    recipe_create_by_name,
    recipe_delete,
    recipe_details,
    recipe_fulfillment,
    recipe_list_data,
    recipe_remove_ingredient,
    recipe_set_included,
    recipe_update,
    recipe_update_ingredient,
)
from grocy_mcp.core.reference_data import (
    catalog_create,
    catalog_details_data,
    catalog_list_data,
    catalog_update,
    discover_candidates_data,
    discover_describe_data,
    discover_fields_data,
)
from grocy_mcp.core.shopping import (
    shopping_list_add,
    shopping_list_add_below_min_stock,
    shopping_list_clear,
    shopping_list_create,
    shopping_list_delete,
    shopping_list_remove,
    shopping_list_rename,
    shopping_list_set_amount,
    shopping_list_set_note,
    shopping_list_update,
    shopping_list_view,
)
from grocy_mcp.core.shopping_needs import workflow_meal_plan_shopping_apply_data
from grocy_mcp.core.stock import (
    stock_add,
    stock_barcode,
    stock_by_location_data,
    stock_consume,
    stock_edit_entry,
    stock_entries_data,
    stock_expiring,
    stock_info,
    stock_inventory,
    stock_levels_data,
    stock_open,
    stock_overview,
    stock_search,
    stock_transfer,
    stock_undo,
)
from grocy_mcp.core.stock_journal import stock_journal
from grocy_mcp.core.stock_usage import stock_usage_stats_data
from grocy_mcp.core.system import (
    entity_create,
    entity_delete,
    entity_details_data,
    entity_list,
    entity_set_userfields,
    entity_update,
    system_info,
    system_user_list,
)
from grocy_mcp.core.tasks import (
    task_complete,
    task_create,
    task_delete,
    task_list,
    task_undo,
    task_update,
)
from grocy_mcp.core.utils import NameOrId
from grocy_mcp.core.workflows import (
    workflow_match_products_preview_data,
    workflow_shopping_reconcile_apply_data,
    workflow_shopping_reconcile_preview_data,
    workflow_stock_apply_data,
    workflow_stock_intake_apply_data,
    workflow_stock_intake_preview_data,
)
from grocy_mcp.exceptions import GrocyAuthError, GrocyError

_log = logging.getLogger("grocy_mcp")


def _setup_logging() -> None:
    """Send the server's own log lines to stderr; stdout belongs to the stdio protocol."""
    if not _log.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("grocy-mcp: %(message)s"))
        _log.addHandler(handler)
        _log.setLevel(logging.INFO)
        _log.propagate = False


def _one_line(error: Exception, limit: int = 200) -> str:
    text = " ".join(str(error).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


async def _check_key(config: Config) -> str:
    """Ask Grocy for the key's user and its version; the log line for a key that works."""
    async with GrocyClient(config.url, config.api_key) as client:
        user = await client.get_current_user()
        version = await client.grocy_version()
    return (
        f"Connected to Grocy {version} as '{user.get('username', '?')}' "
        f"(user {user.get('id', '?')}), key from {config.key_source}"
    )


# The Grocy URL from `--grocy-url`, or None for `GROCY_URL` or the config file.
_url_option: str | None = None


def _check_key_at_start() -> None:
    """Refuse to start unless the configured key works: over stdio and with `--auth shared`.

    The key is the server's own configuration, so a key that does not work is a configuration
    error: one line on stderr and exit code 1, before any client is answered, instead of a
    server whose every tool fails. The line names the key's source, never the key.
    """
    try:
        config = load_config(_url_option)
    except ValueError as e:
        raise SystemExit(f"grocy-mcp: {e}") from None
    try:
        _log.info("%s", asyncio.run(_check_key(config)))
    except GrocyAuthError as e:
        raise SystemExit(
            f"grocy-mcp: Grocy at {url_to_show(config.url)} refused the API key from "
            f"{config.key_source} ({e.status_code})."
        ) from None
    except GrocyError as e:
        raise SystemExit(
            f"grocy-mcp: Checking the API key against Grocy at {url_to_show(config.url)} failed: "
            f"{_one_line(e)}"
        ) from None


# The authentication of HTTP callers (`--auth`); stdio has no mode, its key is the caller's own.
AUTH_MODES = ("shared", "passthrough")


class GrocyKeyVerifier(TokenVerifier):
    """`--auth passthrough`: the Bearer token of each HTTP request is the caller's Grocy API key.

    FastMCP calls this on every request to the MCP endpoint and answers 401 with
    `WWW-Authenticate: Bearer` when it returns None. Each key is checked with Grocy on every
    request (`GET /api/user`), so a revoked key stops working at once; nothing is cached.
    """

    def __init__(self, url: str) -> None:
        super().__init__()
        self._url = url

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            async with GrocyClient(self._url, token) as client:
                user = await client.get_current_user()
        except GrocyAuthError:
            return None
        except GrocyError as e:
            # Grocy did not answer, or the key cannot be one: refused too, and the log has the
            # reason
            _log.warning("Checking a caller's key against Grocy failed: %s", _one_line(e))
            return None
        return AccessToken(
            token=token,
            client_id=f"grocy-user-{user.get('id', '?')}",
            scopes=[],
            claims={"username": user.get("username")},
        )


def _check_passthrough_start() -> str:
    """For `--auth passthrough`: the Grocy URL, after refusing a key from any source.

    A server that forwards each caller's key must hold none of its own, or a leftover variable
    or config file would quietly serve callers with a shared key.
    """
    try:
        sources = configured_key_sources()
        if sources:
            raise SystemExit(
                "grocy-mcp: --auth passthrough holds no Grocy API key, but one is set in "
                f"{', '.join(sources)}. Remove it; each caller sends its own key as a Bearer token."
            )
        url = load_url(_url_option)
    except ValueError as e:
        raise SystemExit(f"grocy-mcp: {e}") from None
    _log.info(
        "Pass-through to Grocy at %s: each caller's Bearer token is its Grocy API key",
        url_to_show(url),
    )
    return url


@asynccontextmanager
async def _get_client() -> AsyncIterator[GrocyClient]:
    """Create a GrocyClient for the current call.

    With `--auth passthrough` the call carries its caller's verified key, and only that key is
    used. Otherwise there is no such key and the configured one is used.
    """
    caller = get_access_token()
    if caller is not None:
        async with GrocyClient(load_url(_url_option), caller.token) as client:
            yield client
        return
    config = load_config(_url_option)
    async with GrocyClient(config.url, config.api_key) as client:
        yield client


def _from_json(value: object) -> object:
    """The JSON value of a string; anything else, such as a real object or array, as it is."""
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except json.JSONDecodeError as e:
        raise ValueError(f"Invalid JSON: {e}") from e


# An object and an array of objects as a tool parameter: given as such, or as a string of JSON.
JsonObject = Annotated[
    dict[str, Any], BeforeValidator(_from_json), WithJsonSchema({"type": ["object", "string"]})
]
JsonArray = Annotated[
    list[dict[str, Any]],
    BeforeValidator(_from_json),
    WithJsonSchema({"type": ["array", "string"], "items": {"type": "object"}}),
]


_INSTRUCTIONS = """\
Products, recipes, chores, locations, batteries and equipment are named by their exact name,
ignoring case and spacing, or by their numeric ID. A name that matches nothing exactly is refused
with the closest candidates and nothing is done. The list and search tools give the names, such
as discover_candidates and stock_search. No tool acts on a guessed name.
"""


TOOLSETS = (
    "stock",
    "product",
    "location",
    "shopping-list",
    "recipe",
    "meal-plan",
    "chore",
    "task",
    "battery",
    "equipment",
    "calendar",
    "file",
    "print",
    "catalog",
    "workflow",
    "entity",
)
"""The sets of tools a server can be limited to, one per CLI group; `core` is always on."""

_CORE_PREFIXES = ("discover_", "system_")
"""Tools in the `core` set, which no `--toolsets` leaves out: discovery, system information and
the users."""

# The effect of a tool on Grocy, passed to clients as MCP tool annotations so that they can, for
# instance, let read-only tools run without asking. A tool talks to one Grocy and nothing else,
# so it is not open-world, unless Grocy passes its request on to the internet.
# The hints go by their names in the protocol, which are camelCase.
READ_ONLY = ToolAnnotations.model_validate({"readOnlyHint": True, "openWorldHint": False})
"""Changes nothing in Grocy."""
READ_ONLY_OPEN_WORLD = ToolAnnotations.model_validate({"readOnlyHint": True, "openWorldHint": True})
"""Changes nothing in Grocy, but has Grocy ask a service on the internet."""
ADDITIVE = ToolAnnotations.model_validate(
    {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    }
)
"""Only adds (records, stock, amounts, a print); a repeat may add again.

`calendar_sharing_link` is one: Grocy creates the calendar's sharing key on the first call.
`file_upload` is another, since Grocy refuses to replace a file of the same name.
"""
IDEMPOTENT = ToolAnnotations.model_validate(
    {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False}
)
"""Overwrites or deletes; a second call with the same arguments changes nothing more."""
DESTRUCTIVE = ToolAnnotations.model_validate(
    {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    }
)
"""Takes away or overwrites, and each call does it again.

Consuming, moving, opening and undoing the latest are; so are correcting a stock entry, which
books a correction each time, and executing a chore, which may consume the product it is set to.
Merging a product is one too: a repeat can find a product whose name differs only in its case.
"""


def toolset_of(tool_name: str) -> str:
    """The toolset a tool belongs to: its group, the start of its name, or `core`.

    `meal_plan_add` is in `meal-plan`, `shopping_list_view` in `shopping-list`, `stock_add` in
    `stock`.
    """
    if tool_name.startswith(_CORE_PREFIXES):
        return "core"
    for toolset in TOOLSETS:
        if tool_name.startswith(toolset.replace("-", "_") + "_"):
            return toolset
    raise ValueError(f"Tool '{tool_name}' starts with no toolset's name.")


def parse_toolsets(value: str | None) -> frozenset[str] | None:
    """The toolsets named in `--toolsets` or `GROCY_MCP_TOOLSETS`; None, all, when unset.

    Names are comma-separated, ignoring case and spaces. An unknown name is refused rather than
    leaving its tools out without a word.
    """
    if value is None or not value.strip():
        return None
    names = {name.strip().casefold() for name in value.split(",") if name.strip()}
    unknown = sorted(names - set(TOOLSETS))
    if unknown:
        raise ValueError(
            f"Unknown toolset {', '.join(repr(n) for n in unknown)}. Toolsets: "
            f"{', '.join(TOOLSETS)}."
        )
    return frozenset(names)


# a name, an IP address or a pattern of FastMCP's wildcards, or an IPv6 address in brackets;
# FastMCP takes a leading "[" for such brackets, so it cannot start an fnmatch class
_HOST_PATTERN = re.compile(r"[A-Za-z0-9._*?:-]+|\[[0-9A-Fa-f:.]+\]")


def parse_allowed_hosts(value: str | None) -> list[str] | None:
    """The host names in `--allowed-hosts` or `GROCY_MCP_ALLOWED_HOSTS`; None when unset.

    Names are comma-separated and may hold FastMCP's `*` and `?` wildcards (`*.example.com`;
    `*` alone allows any name). FastMCP compares the `Host` header without its port and strips
    the port from a name too, so a name with a port, which would allow every port, or a URL is
    refused rather than taken to mean something it does not.
    """
    if value is None or not value.strip():
        return None
    names = [name.strip() for name in value.split(",")]
    for name in names:
        # an IPv6 address has two colons or more; one colon, also after "[...]", is a port
        port = name.rsplit("]", 1)[-1] if name.startswith("[") else name
        if not _HOST_PATTERN.fullmatch(name) or port.count(":") == 1:
            raise ValueError(
                "--allowed-hosts and GROCY_MCP_ALLOWED_HOSTS take comma-separated host names "
                "such as grocy.example.com or *.example.com, without a scheme, path or port "
                "(the port is not compared), an international name in its xn-- form: "
                f"{name!r}."
            )
    return names


def http_guard(allowed_hosts: list[str] | None) -> dict[str, Any]:
    """The arguments of FastMCP's `run` that check the `Host` header against `allowed_hosts`.

    Given names turn the check on at any bind address, not only at a loopback one as FastMCP
    does by itself, and join those of `FASTMCP_HTTP_ALLOWED_HOSTS` rather than replacing them.
    FastMCP always allows `127.0.0.1`, `localhost`, `::1` and the bind address too. Without names
    FastMCP decides alone, so nothing is returned. `FASTMCP_HTTP_HOST_ORIGIN_PROTECTION=false`,
    which turns the check off, contradicts given names and is refused; `true` is left to apply.

    Raises:
        ValueError: when names are given and the check is turned off.
    """
    if not allowed_hosts:
        return {}
    protection = fastmcp.settings.http_host_origin_protection
    if protection is False:
        raise ValueError(
            "--allowed-hosts and GROCY_MCP_ALLOWED_HOSTS name the hosts to check, but "
            "FASTMCP_HTTP_HOST_ORIGIN_PROTECTION=false turns the check off. Leave out one of them."
        )
    configured = fastmcp.settings.http_allowed_hosts or []
    guard: dict[str, Any] = {"allowed_hosts": [*configured, *allowed_hosts]}
    if protection is None:
        guard["host_origin_protection"] = "auto"
    return guard


def create_mcp_server(
    passthrough_url: str | None = None, toolsets: frozenset[str] | None = None
) -> FastMCP:
    """Create and return a FastMCP server with the Grocy tools registered.

    Args:
        passthrough_url: For `--auth passthrough`, the Grocy URL against which each HTTP
            caller's Bearer token is checked as its Grocy API key.
        toolsets: The toolsets to offer, from `TOOLSETS`, besides the `core` tools (system
            information and discovery). All when None.
    """
    auth = GrocyKeyVerifier(passthrough_url) if passthrough_url else None
    # Without a version, FastMCP sends clients its own
    mcp = FastMCP("grocy-mcp", version=__version__, instructions=_INSTRUCTIONS, auth=auth)

    def tool(effect: ToolAnnotations, *also_in: str) -> Callable[[Callable[..., Any]], Any]:
        """Register a tool under its function's name without `_tool`, in its toolset.

        Args:
            effect: The effect of the tool on Grocy: `READ_ONLY`, `ADDITIVE`, `IDEMPOTENT` or
                `DESTRUCTIVE`, sent to clients as the tool's annotations.
            also_in: Further toolsets that offer the tool, besides its own.
        """

        def register(fn: Callable[..., Any]) -> Any:
            name = fn.__name__.removesuffix("_tool")

            @functools.wraps(fn)
            async def refusing(*args: Any, **kwargs: Any) -> Any:
                # An answer to the caller, not a crash: FastMCP logs one line for a ToolError
                # and the whole traceback for any other exception.
                try:
                    return await fn(*args, **kwargs)
                except GrocyError as e:
                    raise ToolError(str(e)) from e

            register_tool = mcp.tool(
                name=name, tags={toolset_of(name), *also_in}, annotations=effect
            )
            return register_tool(refusing)

        return register

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request) -> PlainTextResponse:
        """For a container health check over HTTP: no authentication, and no call to Grocy."""
        return PlainTextResponse("ok")

    # ------------------------------------------------------------------ Stock

    @tool(READ_ONLY)
    async def stock_overview_tool() -> str:
        """List all products currently in stock with their quantities.

        Returns each product with its ID, name, and amount. A parent product's amount counts
        its child products, which are also listed themselves, and is followed by its own share.
        Use this to see what is available before adding, consuming, or transferring stock.
        """
        async with _get_client() as client:
            return await stock_overview(client)

    @tool(READ_ONLY)
    async def stock_expiring_tool(days: int | None = None) -> str:
        """List products that are due soon, overdue, expired, or below minimum stock.

        Useful for daily checks or deciding what to consume or restock first. "Overdue" means
        the best-before date has passed (usually still fine); "expired" means the use-by date
        has passed.

        Args:
            days: The number of days ahead that count as due soon (default 5).
        """
        async with _get_client() as client:
            return await stock_expiring(client, days)

    @tool(READ_ONLY)
    async def stock_info_tool(product: NameOrId) -> str:
        """Show detailed stock information for a product.

        Returns current amount with stock unit, unopened and opened amounts, the locations
        that hold the stock, the default location (where new stock goes, not necessarily
        where it is) and the next best-before date. For a parent product the amounts and the
        date count its child products, the locations are its own, and each child's own stock
        is listed. For a child product it names the parent product.

        Args:
            product: Product name (e.g. "Milk") or numeric product ID.
        """
        async with _get_client() as client:
            return await stock_info(client, product)

    @tool(ADDITIVE)
    async def stock_add_tool(
        product: NameOrId,
        amount: float,
        price: float | None = None,
        best_before_date: str | None = None,
        location_id: int | None = None,
        location: NameOrId | None = None,
        purchased_date: str | None = None,
        shopping_location_id: int | None = None,
        shopping_location: NameOrId | None = None,
        note: str | None = None,
    ) -> str:
        """Add stock for a product (e.g. after a purchase).

        `amount` is in the product's stock unit, which can differ from the unit it is bought in: a
        six-pack of a product kept in pieces is 6. product_details shows the units and their
        conversions.

        For a product with tare weight handling `amount` is net, the container left out.
        Grocy takes a gross weight there, so the product's stock and tare weight are read and
        added to it; a booking made from outside this server at the same moment can shift
        the result.

        Args:
            product: Product name (e.g. "Milk") or numeric product ID.
            amount: Quantity to add, in the product's stock unit (e.g. 2.0 for two units).
            price: Optional price paid per stock unit; stock_edit_entry can correct it
                later.
            best_before_date: Optional best-before date, YYYY-MM-DD.
            location_id: Optional location ID to add the stock to (e.g. the freezer),
                instead of the product's default location.
            location: Optional location name or numeric ID, instead of `location_id`
                (not both).
            purchased_date: Optional purchase date, YYYY-MM-DD.
            shopping_location_id: Optional store (shopping location) ID; catalog_list with
                shopping_locations lists the IDs.
            shopping_location: Optional store name or numeric ID, instead of
                `shopping_location_id` (not both); catalog_list with shopping_locations
                lists the stores.
            note: Optional note stored on the new stock entry (e.g. "from the market");
                it shows in Grocy's stock entries and in stock_entries.
        """
        async with _get_client() as client:
            return await stock_add(
                client,
                product,
                amount,
                price=price,
                best_before_date=best_before_date,
                location_id=location_id,
                location=location,
                purchased_date=purchased_date,
                shopping_location_id=shopping_location_id,
                shopping_location=shopping_location,
                note=note,
            )

    @tool(DESTRUCTIVE)
    async def stock_consume_tool(
        product: NameOrId,
        amount: float,
        from_location: NameOrId | None = None,
        spoiled: bool = False,
    ) -> str:
        """Consume stock for a product (reduces the quantity on hand).

        Without `from_location` Grocy picks the entry itself (at the product's default
        consume location first, if it has one, then opened, then earliest due), which may not
        be the one actually used. Give `from_location` to take from a specific location, e.g.
        the freezer; if that location holds less than `amount`, nothing is consumed and the
        error names the places of the stock.

        A parent product gives only its own stock, not that of its child products: for more
        than its own nothing is consumed and the call fails; consume the child instead.

        For a product with tare weight handling `amount` is net, the container left out.
        Grocy's rounding can refuse a consume of all its stock with an error about the tare
        weight; stock_inventory to 0 empties it then.

        Args:
            product: Product name (e.g. "Milk") or numeric product ID.
            amount: Quantity to consume, in the product's stock unit.
            from_location: Optional location name (e.g. "Freezer") or numeric ID to
                consume from.
            spoiled: Mark the consumption as spoiled/wasted, so waste does not look like
                normal use in the usage history.
        """
        async with _get_client() as client:
            return await stock_consume(client, product, amount, from_location, spoiled)

    @tool(READ_ONLY)
    async def stock_entries_tool(product: NameOrId, location: NameOrId | None = None) -> list[dict]:
        """List a product's individual stock entries with their entry IDs.

        Use the entry_id with stock_edit_entry. Each entry has amount, opened, dates,
        price, location and note.

        Entry IDs are not stable: any booking (transfer, consume, open, inventory, undo or an
        edit) can replace or split entries, so list the entries again right before editing
        instead of reusing an ID from earlier.

        Args:
            product: Product name or numeric product ID.
            location: Optional location name or ID to filter on.
        """
        async with _get_client() as client:
            return await stock_entries_data(client, product, location)

    @tool(READ_ONLY)
    async def stock_levels_tool(
        product_group: NameOrId | None = None,
        location: NameOrId | None = None,
    ) -> list[dict]:
        """List all active products with their stock amount, including products at 0 stock.

        Unlike stock_overview, products that are out of stock are included with
        amount 0. Each row has product_id, name, amount (own stock), amount_aggregated
        (own stock plus child products, for parent products), stock_unit, default_location
        and product_group_id.

        Args:
            product_group: Optional product group name or numeric ID to filter on.
            location: Optional location name or ID; keeps only products with stock there and
                      adds amount_in_location (their stock at that location).
        """
        async with _get_client() as client:
            return await stock_levels_data(client, product_group, location)

    @tool(READ_ONLY)
    async def stock_by_location_tool(
        location: NameOrId | None = None, freezer_only: bool = False
    ) -> list[dict]:
        """List what is actually stored where: product name, amount and unit per location.

        Answers "what is in the freezer?" and "where is this product?". A product's default
        location (shown by stock_info) is where new stock goes, which is not
        necessarily where the stock sits. Rows are sorted by location, then product.

        Args:
            location: Optional location name (e.g. "Freezer") or numeric ID; all locations
                      when omitted.
            freezer_only: Only freezer locations.
        """
        async with _get_client() as client:
            return await stock_by_location_data(client, location, freezer_only)

    @tool(READ_ONLY)
    async def stock_usage_stats_tool(product: NameOrId, days: int = 90) -> dict:
        """Summarize a product's purchases, consumption and opens over a window of days.

        Returns purchases (count, total amount, dates, total spent and average unit price
        over the purchases that have a price, with unpriced_purchases and
        total_spent_is_complete), consumes (count, amount, plus spoiled kept apart), opens,
        average daily use, the median and last gap in days between consume/open/purchase
        events, days since the last movement and the product's own current stock (a parent's
        child products count neither there nor in its bookings). Undone bookings and
        float-noise rows are ignored. Unlike stock_journal this is not limited to the 50
        most recent entries.

        Args:
            product: Product name or numeric product ID.
            days: Window in days (default 90, at most 3650).
        """
        async with _get_client() as client:
            return await stock_usage_stats_data(client, product, days)

    @tool(DESTRUCTIVE)
    async def stock_edit_entry_tool(
        entry_id: int,
        amount: float | None = None,
        best_before_date: str | None = None,
        price: float | None = None,
        purchased_date: str | None = None,
        location: NameOrId | None = None,
        open: bool | None = None,
    ) -> str:
        """Correct one stock entry: amount, dates, price, location or opened state.

        This rewrites stock history, so confirm with the user before using it.

        Only the fields given change. Find entry IDs with stock_entries. To remove stock use
        stock_consume; to reverse a booking use stock_undo. In the MCP server the edit is
        coordinated with the other stock tools; if the entry was changed by something else
        (a recipe consumption, the Grocy UI) between reading and writing, nothing is written
        and the error asks to list the entries again and retry. Entry IDs are not stable
        (any booking, including undo and inventory, can replace or split entries), so take
        the ID from a fresh stock_entries call.

        Args:
            entry_id: Stock entry ID (from stock_entries).
            amount: New amount of this entry, in the product's stock unit (greater than
                0).
            best_before_date: New best-before date, YYYY-MM-DD.
            price: New price per stock unit.
            purchased_date: New purchase date, YYYY-MM-DD.
            location: New location name or numeric ID.
            open: Mark the entry as opened (true) or unopened (false).
        """
        async with _get_client() as client:
            return await stock_edit_entry(
                client, entry_id, amount, best_before_date, price, purchased_date, location, open
            )

    @tool(IDEMPOTENT)
    async def stock_undo_tool(booking_id: int, whole_transaction: bool = False) -> str:
        """Reverse a stock booking, e.g. an add or consume made by mistake.

        The booking ID is the number in brackets on each line of stock_journal. This
        rewrites stock history, so confirm with the user before using it. Undoing a consume
        brings the unit back as a new stock entry with a new entry ID (not the old one), so list
        the entries again with stock_entries before editing it.

        Undoing an add removes the whole stock entry it went to: also other adds with the same
        details, which Grocy keeps as one entry, and only what is left of it after a part was
        consumed or split off by opening. When the amount removed differs from the
        booking's, the reply reports it.

        Undoing the transfer of a whole stock entry, also one that an opening made, brings it back
        at the product's default location instead of where it was, and an opened one as unopened.
        When an entry is in several parts, or some of it was consumed or opened since, the undo of
        a transfer or an opening can also change the wrong part, leave it opened or leave a
        negative amount. The reply then gives the right amount for each place and lists the entries
        as they are now, to be corrected with stock_edit_entry.

        With `whole_transaction`, every booking of the same transaction that is not undone yet
        is undone. One consume, transfer or opening can touch several stock entries, and a
        consumed recipe books each ingredient, all in one transaction; stock_journal shows which
        bookings belong together. The reply lists the bookings undone. Grocy undoes them one by
        one, newest first, and stops at the first it cannot undo, such as one whose stock entry
        was edited or transferred since; the error then lists what was undone and what was not. A
        product that the recipe produces is booked apart, and Grocy cannot undo that booking; take
        it out with stock_consume.

        Args:
            booking_id: Booking ID from stock_journal.
            whole_transaction: Also undo the other bookings of the same transaction (default
                               false).
        """
        async with _get_client() as client:
            return await stock_undo(client, booking_id, whole_transaction)

    @tool(DESTRUCTIVE)
    async def stock_transfer_tool(
        product: NameOrId,
        amount: float,
        to_location: NameOrId,
        from_location: NameOrId | None = None,
        entry_id: int | None = None,
    ) -> str:
        """Move stock of a product to a different storage location.

        Grocy needs the source location. Without `from_location`, the single location that
        currently holds stock is used; if the stock is spread over several locations the
        error lists them, and `from_location` must be given.

        To move one particular entry (e.g. the pack that is due first), give its `entry_id`
        from stock_entries; its location is the source. Entry IDs change with every booking,
        so list the entries right before.

        Args:
            product: Product name (e.g. "Milk") or numeric product ID.
            amount: Quantity to transfer, in the product's stock unit.
            to_location: Destination location name (e.g. "Fridge") or numeric location
                ID.
            from_location: Optional source location name or numeric ID.
            entry_id: Optional stock entry to take the stock from, from stock_entries.
        """
        async with _get_client() as client:
            return await stock_transfer(
                client, product, amount, to_location, from_location, entry_id
            )

    @tool(IDEMPOTENT)
    async def stock_inventory_tool(
        product: NameOrId,
        new_amount: float,
        opened_amount: float | None = None,
        price: float | None = None,
        best_before_date: str | None = None,
        location_id: int | None = None,
        location: NameOrId | None = None,
        purchased_date: str | None = None,
        shopping_location_id: int | None = None,
        shopping_location: NameOrId | None = None,
        note: str | None = None,
    ) -> str:
        """Correct the stock level for a product by setting an absolute quantity.

        Use this when the actual count differs from the amount in Grocy, e.g. after a manual
        count. This replaces the current amount, not adds to it.

        When the amount goes up Grocy adds the difference as a new stock entry, and
        `price`, `best_before_date`, `location` (or `location_id`), `purchased_date`,
        `shopping_location` (or `shopping_location_id`) and `note` apply to it as they do in
        stock_add; without them Grocy uses the product's last price and store, its default
        best-before days (its default days after freezing when the location given is a
        freezer), its default location and today as the purchase date. When the amount goes
        down or stays the same they are not used, and the reply reports it; a location or store
        ID that does not exist is refused even then.

        When the amount goes down Grocy chooses the units itself: those at the product's
        default consume location first, if it has one, then opened ones, then the earliest
        best-before date, then the earliest purchase date (`location` does not choose them).
        The reply names the locations that lost stock; to take stock from one specific
        location use stock_consume with from_location instead. Give `opened_amount` for the
        right split: 2 in all with 1 opened leaves one unopened and one opened pack. The
        reply always shows the resulting unopened and opened amounts. An inventory that is
        only partly carried out is an error that lists what was written, such as the amount
        set but fewer units opened than `opened_amount`, or more, since Grocy cannot un-open
        units.

        For a product with tare weight handling the amounts are net, the container left out,
        and a `new_amount` of 0 empties one. Grocy cannot open such a
        product, so an `opened_amount` above 0 is refused for it.

        Args:
            product: Product name (e.g. "Milk") or numeric product ID.
            new_amount: The corrected total stock quantity, in the product's stock unit.
            opened_amount: Optional number of units that should be opened, from 0 to
                `new_amount`.
            price: Optional price per stock unit of the stock the inventory adds.
            best_before_date: Optional best-before date of the stock the inventory adds,
                YYYY-MM-DD.
            location_id: Optional location ID for the stock the inventory adds (e.g. the
                freezer), instead of the product's default location.
            location: Optional location name or numeric ID, instead of `location_id`
                (not both).
            purchased_date: Optional purchase date of the stock the inventory adds, YYYY-MM-DD.
            shopping_location_id: Optional store (shopping location) ID of the stock the
                inventory adds; catalog_list with shopping_locations lists the IDs.
            shopping_location: Optional store name or numeric ID, instead of
                `shopping_location_id` (not both); catalog_list with shopping_locations
                lists the stores.
            note: Optional note stored on the stock entry the inventory adds (e.g. "found in
                the cellar"); it shows in Grocy's stock entries and in stock_entries.
        """
        async with _get_client() as client:
            return await stock_inventory(
                client,
                product,
                new_amount,
                opened_amount,
                price=price,
                best_before_date=best_before_date,
                location_id=location_id,
                location=location,
                purchased_date=purchased_date,
                shopping_location_id=shopping_location_id,
                shopping_location=shopping_location,
                note=note,
            )

    @tool(DESTRUCTIVE)
    async def stock_open_tool(product: NameOrId, amount: float = 1.0) -> str:
        """Mark stock units as opened (e.g. an opened bottle of milk).

        If there is not enough unopened stock, nothing is changed and the error states the
        unopened and opened amounts.

        Grocy cannot open products with tare weight handling: for one, nothing is changed and
        the call fails; stock_edit_entry with open marks a stock entry opened.

        Args:
            product: Product name (e.g. "Milk") or numeric product ID.
            amount: Number of stock units to mark as opened (default 1).
        """
        async with _get_client() as client:
            return await stock_open(client, product, amount)

    @tool(READ_ONLY)
    async def stock_search_tool(query: str, include_userfields: bool = False) -> str:
        """Search for products by name substring or barcode.

        Returns matching product names and IDs. Use this when the exact product name is
        uncertain. For a direct barcode lookup with stock details, use stock_barcode
        instead.

        With `include_userfields` it also finds products by what is written in their userfields,
        such as a note, the name in another language or a link to a store. Upper and lower case
        count as the same there, and URL-encoded text, as in a link, is decoded. Products found
        that way name the userfield that matched.

        Args:
            query: Search string to match against product names and barcodes.
            include_userfields: Also match the query against userfield text.
        """
        async with _get_client() as client:
            return await stock_search(client, query, include_userfields)

    @tool(READ_ONLY)
    async def stock_barcode_tool(barcode: str) -> str:
        """Look up a product and its current stock level by exact barcode.

        Returns the product name and quantity in stock; for a parent product, the quantity
        counts its child products, and each child's own stock is listed. For partial or
        name-based searches, use stock_search instead.

        Args:
            barcode: The exact barcode string (e.g. "5000112637922").
        """
        async with _get_client() as client:
            return await stock_barcode(client, barcode)

    @tool(READ_ONLY)
    async def stock_journal_tool(product: NameOrId | None = None) -> str:
        """View recent stock transaction history.

        Shows the 50 most recent stock changes (purchases, consumption,
        transfers, inventory corrections), newest first (bookings in the same second are
        ordered by booking ID). Spoiled consumes are marked "(spoiled)", bookings that were
        undone "(undone)". Each line names the location, the price per stock unit ("price 1.5
        each") and the store of the booking, where Grocy recorded them. Optionally filter by
        product. The number in brackets on each line is the booking ID that stock_undo takes.
        Bookings that Grocy made in one transaction, which stock_undo can undo together, name the
        same booking, its first: "transaction of booking 385 (3 bookings)".

        Args:
            product: Optional product name or ID to filter by.
        """
        async with _get_client() as client:
            return await stock_journal(client, product)

    # ---------------------------------------------------------- Shopping list

    @tool(READ_ONLY)
    async def shopping_list_view_tool(list_id: int = 1) -> str:
        """View all items on a shopping list.

        Returns each item with its ID, product name, quantity, and optional note. An item
        ticked off has "(done)" after its name.
        Item IDs are needed for update and remove operations.

        catalog_list with shopping_lists shows the lists with their IDs; shopping_list_create,
        shopping_list_rename and shopping_list_delete create, rename and delete one.

        Args:
            list_id: Shopping list ID (default 1, which is the primary list).
        """
        async with _get_client() as client:
            return await shopping_list_view(client, list_id)

    @tool(ADDITIVE)
    async def shopping_list_add_tool(
        product: NameOrId | None = None,
        amount: float = 1.0,
        list_id: int = 1,
        note: str | None = None,
        skip_if_present: bool = False,
    ) -> str:
        """Add a product, or a free-text note-only line, to the shopping list.

        For things that have no Grocy product (e.g. "Spinach 300 g (Tue)") leave out
        `product` and give only `note`. The reply contains the new item ID. With
        `skip_if_present` nothing is added when the product (or an identical note) is
        already on the list, and the reply names the item that matched.

        Args:
            product: Product name (e.g. "Butter") or numeric product ID. Optional when
                `note` is given.
            amount: Quantity to buy, in the product's stock unit (default 1).
            list_id: Shopping list ID (default 1).
            note: Free-text note: a comment on a product ("salted"), or the whole line
                when there is no product.
            skip_if_present: Do nothing if the product (or identical note-only text) is
                already on this list.
        """
        async with _get_client() as client:
            return await shopping_list_add(client, product, amount, list_id, note, skip_if_present)

    @tool(IDEMPOTENT)
    async def shopping_list_update_tool(item_id: int, data: JsonObject) -> str:
        """Update fields on an existing shopping list item, or tick it off.

        Use shopping_list_view first to find the item_id.

        Args:
            item_id: The shopping list item ID (from shopping_list_view output).
            data: JSON object with fields to update. Supported fields include
                  "amount" (number, in the product's stock unit), "note" (string),
                  "product_id" (integer), "qu_id" (integer, the unit the item is shown in; the
                  amount stays in the stock unit), and "done" (1 ticks the item off, 0 unticks it).
                  Example: {"amount": 3, "note": "unsalted"}.
        """
        async with _get_client() as client:
            return await shopping_list_update(client, item_id, data)

    @tool(IDEMPOTENT)
    async def shopping_list_remove_tool(item_id: int) -> str:
        """Remove a single item from the shopping list.

        Use shopping_list_view first to find the item_id.

        Args:
            item_id: The shopping list item ID to remove.
        """
        async with _get_client() as client:
            return await shopping_list_remove(client, item_id)

    @tool(IDEMPOTENT)
    async def shopping_list_clear_tool(list_id: int = 1, done_only: bool = False) -> str:
        """Remove ALL items from a shopping list, or only those ticked off. This cannot be undone.

        Args:
            list_id: Shopping list ID to clear (default 1).
            done_only: Remove only the items ticked off (default false).
        """
        async with _get_client() as client:
            return await shopping_list_clear(client, list_id, done_only)

    @tool(ADDITIVE)
    async def shopping_list_create_tool(name: str, description: str | None = None) -> str:
        """Create a shopping list.

        Args:
            name: Name of the new list.
            description: Optional description.
        """
        async with _get_client() as client:
            return await shopping_list_create(client, name, description)

    @tool(IDEMPOTENT)
    async def shopping_list_rename_tool(list_id: int, name: str) -> str:
        """Rename a shopping list; its items stay.

        Args:
            list_id: Shopping list ID to rename, as catalog_list with shopping_lists shows it.
            name: The new name.
        """
        async with _get_client() as client:
            return await shopping_list_rename(client, list_id, name)

    @tool(IDEMPOTENT)
    async def shopping_list_delete_tool(list_id: int) -> str:
        """Delete a shopping list with ALL items on it. This cannot be undone.

        To keep the list and only empty it, use shopping_list_clear; to take one item off,
        shopping_list_remove. List 1, Grocy's default list, cannot be deleted. When Grocy's stock
        settings add products below their minimum to this list, choose another list there first,
        or recipe_consume is refused afterwards.

        Args:
            list_id: Shopping list ID to delete, as catalog_list with shopping_lists shows it.
        """
        async with _get_client() as client:
            return await shopping_list_delete(client, list_id)

    @tool(ADDITIVE)
    async def shopping_list_add_below_min_stock_tool(list_id: int = 1) -> str:
        """Add all products that are below their minimum stock level to the shopping list.

        This is a bulk operation: it scans all products and adds any that are below their
        configured minimum stock quantity.

        Args:
            list_id: Shopping list ID to add them to (default 1).
        """
        async with _get_client() as client:
            return await shopping_list_add_below_min_stock(client, list_id)

    @tool(IDEMPOTENT)
    async def shopping_list_set_amount_tool(item_id: int, amount: float) -> str:
        """Change the quantity for a shopping list item.

        A simpler alternative to shopping_list_update when only the amount changes.

        Args:
            item_id: The shopping list item ID (from shopping_list_view).
            amount: New quantity, in the product's stock unit.
        """
        async with _get_client() as client:
            return await shopping_list_set_amount(client, item_id, amount)

    @tool(IDEMPOTENT)
    async def shopping_list_set_note_tool(item_id: int, note: str) -> str:
        """Set or update the note on a shopping list item.

        A simpler alternative to shopping_list_update when only the note changes.

        Args:
            item_id: The shopping list item ID (from shopping_list_view).
            note: The new note text (e.g. "organic", "2 for 1 deal").
        """
        async with _get_client() as client:
            return await shopping_list_set_note(client, item_id, note)

    # ----------------------------------------------------------------- Recipe

    @tool(READ_ONLY)
    async def recipe_list_tool(
        description_length: DescriptionLength = LIST_DESCRIPTION_LENGTH,
        description_format: DescriptionFormat = "markdown",
    ) -> list[dict]:
        """List all recipes as Grocy stores them, with the start of each description.

        Use this to discover available recipes before checking fulfillment
        or consuming ingredients.

        Args:
            description_length: The most characters of each description, as one line of
                plain text (default 100; 0 leaves them out), or "full" for the whole
                description in description_format.
            description_format: Format of a whole description: "markdown" (the default),
                "plain" or "html", Grocy's own value.
        """
        async with _get_client() as client:
            return await recipe_list_data(client, description_length, description_format)

    @tool(READ_ONLY)
    async def recipe_details_tool(
        recipe: NameOrId, description_format: DescriptionFormat = "markdown"
    ) -> str:
        """Show full details for a recipe: servings, ingredients and description.

        The amounts are for the base servings; the desired servings are those that
        recipe_consume takes, and recipe_update sets both. Each ingredient has its amount,
        unit, note, group, stock settings and position ID, which recipe_update_ingredient and
        recipe_remove_ingredient take. Included recipes, whose ingredients count too, and the
        product the recipe makes are named. The description comes last, unindented, as
        recipe_update takes it back.

        Args:
            recipe: Recipe name (e.g. "Spaghetti Bolognese") or numeric recipe ID.
            description_format: Format of the description: "markdown" (the default),
                "plain" or "html", Grocy's own value. Markdown and plain text are converted
                from Grocy's HTML as far as they can express it: underline, colors, font sizes and
                alignment become plain text, an embedded video a link.
        """
        async with _get_client() as client:
            return await recipe_details(client, recipe, description_format)

    @tool(READ_ONLY)
    async def recipe_fulfillment_tool(recipe: NameOrId | None = None) -> str:
        """Check whether a recipe can be made with current stock, or list which recipes can.

        Reports whether all ingredients are available; if not, lists each missing
        product with its shortfall and whether the shopping list covers it.
        Without `recipe`, lists all recipes with their ID: those that can be made, then
        the others with how many products are missing, fewest first, and whether the
        shopping list covers them.

        Each recipe, and each ingredient in it, is checked on its own against the whole
        stock and shopping list, for the servings set in the recipe (desired_servings).
        An ingredient set in Grocy not to be checked for stock counts as available. A recipe
        with 0 servings has no amounts, so it cannot be made.

        Args:
            recipe: Recipe name (e.g. "Spaghetti Bolognese") or numeric recipe ID; leave out for
                all recipes.
        """
        async with _get_client() as client:
            return await recipe_fulfillment(client, recipe)

    @tool(DESTRUCTIVE)
    async def recipe_consume_tool(recipe: NameOrId, allow_partial: bool = False) -> str:
        """Consume stock for all ingredients of a recipe, as when it was cooked.

        Takes the amounts for the desired servings set in the recipe, whatever the meal plan has:
        recipe_details shows them, recipe_update sets them. A planned meal is not ticked off by
        it; meal_plan_update does that.

        When an ingredient is short, nothing is consumed and the shortfall is listed, unless
        `allow_partial` is set: Grocy itself deducts what is in stock of each ingredient and
        skips the rest without an error. Grocy checks each ingredient against the whole
        stock, so ingredients drawing on the same stock (one product in two rows, a parent
        product and its child) can each pass and still be short together.
        recipe_consume_preview shows what would be deducted. An ingredient set in Grocy not to be
        checked for stock never refuses; the result names it. A recipe with 0 servings has no
        amounts and is refused. When the recipe produces a product, Grocy books it, and the result
        reports it. When that product is inactive or set to have no stock of its own, nothing is
        consumed.

        Args:
            recipe: Recipe name (e.g. "Spaghetti Bolognese") or numeric recipe ID.
            allow_partial: Consume what is in stock even when ingredients are short.
        """
        async with _get_client() as client:
            return await recipe_consume(client, recipe, allow_partial)

    @tool(ADDITIVE, "shopping-list")
    async def recipe_add_to_shopping_list_tool(recipe: NameOrId, list_id: int = 1) -> str:
        """Put what a recipe needs beyond stock and the shopping lists on a list, in one step.

        Writes at once; recipe_add_to_shopping_list_preview shows the amounts first. The
        ingredients are added up per product at the recipe's desired servings, nested recipes
        included, and netted once against stock and all shopping lists, so a product in two
        rows is ordered once and a second run adds nothing. A parent product's stock, which holds
        its child products', counts once too: a child's need draws on its own stock, the parent's
        on what is left. Grocy's own "put missing products on shopping list" checks each row
        alone and puts new lines on list 1 only. A recipe set in Grocy not to check against the
        shopping list orders its whole shortfall, whatever the lists hold, as Grocy does, so each
        run adds it again. The ingredients of a recipe without base or desired servings above 0, or
        of a nested one without base servings above 0, have no amount and are not ordered; the reply
        names them.

        Args:
            recipe: Recipe name (e.g. "Spaghetti Bolognese") or numeric recipe ID.
            list_id: Shopping list to put the amounts on (default 1).
        """
        async with _get_client() as client:
            return await recipe_add_to_shopping_list(client, recipe, list_id)

    @tool(READ_ONLY, "shopping-list")
    async def recipe_add_to_shopping_list_preview_tool(recipe: NameOrId, list_id: int = 1) -> dict:
        """Preview what recipe_add_to_shopping_list would put on a list; writes nothing.

        Returns the actions it would write, each product with how its amount came about (needed, in
        stock, available to it, on the lists, to buy), the servings, whether the lists were
        counted, what was not counted, and warnings, worked out as recipe_add_to_shopping_list
        describes.
        Show the actions to the user, then pass the confirmed ones to
        workflow_meal_plan_shopping_apply.

        Args:
            recipe: Recipe name (e.g. "Spaghetti Bolognese") or numeric recipe ID.
            list_id: Shopping list the actions write to (default 1).
        """
        async with _get_client() as client:
            return await recipe_add_to_shopping_list_preview_data(client, recipe, list_id)

    @tool(ADDITIVE)
    async def recipe_create_tool(
        name: str,
        description: str = "",
        ingredients: JsonArray | None = None,
        description_format: DescriptionFormat = "markdown",
        base_servings: float | None = None,
    ) -> str:
        """Create a new recipe in Grocy.

        Args:
            name: Recipe name (e.g. "Banana Bread").
            description: Optional description or instructions for the recipe.
            ingredients: JSON array of ingredient objects. Each object should have
                         "product_id" (integer) and "amount" (number, in the
                         product's stock unit). Use stock_search to find product IDs.
                         Example: [{"product_id": 1, "amount": 2},
                         {"product_id": 5, "amount": 0.5}].
            description_format: Format of the given description: "markdown" (the default),
                "plain" (line breaks kept) or "html", stored as it is. Grocy keeps HTML.
            base_servings: Number of servings that the ingredient amounts are for (default 1);
                Grocy takes it for the desired servings too.
        """
        async with _get_client() as client:
            return await recipe_create(
                client,
                name,
                description,
                ingredients,
                description_format,
                base_servings=base_servings,
            )

    @tool(ADDITIVE)
    async def recipe_create_by_name_tool(
        name: str,
        description: str = "",
        ingredients: JsonArray | None = None,
        description_format: DescriptionFormat = "markdown",
        base_servings: float | None = None,
    ) -> str:
        """Create a recipe with ingredients specified by product name instead of ID.

        This is the easier alternative to recipe_create: products are given by their exact
        name or ID instead of only their ID. When one is not found, no recipe is created and the
        error lists the closest names.

        Args:
            name: Recipe name (e.g. "Banana Bread").
            description: Optional description or instructions.
            ingredients: JSON array of ingredient objects. Each should have
                         "product" (name or ID) and "amount" (number, in the
                         product's stock unit).
                         Example: [{"product": "Flour", "amount": 2},
                         {"product": "Banana", "amount": 3}].
            description_format: Format of the given description: "markdown" (the default),
                "plain" (line breaks kept) or "html", stored as it is. Grocy keeps HTML.
            base_servings: Number of servings that the ingredient amounts are for (default 1);
                Grocy takes it for the desired servings too.
        """
        async with _get_client() as client:
            return await recipe_create_by_name(
                client,
                name,
                description,
                ingredients,
                description_format,
                base_servings=base_servings,
            )

    @tool(ADDITIVE)
    async def recipe_copy_tool(recipe: NameOrId, name: str | None = None) -> str:
        """Copy a recipe into a new one, such as to make a variation of it.

        Grocy copies the description, picture, base servings, ingredients, nested recipes, the
        product the recipe produces and the setting not to check against the shopping list.
        Consuming the copy therefore adds that product to stock, as consuming the original does.
        An ingredient's setting to round up, which Grocy does not copy, is set on the copy
        afterwards. Userfields (of the recipe and its ingredients) and meal plan entries are not
        copied, and the desired servings start at the base servings. Both recipes name the same
        picture file: deleting the picture of one, in Grocy or with file_delete, removes it from
        the other too. Without a name, Grocy calls the copy "Copy of <name>" in its own
        language. Two recipes may have one name; a tool then asks for the ID. When something
        fails, a copy may be there all the same: the error names the check to make before copying
        again.

        Args:
            recipe: Exact recipe name or numeric recipe ID to copy.
            name: Optional name for the copy (e.g. "Vegan Lasagne" when copying "Lasagne").
        """
        async with _get_client() as client:
            return await recipe_copy(client, recipe, name)

    @tool(IDEMPOTENT)
    async def recipe_update_tool(
        recipe: NameOrId,
        name: str | None = None,
        description: str | None = None,
        description_format: DescriptionFormat = "markdown",
        desired_servings: float | None = None,
        base_servings: float | None = None,
        product: NameOrId | None = None,
        picture_file_name: str | None = None,
        not_check_shoppinglist: bool | None = None,
        clear: list[str] | None = None,
    ) -> str:
        """Update a recipe; only the fields given change.

        The amounts of the ingredients are for the base servings; Grocy scales them to the
        desired servings, which recipe_consume, recipe_fulfillment and
        recipe_add_to_shopping_list work with. Both stay as set until they are changed again,
        also in Grocy itself.

        Args:
            recipe: Current recipe name or ID to update.
            name: New name (omit to keep current).
            description: New description (omit to keep current). It replaces the whole
                description: to keep formatting Markdown cannot express, read it with
                `description_format` "html" and give it back as "html".
            description_format: Format of the given description: "markdown" (the default),
                "plain" (line breaks kept) or "html", stored as it is. Grocy keeps HTML.
            desired_servings: New number of servings to cook (greater than 0).
            base_servings: New number of servings that the ingredient amounts are for (greater
                than 0); the amounts and the desired servings stay as they are.
            product: Name or ID of the product the recipe makes: recipe_consume then adds 1 of
                its stock unit to stock for each serving.
            picture_file_name: Name of a picture that file_upload stored in the group
                recipepictures.
            not_check_shoppinglist: Whether recipe_add_to_shopping_list ignores what is on a
                list already and adds all that is missing in stock.
            clear: Names of what to empty: "description", "product" or "picture_file_name".
        """
        async with _get_client() as client:
            return await recipe_update(
                client,
                recipe,
                name,
                description,
                description_format,
                desired_servings=desired_servings,
                base_servings=base_servings,
                product=product,
                picture_file_name=picture_file_name,
                not_check_shoppinglist=not_check_shoppinglist,
                clear=clear,
            )

    @tool(IDEMPOTENT)
    async def recipe_delete_tool(recipe: NameOrId) -> str:
        """Delete a recipe with its ingredients. The meals planned with it, past ones too, go with
        it, and the reply lists their days. A recipe that another one includes is refused. This
        cannot be undone, so confirm with the user before using it.

        Args:
            recipe: Recipe name or numeric recipe ID.
        """
        async with _get_client() as client:
            return await recipe_delete(client, recipe)

    @tool(IDEMPOTENT)
    async def recipe_set_included_tool(
        recipe: NameOrId, included_recipe: NameOrId, servings: float = 1.0
    ) -> str:
        """Include one recipe in another, such as a dough in a pizza, or change or end that. The
        ingredients of the included recipe then count for the other one too: for its stock
        check, its shopping list and when it is consumed.

        Args:
            recipe: Name or ID of the recipe that includes the other one.
            included_recipe: Name or ID of the recipe to include.
            servings: Servings of the included recipe that the base servings of the other one
                need (default 1); 0 takes it out again. When the other recipe is itself
                included in a third, Grocy multiplies this by the servings the third one asks
                for, without dividing by the base servings.
        """
        async with _get_client() as client:
            return await recipe_set_included(client, recipe, included_recipe, servings=servings)

    @tool(ADDITIVE)
    async def recipe_add_ingredient_tool(
        recipe: NameOrId,
        product: NameOrId,
        amount: float = 1.0,
        note: str | None = None,
        ingredient_group: str | None = None,
        variable_amount: str | None = None,
        only_check_single_unit_in_stock: bool = False,
        not_check_stock_fulfillment: bool = False,
    ) -> str:
        """Add an ingredient to an existing recipe using the product name.

        Args:
            recipe: Recipe name or ID.
            product: Exact product name (e.g. "Flour") or numeric product ID.
            amount: Quantity needed for the recipe's base servings, in the product's stock unit
                (default 1).
            note: Optional note, such as "finely chopped".
            ingredient_group: Heading the ingredient is listed under, such as "Dough".
            variable_amount: Text shown in place of the amount, such as "to taste"; stock is
                still counted with the amount.
            only_check_single_unit_in_stock: Only check that some of the product is in stock,
                whatever the amount; consuming the recipe then takes nothing of it.
            not_check_stock_fulfillment: Do not check the stock for this ingredient; consuming
                the recipe still takes it.
        """
        async with _get_client() as client:
            return await recipe_add_ingredient(
                client,
                recipe,
                product,
                amount,
                note=note,
                ingredient_group=ingredient_group,
                variable_amount=variable_amount,
                only_check_single_unit_in_stock=only_check_single_unit_in_stock,
                not_check_stock_fulfillment=not_check_stock_fulfillment,
            )

    @tool(IDEMPOTENT)
    async def recipe_update_ingredient_tool(
        position_id: int,
        amount: float | None = None,
        product: NameOrId | None = None,
        note: str | None = None,
        ingredient_group: str | None = None,
        variable_amount: str | None = None,
        only_check_single_unit_in_stock: bool | None = None,
        not_check_stock_fulfillment: bool | None = None,
        clear: list[str] | None = None,
    ) -> str:
        """Change an ingredient of a recipe; only the fields given change.

        Args:
            position_id: The ingredient's position ID, as recipe_details shows it.
            amount: Quantity needed for the recipe's base servings, in the unit recipe_details
                shows for it.
            product: Name or ID of another product to use instead; the amount then counts in
                its stock unit, so give a new one if that differs. Naming the product it has sets
                its unit to the stock unit.
            note: Note, such as "finely chopped".
            ingredient_group: Heading the ingredient is listed under, such as "Dough".
            variable_amount: Text shown in place of the amount, such as "to taste"; stock is
                still counted with the amount.
            only_check_single_unit_in_stock: Only check that some of the product is in stock,
                whatever the amount; consuming the recipe then takes nothing of it. When this
                changes, the amount keeps its number and counts in the product's stock unit, so
                give a new one if that differs.
            not_check_stock_fulfillment: Do not check the stock for this ingredient; consuming
                the recipe still takes it.
            clear: Names of what to empty: "note", "ingredient_group" or "variable_amount".
        """
        async with _get_client() as client:
            return await recipe_update_ingredient(
                client,
                position_id,
                amount=amount,
                product=product,
                note=note,
                ingredient_group=ingredient_group,
                variable_amount=variable_amount,
                only_check_single_unit_in_stock=only_check_single_unit_in_stock,
                not_check_stock_fulfillment=not_check_stock_fulfillment,
                clear=clear,
            )

    @tool(IDEMPOTENT)
    async def recipe_remove_ingredient_tool(position_id: int) -> str:
        """Remove an ingredient from a recipe.

        Use recipe_details to see ingredient position IDs.

        Args:
            position_id: The recipe ingredient position ID to remove.
        """
        async with _get_client() as client:
            return await recipe_remove_ingredient(client, position_id)

    @tool(READ_ONLY)
    async def recipe_consume_preview_tool(recipe: NameOrId) -> str:
        """Preview what stock would be consumed without actually consuming.

        Shows each ingredient, the amount needed, and whether there is
        enough in stock, for the desired servings set in the recipe, which recipe_update sets. Use
        this before recipe_consume to verify.

        Args:
            recipe: Recipe name or ID.
        """
        async with _get_client() as client:
            return await recipe_consume_preview(client, recipe)

    # ---------------------------------------------------------------- Product

    @tool(READ_ONLY, "stock")
    async def product_list_tool(
        fields: list[str] | None = None,
        userfields_set: list[str] | None = None,
        userfields_match: dict[str, str] | None = None,
        userfields_contains: dict[str, str] | None = None,
    ) -> list[dict]:
        """List products with all their fields and userfields, filtered by userfield if asked.

        Each product has a 'userfields' object with the values of the userfields defined in
        Grocy; shop_ids and notes in the examples stand for any of them. Read-only.

        Args:
            fields: Optional keys to keep, e.g. ["id", "name",
                "userfields.shop_ids"]. All keys are returned when omitted.
            userfields_set: Optional userfield names that must be non-empty, e.g.
                ["shop_ids"] returns only products that have that value.
            userfields_match: Optional {userfield: value}; the value must equal one of
                the comma-separated tokens of the userfield (whitespace trimmed,
                case-insensitive). {"shop_ids": "19753"} finds the product with
                "19753,41377" or "19856, 19753" but not "119753".
            userfields_contains: Optional {userfield: text}; case-insensitive substring
                match (URL-encoded values are decoded), e.g. {"notes": "smoked"}.
        """
        async with _get_client() as client:
            return await product_list_data(
                client, fields, userfields_set, userfields_match, userfields_contains
            )

    @tool(READ_ONLY, "stock")
    async def product_details_tool(
        product: NameOrId, description_format: DescriptionFormat = "markdown"
    ) -> str:
        """Show a product's settings, barcodes, unit conversions and stock, items by name and ID.

        Gives its product group, default location, consume location and store, its parent or
        child products, its four quantity units (stock, purchase, consume, price), min stock
        amount, due type and default days, its settings for stock, minimums and freezing, its
        picture, its barcodes and its own unit conversions. For an active product it adds the
        amount in stock and opened, the next due date and the stock value, for a parent each
        with its active child products, the last and average price and when it was last
        purchased and used. Grocy keeps prices per stock unit; the price per price unit is
        derived from them. Grocy gives no stock details for an inactive product. For the stock
        per location and each child's own stock, use stock_info.

        Args:
            product: Product name (e.g. "Milk") or numeric product ID.
            description_format: Format of the description: "markdown" (the default),
                "plain" or "html", Grocy's own value. Markdown and plain text are converted
                from Grocy's HTML as far as they can express it: underline, colors, font sizes and
                alignment become plain text, an embedded video a link.
        """
        async with _get_client() as client:
            return await product_details(client, product, description_format)

    @tool(ADDITIVE, "stock")
    async def product_create_tool(
        name: str,
        stock_unit: NameOrId,
        location: NameOrId,
        product_group: NameOrId | None = None,
        default_best_before_days: int | None = None,
        min_stock_amount: float | None = None,
        userfields: dict[str, str | int | float | bool | None] | None = None,
        force: bool = False,
        default_consume_location: NameOrId | None = None,
        store: NameOrId | None = None,
        parent_product: NameOrId | None = None,
        description: str = "",
        description_format: DescriptionFormat = "markdown",
    ) -> dict:
        """Create a complete product in one call, checking unit, location and duplicates.

        The stock unit cannot be changed once a product has had stock, so settle name, unit
        and location first. Unit, location and product group are given by name or ID and
        must exist (the error lists the valid values). Before creating, existing products
        are searched for the same or a near-duplicate name (ignoring case and word order);
        if any are found nothing is created and the candidates are returned: use one of
        them, or set `force`.

        Args:
            name: Product name (e.g. "Milk, whole").
            stock_unit: Quantity unit name or ID used for stock, purchase, consume and
                price.
            location: Default location name or ID.
            product_group: Optional product group name or ID.
            default_best_before_days: Optional default best-before days (-1 = never
                expires).
            min_stock_amount: Optional minimum stock amount, in the stock unit.
            userfields: Optional {userfield: value}, e.g. {"shop_ids": "19753",
                "notes": "...", "organic": 1}. A null value means "not known" and is
                skipped.
            force: Create even if a near-duplicate name exists.
            default_consume_location: Optional name or ID of the location from which stock is
                used first.
            store: Optional name or ID of the default store, as catalog_list with
                shopping_locations lists them.
            parent_product: Optional name or ID of the product this one is a kind of.
            description: Optional description.
            description_format: Format of the given description: "markdown" (the default), "plain"
                (line breaks kept) or "html", stored as it is. Grocy keeps HTML.
        """
        async with _get_client() as client:
            return await product_create_data(
                client,
                name,
                stock_unit,
                location,
                product_group,
                default_best_before_days,
                min_stock_amount,
                userfields,
                force,
                default_consume_location=default_consume_location,
                store=store,
                parent_product=parent_product,
                description=description,
                description_format=description_format,
            )

    @tool(IDEMPOTENT, "stock")
    async def product_update_tool(
        product: NameOrId,
        name: str | None = None,
        description: str | None = None,
        description_format: DescriptionFormat = "markdown",
        product_group: NameOrId | None = None,
        location: NameOrId | None = None,
        default_consume_location: NameOrId | None = None,
        store: NameOrId | None = None,
        purchase_unit: NameOrId | None = None,
        consume_unit: NameOrId | None = None,
        price_unit: NameOrId | None = None,
        min_stock_amount: float | None = None,
        default_best_before_days: int | None = None,
        default_best_before_days_after_open: int | None = None,
        default_best_before_days_after_freezing: int | None = None,
        default_best_before_days_after_thawing: int | None = None,
        due_type: str | None = None,
        parent_product: NameOrId | None = None,
        picture_file_name: str | None = None,
        userfields: dict[str, str | int | float | bool | None] | None = None,
        active: bool | None = None,
        clear: list[str] | None = None,
    ) -> str:
        """Change a product; only the fields given change.

        Items are given by name or ID and must exist (the error lists the valid values). A unit
        other than the stock unit is refused as long as Grocy cannot convert it, as it would
        take 1 for 1: the error explains the call of product_set_unit_conversion to make. The
        stock unit cannot be changed here, as that converts the product's amounts everywhere.

        Args:
            product: Product name or numeric ID.
            name: Optional new name.
            description: Optional new description. It replaces the whole description: to keep
                formatting Markdown cannot express, read it with `description_format` "html" and
                give it back as "html".
            description_format: Format of the given description: "markdown" (the default), "plain"
                (line breaks kept) or "html", stored as it is. Grocy keeps HTML.
            product_group: Product group name or ID.
            location: Name or ID of the default location, where new stock goes.
            default_consume_location: Name or ID of the location from which stock is used
                first.
            store: Name or ID of the default store, as catalog_list with shopping_locations
                lists them.
            purchase_unit: Name or ID of the quantity unit the product is bought in; it needs a
                conversion to the stock unit.
            consume_unit: Name or ID of the quantity unit Grocy offers for consuming; it needs
                a conversion to the stock unit.
            price_unit: Name or ID of the quantity unit Grocy shows prices for; it needs a
                conversion to the stock unit.
            min_stock_amount: Minimum stock amount, in the stock unit; 0 for none.
            default_best_before_days: Days that new stock keeps when no date is given; 0 means
                due today, -1 never.
            default_best_before_days_after_open: Days it keeps once opened; 0 leaves the date
                as it was.
            default_best_before_days_after_freezing: Days it keeps once frozen, -1 for never
                due; 0 leaves the date as it was on a transfer to a freezer. New stock added
                without a date is due after these days, with 0 today, if a freezer is named as
                its location; otherwise the days for new stock count.
            default_best_before_days_after_thawing: Days it keeps once thawed; 0 leaves the
                date as it was.
            due_type: "best-before" (still fine after the date) or "expiration" (not to be used
                after it).
            parent_product: Name or ID of the product this one is a kind of. Grocy knows one
                level only: neither may the parent have a parent, nor this product children.
            picture_file_name: Name of a picture that file_upload stored in the group
                productpictures.
            userfields: Userfields to set as {userfield: value}, e.g. {"organic": 1}; null
                empties one, and the others stay.
            active: False retires the product: Grocy no longer offers it, while its history and
                the recipes with it stay. Refused as long as some is in stock. True brings it
                back.
            clear: Names of what to empty: "description", "product_group",
                "default_consume_location", "store", "parent_product" or "picture_file_name".
        """
        async with _get_client() as client:
            return await product_update(
                client,
                product,
                name=name,
                description=description,
                description_format=description_format,
                product_group=product_group,
                location=location,
                default_consume_location=default_consume_location,
                store=store,
                purchase_unit=purchase_unit,
                consume_unit=consume_unit,
                price_unit=price_unit,
                min_stock_amount=min_stock_amount,
                default_best_before_days=default_best_before_days,
                default_best_before_days_after_open=default_best_before_days_after_open,
                default_best_before_days_after_freezing=default_best_before_days_after_freezing,
                default_best_before_days_after_thawing=default_best_before_days_after_thawing,
                due_type=due_type,
                parent_product=parent_product,
                picture_file_name=picture_file_name,
                userfields=userfields,
                active=active,
                clear=clear,
            )

    @tool(ADDITIVE, "stock")
    async def product_add_barcode_tool(
        product: NameOrId,
        barcode: str,
        amount: float | None = None,
        unit: NameOrId | None = None,
        store: NameOrId | None = None,
        note: str | None = None,
    ) -> str:
        """Add a barcode to a product, so that stock_barcode and Grocy's scanner find it. A
        barcode belongs to one product only; one in use is refused, naming its product.

        Args:
            product: Product name or numeric ID.
            barcode: The exact barcode string (e.g. "5000112637922").
            amount: The amount in the package with this barcode, which Grocy fills in when it
                is scanned.
            unit: Name or ID of the quantity unit `amount` is in, the stock unit when omitted;
                it needs a conversion to the stock unit.
            store: Name or ID of the store that sells it, as catalog_list with
                shopping_locations lists them.
            note: Optional note.
        """
        async with _get_client() as client:
            return await product_add_barcode(
                client, product, barcode, amount=amount, unit=unit, store=store, note=note
            )

    @tool(IDEMPOTENT, "stock")
    async def product_remove_barcode_tool(barcode: str) -> str:
        """Remove a barcode from the product it belongs to; product_details shows a product's
        barcodes.

        Args:
            barcode: The exact barcode string (e.g. "5000112637922").
        """
        async with _get_client() as client:
            return await product_remove_barcode(client, barcode)

    @tool(IDEMPOTENT, "stock")
    async def product_set_unit_conversion_tool(
        product: NameOrId, from_unit: NameOrId, factor: float, to_unit: NameOrId | None = None
    ) -> str:
        """Set a unit conversion of one product, such as 1 pack = 6 pieces.

        Creates the conversion or changes its factor; Grocy keeps the inverse itself.

        Args:
            product: Product name or numeric ID.
            from_unit: The unit converted, by name or ID, e.g. "Pack".
            factor: Size of 1 `from_unit` in the other unit, e.g. 6.
            to_unit: The unit converted to, by name or ID (default: the product's stock unit).
        """
        async with _get_client() as client:
            return await product_set_unit_conversion(client, product, from_unit, factor, to_unit)

    @tool(IDEMPOTENT, "stock")
    async def product_remove_unit_conversion_tool(
        product: NameOrId, from_unit: NameOrId, to_unit: NameOrId | None = None
    ) -> str:
        """Remove a unit conversion of one product, and with it the inverse.

        A conversion for all products between the two units stays and applies again. Refused while
        an amount of the product is given in a unit that would have no conversion to the stock unit
        any more, such as its purchase unit, a barcode or a recipe ingredient, or its parent product is
        kept in such a unit.

        Args:
            product: Product name or numeric ID.
            from_unit: One unit of the conversion, by name or ID, e.g. "Pack".
            to_unit: The other unit, by name or ID (default: the product's stock unit).
        """
        async with _get_client() as client:
            return await product_remove_unit_conversion(client, product, from_unit, to_unit)

    @tool(ADDITIVE, "stock")
    async def product_copy_tool(product: NameOrId, name: str | None = None) -> dict:
        """Copy a product's definition into a new product. Requires Grocy 4.7.1 or newer.

        Copies the product's settings (group, locations, quantity units, best-before defaults,
        parent product and the rest) and its product-specific unit conversions. Stock, barcodes
        and userfields are not copied. Without a name, Grocy calls the copy "Copy of <name>" in
        its own language. If renaming fails, the copy is kept and the error gives its ID:
        rename it with product_update instead of copying again.

        Args:
            product: Product name or ID to copy.
            name: Optional name for the copy (e.g. "Oat milk" when copying "Milk").
        """
        async with _get_client() as client:
            return await product_copy_data(client, product, name)

    @tool(READ_ONLY, "stock")
    async def product_merge_preview_tool(
        product_to_keep: NameOrId, product_to_remove: NameOrId
    ) -> str:
        """Show what merging a duplicate product into another moves and deletes; changes nothing.

        Lists what product_merge would move to `product_to_keep` (stock, stock journal, barcodes,
        unit conversions, recipes, meal plan entries and shopping list entries) and the settings
        and userfields of `product_to_remove` that would be deleted with it and are different on
        `product_to_keep`. It is refused in the cases that product_merge lists, with what to change
        first.

        Args:
            product_to_keep: Exact name or ID of the product that stays.
            product_to_remove: Exact name or ID of the duplicate, which the merge would delete.
        """
        async with _get_client() as client:
            return await product_merge_preview(client, product_to_keep, product_to_remove)

    @tool(DESTRUCTIVE, "stock")
    async def product_merge_tool(product_to_keep: NameOrId, product_to_remove: NameOrId) -> str:
        """Merge a duplicate product into another and delete the duplicate. This cannot be undone.

        Before using it, ask the user which product to keep and show the reply of
        product_merge_preview. Grocy moves the stock, stock journal, barcodes, unit conversions,
        recipes, meal plan entries and shopping list entries of `product_to_remove` to
        `product_to_keep` and deletes `product_to_remove` with its settings and userfields;
        `product_to_keep` keeps its own.

        A merge that Grocy would get wrong is refused before anything is changed, with the
        change to make first: products with different stock units, unit conversions of
        `product_to_remove` that could change those of `product_to_keep`, a barcode whose amount
        could change, a duplicate that has child products or that a chore consumes, stock for a
        product set to have none of its own, and an inactive product. When Grocy refuses the merge,
        nothing is changed either.

        Args:
            product_to_keep: Exact name or ID of the product that stays.
            product_to_remove: Exact name or ID of the duplicate, which is deleted.
        """
        async with _get_client() as client:
            return await product_merge(client, product_to_keep, product_to_remove)

    @tool(READ_ONLY_OPEN_WORLD, "stock")
    async def product_barcode_lookup_tool(barcode: str) -> str:
        """Ask Grocy's external barcode lookup plugin what it knows about a barcode.

        Grocy makes the request, to the plugin's source on the internet (Open Food Facts for
        OpenFoodFactsBarcodeLookupPlugin), and creates nothing. The reply gives the name and
        image URL the plugin found, or reports that it found nothing. The Open Food Facts plugin
        looks up only the digits of a barcode and drops its other characters, and it also
        reports nothing found when its site answers with an error. The location and units in
        the reply are set by the plugin: the plugins Grocy ships take Grocy's presets for a new
        product, or else the first location and unit, not data of the item. Names from public
        databases can be poor, partial or in another language: settle the name, unit and
        location with the user before product_create, then add the barcode with
        product_add_barcode. It does not look at Grocy's own products: stock_barcode finds a
        barcode Grocy already knows. The key's user needs the permission to edit master data,
        and Grocy needs a lookup plugin configured (STOCK_BARCODE_LOOKUP_PLUGIN).

        Args:
            barcode: The exact barcode string (e.g. "5000112637922").
        """
        async with _get_client() as client:
            return await product_barcode_lookup(client, barcode)

    # ------------------------------------------------------------------ Chore

    @tool(READ_ONLY)
    async def chore_list_tool() -> str:
        """List all chores with their IDs, next scheduled execution time and whose turn it is.

        Use this to see what chores exist and when they are due next. Retired chores are left out.
        """
        async with _get_client() as client:
            return await chore_list(client)

    @tool(READ_ONLY)
    async def chore_overdue_tool() -> str:
        """List chores that are past their scheduled execution time, and whose turn it is.

        Returns only chores where the next execution time is in the past.
        """
        async with _get_client() as client:
            return await chore_overdue(client)

    @tool(READ_ONLY)
    async def chore_details_tool(chore: NameOrId) -> str:
        """Show a chore: its schedule, when it was done last and by whom, when it is due next,
        whose turn it is and which product it takes from stock.

        Args:
            chore: Chore name (e.g. "Vacuum living room") or numeric chore ID.
        """
        async with _get_client() as client:
            return await chore_details(client, chore)

    @tool(DESTRUCTIVE)
    async def chore_execute_tool(
        chore: NameOrId,
        done_by: int | None = None,
        tracked_time: str | None = None,
        skip: bool = False,
    ) -> str:
        """Mark a chore as done, or skip its next date.

        This records an execution and advances the next scheduled time from it. A chore that
        consumes a product takes it from stock; if too little is there, Grocy consumes nothing but
        records the chore as done all the same, and the error reports it.

        Args:
            chore: Chore name (e.g. "Vacuum living room") or numeric chore ID.
            done_by: Optional Grocy user ID of the person who did the chore, as system_user_list
                lists them; when omitted, Grocy records the API key's user. An ID that no user
                has, also 0, is refused.
            tracked_time: When it was done, now when omitted. A date such as "2026-12-19", or
                a date and time such as "2026-12-19 18:00" in Grocy's local time; one with Z
                or an offset such as "2026-12-19T17:00:00Z" is converted to it. A chore Grocy
                tracks by date only keeps the day.
            skip: Pass over the next date without marking the chore as done; `tracked_time` is
                then the date it was due unless given; today's date there passes over all the
                dates an overdue chore has missed. The reply gives the next due date, which
                stays the same for an "adaptive" chore done less than twice. The next turn
                follows from `done_by`, so give the user who was to do it. A chore without a
                schedule has none to skip, and Grocy takes the chore's product from stock for a
                skipped date too; to only move a date use chore_update.
        """
        async with _get_client() as client:
            return await chore_execute(client, chore, done_by, tracked_time, skip)

    @tool(DESTRUCTIVE)
    async def chore_undo_tool(chore: NameOrId) -> str:
        """Undo the most recent execution of a chore, or the most recent skip.

        Takes back the last recorded execution; the reply gives the next due date.
        Grocy keeps the later date of a weekly chore that was done or skipped before that; set
        the old one with chore_update. Stock that the chore took stays taken, and a next
        date that had been moved with chore_update is not moved again.

        Args:
            chore: Chore name (e.g. "Vacuum living room") or numeric chore ID.
        """
        async with _get_client() as client:
            return await chore_undo(client, chore)

    @tool(ADDITIVE)
    async def chore_create_tool(
        name: str,
        period_type: str = "manually",
        period_interval: int = 1,
        weekdays: list[str] | None = None,
        day_of_month: int | None = None,
        start_date: str | None = None,
        description: str = "",
        assignment_type: str = "no-assignment",
        assigned_to: list[int] | None = None,
        product: NameOrId | None = None,
        product_amount: float | None = None,
    ) -> str:
        """Create a new chore in Grocy, optionally on a schedule.

        Example, every other Monday: `period_type` weekly, `period_interval` 2, `weekdays`
        monday.

        Args:
            name: Name for the chore (e.g. "Clean bathroom").
            period_type: "manually" (no schedule), "hourly", "daily", "weekly",
                "monthly", "yearly" or "adaptive" (from how often it was done before).
            period_interval: Repeat every this many hours, days, weeks, months or years.
            weekdays: English day names; required for "weekly".
            day_of_month: 1 to 31; required for "monthly".
            start_date: First due date (YYYY-MM-DD); now on the Grocy server when
                omitted.
            description: Optional description.
            assignment_type: The way Grocy chooses who is next among `assigned_to`: "no-assignment"
                (nobody), "in-alphabetical-order" (in turn, by name), "who-least-did-first" or
                "random". With one user, each of the last three is always that one.
            assigned_to: IDs of the Grocy users the chore is shared among, as system_user_list
                lists them. An ID that no user has is refused. Without the permission
                USERS_READ only the key's own ID can be checked, and any other is refused.
            product: Optional name or ID of a product that the chore takes from stock each time
                it is done; needs `product_amount`.
            product_amount: The amount of `product` it takes, in the product's stock unit.
        """
        async with _get_client() as client:
            return await chore_create(
                client,
                name,
                period_type,
                period_interval,
                weekdays,
                day_of_month,
                start_date,
                description,
                assignment_type=assignment_type,
                assigned_to=assigned_to,
                product=product,
                product_amount=product_amount,
            )

    @tool(DESTRUCTIVE)
    async def chore_update_tool(
        chore: NameOrId,
        name: str | None = None,
        period_type: str | None = None,
        period_interval: int | None = None,
        weekdays: list[str] | None = None,
        day_of_month: int | None = None,
        start_date: str | None = None,
        description: str | None = None,
        assignment_type: str | None = None,
        assigned_to: list[int] | None = None,
        rescheduled_date: str | None = None,
        reassigned_to: int | None = None,
        product: NameOrId | None = None,
        product_amount: float | None = None,
        active: bool | None = None,
        clear: list[str] | None = None,
    ) -> str:
        """Change a chore; only the fields given change.

        For a single exception to the schedule use `rescheduled_date` and `reassigned_to`: they
        hold for the next time only, and Grocy forgets them once the chore is done or skipped.
        When something about who does the chore changes, Grocy chooses again whose turn it is;
        chore_details shows the result.

        Args:
            chore: Chore name (e.g. "Vacuum living room") or numeric chore ID.
            name: Optional new name.
            period_type: Optional new kind of schedule: "manually" (no schedule), "hourly",
                "daily", "weekly", "monthly", "yearly" or "adaptive" (from how often it was
                done before).
            period_interval: Optional: repeat every this many hours, days, weeks, months or
                years. It stays when only `period_type` changes.
            weekdays: English day names, which replace the days before; for "weekly" only, and
                required when a chore becomes weekly.
            day_of_month: 1 to 31; for "monthly" only, and required when a chore becomes
                monthly.
            start_date: Optional new start (YYYY-MM-DD), at the same time of day as before. It
                is the due date of a chore never done yet, and gives a yearly one its day of
                the year; otherwise the next date follows from when the chore was done last.
            description: Optional new description.
            assignment_type: Optional: how Grocy chooses who is next among `assigned_to`:
                "no-assignment" (nobody), "in-alphabetical-order" (in turn, by name),
                "who-least-did-first" or "random". With one user, each of the last three is
                always that one.
            assigned_to: IDs of the Grocy users the chore is shared among, as system_user_list
                lists them; they replace those before. An ID that no user has is refused.
                Without the permission USERS_READ only the key's own ID can be checked, and any
                other is refused.
            rescheduled_date: Move the next time only: a date such as "2026-12-30", or a date
                and time such as "2026-12-30 18:00" in Grocy's local time.
            reassigned_to: ID of the Grocy user who does it the next time only.
            product: Optional name or ID of a product that the chore takes from stock each time
                it is done; needs `product_amount`.
            product_amount: The amount of `product` it takes, in the product's stock unit. Alone,
                it changes the amount of the product the chore has.
            active: False retires the chore: it is no longer due nor listed, and keeps its
                history. Its name and ID still work here, to bring it back with true.
            clear: Names of what to empty: "description", "rescheduled_date", "reassigned_to"
                or "product".
        """
        async with _get_client() as client:
            return await chore_update(
                client,
                chore,
                name=name,
                period_type=period_type,
                period_interval=period_interval,
                weekdays=weekdays,
                day_of_month=day_of_month,
                start_date=start_date,
                description=description,
                assignment_type=assignment_type,
                assigned_to=assigned_to,
                rescheduled_date=rescheduled_date,
                reassigned_to=reassigned_to,
                product=product,
                product_amount=product_amount,
                active=active,
                clear=clear,
            )

    # --------------------------------------------------------------- Location

    @tool(READ_ONLY, "stock")
    async def location_list_tool() -> str:
        """List all storage locations in Grocy.

        Shows location names, IDs, and whether each is a freezer or retired (inactive).
        """
        async with _get_client() as client:
            return await location_list(client)

    @tool(ADDITIVE, "stock")
    async def location_create_tool(
        name: str, is_freezer: bool = False, description: str = ""
    ) -> str:
        """Create a new storage location.

        Args:
            name: Location name (e.g. "Pantry", "Garage fridge").
            is_freezer: Whether this location is a freezer (default false).
            description: Optional description.
        """
        async with _get_client() as client:
            return await location_create(client, name, is_freezer, description)

    @tool(IDEMPOTENT, "stock")
    async def location_update_tool(
        location: NameOrId,
        name: str | None = None,
        is_freezer: bool | None = None,
        description: str | None = None,
        active: bool | None = None,
    ) -> str:
        """Change a storage location; only the fields given change.

        Args:
            location: Location name or numeric ID.
            name: Optional new name.
            is_freezer: Whether this location is a freezer.
            description: Optional new description; "" empties it.
            active: False retires the location: Grocy no longer offers it, and stock that lies
                there stays, but can no longer be transferred, so move it first. True brings it
                back.
        """
        async with _get_client() as client:
            return await location_update(
                client,
                location,
                name=name,
                is_freezer=is_freezer,
                description=description,
                active=active,
            )

    # ------------------------------------------------------------------- Task

    @tool(READ_ONLY)
    async def task_list_tool(show_done: bool = False) -> str:
        """List tasks (to-do items separate from chores), with the start of each description.

        By default shows only incomplete tasks.

        Args:
            show_done: Also include completed tasks.
        """
        async with _get_client() as client:
            return await task_list(client, show_done)

    @tool(ADDITIVE)
    async def task_create_tool(
        name: str,
        due_date: str | None = None,
        assigned_to: int | None = None,
        description: str = "",
        category: NameOrId | None = None,
    ) -> str:
        """Create a new task.

        Args:
            name: Task description (e.g. "Buy birthday present").
            due_date: Optional due date in YYYY-MM-DD format.
            assigned_to: Optional ID of the Grocy user to assign the task to, as
                system_user_list lists them. An ID that no user has is refused. Without the
                permission USERS_READ only the key's own ID can be checked, and any other is
                refused.
            description: Optional longer description or notes.
            category: Optional name or ID of a task category, as catalog_list with
                task_categories lists them.
        """
        async with _get_client() as client:
            return await task_create(
                client, name, due_date, assigned_to, description, category=category
            )

    @tool(IDEMPOTENT)
    async def task_update_tool(
        task_id: int,
        name: str | None = None,
        due_date: str | None = None,
        assigned_to: int | None = None,
        description: str | None = None,
        category: NameOrId | None = None,
        clear: list[str] | None = None,
    ) -> str:
        """Change a task; only the fields given change. To tick it off use task_complete.

        Args:
            task_id: The task ID (from task_list output).
            name: Optional new name.
            due_date: Optional new due date in YYYY-MM-DD format.
            assigned_to: Optional ID of the Grocy user to assign the task to, as
                system_user_list lists them. An ID that no user has is refused. Without the
                permission USERS_READ only the key's own ID can be checked, and any other is
                refused.
            description: Optional new description or notes.
            category: Optional name or ID of another task category, as catalog_list with
                task_categories lists them.
            clear: Names of what to empty: "due_date", "assigned_to", "category" or
                "description".
        """
        async with _get_client() as client:
            return await task_update(
                client,
                task_id,
                name=name,
                due_date=due_date,
                assigned_to=assigned_to,
                description=description,
                category=category,
                clear=clear,
            )

    @tool(IDEMPOTENT)
    async def task_complete_tool(task_id: int, done_time: str | None = None) -> str:
        """Mark a task as done.

        Args:
            task_id: The task ID (from task_list output).
            done_time: When it was done, now when omitted. A date and time such as
                "2026-12-19 18:00" is Grocy's local time; one with Z or an offset such as
                "2026-12-19T17:00:00Z" is converted to it.
        """
        async with _get_client() as client:
            return await task_complete(client, task_id, done_time)

    @tool(IDEMPOTENT)
    async def task_undo_tool(task_id: int) -> str:
        """Mark a task as not completed.

        Args:
            task_id: The task ID to undo.
        """
        async with _get_client() as client:
            return await task_undo(client, task_id)

    @tool(IDEMPOTENT)
    async def task_delete_tool(task_id: int) -> str:
        """Delete a task. This cannot be undone.

        Args:
            task_id: The task ID to delete.
        """
        async with _get_client() as client:
            return await task_delete(client, task_id)

    # -------------------------------------------------------------- Meal plan

    @tool(READ_ONLY)
    async def meal_plan_list_tool() -> str:
        """List all meal plan entries sorted by date.

        Shows scheduled meals with their dates, recipe or product names, servings and notes. A
        meal that is ticked off is marked "(done)".
        """
        async with _get_client() as client:
            return await meal_plan_list(client)

    @tool(ADDITIVE)
    async def meal_plan_add_tool(
        day: str,
        recipe: NameOrId | None = None,
        note: str = "",
        type: str = "",
        servings: float | None = None,
        section_id: int | None = None,
        product: NameOrId | None = None,
        product_amount: float | None = None,
    ) -> str:
        """Add an entry to the meal plan.

        Specify a recipe, a product or a free-text note; a note can also go with either. A
        recipe is planned at `servings`, or at its base servings, as Grocy's own form plans it.

        Args:
            day: Date in YYYY-MM-DD format (e.g. "2026-04-05").
            recipe: Optional recipe name or ID to schedule.
            note: Optional free-text note (e.g. "Eat out" or "Leftovers").
            type: Optional entry type (e.g. "recipe", "note"); from what is given when
                omitted.
            servings: Servings to plan the recipe at; the recipe's base servings when
                omitted.
            section_id: Optional meal-plan section, such as breakfast, by the ID that
                catalog_list with meal_plan_sections shows.
            product: Optional name or ID of a product to plan instead of a recipe; needs
                `product_amount`.
            product_amount: The amount of `product`, in its stock unit.
        """
        async with _get_client() as client:
            return await meal_plan_add(
                client,
                day,
                recipe,
                note,
                type,
                servings=servings,
                section_id=section_id,
                product=product,
                product_amount=product_amount,
            )

    @tool(IDEMPOTENT)
    async def meal_plan_update_tool(
        entry_id: int,
        done: bool | None = None,
        servings: float | None = None,
        day: str | None = None,
        note: str | None = None,
        section_id: int | None = None,
        product_amount: float | None = None,
    ) -> str:
        """Tick off a planned meal, or change its servings, amount, day, note or section.

        Only the fields given change. meal_plan_add_to_shopping_list and
        workflow_meal_plan_shopping_preview count every meal from today on that is not done, so
        tick one off when it was cooked or eaten. That takes nothing from stock: recipe_consume
        does, for the servings set in the recipe, not those planned here.

        Args:
            entry_id: The meal plan entry ID (from meal_plan_list output).
            done: Mark the meal as done (true) or not done (false).
            servings: New servings of a planned recipe (greater than 0); a note or a planned
                product has none.
            day: New date, YYYY-MM-DD.
            note: New note; an empty text removes it.
            section_id: New meal-plan section, by the ID that catalog_list with
                meal_plan_sections shows; -1 for none.
            product_amount: New amount of a planned product, in its stock unit (greater than
                0).
        """
        async with _get_client() as client:
            return await meal_plan_update(
                client,
                entry_id,
                done=done,
                servings=servings,
                day=day,
                note=note,
                section_id=section_id,
                product_amount=product_amount,
            )

    @tool(IDEMPOTENT)
    async def meal_plan_remove_tool(entry_id: int) -> str:
        """Remove an entry from the meal plan.

        Args:
            entry_id: The meal plan entry ID (from meal_plan_list output).
        """
        async with _get_client() as client:
            return await meal_plan_remove(client, entry_id)

    @tool(ADDITIVE, "shopping-list")
    async def meal_plan_add_to_shopping_list_tool(
        start_date: str | None = None,
        end_date: str | None = None,
        list_id: int = 1,
    ) -> str:
        """Put what the planned meals need beyond stock on a shopping list, in one step.

        Writes at once; to show the amounts first and write exactly those, use
        workflow_meal_plan_shopping_preview and workflow_meal_plan_shopping_apply.
        Adds up what every meal in the window that is not done needs, at its servings,
        planned products included, and nets it once against stock and all shopping lists, so
        meals sharing a product are covered and a second run adds nothing. Grocy's own "put
        missing products on shopping list" checks each ingredient alone and orders too little
        when meals share a product. A parent product's stock, which holds its child products',
        is shared out once too: a child's need draws on its own stock, the parent's on what is
        left.

        Args:
            start_date: First day (YYYY-MM-DD); today on the Grocy server when omitted. Days
                before today are left out.
            end_date: Last day (YYYY-MM-DD); the end of the plan when omitted.
            list_id: Shopping list to put the amounts on (default 1).
        """
        async with _get_client() as client:
            return await meal_plan_add_to_shopping_list(client, start_date, end_date, list_id)

    @tool(READ_ONLY)
    async def meal_plan_summary_tool(
        start_date: str | None = None,
        end_date: str | None = None,
        section_id: int | None = None,
    ) -> dict:
        """Summarize the meal plan over a date range, with recipe, product and section names.

        Each entry also shows whether it is done and the planned servings of a recipe.

        Args:
            start_date: Optional start date filter in YYYY-MM-DD format.
            end_date: Optional end date filter in YYYY-MM-DD format.
            section_id: Optional meal-plan section filter, by the ID that catalog_list with
                meal_plan_sections shows.
        """
        async with _get_client() as client:
            return await meal_plan_summary_data(client, start_date, end_date, section_id)

    @tool(ADDITIVE)
    async def meal_plan_section_create_tool(name: str, sort_number: int | None = None) -> str:
        """Create a meal plan section, such as "Lunch".

        Args:
            name: Name of the new section.
            sort_number: Optional place among the sections; a lower number comes first.
        """
        async with _get_client() as client:
            return await meal_plan_section_create(client, name, sort_number)

    @tool(IDEMPOTENT)
    async def meal_plan_section_delete_tool(section_id: int) -> str:
        """Delete a meal plan section. This cannot be undone.

        Its meal plan entries stay on their days, without a section.

        Args:
            section_id: Meal-plan section ID to delete, as catalog_list with meal_plan_sections
                shows it.
        """
        async with _get_client() as client:
            return await meal_plan_section_delete(client, section_id)

    # ---------------------------------------------------------------- Catalog

    @tool(READ_ONLY, "stock", "product", "shopping-list", "meal-plan", "task")
    async def catalog_list_tool(entity: str, query: str | None = None) -> list[dict]:
        """List the records of a catalog entity: the shopping lists, stores, units and the like.

        Catalog entities: shopping_lists, shopping_locations, quantity_units,
        quantity_unit_conversions, product_groups, task_categories, meal_plan_sections,
        products_last_purchased and products_average_price. Products, recipes, chores,
        locations and tasks have tools and commands of their own.

        Args:
            entity: Catalog entity, as Grocy names it, e.g. shopping_lists.
            query: Optional text a record must hold in one of its fields.
        """
        async with _get_client() as client:
            return await catalog_list_data(client, entity, query)

    @tool(READ_ONLY)
    async def catalog_details_tool(entity: str, obj_id: int) -> dict:
        """Show one record of a catalog entity.

        Args:
            entity: Catalog entity, as Grocy names it, e.g. shopping_lists.
            obj_id: Record ID.
        """
        async with _get_client() as client:
            return await catalog_details_data(client, entity, obj_id)

    @tool(ADDITIVE, "stock", "product")
    async def catalog_create_tool(entity: str, data: JsonObject) -> str:
        """Create a record in a catalog entity, e.g. a product group or a unit.

        For a shopping list, a meal plan section or a product's unit conversion, use
        shopping_list_create, meal_plan_section_create or product_set_unit_conversion.

        Args:
            entity: Catalog entity that can be written, e.g. product_groups;
                products_last_purchased and products_average_price are read-only.
            data: JSON object of the new record's fields, e.g. {"name": "Spices"}. A
                quantity_unit_conversions record sets how many of one unit another is: with
                {"from_qu_id": 3, "to_qu_id": 2, "factor": 6} 1 of unit 3 is 6 of unit 2, for
                all products, or with a "product_id" for that one only.
        """
        async with _get_client() as client:
            return await catalog_create(client, entity, data)

    @tool(IDEMPOTENT)
    async def catalog_update_tool(entity: str, obj_id: int, data: JsonObject) -> str:
        """Update a record in a catalog entity; only the fields given change.

        To rename a shopping list or change a product's unit conversion, use shopping_list_rename
        or product_set_unit_conversion.

        Args:
            entity: Catalog entity that can be written, e.g. product_groups;
                products_last_purchased and products_average_price are read-only.
            obj_id: Record ID.
            data: JSON object of the fields to change, e.g. {"name": "Herbs"}. {"active": 0}
                retires a record, which Grocy then no longer offers but which stays where it is
                used; shopping_lists, meal_plan_sections and quantity_unit_conversions have no
                such field.
        """
        async with _get_client() as client:
            return await catalog_update(client, entity, obj_id, data)

    # ---------------------------------------------------------------- Battery

    @tool(READ_ONLY)
    async def battery_list_tool() -> list[dict]:
        """List batteries with their next estimated charge time."""
        async with _get_client() as client:
            return await battery_list_data(client)

    @tool(READ_ONLY)
    async def battery_details_tool(battery: NameOrId) -> dict:
        """Show a battery: when it was last charged, how often, and when it is due next.

        Args:
            battery: Battery name or numeric battery ID.
        """
        async with _get_client() as client:
            return await battery_details_data(client, battery)

    @tool(READ_ONLY)
    async def battery_due_tool(days: int = 7) -> list[dict]:
        """List batteries due for charging within the next days.

        Args:
            days: Days ahead that count as due (default 7).
        """
        async with _get_client() as client:
            return await battery_due_data(client, days)

    @tool(READ_ONLY)
    async def battery_overdue_tool() -> list[dict]:
        """List batteries that are already overdue for charging."""
        async with _get_client() as client:
            return await battery_overdue_data(client)

    @tool(ADDITIVE)
    async def battery_charge_tool(battery: NameOrId, tracked_time: str | None = None) -> str:
        """Track a battery charge cycle.

        Args:
            battery: Battery name or numeric battery ID.
            tracked_time: When it was charged, now when omitted. A date and time such as
                "2026-12-20 18:00" is Grocy's local time; one with Z or an offset such as
                "2026-12-20T17:00:00Z" is converted to it.
        """
        async with _get_client() as client:
            return await battery_charge(client, battery, tracked_time)

    @tool(READ_ONLY)
    async def battery_history_tool(battery: NameOrId) -> list[dict]:
        """List a battery's charge cycles, newest first.

        Args:
            battery: Battery name or numeric battery ID.
        """
        async with _get_client() as client:
            return await battery_history_data(client, battery)

    @tool(IDEMPOTENT)
    async def battery_undo_cycle_tool(cycle_id: int) -> str:
        """Undo a tracked battery charge cycle.

        Args:
            cycle_id: Charge-cycle ID, as battery_history lists it.
        """
        async with _get_client() as client:
            return await battery_undo_cycle(client, cycle_id)

    @tool(ADDITIVE)
    async def battery_create_tool(
        name: str,
        used_in: str = "",
        charge_interval_days: int = 0,
        description: str = "",
    ) -> str:
        """Create a battery.

        Args:
            name: Battery name.
            used_in: Optional text naming the device that uses the battery.
            charge_interval_days: Days between charges; 0 (the default) tracks no interval.
            description: Optional description.
        """
        async with _get_client() as client:
            return await battery_create(client, name, used_in, charge_interval_days, description)

    @tool(IDEMPOTENT)
    async def battery_update_tool(
        battery: NameOrId,
        name: str | None = None,
        used_in: str | None = None,
        charge_interval_days: int | None = None,
        description: str | None = None,
        active: bool | None = None,
    ) -> str:
        """Update a battery; only the fields given change.

        Args:
            battery: Battery name or numeric battery ID.
            name: Optional new name.
            used_in: Optional new text naming the device that uses the battery.
            charge_interval_days: Optional new number of days between charges; 0 tracks none.
            description: Optional new description.
            active: False retires the battery: it is no longer due nor listed, and keeps its
                history. Its name and ID still work here, to bring it back with true.
        """
        async with _get_client() as client:
            return await battery_update(
                client, battery, name, used_in, charge_interval_days, description, active=active
            )

    # -------------------------------------------------------------- Equipment

    @tool(READ_ONLY)
    async def equipment_list_tool(
        description_length: DescriptionLength = LIST_DESCRIPTION_LENGTH,
        description_format: DescriptionFormat = "markdown",
    ) -> list[dict]:
        """List equipment as Grocy stores it, with the start of each description.

        Args:
            description_length: The most characters of each description, as one line of
                plain text (default 100; 0 leaves them out), or "full" for the whole
                description in description_format.
            description_format: Format of a whole description: "markdown" (the default),
                "plain" or "html", Grocy's own value.
        """
        async with _get_client() as client:
            return await equipment_list_data(client, description_length, description_format)

    @tool(READ_ONLY)
    async def equipment_details_tool(
        equipment: NameOrId, description_format: DescriptionFormat = "markdown"
    ) -> dict:
        """Show an equipment item with its description.

        Args:
            equipment: Equipment name or numeric ID.
            description_format: Format of the description: "markdown" (the default),
                "plain" or "html", Grocy's own value. Markdown and plain text are
                converted from Grocy's HTML as far as they can express it: underline,
                colors, font sizes and alignment become plain text, an embedded video a
                link.
        """
        async with _get_client() as client:
            return await equipment_details_data(client, equipment, description_format)

    @tool(ADDITIVE)
    async def equipment_create_tool(
        name: str,
        description: str = "",
        description_format: DescriptionFormat = "markdown",
    ) -> str:
        """Create an equipment item.

        Args:
            name: Equipment name, unique in Grocy.
            description: Optional description.
            description_format: Format of the given description: "markdown" (the default),
                "plain" (line breaks kept) or "html", stored as it is. Grocy keeps HTML.
        """
        async with _get_client() as client:
            return await equipment_create(client, name, description, description_format)

    @tool(IDEMPOTENT)
    async def equipment_update_tool(
        equipment: NameOrId,
        name: str | None = None,
        description: str | None = None,
        description_format: DescriptionFormat = "markdown",
        instruction_manual_file_name: str | None = None,
    ) -> str:
        """Update an equipment item.

        Args:
            equipment: Equipment name or numeric ID.
            name: Optional new name.
            description: Optional new description. It replaces the whole description: to
                keep formatting Markdown cannot express, read it with `description_format`
                "html" and give it back as "html".
            description_format: Format of the given description: "markdown" (the default),
                "plain" (line breaks kept) or "html", stored as it is. Grocy keeps HTML.
            instruction_manual_file_name: Name of a manual that file_upload stored in the group
                equipmentmanuals; "" takes it off.
        """
        async with _get_client() as client:
            return await equipment_update(
                client,
                equipment,
                name,
                description,
                description_format,
                instruction_manual_file_name=instruction_manual_file_name,
            )

    @tool(IDEMPOTENT)
    async def equipment_delete_tool(equipment: NameOrId) -> str:
        """Delete an equipment item. This cannot be undone.

        Its manual stays in Grocy's files, in the group equipmentmanuals.

        Args:
            equipment: Equipment name or numeric ID.
        """
        async with _get_client() as client:
            return await equipment_delete(client, equipment)

    # --------------------------------------------------------------- Calendar

    @tool(READ_ONLY)
    async def calendar_summary_tool(
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> dict:
        """Show what is planned: tasks, chores, batteries and meals, in one read-only view.

        Args:
            start_date: Optional start date filter (YYYY-MM-DD, inclusive).
            end_date: Optional end date filter (YYYY-MM-DD, inclusive).
        """
        async with _get_client() as client:
            return await calendar_summary_data(client, start_date, end_date)

    @tool(READ_ONLY)
    async def calendar_ical_tool() -> dict:
        """Show Grocy's calendar as raw iCal."""
        async with _get_client() as client:
            return {"content": await calendar_ical(client)}

    @tool(ADDITIVE)
    async def calendar_sharing_link_tool() -> dict:
        """Give the public link to Grocy's iCal calendar, creating it when there is none.

        Whoever has the link can read the calendar without logging in.
        """
        async with _get_client() as client:
            return await client.get_calendar_sharing_link()

    # ------------------------------------------------------------------- File

    @tool(READ_ONLY)
    async def file_download_tool(
        group: str,
        file_name: str,
        force_picture: bool = False,
        best_fit_width: int | None = None,
        best_fit_height: int | None = None,
    ) -> dict:
        """Download a file that Grocy stores, e.g. a product picture.

        The tool returns the content base64-encoded; the command writes it to a file.

        Args:
            group: Grocy file group, e.g. productpictures or recipepictures.
            file_name: File name as the record holds it, such as picture_file_name in
                product_list or recipe_list.
            force_picture: Serve the file as a picture even if Grocy would not.
            best_fit_width: Optional width to scale a picture down to.
            best_fit_height: Optional height to scale a picture down to.
        """
        async with _get_client() as client:
            return await file_download_data(
                client, group, file_name, force_picture, best_fit_width, best_fit_height
            )

    @tool(ADDITIVE, "stock", "product", "recipe", "equipment")
    async def file_upload_tool(group: str, file_name: str, content_base64: str) -> dict:
        """Upload a file for Grocy to store, e.g. a product picture.

        This only stores the file. It shows once its name is set in a record:
        `picture_file_name` of product_update or recipe_update, `instruction_manual_file_name`
        of equipment_update. A name that is already taken in the group is refused.

        Args:
            group: Grocy file group, e.g. productpictures or recipepictures.
            file_name: File name to store it under.
            content_base64: The file's content, base64-encoded.
        """
        async with _get_client() as client:
            return await file_upload_data(client, group, file_name, content_base64)

    @tool(IDEMPOTENT)
    async def file_delete_tool(group: str, file_name: str) -> str:
        """Delete a file that Grocy stores.

        Args:
            group: Grocy file group, e.g. productpictures or recipepictures.
            file_name: File name as the record holds it, such as picture_file_name in
                product_list or recipe_list.
        """
        async with _get_client() as client:
            return await file_delete(client, group, file_name)

    # ------------------------------------------------------------------ Print

    @tool(ADDITIVE)
    async def print_stock_entry_label_tool(entry_id: int) -> str:
        """Print the label of a stock entry on Grocy's label printer.

        Args:
            entry_id: Stock entry ID, as stock_entries lists it.
        """
        async with _get_client() as client:
            return await print_stock_entry_label(client, entry_id)

    @tool(ADDITIVE)
    async def print_product_label_tool(product: NameOrId) -> str:
        """Print a product's label on Grocy's label printer.

        Args:
            product: Product name or numeric product ID.
        """
        async with _get_client() as client:
            return await print_product_label(client, product)

    @tool(ADDITIVE)
    async def print_recipe_label_tool(recipe: NameOrId) -> str:
        """Print a recipe's label on Grocy's label printer.

        Args:
            recipe: Recipe name or numeric recipe ID.
        """
        async with _get_client() as client:
            return await print_recipe_label(client, recipe)

    @tool(ADDITIVE)
    async def print_chore_label_tool(chore: NameOrId) -> str:
        """Print a chore's label on Grocy's label printer.

        Args:
            chore: Chore name or numeric chore ID.
        """
        async with _get_client() as client:
            return await print_chore_label(client, chore)

    @tool(ADDITIVE)
    async def print_battery_label_tool(battery: NameOrId) -> str:
        """Print a battery's label on Grocy's label printer.

        Args:
            battery: Battery name or numeric battery ID.
        """
        async with _get_client() as client:
            return await print_battery_label(client, battery)

    @tool(ADDITIVE)
    async def print_shopping_list_thermal_tool(list_id: int = 1) -> str:
        """Print a shopping list on Grocy's thermal printer.

        Args:
            list_id: Shopping list ID to print (default 1).
        """
        async with _get_client() as client:
            return await print_shopping_list_thermal(client, list_id)

    # --------------------------------------------------------------- Discover

    @tool(READ_ONLY)
    async def discover_candidates_tool(
        entity: str,
        query: str,
        limit: int = 10,
        description_length: int = LIST_DESCRIPTION_LENGTH,
    ) -> list[dict]:
        """Find products, recipes, chores, locations, tasks, equipment or catalog records by name.

        Finds the exact names the other tools and commands take. Candidates are ranked by
        name: the exact name first, then names that start with the query, names with a word
        that starts with it, names that hold it, and names spelled nearly like it; then items
        that hold it in another field. Each candidate's "match" names the kind of match.

        Args:
            entity: Entity to search: products, recipes, chores, locations, tasks,
                equipment or a catalog entity such as shopping_lists.
            query: Text to look for, by name first, then in any field.
            limit: The most candidates returned.
            description_length: The most characters of each description in a summary, as
                one line of plain text (default 100); 0 leaves them out.
        """
        async with _get_client() as client:
            return await discover_candidates_data(client, entity, query, limit, description_length)

    @tool(READ_ONLY)
    async def discover_describe_tool(entity: str) -> dict:
        """Describe a Grocy entity: whether it can be written, and the fields its records have.

        Args:
            entity: Grocy entity name, e.g. products or quantity_units.
        """
        async with _get_client() as client:
            return await discover_describe_data(client, entity)

    @tool(READ_ONLY)
    async def discover_fields_tool(entity: str) -> dict:
        """List the fields that the records of a Grocy entity have, with sample values.

        Args:
            entity: Grocy entity name, e.g. products or quantity_units.
        """
        async with _get_client() as client:
            return await discover_fields_data(client, entity)

    # ----------------------------------------------------------------- System

    @tool(READ_ONLY)
    async def system_info_tool() -> str:
        """Show Grocy server version, PHP version, SQLite version, time zone and local time.

        Useful for verifying connectivity and checking compatibility. Grocy's times, as the
        other tools and commands give them, are in this time zone without an offset; the
        local time defines now, today and yesterday for this Grocy.
        """
        async with _get_client() as client:
            return await system_info(client)

    @tool(READ_ONLY)
    async def system_user_list_tool() -> str:
        """List Grocy's users: ID, display name and username.

        These are the IDs that chore_execute takes as done_by, task_create as assigned_to and
        the entity tools in the user fields of tasks and chores and as obj_id of users.
        The API key's user needs the permission USERS_READ.
        """
        async with _get_client() as client:
            return await system_user_list(client)

    # ----------------------------------------------------------------- Entity

    @tool(READ_ONLY)
    async def entity_list_tool(
        entity: str,
        query: list[str] | None = None,
        order: str | None = None,
        limit: int | None = None,
        offset: int | None = None,
    ) -> str:
        """List the objects of a Grocy entity type, all or those that meet conditions.

        Reads any Grocy data table. Some entities are read-only views and cannot be changed
        with entity_create, entity_update or entity_delete: stock, stock_log,
        stock_current_locations, chores_log, products_last_purchased,
        products_average_price, quantity_unit_conversions_resolved, recipes_pos_resolved,
        battery_charge_cycles, product_barcodes_view and permission_hierarchy. Change stock
        with the stock_* tools (stock_add, stock_transfer, ...). Each line is the ID and the
        name, or the whole record where it has no name; entity_details shows one record in
        full.

        A condition is `field<op>value`: `=` equal, `!=` not equal, `<`, `>`, `<=`, `>=`
        compare, `~` contains (ignoring the case of A to Z), `!~` does not contain, `§`
        matches a regular expression; `field=null` finds the records where the field has no
        value. `!=`, `!~`, `<`, `>`, `<=` and `>=` never match a field without a value
        (null); ask for `field=null` separately. Grocy compares the value as text where a
        view computes the field, such as the amount of stock_current_locations, so
        `amount>1` finds nothing there.

        Args:
            entity: Entity type name. Common values: 'products', 'locations',
                'product_groups', 'quantity_units', 'shopping_list', 'recipes',
                'chores', 'batteries', 'tasks'.
            query: Optional conditions, all of which an object meets, e.g.
                ["product_id=12", "amount>1"]. discover_fields lists the fields.
            order: Optional field to sort by, `field` or `field:desc`, e.g.
                "row_created_timestamp:desc".
            limit: Optional most objects to list.
            offset: Optional number of objects to skip first, e.g. for the next page.
        """
        async with _get_client() as client:
            return await entity_list(client, entity, query, order, limit, offset)

    @tool(READ_ONLY)
    async def entity_details_tool(entity: str, obj_id: int) -> dict:
        """Show one object of any Grocy entity type with all its fields and userfields.

        Returns the record as Grocy stores it, e.g. a product barcode, a recipe ingredient
        (recipes_pos) or a stock_log entry.

        Args:
            entity: Entity type name (e.g. 'product_barcodes', 'recipes_pos', 'stock_log').
            obj_id: The object ID (use entity_list to find IDs).
        """
        async with _get_client() as client:
            return await entity_details_data(client, entity, obj_id)

    @tool(ADDITIVE)
    async def entity_create_tool(entity: str, data: JsonObject) -> str:
        """Create a new object of any Grocy entity type.

        Use the create command of the entity's own group where there is one, such as
        product_create, recipe_create or chore_create: it checks what is given, which Grocy
        hardly does.

        Args:
            entity: Entity type name (e.g. 'products', 'locations', 'tasks').
            data: JSON object with fields for the new entity. Required fields vary by
                entity type. Example for products: {"name": "Oat Milk"}. Example for
                locations: {"name": "Pantry", "is_freezer": 0}. A value is never an object or a
                list: another record is given by its ID, as in category_id. A user ID in the fields
                of a task or chore must be an existing user's, or null or "" for nobody;
                `assignment_config` of chores takes several, such as "1,2". Without the permission
                USERS_READ only the key's own ID is accepted.
        """
        async with _get_client() as client:
            return await entity_create(client, entity, data)

    @tool(IDEMPOTENT)
    async def entity_update_tool(entity: str, obj_id: int, data: JsonObject) -> str:
        """Update an existing Grocy entity object by its ID.

        Only the fields given in `data` change; other fields are left as-is. Read-only views
        such as 'stock' (listed by entity_list) cannot be updated; use the stock_* tools for
        stock. A 'userfields' key is rejected: use entity_set_userfields for userfields. This
        reaches every record in Grocy without the checks of the other tools, so use the update
        command of the entity's own group where there is one, such as shopping_list_update for
        an item on a shopping list, task_update, chore_update, product_update or
        recipe_update_ingredient. Only settings that those do not have are left to this one.
        Changing qu_id_stock of a product converts its amounts everywhere but in
        min_stock_amount.

        Args:
            entity: Entity type name (e.g. 'products', 'locations').
            obj_id: The object ID to update (use entity_list to find IDs).
            data: JSON object with fields to update. Example: {"name": "Updated Name",
                "description": "New desc"}. A value is never an object or a list: another record
                is given by its ID, as in category_id. A user ID in the fields of a task or chore
                must be an existing user's, or null or "" for nobody; `assignment_config` of chores
                takes several, such as "1,2". Without the permission USERS_READ only the key's own
                ID is accepted.
        """
        async with _get_client() as client:
            return await entity_update(client, entity, obj_id, data)

    @tool(IDEMPOTENT)
    async def entity_delete_tool(entity: str, obj_id: int) -> str:
        """Delete a Grocy entity object by its ID. This cannot be undone.

        This reaches every record in Grocy, and Grocy does not check whether others use it. So
        use the command of the entity's own group where there is one, such as task_delete,
        shopping_list_delete, meal_plan_section_delete, equipment_delete, recipe_delete,
        product_remove_unit_conversion or product_remove_barcode, and retire a product,
        chore, battery, location, store or unit rather than delete it, with `active` of its
        update command: deleting a product also deletes its stock, its history and its place in
        every recipe, and deleting a chore or battery its history.

        Args:
            entity: Entity type name (e.g. 'products', 'locations').
            obj_id: The object ID to delete (use entity_list to find IDs).
        """
        async with _get_client() as client:
            return await entity_delete(client, entity, obj_id)

    @tool(IDEMPOTENT)
    async def entity_set_userfields_tool(entity: str, obj_id: int, data: JsonObject) -> str:
        """Set userfield values on an existing Grocy entity object.

        This is for custom userfields only (the ones configured under Manage master data >
        Userfields in Grocy), not for regular entity fields: use entity_update for those.
        Userfield names are passed without any 'userfield_' prefix. Only the userfields
        given in `data` change.

        Args:
            entity: Entity type name (e.g. 'products', 'locations').
            obj_id: The object ID to update (use entity_list to find IDs). For the entity
                users it is a user ID, as system_user_list lists them: one that no user has is
                refused, and without the permission USERS_READ only the key's own is accepted.
            data: JSON object of userfield name -> value. Example: {"notes": "Prefer
                paprika flavour"}.
        """
        async with _get_client() as client:
            return await entity_set_userfields(client, entity, obj_id, data)

    # --------------------------------------------------------------- Workflow

    @tool(READ_ONLY, "stock")
    async def workflow_match_products_preview_tool(items: JsonArray) -> list[dict]:
        """Preview product matches for normalized external items.

        Use this when an LLM or another client has already converted a receipt,
        chat message, or image into a normalized item list and Grocy product
        IDs are needed before applying stock changes.

        An item is `matched` only by the exact barcode or name of one product. When
        its label is only a part of a name, or fits several products, it is
        `ambiguous`, with the products as candidates to confirm with the user, also
        when there is only one.

        Args:
            items: JSON array of items, each with label (what the item is called) and
                optionally quantity (default 1), unit_text, barcode and note. An item with any
                other field is refused. Example: [{"label": "whole milk", "quantity": 2,
                "unit_text": "cartons", "barcode": "5000112637922"}].
        """
        async with _get_client() as client:
            return await workflow_match_products_preview_data(client, items)

    @tool(READ_ONLY, "stock")
    async def workflow_stock_intake_preview_tool(items: JsonArray) -> list[dict]:
        """Preview Grocy stock additions for normalized external items.

        This uses the same matching contract as workflow_match_products_preview,
        but is named for the common \"I bought these groceries\" workflow.

        Args:
            items: JSON array of items, each with label (what the item is called) and
                optionally quantity (default 1), unit_text, barcode and note. An item with any
                other field is refused. Example: [{"label": "whole milk", "quantity": 2,
                "unit_text": "cartons", "barcode": "5000112637922"}].
        """
        async with _get_client() as client:
            return await workflow_stock_intake_preview_data(client, items)

    @tool(ADDITIVE, "stock")
    async def workflow_stock_intake_apply_tool(items: JsonArray) -> dict:
        """Apply confirmed stock additions using explicit Grocy product IDs.

        Apply only confirmed IDs from a prior preview step. Names are not resolved. Items
        are added in order; at the first that fails it stops, and its error names the items
        already added, which must not be sent again, and the items not attempted (positions
        counted from 0).

        Args:
            items: JSON array of confirmed apply items, each with product_id and amount (in
                the product's stock unit), and optionally price (per stock unit),
                best_before_date and purchased_date (YYYY-MM-DD), location_id,
                shopping_location_id and note.
                Example: [{"product_id": 39, "amount": 1, "price": 15.5}].
        """
        async with _get_client() as client:
            return await workflow_stock_intake_apply_data(client, items)

    @tool(DESTRUCTIVE, "stock")
    async def workflow_stock_apply_tool(actions: JsonArray) -> dict:
        """Apply several stock actions in one call: consume, open, inventory and transfer.

        Use this after the user confirms a batch (e.g. a stock check-in) instead of calling
        the single-product tools or commands one after another. Actions run in the order
        given. A failing action does not abort the others: each gets its own result with ok
        true/false and a message or error, and applied_count and failed_count give
        the totals.

        Args:
            actions: JSON array; each item has "action" and "product" (name or ID):
                {"action": "consume", "product": "Milk", "amount": 1,
                 "from_location": "Freezer", "spoiled": false}  (last two optional)
                {"action": "open", "product": "Milk", "amount": 1}  (amount defaults to 1)
                {"action": "inventory", "product": "Milk", "new_amount": 2,
                 "opened_amount": 1}  (optional, as for stock_inventory: opened_amount,
                 price, best_before_date, location or location_id, purchased_date,
                 shopping_location or shopping_location_id, note)
                {"action": "transfer", "product": "Milk", "amount": 1,
                 "to_location": "Freezer", "from_location": "Fridge"}  (from_location optional)
                Amounts are in the product's stock unit. Locations and stores are given by name
                or ID too. At most 100 actions.
        """
        async with _get_client() as client:
            return await workflow_stock_apply_data(client, actions)

    @tool(READ_ONLY, "shopping-list")
    async def workflow_shopping_reconcile_preview_tool(
        items: JsonArray, list_id: int = 1
    ) -> list[dict]:
        """Preview shopping-list removals and amount updates after a purchase.

        Given confirmed Grocy product IDs for what was purchased, it proposes explicit
        shopping-item actions without applying them.

        Args:
            items: JSON array of confirmed apply items, each with product_id and amount (in
                the product's stock unit).
            list_id: Shopping list ID to reconcile against.
        """
        async with _get_client() as client:
            return await workflow_shopping_reconcile_preview_data(client, items, list_id)

    @tool(IDEMPOTENT, "shopping-list")
    async def workflow_shopping_reconcile_apply_tool(actions: JsonArray) -> dict:
        """Apply explicit shopping-list reconciliation actions from a preview step.

        Actions run in order; at the first that fails it stops, and its error names the
        actions already applied, which must not be sent again, and the actions not attempted
        (positions counted from 0).

        Args:
            actions: JSON array of action objects from the "actions" lists returned by
                workflow_shopping_reconcile_preview. They can be passed unchanged.
        """
        async with _get_client() as client:
            return await workflow_shopping_reconcile_apply_data(client, actions)

    @tool(READ_ONLY, "meal-plan", "shopping-list")
    async def workflow_meal_plan_shopping_preview_tool(
        start_date: str | None = None,
        end_date: str | None = None,
        list_id: int = 1,
    ) -> dict:
        """Preview what the planned meals need beyond stock and the shopping lists; writes nothing.

        Adds up per product what every meal in the window that is not marked done needs, at its
        servings, nested recipes and planned products included, and nets it once against stock
        and what all shopping lists hold (ticked lines too). Stock and list lines that meals
        before the window will use are held back; days before today are left out. Ingredients
        set not to be checked for stock are left out; one that only needs some in stock is
        ordered, in its recipe amount, only when nothing is left. A parent product's stock,
        which holds its child products', is shared out once too: a child's need draws on its own
        stock, the parent's on what is left. A recipe's "do not check against the shopping list"
        setting does not apply. Show the actions to the user, then pass the confirmed ones to
        workflow_meal_plan_shopping_apply.

        Returns `actions` (add a line, or raise an open line), `products` with each product's
        needed, in_stock, held_back, available, on_lists and to_buy amounts in its stock
        unit, `not_counted` with the ingredients of each recipe that have no amount, as it has
        no base or desired servings above 0 or a nested one no base servings above 0, and
        `warnings`, such as meals planned at 1 serving.

        Args:
            start_date: First day (YYYY-MM-DD); today on the Grocy server when omitted.
            end_date: Last day (YYYY-MM-DD); the end of the plan when omitted.
            list_id: Shopping list the actions write to (default 1).
        """
        async with _get_client() as client:
            return await workflow_meal_plan_shopping_preview_data(
                client, start_date, end_date, list_id
            )

    @tool(ADDITIVE, "meal-plan", "shopping-list")
    async def workflow_meal_plan_shopping_apply_tool(actions: JsonArray) -> dict:
        """Write the confirmed actions of workflow_meal_plan_shopping_preview exactly.

        Nothing is worked out again; actions can be left out before they are passed. An
        action whose line changed since the preview is refused, so preview again. Actions
        run in order; at the first that fails it stops, and its error names the actions
        already applied, which must not be sent again, and the actions not attempted
        (positions counted from 0).

        Args:
            actions: JSON array of action objects from the preview's "actions". They can
                be passed unchanged.
        """
        async with _get_client() as client:
            return await workflow_meal_plan_shopping_apply_data(client, actions)

    if toolsets is not None:
        mcp.enable(tags={"core", *toolsets}, only=True)
    return mcp


def main() -> None:
    """Entry point for the grocy-mcp MCP server."""
    parser = argparse.ArgumentParser(description="Grocy MCP server")
    parser.add_argument("--version", action="version", version=f"grocy-mcp-ng {__version__}")
    parser.add_argument(
        "--grocy-url",
        help="Grocy instance URL, such as https://grocy.example.com (also GROCY_URL or the config "
        "file)",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default="stdio",
        help="Transport mechanism (default: stdio)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="Port for streamable-http transport (default: 8000)",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help=(
            "Bind address for streamable-http transport (default: 127.0.0.1, this machine only; "
            "0.0.0.0 for all interfaces)"
        ),
    )
    parser.add_argument(
        "--path",
        default="/mcp",
        help="MCP endpoint URL path (default: /mcp)",
    )
    parser.add_argument(
        "--auth",
        choices=AUTH_MODES,
        help="Authentication of HTTP callers, required for streamable-http (also "
        "GROCY_MCP_AUTH). passthrough: each request carries its caller's Grocy API key as "
        "'Authorization: Bearer <key>', and the server holds none. shared: one Grocy API key "
        "held by the server, from GROCY_API_KEY, GROCY_API_KEY_FILE or the config file; "
        "callers themselves are not authenticated.",
    )
    parser.add_argument(
        "--allowed-hosts",
        help="Comma-separated host names that streamable-http requests may name in their Host "
        "header besides 127.0.0.1, localhost, ::1 and the address at which the connection "
        "arrives (also GROCY_MCP_ALLOWED_HOSTS), such as the public name a reverse proxy passes "
        "on; * and ? "
        "are wildcards (*.example.com), * alone allows any name. Giving it turns the Host check "
        "on at any --host; without it, only a loopback --host such as the default is checked.",
    )
    parser.add_argument(
        "--toolsets",
        help="Comma-separated toolsets to offer (also GROCY_MCP_TOOLSETS); all when unset. "
        f"Toolsets: {', '.join(TOOLSETS)}. System information and discovery are always on.",
    )
    args = parser.parse_args()
    global _url_option
    _url_option = args.grocy_url
    auth = args.auth or os.environ.get("GROCY_MCP_AUTH") or None
    try:
        toolsets = parse_toolsets(
            args.toolsets if args.toolsets is not None else os.environ.get("GROCY_MCP_TOOLSETS")
        )
        allowed_hosts = parse_allowed_hosts(
            args.allowed_hosts
            if args.allowed_hosts is not None
            else os.environ.get("GROCY_MCP_ALLOWED_HOSTS")
        )
        guard = http_guard(allowed_hosts)
    except ValueError as error:
        raise SystemExit(f"grocy-mcp: {error}") from None

    _setup_logging()
    if args.transport == "stdio":
        if auth:
            raise SystemExit(
                "grocy-mcp: --auth and GROCY_MCP_AUTH apply to the HTTP transport only. Over "
                "stdio the key is that of the caller who starts the server."
            )
        if allowed_hosts:
            raise SystemExit(
                "grocy-mcp: --allowed-hosts and GROCY_MCP_ALLOWED_HOSTS apply to the HTTP "
                "transport only."
            )
    elif auth not in AUTH_MODES:
        given = f"'{auth}' is not a mode" if auth else "it is not set"
        raise SystemExit(
            f"grocy-mcp: The HTTP transport needs --auth or GROCY_MCP_AUTH, and {given}. "
            "Modes: passthrough (each caller's own Grocy API key as a Bearer token), shared "
            "(one Grocy API key held by the server)."
        )
    if auth == "passthrough":
        server = create_mcp_server(passthrough_url=_check_passthrough_start(), toolsets=toolsets)
    else:
        _check_key_at_start()
        server = create_mcp_server(toolsets=toolsets)

    if args.transport == "stdio":
        server.run(transport="stdio")
    else:
        server.run(
            transport="streamable-http",
            host=args.host,
            port=args.port,
            path=args.path,
            stateless_http=True,
            **guard,
        )
