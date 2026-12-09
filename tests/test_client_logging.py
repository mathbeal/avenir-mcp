# SPDX-FileCopyrightText: 2026 The avenir-mcp contributors
# SPDX-License-Identifier: MIT

"""Tests for client.py — an id must not forge a log line before it is refused."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from typing import Any

import pytest

from avenir_mcp import client

_FORGED_ID = "b1\nINFO:avenir_mcp.client:Forged log line"

_FORGED_ID_CALLS: list[Callable[[str], Coroutine[Any, Any, Any]]] = [
    client.get_accounts,
    client.get_month,
    lambda forged: client.get_month("b1", forged),
    lambda forged: client.rename_payee("b1", forged, "New Name"),
    lambda forged: client.delete_transaction("b1", forged),
    lambda forged: client.update_category("b1", forged),
    lambda forged: client.create_category("b1", forged, "New"),
    lambda forged: client.create_transactions("b1", forged, []),
    lambda forged: client.split_transaction("b1", forged, []),
]


@pytest.mark.parametrize(
    "make_call",
    _FORGED_ID_CALLS,
    ids=[
        "plan_id",
        "plan_id (get_month)",
        "month",
        "payee_id",
        "tx_id (delete_transaction)",
        "category_id (update_category)",
        "category_group_id",
        "account_id",
        "tx_id (split_transaction)",
    ],
)
def test_a_forged_id_is_refused_before_anything_is_logged(
    make_call: Callable[[str], Coroutine[Any, Any, Any]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A line break in an id must not add a line of its own to the log, at INFO level.

    Logging the id before `_url` validates it would let one holding a line break forge a
    log line before the refusal ever happens.
    """
    monkeypatch.setenv("YNAB_API_KEY", "tok")
    caplog.set_level(logging.INFO, logger="avenir_mcp.client")
    with pytest.raises(ValueError, match="not a YNAB id"):
        asyncio.run(make_call(_FORGED_ID))
    assert not caplog.records
