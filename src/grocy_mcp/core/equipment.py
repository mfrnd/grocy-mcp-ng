"""First-class equipment helpers for Grocy."""

from __future__ import annotations

from grocy_mcp.client import GrocyClient
from grocy_mcp.core.descriptions import (
    LIST_DESCRIPTION_LENGTH,
    DescriptionFormat,
    DescriptionLength,
    description_from_grocy,
    description_to_grocy,
    in_converter_thread,
    list_description,
    list_lines,
    with_description,
)
from grocy_mcp.core.reference_data import format_details
from grocy_mcp.core.resolve import resolve_entity
from grocy_mcp.core.utils import changes_text, require_name


async def equipment_list(
    client: GrocyClient,
    description_length: DescriptionLength = LIST_DESCRIPTION_LENGTH,
    description_format: DescriptionFormat = "plain",
) -> str:
    """Return a formatted list of equipment items, with their descriptions.

    `description_length` is the most characters of each description shown, as one line of plain
    text (0 leaves them out), or "full" for the whole description in `description_format`.
    """
    items = await client.get_objects("equipment")
    if not items:
        return "No equipment found."

    def rows() -> list[tuple[str, str]]:
        return [
            (
                f"[{item.get('id', '?')}] {item.get('name', '?')}",
                list_description(item.get("description"), description_length, description_format),
            )
            for item in items
        ]

    lines = [
        f"Equipment ({len(items)} item(s)):",
        *list_lines(await in_converter_thread(rows), description_length == "full"),
    ]
    return "\n".join(lines)


async def equipment_list_data(
    client: GrocyClient,
    description_length: DescriptionLength | None = None,
    description_format: DescriptionFormat | None = None,
) -> list[dict]:
    """Return equipment items as Grocy stores them, each description as `equipment_list` shows it.

    Without a length or a format, the descriptions are Grocy's HTML.
    """
    items = await client.get_objects("equipment")
    return await in_converter_thread(
        lambda: [with_description(item, description_format, description_length) for item in items]
    )


async def equipment_details(
    client: GrocyClient, equipment: str, description_format: DescriptionFormat = "plain"
) -> str:
    """Return detailed equipment information, the description in `description_format`."""
    item = await equipment_details_data(client, equipment)
    description = await in_converter_thread(
        description_from_grocy, item.get("description"), description_format
    )
    lines = [
        f"Equipment details for '{item.get('name', equipment)}':",
        format_details({**item, "description": description.replace("\n", "\n    ")}),
    ]
    return "\n".join(lines)


async def equipment_details_data(
    client: GrocyClient, equipment: str, description_format: DescriptionFormat | None = None
) -> dict:
    """Return an equipment item as Grocy stores it, the description in `description_format`."""
    equipment_id = await resolve_entity(client, "equipment", equipment)
    item = await client.get_object("equipment", equipment_id)
    return await in_converter_thread(with_description, item, description_format)


async def equipment_create(
    client: GrocyClient,
    name: str,
    description: str = "",
    description_format: DescriptionFormat = "html",
) -> str:
    """Create an equipment item, the description given in `description_format`."""
    name = require_name(name)
    data: dict[str, object] = {"name": name}
    if description:
        data["description"] = await in_converter_thread(
            description_to_grocy, description, description_format
        )
    equipment_id = await client.create_object("equipment", data)
    return f"Equipment '{name}' created (ID {equipment_id})."


async def equipment_update(
    client: GrocyClient,
    equipment: str,
    name: str | None = None,
    description: str | None = None,
    description_format: DescriptionFormat = "html",
    instruction_manual_file_name: str | None = None,
) -> str:
    """Update an equipment item, the description given in `description_format`."""
    equipment_id = await resolve_entity(client, "equipment", equipment)
    data: dict[str, object] = {}
    changes: dict[str, object] = {}
    if name is not None:
        data["name"] = require_name(name)
        changes["name"] = f"'{data['name']}'"
    if description is not None:
        data["description"] = await in_converter_thread(
            description_to_grocy, description, description_format
        )
        changes["description"] = None
    if instruction_manual_file_name is not None:
        data["instruction_manual_file_name"] = instruction_manual_file_name
        changes["instruction_manual_file_name"] = f"'{instruction_manual_file_name}'"
    await client.update_object("equipment", equipment_id, data)
    return f"Equipment '{equipment}' updated: {changes_text(changes)}."


async def equipment_delete(client: GrocyClient, equipment: str) -> str:
    """Delete an equipment item. Its manual stays in Grocy's files, as in Grocy's web interface."""
    equipment_id = await resolve_entity(client, "equipment", equipment, exact_only=True)
    item = await client.get_object("equipment", equipment_id)
    await client.delete_object("equipment", equipment_id)
    text = f"Equipment '{item.get('name')}' (ID {equipment_id}) deleted."
    if manual := item.get("instruction_manual_file_name"):
        text += (
            f" Its manual '{manual}' stays in the file group equipmentmanuals; file_delete, "
            "of the toolset file, removes it."
        )
    return text
