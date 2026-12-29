"""The core functions against a real Grocy: the disposable one of the testbed, and no other.

They run only when asked for with `-m live`, one after another (no `-n`), as they share one Grocy.
Once the testbed has started it:

    uv run --locked python -m testbed.seed.reset_demo_env
    uv run --locked pytest tests/test_integration.py -m live -v

They hold facts that no mock shows: the effect Grocy itself gives a request, also where that is
wrong and a tool relies on knowing it. So they check the state Grocy is in afterwards, and hardly
ever the text of a tool. Each starts from the household of `testbed/seed/demo_profile.json`. A test
that fails after an update of Grocy may show that Grocy changed or fixed something: then the tool,
its description and the test change together.

They write, so they must never reach a household that somebody uses. Each one therefore puts a
random API key into the database file of the testbed's Grocy and works with that key, which any
other Grocy refuses.
"""

from __future__ import annotations

import secrets
import sqlite3
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import closing
from dataclasses import replace
from datetime import timedelta

import pytest

from grocy_mcp.client import GrocyClient
from grocy_mcp.core import (
    batteries,
    chores,
    files,
    locations,
    meal_plan,
    product_merge,
    products,
    recipes,
    shopping,
    stock,
    tasks,
)
from grocy_mcp.exceptions import GrocyValidationError, GrocyVersionError
from testbed import config as testbed_config
from testbed.seed.manage import _database_path, check_api_key, install_api_key, reset_demo_data

pytestmark = pytest.mark.live


@pytest.fixture
async def grocy() -> AsyncIterator[GrocyClient]:
    """A client of the testbed's Grocy, in which the seeded household is as at the start."""
    config = replace(
        testbed_config.TestbedConfig.from_env(), grocy_api_key=secrets.token_urlsafe(32)
    )
    reset_demo_data(config)
    install_api_key(_database_path(config), config.grocy_api_key)
    with closing(sqlite3.connect(_database_path(config))) as database, database:
        # The seeding may be days old, and Grocy dated the stock on that day; both use UTC
        database.execute("UPDATE stock SET best_before_date = date(), purchased_date = date()")
    await check_api_key(config)
    async with GrocyClient(config.grocy_base_url, config.grocy_api_key) as client:
        yield client


async def _by_name(grocy: GrocyClient, entity: str) -> dict[str, dict]:
    return {row["name"]: row for row in await grocy.get_objects(entity)}


async def _chore(grocy: GrocyClient, chore_id: int) -> dict:
    """Grocy's record of when a chore was done and is due."""
    return next(row for row in await grocy.get_chores() if row["chore_id"] == chore_id)


async def _needs(grocy: GrocyClient, recipe: str) -> dict[str, float]:
    """The amount of each product that a recipe needs, as Grocy calculates it."""
    recipe_id = (await _by_name(grocy, "recipes"))[recipe]["id"]
    rows = await grocy.get_objects("recipes_pos_resolved", f"recipe_id={recipe_id}")
    return {row["product_name"]: row["recipe_amount"] for row in rows}


async def _entries(grocy: GrocyClient, product: str) -> list[dict]:
    """The stock entries of a product, the oldest first."""
    product_id = (await _by_name(grocy, "products"))[product]["id"]
    entries = await grocy.get_objects("stock", f"product_id={product_id}")
    return sorted(entries, key=lambda entry: entry["id"])


async def _held(grocy: GrocyClient, product: str) -> dict[tuple[str, str], float]:
    """The amounts of a product, by location and opened state."""
    names = {row["id"]: name for name, row in (await _by_name(grocy, "locations")).items()}
    held: defaultdict[tuple[str, str], float] = defaultdict(float)
    for entry in await _entries(grocy, product):
        state = "opened" if entry["open"] else "unopened"
        held[names[entry["location_id"]], state] += entry["amount"]
    return dict(held)


async def _in_stock(grocy: GrocyClient) -> dict[tuple, float]:
    """All stock with its details. Grocy may split an entry, so the amounts of like ones add up."""
    held: defaultdict[tuple, float] = defaultdict(float)
    details = ("product_id", "location_id", "open", "price", "best_before_date", "purchased_date")
    for entry in await grocy.get_objects("stock"):
        held[tuple(entry[field] for field in details)] += entry["amount"]
    return dict(held)


async def _last_booking(grocy: GrocyClient) -> int:
    return max(row["id"] for row in await grocy.get_objects("stock_log"))


def _warned(reply: str) -> bool:
    """True if `stock_undo` reports that Grocy left the stock wrong, with the tool to fix it."""
    return "stock_edit_entry" in reply


async def test_time_zone_has_known_rules(grocy):
    """Grocy names a zone whose rules are known, so times with an offset convert exactly."""
    now = await grocy.get_system_time()
    assert str(await grocy.get_time_zone()) == now["timezone"]


async def test_volatile_stock_lists_expired_products_as_overdue_too(grocy):
    """`stock_expiring` relies on it to name each under one heading only."""
    items = await _by_name(grocy, "products")
    today = (await grocy.get_local_time()).date()
    yesterday = (today - timedelta(days=1)).isoformat()
    # `due_type` 2: the date is one after which the product must not be used
    await grocy.update_object("products", items["Pasta"]["id"], {"due_type": 2})
    await stock.stock_add(grocy, "Pasta", 1, best_before_date=yesterday)
    await stock.stock_add(grocy, "Butter", 1, best_before_date=yesterday)
    await grocy.update_object("products", items["Rice"]["id"], {"min_stock_amount": 5})

    volatile = await grocy.get_volatile_stock()
    due = [row["product_id"] for row in volatile["due_products"]]
    assert items["Eggs"]["id"] in due and items["Butter"]["id"] not in due
    overdue = {row["product_id"] for row in volatile["overdue_products"]}
    assert overdue == {items["Butter"]["id"], items["Pasta"]["id"]}
    assert [row["product_id"] for row in volatile["expired_products"]] == [items["Pasta"]["id"]]
    missing = [(row["id"], row["amount_missing"]) for row in volatile["missing_products"]]
    assert missing == [(items["Rice"]["id"], 3)]


async def test_transfer_of_one_entry_leaves_the_others(grocy):
    # Grocy, left to choose, takes the older entry with the earlier date first
    await stock.stock_add(grocy, "Eggs", 3, best_before_date="2999-01-31")
    added = (await _entries(grocy, "Eggs"))[-1]

    await stock.stock_transfer(grocy, "Eggs", 2, "Pantry", entry_id=added["id"])

    assert await _held(grocy, "Eggs") == {("Fridge", "unopened"): 7, ("Pantry", "unopened"): 2}
    pantry = (await _by_name(grocy, "locations"))["Pantry"]["id"]
    moved = [e for e in await _entries(grocy, "Eggs") if e["location_id"] == pantry]
    assert [entry["best_before_date"] for entry in moved] == ["2999-01-31"]


async def test_transfer_keeps_the_stock_of_a_product_without_stock_of_its_own(grocy):
    eggs = (await _by_name(grocy, "products"))["Eggs"]
    places = await _by_name(grocy, "locations")
    fridge, pantry = places["Fridge"]["id"], places["Pantry"]["id"]
    await grocy.update_object("products", eggs["id"], {"no_own_stock": 1})

    with pytest.raises(GrocyValidationError):
        await stock.stock_transfer(grocy, "Eggs", 2, "Pantry")
    assert await _held(grocy, "Eggs") == {("Fridge", "unopened"): 6}
    await stock.stock_transfer(grocy, "Eggs", 6, "Pantry")
    assert await _held(grocy, "Eggs") == {("Pantry", "unopened"): 6}

    # A part is refused because Grocy fails after it has taken the part out
    with pytest.raises(GrocyValidationError):
        await grocy.transfer_stock(eggs["id"], 2, fridge, pantry)
    assert await _held(grocy, "Eggs") == {("Pantry", "unopened"): 4}


async def test_undo_of_a_moved_part_brings_it_back(grocy):
    before = await _in_stock(grocy)
    await stock.stock_transfer(grocy, "Eggs", 2, "Pantry")
    assert await _held(grocy, "Eggs") == {("Fridge", "unopened"): 4, ("Pantry", "unopened"): 2}

    reply = await stock.stock_undo(grocy, await _last_booking(grocy))
    assert await _in_stock(grocy) == before
    assert not _warned(reply)


async def test_undo_of_a_moved_whole_entry_puts_it_at_the_default_location(grocy):
    """That is the Fridge, wherever the entry was before."""
    await stock.stock_transfer(grocy, "Eggs", 6, "Pantry")
    reply = await stock.stock_undo(grocy, await _last_booking(grocy))
    assert await _held(grocy, "Eggs") == {("Fridge", "unopened"): 6}
    assert not _warned(reply)

    await stock.stock_transfer(grocy, "Eggs", 6, "Pantry")
    await stock.stock_transfer(grocy, "Eggs", 6, "Freezer")
    reply = await stock.stock_undo(grocy, await _last_booking(grocy))
    assert await _held(grocy, "Eggs") == {("Fridge", "unopened"): 6}
    assert _warned(reply)


async def test_undo_of_a_moved_part_takes_the_opened_part_of_the_same_entry(grocy):
    await stock.stock_transfer(grocy, "Eggs", 1, "Pantry")
    await stock.stock_edit_entry(grocy, (await _entries(grocy, "Eggs"))[-1]["id"], open=True)
    await stock.stock_transfer(grocy, "Eggs", 1, "Pantry", "Fridge")
    assert await _held(grocy, "Eggs") == {
        ("Fridge", "unopened"): 4,
        ("Pantry", "opened"): 1,
        ("Pantry", "unopened"): 1,
    }

    reply = await stock.stock_undo(grocy, await _last_booking(grocy))
    assert await _held(grocy, "Eggs") == {("Fridge", "unopened"): 5, ("Pantry", "unopened"): 1}
    assert _warned(reply)


async def test_undo_of_a_transfer_of_opened_and_unopened_stock_loses_the_opened_state(grocy):
    await stock.stock_open(grocy, "Eggs", 2)
    await stock.stock_transfer(grocy, "Eggs", 4, "Pantry")
    assert await _held(grocy, "Eggs") == {
        ("Fridge", "unopened"): 2,
        ("Pantry", "opened"): 2,
        ("Pantry", "unopened"): 2,
    }

    reply = await stock.stock_undo(grocy, await _last_booking(grocy), whole_transaction=True)
    assert await _held(grocy, "Eggs") == {("Fridge", "unopened"): 6}
    assert _warned(reply)


async def test_undo_of_an_opening_leaves_what_was_opened_before(grocy):
    await stock.stock_open(grocy, "Eggs", 2)
    await stock.stock_open(grocy, "Eggs", 1)
    assert await _held(grocy, "Eggs") == {("Fridge", "opened"): 3, ("Fridge", "unopened"): 3}

    reply = await stock.stock_undo(grocy, await _last_booking(grocy))
    assert await _held(grocy, "Eggs") == {("Fridge", "opened"): 2, ("Fridge", "unopened"): 4}
    assert not _warned(reply)


async def test_undo_of_a_transaction_brings_back_every_entry_it_took_from(grocy):
    await stock.stock_add(grocy, "Eggs", 3, price=2.5, best_before_date="2999-01-31")
    before = await _in_stock(grocy)
    await stock.stock_consume(grocy, "Eggs", 8)
    last = await _last_booking(grocy)

    await stock.stock_undo(grocy, last, whole_transaction=True)
    assert await _in_stock(grocy) == before
    with pytest.raises(GrocyValidationError):
        await stock.stock_undo(grocy, last, whole_transaction=True)
    assert await _in_stock(grocy) == before


async def test_undo_of_an_add_removes_the_whole_entry_it_was_merged_into(grocy):
    """Grocy's own fault, which `stock_undo` explains in its reply and its description."""
    await stock.stock_add(grocy, "Eggs", 3)
    assert [entry["amount"] for entry in await _entries(grocy, "Eggs")] == [9]

    await stock.stock_undo(grocy, await _last_booking(grocy))
    assert await _held(grocy, "Eggs") == {}


async def test_inventory_gives_price_and_note_to_the_added_stock_only(grocy):
    """A price of 0 is sent as well: without one, Grocy takes the last price of the product."""
    await stock.stock_add(grocy, "Eggs", 1, price=0.5)
    await stock.stock_inventory(grocy, "Eggs", 10, price=0, note="from the neighbors")

    entries = await _entries(grocy, "Eggs")
    assert [(entry["amount"], entry["price"], entry["note"]) for entry in entries] == [
        (6, None, None),
        (1, 0.5, None),
        (3, 0, "from the neighbors"),
    ]


async def test_inventory_takes_opened_stock_first_and_opens_the_rest(grocy):
    await stock.stock_transfer(grocy, "Eggs", 2, "Pantry")
    await stock.stock_edit_entry(grocy, (await _entries(grocy, "Eggs"))[-1]["id"], open=True)

    await stock.stock_inventory(grocy, "Eggs", 3, opened_amount=1)
    assert await _held(grocy, "Eggs") == {("Fridge", "opened"): 1, ("Fridge", "unopened"): 2}


async def test_merge_moves_every_record_and_deletes_the_product(grocy):
    items = await _by_name(grocy, "products")
    keep, remove = items["Whole Milk"]["id"], items["Oat Milk"]["id"]
    recipe = (await _by_name(grocy, "recipes"))["Tomato Omelette"]["id"]
    await grocy.create_object("recipes_pos", {"recipe_id": recipe, "product_id": remove})
    await stock.stock_add(grocy, "Whole Milk", 1, price=1)
    await stock.stock_add(grocy, "Oat Milk", 2, price=2)

    async def of(entity: str, field: str) -> dict[int, list]:
        found: defaultdict[int, list] = defaultdict(list)
        for row in await grocy.get_objects(entity):
            if row["product_id"] in (keep, remove):
                found[row["product_id"]].append(row[field])
        return {product_id: sorted(values) for product_id, values in found.items()}

    fields = {
        "stock": "price",
        "stock_log": "price",
        "product_barcodes": "barcode",
        "shopping_list": "amount",
        "recipes_pos": "recipe_id",
    }
    before = {entity: await of(entity, field) for entity, field in fields.items()}
    assert all(set(rows) == {keep, remove} for rows in before.values())

    await product_merge.product_merge(grocy, "Whole Milk", "Oat Milk")
    for entity, field in fields.items():
        everything = sorted(before[entity][keep] + before[entity][remove])
        assert await of(entity, field) == {keep: everything}, entity
    assert "Oat Milk" not in await _by_name(grocy, "products")
    assert await _held(grocy, "Whole Milk") == {("Fridge", "unopened"): 3}


async def test_product_copy_takes_settings_and_conversions_but_no_barcodes_or_stock(grocy):
    units = await _by_name(grocy, "quantity_units")
    eggs = (await _by_name(grocy, "products"))["Eggs"]["id"]
    await grocy.update_object("products", eggs, {"min_stock_amount": 4, "calories": 78})
    carton = {"from_qu_id": units["carton"]["id"], "to_qu_id": units["Piece"]["id"], "factor": 10}
    await grocy.create_object("quantity_unit_conversions", {**carton, "product_id": eggs})
    try:
        await grocy.require_version("4.7.1", "Copying a product")
    except GrocyVersionError:
        before = await _by_name(grocy, "products")
        with pytest.raises(GrocyVersionError):
            await products.product_copy_data(grocy, "Eggs", "Quail Eggs")
        assert await _by_name(grocy, "products") == before
        return

    await products.product_copy_data(grocy, "Eggs", "Quail Eggs")

    items = await _by_name(grocy, "products")
    own = {"id", "name", "row_created_timestamp"}
    original, copy = items["Eggs"], items["Quail Eggs"]
    assert {k: v for k, v in copy.items() if k not in own} == {
        k: v for k, v in original.items() if k not in own
    }

    async def rows(entity: str, product: dict) -> list[dict]:
        return await grocy.get_objects(entity, f"product_id={product['id']}")

    async def conversions(product: dict) -> set[tuple]:
        found = await rows("quantity_unit_conversions", product)
        return {(row["from_qu_id"], row["to_qu_id"], row["factor"]) for row in found}

    assert tuple(carton.values()) in await conversions(copy)
    assert await conversions(copy) == await conversions(original)
    for entity in ("product_barcodes", "stock"):
        assert await rows(entity, original) and not await rows(entity, copy)


async def test_recipe_copy_has_the_ingredients_rounding_and_nested_recipes(grocy):
    names = await _by_name(grocy, "recipes")
    source = names["Tomato Omelette"]["id"]
    positions = await grocy.get_objects("recipes_pos", f"recipe_id={source}")
    await grocy.update_object("recipes_pos", positions[1]["id"], {"round_up": 1})
    await grocy.update_object("recipes", source, {"base_servings": 2, "desired_servings": 4})
    nested = {"includes_recipe_id": names["Grilled Cheese"]["id"], "servings": 2}
    await grocy.create_object("recipes_nestings", {"recipe_id": source, **nested})

    await recipes.recipe_copy(grocy, "Tomato Omelette", "Omelette for two")

    copy = (await _by_name(grocy, "recipes"))["Omelette for two"]
    assert (copy["description"], copy["base_servings"], copy["desired_servings"]) == (
        names["Tomato Omelette"]["description"],
        2,
        2,
    )

    async def rows(entity: str, recipe_id: int, *fields: str) -> list[tuple]:
        found = await grocy.get_objects(entity, f"recipe_id={recipe_id}")
        return [tuple(row[field] for field in fields) for row in found]

    for entity, *fields in (
        ("recipes_pos", "product_id", "amount", "qu_id", "round_up"),
        ("recipes_nestings", "includes_recipe_id", "servings"),
    ):
        copied = await rows(entity, copy["id"], *fields)
        assert copied and copied == await rows(entity, source, *fields)


async def test_undo_of_the_transaction_brings_back_a_consumed_recipe(grocy):
    before = await _in_stock(grocy)
    await recipes.recipe_consume(grocy, "Tomato Omelette")
    assert await _held(grocy, "Eggs") == {("Fridge", "unopened"): 3}
    assert await _held(grocy, "Tomatoes") == {("Fridge", "unopened"): 2}
    assert await _held(grocy, "Onions") == {("Pantry", "unopened"): 2}

    await stock.stock_undo(grocy, await _last_booking(grocy), whole_transaction=True)
    assert await _in_stock(grocy) == before


async def test_recipe_with_short_ingredients_is_consumed_only_when_allowed(grocy):
    """There is no milk and no butter; Grocy itself would take the flour and the eggs."""
    before = await _in_stock(grocy)
    with pytest.raises(GrocyValidationError):
        await recipes.recipe_consume(grocy, "Fluffy Pancakes")
    assert await _in_stock(grocy) == before

    await recipes.recipe_consume(grocy, "Fluffy Pancakes", allow_partial=True)
    assert await _held(grocy, "Flour") == {("Pantry", "unopened"): 200}
    assert await _held(grocy, "Eggs") == {("Fridge", "unopened"): 4}


async def test_recipe_is_consumed_for_its_desired_servings_whatever_is_planned(grocy):
    """The amounts of the ingredients are for the base servings; the meal plan has its own."""
    eggs = [{"product": "Eggs", "amount": 6}]
    await recipes.recipe_create_by_name(grocy, "Omelette", ingredients=eggs, base_servings=3)
    recipe = (await _by_name(grocy, "recipes"))["Omelette"]
    assert recipe["desired_servings"] == 3  # Grocy sets it from the base servings
    day = (await grocy.get_local_time()).date().isoformat()
    await meal_plan.meal_plan_add(grocy, day, "Omelette", servings=1)
    meal = next(m for m in await grocy.get_objects("meal_plan") if m["recipe_id"] == recipe["id"])

    await recipes.recipe_update(grocy, "Omelette", desired_servings=2)
    await recipes.recipe_consume(grocy, "Omelette")
    assert await _held(grocy, "Eggs") == {("Fridge", "unopened"): 2}  # of 6

    assert not (await grocy.get_object("meal_plan", meal["id"]))["done"]
    await meal_plan.meal_plan_update(grocy, meal["id"], done=True, servings=4, section_id=2)
    meal = await grocy.get_object("meal_plan", meal["id"])
    assert (meal["done"], meal["recipe_servings"], meal["section_id"], meal["day"]) == (
        1,
        4,
        2,
        day,
    )


async def test_below_min_stock_raises_what_the_list_holds_and_adds_it_once(grocy):
    items = await _by_name(grocy, "products")
    weekly = (await _by_name(grocy, "shopping_lists"))["Weekly"]["id"]
    wanted = {"Rice": 5, "Pasta": 3, "Eggs": 6}  # there are 2, 0 and 6; the list holds 2 Pasta
    for name, amount in wanted.items():
        await grocy.update_object("products", items[name]["id"], {"min_stock_amount": amount})

    for _ in range(2):
        await shopping.shopping_list_add_below_min_stock(grocy, weekly)
        listed = [
            (name, row["amount"])
            for row in await grocy.get_objects("shopping_list", f"shopping_list_id={weekly}")
            for name in wanted
            if row["product_id"] == items[name]["id"]
        ]
        assert sorted(listed) == [("Pasta", 3), ("Rice", 3)]


async def test_shopping_list_clear_and_delete_take_only_the_items_meant(grocy):
    async def listed() -> dict[int, list[str]]:
        notes = defaultdict(list)
        for row in await grocy.get_objects("shopping_list"):
            notes[row["shopping_list_id"]].append(row["note"])
        return notes

    before = await listed()
    camping = await grocy.create_object("shopping_lists", {"name": "Camping"})
    for note, done in (("Stamps", 1), ("Tape", 0), ("Candles", None)):
        item = await grocy.add_shopping_list_item(None, 1, camping, note)
        await shopping.shopping_list_update(grocy, item, {"done": done})

    await shopping.shopping_list_clear(grocy, camping, done_only=True)
    assert await listed() == before | {camping: ["Tape", "Candles"]}

    await shopping.shopping_list_delete(grocy, camping)
    assert await listed() == before
    assert "Camping" not in await _by_name(grocy, "shopping_lists")


async def test_printing_asks_for_the_list_given(grocy):
    """There is no printer, but Grocy looks for the list first; it prints list 1 for none."""
    with pytest.raises(GrocyValidationError, match="Shopping list does not exist"):
        await files.print_shopping_list_thermal(grocy, 99)


async def test_chore_undo_takes_back_the_execution_but_not_the_product_consumed(grocy):
    chore = (await _by_name(grocy, "chores"))["Take out recycling"]
    eggs = (await _by_name(grocy, "products"))["Eggs"]["id"]
    consumes = {"consume_product_on_execution": 1, "product_id": eggs, "product_amount": 2}
    await grocy.update_object("chores", chore["id"], consumes)
    due = (await _chore(grocy, chore["id"]))["next_estimated_execution_time"]
    now = await grocy.get_local_time()
    done = (now - timedelta(days=1)).replace(microsecond=0)

    await chores.chore_execute(grocy, chore["name"], tracked_time=done.isoformat())
    state = await _chore(grocy, chore["id"])
    assert state["last_tracked_time"] == done.strftime("%Y-%m-%d %H:%M:%S")
    assert await _held(grocy, "Eggs") == {("Fridge", "unopened"): 4}

    await chores.chore_undo(grocy, chore["name"])
    state = await _chore(grocy, chore["id"])
    assert (state["last_tracked_time"], state["next_estimated_execution_time"]) == (None, due)
    assert await _held(grocy, "Eggs") == {("Fridge", "unopened"): 4}


async def test_chore_skip_passes_over_one_date_and_still_consumes(grocy):
    """Grocy takes the product for a skipped date as well, as chore_execute documents."""
    now = await grocy.get_local_time()
    first = (now + timedelta(days=3)).date()
    await chores.chore_create(
        grocy,
        "Feed the fish",
        period_type="daily",
        start_date=first.isoformat(),
        product="Eggs",
        product_amount=2,
    )
    chore = (await _by_name(grocy, "chores"))["Feed the fish"]["id"]

    await chores.chore_execute(grocy, "Feed the fish", skip=True)
    due = (await _chore(grocy, chore))["next_estimated_execution_time"]
    assert due == f"{first + timedelta(days=1)} 23:59:59"
    assert await _held(grocy, "Eggs") == {("Fridge", "unopened"): 4}
    assert (await grocy.get_chore(chore))["tracked_count"] == 0  # skipped, not done

    await chores.chore_undo(grocy, "Feed the fish")
    due = (await _chore(grocy, chore))["next_estimated_execution_time"]
    assert due == f"{first} 23:59:59"

    await grocy.delete_object("products", (await _by_name(grocy, "products"))["Eggs"]["id"])
    assert "a product that no longer exists" in await chores.chore_details(grocy, "Feed the fish")


async def test_chore_undo_reports_that_grocy_keeps_the_date_of_a_weekly_chore(grocy):
    """If this fails, Grocy has fixed it: take it out of the description of chore_undo."""
    today = (await grocy.get_local_time()).date()
    last = today - timedelta(days=today.weekday())
    skipped = last + timedelta(days=7)
    chore = "Turn the compost"
    await chores.chore_create(
        grocy, chore, period_type="weekly", weekdays=["monday"], start_date=last.isoformat()
    )
    await chores.chore_execute(grocy, chore, tracked_time=last.isoformat())
    assert f"Next: {skipped}" in await chores.chore_details(grocy, chore)
    reply = await chores.chore_execute(grocy, chore, skip=True)
    assert f"Next: {skipped + timedelta(days=7)}" in reply

    assert f"Next: {skipped + timedelta(days=7)}" in await chores.chore_undo(grocy, chore)
    await chores.chore_update(grocy, chore, rescheduled_date=skipped.isoformat())
    assert f"Next: {skipped}" in await chores.chore_details(grocy, chore)


async def test_chore_update_moves_the_next_time_only_and_changes_who_does_it(grocy):
    user = (await grocy.get_current_user())["id"]
    await chores.chore_create(grocy, "Bins", period_type="daily", start_date="2026-01-05")
    chore = (await _by_name(grocy, "chores"))["Bins"]["id"]
    now = await grocy.get_local_time()
    moved = (now + timedelta(days=9)).date()

    async def state() -> tuple[str, int | None]:
        row = await _chore(grocy, chore)
        return row["next_estimated_execution_time"], row["next_execution_assigned_to_user_id"]

    await chores.chore_update(grocy, "Bins", rescheduled_date=f"{moved}", reassigned_to=user)
    assert await state() == (f"{moved} 23:59:59", user)
    await chores.chore_update(grocy, "Bins", clear=["rescheduled_date", "reassigned_to"])
    assert await state() == ("2026-01-05 23:59:59", None)

    await chores.chore_update(grocy, "Bins", rescheduled_date=f"{moved}", reassigned_to=user)
    await chores.chore_execute(grocy, "Bins")
    tomorrow = (now + timedelta(days=1)).date()
    assert await state() == (f"{tomorrow} 23:59:59", None)

    for assignment in ("in-alphabetical-order", "who-least-did-first", "random"):
        await chores.chore_update(grocy, "Bins", assignment_type=assignment, assigned_to=[user])
        assert (await state())[1] == user, assignment
        await chores.chore_update(grocy, "Bins", assignment_type="no-assignment")
        assert (await state())[1] is None, assignment

    await chores.chore_update(grocy, "Bins", period_type="monthly", day_of_month=5)
    next_month = (now.replace(day=1) + timedelta(days=32)).replace(day=5).date()
    assert (await state())[0] == f"{next_month} 23:59:59"
    await chores.chore_update(grocy, "Bins", period_type="hourly", period_interval=5)
    assert (await state())[0] == f"{now.date()} 05:00:00"  # a day's chore was done at 00:00


async def test_retired_records_leave_the_lists_but_not_grocy(grocy):
    chore, battery = "Take out recycling", "Kitchen Scale Battery"

    async def listed() -> tuple[bool, bool, bool]:
        return (
            chore in await chores.chore_list(grocy),
            battery in await batteries.battery_list(grocy),
            "(inactive)" not in await locations.location_list(grocy),
        )

    held = await _held(grocy, "Rice")
    for active in (False, True):
        await chores.chore_update(grocy, chore, active=active)
        await batteries.battery_update(grocy, battery, active=active)
        await locations.location_update(grocy, "Pantry", active=active)
        assert await listed() == (active, active, active)
        for details in (
            await chores.chore_details(grocy, chore),
            await batteries.battery_details(grocy, battery),
        ):
            assert ("Active: no" in details) == (not active)
        if not active:
            with pytest.raises(GrocyValidationError, match="Source location does not exist"):
                await stock.stock_transfer(grocy, "Rice", 1, "Fridge", from_location="Pantry")
        assert await _held(grocy, "Rice") == held


async def test_task_update_empties_what_clear_names(grocy):
    task = (await _by_name(grocy, "tasks"))["Wipe fridge shelves"]
    user = (await grocy.get_current_user())["id"]
    fields = ("due_date", "category_id", "assigned_to_user_id", "description")
    await tasks.task_update(
        grocy, task["id"], due_date="2026-12-30", category="Groceries", assigned_to=user
    )
    line = next(row for row in (await tasks.task_list(grocy)).splitlines() if "Wipe" in row)
    assert "due: 2026-12-30, category: Groceries, assigned to:" in line
    await tasks.task_update(
        grocy, task["id"], clear=["due_date", "category", "assigned_to", "description"]
    )
    task = await grocy.get_object("tasks", task["id"])
    assert [task[field] for field in fields] == [None] * 4


async def test_product_units_need_a_conversion_which_grocy_would_make_up(grocy):
    units = await _by_name(grocy, "quantity_units")
    eggs = (await _by_name(grocy, "products"))["Eggs"]
    piece = next(unit for unit in units.values() if unit["id"] == eggs["qu_id_stock"])
    other = next(unit for unit in units.values() if unit["id"] != eggs["qu_id_stock"])
    with pytest.raises(GrocyValidationError, match=f"no conversion from {other['name']}"):
        await products.product_update(grocy, "Eggs", purchase_unit=other["name"])

    await grocy.create_object(
        "quantity_unit_conversions",
        {
            "from_qu_id": other["id"],
            "to_qu_id": piece["id"],
            "factor": 10,
            "product_id": eggs["id"],
        },
    )
    await products.product_update(grocy, "Eggs", purchase_unit=other["name"])
    await products.product_add_barcode(grocy, "Eggs", "4001234", 1, other["name"])
    details = await products.product_details(grocy, "Eggs")
    assert f"purchase {other['name']}, " in details
    assert f"1 {other['name']} = 10 {piece['name']}" in details
    assert f"4001234: 1 {other['name']}" in details
    assert (await grocy.get_stock_by_barcode("4001234"))["product"]["id"] == eggs["id"]
    await products.product_add_barcode(grocy, "Eggs", "Ab-12")
    assert (await grocy.get_stock_by_barcode("aB-12"))["product"]["id"] == eggs["id"]
    with pytest.raises(GrocyValidationError, match="Ab-12 already belongs to 'Eggs'"):
        await products.product_add_barcode(grocy, "Garlic", "aB-12")
    await products.product_remove_barcode(grocy, "4001234")
    assert "4001234" not in await products.product_details(grocy, "Eggs")


async def test_product_update_empties_and_retires_and_brings_back(grocy):
    await products.product_update(
        grocy, "Garlic", store="Farmers Market", description="Bulbs", parent_product="Eggs"
    )
    fields = ("shopping_location_id", "description", "parent_product_id", "product_group_id")
    garlic = (await _by_name(grocy, "products"))["Garlic"]
    assert None not in [garlic[field] for field in fields[:3]]
    with pytest.raises(GrocyValidationError, match="'Garlic' .* has a parent product itself"):
        await products.product_update(grocy, "Rice", parent_product="Garlic")
    await products.product_update(
        grocy, "Garlic", clear=["store", "description", "parent_product", "product_group"]
    )
    garlic = (await _by_name(grocy, "products"))["Garlic"]
    assert [garlic[field] for field in fields] == [None] * 4

    with pytest.raises(GrocyValidationError, match="still has"):
        await products.product_update(grocy, "Eggs", active=False)
    await grocy.create_object(
        "products",
        {
            "name": "Ink",
            "location_id": garlic["location_id"],
            "qu_id_stock": garlic["qu_id_stock"],
            "qu_id_purchase": garlic["qu_id_stock"],
        },
    )
    for active in (False, True):
        await products.product_update(grocy, "Ink", active=active)
        state = await products.product_details(grocy, "Ink")
        assert f"Active: {'yes' if active else 'no'}" in state


async def test_new_stock_takes_the_freezing_days_only_in_a_freezer_that_is_named(grocy):
    await locations.location_create(grocy, "Chest freezer", is_freezer=True)
    await products.product_update(
        grocy,
        "Garlic",
        location="Chest freezer",
        default_best_before_days=30,
        default_best_before_days_after_freezing=7,
    )
    before = len(await _entries(grocy, "Garlic"))
    await stock.stock_add(grocy, "Garlic", 1)
    await stock.stock_add(grocy, "Garlic", 1, location="Chest freezer")
    today = (await grocy.get_local_time()).date()
    added = (await _entries(grocy, "Garlic"))[before:]
    assert [entry["best_before_date"] for entry in added] == [
        (today + timedelta(days=days)).isoformat() for days in (30, 7)
    ]


async def test_an_included_recipe_counts_and_a_deleted_one_takes_its_meals(grocy):
    omelette, pasta = "Tomato Omelette", "Pasta Pomodoro"
    alone = await _needs(grocy, omelette)
    assert "Pasta" not in alone
    await recipes.recipe_set_included(grocy, omelette, pasta, 2)
    assert (await _needs(grocy, omelette))["Pasta"] == 2
    assert f"2 serving(s) of '{pasta}'" in await recipes.recipe_details(grocy, omelette)
    for outer, inner in ((pasta, omelette), (pasta, pasta)):
        with pytest.raises(GrocyValidationError, match="Recursive nested recipe"):
            await recipes.recipe_set_included(grocy, outer, inner)
    with pytest.raises(GrocyValidationError, match=f"is included in '{omelette}'"):
        await recipes.recipe_delete(grocy, pasta)
    await recipes.recipe_set_included(grocy, omelette, pasta, 0)
    assert await _needs(grocy, omelette) == alone

    planned = (await _by_name(grocy, "recipes"))[pasta]["id"]
    before = await grocy.get_objects("meal_plan")
    meals = [meal["id"] for meal in before if meal["recipe_id"] == planned]
    assert f"{len(meals)} meal plan entr" in await recipes.recipe_delete(grocy, pasta)
    after = {meal["id"] for meal in await grocy.get_objects("meal_plan")}
    assert meals and after == {meal["id"] for meal in before} - set(meals)


async def test_an_ingredient_takes_another_product_with_its_unit(grocy):
    recipe = "Fluffy Pancakes"
    pancakes = (await _by_name(grocy, "recipes"))[recipe]["id"]
    flour, bread = [(await _by_name(grocy, "products"))[name] for name in ("Flour", "Bread")]
    assert flour["qu_id_stock"] != bread["qu_id_stock"]
    position = next(
        row["id"]
        for row in await grocy.get_objects("recipes_pos", f"recipe_id={pancakes}")
        if row["product_id"] == flour["id"]
    )
    await recipes.recipe_update_ingredient(
        grocy, position, product="Bread", amount=3, variable_amount="a lot", note="soft"
    )
    row = await grocy.get_object("recipes_pos", position)
    assert (row["product_id"], row["qu_id"]) == (bread["id"], bread["qu_id_stock"])
    assert (await _needs(grocy, recipe))["Bread"] == 3
    await recipes.recipe_update_ingredient(grocy, position, clear=["variable_amount", "note"])
    row = await grocy.get_object("recipes_pos", position)
    assert (row["variable_amount"], row["note"]) == (None, None)


async def test_a_recipe_books_the_product_it_makes_until_that_is_cleared(grocy):
    recipe = "Tomato Omelette"
    await recipes.recipe_update(grocy, recipe, product="Eggs", desired_servings=1)
    assert "Makes: 'Eggs'" in await recipes.recipe_details(grocy, recipe)
    before = sum((await _held(grocy, "Eggs")).values())
    used = (await _needs(grocy, recipe))["Eggs"]
    await recipes.recipe_consume(grocy, recipe, allow_partial=True)
    assert sum((await _held(grocy, "Eggs")).values()) == before - used + 1
    await recipes.recipe_update(grocy, recipe, clear=["product"])
    assert "Makes:" not in await recipes.recipe_details(grocy, recipe)


async def test_a_planned_product_shows_and_counts_for_the_shopping_list(grocy):
    day = (await grocy.get_local_time()).date().isoformat()
    await meal_plan.meal_plan_add(grocy, day, product="Rice", product_amount=5000)
    line = next(
        row for row in (await meal_plan.meal_plan_list(grocy)).splitlines() if "Rice" in row
    )
    assert "(product): Rice, 5000 in its stock unit" in line
    await shopping.shopping_list_clear(grocy, 1)
    await meal_plan.meal_plan_add_to_shopping_list(grocy)
    rice = (await _by_name(grocy, "products"))["Rice"]["id"]
    listed = await grocy.get_objects("shopping_list")
    assert rice in {row["product_id"] for row in listed}


async def test_unit_conversions_get_their_inverse_and_grocy_guards_no_use(grocy):
    units = await _by_name(grocy, "quantity_units")
    eggs = (await _by_name(grocy, "products"))["Eggs"]
    other = next(unit for unit in units.values() if unit["id"] != eggs["qu_id_stock"])

    async def factors() -> list[float]:
        rows = await grocy.get_objects("quantity_unit_conversions", f"product_id={eggs['id']}")
        return sorted(float(row["factor"]) for row in rows)

    await products.product_set_unit_conversion(grocy, "Eggs", other["name"], 4)
    assert await factors() == [0.25, 4]
    await products.product_set_unit_conversion(grocy, "Eggs", other["name"], 8)
    assert await factors() == [0.125, 8]

    await products.product_add_barcode(grocy, "Eggs", "4001234", 1, other["name"])
    with pytest.raises(GrocyValidationError, match="barcode 4001234"):
        await products.product_remove_unit_conversion(grocy, "Eggs", other["name"])
    await products.product_remove_barcode(grocy, "4001234")
    await products.product_remove_unit_conversion(grocy, "Eggs", other["name"])
    assert await factors() == []

    # Grocy itself deletes a conversion that a barcode still needs, which the tool refuses
    await products.product_set_unit_conversion(grocy, "Eggs", other["name"], 4)
    await products.product_add_barcode(grocy, "Eggs", "4001234", 1, other["name"])
    rows = await grocy.get_objects("quantity_unit_conversions", f"product_id={eggs['id']}")
    await grocy.delete_object("quantity_unit_conversions", rows[0]["id"])
    assert await factors() == []


async def test_meal_plan_section_delete_leaves_its_entries_without_a_section(grocy):
    await meal_plan.meal_plan_section_create(grocy, "Snack", 99)
    snack = (await _by_name(grocy, "meal_plan_sections"))["Snack"]["id"]
    await meal_plan.meal_plan_add(grocy, "2030-01-07", note="nuts", section_id=snack)

    await meal_plan.meal_plan_section_delete(grocy, snack)

    entry = next(e for e in await grocy.get_objects("meal_plan") if e.get("note") == "nuts")
    assert entry["section_id"] == -1
    assert snack not in [s["id"] for s in await grocy.get_objects("meal_plan_sections")]


async def test_shopping_list_create_and_rename_keep_names_unique(grocy):
    await shopping.shopping_list_create(grocy, "Camping", "For the trip")
    camping = (await _by_name(grocy, "shopping_lists"))["Camping"]["id"]
    with pytest.raises(GrocyValidationError, match="the same 'name' already exists"):
        await shopping.shopping_list_create(grocy, "Camping")

    await shopping.shopping_list_rename(grocy, camping, "Holidays")

    assert (await _by_name(grocy, "shopping_lists"))["Holidays"]["id"] == camping


async def _new_product(grocy: GrocyClient, name: str, unit: int, **fields) -> int:
    location = (await grocy.get_objects("locations"))[0]["id"]
    data = {"name": name, "qu_id_stock": unit, "qu_id_purchase": unit, "location_id": location}
    return await grocy.create_object("products", {**data, **fields})


async def test_a_conversion_the_parent_needs_stays(grocy):
    units = await _by_name(grocy, "quantity_units")
    piece, pack = units["Piece"]["id"], units["Pack"]["id"]
    parent = await _new_product(grocy, "Any eggs", piece)
    child = await _new_product(grocy, "Boxed eggs", pack, parent_product_id=parent)
    await products.product_set_unit_conversion(grocy, str(child), "Pack", 6, "Piece")

    with pytest.raises(GrocyValidationError, match="parent product 'Any eggs'"):
        await products.product_remove_unit_conversion(grocy, str(child), "Piece")


async def test_the_steps_of_a_merge_refusal_lead_to_a_merge(grocy):
    units = await _by_name(grocy, "quantity_units")
    piece, pack = units["Piece"]["id"], units["Pack"]["id"]
    keep = await _new_product(grocy, "Keep", piece)
    remove = await _new_product(grocy, "Remove", piece)
    await products.product_set_unit_conversion(grocy, str(keep), "Pack", 6)
    await products.product_set_unit_conversion(grocy, str(remove), "Pack", 4)
    await grocy.update_object("products", remove, {"qu_id_purchase": pack})
    recipe = await grocy.create_object("recipes", {"name": "Cake"})
    ingredient = await grocy.create_object(
        "recipes_pos", {"recipe_id": recipe, "product_id": remove, "amount": 4, "qu_id": pack}
    )
    item = await grocy.create_object(
        "shopping_list",
        {"product_id": remove, "amount": 4, "qu_id": pack, "shopping_list_id": 1},
    )

    with pytest.raises(GrocyValidationError) as refusal:
        await product_merge.product_merge(grocy, str(keep), str(remove))
    for step in (
        f"set purchase_unit of [{remove}] Remove to {piece} with product_update",
        f"recipe_update_ingredient with product {remove} on position_id {ingredient}",
        f'shopping_list_update with data {{"qu_id": {piece}}} on item_id {item}',
    ):
        assert step in str(refusal.value)
    await products.product_update(grocy, str(remove), purchase_unit=str(piece))
    await recipes.recipe_update_ingredient(grocy, ingredient, product=str(remove))
    await shopping.shopping_list_update(grocy, item, {"qu_id": piece})
    for entity, row_id in (("recipes_pos", ingredient), ("shopping_list", item)):
        row = await grocy.get_object(entity, row_id)
        assert (row["qu_id"], row["amount"]) == (piece, 4)
    await products.product_remove_unit_conversion(grocy, str(remove), str(pack), str(piece))
    await product_merge.product_merge(grocy, str(keep), str(remove))

    assert (await grocy.get_object("recipes_pos", ingredient))["product_id"] == keep
