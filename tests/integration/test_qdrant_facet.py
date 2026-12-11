"""collection_stats against a real Qdrant: the facet path and its fallback.

Opt-in like test_qdrant_no_create.py: runs only when SYNATYX_IT_QDRANT_URL is
set to a disposable Qdrant (e.g. a throwaway qdrant/qdrant:v1.17.1).
"""
from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from urllib.parse import urlparse

import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams

from src.models.memory_layer import MemoryLayer
from src.storage.qdrant import VECTOR_SIZE, QdrantStorage

URL_ENV = "SYNATYX_IT_QDRANT_URL"


@pytest.fixture
async def env() -> AsyncIterator[tuple[AsyncQdrantClient, str, list[str]]]:
    raw_url = os.environ.get(URL_ENV)
    if not raw_url:
        pytest.skip(f"{URL_ENV} not set (these tests create and delete collections)")
    url = urlparse(raw_url)
    client = AsyncQdrantClient(host=url.hostname or "localhost", port=url.port or 6333)
    try:
        await client.get_collections()
    except Exception as exc:
        await client.close()
        pytest.skip(f"Qdrant not reachable via {URL_ENV} ({exc.__class__.__name__})")
    created: list[str] = []
    yield client, raw_url, created
    for name in created:
        if await client.collection_exists(name):
            await client.delete_collection(name)
    await client.close()


def _points() -> list[PointStruct]:
    spec = [  # (layer, deprecated, pinned)
        ("L2", False, False), ("L2", True, False), ("L3", False, True), ("L3", False, False),
        ("L3", True, True), ("L4", False, True), ("L4", False, False), ("L1", False, False),
    ]
    return [
        PointStruct(
            id=str(uuid.uuid4()), vector=[0.1] * VECTOR_SIZE,
            payload={"memory_layer": layer, "is_deprecated": dep, "is_pinned": pin,
                     "user_id": "u"},
        )
        for layer, dep, pin in spec
    ]


EXPECTED = {
    "total": 8, "active": 6, "deprecated": 2, "pinned": 2,
    "by_layer": {"L1": 1, "L2": 1, "L3": 2, "L4": 2},
}


def _storage(raw_url: str, name: str) -> QdrantStorage:
    url = urlparse(raw_url)
    return QdrantStorage(
        host=url.hostname or "localhost", port=url.port or 6333, collection_name=name
    )


async def test_stats_via_facet_on_an_indexed_collection(
    env: tuple[AsyncQdrantClient, str, list[str]],
) -> None:
    client, raw_url, created = env
    name = f"ctx_w3facet_{uuid.uuid4().hex[:8]}"
    created.append(name)
    storage = _storage(raw_url, name)
    await storage.init_collection()  # creates the payload indexes
    await client.upsert(name, points=_points())

    facet = await storage.facet_counts("memory_layer")
    assert sum(facet.values()) == 8  # the facet itself works on 1.17.1

    stats = await storage.collection_stats()
    assert {k: stats[k] for k in ("total", "active", "deprecated", "pinned")} == {
        k: EXPECTED[k] for k in ("total", "active", "deprecated", "pinned")  # type: ignore[index]
    }
    assert stats["by_layer"] == EXPECTED["by_layer"]
    assert set(stats["by_layer"]) == {ly.value for ly in MemoryLayer}


async def test_stats_fall_back_on_a_collection_without_payload_indexes(
    env: tuple[AsyncQdrantClient, str, list[str]],
) -> None:
    client, raw_url, created = env
    name = f"ctx_w3nofacet_{uuid.uuid4().hex[:8]}"
    created.append(name)
    await client.create_collection(
        name, vectors_config=VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE)
    )
    await client.upsert(name, points=_points())
    storage = _storage(raw_url, name)

    with pytest.raises(Exception):  # noqa: B017 - the facet really does fail without an index
        await storage.facet_counts("memory_layer")

    stats = await storage.collection_stats()
    assert stats["total"] == 8 and stats["active"] == 6 and stats["pinned"] == 2
    assert stats["by_layer"] == EXPECTED["by_layer"]


async def test_stats_of_empty_and_missing_collections_are_zeros(
    env: tuple[AsyncQdrantClient, str, list[str]],
) -> None:
    client, raw_url, created = env
    empty = f"ctx_w3empty_{uuid.uuid4().hex[:8]}"
    created.append(empty)
    await client.create_collection(
        empty, vectors_config=VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE)
    )
    for name in (empty, f"ctx_w3missing_{uuid.uuid4().hex[:8]}"):
        stats = await _storage(raw_url, name).collection_stats()
        assert (stats["total"], stats["active"], stats["deprecated"], stats["pinned"]) == (
            0, 0, 0, 0,
        )
    assert not await client.collection_exists(name)  # the read did not create it
