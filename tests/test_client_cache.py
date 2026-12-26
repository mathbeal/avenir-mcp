# SPDX-FileCopyrightText: 2026 The avenir-mcp contributors
# SPDX-License-Identifier: MIT

"""Tests for client.py — the delta-sync cache: moving plan ids, its LRU cap."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from avenir_mcp import client


def test_last_used_is_never_merged_across_budgets() -> None:
    """'last-used' can name another budget between two calls: each call loads in full.

    Delta sync counts changes per budget; merging one budget's changes into
    another's transactions would mix two households silently.
    """
    budget_a = {"data": {"transactions": [{"id": "a1", "amount": -1000}], "server_knowledge": 100}}
    budget_b = {"data": {"transactions": [{"id": "b1", "amount": -2000}], "server_knowledge": 7}}
    get = AsyncMock(side_effect=[budget_a, budget_b])
    with patch("avenir_mcp.client._get", get):
        asyncio.run(client.get_transactions("last-used"))
        second = asyncio.run(client.get_transactions("last-used"))
    assert second == budget_b["data"]["transactions"]
    assert "last_knowledge_of_server" not in get.call_args.kwargs["params"]
    assert not client._CACHE  # pylint: disable=protected-access


@pytest.mark.parametrize("alias", ["last-used", "default"])
def test_moving_plan_ids_are_never_cached(alias: str) -> None:
    """'default' (OAuth's moving plan id) is excluded from the cache exactly like 'last-used'.

    Either may name a different plan on the next call, with no cheap way for
    avenir-mcp to tell: caching under its own name could silently merge two
    plans' transactions.
    """
    first = {"data": {"transactions": [{"id": "t1"}], "server_knowledge": 5}}
    second = {"data": {"transactions": [], "server_knowledge": 6}}
    get = AsyncMock(side_effect=[first, second])
    with patch("avenir_mcp.client._get", get):
        asyncio.run(client.get_transactions(alias))
        asyncio.run(client.get_transactions(alias))
    assert get.call_args.args[0] == f"/plans/{alias}/transactions"
    assert "last_knowledge_of_server" not in get.call_args.kwargs["params"]
    assert not client._CACHE  # pylint: disable=protected-access


def test_cache_evicts_the_least_recently_used_plan() -> None:
    """Beyond `_CACHE_LIMIT` plans, the least recently reloaded one is dropped.

    A long-running process must not keep every plan's full transaction history
    forever: a plan not reloaded in a while gives up its place to a new one.
    """
    limit = client._CACHE_LIMIT  # pylint: disable=protected-access
    responses = [
        {"data": {"transactions": [{"id": f"t{i}"}], "server_knowledge": i}}
        for i in range(limit + 1)
    ]
    get = AsyncMock(side_effect=responses)
    with patch("avenir_mcp.client._get", get):
        for i in range(limit + 1):
            asyncio.run(client.get_transactions(f"plan-{i}"))
    cache = client._CACHE  # pylint: disable=protected-access
    assert len(cache) == limit
    assert "plan-0" not in cache
    assert f"plan-{limit}" in cache
