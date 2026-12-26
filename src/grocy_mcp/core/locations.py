"""Core location management functions for Grocy."""

from __future__ import annotations

from grocy_mcp.client import GrocyClient
from grocy_mcp.core.resolve import resolve_entity
from grocy_mcp.core.utils import changes_text, is_truthy_value, require_name


async def location_list(client: GrocyClient) -> str:
    """Return a formatted list of all storage locations."""
    locations = await client.get_objects("locations")
    if not locations:
        return "No locations found."

    lines = ["Locations:"]
    for loc in locations:
        freezer = " (freezer)" if loc.get("is_freezer") else ""
        if not is_truthy_value(loc.get("active", 1)):
            freezer += " (inactive)"
        desc = loc.get("description", "")
        desc_str = f" — {desc}" if desc else ""
        lines.append(f"  [{loc['id']}] {loc.get('name', '?')}{freezer}{desc_str}")

    return "\n".join(lines)


async def location_create(
    client: GrocyClient,
    name: str,
    is_freezer: bool = False,
    description: str = "",
) -> str:
    """Create a new storage location."""
    name = require_name(name)
    data: dict = {"name": name}
    if is_freezer:
        data["is_freezer"] = 1
    if description:
        data["description"] = description

    loc_id = await client.create_object("locations", data)
    return f"Location '{name}' created (ID {loc_id})."


async def location_update(
    client: GrocyClient,
    location: str,
    name: str | None = None,
    is_freezer: bool | None = None,
    description: str | None = None,
    active: bool | None = None,
) -> str:
    """Change the fields given of a storage location."""
    location_id = await resolve_entity(client, "locations", location)
    data: dict = {}
    changes: dict[str, object] = {}
    if name is not None:
        data["name"] = require_name(name)
        changes["name"] = f"'{data['name']}'"
    if is_freezer is not None:
        data["is_freezer"] = int(is_freezer)
        changes["is_freezer"] = "yes" if is_freezer else "no"
    if description is not None:
        data["description"] = description
        changes["description"] = None
    if active is not None:
        data["active"] = int(active)
        changes["active"] = "yes" if active else "no"
    await client.update_object("locations", location_id, data)
    return f"Location '{location}' updated: {changes_text(changes)}."
