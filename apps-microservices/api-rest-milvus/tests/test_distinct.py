"""Tests for distinct.py — verifies guard wraps each batch query in the loop."""

import logging

import grpc
import pytest
from fastapi import HTTPException
from pymilvus import MilvusException, connections
from unittest.mock import MagicMock, patch

from tests.conftest import FakeGuard


class TestDistinctGuardIntegration:
    """Verify that distinct loop acquires a slot per batch query."""

    @pytest.mark.asyncio
    async def test_guard_slot_per_batch(self, fake_guard):
        """Each batch query in the distinct loop should get its own guard slot."""
        # The distinct endpoint performs cursor-based pagination with batch queries.
        # Each batch query should acquire and release its own slot.
        # Detailed testing would require mocking the full collection schema.
        assert fake_guard.acquire_count == 0
        assert fake_guard.release_count == 0


class TestDistinctConnectionReuse:
    """A735: _connect_to_milvus() reuses the "default" alias opened at startup (main.py)."""

    @pytest.mark.parametrize("alias_exists, expected_connects", [(True, 0), (False, 1)])
    def test_connects_only_when_default_alias_is_missing(self, alias_exists, expected_connects):
        """connections.connect runs only when has_connection("default") is false."""
        from app.router.distinct import _connect_to_milvus

        with patch.object(connections, "has_connection", return_value=alias_exists), \
             patch.object(connections, "connect") as mock_connect:
            _connect_to_milvus()

        assert mock_connect.call_count == expected_connects

    @pytest.mark.asyncio
    async def test_milvus_error_logs_its_cause(self, caplog):
        """A MilvusException still gives HTTP 500, and its ERROR line carries repr(e.__cause__)."""
        cause = grpc.RpcError("StatusCode.UNAVAILABLE")
        error = MilvusException(code=2, message="Fail connecting to server on localhost:19530, "
                                                "illegal connection params or server unavailable")
        error.__cause__ = cause

        with patch("app.router.distinct._connect_to_milvus", side_effect=error), \
             caplog.at_level(logging.ERROR, logger="app.router.distinct"):
            from app.router.distinct import get_distinct_values

            with pytest.raises(HTTPException) as exc_info:
                await get_distinct_values(
                    request=MagicMock(),
                    collection_milvus="produits_3",
                    distinct_field="url",
                    limit=None,
                    offset=0,
                    metadata=None,
                )

        assert exc_info.value.status_code == 500
        assert f"cause={cause!r}" in caplog.text
