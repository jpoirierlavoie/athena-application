"""In-memory Firestore GAPIC server wired under the real google.cloud.firestore_v1 client.
Enforces real codec, preconditions, transaction aborts, and query rules; composite
indexes, size/depth limits, and lock contention are outside scope."""

from __future__ import annotations

import copy
import functools
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Optional

from google.api_core import exceptions as gexc
from google.api_core.datetime_helpers import DatetimeWithNanoseconds
from google.auth.credentials import AnonymousCredentials
from google.cloud.firestore_v1 import _helpers
from google.cloud.firestore_v1 import field_path as _field_path
from google.cloud.firestore_v1._helpers import GeoPoint
from google.cloud.firestore_v1.client import Client as _RealClient
from google.cloud.firestore_v1.transaction import transactional  # noqa: F401 (re-export)
from google.cloud.firestore_v1.types import aggregation_result as _agg_types
from google.cloud.firestore_v1.types import document as _document_types
from google.cloud.firestore_v1.types import firestore as _firestore_types
from google.cloud.firestore_v1.types import query as _query_types
from google.cloud.firestore_v1.types import write as _write_types
from google.protobuf import timestamp_pb2

__all__ = [
    "CommitInfo",
    "CommitRecord",
    "FakeFirestore",
    "ReadRecord",
    "UnmodelledRPC",
    "install",
    "transactional",
]

_UTC = timezone.utc
_EPOCH = datetime(1970, 1, 1, tzinfo=_UTC)
# Deterministic monotonic fake clock starting away from test fixture dates.
_CLOCK_START_US = int((datetime(2026, 1, 1, tzinfo=_UTC) - _EPOCH).total_seconds()) * 1_000_000
_TICK_US = 1_000

# No per-commit write cap by default; tests testing chunking pass max_writes_per_commit.
DEFAULT_MAX_WRITES_PER_COMMIT: Optional[int] = None

_Op = _query_types.StructuredQuery.FieldFilter.Operator
_Unary = _query_types.StructuredQuery.UnaryFilter.Operator
_Composite = _query_types.StructuredQuery.CompositeFilter.Operator
_Dir = _query_types.StructuredQuery.Direction

_RANGE_OPS = frozenset({
    _Op.LESS_THAN, _Op.LESS_THAN_OR_EQUAL,
    _Op.GREATER_THAN, _Op.GREATER_THAN_OR_EQUAL,
})
_INEQUALITY_OPS = _RANGE_OPS | {_Op.NOT_EQUAL, _Op.NOT_IN}
_DISJUNCTION_CAP = {_Op.IN: 30, _Op.ARRAY_CONTAINS_ANY: 30, _Op.NOT_IN: 10}

_ONE_US = timedelta(microseconds=1)


class UnmodelledRPC(NotImplementedError, AttributeError):
    """Raise NotImplementedError on call while acting as AttributeError for hasattr probes."""



@dataclass(frozen=True)
class ReadRecord:
    """Recorded read RPC with relative document paths and optional transaction id."""

    rpc: str
    paths: tuple[str, ...]
    transaction: Optional[bytes]

    @property
    def transactional(self) -> bool:
        return self.transaction is not None


@dataclass(frozen=True)
class CommitInfo:
    """Pre-commit hook payload with attempt index and (kind, relative_path) operations."""

    index: int
    transaction: Optional[bytes]
    ops: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class CommitRecord:
    index: int
    transaction: Optional[bytes]
    ops: tuple[tuple[str, str], ...]
    commit_time: datetime


@dataclass
class _StoredDoc:
    data: dict
    create_us: int
    update_us: int


@dataclass
class _TxnState:
    read_only: bool
    reads: dict[str, Optional[int]] = field(default_factory=dict)
    queries: list[tuple[str, bytes, tuple]] = field(default_factory=list)



def _us_to_pb(us: int) -> timestamp_pb2.Timestamp:
    return timestamp_pb2.Timestamp(seconds=us // 1_000_000, nanos=(us % 1_000_000) * 1_000)


def _pb_to_us(ts: timestamp_pb2.Timestamp) -> tuple[int, int]:
    # Compare (seconds, nanos) so sub-microsecond timestamps never match by rounding.
    return ts.seconds, ts.nanos


def _us_to_datetime(us: int) -> DatetimeWithNanoseconds:
    return DatetimeWithNanoseconds.from_timestamp_pb(_us_to_pb(us))


def _datetime_us(value: datetime) -> int:
    aware = value if value.tzinfo is not None else value.replace(tzinfo=_UTC)
    return (aware - _EPOCH) // _ONE_US


class _Name:
    __slots__ = ("segments",)

    def __init__(self, rel: str) -> None:
        self.segments = tuple(rel.split("/")) if rel else ()


def _sort_key(value: Any) -> tuple:
    """Return Firestore total-order sort key distinguishing bool from int."""
    if value is None:
        return (0,)
    if isinstance(value, bool):
        return (1, value)
    if isinstance(value, (int, float)):
        if isinstance(value, float) and math.isnan(value):
            return (2, 0)
        return (2, 1, value)
    if isinstance(value, datetime):
        return (3, _datetime_us(value))
    if isinstance(value, str):
        return (4, value.encode("utf-8"))
    if isinstance(value, bytes):
        return (5, value)
    if isinstance(value, _Name):
        return (6, tuple(s.encode("utf-8") for s in value.segments))
    if hasattr(value, "_document_path") and hasattr(value, "_path"):
        return (6, tuple(str(s).encode("utf-8") for s in value._path))
    if isinstance(value, GeoPoint):
        return (7, value.latitude, value.longitude)
    if isinstance(value, list):
        return (8, tuple(_sort_key(v) for v in value))
    if isinstance(value, dict):
        return (9, tuple(
            (k.encode("utf-8"), _sort_key(value[k]))
            for k in sorted(value, key=lambda s: s.encode("utf-8"))
        ))
    raise TypeError(f"fake Firestore cannot order a {type(value).__name__}")


def _cmp(a: tuple, b: tuple) -> int:
    return (a > b) - (a < b)


def _get_path(data: Any, parts: list[str]) -> tuple[bool, Any]:
    cur = data
    for part in parts:
        if not isinstance(cur, dict) or part not in cur:
            return False, None
        cur = cur[part]
    return True, cur


def _set_path(data: dict, parts: list[str], value: Any) -> None:
    cur = data
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value


def _delete_path(data: dict, parts: list[str]) -> None:
    cur = data
    for part in parts[:-1]:
        cur = cur.get(part)
        if not isinstance(cur, dict):
            return
    cur.pop(parts[-1], None)


def _project(data: dict, paths: Iterable[str]) -> dict:
    out: dict = {}
    for api_repr in paths:
        parts = _field_path.parse_field_path(api_repr)
        if parts == ["__name__"]:
            continue
        present, value = _get_path(data, parts)
        if present:
            _set_path(out, parts, copy.deepcopy(value))
    return out


def _same_fields(a: dict, b: dict) -> bool:
    """Compare encoded protobufs rather than Python dicts so bool vs int differences hold."""
    return (
        _document_types.MapValue(fields=_helpers.encode_dict(a))._pb
        == _document_types.MapValue(fields=_helpers.encode_dict(b))._pb
    )


def _reject_nested_arrays(value_pb, where: str) -> None:
    kind = value_pb.WhichOneof("value_type")
    if kind == "array_value":
        for element in value_pb.array_value.values:
            if element.WhichOneof("value_type") == "array_value":
                raise gexc.InvalidArgument(
                    f"Nested arrays are not supported: field '{where}' holds an "
                    "array that directly contains an array (Firestore rejects "
                    "this at commit)."
                )
            _reject_nested_arrays(element, where)
    elif kind == "map_value":
        for key, element in value_pb.map_value.fields.items():
            _reject_nested_arrays(element, f"{where}.{key}" if where else key)


def _check_doc_rel(rel: str, full_name: str) -> None:
    segments = rel.split("/") if rel else []
    if len(segments) < 2 or len(segments) % 2:
        raise gexc.InvalidArgument(f"Document name {full_name!r} is not a document path.")
    for seg in segments:
        if seg in ("", ".", "..") or (len(seg) >= 4 and seg.startswith("__") and seg.endswith("__")):
            raise gexc.InvalidArgument(
                f"Document name {full_name!r} has an invalid path segment {seg!r}."
            )



class _FakeServer:
    """In-memory GAPIC transport stand-in failing loudly on unmodelled RPCs."""

    _IMPLEMENTED = frozenset({
        "commit", "begin_transaction", "rollback",
        "batch_get_documents", "run_query", "run_aggregation_query",
    })

    def __init__(self, client: "FakeFirestore", max_writes_per_commit: Optional[int]) -> None:
        self._client = client
        self._prefix = client._database_string + "/documents"
        self.max_writes_per_commit = max_writes_per_commit
        self.docs: dict[str, _StoredDoc] = {}
        self.clock_us = _CLOCK_START_US
        self.reads: list[ReadRecord] = []
        self.commits: list[CommitRecord] = []
        self.commit_hooks: list[Callable[[CommitInfo], None]] = []
        self._txns: dict[bytes, _TxnState] = {}
        self._txn_seq = 0
        self._commit_attempts = 0

    def __getattr__(self, name: str):
        if name.startswith("__"):
            raise AttributeError(name)
        raise UnmodelledRPC(
            f"fake Firestore does not model the {name!r} RPC; add it to "
            "tests/_fake_firestore.py deliberately rather than stubbing it."
        )

    def tick(self) -> int:
        self.clock_us += _TICK_US
        return self.clock_us

    def rel(self, full_name: str) -> str:
        if full_name == self._prefix:
            return ""
        if not full_name.startswith(self._prefix + "/"):
            raise gexc.InvalidArgument(f"Name {full_name!r} is outside this database.")
        return full_name[len(self._prefix) + 1:]

    def full(self, rel: str) -> str:
        return f"{self._prefix}/{rel}" if rel else self._prefix

    def doc_rel(self, full_name: str) -> str:
        rel = self.rel(full_name)
        _check_doc_rel(rel, full_name)
        return rel

    def _txn(self, txn_id: Optional[bytes]) -> Optional[_TxnState]:
        if txn_id is None or txn_id == b"":
            return None
        state = self._txns.get(txn_id)
        if state is None:
            raise gexc.InvalidArgument(f"Transaction {txn_id!r} is invalid or has expired.")
        return state

    def document_pb(self, rel: str, doc: _StoredDoc, mask: Optional[Iterable[str]]):
        data = _project(doc.data, mask) if mask is not None else doc.data
        return _document_types.Document(
            name=self.full(rel),
            fields=_helpers.encode_dict(data),
            create_time=_us_to_pb(doc.create_us),
            update_time=_us_to_pb(doc.update_us),
        )

    def decode(self, fields_pb) -> dict:
        return _helpers.decode_dict(fields_pb, self._client)

    def decode_value(self, value_pb) -> Any:
        return _helpers.decode_value(value_pb, self._client)

    def begin_transaction(self, request, metadata=None, **_kwargs):
        options = request.get("options") if isinstance(request, dict) else None
        options_pb = getattr(options, "_pb", options)
        read_only = bool(options_pb is not None and options_pb.HasField("read_only"))
        self._txn_seq += 1
        txn_id = f"fake-txn-{self._txn_seq:06d}".encode("ascii")
        self._txns[txn_id] = _TxnState(read_only=read_only)
        return _firestore_types.BeginTransactionResponse(transaction=txn_id)

    def rollback(self, request, metadata=None, **_kwargs):
        # Lenient rollback so a teardown error never masks the original exception.
        self._txns.pop(request.get("transaction"), None)
        return None

    def batch_get_documents(self, request, metadata=None, **kwargs):
        self._refuse_read_time(request)
        txn_id = request.get("transaction")
        state = self._txn(txn_id)
        mask = request.get("mask")
        mask_paths = None
        if mask:
            mask_paths = list(mask.get("field_paths") if isinstance(mask, dict) else mask.field_paths)
        names = list(request["documents"])
        rels = [self.doc_rel(n) for n in names]
        read_us = self.tick()
        responses = []
        seen: set[str] = set()
        for rel in reversed(rels):
            if rel in seen:
                continue
            seen.add(rel)
            doc = self.docs.get(rel)
            if state is not None:
                state.reads.setdefault(rel, doc.update_us if doc else None)
            if doc is not None:
                responses.append(_firestore_types.BatchGetDocumentsResponse(
                    found=self.document_pb(rel, doc, mask_paths),
                    read_time=_us_to_pb(read_us),
                ))
            else:
                responses.append(_firestore_types.BatchGetDocumentsResponse(
                    missing=self.full(rel), read_time=_us_to_pb(read_us),
                ))
        self.reads.append(ReadRecord("batch_get_documents", tuple(rels), txn_id or None))
        return iter(responses)

    def run_query(self, request, metadata=None, **kwargs):
        self._refuse_read_time(request)
        txn_id = request.get("transaction")
        state = self._txn(txn_id)
        parent = self.rel(request["parent"])
        sq = request["structured_query"]._pb
        rows = self.execute(parent, sq)
        read_us = self.tick()
        self._note_query(state, parent, sq, rows)
        self.reads.append(ReadRecord("run_query", tuple(r for r, _ in rows), txn_id or None))
        mask = [f.field_path for f in sq.select.fields] if sq.HasField("select") else None
        responses = [
            _firestore_types.RunQueryResponse(
                document=self.document_pb(rel, doc, mask), read_time=_us_to_pb(read_us),
            )
            for rel, doc in rows
        ]
        if not responses:
            responses = [_firestore_types.RunQueryResponse(read_time=_us_to_pb(read_us))]
        return iter(responses)

    def run_aggregation_query(self, request, metadata=None, **kwargs):
        self._refuse_read_time(request)
        txn_id = request.get("transaction")
        state = self._txn(txn_id)
        parent = self.rel(request["parent"])
        saq = request["structured_aggregation_query"]._pb
        rows = self.execute(parent, saq.structured_query)
        read_us = self.tick()
        self._note_query(state, parent, saq.structured_query, rows)
        self.reads.append(ReadRecord("run_aggregation_query", tuple(r for r, _ in rows), txn_id or None))
        fields = {}
        for i, agg in enumerate(saq.aggregations):
            alias = agg.alias or f"field_{i + 1}"
            fields[alias] = _helpers.encode_value(self._aggregate(agg, rows))
        return iter([_firestore_types.RunAggregationQueryResponse(
            result=_agg_types.AggregationResult(aggregate_fields=fields),
            read_time=_us_to_pb(read_us),
        )])

    @staticmethod
    def _refuse_read_time(request) -> None:
        if isinstance(request, dict) and request.get("read_time") is not None:
            raise NotImplementedError("fake Firestore does not model read_time (PITR) reads")

    def _note_query(self, state, parent, sq, rows) -> None:
        if state is None:
            return
        for rel, doc in rows:
            state.reads.setdefault(rel, doc.update_us)
        state.queries.append((parent, sq.SerializeToString(), self._fingerprint(rows)))

    @staticmethod
    def _fingerprint(rows) -> tuple:
        return tuple((rel, doc.update_us) for rel, doc in rows)

    def _aggregate(self, agg, rows) -> Any:
        kind = agg.WhichOneof("operator")
        if kind == "count":
            n = len(rows)
            if agg.count.HasField("up_to"):
                n = min(n, agg.count.up_to.value)
            return n
        if kind in ("sum", "avg"):
            spec = agg.sum if kind == "sum" else agg.avg
            parts = _field_path.parse_field_path(spec.field.field_path)
            nums = []
            for _rel, doc in rows:
                present, value = _get_path(doc.data, parts)
                if present and isinstance(value, (int, float)) and not isinstance(value, bool):
                    nums.append(value)
            if kind == "sum":
                return sum(nums) if nums else 0
            return (sum(nums) / len(nums)) if nums else None
        raise NotImplementedError(f"fake Firestore does not model aggregation {kind!r}")

    def execute(self, parent: str, sq) -> list[tuple[str, _StoredDoc]]:
        if len(sq.from_) != 1:
            raise NotImplementedError("fake Firestore models single-collection queries only")
        selector = sq.from_[0]
        cid = selector.collection_id
        if selector.all_descendants:
            prefix = parent + "/" if parent else ""
            candidates = [
                (rel, doc) for rel, doc in self.docs.items()
                if rel.startswith(prefix) and rel.split("/")[-2] == cid
            ]
        else:
            coll = f"{parent}/{cid}" if parent else cid
            candidates = [
                (rel, doc) for rel, doc in self.docs.items()
                if rel.rsplit("/", 1)[0] == coll
            ]

        where = sq.where if sq.HasField("where") else None
        if where is not None:
            self._validate_filter(where)
            candidates = [(r, d) for r, d in candidates if self._match(where, r, d)]

        orders = self._orders(sq, where)
        keyed = []
        for rel, doc in candidates:
            keys = []
            ok = True
            for parts, _desc in orders:
                present, value = self._value_at(rel, doc, parts)
                if not present:
                    ok = False
                    break
                keys.append(_sort_key(value))
            if ok:
                keyed.append((keys, rel, doc))

        def _order_cmp(a, b) -> int:
            for i, (_parts, desc) in enumerate(orders):
                c = _cmp(a[0][i], b[0][i])
                if c:
                    return -c if desc else c
            return 0

        keyed.sort(key=functools.cmp_to_key(_order_cmp))

        if sq.HasField("start_at"):
            keyed = self._apply_cursor(keyed, orders, sq.start_at, start=True)
        if sq.HasField("end_at"):
            keyed = self._apply_cursor(keyed, orders, sq.end_at, start=False)
        if sq.offset:
            keyed = keyed[sq.offset:]
        if sq.HasField("limit"):
            keyed = keyed[: sq.limit.value]
        return [(rel, doc) for _k, rel, doc in keyed]

    def _orders(self, sq, where) -> list[tuple[list[str], bool]]:
        orders = [
            (_field_path.parse_field_path(o.field.field_path), o.direction == _Dir.DESCENDING)
            for o in sq.order_by
        ]
        last_desc = orders[-1][1] if orders else False
        explicit = {tuple(p) for p, _ in orders}
        implicit = sorted(
            {tuple(p) for p in self._inequality_fields(where)} - explicit
        ) if where is not None else []
        orders += [(list(p), last_desc) for p in implicit]
        if ("__name__",) not in {tuple(p) for p, _ in orders}:
            orders.append((["__name__"], last_desc))
        return orders

    def _inequality_fields(self, flt) -> list[list[str]]:
        kind = flt.WhichOneof("filter_type")
        if kind == "composite_filter":
            out = []
            for sub in flt.composite_filter.filters:
                out += self._inequality_fields(sub)
            return out
        if kind == "field_filter" and flt.field_filter.op in _INEQUALITY_OPS:
            return [_field_path.parse_field_path(flt.field_filter.field.field_path)]
        return []

    def _apply_cursor(self, keyed, orders, cursor, *, start: bool):
        values = [_sort_key(self._cursor_value(v)) for v in cursor.values]
        if len(values) > len(orders):
            raise gexc.InvalidArgument("Too many cursor values for the query's orderings.")
        before = cursor.before
        kept = []
        for item in keyed:
            c = 0
            for i, key in enumerate(values):
                c = _cmp(item[0][i], key)
                if orders[i][1]:
                    c = -c
                if c:
                    break
            if start:
                keep = c > 0 or (c == 0 and before)
            else:
                keep = c < 0 or (c == 0 and not before)
            if keep:
                kept.append(item)
        return kept

    def _cursor_value(self, value_pb):
        if value_pb.WhichOneof("value_type") == "reference_value":
            return _Name(self.rel(value_pb.reference_value))
        return self.decode_value(value_pb)

    def _value_at(self, rel: str, doc: _StoredDoc, parts: list[str]) -> tuple[bool, Any]:
        if parts == ["__name__"]:
            return True, _Name(rel)
        return _get_path(doc.data, parts)

    def _validate_filter(self, flt) -> None:
        kind = flt.WhichOneof("filter_type")
        if kind == "composite_filter":
            for sub in flt.composite_filter.filters:
                self._validate_filter(sub)
        elif kind == "field_filter":
            op = flt.field_filter.op
            if op in _DISJUNCTION_CAP:
                operand = self.decode_value(flt.field_filter.value)
                if not isinstance(operand, list) or not operand:
                    raise gexc.InvalidArgument(f"'{_Op(op).name}' requires a non-empty array.")
                if len(operand) > _DISJUNCTION_CAP[op]:
                    raise gexc.InvalidArgument(
                        f"'{_Op(op).name}' supports up to {_DISJUNCTION_CAP[op]} values."
                    )

    def _match(self, flt, rel: str, doc: _StoredDoc) -> bool:
        kind = flt.WhichOneof("filter_type")
        if kind == "composite_filter":
            subs = [self._match(s, rel, doc) for s in flt.composite_filter.filters]
            if flt.composite_filter.op == _Composite.OR:
                return any(subs)
            return all(subs)
        if kind == "unary_filter":
            uf = flt.unary_filter
            present, value = self._value_at(rel, doc, _field_path.parse_field_path(uf.field.field_path))
            if not present:
                return False
            is_nan = isinstance(value, float) and math.isnan(value)
            if uf.op == _Unary.IS_NULL:
                return value is None
            if uf.op == _Unary.IS_NOT_NULL:
                return value is not None
            if uf.op == _Unary.IS_NAN:
                return is_nan
            if uf.op == _Unary.IS_NOT_NAN:
                return value is not None and not is_nan
            raise NotImplementedError(f"unary operator {uf.op}")
        if kind == "field_filter":
            ff = flt.field_filter
            present, value = self._value_at(rel, doc, _field_path.parse_field_path(ff.field.field_path))
            if not present:
                return False
            operand = self._cursor_value(ff.value)
            vk = _sort_key(value)
            op = ff.op
            if op == _Op.EQUAL:
                return vk == _sort_key(operand)
            if op == _Op.NOT_EQUAL:
                return value is not None and vk != _sort_key(operand)
            if op in _RANGE_OPS:
                ok_ = _sort_key(operand)
                if vk[0] != ok_[0] or vk == (2, 0) or ok_ == (2, 0):
                    return False
                c = _cmp(vk, ok_)
                return {
                    _Op.LESS_THAN: c < 0, _Op.LESS_THAN_OR_EQUAL: c <= 0,
                    _Op.GREATER_THAN: c > 0, _Op.GREATER_THAN_OR_EQUAL: c >= 0,
                }[op]
            if op == _Op.ARRAY_CONTAINS:
                return isinstance(value, list) and any(_sort_key(e) == _sort_key(operand) for e in value)
            if op == _Op.IN:
                return any(vk == _sort_key(o) for o in operand)
            if op == _Op.ARRAY_CONTAINS_ANY:
                wanted = {_sort_key(o) for o in operand}
                return isinstance(value, list) and any(_sort_key(e) in wanted for e in value)
            if op == _Op.NOT_IN:
                return value is not None and all(vk != _sort_key(o) for o in operand)
            raise NotImplementedError(f"field operator {op}")
        raise NotImplementedError(f"filter type {kind!r}")

    def commit(self, request, metadata=None, **kwargs):
        txn_id = request.get("transaction") or None
        writes = [getattr(w, "_pb", w) for w in request.get("writes") or []]
        index = self._commit_attempts
        self._commit_attempts += 1
        ops = tuple((self._op_kind(w), self.rel(self._write_name(w))) for w in writes)
        info = CommitInfo(index=index, transaction=txn_id, ops=ops)
        for hook in list(self.commit_hooks):
            hook(info)

        if self.max_writes_per_commit is not None and len(writes) > self.max_writes_per_commit:
            raise gexc.InvalidArgument(
                f"maximum {self.max_writes_per_commit} writes allowed per request "
                f"(got {len(writes)})"
            )
        state = self._txn(txn_id)
        if state is not None:
            if state.read_only and writes:
                raise gexc.InvalidArgument("Cannot modify entities in a read-only transaction.")
            self._check_serializable(txn_id, state)

        for w in writes:
            self.doc_rel(self._write_name(w))
            if w.WhichOneof("operation") == "update":
                for key, value in w.update.fields.items():
                    _reject_nested_arrays(value, key)
            for t in list(w.update_transforms) + (
                list(w.transform.field_transforms) if w.WhichOneof("operation") == "transform" else []
            ):
                for operand in self._transform_operands(t):
                    _reject_nested_arrays(operand, t.field_path)

        commit_us = self.tick()
        working = dict(self.docs)
        results = [self._apply(working, w, commit_us) for w in writes]
        self.docs = working
        if txn_id is not None:
            self._txns.pop(txn_id, None)
        self.commits.append(CommitRecord(
            index=index, transaction=txn_id, ops=ops, commit_time=_us_to_datetime(commit_us),
        ))
        return _firestore_types.CommitResponse(
            write_results=results, commit_time=_us_to_pb(commit_us),
        )

    def _check_serializable(self, txn_id: bytes, state: _TxnState) -> None:
        stale = [
            rel for rel, seen in state.reads.items()
            if (self.docs[rel].update_us if rel in self.docs else None) != seen
        ]
        if not stale:
            for parent, sq_bytes, fingerprint in state.queries:
                sq = _query_types.StructuredQuery.pb()()
                sq.ParseFromString(sq_bytes)
                if self._fingerprint(self.execute(parent, sq)) != fingerprint:
                    stale.append(f"(query on {parent or '/'})")
                    break
        if stale:
            self._txns.pop(txn_id, None)
            raise gexc.Aborted(
                "Transaction aborted: data read by the transaction changed "
                f"before commit ({', '.join(sorted(stale))})."
            )

    @staticmethod
    def _write_name(w) -> str:
        op = w.WhichOneof("operation")
        if op == "update":
            return w.update.name
        if op == "delete":
            return w.delete
        if op == "transform":
            return w.transform.document
        raise NotImplementedError(f"write operation {op!r}")

    @staticmethod
    def _op_kind(w) -> str:
        op = w.WhichOneof("operation")
        if op != "update":
            return op
        pre = w.current_document.WhichOneof("condition_type") if w.HasField("current_document") else None
        if pre == "exists" and not w.current_document.exists:
            return "create"
        if w.HasField("update_mask"):
            return "update" if pre is not None else "merge"
        return "set"

    @staticmethod
    def _transform_operands(t) -> list:
        """Extract transform operand values (wrapping array transforms to catch nested arrays)."""
        kind = t.WhichOneof("transform_type")
        if kind in ("increment", "maximum", "minimum"):
            return [getattr(t, kind)]
        if kind in ("append_missing_elements", "remove_all_from_array"):
            wrapped = _document_types.Value.pb()()
            wrapped.array_value.CopyFrom(getattr(t, kind))
            return [wrapped]
        return []

    def _check_precondition(self, w, current: Optional[_StoredDoc], name: str) -> None:
        if not w.HasField("current_document"):
            return
        cd = w.current_document
        kind = cd.WhichOneof("condition_type")
        if kind == "exists":
            if cd.exists and current is None:
                raise gexc.NotFound(f"No document to update: {name}")
            if not cd.exists and current is not None:
                raise gexc.AlreadyExists(f"Document already exists: {name}")
        elif kind == "update_time":
            want = _pb_to_us(cd.update_time)
            have = _pb_to_us(_us_to_pb(current.update_us)) if current is not None else None
            if have != want:
                raise gexc.FailedPrecondition(
                    f"The document {name} does not match the required update_time "
                    "precondition (it changed, or does not exist)."
                )

    def _apply(self, working: dict, w, commit_us: int):
        op = w.WhichOneof("operation")
        name = self._write_name(w)
        rel = self.doc_rel(name)
        current = working.get(rel)
        self._check_precondition(w, current, name)
        if op == "delete":
            working.pop(rel, None)
            return _write_types.WriteResult()
        if op == "update":
            fields = self.decode(w.update.fields)
            if w.HasField("update_mask"):
                data = copy.deepcopy(current.data) if current is not None else {}
                for api_repr in w.update_mask.field_paths:
                    parts = _field_path.parse_field_path(api_repr)
                    present, value = _get_path(fields, parts)
                    if present:
                        _set_path(data, parts, copy.deepcopy(value))
                    else:
                        _delete_path(data, parts)
            else:
                data = fields
            transforms = list(w.update_transforms)
        else:
            data = copy.deepcopy(current.data) if current is not None else {}
            transforms = list(w.transform.field_transforms)
        transform_results = [
            _helpers.encode_value(self._apply_transform(data, t, commit_us)) for t in transforms
        ]
        if current is not None and _same_fields(current.data, data):
            # No-op writes keep the previous update_time per Firestore WriteResult contract.
            return _write_types.WriteResult(
                update_time=_us_to_pb(current.update_us), transform_results=transform_results,
            )
        created = current.create_us if current is not None else commit_us
        working[rel] = _StoredDoc(data=data, create_us=created, update_us=commit_us)
        return _write_types.WriteResult(
            update_time=_us_to_pb(commit_us), transform_results=transform_results,
        )

    def _apply_transform(self, data: dict, t, commit_us: int) -> Any:
        parts = _field_path.parse_field_path(t.field_path)
        present, current = _get_path(data, parts)
        kind = t.WhichOneof("transform_type")
        is_num = present and isinstance(current, (int, float)) and not isinstance(current, bool)
        if kind == "set_to_server_value":
            result: Any = _us_to_datetime(commit_us)
        elif kind == "increment":
            operand = self.decode_value(t.increment)
            result = current + operand if is_num else operand
        elif kind == "maximum":
            operand = self.decode_value(t.maximum)
            result = max(current, operand) if is_num else operand
        elif kind == "minimum":
            operand = self.decode_value(t.minimum)
            result = min(current, operand) if is_num else operand
        elif kind == "append_missing_elements":
            result = list(current) if present and isinstance(current, list) else []
            keys = [_sort_key(v) for v in result]
            for element in t.append_missing_elements.values:
                value = self.decode_value(element)
                if _sort_key(value) not in keys:
                    result.append(value)
                    keys.append(_sort_key(value))
        elif kind == "remove_all_from_array":
            doomed = {_sort_key(self.decode_value(e)) for e in t.remove_all_from_array.values}
            base = current if present and isinstance(current, list) else []
            result = [v for v in base if _sort_key(v) not in doomed]
        else:
            raise NotImplementedError(f"field transform {kind!r}")
        _set_path(data, parts, result)
        return result

    def normalize(self, data: dict, where: str) -> dict:
        """Round-trip data through the real Firestore codec and reject nested arrays."""
        if not isinstance(data, dict):
            raise TypeError(f"a document must be a dict, not {type(data).__name__}")
        encoded = _helpers.encode_dict(data)
        for key, value in encoded.items():
            _reject_nested_arrays(getattr(value, "_pb", value), key)
        return _helpers.decode_dict(
            {k: getattr(v, "_pb", v) for k, v in encoded.items()}, self._client
        )

    def direct_write(self, rel: str, data: dict) -> None:
        _check_doc_rel(rel, rel)
        normalized = self.normalize(data, rel)
        now = self.tick()
        current = self.docs.get(rel)
        if current is not None and _same_fields(current.data, normalized):
            return
        created = current.create_us if current is not None else now
        self.docs[rel] = _StoredDoc(data=normalized, create_us=created, update_us=now)

    def direct_delete(self, rel: str) -> None:
        _check_doc_rel(rel, rel)
        self.tick()
        self.docs.pop(rel, None)



def _clean_rel(path: str) -> str:
    return str(path).strip("/")


class FakeFirestore(_RealClient):
    """Real firestore.Client subclass backed by _FakeServer; patch onto module.db via install()."""

    def __init__(
        self,
        project: str = "fake-project",
        *,
        max_writes_per_commit: Optional[int] = DEFAULT_MAX_WRITES_PER_COMMIT,
    ) -> None:
        super().__init__(project=project, credentials=AnonymousCredentials())
        self._fake_server = _FakeServer(self, max_writes_per_commit)
        self._firestore_api_internal = self._fake_server

    def seed(self, path: str, data: dict) -> None:
        """Seed normalized data at path directly without logging an RPC."""
        self._fake_server.direct_write(_clean_rel(path), data)

    def seed_collection(self, collection_path: str, docs: dict[str, dict]) -> None:
        base = _clean_rel(collection_path)
        for doc_id, data in docs.items():
            self.seed(f"{base}/{doc_id}", data)

    def external_write(self, path: str, data: dict) -> None:
        """Write data outside transactions; advances update_time only when stored values change."""
        self._fake_server.direct_write(_clean_rel(path), data)

    def external_delete(self, path: str) -> None:
        self._fake_server.direct_delete(_clean_rel(path))

    def peek(self, path: str) -> Optional[dict]:
        doc = self._fake_server.docs.get(_clean_rel(path))
        return copy.deepcopy(doc.data) if doc is not None else None

    def peek_collection(self, collection_path: str) -> dict[str, dict]:
        base = _clean_rel(collection_path)
        out = {}
        for rel, doc in self._fake_server.docs.items():
            parent, _, doc_id = rel.rpartition("/")
            if parent == base:
                out[doc_id] = copy.deepcopy(doc.data)
        return dict(sorted(out.items()))

    def stored_update_time(self, path: str) -> Optional[datetime]:
        doc = self._fake_server.docs.get(_clean_rel(path))
        return _us_to_datetime(doc.update_us) if doc is not None else None

    @property
    def reads(self) -> list[ReadRecord]:
        return self._fake_server.reads

    @property
    def commits(self) -> list[CommitRecord]:
        return self._fake_server.commits

    @property
    def max_writes_per_commit(self) -> Optional[int]:
        return self._fake_server.max_writes_per_commit

    def reads_outside_transactions(self) -> list[ReadRecord]:
        return [r for r in self.reads if not r.transactional]

    def reset_logs(self) -> None:
        self._fake_server.reads.clear()
        self._fake_server.commits.clear()

    def add_commit_hook(self, hook: Callable[[CommitInfo], None]) -> Callable[[], None]:
        """Register a pre-commit hook(CommitInfo) and return a remover callback."""
        self._fake_server.commit_hooks.append(hook)

        def _remove() -> None:
            if hook in self._fake_server.commit_hooks:
                self._fake_server.commit_hooks.remove(hook)

        return _remove


def install(monkeypatch, *modules, fake: Optional[FakeFirestore] = None) -> FakeFirestore:
    """Monkeypatch module.db on each given module to a shared FakeFirestore."""
    fake = fake if fake is not None else FakeFirestore()
    for module in modules:
        monkeypatch.setattr(module, "db", fake)
    return fake
