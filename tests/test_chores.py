"""Tests for the chores core module."""

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest

from grocy_mcp.core.chores import (
    chore_create,
    chore_details,
    chore_execute,
    chore_list,
    chore_overdue,
    chore_undo,
    chore_update,
)
from grocy_mcp.exceptions import GrocyNotFoundError, GrocyServerError, GrocyValidationError


@pytest.fixture
def mock_client():
    client = AsyncMock()
    client.get_chores.return_value = [
        {
            "chore_id": 1,
            "chore_name": "Vacuum",
            "next_estimated_execution_time": "2026-01-01 10:00:00",
            "last_tracked_time": "2025-12-01 10:00:00",
        },
        {
            "chore_id": 2,
            "chore_name": "Mop floors",
            "next_estimated_execution_time": "2099-01-01 10:00:00",
            "last_tracked_time": None,
        },
    ]
    client.execute_chore.return_value = None
    client.get_chore_executions.return_value = [
        {"id": 100, "chore_id": 1, "tracked_time": "2026-01-01 10:00:00"},
        {"id": 101, "chore_id": 1, "tracked_time": "2026-02-01 10:00:00"},
    ]
    client.undo_chore_execution.return_value = None
    client.get_chore.return_value = {"next_estimated_execution_time": "2026-02-01 10:00:00"}
    client.create_object.return_value = 5
    client.get_local_time.return_value = datetime(2026, 3, 31, 12, 0)
    return client


async def test_chore_lists_show_whose_turn_it_is(mock_client):
    alex = {"next_execution_assigned_user": {"id": 1, "display_name": "Alex"}}
    mock_client.get_chores.return_value = [mock_client.get_chores.return_value[0] | alex]
    due = "2026-01-01 10:00:00, assigned to: Alex"
    assert f"  [1] Vacuum, next: {due}" in (await chore_list(mock_client)).splitlines()
    assert f"  [1] Vacuum, was due: {due}" in (await chore_overdue(mock_client)).splitlines()


async def test_chore_list(mock_client):
    mock_client.get_chores.return_value.append(
        {
            "chore_id": 3,
            "chore_name": "Defrost",
            "next_estimated_execution_time": "2999-12-31 23:59:59",
        }
    )
    result = await chore_list(mock_client)
    assert result.splitlines() == [
        "Chores:",
        "  [1] Vacuum, next: 2026-01-01 10:00:00",
        "  [2] Mop floors, next: 2099-01-01 10:00:00",
        "  [3] Defrost, next: not scheduled",
    ]


async def test_chore_overdue_goes_by_grocys_local_time(mock_client):
    mock_client.get_chores.return_value = [
        {
            "chore_id": 1,
            "chore_name": "Bins",
            "next_estimated_execution_time": "2026-12-19 18:00:00",
        },
        {
            "chore_id": 2,
            "chore_name": "Dust",
            "next_estimated_execution_time": "2026-12-19 19:00:00",
        },
    ]
    # 18:30 where Grocy runs, whatever this machine's clock or time zone is
    mock_client.get_local_time.return_value = datetime(2026, 12, 19, 18, 30)
    result = await chore_overdue(mock_client)
    assert result.splitlines() == ["Overdue chores:", "  [1] Bins, was due: 2026-12-19 18:00:00"]


@pytest.mark.parametrize(
    ("given", "sent"),
    [
        ("2026-12-19", "2026-12-19"),  # Grocy takes a date for a chore
        (" 2026-12-19 07:30 ", "2026-12-19 07:30:00"),
        ("2026-12-19T06:30:00Z", "2026-12-19 07:30:00"),
    ],
)
async def test_chore_execute_sends_the_time_in_a_form_grocy_takes(mock_client, given, sent):
    mock_client.get_time_zone.return_value = ZoneInfo("Europe/Berlin")
    with patch("grocy_mcp.core.chores.resolve_chore", return_value=1):
        result = await chore_execute(mock_client, "Vacuum", tracked_time=given)

    mock_client.execute_chore.assert_awaited_once_with(1, None, sent, skipped=False)
    assert result == f"Chore 'Vacuum' executed at {sent}."


@pytest.mark.parametrize("given", ["yesterday", "19.12.2026", "2026-12-32"])
async def test_chore_execute_refuses_a_time_grocy_would_replace_with_now(mock_client, given):
    with pytest.raises(GrocyValidationError, match="A date such as '2026-12-19' is taken too"):
        await chore_execute(mock_client, "Vacuum", tracked_time=given)

    mock_client.execute_chore.assert_not_awaited()


@pytest.mark.parametrize(
    ("after", "reported"),
    [
        ([{"id": 8}], "was recorded as done, but Grocy then failed"),
        ([{"id": 7}], "^User does not exist$"),
        (GrocyServerError("down"), "could not be checked"),
    ],
    ids=["recorded", "not recorded", "unknown"],
)
@pytest.mark.parametrize("error", [GrocyValidationError, GrocyServerError])
async def test_a_failed_chore_reports_whether_grocy_recorded_it(
    mock_client, after, reported, error
):
    mock_client.get_objects.side_effect = [[{"id": 7}], after]
    mock_client.execute_chore.side_effect = error("User does not exist")
    with (
        patch("grocy_mcp.core.chores.resolve_chore", return_value=1),
        pytest.raises(error, match=reported),
    ):
        await chore_execute(mock_client, "Vacuum")


async def test_a_failed_chore_does_not_take_an_overlapping_execution_for_its_own(mock_client):
    log = [{"id": 7}]

    async def newest(*_, **__):
        await asyncio.sleep(0)
        return log[-1:]

    async def execute(chore_id, done_by, tracked_time, skipped):
        await asyncio.sleep(0)
        if done_by == 99:
            raise GrocyValidationError("Chore is not active")
        log.append({"id": log[-1]["id"] + 1})

    mock_client.get_objects.side_effect = newest
    mock_client.execute_chore.side_effect = execute
    with patch("grocy_mcp.core.chores.resolve_chore", return_value=1):
        failed, done = await asyncio.gather(
            chore_execute(mock_client, "Vacuum", done_by=99),
            chore_execute(mock_client, "Vacuum"),
            return_exceptions=True,
        )
    assert str(failed) == "Chore is not active"
    assert done == "Chore 'Vacuum' executed."


async def test_chore_undo(mock_client):
    with patch("grocy_mcp.core.chores.resolve_chore", return_value=1):
        result = await chore_undo(mock_client, "Vacuum")
        mock_client.get_chore_executions.assert_called_once_with(1)
        # Should undo the most recent execution (id=101)
        mock_client.undo_chore_execution.assert_called_once_with(101)
        assert result.endswith("Next: 2026-02-01 10:00:00.")


async def test_chore_undo_skips_executions_already_undone(mock_client):
    mock_client.get_chore_executions.return_value = [
        {"id": 100, "chore_id": 1, "undone": 0},
        {"id": 101, "chore_id": 1, "undone": 1},
    ]
    with patch("grocy_mcp.core.chores.resolve_chore", return_value=1):
        await chore_undo(mock_client, "Vacuum")
    mock_client.undo_chore_execution.assert_called_once_with(100)


@pytest.mark.parametrize(
    ("undone", "reported"),
    [(1, "101 of chore 'Vacuum' was undone, but Grocy"), (0, "^no next user$")],
)
async def test_a_failed_chore_undo_reports_whether_grocy_saved_it(mock_client, undone, reported):
    rows = [{"id": 100, "undone": 0}, {"id": 101, "undone": 0}]
    mock_client.get_chore_executions.side_effect = [rows, [rows[0], {"id": 101, "undone": undone}]]
    mock_client.undo_chore_execution.side_effect = GrocyServerError("no next user")
    with (
        patch("grocy_mcp.core.chores.resolve_chore", return_value=1),
        pytest.raises(GrocyServerError, match=reported),
    ):
        await chore_undo(mock_client, "Vacuum")


async def test_chore_create(mock_client):
    result = await chore_create(mock_client, "Water plants")
    mock_client.create_object.assert_called_once_with(
        "chores",
        {
            "name": "Water plants",
            "period_type": "manually",
            "period_interval": 1,
            "period_config": "",
            "period_days": None,
            "track_date_only": 0,
            "assignment_type": "no-assignment",
            "assignment_config": "",
        },
    )
    assert result == "Chore 'Water plants' created (ID 5)."


@pytest.mark.parametrize(
    ("kwargs", "sent"),
    [
        (
            {"period_type": "weekly", "period_interval": 2, "weekdays": ["Monday", " friday"]},
            {"period_interval": 2, "track_date_only": 1, "period_config": "monday,friday"},
        ),
        (
            {"period_type": "monthly", "day_of_month": 15, "start_date": "2027-01-15"},
            {"track_date_only": 1, "period_days": 15, "start_date": "2027-01-15 00:00:00"},
        ),
        ({"period_type": "hourly", "period_interval": 8}, {"track_date_only": 0}),
        ({"period_type": "daily", "description": "Morning"}, {"description": "Morning"}),
    ],
)
async def test_chore_create_with_a_schedule(mock_client, kwargs, sent):
    await chore_create(mock_client, "Water plants", **kwargs)
    data = mock_client.create_object.call_args.args[1]
    assert data["period_type"] == kwargs["period_type"]
    assert sent.items() <= data.items()


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"period_type": "fortnightly"}, "period_type must be one of"),
        ({"period_interval": 0}, "at least 1"),
        ({"period_type": "weekly"}, "weekdays is required"),
        ({"period_type": "daily", "weekdays": ["monday"]}, "weekdays is required"),
        ({"period_type": "weekly", "weekdays": ["mon"]}, "Unknown weekday"),
        ({"period_type": "monthly"}, "day_of_month is required"),
        ({"period_type": "monthly", "day_of_month": 32}, "between 1 and 31"),
        ({"start_date": "15.01.2027"}, "YYYY-MM-DD"),
    ],
)
async def test_chore_create_refuses_an_invalid_schedule(mock_client, kwargs, message):
    with pytest.raises(GrocyValidationError, match=message):
        await chore_create(mock_client, "Water plants", **kwargs)
    mock_client.create_object.assert_not_called()


async def test_chore_create_lets_grocy_choose_who_starts(mock_client):
    mock_client.get_users.return_value = [{"id": 1}, {"id": 3}]
    await chore_create(
        mock_client, "Bins", assignment_type="in-alphabetical-order", assigned_to=[3, 1, 3]
    )
    data = mock_client.create_object.call_args.args[1]
    assert data["assignment_config"] == "3,1"
    mock_client.assign_next_chore_execution.assert_awaited_once_with(5)


async def test_chore_create_reports_that_it_created_when_grocy_then_fails(mock_client):
    mock_client.get_users.return_value = [{"id": 1}]
    mock_client.assign_next_chore_execution.side_effect = GrocyValidationError("broken")
    with pytest.raises(GrocyServerError, match=r"'Bins' created \(ID 5\), but .* broken"):
        await chore_create(mock_client, "Bins", assignment_type="random", assigned_to=[1])


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"assigned_to": [1]}, "assigned_to needs an assignment_type"),
        ({"assignment_type": "random"}, "random needs assigned_to"),
        ({"assignment_type": "fair", "assigned_to": [1]}, "assignment_type must be one of"),
        ({"product": "4"}, "needs product_amount"),
        ({"product": "4", "product_amount": 0}, "more than 0"),
        ({"product_amount": 1}, "product_amount needs product"),
        ({"name": " "}, "name must not be blank"),
    ],
)
async def test_chore_create_refuses_what_does_not_go_together(mock_client, kwargs, message):
    mock_client.get_users.return_value = [{"id": 1}]
    with pytest.raises(GrocyValidationError, match=message):
        await chore_create(mock_client, **{"name": "Bins"} | kwargs)
    mock_client.create_object.assert_not_called()


WEEKLY = {
    "id": 7,
    "name": "Bins",
    "period_type": "weekly",
    "period_interval": 2,
    "period_config": "monday,friday",
    "assignment_type": "random",
    "assignment_config": "1,3",
    "start_date": "2026-01-01 08:00:00",
}


@pytest.mark.parametrize(
    ("kwargs", "sent"),
    [
        (
            {"weekdays": ["Sunday"]},
            {
                "period_type": "weekly",
                "period_interval": 2,
                "period_config": "sunday",
                "period_days": None,
            },
        ),
        (
            {"period_type": "monthly", "day_of_month": 5},
            {
                "period_type": "monthly",
                "period_interval": 2,
                "period_config": "",
                "period_days": 5,
                "track_date_only": 1,
            },
        ),
        (
            {"assignment_type": "who-least-did-first"},
            {"assignment_type": "who-least-did-first", "assignment_config": "1,3"},
        ),
        (
            {"assignment_type": "no-assignment"},
            {"assignment_type": "no-assignment", "assignment_config": ""},
        ),
        ({"assigned_to": [3]}, {"assignment_type": "random", "assignment_config": "3"}),
        ({"rescheduled_date": "2026-12-30"}, {"rescheduled_date": "2026-12-30"}),
        (
            {"clear": ["product"]},
            {"consume_product_on_execution": 0, "product_id": None, "product_amount": None},
        ),
        ({"active": False}, {"active": 0}),
        # a chore is due at the time of day of its start date
        ({"start_date": "2026-12-30"}, {"start_date": "2026-12-30 08:00:00"}),
    ],
)
async def test_chore_update_changes_only_what_is_given(mock_client, kwargs, sent):
    mock_client.get_object.return_value = WEEKLY
    mock_client.get_users.return_value = [{"id": 1}, {"id": 3}]
    await chore_update(mock_client, "7", **kwargs)
    mock_client.update_object.assert_awaited_once_with("chores", 7, sent)


@pytest.mark.parametrize(
    ("kwargs", "again"),
    [
        ({"assigned_to": [1]}, True),
        ({"reassigned_to": 3}, True),
        ({"clear": ["reassigned_to"]}, True),
        ({"rescheduled_date": "2026-12-30", "name": "Bin day"}, False),
    ],
)
async def test_chore_update_has_grocy_choose_again_when_the_people_change(
    mock_client, kwargs, again
):
    mock_client.get_object.return_value = WEEKLY
    mock_client.get_users.return_value = [{"id": 1}, {"id": 3}]
    await chore_update(mock_client, "7", **kwargs)
    assert mock_client.assign_next_chore_execution.await_count == again


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"day_of_month": 5}, "only for those"),
        ({"period_type": "monthly"}, "day_of_month is required"),
        ({"product_amount": 2}, "takes no product"),
        ({"product": "4", "product_amount": float("nan")}, "must be more than 0"),
        ({"product": "4", "clear": ["product"]}, "either a new value or clear"),
        ({"product_amount": 2, "clear": ["product"]}, "clear empties"),
        ({"clear": ["name"]}, "clear cannot empty name; it takes: description"),
        ({"rescheduled_date": "tomorrow"}, "rescheduled_date must be a date and time"),
    ],
)
async def test_chore_update_refuses_what_does_not_go_together(mock_client, kwargs, message):
    mock_client.get_object.return_value = WEEKLY
    with pytest.raises(GrocyValidationError, match=message):
        await chore_update(mock_client, "7", **kwargs)
    mock_client.update_object.assert_not_called()


async def test_chore_update_keeps_the_day_of_a_monthly_chore(mock_client):
    monthly = {"period_type": "monthly", "period_interval": 1, "period_days": 5}
    mock_client.get_object.return_value = WEEKLY | monthly
    await chore_update(mock_client, "7", period_interval=3)
    sent = mock_client.update_object.await_args.args[2]
    assert (sent["period_interval"], sent["period_days"]) == (3, 5)


async def test_chore_update_changes_no_amount_that_grocy_does_not_take(mock_client):
    # Grocy's form leaves the product when its box is unticked
    unticked = {"product_id": 4, "consume_product_on_execution": 0}
    mock_client.get_object.return_value = WEEKLY | unticked
    with pytest.raises(GrocyValidationError, match="takes no product"):
        await chore_update(mock_client, "7", product_amount=3)
    mock_client.update_object.assert_not_called()


@pytest.mark.parametrize("kwargs", [{"assigned_to": [1, 9]}, {"reassigned_to": 9}])
async def test_chore_update_refuses_a_user_that_does_not_exist(mock_client, kwargs):
    mock_client.get_object.return_value = WEEKLY
    mock_client.get_users.return_value = [{"id": 1}, {"id": 3}]
    with pytest.raises(GrocyNotFoundError, match="User 9 does not exist"):
        await chore_update(mock_client, "7", **kwargs)
    mock_client.update_object.assert_not_called()


async def test_chore_update_reports_what_is_saved_when_grocy_finds_nobody(mock_client):
    mock_client.get_object.return_value = WEEKLY
    mock_client.get_users.return_value = [{"id": 1}]
    mock_client.assign_next_chore_execution.side_effect = GrocyServerError("boom")
    with pytest.raises(GrocyServerError, match="updated: assigned_to 1, but Grocy did not work"):
        await chore_update(mock_client, "7", assigned_to=[1])


async def test_chore_details_of_a_chore_whose_product_was_deleted(mock_client):
    taken = {"consume_product_on_execution": 1, "product_id": 4, "product_amount": 2}
    mock_client.get_chore.return_value = {"chore": WEEKLY | taken}
    mock_client.get_object.side_effect = GrocyNotFoundError("Object not found")
    details = await chore_details(mock_client, "7")
    assert "Takes from stock: 2 of a product that no longer exists (ID 4)" in details


async def test_chore_details(mock_client):
    mock_client.get_object.return_value = {"id": 4, "name": "Trash bags"}
    mock_client.get_chore.return_value = {
        "chore": WEEKLY
        | {
            "active": 0,
            "description": "Both bins",
            "start_date": "2026-01-01 00:00:00",
            "rescheduled_date": "2026-12-30",
            "rescheduled_next_execution_assigned_to_user_id": 3,
            "consume_product_on_execution": 1,
            "product_id": 4,
            "product_amount": 1.0,
        },
        "last_tracked": "2026-12-20 00:00:00",
        "tracked_count": 5,
        "last_done_by": {"display_name": "Alex"},
        "next_estimated_execution_time": "2026-12-30 23:59:59",
        "next_execution_assigned_user": {"display_name": "Kim"},
    }
    assert (await chore_details(mock_client, "7")).splitlines() == [
        "Chore 'Bins' (ID 7):",
        "  Active: no",
        "  Description: Both bins",
        "  Schedule: weekly, period_interval 2, on monday, friday",
        "  Start date: 2026-01-01 00:00:00",
        "  Next: 2026-12-30 23:59:59 (moved by rescheduled_date)",
        "  Assigned to: Kim (this time only, by reassigned_to)",
        "  Assignment: random, among the user IDs 1, 3",
        "  Last done: 2026-12-20 00:00:00 by Alex",
        "  Times done: 5",
        "  Takes from stock: 1 of 'Trash bags' (ID 4), in its stock unit",
    ]


async def test_chore_execute_skips_the_date_it_is_due(mock_client):
    first, then = "2026-12-28 23:59:59", "2027-01-11 23:59:59"
    mock_client.get_chore.side_effect = [
        {"chore": WEEKLY, "next_estimated_execution_time": first},
        {"chore": WEEKLY, "next_estimated_execution_time": then},
        {"chore": WEEKLY, "next_estimated_execution_time": first},
        GrocyServerError("boom"),
    ]
    result = await chore_execute(mock_client, "7", skip=True)
    mock_client.execute_chore.assert_awaited_once_with(7, None, first, skipped=True)
    assert result == f"Chore '7' skipped for {first}. Next: {then}."

    # skipped all the same when the next date cannot be read
    result = await chore_execute(mock_client, "7", tracked_time="2026-12-30", skip=True)
    mock_client.execute_chore.assert_awaited_with(7, None, "2026-12-30", skipped=True)
    assert result == "Chore '7' skipped for 2026-12-30."


@pytest.mark.parametrize(
    ("chore", "due"), [({"period_type": "manually"}, "2026-12-28"), (WEEKLY, None)]
)
async def test_chore_execute_refuses_to_skip_without_a_date(mock_client, chore, due):
    mock_client.get_chore.return_value = {"chore": chore, "next_estimated_execution_time": due}
    with pytest.raises(GrocyValidationError, match="no date to skip"):
        await chore_execute(mock_client, "7", skip=True)
    mock_client.execute_chore.assert_not_called()


async def test_chore_undo_no_executions(mock_client):
    mock_client.get_chore_executions.return_value = []
    with patch("grocy_mcp.core.chores.resolve_chore", return_value=1):
        result = await chore_undo(mock_client, "Vacuum")
        assert "No executions found" in result
        assert "'Vacuum'" in result


async def test_chore_list_empty(mock_client):
    mock_client.get_chores.return_value = []
    result = await chore_list(mock_client)
    assert result == "No chores found."


async def test_chore_execute_refuses_done_by_0_which_grocy_takes_for_the_keys_user():
    client = AsyncMock()
    with pytest.raises(GrocyNotFoundError, match="User 0 does not exist"):
        await chore_execute(client, "1", done_by=0)
    client.execute_chore.assert_not_awaited()


async def test_chore_execute_names_the_user_that_grocy_refuses():
    client = AsyncMock()
    client.get_objects.return_value = []
    client.execute_chore.side_effect = GrocyValidationError("User does not exist")
    with pytest.raises(GrocyNotFoundError, match="User 999 does not exist; system_user_list"):
        await chore_execute(client, "1", done_by=999)
