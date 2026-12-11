from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import Any

from qdrant_client.models import (
    DatetimeRange,
    FieldCondition,
    Filter,
    IsEmptyCondition,
    MatchText,
    MatchValue,
    PayloadField,
    Range,
)
from starlette.requests import Request
from starlette.responses import JSONResponse

from src.core.staleness import check_stale_files
from src.models.memory_layer import MemoryLayer
from src.transports.mcp.dashboard.common import (
    _cache,
    _storages,
    _uuid_ids,
    _valid_collection,
)

logger = logging.getLogger(__name__)

_MAX_OFFSET = 10_000  # deeper pages are a 400: order_by paging reads offset + limit rows
_SCAN_CAP = 5000  # q substring fallback: payloads scanned; missing-field segment: ids read
_TOTAL_TTL = 30.0
_TOTALS_PREFIX = "items:total:"  # + "<collection>:" ; item actions drop a collection's keys
_TEXT_INDEX_TTL = 60.0
_LABEL_CHARS = 80
_ACTIONS = ("pin", "unpin", "deprecate", "restore")
_SORT_FIELDS = ("created_at", "importance")


def _meta(p: dict[str, Any]) -> dict[str, Any]:
    meta = p.get("metadata")
    return meta if isinstance(meta, dict) else {}


def _stale_files(p: dict[str, Any]) -> list[str]:
    meta = _meta(p)
    if not meta.get("file_hashes"):
        return []
    try:
        return check_stale_files(meta)
    except Exception:
        return []


def _parse_ts(raw: str) -> datetime | None:
    try:
        ts = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def _item_summary(p: dict[str, Any], *, full: bool = False) -> dict[str, Any]:
    meta = _meta(p)
    content = p.get("content", "")
    out: dict[str, Any] = {
        "id": p.get("_id"),
        "content": content if full else content[:400],
        "memory_layer": p.get("memory_layer"),
        "importance": p.get("importance"),
        "is_pinned": p.get("is_pinned", False),
        "is_deprecated": p.get("is_deprecated", False),
        "origin": meta.get("origin"),
        "type": meta.get("type") or p.get("type"),
        "checkpoint_name": meta.get("checkpoint_name"),
        "user_id": p.get("user_id"),
        "session_id": p.get("session_id"),
        "project": p.get("project"),
        "created_at": p.get("created_at"),
    }
    if full:  # staleness reads files from disk: item detail and Hygiene only, never list rows
        out["possibly_stale"] = bool(_stale_files(p))
    if not full:
        out["truncated"] = len(content) > 400
    return out


async def _item_detail(
    qdrant: Any, postgres: Any, collection: str, p: dict[str, Any]
) -> dict[str, Any]:
    meta = _meta(p)
    item_id = p["_id"]
    stale = _stale_files(p)
    detail = _item_summary(p, full=True)
    detail.update(
        {
            "confidence": meta.get("confidence"),
            "fact_type": meta.get("fact_type"),
            "files": meta.get("files") or [],
            "possibly_stale": bool(stale),
            "stale_files": stale,
            "deprecated_at": p.get("deprecated_at"),
            "deprecated_reason": p.get("deprecated_reason"),
            "metadata": meta,
        }
    )

    edges = await postgres.relation_list_all(item_ids=[item_id], limit=200)
    other_ids = [
        e.target_item_id if e.source_item_id == item_id else e.source_item_id for e in edges
    ]
    # One batched fetch for every related id in this collection, then one for
    # the rest in the shared L4 collection.
    wanted = _uuid_ids(other_ids)
    found: dict[str, dict[str, Any]] = {}
    for record in await qdrant.scoped(collection).retrieve_points(wanted):
        found[str(record.id)] = record.payload or {}
    rest = [i for i in wanted if i not in found]
    if rest and collection != "ctx_users":
        for record in await qdrant.scoped("ctx_users").retrieve_points(rest):
            found[str(record.id)] = record.payload or {}

    related = []
    for edge, other_id in zip(edges, other_ids, strict=True):
        canonical = _uuid_ids([other_id])
        other = found.get(canonical[0]) if canonical else None
        related.append(
            {
                "id": other_id,
                "type": edge.relation_type,
                "direction": "out" if edge.source_item_id == item_id else "in",
                "label": (other.get("content", "") if other else "")[:_LABEL_CHARS],
            }
        )
    detail["related"] = related
    return detail


async def api_item_detail(request: Request) -> JSONResponse:
    """One item in full, with staleness and its relations (both directions)."""
    storages = _storages(request)
    if storages is None:
        return JSONResponse({"error": "server not ready"}, status_code=503)
    qdrant, postgres = storages
    collection = request.query_params.get("collection", "")
    if not await _valid_collection(request, collection, qdrant):
        return JSONResponse({"error": f"unknown collection {collection!r}"}, status_code=400)
    p = await qdrant.scoped(collection).get_item(request.path_params["id"])
    if p is None:
        return JSONResponse({"error": "item not found"}, status_code=404)
    return JSONResponse(await _item_detail(qdrant, postgres, collection, p))


async def api_item_action(request: Request) -> JSONResponse:
    """POST /dashboard/api/items/{id}/{pin|unpin|deprecate|restore}."""
    storages = _storages(request)
    if storages is None:
        return JSONResponse({"error": "server not ready"}, status_code=503)
    qdrant, postgres = storages
    collection = request.query_params.get("collection", "")
    if not await _valid_collection(request, collection, qdrant):
        return JSONResponse({"error": f"unknown collection {collection!r}"}, status_code=400)
    action = request.path_params["action"]
    if action not in _ACTIONS:
        return JSONResponse({"error": f"unknown action {action!r}"}, status_code=404)
    item_id = request.path_params["id"]
    store = qdrant.scoped(collection)
    if await store.get_item(item_id) is None:
        return JSONResponse({"error": "item not found"}, status_code=404)

    if action == "pin":
        await store.set_pinned(item_id, True)
    elif action == "unpin":
        await store.set_pinned(item_id, False)
    elif action == "restore":
        await store.undeprecate(item_id)
    else:  # deprecate
        reason: str | None = None
        try:
            body = await request.json()
        except ValueError:
            body = None
        if isinstance(body, dict) and isinstance(body.get("reason"), str):
            reason = body["reason"] or None
        await store.deprecate(item_id, reason)

    _cache(request).invalidate("overview")  # counts (pinned/active/deprecated) changed
    _cache(request).invalidate(f"{_TOTALS_PREFIX}{collection}:")  # and this list's cached totals
    updated = await store.get_item(item_id)
    assert updated is not None
    return JSONResponse(await _item_detail(qdrant, postgres, collection, updated))


def _has(key: str) -> Filter:
    """Condition: the payload field exists and is not null/empty."""
    return Filter(must_not=[IsEmptyCondition(is_empty=PayloadField(key=key))])


def _missing(key: str) -> IsEmptyCondition:
    return IsEmptyCondition(is_empty=PayloadField(key=key))


def _eq(key: str, value: str | bool) -> FieldCondition:
    return FieldCondition(key=key, match=MatchValue(value=value))


def _conditions(
    *, layer: str | None, include_deprecated: bool, user: str | None, origin: str | None,
    type_filter: str | None, bounds: dict[str, datetime],
) -> list[Any]:
    """Every pushed-down list filter as Qdrant conditions (all must match)."""
    conds: list[Any] = []
    if not include_deprecated:
        conds.append(_eq("is_deprecated", False))
    if layer:
        conds.append(_eq("memory_layer", layer))
    if user:
        conds.append(_eq("user_id", user))
    if origin:
        conds.append(_eq("metadata.origin", origin))
    if type_filter:  # the type lives in metadata.type or, on older/skill points, at top level
        conds.append(
            Filter(should=[_eq("metadata.type", type_filter), _eq("type", type_filter)])
        )
    if bounds:
        conds.append(
            FieldCondition(
                key="created_at",
                range=DatetimeRange(gte=bounds.get("from"), lte=bounds.get("to")),
            )
        )
    return conds


def _with_id(point: Any) -> dict[str, Any]:
    payload = dict(point.payload or {})
    payload["_id"] = str(point.id)
    return payload


async def _payloads_by_id(store: Any, ids: list[str]) -> list[dict[str, Any]]:
    """Full payloads for `ids`, in that order (retrieve does not promise one)."""
    found = {str(r.id): _with_id(r) for r in await store.retrieve_points(ids)}
    return [found[i] for i in ids if i in found]


def _equals(key: str, value: Any) -> FieldCondition:
    if key == "created_at":
        ts = _parse_ts(value) if isinstance(value, str) else value
        return FieldCondition(key=key, range=DatetimeRange(gte=ts, lte=ts))
    return FieldCondition(key=key, range=Range(gte=value, lte=value))


def _strictly_before(key: str, value: Any, descending: bool) -> FieldCondition:
    """Points that sort before `value` (greater when descending, else smaller)."""
    side = "gt" if descending else "lt"
    if key == "created_at":
        ts = _parse_ts(value) if isinstance(value, str) else value
        return FieldCondition(key=key, range=DatetimeRange(**{side: ts}))
    return FieldCondition(key=key, range=Range(**{side: value}))


async def _tied_slice(
    store: Any, conds: list[Any], key: str, descending: bool, value: Any,
    lo: int, hi: int,
) -> list[str] | None:
    """Ids at absolute positions [lo, hi) of the sorted result that fall in the
    group of points tied on `value`, in id order. None if the group is too big to
    read (more than _SCAN_CAP ids needed)."""
    start = await store.count_matching([*conds, _strictly_before(key, value, descending)])
    first, last = max(lo, start) - start, hi - start  # positions inside the group
    if last <= first:
        return []
    if last > _SCAN_CAP:
        return None
    ids: list[str] = []
    cursor: Any = None
    while len(ids) < last:
        points, cursor = await store.scroll_by_conditions(
            [*conds, _equals(key, value)], limit=min(1000, last - len(ids)),
            offset=cursor, with_payload=False,
        )
        ids += [str(p.id) for p in points]
        if cursor is None:
            break
    return ids[first:last]


async def _ordered_page(
    store: Any, conds: list[Any], sort_field: str, descending: bool, offset: int, limit: int,
    total: int, ordered: int,
) -> tuple[list[dict[str, Any]], bool]:
    """One page, points that have `sort_field` first (Qdrant order_by + int offset),
    then those without it in id order. Returns (payloads, capped).

    Qdrant orders equal keys differently depending on offset and limit once a filter
    is present, which duplicates and drops rows across pages. So the tied groups at
    the page's two edges (the only ones cut by the page boundary) are re-sliced in
    id order; groups strictly inside the page are whole and need nothing."""
    page: list[dict[str, Any]] = []
    capped = False
    if offset < ordered:
        n = min(limit, ordered - offset)
        points = await store.query_ordered(
            [*conds, _has(sort_field)], sort_field, descending, offset, n
        )
        rows = [_with_id(p) for p in points]
        if rows:
            has = [*conds, _has(sort_field)]
            lo, hi = offset, offset + len(rows)
            edge = {rows[0][sort_field], rows[-1][sort_field]}
            fixed: dict[Any, list[str] | None] = {
                v: await _tied_slice(store, has, sort_field, descending, v, lo, hi)
                for v in edge
            }
            capped = any(ids is None for ids in fixed.values())
            by_id = {r["_id"]: r for r in rows}
            absent = [i for ids in fixed.values() for i in ids or [] if i not in by_id]
            by_id.update({r["_id"]: r for r in await _payloads_by_id(store, absent)})
            ordered_rows: list[dict[str, Any]] = []
            seen: set[str] = set()
            for r in rows:
                v = r[sort_field]
                if v in fixed and fixed[v] is not None:
                    if v in seen:
                        continue
                    seen.add(v)
                    ordered_rows += [by_id[i] for i in fixed[v] or [] if i in by_id]
                else:
                    ordered_rows.append(r)
            page = ordered_rows
    rest = limit - len(page)
    if rest > 0 and total > ordered:
        start = max(0, offset - ordered)
        need = start + rest
        points, _ = await store.scroll_by_conditions(
            [*conds, _missing(sort_field)], limit=min(need, _SCAN_CAP), with_payload=False
        )
        capped = capped or (need > _SCAN_CAP and total - ordered > _SCAN_CAP)
        ids = [str(p.id) for p in points][start : start + rest]
        if ids:
            page += await _payloads_by_id(store, ids)
    return page, capped


async def _scan_page(
    store: Any, conds: list[Any], needle: str, sort_field: str, descending: bool,
    offset: int, limit: int,
) -> tuple[list[dict[str, Any]], int, bool]:
    """q without a text index: every other filter is pushed down, then at most
    _SCAN_CAP payloads are scanned for the case-insensitive substring (content and
    the sort field only). Sorting and paging happen on that small set; only the page
    is fetched in full. Returns (payloads, total matches, capped)."""
    hits: list[tuple[str, Any]] = []
    scanned = 0
    cursor: Any = None
    capped = False
    while True:
        points, cursor = await store.scroll_by_conditions(
            conds, limit=min(1000, _SCAN_CAP - scanned), offset=cursor,
            with_payload=["content", sort_field],
        )
        scanned += len(points)
        for pt in points:
            payload = pt.payload or {}
            if needle in (payload.get("content") or "").lower():
                hits.append((str(pt.id), payload.get(sort_field)))
        if cursor is None:
            break
        if scanned >= _SCAN_CAP:
            capped = True
            break

    def key(value: Any) -> Any:
        if sort_field == "created_at":
            return _parse_ts(value) if isinstance(value, str) else None
        return float(value) if isinstance(value, int | float) else None

    present = sorted((h for h in hits if key(h[1]) is not None), key=lambda h: h[0])
    present.sort(key=lambda h: key(h[1]), reverse=descending)  # stable: ties stay in id order
    missing = sorted(h[0] for h in hits if key(h[1]) is None)
    ids = [h[0] for h in present] + missing
    page_ids = ids[offset : offset + limit]
    return (await _payloads_by_id(store, page_ids) if page_ids else []), len(ids), capped


async def _has_text_index(request: Request, qdrant: Any, collection: str) -> bool:
    async def load() -> bool:
        return bool(await qdrant.scoped(collection).has_text_index("content"))

    return bool(
        await _cache(request).get_or_compute(f"items:textindex:{collection}", _TEXT_INDEX_TTL, load)
    )


async def api_items(request: Request) -> JSONResponse:
    """Items in one collection, filtered, sorted and paged by Qdrant.

    Filters become payload conditions (indexed), ordering is `order_by` with an int
    offset, the total is an exact count cached 30 s (item actions clear it). Points
    without the sort field come last, in id order. `q` is a case-insensitive
    substring over a capped scan, or a MatchText when the content text index exists
    (`q_mode` says which). `capped` is true only when one of those caps was hit.
    """
    storages = _storages(request)
    if storages is None:
        return JSONResponse({"error": "server not ready"}, status_code=503)
    qdrant, _ = storages
    params = request.query_params

    collection = params.get("collection", "")
    if not await _valid_collection(request, collection, qdrant):
        return JSONResponse({"error": f"unknown collection {collection!r}"}, status_code=400)

    layer_raw = params.get("layer") or None
    layer = None
    if layer_raw:
        try:
            layer = MemoryLayer(layer_raw).value
        except ValueError:
            return JSONResponse({"error": f"invalid layer {layer_raw!r}"}, status_code=400)

    try:
        limit = max(1, min(int(params.get("limit", "50")), 200))
        offset = max(int(params.get("offset", "0")), 0)
    except ValueError:
        return JSONResponse({"error": "invalid limit or offset"}, status_code=400)
    if offset > _MAX_OFFSET:
        return JSONResponse({"error": f"offset must be at most {_MAX_OFFSET}"}, status_code=400)

    sort_raw = params.get("sort") or "-created_at"
    descending = sort_raw.startswith("-")
    sort_field = sort_raw.lstrip("-")
    if sort_field not in _SORT_FIELDS:
        return JSONResponse({"error": f"invalid sort {sort_raw!r}"}, status_code=400)

    bounds: dict[str, datetime] = {}
    for key in ("from", "to"):
        if params.get(key):
            ts = _parse_ts(params[key])
            if ts is None:
                return JSONResponse({"error": f"invalid {key} {params[key]!r}"}, status_code=400)
            bounds[key] = ts

    q = (params.get("q") or "").strip()
    conds = _conditions(
        layer=layer, include_deprecated=params.get("include_deprecated") == "true",
        user=params.get("user") or None, origin=params.get("origin") or None,
        type_filter=params.get("type") or None, bounds=bounds,
    )
    store = qdrant.scoped(collection)
    q_mode: str | None = None
    capped = False

    if q and not await _has_text_index(request, qdrant, collection):
        q_mode = "substring"
        payloads, total, capped = await _scan_page(
            store, conds, q.lower(), sort_field, descending, offset, limit
        )
    else:
        if q:
            q_mode = "text-index"
            conds.append(FieldCondition(key="content", match=MatchText(text=q)))

        async def counts() -> tuple[int, int]:
            both = await asyncio.gather(
                store.count_matching(conds), store.count_matching([*conds, _has(sort_field)])
            )
            return both[0], both[1]

        key = json.dumps(
            [repr(c) for c in conds] + [sort_field], sort_keys=True, default=str
        )
        total, ordered = await _cache(request).get_or_compute(
            f"{_TOTALS_PREFIX}{collection}:{key}", _TOTAL_TTL, counts
        )
        payloads, capped = await _ordered_page(
            store, conds, sort_field, descending, offset, limit, total, ordered
        )

    out: dict[str, Any] = {
        "collection": collection,
        "count": len(payloads),
        "total": total,
        "offset": offset,
        "capped": capped,
        "generated_at": datetime.now(UTC).isoformat(),
        "items": [_item_summary(p) for p in payloads],
    }
    if q_mode:
        out["q_mode"] = q_mode
    return JSONResponse(out)
