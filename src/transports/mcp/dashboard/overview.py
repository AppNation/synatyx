from __future__ import annotations

import asyncio
import logging
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse

from src.models.memory_layer import MemoryLayer
from src.models.task import TaskStatus
from src.transports.mcp.dashboard.common import (
    _COLLECTION_PREFIX,
    _cache,
    _memory_collection_names,
    _storages,
)

logger = logging.getLogger(__name__)

OVERVIEW_TTL = 60.0
OVERVIEW_KEY = "overview"
_STATS_CONCURRENCY = 16


async def _build_overview(qdrant: Any, postgres: Any, names: list[str]) -> dict[str, Any]:
    sem = asyncio.Semaphore(_STATS_CONCURRENCY)

    async def one(name: str) -> dict[str, Any] | None:
        async with sem:
            try:
                stats = await qdrant.scoped(name).collection_stats()
            except Exception:
                logger.exception("collection_stats failed for %s", name)
                return None
        return {
            "collection": name,
            "slug": name.removeprefix(_COLLECTION_PREFIX),
            "is_user_global": name == "ctx_users",
            **stats,
        }

    collections = [c for c in await asyncio.gather(*(one(n) for n in names)) if c]
    open_tasks = await postgres.task_count(statuses=[TaskStatus.PENDING])

    totals = {
        "total": sum(c["total"] for c in collections),
        "active": sum(c["active"] for c in collections),
        "deprecated": sum(c["deprecated"] for c in collections),
        "pinned": sum(c["pinned"] for c in collections),
        "by_layer": {
            layer.value: sum(c["by_layer"].get(layer.value, 0) for c in collections)
            for layer in MemoryLayer
        },
        "collections": len(collections),
        "open_tasks": open_tasks,
    }

    from src.transports.mcp.http_server import server_info
    return {"totals": totals, "collections": collections, "server": server_info()}


async def api_overview(request: Request) -> JSONResponse:
    """Per-collection memory counts plus open-task totals (cached 60s,
    single-flight; a dashboard item action invalidates it)."""
    storages = _storages(request)
    if storages is None:
        return JSONResponse({"error": "server not ready"}, status_code=503)
    qdrant, postgres = storages

    async def compute() -> dict[str, Any]:
        names = sorted(await _memory_collection_names(request, qdrant))
        return await _build_overview(qdrant, postgres, names)

    return JSONResponse(await _cache(request).get_or_compute(OVERVIEW_KEY, OVERVIEW_TTL, compute))
