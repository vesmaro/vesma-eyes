"""vesma-eyes task board — persistent SQLite layer.

The board is deliberately a thin projection over two sources of truth:

1. Its own SQLite store (on a mounted volume) holding board tasks.
2. The live vesma memory engine, which the server reaches over HTTP
   (in-cluster service DNS in the ai-agent cluster, loopback in dev).

Task state mirrors the vesma workflow state machine
(``open → in-progress → blocked / resolved / done / withdrawn``) so a task
and a memory speak the same lifecycle language.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import threading
import urllib.parse
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .security import mask_secrets
from .textnorm import normalize as _normalize_text

# WF-1: board columns in display order — two pre-validation lanes
# (backlog, validating) join the kanban left of `open`
# (workflow-lifecycle-proposal §3). They are BOARD stages, not workflow
# statuses: both map onto the vesma status `open` (see COLUMN_STATUS_MAP).
TASK_COLUMNS: tuple[str, ...] = (
    "backlog", "validating", "open", "in-progress", "blocked", "resolved", "done",
)
# Values valid for the ``col`` field (the kanban projection).
VALID_STATUSES = frozenset(TASK_COLUMNS)
# BE-10: per-task status dictionary = the vesma workflow state machine.
# `withdrawn` is a terminal vesma status with no board column (cancelled
# tasks are archived instead — WF-1 proposal §7). Validated on create and
# PATCH; `col` remains the kanban projection (see move_task).
TASK_STATUSES = frozenset({"open", "in-progress", "blocked", "resolved",
                           "done", "withdrawn"})
# WF-1 (proposal §5): board column → workflow status. The pre-validation
# lanes read as `open` (work has not started); the stage distinction lives
# in the column itself and the task:stage:* vesma tags, never in the
# status dictionary.
COLUMN_STATUS_MAP: dict[str, str] = {
    "backlog": "open", "validating": "open", "open": "open",
    "in-progress": "in-progress", "blocked": "blocked",
    "resolved": "resolved", "done": "done",
}
# WF-1 validation lane (proposal §4/§6): entering `validating` starts a
# 24h wall clock (``validating_since`` — restart-safe, wall-clock based).
# On timeout the background sweep flags the task for the architectural
# committee; it NEVER moves the task (the decision is human).
VALIDATING_WINDOW_S = 24 * 3600.0
ARCHCOM_REVIEW_TAG = "task:stage:archcom-review"
# WF-1 v1 transition mirror (proposal §4.3, minimal): a blocked task may
# not jump straight to a resolution column — the block must lift first
# (blocked → in-progress → resolved → done). Everything else stays free:
# the owner is free to move tasks; a full state machine is a later phase.
BLOCKED_DIRECT_TARGETS = frozenset({"done", "resolved"})


class InvalidTransitionError(Exception):
    """WF-1: a column move the transition mirror forbids (HTTP 422
    upstream). v1 guards only blocked → done / blocked → resolved."""
# BE-11a: agent report kinds for a task.
REPORT_KINDS = ("intermediate", "final")
# UI-28 «Активность» (spec docs/design/2026-09-27-task-activity-stream-spec.md
# §2.1): the v1 dictionary — the three feed families mapped onto the audit
# kinds the events table actually writes. The family ``task`` carries every
# task.* audit kind EXCEPT ``task.report`` (the report is its own family per
# §2.1; the SSE frame kind is "report", the audit kind is "task.report").
# Outside this dictionary (executor.*, pairing.*, provisioning.*,
# automation.*, enrollment.*, device.*, server.*, kora.*) events stay audit
# rows and never surface in /api/activity — §7: they are board-life events
# with their own surfaces, not the task execution stream.
ACTIVITY_FAMILIES: dict[str, tuple[str, ...]] = {
    "task": ("task.created", "task.moved", "task.updated",
             "task.archived", "task.unarchived", "task.deleted",
             "task.validation-timeout"),
    "assignment": ("assignment.created", "assignment.claimed",
                   "assignment.started", "assignment.done",
                   "assignment.failed", "assignment.cancelled",
                   "assignment.expired"),
    "report": ("task.report",),
}
# UI-28 retention (TL verdict 2026-09-27 on spec §3.2/§7 open question):
# - 90 days: the non-task audit depth. A quarter of execution chatter is
#   more than any surface reads back; the live feed and the buckets never
#   reach that far (bucket form caps at 48 h).
# - 500 000 rows: the hard size cap. SQLite stays fast at this size by an
#   order of magnitude; it bounds a runaway emitter (e.g. a poll loop) from
#   growing the board DB without bound.
# In BOTH sweeps the task.* family is EXEMPT: the per-task «История»
# (GET /api/tasks/{id}/history) reads these rows forever — deleting them
# would punch holes in a product surface, not just prune chatter. The cap
# therefore trims oldest NON-task rows only; a board flooded with task.*
# can exceed the cap (accepted: task history is the retention boundary).
# ME-049 (security cascade C2): inside the cap pass eviction is
# FAMILY-AWARE — UI telemetry goes first. A telemetry flood (ui.* visits
# from every page load) must not push board-audit rows
# (executor.*/pairing.*/provisioning.* …) out of the cap window: chatter
# is expendable, the audit trail is not. Only when telemetry is exhausted
# does the trim touch older audit rows — the total cap stays a hard bound.
ACTIVITY_RETENTION_DAYS = 90
ACTIVITY_RETENTION_CAP = 500_000
# ME-049: the telemetry classification for the family-aware cap pass —
# the ME-037 frozen taxonomy (events-taxonomy-v0 §1.2) as stored kinds.
# Prefix families are safe to match wholesale (verified: no server-side
# audit kind starts with ui./cmdk./living.); kora is deliberately NOT a
# prefix — the server's own kora.sessions.upserted audit kind shares it,
# so the kora client kinds are listed exactly below.
# Cascade P2 (quality verdict): the classification mirrors the SERVER
# ingest registry (app._TELEMETRY_KINDS) in two parts — prefix families
# here, non-prefix kinds in TELEMETRY_NON_PREFIX_KINDS — and any
# deliberate divergence is MATERIALIZED as TELEMETRY_AUDIT_EXCEPTIONS
# (comment-only before): TELEMETRY_EVENT_KINDS is the mirror minus the
# exceptions, so the exception list feeds the SQL predicate itself.
# The mirror is not imported from app (import direction is app->store);
# the drift test in tests/test_ui28_activity.py pins the sides together
# so a new registry family nobody adds here fails red instead of
# silently riding the audit tier while telemetry floods push
# executor.*/pairing.* out of the retention window.
# Cascade P3-1 (security verdict, TL ruling 2026-09-30): notifications.read
# is SERVER-OWNED — the ingest refuses client submissions (422, the kind
# is out of the client registry) and the only writer is the server audit
# path (app.py /api/notifications/read → log_board_event, the baseline-4
# «пинок» with the server-stamped scope) which lands in the store
# directly, bypassing the ingest. Retention therefore needs no exception
# for it: the kind is in no telemetry list here, so it rides the audit
# tier automatically. TELEMETRY_AUDIT_EXCEPTIONS stays EMPTY — an active
# slot for the NEXT deliberate divergence (the drift test reads it).
TELEMETRY_EVENT_PREFIXES: tuple[str, ...] = ("ui.", "cmdk.", "living.")
TELEMETRY_NON_PREFIX_KINDS: tuple[str, ...] = (
    "kora.entered", "kora.intent_started", "kora.intent_completed",
    "kora.intent_abandoned",
)
TELEMETRY_AUDIT_EXCEPTIONS: tuple[str, ...] = ()
TELEMETRY_EVENT_KINDS: tuple[str, ...] = tuple(
    k for k in TELEMETRY_NON_PREFIX_KINDS
    if k not in TELEMETRY_AUDIT_EXCEPTIONS
)


def _telemetry_condition() -> tuple[str, list[str]]:
    """(sql_fragment, params) matching the telemetry kinds for the
    ME-049 family-aware cap pass. The fragment interpolates frozen
    module constants only (never caller input); every value is a bound
    parameter."""
    frag = " OR ".join(
        ["kind LIKE ?"] * len(TELEMETRY_EVENT_PREFIXES)
        + [f"kind IN ({', '.join('?' * len(TELEMETRY_EVENT_KINDS))})"]
    )
    params = [f"{p}%" for p in TELEMETRY_EVENT_PREFIXES]
    params.extend(TELEMETRY_EVENT_KINDS)
    return f"({frag})", params
VALID_ENVS = frozenset({"cluster", "laptop", "local", "cloud", "unknown"})
# BE-12: task priority dictionary. `normal` is both the API default and the
# column DEFAULT, so pre-migration rows read `normal` with no backfill.
TASK_PRIORITIES = frozenset({"critical", "high", "normal", "low"})
# UI-25: owner-editable fields of a FUTURE task on an inbox mirror row
# (pre-adoption corrections). Anything else inside the row's ``edits`` JSON
# is bookkeeping (e.g. revision sync state) and is never overlaid.
INBOX_EDITABLE_FIELDS = ("title", "summary", "priority", "project")
# BE-12: content fields guarded by the 24h edit window. `status` is
# deliberately NOT here: status changes are workflow transitions (column
# moves, UI-8 «Вернуть в работу» → PATCH status), free at any task age —
# only CONTENT edits lock after 24h. `col`/`position` were never patchable
# (they change via POST /move); `archived`/`id`/`created_at` are managed
# exclusively by the archive/create machinery.
EDITABLE_FIELDS = frozenset({
    "title", "summary", "spec", "project", "env", "priority",
    "agents", "specialists", "memory_ids", "mnemos_tags",
})
# Age (seconds) after which EDITABLE_FIELDS edits require force=True.
EDIT_WINDOW_SECONDS = 24 * 3600


class TaskLockedError(Exception):
    """BE-12: a content edit hit the 24h edit window (HTTP 423 upstream).
    Retry the same PATCH with force=True to override; the override is
    recorded in the task.updated audit event (payload forced=true)."""


# --------------------------------------------------------- assignments
# ADR 0009 (variant A′): an assignment is ONE EXECUTION ATTEMPT on a task
# (task : assignment = 1 : N, CI-run semantics). ``active`` = non-terminal
# state; the ≤1-active-per-task invariant is enforced in create_assignment
# and surfaces as HTTP 409 upstream.
ASSIGNMENT_STATES = frozenset({
    "queued", "claimed", "running", "done", "failed", "cancelled", "expired",
})
ACTIVE_ASSIGNMENT_STATES = ("queued", "claimed", "running")
# Task workflow statuses an assignment can NOT be created for. ``blocked``
# is deliberately NOT terminal — a blocked task can be re-taken into work.
TERMINAL_TASK_STATUSES = frozenset({"resolved", "done", "withdrawn"})
# ADR 0009 §9: snapshot cap 16K with plain truncation. spec_hash covers the
# FULL spec (not the truncated copy), so the audit trail identifies the
# exact content version the owner nominated.
SPEC_SNAPSHOT_CAP = 16384
# ADR 0009 §10 (phase 3 reaper): wall-clock deadlines. claimed without a
# start for > 10 min, or running without a heartbeat for > 30 min → expired.
# Stagnation (queued, nobody claims) is notification-only after 30 min.
REAP_CLAIM_AFTER_S = 600.0
REAP_HEARTBEAT_AFTER_S = 1800.0
REAP_QUEUED_AFTER_S = 1800.0


class AssignmentError(Exception):
    """Base class for assignment lifecycle violations (ADR 0009)."""


class AssignmentNotFoundError(AssignmentError):
    """Unknown assignment id (HTTP 404 upstream)."""


class AssignmentConflictError(AssignmentError):
    """State/invariant violation: CAS lost, wrong source state, or the task
    already has an active assignment (HTTP 409 upstream)."""


class AssignmentTokenError(AssignmentError):
    """claim_token / claimed_by mismatch (HTTP 403 upstream). The token is a
    correctness boundary — a stale poller must not finish a re-claimed
    assignment — not a security boundary (ADR 0009 §3)."""


class TaskNotAssignableError(AssignmentError):
    """Target task is archived or workflow-terminal (HTTP 422 upstream)."""


class UnknownHarnessError(AssignmentError):
    """Nomination references a harness absent from the dictionary (wave 3C;
    HTTP 422 upstream). Raised from the IN-TRANSACTION assignment core so
    every minting window is gated — the UI route, the manual run-now and
    any future S2 engine mint through the same private code path."""


# ----------------------------------------------------------- executors
# ARCH-9 (ADR 0009 Amendment 2 §3-§4): the executor registry — the third
# entity (specialist ≠ harness ≠ executor). Registry state model is
# pending → approved → revoked (owner-approval identity gate; routing
# considers approved+enabled only). Presence is COMPUTED on read from the
# last_seen TTL — there is no presence column and the background sweeper
# NEVER mutates executor rows.
EXECUTOR_STATES = frozenset({"pending", "approved", "revoked"})
EXECUTOR_TRANSPORTS = frozenset({"local-poll", "mesh-r4"})
# Two-clock discipline (Amd 2 §6): these thresholds read ONLY executor
# clocks (executors.last_seen); the ARCH-7 reaper reads only assignment
# clocks. Initial values per the АРХКОМ-4 verdict: online ≤ 2 min,
# stale 2–10 min, offline > 10 min. Server-documented constants — the API
# exposes them in GET /api/executors meta so clients never hardcode.
PRESENCE_ONLINE_S = 120.0
PRESENCE_STALE_S = 600.0

# Roster-host-binding-cleanup (2026-10-18): an owner-disabled executor whose
# report clock is older than this leaves the DEFAULT roster view — the row
# is ARCHIVED. ARCHIVED IS COMPUTED ON READ, NEVER STORED: the registry
# ``state`` is the OWNER identity lifecycle (pending→approved→revoked,
# ADR 0009 Amd 2), an age fact must not collapse into it; a stored flag
# would need a sweeper writer + an un-archive writer — exactly the DB
# mutation the two-clock discipline forbids. The flag un-computes itself on
# any fresh heartbeat or re-enable; data is never deleted and
# GET /api/executors keeps serving the row (the registry page is the
# un-archive path: flip enabled back on). The threshold rides the list
# ``meta.archive`` so clients read it, never hardcode it.
ARCHIVE_AFTER_DISABLED_S = 14 * 86400.0


def executor_archived(row: dict[str, Any]) -> bool:
    """The aged-out disabled verdict: enabled=0 AND a report clock older
    than ARCHIVE_AFTER_DISABLED_S.

    A NEVER-reported row (``last_seen=''``) is NOT archived — «never
    spoke» and «went silent» are different facts, and the synthetic bridge
    legs (the hermes executor) carry an empty clock by design while very
    much alive through their bridge. An unparsable last_seen fails open
    (age 0 → not archived): archiving requires POSITIVE proof of age, the
    same discipline as ``_age_seconds``."""
    if row.get("enabled") not in (0, False, None):
        return False
    last_seen = row.get("last_seen", "")
    if not last_seen:
        return False
    return _age_seconds(last_seen) > ARCHIVE_AFTER_DISABLED_S


def executor_lifecycle_status(row: dict[str, Any]) -> dict[str, Any]:
    """Connection lifecycle for the UXE-2 honest-status contract (design
    dictionary 07a §4 — the replacement for the dead «не проверено» chip).

    Computed ON READ from facts the board already persists — no new
    columns, no cron, no outbound pings (outbound-only architecture: the
    board cannot probe an agent; verify = the age of its last report).
    Inputs and their 07a mapping:

    - ``state``   — registry lifecycle: pending → awaiting-approval /
      disabled (enabled=0) / revoked; the approved+enabled path is
      decided by the report clock below.
    - ``last_seen`` — the last report the poller made (idle queue poll,
      /heartbeat, /discovery, kora scan — every authenticated leg ticks
      the same clock): fresh ≤ PRESENCE_ONLINE_S → online; up to
      PRESENCE_STALE_S → silent; beyond (or never) → offline.
    - ``since`` — the timestamp of the FACT the state rests on (the
      report clock for connection states, registered_at for
      awaiting-approval). ``last_report_age_s`` is '' when no report
      exists yet (honest absence, never a fake 0).

    07a coverage: provisioning / awaiting-approval / awaiting-first-report
    / online / silent / offline / disabled / revoked — provisioning is
    emitted by the ENROLLMENT-side helper (it needs the provision_jobs
    table; see ``enrollment_lifecycle_status``). ``next_action`` names
    the owner-facing step the UI layer renders.

    ``reason`` distinguishes the two silent-ish states the dictionary
    separates («ждёт первый доклад» vs «молчит»): an approved+enabled
    executor with NO report yet is ``awaiting-first-report``, one that
    stopped reporting is ``silent``.
    """
    registry_state = row.get("state", "pending")
    last_seen = row.get("last_seen", "")
    next_action = ""
    if registry_state == "revoked":
        state, since, reason = "revoked", row.get("updated_at", ""), "revoked"
        next_action = "re-register the host if access should be restored"
    elif registry_state == "pending":
        # 07a «Ждёт одобрения»: a PENDING row is exactly that, regardless
        # of enabled (the column defaults to 0 pre-approval — the pill the
        # owner acts on is the approval decision, not the routing switch).
        state, since, reason = "awaiting-approval", row.get(
            "registered_at", ""), "pending"
        next_action = "review the registration and approve or revoke it"
    elif row.get("enabled") == 0 or row.get("enabled") is False:
        # Owner routing kill-switch — 07a «Выключен владельцем». Reports
        # may keep arriving (enabled only stops task routing), so the
        # report age stays visible under the state.
        state, reason = "disabled", "enabled=false"
        since = last_seen or row.get("updated_at", "")
        next_action = "re-enable the executor to receive tasks"
    elif not last_seen:
        state, since, reason = "awaiting-first-report", row.get(
            "registered_at", ""), "no report yet"
        next_action = ("the agent usually reports within minutes — check "
                       "the service and host connectivity if it stays quiet")
    else:
        age = _age_seconds(last_seen)
        if age <= PRESENCE_ONLINE_S:
            state, reason = "online", "last report fresh"
            next_action = ""
        elif age <= PRESENCE_STALE_S:
            state, reason = "silent", "no report in the stale corridor"
            next_action = ("no reports for a few minutes — check the host "
                           "connection and the agent service")
        else:
            state, reason = "offline", "no report beyond the offline threshold"
            next_action = ("check the host and the agent service — the last "
                           "report is far behind")
        since = last_seen
    status: dict[str, Any] = {
        "state": state,
        "since": since,
        "last_report_age_s": "",
        "reason": reason,
        "next_action": next_action,
    }
    if last_seen:
        status["last_report_age_s"] = int(max(0.0, _age_seconds(last_seen)))
    return status


class ExecutorError(Exception):
    """Base class for executor-registry violations (ARCH-9)."""


class ExecutorNotFoundError(ExecutorError):
    """Unknown executor id (HTTP 404 upstream)."""


class ExecutorConflictError(ExecutorError):
    """Registry invariant violation — duplicate name (HTTP 409 upstream)."""


class ExecutorStateError(ExecutorError):
    """Illegal registry-state transition (HTTP 409 upstream). ``revoked``
    is terminal: a revoked secret must not be resurrected by re-approval —
    re-registration is the path (kill-switch semantics, Amd 2 §5)."""


class ExecutorQuotaError(ExecutorError):
    """Open-pending registry quota exhausted (HTTP 429 upstream — a
    resource guard, same class as rate limits, not a conflict)."""


# F5 (security review PR #18): a machine-token holder can mint pending
# registrations without a total cap (the 10/60s/IP limiter bounds pace,
# not volume). Cap the OPEN pending backlog; approving/revoking/deleting
# frees quota. Constant, not config — it is an abuse ceiling, not a
# deployment knob.
EXECUTOR_PENDING_CAP = 20


# Harness dictionary (wave 3C): nomination-hygiene constants. The name
# pattern keeps the value safe everywhere it lands (rules/conditions,
# audit payloads, URLs, UI) — lowercase [a-z0-9] head, then [a-z0-9._-].
HARNESS_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,59}$")
# Board-mirror wave dictionary act (2026-10-28, owner-approved): the four
# MODEL-SERVER surfaces the agent's probe leg attributes discovery rows to
# (host-intake spec §3.3.4 — the fixed loopback probe table). The agent
# emits ``source: probe`` rows whose ``harness`` carries the probe SOURCE
# slug (agent-discovery §3.2); §3.11 forbids a silent carve-out — the
# slugs must be CONSCIOUS dictionary members, not ad-hoc pass-throughs.
# Seeded with a marking note so the UI renders them honestly as
# model-server surfaces (not CLI harnesses). Unknown OTHER names stay
# dropped + audited — discovery never auto-extends the dictionary.
MODEL_SERVER_HARNESS_SEEDS: dict[str, str] = {
    "ollama": "model-server surface — anonymous loopback probe (GET /api/tags:11434)",
    "lmstudio": "model-server surface — anonymous loopback probe (GET /v1/models:1234)",
    "llama-server": "model-server surface — anonymous loopback probe (GET /v1/models:8080)",
    "vllm": "model-server surface — anonymous loopback probe (GET /v1/models:8000)",
}


# --------------------------------------------------- credential-shape detector
# The board-side SECOND line of the leak discipline (agent-discovery §3.8/
# §3.11, security-verdict H4): the agent's names-only validator should have
# dropped credential-shaped strings BEFORE marshal; anything that still
# arrives is an INCIDENT, not data — the row/entry is dropped (never
# stored) and `models.credential_leak_suspected` is audited. The payload
# carries the FIELD name and value-derived metadata (length + truncated
# SHA-256) — NEVER the value itself (mask-first: CWE-538; the truncated
# fingerprint is the only material-derived artifact the verdict allows to
# persist). INGEST path only — never a read-time filter (mf3 §2-I).
#
# Shape classes (AGW-25 §3.8, verbatim families): token prefixes at string
# start, long hex runs, base64-ish runs, key-shaped assignments. The
# base64-ish class is deliberately PUNCTUATION-FREE (a continuous
# [A-Za-z0-9+/=]{40,} run) so hyphen-structured model ids
# («deepseek-ai/DeepSeek-R1-Distill-Qwen-32B») split into short word runs
# and never trip a false positive; a real secret is one continuous run.
# Prefixes are stored LOWERCASE and matched against the lowercased value
# (agent-discovery §3.8, draft.6: the comparison is case-INSENSITIVE —
# lowercase «akia…» and uppercase «AKIA…» are equal; the agent lowercases
# once before the prefix match). The dictionary extends additively (§7) —
# the board's superset of the spec's seed list is that extension.
_CRED_TOKEN_PREFIXES = (
    "sk-", "sk-ant-", "ghp_", "gho_", "ghu_", "ghs_", "github_pat_",
    "xoxb-", "xoxp-", "xoxa-", "xoxr-", "xapp-", "glpat-", "akia", "asia",
    "aiza", "shpat_", "shpss_", "hf_", "gsk_",
)
_CRED_HEX_RUN_RE = re.compile(r"[0-9a-fA-F]{20,}")
# The base64url alphabet (§3.8 draft.6): `-` and `_` join `+`/`=` —
# URL-safe base64 tokens no longer slip between the runs.
_CRED_B64_RUN_RE = re.compile(r"[A-Za-z0-9+/_=-]{40,}")
# JWT shape (§3.8 draft.6): starts with `eyJ` — the base64url of the
# JWT-header opening `{"` — and carries ≥ 1 dot (the header.payload.…
# form). Dot-split segment lengths are deliberately NOT checked: this
# class is independent of the b64 threshold so a JWT with segments
# shorter than 40 still trips (the literal `eyJ` is case-sensitive —
# base64url is case-sensitive and `{"` encodes to exactly these bytes).
_CRED_JWT_PREFIX = "eyJ"
# Long mixed run (§3.8 draft.6): ≥ 32 contiguous [A-Za-z0-9_-] — mixed
# alphanumeric secrets that fall short of the hex/b64 thresholds.
_CRED_MIXED_RUN_RE = re.compile(r"[A-Za-z0-9_-]{32,}")
_CRED_KEY_ASSIGN_RE = re.compile(
    r"(?i)\b(api[_-]?key|apikey|access[_-]?token|auth[_-]?token|token|"
    r"secret|password|passwd|bearer)\b\s*[:=]\s*\S")
# Token prefixes IN an embedded position (a base_url path/query carrying
# «/sk-…» or «?key=ghp_…» — the URL fields are scanned values too, gate 2
# §2 amendment 2's board-side mirror) and inside free text («key: sk-…» in
# a note). The prefix must sit at the string start or right after a
# structural boundary — URL punctuation, whitespace, quotes, colon — so
# hyphenated words inside legitimate ids («risk-based», «desk-check»)
# never trip it. Case-insensitive like the start-anchored class (§3.8
# draft.6).
_CRED_PREFIX_BOUNDARY_RE = re.compile(
    r"(?:^|[\s\"'(/?&=:])"
    + r"(?:" + "|".join(re.escape(p) for p in _CRED_TOKEN_PREFIXES) + r")",
    re.IGNORECASE)


def looks_like_credential(value: str) -> bool:
    """True when the string carries a credential SHAPE — the §3.8 class
    list (draft.6), ONE list with the agent's names-only validator: a
    token prefix (case-insensitive, prefix only), an eyJ-prefixed dotted
    JWT, a ≥20 hex run, a ≥40 base64url run, a ≥32 mixed [A-Za-z0-9_-]
    run, or a key-shaped assignment. A conservative fail-closed
    classifier: an exotic false positive costs one advisory discovery
    row (dropped LOUDLY — incident + audit, the value never stores; a
    legitimate long hash-like model id may take that road and that is
    the documented SAFE direction); a false negative would put material
    into the mirror."""
    s = (value or "").strip()
    if not s:
        return False
    ls = s.lower()
    return (ls.startswith(_CRED_TOKEN_PREFIXES)
            or _CRED_PREFIX_BOUNDARY_RE.search(s) is not None
            or (s.startswith(_CRED_JWT_PREFIX) and "." in s)
            or _CRED_HEX_RUN_RE.search(s) is not None
            or _CRED_B64_RUN_RE.search(s) is not None
            or _CRED_MIXED_RUN_RE.search(s) is not None
            or _CRED_KEY_ASSIGN_RE.search(s) is not None)


def credential_fingerprint(value: str) -> dict[str, Any]:
    """Value-derived metadata for the incident payload: length + truncated
    SHA-256. The value itself NEVER rides the audit (red line 9)."""
    digest = hashlib.sha256((value or "").encode("utf-8")).hexdigest()
    return {"value_len": len(value or ""), "value_sha12": digest[:12]}


# The frozen v4 surface vocabulary (agent-discovery §2): ``metal`` |
# ``distrobox:<name>`` | ``pod:<name>``. Models/MCP rows are structurally
# attributed to a surface from THIS vocabulary; unknown values are
# dictionary drops (§3.11), never auto-extended.
_EXEC_ENV_RE = re.compile(
    r"^metal$|^distrobox:[A-Za-z0-9][A-Za-z0-9._-]{0,59}$"
    r"|^pod:[A-Za-z0-9][A-Za-z0-9._-]{0,59}$")


def exec_env_known(value: str) -> bool:
    """True when the value is a legal v4 surface spelling."""
    return bool(_EXEC_ENV_RE.match((value or "").strip()))


# Red line §4.5 board-side (security-verdict §4; host-intake §3.3.6 —
# «OQ-4 amendment 2 applies board-side too»): the mirror ingest applies
# the base_url grammar the AGENT is bound to, for symmetry of the trust
# boundary — the board never trusts the wire to have redacted. Query,
# fragment and userinfo are ALWAYS stripped (scheme://authority[/path]);
# a URL carrying userinfo or a credential-shaped query-param NAME is
# OMITTED entirely (the row's other facts stay) — a SHORT secret defeats
# every shape regex, so the structural grammar is the authoritative line,
# the shape detector only the second one. Unparsable/authority-less →
# omit, never guess (the §3.4 honest-absence rule).
_CRED_URL_PARAM_NAMES = frozenset({
    "key", "token", "api_key", "apikey", "api-key", "access_token",
    "access-token", "access_key", "password", "passwd", "secret", "auth",
    "authorization", "credential", "session_key", "sig", "signature",
})
_BASE_URL_MAX = 200


def redact_base_url(value: str) -> str:
    """Board-side §3.3.6 grammar for an agent-posted ``base_url``. Returns
    '' (omit) for anything unparsable, authority-less, non-http(s),
    userinfo-bearing or credential-param-bearing; otherwise the
    normalized scheme://authority[/path] with query/fragment stripped."""
    s = (value or "").strip()
    if not s:
        return ""
    try:
        parts = urllib.parse.urlsplit(s)
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return ""
    if "@" in parts.netloc:   # userinfo (user:pass@host) — omit entirely
        return ""
    try:
        query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    except ValueError:
        query = []
    if any(name.strip().lower() in _CRED_URL_PARAM_NAMES
           for name, _ in query):
        return ""
    authority = parts.netloc
    path = parts.path.rstrip("/")
    out = f"{parts.scheme.lower()}://{authority}{path}"
    return out[:_BASE_URL_MAX]
# Dictionary ceiling: a sane select list and a junk-abuse bound. A cap hit
# is a 422 (entry validation), not a 429 — the dictionary is not a rate
# resource, it is a form the owner controls.
HARNESS_MAX_COUNT = 64


# ---------------------------------------------- specialist slug normalization
# Loop S-step 1 (verdict card loop-verification-board-agents, 2026-10-22):
# nominations died on display names — a card declared «@GCW: Tech Lead»
# while the executor roster (and every poller's local allowlist) speaks the
# slug ``gcw-tech-lead``. The wire payload must carry the slug, so the
# normalization happens ONCE, at mint time, in the store — every downstream
# consumer (poller allowlists, routing annotation, hook conditions) sees the
# canonical form; the raw display name survives in the audit event
# (``specialist_raw``) and in the honest-miss journal for names that do not
# normalize at all.
_GCW_COLON_PREFIX_RE = re.compile(r"^@?\s*gcw\s*:", re.IGNORECASE)
_SPECIALIST_SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9._-]{0,59})$")


def normalize_specialist(name: str) -> str:
    """Display name → specialist slug, or '' when it does not normalize.

    Transformation (verdict fixtures): lowercase; a leading «@GCW:» /
    «gcw:» token is cut (colon required — «@gcw-product-architect» must
    keep its ``gcw-`` head); further leading '@' signs are cut; whitespace
    runs collapse to single hyphens; edge hyphens are stripped. The «@GCW:»
    token NAMES the gcw namespace (the GCW delegate syntax «@GCW: Tech
    Lead» denotes the agent ``gcw-tech-lead``), so the ``gcw-`` head is
    restored when the explicit namespace form is used and the remainder
    lacks it — the canonical form the roster capabilities and every
    poller's local allowlist speak. A bare display name («Tech Lead») is
    never given a head it did not claim — matching stays head-insensitive
    instead (specialist_matches). The result must satisfy the same shape
    as :data:`HARNESS_NAME_RE` (lowercase [a-z0-9] head, then
    [a-z0-9._-]) — anything else (Cyrillic names, punctuation junk)
    returns '' and the caller keeps the raw name plus a journal entry: an
    unknown name is never silently dropped.
    """
    s = (name or "").strip()
    if not s:
        return ""
    gcw_ns = _GCW_COLON_PREFIX_RE.match(s) is not None
    s = _GCW_COLON_PREFIX_RE.sub("", s, count=1).lstrip("@").strip()
    s = re.sub(r"\s+", "-", s.lower()).strip("-")
    if not _SPECIALIST_SLUG_RE.fullmatch(s):
        return ""
    if gcw_ns and not s.startswith("gcw-"):
        s = f"gcw-{s}"
    return s


def specialist_matches(declared: str, capability: str) -> bool:
    """Case/prefix-insensitive specialist ↔ capability match (routing).

    Both sides go through :func:`normalize_specialist`; a match is the
    exact slug equality, or equality under the single ``gcw-`` head
    («Tech Lead» → ``tech-lead`` matches the roster capability
    ``gcw-tech-lead``). When either side does not normalize, the match
    falls back to honest raw equality — never a fuzzy substring.
    """
    raw_d, raw_c = (declared or "").strip(), (capability or "").strip()
    if not raw_d or not raw_c:
        return False
    d, c = normalize_specialist(raw_d), normalize_specialist(raw_c)
    if not d or not c:
        return raw_d == raw_c
    return d == c or c == f"gcw-{d}" or d == f"gcw-{c}"


class HarnessError(Exception):
    """Base class for harness-dictionary violations (wave 3C)."""


class HarnessNotFoundError(HarnessError):
    """Unknown harness name (HTTP 404 upstream)."""


class HarnessConflictError(HarnessError):
    """Duplicate harness name (HTTP 409 upstream)."""


class HarnessInUseError(HarnessError):
    """Harness still referenced by an executor, an active assignment or an
    automation rule — deletion refused (HTTP 409 upstream). History
    (terminal assignments, journal rows) deliberately does NOT block:
    it is archival and stays verbatim."""


class HarnessQuotaError(HarnessError):
    """Dictionary ceiling reached (HTTP 422 upstream — entry validation,
    same class as a bad name, not a rate guard)."""


def presence_from_last_seen(last_seen: str) -> str:
    """Computed presence (Amd 2 §6): ``online`` when last_seen is younger
    than PRESENCE_ONLINE_S, ``stale`` up to PRESENCE_STALE_S, ``offline``
    beyond — never-heartbeated (``''``) included. Reads only the executor
    clock; never persisted."""
    if not last_seen:
        return "offline"
    age = _age_seconds(last_seen)
    if age <= PRESENCE_ONLINE_S:
        return "online"
    if age <= PRESENCE_STALE_S:
        return "stale"
    return "offline"


# ------------------------------------------------------------- pairing (CV-7)
# ADR 0012: QR pairing + device tokens (mnd_). The pairing code is a
# 128-bit urlsafe single-use secret with a 3-minute TTL; the DB keeps ONLY
# its sha256 (hash-only, ADR §5/§10.1). Device tokens share the
# hash-only discipline (sha256, no salt — the token is 192-bit random,
# unsalted sha256 is the ADR-ratified choice and matches executors).
PAIRING_TTL_S = 180.0                 # one TTL for code/QR/verify (§6)
PAIRING_VERIFY_DIGITS = 4             # anti-mistake screen check (§3.5)
DEVICE_MAX_ACTIVE = 5                 # ≤5 active device sessions (§5)
# Owner override 2026-09-23 (ADR 0012 Amendment §A.7 — revocation-first):
# ONE sliding window for every device class. The scope v1 short control
# window (7 d) is RETIRED — the compromise answer is the instant kill-switch
# (DELETE /api/devices/{id}) plus per-device granular grants, not an
# auto-expiry clock that the owner cannot reason about. The hard 90-day cap
# is unchanged.
DEVICE_SLIDING_TTL_S = 30 * 86400.0   # sliding expiry while active (§5)
DEVICE_HARD_TTL_S = 90 * 86400.0      # absolute cap regardless of activity
DEVICE_TOKEN_PREFIX = "mnd_"
DEVICE_SCOPES = ("read", "control")   # v0 read; v1 adds control (Amendment)
# Per-device grants (ADR 0012 Amendment §A.7, owner directive 2026-09-23
# «пользователь-администратор сам определяет кому сколько и куда»): the
# MUTATION granules a device may exercise. Reads (the _DEVICE_READ_ROUTES
# set in app.py) are open to every VALID device — no granule, global read
# always; the hard-deny families stay closed regardless of grants. The
# list is EXTENSIBLE by design: append here + add the route rows to
# _DEVICE_GRANT_ROUTES in app.py; older rows simply never carry the new
# name until the owner grants it.
DEVICE_GRANTS = ("tasks", "reports", "inbox", "notifications")
# Wire/storage forms of the grants set (device_sessions.grants column):
# ''   — column default, "never provisioned": the boot migration fills
#        control rows with the full set; anything else stays fail-closed
#        read-only.
# '[]' — EXPLICITLY empty: the owner revoked every granule; the boot
#        migration must never re-grant it (the whole point of revoke-all).
# Otherwise a JSON array in DEVICE_GRANTS canonical order (deduped).
DEVICE_GRANTS_UNSET = ""
DEVICE_GRANTS_EMPTY = "[]"


def normalize_device_grants(
        grants: list[str] | tuple[str, ...] | None) -> str:
    """Canonical storage form of a grants set: dedupe + DEVICE_GRANTS order,
    json-encoded. Unknown names are the CALLER's problem (the API validates;
    the store normalizes whatever survives)."""
    wanted = set(grants or [])
    return json.dumps([g for g in DEVICE_GRANTS if g in wanted])


def grants_from_stored(raw: str | None) -> list[str]:
    """Parse the grants column into the public list. ''/'[]'/garbage all
    answer [] — fail-closed to reads-only, never fail-open."""
    if not raw or raw == DEVICE_GRANTS_EMPTY:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    return [g for g in DEVICE_GRANTS if g in parsed]
PAIRING_STATES = frozenset({
    "created", "scanned", "confirmed", "issued", "expired", "revoked",
})
# Pairing states that can still move (TTL-sweep candidates).
PAIRING_LIVE_STATES = ("created", "scanned", "confirmed")


class PairingError(Exception):
    """Base class for pairing-lifecycle violations (ADR 0012)."""


class PairingNotFoundError(PairingError):
    """Unknown pairing id or code (HTTP 404 upstream — never distinguishes
    the two on the unauthenticated exchange leg)."""


class PairingStateError(PairingError):
    """Illegal pairing-state transition (HTTP 409 upstream; on the exchange
    leg the handler re-reads the row and answers by its CURRENT state)."""


class PairingExpiredError(PairingError):
    """Pairing past its TTL or already consumed (HTTP 410 upstream)."""


class DeviceError(Exception):
    """Base class for device-session violations (ADR 0012 §5)."""


class DeviceNotFoundError(DeviceError):
    """Unknown device id (HTTP 404 upstream)."""


class DeviceQuotaError(DeviceError):
    """≤5-active-device quota exhausted (HTTP 409 upstream — the owner must
    choose explicitly; auto-eviction is FORBIDDEN by ADR §5)."""


class AccountError(Exception):
    """Base class for login+password account violations (ME-080)."""


class AccountExistsError(AccountError):
    """Username already registered (HTTP 409 upstream — case-insensitive:
    usernames are normalized to lowercase at the boundary)."""


# ---------------------------------------------------- enrollment (ADR 0009 Amd 2 §4 supplement)
# One-time registration tokens for REMOTE executors (rented VPS): the owner
# mints an ``mne_``-prefixed secret from the UI; the executor presents it on
# POST /api/executors and receives its own executor_secret. Scope is
# REGISTRATION ONLY — a leaked token yields at most one PENDING executor the
# owner must still approve (never the machine loop). Mirror of the pairing
# pattern (ADR 0012): hash-only storage, single TTL, single-use CAS, audit
# without material. The plaintext exists exactly once, in the POST response.
ENROLLMENT_TTL_S = 900.0              # 15 min: ssh/copy-paste slack (design §11-2)
ENROLLMENT_TOKEN_PREFIX = "mne_"
ENROLLMENT_MAX_LIVE = 3               # live (created) tokens; 4th → 409, NO auto-revoke
ENROLLMENT_STATES = frozenset({"created", "used", "expired", "revoked"})
ENROLLMENT_LIVE_STATES = ("created",)  # TTL-sweep candidates


class EnrollmentError(Exception):
    """Base class for enrollment-token lifecycle violations."""


class EnrollmentNotFoundError(EnrollmentError):
    """Unknown enrollment id (HTTP 404 upstream — the ui leg only; the
    registration leg answers 401 for an unknown bearer, never 404)."""


class EnrollmentStateError(EnrollmentError):
    """Illegal enrollment-state transition (HTTP 409 on the ui revoke leg;
    HTTP 410 on the registration leg — the token is spent/dead)."""


class EnrollmentQuotaError(EnrollmentError):
    """Live (created) enrollment tokens at ENROLLMENT_MAX_LIVE (HTTP 409 —
    the owner revokes or waits for TTL; auto-revoke is FORBIDDEN)."""


def _iso_in(seconds: float, now: datetime | None = None) -> str:
    """UTC ISO stamp ``seconds`` into the future (TTL arithmetic helper)."""
    base = now or datetime.now(timezone.utc)
    return (base + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def _iso_past(ts: str, now: datetime | None = None) -> bool:
    """Has an ISO stamp already passed? Corrupt/empty values fail CLOSED
    (an unparsable expiry must not resurrect a dead session)."""
    try:
        t = datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return True
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t <= (now or datetime.now(timezone.utc))


# --------------------------------------------------- automation (SCHED-1 S1)
# ADR 0013 §2: scheduler & hooks — S1 is CONTRACTS ONLY (no engine, no
# loops, no ECA — those are S2 behind the T2 gate). Automation is a
# separate domain answering "when / in response to what", composed with
# (never merged into) the executor routing chain.
SCHEDULE_TRIGGER_KINDS = frozenset({"interval", "time-of-day"})
HOOK_ACTIONS = frozenset({"create_assignment", "notify"})
# Server constant (ADR 0013 §2/C-3): the closed set of hook source events.
# Structurally excludes `automation.*` (anti-loop layer 2) and heartbeat
# events (per-tick noise ban, Amd 2 §7).
HOOK_EVENT_WHITELIST = frozenset({
    "task.moved",
    "assignment.failed",
    "assignment.expired",
    "task.validation-timeout",   # WF-1 (future emitter)
    "executor.offline",          # notify-only per SCHED-1 §5 (enforced below)
})
RULE_CONDITION_OPS = frozenset({"eq", "ne", "in"})
# Condition sources (ADR 0013 §3): origin classes a rule may listen to.
# ``automation`` is NOT a member and can never be allowlisted — structural
# anti-loop layer 1. ``machine`` for create_assignment is an explicit
# per-rule owner opt-in, audited old→new.
HOOK_SOURCE_ORIGINS = frozenset({"ui", "server", "machine"})
# Action-dependent defaults (SE А-1, АРХКОМ-5): notify hears every origin
# except automation; create_assignment only ui/server.
HOOK_SOURCE_DEFAULTS: dict[str, tuple[str, ...]] = {
    "notify": ("machine", "server", "ui"),
    "create_assignment": ("server", "ui"),
}
# ADR 0013 §2: interval triggers must be >= 60 s (422 below that).
SCHEDULE_MIN_INTERVAL_S = 60.0
SCHEDULE_MAX_INTERVAL_S = 366 * 24 * 3600   # 1 year cap: bigger values overflow datetime arithmetic
SCHEDULE_DEFAULT_MAX_RUNS_PER_DAY = 4
SCHEDULE_DEFAULT_COOLDOWN_S = 300
# ADR 0013 §6 starting values: per-rule default 4/day lives in-row; the
# global daily cap lives in board_meta (the S2 engine executes it).
AUTOMATION_ENABLED_META_KEY = "automation.enabled"
AUTOMATION_CAP_META_KEY = "automation.cap.global_per_day"
AUTOMATION_DEFAULT_GLOBAL_CAP = 10  # ADR 0013 §6 starting value

# Condition field allowlist (SCHED-1 H3 / ADR 0013 §3): STRUCTURED fields
# only — never free text (spec, report bodies, notes). A None enum means
# "closed set impossible" (free string value, length-capped); every other
# field carries its dictionary so the UI form is a triple of selects over
# server data (Frontend blocker, АРХКОМ-5).
RULE_CONDITION_FIELD_ENUMS: dict[str, tuple[str, ...] | None] = {
    "col": tuple(TASK_COLUMNS),
    "status": tuple(sorted(TASK_STATUSES)),
    "state": tuple(sorted(ASSIGNMENT_STATES)),
    "env": tuple(sorted(VALID_ENVS)),
    "priority": tuple(sorted(TASK_PRIORITIES)),
    "transport": tuple(sorted(EXECUTOR_TRANSPORTS)),
    "project": None,
    "specialist": None,
    "executor_id": None,
    # "harness" joins via _condition_field_enums() — its enum is the LIVE
    # harnesses TABLE (wave 3C; callers pass harness_names()).
}


def _condition_field_enums(
        harness_enum: tuple[str, ...] | frozenset[str],
) -> dict[str, tuple[str, ...] | None]:
    """The FULL condition-field dictionary — the static table plus the
    harness enum (the live ``harnesses`` table, passed by the caller).
    Single source for BOTH the CRUD validation and the /status
    meta-dictionary, so the UI form can never offer a field the validator
    would reject."""
    enums = dict(RULE_CONDITION_FIELD_ENUMS)
    enums["harness"] = tuple(sorted(harness_enum))
    return enums
_RULE_MAX_NAME = 120
_RULE_MAX_CONDITION_CLAUSES = 8
_RULE_MAX_IN_VALUES = 16
_RULE_MAX_PAYLOAD_JSON = 4096


class AutomationError(Exception):
    """Base class for automation-domain violations (ADR 0013)."""


class RuleNotFoundError(AutomationError):
    """Unknown rule id (HTTP 404 upstream)."""


class AutomationValidationError(AutomationError):
    """Rule payload violates a contract (HTTP 422 upstream) — includes
    duplicate names (S1 AC: name-duplicate answers 422, not 409)."""


_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
# ISO-8601 duration subset: P[nW][nD][T[nH][nM][n[.]S]] — weeks/days/hours/
# minutes/seconds only (no Y/M: calendar-ambiguous). At least one component
# required; T requires at least one time component after it.
_ISO_DURATION_RE = re.compile(
    r"^P(?!$)(?:(\d+)W)?(?:(\d+)D)?"
    r"(?:T(?!$)(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?$")


def parse_iso8601_duration(value: str) -> float:
    """ISO-8601 duration (P…T… subset, see _ISO_DURATION_RE) → seconds.

    Raises AutomationValidationError on anything else — garbage must 422 at
    the CRUD boundary (ADR 0013 §2), never reach the S2 tick loop."""
    m = _ISO_DURATION_RE.fullmatch((value or "").strip())
    if not m or not any(m.groups()):
        raise AutomationValidationError(
            f"invalid ISO-8601 duration: {value!r} "
            "(expected e.g. 'PT15M', 'PT1H30M', 'P1D', 'P2W')")
    w, d, h, mi, s = (float(g) if g else 0.0 for g in m.groups())
    seconds = w * 7 * 86400 + d * 86400 + h * 3600 + mi * 60 + s
    if seconds <= 0:
        raise AutomationValidationError(
            f"duration must be positive: {value!r}")
    return seconds


def _validate_hhmm(value: str, what: str) -> str:
    v = (value or "").strip()
    if not _HHMM_RE.fullmatch(v):
        raise AutomationValidationError(
            f"invalid {what}: {value!r} (expected 'HH:MM' UTC, 00:00–23:59)")
    return v


def _validate_window(window_from: Any, window_to: Any) -> tuple[str | None, str | None]:
    """NULL/'' = always (the S1 default); otherwise both ends must be valid
    'HH:MM' UTC — a half-open pair is ambiguous and therefore 422."""
    def norm(v: Any) -> str | None:
        if v is None or v == "":
            return None
        if not isinstance(v, str):
            raise AutomationValidationError(
                f"window value must be a 'HH:MM' string, got {type(v).__name__}")
        return _validate_hhmm(v, "window value")
    wf, wt = norm(window_from), norm(window_to)
    if (wf is None) != (wt is None):
        raise AutomationValidationError(
            "window_from/window_to must be set together "
            "(both empty = run window always)")
    return wf, wt


def validate_condition(
        raw: Any, harness_enum: tuple[str, ...] | frozenset[str],
) -> list[dict[str, Any]]:
    """Normalize + validate a hook condition [{field, op, value}] against
    the closed allowlist (422 at CRUD time, not at fire time — ADR 0013
    §2). Structured fields only; values checked against the field's enum
    when one exists (the UI form has no free-text condition input).
    ``harness_enum`` is the LIVE harness-dictionary snapshot from the
    caller (wave 3C — hooks validate against the table, not the seed)."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise AutomationValidationError("condition must be a list of clauses")
    if len(raw) > _RULE_MAX_CONDITION_CLAUSES:
        raise AutomationValidationError(
            f"condition: max {_RULE_MAX_CONDITION_CLAUSES} clauses")
    enums = _condition_field_enums(harness_enum)
    out: list[dict[str, Any]] = []
    for item in raw:
        if (not isinstance(item, dict)
                or set(item) != {"field", "op", "value"}):
            raise AutomationValidationError(
                f"condition clause must be exactly {{field, op, value}}: "
                f"{item!r}")
        field, op, value = item["field"], item["op"], item["value"]
        if field not in enums:
            raise AutomationValidationError(
                f"unknown condition field: {field!r}; allowed: "
                f"{sorted(enums)}")
        if op not in RULE_CONDITION_OPS:
            raise AutomationValidationError(
                f"unknown condition op: {op!r}; allowed: "
                f"{sorted(RULE_CONDITION_OPS)}")
        enum = enums[field]
        values: list[str]
        if op == "in":
            if (not isinstance(value, list) or not value
                    or len(value) > _RULE_MAX_IN_VALUES):
                raise AutomationValidationError(
                    f"op 'in' needs a non-empty list (max "
                    f"{_RULE_MAX_IN_VALUES}) as value")
            values = value
        else:
            values = [value]
        checked: list[str] = []
        for v in values:
            if not isinstance(v, str) or not v.strip():
                raise AutomationValidationError(
                    f"condition values must be non-empty strings: {v!r}")
            v = v.strip()[:_RULE_MAX_NAME]
            if enum is not None and v not in enum:
                raise AutomationValidationError(
                    f"condition value {v!r} is not in the '{field}' "
                    f"dictionary: {list(enum)}")
            if v not in checked:
                checked.append(v)
        out.append({"field": field, "op": op,
                    "value": sorted(checked) if op == "in" else checked[0]})
    return out


def validate_source_allowlist(raw: Any, action: str) -> list[str]:
    """Origin allowlist for a hook. ``None`` → the action-dependent default
    (SE А-1). ``automation`` can never be allowlisted (anti-loop); machine
    for create_assignment is the owner's explicit, audited opt-in."""
    if action not in HOOK_ACTIONS:
        raise AutomationValidationError(
            f"unknown action: {action!r}; allowed: {sorted(HOOK_ACTIONS)}")
    if raw is None:
        return list(HOOK_SOURCE_DEFAULTS[action])
    if not isinstance(raw, list) or not raw:
        raise AutomationValidationError(
            "source_allowlist must be a non-empty list of origins "
            f"{sorted(HOOK_SOURCE_ORIGINS)}")
    out: list[str] = []
    for o in raw:
        if not isinstance(o, str) or o not in HOOK_SOURCE_ORIGINS:
            raise AutomationValidationError(
                f"unknown source origin: {o!r}; allowed: "
                f"{sorted(HOOK_SOURCE_ORIGINS)} ('automation' can never be "
                "allowlisted)")
        if o not in out:
            out.append(o)
    return sorted(out)


def _compute_next_run(trigger_kind: str, trigger_value: str,
                      now: datetime | None = None) -> str:
    """Server-side schedule-clock write (ADR 0013 §2): the next due moment
    from ``now``. interval → now + duration; time-of-day → the next UTC
    occurrence (strictly after now). Inputs are pre-validated upstream —
    this function is the single recompute point for POST/PATCH/enable."""
    now = now or datetime.now(timezone.utc)
    if trigger_kind == "interval":
        seconds = parse_iso8601_duration(trigger_value)
        if seconds < SCHEDULE_MIN_INTERVAL_S:
            raise AutomationValidationError(
                f"interval must be >= {int(SCHEDULE_MIN_INTERVAL_S)}s, "
                f"got {trigger_value!r}")
        return (now + timedelta(seconds=seconds)).isoformat(timespec="seconds")
    hh, mm = _validate_hhmm(trigger_value, "trigger_value").split(":")
    candidate = now.replace(hour=int(hh), minute=int(mm),
                            second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate.isoformat(timespec="seconds")


def _bump_iso_second(ts: str) -> str:
    """+1 s on an ISO timestamp — the manual-run collision walk (see
    run_schedule_now)."""
    return (datetime.fromisoformat(ts)
            + timedelta(seconds=1)).isoformat(timespec="seconds")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS board_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    id           TEXT PRIMARY KEY,
    col          TEXT NOT NULL CHECK (col IN ('backlog','validating','open','in-progress','blocked','resolved','done')),
    position     INTEGER NOT NULL DEFAULT 0,
    title        TEXT NOT NULL,
    summary      TEXT NOT NULL DEFAULT '',
    spec         TEXT NOT NULL DEFAULT '',
    agents       TEXT NOT NULL DEFAULT '[]',
    specialists  TEXT NOT NULL DEFAULT '[]',
    env          TEXT NOT NULL DEFAULT 'unknown' CHECK (env IN ('cluster','laptop','local','cloud','unknown')),
    project      TEXT NOT NULL DEFAULT '',
    memory_ids   TEXT NOT NULL DEFAULT '[]',
    mnemos_tags  TEXT NOT NULL DEFAULT '[]',
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       TEXT NOT NULL,
    kind     TEXT NOT NULL,
    task_id  TEXT,
    payload  TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS memory_groups (
    name        TEXT PRIMARY KEY,
    title       TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_servers (
    name         TEXT PRIMARY KEY,
    url          TEXT NOT NULL,
    group_name   TEXT NOT NULL DEFAULT 'default',
    description  TEXT NOT NULL DEFAULT '',
    enabled      INTEGER NOT NULL DEFAULT 1,
    state        TEXT NOT NULL DEFAULT 'idle' CHECK (state IN ('idle','paused','syncing','error')),
    token_ref    TEXT NOT NULL DEFAULT '',
    sort_order   INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS profile_cache (
    specialist TEXT PRIMARY KEY,
    updated_at TEXT NOT NULL,
    json       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notifications (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'system' CHECK (category IN ('system','work')),
    title    TEXT NOT NULL,
    message  TEXT NOT NULL DEFAULT '',
    task_id  TEXT,
    read     INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS group_log (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       TEXT NOT NULL,
    group_name TEXT NOT NULL,
    action   TEXT NOT NULL,
    detail   TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS server_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT NOT NULL,
    server     TEXT NOT NULL,
    action     TEXT NOT NULL,
    detail     TEXT NOT NULL DEFAULT ''
);
-- W5 (ROADMAP-v2 §5, mesh federation): mesh nodes as observable board
-- entities. base_url is the node's metrics/healthz address (host:port);
-- GET {base_url}/healthz needs NO token, so there is deliberately no
-- token column here — a mesh node must not hold board-class secrets
-- (ADR 0009 Amd 2). Additive table riding the _SCHEMA executescript —
-- NO SEED_VERSION bump (the seed check wipes tasks, not registries).
CREATE TABLE IF NOT EXISTS mesh_nodes (
    name         TEXT PRIMARY KEY,
    base_url     TEXT NOT NULL,
    description  TEXT NOT NULL DEFAULT '',
    enabled      INTEGER NOT NULL DEFAULT 1,
    sort_order   INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_col ON tasks (col, position);
CREATE INDEX IF NOT EXISTS idx_notifications_task ON notifications (task_id);
CREATE INDEX IF NOT EXISTS idx_events_id ON events (id);
CREATE INDEX IF NOT EXISTS idx_server_log ON server_log (server, id);
CREATE TABLE IF NOT EXISTS task_reports (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    TEXT NOT NULL,
    kind       TEXT NOT NULL CHECK (kind IN ('intermediate','final')),
    agent      TEXT NOT NULL DEFAULT '',
    body       TEXT NOT NULL,
    superseded INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_task_reports_task ON task_reports (task_id, id);
CREATE TABLE IF NOT EXISTS task_inbox (
    memory_id         TEXT PRIMARY KEY,
    server            TEXT NOT NULL,
    project           TEXT NOT NULL DEFAULT '',
    title             TEXT NOT NULL,
    excerpt           TEXT NOT NULL DEFAULT '',
    tags              TEXT NOT NULL DEFAULT '[]',
    priority          TEXT NOT NULL DEFAULT 'normal',
    specialist        TEXT NOT NULL DEFAULT '',
    source_created_at TEXT NOT NULL DEFAULT '',
    last_seen         TEXT NOT NULL,
    adopted_task_id   TEXT,
    edits             TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS task_assignments (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id             TEXT NOT NULL,
    specialist          TEXT NOT NULL DEFAULT '',
    harness             TEXT NOT NULL DEFAULT 'zcode',
    state               TEXT NOT NULL DEFAULT 'queued'
                        CHECK (state IN ('queued','claimed','running','done',
                                         'failed','cancelled','expired')),
    created_by          TEXT NOT NULL DEFAULT 'owner',
    claimed_by          TEXT,
    claim_token         TEXT,
    note                TEXT NOT NULL DEFAULT '',
    spec_snapshot       TEXT NOT NULL DEFAULT '',
    spec_hash           TEXT NOT NULL DEFAULT '',
    executor_id         TEXT NOT NULL DEFAULT '',
    claimed_by_executor TEXT NOT NULL DEFAULT '',
    topics              TEXT NOT NULL DEFAULT '[]',
    -- Loop S-step 3 (transport retries): attempts = completed requeues;
    -- not_before = ISO stamp until which the claim CAS refuses (backoff).
    -- '' = immediately claimable (default for every pre-existing row).
    attempts            INTEGER NOT NULL DEFAULT 0,
    not_before          TEXT NOT NULL DEFAULT '',
    created_at          TEXT NOT NULL,
    claimed_at          TEXT,
    started_at          TEXT,
    heartbeat_at        TEXT,
    finished_at         TEXT
);
CREATE INDEX IF NOT EXISTS idx_task_assignments_state ON task_assignments (state, id);
CREATE INDEX IF NOT EXISTS idx_task_assignments_task ON task_assignments (task_id, id);
-- PR #13 review P3a: the ≤1-active-assignment-per-task invariant becomes
-- STRUCTURAL. A partial unique index rejects a second queued/claimed/
-- running row for the same task even if the create-side check is ever
-- bypassed; create_assignment maps the IntegrityError to 409.
CREATE UNIQUE INDEX IF NOT EXISTS idx_task_assignments_active_task
ON task_assignments (task_id) WHERE state IN ('queued','claimed','running');
-- ARCH-9: executor registry (pending → approved → revoked). secret_hash is
-- sha256(executor_secret) — the plaintext secret exists exactly once, in
-- the register response. last_seen is the presence clock; NOTHING writes
-- it except authenticated presence ticks (the sweeper only reads).
CREATE TABLE IF NOT EXISTS executors (
    id             TEXT PRIMARY KEY,
    name           TEXT NOT NULL UNIQUE,
    harness        TEXT NOT NULL,
    host           TEXT NOT NULL DEFAULT '',
    transport      TEXT NOT NULL DEFAULT 'local-poll'
                   CHECK (transport IN ('local-poll','mesh-r4')),
    capabilities   TEXT NOT NULL DEFAULT '[]',
    version        TEXT NOT NULL DEFAULT '',
    discovered     TEXT NOT NULL DEFAULT '[]',
    enabled        INTEGER NOT NULL DEFAULT 0,
    state          TEXT NOT NULL DEFAULT 'pending'
                   CHECK (state IN ('pending','approved','revoked')),
    secret_hash    TEXT NOT NULL DEFAULT '',
    last_seen      TEXT NOT NULL DEFAULT '',
    registered_via TEXT NOT NULL DEFAULT '',
    registered_at  TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
-- Harness dictionary (wave 3C, design 2026-09-22 §C): the OWNER-MANAGED
-- registry that replaced the closed KNOWN_HARNESSES nomination gate. The
-- constant survives as the SEED (inserted once, when the table is empty —
-- seeding on empty preserves owner deletions across restarts). Additive
-- IF NOT EXISTS, no SEED_VERSION bump (task_assignments precedent). The
-- gates (registration, enrollment hint, assignment create, automation
-- payloads, rule condition enum) all read THIS table; launching is still
-- gated by the poller's local allowlist (A3) — the dictionary only rules
-- nomination hygiene on the board.
CREATE TABLE IF NOT EXISTS harnesses (
    name      TEXT PRIMARY KEY,
    added_at  TEXT NOT NULL,
    added_via TEXT NOT NULL DEFAULT 'seed',
    note      TEXT NOT NULL DEFAULT ''
);
-- Provisioner jobs (wave 4, design blocks A/B/D — variant α): the board
-- drives an INSTALL-TIME SSH channel to connect a remote machine and run
-- the frozen bootstrap one-liner there. NO SECRET COLUMNS, EVER: the
-- enrollment token and the ssh credentials live only in the worker's
-- task context (transit-only invariant); this table is the job's
-- progress/verdict record. Steps is a JSON array of human-readable
-- progress lines. A live job found at board start is failed
-- (provisioner.restarted) — the in-memory token context died with the
-- old process.
CREATE TABLE IF NOT EXISTS provision_jobs (
    id            TEXT PRIMARY KEY,
    host          TEXT NOT NULL,
    port          INTEGER NOT NULL DEFAULT 22,
    auth_kind     TEXT NOT NULL,
    key_fingerprint TEXT NOT NULL DEFAULT '',
    host_key_fingerprint TEXT NOT NULL DEFAULT '',
    harness_hint  TEXT NOT NULL DEFAULT '',
    board_url_for_host TEXT NOT NULL DEFAULT '',
    enrollment_id TEXT NOT NULL DEFAULT '',
    state         TEXT NOT NULL DEFAULT 'queued'
                  CHECK (state IN ('queued','connecting','installing',
                                   'watching','done','failed')),
    error_code    TEXT NOT NULL DEFAULT '',
    steps         TEXT NOT NULL DEFAULT '[]',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
-- Host-key pins (TOFU + re-pin): one pin per host:port identity (P2-1:
-- different ports are DIFFERENT endpoints with different keys — the old
-- host-only PK let port 2222 silently inherit port 22's trust). Written
-- by the first successful connect (audit provisioning.host_key_pinned)
-- or by the owner's explicit re-pin (audit provisioning.host_key_repinned,
-- old→new in the payload). NEVER a secret.
CREATE TABLE IF NOT EXISTS provision_host_pins (
    host        TEXT NOT NULL,
    port        INTEGER NOT NULL DEFAULT 22,
    fingerprint TEXT NOT NULL,
    pinned_at   TEXT NOT NULL,
    PRIMARY KEY (host, port)
);
-- SCHED-1 S1 (ADR 0013 §2): automation contracts — additive only, no
-- SEED_VERSION bump (task_assignments precedent). Three tables:
-- schedules/hooks (the rules) + launches (the append-only journal).
-- ``enabled DEFAULT 0``: creation is disabled; enablement is a separate
-- audited action (rule.toggled) — there is NO second pause column.
-- ``next_run_at`` is written by the server only (POST/PATCH/enable
-- recompute from now); the S1 manual run-now deliberately does NOT touch
-- it (schedule-clock family belongs to the tick, ADR 0013 §7).
CREATE TABLE IF NOT EXISTS schedules (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    name             TEXT NOT NULL UNIQUE,
    enabled          INTEGER NOT NULL DEFAULT 0,
    target_kind      TEXT NOT NULL DEFAULT 'task'
                     CHECK (target_kind IN ('task')),
    task_id          TEXT NOT NULL,
    specialist       TEXT NOT NULL,
    harness          TEXT NOT NULL DEFAULT 'zcode',
    executor_id      TEXT NOT NULL DEFAULT '',
    trigger_kind     TEXT NOT NULL
                     CHECK (trigger_kind IN ('interval','time-of-day')),
    trigger_value    TEXT NOT NULL,
    window_from      TEXT,
    window_to        TEXT,
    max_runs_per_day INTEGER NOT NULL DEFAULT 4,
    cooldown_s       INTEGER NOT NULL DEFAULT 300,
    next_run_at      TEXT,
    last_run_at      TEXT,
    created_by       TEXT NOT NULL DEFAULT 'owner',
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
-- "on" and "trigger" are SQLite keywords — quoted everywhere they appear.
-- condition/source_allowlist/action_payload are JSON TEXT validated at the
-- CRUD boundary (422, never at fire time). budget = per-rule launches/day.
CREATE TABLE IF NOT EXISTS hooks (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    name             TEXT NOT NULL UNIQUE,
    enabled          INTEGER NOT NULL DEFAULT 0,
    "on"             TEXT NOT NULL,
    condition        TEXT NOT NULL DEFAULT '[]',
    source_allowlist TEXT NOT NULL DEFAULT '[]',
    action           TEXT NOT NULL
                     CHECK (action IN ('create_assignment','notify')),
    action_payload   TEXT NOT NULL DEFAULT '{}',
    cooldown_s       INTEGER NOT NULL DEFAULT 300,
    budget           INTEGER NOT NULL DEFAULT 4,
    created_by       TEXT NOT NULL DEFAULT 'owner',
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
-- Append-only launch journal. rule_name is a SNAPSHOT: the journal stays
-- readable after rule surgery. Idempotency via TWO partial unique indexes
-- (SE deltas, АРХКОМ-5): a schedule occurrence is (rule_id, run_at); a
-- hook firing is (rule_id, event_id) — the monotonic audit-row id, not a
-- second timestamp. Manual run-now shares the schedule key: run_at is the
-- click time, bumped +1 s on a same-second collision (bounded walk).
CREATE TABLE IF NOT EXISTS launches (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    rule_id       INTEGER NOT NULL,
    rule_kind     TEXT NOT NULL CHECK (rule_kind IN ('schedule','hook')),
    rule_name     TEXT NOT NULL,
    run_at        TEXT NOT NULL,
    event_id      INTEGER,
    "trigger"     TEXT NOT NULL CHECK ("trigger" IN ('tick','manual','event')),
    origin        TEXT NOT NULL DEFAULT '',
    decision      TEXT NOT NULL
                  CHECK (decision IN ('launched','skipped','missed')),
    reason        TEXT NOT NULL DEFAULT '',
    assignment_id INTEGER,
    attempted_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_launches_rule ON launches (rule_kind, rule_id, id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_launches_schedule_run
ON launches (rule_id, run_at) WHERE rule_kind='schedule';
CREATE UNIQUE INDEX IF NOT EXISTS idx_launches_hook_event
ON launches (rule_id, event_id) WHERE rule_kind='hook';
-- CV-7 (ADR 0012): QR pairing requests. code_hash is sha256(code) — the
-- code itself is NEVER stored (hash-only, §5/§10.1); it exists exactly
-- once, in the POST /api/pairing 201 response. verify is 4 digits for the
-- trusted-side screen check — it is NOT a secret (§3.5) but never rides
-- SSE/notifications. source_ip is bound by the FIRST exchange (§3.1).
-- Additive tables riding the _SCHEMA executescript — NO SEED_VERSION bump
-- (mesh_nodes/task_assignments precedent).
CREATE TABLE IF NOT EXISTS pairing_requests (
    id           TEXT PRIMARY KEY,
    code_hash    TEXT NOT NULL,
    verify       TEXT NOT NULL,
    state        TEXT NOT NULL DEFAULT 'created'
                 CHECK (state IN ('created','scanned','confirmed','issued','expired','revoked')),
    scope        TEXT NOT NULL DEFAULT 'read',
    created_by   TEXT NOT NULL DEFAULT 'owner',
    device_name  TEXT NOT NULL DEFAULT '',
    source_ip    TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL,
    scanned_at   TEXT NOT NULL DEFAULT '',
    confirmed_at TEXT NOT NULL DEFAULT '',
    expires_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pairing_code_hash ON pairing_requests (code_hash);
-- Enrollment (ADR 0009 Amd 2 §4 supplement, 2026-09-22): one-time
-- registration tokens for REMOTE executors. token_hash is sha256 of the
-- mne_-prefixed secret — the plaintext exists exactly once, in the
-- POST /api/executors/enrollment 201 response. Single-use: the CAS
-- created→used rides the SAME transaction as the executor INSERT (the
-- design contract — a rolled-back registration never burns a token).
-- used_ip/executor_id are written by that CAS for the owner's approve-time
-- review. Additive table riding the _SCHEMA executescript — NO SEED_VERSION
-- bump (pairing_requests/task_assignments precedent).
CREATE TABLE IF NOT EXISTS enrollment_tokens (
    id           TEXT PRIMARY KEY,
    token_hash   TEXT NOT NULL,
    label        TEXT NOT NULL DEFAULT '',
    harness_hint TEXT NOT NULL DEFAULT '',
    name_hint    TEXT NOT NULL DEFAULT '',
    state        TEXT NOT NULL DEFAULT 'created'
                 CHECK (state IN ('created','used','expired','revoked')),
    created_by   TEXT NOT NULL DEFAULT 'owner',
    created_at   TEXT NOT NULL,
    expires_at   TEXT NOT NULL,
    used_at      TEXT NOT NULL DEFAULT '',
    used_ip      TEXT NOT NULL DEFAULT '',
    executor_id  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_enrollment_token_hash ON enrollment_tokens (token_hash);
-- CV-7 (ADR 0012 §5): paired device sessions. token_hash is sha256 of the
-- mnd_-prefixed token — plaintext exists exactly once, in the exchange 200
-- response. expires_at is the SLIDING 30-day clock (refreshed on every
-- validated request); hard_expires_at is the absolute 90-day cap that
-- activity can never push out. last_seen mirrors last_seen_at (the raw
-- request stamp; naming parity with the executors registry). grants is the
-- per-device JSON granule set (Amendment §A.7): '' = never provisioned
-- (the boot migration fills control rows), '[]' = owner revoked all.
CREATE TABLE IF NOT EXISTS device_sessions (
    id              TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    scope           TEXT NOT NULL DEFAULT 'read',
    grants          TEXT NOT NULL DEFAULT '',
    token_hash      TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    last_seen_at    TEXT NOT NULL DEFAULT '',
    expires_at      TEXT NOT NULL DEFAULT '',
    hard_expires_at TEXT NOT NULL,
    state           TEXT NOT NULL DEFAULT 'active'
                     CHECK (state IN ('active','expired','revoked')),
    ua              TEXT NOT NULL DEFAULT '',
    ip              TEXT NOT NULL DEFAULT '',
    last_seen       TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_device_sessions_token ON device_sessions (token_hash);
-- KORA slice 1 (ADR 0019 rev.2): the DERIVED session registry. PK
-- (executor_id, native_id) — the registry is derived from what enrolled
-- executors already carry, never synced from a registration ceremony;
-- the pair IS the carrier (x-kora-registry). The host invariant is
-- executors-side (host is bound by enrollment, never self-asserted) —
-- this table trusts the executor_id FK shape; loud host-conflict
-- resolution belongs to the slice-3 send path, not to visibility.
-- Additive IF NOT EXISTS riding the _SCHEMA executescript — NO
-- SEED_VERSION bump (task_assignments/device_sessions precedent).
-- The scanner owns upserts; the board never writes harness stores.
-- preview_* mirror the scanner's LAST scan; the serving path re-clamps
-- and re-redacts through server/kora/redaction.py (single choke-point)
-- regardless of what landed here — the board DB is untrusted input.
-- T004 (hermes bridge slice 1): the harness enum gains 'hermes' — the
-- board pulls session listings from the LIVE hermes API server (server/
-- hermes_client.py, ClusterIP svc) and upserts them under the RESERVED
-- synthetic executor id 'hermes' (KORA_HERMES_EXECUTOR_ID: hermes has no
-- enrolled executor — the registry PK pair stays (executor_id, native_id)
-- with the native hermes session id, never a generated surrogate).
-- Additive enum extension: NEW databases get the widened CHECK directly;
-- existing ones are rebuilt by _migrate_kora_hermes_harness (SQLite cannot
-- ALTER a CHECK constraint — the table is copied on boot once, idempotent
-- via the sqlite_master DDL probe). NO SEED_VERSION bump.
CREATE TABLE IF NOT EXISTS kora_sessions (
    executor_id       TEXT NOT NULL,
    native_id         TEXT NOT NULL,
    harness           TEXT NOT NULL CHECK (harness IN ('zcode','vscode','pi','hermes')),
    project           TEXT NOT NULL DEFAULT '',
    cwd               TEXT NOT NULL DEFAULT '',
    state             TEXT NOT NULL DEFAULT 'idle'
                      CHECK (state IN ('live','idle','dead')),
    origin            TEXT NOT NULL DEFAULT 'local'
                      CHECK (origin IN ('relay','local')),
    steerable         INTEGER NOT NULL DEFAULT 0,
    started_at        TEXT NOT NULL DEFAULT '',
    last_activity_at  TEXT NOT NULL DEFAULT '',
    preview           TEXT NOT NULL DEFAULT '',
    first_seen_at     TEXT NOT NULL,
    last_scan_at      TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (executor_id, native_id)
);
CREATE INDEX IF NOT EXISTS idx_kora_sessions_scan
ON kora_sessions (executor_id, last_scan_at);
-- ME-062 (agents-ui-spec §2/§4): the AGENT-authored session-fact mirror —
-- which specialist children worked a task, per the executor's discovery
-- report. ADVISORY (the agent is the source, the board stores+serves);
-- deliberately SEPARATE from kora_sessions (ADR 0019 frozen contracts
-- untouched — this table carries task-linkage, kora rows never did).
-- PK mirrors the Kora glue id '{executor_id}:{native_id}' so the task
-- card's deep-link needs no translation.
-- T004: this harness CHECK stays ('zcode','vscode','pi') — session FACTS
-- are agent-discovery rows (executor-hosted harnesses); hermes runs in
-- the k3s cluster without an enrolled executor, nothing reports facts.
CREATE TABLE IF NOT EXISTS task_session_facts (
    executor_id      TEXT NOT NULL,
    native_id        TEXT NOT NULL,
    task_id          TEXT NOT NULL,
    harness          TEXT NOT NULL CHECK (harness IN ('zcode','vscode','pi')),
    specialist       TEXT NOT NULL DEFAULT '',
    path             TEXT NOT NULL DEFAULT '',
    tool_calls       INTEGER NOT NULL DEFAULT 0,
    duration_s       INTEGER NOT NULL DEFAULT 0,
    started_at       TEXT NOT NULL DEFAULT '',
    ended_at         TEXT NOT NULL DEFAULT '',
    parent_native_id TEXT NOT NULL DEFAULT '',
    first_seen_at    TEXT NOT NULL,
    reported_at      TEXT NOT NULL,
    PRIMARY KEY (executor_id, native_id)
);
CREATE INDEX IF NOT EXISTS idx_task_session_facts_task
ON task_session_facts (task_id, reported_at);
-- ME-080 (owner directive 2026-10-01, login+password entry; ADR 0014 stays
-- authoritative for the ui-token session): local ACCOUNTS. The FIRST
-- account becomes the board owner (owner verdict 07k §10-аддендум);
-- later registration stays closed unless the deploy flag
-- VESMARO_ALLOW_REGISTRATION=1 opens it (member accounts). password_hash
-- is an ALGO-PREFIXED scrypt envelope ('scrypt$N$r$p$salthex$hashhex',
-- server/security.py) — never plaintext, never a bare digest; the algo
-- field is the argon2id upgrade seam. Additive IF NOT EXISTS riding the
-- _SCHEMA executescript — NO SEED_VERSION bump (task_session_facts
-- precedent).
CREATE TABLE IF NOT EXISTS accounts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL DEFAULT 'owner'
                  CHECK (role IN ('owner','member')),
    created_at    TEXT NOT NULL,
    last_login_at TEXT NOT NULL DEFAULT ''
);
-- ME-080 password SESSIONS: server-side rows (revocable, unlike the
-- stateless vesmaro_ui token-cookie). token_hash = sha256 of the
-- token_urlsafe(32) cookie value — plaintext exists exactly once, in the
-- Set-Cookie at login/register (device_sessions precedent). expires_at
-- is the SLIDING idle clock (6h, the owner's ratified ADR-0014
-- amendment; refreshed by the same throttled reissue the vesmaro_ui
-- cookie rides). Additive — NO SEED_VERSION bump.
CREATE TABLE IF NOT EXISTS auth_sessions (
    token_hash  TEXT PRIMARY KEY,
    account_id  INTEGER NOT NULL REFERENCES accounts (id) ON DELETE CASCADE,
    created_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL,
    ua          TEXT NOT NULL DEFAULT '',
    ip          TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_auth_sessions_account
ON auth_sessions (account_id);
-- ME-080 recovery codes: ONE-TIME login codes per account (the
-- "lost my password" second factor). code_hash is the SAME algo-prefixed
-- scrypt envelope as accounts.password_hash (server/security.py) — the
-- plaintext code exists exactly ONCE, in the generation 200 response
-- (the pairing-code §2.1 discipline). used_at follows the
-- enrollment_tokens style: '' = never used (the ACTIVE set), a stamp =
-- consumed (login) or invalidated (rotation supersedes the whole
-- previous set — regeneration IS revocation). Additive IF NOT EXISTS
-- riding the _SCHEMA executescript — NO SEED_VERSION bump (accounts
-- precedent).
CREATE TABLE IF NOT EXISTS recovery_codes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts (id) ON DELETE CASCADE,
    code_hash  TEXT NOT NULL,
    created_at TEXT NOT NULL,
    used_at    TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_recovery_codes_account
ON recovery_codes (account_id, used_at);
-- Models fleet MF2 (security-verdict H1): the provider credential REGISTRY
-- — METADATA ONLY. The credential material itself never lands here: it
-- lives in a 0600 file under VESMARO_SECRETS_DIR (one file per
-- credential_ref, outside the data dir). fingerprint = SHA-256(material)
-- [:12hex] — the only material-derived artifact allowed to persist
-- (verdict §1 H1); credential_ref names the vault file so DELETE can
-- unlink it. status facts: fingerprint IS NULL ⇒ the key is not set
-- (the roster's «не подключён» slot); slot_rejected_at IS the MF3
-- `rejected` slot state (provider.use.rejected — a provider 401), it is
-- cleared by an ok call or a rotation (the §3 slot machine); grants
-- NEVER move the key slot. last_used_at ticks from ok use events.
-- Additive IF NOT EXISTS riding the _SCHEMA executescript — NO
-- SEED_VERSION bump (accounts precedent).
CREATE TABLE IF NOT EXISTS model_providers (
    provider_key   TEXT PRIMARY KEY,
    base_url       TEXT NOT NULL,
    fingerprint    TEXT,
    credential_ref TEXT,
    created_at     TEXT NOT NULL,
    rotated_at     TEXT NOT NULL DEFAULT '',
    last_used_at   TEXT NOT NULL DEFAULT '',
    slot_rejected_at TEXT NOT NULL DEFAULT ''
);
-- MF3 sharing grants (threat model §1, discovery-contract §1): OWNER-side
-- authority records (credential_ref, selector, enabled). The selector
-- names ONE spine entity — selector_kind 'host' (a registry host name)
-- or 'executor' (the harness@host identity of a registered executor);
-- write-time validation refuses unknown targets (never auto-extend).
-- Grants are owner-write-only (ui-token); executor tokens never write
-- them (verdict red line 6). added_via/created_by are the H4 audit
-- fields; the credential_ref must exist in the provider registry at
-- write time (authority without material is dead — the DELETE-credential
-- cascade disables the provider's grants).
CREATE TABLE IF NOT EXISTS model_grants (
    id             TEXT PRIMARY KEY,
    provider_key   TEXT NOT NULL,
    credential_ref TEXT NOT NULL,
    selector_kind  TEXT NOT NULL CHECK (selector_kind IN ('host','executor')),
    selector_value TEXT NOT NULL,
    enabled        INTEGER NOT NULL DEFAULT 1,
    added_via      TEXT NOT NULL DEFAULT 'ui',
    created_by     TEXT NOT NULL DEFAULT 'ui',
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL DEFAULT '',
    UNIQUE (provider_key, selector_kind, selector_value)
);
CREATE INDEX IF NOT EXISTS idx_model_grants_provider
    ON model_grants (provider_key);
-- MF3 per-request use-audit (threat model §4): ONE row per proxied
-- request. The field set is EXACTLY the §4 contract — prompt/completion
-- content, headers (either direction), the credential or its
-- Authorization header and URLs never enter ANY column (CWE-538, ASVS
-- V7). Retention: 90 days OR 50k rows per provider, whichever first —
-- pruned at insert time (log_model_use).
CREATE TABLE IF NOT EXISTS model_use_audit (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    ts                    TEXT NOT NULL,
    principal             TEXT NOT NULL,
    provider_key          TEXT NOT NULL,
    credential_fingerprint TEXT NOT NULL DEFAULT '',
    model_id              TEXT NOT NULL DEFAULT '',
    outcome               TEXT NOT NULL,
    status_code           INTEGER NOT NULL DEFAULT 0,
    latency_bucket        TEXT NOT NULL DEFAULT '',
    req_bytes             INTEGER NOT NULL DEFAULT 0,
    resp_bytes            INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_model_use_provider
    ON model_use_audit (provider_key, id);
"""

# WF-1 table-rebuild target (Store._rebuild_tasks_for_wf1): the full
# CURRENT tasks shape with the 7-column CHECK. SQLite cannot ALTER a CHECK
# constraint, so widening tasks.col goes create-new → copy → swap-names.
_TASKS_WF1_DDL = """
CREATE TABLE tasks_new (
    id               TEXT PRIMARY KEY,
    col              TEXT NOT NULL CHECK (col IN ('backlog','validating','open','in-progress','blocked','resolved','done')),
    position         INTEGER NOT NULL DEFAULT 0,
    title            TEXT NOT NULL,
    summary          TEXT NOT NULL DEFAULT '',
    spec             TEXT NOT NULL DEFAULT '',
    agents           TEXT NOT NULL DEFAULT '[]',
    specialists      TEXT NOT NULL DEFAULT '[]',
    env              TEXT NOT NULL DEFAULT 'unknown' CHECK (env IN ('cluster','laptop','local','cloud','unknown')),
    project          TEXT NOT NULL DEFAULT '',
    memory_ids       TEXT NOT NULL DEFAULT '[]',
    mnemos_tags      TEXT NOT NULL DEFAULT '[]',
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    archived         INTEGER NOT NULL DEFAULT 0,
    status           TEXT NOT NULL DEFAULT 'open',
    archived_from    TEXT NOT NULL DEFAULT '',
    priority         TEXT NOT NULL DEFAULT 'normal',
    validating_since TEXT NOT NULL DEFAULT ''
)
"""
# Column order shared by the rebuild's INSERT … SELECT (source table has
# every column except validating_since — the ALTER below has not run yet).
_TASK_COLUMNS_FULL = (
    "id", "col", "position", "title", "summary", "spec", "agents",
    "specialists", "env", "project", "memory_ids", "mnemos_tags",
    "created_at", "updated_at", "archived", "status", "archived_from",
    "priority",
)
_TASKS_BACKUP_WF1 = "tasks_backup_wf1"

# Bumped on incompatible seed layout changes; reseed wipes user edits.
# Single source of truth: server/seed.py (imported lazily to avoid a cycle).
def _seed_version() -> str:
    from .seed import SEED_VERSION
    return SEED_VERSION


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _human_view(summary: str, spec: str) -> str:
    """ME-078 human-channel projection of a task: normalized summary+spec.

    Pure derived cache over the RAW channel (``summary``/``spec`` stay the
    single source of truth the model channel reads verbatim — the A2
    assignment-snapshot invariant is untouched). Empty parts drop out; the
    deterministic text normalizer (server/textnorm.py) does the rest.
    """
    parts = [p for p in ((summary or "").strip(), (spec or "").strip()) if p]
    return _normalize_text("\n\n".join(parts)) if parts else ""


def _loads(raw: str) -> list[Any]:
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return []


def _age_seconds(created_at: str) -> float:
    """Seconds elapsed since ``created_at`` (BE-12 edit window).

    All store-written timestamps are timezone-aware ISO strings; a naive or
    unparsable value (legacy/manual row) is treated as UTC / age 0 — the
    window fails OPEN (a corrupt timestamp must not permanently lock a
    task's content)."""
    try:
        created = datetime.fromisoformat(created_at)
    except (TypeError, ValueError, AttributeError):
        return 0.0
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - created).total_seconds()


class Store:
    """Thread-safe SQLite wrapper. One connection per call — cheap and safe
    for the single-digit request rates this board sees."""

    def __init__(self, path: str | Path) -> None:
        self._path = str(path)
        self._lock = threading.Lock()
        Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as db:
            db.executescript(_SCHEMA)
            self._migrate_device_scope_v1(db)
            self._migrate_device_grants_v1(db)
            self._migrate_kora_hermes_harness(db)
            self._migrate(db)
            self._seed_if_empty(db)
            self._seed_harnesses(db)
            # AFTER the empty-table seed: the one-time dictionary act must
            # not make a fresh table look non-empty (that would suppress
            # the full seed above).
            self._seed_model_server_harnesses(db)

    def _migrate_device_scope_v1(self, db: sqlite3.Connection) -> None:
        """Scope v1 data migration (ADR 0012 Amendment, archcom
        2026-09-23): every ACTIVE read-scope device session flips to
        `control` IN PLACE — already-paired devices gain board mutations
        without re-pairing and without re-issuing tokens (the hash-only
        rows stay valid; the owner's ruling: «управление — центральная
        фишка vesma-eyes; лишать управления подключённое через QR
        устройство глупо и бессмысленно»).

        Idempotent: a second boot finds no active `read` rows and writes
        nothing (the UPDATE is its own completion marker). Revoked and
        expired sessions keep their historical scope — the audit trail
        must not be rewritten for sessions that can never act again.
        Deliberately NO SEED_VERSION bump (additive-evolution rule: the
        seed check WIPES tasks on a version change). The DB column
        DEFAULT stays 'read' — fail-safe for any INSERT that bypasses
        the store; new pairings default to control at the STORE layer
        (create_pairing_request)."""
        cur = db.execute(
            "UPDATE device_sessions SET scope='control' "
            "WHERE state='active' AND scope='read'")
        if cur.rowcount:
            self._log(db, "device.scope-migrated", None,
                      {"migrated": cur.rowcount, "to": "control"})

    def _migrate_device_grants_v1(self, db: sqlite3.Connection) -> None:
        """Per-device grants migration (ADR 0012 Amendment §A.7, owner
        directive 2026-09-23 «давать и забирать доступы к компонентам по
        подключенным устройствам»): every ACTIVE control-scope row still on
        the unprovisioned sentinel (grants='') gains the FULL granule set —
        byte-for-byte the rights control had under the scope table, so the
        owner-visible behavior of an already-paired phone does not change
        under its feet. (Boot order: the v1 scope migration has ALREADY
        flipped active read rows to control by the time this runs, so an
        active row is control here by construction; revoked/expired rows
        keep whatever they have — dead sessions are audit history, not
        callers.)

        '' vs '[]' is the load-bearing distinction: an owner who revoked
        ALL granules (PUT /grants with []) leaves '[]', which this UPDATE
        never matches — revoke-all survives every reboot. Idempotent:
        second boot finds no '' control rows, writes nothing. Deliberately
        NO SEED_VERSION bump (additive-evolution rule)."""
        cols = {r["name"] for r in db.execute(
            "PRAGMA table_info(device_sessions)").fetchall()}
        if "grants" not in cols:
            # Additive ALTER for pre-grants databases (same rule as every
            # _migrate column: DEFAULT '' covers the existing rows, the
            # data migration below fills the live control ones).
            db.execute(
                "ALTER TABLE device_sessions "
                "ADD COLUMN grants TEXT NOT NULL DEFAULT ''")
        full = normalize_device_grants(DEVICE_GRANTS)
        cur = db.execute(
            "UPDATE device_sessions SET grants=? "
            "WHERE state='active' AND scope='control' AND grants=?",
            (full, DEVICE_GRANTS_UNSET))
        if cur.rowcount:
            self._log(db, "device.grants-migrated", None,
                      {"migrated": cur.rowcount, "grants": DEVICE_GRANTS})

    def _migrate_kora_hermes_harness(self, db: sqlite3.Connection) -> None:
        """T004 hermes-bridge slice 1: widen the kora_sessions harness
        CHECK ('zcode','vscode','pi' → +'hermes') on databases bootstrapped
        BEFORE the enum extension. SQLite cannot ALTER a CHECK constraint:
        the table is rebuilt the copy-swap way, once, guarded by a
        sqlite_master DDL probe (idempotent — second boot finds the new
        DDL and writes nothing). Deliberately NO SEED_VERSION bump
        (additive-evolution rule; the seed check wipes tasks).

        Row fidelity: * is a column-list copy, every column survives
        verbatim; FK/deferred constraints are not defined on this table
        (the PK pair is the carrier). The LEFT-join readers
        (store.kora_sessions/kora_session) keep working unchanged —
        the swap is invisible to them."""
        ddl = db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' "
            "AND name='kora_sessions'").fetchone()
        if ddl is None:
            # Fresh-boot path: _SCHEMA above has not created the table yet
            # ... actually it HAS (the executescript runs before the
            # migrations) — None here means a foreign schema; stay honest
            # and skip (the CHECK probes below will fail loudly in tests).
            return
        if "'hermes'" in (ddl["sql"] or ""):
            return  # migrated (or fresh schema) — nothing to do
        db.execute("ALTER TABLE kora_sessions RENAME TO kora_sessions_old")
        try:
            db.execute(
                """CREATE TABLE kora_sessions (
                    executor_id       TEXT NOT NULL,
                    native_id         TEXT NOT NULL,
                    harness           TEXT NOT NULL
                        CHECK (harness IN ('zcode','vscode','pi','hermes')),
                    project           TEXT NOT NULL DEFAULT '',
                    cwd               TEXT NOT NULL DEFAULT '',
                    state             TEXT NOT NULL DEFAULT 'idle'
                        CHECK (state IN ('live','idle','dead')),
                    origin            TEXT NOT NULL DEFAULT 'local'
                        CHECK (origin IN ('relay','local')),
                    steerable         INTEGER NOT NULL DEFAULT 0,
                    started_at        TEXT NOT NULL DEFAULT '',
                    last_activity_at  TEXT NOT NULL DEFAULT '',
                    preview           TEXT NOT NULL DEFAULT '',
                    first_seen_at     TEXT NOT NULL,
                    last_scan_at      TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (executor_id, native_id)
                )""")
            db.execute(
                """INSERT INTO kora_sessions
                   SELECT * FROM kora_sessions_old""")
            db.execute("DROP TABLE kora_sessions_old")
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_kora_sessions_scan "
                "ON kora_sessions (executor_id, last_scan_at)")
            self._log(db, "kora.hermes-harness-migrated", None,
                      {"added": "hermes"})
        except BaseException:
            # Restore the rename so a failed boot leaves the original
            # table in place under its original name (no half-swapped
            # DB state; the owner sees the boot error, not a corrupt DB).
            db.execute("DROP TABLE IF EXISTS kora_sessions")
            db.execute(
                "ALTER TABLE kora_sessions_old RENAME TO kora_sessions")
            raise

    def _conn(self) -> sqlite3.Connection:
        db = sqlite3.connect(self._path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA foreign_keys=ON")
        return db

    # ------------------------------------------------------------------ meta
    # Harnesses are EXECUTION ENVIRONMENTS (zcode, hermes, pi, copilot,
    # claude-code, ...). GCW roles like "gcw-tech-lead" are SPECIALISTS,
    # never agents. Since wave 3C this set is the SEED of the harnesses
    # TABLE (owner-managed via /api/harnesses); every nomination gate reads
    # the table (harness_names / _harness_names_db), never this constant.
    KNOWN_HARNESSES = frozenset({
        "zcode", "hermes", "pi", "copilot", "claude-code", "cursor",
        "aider", "continue", "cline", "windsurf",
    } | MODEL_SERVER_HARNESS_SEEDS.keys())

    def _seed_harnesses(self, db: sqlite3.Connection) -> None:
        """Seed the harness dictionary exactly once — when the table is
        still empty. INSERT OR IGNORE keeps the boot idempotent; seeding
        ONLY on empty preserves owner deletions across restarts (the
        dictionary is owner-managed since wave 3C, deleted seeds must not
        resurrect). The four model-server surfaces carry their marking
        note (MODEL_SERVER_HARNESS_SEEDS — the board-mirror wave's
        owner-approved dictionary act: the agent attributes ``source:
        probe`` discovery rows to these slugs)."""
        count = db.execute("SELECT COUNT(*) AS n FROM harnesses").fetchone()["n"]
        if count:
            return
        now = _now()
        db.executemany(
            "INSERT OR IGNORE INTO harnesses (name, added_at, added_via, note) "
            "VALUES (?,?,?,?)",
            [(name, now, "seed", MODEL_SERVER_HARNESS_SEEDS.get(name, ""))
             for name in sorted(self.KNOWN_HARNESSES)],
        )

    def _seed_model_server_harnesses(self, db: sqlite3.Connection) -> None:
        """The dictionary act, once per DATABASE (runs AFTER the
        empty-table seed, never instead of it). Existing pre-wave boards
        hold a NON-empty harnesses table — the empty-table seed never
        fires for them — so the four model-server probe surfaces are
        seeded here exactly once, guarded by a board_meta flag. INSERT OR
        IGNORE + the flag: rows the owner deletes AFTER this run never
        resurrect (the wave-3C owner-deletion rule), and rows the owner
        added before the wave are never overwritten."""
        if db.execute(
                "SELECT 1 FROM board_meta WHERE key='harness_seed_models_v1'"
        ).fetchone() is not None:
            return
        now = _now()
        db.executemany(
            "INSERT OR IGNORE INTO harnesses (name, added_at, added_via,"
            " note) VALUES (?,?,?,?)",
            [(name, now, "seed", note)
             for name, note in sorted(MODEL_SERVER_HARNESS_SEEDS.items())])
        db.execute(
            "INSERT OR REPLACE INTO board_meta (key, value) "
            "VALUES ('harness_seed_models_v1', '1')")

    def _migrate(self, db: sqlite3.Connection) -> None:
        # schema evolution for pre-0.7 databases.
        # IMPORTANT: additive ALTER TABLE only — never bump SEED_VERSION for
        # a column addition. The seed-version check below WIPES all tasks
        # when the stored version differs (workflow-lifecycle-proposal §7),
        # so schema extensions must not ride on it.
        cols = {r["name"] for r in db.execute(
            "PRAGMA table_info(tasks)").fetchall()}
        if "archived" not in cols:
            db.execute("ALTER TABLE tasks ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
        if "status" not in cols:
            # BE-10: per-task workflow status. Existing rows are backfilled
            # from their column (identity map: every board column is also a
            # valid status). Backfill runs exactly once, right after the
            # ALTER — later boots must never overwrite an explicitly PATCHed
            # status with the column value.
            db.execute("ALTER TABLE tasks ADD COLUMN status TEXT NOT NULL DEFAULT 'open'")
            db.execute("UPDATE tasks SET status = col")
        if "archived_from" not in cols:
            # BE-11b: column a task lived in when it was archived, so
            # unarchive can restore it. No backfill: rows archived before
            # this column existed get archived_from='' and fall back to
            # 'open' on unarchive (documented fallback).
            db.execute("ALTER TABLE tasks ADD COLUMN archived_from TEXT NOT NULL DEFAULT ''")
        if "priority" not in cols:
            # BE-12: task priority. Additive ALTER only — the column DEFAULT
            # 'normal' covers every pre-migration row, so no backfill and NO
            # SEED_VERSION bump (the seed-version check wipes all tasks).
            db.execute(
                "ALTER TABLE tasks ADD COLUMN priority TEXT NOT NULL DEFAULT 'normal'")
        # WF-1 (proposal §7 risks 2-3): widen the tasks.col CHECK to the
        # 7-column dictionary via table rebuild — rows and ids are
        # preserved verbatim, a safety snapshot is kept, and SEED_VERSION
        # is NOT bumped (the seed-version check below wipes all tasks).
        self._rebuild_tasks_for_wf1(db)
        cols = {r["name"] for r in db.execute(
            "PRAGMA table_info(tasks)").fetchall()}
        if "validating_since" not in cols:
            # WF-1: 24h validation clock. Only the rebuild path on an old
            # DB skips this (the rebuilt table already carries the column);
            # fresh schemas created after the rebuild no-op land here.
            db.execute(
                "ALTER TABLE tasks "
                "ADD COLUMN validating_since TEXT NOT NULL DEFAULT ''")
        # ME-074: lifecycle timestamps — when the executor finished
        # (``resolved_at``) and when the owner accepted (``done_at``).
        # Stamps are COLUMN-driven (move_task writes/clears them); status
        # PATCHes are a soft overlay and never touch them. Honest
        # degradation for history: pre-ME-074 rows keep '' — "время
        # неизвестно", never a guessed value. No backfill, no SEED_VERSION
        # bump (archived_from precedent).
        if "resolved_at" not in cols:
            db.execute(
                "ALTER TABLE tasks "
                "ADD COLUMN resolved_at TEXT NOT NULL DEFAULT ''")
        if "done_at" not in cols:
            db.execute(
                "ALTER TABLE tasks "
                "ADD COLUMN done_at TEXT NOT NULL DEFAULT ''")
        # ME-078 (two-channel render): derived human views. The RAW channel
        # (spec / report body) stays the single source of truth; these
        # columns are pure recomputable caches written ONLY at the raw
        # write paths (create_task / update_task / add_report) and by the
        # one-shot boot backfill (backfill_human_views). Additive ALTER
        # with '' DEFAULT — pre-ME-078 rows stay blank until the backfill
        # fills them; NO SEED_VERSION bump (priority/resolved_at precedent:
        # the seed-version check wipes all tasks).
        cols = {r["name"] for r in db.execute(
            "PRAGMA table_info(tasks)").fetchall()}
        if "human_view" not in cols:
            db.execute(
                "ALTER TABLE tasks "
                "ADD COLUMN human_view TEXT NOT NULL DEFAULT ''")
        rcols = {r["name"] for r in db.execute(
            "PRAGMA table_info(task_reports)").fetchall()}
        if "human_body" not in rcols:
            db.execute(
                "ALTER TABLE task_reports "
                "ADD COLUMN human_body TEXT NOT NULL DEFAULT ''")
        # ARCH-9: denormalized topics on assignments (Amd 2 §9). Additive
        # ALTER for pre-ARCH-9 databases — the '[]' DEFAULT covers existing
        # rows; new rows are filled at creation. executors and the partial
        # unique index ride on the _SCHEMA executescript (IF NOT EXISTS).
        acols = {r["name"] for r in db.execute(
            "PRAGMA table_info(task_assignments)").fetchall()}
        if "topics" not in acols:
            db.execute(
                "ALTER TABLE task_assignments "
                "ADD COLUMN topics TEXT NOT NULL DEFAULT '[]'")
        # Loop S-step 3 (transport retries): additive ALTER for
        # pre-S-step databases — attempts=0 / not_before='' cover existing
        # rows (every queued row stays immediately claimable); no
        # SEED_VERSION bump (topics precedent).
        if "attempts" not in acols:
            db.execute(
                "ALTER TABLE task_assignments "
                "ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
        if "not_before" not in acols:
            db.execute(
                "ALTER TABLE task_assignments "
                "ADD COLUMN not_before TEXT NOT NULL DEFAULT ''")
        # Enrollment (Amd 2 §4 supplement): origin fact on the executor row
        # ('' = machine-token bootstrap; 'enrollment:<id>' = one-time token).
        # Additive ALTER for pre-enrollment databases — the '' DEFAULT covers
        # existing rows; new rows are filled at registration. The enrollments
        # table itself rides the _SCHEMA executescript (IF NOT EXISTS).
        ecols = {r["name"] for r in db.execute(
            "PRAGMA table_info(executors)").fetchall()}
        if "registered_via" not in ecols:
            db.execute(
                "ALTER TABLE executors "
                "ADD COLUMN registered_via TEXT NOT NULL DEFAULT ''")
        # ME-015: discovery facts the executor reports about its own host
        # (agent protocol §3 — advisory mirror of local fact; capabilities
        # stay owner-declared). Additive ALTER for pre-ME-015 databases —
        # the '[]' DEFAULT covers existing rows; no SEED_VERSION bump
        # (registered_via precedent).
        if "discovered" not in ecols:
            db.execute(
                "ALTER TABLE executors "
                "ADD COLUMN discovered TEXT NOT NULL DEFAULT '[]'")
        # ME-062 (agents-ui-spec §3.3/§4): harness capabilities inventory —
        # the additive per-executor snapshot of the last discovery report's
        # ``environments[]`` (names/counters only, never content). Additive
        # ALTER — the '[]' DEFAULT covers pre-ME-062 rows; no SEED_VERSION
        # bump (discovered precedent).
        if "harness_inventory" not in ecols:
            db.execute(
                "ALTER TABLE executors "
                "ADD COLUMN harness_inventory TEXT NOT NULL DEFAULT '[]'")
        # AGW-23/24 (exec-env binding + k8s mirror, 2026-10-20): the SURFACE
        # facts of the last discovery report — runtime verdict, per-container
        # distrobox verdicts, the k8s leg (nodes/pods/verdicts) — as ONE
        # additive JSON-object column. A separate column, not a
        # ``harness_inventory`` reshaping: pod facts are their OWN fact class
        # (no home_path exists for a pod — the agent protocol forbids folding
        # them into the environments shape) and harness_inventory is a LIST
        # contract already served/typed (v0.8 additive rule). '{}' DEFAULT
        # covers pre-existing rows; no SEED_VERSION bump (harness_inventory
        # precedent).
        if "exec_env_inventory" not in ecols:
            db.execute(
                "ALTER TABLE executors "
                "ADD COLUMN exec_env_inventory TEXT NOT NULL DEFAULT '{}'")
        # Board-mirror wave (contract «board-mirror», 2026-10-28): the
        # models fleet discovery legs (FC-6/FC-7) — the last report's
        # ``models`` object (installations + notes) and ``mcp_servers``
        # list as per-executor snapshots. Two columns, not an
        # exec_env_inventory reshaping: agent-discovery §3.10 keeps the
        # no-wipe distinction per FIELD (a models-less report must not
        # touch the models mirror), and each leg is its own fact class.
        # Additive ALTER — '{}'/'[]' DEFAULTs cover pre-wave rows (honest
        # absence); no SEED_VERSION bump (exec_env_inventory precedent).
        if "models_mirror" not in ecols:
            db.execute(
                "ALTER TABLE executors "
                "ADD COLUMN models_mirror TEXT NOT NULL DEFAULT '{}'")
        if "mcp_mirror" not in ecols:
            db.execute(
                "ALTER TABLE executors "
                "ADD COLUMN mcp_mirror TEXT NOT NULL DEFAULT '[]'")
        # P2-1: provision_host_pins was reshaped from host-PK to (host,port)
        # PK while still WIP (unreleased). A dev DB carrying the old shape
        # would silently break every pin call — drop it; pins are TOFU
        # material and re-pin automatically on the next first connect
        # (fail-safe: a lost pin triggers a fresh TOFU, never a skipped
        # verification).
        pcols = {r["name"] for r in db.execute(
            "PRAGMA table_info(provision_host_pins)").fetchall()}
        if pcols and "port" not in pcols:
            db.execute("DROP TABLE provision_host_pins")
        # UI-25: owner edits of an inbox row BEFORE adoption (title/summary/
        # priority/project overlay as JSON; '' = unedited). Additive ALTER —
        # the '' DEFAULT covers pre-UI-25 rows; no SEED_VERSION bump.
        icols = {r["name"] for r in db.execute(
            "PRAGMA table_info(task_inbox)").fetchall()}
        if "edits" not in icols:
            db.execute(
                "ALTER TABLE task_inbox "
                "ADD COLUMN edits TEXT NOT NULL DEFAULT ''")
        # MF3 slot-machine columns on the provider registry (threat model
        # §3): last_used_at ticks from ok use events, slot_rejected_at is
        # set by a provider 401 and cleared by ok/rotation. Additive ALTER
        # — the '' DEFAULT covers pre-MF3 rows (honest «не использовался»);
        # the model_grants / model_use_audit tables ride the _SCHEMA
        # executescript (IF NOT EXISTS). No SEED_VERSION bump.
        mcols = {r["name"] for r in db.execute(
            "PRAGMA table_info(model_providers)").fetchall()}
        if mcols and "last_used_at" not in mcols:
            db.execute(
                "ALTER TABLE model_providers "
                "ADD COLUMN last_used_at TEXT NOT NULL DEFAULT ''")
        if mcols and "slot_rejected_at" not in mcols:
            db.execute(
                "ALTER TABLE model_providers "
                "ADD COLUMN slot_rejected_at TEXT NOT NULL DEFAULT ''")
        row = db.execute(
            "SELECT value FROM board_meta WHERE key='seed_version'"
        ).fetchone()
        stored = row["value"] if row else None
        if stored != _seed_version():
            # Wipe board tables and reseed from the shipped fixtures.
            db.execute("DELETE FROM tasks")
            db.execute("DELETE FROM events")
            db.execute(
                "INSERT OR REPLACE INTO board_meta (key, value) VALUES ('seed_version', ?)",
                (_seed_version(),),
            )

    def _rebuild_tasks_for_wf1(self, db: sqlite3.Connection) -> None:
        """WF-1: rebuild ``tasks`` with the 7-column CHECK (idempotent).

        SQLite cannot ALTER a CHECK constraint, so the widen goes: safety
        snapshot → create tasks_new → INSERT SELECT (ids verbatim — the
        task_reports/events/task_inbox references survive) → drop old →
        rename → recreate idx_tasks_col. Runs inside the caller's boot
        transaction, so a crash mid-rebuild rolls back to the intact old
        table. The snapshot table (_TASKS_BACKUP_WF1) is deliberately LEFT
        IN PLACE — operational cleanup happens outside the boot path.

        No-op when the stored CHECK already knows the 7-column dictionary
        (fresh schemas and already-migrated databases), so repeated boots
        never rebuild twice and never overwrite the snapshot.
        """
        row = db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='tasks'"
        ).fetchone()
        if row is None:  # pragma: no cover — _SCHEMA just created the table
            return
        # The 5-column predecessor schema contains no 'validating' token;
        # the rebuilt/new schema always does (CHECK + validating_since).
        if "'validating'" in (row["sql"] or ""):
            return
        db.execute(f"DROP TABLE IF EXISTS {_TASKS_BACKUP_WF1}")
        db.execute(
            f"CREATE TABLE {_TASKS_BACKUP_WF1} AS SELECT * FROM tasks")
        n_rows = db.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()["n"]
        db.execute(_TASKS_WF1_DDL)
        cols_sel = ", ".join(_TASK_COLUMNS_FULL)
        db.execute(
            f"INSERT INTO tasks_new ({cols_sel}, validating_since) "
            f"SELECT {cols_sel}, '' FROM tasks")
        db.execute("DROP TABLE tasks")
        db.execute("ALTER TABLE tasks_new RENAME TO tasks")
        db.execute("CREATE INDEX IF NOT EXISTS idx_tasks_col "
                   "ON tasks (col, position)")
        self._log(db, "schema.wf1_tasks_rebuilt", None, {
            "rows": n_rows, "backup": _TASKS_BACKUP_WF1,
            "col_check": "7-column",
        })

    def _seed_if_empty(self, db: sqlite3.Connection) -> None:
        count = db.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()["n"]
        if count:
            return
        from .seed import SEED_TASKS

        for pos, task in enumerate(SEED_TASKS):
            db.execute(
                """INSERT INTO tasks
                       (id, col, status, position, title, summary, spec,
                        agents, specialists, env, project, memory_ids,
                        mnemos_tags, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    task["id"],
                    task["col"],
                    task["col"],  # status derives from col (BE-10)
                    pos,
                    task["title"],
                    task["summary"],
                    task.get("spec", ""),
                    json.dumps(task.get("agents", [])),
                    json.dumps(task.get("specialists", [])),
                    task.get("env", "unknown"),
                    task.get("project", "vesma-eyes"),
                    json.dumps(task.get("memory_ids", [])),
                    json.dumps(task.get("mnemos_tags", [])),
                    task.get("created_at", _now()),
                    task.get("updated_at", _now()),
                ),
            )

    # ----------------------------------------------------------------- meta
    # Key/value rows in board_meta (seed_version lives there too). Used for
    # one-shot operational flags such as the reports backfill marker.
    def get_meta(self, key: str) -> str | None:
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT value FROM board_meta WHERE key=?", (key,)
            ).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._lock, self._conn() as db:
            db.execute(
                "INSERT OR REPLACE INTO board_meta (key, value) VALUES (?,?)",
                (key, value),
            )

    # ----------------------------------------------------------------- read
    def board(self, status: str | None = None, *,
              created_from: str = "", created_to: str = "",
              completed_from: str = "", completed_to: str = "") -> dict[str, Any]:
        """Board projection. Optional ``status`` filter (BE-10) narrows the
        task list; ``counts`` always describe the whole board, not the
        filtered view.

        ME-075 date filters (additive, inclusive bounds, ISO timestamps
        compared lexicographically — every store-written stamp is the same
        ``timespec='seconds'`` UTC format): ``created_from/created_to``
        bound ``created_at`` (поступила), ``completed_from/completed_to``
        bound the FIRST completion stamp — ``resolved_at`` falling back to
        ``done_at`` (завершена). Tasks with no completion stamp never
        match a completion-bounded listing; empty bounds are no-ops."""
        where = ["archived=0"]
        params: list[Any] = []
        if status is not None:
            where.append("status=?")
            params.append(status)
        if created_from:
            where.append("created_at >= ?")
            params.append(created_from)
        if created_to:
            where.append("created_at <= ?")
            params.append(created_to)
        if completed_from:
            where.append("COALESCE(NULLIF(resolved_at,''), NULLIF(done_at,'')) >= ?")
            params.append(completed_from)
        if completed_to:
            where.append("COALESCE(NULLIF(resolved_at,''), NULLIF(done_at,'')) <= ?")
            params.append(completed_to)
        q = (f"SELECT * FROM tasks WHERE {' AND '.join(where)} "  # noqa: S608 — fragments from a fixed allow-list
             "ORDER BY col, position")
        with self._lock, self._conn() as db:
            tasks = [dict(r) for r in db.execute(q, params).fetchall()]
            stats = db.execute(
                """SELECT col, COUNT(*) AS n FROM tasks GROUP BY col"""
            ).fetchall()
        for t in tasks:
            t["agents"] = _loads(t["agents"])
            t["specialists"] = _loads(t["specialists"])
            t["memory_ids"] = _loads(t["memory_ids"])
            t["mnemos_tags"] = _loads(t["mnemos_tags"])
        counts = {c: 0 for c in TASK_COLUMNS}
        for r in stats:
            counts[r["col"]] = r["n"]
        return {"columns": list(TASK_COLUMNS), "tasks": tasks, "counts": counts}

    def task(self, task_id: str) -> dict[str, Any] | None:
        with self._lock, self._conn() as db:
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            return None
        t = dict(row)
        for k in ("agents", "specialists", "memory_ids", "mnemos_tags"):
            t[k] = _loads(t[k])
        return t

    # ---------------------------------------------------------------- write
    def create_task(self, payload: dict[str, Any],
                    actor: str = "") -> dict[str, Any]:
        """``actor`` (scope v1, ADR 0012 Amendment): optional task-history
        attribution for the task.created event — `device:<id> <name>` when
        the mutation rode a paired device's mnd_ token; empty for the
        ui/machine legs (their history shape is unchanged)."""
        col = payload.get("col", "open")
        if col not in VALID_STATUSES:
            raise ValueError(f"invalid col: {col}")
        # BE-10: status defaults to the column map; an explicit status is
        # honored when provided (validated against the workflow dictionary).
        # Only None means "not provided" — an explicit empty string is
        # garbage and must 422, not silently fall back to the column.
        status = payload.get("status")
        if status is None:
            # WF-1: pre-validation lanes carry the workflow status `open`
            # (COLUMN_STATUS_MAP), not their column name.
            status = COLUMN_STATUS_MAP[col]
        if status not in TASK_STATUSES:
            raise ValueError(f"invalid status: {status}")
        env = payload.get("env", "unknown")
        if env not in VALID_ENVS:
            raise ValueError(f"invalid env: {env}")
        # BE-12: priority, same boundary pattern as env/status — None means
        # "not provided" and falls back to the dictionary default; garbage
        # must raise (surfaces as 422 upstream), never silently normalize.
        priority = payload.get("priority")
        if priority is None:
            priority = "normal"
        if priority not in TASK_PRIORITIES:
            raise ValueError(f"invalid priority: {priority}")
        # random suffix: two creates in the same millisecond must not
        # collide on the tasks.id UNIQUE constraint (QA-1 regression)
        task_id = payload.get("id") or f"t-{int(time.time()*1000)}-{secrets.token_hex(2)}"
        now = _now()
        # WF-1: a task born directly in the validation lane starts its 24h
        # clock immediately (the sweep must not skip it for an empty stamp).
        validating_since = now if col == "validating" else ""
        # ME-078: human view is computed HERE, at the raw write path — the
        # spec/summary columns keep the verbatim raw text (model channel).
        human_view = _human_view(payload.get("summary", ""),
                                 payload.get("spec", ""))
        with self._lock, self._conn() as db:
            pos = db.execute(
                "SELECT COALESCE(MAX(position)+1, 0) AS p FROM tasks WHERE col=?",
                (col,),
            ).fetchone()["p"]
            db.execute(
                """INSERT INTO tasks
                       (id, col, status, position, title, summary, spec,
                        agents, specialists, env, project, memory_ids,
                        mnemos_tags, priority, validating_since,
                        human_view, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    task_id, col, status, pos, payload["title"],
                    payload.get("summary", ""), payload.get("spec", ""),
                    json.dumps(payload.get("agents", [])),
                    json.dumps(payload.get("specialists", [])),
                    env, payload.get("project", ""),
                    json.dumps(payload.get("memory_ids", [])),
                    json.dumps(payload.get("mnemos_tags", [])),
                    priority, validating_since,
                    human_view,
                    now, now,
                ),
            )
            payload: dict[str, Any] = {"col": col, "status": status}
            if actor:
                payload["actor"] = actor[:120]
            self._log(db, "task.created", task_id, payload)
        return self.task(task_id)  # type: ignore[return-value]

    def move_task(self, task_id: str, col: str, position: int | None = None,
                  actor: str = "") -> dict[str, Any] | None:
        """Kanban move (BE-10 semantics + the WF-1 v1 transition mirror).

        - ``status`` re-derives from COLUMN_STATUS_MAP: pre-validation
          lanes (backlog/validating) read as workflow `open`; a status set
          by a manual PATCH lives only until the next move (the ``?status=``
          filter stays honest with the kanban state).
        - WF-1 v1 guard (proposal §4.3, minimal): blocked → done and
          blocked → resolved raise InvalidTransitionError — the block must
          lift first. Every other move stays free (owner's discretion);
          the full state machine is a later phase.
        - WF-1 clock: ENTERING validating stamps ``validating_since``
          (starts the 24h sweep window); LEAVING the lane clears it; a
          same-column reorder keeps the clock (position-only moves must
          not reset the deadline).
        - ME-074 lifecycle stamps: ENTERING resolved stamps
          ``resolved_at`` (исполнитель закончил), ENTERING done stamps
          ``done_at`` (владелец принял; ``resolved_at`` survives — the
          completion moment stays honest); LEAVING either clears its
          stamp. Same-column reorders never touch the stamps.
        """
        if col not in VALID_STATUSES:
            raise ValueError(f"invalid col: {col}")
        with self._lock, self._conn() as db:
            row = db.execute("SELECT col FROM tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                return None
            src = row["col"]
            if src == "blocked" and col in BLOCKED_DIRECT_TARGETS:
                raise InvalidTransitionError(
                    f"недопустимый переход: {src} → {col} — сначала "
                    "in-progress (приёмка идёт через resolved)")
            if position is None:
                position = db.execute(
                    "SELECT COALESCE(MAX(position)+1, 0) AS p FROM tasks WHERE col=?",
                    (col,),
                ).fetchone()["p"]
            status = COLUMN_STATUS_MAP[col]
            now = _now()
            # One UPDATE built from the transition delta (ME-074): the
            # validating clock and the lifecycle stamps are independent —
            # a move may touch either, both or neither (same-column
            # reorder touches neither).
            sets: dict[str, Any] = {"col": col, "status": status,
                                    "position": position, "updated_at": now}
            if col == "validating" and src != "validating":
                sets["validating_since"] = now
            elif col != "validating":
                sets["validating_since"] = ""
            # resolved→done keeps ``resolved_at``: the completion moment is
            # the executor's fact, the owner's acceptance rides ``done_at``.
            if col == "resolved" and src != "resolved":
                sets["resolved_at"] = now
            elif src == "resolved" and col not in ("resolved", "done"):
                sets["resolved_at"] = ""
            if col == "done" and src != "done":
                sets["done_at"] = now
            elif src == "done" and col != "done":
                sets["done_at"] = ""
            assign = ", ".join(f"{k}=?" for k in sets)
            db.execute(
                f"UPDATE tasks SET {assign} WHERE id=?",  # noqa: S608 — keys from a fixed dict above
                (*sets.values(), task_id),
            )
            payload: dict[str, Any] = {"from": src, "to": col}
            if actor:
                payload["actor"] = actor[:120]
            self._log(db, "task.moved", task_id, payload)
        return self.task(task_id)

    def update_task(self, task_id: str, patch: dict[str, Any],
                    force: bool = False, actor: str = "") -> dict[str, Any] | None:
        """Content/status PATCH (BE-12 semantics).

        Allow-listed keys only — anything else (notably ``col``) is silently
        ignored, per the established v1 contract: column changes go through
        POST /move, so a PATCH carrying ``col`` is not an error, it is a
        no-op for that key (documented; not 422).

        ``status`` is a workflow transition and stays editable at any task
        age (UI-8 «Вернуть в работу» relies on this). The keys in
        EDITABLE_FIELDS are content: past EDIT_WINDOW_SECONDS they raise
        TaskLockedError unless ``force=True``; a forced write is recorded in
        the task.updated event payload as ``forced: true``.
        """
        allowed = {"title", "summary", "spec", "agents", "specialists",
                   "env", "project", "memory_ids", "mnemos_tags", "status",
                   "priority"}
        fields: dict[str, Any] = {}
        for key, value in patch.items():
            if key not in allowed:
                continue
            if key in ("agents", "specialists", "memory_ids", "mnemos_tags"):
                fields[key] = json.dumps(value)
            elif key == "env":
                if value not in VALID_ENVS:
                    raise ValueError(f"invalid env: {value}")
                fields[key] = value
            elif key == "status":
                # BE-10: full workflow dictionary, incl. `withdrawn` which
                # has no board column. Lives until the next move (see
                # move_task).
                if value not in TASK_STATUSES:
                    raise ValueError(f"invalid status: {value}")
                fields[key] = value
            elif key == "priority":
                # BE-12: priority dictionary; validated like env/status so
                # garbage surfaces as 422 upstream, never as a silent write.
                if value not in TASK_PRIORITIES:
                    raise ValueError(f"invalid priority: {value}")
                fields[key] = value
            else:
                fields[key] = value
        if not fields:
            return self.task(task_id)
        fields["updated_at"] = _now()
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT created_at, summary, spec FROM tasks WHERE id=?",
                (task_id,),
            ).fetchone()
            if row is None:
                return None
            # BE-12: 24h content-edit window. Only content fields age out;
            # a status-only patch (or any patch without EDITABLE_FIELDS
            # members) is never locked.
            if (not force
                    and any(k in EDITABLE_FIELDS for k in fields)
                    and _age_seconds(row["created_at"]) > EDIT_WINDOW_SECONDS):
                raise TaskLockedError(
                    f"task {task_id} is older than {EDIT_WINDOW_SECONDS}s")
            # ME-078: a patch touching either raw channel field recomputes
            # the derived human view from the RESULTING summary+spec (the
            # patch may carry only one of the pair). The derived column is
            # NOT owner-authored content — the audit trail below records
            # only the fields the caller actually patched.
            patched = sorted(fields)
            if "summary" in fields or "spec" in fields:
                fields["human_view"] = _human_view(
                    fields.get("summary", row["summary"]),
                    fields.get("spec", row["spec"]),
                )
            sets = ", ".join(f"{k}=?" for k in fields)
            db.execute(
                f"UPDATE tasks SET {sets} WHERE id=?",  # noqa: S608 — keys from a fixed allow-list
                (*fields.values(), task_id),
            )
            payload: dict[str, Any] = {"fields": patched}
            if force:
                # forced edits must stay auditable: the override lands in
                # the same task.updated event as the field list
                payload["forced"] = True
            if actor:
                payload["actor"] = actor[:120]
            self._log(db, "task.updated", task_id, payload)
        return self.task(task_id)

    def delete_task(self, task_id: str) -> bool:
        with self._lock, self._conn() as db:
            cur = db.execute("DELETE FROM tasks WHERE id=?", (task_id,))
            deleted = cur.rowcount > 0
            if deleted:
                # reports and assignments are payload data attached to the
                # task (unlike the events audit log) — they do not outlive it
                db.execute("DELETE FROM task_reports WHERE task_id=?", (task_id,))
                db.execute("DELETE FROM task_assignments WHERE task_id=?", (task_id,))
                self._log(db, "task.deleted", task_id, {})
        return deleted

    # --------------------------------------------------------------- events
    def _log(self, db: sqlite3.Connection, kind: str, task_id: str | None,
             payload: dict[str, Any]) -> None:
        db.execute(
            "INSERT INTO events (ts, kind, task_id, payload) VALUES (?,?,?,?)",
            (_now(), kind, task_id, json.dumps(payload)),
        )

    def events(self, after_id: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock, self._conn() as db:
            rows = db.execute(
                "SELECT id, ts, kind, task_id, payload FROM events "
                "WHERE id > ? ORDER BY id ASC LIMIT ?",
                (after_id, limit),
            ).fetchall()
        out = []
        for r in rows:
            e = dict(r)
            e["payload"] = _loads(e["payload"])
            out.append(e)
        return out

    def task_events(self, task_id: str, limit: int = 50) -> list[dict[str, Any]]:
        """Audit events for one task, newest first."""
        with self._lock, self._conn() as db:
            rows = db.execute(
                "SELECT ts, kind, task_id, payload FROM events "
                "WHERE task_id=? ORDER BY id DESC LIMIT ?",
                (task_id, limit),
            ).fetchall()
        out = []
        for r in rows:
            e = dict(r)
            e["payload"] = _loads(e["payload"])
            out.append(e)
        return out

    def last_event_id(self) -> int:
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT COALESCE(MAX(id), 0) AS m FROM events"
            ).fetchone()
        return int(row["m"])

    def log_ui_telemetry(self, rows: list[tuple[str, dict[str, Any]]]) -> None:
        """ME-037 (events-taxonomy-v0 §3.1): append one UI-telemetry batch
        into the EXISTING events audit table — one lock/transaction for the
        whole batch. The kinds are pre-validated by the API layer (the
        server-side registry); ``task_id`` is None because telemetry
        describes surfaces and visits, never a task. Retention is the
        standing UI-28 sweep, ME-049-aware: telemetry is non-``task.*``,
        so the 90-day pass applies as-is, and under the 500k cap telemetry
        is evicted BEFORE audit rows (a UI flood must not push
        executor.*/pairing.* out of the retention window)."""
        with self._lock, self._conn() as db:
            for kind, payload in rows:
                self._log(db, kind, None, payload)

    # ------------------------------------------------- UI-28 activity feed
    def _activity_where(self, *, kinds: list[str] | None,
                        task_id: str | None, agent: str | None,
                        executor_ids: list[str] | None,
                        before_id: int | None,
                        ) -> tuple[str, list[Any]]:
        """Shared condition-builder for the activity queries (feed page
        and bucket aggregates). Returns (condition, bound_params) where
        ``condition`` is either '' or a ' AND '-joined fragment WITHOUT
        the leading WHERE/AND keyword — the caller glues it into its own
        query shape. Filter semantics are documented on
        :meth:`list_activity`."""
        where: list[str] = []
        params: list[Any] = []
        if kinds is not None:
            # An empty IN-list is invalid SQL; an empty filter matches
            # nothing by definition.
            where.append("1=0" if not kinds else
                         f"e.kind IN ({', '.join('?' for _ in kinds)})")  # noqa: S608 — placeholders from a fixed list
            params.extend(kinds)
        if task_id is not None:
            where.append("e.task_id=?")
            params.append(task_id)
        if agent is not None:
            machine_id = (agent[len("machine:"):]
                          if agent.startswith("machine:") else agent)
            # actor matches the given value verbatim OR its machine:<id>
            # grammar; the declared-identity fields match verbatim. The
            # field list mirrors every key the writers put in payloads.
            actor_tests = "json_extract(e.payload,'$.actor') IN (?,?)"
            declared = (" OR ".join(
                f"json_extract(e.payload,'$.{f}')=?"
                for f in ("agent", "created_by", "claimed_by", "by",
                          "executor_id", "claimed_by_executor")))
            where.append(f"({actor_tests} OR {declared})")
            params.extend([agent, f"machine:{machine_id}", agent, agent,
                           agent, agent, agent, agent])
        if executor_ids is not None:
            where.append("1=0" if not executor_ids else
                         f"json_extract(e.payload,'$.executor_id') IN "
                         f"({', '.join('?' for _ in executor_ids)})")  # noqa: S608 — placeholders from a fixed list
            params.extend(executor_ids)
        if before_id is not None:
            where.append("e.id<?")
            params.append(before_id)
        cond = " AND ".join(where)
        return cond, params

    def list_activity(self, *, kinds: list[str] | None = None,
                      task_id: str | None = None, agent: str | None = None,
                      executor_ids: list[str] | None = None,
                      before_id: int | None = None, limit: int = 50,
                      ) -> list[dict[str, Any]]:
        """The activity feed page (UI-28 §3.2): a projection over the
        audit ``events`` table, freshest first. The endpoint owns the
        dictionary (422s), the limit clamp and the actor-strip policy;
        this method only narrows the SQL honestly.

        Filters: ``kinds`` — exact audit kinds (the v1 dictionary rows,
        families pre-expanded by the caller; ``None`` = the whole v1
        dictionary, ``[]`` is normalised by the caller); ``task_id``
        exact (an unknown task is an EMPTY PAGE, not an error — a filter
        value, not an addressed resource); ``agent`` — declared identity
        OR a ``machine:<id>`` actor, matched against the payload fields
        the writers actually populate (actor / agent / created_by /
        claimed_by / by / executor_id / claimed_by_executor);
        ``executor_ids`` — pre-resolved ids for the ``host=`` filter
        (host → executors registry at read time, best-effort per §3.2:
        an executor that changed host honestly stops matching its old
        host). Cursor: ``before_id`` — rows with id strictly below it,
        so pages stay stable while new events land.

        Rows carry ``report_body`` (the joined report text for
        ``task.report`` rows — the endpoint clips it into ``detail``)
        and the parsed ``payload`` dict; they do NOT carry host/actor
        policy decisions.
        """
        cond, params = self._activity_where(
            kinds=kinds, task_id=task_id, agent=agent,
            executor_ids=executor_ids, before_id=before_id)
        with self._lock, self._conn() as db:
            rows = db.execute(
                "SELECT e.id, e.ts, e.kind, e.task_id, e.payload, "
                "t.title AS task_title, "
                "tr.body AS report_body "
                "FROM events e "
                "LEFT JOIN tasks t ON t.id = e.task_id "
                "LEFT JOIN task_reports tr ON tr.id = "
                "json_extract(e.payload,'$.report_id') "
                f"{' WHERE ' + cond if cond else ''} "  # noqa: S608 — fragments from a fixed allow-list, values bound
                "ORDER BY e.id DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
        out = []
        for r in rows:
            e = dict(r)
            e["payload"] = _loads(e["payload"])
            out.append(e)
        return out

    def activity_bucket_rows(self, *, start: str, end: str,
                             kinds: list[str] | None = None,
                             task_id: str | None = None,
                             agent: str | None = None,
                             executor_ids: list[str] | None = None,
                             ) -> list[dict[str, Any]]:
        """Raw (hour, kind, count) aggregates for the bucket form (UI-28
        Ф2). Same filters as :meth:`list_activity` plus the wall-clock
        window: ``start`` inclusive, ``end`` exclusive — ISO strings
        compare lexically because every events.ts is
        ``datetime.isoformat(timespec='seconds')`` in UTC. Hours with no
        events are NOT returned; the endpoint owns bucket assembly
        (zero-filled, chronological)."""
        cond, filter_params = self._activity_where(
            kinds=kinds, task_id=task_id, agent=agent,
            executor_ids=executor_ids, before_id=None)
        where = f" WHERE (e.ts>=? AND e.ts<?){' AND ' + cond if cond else ''}"
        with self._lock, self._conn() as db:
            rows = db.execute(
                "SELECT substr(e.ts,1,13) AS hour, e.kind, COUNT(*) AS n "
                "FROM events e"
                f"{where} "  # noqa: S608 — fragments from a fixed allow-list
                "GROUP BY hour, e.kind",
                [start, end, *filter_params],
            ).fetchall()
        return [dict(r) for r in rows]

    def executor_hosts(self, executor_ids: list[str]) -> dict[str, str]:
        """Registry ``host`` per id (UI-28 §2.4: ГДЕ = where the work
        ran). Best-effort by contract: ids absent from the registry (or
        with an empty host) simply have no mapping."""
        if not executor_ids:
            return {}
        marks = ", ".join("?" for _ in executor_ids)
        with self._lock, self._conn() as db:
            rows = db.execute(
                f"SELECT id, host FROM executors "  # noqa: S608 — placeholders from a fixed list
                f"WHERE id IN ({marks}) AND host<>''",
                executor_ids,
            ).fetchall()
        return {r["id"]: r["host"] for r in rows}

    def executor_ids_for_host(self, host: str) -> list[str]:
        """Registry ids whose CURRENT host matches (UI-28 §3.2: the
        ``host=`` filter resolves at read time — honest about executors
        that moved). Empty for an unknown host → empty page, not 404."""
        with self._lock, self._conn() as db:
            rows = db.execute(
                "SELECT id FROM executors WHERE host=?", (host,)
            ).fetchall()
        return [r["id"] for r in rows]

    def sweep_events_retention(self) -> dict[str, int]:
        """UI-28 retention (TL verdict 2026-09-27) + ME-049: prune the
        audit ``events`` table. Two passes:

        1. AGE — non-task events older than ACTIVITY_RETENTION_DAYS are
           deleted. The task.* family is exempt (per-task «История»
           reads it forever; see the constants' motivation).
        2. CAP — above ACTIVITY_RETENTION_CAP rows total, delete down to
           the cap, FAMILY-AWARE (ME-049): oldest UI-telemetry rows go
           first; only once telemetry is exhausted do older non-task
           audit rows go. task.* is never deleted in either stage: the
           cap trims chatter, not history.

        Returns deleted row counts per pass for the sweep log. Idempotent
        by construction (both passes are conditional DELETEs); safe to
        run on every validation-sweep tick.
        """
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(days=ACTIVITY_RETENTION_DAYS)
                  ).isoformat(timespec="seconds")
        tel_where, tel_params = _telemetry_condition()
        with self._lock, self._conn() as db:
            aged = db.execute(
                "DELETE FROM events WHERE kind NOT LIKE 'task.%' AND ts<?",
                (cutoff,),
            ).rowcount
            total = db.execute(
                "SELECT COUNT(*) AS n FROM events").fetchone()["n"]
            excess = int(total) - ACTIVITY_RETENTION_CAP
            capped = 0
            if excess > 0:
                # ME-049 stage 1: telemetry is expendable chatter — a
                # ui.* flood must evict telemetry, not the audit trail.
                # tel_where interpolates frozen constants only; every
                # value is a bound parameter (_telemetry_condition).
                capped = db.execute(
                    "DELETE FROM events WHERE id IN ("
                    "SELECT id FROM events WHERE kind NOT LIKE 'task.%' "
                    f"AND {tel_where} "
                    "ORDER BY id ASC LIMIT ?)",
                    (*tel_params, excess),
                ).rowcount
                # Stage 2: telemetry exhausted and still over the cap —
                # the cap is a hard bound; trim oldest audit rows.
                remaining = excess - capped
                if remaining > 0:
                    capped += db.execute(
                        "DELETE FROM events WHERE id IN ("
                        "SELECT id FROM events WHERE kind NOT LIKE 'task.%' "
                        "ORDER BY id ASC LIMIT ?)",
                        (remaining,),
                    ).rowcount
        return {"aged": int(aged), "capped": int(capped)}

    # ------------------------------------------------------ memory servers
    def list_servers(self, include_disabled: bool = True) -> list[dict[str, Any]]:
        q = "SELECT * FROM memory_servers" + ("" if include_disabled else " WHERE enabled=1")
        with self._lock, self._conn() as db:
            rows = [dict(r) for r in db.execute(
                f"{q} ORDER BY sort_order, name").fetchall()]
        return rows

    def get_server(self, name: str) -> dict[str, Any] | None:
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM memory_servers WHERE name=?", (name,)
            ).fetchone()
        return dict(row) if row else None

    def upsert_server(self, spec: dict[str, Any]) -> dict[str, Any]:
        name = spec["name"]
        now = _now()
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT name FROM memory_servers WHERE name=?", (name,)
            ).fetchone()
            if row is None:
                pos = db.execute(
                    "SELECT COALESCE(MAX(sort_order)+1, 0) AS p FROM memory_servers"
                ).fetchone()["p"]
                db.execute(
                    """INSERT INTO memory_servers
                           (name, url, group_name, description, enabled, state,
                            token_ref, sort_order, created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (name, spec["url"], spec.get("group_name", "default"),
                     spec.get("description", ""), 1 if spec.get("enabled", True) else 0,
                     spec.get("state", "idle"), spec.get("token_ref", ""), pos, now, now),
                )
                self._log(db, "server.created", None, {"server": name})
            else:
                db.execute(
                    """UPDATE memory_servers SET url=?, group_name=?, description=?,
                           token_ref=COALESCE(NULLIF(?, ''), token_ref), updated_at=?
                       WHERE name=?""",
                    (spec["url"], spec.get("group_name", "default"),
                     spec.get("description", ""), spec.get("token_ref", ""), now, name),
                )
                self._log(db, "server.updated", None, {"server": name})
        return self.get_server(name)  # type: ignore[return-value]

    def set_server_enabled(self, name: str, enabled: bool) -> dict[str, Any] | None:
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT name FROM memory_servers WHERE name=?", (name,)
            ).fetchone()
            if row is None:
                return None
            db.execute(
                "UPDATE memory_servers SET enabled=?, state=?, updated_at=? WHERE name=?",
                (1 if enabled else 0, "idle" if enabled else "paused", _now(), name),
            )
            self._log(db, "server." + ("enabled" if enabled else "disabled"),
                      None, {"server": name})
        return self.get_server(name)

    def set_server_state(self, name: str, state: str) -> dict[str, Any] | None:
        if state not in ("idle", "paused", "syncing", "error"):
            raise ValueError(f"invalid state: {state}")
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT name FROM memory_servers WHERE name=?", (name,)
            ).fetchone()
            if row is None:
                return None
            db.execute(
                "UPDATE memory_servers SET state=?, updated_at=? WHERE name=?",
                (state, _now(), name),
            )
        return self.get_server(name)

    def delete_server(self, name: str) -> bool:
        """Remove a server from the board registry (NOT the store itself)."""
        with self._lock, self._conn() as db:
            cur = db.execute("DELETE FROM memory_servers WHERE name=?", (name,))
            deleted = cur.rowcount > 0
            if deleted:
                self._log(db, "server.deleted", None, {"server": name})
        return deleted

    def log_server_action(self, server: str, action: str, detail: str = "") -> None:
        with self._lock, self._conn() as db:
            self._log(db, "server." + action, None, {"server": server})
            db.execute(
                "INSERT INTO server_log (ts, server, action, detail) VALUES (?,?,?,?)",
                (_now(), server, action, mask_secrets(detail)[:500]),
            )

    def server_history(self, server: str, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock, self._conn() as db:
            rows = db.execute(
                "SELECT ts, action, detail FROM server_log WHERE server=? "
                "ORDER BY id DESC LIMIT ?",
                (server, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------- mesh nodes (W5, ROADMAP-v2 §5)
    # Observable mesh-node registry — the memory_servers pattern minus the
    # secret machinery: healthz carries no token, so there is no token_ref,
    # no state column (health is probed live, never persisted) and no
    # per-node action log beyond the shared events audit.
    def list_mesh_nodes(self, include_disabled: bool = True) -> list[dict[str, Any]]:
        q = "SELECT * FROM mesh_nodes" + ("" if include_disabled else " WHERE enabled=1")
        with self._lock, self._conn() as db:
            rows = [dict(r) for r in db.execute(
                f"{q} ORDER BY sort_order, name").fetchall()]
        return rows

    def get_mesh_node(self, name: str) -> dict[str, Any] | None:
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM mesh_nodes WHERE name=?", (name,)
            ).fetchone()
        return dict(row) if row else None

    def upsert_mesh_node(self, spec: dict[str, Any]) -> dict[str, Any] | None:
        """Insert or fully update one mesh node. The UPDATE branch also
        flips ``enabled`` (nodes have no separate action endpoint — the
        owner manages them via the API, not the UI)."""
        name = spec["name"]
        now = _now()
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT name FROM mesh_nodes WHERE name=?", (name,)
            ).fetchone()
            if row is None:
                pos = db.execute(
                    "SELECT COALESCE(MAX(sort_order)+1, 0) AS p FROM mesh_nodes"
                ).fetchone()["p"]
                db.execute(
                    """INSERT INTO mesh_nodes
                           (name, base_url, description, enabled, sort_order,
                            created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?)""",
                    (name, spec["base_url"], spec.get("description", ""),
                     1 if spec.get("enabled", True) else 0, pos, now, now),
                )
                self._log(db, "mesh_node.created", None, {"node": name})
            else:
                db.execute(
                    """UPDATE mesh_nodes SET base_url=?, description=?,
                           enabled=?, updated_at=? WHERE name=?""",
                    (spec["base_url"], spec.get("description", ""),
                     1 if spec.get("enabled", True) else 0, now, name),
                )
                self._log(db, "mesh_node.updated", None, {"node": name})
        return self.get_mesh_node(name)

    def delete_mesh_node(self, name: str) -> bool:
        """Remove a node from the board registry (the node itself is
        untouched — mirrors delete_server semantics)."""
        with self._lock, self._conn() as db:
            cur = db.execute("DELETE FROM mesh_nodes WHERE name=?", (name,))
            deleted = cur.rowcount > 0
            if deleted:
                self._log(db, "mesh_node.deleted", None, {"node": name})
        return deleted

    # ------------------------------------------------------- memory groups
    def list_groups(self) -> list[dict[str, Any]]:
        with self._lock, self._conn() as db:
            rows = [dict(r) for r in db.execute(
                "SELECT * FROM memory_groups ORDER BY name").fetchall()]
            for r in rows:
                r["servers"] = [
                    x["name"] for x in db.execute(
                        "SELECT name FROM memory_servers WHERE group_name=? "
                        "ORDER BY sort_order, name", (r["name"],)
                    ).fetchall()
                ]
        return rows

    def upsert_group(self, name: str, title: str = "", description: str = "") -> dict[str, Any]:
        now = _now()
        with self._lock, self._conn() as db:
            db.execute(
                """INSERT INTO memory_groups (name, title, description, created_at)
                       VALUES (?,?,?,?)
                   ON CONFLICT(name) DO UPDATE SET
                       title=excluded.title, description=excluded.description""",
                (name, title or name, description, now),
            )
            self._log(db, "group.saved", None, {"group": name})
        return next((g for g in self.list_groups() if g["name"] == name), None)  # type: ignore[return-value]

    def delete_group(self, name: str) -> bool:
        """Delete a group; its servers fall back to group 'default'."""
        with self._lock, self._conn() as db:
            cur = db.execute("DELETE FROM memory_groups WHERE name=?", (name,))
            deleted = cur.rowcount > 0
            if deleted:
                db.execute(
                    "UPDATE memory_servers SET group_name='default' WHERE group_name=?",
                    (name,),
                )
                self._log(db, "group.deleted", None, {"group": name})
        return deleted

    def set_server_group(self, name: str, group: str) -> dict[str, Any] | None:
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT name FROM memory_servers WHERE name=?", (name,)
            ).fetchone()
            if row is None:
                return None
            db.execute(
                "UPDATE memory_servers SET group_name=?, updated_at=? WHERE name=?",
                (group, _now(), name),
            )
            self._log(db, "server.moved", None, {"server": name, "group": group})
        return self.get_server(name)

    # -------------------------------------------------------- notifications
    def notify(self, category: str, title: str, message: str = "",
               task_id: str | None = None) -> dict[str, Any]:
        if category not in ("system", "work"):
            category = "system"
        with self._lock, self._conn() as db:
            cur = db.execute(
                "INSERT INTO notifications (ts, category, title, message, task_id) "
                "VALUES (?,?,?,?,?)",
                (_now(), category, title[:200], message[:500], task_id),
            )
            nid = cur.lastrowid
        return {"id": nid, "category": category, "title": title, "message": message,
                "task_id": task_id, "ts": _now(), "read": 0}

    def notifications(self, after_id: int = 0, limit: int = 50,
                      unread_only: bool = False) -> list[dict[str, Any]]:
        q = "SELECT * FROM notifications WHERE id > ?"
        params: list[Any] = [after_id]
        if unread_only:
            q += " AND read=0"
        q += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self._lock, self._conn() as db:
            rows = [dict(r) for r in db.execute(q, params).fetchall()]
        for r in rows:
            r["read"] = bool(r["read"])
        return rows

    def unread_count(self) -> int:
        with self._lock, self._conn() as db:
            return int(db.execute(
                "SELECT COUNT(*) AS n FROM notifications WHERE read=0"
            ).fetchone()["n"])

    def mark_read(self, nid: int | None = None) -> bool:
        with self._lock, self._conn() as db:
            if nid is None:
                db.execute("UPDATE notifications SET read=1 WHERE read=0")
            else:
                db.execute("UPDATE notifications SET read=1 WHERE id=?", (nid,))
        return True

    # ------------------------------------------------------------- archive
    def archive_task(self, task_id: str, actor: str = "") -> bool:
        """Archive a task, remembering its current column in ``archived_from``
        (BE-11b) so unarchive can put it back. ``actor``: optional
        task-history attribution (scope v1 device leg)."""
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT col FROM tasks WHERE id=? AND archived=0",
                (task_id,),
            ).fetchone()
            if row is None:
                return False
            db.execute(
                "UPDATE tasks SET archived=1, archived_from=col, updated_at=? WHERE id=?",
                (_now(), task_id),
            )
            payload: dict[str, Any] = {"from": row["col"]}
            if actor:
                payload["actor"] = actor[:120]
            self._log(db, "task.archived", task_id, payload)
        return True

    def unarchive_task(self, task_id: str, actor: str = "") -> dict[str, Any] | None:
        """Restore an archived task (BE-11b). It returns to its pre-archive
        column (``archived_from``); rows archived before that column existed
        (``archived_from=''``) — or carrying a value outside the column
        dictionary — fall back to ``open``. Status re-syncs via
        COLUMN_STATUS_MAP (same semantics as move). ``validating_since`` is
        deliberately untouched: archiving is a board flag orthogonal to the
        column, and a task returning to the validation lane with an old
        stamp is honestly overdue — it still needs the decision."""
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT archived, archived_from FROM tasks WHERE id=?",
                (task_id,),
            ).fetchone()
            if row is None or not row["archived"]:
                return None
            col = row["archived_from"] or "open"
            if col not in VALID_STATUSES:
                # Legacy garbage must not hit the 7-column CHECK
                # (IntegrityError → 500) — documented fallback instead.
                col = "open"
            db.execute(
                "UPDATE tasks SET archived=0, col=?, status=?, updated_at=? WHERE id=?",
                (col, COLUMN_STATUS_MAP[col], _now(), task_id),
            )
            payload: dict[str, Any] = {"to": col}
            if actor:
                payload["actor"] = actor[:120]
            self._log(db, "task.unarchived", task_id, payload)
        return self.task(task_id)

    def archived_tasks(self, q: str = "", status: str = "", col: str = "",
                       agent: str = "", project: str = "") -> list[dict[str, Any]]:
        """Archive v2 (BE-11b): full filtered listing, newest first.
        ``q`` is a LIKE match on title/summary; ``agent`` matches a member
        of the agents JSON array. Pagination (limit/offset) is applied by
        the API layer — the archive is small and the API also needs the
        unpaginated set for the per-project grouping."""
        where = ["archived=1"]
        params: list[Any] = []
        if q:
            like = f"%{q}%"
            where.append("(title LIKE ? OR summary LIKE ?)")
            params += [like, like]
        if status:
            where.append("status=?")
            params.append(status)
        if col:
            where.append("col=?")
            params.append(col)
        if agent:
            # exact member match inside the JSON array: "agent-name"
            where.append(r"agents LIKE ?")
            params.append(f'%"{agent}"%')
        if project:
            where.append("project=?")
            params.append(project)
        cond = " AND ".join(where)
        with self._lock, self._conn() as db:
            rows = [dict(r) for r in db.execute(
                f"SELECT * FROM tasks WHERE {cond} ORDER BY updated_at DESC",  # noqa: S608 — fragments from a fixed allow-list, values bound
                params,
            ).fetchall()]
        for t in rows:
            for k in ("agents", "specialists", "memory_ids", "mnemos_tags"):
                t[k] = _loads(t[k])
        return rows

    # ------------------------------------------------------- agent reports
    def add_report(self, task_id: str, body: str, kind: str,
                   agent: str = "", *, identity_mismatch: bool = False,
                   ) -> tuple[dict[str, Any], list[int]] | None:
        """Append an agent report to a task (BE-11a). A new ``final`` report
        supersedes all previous live finals (they stay in history flagged
        ``superseded``); intermediates are never touched. Returns
        (report, superseded_ids) or None when the task does not exist.

        ARCH-9: ``identity_mismatch`` flags a report whose declared agent
        string disagrees with the token-backed executor (spoofing signal,
        Amd 2 §7) — it lands in the task.report audit payload."""
        if kind not in REPORT_KINDS:
            raise ValueError(f"invalid report kind: {kind}")
        text = body.strip()
        if not text:
            raise ValueError("report body is empty")
        agent = agent[:120]
        now = _now()
        with self._lock, self._conn() as db:
            if db.execute("SELECT id FROM tasks WHERE id=?",
                          (task_id,)).fetchone() is None:
                return None
            superseded_ids: list[int] = []
            if kind == "final":
                rows = db.execute(
                    "SELECT id FROM task_reports "
                    "WHERE task_id=? AND kind='final' AND superseded=0",
                    (task_id,),
                ).fetchall()
                superseded_ids = [r["id"] for r in rows]
                if superseded_ids:
                    marks = ", ".join("?" for _ in superseded_ids)
                    db.execute(
                        f"UPDATE task_reports SET superseded=1 WHERE id IN ({marks})",
                        superseded_ids,
                    )
            cur = db.execute(
                "INSERT INTO task_reports (task_id, kind, agent, body, human_body, superseded, created_at) "
                "VALUES (?,?,?,?,?,0,?)",
                (task_id, kind, agent, text,
                 _normalize_text(text), now),
            )
            rid = int(cur.lastrowid)
            payload: dict[str, Any] = {
                "report_id": rid, "kind": kind, "agent": agent,
                "superseded": superseded_ids}
            if identity_mismatch:
                payload["identity_mismatch"] = True
            self._log(db, "task.report", task_id, payload)
        report = {"id": rid, "task_id": task_id, "kind": kind, "agent": agent,
                  "body": text, "human_body": _normalize_text(text),
                  "superseded": False, "created_at": now}
        return report, superseded_ids

    def list_reports(self, task_id: str) -> list[dict[str, Any]] | None:
        """Chronological report history for a task; None when the task does
        not exist (distinguishing an empty history from a missing task)."""
        with self._lock, self._conn() as db:
            if db.execute("SELECT id FROM tasks WHERE id=?",
                          (task_id,)).fetchone() is None:
                return None
            rows = [dict(r) for r in db.execute(
                "SELECT id, task_id, kind, agent, body, human_body, "
                "superseded, created_at "
                "FROM task_reports WHERE task_id=? ORDER BY id ASC",
                (task_id,),
            ).fetchall()]
        for r in rows:
            r["superseded"] = bool(r["superseded"])
        return rows

    def list_recent_reports(self, *, task_id: str | None = None,
                            kind: str | None = None, limit: int = 50,
                            before_id: int | None = None,
                            include_superseded: bool = False,
                            ) -> list[dict[str, Any]]:
        """Cross-task report feed, freshest first (CV-6: the Agents-domain
        activity stream). Rows in the same house shape as ``list_reports``.

        Filters: ``task_id`` exact, ``kind`` exact (REPORT_KINDS only —
        ValueError on garbage; the endpoint maps it to 422). Cursor
        pagination: ``before_id`` keeps rows with id strictly below it, so
        pages stay stable while new reports land (no offset drift); the
        caller owns the limit clamp. A ``task_id`` that matches nothing —
        including an unknown task — yields an EMPTY page, not an error:
        unlike per-task ``list_reports`` the feed addresses no single
        entity, so there is nothing to 404 on (endpoint-level contract).

        Superseded finals are excluded by default — the live feed shows one
        final per task; ``include_superseded`` restores them flagged."""
        if kind is not None and kind not in REPORT_KINDS:
            raise ValueError(f"invalid report kind: {kind}")
        where: list[str] = []
        params: list[Any] = []
        if task_id is not None:
            where.append("task_id=?")
            params.append(task_id)
        if kind is not None:
            where.append("kind=?")
            params.append(kind)
        if not include_superseded:
            where.append("superseded=0")
        if before_id is not None:
            where.append("id<?")
            params.append(before_id)
        cond = f" WHERE {' AND '.join(where)}" if where else ""
        with self._lock, self._conn() as db:
            rows = [dict(r) for r in db.execute(
                "SELECT id, task_id, kind, agent, body, human_body, "
                "superseded, created_at "
                f"FROM task_reports{cond} ORDER BY id DESC LIMIT ?",  # noqa: S608 — fragments from a fixed allow-list, values bound
                (*params, limit),
            ).fetchall()]
        for r in rows:
            r["superseded"] = bool(r["superseded"])
        return rows

    # ------------------------------------------------------- assignments
    # ADR 0009 phase 1: assignment queue (variant A′). One connection per
    # call under the write lock; every multi-step transition (claim+move,
    # finish+move) is a single transaction, so correctness is structural
    # (SQLite single-writer) rather than conventional.

    def _assignment(self, db: sqlite3.Connection,
                    assignment_id: int) -> dict[str, Any] | None:
        row = db.execute(
            "SELECT * FROM task_assignments WHERE id=?", (assignment_id,)
        ).fetchone()
        if row is None:
            return None
        a = dict(row)
        a["topics"] = _loads(a.get("topics") or "[]")
        return a

    @staticmethod
    def _executor_transport(db: sqlite3.Connection, executor_id: str) -> str:
        """Transport tag for assignment audit events (Amd 2 §7: executor_id
        + transport ride together). Empty for an empty id or an executor
        deleted from the registry (attribution strings outlive rows —
        DELETE deliberately keeps assignments untouched)."""
        if not executor_id:
            return ""
        row = db.execute(
            "SELECT transport FROM executors WHERE id=?",
            (executor_id,)).fetchone()
        return row["transport"] if row else ""

    @staticmethod
    def _claim_token_matches(stored: str | None, token: str | None) -> bool:
        """Constant-time claim-token comparison (correctness boundary)."""
        if not stored or not token:
            return False
        return hmac.compare_digest(stored, token)

    @staticmethod
    def _task_in_txn(db: sqlite3.Connection, task_id: str) -> dict[str, Any] | None:
        row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            return None
        t = dict(row)
        for k in ("agents", "specialists", "memory_ids", "mnemos_tags"):
            t[k] = _loads(t[k])
        return t

    def _create_assignment(self, db: sqlite3.Connection, task_id: str,
                           specialist: str, harness: str = "zcode",
                           created_by: str = "owner",
                           executor_id: str = "") -> dict[str, Any]:
        """In-transaction core of create_assignment (ADR 0013 §4: the S2
        engine and the S1 manual run-now insert the assignment "by the same
        private code path as create_assignment"). Caller owns the lock and
        the transaction; same gates, same errors as the public wrapper."""
        task = db.execute(
            """SELECT spec, archived, status, mnemos_tags, project
               FROM tasks WHERE id=?""", (task_id,)
        ).fetchone()
        if task is None:
            raise AssignmentNotFoundError(f"task {task_id} not found")
        if task["archived"]:
            raise TaskNotAssignableError(
                f"task {task_id} is archived — assignment refused")
        if task["status"] in TERMINAL_TASK_STATUSES:
            raise TaskNotAssignableError(
                f"task {task_id} is terminal ({task['status']}) — "
                "assignment refused")
        # Wave 3C: the nomination gate lives HERE, in-transaction, not on
        # the UI route alone — the manual run-now (and the future S2
        # engine) mint through this same private path, and a gate on the
        # route only would let them nominate a DELETED harness (a zombie
        # queued row holding the ≤1-active slot, launchable by nobody).
        known = self._harness_names_db(db)
        if harness not in known:
            raise UnknownHarnessError(
                f"unknown harness: {harness}; known: {sorted(known)}")
        # Loop S-step 1: the declared specialist is normalized to its slug
        # at mint time (display name «@GCW: Tech Lead» → ``gcw-tech-lead``)
        # so the stored row and every wire payload carry the canonical form
        # the poller allowlists match on. A name that does NOT normalize is
        # kept verbatim and journaled (honest miss) — never silently
        # dropped and never a rejection: the poller may still know it.
        specialist_raw = specialist.strip()[:120]
        specialist_slug = normalize_specialist(specialist_raw)
        specialist_stored = specialist_slug or specialist_raw
        active = db.execute(
            "SELECT COUNT(*) AS n FROM task_assignments "
            "WHERE task_id=? AND state IN ('queued','claimed','running')",
            (task_id,),
        ).fetchone()["n"]
        if active:
            raise AssignmentConflictError(
                f"task {task_id} already has an active assignment")
        spec = task["spec"] or ""
        spec_hash = hashlib.sha256(spec.encode("utf-8")).hexdigest()
        # ARCH-9 (Amd 2 §9): denormalized topics — the project/domain
        # tags mesh subscription filters need without joining through
        # mnemos. project:<slug> from the task's project column is
        # included when mnemos_tags does not already carry it (the
        # column is the canonical project; metadata tier only).
        topics = [t for t in _loads(task["mnemos_tags"])
                  if isinstance(t, str)
                  and t.startswith(("project:", "domain:"))]
        if task["project"] and f"project:{task['project']}" not in topics:
            topics.insert(0, f"project:{task['project']}")
        try:
            cur = db.execute(
                """INSERT INTO task_assignments
                       (task_id, specialist, harness, state, created_by, note,
                        spec_snapshot, spec_hash, executor_id, topics, created_at)
                       VALUES (?,?,?,'queued',?,?,?,?,?,?,?)""",
                (task_id, specialist_stored, harness,
                 created_by[:120], "", spec[:SPEC_SNAPSHOT_CAP], spec_hash,
                 executor_id.strip()[:120], json.dumps(topics), _now()),
            )
        except sqlite3.IntegrityError as exc:
            # P3a: the partial unique index is the structural backstop
            # for the ≤1-active invariant (create-side check raced).
            raise AssignmentConflictError(
                f"task {task_id} already has an active assignment") from exc
        aid = int(cur.lastrowid)
        created_payload: dict[str, Any] = {
            "assignment_id": aid, "specialist": specialist_stored,
            "harness": harness, "created_by": created_by[:120],
            "executor_id": executor_id.strip()[:120], "spec_hash": spec_hash,
            "topics": topics,
        }
        if specialist_slug and specialist_slug != specialist_raw:
            created_payload["specialist_raw"] = specialist_raw
        self._log(db, "assignment.created", task_id, created_payload)
        if specialist_raw and not specialist_slug:
            # Honest miss (S-step 1): the declared name carries no
            # normalizable slug form — journaled with the reason, the
            # nomination still stands verbatim.
            self._log(db, "assignment.specialist_unnormalized", task_id, {
                "assignment_id": aid, "specialist": specialist_raw,
                "reason": "display name does not normalize to a slug form",
            })
        pin = executor_id.strip()[:120]
        if pin:
            # Loop S-step 2 (mint-time leg): a pin onto an executor that is
            # already ineligible (missing / disabled / revoked) is honest
            # from the first second — journaled with human words; the
            # standing waiting status (computed per GET) keeps it honest
            # when the executor is switched off LATER (the id=9 ghost
            # story: nominated alive, disabled a day later).
            waiting = self._pin_waiting_reason_db(db, pin)
            if waiting is not None:
                self._log(db, "assignment.pin_waiting", task_id, {
                    "assignment_id": aid, "executor_id": pin,
                    "reason_code": waiting["code"],
                    "reason": waiting["reason"].format(executor=pin),
                })
        return self._assignment(db, aid)  # type: ignore[return-value]

    def create_assignment(self, task_id: str, specialist: str,
                          harness: str = "zcode", created_by: str = "owner",
                          executor_id: str = "") -> dict[str, Any]:
        """Queue an execution attempt on a task (ADR 0009 §3).

        Copies the task spec into an immutable ``spec_snapshot`` (capped at
        SPEC_SNAPSHOT_CAP, plain truncation) plus ``spec_hash`` = sha256 hex
        over the FULL spec. The poller executes the snapshot, never the live
        spec (A2: closes the edit-after-review-before-claim TOCTOU window).
        ``executor_id`` is a plain stored designation (ARCH-9 contract); no
        registry exists in phase 1, so nothing validates it.

        Raises:
            AssignmentNotFoundError — task id unknown (404 upstream);
            TaskNotAssignableError — task archived or workflow-terminal (422);
            UnknownHarnessError — harness absent from the dictionary (422;
                          wave 3C — the gate lives in the in-transaction
                          core, so run-now and the S2 engine are gated too);
            AssignmentConflictError — the task already has an active
                                      assignment: the ≤1 invariant (409).
        """
        with self._lock, self._conn() as db:
            return self._create_assignment(
                db, task_id, specialist, harness, created_by, executor_id)

    def assignments(self, state: str | None = None,
                    task_id: str | None = None,
                    by: str | None = None) -> list[dict[str, Any]]:
        """Assignment listing (poller inbox + UI badge source). ``state`` /
        ``task_id`` are optional exact filters; ``by='automation'`` keeps
        only engine-minted rows (``created_by LIKE 'automation:%'`` —
        ADR 0013 §2); oldest first (queue order)."""
        q = "SELECT * FROM task_assignments"
        where: list[str] = []
        params: list[Any] = []
        if by == "automation":
            where.append("created_by LIKE 'automation:%'")
        if state is not None:
            where.append("state=?")
            params.append(state)
        if task_id is not None:
            where.append("task_id=?")
            params.append(task_id)
        if where:
            q += " WHERE " + " AND ".join(where)
        q += " ORDER BY id ASC"
        with self._lock, self._conn() as db:
            rows = [dict(r) for r in db.execute(q, params).fetchall()]
        for r in rows:
            r["topics"] = _loads(r.get("topics") or "[]")
        return rows

    def claim_assignment(self, assignment_id: int, claimed_by: str,
                         executor_id: str = "", *, token_executor_id: str | None = None,
                         ) -> tuple[dict[str, Any], str, dict[str, Any] | None, bool]:
        """Atomic claim (ADR 0009 A4): CAS ``UPDATE ... WHERE state='queued'``
        + rowcount check, with the task column move open → in-progress in
        the SAME transaction. Two pollers racing → one 200, one 409.

        Executor identity (ARCH-9): ``token_executor_id`` is the
        token-BACKED executor id (executor-secret auth at the route);
        ``executor_id`` is the declared body field. Only explicit pins are
        enforced (Amd 2 §5), inside this same transaction:
        - pinned assignment + no token executor → AssignmentConflictError
          (409: the pin conflicts with a generic machine claim);
        - pinned assignment + token executor of ANOTHER executor →
          AssignmentTokenError (403: identity mismatch, spoofing gate);
        - declared executor_id contradicting the token identity → 403.
        The token-backed identity is authoritative for attribution.

        PR #13 review P3c: a task archived AFTER the assignment was created
        refuses the claim (422) — a poller must not execute work whose task
        left the board between nomination and claim.

        Returns (assignment, claim_token, task_after, moved). The token is
        generated here (secrets.token_hex(16)) and handed to the caller —
        it is never re-derivable afterwards.
        """
        token = secrets.token_hex(16)
        now = _now()
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM task_assignments WHERE id=?",
                (assignment_id,),
            ).fetchone()
            if row is None:
                raise AssignmentNotFoundError(
                    f"assignment {assignment_id} not found")
            task_id = row["task_id"]
            pin = (row["executor_id"] or "").strip()
            if pin:
                if token_executor_id is None:
                    raise AssignmentConflictError(
                        f"assignment {assignment_id} is explicitly pinned to "
                        f"executor '{pin}' — that executor's token is required "
                        "to claim it")
                if token_executor_id != pin:
                    raise AssignmentTokenError(
                        f"assignment {assignment_id} is pinned to executor "
                        f"'{pin}'; the token belongs to '{token_executor_id}'")
            if (executor_id.strip() and token_executor_id is not None
                    and executor_id.strip() != token_executor_id):
                raise AssignmentTokenError(
                    f"declared executor_id '{executor_id.strip()}' does not "
                    f"match the token-backed executor '{token_executor_id}'")
            effective_executor = (token_executor_id if token_executor_id
                                  else executor_id.strip())
            # P3c: archived-after-creation guard
            trow = db.execute(
                "SELECT archived FROM tasks WHERE id=?", (task_id,)).fetchone()
            if trow is None or trow["archived"]:
                raise TaskNotAssignableError(
                    f"task {task_id} is archived (or gone) — claim refused")
            try:
                cur = db.execute(
                    "UPDATE task_assignments SET state='claimed', claimed_by=?, "
                    "claim_token=?, claimed_at=?, claimed_by_executor=? "
                    "WHERE id=? AND state='queued' "
                    "AND (NULLIF(not_before, '') IS NULL OR not_before <= ?)",
                    (claimed_by.strip()[:120], token, now,
                     effective_executor[:120], assignment_id, now),
                )
            except sqlite3.IntegrityError as exc:
                raise AssignmentConflictError(
                    f"assignment {assignment_id} is not queued "
                    "(already claimed or terminal)") from exc
            if cur.rowcount != 1:
                raise AssignmentConflictError(
                    f"assignment {assignment_id} is not queued "
                    "(already claimed or terminal)")
            self._log(db, "assignment.claimed", task_id, {
                "assignment_id": assignment_id,
                "claimed_by": claimed_by.strip()[:120],
                "executor_id": effective_executor[:120],
                # Amd 2 §7 (PR #18 F6b): executor identity rides with its
                # transport on assignment events
                "transport": self._executor_transport(
                    db, effective_executor[:120]),
            })
            # Task column move, same transaction, only from 'open': the ADR
            # mapping is claim → open→in-progress (WF-1 §4.2 — an agent may
            # move its own task). Any other column stays untouched.
            moved = False
            trow = db.execute(
                "SELECT col FROM tasks WHERE id=?", (task_id,)).fetchone()
            if trow is not None and trow["col"] == "open":
                pos = db.execute(
                    "SELECT COALESCE(MAX(position)+1, 0) AS p FROM tasks "
                    "WHERE col='in-progress'",
                ).fetchone()["p"]
                db.execute(
                    "UPDATE tasks SET col='in-progress', status='in-progress', "
                    "position=?, updated_at=? WHERE id=?",
                    (pos, now, task_id),
                )
                self._log(db, "task.moved", task_id,
                          {"from": "open", "to": "in-progress"})
                moved = True
            task = self._task_in_txn(db, task_id)
            assignment = self._assignment(db, assignment_id)
        return assignment, token, task, moved

    def start_assignment(self, assignment_id: int, token: str) -> dict[str, Any]:
        """claimed → running. ``heartbeat_at`` starts at start (executor
        liveness baseline for the phase-3 reaper)."""
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM task_assignments WHERE id=?", (assignment_id,)
            ).fetchone()
            if row is None:
                raise AssignmentNotFoundError(
                    f"assignment {assignment_id} not found")
            if not self._claim_token_matches(row["claim_token"], token):
                raise AssignmentTokenError("claim_token mismatch")
            if row["state"] != "claimed":
                raise AssignmentConflictError(
                    f"assignment {assignment_id} is {row['state']}, "
                    "expected claimed")
            now = _now()
            db.execute(
                "UPDATE task_assignments SET state='running', started_at=?, "
                "heartbeat_at=? WHERE id=?", (now, now, assignment_id))
            self._log(db, "assignment.started", row["task_id"],
                      {"assignment_id": assignment_id})
            return self._assignment(db, assignment_id)  # type: ignore[return-value]

    def heartbeat_assignment(self, assignment_id: int, token: str,
                             note: str = "") -> dict[str, Any]:
        """Executor liveness tick (poller-driven, ~60 s). 409 unless running
        — a 409 on an expired assignment doubles as the kill signal to the
        poller (ADR 0009 §10). No audit event: heartbeats are noise.

        ARCH-9 presence piggyback: when the assignment carries a
        claimed_by_executor attribution, the same tick refreshes that
        executor's last_seen (presence clock) in this transaction — the
        poller's assignment heartbeat doubles as its presence heartbeat.
        Revoked executors do not tick (touch_executor_last_seen gate)."""
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM task_assignments WHERE id=?", (assignment_id,)
            ).fetchone()
            if row is None:
                raise AssignmentNotFoundError(
                    f"assignment {assignment_id} not found")
            if not self._claim_token_matches(row["claim_token"], token):
                raise AssignmentTokenError("claim_token mismatch")
            if row["state"] != "running":
                raise AssignmentConflictError(
                    f"assignment {assignment_id} is {row['state']}, "
                    "expected running")
            db.execute(
                "UPDATE task_assignments SET heartbeat_at=?, "
                "note=COALESCE(NULLIF(?,''), note) WHERE id=?",
                (_now(), note, assignment_id),
            )
            if row["claimed_by_executor"]:
                db.execute(
                    "UPDATE executors SET last_seen=? "
                    "WHERE id=? AND state<>'revoked'",
                    (_now(), row["claimed_by_executor"]),
                )
            return self._assignment(db, assignment_id)  # type: ignore[return-value]

    # Terminal outcome → assignment state (the audit/SSE kind mirrors it).
    _FINISH_TARGET_STATE = {
        "complete": "done", "fail": "failed",
        "cancel": "cancelled", "expired": "expired",
    }
    # Source states each outcome is legal from (ADR 0009 §3 diagram).
    _FINISH_SOURCE_STATES = {
        "complete": ("running",),
        "fail": ("claimed", "running"),
        "cancel": ("queued", "claimed", "running"),
        "expired": ("claimed", "running"),   # reaper only (phase 3)
    }
    # Task column mapping (ADR 0009 §3) — applied only for the task's LAST
    # active assignment and only from the source column:
    #   complete → resolved (NOT done: acceptance resolved→done stays owner);
    #   fail/expired → blocked ("in-progress with no live executor" is a lie);
    #   cancel → open.
    _FINISH_TASK_TARGET = {
        "complete": ("in-progress", "resolved"),
        "fail": ("in-progress", "blocked"),
        "expired": ("in-progress", "blocked"),
        "cancel": ("in-progress", "open"),
    }

    def finish_assignment(self, assignment_id: int, outcome: str,
                          note: str = "", *, token: str | None = None,
                          claimed_by: str | None = None,
                          token_executor_id: str | None = None,
                          allow_claimed_by_fallback: bool = False,
                          ) -> tuple[dict[str, Any], dict[str, Any] | None, str | None, str | None]:
        """Terminal transition + task column mapping.

        Token policy (correctness boundary + ARCH-9 identity gates):
        - complete: claim_token required, must match;
        - fail (security review PR #18, F1): the claimed_by string is
          SELF-ASSERTED and openly readable via GET /api/assignments —
          an approved executor must not be able to fail a foreign
          assignment by declaring the victim's name. Accepted:
          (a) a matching claim_token; OR
          (b) the token-BACKED executor identity equals the assignment's
              claimed_by_executor (``token_executor_id`` from the route —
              the mesh-leg recovery path: the executor lost its
              claim_token but still holds its secret); OR
          (c) a claimed_by string match — ONLY for the board-token class
              (``allow_claimed_by_fallback``; the laptop poller's
              recovery sweep authenticates with the board token, which
              is board-class trust, and has no executor secret);
        - cancel: no claim token — the owner's UI token is the auth (route);
        - expired: in-process reaper (phase 3), no token by construction.

        Returns (assignment, task_after, moved_from, moved_to); the move
        applies only when no OTHER active assignment holds the task.
        """
        target = self._FINISH_TARGET_STATE.get(outcome)
        if target is None:
            raise ValueError(f"invalid outcome: {outcome}")
        allowed_states = self._FINISH_SOURCE_STATES[outcome]
        now = _now()
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM task_assignments WHERE id=?", (assignment_id,)
            ).fetchone()
            if row is None:
                raise AssignmentNotFoundError(
                    f"assignment {assignment_id} not found")
            if outcome == "complete" and not self._claim_token_matches(
                    row["claim_token"], token):
                raise AssignmentTokenError("claim_token mismatch")
            if outcome == "fail" and not (
                    self._claim_token_matches(row["claim_token"], token)
                    or (token_executor_id
                        and token_executor_id == row["claimed_by_executor"])
                    or (allow_claimed_by_fallback and claimed_by
                        and row["claimed_by"] == claimed_by.strip())):
                raise AssignmentTokenError(
                    "claim_token, token-backed executor identity, or "
                    "board-class claimed_by match required to fail an "
                    "assignment")
            if row["state"] not in allowed_states:
                raise AssignmentConflictError(
                    f"assignment {assignment_id} is {row['state']}; "
                    f"'{outcome}' requires {' or '.join(allowed_states)}")
            if outcome == "expired" and not self._is_stale_for_reap(row):
                # The scan snapshot is stale: liveness moved inside the
                # scan→UPDATE window. Never expire a live assignment.
                raise AssignmentConflictError(
                    f"assignment {assignment_id} is no longer stale "
                    "(liveness updated after the reaper scan)")
            db.execute(
                "UPDATE task_assignments SET state=?, finished_at=?, "
                "note=COALESCE(NULLIF(?,''), note) WHERE id=?",
                (target, now, note, assignment_id))
            self._log(db, f"assignment.{target}", row["task_id"], {
                "assignment_id": assignment_id, "outcome": outcome,
                "by": (claimed_by or row["claimed_by"] or "")[:120],
                "executor_id": row["claimed_by_executor"][:120],
                # Amd 2 §7 (PR #18 F6b)
                "transport": self._executor_transport(
                    db, row["claimed_by_executor"]),
            })
            # Sibling guard: the column mapping belongs to the task's LAST
            # active assignment. The ≤1 create-side invariant keeps this a
            # no-op today; it stays as defense in depth for reaper paths.
            others = db.execute(
                "SELECT COUNT(*) AS n FROM task_assignments "
                "WHERE task_id=? AND id<>? "
                "AND state IN ('queued','claimed','running')",
                (row["task_id"], assignment_id),
            ).fetchone()["n"]
            moved_from = moved_to = None
            src, dst = self._FINISH_TASK_TARGET[outcome]
            trow = db.execute(
                "SELECT col FROM tasks WHERE id=?", (row["task_id"],)
            ).fetchone()
            if trow is not None and not others and trow["col"] == src:
                pos = db.execute(
                    "SELECT COALESCE(MAX(position)+1, 0) AS p FROM tasks "
                    "WHERE col=?", (dst,),
                ).fetchone()["p"]
                db.execute(
                    "UPDATE tasks SET col=?, status=?, position=?, updated_at=? "
                    "WHERE id=?", (dst, dst, pos, now, row["task_id"]))
                self._log(db, "task.moved", row["task_id"],
                          {"from": src, "to": dst})
                moved_from, moved_to = src, dst
            task = self._task_in_txn(db, row["task_id"])
            assignment = self._assignment(db, assignment_id)
        return assignment, task, moved_from, moved_to

    # ------------------------------------------- reaper scan (phase 3)
    # ADR 0009 §10: wall-clock staleness candidates for the in-process
    # reaper loop (app.py lifespan). Read-only scan; the terminal transition
    # itself goes through finish_assignment(outcome='expired'), so the audit
    # trail and the task-column mapping stay identical to the API paths.
    # Wall-clock on STORED timestamps — restart-safe: rows that went stale
    # during downtime are caught by the first tick after boot.

    @staticmethod
    def _is_stale_for_reap(row: Any) -> bool:
        """Deadline recheck inside the expire transaction (review P2):
        a heartbeat landing between the reaper scan and this UPDATE must
        not let a live assignment expire. Empty-string timestamps count as
        undatable (review P3) — never reaped."""
        def cutoff(seconds: float) -> str:
            return (datetime.now(timezone.utc) - timedelta(seconds=seconds)
                    ).isoformat(timespec="seconds")
        if row["state"] == "claimed":
            ts = row["claimed_at"] or ""
            return bool(ts) and ts < cutoff(REAP_CLAIM_AFTER_S)
        if row["state"] == "running":
            ts = (row["heartbeat_at"] or row["started_at"]
                  or row["claimed_at"] or "")
            return bool(ts) and ts < cutoff(REAP_HEARTBEAT_AFTER_S)
        return False

    def stale_assignments(self) -> list[dict[str, Any]]:
        """Active assignments past their deadlines (ADR 0009 §10).

        - ``claimed`` with no start for > REAP_CLAIM_AFTER_S;
        - ``running`` with no heartbeat for > REAP_HEARTBEAT_AFTER_S
          (liveness baseline is heartbeat_at — set at start; started_at /
          claimed_at are COALESCE fallbacks for hand-migrated rows).

        Each row comes back with a ``reap_reason`` field (finish note +
        notification message). An undatable row (NULL timestamps) is never
        reaped — the reaper must not destroy what it cannot date.
        """
        def cutoff(seconds: float) -> str:
            return (datetime.now(timezone.utc) - timedelta(seconds=seconds)
                    ).isoformat(timespec="seconds")

        rows: list[Any]
        with self._lock, self._conn() as db:
            rows = db.execute(
                """SELECT * FROM task_assignments
                   WHERE (state='claimed'
                          AND NULLIF(claimed_at, '') IS NOT NULL
                          AND claimed_at < ?)
                      OR (state='running'
                          AND COALESCE(NULLIF(heartbeat_at, ''),
                                       NULLIF(started_at, ''),
                                       NULLIF(claimed_at, ''))
                              IS NOT NULL
                          AND COALESCE(NULLIF(heartbeat_at, ''),
                                       NULLIF(started_at, ''),
                                       NULLIF(claimed_at, ''))
                              < ?)
                   ORDER BY id ASC""",
                (cutoff(REAP_CLAIM_AFTER_S), cutoff(REAP_HEARTBEAT_AFTER_S)),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            a = dict(r)
            claimed = a["state"] == "claimed"
            deadline_s = REAP_CLAIM_AFTER_S if claimed else REAP_HEARTBEAT_AFTER_S
            a["reap_reason"] = (
                f"reaper: {a['state']} без "
                f"{'start' if claimed else 'heartbeat'} "
                f"> {int(deadline_s // 60)} мин")
            out.append(a)
        return out

    def stagnant_queued_assignments(self) -> list[dict[str, Any]]:
        """``queued`` assignments older than REAP_QUEUED_AFTER_S — a dead
        poller must be diagnosable, not silent (ADR 0009 §4). Notification
        only: the state stays queued; cancelling stays the owner's call."""
        cut = (datetime.now(timezone.utc)
               - timedelta(seconds=REAP_QUEUED_AFTER_S)
               ).isoformat(timespec="seconds")
        with self._lock, self._conn() as db:
            rows = db.execute(
                """SELECT * FROM task_assignments
                   WHERE state='queued' AND created_at < ?
                   ORDER BY id ASC""",
                (cut,),
            ).fetchall()
        return [dict(r) for r in rows]

    # Loop S-step 3 (transport retries, verdict card
    # loop-verification-board-agents): a nomination caught in a transport
    # failure (mesh tunnel flap, board 503 window) must not burn on the
    # first reaper pass. A stale claimed/running row is REQUEUED with an
    # exponential backoff and an honest transport note; only after
    # REAP_TRANSPORT_MAX_ATTEMPTS requeues does the next stale pass expire
    # it (task → blocked, exactly as before). The documented 409 kill
    # signal is preserved verbatim: the claim_token is KEPT on the queued
    # row (expiry keeps it too — it is a correctness boundary, never
    # displayed), so the possibly-still-alive poller's next
    # heartbeat/complete passes the token gate and dies on the state gate
    # (409), while a fresh claim overwrites the token — no zombie
    # completion, no double-claim.
    REAP_TRANSPORT_MAX_ATTEMPTS = 3
    REAP_TRANSPORT_BACKOFF_BASE_S = 60.0
    REAP_TRANSPORT_BACKOFF_CAP_S = 1800.0

    def transport_requeue(self, assignment_id: int,
                          reason: str,
                          ) -> tuple[dict[str, Any], str | None, str | None] | None:
        """claimed/running → queued with attempt count + backoff (S-step 3).

        The reaper calls this instead of finish_assignment('expired') while
        the attempt budget lasts. Returns (assignment, moved_from,
        moved_to) — the task column walks back in-progress → open (the
        exact inverse of the claim mapping, applied only for the task's
        last active assignment, same discipline as finish_assignment) — or
        None when the budget is exhausted (the caller then expires
        honestly). Race-safe: the staleness recheck runs inside the
        transaction (same discipline as finish_assignment's expired path)
        and the CAS guards the source state.

        Raises:
            AssignmentNotFoundError — unknown id;
            AssignmentConflictError — not in a reapable state, or liveness
            moved inside the scan→UPDATE window.
        """
        now_dt = datetime.now(timezone.utc)
        now = _now()
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM task_assignments WHERE id=?",
                (assignment_id,)).fetchone()
            if row is None:
                raise AssignmentNotFoundError(
                    f"assignment {assignment_id} not found")
            if row["state"] not in ("claimed", "running"):
                raise AssignmentConflictError(
                    f"assignment {assignment_id} is {row['state']}; "
                    "transport requeue requires claimed or running")
            if int(row["attempts"] or 0) >= self.REAP_TRANSPORT_MAX_ATTEMPTS:
                return None   # budget spent — the caller expires honestly
            if not self._is_stale_for_reap(row):
                raise AssignmentConflictError(
                    f"assignment {assignment_id} is no longer stale "
                    "(liveness updated after the reaper scan)")
            attempts = int(row["attempts"] or 0) + 1
            backoff_s = min(
                self.REAP_TRANSPORT_BACKOFF_BASE_S * (2 ** (attempts - 1)),
                self.REAP_TRANSPORT_BACKOFF_CAP_S)
            not_before = (now_dt + timedelta(seconds=backoff_s)
                          ).isoformat(timespec="seconds")
            note = (f"транспорт: повтор "
                    f"{attempts}/{self.REAP_TRANSPORT_MAX_ATTEMPTS} — "
                    f"{reason.strip()}")[:400]
            db.execute(
                """UPDATE task_assignments
                   SET state='queued', claimed_by=NULL,
                       claimed_by_executor='', claimed_at=NULL,
                       started_at=NULL, heartbeat_at=NULL,
                       attempts=?, not_before=?, note=?
                   WHERE id=? AND state IN ('claimed','running')""",
                (attempts, not_before, note, assignment_id))
            # Task column: the inverse of the claim mapping — in-progress
            # → open (a queued assignment holding in-progress is the same
            # lie the ADR names for expiry), only for the task's LAST
            # active assignment, only from in-progress (owner-touched
            # columns stay untouched).
            moved_from = moved_to = None
            others = db.execute(
                "SELECT COUNT(*) AS n FROM task_assignments "
                "WHERE task_id=? AND id<>? "
                "AND state IN ('queued','claimed','running')",
                (row["task_id"], assignment_id),
            ).fetchone()["n"]
            trow = db.execute(
                "SELECT col FROM tasks WHERE id=?", (row["task_id"],)
            ).fetchone()
            if trow is not None and not others and trow["col"] == "in-progress":
                pos = db.execute(
                    "SELECT COALESCE(MAX(position)+1, 0) AS p FROM tasks "
                    "WHERE col='open'",
                ).fetchone()["p"]
                db.execute(
                    "UPDATE tasks SET col='open', status='open', "
                    "position=?, updated_at=? WHERE id=?",
                    (pos, now, row["task_id"]))
                moved_from, moved_to = "in-progress", "open"
            self._log(db, "assignment.transport_requeue", row["task_id"], {
                "assignment_id": assignment_id, "attempts": attempts,
                "not_before": not_before, "reason": reason.strip()[:400],
                "moved": [moved_from, moved_to] if moved_from else [],
                "executor_id": (row["claimed_by_executor"] or "")[:120],
                "transport": self._executor_transport(
                    db, row["claimed_by_executor"] or ""),
            })
            return self._assignment(db, assignment_id), moved_from, moved_to

    def unghost_assignment(self, assignment_id: int, *, mode: str = "unpin",
                           actor: str = "unghost-script") -> dict[str, Any]:
        """Resolve a ghost — a queued assignment pinned to an INELIGIBLE
        executor (the id=9 class: queued since 23.09, pinned to
        laptop-zcode-1, disabled 24.09). One-off migration primitive behind
        scripts/unghost_assignments.py; the owner-facing UI keeps its own
        cancel route.

        - ``mode='unpin'`` (default, reversible): the specialist slug is
          normalized (S-step 1 applied to data), the stale pin is cleared,
          an honest note names the reason — the nomination returns to the
          live queue where any eligible poller can claim it. The removed
          pin survives in the journal event.
        - ``mode='cancel'``: terminal cancelled with the reason in the
          note (the owner's "не нужно" verdict, recorded where it happened).

        Refuses (409-class) anything not queued and any row whose pin
        target became eligible again — the ghost class is defined by the
        waiting predicate, and the script must never fight a live owner.

        Returns the updated assignment.
        """
        if mode not in ("unpin", "cancel"):
            raise ValueError(f"invalid unghost mode: {mode}")
        now = _now()
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM task_assignments WHERE id=?",
                (assignment_id,)).fetchone()
            if row is None:
                raise AssignmentNotFoundError(
                    f"assignment {assignment_id} not found")
            if row["state"] != "queued":
                raise AssignmentConflictError(
                    f"assignment {assignment_id} is {row['state']}; "
                    "unghost requires queued")
            pin = (row["executor_id"] or "").strip()
            waiting = (self._pin_waiting_reason_db(db, pin)
                       if pin else None)
            if waiting is None:
                raise AssignmentConflictError(
                    f"assignment {assignment_id} is not a ghost: pin "
                    f"target '{pin}' is eligible")
            note = waiting["reason"]
            if mode == "cancel":
                db.execute(
                    "UPDATE task_assignments SET state='cancelled', "
                    "finished_at=?, note=COALESCE(NULLIF(?,''), note) "
                    "WHERE id=? AND state='queued'",
                    (now, f"разморожено миграцией: {note}", assignment_id))
                self._log(db, "assignment.cancelled", row["task_id"], {
                    "assignment_id": assignment_id, "outcome": "unghost",
                    "by": actor[:120], "reason": note,
                    "executor_id": pin,
                })
            else:
                raw = (row["specialist"] or "").strip()[:120]
                slug = normalize_specialist(raw)
                new_note = (row["note"] + " | " if row["note"] else "") + \
                    f"разморожено миграцией: {note}"
                db.execute(
                    """UPDATE task_assignments
                       SET executor_id='', specialist=?, note=?
                       WHERE id=? AND state='queued'""",
                    (slug or raw, new_note[:400], assignment_id))
                self._log(db, "assignment.ghost_unpinned", row["task_id"], {
                    "assignment_id": assignment_id, "by": actor[:120],
                    "executor_id_removed": pin,
                    "specialist_before": raw,
                    "specialist_after": slug or raw,
                    "reason": note,
                })
            return self._assignment(db, assignment_id)

    def notification_exists(self, task_id: str | None, message: str) -> bool:
        """Exact (task_id, message) match — the reaper's dedup for
        stagnation notices: one notification per assignment, not one per
        tick. The message embeds the assignment id, so a re-taken task
        gets a fresh notice for its new assignment. Notifications are
        never pruned, so the guard survives restarts."""
        with self._lock, self._conn() as db:
            return db.execute(
                "SELECT 1 FROM notifications "
                "WHERE task_id IS ? AND message=? LIMIT 1",
                (task_id, message),
            ).fetchone() is not None

    # -------------------------------------- WF-1 validation sweep (24 h)
    # Proposal §6: the scan half of the validation timeout. The write half
    # (tag + audit event) lives in mark_validation_timeout; the app-level
    # sweep loop drives both. Wall-clock on the STORED validating_since —
    # restart-safe: rows that went stale during downtime are caught by the
    # first tick after boot, and the tag is the double-processing guard.

    def stale_validating_tasks(self) -> list[dict[str, Any]]:
        """Live tasks in ``validating`` past VALIDATING_WINDOW_S and not
        yet flagged for the archcom branch. The tag filter is part of the
        SELECT so a flagged task is never re-selected; the write side
        re-checks it inside its transaction (scan→write race guard)."""
        cut = (datetime.now(timezone.utc)
               - timedelta(seconds=VALIDATING_WINDOW_S)
               ).isoformat(timespec="seconds")
        with self._lock, self._conn() as db:
            rows = db.execute(
                """SELECT * FROM tasks
                   WHERE col='validating' AND archived=0
                     AND NULLIF(validating_since, '') IS NOT NULL
                     AND validating_since < ?
                     AND mnemos_tags NOT LIKE ?
                   ORDER BY validating_since ASC""",
                (cut, f'%"{ARCHCOM_REVIEW_TAG}"%'),
            ).fetchall()
        return self._task_rows(rows)

    def mark_validation_timeout(self, task_id: str) -> dict[str, Any] | None:
        """Flag one overdue validating task for the archcom branch (WF-1
        proposal §4.1 outcome B): append ARCHCOM_REVIEW_TAG to mnemos_tags
        and write the task.validation-timeout audit event. The task is NOT
        moved — the confirm-or-return decision belongs to the owner/archcom.

        Idempotent: the tag is re-checked inside the transaction, so sweep
        reruns (and any racing second sweeper) can never double-tag.
        Deliberately NOT update_task(): that path enforces the 24h CONTENT
        edit window, which would lock the sweep out of exactly the tasks
        it exists for. Returns the updated task, or None when the task
        left the lane / was archived between scan and write."""
        with self._lock, self._conn() as db:
            row = db.execute(
                """SELECT * FROM tasks
                   WHERE id=? AND col='validating' AND archived=0""",
                (task_id,),
            ).fetchone()
            if row is None:
                return None
            tags = _loads(row["mnemos_tags"])
            if ARCHCOM_REVIEW_TAG in tags:
                return self._task_in_txn(db, task_id)
            tags.append(ARCHCOM_REVIEW_TAG)
            db.execute(
                "UPDATE tasks SET mnemos_tags=?, updated_at=? WHERE id=?",
                (json.dumps(tags), _now(), task_id),
            )
            self._log(db, "task.validation-timeout", task_id, {
                "tag": ARCHCOM_REVIEW_TAG,
                "validating_since": row["validating_since"],
            })
            return self._task_in_txn(db, task_id)

    # -------------------------------------- ME-076 auto-archive selectors
    # Scan halves of the archive TTL pass; the write half lives in
    # archive_task (done — the move) and the app-level notification dedupe
    # (resolved — a reminder, NEVER a move). The cutoff is a caller-built
    # ISO stamp compared lexicographically against the stored stamps, so
    # tests inject age by writing an old stamp — no fake-clock machinery.

    def stale_done_tasks(self, cutoff: str) -> list[dict[str, Any]]:
        """Live tasks in ``done`` accepted (``done_at``) before ``cutoff`` —
        the auto-archive batch. Rows with an empty stamp (accepted before
        ME-074) are honestly NOT ageable: no stamp, no silent archive."""
        with self._lock, self._conn() as db:
            rows = db.execute(
                """SELECT * FROM tasks
                   WHERE col='done' AND archived=0
                     AND done_at != '' AND done_at < ?
                   ORDER BY done_at ASC""",
                (cutoff,),
            ).fetchall()
        return self._task_rows(rows)

    def stale_resolved_tasks(self, cutoff: str) -> list[dict[str, Any]]:
        """Live tasks in ``resolved`` finished (``resolved_at``) before
        ``cutoff`` — the reminder batch. The sweep only NOTIFIES about
        these: a resolved task without the owner's validation is never
        archived silently (ME-076 rule)."""
        with self._lock, self._conn() as db:
            rows = db.execute(
                """SELECT * FROM tasks
                   WHERE col='resolved' AND archived=0
                     AND resolved_at != '' AND resolved_at < ?
                   ORDER BY resolved_at ASC""",
                (cutoff,),
            ).fetchall()
        return self._task_rows(rows)

    def _task_rows(self, rows: list[Any]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for r in rows:
            t = dict(r)
            for k in ("agents", "specialists", "memory_ids", "mnemos_tags"):
                t[k] = _loads(t[k])
            out.append(t)
        return out
    # ------------------------------------------------ executors (ARCH-9)
    def _executor(self, db: sqlite3.Connection,
                  executor_id: str) -> dict[str, Any] | None:
        row = db.execute(
            "SELECT * FROM executors WHERE id=?", (executor_id,)).fetchone()
        return dict(row) if row else None

    def get_executor(self, executor_id: str) -> dict[str, Any] | None:
        """Raw registry row (includes secret_hash — caller-side concern;
        the API layer NEVER serializes it)."""
        with self._lock, self._conn() as db:
            return self._executor(db, executor_id)

    def list_executors(self) -> list[dict[str, Any]]:
        with self._lock, self._conn() as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM executors ORDER BY name").fetchall()]

    def pending_executors_by_host(self, host: str) -> int:
        """Open pending registrations for one host (PR #18 F5): the owner
        notification fires for the FIRST pending registration per host —
        later ones from the same host are audit-only (spam guard). The
        audit event (executor.registered) is always written."""
        with self._lock, self._conn() as db:
            return db.execute(
                "SELECT COUNT(*) AS n FROM executors "
                "WHERE state='pending' AND host=?",
                (host,)).fetchone()["n"]

    def register_executor(self, name: str, harness: str, host: str = "",
                          transport: str = "local-poll", version: str = "",
                          enrollment: dict[str, Any] | None = None,
                          enrollment_ip: str = "") -> tuple[dict[str, Any], str]:
        """Create a PENDING registry record and mint its secret (L0, Amd 2
        §4). The board mints executor_secret (token_hex(24)); ONLY the
        sha256 hash is stored — the plaintext exists exactly once, in the
        register response (claim_token pattern, long-lived). Capabilities
        are NOT accepted here: they are owner-declared via update_executor,
        never executor-self-expanded.

        ``enrollment`` (Amd 2 §4 supplement): a live one-time registration
        token row (mne_ leg, _guard_register at the route). The CAS
        created→used rides THIS transaction — a rolled-back registration
        (duplicate name, quota) never burns the token, and two competing
        registrations of one token produce exactly one winner (the loser
        sees state≠created and raises). ``registered_via`` records the
        origin for the owner's approve-time review.

        Raises:
            ValueError — empty name / unknown harness / unknown transport
                         (HTTP 422 upstream);
            ExecutorConflictError — name already registered (409);
            ExecutorQuotaError — open-pending backlog at EXECUTOR_PENDING_CAP
                         (429; PR #18 F5 — pace limits bound requests, not
                         total volume; approve/revoke/delete frees quota);
            EnrollmentStateError — the token was spent between the guard's
                         lookup and the write (HTTP 410 upstream).
        """
        name = name.strip()[:120]
        if not name:
            raise ValueError("executor name is empty")
        if transport not in EXECUTOR_TRANSPORTS:
            raise ValueError(f"invalid transport: {transport}")
        secret = secrets.token_hex(24)
        secret_hash = hashlib.sha256(secret.encode("utf-8")).hexdigest()
        now = _now()
        registered_via = ""
        with self._lock, self._conn() as db:
            pending = db.execute(
                "SELECT COUNT(*) AS n FROM executors WHERE state='pending'"
            ).fetchone()["n"]
            if pending >= EXECUTOR_PENDING_CAP:
                raise ExecutorQuotaError(
                    f"open pending executor registrations are capped at "
                    f"{EXECUTOR_PENDING_CAP} — approve, revoke or delete "
                    "existing ones before registering more")
            # Wave 3C: the harness gate reads the LIVE dictionary inside the
            # registration transaction (no check-then-act window against a
            # concurrent harness deletion). A rolled-back registration never
            # fires.
            known = self._harness_names_db(db)
            if harness not in known:
                raise ValueError(
                    f"unknown harness: {harness}; known: {sorted(known)}")
            if db.execute("SELECT 1 FROM executors WHERE name=?",
                          (name,)).fetchone():
                raise ExecutorConflictError(
                    f"executor name '{name}' is already registered")
            # id 'ex-' + 12 hex chars; PK collision retried (48 bits — the
            # retry is paranoia, not expectation)
            executor_id = "ex-" + secrets.token_hex(6)
            while db.execute("SELECT 1 FROM executors WHERE id=?",
                             (executor_id,)).fetchone():
                executor_id = "ex-" + secrets.token_hex(6)
            if enrollment is not None:
                # Single-use CAS, same transaction as the INSERT below: the
                # guard already verified created+live, so rowcount!=1 means
                # a competing registration won — honest 410, never a second
                # executor on one token.
                cur = db.execute(
                    """UPDATE enrollment_tokens
                       SET state='used', used_at=?, used_ip=?, executor_id=?
                       WHERE id=? AND state='created'""",
                    (now, (enrollment_ip or "")[:64], executor_id,
                     enrollment["id"]))
                if cur.rowcount != 1:
                    raise EnrollmentStateError(
                        f"enrollment token {enrollment['id']} already used")
                registered_via = f"enrollment:{enrollment['id']}"
            db.execute(
                """INSERT INTO executors
                       (id, name, harness, host, transport, capabilities,
                        version, enabled, state, secret_hash, last_seen,
                        registered_via, registered_at, updated_at)
                       VALUES (?,?,?,?,?,'[]',?,0,'pending',?,'',?,?,?)""",
                (executor_id, name, harness, host.strip()[:200], transport,
                 version.strip()[:60], secret_hash, registered_via, now, now),
            )
            # token_id = tail of the stored hash: identifies the secret
            # version in the audit trail without exposing any material
            self._log(db, "executor.registered", None, {
                "executor_id": executor_id, "name": name,
                "harness": harness, "transport": transport,
                "token_id": secret_hash[-8:],
            })
            if enrollment is not None:
                self._log(db, "enrollment.used", None, {
                    "enrollment_id": enrollment["id"],
                    "token_id": enrollment["token_hash"][-8:],
                    "executor_id": executor_id, "executor_name": name,
                    "used_ip": (enrollment_ip or "")[:64],
                })
            row = self._executor(db, executor_id)
        return row, secret  # type: ignore[return-value]

    def authenticate_executor(self, token: str) -> dict[str, Any] | None:
        """Executor-token check (L0): sha256 the presented secret and
        constant-time compare the digest against every stored hash. Returns
        the raw row or None; callers apply their own state gates (presence
        ticks allow pending, the machine loop requires approved)."""
        if not token:
            return None
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._lock, self._conn() as db:
            rows = db.execute(
                "SELECT * FROM executors WHERE secret_hash<>''").fetchall()
        for row in rows:
            if hmac.compare_digest(row["secret_hash"], digest):
                return dict(row)
        return None

    # ------------------------------------------------- accounts (ME-080)
    # Login+password accounts and their SERVER-SIDE sessions. Hash-only
    # discipline end to end: password_hash is the algo-prefixed scrypt
    # envelope minted by server/security.py (never plaintext, never a bare
    # digest); auth_sessions stores sha256(token) — the plaintext session
    # token exists exactly once, in the Set-Cookie at login/register.
    # Expiry compares isoformat-second strings (device_sessions precedent);
    # the 6h sliding clock lives in app.py (the ratified ADR-0014 TTL).

    def count_accounts(self) -> int:
        """Registration-policy oracle: the FIRST account becomes the board
        owner, so 'open' means exactly COUNT(*)==0 (plus the deploy flag,
        evaluated in app.py)."""
        with self._lock, self._conn() as db:
            return db.execute("SELECT COUNT(*) AS n FROM accounts").fetchone()["n"]

    def create_account(self, username: str, password_hash: str,
                       role: str | None = None) -> dict[str, Any]:
        """Insert an account; AccountExistsError on a taken username (the
        UNIQUE index is the race-safe gate — a check-then-act pre-SELECT
        would have a window). Username arrives normalized to lowercase
        from the API boundary. ``role=None`` derives INSIDE the insert
        transaction: the first-ever account is the board 'owner' (07k
        §10-аддендум), every later one is 'member' — two concurrent
        first-registrations can never mint two owners."""
        now = _now()
        with self._lock, self._conn() as db:
            if role is None:
                role = ("member" if db.execute(
                    "SELECT 1 FROM accounts LIMIT 1").fetchone() else "owner")
            try:
                db.execute(
                    """INSERT INTO accounts
                           (username, password_hash, role, created_at,
                            last_login_at)
                           VALUES (?,?,?,?,?)""",
                    (username, password_hash, role, now, ""),
                )
            except sqlite3.IntegrityError as exc:
                raise AccountExistsError(
                    f"username '{username}' is already registered") from exc
            # server_log, not the events table (open SSE feed — see
            # note_auth_login_failed).
            self._auth_audit(db, "account.registered",
                             {"username": username, "role": role})
            row = db.execute("SELECT * FROM accounts WHERE username=?",
                             (username,)).fetchone()
            return dict(row)

    def note_account_login(self, account_id: int) -> None:
        """last_login_at stamp (owner-facing metadata only — no policy
        reads it yet)."""
        with self._lock, self._conn() as db:
            db.execute("UPDATE accounts SET last_login_at=? WHERE id=?",
                       (_now(), account_id))

    def note_auth_login_failed(self, username: str, ip: str) -> None:
        """FAILED login audit (cascade F2, 2026-10-01): the flat limiter is
        the only brute-force barrier (the ADR 0014 exponential-lockout
        rejection stands), so every credential rejection must leave a
        PERSISTENT trail the owner can read. Deliberately server_log, NOT
        the events table: /api/events is an OPEN anonymous SSE feed and
        must never broadcast login attempts (an attempt stream is
        activity/attack metadata, not board facts). Logs the SUBMITTED
        username and IP; never the password or its shape; unknown-user and
        wrong-password land as the SAME event (no enumeration even in the
        audit). mask_secrets keeps a Bearer-shaped username from poisoning
        the journal (SEC-2 rule ships with the writer)."""
        detail = json.dumps({"username": username[:64], "ip": ip[:64]})
        with self._lock, self._conn() as db:
            db.execute(
                "INSERT INTO server_log (ts, server, action, detail) "
                "VALUES (?,?,?,?)",
                (_now(), "auth", "login.failed",
                 mask_secrets(detail)[:500]))

    def _auth_audit(self, db: sqlite3.Connection, action: str,
                    payload: dict[str, Any]) -> None:
        """Auth success audit (same cascade hygiene as note_auth_login_
        failed): server_log ONLY — a register/login landing on the open
        events feed would broadcast account activity anonymously. Runs on
        the CALLER's connection (same lock, same transaction — opening a
        second self._lock here would deadlock on the non-reentrant Lock)."""
        db.execute(
            "INSERT INTO server_log (ts, server, action, detail) "
            "VALUES (?,?,?,?)",
            (_now(), "auth", action,
             mask_secrets(json.dumps(payload))[:500]))

    def get_account_by_username(self, username: str) -> dict[str, Any] | None:
        """Login lookup. Username is a non-secret (uniqueness is public
        knowledge on a board); the TIMING equalization for the unknown-user
        case lives in app.py (dummy scrypt verify), not here."""
        with self._lock, self._conn() as db:
            row = db.execute("SELECT * FROM accounts WHERE username=?",
                             (username,)).fetchone()
        return dict(row) if row else None

    def get_account(self, account_id: int) -> dict[str, Any] | None:
        with self._lock, self._conn() as db:
            row = db.execute("SELECT * FROM accounts WHERE id=?",
                             (account_id,)).fetchone()
        return dict(row) if row else None

    def create_auth_session(self, token: str, account_id: int, *,
                            ua: str = "", ip: str = "",
                            ttl_s: float) -> dict[str, Any]:
        """Mint a session row for an ALREADY-VERIFIED login: sha256 of the
        raw token is the PK (device_sessions precedent), expiry = now+ttl
        (the sliding 6h clock; the first refresh comes from the same
        throttled reissue path the vesmaro_ui cookie rides). Lazily sweeps
        expired rows — expired sessions are dead weight, never audit
        history (the account log carries the trail)."""
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        now = datetime.now(timezone.utc)
        expires = (now + timedelta(seconds=ttl_s)).isoformat(timespec="seconds")
        with self._lock, self._conn() as db:
            db.execute(
                "DELETE FROM auth_sessions WHERE expires_at < ?",
                (now.isoformat(timespec="seconds"),))
            db.execute(
                """INSERT INTO auth_sessions
                       (token_hash, account_id, created_at, expires_at,
                        ua, ip)
                       VALUES (?,?,?,?,?,?)""",
                (token_hash, account_id, now.isoformat(timespec="seconds"),
                 expires, ua[:256], ip[:64]))
            # server_log, not the events table (open SSE feed — see
            # note_auth_login_failed); token_id is the sha256 TAIL, no
            # material.
            self._auth_audit(db, "auth.session.created", {
                "account_id": account_id, "token_id": token_hash[-8:],
                "expires_at": expires,
            })
        row = self.get_auth_session(token)
        assert row is not None  # INSERT-then-read on the same PK: paranoid
        return row

    def get_auth_session(self, token: str) -> dict[str, Any] | None:
        """Validate a session token: joined (session, account) row, or None
        when the token is unknown/removed (logout = instant revocation) or
        past its sliding expiry. Never raises."""
        if not token:
            return None
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._lock, self._conn() as db:
            row = db.execute(
                """SELECT s.token_hash, s.account_id, s.created_at,
                          s.expires_at, s.ua, s.ip,
                          a.username, a.role
                   FROM auth_sessions s JOIN accounts a
                        ON a.id = s.account_id
                   WHERE s.token_hash=?""",
                (token_hash,)).fetchone()
        if row is None:
            return None
        session = dict(row)
        if session["expires_at"] <= datetime.now(timezone.utc).isoformat(
                timespec="seconds"):
            return None
        return session

    def touch_auth_session(self, token: str, *, ttl_s: float) -> bool:
        """Sliding-expiry tick: expires_at = now+ttl. Returns False when the
        row is already gone (logout raced a reissue — the cookie must NOT
        resurrect it, hence the WHERE)."""
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        expires = (datetime.now(timezone.utc)
                   + timedelta(seconds=ttl_s)).isoformat(timespec="seconds")
        with self._lock, self._conn() as db:
            cur = db.execute(
                "UPDATE auth_sessions SET expires_at=? WHERE token_hash=?",
                (expires, token_hash))
        return cur.rowcount == 1

    def delete_auth_session(self, token: str) -> bool:
        """Server-side logout (ME-080): the row dies, so a stolen cookie
        dies with it (revocation the stateless vesmaro_ui cookie cannot
        do). False = there was nothing to delete (idempotent logout)."""
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._lock, self._conn() as db:
            cur = db.execute(
                "DELETE FROM auth_sessions WHERE token_hash=?",
                (token_hash,))
        return cur.rowcount == 1

    def update_account_password(self, account_id: int, password_hash: str,
                                action: str, username: str,
                                ip: str) -> bool:
        """Set a new password hash for an ALREADY-AUTHENTICATED change
        (ME-080 follow-up): the UPDATE and the persistent auth audit land
        in the SAME transaction — a crash cannot split the new hash from
        its audit row. ``action`` is 'auth.password.changed' (own-password
        session leg) or 'auth.password.recovery' (owner ui-token leg); the
        payload carries the target username and client IP — never any
        password material (mask_secrets keeps a Bearer-shaped value from
        poisoning the journal). server_log, NOT the events table (open SSE
        feed — see note_auth_login_failed). False = the account row is
        already gone (the caller fails closed).

        Cascade P1-2 (OWASP ASVS V2.5/V3.3): a credential reset must not
        leave backup credentials alive — BOTH legs of POST /api/auth/password
        therefore INVALIDATE the account's active recovery-code set in this
        same transaction (used_at stamp on every still-active row; a
        compromised-password cleanup never has to remember to rotate codes
        by hand). The audit row carries the ``invalidated`` count so the
        trail shows the cleanup happened; regeneration mints a fresh set
        from scratch."""
        with self._lock, self._conn() as db:
            cur = db.execute(
                "UPDATE accounts SET password_hash=? WHERE id=?",
                (password_hash, account_id))
            invalidated = db.execute(
                "UPDATE recovery_codes SET used_at=? "
                "WHERE account_id=? AND used_at=''",
                (_now(), account_id)).rowcount
            self._auth_audit(db, action,
                             {"username": username[:64], "ip": ip[:64],
                              "invalidated": invalidated})
        return cur.rowcount == 1

    def note_auth_password_failed(self, username: str, ip: str,
                                  action: str = "auth.password.failed") -> None:
        """FAILED own-password change (cascade F2 discipline, ME-080
        follow-up): a wrong current_password is a credential rejection on
        a credential surface, and the flat limiter is the only brute-force
        barrier — so it leaves the same persistent server_log trail a
        login rejection does. Self and foreign targets land as the SAME
        event (no enumeration even in the audit); logs the SUBMITTED
        username and IP, never the password or its shape; server_log, NOT
        the events table (open SSE feed — see note_auth_login_failed).
        ``action`` names the rejecting surface — 'auth.password.failed'
        (the password change) or 'auth.recovery_codes.failed' (the
        recovery-codes generation re-auth) — so the owner can see WHICH
        credential surface was probed; the payload shape is identical."""
        detail = json.dumps({"username": username[:64], "ip": ip[:64]})
        with self._lock, self._conn() as db:
            db.execute(
                "INSERT INTO server_log (ts, server, action, detail) "
                "VALUES (?,?,?,?)",
                (_now(), "auth", action,
                 mask_secrets(detail)[:500]))

    # --------------------------------------------- recovery codes (ME-080)
    # One-time login codes. Hash-only at rest (the scrypt envelope — see
    # the recovery_codes DDL); the plaintext set exists exactly once, in
    # the generation response body. Rotation = replacement: the fresh set
    # INSERT and the previous set's invalidation land in the SAME
    # transaction with the audit row, so a crash can never leave two live
    # sets (or zero) behind.

    def replace_recovery_codes(self, account_id: int,
                               code_hashes: list[str], username: str,
                               ip: str) -> str:
        """Atomically supersede the account's code set: every still-active
        row is stamped used_at=now (rotation invalidates, it never
        deletes — the audit history stays), then the fresh hashes are
        inserted. Returns the new set's created_at stamp. The audit
        carries the count and the username, NEVER code or hash material."""
        now = _now()
        with self._lock, self._conn() as db:
            db.execute(
                "UPDATE recovery_codes SET used_at=? "
                "WHERE account_id=? AND used_at=''",
                (now, account_id))
            db.executemany(
                "INSERT INTO recovery_codes (account_id, code_hash, "
                "created_at) VALUES (?,?,?)",
                [(account_id, code_hash, now)
                 for code_hash in code_hashes])
            self._auth_audit(db, "auth.recovery_codes.rotated", {
                "username": username[:64], "count": len(code_hashes),
                "ip": ip[:64],
            })
        return now

    def active_recovery_code_hashes(self, account_id: int) -> list[dict[str, Any]]:
        """id+code_hash rows of the ACTIVE (never-used) set, insertion
        order — exactly what the login leg verifies against. At most one
        set can be active per account (replace_recovery_codes is the only
        writer and it invalidates first, in-transaction)."""
        with self._lock, self._conn() as db:
            rows = db.execute(
                "SELECT id, code_hash FROM recovery_codes "
                "WHERE account_id=? AND used_at='' ORDER BY id",
                (account_id,)).fetchall()
        return [dict(r) for r in rows]

    def consume_recovery_code(self, code_id: int) -> bool:
        """One-time consume, CAS-shaped: the row flips used_at '' → now
        ONLY while it is still active — a concurrent login presenting the
        same code loses the rowcount race and answers the same neutral
        401 as a wrong code (single-use is enforced AT the DB, not in a
        check-then-act window)."""
        with self._lock, self._conn() as db:
            cur = db.execute(
                "UPDATE recovery_codes SET used_at=? "
                "WHERE id=? AND used_at=''",
                (_now(), code_id))
        return cur.rowcount == 1

    def recovery_codes_status(self, account_id: int) -> dict[str, Any]:
        """Status of the ACTIVE set without any code material:
        ``remaining`` = live codes left, ``generated_at`` = the set's
        creation stamp ('' when no active set exists)."""
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT COALESCE(SUM(CASE WHEN used_at='' THEN 1 ELSE 0 END), 0) "
                "    AS remaining, "
                "MAX(CASE WHEN used_at='' THEN created_at END) "
                "    AS generated_at "
                "FROM recovery_codes WHERE account_id=?",
                (account_id,)).fetchone()
        return {"remaining": row["remaining"],
                "generated_at": row["generated_at"] or ""}

    def touch_executor_last_seen(self, executor_id: str) -> bool:
        """Presence tick: last_seen = now. Revoked executors never tick —
        their presence must decay to offline (kill-switch, Amd 2 §5). The
        background sweeper NEVER calls this (computed presence only)."""
        with self._lock, self._conn() as db:
            cur = db.execute(
                "UPDATE executors SET last_seen=? "
                "WHERE id=? AND state<>'revoked'",
                (_now(), executor_id))
            return cur.rowcount > 0

    def report_executor_self(self, executor_id: str, *,
                             version: str | None = None,
                             transport: str | None = None) -> dict[str, Any] | None:
        """Honest self-report (ME-015): update ``version`` / ``transport``
        to the LAST values the agent reported about itself (heartbeat /
        poll piggyback), instead of freezing the enrollment-time banner.
        Additive by contract: a field that is absent/empty is NOT written —
        an agent that does not report leaves the stored value alone (never
        blanked). Revoked executors never update (kill-switch discipline,
        same WHERE as touch_executor_last_seen).

        Write discipline: only a CHANGED value is written (updated_at rides
        only real mutations — an unchanged heartbeat report is a silent
        no-op, the audit trail stays noise-free). Audit:
        executor.self_reported with old→new per changed field.

        Raises:
            ValueError — unknown transport (HTTP 422 upstream).
        Returns the fresh row, or None when the executor is gone/revoked.
        """
        patch: dict[str, str] = {}
        if version is not None:
            v = version.strip()[:60]
            if v:
                patch["version"] = v
        if transport is not None:
            t = transport.strip()
            if t:
                if t not in EXECUTOR_TRANSPORTS:
                    raise ValueError(f"invalid transport: {transport}")
                patch["transport"] = t
        if not patch:
            return self.get_executor(executor_id)
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM executors WHERE id=?", (executor_id,)).fetchone()
            if row is None or row["state"] == "revoked":
                return None
            changes: dict[str, list[str]] = {}
            for field, value in patch.items():
                if row[field] != value:
                    changes[field] = [row[field], value]
            if not changes:
                return dict(row)
            now = _now()
            sets = ", ".join(f"{k}=?" for k in changes)
            db.execute(
                f"UPDATE executors SET {sets}, updated_at=? "  # noqa: S608 — keys from a fixed allow-list
                "WHERE id=? AND state<>'revoked'",
                (*[v for _, v in changes.values()], now, executor_id))
            self._log(db, "executor.self_reported", None, {
                "executor_id": executor_id, "changes": changes})
            return self._executor(db, executor_id)

    def report_executor_discovery(
            self, executor_id: str,
            entries: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, int, int, list[str]]:
        """Discovery ingest (agent protocol §3, ME-015): an ADVISORY mirror
        of what is installed on the executor's host. Never creates registry
        rows, never touches capabilities (owner-declared, never
        self-expanded), never changes routing. Entries whose ``name`` is
        not in the harness dictionary are DROPPED and audited — unknown
        values never auto-extend the dictionary (dictionary growth is a
        ui-token owner act, wave 3C).

        The stored list is the LAST report (each scan replaces the
        previous mirror — it is a snapshot of local fact, not an
        accumulator). Comparison runs on the NORMALIZED name/version/path
        facts only — ``seen_at`` is a write-time stamp, never a comparison
        input (review P2-1: stamping before the compare made two
        byte-identical hourly reports "differ", churning updated_at and
        the audit trail 24x/day per executor). A report with NO accepted
        facts never rewrites the mirror: an all-unknown scan refreshes the
        discovery.rejected trail but must not wipe the last valid snapshot
        (review P3-1). A report identical to the stored one is a silent
        no-op (the hourly cadence must not churn updated_at / audit).
        Audits: discovery.rejected (every report carrying unknown names),
        discovery.reported (only when the stored snapshot changed).

        Returns (fresh_row_or_None, accepted_count, rejected_count,
        rejected_names). Cap/dedupe of the incoming list is the route's
        duty (422 upstream); this method dedupes by name last-wins and
        normalizes field lengths.
        """
        merged: dict[str, dict[str, str]] = {}
        for e in entries:
            if not isinstance(e, dict):
                continue
            name = str(e.get("name") or "").strip()[:60]
            if not name:
                continue
            merged[name] = {
                "name": name,
                "version": str(e.get("version") or "").strip()[:60],
                "path": str(e.get("path") or "").strip()[:200],
            }
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM executors WHERE id=?", (executor_id,)).fetchone()
            if row is None or row["state"] == "revoked":
                return None, 0, len(merged), sorted(merged)
            known = self._harness_names_db(db)
            accepted: list[dict[str, str]] = []
            rejected: list[str] = []
            for name, fact in merged.items():
                if name in known:
                    accepted.append(fact)
                else:
                    rejected.append(name)
            if rejected:
                self._log(db, "discovery.rejected", None, {
                    "executor_id": executor_id,
                    "names": sorted(rejected), "count": len(rejected)})

            def facts_key(facts: list[dict[str, Any]]) -> list[tuple[str, ...]]:
                return sorted((f.get("name", ""), f.get("version", ""),
                               f.get("path", "")) for f in facts)

            stored = [f for f in _loads(row["discovered"])
                      if isinstance(f, dict)]
            if accepted and facts_key(accepted) != facts_key(stored):
                now = _now()
                for fact in accepted:
                    fact["seen_at"] = now
                db.execute(
                    "UPDATE executors SET discovered=?, updated_at=? WHERE id=?",
                    (json.dumps(sorted(accepted, key=lambda f: f["name"])),
                     now, executor_id))
                self._log(db, "discovery.reported", None, {
                    "executor_id": executor_id,
                    "names": sorted(f["name"] for f in accepted),
                    "rejected": len(rejected)})
            return self._executor(db, executor_id), len(accepted), len(rejected), sorted(rejected)

    # ------------------------------------------- ME-062 session facts + inventory
    # agents-ui-spec §2/§4: the discovery leg's additive ``sessions[]``
    # (task-linked child-session facts) and ``environments[]`` (harness
    # capabilities inventory). Advisory mirrors — the agent reports, the
    # board stores and serves; task-linkage is validated against the
    # board's OWN attribution (claimed_by_executor), never self-asserted.

    # Spec §2.1: dedup by id, ≤ 32 rows per post (the ROUTE enforces the
    # per-post cap → 422); the STORE bounds the table per executor in the
    # spirit of the agent cap (spec §4: "размер bounded (≤ 32 живых строк
    # на исполнителя)").
    SESSION_FACTS_EXECUTOR_CAP = 32
    SESSION_FACT_HARNESS_DICT = ("zcode", "vscode", "pi")

    def report_session_facts(
            self, executor_id: str,
            facts: list[dict[str, Any]]) -> dict[str, Any]:
        """Session-fact ingest (ME-062, spec §2): upsert by the
        (executor_id, native_id) PK, task-linkage validated against
        task_assignments.claimed_by_executor — the board's AUTHORITATIVE
        attribution (spec §2.2: an assignment claimed by THIS executor
        must exist, else the fact is dropped and audited; a child or a
        foreign executor can never mint linkage the board did not grant).

        Grammar violations are DROPS + audit (the discovery.rejected
        pattern — spec §2.1: missing task_id / unknown harness never 422):
        - ``task_id`` empty, or no assignment on that task claimed by this
          executor → reason ``task_linkage``;
        - ``harness`` outside zcode|vscode|pi → reason ``harness``;
        - ``native_id`` empty → reason ``native_id``.
        Wire-level type violations stay the route's pydantic 422s.
        Duplicates within one post are last-wins: an invalid LAST row for
        an id drops the earlier valid one too (the agent dedups by id
        before sending; this is the tail of the same discipline).

        Bounded store: after upserts the executor's rows are trimmed to
        the newest SESSION_FACTS_EXECUTOR_CAP by reported_at (trimmed
        count is audited, never silent). Audits: sessions.rejected (any
        report carrying drops), sessions.reported (when facts landed),
        sessions.trimmed (when the bound shaved rows).

        Returns {"accepted", "dropped", "dropped_reasons",
        "dropped_native_ids", "listed"} — ``listed`` counts first-seen
        (executor_id, native_id) pairs (the honest ingest response).
        """

        def _int_field(value: Any) -> int:
            try:
                return max(0, int(value or 0))
            except (TypeError, ValueError):
                return 0

        accepted = listed = trimmed = 0
        drops: list[tuple[str, str]] = []   # (native_id-or-'', reason)
        reasons: dict[str, int] = {}
        now = _now()
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT state FROM executors WHERE id=?",
                (executor_id,)).fetchone()
            if row is None or row["state"] == "revoked":
                return {"accepted": 0, "dropped": len(facts),
                        "dropped_reasons": {}, "dropped_native_ids": [],
                        "listed": 0}
            merged: dict[str, dict[str, Any]] = {}
            for f in facts:
                if not isinstance(f, dict):
                    continue
                native_id = str(f.get("native_id") or "").strip()[:512]
                reason = ""
                if not native_id:
                    reason = "native_id"
                elif str(f.get("harness") or "").strip() \
                        not in self.SESSION_FACT_HARNESS_DICT:
                    reason = "harness"
                else:
                    task_id = str(f.get("task_id") or "").strip()[:120]
                    linked = db.execute(
                        "SELECT 1 FROM task_assignments "
                        "WHERE task_id=? AND claimed_by_executor=? "
                        "LIMIT 1", (task_id, executor_id)).fetchone() \
                        if task_id else None
                    if linked is None:
                        reason = "task_linkage"
                if reason:
                    merged.pop(native_id, None)
                    drops.append((native_id, reason))
                    continue
                merged[native_id] = {
                    "task_id": str(f.get("task_id") or "").strip()[:120],
                    "harness": str(f.get("harness") or "").strip(),
                    "specialist": str(f.get("specialist") or "").strip()[:120],
                    "path": str(f.get("path") or "").strip()[:1024],
                    "tool_calls": _int_field(f.get("tool_calls")),
                    "duration_s": _int_field(f.get("duration_s")),
                    "started_at": str(f.get("started_at") or "").strip()[:40],
                    "ended_at": str(f.get("ended_at") or "").strip()[:40],
                    "parent_native_id":
                        str(f.get("parent_native_id") or "").strip()[:512],
                }
            for _, reason in drops:
                reasons[reason] = reasons.get(reason, 0) + 1
            if drops:
                self._log(db, "sessions.rejected", None, {
                    "executor_id": executor_id,
                    "reasons": reasons,
                    "count": len(drops),
                    "native_ids": [n or "<empty>" for n, _ in drops][:32]})
            for native_id, fact in merged.items():
                existing = db.execute(
                    "SELECT 1 FROM task_session_facts "
                    "WHERE executor_id=? AND native_id=?",
                    (executor_id, native_id)).fetchone()
                db.execute(
                    """INSERT INTO task_session_facts
                       (executor_id, native_id, task_id, harness,
                        specialist, path, tool_calls, duration_s,
                        started_at, ended_at, parent_native_id,
                        first_seen_at, reported_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(executor_id, native_id) DO UPDATE SET
                         task_id=excluded.task_id,
                         harness=excluded.harness,
                         specialist=excluded.specialist,
                         path=excluded.path,
                         tool_calls=excluded.tool_calls,
                         duration_s=excluded.duration_s,
                         started_at=excluded.started_at,
                         ended_at=excluded.ended_at,
                         parent_native_id=excluded.parent_native_id,
                         reported_at=excluded.reported_at""",
                    (executor_id, native_id, fact["task_id"],
                     fact["harness"], fact["specialist"], fact["path"],
                     fact["tool_calls"], fact["duration_s"],
                     fact["started_at"], fact["ended_at"],
                     fact["parent_native_id"], now, now))
                accepted += 1
                if existing is None:
                    listed += 1
            # Bound the per-executor mirror (spec §4): keep the newest
            # CAP rows by reported_at, rowid DESC as the deterministic
            # tiebreak — board timestamps are SECONDS-precision, so a
            # same-second burst would otherwise tie arbitrarily; rowid
            # makes "last inserted wins" the tie rule (the upsert's
            # last-report-wins semantics carried into the bound).
            # Trimming is AUDITED, never silent.
            cur = db.execute(
                "DELETE FROM task_session_facts WHERE executor_id=? "
                "AND native_id NOT IN ("
                "  SELECT native_id FROM task_session_facts"
                "  WHERE executor_id=?"
                "  ORDER BY reported_at DESC, rowid DESC LIMIT ?)",
                (executor_id, executor_id,
                 self.SESSION_FACTS_EXECUTOR_CAP))
            trimmed = cur.rowcount
            if accepted:
                self._log(db, "sessions.reported", None, {
                    "executor_id": executor_id, "accepted": accepted,
                    "listed": listed})
            if trimmed:
                self._log(db, "sessions.trimmed", None, {
                    "executor_id": executor_id, "trimmed": trimmed,
                    "cap": self.SESSION_FACTS_EXECUTOR_CAP})
        return {"accepted": accepted, "dropped": len(drops),
                "dropped_reasons": reasons,
                "dropped_native_ids": [n for n, _ in drops],
                "listed": listed}

    def task_session_facts(self, task_id: str) -> list[dict[str, Any]] | None:
        """Facts for the task card (ME-062, spec §4): oldest reported
        first (the reports-listing convention — a work story reads
        chronologically), executor name/host joined for row context.
        Returns None when the task does not exist (the route's honest
        404), [] when it exists with no facts (the honest-empty state,
        spec §5)."""
        with self._lock, self._conn() as db:
            if db.execute("SELECT 1 FROM tasks WHERE id=?",
                          (task_id,)).fetchone() is None:
                return None
            rows = db.execute(
                "SELECT f.*, e.name AS executor_name, "
                "       e.host AS executor_host "
                "FROM task_session_facts f "
                "LEFT JOIN executors e ON e.id = f.executor_id "
                "WHERE f.task_id=? "
                "ORDER BY f.reported_at ASC, f.native_id ASC",
                (task_id,)).fetchall()
        return [dict(r) for r in rows]

    def report_executor_inventory(
            self, executor_id: str,
            environments: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Harness-inventory ingest (ME-062, spec §3.3/§4): store the last
        discovery report's ``environments[]`` as the additive
        ``harness_inventory`` snapshot — names/counters only, advisory,
        OPEN-read like the ``discovered`` mirror. The route has ALREADY
        validated the caps (lists ≤ 50/50/30/30, object ≤ 8 KiB, rows
        ≤ 32 — honest 422s upstream); this method normalizes top-level
        string lengths and writes.

        Discovery semantics unchanged (spec §4): last-report snapshot, an
        identical re-report is a silent no-op, and a report with NO
        environments never wipes the last valid snapshot (the P3-1
        precedent). Audit: inventory.reported, only when the snapshot
        changed. Returns the fresh executor row, or None when the
        executor is gone/revoked.
        """
        normalized: list[dict[str, Any]] = []
        for env in environments:
            if not isinstance(env, dict):
                continue
            name = str(env.get("name") or "").strip()[:60]
            if not name:
                continue
            row = {
                "name": name,
                "kind": str(env.get("kind") or "").strip()[:30],
                "home_path": str(env.get("home_path") or "").strip()[:200],
            }
            # v2 advisory fields ride along verbatim-but-bounded
            for key, cap in (("markers", 64), ("config_paths", 64)):
                vals = env.get(key)
                if isinstance(vals, list):
                    row[key] = [str(v)[:200] for v in vals[:cap]]
            hints = env.get("session_hints")
            if isinstance(hints, dict):
                row["session_hints"] = {
                    str(k)[:60]: v for k, v in list(hints.items())[:16]}
            version = str(env.get("version") or "").strip()[:60]
            if version:
                row["version"] = version
            # AGW-23 (exec-env binding, 2026-10-20): the surface badge and
            # the dedupe trail ride the row verbatim-but-bounded — the
            # honest surface label ("metal" | "distrobox:<name>") and every
            # path that saw THIS SAME installation. Absent = absent: an
            # old agent's rows stay exactly as they were (no fabricated
            # defaults — the anti-fabrication rule).
            exec_env = str(env.get("exec_env") or "").strip()[:60]
            if exec_env:
                row["exec_env"] = exec_env
            found_at = env.get("found_at")
            if isinstance(found_at, list):
                paths = [str(p)[:200] for p in found_at[:8]
                         if str(p).strip()]
                if paths:
                    row["found_at"] = paths
            caps = env.get("capabilities")
            if isinstance(caps, dict):
                row["capabilities"] = caps  # caps-validated at the route
            normalized.append(row)
        normalized.sort(key=lambda r: r["name"])
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM executors WHERE id=?", (executor_id,)).fetchone()
            if row is None or row["state"] == "revoked":
                return None
            stored = [e for e in _loads(row["harness_inventory"])
                      if isinstance(e, dict)]
            if normalized and normalized != stored:
                db.execute(
                    "UPDATE executors SET harness_inventory=?, "
                    "updated_at=? WHERE id=? AND state<>'revoked'",
                    (json.dumps(normalized), _now(), executor_id))
                self._log(db, "inventory.reported", None, {
                    "executor_id": executor_id,
                    "environments": [r["name"] for r in normalized]})
            return self._executor(db, executor_id)

    # -- AGW-23/24 surface facts (exec-env binding + k8s mirror) ----------
    #
    # Wire shapes below mirror the agent's frozen v0.9.0 contract
    # (internal/discovery: Runtime, Container, K8sNode, K8sPod, the
    # verdict map) — the same targeted-normalization style as
    # report_executor_inventory: type-checked, string-bounded, additive
    # at the PAYLOAD level (unknown top-level keys were already accepted
    # by the body model; row shapes are contract-frozen).

    @staticmethod
    def _normalize_runtime_fact(rt: dict[str, Any]) -> dict[str, Any]:
        """One runtime verdict ({"kind": "metal"} | {"kind": "pod",
        "signals": [...], "systemd": ...}) — bounded, no fabricated keys."""
        out: dict[str, Any] = {}
        kind = str(rt.get("kind") or "").strip()[:20]
        if kind:
            out["kind"] = kind
        signals = rt.get("signals")
        if isinstance(signals, list):
            vals = [str(s)[:200] for s in signals[:16] if str(s).strip()]
            if vals:
                out["signals"] = vals
        systemd = str(rt.get("systemd") or "").strip()[:200]
        if systemd:
            out["systemd"] = systemd
        return out

    @staticmethod
    def _normalize_container_fact(c: dict[str, Any]) -> dict[str, Any] | None:
        """One distrobox container verdict — name/status/verdict only."""
        name = str(c.get("name") or "").strip()[:60]
        if not name:
            return None
        out: dict[str, Any] = {"name": name}
        status = str(c.get("status") or "").strip()[:60]
        if status:
            out["status"] = status
        if isinstance(c.get("running"), bool):
            out["running"] = c["running"]
        verdict = str(c.get("scan_verdict") or "").strip()[:20]
        if verdict:
            out["scan_verdict"] = verdict
        detail = str(c.get("detail") or "").strip()[:200]
        if detail:
            out["detail"] = detail
        agents = c.get("agents_found")
        if isinstance(agents, int) and not isinstance(agents, bool):
            out["agents_found"] = agents
        return out

    @staticmethod
    def _normalize_k8s_node(n: dict[str, Any]) -> dict[str, Any] | None:
        """One cluster node fact — name/readiness/kubelet version."""
        name = str(n.get("name") or "").strip()[:253]
        if not name:
            return None
        out: dict[str, Any] = {"name": name}
        if isinstance(n.get("ready"), bool):
            out["ready"] = n["ready"]
        version = str(n.get("kubelet_version") or "").strip()[:60]
        if version:
            out["kubelet_version"] = version
        return out

    @staticmethod
    def _normalize_k8s_pod(p: dict[str, Any]) -> dict[str, Any] | None:
        """One namespace pod fact — the content-free v5 row (name/phase/
        node/images/ports/restarts/harness/exec_env)."""
        name = str(p.get("name") or "").strip()[:253]
        if not name:
            return None
        out: dict[str, Any] = {"name": name}
        for key, cap in (("namespace", 63), ("phase", 20), ("node", 253),
                         ("harness", 60), ("exec_env", 60)):
            val = str(p.get(key) or "").strip()[:cap]
            if val:
                out[key] = val
        images = p.get("images")
        if isinstance(images, list):
            vals = [str(i)[:200] for i in images[:16] if str(i).strip()]
            if vals:
                out["images"] = vals
        ports = p.get("ports")
        if isinstance(ports, list):
            nums = [n for n in ports[:16]
                    if isinstance(n, int) and not isinstance(n, bool)]
            if nums:
                out["ports"] = nums
        restarts = p.get("restarts")
        if isinstance(restarts, int) and not isinstance(restarts, bool):
            out["restarts"] = restarts
        return out

    def report_executor_exec_env(
            self, executor_id: str,
            runtime: dict[str, Any] | None = None,
            distrobox_containers: list[dict[str, Any]] | None = None,
            k8s_nodes: list[dict[str, Any]] | None = None,
            k8s_pods: list[dict[str, Any]] | None = None,
            k8s_verdicts: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Surface-facts ingest (AGW-23/24): store the last discovery
        report's runtime verdict, per-container distrobox verdicts and
        the k8s leg as the additive ``exec_env_inventory`` snapshot —
        names/statuses/counts only, content-free, advisory, OPEN-read
        like the ``harness_inventory`` mirror. The route has ALREADY
        validated the caps (containers/nodes ≤ 64, pods ≤ 128 rows;
        per-object byte ceilings) — honest 422s upstream; this method
        normalizes the frozen wire shapes and writes.

        Semantics (the P3-1 precedent, per TOP-LEVEL key): the stored
        object mirrors the LAST report that carried each key — a key
        ABSENT from this report never wipes its previous mirror (an old
        agent, or a leg that did not run this pass, leaves the row
        untouched); an identical re-report is a silent no-op (hourly
        cadence, no churn). The k8s subtree replaces as ONE unit: the
        leg's output is one pass's truth (a fresh ``denied`` verdict
        must not sit next to a stale pods list). Audit:
        ``exec_env.reported`` — only when the snapshot changed. Returns
        the fresh executor row, or None when gone/revoked.
        """
        next_inv: dict[str, Any] = {}
        if isinstance(runtime, dict):
            normalized = self._normalize_runtime_fact(runtime)
            if normalized:
                next_inv["runtime"] = normalized
        if isinstance(distrobox_containers, list):
            # An explicit ``[]`` is a real zero-and-ran fact — the stored
            # list is REPLACED even when empty (k8s-leg parity); only an
            # ABSENT key (None, an old agent) keeps the previous mirror.
            rows = [r for c in distrobox_containers if isinstance(c, dict)
                    for r in (self._normalize_container_fact(c),) if r]
            if rows:
                rows.sort(key=lambda r: r["name"])
            next_inv["distrobox_containers"] = rows
        if (isinstance(k8s_nodes, list) or isinstance(k8s_pods, list)
                or isinstance(k8s_verdicts, dict)):
            leg: dict[str, Any] = {}
            if isinstance(k8s_nodes, list):
                nodes = [n for x in k8s_nodes if isinstance(x, dict)
                         for n in (self._normalize_k8s_node(x),) if n]
                leg["nodes"] = nodes
            if isinstance(k8s_pods, list):
                pods = [p for x in k8s_pods if isinstance(x, dict)
                        for p in (self._normalize_k8s_pod(x),) if p]
                pods.sort(key=lambda r: r["name"])
                leg["pods"] = pods
            if isinstance(k8s_verdicts, dict):
                leg["verdicts"] = {
                    str(k)[:30]: str(v)[:200]
                    for k, v in list(k8s_verdicts.items())[:8]
                    if str(v).strip()
                }
            next_inv["k8s"] = leg
        if not next_inv:
            # Nothing this report claims about surfaces — the mirror is
            # left exactly as it was (the no-wipe rule; also covers old
            # agents that post neither field).
            return self.get_executor(executor_id)
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM executors WHERE id=?", (executor_id,)).fetchone()
            if row is None or row["state"] == "revoked":
                return None
            stored = _loads(row["exec_env_inventory"])
            if not isinstance(stored, dict):
                stored = {}
            merged = dict(stored)
            merged.update(next_inv)
            if merged != stored:
                db.execute(
                    "UPDATE executors SET exec_env_inventory=?, "
                    "updated_at=? WHERE id=? AND state<>'revoked'",
                    (json.dumps(merged, ensure_ascii=False), _now(),
                     executor_id))
                self._log(db, "exec_env.reported", None, {
                    "executor_id": executor_id,
                    "sections": sorted(next_inv.keys())})
            return self._executor(db, executor_id)

    # ------------------------------------- models fleet mirror (board-mirror)
    #
    # The FC-6/FC-7 ingest (host-intake spec §3.3–§3.4; agent-discovery
    # §3.10/§3.11): the agent v0.11+ posts the additive top-level ``models``
    # and ``mcp_servers`` discovery fields; the board stores the LAST report
    # per executor (snapshot), serves the roster/mirror from it, and NEVER
    # lets it grant anything (advisory, never authority). Ingest duties
    # (§3.11, verbatim family):
    # - unknown ``harness`` or ``exec_env`` attribution → row/entry DROPPED
    #   + audited (discovery.rejected; the dictionary is closed — growth is
    #   an owner act; the four model-server probe surfaces are conscious
    #   MODEL_SERVER_HARNESS_SEEDS members, not carve-outs);
    # - credential-shaped string in any field → row/entry DROPPED +
    #   models.credential_leak_suspected audited (the incident is data
    #   about a leak attempt, never stored material);
    # - over-cap payloads never reach here — the route honest-422s them
    #   (the agent shrink-to-fit makes an over-cap POST a contract
    #   violation, not an honest report).
    # Snapshot semantics (§3.10, the P2-1/P3-1 precedents): an identical
    # re-report is a silent no-op (no write, no audit, no SSE delta); an
    # explicitly EMPTY report wipes the mirror (real zero-and-ran); a
    # report whose rows were ALL dropped never wipes the last valid
    # snapshot (P3-1); ``None`` (the field absent from the POST) never
    # reaches these methods — the route simply does not call them.
    # Audit kinds: models.reported / mcp.reported (only on change),
    # discovery.rejected (dictionary drops), models.credential_leak_
    # suspected (incident drops).

    _INSTALLATION_NAMED_FIELDS = frozenset({
        "provider", "base_url", "harness", "exec_env", "note", "models"})

    @classmethod
    def _installation_row_scan(cls, row: dict[str, Any]) -> str:
        """Credential-shape scan over one installation row: every named
        field (provider, base_url, harness, exec_env, note, model ids)
        AND every UNKNOWN extra key the row may carry — a key parked in
        an unexpected field trips the same incident (SEC-6). Returns the
        offending FIELD path ('' when clean). The scanned VALUE never
        leaves this function — only the field name."""
        for field in ("provider", "base_url", "harness", "exec_env", "note"):
            value = row.get(field)
            if isinstance(value, str) and looks_like_credential(value):
                return f"installations[].{field}"
        models = row.get("models")
        if isinstance(models, list):
            for i, model_id in enumerate(models):
                if isinstance(model_id, str) and looks_like_credential(model_id):
                    return f"installations[].models[{i}]"
        for key, value in row.items():
            if key in cls._INSTALLATION_NAMED_FIELDS:
                continue
            if isinstance(value, str):
                if looks_like_credential(value):
                    return f"installations[].{key}"
            elif isinstance(value, list):
                for i, item in enumerate(value[:32]):
                    if looks_like_credential(str(item)):
                        return f"installations[].{key}[{i}]"
            elif isinstance(value, dict):
                for k2, v2 in list(value.items())[:32]:
                    if looks_like_credential(str(k2)) or \
                            looks_like_credential(str(v2)):
                        return f"installations[].{key}.{k2}"
            elif looks_like_credential(str(value)):
                return f"installations[].{key}"
        return ""

    def report_models_mirror(
            self, executor_id: str, models: dict[str, Any]) -> dict[str, Any]:
        """FC-6 ingest: normalize the report's ``models`` object and store
        it as the per-executor ``models_mirror`` snapshot. The route has
        ALREADY honest-422'd the caps (≤64 rows, ≤50 models/row, ≤16 KiB)
        and the form enums (auth/source); this method enforces the
        DICTIONARY duties (unknown harness/exec_env → drop + audit) and
        the credential detector (any shaped string → drop the whole row +
        incident audit).

        A credential shape found in the free-form top-level ``notes``
        object drops the notes blob (the row facts stay honest — the
        blob is the untrusted free text), auditing field ``notes``.

        Returns {"accepted", "dropped", "drop_reasons", "notes_dropped",
        "changed", "added", "removed", "updated"} — added/removed are
        (provider, base_url, harness, exec_env) IDENTITY tuples vs the
        previous snapshot, ``updated`` the same-shape tuples whose
        CONTENT changed under a stable identity (QA-F1); all three feed
        the SSE delta and are empty when nothing roster-visible moved.
        """
        installations = models.get("installations")
        if not isinstance(installations, list):  # defensive: route validated
            installations = []
        notes = models.get("notes")
        notes_clean: dict[str, Any] = {}
        notes_dropped = False
        notes_incident: dict[str, Any] | None = None
        if isinstance(notes, dict):
            for key, value in list(notes.items())[:16]:
                key_hits = looks_like_credential(str(key))
                value_hits = looks_like_credential(str(value))
                if key_hits or value_hits:
                    # SEC-4: the blob drops WHOLE (the untrusted free
                    # text never partially persists) and the offending
                    # entry is fingerprinted (field/len/sha12 — never
                    # the value).
                    notes_dropped = True
                    notes_incident = {
                        "executor_id": executor_id,
                        "field": f"notes.{key}",
                        **credential_fingerprint(
                            str(key) if key_hits else str(value))}
                    break
                notes_clean[str(key)[:60]] = value
        drops: list[tuple[str, str]] = []   # (harness-or-'', reason)
        reasons: dict[str, int] = {}
        accepted: list[dict[str, Any]] = []
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM executors WHERE id=?", (executor_id,)).fetchone()
            if row is None or row["state"] == "revoked":
                return {"accepted": 0, "dropped": len(installations),
                        "drop_reasons": {}, "notes_dropped": False,
                        "changed": False, "added": [], "removed": [],
                        "updated": []}
            known = self._harness_names_db(db)
            for raw in installations:
                if not isinstance(raw, dict):
                    continue
                provider = str(raw.get("provider") or "").strip()
                harness = str(raw.get("harness") or "").strip()
                exec_env = str(raw.get("exec_env") or "").strip()
                # The credential detector is the FIRST gate: a shaped
                # string in ANY field — named or unknown (SEC-6) — drops
                # the WHOLE row before any dictionary check; the incident
                # is data about a leak attempt, never stored material.
                field = self._installation_row_scan(raw)
                if field:
                    drops.append((harness, "credential_shape"))
                    reasons["credential_shape"] = \
                        reasons.get("credential_shape", 0) + 1
                    self._log(db, "models.credential_leak_suspected", None, {
                        "executor_id": executor_id,
                        "field": field,
                        **credential_fingerprint(str(raw))})
                    continue
                if not harness or harness not in known:
                    drops.append((harness, "harness"))
                    reasons["harness"] = reasons.get("harness", 0) + 1
                    continue
                if not exec_env or not exec_env_known(exec_env):
                    drops.append((harness, "exec_env"))
                    reasons["exec_env"] = reasons.get("exec_env", 0) + 1
                    continue
                # SEC-P1: the §3.3.6 grammar applies BOARD-SIDE too — the
                # wire is never trusted to have redacted (red line §4.5).
                # Query/fragment/userinfo always stripped; userinfo or a
                # credential-shaped param NAME → the URL fact omits
                # entirely (the row's other facts stay); unparsable →
                # omit, never guess.
                base_url = redact_base_url(str(raw.get("base_url") or ""))
                model_ids = raw.get("models")
                accepted.append({
                    "provider": provider[:60],
                    **({"base_url": base_url} if base_url else {}),
                    "auth": str(raw.get("auth") or "").strip(),
                    "models": sorted({str(m).strip()[:200]
                                      for m in model_ids}) if model_ids else [],
                    "harness": harness,
                    "exec_env": exec_env,
                    "source": str(raw.get("source") or "").strip(),
                    **({"note": str(raw.get("note")).strip()[:200]}
                       if str(raw.get("note") or "").strip() else {}),
                })
            if notes_incident is not None:
                self._log(db, "models.credential_leak_suspected", None,
                          notes_incident)
            rejected_names = sorted({d[0] for d in drops
                                     if d[1] in ("harness", "exec_env")})
            if rejected_names:
                self._log(db, "discovery.rejected", None, {
                    "executor_id": executor_id, "names": rejected_names,
                    "count": len(rejected_names), "leg": "models"})
            accepted.sort(key=lambda r: (r["provider"], r.get("base_url", ""),
                                         r["harness"], r["exec_env"]))

            def row_tuple(r: dict[str, Any]) -> tuple[str, str, str, str]:
                return (r["provider"], r.get("base_url", ""),
                        r["harness"], r["exec_env"])

            stored = _loads(row["models_mirror"])
            if not isinstance(stored, dict):
                stored = {}
            stored_rows = [r for r in stored.get("installations", [])
                           if isinstance(r, dict)]
            before = {row_tuple(r) for r in stored_rows}
            after = {row_tuple(r) for r in accepted}
            # QA-F7, snapshot semantics (§3.10 «хранится ПОСЛЕДНИЙ
            # отчёт»): a report WITHOUT notes after one WITH notes DROPS
            # the stored blob (the report is the whole object); only
            # absent-vs-absent is the no-op.
            notes_equal = (notes_clean or None) == (stored.get("notes") or None)
            # QA-F1: the comparator is the FULL normalized content
            # (report_executor_inventory family) — an identity-stable
            # re-report with changed models/auth/note is a WRITE, never
            # a silent drop. The identity-tuple sets stay the SSE delta
            # grammar (added/removed); ``updated`` carries the
            # content-changed tuples.
            content_changed = False
            updated_tuples: list[tuple[str, str, str, str]] = []
            # Explicit-empty wipe (real zero-and-ran) vs all-dropped
            # no-wipe (P3-1): an empty ACCEPTED set only wipes when the
            # agent itself reported zero installations.
            if accepted or not installations:
                candidate = {"installations": accepted}
                if notes_clean:
                    candidate["notes"] = notes_clean
                if candidate["installations"] != stored_rows or not notes_equal:
                    content_changed = True
                    snapshot = dict(candidate)
                    snapshot["reported_at"] = _now()
                    db.execute(
                        "UPDATE executors SET models_mirror=?, updated_at=? "
                        "WHERE id=? AND state<>'revoked'",
                        (json.dumps(snapshot, ensure_ascii=False), _now(),
                         executor_id))
                    self._log(db, "models.reported", None, {
                        "executor_id": executor_id,
                        "installations": len(accepted),
                        "added": len(after - before),
                        "removed": len(before - after)})
                stored_by_tuple: dict[tuple[str, str, str, str], dict] = {}
                for r in stored_rows:
                    stored_by_tuple.setdefault(row_tuple(r), r)
                for r in accepted:
                    t = row_tuple(r)
                    if t in before and stored_by_tuple.get(t) != r:
                        updated_tuples.append(t)
        if content_changed:
            added_tuples = sorted(after - before)
            removed_tuples = sorted(before - after)
        else:
            added_tuples, removed_tuples = [], []
            updated_tuples = []
        updated_tuples.sort()
        return {
            "accepted": len(accepted),
            "dropped": len(drops),
            "drop_reasons": reasons,
            "notes_dropped": notes_dropped,
            "changed": content_changed,
            "added": [{"provider": p, "base_url": b, "harness": h,
                       "exec_env": e} for p, b, h, e in added_tuples],
            "removed": [{"provider": p, "base_url": b, "harness": h,
                         "exec_env": e} for p, b, h, e in removed_tuples],
            "updated": [{"provider": p, "base_url": b, "harness": h,
                         "exec_env": e} for p, b, h, e in updated_tuples],
        }

    @staticmethod
    def _mcp_entry_scan(entry: dict[str, Any]) -> str:
        """Credential-shape scan over one mcp_servers entry: harness,
        exec_env (QA-F2), server names, transport kinds. Returns the
        offending FIELD path ('' when clean); the VALUE never leaves
        this function."""
        harness = entry.get("harness")
        if isinstance(harness, str) and looks_like_credential(harness):
            return "mcp_servers[].harness"
        exec_env = entry.get("exec_env")
        if isinstance(exec_env, str) and looks_like_credential(exec_env):
            return "mcp_servers[].exec_env"
        servers = entry.get("servers")
        if isinstance(servers, list):
            for i, name in enumerate(servers):
                if isinstance(name, str) and looks_like_credential(name):
                    return f"mcp_servers[].servers[{i}]"
        transports = entry.get("transports")
        if isinstance(transports, dict):
            for key, value in transports.items():
                if looks_like_credential(str(key)) or \
                        looks_like_credential(str(value)):
                    return "mcp_servers[].transports"
        return ""

    def report_mcp_mirror(
            self, executor_id: str,
            entries: list[dict[str, Any]]) -> dict[str, Any]:
        """FC-7 ingest: normalize the report's ``mcp_servers`` list and
        store it as the per-executor ``mcp_mirror`` snapshot (names +
        counts only — argv/env/URLs never enter any column, host-intake
        §3.4). The route has ALREADY honest-422'd the caps (≤32 entries,
        ≤30 names, ≤8 KiB/entry, integer count); this method enforces the
        dictionary duties and the credential detector, same grammar as
        report_models_mirror. ``count`` stays the agent's OWN full total
        (the honest counter, even when servers[] was truncated agent-side).

        Returns {"accepted", "dropped", "drop_reasons", "changed"}.
        """
        drops: list[tuple[str, str]] = []
        reasons: dict[str, int] = {}
        accepted: list[dict[str, Any]] = []
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM executors WHERE id=?", (executor_id,)).fetchone()
            if row is None or row["state"] == "revoked":
                return {"accepted": 0, "dropped": len(entries),
                        "drop_reasons": {}, "changed": False}
            known = self._harness_names_db(db)
            for raw in entries:
                if not isinstance(raw, dict):
                    continue
                harness = str(raw.get("harness") or "").strip()
                exec_env = str(raw.get("exec_env") or "").strip()
                field = self._mcp_entry_scan(raw)
                if field:
                    drops.append((harness, "credential_shape"))
                    reasons["credential_shape"] = \
                        reasons.get("credential_shape", 0) + 1
                    self._log(db, "models.credential_leak_suspected", None, {
                        "executor_id": executor_id, "field": field,
                        **credential_fingerprint(str(raw))})
                    continue
                if not harness or harness not in known:
                    drops.append((harness, "harness"))
                    reasons["harness"] = reasons.get("harness", 0) + 1
                    continue
                if not exec_env or not exec_env_known(exec_env):
                    drops.append((harness, "exec_env"))
                    reasons["exec_env"] = reasons.get("exec_env", 0) + 1
                    continue
                servers = [str(s).strip()[:120]
                           for s in raw.get("servers") or []]
                entry: dict[str, Any] = {
                    "harness": harness,
                    "exec_env": exec_env,
                    "servers": sorted({s for s in servers if s}),
                    "count": max(0, int(raw.get("count") or 0)),
                }
                # transports rides omitempty (the documented optional map,
                # host-intake §3.4) — a leg without kinds stays honest.
                if isinstance(raw.get("transports"), dict) \
                        and raw["transports"]:
                    entry["transports"] = {
                        str(k)[:60]: str(v)[:20]
                        for k, v in list(raw["transports"].items())[:30]}
                accepted.append(entry)
            rejected_names = sorted({d[0] for d in drops
                                     if d[1] in ("harness", "exec_env")})
            if rejected_names:
                self._log(db, "discovery.rejected", None, {
                    "executor_id": executor_id, "names": rejected_names,
                    "count": len(rejected_names), "leg": "mcp_servers"})
            accepted.sort(key=lambda r: (r["harness"], r["exec_env"]))
            stored = [r for r in _loads(row["mcp_mirror"])
                      if isinstance(r, dict)]

            def entry_key(r: dict[str, Any]) -> tuple[str, str]:
                return (r.get("harness", ""), r.get("exec_env", ""))

            def entry_body(r: dict[str, Any]) -> tuple[Any, ...]:
                return (r.get("servers", []), r.get("count", 0),
                        r.get("transports", {}))

            candidate = [{k: v for k, v in r.items()} for r in accepted]
            changed = False
            # Explicit-empty list = real zero-and-ran (wipe); a report
            # whose entries were ALL dropped never wipes (P3-1).
            if accepted or not entries:
                if [(entry_key(r), entry_body(r)) for r in candidate] != \
                        [(entry_key(r), entry_body(r)) for r in stored]:
                    db.execute(
                        "UPDATE executors SET mcp_mirror=?, updated_at=? "
                        "WHERE id=? AND state<>'revoked'",
                        (json.dumps(candidate, ensure_ascii=False),
                         _now(), executor_id))
                    self._log(db, "mcp.reported", None, {
                        "executor_id": executor_id,
                        "entries": len(accepted),
                        "dropped": len(drops)})
                    changed = True
        return {"accepted": len(accepted), "dropped": len(drops),
                "drop_reasons": reasons, "changed": changed}

    def models_mirrors(self) -> list[dict[str, Any]]:
        """Roster-projection input: (id, state, models_mirror, mcp_mirror)
        for every NON-revoked executor. Deliberately narrow — the full
        rows (secret_hash included) never leave the store for this read
        (the registry projection is _executor_public's business)."""
        with self._lock, self._conn() as db:
            rows = db.execute(
                "SELECT id, state, models_mirror, mcp_mirror FROM executors "
                "WHERE state<>'revoked' ORDER BY id").fetchall()
        return [dict(r) for r in rows]


    def update_executor(self, executor_id: str, patch: dict[str, Any],
                        actor: str = "owner") -> tuple[dict[str, Any], dict[str, Any]]:
        """Owner PATCH (ui-token class): name / state / capabilities /
        enabled. Returns (row, changes) where ``changes`` maps field →
        [old, new]; empty changes = idempotent no-op (no audit event).

        State transitions: pending→approved (approve), pending/approved→
        revoked (kill-switch). ``revoked`` is terminal — ExecutorStateError
        on any attempt to leave it (re-register instead: a revoked secret
        must stay dead). Audit kinds: executor.approved / executor.revoked
        / executor.updated (approver + old→new carried in the payload).
        """
        changes: dict[str, list[Any]] = {}
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM executors WHERE id=?", (executor_id,)).fetchone()
            if row is None:
                raise ExecutorNotFoundError(f"executor {executor_id} not found")
            updates: dict[str, Any] = {}
            if patch.get("name") is not None:
                name = str(patch["name"]).strip()[:120]
                if not name:
                    raise ValueError("executor name is empty")
                if name != row["name"]:
                    dup = db.execute(
                        "SELECT 1 FROM executors WHERE name=? AND id<>?",
                        (name, executor_id)).fetchone()
                    if dup:
                        raise ExecutorConflictError(
                            f"executor name '{name}' is already registered")
                    updates["name"] = name
            if patch.get("state") is not None:
                target = patch["state"]
                if target not in EXECUTOR_STATES or target == "pending":
                    raise ValueError(
                        f"invalid executor state target: {target} "
                        "(patchable targets: approved, revoked)")
                if target != row["state"]:
                    if row["state"] == "revoked":
                        raise ExecutorStateError(
                            "executor is revoked — terminal state; "
                            "re-register a new executor instead")
                    updates["state"] = target
            if patch.get("capabilities") is not None:
                raw = patch["capabilities"]
                if (not isinstance(raw, list)
                        or not all(isinstance(c, str) for c in raw)):
                    raise ValueError("capabilities must be a list of strings")
                caps: list[str] = []
                for c in raw:
                    c = c.strip()[:120]
                    if c and c not in caps:
                        caps.append(c)
                if len(caps) > 64:
                    raise ValueError("too many capabilities (max 64)")
                packed = json.dumps(caps)
                if packed != row["capabilities"]:
                    updates["capabilities"] = packed
            if patch.get("enabled") is not None:
                flag = 1 if patch["enabled"] else 0
                if flag != row["enabled"]:
                    updates["enabled"] = flag
            if not updates:
                return dict(row), {}
            old = dict(row)
            updates["updated_at"] = _now()
            sets = ", ".join(f"{k}=?" for k in updates)
            db.execute(
                f"UPDATE executors SET {sets} WHERE id=?",  # noqa: S608 — keys from a fixed allow-list
                (*updates.values(), executor_id),
            )
            for k in ("name", "state", "capabilities", "enabled"):
                if k in updates:
                    old_v, new_v = old[k], updates[k]
                    if k == "capabilities":
                        old_v, new_v = _loads(old_v), _loads(new_v)
                    elif k == "enabled":
                        old_v, new_v = bool(old_v), bool(new_v)
                    changes[k] = [old_v, new_v]
            if updates.get("state") == "approved":
                self._log(db, "executor.approved", None, {
                    "executor_id": executor_id, "approver": actor[:120],
                    "changes": changes})
            elif updates.get("state") == "revoked":
                self._log(db, "executor.revoked", None, {
                    "executor_id": executor_id, "approver": actor[:120],
                    "token_id": old["secret_hash"][-8:], "changes": changes})
            else:
                self._log(db, "executor.updated", None, {
                    "executor_id": executor_id, "actor": actor[:120],
                    "changes": changes})
            out = self._executor(db, executor_id)
        return out, changes  # type: ignore[return-value]

    def delete_executor(self, executor_id: str) -> dict[str, Any] | None:
        """Remove a registry record (ui-token route). Active assignments
        are deliberately NOT touched: executor pins and claimed_by_executor
        attribution strings stay verbatim — the assignment lifecycle is
        independent of the registry (two-clock discipline, Amd 2 §3)."""
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM executors WHERE id=?", (executor_id,)).fetchone()
            if row is None:
                return None
            db.execute("DELETE FROM executors WHERE id=?", (executor_id,))
            self._log(db, "executor.deleted", None, {
                "executor_id": executor_id, "name": row["name"]})
        return dict(row)

    # ------------------------------------------------------- kora slice 1
    # The derived session registry (ADR 0019 rev.2 #5): rows arrive ONLY via
    # the authenticated scanner ingest (machine class, executor-bound);
    # visibility reads them through the redaction choke-point. The board
    # never writes harness stores — NO-DRIFT (view + relay, never a fork).
    # Audits: kora.sessions.upserted / kora.sessions.purged.

    def ensure_bridge_executor(self, executor_id: str, *, host: str,
                               harness: str, name: str) -> str:
        """Roster-host-binding-cleanup (2026-10-18): the synthetic bridge
        leg joins the executor REGISTRY so the host projections (the
        roster, the kora tree) group its sessions under a REAL host node
        instead of a pseudo-host keyed by the bare executor id.

        NOT a registration ceremony: the leg is board-deployed
        infrastructure (its existence rides the bridge env config), so it
        deliberately skips the enrollment/harness-dictionary gates a
        polled agent passes — and it carries NO secret (secret_hash='':
        ``authenticate_executor`` only compares rows with a non-empty
        hash, the leg can never authenticate as an executor token).
        state='approved' dodges the pending quota and owner notifications;
        enabled=0 keeps it out of routing forever (the leg never polls —
        an assignment pinned to it would die in the queue).

        Idempotent: 'created' on first sight, 'host-moved' when the env
        source moved the leg to another node (host is refreshed at every
        live ingest — the env is the authority), 'unchanged' otherwise.
        A foreign row with this PK (registered_via mismatch — practically
        impossible: minted ids carry the 'ex-' prefix) is left untouched:
        the board never silently rewrites an owner-managed identity.
        """
        host = host.strip()[:200]
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT host, registered_via FROM executors WHERE id=?",
                (executor_id,)).fetchone()
            now = _now()
            if row is None:
                db.execute(
                    """INSERT INTO executors
                           (id, name, harness, host, transport, capabilities,
                            version, enabled, state, secret_hash, last_seen,
                            registered_via, registered_at, updated_at)
                           VALUES (?,?,?,?,?,'[]','',0,'approved','','',?,?,?)""",
                    (executor_id, name[:120], harness, host, "local-poll",
                     f"bridge:{executor_id}", now, now))
                self._log(db, "executor.bridge_ensured", None, {
                    "executor_id": executor_id, "host": host,
                    "action": "created"})
                return "created"
            if row["registered_via"] != f"bridge:{executor_id}":
                return "foreign"
            if row["host"] != host:
                db.execute(
                    "UPDATE executors SET host=?, updated_at=? WHERE id=?",
                    (host, now, executor_id))
                self._log(db, "executor.bridge_ensured", None, {
                    "executor_id": executor_id, "host": host,
                    "action": "host-moved", "old_host": row["host"]})
                return "host-moved"
            return "unchanged"

    def upsert_kora_sessions(
            self, executor_id: str, rows: list[dict[str, Any]],
            *, drop_missing: bool = False) -> dict[str, int]:
        """Scanner ingest: upsert one executor's session listing.

        Boundary contract: the route has ALREADY authenticated the caller
        as ``executor_id`` (its token or the machine token) — this method
        trusts that binding (host is bound by enrollment, never
        self-asserted). Rows are validated here anyway: unknown harness /
        state / origin values raise ValueError → HTTP 422 upstream. The
        preview text is stored verbatim-but-bounded: the serving path
        re-clamps and re-redacts through the choke-point regardless.

        ``drop_missing``: when True, registry rows of this executor that
        the payload did NOT mention are deleted (a full listing — the
        zcode store is the authority). When False (partial/delta pushes),
        unmentioned rows keep their last scan state. Returns counts for
        the honest ingest response ({"upserted": n, "dropped": m}).

        Idempotency: a replayed payload is a no-op write of identical
        values (last_scan_at moves — an honest freshness tick, not a
        semantic change); the audit event is emitted only on the first
        sight of a (executor_id, native_id) pair (session.listed signal).
        """
        now = _now()
        seen: set[tuple[str, str]] = set()
        new_rows: list[dict[str, Any]] = []
        upserted = listed = 0
        with self._lock, self._conn() as db:
            for row in rows:
                native_id = str(row.get("native_id") or "").strip()
                if not native_id or len(native_id) > 512:
                    raise ValueError(
                        "kora session native_id must be 1..512 chars")
                harness = str(row.get("harness") or "").strip()
                if harness not in ("zcode", "vscode", "pi", "hermes"):
                    raise ValueError(f"invalid kora harness: {harness!r}")
                state = str(row.get("state") or "idle").strip()
                if state not in ("live", "idle", "dead"):
                    raise ValueError(f"invalid kora session state: {state!r}")
                origin = str(row.get("origin") or "local").strip()
                if origin not in ("relay", "local"):
                    raise ValueError(f"invalid kora origin: {origin!r}")
                if (executor_id, native_id) in seen:
                    continue  # last row wins, no duplicate-pair writes
                seen.add((executor_id, native_id))
                existing = db.execute(
                    "SELECT 1 FROM kora_sessions "
                    "WHERE executor_id=? AND native_id=?",
                    (executor_id, native_id)).fetchone()
                db.execute(
                    """INSERT INTO kora_sessions
                       (executor_id, native_id, harness, project, cwd,
                        state, origin, steerable, started_at,
                        last_activity_at, preview, first_seen_at,
                        last_scan_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(executor_id, native_id) DO UPDATE SET
                         harness=excluded.harness,
                         project=excluded.project,
                         cwd=excluded.cwd,
                         state=excluded.state,
                         origin=excluded.origin,
                         steerable=excluded.steerable,
                         started_at=excluded.started_at,
                         last_activity_at=excluded.last_activity_at,
                         preview=excluded.preview,
                         last_scan_at=excluded.last_scan_at""",
                    (executor_id, native_id, harness,
                     str(row.get("project") or "")[:300],
                     str(row.get("cwd") or "")[:1000],
                     state, origin,
                     1 if row.get("steerable") else 0,
                     str(row.get("started_at") or "")[:40],
                     str(row.get("last_activity_at") or "")[:40],
                     str(row.get("preview") or "")[:2000],
                     now, now))
                upserted += 1
                if existing is None:
                    listed += 1
                    new_rows.append({
                        "executor_id": executor_id,
                        "native_id": native_id,
                        "harness": harness,
                        "project": str(row.get("project") or "")[:300] or None,
                    })
            dropped = 0
            if drop_missing:
                placeholders = ",".join("?" for _ in seen)
                keep_ids = [n for _, n in seen] if seen else []
                params: list[Any] = [executor_id]
                if seen:
                    cur = db.execute(
                        f"DELETE FROM kora_sessions WHERE executor_id=? "
                        f"AND native_id NOT IN ({placeholders})",
                        (*params, *keep_ids))
                else:
                    cur = db.execute(
                        "DELETE FROM kora_sessions WHERE executor_id=?",
                        params)
                dropped = cur.rowcount
            if upserted or dropped:
                self._log(db, "kora.sessions.upserted", None, {
                    "executor_id": executor_id,
                    "upserted": upserted, "listed": listed,
                    "dropped": dropped,
                })
        return {"upserted": upserted, "listed": listed,
                "dropped": dropped, "new_rows": new_rows}

    def kora_sessions(self, harness: str | None = None,
                      state: str | None = None,
                      *, limit: int | None = None,
                      offset: int = 0) -> list[dict[str, Any]]:
        """Registry rows for the serving path, newest activity first.

        Filters are validated by the route; this read is dictionary-clean.
        ``limit``/``offset`` serve the slice-2 load-more (P4-7): absent
        limit = the legacy full listing (capped at 2000), a set limit is
        clamped to the same ceiling. The executor join is LEFT: a registry
        row must stay visible even if its executor was revoked mid-scan
        (the owner sees the session with its executor metadata —
        visibility never blocks on registry lifecycle). Presence
        (last_seen) rides along for the UI row context; ``state`` is the
        SESSION state, not the host's."""
        sql = ("SELECT k.*, e.name AS executor_name, e.host AS executor_host, "
               "e.last_seen AS executor_last_seen "
               "FROM kora_sessions k "
               "LEFT JOIN executors e ON e.id = k.executor_id")
        conds, params = [], []
        if harness:
            conds.append("k.harness = ?")
            params.append(harness)
        if state:
            conds.append("k.state = ?")
            params.append(state)
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY k.last_activity_at DESC, k.native_id ASC "
        if limit is not None:
            # Parameterized LIMIT/OFFSET (slice-2 review P3) — even with
            # pre-clamped ints, values ride as bound parameters, never
            # as f-string SQL.
            sql += "LIMIT ? OFFSET ?"
            params.extend([max(0, min(int(limit), 2000)),
                           max(0, int(offset))])
        else:
            sql += "LIMIT 2000"
        with self._lock, self._conn() as db:
            return [dict(r) for r in db.execute(sql, params).fetchall()]

    def kora_session(self, executor_id: str,
                     native_id: str) -> dict[str, Any] | None:
        """One registry row by the PK pair — the transcript route's
        re-validation lookup (frozen contract: every response re-validates
        the session). LEFT-join semantics match kora_sessions()."""
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT k.*, e.name AS executor_name, "
                "e.host AS executor_host, e.last_seen AS executor_last_seen "
                "FROM kora_sessions k "
                "LEFT JOIN executors e ON e.id = k.executor_id "
                "WHERE k.executor_id=? AND k.native_id=?",
                (executor_id, native_id)).fetchone()
        return dict(row) if row else None

    def kora_host_conflict(self, executor_id: str) -> list[dict[str, Any]]:
        """Loud host-conflict resolution for the slice-3 SEND path (ADR
        0019 security gate 6: ``UNIQUE executors.host`` is the registry
        invariant, but the schema does not enforce it at write time —
        the ADR designates the SEND path as the loud resolver, never
        blocking visibility). Returns every OTHER approved executor
        sharing this executor's host; a non-empty answer means the store
        ownership of the triple is ambiguous and the send must answer
        409 host_conflict. An empty host binds no store — never
        conflicts."""
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT host FROM executors WHERE id=?",
                (executor_id,)).fetchone()
            if row is None or not row["host"]:
                return []
            others = db.execute(
                "SELECT id, name, host FROM executors "
                "WHERE host=? AND id<>? AND state='approved'",
                (row["host"], executor_id)).fetchall()
        return [dict(r) for r in others]

    def log_kora_audit(self, kind: str, payload: dict[str, Any]) -> None:
        """Kora audit events into the board's EXISTING audit trail (the
        events table — the same store.task_history/journal source): the
        frozen x-kora-redaction audit rule names
        ``session.transcript_viewed`` with device_class / network_path /
        session_host in the payload. No transcript content ever rides
        along — WHO/WHEN/WHAT(opened), never WHAT(WAS WRITTEN)."""
        with self._lock, self._conn() as db:
            self._log(db, kind, None, payload)

    # ------------------------------------- models fleet providers (MF2)
    # The owner credential registry — METADATA rows only (security-verdict
    # H1: the data dir stays keyless BY CONSTRUCTION). The material lives
    # in a 0600 vault file under VESMARO_SECRETS_DIR; these methods never
    # see it, only the fingerprint/credential_ref metadata the app layer
    # derived at write time. Audit: provider.credential.set/.rotated/.removed
    # (dot-family, fingerprint never material — verdict H4).

    def model_providers(self) -> list[dict[str, Any]]:
        """All registry rows (metadata only), name-ordered — the roster's
        providers[] zone."""
        with self._lock, self._conn() as db:
            rows = db.execute(
                "SELECT provider_key, base_url, fingerprint, credential_ref,"
                " created_at, rotated_at, last_used_at, slot_rejected_at"
                " FROM model_providers"
                " ORDER BY provider_key ASC").fetchall()
        return [dict(r) for r in rows]

    def model_provider(self, provider_key: str) -> dict[str, Any] | None:
        """One registry row by name (metadata only)."""
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT provider_key, base_url, fingerprint, credential_ref,"
                " created_at, rotated_at, last_used_at, slot_rejected_at"
                " FROM model_providers"
                " WHERE provider_key=?", (provider_key,)).fetchone()
        return dict(row) if row else None

    def model_provider_create(self, provider_key: str, base_url: str,
                              fingerprint: str, credential_ref: str,
                              created_at: str) -> dict[str, Any]:
        """Insert one registry row. IntegrityError (duplicate name)
        propagates — the route maps it to the named 409."""
        with self._lock, self._conn() as db:
            db.execute(
                "INSERT INTO model_providers (provider_key, base_url,"
                " fingerprint, credential_ref, created_at)"
                " VALUES (?,?,?,?,?)",
                (provider_key, base_url, fingerprint, credential_ref,
                 created_at))
        row = self.model_provider(provider_key)
        assert row is not None  # just inserted under the same lock
        return row

    def model_provider_set_credential(self, provider_key: str,
                                      fingerprint: str, credential_ref: str,
                                      rotated_at: str) -> dict[str, Any] | None:
        """Set/replace the credential metadata — the PUT rotation's store
        leg (the ONLY re-set path: a POST for an existing name — including
        one whose credential was DELETEd — 409s at the route, pinned by
        test_re_register_after_delete_reuses_the_name). New fingerprint +
        ref + rotated_at, and the slot machine's rotation transition
        (threat model §3): a fresh key clears the `rejected` state — the
        slot reads `set` until the provider says otherwise. None when the
        provider row does not exist."""
        with self._lock, self._conn() as db:
            cur = db.execute(
                "UPDATE model_providers SET fingerprint=?, credential_ref=?,"
                " rotated_at=?, slot_rejected_at='' WHERE provider_key=?",
                (fingerprint, credential_ref, rotated_at, provider_key))
            if cur.rowcount == 0:
                return None
        return self.model_provider(provider_key)

    def model_provider_update_base_url(self, provider_key: str,
                                       base_url: str) -> dict[str, Any] | None:
        """Point the registry row at a new base_url (the PUT rotation's
        optional address change; metadata, no material involved)."""
        with self._lock, self._conn() as db:
            cur = db.execute(
                "UPDATE model_providers SET base_url=? WHERE provider_key=?",
                (base_url, provider_key))
            if cur.rowcount == 0:
                return None
        return self.model_provider(provider_key)

    def model_provider_remove_credential(self,
                                         provider_key: str) -> dict[str, Any] | None:
        """Clear the credential metadata (the vault file is unlinked by
        the route): the row stays — the provider keeps its name, base_url
        and created_at and shows the honest «не подключён» slot. The key
        slot facts (last_used / rejected) are key-health facts about a
        key that no longer exists — cleared with it."""
        with self._lock, self._conn() as db:
            cur = db.execute(
                "UPDATE model_providers SET fingerprint=NULL,"
                " credential_ref=NULL, rotated_at='', last_used_at='',"
                " slot_rejected_at='' WHERE provider_key=?", (provider_key,))
            if cur.rowcount == 0:
                return None
        return self.model_provider(provider_key)

    def model_provider_mark_used(self, provider_key: str,
                                 used_at: str) -> dict[str, Any] | None:
        """Slot machine `ok` transition (threat model §3): last_used_at
        ticks from the use event AND a prior `rejected` state is cleared
        (the slot reflects the LAST known outcome, not a tombstone).
        None when the provider row does not exist."""
        with self._lock, self._conn() as db:
            cur = db.execute(
                "UPDATE model_providers SET last_used_at=?,"
                " slot_rejected_at='' WHERE provider_key=?",
                (used_at, provider_key))
            if cur.rowcount == 0:
                return None
        return self.model_provider(provider_key)

    def model_provider_mark_rejected(self, provider_key: str,
                                     rejected_at: str) -> dict[str, Any] | None:
        """Slot machine `provider-401` transition: the provider refused the
        key — slot_rejected_at stamps the LAST attempt time; last_used_at
        is untouched (a rejected attempt is not a use). None when the
        provider row does not exist."""
        with self._lock, self._conn() as db:
            cur = db.execute(
                "UPDATE model_providers SET slot_rejected_at=?"
                " WHERE provider_key=?", (rejected_at, provider_key))
            if cur.rowcount == 0:
                return None
        return self.model_provider(provider_key)

    def log_models_audit(self, kind: str, payload: dict[str, Any]) -> None:
        """Provider-lifecycle audit into the SAME events trail (the
        log_kora_audit body — one audit table, one grammar). The verdict
        H4 payload contract: actor principal, provider_key, credential_ref,
        fingerprint, timestamp. NEVER the material itself."""
        with self._lock, self._conn() as db:
            self._log(db, kind, None, payload)

    # ------------------------------------------------ grants + use-audit (MF3)
    # The grant is the OWNER-side authority record (threat model §1):
    # (credential_ref, selector, enabled). Selectors reference EXISTING
    # spine entities only — the route validates against the executors
    # registry at write time and audits grant.rejected_unknown_target on
    # refusal (the harness-dictionary rule: never auto-extend). Lifecycle
    # audit rides the same events trail (grant.created/.enabled/.disabled/
    # .removed); per-REQUEST use rows live in their own bounded table
    # (log_model_use) — one grammar of fields, threat model §4.

    def model_grants(self, provider_key: str) -> list[dict[str, Any]]:
        """All grant rows of one provider, creation-ordered (metadata
        only — selectors, no material)."""
        with self._lock, self._conn() as db:
            rows = db.execute(
                "SELECT id, provider_key, credential_ref, selector_kind,"
                " selector_value, enabled, added_via, created_by, created_at,"
                " updated_at FROM model_grants"
                " WHERE provider_key=? ORDER BY created_at ASC, id ASC",
                (provider_key,)).fetchall()
        return [dict(r) for r in rows]

    def model_grant(self, grant_id: str) -> dict[str, Any] | None:
        """One grant row by id (metadata only)."""
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT id, provider_key, credential_ref, selector_kind,"
                " selector_value, enabled, added_via, created_by, created_at,"
                " updated_at FROM model_grants WHERE id=?",
                (grant_id,)).fetchone()
        return dict(row) if row else None

    def model_grant_create(self, provider_key: str, credential_ref: str,
                           selector_kind: str, selector_value: str,
                           created_by: str, created_at: str) -> dict[str, Any]:
        """Insert one grant row. IntegrityError from the UNIQUE
        (provider_key, selector_kind, selector_value) pair propagates —
        the route maps it to the named 409 «доступ уже выдан». A PRIMARY
        KEY collision on the minted id (48 bits — the ex- precedent) is
        retried, never surfaced."""
        grant_id = "mgr-" + secrets.token_hex(6)
        with self._lock, self._conn() as db:
            while True:
                try:
                    db.execute(
                        "INSERT INTO model_grants (id, provider_key,"
                        " credential_ref, selector_kind, selector_value,"
                        " enabled, added_via, created_by, created_at)"
                        " VALUES (?,?,?,?,?,1,'ui',?,?)",
                        (grant_id, provider_key, credential_ref,
                         selector_kind, selector_value, created_by,
                         created_at))
                    break
                except sqlite3.IntegrityError as exc:
                    if "PRIMARY KEY" in str(exc):
                        grant_id = "mgr-" + secrets.token_hex(6)
                        continue
                    raise
        return self.model_grant(grant_id)  # type: ignore[return-value]

    def model_grant_set_enabled(self, grant_id: str, enabled: bool,
                                updated_at: str) -> dict[str, Any] | None:
        """Pause/resume one grant (the owner toggle; the row NEVER
        disappears on disable — audit stays visible). None = unknown id."""
        with self._lock, self._conn() as db:
            cur = db.execute(
                "UPDATE model_grants SET enabled=?, updated_at=?"
                " WHERE id=?", (1 if enabled else 0, updated_at, grant_id))
            if cur.rowcount == 0:
                return None
        return self.model_grant(grant_id)

    def model_grant_delete(self, grant_id: str) -> dict[str, Any] | None:
        """Revoke one grant (the row is REMOVED — ux MF-GRANT-REVOKE;
        the audit event carries the removed selector). Returns the removed
        row for the audit payload, None = unknown id."""
        row = self.model_grant(grant_id)
        if row is None:
            return None
        with self._lock, self._conn() as db:
            db.execute("DELETE FROM model_grants WHERE id=?", (grant_id,))
        return row

    def model_grants_disable_for_provider(
            self, provider_key: str, updated_at: str) -> list[dict[str, Any]]:
        """The credential-removal cascade (verdict H1 consequences:
        authority without material is dead). Disables every ENABLED grant
        of the provider in one statement and returns the rows that THIS
        call disabled (for the audit payloads)."""
        with self._lock, self._conn() as db:
            rows = db.execute(
                "SELECT id FROM model_grants WHERE provider_key=? AND"
                " enabled=1", (provider_key,)).fetchall()
            ids = [r["id"] for r in rows]
            if ids:
                marks = ",".join("?" for _ in ids)
                db.execute(
                    f"UPDATE model_grants SET enabled=0, updated_at=?"
                    f" WHERE id IN ({marks})", (updated_at, *ids))
        return [self.model_grant(i) for i in ids
                if self.model_grant(i) is not None]

    def log_model_use(self, row: dict[str, Any]) -> None:
        """ONE use-audit row per proxied request (threat model §4 — the
        field set is exact; content/headers/material never ride in). The
        retention bound (90 days OR 50k rows per provider, whichever
        first) is pruned on THIS insert path — a single board process
        never lets the table run ahead of its bound."""
        with self._lock, self._conn() as db:
            db.execute(
                "INSERT INTO model_use_audit (ts, principal, provider_key,"
                " credential_fingerprint, model_id, outcome, status_code,"
                " latency_bucket, req_bytes, resp_bytes)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (row.get("ts") or "", row.get("principal") or "",
                 row.get("provider_key") or "",
                 row.get("credential_fingerprint") or "",
                 row.get("model_id") or "", row.get("outcome") or "",
                 int(row.get("status_code") or 0),
                 row.get("latency_bucket") or "",
                 int(row.get("req_bytes") or 0),
                 int(row.get("resp_bytes") or 0)))
            cutoff = (datetime.now(timezone.utc) - timedelta(days=90)
                      ).isoformat(timespec="seconds")
            db.execute(
                "DELETE FROM model_use_audit WHERE provider_key=? AND ("
                " ts < ? OR id < (SELECT MIN(id) FROM (SELECT id FROM"
                " model_use_audit WHERE provider_key=?"
                " ORDER BY id DESC LIMIT 50000)))",
                (row.get("provider_key") or "", cutoff,
                 row.get("provider_key") or ""))

    def model_use_rows(self, provider_key: str | None = None,
                       limit: int = 100) -> list[dict[str, Any]]:
        """Diagnostic read of the use-audit table (metadata only by
        construction — the §4 field set is all there is)."""
        with self._lock, self._conn() as db:
            if provider_key is None:
                rows = db.execute(
                    "SELECT * FROM model_use_audit"
                    " ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM model_use_audit WHERE provider_key=?"
                    " ORDER BY id DESC LIMIT ?", (provider_key, limit)
                ).fetchall()
        return [dict(r) for r in rows]


    # ------------------------------------------- harness dictionary (wave 3C)
    # The owner-managed nomination dictionary (design 2026-09-22 §C). The
    # gates (registration, enrollment hint, assignment create, automation
    # payloads, rule conditions) read it LIVE; launching stays gated by the
    # poller's local allowlist (A3) — the dictionary never grants execution.
    # Audits: harness.added / harness.removed.

    @staticmethod
    def _harness_names_db(db: sqlite3.Connection) -> frozenset[str]:
        """Live dictionary snapshot on an OPEN connection (transaction-safe:
        callers inside a write transaction use this; standalone callers use
        harness_names())."""
        return frozenset(
            r["name"] for r in db.execute("SELECT name FROM harnesses"))

    # Loop S-step 2: the downtime dictionary («словарь простоя») — the
    # server-side human words for "why this pinned nomination cannot move".
    # Served on the assignment card as the computed ``waiting`` block
    # (additive API field; the FE picks it up whenever it reads it) and
    # journaled at mint time. Format key: {executor}.
    EXECUTOR_WAIT_REASONS: dict[str, str] = {
        "executor-disabled":
            "исполнитель выключен ({executor}) — поручение ждёт включения "
            "исполнителя или отмены владельцем",
        "executor-revoked":
            "исполнитель отозван ({executor}) — поручению нужно новое "
            "решение владельца",
        "executor-pending":
            "исполнитель не одобрен владельцем ({executor}) — поручение "
            "ждёт одобрения",
        "executor-unknown":
            "исполнитель {executor} не найден в реестре — пин указывает "
            "в пустоту",
    }

    @staticmethod
    def _pin_waiting_reason_db(db: sqlite3.Connection,
                               executor_id: str) -> dict[str, str] | None:
        """Why a pinned assignment cannot be claimed now, in human words.
        None = the pin target is eligible (approved + enabled) — no waiting.
        Mirrors the routing-annotation eligibility predicate exactly."""
        row = db.execute(
            "SELECT state, enabled FROM executors WHERE id=?",
            (executor_id,)).fetchone()
        if row is None:
            code = "executor-unknown"
        elif row["state"] == "revoked":
            code = "executor-revoked"
        elif row["state"] != "approved":
            code = "executor-pending"
        elif not row["enabled"]:
            code = "executor-disabled"
        else:
            return None
        return {"code": code,
                "reason": Store.EXECUTOR_WAIT_REASONS[code].format(
                    executor=executor_id)}

    def waiting_pinned_assignments(self) -> list[dict[str, Any]]:
        """Active queued assignments pinned to an INELIGIBLE executor —
        the ghost class of loop-verification-board-agents (id=9: queued
        since 23.09, pinned to laptop-zcode-1, disabled 24.09). Read-only
        scan for the unghost migration script and its dry-run; the ≤1-active
        slot each row holds is frozen until the owner (or the script)
        resolves it."""
        with self._lock, self._conn() as db:
            rows = db.execute(
                """SELECT * FROM task_assignments
                   WHERE state='queued' AND NULLIF(TRIM(executor_id), '')
                     IS NOT NULL ORDER BY id ASC""").fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                a = dict(r)
                waiting = self._pin_waiting_reason_db(
                    db, a["executor_id"].strip())
                if waiting is not None:
                    a["waiting"] = waiting
                    out.append(a)
        return out

    def harness_names(self) -> frozenset[str]:
        """Live dictionary snapshot — the single lookup every nomination
        gate uses. A per-call SELECT: the table is tiny (cap 64) and the
        board sees single-digit rps; caching would only add a staleness
        window between add/delete and the next nomination."""
        with self._lock, self._conn() as db:
            return self._harness_names_db(db)

    def list_harnesses(self) -> list[dict[str, Any]]:
        """Full dictionary rows, alphabetical (open read — a dictionary,
        same boundary as GET /api/executors)."""
        with self._lock, self._conn() as db:
            rows = db.execute(
                "SELECT * FROM harnesses ORDER BY name").fetchall()
        return [dict(r) for r in rows]

    def add_harness(self, name: str, note: str = "",
                    added_via: str = "owner") -> dict[str, Any]:
        """Add a harness to the dictionary (ui-token route).

        Raises:
            ValueError — invalid name (HTTP 422 upstream);
            HarnessQuotaError — dictionary ceiling HARNESS_MAX_COUNT
                         (HTTP 422 upstream — entry validation);
            HarnessConflictError — duplicate name (HTTP 409 upstream).
        """
        name = (name or "").strip()
        if not HARNESS_NAME_RE.match(name):
            raise ValueError(
                f"invalid harness name: {name!r} (lowercase latin/digits "
                "first, then [a-z0-9._-], max 60 chars)")
        note = (note or "").strip()[:200]
        with self._lock, self._conn() as db:
            count = db.execute(
                "SELECT COUNT(*) AS n FROM harnesses").fetchone()["n"]
            if count >= HARNESS_MAX_COUNT:
                raise HarnessQuotaError(
                    f"the harness dictionary is capped at {HARNESS_MAX_COUNT} "
                    "— remove unused entries before adding more")
            if db.execute("SELECT 1 FROM harnesses WHERE name=?",
                          (name,)).fetchone():
                raise HarnessConflictError(
                    f"harness '{name}' is already registered")
            now = _now()
            db.execute(
                "INSERT INTO harnesses (name, added_at, added_via, note) "
                "VALUES (?,?,?,?)", (name, now, added_via, note))
            self._log(db, "harness.added", None, {
                "name": name, "added_via": added_via[:60]})
            row = db.execute(
                "SELECT * FROM harnesses WHERE name=?", (name,)).fetchone()
        return dict(row)

    def delete_harness(self, name: str) -> dict[str, Any]:
        """Remove a harness from the dictionary (ui-token route). Deletion
        is refused while the name is LIVE anywhere an executor could act on
        it: a registered executor (its poller.yaml allowlist matches this
        string), a non-terminal assignment (a queued nomination for it) or
        an ENABLED automation rule (schedule field / hook condition).
        Terminal history (done/failed/expired assignments, launch journal)
        and DISABLED rules do NOT block — a disabled rule cannot fire, and
        rules are soft-deleted (retention: the row is never destroyed), so
        counting them would make a harness undeletable forever. Re-enable
        of a rule whose harness is gone is the S2 engine's fire-time
        validation concern (422 at fire, decision logged), not a reason to
        trap the dictionary.

        Raises:
            HarnessNotFoundError — unknown name (HTTP 404 upstream);
            HarnessInUseError — live reference exists (HTTP 409 upstream).
        """
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM harnesses WHERE name=?", (name,)).fetchone()
            if row is None:
                raise HarnessNotFoundError(
                    f"harness {name!r} is not registered")
            if db.execute(
                    "SELECT 1 FROM executors WHERE harness=? LIMIT 1",
                    (name,)).fetchone():
                raise HarnessInUseError(
                    f"harness '{name}' is used by a registered executor — "
                    "delete that executor first (revoked executors keep blocking: the row and the poller.yaml allowlist drift stay)")
            if db.execute(
                    "SELECT 1 FROM task_assignments WHERE harness=? AND "
                    "state IN ('queued','claimed','running') LIMIT 1",
                    (name,)).fetchone():
                raise HarnessInUseError(
                    f"harness '{name}' has active assignments — cancel or "
                    "finish them first")
            if db.execute(
                    "SELECT 1 FROM schedules WHERE harness=? AND enabled=1 "
                    "LIMIT 1", (name,)).fetchone():
                raise HarnessInUseError(
                    f"harness '{name}' is referenced by an automation "
                    "schedule — delete the schedule first")
            for hook in db.execute(
                    "SELECT name, condition FROM hooks "
                    "WHERE enabled=1").fetchall():
                try:
                    clauses = json.loads(hook["condition"] or "[]")
                except ValueError:
                    clauses = []
                if not isinstance(clauses, list):
                    continue
                for clause in clauses:
                    if (isinstance(clause, dict)
                            and clause.get("field") == "harness"
                            and str(clause.get("value")) == name):
                        raise HarnessInUseError(
                            f"harness '{name}' is referenced by automation "
                            f"hook '{hook['name']}' — delete the hook first")
            db.execute("DELETE FROM harnesses WHERE name=?", (name,))
            self._log(db, "harness.removed", None, {"name": name})
        return dict(row)

    # ------------------------------------------------ provisioning (wave 4)
    # Install-time SSH jobs: the job row is the PROGRESS/VERDICT record —
    # zero secret columns (the enrollment token and ssh credentials live
    # only in the worker's task context, transit-only invariant). Errors
    # are stored as (error_code, detail) where the detail is ALREADY
    # mask→truncate-processed by the caller.

    def create_provision_job(self, *, host: str, port: int, auth_kind: str,
                             key_fingerprint: str, harness_hint: str,
                             board_url_for_host: str, enrollment_id: str,
                             expected_host_key_fingerprint: str = "",
                             ) -> dict[str, Any]:
        """Insert one queued job. host_key_fingerprint is seeded from the
        expected pin (strict mode) or from the existing host pin; TOFU
        fills it at first connect."""
        now = _now()
        job_id = "pj-" + secrets.token_hex(6)
        with self._lock, self._conn() as db:
            db.execute(
                """INSERT INTO provision_jobs
                       (id, host, port, auth_kind, key_fingerprint,
                        host_key_fingerprint, harness_hint,
                        board_url_for_host, enrollment_id, state,
                        created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?, 'queued', ?, ?)""",
                (job_id, host.strip()[:200], int(port), auth_kind,
                 key_fingerprint.strip()[:128],
                 expected_host_key_fingerprint.strip()[:128],
                 harness_hint.strip()[:60], board_url_for_host.strip()[:200],
                 enrollment_id, now, now))
            row = db.execute(
                "SELECT * FROM provision_jobs WHERE id=?", (job_id,)).fetchone()
        return dict(row)

    def get_provision_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM provision_jobs WHERE id=?", (job_id,)).fetchone()
        return dict(row) if row else None

    def update_provision_job(
            self, job_id: str, *, state: str | None = None,
            step: str | None = None, error_code: str = "",
            host_key_fingerprint: str | None = None,
            enrollment_id: str | None = None) -> dict[str, Any] | None:
        """Advance the job: set state, append a step line, set the error
        code and/or the pinned/expected host-key fingerprint."""
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM provision_jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                return None
            updates: dict[str, Any] = {"updated_at": _now()}
            if state is not None and state != row["state"]:
                # Terminal is terminal (P2-1): an in-flight worker must not
                # resurrect a row an owner action already failed (e.g. a
                # re-pin invalidating jobs mid-flight).
                if row["state"] in ("done", "failed"):
                    return dict(row)
                updates["state"] = state
            if error_code:
                updates["error_code"] = error_code[:64]
            if host_key_fingerprint is not None:
                updates["host_key_fingerprint"] = host_key_fingerprint[:128]
            if enrollment_id is not None:
                updates["enrollment_id"] = enrollment_id
            if step:
                steps = _loads(row["steps"])
                steps.append(f"[{_now()}] {step[:200]}")
                updates["steps"] = json.dumps(steps[-40:])
            sets = ", ".join(f"{k}=?" for k in updates)
            db.execute(
                f"UPDATE provision_jobs SET {sets} WHERE id=?",  # noqa: S608 — fixed allow-list keys
                (*updates.values(), job_id))
            row = db.execute(
                "SELECT * FROM provision_jobs WHERE id=?", (job_id,)).fetchone()
        return dict(row)

    def count_active_provision_jobs(self) -> int:
        """Jobs still alive (the anti-spray global cap, security P2-5)."""
        with self._lock, self._conn() as db:
            return db.execute(
                "SELECT COUNT(*) AS n FROM provision_jobs "
                "WHERE state IN ('queued','connecting','installing','watching')"
            ).fetchone()["n"]

    def active_job_for_host(self, host: str, port: int) -> dict[str, Any] | None:
        """One active job per host:port (dedup, security P2-5)."""
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM provision_jobs WHERE host=? AND port=? "
                "AND state IN ('queued','connecting','installing','watching') "
                "LIMIT 1", (host, int(port))).fetchone()
        return dict(row) if row else None

    def last_provision_job_for_host(self, host: str, port: int) -> dict[str, Any] | None:
        """The most recent job for host:port (cooldown check, P2-5)."""
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM provision_jobs WHERE host=? AND port=? "
                "ORDER BY created_at DESC LIMIT 1", (host, int(port))).fetchone()
        return dict(row) if row else None

    def fail_live_provision_jobs(self, error_code: str = "provisioner.restarted",
                                 ) -> list[dict[str, Any]]:
        """Board-start housekeeping: any job still alive died with the old
        process (its in-memory token context is gone) — honest failure."""
        with self._lock, self._conn() as db:
            rows = db.execute(
                "SELECT * FROM provision_jobs "
                "WHERE state IN ('queued','connecting','installing','watching')"
            ).fetchall()
            out = []
            for row in rows:
                db.execute(
                    "UPDATE provision_jobs SET state='failed', "
                    "error_code=?, updated_at=? WHERE id=?",
                    (error_code, _now(), row["id"]))
                out.append(dict(row))
        return out

    def get_host_pin(self, host: str, port: int) -> dict[str, Any] | None:
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM provision_host_pins WHERE host=? AND port=?",
                (host, int(port))).fetchone()
        return dict(row) if row else None

    def set_host_pin(self, host: str, port: int, fingerprint: str) -> None:
        with self._lock, self._conn() as db:
            db.execute(
                "INSERT INTO provision_host_pins (host, port, fingerprint, pinned_at) "
                "VALUES (?,?,?,?) ON CONFLICT(host, port) DO UPDATE SET "
                "fingerprint=excluded.fingerprint, pinned_at=excluded.pinned_at",
                (host, int(port), fingerprint[:128], _now()))

    def fail_live_provision_jobs_for_host(self, host: str, port: int,
                                          error_code: str) -> list[dict[str, Any]]:
        """Kill every live job of one host:port (P2-1: a re-pin invalidates
        the in-flight jobs that were authenticating against the OLD pin —
        honest terminal state instead of a stale-pin race)."""
        with self._lock, self._conn() as db:
            rows = db.execute(
                "SELECT * FROM provision_jobs WHERE host=? AND port=? "
                "AND state IN ('queued','connecting','installing','watching')",
                (host, int(port))).fetchall()
            out = []
            for row in rows:
                db.execute(
                    "UPDATE provision_jobs SET state='failed', error_code=?, "
                    "updated_at=? WHERE id=?",
                    (error_code[:64], _now(), row["id"]))
                out.append(dict(row))
        return out

    def log_board_event(self, kind: str, payload: dict[str, Any]) -> None:
        """Board-level audit event with no task attached (registry and
        settings lifecycle — executor.*, default.changed)."""
        with self._lock, self._conn() as db:
            self._log(db, kind, None, payload)

    # ------------------------------------- pairing + devices (CV-7, ADR 0012)
    # Every method here is serialized by self._lock and does its state
    # transitions via CAS (UPDATE ... WHERE state=<expected>) inside the
    # write transaction, so the single-use / one-shot guarantees hold even
    # under concurrent exchanges (CWE-362, ADR §3.1-§3.2).

    @staticmethod
    def _pairing_public(row: sqlite3.Row) -> dict[str, Any]:
        """UI shape of a pairing request: verify is included (ui-token leg
        only — the API layer gates); code_hash never leaves the store."""
        return {
            "id": row["id"], "state": row["state"], "scope": row["scope"],
            "device_name": row["device_name"], "source_ip": row["source_ip"],
            "created_by": row["created_by"], "created_at": row["created_at"],
            "scanned_at": row["scanned_at"],
            "confirmed_at": row["confirmed_at"],
            "expires_at": row["expires_at"], "verify": row["verify"],
        }

    @staticmethod
    def _device_public(row: sqlite3.Row) -> dict[str, Any]:
        """UI shape of a device session: token_hash NEVER leaves the store
        (ADR §5 — the list must be safe to render on the trusted side);
        grants rides as the parsed list (the owner panel's granule
        toggles bind to it)."""
        return {
            "id": row["id"], "name": row["name"], "scope": row["scope"],
            "grants": grants_from_stored(row["grants"]),
            "state": row["state"], "created_at": row["created_at"],
            "last_seen_at": row["last_seen_at"],
            "last_seen": row["last_seen"], "expires_at": row["expires_at"],
            "hard_expires_at": row["hard_expires_at"],
            "ua": row["ua"], "ip": row["ip"],
        }

    @staticmethod
    def pairing_row_expired(row: sqlite3.Row | dict[str, Any]) -> bool:
        """Effective TTL verdict: a live-state pairing past expires_at is
        expired even before the sweep has flipped the column (the sweep
        owns the persisted transition + SSE; reads compute it)."""
        return (row["state"] in PAIRING_LIVE_STATES
                and _iso_past(row["expires_at"]))

    def create_pairing_request(
        self, *, created_by: str = "owner", scope: str = "control",
        ttl_s: float = PAIRING_TTL_S, device_name: str = "",
    ) -> tuple[dict[str, Any], str]:
        """Mint a pairing request (ADR 0012 §2.1). Returns (public row,
        code) — the plaintext code exists exactly once, right here; the
        store keeps only sha256(code). verify is 4 random digits for the
        screen check (§3.5: anti-mistake, NOT an auth factor).
        ``device_name`` is an optional owner-side label shown on the panel
        BEFORE any scan; the device's first exchange overwrites it with
        its own self-asserted name (§3.6 — that is the string the owner
        confirms against).

        Scope v1 (ADR 0012 Amendment, archcom 2026-09-23): new pairings
        default to `control` — the paired device manages the board. The
        scope must be decided at the STORE layer, not the schema: the
        DB column DEFAULT stays 'read' as the fail-safe for INSERTs that
        bypass this method. `read` stays available explicitly (QA matrix,
        least-privilege pairings)."""
        code = secrets.token_urlsafe(16)          # 128-bit urlsafe
        verify = f"{secrets.randbelow(10 ** PAIRING_VERIFY_DIGITS):0{PAIRING_VERIFY_DIGITS}d}"
        now = datetime.now(timezone.utc)
        pairing_id = "pr-" + secrets.token_hex(6)
        row = {
            "id": pairing_id,
            "code_hash": hashlib.sha256(code.encode("utf-8")).hexdigest(),
            "verify": verify, "state": "created", "scope": scope,
            "created_by": (created_by or "owner")[:120],
            "device_name": (device_name or "").strip()[:64],
            "source_ip": "",
            "created_at": now.isoformat(timespec="seconds"),
            "scanned_at": "", "confirmed_at": "",
            "expires_at": _iso_in(ttl_s, now),
        }
        with self._lock, self._conn() as db:
            db.execute(
                """INSERT INTO pairing_requests
                       (id, code_hash, verify, state, scope, created_by,
                        device_name, source_ip, created_at, scanned_at,
                        confirmed_at, expires_at)
                       VALUES (:id, :code_hash, :verify, :state, :scope,
                        :created_by, :device_name, :source_ip, :created_at,
                        :scanned_at, :confirmed_at, :expires_at)""",
                row,
            )
            self._log(db, "pairing.created", None,
                      {"pairing_id": pairing_id, "created_by": row["created_by"],
                       "scope": scope})
        return dict(row), code

    def get_pairing(self, pairing_id: str) -> dict[str, Any] | None:
        """Raw row by id (caller shapes + gates); None when unknown."""
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM pairing_requests WHERE id=?",
                (pairing_id,)).fetchone()
        return dict(row) if row is not None else None

    def lookup_pairing_by_code(self, code: str) -> dict[str, Any] | None:
        """Raw row matching a presented code (sha256 lookup), newest first.
        Deliberately returns ANY state — the exchange leg must distinguish
        404 (unknown code) from 410 (known but issued/expired/revoked).
        Hash-indexed; constant work for garbage codes (memory-DoS guard
        for the pairing-keyed rate limiter, ADR §3.4)."""
        digest = hashlib.sha256((code or "").encode("utf-8")).hexdigest()
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM pairing_requests WHERE code_hash=? "
                "ORDER BY created_at DESC LIMIT 1",
                (digest,)).fetchone()
        return dict(row) if row is not None else None

    def scan_pairing(self, pairing_id: str, *, device_name: str,
                     source_ip: str) -> tuple[dict[str, Any], bool]:
        """created → scanned, binding source_ip (first exchange only, §3.1)
        and the self-asserted device_name (kept from the FIRST exchange —
        later polls cannot rewrite the identity the owner approves).

        Returns (public row, transitioned): transitioned=True only for the
        call that won the CAS — exactly one concurrent exchange emits the
        SSE pairing.requested; losers and repeats come back False with the
        CURRENT row (the handler answers by its state: scanned → 202
        idempotent without duplicate events, ADR §4; issued/revoked → 410).
        Raises PairingNotFoundError / PairingExpiredError (404 / 410)."""
        now = _now()
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM pairing_requests WHERE id=?",
                (pairing_id,)).fetchone()
            if row is None:
                raise PairingNotFoundError(f"pairing {pairing_id} not found")
            if self.pairing_row_expired(row):
                raise PairingExpiredError("pairing TTL exceeded")
            if row["state"] != "created":
                # scanned (repeat poll), confirmed, issued, revoked — the
                # handler answers by the row it re-reads below
                return self._pairing_public(row), False
            cur = db.execute(
                """UPDATE pairing_requests
                   SET state='scanned', scanned_at=?, device_name=?,
                       source_ip=?
                   WHERE id=? AND state='created'""",
                (now, (device_name or "")[:64], source_ip, pairing_id))
            if cur.rowcount != 1:  # lost the CAS — idempotent repeat
                row = db.execute(
                    "SELECT * FROM pairing_requests WHERE id=?",
                    (pairing_id,)).fetchone()
                return self._pairing_public(row), False
            self._log(db, "pairing.scanned", None,
                      {"pairing_id": pairing_id,
                       "device_name": (device_name or "")[:64],
                       "source_ip": source_ip})
            row = db.execute(
                "SELECT * FROM pairing_requests WHERE id=?",
                (pairing_id,)).fetchone()
            return self._pairing_public(row), True

    def confirm_pairing(self, pairing_id: str, *,
                        allow: bool) -> tuple[dict[str, Any], str]:
        """Owner decision on a scanned pairing (ADR §2.4). Returns (public
        row, outcome) with outcome ∈ {'confirmed', 'denied', 'idempotent'}:
        scanned + allow → confirmed (CAS, 'confirmed'); scanned + deny →
        revoked ('denied'); already confirmed/issued/revoked → 'idempotent'
        (200, state untouched — repeat confirm never re-decides; a change
        of mind after confirm is DELETE /api/pairing/{id}); created →
        PairingStateError (409 — nothing was scanned yet); TTL → 410."""
        now = _now()
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM pairing_requests WHERE id=?",
                (pairing_id,)).fetchone()
            if row is None:
                raise PairingNotFoundError(f"pairing {pairing_id} not found")
            if self.pairing_row_expired(row):
                raise PairingExpiredError("pairing TTL exceeded")
            if row["state"] == "created":
                raise PairingStateError(
                    "pairing has not been scanned by a device yet")
            if row["state"] != "scanned":
                return self._pairing_public(row), "idempotent"
            target = "confirmed" if allow else "revoked"
            cur = db.execute(
                "UPDATE pairing_requests SET state=?, confirmed_at=? "
                "WHERE id=? AND state='scanned'",
                (target, now if allow else "", pairing_id))
            if cur.rowcount != 1:
                return self._pairing_public(row), "idempotent"
            self._log(db, "pairing.confirmed" if allow else "pairing.denied",
                      None, {"pairing_id": pairing_id})
            row = db.execute(
                "SELECT * FROM pairing_requests WHERE id=?",
                (pairing_id,)).fetchone()
            return self._pairing_public(row), (
                "confirmed" if allow else "denied")

    def cancel_pairing(self, pairing_id: str) -> tuple[dict[str, Any], bool]:
        """Owner cancel/revoke before issued (ADR §10.2): created/scanned/
        confirmed → revoked. Returns (public row, transitioned); revoked →
        idempotent False; issued → PairingStateError (409 — the device
        token exists, revoke the DEVICE instead); TTL → 410."""
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM pairing_requests WHERE id=?",
                (pairing_id,)).fetchone()
            if row is None:
                raise PairingNotFoundError(f"pairing {pairing_id} not found")
            if self.pairing_row_expired(row):
                raise PairingExpiredError("pairing TTL exceeded")
            if row["state"] == "issued":
                raise PairingStateError(
                    "pairing already issued — revoke the device session "
                    "(DELETE /api/devices/{id}) instead")
            if row["state"] == "revoked":
                return self._pairing_public(row), False
            cur = db.execute(
                "UPDATE pairing_requests SET state='revoked' "
                "WHERE id=? AND state IN ('created','scanned','confirmed')",
                (pairing_id,))
            if cur.rowcount != 1:
                return self._pairing_public(row), False
            self._log(db, "pairing.revoked", None,
                      {"pairing_id": pairing_id})
            row = db.execute(
                "SELECT * FROM pairing_requests WHERE id=?",
                (pairing_id,)).fetchone()
            return self._pairing_public(row), True

    def issue_device_session(
        self, pairing_id: str, *, ua: str = "", ip: str = "",
    ) -> tuple[dict[str, Any], str]:
        """One-shot token issuance on a confirmed pairing (ADR §2.5/§3.2):
        CAS confirmed → issued + device-session INSERT in ONE transaction.
        The CAS makes the issuance single-shot — a second exchange finds
        `issued` and gets 410 upstream; a photo of the QR never gains
        equal-poll rights. The ≤5-active quota is checked BEFORE the CAS:
        a 409 leaves the pairing confirmed (retryable after the owner
        frees a slot). Returns (public device row, mnd_-prefixed token) —
        the plaintext token exists exactly once, right here.

        The device name comes ONLY from the scan-time row: it is the
        identity the owner saw and confirmed — a device presenting a
        different name on the issuance exchange cannot rewrite it."""
        token = DEVICE_TOKEN_PREFIX + secrets.token_urlsafe(24)
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        now = datetime.now(timezone.utc)
        now_s = now.isoformat(timespec="seconds")
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM pairing_requests WHERE id=?",
                (pairing_id,)).fetchone()
            if row is None:
                raise PairingNotFoundError(f"pairing {pairing_id} not found")
            if row["state"] in ("expired",) or self.pairing_row_expired(row):
                raise PairingExpiredError("pairing TTL exceeded")
            if row["state"] != "confirmed":
                raise PairingStateError(
                    f"pairing is {row['state']}, not confirmed")
            active = db.execute(
                "SELECT COUNT(*) AS n FROM device_sessions "
                "WHERE state='active'").fetchone()["n"]
            if active >= DEVICE_MAX_ACTIVE:
                raise DeviceQuotaError(
                    f"active device sessions are capped at "
                    f"{DEVICE_MAX_ACTIVE} — revoke one (DELETE "
                    "/api/devices/{id}) and retry the exchange; "
                    "auto-eviction is not performed")
            cur = db.execute(
                "UPDATE pairing_requests SET state='issued' "
                "WHERE id=? AND state='confirmed'",
                (pairing_id,))
            if cur.rowcount != 1:
                raise PairingStateError(
                    f"pairing is no longer confirmed (lost the issuance "
                    f"race)")
            name = (row["device_name"] or "unnamed device")[:64]
            device_id = "dev-" + secrets.token_hex(6)
            while db.execute(
                    "SELECT 1 FROM device_sessions WHERE id=?",
                    (device_id,)).fetchone():
                device_id = "dev-" + secrets.token_hex(6)
            # Owner override 2026-09-23 (Amendment §A.7): ONE sliding window
            # (30 d) for every device — the 7-day control clock is retired
            # (revocation-first: the kill-switch + granular grants are the
            # compromise, not an auto-expiry). The hard 90-day cap is set
            # below. Grants: control pairings START with the full granule
            # set (the v1 semantic); read pairings start empty — the owner
            # can still grant granules to either via PUT /api/devices/{id}/
            # grants, and the boot migration backfills only the '' sentinel.
            scope = row["scope"] if row["scope"] == "control" else "read"
            grants = (normalize_device_grants(DEVICE_GRANTS) if scope == "control"
                      else DEVICE_GRANTS_EMPTY)
            device = {
                "id": device_id, "name": name, "scope": row["scope"],
                "grants": grants,
                "token_hash": token_hash, "created_at": now_s,
                "last_seen_at": now_s,
                "expires_at": _iso_in(DEVICE_SLIDING_TTL_S, now),
                "hard_expires_at": _iso_in(DEVICE_HARD_TTL_S, now),
                "state": "active", "ua": (ua or "")[:200],
                "ip": (ip or "")[:64], "last_seen": now_s,
            }
            db.execute(
                """INSERT INTO device_sessions
                       (id, name, scope, grants, token_hash, created_at,
                        last_seen_at, expires_at, hard_expires_at, state,
                        ua, ip, last_seen)
                       VALUES (:id, :name, :scope, :grants, :token_hash,
                        :created_at, :last_seen_at, :expires_at,
                        :hard_expires_at, :state, :ua, :ip, :last_seen)""",
                device)
            self._log(db, "pairing.issued", None, {
                "pairing_id": pairing_id, "device_id": device_id,
                # hash tail identifies the token version in the audit
                # trail without exposing material (executor precedent)
                "token_id": token_hash[-8:],
            })
            return self._device_public_from(device), token

    @staticmethod
    def _device_public_from(device: dict[str, Any]) -> dict[str, Any]:
        """_device_public for a just-minted dict (no Row at hand); the
        grants value is still the stored JSON string here — parse it to
        the public list shape."""
        public = {k: v for k, v in device.items() if k != "token_hash"}
        public["grants"] = grants_from_stored(public.get("grants"))
        return public

    def list_devices(self) -> list[dict[str, Any]]:
        """All device sessions, public shape (no token hashes), oldest
        first — the owner list is small and stable-ordered."""
        with self._lock, self._conn() as db:
            rows = db.execute(
                "SELECT * FROM device_sessions ORDER BY created_at, id"
            ).fetchall()
        return [self._device_public(r) for r in rows]

    def revoke_device(self, device_id: str) -> tuple[dict[str, Any], bool] | None:
        """Revoke a device session (terminal — only a new pairing restores
        access, ADR §5). Returns (public row, transitioned); already
        revoked/expired → (row, False) idempotent; None when unknown."""
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM device_sessions WHERE id=?",
                (device_id,)).fetchone()
            if row is None:
                return None
            cur = db.execute(
                "UPDATE device_sessions SET state='revoked' "
                "WHERE id=? AND state='active'",
                (device_id,))
            transitioned = cur.rowcount == 1
            if transitioned:
                self._log(db, "device.revoked", None, {
                    "device_id": device_id,
                    "token_id": row["token_hash"][-8:]})
                row = db.execute(
                    "SELECT * FROM device_sessions WHERE id=?",
                    (device_id,)).fetchone()
        return self._device_public(row), transitioned

    def set_device_grants(
            self, device_id: str, grants: list[str],
    ) -> tuple[dict[str, Any], bool] | None:
        """Owner sets the per-device granule set (ADR 0012 Amendment §A.7):
        FULL-REPLACEMENT semantics (PUT) — the sent list IS the new set,
        canonicalized (dedupe + DEVICE_GRANTS order). Takes effect on the
        LIVE session immediately: the very next request the device makes
        is answered under the new set (the guard reads the row per
        request); no re-pairing, no token re-issue.

        Returns (public row, changed) with changed=False when the sent set
        equals the stored one (idempotent repeat, no audit spam); None for
        an unknown id. Non-active sessions answer (row, False) — the caller
        turns that into 409 (granting to a dead session is a no-op, the
        owner revokes or re-pairs instead). The audit event carries both
        sets (fact only — no token material)."""
        stored = normalize_device_grants(grants)
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM device_sessions WHERE id=?",
                (device_id,)).fetchone()
            if row is None:
                return None
            if row["grants"] == stored:
                return self._device_public(row), False
            if row["state"] != "active":
                return self._device_public(row), False
            cur = db.execute(
                "UPDATE device_sessions SET grants=? WHERE id=?",
                (stored, device_id))
            if cur.rowcount != 1:  # unreachable under the lock; keep honest
                return self._device_public(row), False
            self._log(db, "device.grants", None, {
                "device_id": device_id,
                "previous": grants_from_stored(row["grants"]),
                "grants": grants_from_stored(stored)})
            row = db.execute(
                "SELECT * FROM device_sessions WHERE id=?",
                (device_id,)).fetchone()
        return self._device_public(row), True

    def validate_device_token(
            self, token: str, *, ua: str = "", ip: str = "",
    ) -> dict[str, Any] | None:
        """Device-token check (ADR §5): sha256 the presented token, index
        lookup, constant-time compare. Revoked / hard-TTL-passed /
        sliding-TTL-lapsed tokens answer None (401 upstream) and are
        lazily flipped to state='expired' when the clock says so. A valid
        active token slides expires_at forward — 30 d for every device
        (owner override 2026-09-23, Amendment §A.7: the scope-differentiated
        clock is retired, revocation is the kill-switch) — and ticks
        last_seen/ua/ip: one write per authenticated request, the
        executor presence-tick pattern. The sliding UPDATE deliberately
        never touches the scope or grants columns: scope is set at issue
        (or by the v1 data migration), grants are the owner's live set via
        set_device_grants — nothing here may rewrite either."""
        if not token.startswith(DEVICE_TOKEN_PREFIX):
            return None
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        now = datetime.now(timezone.utc)
        now_s = now.isoformat(timespec="seconds")
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM device_sessions WHERE token_hash=?",
                (digest,)).fetchone()
            if row is None or not hmac.compare_digest(
                    row["token_hash"], digest):
                return None
            if row["state"] == "revoked":
                return None
            if (_iso_past(row["hard_expires_at"], now)
                    or _iso_past(row["expires_at"], now)):
                if row["state"] == "active":
                    db.execute(
                        "UPDATE device_sessions SET state='expired' "
                        "WHERE id=? AND state='active'", (row["id"],))
                return None
            if row["state"] != "active":
                return None
            db.execute(
                """UPDATE device_sessions
                   SET last_seen_at=?, last_seen=?, expires_at=?, ua=?, ip=?
                   WHERE id=? AND state='active'""",
                (now_s, now_s, _iso_in(DEVICE_SLIDING_TTL_S, now),
                 (ua or "")[:200], (ip or "")[:64], row["id"]))
            return self._device_public(row)

    def expire_stale_pairings(self) -> list[dict[str, Any]]:
        """TTL sweep, pairing side (ADR §10.3 pairing.expired): flip live
        pairings past expires_at to expired. Returns the transitioned rows
        (caller emits SSE + notification). CAS per row — a pairing that
        moved (confirmed→issued) between scan and write is skipped."""
        now = _now()
        transitioned: list[dict[str, Any]] = []
        with self._lock, self._conn() as db:
            rows = db.execute(
                "SELECT * FROM pairing_requests WHERE state IN "
                "('created','scanned','confirmed')").fetchall()
            for row in rows:
                if not _iso_past(row["expires_at"]):
                    continue
                cur = db.execute(
                    "UPDATE pairing_requests SET state='expired' "
                    "WHERE id=? AND state IN ('created','scanned','confirmed')",
                    (row["id"],))
                if cur.rowcount == 1:
                    self._log(db, "pairing.expired", None,
                              {"pairing_id": row["id"]})
                    transitioned.append(self._pairing_public(row))
        return transitioned

    def expire_stale_devices(self) -> list[dict[str, Any]]:
        """TTL sweep, device side: active sessions whose SLIDING or HARD
        expiry passed flip to expired (the sliding clock only moves on
        activity — a lapsed session is dead, the device must re-pair).
        No SSE: the dictionary has no device.* kinds and pairing.* is
        pairing-scoped (ADR §10.3); revocation events carry device ids,
        expiry does not. Returns transitioned rows (caller logs)."""
        now = datetime.now(timezone.utc)
        transitioned: list[dict[str, Any]] = []
        with self._lock, self._conn() as db:
            rows = db.execute(
                "SELECT * FROM device_sessions WHERE state='active'"
            ).fetchall()
            for row in rows:
                if not (_iso_past(row["expires_at"], now)
                        or _iso_past(row["hard_expires_at"], now)):
                    continue
                cur = db.execute(
                    "UPDATE device_sessions SET state='expired' "
                    "WHERE id=? AND state='active'", (row["id"],))
                if cur.rowcount == 1:
                    self._log(db, "device.expired", None,
                              {"device_id": row["id"]})
                    transitioned.append(self._device_public(row))
        return transitioned

    # ------------------------------------------------ enrollment (Amd 2 §4 suppl.)
    # One-time registration tokens (mne_) for REMOTE executors. Same
    # discipline as pairing (ADR 0012): hash-only, one TTL, single-use CAS,
    # audit without material — but ONE protocol step (present the token on
    # POST /api/executors), no verify digits, no IP binding: the human gate
    # is the existing pending→approve flow, not a mid-protocol confirm.

    @staticmethod
    def _enrollment_public(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        """Public enrollment shape — token_hash NEVER leaves the store."""
        return {
            "enrollment_id": row["id"], "label": row["label"],
            "harness_hint": row["harness_hint"], "name_hint": row["name_hint"],
            "state": row["state"], "created_at": row["created_at"],
            "expires_at": row["expires_at"], "used_at": row["used_at"],
            "used_ip": row["used_ip"], "executor_id": row["executor_id"],
        }

    @staticmethod
    def enrollment_row_expired(row: sqlite3.Row | dict[str, Any]) -> bool:
        """Effective TTL verdict: a created token past expires_at is expired
        even before the sweep has flipped the column (the sweep owns the
        persisted transition + SSE; reads compute it)."""
        return (row["state"] == "created"
                and _iso_past(row["expires_at"]))

    def enrollment_lifecycle_status(
            self, row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        """Token-side lifecycle for the UXE-2 contract (07a §4): the
        token's own state, refined by a live provisioning job when one is
        driving it. ``provisioning`` (07a «Ставится») comes from the
        provision_jobs row whose lifecycle is exactly the install leg:
        queued/connecting/installing = in flight, watching = the install
        FINISHED and the job is only waiting for the agent's first
        report — an honest bridge into awaiting-first-report. A job that
        died (failed/done without a used token) is surfaced as its
        terminal token state, never faked as in-flight.

        Computed on read; no new columns."""
        state = row["state"]
        since = row["created_at"]
        reason = state
        next_action = ""
        job = self._live_provision_job_for_enrollment_db(
            row["id"] if "id" in row.keys() else row["enrollment_id"])
        if job is not None and job["state"] in (
                "queued", "connecting", "installing"):
            state, since = "provisioning", job["created_at"]
            reason = f"provision job {job['id']} {job['state']}"
            next_action = ("the agent install usually takes a couple of "
                           "minutes — watch the job progress")
        elif job is not None and job["state"] == "watching":
            state, since = "awaiting-first-report", job["updated_at"]
            reason = "install done — waiting for the agent's first report"
            next_action = ("the agent usually reports within minutes — check "
                           "the service and host connectivity if it stays quiet")
        elif state == "created":
            next_action = "run the bootstrap command on the host before the TTL expires"
        elif state == "used":
            since = row["used_at"] or row["created_at"]
            next_action = ("the token registered an executor — follow it "
                           "through the executor registry")
        elif state == "expired":
            next_action = "mint a fresh token if the host is still to be enrolled"
        elif state == "revoked":
            next_action = "mint a fresh token if the host is still to be enrolled"
        return {"state": state, "since": since, "reason": reason,
                "next_action": next_action}

    def _live_provision_job_for_enrollment_db(
            self, enrollment_id: str) -> dict[str, Any] | None:
        """The newest provision job driving one enrollment (any state —
        the caller decides which states mean what). Under the store lock,
        same discipline as the other enrollment reads."""
        with self._lock, self._conn() as db:
            r = db.execute(
                "SELECT * FROM provision_jobs WHERE enrollment_id=? "
                "ORDER BY created_at DESC, id DESC LIMIT 1",
                (enrollment_id,)).fetchone()
        return dict(r) if r is not None else None

    def create_enrollment(self, *, label: str = "", harness_hint: str = "",
                          name_hint: str = "", created_by: str = "owner",
                          ttl_s: float = ENROLLMENT_TTL_S,
                          ) -> tuple[dict[str, Any], str]:
        """Mint a one-time enrollment token (ui leg). Returns (public row,
        token) — the plaintext ``mne_…`` exists exactly once, right here;
        the store keeps only sha256(token). The live-token quota is checked
        under the store lock (HTTP 409 upstream via EnrollmentQuotaError —
        no auto-revoke, the owner chooses). ``harness_hint`` is validated
        against the closed allowlist when non-empty: the UI renders it in
        the bootstrap command, a typo'd hint would mislead the VPS leg."""
        if label:
            label = label.strip()[:64]
        if name_hint:
            name_hint = name_hint.strip()[:120]
        harness_hint = (harness_hint or "").strip()[:60]
        if harness_hint:
            # Wave 3C: the hint gate reads the LIVE harness dictionary (the
            # hint feeds the bootstrap command — a bogus hint would mislead
            # the remote leg).
            known = self.harness_names()
            if harness_hint not in known:
                raise ValueError(
                    f"unknown harness: {harness_hint}; "
                    f"known: {sorted(known)}")
        token = ENROLLMENT_TOKEN_PREFIX + secrets.token_urlsafe(24)
        now = datetime.now(timezone.utc)
        enrollment_id = "enr-" + secrets.token_hex(6)
        row = {
            "id": enrollment_id,
            "token_hash": hashlib.sha256(token.encode("utf-8")).hexdigest(),
            "label": label, "harness_hint": harness_hint,
            "name_hint": name_hint, "state": "created",
            "created_by": (created_by or "owner")[:120],
            "created_at": now.isoformat(timespec="seconds"),
            "expires_at": _iso_in(ttl_s, now),
            "used_at": "", "used_ip": "", "executor_id": "",
        }
        with self._lock, self._conn() as db:
            live = db.execute(
                "SELECT COUNT(*) AS n FROM enrollment_tokens "
                "WHERE state='created'").fetchone()["n"]
            if live >= ENROLLMENT_MAX_LIVE:
                raise EnrollmentQuotaError(
                    f"live enrollment tokens are capped at {ENROLLMENT_MAX_LIVE} "
                    "— revoke one or wait for TTL before creating more")
            db.execute(
                """INSERT INTO enrollment_tokens
                       (id, token_hash, label, harness_hint, name_hint,
                        state, created_by, created_at, expires_at,
                        used_at, used_ip, executor_id)
                       VALUES (:id, :token_hash, :label, :harness_hint,
                        :name_hint, :state, :created_by, :created_at,
                        :expires_at, :used_at, :used_ip, :executor_id)""",
                row,
            )
            self._log(db, "enrollment.created", None, {
                "enrollment_id": enrollment_id,
                "token_id": row["token_hash"][-8:],
                "label": label, "harness_hint": harness_hint,
                "expires_at": row["expires_at"],
            })
        return self._enrollment_public(row), token

    def list_enrollments(self) -> list[dict[str, Any]]:
        """All enrollment tokens, newest first (ui leg — token list panel
        shows live ones plus recent terminal history). No hash, no token."""
        with self._lock, self._conn() as db:
            rows = db.execute(
                "SELECT * FROM enrollment_tokens "
                "ORDER BY created_at DESC, id DESC").fetchall()
        return [self._enrollment_public(r) for r in rows]

    def get_enrollment(self, enrollment_id: str) -> dict[str, Any] | None:
        """Raw public row by id; None when unknown."""
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM enrollment_tokens WHERE id=?",
                (enrollment_id,)).fetchone()
        return self._enrollment_public(row) if row is not None else None

    def revoke_enrollment(self, enrollment_id: str,
                          ) -> tuple[dict[str, Any], bool]:
        """Revoke a LIVE (created) token (ui leg). Returns (public row,
        transitioned): created → revoked (transitioned=True, caller emits
        SSE); already revoked → (row, False) idempotent (pairing-cancel
        pattern); used → EnrollmentStateError — the executor EXISTS, kill
        it via the executor registry (DELETE /api/executors/{id}), burning
        this row would orphan the audit link; expired → EnrollmentStateError
        (the TTL already did the job)."""
        now = _now()
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM enrollment_tokens WHERE id=?",
                (enrollment_id,)).fetchone()
            if row is None:
                raise EnrollmentNotFoundError(
                    f"enrollment {enrollment_id} not found")
            if row["state"] == "created":
                cur = db.execute(
                    "UPDATE enrollment_tokens SET state='revoked' "
                    "WHERE id=? AND state='created'", (enrollment_id,))
                if cur.rowcount != 1:  # pragma: no cover — store lock is exclusive
                    raise EnrollmentStateError(
                        "enrollment token moved concurrently; re-read it")
                self._log(db, "enrollment.revoked", None, {
                    "enrollment_id": enrollment_id,
                    "token_id": row["token_hash"][-8:],
                })
                row = db.execute(
                    "SELECT * FROM enrollment_tokens WHERE id=?",
                    (enrollment_id,)).fetchone()
                return self._enrollment_public(row), True
            if row["state"] == "revoked":
                return self._enrollment_public(row), False
            raise EnrollmentStateError(
                f"enrollment token is {row['state']} — nothing to revoke")

    def lookup_enrollment_by_token(self, token: str) -> dict[str, Any] | None:
        """Raw row matching a presented ``mne_`` token (sha256 lookup),
        newest first. Deliberately returns ANY state — the registration
        guard must distinguish 401 (unknown) from 410 (known but dead).
        Hash-indexed; constant work for garbage tokens."""
        digest = hashlib.sha256((token or "").encode("utf-8")).hexdigest()
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM enrollment_tokens WHERE token_hash=? "
                "ORDER BY created_at DESC LIMIT 1", (digest,)).fetchone()
        return dict(row) if row is not None else None

    def expire_stale_enrollments(self) -> list[dict[str, Any]]:
        """TTL sweep, enrollment side: flip created tokens past expires_at
        to expired (rides the pairing sweeper cycle). Returns the
        transitioned rows (caller emits SSE); CAS per row."""
        transitioned: list[dict[str, Any]] = []
        with self._lock, self._conn() as db:
            rows = db.execute(
                "SELECT * FROM enrollment_tokens WHERE state='created'"
            ).fetchall()
            for row in rows:
                if not _iso_past(row["expires_at"]):
                    continue
                cur = db.execute(
                    "UPDATE enrollment_tokens SET state='expired' "
                    "WHERE id=? AND state='created'", (row["id"],))
                if cur.rowcount == 1:
                    self._log(db, "enrollment.expired", None, {
                        "enrollment_id": row["id"],
                        "token_id": row["token_hash"][-8:],
                    })
                    transitioned.append(self._enrollment_public(row))
        return transitioned

    # ------------------------------------------------ automation (SCHED-1 S1)
    # ADR 0013 §2: rule CRUD + journal + manual run-now. NO engine, NO
    # loops, NO ECA in S1 — everything here is contracts the S2 engine
    # will execute behind the T2 gate. DELETE is soft-disable retention:
    # the row is never destroyed (journal cross-reference + audit), the
    # rule stays listed with enabled=false.

    @staticmethod
    def _rule_name(raw: Any) -> str:
        name = (raw or "").strip()[:_RULE_MAX_NAME] if isinstance(raw, str) else ""
        if not name:
            raise AutomationValidationError("rule name is empty")
        return name

    def _rule_exists(self, db: sqlite3.Connection, table: str,
                     name: str, exclude_id: int | None = None) -> bool:
        q = f"SELECT 1 FROM {table} WHERE name=?"  # noqa: S608 — fixed table name
        params: list[Any] = [name]
        if exclude_id is not None:
            q += " AND id<>?"
            params.append(exclude_id)
        return db.execute(q, params).fetchone() is not None

    @staticmethod
    def _schedule_public(row: Any) -> dict[str, Any]:
        out = dict(row)
        out["enabled"] = bool(out["enabled"])
        return out

    @staticmethod
    def _hook_public(row: Any) -> dict[str, Any]:
        out = dict(row)
        out["enabled"] = bool(out["enabled"])
        out["condition"] = _loads(out.get("condition") or "[]")
        out["source_allowlist"] = _loads(out.get("source_allowlist") or "[]")
        try:
            out["action_payload"] = json.loads(out.get("action_payload") or "{}")
        except (TypeError, ValueError):
            out["action_payload"] = {}
        return out

    @staticmethod
    def _launch_public(row: Any) -> dict[str, Any]:
        return dict(row)

    def _validate_schedule_fields(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Shared create/patch field validation → column dict. Values are
        validated independently; the trigger pair is checked together when
        both sides are known (see _validate_schedule_trigger)."""
        fields: dict[str, Any] = {}
        if "name" in payload:
            fields["name"] = self._rule_name(payload["name"])
        if "target_kind" in payload:
            if payload["target_kind"] != "task":
                raise AutomationValidationError(
                    f"target_kind {payload['target_kind']!r} is not supported "
                    "in v1 (only 'task' — recurring run on one task; ADR "
                    "0013 §6.1)")
        if "task_id" in payload:
            task_id = payload["task_id"]
            if (not isinstance(task_id, str)
                    or not task_id.strip() or len(task_id) > 100):
                raise AutomationValidationError(
                    "task_id must be a non-empty string (<=100 chars)")
            # Existence is deliberately NOT checked: assignability belongs
            # to fire time (TOCTOU, SCHED-1 Н2), not to rule save time.
            fields["task_id"] = task_id.strip()
        if "specialist" in payload:
            specialist = payload["specialist"]
            if (not isinstance(specialist, str) or not specialist.strip()
                    or len(specialist) > 120):
                raise AutomationValidationError(
                    "specialist must be a non-empty string (<=120 chars)")
            fields["specialist"] = specialist.strip()
        if "harness" in payload:
            known = self.harness_names()
            if payload["harness"] not in known:
                raise AutomationValidationError(
                    f"unknown harness: {payload['harness']!r}; known: "
                    f"{sorted(known)}")
            fields["harness"] = payload["harness"]
        if "executor_id" in payload:
            executor_id = payload["executor_id"]
            if not isinstance(executor_id, str) or len(executor_id) > 120:
                raise AutomationValidationError(
                    "executor_id must be a string (<=120 chars)")
            # designation without validation (Ф1 contract — ARCH-9 pins are
            # enforced at claim, never here)
            fields["executor_id"] = executor_id.strip()
        if "trigger_kind" in payload:
            if payload["trigger_kind"] not in SCHEDULE_TRIGGER_KINDS:
                raise AutomationValidationError(
                    f"unknown trigger_kind: {payload['trigger_kind']!r}; "
                    f"allowed: {sorted(SCHEDULE_TRIGGER_KINDS)}")
            fields["trigger_kind"] = payload["trigger_kind"]
        if "trigger_value" in payload:
            fields["trigger_value"] = payload["trigger_value"]
        if "window_from" in payload or "window_to" in payload:
            wf, wt = _validate_window(payload.get("window_from"),
                                      payload.get("window_to"))
            fields["window_from"], fields["window_to"] = wf, wt
        if "max_runs_per_day" in payload:
            v = payload["max_runs_per_day"]
            if not isinstance(v, int) or isinstance(v, bool) or not 1 <= v <= 1000:
                raise AutomationValidationError(
                    "max_runs_per_day must be an int in 1..1000")
            fields["max_runs_per_day"] = v
        if "cooldown_s" in payload:
            v = payload["cooldown_s"]
            if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= 86400:
                raise AutomationValidationError(
                    "cooldown_s must be an int in 0..86400")
            fields["cooldown_s"] = v
        if "enabled" in payload:
            if not isinstance(payload["enabled"], bool):
                raise AutomationValidationError("enabled must be a boolean")
            fields["enabled"] = 1 if payload["enabled"] else 0
        return fields

    @staticmethod
    def _validate_schedule_trigger(trigger_kind: str, trigger_value: Any) -> None:
        """The trigger pair, checked together (kind tells how to read the
        value). Interval >= 60 s per ADR 0013 §2."""
        if not isinstance(trigger_value, str) or not trigger_value.strip():
            raise AutomationValidationError("trigger_value must be a string")
        trigger_value = trigger_value.strip()
        if trigger_kind == "interval":
            seconds = parse_iso8601_duration(trigger_value)
            if seconds < SCHEDULE_MIN_INTERVAL_S:
                raise AutomationValidationError(
                    f"interval must be >= {int(SCHEDULE_MIN_INTERVAL_S)}s, "
                    f"got {trigger_value!r}")
            if seconds > SCHEDULE_MAX_INTERVAL_S:
                raise AutomationValidationError(
                    f"interval must be <= {int(SCHEDULE_MAX_INTERVAL_S)}s, "
                    f"got {trigger_value!r}")
        else:  # time-of-day (kind validated upstream)
            _validate_hhmm(trigger_value, "trigger_value")

    def create_schedule(self, payload: dict[str, Any],
                        actor: str = "owner") -> dict[str, Any]:
        """Create a schedule rule (S1, ADR 0013 §2). Creation is DISABLED
        (``enabled DEFAULT 0``) — a client ``enabled`` flag is ignored:
        enablement is a separate audited PATCH (rule.toggled).
        ``next_run_at`` is computed here from now and on every later PATCH
        — never accepted from a client (schedule-clock family is
        server-owned)."""
        name = self._rule_name(payload.get("name"))
        rest = {k: v for k, v in payload.items() if k != "name"}
        # The harness default applies BEFORE validation: the effective
        # value must pass the live-dictionary gate like any provided one
        # (wave 3C review — a defaulted 'zcode' must not bypass the gate;
        # with the seed deleted the omission is an honest 422).
        rest.setdefault("harness", "zcode")
        fields = self._validate_schedule_fields(rest)
        # target_kind was validated against the v1 dictionary ('task' only)
        # inside _validate_schedule_fields; executor pin default:
        fields.setdefault("executor_id", "")
        fields.setdefault("max_runs_per_day", SCHEDULE_DEFAULT_MAX_RUNS_PER_DAY)
        fields.setdefault("cooldown_s", SCHEDULE_DEFAULT_COOLDOWN_S)
        for req in ("task_id", "specialist", "trigger_kind", "trigger_value"):
            if req not in fields:
                raise AutomationValidationError(f"{req} is required")
        self._validate_schedule_trigger(fields["trigger_kind"],
                                        fields["trigger_value"])
        now = _now()
        next_run_at = _compute_next_run(fields["trigger_kind"],
                                        fields["trigger_value"])
        with self._lock, self._conn() as db:
            if self._rule_exists(db, "schedules", name):
                raise AutomationValidationError(
                    f"schedule name '{name}' already exists")
            cur = db.execute(
                """INSERT INTO schedules
                       (name, enabled, target_kind, task_id, specialist,
                        harness, executor_id, trigger_kind, trigger_value,
                        window_from, window_to, max_runs_per_day, cooldown_s,
                        next_run_at, last_run_at, created_by, created_at,
                        updated_at)
                       VALUES (?,0,?,?,?,?,?,?,?,?,?,?,?,?,NULL,?,?,?)""",
                (name, "task", fields["task_id"],
                 fields["specialist"], fields["harness"],
                 fields["executor_id"], fields["trigger_kind"],
                 fields["trigger_value"], fields["window_from"],
                 fields["window_to"], fields["max_runs_per_day"],
                 fields["cooldown_s"], next_run_at,
                 actor[:120], now, now),
            )
            rule_id = int(cur.lastrowid)
            self._log(db, "rule.created", None, {
                "rule_id": rule_id, "rule_kind": "schedule", "name": name,
                "actor": actor[:120]})
            row = db.execute("SELECT * FROM schedules WHERE id=?",
                             (rule_id,)).fetchone()
        return self._schedule_public(row)

    def update_schedule(self, rule_id: int, patch: dict[str, Any],
                        actor: str = "owner") -> tuple[dict[str, Any], dict[str, list[Any]]]:
        """PATCH a schedule (ui-token route). Allow-listed fields only;
        ``next_run_at``/``last_run_at``/audit columns are never patchable.
        Every effective PATCH recomputes ``next_run_at`` from now (ADR
        0013 §2). Returns (row, changes) with changes field → [old, new];
        empty changes = idempotent no-op (no audit, no recompute)."""
        allowed = {"name", "target_kind", "task_id", "specialist", "harness",
                   "executor_id", "trigger_kind", "trigger_value",
                   "window_from", "window_to", "max_runs_per_day",
                   "cooldown_s", "enabled"}
        fields = self._validate_schedule_fields(
            {k: v for k, v in patch.items() if k in allowed})
        with self._lock, self._conn() as db:
            row = db.execute("SELECT * FROM schedules WHERE id=?",
                             (rule_id,)).fetchone()
            if row is None:
                raise RuleNotFoundError(f"schedule {rule_id} not found")
            old = self._schedule_public(row)
            if "name" in fields and fields["name"] != old["name"]:
                if self._rule_exists(db, "schedules", fields["name"],
                                     exclude_id=rule_id):
                    raise AutomationValidationError(
                        f"schedule name '{fields['name']}' already exists")
            updates = {k: v for k, v in fields.items() if v != old.get(k)}
            if not updates:
                return old, {}
            # effective trigger pair (patched or existing) for validation
            # and the next_run_at recompute
            eff_kind = updates.get("trigger_kind", old["trigger_kind"])
            eff_value = updates.get("trigger_value", old["trigger_value"])
            self._validate_schedule_trigger(eff_kind, eff_value)
            eff_window = _validate_window(
                updates.get("window_from", old["window_from"]),
                updates.get("window_to", old["window_to"]))
            updates["window_from"], updates["window_to"] = eff_window
            updates["next_run_at"] = _compute_next_run(eff_kind, eff_value)
            updates["updated_at"] = _now()
            sets = ", ".join(f"{k}=?" for k in updates)
            db.execute(
                f"UPDATE schedules SET {sets} WHERE id=?",  # noqa: S608 — keys from a fixed allow-list
                (*updates.values(), rule_id),
            )
            changes: dict[str, list[Any]] = {}
            for k, v in updates.items():
                if k in ("next_run_at", "updated_at", "window_from",
                         "window_to"):
                    changes[k] = [old.get(k), v]
                elif k == "enabled":
                    changes[k] = [bool(old[k]), bool(v)]
                else:
                    changes[k] = [old.get(k), v]
            # audit kind: a pure enable/disable flip is rule.toggled;
            # anything else (incl. mixed patches) is rule.updated
            kind = ("rule.toggled" if set(patch) == {"enabled"}
                    else "rule.updated")
            self._log(db, kind, None, {
                "rule_id": rule_id, "rule_kind": "schedule",
                "name": updates.get("name", old["name"]),
                "actor": actor[:120], "changes": changes})
            fresh = db.execute("SELECT * FROM schedules WHERE id=?",
                               (rule_id,)).fetchone()
        return self._schedule_public(fresh), changes

    def delete_schedule(self, rule_id: int,
                        actor: str = "owner") -> dict[str, Any]:
        """DELETE = soft-disable retention (ADR 0013 §2): the row is NEVER
        destroyed — the launch journal and the audit trail keep their
        cross-reference. The rule stays listed with enabled=false; the
        UNIQUE(name) constraint keeps holding (rename or re-enable via
        PATCH). Audited as rule.deleted."""
        with self._lock, self._conn() as db:
            row = db.execute("SELECT * FROM schedules WHERE id=?",
                             (rule_id,)).fetchone()
            if row is None:
                raise RuleNotFoundError(f"schedule {rule_id} not found")
            old = self._schedule_public(row)
            db.execute(
                "UPDATE schedules SET enabled=0, updated_at=? WHERE id=?",
                (_now(), rule_id),
            )
            self._log(db, "rule.deleted", None, {
                "rule_id": rule_id, "rule_kind": "schedule",
                "name": old["name"], "actor": actor[:120],
                "changes": {"enabled": [old["enabled"], False]}})
            fresh = db.execute("SELECT * FROM schedules WHERE id=?",
                               (rule_id,)).fetchone()
        return self._schedule_public(fresh)

    def get_schedule(self, rule_id: int) -> dict[str, Any] | None:
        with self._lock, self._conn() as db:
            row = db.execute("SELECT * FROM schedules WHERE id=?",
                             (rule_id,)).fetchone()
        return self._schedule_public(row) if row else None

    def list_schedules(self) -> list[dict[str, Any]]:
        with self._lock, self._conn() as db:
            rows = db.execute(
                "SELECT * FROM schedules ORDER BY name").fetchall()
        return [self._schedule_public(r) for r in rows]

    # ------------------------------------------------------- hooks CRUD

    def _validate_hook_fields(self, payload: dict[str, Any]) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        if "name" in payload:
            fields["name"] = self._rule_name(payload["name"])
        if "on" in payload:
            if payload["on"] not in HOOK_EVENT_WHITELIST:
                raise AutomationValidationError(
                    f"unknown hook event: {payload['on']!r}; allowed: "
                    f"{sorted(HOOK_EVENT_WHITELIST)}")
            fields["on"] = payload["on"]
        if "condition" in payload:
            fields["condition"] = validate_condition(
                payload["condition"], self.harness_names())
        if "action" in payload:
            if payload["action"] not in HOOK_ACTIONS:
                raise AutomationValidationError(
                    f"unknown action: {payload['action']!r}; allowed: "
                    f"{sorted(HOOK_ACTIONS)}")
            fields["action"] = payload["action"]
        # SCHED-1 §5: executor.offline is notify-only — a create_assignment
        # hook on it is rejected at CRUD time so S2 never inherits an
        # unenforced intention.
        if payload.get("on") == "executor.offline" and \
                payload.get("action") == "create_assignment":
            raise AutomationValidationError(
                "executor.offline is notify-only (SCHED-1 §5): "
                "create_assignment hooks on it are not allowed")
        if "source_allowlist" in payload:
            action = payload.get("action")
            if action is None:
                # validated against the STORED action when the patch does
                # not carry one — the route resolves this before the call
                raise AutomationValidationError(
                    "source_allowlist requires the action context")
            fields["source_allowlist"] = validate_source_allowlist(
                payload["source_allowlist"], action)
        if "action_payload" in payload:
            ap = payload["action_payload"]
            if ap is None:
                ap = {}
            if not isinstance(ap, dict):
                raise AutomationValidationError(
                    "action_payload must be a JSON object")
            packed = json.dumps(ap, ensure_ascii=False)
            if len(packed) > _RULE_MAX_PAYLOAD_JSON:
                raise AutomationValidationError(
                    f"action_payload too large (>{_RULE_MAX_PAYLOAD_JSON} chars)")
            fields["action_payload"] = packed
        if "cooldown_s" in payload:
            v = payload["cooldown_s"]
            if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= 86400:
                raise AutomationValidationError(
                    "cooldown_s must be an int in 0..86400")
            fields["cooldown_s"] = v
        if "budget" in payload:
            v = payload["budget"]
            if not isinstance(v, int) or isinstance(v, bool) or not 1 <= v <= 1000:
                raise AutomationValidationError(
                    "budget must be an int in 1..1000")
            fields["budget"] = v
        if "enabled" in payload:
            if not isinstance(payload["enabled"], bool):
                raise AutomationValidationError("enabled must be a boolean")
            fields["enabled"] = 1 if payload["enabled"] else 0
        return fields

    def create_hook(self, payload: dict[str, Any],
                    actor: str = "owner") -> dict[str, Any]:
        """Create a hook rule (S1). ``on`` is validated against the server
        constant HOOK_EVENT_WHITELIST; condition against the closed field/
        op allowlist; source_allowlist defaults by action (notify → every
        origin except automation; create_assignment → ui/server only —
        machine is an explicit owner opt-in, audited old→new on PATCH)."""
        name = self._rule_name(payload.get("name"))
        payload = dict(payload)
        # resolve the action default BEFORE field validation so an explicit
        # source_allowlist validates against the effective action (notify
        # unless stated otherwise)
        payload.setdefault("action", "notify")
        fields = self._validate_hook_fields(
            {k: v for k, v in payload.items() if k != "name"})
        for req in ("on",):
            if req not in fields:
                raise AutomationValidationError(f"{req} is required")
        action = fields["action"]
        # source default resolves against the FINAL action
        if "source_allowlist" not in fields:
            fields["source_allowlist"] = validate_source_allowlist(None, action)
        fields.setdefault("condition", [])
        fields.setdefault("action_payload", json.dumps({}))
        fields.setdefault("cooldown_s", SCHEDULE_DEFAULT_COOLDOWN_S)
        fields.setdefault("budget", SCHEDULE_DEFAULT_MAX_RUNS_PER_DAY)
        now = _now()
        with self._lock, self._conn() as db:
            if self._rule_exists(db, "hooks", name):
                raise AutomationValidationError(
                    f"hook name '{name}' already exists")
            cur = db.execute(
                """INSERT INTO hooks
                       (name, enabled, "on", condition, source_allowlist,
                        action, action_payload, cooldown_s, budget,
                        created_by, created_at, updated_at)
                       VALUES (?,0,?,?,?,?,?,?,?,?,?,?)""",
                (name, fields["on"], json.dumps(fields["condition"]),
                 json.dumps(fields["source_allowlist"]), action,
                 fields["action_payload"], fields["cooldown_s"],
                 fields["budget"], actor[:120], now, now),
            )
            rule_id = int(cur.lastrowid)
            self._log(db, "rule.created", None, {
                "rule_id": rule_id, "rule_kind": "hook", "name": name,
                "actor": actor[:120]})
            row = db.execute("SELECT * FROM hooks WHERE id=?",
                             (rule_id,)).fetchone()
        return self._hook_public(row)

    def update_hook(self, rule_id: int, patch: dict[str, Any],
                    actor: str = "owner") -> tuple[dict[str, Any], dict[str, list[Any]]]:
        """PATCH a hook. Action-dependent default re-resolution: when
        ``action`` changes and the SAME patch does not carry an explicit
        ``source_allowlist``, the stored list resets to the new action's
        default — silently keeping a machine-origin list under
        create_assignment would be a security regression (А-1)."""
        allowed = {"name", "on", "condition", "source_allowlist", "action",
                   "action_payload", "cooldown_s", "budget", "enabled"}
        provided = {k: v for k, v in patch.items() if k in allowed}
        with self._lock, self._conn() as db:
            row = db.execute("SELECT * FROM hooks WHERE id=?",
                             (rule_id,)).fetchone()
            if row is None:
                raise RuleNotFoundError(f"hook {rule_id} not found")
            old = self._hook_public(row)
            # resolve the action context for source_allowlist validation
            eff_action = provided.get("action", old["action"])
            if "source_allowlist" in provided and "action" not in provided:
                provided_with_action = dict(provided)
                provided_with_action["action"] = eff_action
            else:
                provided_with_action = provided
            fields = self._validate_hook_fields(provided_with_action)
            if ("action" in fields and fields["action"] != old["action"]
                    and "source_allowlist" not in fields):
                fields["source_allowlist"] = validate_source_allowlist(
                    None, fields["action"])
            # compare against the RAW row (JSON columns are packed strings
            # there; old is the parsed public shape) — an idempotent PATCH
            # must not produce a spurious audit event
            updates: dict[str, Any] = {}
            for k, v in fields.items():
                if k in ("condition", "source_allowlist"):
                    continue
                if v != row[k]:
                    updates[k] = v
            if "condition" in fields and fields["condition"] != old["condition"]:
                updates["condition"] = json.dumps(fields["condition"])
            if ("source_allowlist" in fields
                    and fields["source_allowlist"] != old["source_allowlist"]):
                updates["source_allowlist"] = json.dumps(
                    fields["source_allowlist"])
            if not updates:
                return old, {}
            updates["updated_at"] = _now()
            sets = ", ".join(f"{k}=?" for k in updates)
            db.execute(
                f'UPDATE hooks SET {sets} WHERE id=?',  # noqa: S608 — keys from a fixed allow-list
                (*updates.values(), rule_id),
            )
            changes: dict[str, list[Any]] = {}
            for k, v in updates.items():
                if k in ("condition", "source_allowlist"):
                    old_v = old[k]
                    new_v = _loads(v)
                elif k == "enabled":
                    old_v, new_v = bool(old[k]), bool(v)
                elif k == "action_payload":
                    old_v, new_v = old[k], json.loads(v)
                else:
                    old_v, new_v = old.get(k), v
                if k != "updated_at":
                    changes[k] = [old_v, new_v]
            kind = ("rule.toggled" if set(patch) == {"enabled"}
                    else "rule.updated")
            self._log(db, kind, None, {
                "rule_id": rule_id, "rule_kind": "hook",
                "name": updates.get("name", old["name"]),
                "actor": actor[:120], "changes": changes})
            fresh = db.execute("SELECT * FROM hooks WHERE id=?",
                               (rule_id,)).fetchone()
        return self._hook_public(fresh), changes

    def delete_hook(self, rule_id: int, actor: str = "owner") -> dict[str, Any]:
        """DELETE = soft-disable retention (same semantics as schedules)."""
        with self._lock, self._conn() as db:
            row = db.execute("SELECT * FROM hooks WHERE id=?",
                             (rule_id,)).fetchone()
            if row is None:
                raise RuleNotFoundError(f"hook {rule_id} not found")
            old = self._hook_public(row)
            db.execute("UPDATE hooks SET enabled=0, updated_at=? WHERE id=?",
                       (_now(), rule_id))
            self._log(db, "rule.deleted", None, {
                "rule_id": rule_id, "rule_kind": "hook", "name": old["name"],
                "actor": actor[:120],
                "changes": {"enabled": [old["enabled"], False]}})
            fresh = db.execute("SELECT * FROM hooks WHERE id=?",
                               (rule_id,)).fetchone()
        return self._hook_public(fresh)

    def get_hook(self, rule_id: int) -> dict[str, Any] | None:
        with self._lock, self._conn() as db:
            row = db.execute("SELECT * FROM hooks WHERE id=?",
                             (rule_id,)).fetchone()
        return self._hook_public(row) if row else None

    def list_hooks(self) -> list[dict[str, Any]]:
        with self._lock, self._conn() as db:
            rows = db.execute("SELECT * FROM hooks ORDER BY name").fetchall()
        return [self._hook_public(r) for r in rows]

    # -------------------------------------------------- manual run-now (S1)
    def run_schedule_now(self, schedule_id: int) -> dict[str, Any]:
        """«Запустить сейчас» — the manual, NON-automated trigger (ADR 0013
        §2: not T2; the owner's hand, not the engine).

        Journal-first, ONE transaction (the S2 fire_schedule pattern,
        prefigured): insert the launches row (run_at = click time, bumped
        +1 s on a same-second UNIQUE collision — bounded walk), then create
        the assignment through the SAME private code path as
        create_assignment with created_by='owner' (a manual run is a
        ui-token action, NOT automation — ADR 0013 §2). On a create gate
        failure the row flips to skipped(reason) IN THE SAME TRANSACTION
        and the original error re-raises after commit (honest 404/422/409
        upstream). Budgets/kill-switch do NOT apply (manual); the
        schedule-clock columns (next_run_at/last_run_at) are deliberately
        untouched — they belong to the S2 tick family (§7).

        Returns {launch_id, run_at, rule_name, assignment}.
        """
        failed: AssignmentError | None = None
        result: dict[str, Any] = {}
        with self._lock, self._conn() as db:
            row = db.execute("SELECT * FROM schedules WHERE id=?",
                             (schedule_id,)).fetchone()
            if row is None:
                raise RuleNotFoundError(f"schedule {schedule_id} not found")
            now = _now()
            # run_at = click time; same-second clicks on the same rule walk
            # forward 1 s at a time (max 10) — sharing the S2 occurrence
            # key instead of a divergent manual key keeps ONE idempotency
            # family for schedules.
            run_at = now
            launch_id: int | None = None
            for _ in range(10):
                try:
                    cur = db.execute(
                        """INSERT INTO launches
                               (rule_id, rule_kind, rule_name, run_at, event_id,
                                "trigger", origin, decision, reason,
                                assignment_id, attempted_at)
                               VALUES (?, 'schedule', ?, ?, NULL, 'manual',
                                       'ui', 'launched', '', NULL, ?)""",
                        (schedule_id, row["name"], run_at, now),
                    )
                    launch_id = int(cur.lastrowid)
                    break
                except sqlite3.IntegrityError:
                    run_at = _bump_iso_second(run_at)
            if launch_id is None:  # pragma: no cover — 10 same-second clicks
                raise AutomationValidationError(
                    "manual run journal collision unresolvable "
                    "(10 clicks within one second on the same rule)")
            try:
                assignment = self._create_assignment(
                    db, row["task_id"], row["specialist"], row["harness"],
                    created_by="owner", executor_id=row["executor_id"])
            except AssignmentError as exc:
                db.execute(
                    "UPDATE launches SET decision='skipped', reason=? "
                    "WHERE id=?", (str(exc)[:200], launch_id))
                failed = exc
            else:
                db.execute("UPDATE launches SET assignment_id=? WHERE id=?",
                           (assignment["id"], launch_id))
                result = {"launch_id": launch_id, "run_at": run_at,
                          "rule_name": row["name"], "assignment": assignment}
        if failed is not None:
            raise failed
        return result

    # --------------------------------------------------- launches journal
    def automation_launches(self, rule_id: int | None = None,
                            kind: str | None = None,
                            decision: str | None = None,
                            limit: int = 50, offset: int = 0,
                            ) -> tuple[list[dict[str, Any]], int]:
        """Journal page: attempted_at DESC with the id tiebreak (uniform
        pagination canon, ADR 0011 §11). Returns (rows, total_matching)."""
        where: list[str] = []
        params: list[Any] = []
        if rule_id is not None:
            where.append("rule_id=?")
            params.append(rule_id)
        if kind is not None:
            where.append("rule_kind=?")
            params.append(kind)
        if decision is not None:
            where.append("decision=?")
            params.append(decision)
        cond = f" WHERE {' AND '.join(where)}" if where else ""
        with self._lock, self._conn() as db:
            total = db.execute(
                f"SELECT COUNT(*) AS n FROM launches{cond}",  # noqa: S608 — fragments from fixed filters
                params,
            ).fetchone()["n"]
            rows = db.execute(
                f"SELECT * FROM launches{cond} "  # noqa: S608 — fragments from fixed filters
                "ORDER BY attempted_at DESC, id DESC LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
        return [self._launch_public(r) for r in rows], int(total)

    def automation_daily_used(self) -> int:
        """Automation-origin launches today (UTC) — the global daily cap's
        used counter. Manual runs are excluded by construction (they are
        the owner's hand); in S1 this is provably 0 (no engine exists),
        computed honestly from the journal so S2 keeps the same reader."""
        day = datetime.now(timezone.utc).date().isoformat()
        with self._lock, self._conn() as db:
            n = db.execute(
                """SELECT COUNT(*) AS n FROM launches
                   WHERE "trigger"<>'manual' AND attempted_at >= ?""",
                (day,),
            ).fetchone()["n"]
        return int(n)

    # ------------------------------------------- settings + condition meta
    def automation_settings(self) -> dict[str, Any]:
        """Global kill-switch + daily cap (board_meta, ADR 0013 §6).
        Defaults: enabled=false (disable-by-default, C-1),
        cap=AUTOMATION_DEFAULT_GLOBAL_CAP (10/day)."""
        raw_enabled = self.get_meta(AUTOMATION_ENABLED_META_KEY)
        raw_cap = self.get_meta(AUTOMATION_CAP_META_KEY)
        try:
            cap = int(raw_cap) if raw_cap is not None else AUTOMATION_DEFAULT_GLOBAL_CAP
        except (TypeError, ValueError):
            cap = AUTOMATION_DEFAULT_GLOBAL_CAP
        return {"enabled": raw_enabled == "1",
                "cap_global_per_day": max(1, min(cap, 1000))}

    def set_automation_settings(self, enabled: bool | None = None,
                                cap_global_per_day: int | None = None,
                                actor: str = "owner",
                                ) -> tuple[dict[str, Any], dict[str, list[Any]]]:
        """PUT /api/automation/settings. Audit automation.settings.changed
        old→new on any effective change (in-transaction). In S1 flipping
        the kill-switch is INERT data — no engine exists to kill; the flag
        is the persistent owner opt-in the S2 loop will read at boot."""
        if cap_global_per_day is not None and (not isinstance(cap_global_per_day, int) or isinstance(cap_global_per_day, bool) or not 1 <= cap_global_per_day <= 1000):
            raise AutomationValidationError(
                "cap_global_per_day must be an int in 1..1000")
        old = self.automation_settings()
        changes: dict[str, list[Any]] = {}
        with self._lock, self._conn() as db:
            if enabled is not None and bool(enabled) != old["enabled"]:
                changes["enabled"] = [old["enabled"], bool(enabled)]
                db.execute(
                    "INSERT OR REPLACE INTO board_meta (key, value) "
                    "VALUES (?, ?)",
                    (AUTOMATION_ENABLED_META_KEY,
                     "1" if enabled else "0"),
                )
            if (cap_global_per_day is not None
                    and cap_global_per_day != old["cap_global_per_day"]):
                changes["cap_global_per_day"] = [
                    old["cap_global_per_day"], cap_global_per_day]
                db.execute(
                    "INSERT OR REPLACE INTO board_meta (key, value) "
                    "VALUES (?, ?)",
                    (AUTOMATION_CAP_META_KEY, str(cap_global_per_day)),
                )
            if changes:
                self._log(db, "automation.settings.changed", None, {
                    "actor": actor[:120], "changes": changes})
        return self.automation_settings(), changes

    def automation_condition_meta(self) -> dict[str, Any]:
        """The condition META-DICTIONARY for the UI form (Frontend blocker,
        АРХКОМ-5): fields/ops/values enums over the closed allowlists — a
        free-text condition control never needs to exist. ``values_hint``
        maps field → enum list, or null where no closed set exists."""
        enums = _condition_field_enums(self.harness_names())
        return {
            "fields": sorted(enums),
            "ops": sorted(RULE_CONDITION_OPS),
            "values_hint": {f: (list(v) if v is not None else None)
                            for f, v in sorted(enums.items())},
            "events": sorted(HOOK_EVENT_WHITELIST),
            "actions": sorted(HOOK_ACTIONS),
            "source_origins": sorted(HOOK_SOURCE_ORIGINS),
        }

    # ------------------------------------------------- reports backfill
    BACKFILL_META_KEY = "reports_backfill"
    BACKFILL_AGENT = "history-backfill"
    # ME-078: one-shot human-view backfill flag; the value is the
    # textnorm version the rows were computed with.
    HUMAN_VIEW_META_KEY = "human_view_backfill"

    def _backfill_body(self, task: dict[str, Any], evs: list[dict[str, Any]],
                       run_date: str) -> str:
        """Honest auto-summary of a closed task, built from its audit trail.

        Format: "Автоотчёт из истории событий (бэкфилл <date>): создана <ts>;
        перемещена open → in-progress → done (последняя <ts>);
        связанных памятей: N". Without any move events the second fragment
        reads "перемещений не зафиксировано"."""
        created_ev = next((e for e in evs if e["kind"] == "task.created"), None)
        created_ts = created_ev["ts"] if created_ev else task["created_at"]
        parts = [f"создана {created_ts}"]
        moves = [e for e in evs if e["kind"] == "task.moved"]
        if moves:
            chain = [str(moves[0]["payload"].get("from") or task["col"])]
            for m in moves:
                to = str(m["payload"].get("to") or "?")
                if to != chain[-1]:
                    chain.append(to)
            parts.append(
                f"перемещена {' → '.join(chain)} (последняя {moves[-1]['ts']})")
        else:
            parts.append("перемещений не зафиксировано")
        parts.append(f"связанных памятей: {len(task.get('memory_ids') or [])}")
        return f"Автоотчёт из истории событий (бэкфилл {run_date}): " + "; ".join(parts)

    def backfill_reports(self) -> int:
        """One-shot backfill of agent reports for closed tasks (BE-7 wave).

        For every done/resolved task — live or archived (matched via ``col``
        OR ``archived_from``) — that has NO reports yet, insert exactly one
        kind="final" report (agent="history-backfill") summarizing the task's
        audit events. ``created_at`` is the timestamp of the task's LAST
        event (never "now"), so the report is dated when the work ended.

        Idempotency, two layers:
        - the ``reports_backfill`` board_meta flag: set when a run completes;
          a flagged run is a no-op (repeat boots / script runs do nothing);
        - tasks that already carry ANY report are never touched, even when
          the flag was cleared by an operator.

        Returns the number of reports created. Everything happens in a
        single write transaction (flag + inserts), so concurrent invocations
        cannot double-create.
        """
        run_date = datetime.now(timezone.utc).date().isoformat()
        created = 0
        with self._lock, self._conn() as db:
            armed = db.execute(
                "SELECT value FROM board_meta WHERE key=? AND value='1'",
                (self.BACKFILL_META_KEY,),
            ).fetchone()
            if armed:
                return 0
            rows = db.execute(
                """SELECT id, col, memory_ids, created_at, updated_at FROM tasks
                   WHERE (col IN ('done','resolved')
                          OR archived_from IN ('done','resolved'))
                     AND id NOT IN (SELECT task_id FROM task_reports)
                   ORDER BY created_at, id"""
            ).fetchall()
            candidates = [r["id"] for r in rows]
            evs_by_task: dict[str, list[dict[str, Any]]] = {}
            if candidates:
                marks = ", ".join("?" for _ in candidates)
                for erow in db.execute(
                    "SELECT id, ts, kind, task_id, payload FROM events "
                    f"WHERE task_id IN ({marks}) ORDER BY id ASC",  # noqa: S608 — marks placeholder list
                    candidates,
                ):
                    e = dict(erow)
                    e["payload"] = _loads(e["payload"])
                    evs_by_task.setdefault(e["task_id"], []).append(e)
            for row in rows:
                task = dict(row)
                task["memory_ids"] = _loads(task["memory_ids"])
                evs = evs_by_task.get(task["id"], [])
                body = self._backfill_body(task, evs, run_date)
                # date the report with the task's last event; a task with no
                # audit trail falls back to its own updated_at
                last_ts = evs[-1]["ts"] if evs else task["updated_at"]
                db.execute(
                    "INSERT INTO task_reports "
                    "(task_id, kind, agent, body, superseded, created_at) "
                    "VALUES (?,?,?,?,0,?)",
                    (task["id"], "final", self.BACKFILL_AGENT, body, last_ts),
                )
                created += 1
            # (re)arm the one-shot marker only after a completed run
            db.execute(
                "INSERT OR REPLACE INTO board_meta (key, value) VALUES (?, '1')",
                (self.BACKFILL_META_KEY,),
            )
        return created

    def backfill_human_views(self) -> int:
        """One-shot ME-078 backfill of the derived human-channel columns.

        Recomputes ``tasks.human_view`` and ``task_reports.human_body``
        with the CURRENT server/textnorm version for every row — raw
        write paths did not exist (or a different normalizer version ran)
        when some rows were written. A row whose stored value already
        matches the recomputed one is NOT rewritten ("строка с текущей
        версией не трогается").

        Idempotency: the ``human_view_backfill`` board_meta flag stores
        the TEXTNORM_VERSION a completed run used; a flag carrying the
        current version makes the run a no-op, a stale/missing flag (a
        normalizer bump, an operator reset) reruns the recompute.
        Everything happens in a single write transaction, so concurrent
        boots cannot double-run.

        Returns the number of rows actually rewritten. Pure derived-cache
        recompute: raw columns are never touched.
        """
        from .textnorm import TEXTNORM_VERSION

        updated = 0
        with self._lock, self._conn() as db:
            armed = db.execute(
                "SELECT value FROM board_meta WHERE key=?",
                (self.HUMAN_VIEW_META_KEY,),
            ).fetchone()
            if armed is not None and armed["value"] == str(TEXTNORM_VERSION):
                return 0
            for row in db.execute(
                "SELECT id, summary, spec, human_view FROM tasks"
            ).fetchall():
                hv = _human_view(row["summary"], row["spec"])
                if hv != (row["human_view"] or ""):
                    db.execute(
                        "UPDATE tasks SET human_view=? WHERE id=?",
                        (hv, row["id"]),
                    )
                    updated += 1
            for row in db.execute(
                "SELECT id, body, human_body FROM task_reports"
            ).fetchall():
                hb = _normalize_text(row["body"])
                if hb != (row["human_body"] or ""):
                    db.execute(
                        "UPDATE task_reports SET human_body=? WHERE id=?",
                        (hb, row["id"]),
                    )
                    updated += 1
            # arm the marker only after a completed run; the value pins
            # the normalizer version so a future bump reruns the sweep
            db.execute(
                "INSERT OR REPLACE INTO board_meta (key, value) VALUES (?,?)",
                (self.HUMAN_VIEW_META_KEY, str(TEXTNORM_VERSION)),
            )
        return updated

    # -------------------------------------------------------- profile cache
    def get_profile_cache(self, specialist: str) -> dict[str, Any] | None:
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT json, updated_at FROM profile_cache WHERE specialist=?",
                (specialist,),
            ).fetchone()
        if row is None:
            return None
        try:
            data = json.loads(row["json"])
        except (TypeError, ValueError):
            return None
        return {"updated_at": row["updated_at"], "profile": data}

    def put_profile_cache(self, specialist: str, profile: dict[str, Any]) -> None:
        with self._lock, self._conn() as db:
            db.execute(
                """INSERT INTO profile_cache (specialist, updated_at, json)
                       VALUES (?,?,?)
                   ON CONFLICT(specialist) DO UPDATE SET
                       updated_at=excluded.updated_at, json=excluded.json""",
                (specialist, _now(), json.dumps(profile, ensure_ascii=False)),
            )

    # ---------------------------------------------------------- task inbox
    # AGG-1: mirror of task:queue memories from every active memory server.
    # Rows are keyed by memory_id and upserted on every scan; last_seen is
    # refreshed ONLY for records their server actually returned, so a record
    # that vanished from vesma simply ages out into "stale" instead of
    # being deleted — the mirror never destroys data. adopted_task_id is
    # write-once from the adopt flow and survives re-scans. The ``edits``
    # JSON (UI-25, owner corrections before adoption) survives re-scans the
    # same way — it is an overlay the API merges over the base fields.
    INBOX_STALE_SECONDS = 30 * 60
    INBOX_REFRESHED_AT_KEY = "task_inbox_refreshed_at"
    INBOX_LAST_SCAN_KEY = "task_inbox_last_scan"

    def save_inbox_scan_report(self, report: dict[str, Any]) -> None:
        """Stamp the last scan's per-server verdict (sources found/error)
        as JSON into board_meta — the GET endpoint's honest ``scan`` block,
        so the UI can say WHY records went stale (source answered empty vs
        unreachable) instead of a silent «исчезли из памяти»."""
        self.set_meta(self.INBOX_LAST_SCAN_KEY,
                      json.dumps(report, ensure_ascii=False))

    def inbox_scan_report(self) -> dict[str, Any]:
        """The last scan report ({} when no scan has completed yet)."""
        raw = self.get_meta(self.INBOX_LAST_SCAN_KEY) or ""
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def upsert_inbox_records(self, records: list[dict[str, Any]],
                             seen_at: str) -> tuple[int, int]:
        """Upsert one scan batch (single transaction). Returns (found, new)
        where ``found`` is the batch size and ``new`` counts first-time
        mirror rows. Content fields and last_seen are refreshed on every
        scan; adopted_task_id is never touched here."""
        if not records:
            return 0, 0
        with self._lock, self._conn() as db:
            new = 0
            for rec in records:
                exists = db.execute(
                    "SELECT 1 FROM task_inbox WHERE memory_id=?",
                    (rec["memory_id"],),
                ).fetchone()
                if exists is None:
                    new += 1
                db.execute(
                    """INSERT INTO task_inbox
                           (memory_id, server, project, title, excerpt, tags,
                            priority, specialist, source_created_at, last_seen)
                       VALUES (?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(memory_id) DO UPDATE SET
                           server=excluded.server,
                           project=excluded.project,
                           title=excluded.title,
                           excerpt=excluded.excerpt,
                           tags=excluded.tags,
                           priority=excluded.priority,
                           specialist=excluded.specialist,
                           source_created_at=excluded.source_created_at,
                           last_seen=excluded.last_seen""",
                    (rec["memory_id"], rec["server"], rec.get("project", ""),
                     rec.get("title", ""), rec.get("excerpt", ""),
                     json.dumps(rec.get("tags", [])),
                     rec.get("priority", "normal"), rec.get("specialist", ""),
                     rec.get("source_created_at", ""), seen_at),
                )
        return len(records), new

    def get_inbox_item(self, memory_id: str) -> dict[str, Any] | None:
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT * FROM task_inbox WHERE memory_id=?", (memory_id,)
            ).fetchone()
        return dict(row) if row else None

    def mark_inbox_adopted(self, memory_id: str, task_id: str) -> bool:
        """Stamp the native task id onto the mirror row (adopt flow).
        False when the row is gone (concurrent registry surgery)."""
        with self._lock, self._conn() as db:
            cur = db.execute(
                "UPDATE task_inbox SET adopted_task_id=? WHERE memory_id=?",
                (task_id, memory_id),
            )
        return cur.rowcount > 0

    def save_inbox_edits(self, memory_id: str, edits: dict[str, Any]) -> bool:
        """Merge owner field edits into the row's ``edits`` JSON (UI-25).
        Provided keys override, omitted keys keep their previous value;
        bookkeeping keys (revision sync state) are preserved. False when the
        row is gone."""
        with self._lock, self._conn() as db:
            row = db.execute(
                "SELECT edits FROM task_inbox WHERE memory_id=?", (memory_id,)
            ).fetchone()
            if row is None:
                return False
            current = _loads(row["edits"]) if row["edits"] else {}
            merged = {**current, **edits}
            cur = db.execute(
                "UPDATE task_inbox SET edits=? WHERE memory_id=?",
                (json.dumps(merged, ensure_ascii=False), memory_id),
            )
        return cur.rowcount > 0

    @staticmethod
    def _inbox_overlay(edits_raw: str) -> dict[str, str]:
        """Editable-field overlay of one row's edits JSON. Empty strings are
        meaningful (an owner CLEARED the field) — only non-str junk drops."""
        data = _loads(edits_raw) if edits_raw else {}
        if not isinstance(data, dict):
            return {}
        return {
            key: str(data[key]) for key in INBOX_EDITABLE_FIELDS
            if isinstance(data.get(key), str)
        }

    def inbox_refreshed_at(self) -> str:
        return self.get_meta(self.INBOX_REFRESHED_AT_KEY) or ""

    def list_inbox(self, scope: str = "all", project: str = "",
                   include_adopted: bool = False,
                   memory_id: str | None = None) -> list[dict[str, Any]]:
        """Inbox projection for the API.

        Filters: ``scope`` is 'all' or one source server name (mirror rows
        know their server); ``project`` is an exact match; rows already
        adopted into a native task are hidden unless include_adopted;
        ``memory_id`` pins one row (UI-25 PATCH answer). Dedup
        (unconditional): rows whose memory_id appears in ANY native task's
        memory_ids — archived included, the bulk import included — never
        leak back into the inbox. ``stale`` = last_seen older than
        INBOX_STALE_SECONDS, i.e. the source memory stopped coming back.
        """
        q = "SELECT * FROM task_inbox"
        where: list[str] = []
        params: list[Any] = []
        if memory_id is not None:
            where.append("memory_id=?")
            params.append(memory_id)
        if scope and scope != "all":
            where.append("server=?")
            params.append(scope)
        if project:
            where.append("project=?")
            params.append(project)
        if not include_adopted:
            where.append("adopted_task_id IS NULL")
        if where:
            q += " WHERE " + " AND ".join(where)
        q += " ORDER BY last_seen DESC"
        with self._lock, self._conn() as db:
            rows = [dict(r) for r in db.execute(q, params).fetchall()]
            linked: set[str] = set()
            for t in db.execute("SELECT memory_ids FROM tasks").fetchall():
                linked.update(str(m) for m in _loads(t["memory_ids"]))
        items: list[dict[str, Any]] = []
        for r in rows:
            if r["memory_id"] in linked:
                continue
            # UI-25: the owner's pre-adoption edits are an overlay — the
            # projection shows the EFFECTIVE fields plus the raw overlay
            # (None when unedited) so clients can flag/prefill edits.
            overlay = self._inbox_overlay(r["edits"])
            items.append({
                "memory_id": r["memory_id"],
                "server": r["server"],
                "project": overlay.get("project", r["project"]),
                "title": overlay.get("title", r["title"]),
                "excerpt": overlay.get("summary", r["excerpt"]),
                "tags": _loads(r["tags"]),
                "priority": overlay.get("priority", r["priority"]),
                "specialist": r["specialist"],
                "created_at": r["source_created_at"],
                "last_seen": r["last_seen"],
                "stale": _age_seconds(r["last_seen"]) > self.INBOX_STALE_SECONDS,
                "adopted": r["adopted_task_id"] is not None,
                "adopted_task_id": r["adopted_task_id"],
                "edits": overlay or None,
            })
        return items

    def log_group_action(self, group: str, action: str, detail: str = "") -> None:
        with self._lock, self._conn() as db:
            db.execute(
                "INSERT INTO group_log (ts, group_name, action, detail) VALUES (?,?,?,?)",
                (_now(), group, action, detail[:500]),
            )

    def group_history(self, group: str, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock, self._conn() as db:
            rows = db.execute(
                "SELECT ts, action, detail FROM group_log WHERE group_name=? "
                "ORDER BY id DESC LIMIT ?",
                (group, limit),
            ).fetchall()
        return [dict(r) for r in rows]
