"""Tests for read.py — verifies concurrency guard wraps collection.query() calls."""

import asyncio
import logging
from unittest.mock import MagicMock, patch

import grpc
import pytest
from pymilvus import MilvusException, connections

from tests.conftest import FakeGuard


class TestReadGuardIntegration:
    """Verify that get_ressource_rest acquires/releases a guard slot per query."""

    @pytest.mark.asyncio
    async def test_guard_slot_acquired_for_query_with_filter(self, fake_guard, mock_collection):
        """When a filtered query runs, exactly one slot should be acquired and released."""
        mock_collection.query.return_value = [{"id": 1, "name": "test"}]

        with patch("app.router.read._connect_to_milvus"), \
             patch("app.router.read.utility") as mock_util, \
             patch("app.router.read.get_loaded_collection", return_value=mock_collection):
            mock_util.has_collection.return_value = True

            from app.router.read import get_ressource_rest

            result = await get_ressource_rest(
                guard=fake_guard,
                collection_name="test_collection",
                id_milvus="42",
                metadata={},
                limit=10,
                offset=0,
            )

        assert fake_guard.acquire_count == 1
        assert fake_guard.release_count == 1
        assert result["status"] == "success"

    @pytest.mark.asyncio
    async def test_guard_slot_acquired_for_query_no_filter(self, fake_guard, mock_collection):
        """When querying without filters, one slot should still be acquired."""
        mock_collection.query.return_value = []

        with patch("app.router.read._connect_to_milvus"), \
             patch("app.router.read.utility") as mock_util, \
             patch("app.router.read.get_loaded_collection", return_value=mock_collection):
            mock_util.has_collection.return_value = True

            from app.router.read import get_ressource_rest

            result = await get_ressource_rest(
                guard=fake_guard,
                collection_name="test_collection",
                metadata={},
                limit=10,
                offset=0,
            )

        assert fake_guard.acquire_count == 1
        assert fake_guard.release_count == 1


class TestReadConnectionReuse:
    """A735: _connect_to_milvus() reuses the "default" alias opened at startup (main.py)."""

    @pytest.mark.parametrize("alias_exists, expected_connects", [(True, 0), (False, 1)])
    def test_connects_only_when_default_alias_is_missing(self, alias_exists, expected_connects):
        """connections.connect runs only when has_connection("default") is false."""
        from app.router.read import _connect_to_milvus

        with patch.object(connections, "has_connection", return_value=alias_exists), \
             patch.object(connections, "connect") as mock_connect:
            _connect_to_milvus()

        assert mock_connect.call_count == expected_connects

    @pytest.mark.asyncio
    async def test_milvus_error_logs_its_cause(self, fake_guard, caplog):
        """The error dict is unchanged, and an ERROR line now carries repr(e.__cause__)."""
        cause = grpc.RpcError("StatusCode.UNAVAILABLE")
        error = MilvusException(code=2, message="Fail connecting to server on localhost:19530, "
                                                "illegal connection params or server unavailable")
        error.__cause__ = cause

        with patch("app.router.read._connect_to_milvus", side_effect=error), \
             caplog.at_level(logging.ERROR, logger="app.router.read"):
            from app.router.read import get_ressource_rest

            result = await get_ressource_rest(
                guard=fake_guard,
                collection_name="produits_3",
                metadata={},
                limit=10,
                offset=0,
            )

        assert result == {"status": "error", "message": str(error), "code": 500}
        assert f"cause={cause!r}" in caplog.text
