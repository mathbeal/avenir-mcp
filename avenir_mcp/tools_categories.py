# SPDX-FileCopyrightText: 2026 The avenir-mcp contributors
# SPDX-License-Identifier: MIT

"""Change categories: create, rename or move one, set the amount budgeted for a month."""

from __future__ import annotations

import logging
from typing import Annotated, Any

from fastmcp import Context
from fastmcp.exceptions import ToolError
from mcp.types import InputRequiredResult
from pydantic import Field

from avenir_mcp import app, client, journal, retry
from avenir_mcp.amounts import Amount, format_amount
from avenir_mcp.app import WRITE_TAG, check_month, mcp
from avenir_mcp.confirm import WriteStatus, gate, merged, peek, reissue
from avenir_mcp.model import Model
from avenir_mcp.text import one_line, untrusted
from avenir_mcp.triage import category_label

logger = logging.getLogger(__name__)


class CategoryUpdate(Model):
    """The outcome of update_category."""

    status: WriteStatus
    """Outcome: applied, confirmation_required (nothing changed yet; pass the code back once the
    user agrees), declined (the user said no), or nothing_to_do.
    """
    message: str
    """What happened and what to do next, for the agent to relay."""
    category_id: str
    """The category changed."""
    from_name: str
    """Name before."""
    to_name: str
    """Name after."""
    from_group: str
    """Group before."""
    to_group: str
    """Group after."""
    confirmation: str | None
    """Single-use code confirming exactly this preview, valid 10 minutes; null unless status is
    confirmation_required.
    """


def _check_name(name: str) -> None:
    """Refuse a category name the user could not read on one line.

    Args:
        name: The name the agent gave, stripped.

    Raises:
        ToolError: If it holds a line break, a control or a format character.
    """
    try:
        one_line(name)
    except ValueError as error:
        raise ToolError(str(error)) from error


@mcp.tool(
    tags={WRITE_TAG},
    annotations={
        "title": "Rename or move a category",
        "read_only_hint": False,
        "destructive_hint": True,
        "idempotent_hint": True,
        "open_world_hint": True,
    },
)
async def update_category(  # pylint: disable=too-many-arguments
    plan_id: str,
    category_id: str,
    ctx: Context,
    *,
    name: str | None = None,
    category_group_id: str | None = None,
    confirmation: str | None = None,
) -> CategoryUpdate | InputRequiredResult:
    """Rename a category and/or move it to another group, after the user confirms.

    Transactions and amounts stay attached to the category. Confirmation works as
    for apply_categories. To revert, call again with the previous name and group,
    which the result gives.

    Args:
        plan_id: YNAB plan id or 'last-used'.
        category_id: Category to change (from suggest_categories or list_category_groups).
        ctx: The MCP context, used to ask the user.
        name: New name; omit to keep it.
        category_group_id: Group to move it to (from list_category_groups); omit to keep it.
        confirmation: Code from a previous "confirmation_required" result.

    Returns:
        The names and groups before and after, or an input request the client answers by asking the
        user (protocol 2026-07-28).

    Raises:
        ToolError: If the category or group is not in the plan, the new name is empty or
            not on one line of visible characters, or the confirmation code is refused.
    """
    logger.info("Tool called: update_category")
    categories = {c["id"]: c for c in await client.get_categories(plan_id)}
    groups = {g["id"]: g["name"] for g in await client.get_category_groups(plan_id)}
    category = categories.get(category_id)
    if category is None:
        raise ToolError(
            f"Category {category_id} is not in this plan: "
            "use a category_id from suggest_categories."
        )
    if category_group_id is not None and category_group_id not in groups:
        raise ToolError(
            f"Group {category_group_id} is not in this plan: use an id from list_category_groups."
        )
    if name is not None and not name.strip():
        raise ToolError("The new name is empty: give a name, or omit it to keep the current one.")
    new_name = name.strip() if name is not None else category["name"]
    if name is not None:
        _check_name(new_name)
    new_group = category_group_id or category["category_group_id"]
    result = CategoryUpdate(
        status="nothing_to_do",
        message="Nothing to change.",
        category_id=category_id,
        from_name=untrusted(category_label(category)),
        to_name=untrusted(new_name),
        from_group=untrusted(category.get("category_group_name", "")),
        to_group=untrusted(groups.get(new_group, "")),
        confirmation=None,
    )
    if new_name == category["name"] and new_group == category["category_group_id"]:
        return result
    subject = {"category_id": category_id, "name": new_name, "group": new_group}
    question = (
        f"Change category '{result.from_name}' ({result.from_group}) "
        f"to '{result.to_name}' ({result.to_group})?"
    )
    stop = await gate(ctx, plan_id, subject, question, confirmation)
    if stop is not None:
        return stop if isinstance(stop, InputRequiredResult) else merged(result, stop)
    await client.update_category(
        plan_id,
        category_id,
        name=new_name if new_name != category["name"] else None,
        category_group_id=new_group if new_group != category["category_group_id"] else None,
    )
    return result.model_copy(
        update={
            "status": "applied",
            "message": "Applied. To revert, call update_category with the previous name and group.",
        }
    )


def _available(
    before: float, after: float, budgeted_before: float, currency_format: dict[str, Any] | None
) -> str:
    """Say what a category has available before and after a change, when that adds anything.

    With nothing spent and nothing carried over, the available amount is the budgeted one
    and repeating it would only lengthen the question.

    Args:
        before: Amount available before the change, in currency units.
        after: Amount available after it.
        budgeted_before: Amount budgeted before the change, to compare the first with.
        currency_format: The plan's currency format; omit for DEFAULT_CURRENCY_FORMAT.

    Returns:
        ' (available <before> → <after>)', both signed, or '' when available matches budgeted.
    """
    if before == budgeted_before:
        return ""
    shown_before = format_amount(before, currency_format, signed=True)
    shown_after = format_amount(after, currency_format, signed=True)
    return f" (available {shown_before} → {shown_after})"


class BudgetChange(Model):
    """The outcome of set_category_budget."""

    status: WriteStatus
    """Outcome: applied, confirmation_required (nothing changed yet; pass the code back once the
    user agrees), declined (the user said no), or nothing_to_do.
    """
    message: str
    """What happened and what to do next, for the agent to relay."""
    category_id: str
    """The category changed."""
    category: str
    """Category name."""
    month: str
    """Month changed, YYYY-MM-01 ('current' is resolved)."""
    from_amount: float
    """Amount budgeted before."""
    to_amount: float
    """Amount budgeted after."""
    available_before: float
    """Amount available in the category before the change; negative means overspent."""
    available_after: float
    """Amount available in the category once the change is applied; negative means overspent."""
    confirmation: str | None
    """Single-use code confirming exactly this preview, valid 10 minutes; null unless status is
    confirmation_required.
    """
    operation_id: str | None
    """Journal id of the applied operation, for undo_operation; null unless status is applied."""


def _budget_change(
    category_id: str, category: dict[str, Any], month: str, after: int
) -> BudgetChange:
    """Preview setting a category's budgeted amount, from its current state.

    Args:
        category_id: The category.
        category: Its current state, as YNAB returns it, in milliunits.
        month: The month, YYYY-MM-01.
        after: The amount wanted, in milliunits.

    Returns:
        The amounts before and after, status "nothing_to_do" until the caller says otherwise.
    """
    before = category["budgeted"]
    return BudgetChange(
        status="nothing_to_do",
        message="Nothing to change.",
        category_id=category_id,
        category=untrusted(category["name"]),
        month=month,
        from_amount=client.milliunit_to_amount(before),
        to_amount=client.milliunit_to_amount(after),
        available_before=client.milliunit_to_amount(category["balance"]),
        available_after=client.milliunit_to_amount(category["balance"] + after - before),
        confirmation=None,
        operation_id=None,
    )


def _budget_question(result: BudgetChange, currency_format: dict[str, Any] | None) -> str:
    """Write the question a budget change is confirmed with.

    Args:
        result: The preview, as :func:`_budget_change` builds it.
        currency_format: The plan's currency format; omit for DEFAULT_CURRENCY_FORMAT.

    Returns:
        The question.
    """
    available = _available(
        result.available_before, result.available_after, result.from_amount, currency_format
    )
    from_shown = format_amount(result.from_amount, currency_format)
    to_shown = format_amount(result.to_amount, currency_format)
    return f"Budget {result.category} for {result.month}: {from_shown} → {to_shown}{available}?"


def _budget_snapshot(category: dict[str, Any]) -> dict[str, int]:
    """What a budget change's confirmation is bound to, besides the category, month and amount.

    Args:
        category: The category's current state, in milliunits.

    Returns:
        Its budgeted and available amounts, so a code issued for other ones is refused.
    """
    return {"before": category["budgeted"], "balance": category["balance"]}


async def _reread_category(plan_id: str, month: str, category_id: str) -> dict[str, Any]:
    """Read a category's current state again, right before a write confirms it.

    Args:
        plan_id: YNAB plan id or 'last-used'.
        month: The month, YYYY-MM-01.
        category_id: The category.

    Returns:
        Its current state, in milliunits.

    Raises:
        ToolError: If the category is no longer in the plan.
    """
    categories = {c["id"]: c for c in await client.get_month_categories(plan_id, month)}
    category = categories.get(category_id)
    if category is None:
        raise ToolError(
            f"Category {category_id} is not in this plan: "
            "use a category_id from get_category_balances."
        )
    return category


def _stale_budget(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    plan_id: str,
    category_id: str,
    fresh: dict[str, Any],
    month: str,
    after: int,
    was_before: int,
    currency_format: dict[str, Any] | None,
) -> BudgetChange:
    """Refuse a confirmed budget change whose amount moved since the preview, with a fresh one.

    Args:
        plan_id: YNAB plan id or 'last-used'.
        category_id: The category.
        fresh: Its current state, just reread.
        month: The month, YYYY-MM-01.
        after: The amount still wanted, in milliunits.
        was_before: The budgeted amount the preview showed, in milliunits.
        currency_format: The plan's currency format; omit for DEFAULT_CURRENCY_FORMAT.

    Returns:
        A new preview, confirmation_required with a new code bound to the current amounts.
    """
    result = _budget_change(category_id, fresh, month, after)
    question = _budget_question(result, currency_format)
    subject = {"category": category_id, "month": month, "amount": after, **_budget_snapshot(fresh)}
    was_shown = format_amount(client.milliunit_to_amount(was_before), currency_format)
    message = (
        f"{result.category}'s budgeted amount changed since the preview: "
        f"{was_shown} → {format_amount(result.from_amount, currency_format)}. "
        f"Nothing was changed. New preview:\n{question}"
    )
    return result.model_copy(
        update={
            "status": "confirmation_required",
            "message": message,
            "confirmation": reissue(plan_id, subject),
        }
    )


@mcp.tool(
    tags={WRITE_TAG},
    annotations={
        "title": "Set a category's budgeted amount",
        "read_only_hint": False,
        "destructive_hint": True,
        "idempotent_hint": True,
        "open_world_hint": True,
    },
)
async def set_category_budget(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    plan_id: str,
    month: str,
    category_id: str,
    amount: Amount,
    ctx: Context,
    confirmation: str | None = None,
) -> BudgetChange | InputRequiredResult:
    """Set the amount budgeted ("Assigned") in a category for a month, after the user confirms.

    The amount is absolute, in currency units, not a change. The result gives the
    amount before and after, and what the category has available each time;
    undo_operation restores the previous one. Confirmation works as for apply_categories.
    The amount and what the category has available are read again right before writing:
    if either moved since the preview was shown, nothing is changed and a fresh preview
    comes back instead, with a new code.

    Args:
        plan_id: YNAB plan id or 'last-used'.
        month: 'YYYY-MM-01' or 'current'.
        category_id: Category (from get_category_balances or suggest_categories).
        amount: New budgeted amount, in currency units.
        ctx: The MCP context, used to ask the user.
        confirmation: Code from a previous "confirmation_required" result.

    Returns:
        The amounts before and after, or an input request the client answers by asking the user
        (protocol 2026-07-28).

    Raises:
        ToolError: If the month is malformed, the category is not in the plan, the amount
            needs more decimal digits than the plan's currency holds, or the confirmation
            code is refused.
    """
    logger.info("Tool called: set_category_budget(month=%r)", month)
    check_month(month)
    month = app.resolve_month(month)
    currency_format = await client.get_currency_format(plan_id)
    category = await _reread_category(plan_id, month, category_id)
    try:
        after = client.amount_to_milliunit(amount, currency_format)
    except ValueError as error:
        raise ToolError(str(error)) from error
    before = category["budgeted"]
    result = _budget_change(category_id, category, month, after)
    if before == after:
        return result
    question = _budget_question(result, currency_format)
    subject = {
        "category": category_id,
        "month": month,
        "amount": after,
        **_budget_snapshot(category),
    }
    if confirmation is not None:
        issued = peek(confirmation, plan_id)
        if (
            isinstance(issued, dict)
            and {"before", "balance"} <= issued.keys()
            and (issued["before"] != before or issued["balance"] != category["balance"])
        ):
            return _stale_budget(
                plan_id, category_id, category, month, after, issued["before"], currency_format
            )
    stop = await gate(ctx, plan_id, subject, question, confirmation, journal_required=True)
    if stop is not None:
        return stop if isinstance(stop, InputRequiredResult) else merged(result, stop)
    fresh = await _reread_category(plan_id, month, category_id)
    if fresh["budgeted"] != before or fresh["balance"] != category["balance"]:
        return _stale_budget(plan_id, category_id, fresh, month, after, before, currency_format)
    await client.set_category_budgeted(plan_id, month, category_id, amount)
    operation_id = journal.Journal(journal.default_path()).record(
        plan_id,
        "budget",
        [],
        {"month": month, "category_id": category_id, "from": before, "to": after},
    )
    return result.model_copy(
        update={
            "status": "applied",
            "message": f"Applied. undo_operation with operation_id {operation_id} reverts it.",
            "operation_id": operation_id,
        }
    )


class CategoryMove(Model):
    """One side of a move: a category's amount budgeted before and after."""

    category_id: str
    """The category."""
    name: str
    """Category name."""
    from_amount: float
    """Amount budgeted before."""
    to_amount: float
    """Amount budgeted after."""
    available_before: float
    """Amount available in the category before the move; negative means overspent."""
    available_after: float
    """Amount available in the category once the move is applied; negative means overspent."""


class MoneyMove(Model):
    """The outcome of move_money."""

    status: WriteStatus
    """Outcome: applied, confirmation_required (nothing changed yet; pass the code back once the
    user agrees), or declined (the user said no).
    """
    message: str
    """What happened and what to do next, for the agent to relay."""
    month: str
    """Month changed, YYYY-MM-01 ('current' is resolved)."""
    amount: float
    """Amount moved, in currency units."""
    from_category: CategoryMove
    """The category the money is taken from."""
    to_category: CategoryMove
    """The category the money goes to."""
    confirmation: str | None
    """Single-use code confirming exactly this preview, valid 10 minutes; null unless status is
    confirmation_required.
    """
    operation_id: str | None
    """Journal id of the applied operation, for undo_operation; null unless status is applied."""


def _side(category: dict[str, Any], change: int) -> CategoryMove:
    """Describe one category of a move.

    Args:
        category: The month category, as YNAB returns it, in milliunits.
        change: Milliunits added to its budgeted amount (negative when taken).

    Returns:
        Its name and amounts before and after, in currency units.
    """
    return CategoryMove(
        category_id=category["id"],
        name=untrusted(category["name"]),
        from_amount=client.milliunit_to_amount(category["budgeted"]),
        to_amount=client.milliunit_to_amount(category["budgeted"] + change),
        available_before=client.milliunit_to_amount(category["balance"]),
        available_after=client.milliunit_to_amount(category["balance"] + change),
    )


def _line(side: CategoryMove, currency_format: dict[str, Any] | None) -> str:
    """One category's line in the preview of a move.

    Args:
        side: The category, with its amounts before and after.
        currency_format: The plan's currency format; omit for DEFAULT_CURRENCY_FORMAT.

    Returns:
        Its name and budgeted amounts, then what it has available when that differs.
    """
    available = _available(
        side.available_before, side.available_after, side.from_amount, currency_format
    )
    from_shown = format_amount(side.from_amount, currency_format)
    to_shown = format_amount(side.to_amount, currency_format)
    return f"- {side.name}: {from_shown} → {to_shown}{available}"


def _move_change(
    month: str, moved: int, from_category: dict[str, Any], to_category: dict[str, Any]
) -> MoneyMove:
    """Preview moving money between two categories, from their current state.

    Args:
        month: The month, YYYY-MM-01.
        moved: Milliunits to move from the first category to the second.
        from_category: The source's current state, in milliunits.
        to_category: The target's current state, in milliunits.

    Returns:
        Both categories before and after, status "applied" until the caller says otherwise.
    """
    return MoneyMove(
        status="applied",
        message="",
        month=month,
        amount=client.milliunit_to_amount(moved),
        from_category=_side(from_category, -moved),
        to_category=_side(to_category, moved),
        confirmation=None,
        operation_id=None,
    )


def _move_question(result: MoneyMove, currency_format: dict[str, Any] | None) -> str:
    """Write the question a move is confirmed with.

    Args:
        result: The preview, as :func:`_move_change` builds it.
        currency_format: The plan's currency format; omit for DEFAULT_CURRENCY_FORMAT.

    Returns:
        The question.
    """
    amount_shown = format_amount(result.amount, currency_format)
    return (
        f"Move {amount_shown} from {result.from_category.name} to {result.to_category.name} "
        f"for {result.month}?\n{_line(result.from_category, currency_format)}\n"
        f"{_line(result.to_category, currency_format)}"
    )


def _move_snapshot(from_category: dict[str, Any], to_category: dict[str, Any]) -> dict[str, int]:
    """What a move's confirmation is bound to, besides the categories, month and amount.

    Args:
        from_category: The source's current state, in milliunits.
        to_category: The target's current state, in milliunits.

    Returns:
        Both categories' budgeted and available amounts, so a code issued for other ones
        is refused.
    """
    return {
        "from_before": from_category["budgeted"],
        "from_balance": from_category["balance"],
        "to_before": to_category["budgeted"],
        "to_balance": to_category["balance"],
    }


async def _reread_categories(
    plan_id: str, month: str, from_category_id: str, to_category_id: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read both categories' current state again, right before a write confirms it.

    Args:
        plan_id: YNAB plan id or 'last-used'.
        month: The month, YYYY-MM-01.
        from_category_id: The source category.
        to_category_id: The target category.

    Returns:
        Their current state, in milliunits.

    Raises:
        ToolError: If either category is no longer in the plan.
    """
    categories = {c["id"]: c for c in await client.get_month_categories(plan_id, month)}
    for category_id in (from_category_id, to_category_id):
        if category_id not in categories:
            raise ToolError(
                f"Category {category_id} is not in this plan: "
                "use a category_id from get_category_balances."
            )
    return categories[from_category_id], categories[to_category_id]


def _stale_move(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    plan_id: str,
    month: str,
    moved: int,
    from_category: dict[str, Any],
    to_category: dict[str, Any],
    currency_format: dict[str, Any] | None,
) -> MoneyMove:
    """Refuse a confirmed move whose categories moved since the preview, with a fresh one.

    No absolute amount is written from the stale read: the move is skipped entirely.

    Args:
        plan_id: YNAB plan id or 'last-used'.
        month: The month, YYYY-MM-01.
        moved: Milliunits still wanted to move.
        from_category: The source's current state, just reread.
        to_category: The target's current state, just reread.
        currency_format: The plan's currency format; omit for DEFAULT_CURRENCY_FORMAT.

    Returns:
        A new preview, confirmation_required with a new code bound to the current amounts.
    """
    result = _move_change(month, moved, from_category, to_category)
    question = _move_question(result, currency_format)
    subject = {
        "from": from_category["id"],
        "to": to_category["id"],
        "month": month,
        "amount": moved,
        **_move_snapshot(from_category, to_category),
    }
    message = (
        "One of the categories' budgeted amount or what it has available changed since "
        f"the preview: nothing was moved. New preview:\n{question}"
    )
    return result.model_copy(
        update={
            "status": "confirmation_required",
            "message": message,
            "confirmation": reissue(plan_id, subject),
        }
    )


async def _set_both(
    plan_id: str,
    month: str,
    source: CategoryMove,
    target: CategoryMove,
    currency_format: dict[str, Any] | None,
) -> None:
    """Take from the source, then give to the target; if the second write fails, undo the first.

    A second write YNAB never answered may still have landed: before touching the
    source, this rereads the target to tell a change applied behind a lost answer
    from one that was truly refused.

    Args:
        plan_id: YNAB plan id or 'last-used'.
        month: The month, YYYY-MM-01.
        source: The category the money is taken from.
        target: The category the money goes to.
        currency_format: The plan's currency format; omit for DEFAULT_CURRENCY_FORMAT.

    Raises:
        ToolError: If YNAB refused the target or answered nothing and it did not land,
            saying whether the source was put back; or if rereading the target to tell
            could not be done either, saying both amounts are unknown.
    """
    await client.set_category_budgeted(plan_id, month, source.category_id, source.to_amount)
    try:
        await client.set_category_budgeted(plan_id, month, target.category_id, target.to_amount)
    except retry.YnabUnavailable as error:
        if error.maybe_applied and await _landed(plan_id, month, target, source, error):
            return
        await _put_back(plan_id, month, source, target, error, currency_format)
    except RuntimeError as error:
        await _put_back(plan_id, month, source, target, error, currency_format)


async def _landed(
    plan_id: str, month: str, target: CategoryMove, source: CategoryMove, error: Exception
) -> bool:
    """Reread the target to tell a lost answer that landed from one that did not.

    Args:
        plan_id: YNAB plan id or 'last-used'.
        month: The month, YYYY-MM-01.
        target: The category the money goes to.
        source: The category the money is taken from, named if rereading itself fails.
        error: The lost answer, named if rereading itself fails.

    Returns:
        True if the target already carries its new amount: the move is complete.

    Raises:
        ToolError: If rereading the target failed too: neither category's amount is
            known to be right, so neither is touched.
    """
    try:
        return await client.category_budgeted_is(
            plan_id, month, target.category_id, target.to_amount
        )
    except RuntimeError as unknown:
        raise ToolError(
            f"YNAB's answer for {target.name} was lost ({error}), and checking afterwards "
            f"failed too ({unknown}): check {target.name} and {source.name} in YNAB by hand "
            "before doing anything else."
        ) from unknown


async def _put_back(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    plan_id: str,
    month: str,
    source: CategoryMove,
    target: CategoryMove,
    error: Exception,
    currency_format: dict[str, Any] | None,
) -> None:
    """Put the source back to what it had, after the target's write was refused or lost.

    Args:
        plan_id: YNAB plan id or 'last-used'.
        month: The month, YYYY-MM-01.
        source: The category the money is taken from.
        target: The category the money goes to.
        error: Why the target was not changed.
        currency_format: The plan's currency format; omit for DEFAULT_CURRENCY_FORMAT.

    Raises:
        ToolError: Always; says whether the source was put back.
    """
    refused = f"YNAB refused to change {target.name} ({error})"
    source_from = format_amount(source.from_amount, currency_format)
    try:
        await client.set_category_budgeted(plan_id, month, source.category_id, source.from_amount)
    except RuntimeError as again:
        raise ToolError(
            f"{refused}, then putting {source.name} back failed too ({again}): "
            f"set {source.name} back to {source_from} in YNAB."
        ) from again
    raise ToolError(
        f"{refused}; {source.name} is back to {source_from}: nothing was moved."
    ) from error


@mcp.tool(
    tags={WRITE_TAG},
    annotations={
        "title": "Move money between categories",
        "read_only_hint": False,
        "destructive_hint": True,
        "idempotent_hint": False,
        "open_world_hint": True,
    },
)
async def move_money(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    plan_id: str,
    month: str,
    from_category_id: str,
    to_category_id: str,
    amount: Annotated[
        Amount, Field(gt=0, description="How much to move, in currency units, greater than 0.")
    ],
    ctx: Context,
    confirmation: str | None = None,
) -> MoneyMove | InputRequiredResult:
    """Move money budgeted in one category to another for a month, after the user confirms.

    The way to cover overspending: one preview, one confirmation and one
    undo_operation for both categories, where set_category_budget would take two.
    The amount is what moves, in currency units, not a new total. The result gives
    both categories before and after, and what each has available each time.
    Confirmation works as for apply_categories. Both categories' amounts are read
    again right before writing: if either moved since the preview was shown, nothing
    is moved and a fresh preview comes back instead, with a new code.

    Args:
        plan_id: YNAB plan id or 'last-used'.
        month: 'YYYY-MM-01' or 'current'.
        from_category_id: Category the money is taken from (from get_category_balances).
        to_category_id: Category the money goes to (from get_category_balances).
        amount: How much to move, in currency units, greater than 0.
        ctx: The MCP context, used to ask the user.
        confirmation: Code from a previous "confirmation_required" result.

    Returns:
        Both categories before and after, or an input request the client answers by asking the
        user (protocol 2026-07-28).

    Raises:
        ToolError: If the month is malformed, a category is not in the plan, both are the same,
            the amount needs more decimal digits than the plan's currency holds, YNAB refuses
            the change, or the confirmation code is refused.
    """
    logger.info("Tool called: move_money(month=%r)", month)
    check_month(month)
    month = app.resolve_month(month)
    if from_category_id == to_category_id:
        raise ToolError("Give two different categories: money moves from one to another.")
    currency_format = await client.get_currency_format(plan_id)
    from_category, to_category = await _reread_categories(
        plan_id, month, from_category_id, to_category_id
    )
    try:
        moved = client.amount_to_milliunit(amount, currency_format)
    except ValueError as error:
        raise ToolError(str(error)) from error
    result = _move_change(month, moved, from_category, to_category)
    question = _move_question(result, currency_format)
    snapshot = _move_snapshot(from_category, to_category)
    subject = {
        "from": from_category_id,
        "to": to_category_id,
        "month": month,
        "amount": moved,
        **snapshot,
    }
    if confirmation is not None:
        issued = peek(confirmation, plan_id)
        if (
            isinstance(issued, dict)
            and snapshot.keys() <= issued.keys()
            and any(issued[key] != value for key, value in snapshot.items())
        ):
            return _stale_move(plan_id, month, moved, from_category, to_category, currency_format)
    stop = await gate(ctx, plan_id, subject, question, confirmation, journal_required=True)
    if stop is not None:
        return stop if isinstance(stop, InputRequiredResult) else merged(result, stop)
    fresh_from, fresh_to = await _reread_categories(
        plan_id, month, from_category_id, to_category_id
    )
    if _move_snapshot(fresh_from, fresh_to) != snapshot:
        return _stale_move(plan_id, month, moved, fresh_from, fresh_to, currency_format)
    source, target = result.from_category, result.to_category
    await _set_both(plan_id, month, source, target, currency_format)
    operation_id = journal.Journal(journal.default_path()).record(
        plan_id,
        "move",
        [],
        {
            "month": month,
            "changes": [
                {
                    "category_id": side.category_id,
                    "from": from_category["budgeted"]
                    if side.category_id == from_category_id
                    else to_category["budgeted"],
                    "to": client.amount_to_milliunit(side.to_amount),
                }
                for side in (source, target)
            ],
        },
    )
    return result.model_copy(
        update={
            "message": f"Moved. undo_operation with operation_id {operation_id} moves it back.",
            "operation_id": operation_id,
        }
    )


class NewCategory(Model):
    """The outcome of create_category."""

    status: WriteStatus
    """Outcome: applied, confirmation_required (nothing changed yet; pass the code back once the
    user agrees), declined (the user said no), or nothing_to_do.
    """
    message: str
    """What happened and what to do next, for the agent to relay."""
    name: str
    """Name of the new category, trimmed."""
    group: str
    """Group it goes in."""
    category_id: str | None
    """YNAB id of the new category; null until applied."""
    confirmation: str | None
    """Single-use code confirming exactly this preview, valid 10 minutes; null unless status is
    confirmation_required.
    """


@mcp.tool(
    tags={WRITE_TAG},
    annotations={
        "title": "Create a category",
        "read_only_hint": False,
        "destructive_hint": False,
        "idempotent_hint": False,
        "open_world_hint": True,
    },
)
async def create_category(
    plan_id: str,
    category_group_id: str,
    name: str,
    ctx: Context,
    confirmation: str | None = None,
) -> NewCategory | InputRequiredResult:
    """Create a category in a group, after the user confirms.

    YNAB's API cannot delete a category: to undo, hide it in YNAB. A name already
    used in the group is refused. Confirmation works as for apply_categories.

    Args:
        plan_id: YNAB plan id or 'last-used'.
        category_group_id: Group to create it in (from list_category_groups).
        name: Name of the new category.
        ctx: The MCP context, used to ask the user.
        confirmation: Code from a previous "confirmation_required" result.

    Returns:
        The new category's name, group and id, or an input request the client answers by asking the
        user (protocol 2026-07-28).

    Raises:
        ToolError: If the group is not in the plan, the name is empty, not on one line of
            visible characters or already used in the group, or the confirmation code is
            refused.
    """
    logger.info("Tool called: create_category")
    groups = {g["id"]: g["name"] for g in await client.get_category_groups(plan_id)}
    if category_group_id not in groups:
        raise ToolError(
            f"Group {category_group_id} is not in this plan: use an id from list_category_groups."
        )
    new_name = name.strip()
    if not new_name:
        raise ToolError("The name is empty: give the new category a name.")
    _check_name(new_name)
    taken = {
        c["name"].casefold()
        for c in await client.get_categories(plan_id)
        if c.get("category_group_id") == category_group_id
    }
    if new_name.casefold() in taken:
        raise ToolError(f"{new_name!r} already exists in {groups[category_group_id]}.")
    result = NewCategory(
        status="applied",
        message="",
        name=new_name,
        group=untrusted(groups[category_group_id]),
        category_id=None,
        confirmation=None,
    )
    question = f"Create category '{result.name}' in {result.group}?"
    subject = {"group": category_group_id, "name": new_name}
    stop = await gate(ctx, plan_id, subject, question, confirmation)
    if stop is not None:
        return stop if isinstance(stop, InputRequiredResult) else merged(result, stop)
    created = await client.create_category(plan_id, category_group_id, new_name)
    return result.model_copy(update={"message": "Created.", "category_id": created["id"]})
