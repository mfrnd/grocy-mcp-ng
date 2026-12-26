"""Core chore management functions for Grocy."""

from __future__ import annotations

import math

from grocy_mcp.client import GrocyClient
from grocy_mcp.core.locks import keyed_lock, new_registry
from grocy_mcp.core.resolve import resolve_chore, resolve_product
from grocy_mcp.core.users import require_users, unknown_user_error
from grocy_mcp.core.utils import (
    changes_text,
    format_amount,
    format_next_time,
    grocy_time_input,
    is_iso_date,
    is_reference_set,
    is_truthy_value,
    newest_id,
    parse_datetime,
    require_clearable,
    require_dates,
    require_name,
)
from grocy_mcp.exceptions import (
    GrocyError,
    GrocyNotFoundError,
    GrocyServerError,
    GrocyValidationError,
)

CHORE_PERIOD_TYPES = ("manually", "hourly", "daily", "weekly", "monthly", "yearly", "adaptive")
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
NO_ASSIGNMENT = "no-assignment"
CHORE_ASSIGNMENT_TYPES = (
    NO_ASSIGNMENT,
    "in-alphabetical-order",
    "who-least-did-first",
    "random",
)

_chore_locks = new_registry()


def _chore_name(entry: dict) -> str:
    """Name of a chore in Grocy's `/chores` answer, which has it as `chore_name`."""
    return entry.get("chore_name") or f"Chore {entry.get('chore_id')}"


def _assigned_text(entry: dict) -> str:
    """Whose turn it is, for a line of a list; empty when it is nobody's."""
    user = entry.get("next_execution_assigned_user") or {}
    return f" — assigned to: {user['display_name']}" if user.get("display_name") else ""


async def chore_list(client: GrocyClient) -> str:
    """Return a formatted list of all chores."""
    chores = await client.get_chores()
    if not chores:
        return "No chores found."

    lines = ["Chores:"]
    for entry in chores:
        next_exec = format_next_time(entry.get("next_estimated_execution_time"))
        lines.append(
            f"  [{entry.get('chore_id')}] {_chore_name(entry)} — next: {next_exec}"
            f"{_assigned_text(entry)}"
        )

    return "\n".join(lines)


async def chore_overdue(client: GrocyClient) -> str:
    """Return chores that are overdue (next execution time is in the past)."""
    chores = await client.get_chores()
    now = await client.get_local_time()

    overdue = []
    for entry in chores:
        next_exec = parse_datetime(entry.get("next_estimated_execution_time"))
        if next_exec and next_exec < now:
            overdue.append(entry)

    if not overdue:
        return "No overdue chores."

    lines = ["Overdue chores:"]
    for entry in overdue:
        lines.append(
            f"  [{entry.get('chore_id')}] {_chore_name(entry)} — was due: "
            f"{entry['next_estimated_execution_time']}{_assigned_text(entry)}"
        )

    return "\n".join(lines)


def _user_ids(config: object) -> list[int]:
    """The user IDs in a chore's `assignment_config`, which Grocy stores as "1,2"."""
    return [int(part) for part in str(config or "").split(",") if part.strip().isdigit()]


async def chore_details(client: GrocyClient, chore: str) -> str:
    """Return a chore's settings, when it was done last and when it is due next."""
    data = await client.get_chore(await resolve_chore(client, chore))
    row = data["chore"]
    lines = [f"Chore '{row['name']}' (ID {row['id']}):"]
    if not is_truthy_value(row.get("active", 1)):
        lines.append("  Active: no")
    if row.get("description"):
        lines.append(f"  Description: {row['description']}")

    period = row.get("period_type")
    schedule = str(period)
    if period not in ("manually", "adaptive"):
        schedule += f", period_interval {row.get('period_interval') or 1}"
    if period == "weekly":
        schedule += f", on {', '.join(str(row.get('period_config') or 'no day').split(','))}"
    if period == "monthly":
        schedule += f", on day {row.get('period_days')}"
    lines.append(f"  Schedule: {schedule}")
    lines.append(f"  Start date: {row.get('start_date')}")
    moved = " (moved by rescheduled_date)" if row.get("rescheduled_date") else ""
    lines.append(f"  Next: {format_next_time(data.get('next_estimated_execution_time'))}{moved}")

    person = (data.get("next_execution_assigned_user") or {}).get("display_name") or "nobody"
    once = (
        " (this time only, by reassigned_to)"
        if is_reference_set(row.get("rescheduled_next_execution_assigned_to_user_id"))
        else ""
    )
    lines.append(f"  Assigned to: {person}{once}")
    assignment = row.get("assignment_type") or NO_ASSIGNMENT
    if assignment != NO_ASSIGNMENT:
        users = ", ".join(map(str, _user_ids(row.get("assignment_config")))) or "nobody"
        assignment += f", among the user IDs {users}"
    lines.append(f"  Assignment: {assignment}")

    last = format_next_time(data.get("last_tracked"), "never")
    by = (data.get("last_done_by") or {}).get("display_name")
    lines.append(f"  Last done: {last}{f' by {by}' if by else ''}")
    lines.append(f"  Times done: {data.get('tracked_count') or 0}")
    if is_truthy_value(row.get("consume_product_on_execution")) and is_reference_set(
        row.get("product_id")
    ):
        product_id = int(row["product_id"])
        amount = format_amount(float(row.get("product_amount") or 0))
        try:
            product = await client.get_object("products", product_id)
            taken = f"{amount} of '{product['name']}' (ID {product_id}), in its stock unit"
        except GrocyNotFoundError:
            # Grocy keeps the ID in the chore when the product is deleted
            taken = f"{amount} of a product that no longer exists (ID {product_id})"
        lines.append(f"  Takes from stock: {taken}")
    return "\n".join(lines)


async def _day_or_time(client: GrocyClient, value: str, field: str) -> str:
    """A date as given (`YYYY-MM-DD`), which Grocy takes for a chore, or a time in its form."""
    text = value.strip()
    if is_iso_date(text):
        return text
    try:
        return await grocy_time_input(client, text, field)
    except GrocyValidationError as error:
        raise GrocyValidationError(f"{error} A date such as '2026-12-19' is taken too.") from None


async def _next_text(client: GrocyClient, chore_id: int) -> str:
    """When the chore is due now, to end a reply with; "" if unknown, as the change is saved."""
    try:
        details = await client.get_chore(chore_id)
    except GrocyError:
        return ""
    return f" Next: {format_next_time(details.get('next_estimated_execution_time'))}."


async def chore_execute(
    client: GrocyClient,
    chore: str,
    done_by: int | None = None,
    tracked_time: str | None = None,
    skip: bool = False,
) -> str:
    """Execute (mark as done) a chore, at `tracked_time` or now, or `skip` its next date.

    `tracked_time` is a date (`YYYY-MM-DD`), which Grocy takes for a chore, or a date and time
    as `grocy_time_input` takes it. A chore that Grocy tracks by date only keeps the day.

    Grocy records the execution before it consumes the product a chore may have and assigns the
    next one, and keeps the record when one of these fails. The error then says that the chore was
    recorded, so that nobody executes it a second time. The lock keeps an overlapping execution
    from being taken for this one; it covers this server process only.

    A skipped date is recorded too, at the time the chore was due, as Grocy's web interface does:
    a chore skipped today that is due tomorrow would otherwise still be due tomorrow.

    Grocy itself refuses a `done_by` that no user has, without the permission USERS_READ, but
    takes 0 for the key's own user; so 0 and below are refused here.

    Raises:
        GrocyNotFoundError: No user has the ID `done_by`.
    """
    if done_by is not None and done_by < 1:
        raise unknown_user_error(done_by)
    if tracked_time is not None:
        tracked_time = await _day_or_time(client, tracked_time, "tracked_time")
    chore_id = await resolve_chore(client, chore)
    action = "skipped" if skip else "done"
    async with keyed_lock(_chore_locks, chore_id):
        if skip:
            details = await client.get_chore(chore_id)
            due = details.get("next_estimated_execution_time")
            if details["chore"].get("period_type") == "manually" or not due:
                raise GrocyValidationError(
                    f"Chore '{chore}' has no schedule or is retired, so it has no date to skip."
                )
            tracked_time = tracked_time or due
        execution = ("chores_log", f"chore_id={chore_id}")
        before = await newest_id(client, *execution)
        try:
            await client.execute_chore(chore_id, done_by, tracked_time, skipped=skip)
        except (GrocyValidationError, GrocyServerError) as error:
            # Grocy checks the user before it records anything
            if done_by is not None and "User does not exist" in str(error):
                raise unknown_user_error(done_by) from error
            try:
                recorded = await newest_id(client, *execution) != before
            except GrocyError:
                raise type(error)(
                    f"{error} Whether Grocy recorded chore '{chore}' as {action} all the same could "
                    "not be checked; see chore_list before trying again."
                ) from error
            if recorded:
                raise type(error)(
                    f"Chore '{chore}' was recorded as {action}, but Grocy then failed: {error} Do not "
                    "execute it again. If it consumes a product, check in stock_journal whether "
                    "that was booked; chore_undo takes the execution back, but not the stock."
                ) from error
            raise
    if skip:
        skipped = f"Chore '{chore}' skipped for {tracked_time}."
        return skipped + await _next_text(client, chore_id)
    at = f" at {tracked_time}" if tracked_time is not None else ""
    return f"Chore '{chore}' executed{at}."


async def chore_undo(client: GrocyClient, chore: str) -> str:
    """Undo the most recent execution of a chore.

    Grocy saves the undo before it assigns the next execution. When that fails, the error says
    that the undo was saved, as trying again would undo the execution before it as well.

    The reply says when the chore is due then: Grocy counts undone executions of a weekly chore as
    long as there is another one, so that the date does not come back.
    """
    chore_id = await resolve_chore(client, chore)
    # Grocy keeps undone executions in its log and refuses to undo one twice
    executions = [
        e for e in await client.get_chore_executions(chore_id) if not int(e.get("undone") or 0)
    ]

    if not executions:
        return f"No executions found for chore '{chore}'."

    # Find the most recent execution by id (highest id = most recent)
    most_recent = max(executions, key=lambda e: e.get("id", 0))
    try:
        await client.undo_chore_execution(most_recent["id"])
    except (GrocyValidationError, GrocyServerError) as error:
        try:
            left = await client.get_chore_executions(chore_id)
        except GrocyError:
            raise type(error)(
                f"{error} Whether execution {most_recent['id']} of chore '{chore}' was undone all "
                "the same could not be checked; see chore_list before trying again."
            ) from error
        if any(e["id"] == most_recent["id"] and int(e.get("undone") or 0) for e in left):
            raise type(error)(
                f"Execution {most_recent['id']} of chore '{chore}' was undone, but Grocy then "
                f"failed: {error} Trying again would undo the execution before it."
            ) from error
        raise
    undone = f"Undone most recent execution (ID {most_recent['id']}) of chore '{chore}'."
    return undone + await _next_text(client, chore_id)


def _schedule_fields(
    period_type: str, period_interval: int, weekdays: list[str] | None, day_of_month: int | None
) -> dict[str, object]:
    """The fields of a schedule, checked, each of them set so that nothing of another one stays."""
    if period_type not in CHORE_PERIOD_TYPES:
        raise GrocyValidationError(f"period_type must be one of: {', '.join(CHORE_PERIOD_TYPES)}.")
    if period_interval < 1:
        raise GrocyValidationError("period_interval must be at least 1.")
    days = [day.strip().lower() for day in weekdays or []]
    if unknown := [day for day in days if day not in _WEEKDAYS]:
        raise GrocyValidationError(f"Unknown weekday(s): {', '.join(unknown)}.")
    if (period_type == "weekly") != bool(days):
        raise GrocyValidationError("weekdays is required for weekly chores, and only for those.")
    if (period_type == "monthly") != (day_of_month is not None):
        raise GrocyValidationError(
            "day_of_month is required for monthly chores, and only for those."
        )
    if day_of_month is not None and not 1 <= day_of_month <= 31:
        raise GrocyValidationError("day_of_month must be between 1 and 31.")
    return {
        "period_type": period_type,
        "period_interval": period_interval,
        "period_config": ",".join(days),
        "period_days": day_of_month,
        # Day-based chores are due by the end of a day, as in Grocy's own form
        "track_date_only": int(period_type in ("daily", "weekly", "monthly", "yearly")),
    }


async def _assignment_fields(
    client: GrocyClient, assignment_type: str, assigned_to: list[int]
) -> dict[str, object]:
    """The fields that say who does a chore. Grocy fails to pick one out of nobody."""
    if assignment_type not in CHORE_ASSIGNMENT_TYPES:
        raise GrocyValidationError(
            f"assignment_type must be one of: {', '.join(CHORE_ASSIGNMENT_TYPES)}."
        )
    if assignment_type == NO_ASSIGNMENT and assigned_to:
        raise GrocyValidationError(
            "assigned_to needs an assignment_type that says how to choose among the users, "
            f"which {NO_ASSIGNMENT} does not; for one person each does."
        )
    if assignment_type != NO_ASSIGNMENT and not assigned_to:
        raise GrocyValidationError(f"assignment_type {assignment_type} needs assigned_to.")
    await require_users(client, assigned_to)
    users = dict.fromkeys(assigned_to)
    return {"assignment_type": assignment_type, "assignment_config": ",".join(map(str, users))}


async def _consumption_fields(
    client: GrocyClient, product: str, product_amount: float | None
) -> dict[str, object]:
    """The fields that make a chore take a product from stock, which must exist."""
    if product_amount is None:
        raise GrocyValidationError("product needs product_amount, in the product's stock unit.")
    product_id = await resolve_product(client, product)
    await client.get_object("products", product_id)
    return {
        "consume_product_on_execution": 1,
        "product_id": product_id,
        "product_amount": _product_amount(product_amount),
    }


def _product_amount(amount: float) -> float:
    if not (math.isfinite(amount) and amount > 0):
        raise GrocyValidationError("product_amount must be more than 0.")
    return amount


async def _assign_next(client: GrocyClient, chore_id: int, saved: str) -> None:
    """Have Grocy work out whose turn it is; `saved` says in an error what was done before."""
    try:
        await client.assign_next_chore_execution(chore_id)
    except GrocyError as error:
        raise GrocyServerError(
            f"{saved}, but Grocy did not work out whose turn it is: {error} chore_details with "
            f"{chore_id} shows what is set; chore_update with users that exist in assigned_to "
            "has Grocy try again."
        ) from error


async def chore_create(
    client: GrocyClient,
    name: str,
    period_type: str = "manually",
    period_interval: int = 1,
    weekdays: list[str] | None = None,
    day_of_month: int | None = None,
    start_date: str | None = None,
    description: str = "",
    assignment_type: str = NO_ASSIGNMENT,
    assigned_to: list[int] | None = None,
    product: str | None = None,
    product_amount: float | None = None,
) -> str:
    """Create a new chore.

    Args:
        client: Grocy client.
        name: Chore name.
        period_type: One of `CHORE_PERIOD_TYPES`; "manually" has no schedule.
        period_interval: Every how many hours, days, weeks, months or years.
        weekdays: English day names, required for "weekly".
        day_of_month: 1 to 31, required for "monthly".
        start_date: First due date as YYYY-MM-DD; without it Grocy uses its own current time.
        description: Optional description.
        assignment_type: One of `CHORE_ASSIGNMENT_TYPES`: how Grocy picks who is next.
        assigned_to: IDs of the users it picks from.
        product: Name or ID of a product that each execution takes from stock.
        product_amount: How much of it, in the product's stock unit.
    """
    name = require_name(name)
    require_dates(start_date=start_date)
    data: dict[str, object] = {
        "name": name,
        **_schedule_fields(period_type, period_interval, weekdays, day_of_month),
        **await _assignment_fields(client, assignment_type, assigned_to or []),
    }
    if product is not None:
        data |= await _consumption_fields(client, product, product_amount)
    elif product_amount is not None:
        raise GrocyValidationError("product_amount needs product.")
    # Without a start date, a Grocy trigger sets it to Grocy's own current local time
    if start_date is not None:
        data["start_date"] = f"{start_date} 00:00:00"
    if description:
        data["description"] = description
    chore_id = await client.create_object("chores", data)
    created = f"Chore '{name}' created (ID {chore_id})"
    if assigned_to:
        await _assign_next(client, chore_id, created)
    return f"{created}."


# What `chore_update` can empty, with the fields of Grocy's that this changes
_CLEARABLE: dict[str, dict[str, object]] = {
    "description": {"description": None},
    "rescheduled_date": {"rescheduled_date": None},
    "reassigned_to": {"rescheduled_next_execution_assigned_to_user_id": None},
    "product": {"consume_product_on_execution": 0, "product_id": None, "product_amount": None},
}


async def chore_update(
    client: GrocyClient,
    chore: str,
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
    product: str | None = None,
    product_amount: float | None = None,
    active: bool | None = None,
    clear: list[str] | None = None,
) -> str:
    """Change the fields given of a chore, and empty those named in `clear`.

    What belongs together is checked together with what the chore has already: a weekly chore
    can get other weekdays without its `period_type`. `rescheduled_date` and `reassigned_to` move
    the next execution only; Grocy forgets both when the chore is done.
    """
    given: dict[str, object] = {
        "period_type": period_type,
        "period_interval": period_interval,
        "weekdays": (", ".join(weekdays) or "none") if weekdays is not None else None,
        "day_of_month": day_of_month,
        "start_date": start_date,
        "assignment_type": assignment_type,
        "assigned_to": (
            (", ".join(map(str, assigned_to)) or "nobody") if assigned_to is not None else None
        ),
        "rescheduled_date": rescheduled_date,
        "reassigned_to": reassigned_to,
        "product": product,
        "product_amount": product_amount,
    }
    cleared = require_clearable(clear, _CLEARABLE, {**given, "description": description})
    if product_amount is not None and "product" in cleared:
        raise GrocyValidationError("product_amount needs product, which clear empties.")
    changes = {field: value for field, value in given.items() if value is not None}
    require_dates(start_date=start_date)
    chore_id = await resolve_chore(client, chore)
    current = await client.get_object("chores", chore_id)

    data: dict[str, object] = {}
    for field in cleared:
        data |= _CLEARABLE[field]
    if name is not None:
        data["name"] = require_name(name)
        changes["name"] = f"'{data['name']}'"
    if description is not None:
        data["description"] = description
        changes["description"] = None
    if active is not None:
        data["active"] = int(active)
        changes["active"] = "yes" if active else "no"
    if start_date is not None:
        # a chore is due at the time of day it has there
        time = str(current.get("start_date") or "")[11:] or "00:00:00"
        data["start_date"] = f"{start_date} {time}"

    if any(value is not None for value in (period_type, period_interval, weekdays, day_of_month)):
        old_type = current.get("period_type")
        new_type = period_type or old_type
        if weekdays is None and new_type == old_type == "weekly":
            weekdays = [day for day in str(current.get("period_config") or "").split(",") if day]
        if day_of_month is None and new_type == old_type == "monthly":
            day_of_month = current.get("period_days")
        if period_interval is None:
            period_interval = current.get("period_interval") or 1
        schedule = _schedule_fields(str(new_type), period_interval, weekdays, day_of_month)
        if new_type == old_type:
            # Grocy's form lets a chore keep the time of day; only another schedule decides anew
            del schedule["track_date_only"]
        data |= schedule

    if assignment_type is not None or assigned_to is not None:
        new_assignment = assignment_type or current.get("assignment_type") or NO_ASSIGNMENT
        if assigned_to is None and new_assignment != NO_ASSIGNMENT:
            assigned_to = _user_ids(current.get("assignment_config"))
        data |= await _assignment_fields(client, new_assignment, assigned_to or [])
    if reassigned_to is not None:
        await require_users(client, [reassigned_to])
        data["rescheduled_next_execution_assigned_to_user_id"] = reassigned_to
    if rescheduled_date is not None:
        data["rescheduled_date"] = changes["rescheduled_date"] = await _day_or_time(
            client, rescheduled_date, "rescheduled_date"
        )

    if product is not None:
        data |= await _consumption_fields(client, product, product_amount)
    elif product_amount is not None:
        # Grocy's form can leave the product set in a chore that takes none
        takes = is_truthy_value(current.get("consume_product_on_execution"))
        if not (takes and is_reference_set(current.get("product_id"))):
            raise GrocyValidationError(f"Chore '{chore}' takes no product; give product too.")
        data["product_amount"] = _product_amount(product_amount)

    await client.update_object("chores", chore_id, data)
    updated = f"Chore '{chore}' updated: {changes_text(changes, cleared)}"
    if data.keys() & {"assignment_type", "rescheduled_next_execution_assigned_to_user_id"}:
        await _assign_next(client, chore_id, updated)
    return f"{updated}."
