"""Shared MCP write protocol: atomic idempotency claims, commit tracking, and capability-safe replay.

Every write tool runs via :func:`run_write`:
1. Claim: ``idempotency_key`` claims ``mcp_idempotency/{sha256(tool ":" key)}`` (keyed exception to Rule 6) via ``create()`` as ``pending`` before executing, then finalizes ``committed`` or ``partial``. Expiry (``expire_at``) is enforced in code (Firestore TTL is lagging GC only).
2. Commit point: tracked structurally via ``provenance.writing_via`` + ``note_commit``; post-commit exceptions finalize ``partial`` and raise :class:`CommittedWriteError` so callers never retry blindly. Pre-commit failures release under ``optional`` and keep ``pending`` under ``required`` (or ``keep_claim=True``).
3. Policies & hooks: policy comes from ``mcp.tools.idempotency_policy`` (``required`` fails closed on store outage; ``optional`` fails open). Persistence hooks strip/rehydrate capabilities (:func:`capability_in`); ``NO_REPLAY_KEY`` releases claims for naturally idempotent repair tools.
"""

import copy
import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, NamedTuple, Optional

from google.api_core import exceptions as gexc

from models import db, provenance
from mcp.tools import (
    IDEMPOTENCY_REQUIRED,
    TOOLS,
    WRITE_TOOLS,
    CommittedWriteError,
    ToolArgumentError,
    idempotency_policy,
    loggable_id,
)
from utils.logging_setup import log_mcp_event, log_unexpected

__all__ = [
    "COLLECTION",
    "CommittedWriteError",
    "IDEMPOTENCY_TTL",
    "IN_FLIGHT_WINDOW",
    "NO_REPLAY_KEY",
    "PLATFORM_REQUEST_DEADLINE",
    "PersistenceHooks",
    "args_fingerprint",
    "capability_in",
    "is_capability_key",
    "persistence_hooks",
    "persistence_tools",
    "register_persistence_hooks",
    "run_write",
]

COLLECTION = "mcp_idempotency"
IDEMPOTENCY_TTL = timedelta(hours=24)

# App Engine Standard auto-scaling request deadline (bounds gthread workers cleanly).
PLATFORM_REQUEST_DEADLINE = timedelta(minutes=10)
# Margin for clock skew between claiming and reading instances.
_CLOCK_SKEW_MARGIN = timedelta(seconds=30)
IN_FLIGHT_WINDOW = PLATFORM_REQUEST_DEADLINE + _CLOCK_SKEW_MARGIN

STATUS_PENDING = "pending"
STATUS_COMMITTED = "committed"
STATUS_PARTIAL = "partial"

# Opt-out marker popped before returning so naturally idempotent repair calls never replay.
NO_REPLAY_KEY = "_no_replay"

_CLAIM_ATTEMPTS = 3
# Partial records cap recorded commit IDs (bulk tools commit <= 50 rows).
_MAX_RECORDED_COMMITS = 100

# Protocol args excluded from fingerprints; dry_run stays excluded to keep existing hashes stable.
_PROTOCOL_ARGS = ("idempotency_key", "dry_run")


class MalformedEntry(Exception):
    """Uninterpretable idempotency document (non-dict snapshot, unknown status, or missing result)."""


class ClaimContention(Exception):
    """Same-key claim changed under every attempt (never fails open)."""


@dataclass(frozen=True)
class _Claim:
    """Pending entry created by this call (``update_time`` guards release/finalize preconditions)."""

    ref: Any
    claim_id: str
    update_time: Any


class _Replay(NamedTuple):
    result: dict


class CapabilityInResult(Exception):
    """Attempted to store a capability URL or storage path (never logs value)."""




@dataclass(frozen=True)
class PersistenceHooks:
    """Tool ``persist``/``rehydrate`` hook pair for stripping/rebuilding capabilities."""

    persist: Callable[[dict], dict]
    rehydrate: Callable[[dict], dict]


_PERSISTENCE_HOOKS: dict[str, PersistenceHooks] = {}

# Capability key names checked before persisting any stored replay payload.
_CAPABILITY_KEYS = frozenset({"signed_url", "upload_url", "download_url",
                              "storage_path"})
# Query parameters identifying V4/V2 signed URLs and resumable upload sessions.
_CAPABILITY_MARKERS = ("x-goog-signature", "x-goog-credential",
                       "googleaccessid=", "upload_id=")


def register_persistence_hooks(
    tool: str,
    *,
    persist: Callable[[dict], dict],
    rehydrate: Callable[[dict], dict],
) -> None:
    """Register ``persist``/``rehydrate`` hooks for a write tool (re-registering a different pair raises)."""
    if tool not in TOOLS:
        raise KeyError(tool)
    if tool not in WRITE_TOOLS:
        raise ValueError(f"{tool} is not a write tool")
    if not callable(persist) or not callable(rehydrate):
        raise TypeError("persist and rehydrate must both be callables")
    hooks = PersistenceHooks(persist=persist, rehydrate=rehydrate)
    existing = _PERSISTENCE_HOOKS.get(tool)
    if existing is not None and existing != hooks:
        raise ValueError(f"{tool} already has persistence hooks")
    _PERSISTENCE_HOOKS[tool] = hooks


def persistence_hooks(tool: str) -> Optional[PersistenceHooks]:
    """The hooks *tool* declared, or ``None`` (store and replay verbatim)."""
    return _PERSISTENCE_HOOKS.get(tool)


def persistence_tools() -> frozenset[str]:
    """Every tool that declared persistence hooks."""
    return frozenset(_PERSISTENCE_HOOKS)


def is_capability_key(key: object) -> bool:
    """True when *key* matches a capability-bearing field name (case-insensitive)."""
    if not isinstance(key, str):
        return False
    key = key.lower()
    return key in _CAPABILITY_KEYS or key == "url" or key.endswith("_url")


def capability_in(value: object) -> bool:
    """True when *value* recursively contains a capability key or signed-URL/session marker."""
    stack = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for key, sub in node.items():
                if is_capability_key(key):
                    return True
                stack.append(sub)
        elif isinstance(node, (list, tuple)):
            stack.extend(node)
        elif isinstance(node, str):
            lowered = node.lower()
            if any(marker in lowered for marker in _CAPABILITY_MARKERS):
                return True
    return False


def _storable(tool: str, payload: dict, claimed: bool) -> Optional[dict]:
    """Return a deep-copied, capability-free payload for storage, or None (leaving any claim pending)."""
    op = "finalize" if claimed else "record"
    hooks = _PERSISTENCE_HOOKS.get(tool)
    try:
        stored = hooks.persist(copy.deepcopy(payload)) if hooks else payload
        if not isinstance(stored, dict):
            raise TypeError("persist must return a dict")
    except Exception as exc:
        _store_failure(tool, op, exc)
        return None
    if capability_in(stored):
        _store_failure(tool, op, CapabilityInResult())
        return None
    return stored


def _rehydrated(tool: str, stored: dict) -> dict:
    """Return replay payload (via ``rehydrate`` hook when registered; may raise ToolArgumentError)."""
    hooks = _PERSISTENCE_HOOKS.get(tool)
    if hooks is None:
        return stored
    result = hooks.rehydrate(dict(stored))
    if not isinstance(result, dict):
        raise TypeError("rehydrate must return a dict")
    return result


def _doc_id(tool: str, key: str) -> str:
    return hashlib.sha256(f"{tool}:{key}".encode("utf-8")).hexdigest()


def args_fingerprint(args: dict) -> str:
    """Canonical hash of the write's OWN arguments."""
    payload = {
        k: v for k, v in sorted(args.items()) if k not in _PROTOCOL_ARGS
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True,
                   default=str).encode("utf-8")
    ).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _store_failure(tool: str, op: str, exc: BaseException) -> None:
    """Log store failure by exception class name only (never ``str(exc)``, which may hold client data)."""
    log_mcp_event(
        "mcp_idempotency_store_failure",
        "failure",
        tool=tool,
        op=op,
        error_type=type(exc).__name__,
    )


def _unavailable(tool: str, op: str, exc: BaseException, policy: str) -> None:
    """Log claim failure; fail open (return None) under ``optional``, raise under ``required``."""
    _store_failure(tool, op, exc)
    if policy == IDEMPOTENCY_REQUIRED:
        raise ToolArgumentError(
            "Le registre d'idempotence est illisible pour le moment : rien "
            "n'a été écrit. Réessayez dans un instant avec la MÊME "
            "idempotency_key.",
            reason="idempotency_store_unavailable",
        )
    return None


def _snapshot_dict(snap: Any) -> Optional[dict]:
    """Return stored dict or None; raise MalformedEntry if an existing snapshot is not a dict."""
    if not snap.exists:
        return None
    data = snap.to_dict()
    if not isinstance(data, dict):
        raise MalformedEntry()
    return data


def _expired(data: dict, now: datetime) -> bool:
    """True when ``expire_at`` is a datetime strictly in the past (missing values never expire here)."""
    expire_at = data.get("expire_at")
    if not isinstance(expire_at, datetime):
        return False
    if expire_at.tzinfo is None:
        expire_at = expire_at.replace(tzinfo=timezone.utc)
    return expire_at < now


def _age(data: dict, snap: Any, now: datetime) -> Optional[timedelta]:
    """How long ago the pending claim was made, or None if unknowable."""
    claimed_at = data.get("claimed_at") or getattr(snap, "create_time", None)
    if not isinstance(claimed_at, datetime):
        return None
    if claimed_at.tzinfo is None:
        claimed_at = claimed_at.replace(tzinfo=timezone.utc)
    return now - claimed_at


def _in_flight_refusal(remaining: timedelta) -> ToolArgumentError:
    """Refuse with same-key wait instruction for active or unfinalized pending claims."""
    minutes = max(1, -(-int(remaining.total_seconds()) // 60))
    return ToolArgumentError(
        "Un appel avec cette idempotency_key est encore en cours, ou vient "
        "de se terminer sans que son résultat ait pu être enregistré — "
        "attendez puis réessayez avec la MÊME clé : si son résultat a été "
        "enregistré, vous l'obtiendrez, sans double écriture. Ne changez pas "
        "de clé : un appel encore en cours peut écrire. (Au-delà d'environ "
        f"{minutes} min, il sera tenu pour interrompu.)",
        reason="idempotency_in_flight",
    )


def _refuse_pending(data: dict, snap: Any, now: datetime) -> None:
    age = _age(data, snap, now)
    # Treat unknowable age as in-flight so retries wait rather than duplicating writes.
    if age is None or age < IN_FLIGHT_WINDOW:
        raise _in_flight_refusal(IN_FLIGHT_WINDOW - (age or timedelta(0)))
    # Past IN_FLIGHT_WINDOW the prior call exceeded the platform deadline, so re-reading is safe.
    raise ToolArgumentError(
        "Un appel avec cette idempotency_key a été interrompu — il ne peut "
        "plus être en cours, mais l'écriture a peut-être eu lieu : relisez "
        "avant de réessayer (nouvelle clé seulement si rien n'a été écrit).",
        reason="idempotency_interrupted",
    )


def _stored_partial(tool: str, data: dict) -> CommittedWriteError:
    return CommittedWriteError(
        tool,
        loggable_id(data.get("entity_id")),
        loggable_id(data.get("dossier_id")),
        collection=str(data.get("collection") or ""),
        rows=int(data.get("rows") or 0),
        replay=True,
    )


def _decide(tool: str, data: dict, snap: Any, fingerprint: str,
            policy: str, now: datetime) -> Optional[_Replay]:
    """Handle an existing unexpired entry: replay, refuse conflict/in-flight, or fail open on malformed optional entry."""
    if data.get("args_fingerprint") != fingerprint:
        raise ToolArgumentError(
            "Cette idempotency_key a déjà servi à un appel dont les "
            "arguments diffèrent. Une clé identifie UNE écriture "
            "précise — générez une clé nouvelle pour une écriture "
            "nouvelle.",
            reason="idempotency_conflict",
        )
    status = data.get("status")
    if status is None or status == STATUS_COMMITTED:
        result = data.get("result")
        if isinstance(result, dict):
            return _Replay(dict(result))
        return _unavailable(tool, "lookup", MalformedEntry(), policy)
    if status == STATUS_PARTIAL:
        raise _stored_partial(tool, data)
    if status == STATUS_PENDING:
        _refuse_pending(data, snap, now)
    return _unavailable(tool, "lookup", MalformedEntry(), policy)


def _claim(tool: str, key: str, fingerprint: str,
           policy: str) -> "Optional[_Claim | _Replay]":
    """Atomically claim *key*, return an existing replay, fail open (``optional``), or raise."""
    try:
        ref = db.collection(COLLECTION).document(_doc_id(tool, key))
    except Exception as exc:
        return _unavailable(tool, "lookup", exc, policy)

    for _attempt in range(_CLAIM_ATTEMPTS):
        now = _now()
        try:
            snap = ref.get()
            data = _snapshot_dict(snap)
        except Exception as exc:
            return _unavailable(tool, "lookup", exc, policy)

        if data is not None:
            if not _expired(data, now):
                return _decide(tool, data, snap, fingerprint, policy, now)
            # Expired entry not yet GC'd by TTL; delete under precondition before claiming.
            try:
                ref.delete(option=db.write_option(
                    last_update_time=snap.update_time))
            except (gexc.FailedPrecondition, gexc.NotFound):
                continue
            except Exception as exc:
                return _unavailable(tool, "claim", exc, policy)

        claim_id = str(uuid.uuid4())
        try:
            written = ref.create({
                "tool": tool,
                "args_fingerprint": fingerprint,
                "status": STATUS_PENDING,
                "claim_id": claim_id,
                "claimed_at": now,
                "created_at": now,
                "expire_at": now + IDEMPOTENCY_TTL,
            })
        except gexc.Conflict:
            continue
        except Exception as exc:
            return _unavailable(tool, "claim", exc, policy)
        return _Claim(ref=ref, claim_id=claim_id,
                      update_time=written.update_time)

    # Exhausted contention retries: fail closed under both policies to prevent concurrent duplicates.
    _store_failure(tool, "claim", ClaimContention())
    raise _in_flight_refusal(IN_FLIGHT_WINDOW)


def _entry_ref(tool: str, key: str) -> Any:
    return db.collection(COLLECTION).document(_doc_id(tool, key))


def _finalize(tool: str, key: str, fingerprint: str,
              claim: Optional[_Claim], payload: dict) -> None:
    """Persist committed result under claim precondition (or ``create()`` if unclaimed). Best-effort."""
    now = _now()
    if claim is not None:
        try:
            claim.ref.update(
                {"status": STATUS_COMMITTED, "result": payload,
                 "committed_at": now},
                option=db.write_option(last_update_time=claim.update_time),
            )
        except Exception as exc:
            _store_failure(tool, "finalize", exc)
        return
    try:
        _entry_ref(tool, key).create({
            "tool": tool,
            "args_fingerprint": fingerprint,
            "status": STATUS_COMMITTED,
            "claim_id": str(uuid.uuid4()),
            "claimed_at": now,
            "created_at": now,
            "committed_at": now,
            "expire_at": now + IDEMPOTENCY_TTL,
            "result": payload,
        })
    except Exception as exc:
        _store_failure(tool, "record", exc)


def _release(tool: str, claim: Optional[_Claim]) -> None:
    """Delete this call's pending claim under its ``create()`` update_time precondition."""
    if claim is None:
        return
    try:
        claim.ref.delete(
            option=db.write_option(last_update_time=claim.update_time))
    except Exception as exc:
        _store_failure(tool, "release", exc)


def _distinct(commits: tuple) -> list[tuple[str, str]]:
    seen: set = set()
    out = []
    for commit in commits:
        if commit not in seen:
            seen.add(commit)
            out.append(commit)
    return out


def _committed_error(tool: str, args: dict,
                     commits: list[tuple[str, str]]) -> CommittedWriteError:
    """Build :class:`CommittedWriteError` naming the primary committed entity and id-shaped dossier."""
    collection, entity_id = commits[0]
    dossier_id = next(
        (i for c, i in commits if c == "dossiers"), None
    ) or args.get("dossier_id")
    return CommittedWriteError(
        tool,
        loggable_id(entity_id),
        loggable_id(dossier_id),
        collection=collection,
        rows=len(commits),
    )


def _record_partial(tool: str, key: str, fingerprint: str,
                    claim: Optional[_Claim], error: CommittedWriteError,
                    commits: list[tuple[str, str]]) -> None:
    """Mark idempotency entry ``partial`` so same-key retries re-raise rather than re-executing."""
    if not key:
        return
    now = _now()
    fields = {
        "status": STATUS_PARTIAL,
        "partial_at": now,
        "entity_id": error.entity_id or "",
        "dossier_id": error.dossier_id or "",
        "collection": error.collection,
        "rows": error.rows,
        # Store as list of maps (Firestore rejects nested arrays).
        "commits": [
            {"collection": c, "id": loggable_id(i) or ""}
            for c, i in commits[:_MAX_RECORDED_COMMITS]
        ],
    }
    try:
        if claim is not None:
            claim.ref.update(
                fields,
                option=db.write_option(last_update_time=claim.update_time),
            )
        else:
            _entry_ref(tool, key).create({
                "tool": tool,
                "args_fingerprint": fingerprint,
                "claim_id": str(uuid.uuid4()),
                "claimed_at": now,
                "created_at": now,
                "expire_at": now + IDEMPOTENCY_TTL,
                **fields,
            })
    except Exception as exc:
        _store_failure(tool, "record_partial", exc)


def run_write(tool: str, args: dict, execute: Callable[[], dict]) -> dict:
    """Execute a write tool under atomic idempotency claims and structural commit tracking.

    *execute()* must validate before mutating and raise ``ToolArgumentError`` on refusal.
    """
    policy = idempotency_policy(tool)
    key = str(args.get("idempotency_key") or "").strip()
    if not key and policy == IDEMPOTENCY_REQUIRED:
        raise ToolArgumentError(
            "Cet outil exige une `idempotency_key` : choisissez une chaîne "
            "stable qui identifie CETTE écriture, et réutilisez-la telle "
            "quelle si vous devez réessayer.",
            reason="idempotency_required",
        )
    fingerprint = args_fingerprint(args) if key else ""

    claim: Optional[_Claim] = None
    if key:
        outcome = _claim(tool, key, fingerprint, policy)
        if isinstance(outcome, _Replay):
            # Rehydrate before setting idempotent_replay so the hook sees stored data unchanged.
            replayed = _rehydrated(tool, outcome.result)
            replayed["idempotent_replay"] = True
            return replayed
        claim = outcome

    # Provenance block stamps writes and captures structural commits (read before context exits).
    with provenance.writing_via("mcp", tool=tool):
        try:
            payload = execute()
        except Exception as exc:
            commits = _distinct(provenance.committed_writes())
            if commits:
                refusal = isinstance(exc, ToolArgumentError)
                # Omit traceback on post-commit ToolArgumentError to keep user content out of logs.
                log_unexpected(
                    "mcp write failed after its commit point",
                    exc_info=not refusal,
                    tool=tool,
                    commits=len(commits),
                    error_type=type(exc).__name__,
                )
                error = _committed_error(tool, args, commits)
                _record_partial(tool, key, fingerprint, claim, error, commits)
                raise error from exc
            if isinstance(exc, ToolArgumentError) and exc.keep_claim:
                # Uncertain outcome: keep claim pending so retries are blocked.
                raise
            if isinstance(exc, ToolArgumentError) or policy != IDEMPOTENCY_REQUIRED:
                _release(tool, claim)
            raise

    # Opt-out results pop NO_REPLAY_KEY and release the claim so retries re-execute cleanly.
    no_replay = bool(payload.pop(NO_REPLAY_KEY, False))
    payload["idempotent_replay"] = False
    if key and no_replay:
        _release(tool, claim)
    elif key:
        stored = _storable(tool, payload, claim is not None)
        if stored is not None:
            _finalize(tool, key, fingerprint, claim, stored)
    return payload
