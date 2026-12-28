"""Tests for the tasks core module."""

from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from grocy_mcp.core.tasks import task_complete, task_create, task_list, task_undo, task_update
from grocy_mcp.exceptions import GrocyNotFoundError, GrocyValidationError


async def test_task_list():
    client = AsyncMock()
    client.get_tasks.return_value = [
        {
            "id": 1,
            "name": "Buy groceries",
            "done": 0,
            "due_date": "2026-04-05",
            "category_id": None,
            "assigned_to_user": {"display_name": "Alex"},
        },
        {
            "id": 2,
            "name": "Call dentist",
            "done": 0,
            "due_date": None,
            "category_id": 3,
            "description": "Before\nnoon",
        },
    ]
    client.get_objects.return_value = [{"id": 3, "name": "Health"}]
    result = await task_list(client)
    assert "Buy groceries" in result
    assert "Call dentist" in result
    assert "due: 2026-04-05" in result
    assert "Call dentist, category: Health, description: Before noon" in result
    assert "assigned to: Alex" in result


async def test_task_list_hides_done():
    client = AsyncMock()
    client.get_tasks.return_value = [{"id": 2, "name": "Open task", "done": 0}]
    result = await task_list(client)
    assert "Open task" in result
    assert "Done task" not in result


async def test_task_list_show_done():
    client = AsyncMock()
    client.get_objects.return_value = [
        {"id": 1, "name": "Done task", "done": 1},
        {"id": 2, "name": "Open task", "done": 0},
    ]
    result = await task_list(client, show_done=True)
    assert "Done task" in result
    assert "Open task" in result
    assert "(done)" in result


async def test_task_list_empty():
    client = AsyncMock()
    client.get_tasks.return_value = []
    result = await task_list(client)
    assert result == "No tasks found."


async def test_task_create():
    client = AsyncMock()
    client.create_object.return_value = 10
    result = await task_create(client, "Buy milk")
    client.create_object.assert_called_once_with("tasks", {"name": "Buy milk"})
    assert "'Buy milk'" in result
    assert "10" in result


async def test_task_create_with_all_options():
    client = AsyncMock()
    client.get_users.return_value = [{"id": 2}]
    client.create_object.return_value = 11
    result = await task_create(
        client, "Fix door", due_date="2026-04-10", assigned_to=2, description="Squeaky"
    )
    client.create_object.assert_called_once_with(
        "tasks",
        {
            "name": "Fix door",
            "due_date": "2026-04-10",
            "assigned_to_user_id": 2,
            "description": "Squeaky",
        },
    )
    assert "'Fix door'" in result


async def test_task_create_takes_a_category_by_name():
    client = AsyncMock()
    client.get_objects.return_value = [{"id": 8, "name": "Health"}]
    await task_create(client, "Call dentist", category="health")
    client.create_object.assert_awaited_once_with(
        "tasks", {"name": "Call dentist", "category_id": 8}
    )


async def test_task_complete_sends_the_time_in_grocys_form():
    client = AsyncMock()
    client.get_time_zone.return_value = ZoneInfo("Europe/Berlin")

    result = await task_complete(client, 5, "2026-12-19T17:00:00Z")

    client.complete_task.assert_awaited_once_with(5, "2026-12-19 18:00:00")
    assert result == "Task 5 marked as done at 2026-12-19 18:00:00."


@pytest.mark.parametrize("given", ["2026-12-19", "yesterday"])  # Grocy takes no date alone
async def test_task_complete_refuses_a_time_grocy_would_replace_with_now(given):
    client = AsyncMock()

    with pytest.raises(GrocyValidationError, match="done_time"):
        await task_complete(client, 5, given)

    client.complete_task.assert_not_awaited()


async def test_task_undo():
    client = AsyncMock()
    result = await task_undo(client, 5)
    client.undo_task.assert_called_once_with(5)
    assert "5" in result
    assert "not done" in result


async def test_task_create_refuses_a_due_date_that_is_not_a_date():
    client = AsyncMock()
    with pytest.raises(GrocyValidationError, match="due_date must be formatted as YYYY-MM-DD"):
        await task_create(client, "Buy present", due_date="next friday")
    client.create_object.assert_not_awaited()


async def test_task_list_names_the_user_of_a_done_task_by_id():
    client = AsyncMock()
    client.get_objects.return_value = [
        {"id": 1, "name": "Done task", "done": 1, "assigned_to_user_id": 3}
    ]
    assert "assigned to: user 3" in await task_list(client, show_done=True)


@pytest.mark.parametrize(
    ("kwargs", "sent", "reply"),
    [
        (
            {"name": " Call Ann ", "assigned_to": 3},
            {"name": "Call Ann", "assigned_to_user_id": 3},
            "name 'Call Ann', assigned_to user 3",
        ),
        ({"category": "health"}, {"category_id": 8}, "category 'Health'"),
        (
            {"description": "Now", "clear": ["due_date", "category"]},
            {"description": "Now", "due_date": None, "category_id": None},
            "description, due_date cleared, category cleared",
        ),
    ],
)
async def test_task_update(kwargs, sent, reply):
    client = AsyncMock()
    client.get_users.return_value = [{"id": 3}]
    client.get_objects.return_value = [{"id": 8, "name": "Health"}]
    assert await task_update(client, 1, **kwargs) == f"Task 1 updated: {reply}."
    client.update_object.assert_awaited_once_with("tasks", 1, sent)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"name": ""}, "name must not be blank"),
        ({"due_date": "soon"}, "due_date must be formatted"),
        ({"due_date": "2026-12-30", "clear": ["due_date"]}, "either a new value or clear"),
        ({"clear": ["done"]}, "clear cannot empty done"),
    ],
)
async def test_task_update_refuses_what_makes_no_sense(kwargs, message):
    client = AsyncMock()
    with pytest.raises(GrocyValidationError, match=message):
        await task_update(client, 1, **kwargs)
    client.update_object.assert_not_called()


async def test_task_update_refuses_a_user_that_does_not_exist():
    client = AsyncMock()
    client.get_users.return_value = [{"id": 3}]
    with pytest.raises(GrocyNotFoundError, match="User 9 does not exist"):
        await task_update(client, 1, assigned_to=9)
    client.update_object.assert_not_called()
