"""Core meal plan management functions for Grocy."""

from __future__ import annotations

import math
from datetime import date, timedelta

from grocy_mcp.client import GrocyClient
from grocy_mcp.core.resolve import resolve_product, resolve_recipe
from grocy_mcp.core.shopping_needs import (
    RERUN,
    Household,
    Need,
    nothing_known,
    require_shopping_list,
    shopping_actions,
    workflow_meal_plan_shopping_apply_data,
)
from grocy_mcp.core.system import friendly_constraint_error
from grocy_mcp.core.utils import format_amount, is_truthy_value, require_dates, require_name
from grocy_mcp.exceptions import GrocyValidationError


def _meal_plan_section_id(entry: dict) -> int | None:
    for field in ("meal_plan_section_id", "section_id"):
        value = entry.get(field)
        if value is not None:
            return int(value)
    return None


async def with_meal_names(client: GrocyClient, entries: list[dict]) -> list[dict]:
    """Meal plan entries with the `recipe_name` or `product_name` of what is planned, or None."""
    recipes = {
        recipe["id"]: recipe.get("name", f"Recipe {recipe['id']}")
        for recipe in await client.get_objects("recipes")
    }
    products = {}
    if any(entry.get("product_id") for entry in entries):
        products = {
            product["id"]: product.get("name", f"Product {product['id']}")
            for product in await client.get_objects("products")
        }
    return [
        {
            **entry,
            "recipe_name": recipes.get(entry.get("recipe_id")),
            "product_name": products.get(entry.get("product_id")),
        }
        for entry in entries
    ]


def _servings_text(servings: float) -> str:
    return f"{format_amount(servings)} {'serving' if servings == 1 else 'servings'}"


def _require_amount(product_amount: float | None) -> None:
    if product_amount is not None and not (math.isfinite(product_amount) and product_amount > 0):
        raise GrocyValidationError("product_amount must be more than 0.")


async def _require_section(client: GrocyClient, section_id: int) -> None:
    """Refuse a section that Grocy does not have, as Grocy would store it all the same."""
    sections = {int(section["id"]) for section in await client.get_objects("meal_plan_sections")}
    if section_id not in sections:
        raise GrocyValidationError(
            f"There is no meal plan section with ID {section_id}; catalog_list with "
            "meal_plan_sections shows them."
        )


def meal_state(entry: dict) -> str:
    """The text after the name of a planned meal: its amount, and whether it is done."""
    text = ""
    if entry.get("type") == "recipe" and entry.get("recipe_servings") is not None:
        text = f", {_servings_text(entry['recipe_servings'])}"
    elif entry.get("type") == "product" and entry.get("product_amount") is not None:
        text = f", {format_amount(entry['product_amount'])} in its stock unit"
    return text + (" (done)" if is_truthy_value(entry.get("done")) else "")


async def meal_plan_list(client: GrocyClient) -> str:
    """Return a formatted list of meal plan entries."""
    entries = await client.get_objects("meal_plan")
    if not entries:
        return "No meal plan entries found."

    entries = await with_meal_names(client, entries)
    sections = await client.get_objects("meal_plan_sections")
    section_map = {
        section["id"]: section.get("name", f"Section {section['id']}") for section in sections
    }

    entries.sort(key=lambda entry: entry.get("day", ""))

    lines = ["Meal plan:"]
    for entry in entries:
        day = entry.get("day", "?")
        meal_name = entry["recipe_name"] or entry["product_name"]
        meal_type = entry.get("type", "")
        note = entry.get("note", "")
        section_name = section_map.get(_meal_plan_section_id(entry))

        parts = [f"  [{entry['id']}] {day}"]
        if meal_type:
            parts.append(f"({meal_type})")
        if meal_name:
            parts[-1] += ":"
            parts.append(f"{meal_name}{meal_state(entry)}")
        elif state := meal_state(entry):
            parts.append(state.lstrip(", "))
        if section_name:
            parts.append(f"[{section_name}]")
        if note:
            parts[-1] += ":"
            parts.append(note)

        lines.append(" ".join(parts))

    return "\n".join(lines)


async def meal_plan_add(
    client: GrocyClient,
    day: str,
    recipe: str | None = None,
    note: str = "",
    type: str = "",
    servings: float | None = None,
    section_id: int | None = None,
    product: str | None = None,
    product_amount: float | None = None,
) -> str:
    """Add an entry to the meal plan.

    A recipe is planned at `servings`, or at its base servings as Grocy's own form does;
    Grocy stores 1 serving when none is given. A note has no servings.
    """
    if recipe is not None and product is not None:
        raise GrocyValidationError("Plan either a recipe or a product; add two entries for both.")
    if (product is None) != (product_amount is None):
        raise GrocyValidationError("product and product_amount go together.")
    _require_amount(product_amount)
    kind = "recipe" if recipe is not None else "product" if product is not None else "note"
    if type not in ("", kind):
        raise GrocyValidationError(f"type is '{type}', but what is given makes it a {kind}.")
    require_dates(day=day)
    if servings is not None and recipe is None:
        raise GrocyValidationError("servings needs a recipe: a note has no servings.")
    if servings is not None and servings <= 0:
        raise GrocyValidationError("servings must be more than 0.")
    data: dict = {"day": day, "type": kind}
    if section_id is not None:
        await _require_section(client, section_id)
        data["section_id"] = section_id

    if recipe is not None:
        recipe_id = await resolve_recipe(client, recipe)
        data["recipe_id"] = recipe_id
        planned_recipe = await client.get_recipe(recipe_id)
        if servings is None:
            servings = float(planned_recipe.get("base_servings") or 1)
        data["recipe_servings"] = servings
    elif product is not None:
        planned = await client.get_object("products", await resolve_product(client, product))
        data["product_id"] = planned["id"]
        data["product_amount"] = product_amount
        data["product_qu_id"] = planned["qu_id_stock"]

    if note:
        data["note"] = note

    entry_id = await client.create_object("meal_plan", data)
    if recipe:
        label = f"recipe '{recipe}' ({_servings_text(servings or 1)})"
    elif product_amount is not None:
        label = f"product '{product}' ({format_amount(product_amount)} in its stock unit)"
    else:
        label = f"note '{note}'"
    return f"Meal plan entry added for {day}: {label} (ID {entry_id})."


async def meal_plan_update(
    client: GrocyClient,
    entry_id: int,
    done: bool | None = None,
    servings: float | None = None,
    day: str | None = None,
    note: str | None = None,
    section_id: int | None = None,
    product_amount: float | None = None,
) -> str:
    """Change the fields given of a meal plan entry, such as whether it is done."""
    require_dates(day=day)
    data: dict = {}
    changes = []
    if done is not None:
        data["done"] = int(done)
        changes.append("done" if done else "not done")
    if servings is not None:
        if servings <= 0:
            raise GrocyValidationError("servings must be more than 0.")
        # Grocy would store the number on any entry, and use it for a recipe only
        kind = (await client.get_object("meal_plan", entry_id)).get("type")
        if kind != "recipe":
            raise GrocyValidationError(
                f"Meal plan entry {entry_id} is a {kind}: only a planned recipe has servings. "
                "Nothing was changed."
            )
        data["recipe_servings"] = servings
        changes.append(_servings_text(servings))
    if product_amount is not None:
        _require_amount(product_amount)
        kind = (await client.get_object("meal_plan", entry_id)).get("type")
        if kind != "product":
            raise GrocyValidationError(
                f"Meal plan entry {entry_id} is a {kind}: only a planned product has a "
                "product_amount. Nothing was changed."
            )
        data["product_amount"] = product_amount
        changes.append(f"product_amount {format_amount(product_amount)}")
    if day is not None:
        data["day"] = day
        changes.append(f"planned for {day}")
    if note is not None:
        data["note"] = note
        changes.append(f"note '{note}'")
    if section_id is not None:
        await _require_section(client, section_id)
        data["section_id"] = section_id
        changes.append(f"section {section_id}")
    await client.update_object("meal_plan", entry_id, data)
    return f"Meal plan entry {entry_id} updated: {', '.join(changes)}."


async def meal_plan_remove(client: GrocyClient, entry_id: int) -> str:
    """Remove a meal plan entry."""
    await client.delete_object("meal_plan", entry_id)
    return f"Meal plan entry {entry_id} removed."


async def meal_plan_section_create(
    client: GrocyClient, name: str, sort_number: int | None = None
) -> str:
    """Create a meal plan section, such as "Lunch"."""
    data: dict[str, object] = {"name": require_name(name)}
    if sort_number is not None:
        data["sort_number"] = sort_number
    try:
        section_id = await client.create_object("meal_plan_sections", data)
    except GrocyValidationError as e:
        raise friendly_constraint_error("meal_plan_sections", "create", e) from e
    return f"Meal plan section '{data['name']}' created (ID {section_id})."


async def meal_plan_section_delete(client: GrocyClient, section_id: int) -> str:
    """Delete a meal plan section; its entries stay on their days, without a section.

    Grocy would leave the entries with the ID of the deleted section, and its meal plan page,
    which shows the entries section by section, would no longer show them. Section -1 stands for
    no section and is Grocy's own.
    """
    if section_id == -1:
        raise GrocyValidationError(
            "Section -1 stands for no section; Grocy needs it and it cannot be deleted."
        )
    await _require_section(client, section_id)
    name = (await client.get_object("meal_plan_sections", section_id)).get("name")
    entries = [
        entry
        for entry in await client.get_objects("meal_plan")
        if _meal_plan_section_id(entry) == section_id
    ]
    for moved, entry in enumerate(entries):
        try:
            await client.update_object("meal_plan", entry["id"], {"section_id": -1})
        except GrocyValidationError as e:
            raise GrocyValidationError(
                f"Grocy refused to take meal plan entry {entry['id']} ({entry.get('day')}) out of "
                f"section {section_id}: {e} The section was not deleted; entries taken out of it "
                f"before: {moved}. Once the cause is fixed, the same call finishes the deletion."
            ) from e
    await client.delete_object("meal_plan_sections", section_id)
    return (
        f"Meal plan section '{name}' (ID {section_id}) deleted; {len(entries)} meal plan "
        "entry(ies) now have no section."
    )


def _meals(entries: list[dict], first: str, last: str | None) -> list[dict]:
    """The recipe and product entries planned from `first` to `last` that are not done yet.

    Grocy marks a meal done when it is cooked or eaten; its stock is gone already.
    """
    return [
        entry
        for entry in entries
        if entry.get("type") in ("recipe", "product")
        and not int(entry.get("done") or 0)
        and first <= str(entry.get("day") or "")[:10] <= (last or "9999-12-31")
    ]


def _day_before(day: str) -> str:
    return (date.fromisoformat(day) - timedelta(days=1)).isoformat()


async def workflow_meal_plan_shopping_preview_data(
    client: GrocyClient,
    start_date: str | None = None,
    end_date: str | None = None,
    list_id: int = 1,
) -> dict:
    """Work out what the planned meals need beyond stock and the lists; write nothing.

    The needs of every meal from `start_date` to `end_date` that is not done yet are added up
    per product, at each meal's servings, and netted once against stock and against what all
    shopping lists hold, so meals that share a product do not each count on the same stock and
    a second run adds nothing. Stock and list lines that the meals planned from today up to the
    day before the window will use do not count. Days before today are left out: a past meal
    not marked done was most likely eaten. Grocy's own "put missing products on shopping list"
    checks each ingredient against the whole stock instead (its issue "Cumulative missing
    amounts (from multiple recipes) on shopping list").

    Ingredients set not to be checked for stock are left out. One that only needs some in
    stock is never deducted by Grocy, so it is ordered, in its recipe amount as Grocy orders
    it, only when nothing is left once the amounts are used. The stock of a parent product and
    its child products is shared out once: a child's need draws on its own stock, the parent's
    on its own and what the children leave. A recipe's "do not check against the
    shopping list" setting does not apply: the lists are always netted once.

    Returns:
        `actions` to pass to `workflow_meal_plan_shopping_apply_data` as they are, `products`
        with how each product's amount came about, `not_counted` with the ingredients of each
        recipe whose amounts Grocy cannot work out, and `warnings`.
    """
    require_dates(start_date=start_date or None, end_date=end_date or None)
    today = (await client.get_local_time()).date().isoformat()
    if start_date and end_date and end_date < start_date:
        raise GrocyValidationError(f"end_date {end_date} is before start_date {start_date}.")
    await require_shopping_list(client, list_id)
    first = max(start_date or today, today)
    result: dict = {
        "start_date": first,
        "end_date": end_date,
        "list_id": list_id,
        "actions": [],
        "products": [],
        "not_counted": [],
        "warnings": [],
    }
    if start_date and start_date < today:
        result["warnings"].append(
            f"Days before today ({today}) are left out: their meals are cooked or past."
        )

    entries = await client.get_objects("meal_plan")
    meals = _meals(entries, first, end_date)
    if not meals:
        return result
    earlier = _meals(entries, today, _day_before(first)) if today < first else []

    recipes = {int(row["id"]): row for row in await client.get_objects("recipes")}
    products = {int(row["id"]): row for row in await client.get_objects("products")}
    household = Household(client, recipes, products)
    needs: dict[int, Need] = {}
    await household.add_needs(needs, meals)
    earlier_needs: dict[int, Need] = {}
    await household.add_needs(earlier_needs, earlier)
    household.report_not_counted(result)

    for meal in meals:
        recipe = recipes.get(int(meal.get("recipe_id") or 0))
        base = float((recipe or {}).get("base_servings") or 1)
        if recipe and float(meal.get("recipe_servings") or 1) == 1 and base > 1:
            result["warnings"].append(
                f"'{recipe.get('name')}' on {str(meal.get('day'))[:10]} (entry {meal.get('id')}) "
                f"is planned at 1 serving, the recipe at {format_amount(base)}: check the servings."
            )

    await shopping_actions(client, result, needs, earlier_needs, products, list_id)
    return result


def _window(preview: dict) -> str:
    return (
        f"the meals from {preview['start_date']} to {preview['end_date'] or 'the end of the plan'}"
    )


def workflow_meal_plan_shopping_preview_text(preview: dict) -> str:
    """The preview for people to read."""
    actions = preview["actions"]
    if not actions:
        if preview["not_counted"]:
            head = nothing_known(_window(preview))
        elif preview["products"]:
            head = (
                f"Nothing to put on a shopping list for {_window(preview)}: stock and the lists "
                "cover it."
            )
        else:
            head = f"No meals planned that are not done yet, for {_window(preview)}."
        return "\n".join([head, *preview["warnings"]])
    units = {item["product_id"]: item["unit"] for item in preview["products"]}
    lines = [f"Would put on shopping list {preview['list_id']} for {_window(preview)}:"]
    for action in actions:
        unit = units.get(action["product_id"], "")
        lines.append(
            f"  {action['product_name']}: {format_amount(action['amount'])} {unit}".rstrip()
        )
    return "\n".join([*lines, *preview["warnings"]])


async def meal_plan_add_to_shopping_list(
    client: GrocyClient,
    start_date: str | None = None,
    end_date: str | None = None,
    list_id: int = 1,
) -> str:
    """Work out what the planned meals need and put it on a shopping list in one step.

    The same as `workflow_meal_plan_shopping_preview_data` followed by
    `workflow_meal_plan_shopping_apply_data` with all of its actions; see there.
    """
    preview = await workflow_meal_plan_shopping_preview_data(client, start_date, end_date, list_id)
    if not preview["actions"]:
        return workflow_meal_plan_shopping_preview_text(preview)
    await workflow_meal_plan_shopping_apply_data(client, preview["actions"], rerun=RERUN)
    text = workflow_meal_plan_shopping_preview_text(preview)
    return text.replace("Would put on shopping list", "Put on shopping list", 1)


async def meal_plan_summary_data(
    client: GrocyClient,
    start_date: str | None = None,
    end_date: str | None = None,
    section_id: int | None = None,
) -> dict:
    """Return a structured meal-plan summary with recipe, product and section names."""
    require_dates(start_date=start_date or None, end_date=end_date or None)
    entries = await client.get_objects("meal_plan")

    if start_date:
        entries = [entry for entry in entries if entry.get("day", "") >= start_date]
    if end_date:
        entries = [entry for entry in entries if entry.get("day", "") <= end_date]
    if section_id is not None:
        entries = [entry for entry in entries if _meal_plan_section_id(entry) == section_id]

    entries = await with_meal_names(client, entries)
    sections = await client.get_objects("meal_plan_sections")
    section_map = {
        section["id"]: section.get("name", f"Section {section['id']}") for section in sections
    }

    result_entries = []
    for entry in sorted(entries, key=lambda item: (item.get("day", ""), item.get("id", 0))):
        current_section_id = _meal_plan_section_id(entry)
        result_entries.append(
            {
                **entry,
                "section_name": section_map.get(current_section_id),
            }
        )

    return {
        "window": {"from": start_date, "to": end_date},
        "section_id": section_id,
        "entries": result_entries,
    }


async def meal_plan_summary(
    client: GrocyClient,
    start_date: str | None = None,
    end_date: str | None = None,
    section_id: int | None = None,
) -> str:
    """Return a human-readable meal-plan summary."""
    data = await meal_plan_summary_data(client, start_date, end_date, section_id)
    entries = data["entries"]
    if not entries:
        return "No meal plan entries found for the selected window."

    lines = ["Meal plan summary:"]
    if start_date or end_date:
        lines.append(f"  window: {start_date or 'open'} -> {end_date or 'open'}")
    if section_id is not None:
        lines.append(f"  section_id: {section_id}")
    for entry in entries:
        label = (
            entry.get("recipe_name")
            or entry.get("product_name")
            or entry.get("note")
            or entry.get("type")
            or "entry"
        )
        section_name = entry.get("section_name")
        section_suffix = f" [{section_name}]" if section_name else ""
        name = f"{label}{meal_state(entry)}{section_suffix}"
        lines.append(f"  [{entry.get('id')}] {entry.get('day')}: {name}")
    return "\n".join(lines)
