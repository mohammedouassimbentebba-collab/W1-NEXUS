"""Persistent append-only SessionStore for the W1-CIP reference runtime.

The normative source of truth is an immutable sequence of ProtocolEnvelope
records stored in SQLite.  Projection tables are rebuildable caches; they are
updated in the same transaction as each accepted envelope.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

from .native_accelerator import compute_state_hash
from .validation import (
    PROTOCOL_EVENT_PAYLOAD_SCHEMA,
    ApprovalState,
    ProtocolEventState,
    ProtocolEventTargetState,
    ProtocolReplayState,
    RoleAssignmentAuthorityState,
    SessionValidationState,
    VersionedEntityRepositoryState,
    _entity_ref_key,
    _parse_datetime,
    replay_protocol_log,
    validate_envelope_approval_authority,
    validate_envelope_role_assignment_authority,
    validate_protocol_envelope_semantics,
    validate_protocol_envelope_session_semantics,
    validate_protocol_event_against_authority_and_state,
    validate_versioned_entity_repository_semantics,
)

GENESIS_HASH = "0" * 64
GENESIS_STATE_HASH = "genesis:" + "0" * 64
STORE_SCHEMA_VERSION = 1
DEFAULT_CHECKPOINT_INTERVAL = 50

EntityVersionKey = tuple[str, str, int]
EntityKey = tuple[str, str]
ReplayValidator = Callable[[list[dict[str, Any]]], tuple[ProtocolReplayState, list[str]]]


def canonical_json(value: Any) -> str:
    """Return the deterministic JSON representation used by the hash chain."""

    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def chained_event_hash(previous_hash: str, envelope: dict[str, Any]) -> str:
    """Hash one canonical envelope together with the previous chain value."""

    try:
        previous = bytes.fromhex(previous_hash)
    except ValueError as exc:  # pragma: no cover - defensive guard
        raise ValueError("previous_hash must be lowercase hexadecimal") from exc
    payload = previous + b"\n" + canonical_json(envelope).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def state_chain_hash(previous_state_hash: str, envelope: dict[str, Any]) -> str:
    """Compute chained cryptographic state hash (`blake3:...` via native core, or `sha256:...` fallback)."""
    payload = (previous_state_hash + "\n" + canonical_json(envelope)).encode("utf-8")
    return compute_state_hash(payload)


class SessionStoreError(RuntimeError):
    """Base class for stable SessionStore failures."""

    code = "session_store_error"

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or self.code)


class SessionNotFoundError(SessionStoreError):
    code = "session_not_found"


class SequenceConflictError(SessionStoreError):
    code = "session_sequence_conflict"


class DuplicateMessageConflictError(SessionStoreError):
    code = "session_message_id_conflict"


class StoreIntegrityError(SessionStoreError):
    code = "session_store_integrity_error"

    def __init__(self, errors: Iterable[str]) -> None:
        self.errors = tuple(dict.fromkeys(errors))
        super().__init__(", ".join(self.errors) or self.code)


class StoreValidationError(SessionStoreError):
    code = "session_event_rejected"

    def __init__(self, errors: Iterable[str]) -> None:
        self.errors = tuple(dict.fromkeys(errors))
        super().__init__(", ".join(self.errors) or self.code)


@dataclass(frozen=True)
class AppendResult:
    session_id: str
    sequence: int
    message_id: str
    event_hash: str
    envelope: dict[str, Any]
    already_present: bool = False
    state_hash: str = ""


@dataclass
class _ProjectionDelta:
    """O(1) single-event state mutation descriptor produced by incremental validation."""

    session_id: str
    next_sequence: int
    message_id: str
    recorded_at: str | None
    bootstrap_completed_now: bool = False
    bootstrap_id: str | None = None
    consumed_approval_key: EntityVersionKey | None = None
    entity_key: EntityVersionKey | None = None
    entity_record: dict[str, Any] | None = None
    protocol_event_key: EntityVersionKey | None = None
    protocol_event_record: dict[str, Any] | None = None
    compensated_target_key: EntityVersionKey | None = None
    prev_state_hash: str = GENESIS_STATE_HASH
    next_state_hash: str = GENESIS_STATE_HASH


@dataclass
class _IncrementalSessionState:
    """Mutable O(1) incremental mirror of `replay_protocol_log` state for one session."""

    session_id: str | None = None
    last_sequence: int = 0
    last_recorded_at: str | None = None
    state_hash: str = GENESIS_STATE_HASH
    message_ids: set[str] = field(default_factory=set)
    records: dict[EntityVersionKey, dict[str, Any]] = field(default_factory=dict)
    latest_versions: dict[EntityKey, int] = field(default_factory=dict)
    role_records: dict[EntityVersionKey, dict[str, Any]] = field(default_factory=dict)
    role_latest: dict[EntityKey, int] = field(default_factory=dict)
    approval_records: dict[EntityVersionKey, dict[str, Any]] = field(default_factory=dict)
    approval_latest: dict[EntityKey, int] = field(default_factory=dict)
    active_events: dict[EntityVersionKey, dict[str, Any]] = field(default_factory=dict)
    compensated: set[EntityVersionKey] = field(default_factory=set)
    consumed_approvals: set[EntityVersionKey] = field(default_factory=set)
    bootstrap_completed: bool = False
    used_bootstrap_ids: set[str] = field(default_factory=set)

    def apply_delta(self, delta: _ProjectionDelta) -> None:
        if self.session_id is None:
            self.session_id = delta.session_id
        self.last_sequence = delta.next_sequence
        if delta.recorded_at is not None:
            self.last_recorded_at = delta.recorded_at
        self.state_hash = delta.next_state_hash
        self.message_ids.add(delta.message_id)
        if delta.bootstrap_completed_now:
            self.bootstrap_completed = True
            if delta.bootstrap_id is not None:
                self.used_bootstrap_ids.add(delta.bootstrap_id)
        if delta.consumed_approval_key is not None:
            self.consumed_approvals.add(delta.consumed_approval_key)
        if delta.compensated_target_key is not None:
            self.compensated.add(delta.compensated_target_key)
        if delta.protocol_event_key is not None and delta.protocol_event_record is not None:
            self.active_events[delta.protocol_event_key] = delta.protocol_event_record
        if delta.entity_key is not None and delta.entity_record is not None:
            key = delta.entity_key
            rec = delta.entity_record
            self.records[key] = rec
            self.latest_versions[(key[0], key[1])] = key[2]
            if key[0] == "role_assignment":
                self.role_records[key] = rec
                self.role_latest[(key[0], key[1])] = key[2]
            elif key[0] == "approval":
                self.approval_records[key] = rec
                self.approval_latest[(key[0], key[1])] = key[2]

    def to_checkpoint_json(self) -> str:
        return canonical_json({
            "session_id": self.session_id,
            "last_sequence": self.last_sequence,
            "last_recorded_at": self.last_recorded_at,
            "state_hash": self.state_hash,
            "message_ids": sorted(self.message_ids),
            "records": [[k[0], k[1], k[2], v] for k, v in sorted(self.records.items())],
            "latest_versions": [[k[0], k[1], v] for k, v in sorted(self.latest_versions.items())],
            "active_events": [[k[0], k[1], k[2], v] for k, v in sorted(self.active_events.items())],
            "compensated": [[k[0], k[1], k[2]] for k in sorted(self.compensated)],
            "consumed_approvals": [[k[0], k[1], k[2]] for k in sorted(self.consumed_approvals)],
            "bootstrap_completed": self.bootstrap_completed,
            "used_bootstrap_ids": sorted(self.used_bootstrap_ids),
        })

    @classmethod
    def from_checkpoint_json(cls, raw_json: str) -> "_IncrementalSessionState":
        data = json.loads(raw_json)
        state = cls(
            session_id=data.get("session_id"),
            last_sequence=int(data.get("last_sequence", 0)),
            last_recorded_at=data.get("last_recorded_at"),
            state_hash=str(data.get("state_hash", GENESIS_STATE_HASH)),
            message_ids=set(data.get("message_ids", ())),
            bootstrap_completed=bool(data.get("bootstrap_completed", False)),
            used_bootstrap_ids=set(data.get("used_bootstrap_ids", ())),
        )
        for etype, eid, ever, rec in data.get("records", ()):
            key: EntityVersionKey = (etype, eid, int(ever))
            state.records[key] = rec
            if etype == "role_assignment":
                state.role_records[key] = rec
            elif etype == "approval":
                state.approval_records[key] = rec
        for etype, eid, ever in data.get("latest_versions", ()):
            ekey: EntityKey = (etype, eid)
            state.latest_versions[ekey] = int(ever)
            if etype == "role_assignment":
                state.role_latest[ekey] = int(ever)
            elif etype == "approval":
                state.approval_latest[ekey] = int(ever)
        for etype, eid, ever, rec in data.get("active_events", ()):
            state.active_events[(etype, eid, int(ever))] = rec
        for etype, eid, ever in data.get("compensated", ()):
            state.compensated.add((etype, eid, int(ever)))
        for etype, eid, ever in data.get("consumed_approvals", ()):
            state.consumed_approvals.add((etype, eid, int(ever)))
        return state

    def to_replay_state(self) -> ProtocolReplayState:
        return ProtocolReplayState(
            session_id=self.session_id,
            last_sequence=self.last_sequence,
            last_recorded_at=self.last_recorded_at,
            message_ids=frozenset(self.message_ids),
            records=dict(self.records),
            latest_versions=dict(self.latest_versions),
            active_protocol_events={
                k: v for k, v in self.active_events.items() if k not in self.compensated
            },
            compensated_protocol_events=frozenset(self.compensated),
            consumed_approvals=frozenset(self.consumed_approvals),
        )


def _validate_and_plan_incremental_delta(
    state: _IncrementalSessionState,
    envelope: dict[str, Any],
    *,
    trusted_recorders: frozenset[tuple[str, str]],
) -> tuple[_ProjectionDelta, list[str]]:
    """O(1) single-envelope validation & delta planner matching `replay_protocol_log`."""

    errors: list[str] = []
    expected_sequence = state.last_sequence + 1
    message_id = envelope.get("message_id")
    current_session = envelope.get("session_id")
    if state.session_id is not None and current_session != state.session_id:
        errors.append("protocol_log_session_mismatch")

    if envelope.get("kind") != "event":
        errors.append("protocol_log_command_not_replayable")
        return (
            _ProjectionDelta(
                session_id=str(current_session or ""),
                next_sequence=expected_sequence,
                message_id=str(message_id or ""),
                recorded_at=None,
            ),
            errors,
        )

    if envelope.get("sequence") != expected_sequence:
        errors.append("protocol_log_sequence_gap")
    if not isinstance(message_id, str) or message_id in state.message_ids:
        errors.append("protocol_log_message_id_duplicate")
    causation_id = envelope.get("causation_id")
    if causation_id is not None and causation_id not in state.message_ids:
        errors.append("protocol_log_causation_not_prior")
    for related in envelope.get("related_events", []):
        if related not in state.message_ids:
            errors.append("protocol_log_related_event_not_prior")

    recorded_at = envelope.get("recorded_at")
    if isinstance(recorded_at, str) and isinstance(state.last_recorded_at, str):
        if _parse_datetime(recorded_at) < _parse_datetime(state.last_recorded_at):
            errors.append("protocol_log_recorded_time_regressed")

    errors.extend(validate_protocol_envelope_semantics(envelope))
    session_state = SessionValidationState(
        event_count=expected_sequence - 1,
        bootstrap_completed=state.bootstrap_completed,
        used_bootstrap_ids=state.used_bootstrap_ids,  # type: ignore[arg-type]
        trusted_recorders=trusted_recorders,
    )
    errors.extend(validate_protocol_envelope_session_semantics(envelope, session_state))

    bootstrap_completed_now = False
    bootstrap_id: str | None = None
    if envelope.get("type") == "session.bootstrap.completed":
        bootstrap_completed_now = True
        raw_bid = envelope.get("bootstrap", {}).get("bootstrap_id")
        if isinstance(raw_bid, str):
            bootstrap_id = raw_bid

    consumed_approval_key: EntityVersionKey | None = None
    entity_key: EntityVersionKey | None = None
    entity_record: dict[str, Any] | None = None
    protocol_event_key: EntityVersionKey | None = None
    protocol_event_record: dict[str, Any] | None = None
    compensated_target_key: EntityVersionKey | None = None

    if (
        envelope.get("event_class") == "protocol_event"
        and envelope.get("payload_schema") == "urn:w1-cip:schema:0.1:versioned-entity"
    ):
        record = envelope.get("payload", {})
        # Zero-copy O(1) state views (validators perform read-only .get / `in` checks)
        repo_state = VersionedEntityRepositoryState(
            latest_versions=state.latest_versions,
            accepted_versions=state.records,  # type: ignore[arg-type]
        )
        errors.extend(validate_versioned_entity_repository_semantics(record, repo_state))

        role_state = RoleAssignmentAuthorityState(state.role_records, state.role_latest)
        if envelope.get("type") != "session.bootstrap.completed":
            errors.extend(validate_envelope_role_assignment_authority(envelope, role_state))
            approval_state = ApprovalState(
                approvals=state.approval_records,
                latest_versions=state.approval_latest,
                consumed=state.consumed_approvals,  # type: ignore[arg-type]
            )
            errors.extend(
                validate_envelope_approval_authority(envelope, approval_state, role_state)
            )
            approval_key = _entity_ref_key(envelope.get("authorized_by", {}))
            if approval_key is not None and approval_key[0] == "approval":
                consumed_approval_key = approval_key

        if record.get("legal_payload_schema") == PROTOCOL_EVENT_PAYLOAD_SCHEMA:
            target_state = ProtocolEventTargetState(state.records, state.latest_versions)
            pe_state = ProtocolEventState(state.active_events, state.compensated)  # type: ignore[arg-type]
            errors.extend(
                validate_protocol_event_against_authority_and_state(
                    envelope, target_state, pe_state, role_state
                )
            )
            pe_key = _entity_ref_key(record.get("entity", {}))
            pe_payload = record.get("legal_payload", {})
            if pe_key is not None:
                if pe_payload.get("event_type") == "compensation_recorded":
                    target_key = _entity_ref_key(
                        pe_payload.get("compensation", {}).get("compensates_event", {})
                    )
                    if target_key is not None:
                        compensated_target_key = target_key
                else:
                    protocol_event_key = pe_key
                    protocol_event_record = record

        key = _entity_ref_key(record.get("entity", {}))
        if key is not None:
            entity_key = key
            entity_record = record

    prev_s_hash = state.state_hash
    next_s_hash = state_chain_hash(prev_s_hash, envelope) if not errors else prev_s_hash
    delta = _ProjectionDelta(
        session_id=str(current_session or state.session_id or ""),
        next_sequence=expected_sequence,
        message_id=str(message_id or ""),
        recorded_at=recorded_at if isinstance(recorded_at, str) else None,
        bootstrap_completed_now=bootstrap_completed_now,
        bootstrap_id=bootstrap_id,
        consumed_approval_key=consumed_approval_key,
        entity_key=entity_key,
        entity_record=entity_record,
        protocol_event_key=protocol_event_key,
        protocol_event_record=protocol_event_record,
        compensated_target_key=compensated_target_key,
        prev_state_hash=prev_s_hash,
        next_state_hash=next_s_hash,
    )
    return delta, errors


@dataclass(frozen=True)
class SessionSummary:
    session_id: str
    last_sequence: int
    last_recorded_at: str | None
    last_event_hash: str
    event_count: int


@dataclass(frozen=True)
class IntegrityReport:
    session_id: str
    valid: bool
    errors: tuple[str, ...] = field(default_factory=tuple)
    last_sequence: int = 0
    last_event_hash: str = GENESIS_HASH
    replay_state: ProtocolReplayState | None = None


def _default_schema_directory() -> Path | None:
    packaged = Path(__file__).resolve().parent / "schemas" / "0.1"
    if packaged.is_dir():
        return packaged
    candidate = Path(__file__).resolve().parents[2] / "schemas" / "w1-cip" / "0.1"
    return candidate if candidate.is_dir() else None


def _build_envelope_validator(schema_dir: Path | None) -> Draft202012Validator | None:
    if schema_dir is None:
        return None
    envelope_path = schema_dir / "protocol-envelope.schema.json"
    if not envelope_path.is_file():
        return None

    registry = Registry()
    schemas: dict[str, dict[str, Any]] = {}
    for path in sorted(schema_dir.glob("*.schema.json")):
        schema = json.loads(path.read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(schema)
        schemas[path.name] = schema
        schema_id = schema.get("$id")
        if isinstance(schema_id, str):
            registry = registry.with_resource(schema_id, Resource.from_contents(schema))
    envelope_schema = schemas[envelope_path.name]
    return Draft202012Validator(
        envelope_schema,
        registry=registry,
        format_checker=FormatChecker(),
    )


class SessionStore:
    """SQLite-backed append-only store with deterministic W1-CIP replay.

    SQLite provides process-safe write serialization through ``BEGIN IMMEDIATE``.
    The Python re-entrant lock additionally protects one shared connection from
    concurrent threads.  Every append performs the following in one transaction:

    1. reserve/check the next sequence;
    2. structurally validate the envelope;
    3. replay the existing log plus the candidate;
    4. append the immutable event and chain hash;
    5. replace rebuildable entity/effect projections;
    6. advance the session head.
    """

    def __init__(
        self,
        database_path: str | Path,
        *,
        schema_dir: str | Path | None = None,
        replay_validator: ReplayValidator = replay_protocol_log,
        trusted_recorders: Iterable[tuple[str, str]] | None = None,
        busy_timeout_ms: int = 5_000,
        checkpoint_interval: int = DEFAULT_CHECKPOINT_INTERVAL,
    ) -> None:
        self.path = Path(database_path)
        if str(database_path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._requested_trusted_recorders = frozenset(trusted_recorders or ())
        self._base_replay_validator = replay_validator
        self._use_incremental = replay_validator is replay_protocol_log
        self._checkpoint_interval = max(0, int(checkpoint_interval))
        self._incremental_states: dict[str, _IncrementalSessionState] = {}
        self._schema_dir = (
            Path(schema_dir) if schema_dir is not None else _default_schema_directory()
        )
        self._envelope_validator: Draft202012Validator | None = None
        self._envelope_validator_loaded = False
        self._connection = sqlite3.connect(
            str(database_path),
            isolation_level=None,
            timeout=max(busy_timeout_ms / 1000, 0.001),
            check_same_thread=False,
        )
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._connection.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
        self._connection.execute("PRAGMA journal_mode = WAL")
        self._connection.execute("PRAGMA synchronous = FULL")
        self._initialize_schema()
        self._trusted_recorders = self._load_and_persist_trusted_recorders()
        if replay_validator is replay_protocol_log:
            self._replay_validator = lambda envelopes: replay_protocol_log(
                envelopes, trusted_recorders=self._trusted_recorders
            )
        else:
            self._replay_validator = replay_validator
        if self._use_incremental:
            self._backfill_legacy_state_heads()

    def __enter__(self) -> "SessionStore":
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    @property
    def connection(self) -> sqlite3.Connection:
        """Expose the connection for read-only diagnostics and controlled tests."""

        return self._connection

    def _initialize_schema(self) -> None:
        schema = """
        CREATE TABLE IF NOT EXISTS store_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS trusted_recorders (
            principal_type TEXT NOT NULL,
            principal_id TEXT NOT NULL,
            PRIMARY KEY (principal_type, principal_id)
        );

        CREATE TABLE IF NOT EXISTS sessions (
            session_id TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            first_message_id TEXT NOT NULL,
            last_sequence INTEGER NOT NULL CHECK (last_sequence >= 0),
            last_recorded_at TEXT,
            last_event_hash TEXT NOT NULL CHECK (length(last_event_hash) = 64)
        );

        CREATE TABLE IF NOT EXISTS events (
            session_id TEXT NOT NULL,
            sequence INTEGER NOT NULL CHECK (sequence >= 1),
            message_id TEXT NOT NULL,
            recorded_at TEXT,
            event_class TEXT,
            message_type TEXT NOT NULL,
            entity_type TEXT,
            entity_id TEXT,
            entity_version INTEGER,
            envelope_json TEXT NOT NULL,
            previous_hash TEXT NOT NULL CHECK (length(previous_hash) = 64),
            event_hash TEXT NOT NULL CHECK (length(event_hash) = 64),
            PRIMARY KEY (session_id, sequence),
            UNIQUE (session_id, message_id),
            FOREIGN KEY (session_id) REFERENCES sessions(session_id)
        );

        CREATE INDEX IF NOT EXISTS events_entity_idx
        ON events(session_id, entity_type, entity_id, entity_version);

        CREATE TABLE IF NOT EXISTS entity_versions (
            session_id TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            entity_version INTEGER NOT NULL,
            sequence INTEGER NOT NULL,
            message_id TEXT NOT NULL,
            record_json TEXT NOT NULL,
            PRIMARY KEY (session_id, entity_type, entity_id, entity_version),
            FOREIGN KEY (session_id, sequence) REFERENCES events(session_id, sequence)
        );

        CREATE TABLE IF NOT EXISTS latest_entities (
            session_id TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            entity_version INTEGER NOT NULL,
            PRIMARY KEY (session_id, entity_type, entity_id),
            FOREIGN KEY (
                session_id, entity_type, entity_id, entity_version
            ) REFERENCES entity_versions(
                session_id, entity_type, entity_id, entity_version
            )
        );

        CREATE TABLE IF NOT EXISTS protocol_effects (
            session_id TEXT NOT NULL,
            event_entity_id TEXT NOT NULL,
            event_entity_version INTEGER NOT NULL,
            event_type TEXT NOT NULL,
            subject_type TEXT,
            subject_id TEXT,
            subject_version INTEGER,
            active INTEGER NOT NULL CHECK (active IN (0, 1)),
            record_json TEXT NOT NULL,
            PRIMARY KEY (session_id, event_entity_id, event_entity_version)
        );

        CREATE INDEX IF NOT EXISTS protocol_effects_subject_idx
        ON protocol_effects(session_id, subject_type, subject_id, active);

        CREATE TABLE IF NOT EXISTS session_state_heads (
            session_id TEXT PRIMARY KEY,
            last_sequence INTEGER NOT NULL CHECK (last_sequence >= 0),
            prev_state_hash TEXT NOT NULL,
            state_hash TEXT NOT NULL,
            FOREIGN KEY (session_id) REFERENCES sessions(session_id)
        );

        CREATE TABLE IF NOT EXISTS session_checkpoints (
            session_id TEXT NOT NULL,
            sequence INTEGER NOT NULL CHECK (sequence >= 1),
            prev_state_hash TEXT NOT NULL,
            state_hash TEXT NOT NULL,
            snapshot_json TEXT NOT NULL,
            PRIMARY KEY (session_id, sequence),
            FOREIGN KEY (session_id, sequence) REFERENCES events(session_id, sequence)
        );

        CREATE TRIGGER IF NOT EXISTS events_no_update
        BEFORE UPDATE ON events
        BEGIN
            SELECT RAISE(ABORT, 'append_only_events');
        END;

        CREATE TRIGGER IF NOT EXISTS events_no_delete
        BEFORE DELETE ON events
        BEGIN
            SELECT RAISE(ABORT, 'append_only_events');
        END;
        """
        with self._lock:
            self._connection.executescript(schema)
            row = self._connection.execute(
                "SELECT value FROM store_meta WHERE key = 'schema_version'"
            ).fetchone()
            if row is None:
                self._connection.execute(
                    "INSERT INTO store_meta(key, value) VALUES('schema_version', ?)",
                    (str(STORE_SCHEMA_VERSION),),
                )
            elif int(row["value"]) != STORE_SCHEMA_VERSION:
                raise StoreIntegrityError(["session_store_schema_version_unsupported"])


    def _load_and_persist_trusted_recorders(self) -> frozenset[tuple[str, str]]:
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                for principal_type, principal_id in sorted(self._requested_trusted_recorders):
                    self._connection.execute(
                        """
                        INSERT OR IGNORE INTO trusted_recorders(principal_type, principal_id)
                        VALUES (?, ?)
                        """,
                        (principal_type, principal_id),
                    )
                rows = self._connection.execute(
                    "SELECT principal_type, principal_id FROM trusted_recorders"
                ).fetchall()
                self._connection.execute("COMMIT")
            except Exception:
                if self._connection.in_transaction:
                    self._connection.execute("ROLLBACK")
                raise
        return frozenset((row["principal_type"], row["principal_id"]) for row in rows)

    def _backfill_legacy_state_heads(self) -> None:
        """Automatically backfill state heads and checkpoints for legacy DBs lacking them."""
        with self._lock:
            pending = self._connection.execute(
                """
                SELECT s.session_id, s.last_sequence
                FROM sessions s
                LEFT JOIN session_state_heads h ON h.session_id = s.session_id
                WHERE s.last_sequence > 0
                  AND (h.session_id IS NULL OR h.last_sequence < s.last_sequence)
                ORDER BY s.session_id
                """
            ).fetchall()
            if not pending:
                return

            self._connection.execute("BEGIN IMMEDIATE")
            try:
                rows = self._connection.execute(
                    """
                    SELECT s.session_id, s.last_sequence
                    FROM sessions s
                    LEFT JOIN session_state_heads h ON h.session_id = s.session_id
                    WHERE s.last_sequence > 0
                      AND (h.session_id IS NULL OR h.last_sequence < s.last_sequence)
                    ORDER BY s.session_id
                    """
                ).fetchall()
                for row in rows:
                    sid = str(row["session_id"])
                    target_seq = int(row["last_sequence"])
                    ev_rows = self._connection.execute(
                        """
                        SELECT envelope_json
                        FROM events
                        WHERE session_id = ? AND sequence <= ?
                        ORDER BY sequence
                        """,
                        (sid, target_seq),
                    ).fetchall()
                    if not ev_rows:
                        continue
                    state = _IncrementalSessionState()
                    prev_s_hash = GENESIS_STATE_HASH
                    valid = True
                    for ev_row in ev_rows:
                        try:
                            env = json.loads(ev_row["envelope_json"])
                        except json.JSONDecodeError:
                            valid = False
                            break
                        delta, errors = _validate_and_plan_incremental_delta(
                            state, env, trusted_recorders=self._trusted_recorders
                        )
                        if errors:
                            valid = False
                            break
                        prev_s_hash = delta.prev_state_hash
                        state.apply_delta(delta)
                    if not valid or state.last_sequence == 0:
                        # Preserve tampered/corrupted DBs untouched so verify_integrity() reports errors cleanly
                        continue
                    self._connection.execute(
                        """
                        INSERT OR REPLACE INTO session_state_heads(
                            session_id, last_sequence, prev_state_hash, state_hash
                        ) VALUES (?, ?, ?, ?)
                        """,
                        (sid, state.last_sequence, prev_s_hash, state.state_hash),
                    )
                    self._connection.execute(
                        """
                        INSERT OR REPLACE INTO session_checkpoints(
                            session_id, sequence, prev_state_hash, state_hash, snapshot_json
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            sid,
                            state.last_sequence,
                            prev_s_hash,
                            state.state_hash,
                            state.to_checkpoint_json(),
                        ),
                    )
                    self._incremental_states[sid] = state
                self._connection.execute("COMMIT")
            except Exception:
                if self._connection.in_transaction:
                    self._connection.execute("ROLLBACK")
                raise

    @property
    def trusted_recorders(self) -> frozenset[tuple[str, str]]:
        return self._trusted_recorders

    def _structural_errors(self, envelope: dict[str, Any]) -> list[str]:
        if not self._envelope_validator_loaded:
            self._envelope_validator = _build_envelope_validator(self._schema_dir)
            self._envelope_validator_loaded = True
        if self._envelope_validator is None:
            return []
        errors: list[str] = []
        for error in sorted(self._envelope_validator.iter_errors(envelope), key=lambda e: list(e.path)):
            location = ".".join(str(item) for item in error.absolute_path) or "$"
            errors.append(f"protocol_envelope_schema_invalid:{location}")
        return errors

    def _load_envelopes_locked(self, session_id: str) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            "SELECT envelope_json FROM events WHERE session_id = ? ORDER BY sequence",
            (session_id,),
        ).fetchall()
        return [json.loads(row["envelope_json"]) for row in rows]

    def _existing_message_locked(
        self, session_id: str, message_id: str
    ) -> sqlite3.Row | None:
        return self._connection.execute(
            """
            SELECT sequence, envelope_json, event_hash
            FROM events
            WHERE session_id = ? AND message_id = ?
            """,
            (session_id, message_id),
        ).fetchone()

    @staticmethod
    def _event_entity(envelope: dict[str, Any]) -> tuple[str | None, str | None, int | None]:
        entity = envelope.get("entity")
        if not isinstance(entity, dict):
            return None, None, None
        entity_type = entity.get("entity_type")
        entity_id = entity.get("entity_id")
        entity_version = entity.get("entity_version")
        return (
            entity_type if isinstance(entity_type, str) else None,
            entity_id if isinstance(entity_id, str) else None,
            entity_version if isinstance(entity_version, int) else None,
        )

    def append(
        self,
        envelope: dict[str, Any],
        *,
        expected_last_sequence: int | None = None,
        assign_sequence: bool = True,
    ) -> AppendResult:
        """Atomically append one event and advance all rebuildable projections.

        ``expected_last_sequence`` is an optimistic concurrency precondition.
        When ``assign_sequence`` is true, a missing sequence is assigned inside
        the write transaction.  A supplied sequence must still equal the next
        sequence, preventing callers from creating gaps or branches.
        """

        candidate = deepcopy(envelope)
        session_id = candidate.get("session_id")
        message_id = candidate.get("message_id")
        if not isinstance(session_id, str) or not session_id:
            raise StoreValidationError(["session_id_required"])
        if not isinstance(message_id, str) or not message_id:
            raise StoreValidationError(["message_id_required"])
        if candidate.get("kind") != "event":
            raise StoreValidationError(["session_store_accepts_events_only"])
        if not self._trusted_recorders:
            raise StoreValidationError(["session_store_trusted_recorder_not_configured"])

        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                session = self._connection.execute(
                    "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
                ).fetchone()
                last_sequence = int(session["last_sequence"]) if session else 0
                last_hash = str(session["last_event_hash"]) if session else GENESIS_HASH

                existing = self._existing_message_locked(session_id, message_id)
                if existing is not None:
                    persisted = json.loads(existing["envelope_json"])
                    if "sequence" not in candidate and assign_sequence:
                        candidate["sequence"] = persisted.get("sequence")
                    if canonical_json(candidate) != canonical_json(persisted):
                        raise DuplicateMessageConflictError()
                    self._connection.execute("ROLLBACK")
                    return AppendResult(
                        session_id=session_id,
                        sequence=int(existing["sequence"]),
                        message_id=message_id,
                        event_hash=str(existing["event_hash"]),
                        envelope=persisted,
                        already_present=True,
                    )

                if expected_last_sequence is not None and last_sequence != expected_last_sequence:
                    raise SequenceConflictError(
                        f"expected {expected_last_sequence}, current {last_sequence}"
                    )

                next_sequence = last_sequence + 1
                supplied_sequence = candidate.get("sequence")
                if supplied_sequence is None and assign_sequence:
                    candidate["sequence"] = next_sequence
                elif supplied_sequence != next_sequence:
                    raise SequenceConflictError(
                        f"expected next sequence {next_sequence}, got {supplied_sequence}"
                    )

                structural_errors = self._structural_errors(candidate)
                if structural_errors:
                    raise StoreValidationError(structural_errors)

                inc_state: _IncrementalSessionState | None = None
                delta: _ProjectionDelta | None = None
                projection: ProtocolReplayState | None = None

                if self._use_incremental:
                    inc_state = self._get_or_restore_incremental_state_locked(
                        session_id, last_sequence
                    )
                    delta, replay_errors = _validate_and_plan_incremental_delta(
                        inc_state,
                        candidate,
                        trusted_recorders=self._trusted_recorders,
                    )
                    if replay_errors:
                        raise StoreValidationError(replay_errors)
                    state_hash = delta.next_state_hash
                else:
                    prior = self._load_envelopes_locked(session_id)
                    projection, replay_errors = self._replay_validator(prior + [candidate])
                    if replay_errors:
                        raise StoreValidationError(replay_errors)
                    prev_s_hash = self._get_state_hash_locked(session_id)
                    state_hash = state_chain_hash(prev_s_hash, candidate)

                event_hash = chained_event_hash(last_hash, candidate)
                recorded_at = candidate.get("recorded_at")
                created_at = recorded_at if isinstance(recorded_at, str) else ""
                if session is None:
                    self._connection.execute(
                        """
                        INSERT INTO sessions(
                            session_id, created_at, first_message_id,
                            last_sequence, last_recorded_at, last_event_hash
                        ) VALUES (?, ?, ?, 0, NULL, ?)
                        """,
                        (session_id, created_at, message_id, GENESIS_HASH),
                    )

                entity_type, entity_id, entity_version = self._event_entity(candidate)
                self._connection.execute(
                    """
                    INSERT INTO events(
                        session_id, sequence, message_id, recorded_at,
                        event_class, message_type, entity_type, entity_id,
                        entity_version, envelope_json, previous_hash, event_hash
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session_id,
                        next_sequence,
                        message_id,
                        recorded_at if isinstance(recorded_at, str) else None,
                        candidate.get("event_class"),
                        candidate.get("type"),
                        entity_type,
                        entity_id,
                        entity_version,
                        canonical_json(candidate),
                        last_hash,
                        event_hash,
                    ),
                )

                if self._use_incremental and inc_state is not None and delta is not None:
                    self._apply_projection_delta_locked(session_id, delta, next_sequence)
                elif projection is not None:
                    self._replace_projection_locked(session_id, projection)
                    prev_s_hash = self._get_state_hash_locked(session_id)
                    self._connection.execute(
                        """
                        INSERT OR REPLACE INTO session_state_heads(
                            session_id, last_sequence, prev_state_hash, state_hash
                        ) VALUES (?, ?, ?, ?)
                        """,
                        (session_id, next_sequence, prev_s_hash, state_hash),
                    )

                self._connection.execute(
                    """
                    UPDATE sessions
                    SET last_sequence = ?, last_recorded_at = ?, last_event_hash = ?
                    WHERE session_id = ?
                    """,
                    (
                        next_sequence,
                        recorded_at if isinstance(recorded_at, str) else None,
                        event_hash,
                        session_id,
                    ),
                )

                should_checkpoint = (
                    self._use_incremental
                    and inc_state is not None
                    and delta is not None
                    and self._checkpoint_interval > 0
                    and (next_sequence % self._checkpoint_interval == 0)
                )
                if should_checkpoint and inc_state is not None and delta is not None:
                    # Apply delta to a copy first so rollback leaves inc_state untouched on DB error
                    inc_state.apply_delta(delta)
                    try:
                        self._connection.execute(
                            """
                            INSERT OR REPLACE INTO session_checkpoints(
                                session_id, sequence, prev_state_hash, state_hash, snapshot_json
                            ) VALUES (?, ?, ?, ?, ?)
                            """,
                            (
                                session_id,
                                next_sequence,
                                delta.prev_state_hash,
                                delta.next_state_hash,
                                inc_state.to_checkpoint_json(),
                            ),
                        )
                        self._connection.execute("COMMIT")
                    except Exception:
                        # Invalidate cache if commit fails after in-memory mutation
                        self._incremental_states.pop(session_id, None)
                        raise
                else:
                    self._connection.execute("COMMIT")
                    if self._use_incremental and inc_state is not None and delta is not None:
                        inc_state.apply_delta(delta)

                return AppendResult(
                    session_id=session_id,
                    sequence=next_sequence,
                    message_id=message_id,
                    event_hash=event_hash,
                    envelope=candidate,
                    state_hash=state_hash,
                )
            except Exception:
                if self._connection.in_transaction:
                    self._connection.execute("ROLLBACK")
                raise

    def append_many(
        self,
        envelopes: Iterable[dict[str, Any]],
        *,
        expected_last_sequence: int | None = None,
    ) -> list[AppendResult]:
        """Append a batch serially using optimistic continuity.

        Each event is its own durable transaction.  This intentionally does not
        claim all-or-nothing semantics for an arbitrary multi-event batch; the
        individual envelope remains the protocol transaction boundary in v0.1.
        """

        results: list[AppendResult] = []
        expected = expected_last_sequence
        for envelope in envelopes:
            result = self.append(envelope, expected_last_sequence=expected)
            results.append(result)
            expected = result.sequence
        return results

    def _get_state_hash_locked(self, session_id: str) -> str:
        row = self._connection.execute(
            "SELECT state_hash FROM session_state_heads WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        return str(row["state_hash"]) if row is not None else GENESIS_STATE_HASH

    def _get_or_restore_incremental_state_locked(
        self, session_id: str, expected_sequence: int
    ) -> _IncrementalSessionState:
        cached = self._incremental_states.get(session_id)
        if cached is not None and cached.last_sequence == expected_sequence:
            return cached

        # Cold-start or cross-process recovery: restore from latest checkpoint <= expected_sequence
        cp_row = self._connection.execute(
            """
            SELECT sequence, snapshot_json
            FROM session_checkpoints
            WHERE session_id = ? AND sequence <= ?
            ORDER BY sequence DESC
            LIMIT 1
            """,
            (session_id, expected_sequence),
        ).fetchone()

        if cp_row is not None:
            state = _IncrementalSessionState.from_checkpoint_json(cp_row["snapshot_json"])
            tail_after = int(cp_row["sequence"])
        else:
            state = _IncrementalSessionState()
            tail_after = 0

        if tail_after < expected_sequence:
            tail_rows = self._connection.execute(
                """
                SELECT envelope_json
                FROM events
                WHERE session_id = ? AND sequence > ? AND sequence <= ?
                ORDER BY sequence
                """,
                (session_id, tail_after, expected_sequence),
            ).fetchall()
            for row in tail_rows:
                env = json.loads(row["envelope_json"])
                delta, errors = _validate_and_plan_incremental_delta(
                    state, env, trusted_recorders=self._trusted_recorders
                )
                if errors:
                    raise StoreIntegrityError(errors)
                state.apply_delta(delta)

        self._incremental_states[session_id] = state
        return state

    def _apply_projection_delta_locked(
        self, session_id: str, delta: _ProjectionDelta, sequence: int
    ) -> None:
        """Apply O(1) incremental Delta UPSERTs for a single accepted event."""

        if delta.entity_key is not None and delta.entity_record is not None:
            entity_type, entity_id, version = delta.entity_key
            rec = delta.entity_record
            creator_msg_id = rec.get("created_by_event_id")
            if creator_msg_id != delta.message_id:
                row = self._connection.execute(
                    "SELECT sequence FROM events WHERE session_id = ? AND message_id = ?",
                    (session_id, creator_msg_id),
                ).fetchone()
                if row is None:
                    raise StoreIntegrityError(["projection_creator_event_missing"])
                rec_seq = int(row["sequence"])
            else:
                rec_seq = sequence

            self._connection.execute(
                """
                INSERT INTO entity_versions(
                    session_id, entity_type, entity_id, entity_version,
                    sequence, message_id, record_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    entity_type,
                    entity_id,
                    version,
                    rec_seq,
                    creator_msg_id,
                    canonical_json(rec),
                ),
            )
            self._connection.execute(
                """
                INSERT INTO latest_entities(
                    session_id, entity_type, entity_id, entity_version
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(session_id, entity_type, entity_id)
                DO UPDATE SET entity_version = excluded.entity_version
                """,
                (session_id, entity_type, entity_id, version),
            )

            if entity_type == "protocol_event":
                payload = rec.get("legal_payload", {})
                subject = payload.get("subject", {})
                is_active = 1 if delta.protocol_event_key is not None else 0
                self._connection.execute(
                    """
                    INSERT OR REPLACE INTO protocol_effects(
                        session_id, event_entity_id, event_entity_version,
                        event_type, subject_type, subject_id, subject_version,
                        active, record_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session_id,
                        entity_id,
                        version,
                        payload.get("event_type"),
                        subject.get("entity_type"),
                        subject.get("entity_id"),
                        subject.get("entity_version"),
                        is_active,
                        canonical_json(rec),
                    ),
                )

        if delta.compensated_target_key is not None:
            _, target_id, target_ver = delta.compensated_target_key
            self._connection.execute(
                """
                UPDATE protocol_effects
                SET active = 0
                WHERE session_id = ? AND event_entity_id = ? AND event_entity_version = ?
                """,
                (session_id, target_id, target_ver),
            )

        self._connection.execute(
            """
            INSERT OR REPLACE INTO session_state_heads(
                session_id, last_sequence, prev_state_hash, state_hash
            ) VALUES (?, ?, ?, ?)
            """,
            (session_id, sequence, delta.prev_state_hash, delta.next_state_hash),
        )

    def get_state_hash(self, session_id: str) -> str:
        """Return the latest chained cryptographic state hash (`blake3:...` or `sha256:...`)."""
        with self._lock:
            row = self._connection.execute(
                "SELECT state_hash FROM session_state_heads WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is not None:
                return str(row["state_hash"])
            exists = self._connection.execute(
                "SELECT 1 FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if exists is None:
                raise SessionNotFoundError()
            return GENESIS_STATE_HASH

    def get_checkpoints(self, session_id: str) -> list[dict[str, Any]]:
        """Return metadata for persisted periodic snapshot checkpoints."""
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT sequence, prev_state_hash, state_hash
                FROM session_checkpoints
                WHERE session_id = ?
                ORDER BY sequence
                """,
                (session_id,),
            ).fetchall()
        return [
            {
                "sequence": int(row["sequence"]),
                "prev_state_hash": str(row["prev_state_hash"]),
                "state_hash": str(row["state_hash"]),
            }
            for row in rows
        ]

    def compute_cold_replay_state_hash(self, session_id: str) -> str:
        """Compute the chained state hash from sequence 1 via full cold replay."""
        envelopes = self.get_events(session_id)
        if not envelopes and not any(s.session_id == session_id for s in self.list_sessions()):
            raise SessionNotFoundError()
        curr = GENESIS_STATE_HASH
        for env in envelopes:
            curr = state_chain_hash(curr, env)
        return curr

    def _replace_projection_locked(
        self, session_id: str, projection: ProtocolReplayState
    ) -> None:
        self._connection.execute(
            "DELETE FROM latest_entities WHERE session_id = ?", (session_id,)
        )
        self._connection.execute(
            "DELETE FROM entity_versions WHERE session_id = ?", (session_id,)
        )
        self._connection.execute(
            "DELETE FROM protocol_effects WHERE session_id = ?", (session_id,)
        )

        sequence_by_message = {
            row["message_id"]: int(row["sequence"])
            for row in self._connection.execute(
                "SELECT message_id, sequence FROM events WHERE session_id = ?",
                (session_id,),
            )
        }
        for key, record in sorted(projection.records.items()):
            entity_type, entity_id, version = key
            message_id = record.get("created_by_event_id")
            sequence = sequence_by_message.get(message_id)
            if sequence is None:
                raise StoreIntegrityError(["projection_creator_event_missing"])
            self._connection.execute(
                """
                INSERT INTO entity_versions(
                    session_id, entity_type, entity_id, entity_version,
                    sequence, message_id, record_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    entity_type,
                    entity_id,
                    version,
                    sequence,
                    message_id,
                    canonical_json(record),
                ),
            )
        for (entity_type, entity_id), version in sorted(projection.latest_versions.items()):
            self._connection.execute(
                """
                INSERT INTO latest_entities(
                    session_id, entity_type, entity_id, entity_version
                ) VALUES (?, ?, ?, ?)
                """,
                (session_id, entity_type, entity_id, version),
            )

        all_protocol_events = {
            key: record
            for key, record in projection.records.items()
            if key[0] == "protocol_event"
        }
        for key, record in sorted(all_protocol_events.items()):
            _, event_id, event_version = key
            payload = record.get("legal_payload", {})
            subject = payload.get("subject", {})
            active = int(key in projection.active_protocol_events)
            self._connection.execute(
                """
                INSERT INTO protocol_effects(
                    session_id, event_entity_id, event_entity_version,
                    event_type, subject_type, subject_id, subject_version,
                    active, record_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    event_id,
                    event_version,
                    payload.get("event_type"),
                    subject.get("entity_type"),
                    subject.get("entity_id"),
                    subject.get("entity_version"),
                    active,
                    canonical_json(record),
                ),
            )

    def get_events(
        self,
        session_id: str,
        *,
        after_sequence: int = 0,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        sql = """
            SELECT envelope_json FROM events
            WHERE session_id = ? AND sequence > ?
            ORDER BY sequence
        """
        parameters: list[Any] = [session_id, after_sequence]
        if limit is not None:
            if limit < 0:
                raise ValueError("limit must be non-negative")
            sql += " LIMIT ?"
            parameters.append(limit)
        with self._lock:
            rows = self._connection.execute(sql, parameters).fetchall()
        return [json.loads(row["envelope_json"]) for row in rows]

    def get_event(self, session_id: str, message_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT envelope_json FROM events WHERE session_id = ? AND message_id = ?",
                (session_id, message_id),
            ).fetchone()
        return json.loads(row["envelope_json"]) if row is not None else None

    def get_entity(
        self,
        session_id: str,
        entity_type: str,
        entity_id: str,
        entity_version: int | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            if entity_version is None:
                row = self._connection.execute(
                    """
                    SELECT v.record_json
                    FROM latest_entities l
                    JOIN entity_versions v
                      ON v.session_id = l.session_id
                     AND v.entity_type = l.entity_type
                     AND v.entity_id = l.entity_id
                     AND v.entity_version = l.entity_version
                    WHERE l.session_id = ? AND l.entity_type = ? AND l.entity_id = ?
                    """,
                    (session_id, entity_type, entity_id),
                ).fetchone()
            else:
                row = self._connection.execute(
                    """
                    SELECT record_json FROM entity_versions
                    WHERE session_id = ? AND entity_type = ?
                      AND entity_id = ? AND entity_version = ?
                    """,
                    (session_id, entity_type, entity_id, entity_version),
                ).fetchone()
        return json.loads(row["record_json"]) if row is not None else None

    def get_active_protocol_effects(
        self,
        session_id: str,
        *,
        subject_type: str | None = None,
        subject_id: str | None = None,
    ) -> list[dict[str, Any]]:
        sql = """
            SELECT record_json FROM protocol_effects
            WHERE session_id = ? AND active = 1
        """
        parameters: list[Any] = [session_id]
        if subject_type is not None:
            sql += " AND subject_type = ?"
            parameters.append(subject_type)
        if subject_id is not None:
            sql += " AND subject_id = ?"
            parameters.append(subject_id)
        sql += " ORDER BY event_entity_id, event_entity_version"
        with self._lock:
            rows = self._connection.execute(sql, parameters).fetchall()
        return [json.loads(row["record_json"]) for row in rows]

    def get_summary(self, session_id: str) -> SessionSummary:
        with self._lock:
            row = self._connection.execute(
                """
                SELECT session_id, last_sequence, last_recorded_at, last_event_hash
                FROM sessions WHERE session_id = ?
                """,
                (session_id,),
            ).fetchone()
        if row is None:
            raise SessionNotFoundError()
        return SessionSummary(
            session_id=row["session_id"],
            last_sequence=int(row["last_sequence"]),
            last_recorded_at=row["last_recorded_at"],
            last_event_hash=row["last_event_hash"],
            event_count=int(row["last_sequence"]),
        )

    def list_sessions(self) -> list[SessionSummary]:
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT session_id, last_sequence, last_recorded_at, last_event_hash
                FROM sessions ORDER BY session_id
                """
            ).fetchall()
        return [
            SessionSummary(
                session_id=row["session_id"],
                last_sequence=int(row["last_sequence"]),
                last_recorded_at=row["last_recorded_at"],
                last_event_hash=row["last_event_hash"],
                event_count=int(row["last_sequence"]),
            )
            for row in rows
        ]

    def replay(self, session_id: str) -> ProtocolReplayState:
        envelopes = self.get_events(session_id)
        if not envelopes and not any(s.session_id == session_id for s in self.list_sessions()):
            raise SessionNotFoundError()
        state, errors = self._replay_validator(envelopes)
        if errors:
            raise StoreIntegrityError(errors)
        return state

    def verify_integrity(self, session_id: str) -> IntegrityReport:
        """Verify chain hashes, session head, deterministic replay and projections."""

        errors: list[str] = []
        with self._lock:
            session = self._connection.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if session is None:
                raise SessionNotFoundError()
            rows = self._connection.execute(
                "SELECT * FROM events WHERE session_id = ? ORDER BY sequence",
                (session_id,),
            ).fetchall()

            previous_hash = GENESIS_HASH
            envelopes: list[dict[str, Any]] = []
            for expected, row in enumerate(rows, start=1):
                if int(row["sequence"]) != expected:
                    errors.append("session_store_sequence_gap")
                if row["previous_hash"] != previous_hash:
                    errors.append("session_store_previous_hash_mismatch")
                try:
                    envelope = json.loads(row["envelope_json"])
                except json.JSONDecodeError:
                    errors.append("session_store_invalid_envelope_json")
                    continue
                if envelope.get("sequence") != expected:
                    errors.append("session_store_envelope_sequence_mismatch")
                if envelope.get("message_id") != row["message_id"]:
                    errors.append("session_store_message_id_mismatch")
                computed = chained_event_hash(previous_hash, envelope)
                if computed != row["event_hash"]:
                    errors.append("session_store_event_hash_mismatch")
                previous_hash = str(row["event_hash"])
                envelopes.append(envelope)

            if int(session["last_sequence"]) != len(rows):
                errors.append("session_store_head_sequence_mismatch")
            if str(session["last_event_hash"]) != previous_hash:
                errors.append("session_store_head_hash_mismatch")

            projection, replay_errors = self._replay_validator(envelopes)
            errors.extend(replay_errors)
            if not replay_errors:
                db_latest = {
                    (row["entity_type"], row["entity_id"]): int(row["entity_version"])
                    for row in self._connection.execute(
                        """
                        SELECT entity_type, entity_id, entity_version
                        FROM latest_entities WHERE session_id = ?
                        """,
                        (session_id,),
                    )
                }
                if db_latest != projection.latest_versions:
                    errors.append("session_store_latest_projection_mismatch")
                db_records = {
                    (row["entity_type"], row["entity_id"], int(row["entity_version"])):
                    json.loads(row["record_json"])
                    for row in self._connection.execute(
                        """
                        SELECT entity_type, entity_id, entity_version, record_json
                        FROM entity_versions WHERE session_id = ?
                        """,
                        (session_id,),
                    )
                }
                if db_records != projection.records:
                    errors.append("session_store_entity_projection_mismatch")
                active_keys = {
                    ("protocol_event", row["event_entity_id"], int(row["event_entity_version"]))
                    for row in self._connection.execute(
                        """
                        SELECT event_entity_id, event_entity_version
                        FROM protocol_effects
                        WHERE session_id = ? AND active = 1
                        """,
                        (session_id,),
                    )
                }
                if active_keys != set(projection.active_protocol_events):
                    errors.append("session_store_effect_projection_mismatch")

        unique_errors = tuple(dict.fromkeys(errors))
        return IntegrityReport(
            session_id=session_id,
            valid=not unique_errors,
            errors=unique_errors,
            last_sequence=len(rows),
            last_event_hash=previous_hash,
            replay_state=projection if not replay_errors else None,
        )

    def rebuild_projections(self, session_id: str) -> ProtocolReplayState:
        """Rebuild mutable caches from the immutable event ledger."""

        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                session = self._connection.execute(
                    "SELECT 1 FROM sessions WHERE session_id = ?", (session_id,)
                ).fetchone()
                if session is None:
                    raise SessionNotFoundError()
                envelopes = self._load_envelopes_locked(session_id)
                projection, errors = self._replay_validator(envelopes)
                if errors:
                    raise StoreIntegrityError(errors)
                self._replace_projection_locked(session_id, projection)
                self._incremental_states.pop(session_id, None)
                self._connection.execute("COMMIT")
                return projection
            except Exception:
                if self._connection.in_transaction:
                    self._connection.execute("ROLLBACK")
                raise

    def checkpoint(self, *, truncate: bool = False) -> tuple[int, int, int]:
        """Run a WAL checkpoint and return SQLite's checkpoint tuple."""

        mode = "TRUNCATE" if truncate else "PASSIVE"
        with self._lock:
            row = self._connection.execute(f"PRAGMA wal_checkpoint({mode})").fetchone()
        return tuple(int(value) for value in row)
