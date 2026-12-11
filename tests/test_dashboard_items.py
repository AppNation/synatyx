from __future__ import annotations

import types
import uuid
from typing import Any

from starlette.applications import Starlette
from starlette.testclient import TestClient

from src.models.relation import MemoryRelation
from src.transports.mcp.dashboard import DASHBOARD_ROUTES
from tests.fake_qdrant_query import QdrantQueryFake


def _id(n: int) -> str:
    return str(uuid.UUID(int=n))


class FakeStore(QdrantQueryFake):
    """One collection; the get_item/set_pinned/... contract of QdrantStorage."""

    def __init__(
        self, items: dict[str, dict[str, Any]],
        calls: list[tuple[str, int]] | None = None, name: str = "",
    ) -> None:
        self.items = items
        self.calls = calls if calls is not None else []
        self.name = name
        self.ops: list[str] = []  # qdrant round trips the list endpoint made

    def _rows(self) -> list[tuple[str, dict[str, Any]]]:
        return list(self.items.items())

    async def collection_stats(self) -> dict[str, Any]:
        active = [p for p in self.items.values() if not p.get("is_deprecated")]
        return {
            "total": len(self.items), "active": len(active),
            "deprecated": len(self.items) - len(active),
            "pinned": sum(1 for p in active if p.get("is_pinned")),
            "by_layer": {},
        }

    async def retrieve_points(self, ids: list[str], **_: Any) -> list[Any]:
        if not ids:  # like QdrantStorage.retrieve_points: no round trip for nothing
            return []
        self.calls.append((self.name, len(ids)))
        return [
            types.SimpleNamespace(id=i, payload=dict(self.items[i]))
            for i in ids if i in self.items
        ]

    async def get_item(self, item_id: str) -> dict[str, Any] | None:
        p = self.items.get(item_id)
        return {**p, "_id": item_id} if p else None

    async def set_pinned(self, item_id: str, pinned: bool) -> None:
        self.items[item_id]["is_pinned"] = pinned

    async def deprecate(self, item_id: str, reason: str | None = None) -> None:
        p = self.items[item_id]
        p["is_deprecated"] = True
        p["deprecated_at"] = "2026-01-01T00:00:00+00:00"
        if reason:
            p["deprecated_reason"] = reason

    async def undeprecate(self, item_id: str) -> None:
        p = self.items[item_id]
        p["is_deprecated"] = False
        p.pop("deprecated_at", None)
        p.pop("deprecated_reason", None)

    async def scan_all_items(
        self, memory_layer: Any = None, include_deprecated: bool = False,
        limit: int = 1000, offset: Any = None, with_vectors: bool = False,
    ) -> tuple[list[dict[str, Any]], None]:
        out = [{**p, "_id": i} for i, p in self.items.items()]
        if not include_deprecated:
            out = [p for p in out if not p.get("is_deprecated")]
        if memory_layer:
            out = [p for p in out if p.get("memory_layer") == memory_layer.value]
        return out[:limit], None


class FakeQdrant:
    def __init__(self, collections: dict[str, dict[str, dict[str, Any]]]) -> None:
        self.collections = collections
        self.retrieve_calls: list[tuple[str, int]] = []
        self.stores: dict[str, FakeStore] = {}

    async def get_all_collections(self) -> list[str]:
        return list(self.collections) + ["other_thing"]

    def scoped(self, name: str) -> FakeStore:
        if name not in self.stores:
            self.stores[name] = FakeStore(
                self.collections.setdefault(name, {}), self.retrieve_calls, name
            )
        return self.stores[name]


class FakePostgres:
    def __init__(self, relations: list[MemoryRelation]) -> None:
        self.relations = relations

    async def task_count(self, statuses: Any = None, **_: Any) -> int:
        return 0

    async def relation_list_all(
        self, item_ids: list[str], limit: int = 500
    ) -> list[MemoryRelation]:
        return [
            r for r in self.relations
            if r.source_item_id in item_ids or r.target_item_id in item_ids
        ][:limit]


def _rel(src: str, dst: str, kind: str) -> MemoryRelation:
    return MemoryRelation(
        user_id="u1", source_item_id=src, target_item_id=dst, relation_type=kind
    )


def _p(content: str, created: str, importance: float = 0.5, **kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "user_id": "u1", "content": content, "memory_layer": "L3",
        "importance": importance, "is_pinned": False, "is_deprecated": False,
        "project": "synatyx", "metadata": {}, "created_at": created,
    }
    base.update(kw)
    return base


def _client() -> tuple[TestClient, dict[str, dict[str, dict[str, Any]]]]:
    a, b, c, d = _id(1), _id(2), _id(3), _id(4)
    collections = {
        "ctx_synatyx": {
            a: _p("Alpha fact about Redis", "2026-01-01T10:00:00+00:00", 0.9,
                  metadata={"origin": "user-stated", "type": "decision", "confidence": 0.8,
                            "fact_type": "config", "files": ["a.py"]}),
            b: _p("Beta note on postgres", "2026-02-01T10:00:00+00:00", 0.2,
                  metadata={"origin": "agent-inferred"}, user_id="u2"),
            c: _p("Gamma ALPHA again", "2026-03-01T10:00:00+00:00", 0.5,
                  memory_layer="L2"),
            d: _p("Deprecated delta", "2026-04-01T10:00:00+00:00", is_deprecated=True),
        },
        "ctx_users": {
            _id(9): _p("A global preference that is long " + "x" * 100,
                       "2026-01-01T00:00:00+00:00", memory_layer="L4"),
        },
    }
    relations = [
        _rel(a, b, "related_to"),
        _rel(c, a, "supersedes"),
        _rel(a, _id(9), "part_of"),
        _rel(a, _id(77), "used_for"),
    ]
    app = Starlette(routes=list(DASHBOARD_ROUTES))
    app.state.qdrant = FakeQdrant(collections)
    app.state.postgres = FakePostgres(relations)
    return TestClient(app), collections


def test_detail_shape_and_related_both_directions() -> None:
    client, _ = _client()
    res = client.get(f"/dashboard/api/items/{_id(1)}", params={"collection": "ctx_synatyx"})
    assert res.status_code == 200
    d = res.json()
    assert d["id"] == _id(1)
    assert d["content"] == "Alpha fact about Redis"
    assert (d["confidence"], d["fact_type"], d["files"]) == (0.8, "config", ["a.py"])
    assert d["possibly_stale"] is False

    rel = {(r["id"], r["type"], r["direction"]): r["label"] for r in d["related"]}
    assert rel[(_id(2), "related_to", "out")] == "Beta note on postgres"
    assert rel[(_id(3), "supersedes", "in")] == "Gamma ALPHA again"
    # label of an L4 item in ctx_users, cut to ~80 chars
    label = rel[(_id(9), "part_of", "out")]
    assert label.startswith("A global preference") and len(label) == 80
    # dangling edge: kept, empty label
    assert rel[(_id(77), "used_for", "out")] == ""
    assert all(set(r) == {"id", "type", "direction", "label"} for r in d["related"])


def test_detail_404_and_bad_collection() -> None:
    client, _ = _client()
    assert client.get(
        f"/dashboard/api/items/{_id(50)}", params={"collection": "ctx_synatyx"}
    ).status_code == 404
    assert client.get(
        f"/dashboard/api/items/{_id(1)}", params={"collection": "other_thing"}
    ).status_code == 400
    assert client.get(f"/dashboard/api/items/{_id(1)}").status_code == 400


def test_detail_reports_stale_files(tmp_path: Any) -> None:
    client, cols = _client()
    f = tmp_path / "f.txt"
    f.write_text("v1")
    from src.core.staleness import compute_file_hashes

    cols["ctx_synatyx"][_id(3)]["metadata"] = {"file_hashes": compute_file_hashes([str(f)])}
    f.write_text("v2")
    d = client.get(f"/dashboard/api/items/{_id(3)}", params={"collection": "ctx_synatyx"}).json()
    assert d["possibly_stale"] is True and d["stale_files"] == [str(f)]


def test_pin_unpin_round_trip() -> None:
    client, cols = _client()
    base = f"/dashboard/api/items/{_id(2)}"
    res = client.post(f"{base}/pin", params={"collection": "ctx_synatyx"})
    assert res.status_code == 200 and res.json()["is_pinned"] is True
    assert cols["ctx_synatyx"][_id(2)]["is_pinned"] is True
    res = client.post(f"{base}/unpin", params={"collection": "ctx_synatyx"})
    assert res.json()["is_pinned"] is False


def test_deprecate_then_restore() -> None:
    client, cols = _client()
    base = f"/dashboard/api/items/{_id(2)}"
    res = client.post(f"{base}/deprecate", params={"collection": "ctx_synatyx"},
                      json={"reason": "outdated"})
    d = res.json()
    assert d["is_deprecated"] is True and d["deprecated_reason"] == "outdated"
    assert d["deprecated_at"]

    res = client.post(f"{base}/restore", params={"collection": "ctx_synatyx"})
    d = res.json()
    assert d["is_deprecated"] is False
    assert d["deprecated_at"] is None and d["deprecated_reason"] is None
    assert "deprecated_at" not in cols["ctx_synatyx"][_id(2)]


def test_deprecate_without_body_and_action_errors() -> None:
    client, _ = _client()
    base = f"/dashboard/api/items/{_id(2)}"
    res = client.post(f"{base}/deprecate", params={"collection": "ctx_synatyx"})
    assert res.status_code == 200 and res.json()["deprecated_reason"] is None
    assert client.post(f"{base}/explode", params={"collection": "ctx_synatyx"}).status_code == 404
    assert client.post(
        f"/dashboard/api/items/{_id(50)}/pin", params={"collection": "ctx_synatyx"}
    ).status_code == 404
    assert client.post(f"{base}/pin", params={"collection": "nope"}).status_code == 400
    assert client.get(f"{base}/pin", params={"collection": "ctx_synatyx"}).status_code == 405


def _ids(client: TestClient, **params: str) -> list[str]:
    res = client.get("/dashboard/api/items", params={"collection": "ctx_synatyx", **params})
    assert res.status_code == 200, res.text
    return [i["id"] for i in res.json()["items"]]


def test_list_defaults_unchanged_newest_first_with_total() -> None:
    client, _ = _client()
    res = client.get("/dashboard/api/items", params={"collection": "ctx_synatyx"}).json()
    assert [i["id"] for i in res["items"]] == [_id(3), _id(2), _id(1)]  # deprecated hidden
    assert res["count"] == 3 and res["total"] == 3 and res["capped"] is False
    for key in ("collection", "generated_at", "items"):
        assert key in res
    for key in ("id", "content", "truncated", "memory_layer", "importance", "is_pinned",
                "is_deprecated", "origin", "type", "checkpoint_name", "user_id",
                "session_id", "project", "created_at"):
        assert key in res["items"][0]


def test_list_filters() -> None:
    client, _ = _client()
    assert _ids(client, q="alpha") == [_id(3), _id(1)]  # case-insensitive
    assert _ids(client, origin="user-stated") == [_id(1)]
    assert _ids(client, type="decision") == [_id(1)]
    assert _ids(client, layer="L2") == [_id(3)]
    assert _ids(client, user="u2") == [_id(2)]
    assert _ids(client, include_deprecated="true")[0] == _id(4)
    assert _ids(client, **{"from": "2026-02-01T00:00:00+00:00"}) == [_id(3), _id(2)]
    assert _ids(client, to="2026-02-01T10:00:00+00:00") == [_id(2), _id(1)]
    assert _ids(client, **{"from": "2026-01-15", "to": "2026-02-15"}) == [_id(2)]
    assert _ids(client, q="alpha", origin="user-stated") == [_id(1)]


def test_list_type_matches_metadata_type_or_top_level_type() -> None:
    client, cols = _client()
    cols["ctx_synatyx"][_id(2)]["type"] = "decision"  # top-level, as on skill points
    assert sorted(_ids(client, type="decision")) == sorted([_id(1), _id(2)])


def test_list_rows_carry_no_possibly_stale_and_stale_param_is_ignored() -> None:
    client, _ = _client()
    res = client.get(
        "/dashboard/api/items", params={"collection": "ctx_synatyx", "stale": "true"}
    )
    assert res.status_code == 200 and res.json()["total"] == 3
    assert all("possibly_stale" not in i for i in res.json()["items"])
    detail = client.get(f"/dashboard/api/items/{_id(1)}", params={"collection": "ctx_synatyx"})
    assert "possibly_stale" in detail.json()  # still on the detail


def test_list_sort_offset_total() -> None:
    client, _ = _client()
    assert _ids(client, sort="created_at") == [_id(1), _id(2), _id(3)]
    assert _ids(client, sort="-importance") == [_id(1), _id(3), _id(2)]
    assert _ids(client, sort="importance") == [_id(2), _id(3), _id(1)]

    res = client.get(
        "/dashboard/api/items",
        params={"collection": "ctx_synatyx", "limit": "1", "offset": "1", "sort": "created_at"},
    ).json()
    assert [i["id"] for i in res["items"]] == [_id(2)]
    assert res["count"] == 1 and res["total"] == 3 and res["offset"] == 1
    past = client.get(
        "/dashboard/api/items", params={"collection": "ctx_synatyx", "offset": "10"}
    ).json()
    assert past["items"] == [] and past["total"] == 3


def test_list_bad_params() -> None:
    client, _ = _client()
    for params in (
        {"sort": "nope"}, {"from": "yesterday"}, {"to": "x"},
        {"offset": "abc"}, {"limit": "abc"}, {"layer": "L9"}, {"offset": "10001"},
    ):
        res = client.get("/dashboard/api/items", params={"collection": "ctx_synatyx", **params})
        assert res.status_code == 400, params
    ok = client.get("/dashboard/api/items", params={"collection": "ctx_synatyx", "offset": "10000"})
    assert ok.status_code == 200  # the cap itself is allowed
    assert client.get("/dashboard/api/items", params={"collection": "nope"}).status_code == 400


def _many(client: TestClient, cols: Any, n: int, *, no_importance: tuple[int, ...] = ()) -> None:
    """n extra items, importance in only 3 distinct values (lots of ties)."""
    for k in range(100, 100 + n):
        extra = _p(f"bulk {k}", f"2026-05-{(k % 28) + 1:02d}T10:00:00+00:00", (k % 3) / 10)
        if k in no_importance:
            del extra["importance"]
        cols["ctx_synatyx"][_id(k)] = extra


def _page(client: TestClient, **params: Any) -> dict[str, Any]:
    res = client.get("/dashboard/api/items", params={"collection": "ctx_synatyx", **params})
    assert res.status_code == 200, res.text
    return res.json()


def test_paging_is_pushed_down_and_matches_a_python_sort_on_tied_data() -> None:
    client, cols = _client()
    _many(client, cols, 60)
    live = {i: p for i, p in cols["ctx_synatyx"].items() if not p["is_deprecated"]}
    expected = [
        i for i, _ in sorted(sorted(live.items()), key=lambda r: r[1]["importance"], reverse=True)
    ]
    store = client.app.state.qdrant.scoped("ctx_synatyx")  # type: ignore[attr-defined]
    got: list[str] = []
    for page in range(1, 6):
        res = _page(client, sort="-importance", limit=15, offset=(page - 1) * 15)
        got += [i["id"] for i in res["items"]]
        assert res["total"] == len(live) and res["capped"] is False
    assert got == expected[:75] and len(got) == len(expected)  # 63 live items, 5 pages
    # ties are re-sliced in id order even though the fake (like qdrant) shuffles equal keys
    # differently for every offset and limit
    assert store.ops.count("query") == 5


def test_items_missing_the_sort_field_come_last_in_both_directions() -> None:
    client, cols = _client()
    _many(client, cols, 6, no_importance=(101, 104))
    for sort in ("importance", "-importance"):
        ids = [i["id"] for i in _page(client, sort=sort, limit=200)["items"]]
        assert ids[-2:] == [_id(101), _id(104)]  # id order, after all that have it
        assert _id(1) in ids[:-2]
    # a page straddling the boundary: 9 live items have it ... take the tail + the head
    full = [i["id"] for i in _page(client, sort="importance", limit=200)["items"]]
    mid = _page(client, sort="importance", limit=3, offset=len(full) - 3)
    assert [i["id"] for i in mid["items"]] == full[-3:]
    assert mid["total"] == len(full)


def test_missing_field_segment_is_bounded_and_flags_capped(monkeypatch: Any) -> None:
    from src.transports.mcp.dashboard import items as mod

    monkeypatch.setattr(mod, "_SCAN_CAP", 3)
    client, cols = _client()
    _many(client, cols, 8, no_importance=tuple(range(100, 108)))
    res = _page(client, sort="importance", limit=10)
    assert res["capped"] is True
    assert len(res["items"]) == 3 + 3  # 3 with importance, then the first 3 ids
    assert [i["id"] for i in res["items"]][3:] == [_id(100), _id(101), _id(102)]


def test_q_without_text_index_is_a_case_insensitive_substring_scan() -> None:
    client, cols = _client()
    res = _page(client, q="ALPHA")
    assert res["q_mode"] == "substring" and res["total"] == 2
    assert [i["id"] for i in res["items"]] == [_id(3), _id(1)]
    assert _page(client, q="lpha ag")["total"] == 1  # mid-word, multi-word substring
    assert "q_mode" not in _page(client)


def test_q_scan_pushes_other_filters_and_pages_the_matches() -> None:
    client, cols = _client()
    assert _page(client, q="alpha", layer="L2")["total"] == 1
    assert _page(client, q="alpha", origin="user-stated")["total"] == 1
    page = _page(client, q="alpha", limit=1, offset=1)
    assert [i["id"] for i in page["items"]] == [_id(1)] and page["total"] == 2


def test_q_scan_is_capped(monkeypatch: Any) -> None:
    from src.transports.mcp.dashboard import items as mod

    monkeypatch.setattr(mod, "_SCAN_CAP", 5)
    client, cols = _client()
    _many(client, cols, 20)
    res = _page(client, q="bulk", limit=200)
    # the first 5 live points by id are scanned: 3 originals, then bulk 100 and 101
    assert res["capped"] is True and res["total"] == 2
    fresh, _ = _client()
    assert _page(fresh, q="alpha")["capped"] is False  # 3 live items: under the cap


def test_q_with_a_text_index_uses_match_text() -> None:
    client, _ = _client()
    client.app.state.qdrant.scoped("ctx_synatyx").text_index = True  # type: ignore[attr-defined]
    res = _page(client, q="alpha")
    assert res["q_mode"] == "text-index"
    assert [i["id"] for i in res["items"]] == [_id(3), _id(1)]
    assert _page(client, q="alph")["total"] == 0  # token match: a fragment finds nothing


def test_total_is_cached_per_filter_and_dropped_by_item_actions() -> None:
    client, cols = _client()
    store = client.app.state.qdrant.scoped("ctx_synatyx")  # type: ignore[attr-defined]
    assert _page(client)["total"] == 3
    counts = store.ops.count("count")
    cols["ctx_synatyx"][_id(60)] = _p("late", "2026-06-01T00:00:00+00:00")
    assert _page(client)["total"] == 3  # served from the cache, no new count
    assert store.ops.count("count") == counts
    assert _page(client, layer="L2")["total"] == 1  # other filter: its own key

    client.post(f"/dashboard/api/items/{_id(2)}/pin", params={"collection": "ctx_synatyx"})
    assert _page(client)["total"] == 4  # recounted after the action
    cols["ctx_synatyx"][_id(61)] = _p("later", "2026-06-02T00:00:00+00:00")
    client.post(f"/dashboard/api/items/{_id(2)}/deprecate", params={"collection": "ctx_synatyx"})
    assert _page(client)["total"] == 4  # 5 live - the deprecated one


def test_paging_does_not_refetch_the_total_for_each_page() -> None:
    client, cols = _client()
    _many(client, cols, 40)
    store = client.app.state.qdrant.scoped("ctx_synatyx")  # type: ignore[attr-defined]
    _page(client, limit=10, offset=0)
    counts = store.ops.count("count")
    _page(client, limit=10, offset=10)
    assert store.ops.count("count") == counts


def test_detail_fetches_related_in_two_batched_calls_not_per_id() -> None:
    client, _ = _client()
    qdrant = client.app.state.qdrant  # type: ignore[attr-defined]
    client.get(f"/dashboard/api/items/{_id(1)}", params={"collection": "ctx_synatyx"})
    # 4 related ids (2, 3, 9, 77): one call for the collection, one for the L4 remainder
    assert qdrant.retrieve_calls == [("ctx_synatyx", 4), ("ctx_users", 2)]


def test_detail_in_ctx_users_never_fetches_users_twice() -> None:
    client, _ = _client()
    qdrant = client.app.state.qdrant  # type: ignore[attr-defined]
    client.get(f"/dashboard/api/items/{_id(9)}", params={"collection": "ctx_users"})
    assert all(name == "ctx_users" for name, _ in qdrant.retrieve_calls)
    assert len(qdrant.retrieve_calls) <= 1


def test_graph_hydrates_outside_endpoints_in_one_batched_call() -> None:
    client, cols = _client()
    # u1 items are scanned; b, the L4 item and a dangling id are endpoints outside that set
    qdrant = client.app.state.qdrant  # type: ignore[attr-defined]
    res = client.get("/dashboard/api/graph", params={"collection": "ctx_synatyx", "user": "u1"})
    assert res.status_code == 200
    assert len(qdrant.retrieve_calls) == 1  # one retrieve for ALL missing endpoints
    name, n = qdrant.retrieve_calls[0]
    assert name == "ctx_synatyx" and n == 3
    ids = {x["id"] for x in res.json()["nodes"]}
    assert len(ids) == len(res.json()["nodes"])  # no duplicates


def test_item_action_invalidates_the_cached_overview() -> None:
    client, _ = _client()
    first = client.get("/dashboard/api/overview").json()
    pinned = {c["collection"]: c["pinned"] for c in first["collections"]}["ctx_synatyx"]
    assert client.get("/dashboard/api/overview").json() == first  # cached

    client.post(f"/dashboard/api/items/{_id(2)}/pin", params={"collection": "ctx_synatyx"})
    after = client.get("/dashboard/api/overview").json()
    assert {c["collection"]: c["pinned"] for c in after["collections"]}["ctx_synatyx"] == pinned + 1

    client.post(f"/dashboard/api/items/{_id(2)}/deprecate", params={"collection": "ctx_synatyx"})
    again = client.get("/dashboard/api/overview").json()
    row = {c["collection"]: c for c in again["collections"]}["ctx_synatyx"]
    assert row["pinned"] == pinned and row["deprecated"] == 2
