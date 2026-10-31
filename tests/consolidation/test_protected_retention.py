"""Protected memories age out at a multiple of the retention window, and archived memories leave search."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mcp_memory_service.consolidation.base import is_protected_memory
from mcp_memory_service.consolidation.consolidator import DreamInspiredConsolidator
from mcp_memory_service.consolidation.decay import RelevanceScore
from mcp_memory_service.consolidation.forgetting import ControlledForgettingEngine, ForgettingResult
from mcp_memory_service.models.memory import Memory


def _memory(content_hash, tags, quality=0.3):
    return Memory(
        content=f"Protected retention test content for {content_hash}, with enough distinct words to pass quality checks",
        content_hash=content_hash,
        tags=tags,
        embedding=[0.1] * 320,
        created_at=datetime.now(timezone.utc).timestamp(),
        metadata={"quality_score": quality},
    )


def _score(content_hash, total):
    return RelevanceScore(
        memory_hash=content_hash, total_score=total, base_importance=1.0,
        decay_factor=0.8, connection_boost=1.0, access_boost=1.0, metadata={},
    )


@pytest.mark.unit
class TestProtectedRetention:

    @pytest.fixture
    def engine(self, consolidation_config):
        return ControlledForgettingEngine(consolidation_config)

    @pytest.mark.parametrize("tag", ["convention", "milestone", "reference"])
    def test_curated_tags_are_protected(self, tag):
        assert is_protected_memory(_memory("h", [tag]))

    @pytest.mark.asyncio
    async def test_protected_memory_kept_within_the_multiplied_window(self, engine):
        memory = _memory("protected_recent", ["convention"])
        # quality 0.3 gives a 66-day window, tripled to 198
        access = {"protected_recent": datetime.now(timezone.utc) - timedelta(days=120)}
        candidates = await engine._identify_forgetting_candidates(
            [memory], {"protected_recent": _score("protected_recent", 0.5)}, access, "monthly")
        assert candidates == []

    @pytest.mark.asyncio
    async def test_protected_memory_ages_out_past_the_multiplied_window(self, engine):
        memory = _memory("protected_stale", ["convention"])
        access = {"protected_stale": datetime.now(timezone.utc) - timedelta(days=400)}
        candidates = await engine._identify_forgetting_candidates(
            [memory], {"protected_stale": _score("protected_stale", 0.5)}, access, "monthly")
        assert [c.forgetting_reasons for c in candidates] == [["old_access"]]

    @pytest.mark.asyncio
    async def test_protected_memory_exempt_from_low_relevance(self, engine):
        memory = _memory("protected_low", ["reference"])
        access = {"protected_low": datetime.now(timezone.utc) - timedelta(days=1)}
        candidates = await engine._identify_forgetting_candidates(
            [memory], {"protected_low": _score("protected_low", 0.01)}, access, "monthly")
        assert candidates == []


@pytest.mark.unit
@pytest.mark.asyncio
async def test_archived_result_soft_deletes_the_memory():
    storage = SimpleNamespace(delete_memory=AsyncMock(return_value=True), store=AsyncMock())
    consolidator = SimpleNamespace(storage=storage)
    result = ForgettingResult(memory_hash="archived_hash", action_taken="archived",
                              archive_path="/tmp/a.json", compressed_version=None, metadata={})
    await DreamInspiredConsolidator._apply_forgetting_results(consolidator, [result])
    storage.delete_memory.assert_awaited_once_with("archived_hash")
