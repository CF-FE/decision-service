"""Authenticated v2 audits over immutable project snapshots and source receipts."""
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import hmac
import json
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import Depends, Query
from pydantic import ValidationError

from .errors import APIError
from .settings import Caller
from .storage import canonical, digest
from .v2_audit_models import ADVANCE_MODELS, ApprovalBatch, AuditAdvance, AuditOpen, Thread
from .v2_auth import require_audit_read, require_project
from .v2_ledger import RegistrationArchiveScope, Timestamp, archive_query, now
from .v2_outcome_projection import RegistrationOutcomeStatus, registration_outcomes
from .v2_review_opinions import ReviewOpinion, latest_review_opinions


_REVIEW = {"priority_claim", "final_opinion", "final_resolve", "reassign"}


def _parse(model, body):
    try:
        return model.model_validate(body).model_dump(mode="json")
    except ValidationError:
        raise APIError("invalid_request") from None


def _digest(data):
    try:
        return digest(data)
    except (ValueError, UnicodeError):
        raise APIError("invalid_request") from None


def _registration_claim(registration):
    decision = registration["decision"]
    candidates = {item["candidate_id"]: item["description"] for item in registration["candidates"]}
    path = {"needs_evidence": "待补证", "blocked": "硬规则阻止", "rule": "规则直选", "service": "服务建议"}
    statement = path[decision["path"]]
    if chosen := decision["selected_candidate_id"]:
        statement += f" · {candidates.get(chosen, chosen)}（{chosen}）"
    if adopted := (registration["application"] or {}).get("effective_candidate_id"):
        statement += f" · 实际采用 {candidates.get(adopted, adopted)}（{adopted}）"
    refs = dict.fromkeys(ref for item in (registration, registration["node"], registration["application"],
                                         registration["result"]) if item for ref in item["evidence_refs"])
    return {"step": registration["scene_id"], "statement": statement,
            "scope": registration["goal"]["criterion"], "evidence_refs": list(refs)}


def _require(condition, reason):
    if not condition:
        raise APIError("revision_conflict", reason_code=reason)


def _one(rows, field, value):
    return next((row for row in rows if row[field] == value), None)


def _priority(audit):
    _require(audit["priority"] is not None and audit["status"] == "priority", "priority_not_open")
    return audit["priority"]


def _requires_attention(audit):
    return (audit["status"] != "completed"
            or any(x["claimed_at"] is None or (x["opinion"] == "disapprove" and x["reply"] is None)
                   for x in audit["opinions"]))


class V2Audit:
    def __init__(self, store, settings, ledger):
        self.store = store
        self.settings = settings
        self.ledger = ledger
        credentials = sorted(settings.callers.keys() | settings.v2_web_logins.keys())
        self.approval_key = sha256(canonical(credentials).encode()).digest()

    def initialize(self):
        with self.store.transaction(write=True) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS v2_audits (
                    id TEXT PRIMARY KEY NOT NULL, project_id TEXT NOT NULL,
                    registration_id TEXT NOT NULL, claim_digest TEXT NOT NULL,
                    assigned_to TEXT, pending INTEGER NOT NULL, record TEXT NOT NULL,
                    UNIQUE (project_id, registration_id, claim_digest)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS v2_audit_operations (
                    project_id TEXT NOT NULL, actor TEXT NOT NULL, operation_id TEXT NOT NULL,
                    request_digest TEXT NOT NULL, response TEXT NOT NULL,
                    PRIMARY KEY (project_id, actor, operation_id)
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS v2_audits_project ON v2_audits(project_id, registration_id)")

    def mount(self, app, authenticate):
        collection = "/v2/projects/{project_id}/audits"
        detail = collection + "/{audit_id}"
        approvals = "/v2/projects/{project_id}/batch-approvals"

        @app.get(approvals)
        def approval_preview(project_id: str, caller: Annotated[Caller, Depends(authenticate)],
                             sample_kind: Literal["natural", "exercise"] | None = None,
                             scene_query: str | None = None, feedback_missing: bool | None = None,
                             review_status: ReviewOpinion | None = None,
                             outcome_status: RegistrationOutcomeStatus | None = None,
                             archive_scope: RegistrationArchiveScope | None = None,
                             archive_as_of: Timestamp | None = None):
            require_project(caller, project_id, "review")
            items = self.ledger.approval_targets(caller, project_id, sample_kind=sample_kind,
                                                 scene_query=scene_query, feedback_missing=feedback_missing,
                                                 review_status=review_status, archive_scope=archive_scope,
                                                 archive_as_of=archive_as_of, outcome_status=outcome_status)
            result = {"items": items, "snapshot": self._approval_signature(
                caller, project_id, items, archive_scope, outcome_status,
            )}
            if archive_scope is not None:
                result["archive_scope"] = archive_scope
            if outcome_status is not None:
                result["outcome_status"] = outcome_status
            return result

        @app.post(approvals)
        def approve_batch(project_id: str, body: ApprovalBatch, caller: Annotated[Caller, Depends(authenticate)]):
            return self.approve_batch(caller, project_id, body)

        @app.get(collection)
        def audit_list(project_id: str, caller: Annotated[Caller, Depends(authenticate)],
                       registration_id: str | None = None, assigned_to_me: bool = False,
                       pending_only: bool = False, limit: Annotated[int, Query(ge=1, le=100)] = 50,
                       cursor: str | None = None, scene_query: str | None = None):
            return self.list_audits(caller, project_id, registration_id=registration_id,
                                    assigned_to_me=assigned_to_me, pending_only=pending_only,
                                    limit=limit, cursor=cursor, scene_query=scene_query)

        @app.get(detail)
        def audit_get(project_id: str, audit_id: str, caller: Annotated[Caller, Depends(authenticate)]):
            return self.get_audit(caller, project_id, audit_id)

        @app.post(collection)
        def audit_open(project_id: str, body: AuditOpen, caller: Annotated[Caller, Depends(authenticate)]):
            return self.open_audit(caller, project_id, body)

        @app.post(detail)
        def audit_advance(project_id: str, audit_id: str, body: AuditAdvance,
                          caller: Annotated[Caller, Depends(authenticate)]):
            return self.advance_audit(caller, project_id, audit_id, body)

    def list_audits(self, caller, project_id, *, registration_id=None, assigned_to_me=False,
                    pending_only=False, limit=50, cursor=None, scene_query=None):
        require_audit_read(caller, project_id, self.settings)
        if (type(limit) is not int or not 1 <= limit <= 100
                or type(assigned_to_me) is not bool or type(pending_only) is not bool):
            raise APIError("invalid_request")
        if cursor is not None and (not isinstance(cursor, str) or len(cursor) != 36):
            raise APIError("invalid_request")
        scene_query = (scene_query or "").strip()
        route = self.settings.audit_route(project_id, self.settings.audit_directory())
        can_claim_unassigned = bool(self.settings.workspace_audit and route
                                    and route["caller_scope"] == caller.caller_scope)
        with self.store.transaction() as conn:
            position = 0
            if cursor is not None:
                anchor = conn.execute("SELECT rowid FROM v2_audits WHERE project_id = ? AND id = ?",
                                      (project_id, cursor)).fetchone()
                if anchor is None:
                    raise APIError("invalid_request")
                position = anchor["rowid"]
            rows = conn.execute("""
                SELECT id, record FROM v2_audits
                WHERE project_id = ? AND rowid > ?
                  AND (? IS NULL OR registration_id = ?)
                  AND (? = '' OR instr(lower(json_extract(record, '$.seen.scene_id')), lower(?)) > 0)
                  AND (? = 0 OR assigned_to = ? OR (? AND assigned_to IS NULL AND pending = 1))
                  AND (? = 0 OR pending = 1)
                ORDER BY rowid LIMIT ?
            """, (project_id, position, registration_id, registration_id, scene_query, scene_query, assigned_to_me,
                  caller.caller_scope, can_claim_unassigned, pending_only, limit + 1)).fetchall()
        return {"items": [self._view(json.loads(row["record"]), caller, route=route) for row in rows[:limit]],
                "next_cursor": rows[limit - 1]["id"] if len(rows) > limit else None}

    def get_audit(self, caller, project_id, audit_id):
        require_audit_read(caller, project_id, self.settings)
        with self.store.transaction() as conn:
            return self._view(self._read(conn, project_id, audit_id), caller)

    def _view(self, audit, caller, *, route=None):
        record = deepcopy(audit)
        banks = (set(caller.bank_ids).intersection(self.settings.service_bank_ids)
                 if audit["project_id"] in caller.project_ids else set())
        if self.settings.workspace_audit is not None:
            route = route or self.settings.audit_route(audit["project_id"], self.settings.audit_directory())
            record["audit_route"] = route
            record["reassignment_required"] = bool(route and audit["assigned_to"]
                                                   and route["caller_scope"] != audit["assigned_to"]
                                                   and _requires_attention(audit))
        registrations = [record["seen"], *(x["sample"] for x in record["retest"])]
        for snapshot in registrations:
            snapshot["case_refs"] = [x for x in snapshot.get("case_refs", []) if x["bank_id"] in banks]
        for field in ("cases", "effective_cases"):
            record[field] = [x for x in record[field] if x["bank_id"] in banks]
        record["events"] = [
            x for x in record["events"] if x["action"] != "case_revision" or x["data"]["bank_id"] in banks
        ]
        return record

    @staticmethod
    def _read(conn, project_id, audit_id):
        row = conn.execute("SELECT record FROM v2_audits WHERE project_id = ? AND id = ?",
                           (project_id, audit_id)).fetchone()
        if row is None:
            raise APIError("not_found")
        return json.loads(row["record"])

    @staticmethod
    def _previous(conn, project_id, actor, operation_id, request_digest):
        row = conn.execute("""
            SELECT request_digest, response FROM v2_audit_operations
            WHERE project_id = ? AND actor = ? AND operation_id = ?
        """, (project_id, actor, operation_id)).fetchone()
        if row is None:
            return None
        if row["request_digest"] != request_digest:
            raise APIError("input_conflict")
        return json.loads(row["response"])

    @staticmethod
    def _remember(conn, project_id, actor, operation_id, request_digest, response):
        conn.execute("""
            INSERT INTO v2_audit_operations (project_id, actor, operation_id, request_digest, response)
            VALUES (?, ?, ?, ?, ?)
        """, (project_id, actor, operation_id, request_digest, canonical(response)))

    @staticmethod
    def _save(conn, audit, operation_id, action, actor, timestamp, data):
        audit["revision"] += 1
        audit["updated_at"] = timestamp
        audit["events"].append({"revision": audit["revision"], "operation_id": operation_id, "action": action,
                                "actor": actor, "created_at": timestamp, "data": data})
        conn.execute("UPDATE v2_audits SET assigned_to = ?, pending = ?, record = ? WHERE id = ?",
                     (audit["assigned_to"], _requires_attention(audit), canonical(audit), audit["audit_id"]))

    def _registration(self, caller, project_id, registration_id, revision=None):
        row = self.ledger.get_registration(caller, project_id, registration_id, revision=revision)
        if (row.get("project_id") != project_id or row.get("registration_id") != registration_id
                or (revision is not None and row.get("revision") != revision)):
            raise APIError("not_found")
        return row

    def _approval_signature(self, caller, project_id, items, archive_scope, outcome_status):
        fields = ["decision-service.batch-approval.v1", caller.caller_scope, project_id, items]
        if archive_scope is not None:
            fields.extend(["archive_scope", archive_scope])
        if outcome_status is not None:
            fields.extend(["outcome_status", outcome_status])
        body = canonical(fields)
        return hmac.new(self.approval_key, body.encode(), sha256).hexdigest()

    def approve_batch(self, caller, project_id, body):
        require_project(caller, project_id, "review")
        self.ledger._require_read(caller, project_id)
        batch = _parse(ApprovalBatch, body)
        archive_scope = batch.pop("archive_scope")
        outcome_status = batch.pop("outcome_status")
        signature = self._approval_signature(caller, project_id, batch["items"], archive_scope, outcome_status)
        if not hmac.compare_digest(signature, batch["snapshot"]):
            raise APIError("invalid_request")
        targets = batch["items"] if batch["selected"] is None else batch["selected"]
        signed = {item["registration_id"]: item["revision"] for item in batch["items"]}
        if (len({item["registration_id"] for item in targets}) != len(targets)
                or any(signed.get(item["registration_id"]) != item["revision"] for item in targets)):
            raise APIError("invalid_request")
        results = []
        actor = caller.caller_scope
        request_op = ("batch-request-" + _digest(batch["operation_id"])) if batch["operation_id"] else None
        request_fields = ["approve_batch", batch]
        if archive_scope is not None:
            request_fields.append(archive_scope)
        if outcome_status is not None:
            request_fields.extend(["outcome_status", outcome_status])
        request_digest = _digest(request_fields)
        with self.store.transaction(write=True) as conn:
            require_project(self.settings.workspace_web_reviewer(caller), project_id, "review")
            previous = self._previous(conn, project_id, actor, request_op, request_digest) if request_op else None
            replay = previous is not None
            moved = set(previous.get("scope_changed", ())) if replay else set()
            changed_outcomes = set(previous.get("outcome_changed", ())) if replay else set()
            archive_window = archive_query(now(), archive_scope, None) if not replay else None
            opinions = latest_review_opinions(conn, project_id, actor, targets)
            latest_rows = self.ledger._latest_registration_rows(
                conn, project_id, [item["registration_id"] for item in targets], archive_window=archive_window,
            )
            recheck_outcomes = outcome_status is not None and not replay
            snapshots = ({key: json.loads(row["body"]) for key, row in latest_rows.items()}
                         if recheck_outcomes else {})
            outcomes = registration_outcomes(conn, project_id, snapshots) if recheck_outcomes else {}
            for item in targets:
                registration_id, revision = item["registration_id"], item["revision"]
                latest = latest_rows.get(registration_id)
                if latest is None:
                    results.append({**item, "status": "unavailable"})
                    continue
                if latest["revision"] != revision:
                    results.append({**item, "status": "changed", "current_revision": latest["revision"]})
                    continue
                if archive_window is not None and bool(latest["archived"]) != (archive_scope == "archived"):
                    moved.add(registration_id)
                if registration_id in moved:
                    results.append({**item, "status": "scope_changed"})
                    continue
                if recheck_outcomes and outcomes[registration_id]["outcome_status"] != outcome_status:
                    changed_outcomes.add(registration_id)
                if registration_id in changed_outcomes:
                    results.append({**item, "status": "outcome_changed"})
                    continue
                opinion = opinions.get(registration_id)
                if opinion and opinion["opinion"] == "approve":
                    results.append({**item, "status": "already_approved", "audit_id": opinion["audit_id"],
                                    "opinion_id": opinion["opinion_id"], "review_opinion": "approve"})
                    continue
                # A legacy request has no identity to distinguish a fresh click
                # from a lost-response retry after an earlier approval.
                legacy_resend_possible = request_op is None and opinion and opinion["has_approval"]
                if replay or legacy_resend_possible:
                    results.append({**item, "status": "superseded",
                                    "review_opinion": opinion["opinion"] if opinion else None})
                    continue
                operation = "batch-approval-" + _digest([
                    project_id, registration_id, revision, request_op or (opinion["opinion_id"] if opinion else None),
                ])
                audit = self._open_audit(conn, caller, project_id, {
                    "operation_id": operation, "registration_id": registration_id, "seen_revision": revision,
                    "claim": None, "source": "human", "opinion": "approve", "reason": "",
                })
                results.append({**item, "status": "approved", "audit_id": audit["audit_id"],
                                "opinion_id": audit["opinions"][-1]["opinion_id"], "review_opinion": "approve"})
            if request_op and not replay:
                receipt = {"scope_changed": sorted(moved)} if moved else {}
                if changed_outcomes:
                    receipt["outcome_changed"] = sorted(changed_outcomes)
                self._remember(conn, project_id, actor, request_op, request_digest, receipt)
        return {"items": results}

    def open_audit(self, caller, project_id, body):
        data = _parse(AuditOpen, body)
        human = data["source"] == "human"
        require_project(caller, project_id, "review" if human else "audit", self.settings)
        self.ledger._require_read(caller, project_id)
        if not human and self.settings.auditor(project_id) != caller.caller_scope:
            raise APIError("forbidden_scope")
        if human != (data["opinion"] is not None):
            raise APIError("invalid_request")
        with self.store.transaction(write=True) as conn:
            if human:
                require_project(self.settings.workspace_web_reviewer(caller), project_id, "review")
            return self._view(self._open_audit(conn, caller, project_id, data), caller)

    def _open_audit(self, conn, caller, project_id, data):
        actor = caller.caller_scope
        human = data["source"] == "human"
        assignee = self.settings.auditor(project_id)
        request_digest = _digest(["open", data])
        operation_id = data["operation_id"]
        registration_id = data["registration_id"]
        seen_revision = data["seen_revision"]

        previous = self._previous(conn, project_id, actor, operation_id, request_digest)
        if previous is not None:
            return previous
        snapshot = self.ledger._registration_row(conn, project_id, registration_id, revision=seen_revision)
        if snapshot is None:
            raise APIError("not_found")
        exact = self.ledger._project(conn, snapshot, now(), caller)
        claim = data["claim"] or _registration_claim(exact)
        claim_digest = _digest([seen_revision, {**claim, "evidence_refs": sorted(set(claim["evidence_refs"]))}])
        row = conn.execute("""
            SELECT record FROM v2_audits
            WHERE project_id = ? AND registration_id = ? AND claim_digest = ?
        """, (project_id, registration_id, claim_digest)).fetchone()
        timestamp = datetime.now(timezone.utc).isoformat()
        if row is None:
            audit = {
                "audit_id": str(uuid4()), "project_id": project_id, "registration_id": registration_id,
                "seen_revision": seen_revision, "seen": exact, "claim": claim, "source": data["source"],
                "assigned_to": assignee, "claimed_at": None, "status": "waiting_claim", "revision": 0,
                "events": [], "opinions": [], "handoffs": [], "active_handoff_id": None, "submissions": [],
                "priority": None, "disposition": None, "retest": [], "cases": [], "effective_cases": [],
                "conclusion": None, "evidence_request": None, "completion": None,
                "created_at": timestamp, "updated_at": timestamp,
            }
            conn.execute("""
                INSERT INTO v2_audits (id, project_id, registration_id, claim_digest, assigned_to, pending, record)
                VALUES (?, ?, ?, ?, ?, 1, ?)
            """, (audit["audit_id"], project_id, registration_id, claim_digest, assignee, canonical(audit)))
        else:
            audit = json.loads(row["record"])
            if not human:
                self._remember(conn, project_id, actor, operation_id, request_digest, audit)
                return audit
        event = {"source": data["source"], "reason": data["reason"], "seen_revision": seen_revision, "claim": claim}
        if human:
            opinion = {"opinion_id": str(uuid4()), "opinion": data["opinion"], "author": actor,
                       "reason": data["reason"], "seen_revision": seen_revision, "created_at": timestamp,
                       "claimed_at": None, "claimed_by": None, "reply": None}
            audit["opinions"].append(opinion)
            event["opinion_id"] = opinion["opinion_id"]
            event["opinion"] = data["opinion"]
        self._save(conn, audit, operation_id, "open", actor, timestamp, event)
        self._remember(conn, project_id, actor, operation_id, request_digest, audit)
        return audit

    def advance_audit(self, caller, project_id, audit_id, body):
        wire = _parse(AuditAdvance, body)
        action = wire["action"]
        actor = caller.caller_scope
        permission = "review" if action in _REVIEW else "curate" if action == "case_revision" else "audit"
        require_project(caller, project_id, permission, self.settings)
        data = _parse(ADVANCE_MODELS[action], wire["data"])
        if permission == "curate":
            self._require_case_bank(caller, project_id, data["bank_id"])
        operation_id = wire["operation_id"]
        request_digest = _digest(["advance", audit_id, {**wire, "data": data}])
        with self.store.transaction(write=True) as conn:
            if permission == "review":
                require_project(self.settings.workspace_web_reviewer(caller), project_id, "review")
            audit = self._read(conn, project_id, audit_id)
            unassigned_claim = (self.settings.workspace_audit is not None and action == "claim"
                                and audit["assigned_to"] is None and _requires_attention(audit))
            if permission == "audit" and (actor != self.settings.auditor(project_id)
                                          or (actor != audit["assigned_to"] and not unassigned_claim)):
                raise APIError("forbidden_scope")
            result = self._apply_advance(conn, caller, audit, wire, data, request_digest, unassigned_claim,
                                         permission == "audit")
            return self._view(result, caller)

    def _apply_advance(self, conn, caller, audit, wire, data, request_digest, assign, require_claim):
        project_id, actor = audit["project_id"], caller.caller_scope
        action, operation_id = wire["action"], wire["operation_id"]
        previous = self._previous(conn, project_id, actor, operation_id, request_digest)
        if previous is not None:
            return previous
        if require_claim and action != "claim":
            _require(audit["claimed_at"] is not None, "audit_not_claimed")
        if not self._already_applied(audit, action, data):
            _require(wire["expected_revision"] == audit["revision"], "audit_revision_changed")
            timestamp = datetime.now(timezone.utc).isoformat()
            previous_assignee = audit["assigned_to"]
            handler = getattr(self, "_" + action)
            handler(audit, data, caller, timestamp)
            if assign:
                audit["assigned_to"] = actor
            event = data
            if action == "reassign":
                event = {**data, "previous_assignee": previous_assignee, "assignee": audit["assigned_to"]}
            self._save(conn, audit, operation_id, action, actor, timestamp, event)
        self._remember(conn, project_id, actor, operation_id, request_digest, audit)
        return audit

    def claim_poll_opinion(self, conn, caller, audit, opinion_id, operation_id):
        """Apply an exact claim inside the managed poll's authorized transaction."""
        data = {"opinion_id": opinion_id}
        wire = {"action": "claim", "operation_id": operation_id, "expected_revision": audit["revision"]}
        return self._apply_advance(conn, caller, audit, wire, data,
                                   _digest(["advance", audit["audit_id"], {**wire, "data": data}]),
                                   audit["assigned_to"] is None, True)

    @staticmethod
    def _already_applied(audit, action, data):
        if action == "claim":
            if data["opinion_id"] is None:
                return audit["claimed_at"] is not None and all(x["claimed_at"] for x in audit["opinions"])
            priority = audit["priority"]
            opinions = audit["opinions"] + (priority["opinions"] if priority else [])
            opinion = _one(opinions, "opinion_id", data["opinion_id"])
            return audit["claimed_at"] is not None and opinion is not None and opinion["claimed_at"] is not None
        if action == "case_revision":
            previous = next((x for x in audit["cases"] if
                             (x["bank_id"], x["document_id"], x["case_revision"]) ==
                             (data["bank_id"], data["document_id"], data["case_revision"])), None)
            if previous is None:
                return False
            _require(all(previous.get(k) == v for k, v in data.items()), "case_revision_conflict")
            return True
        fields = {"handoff_prepare": "handoff_id", "handoff_sent": "handoff_id",
                  "handoff_ack": "handoff_id", "submit": "submission_id", "review": "submission_id"}
        if action not in fields:
            return False
        key = fields[action]
        for event in audit["events"]:
            if event["action"] == action and event["data"][key] == data[key]:
                _require(event["data"] == data, "source_operation_conflict")
                return True
        return False

    @staticmethod
    def _claim(audit, data, caller, timestamp):
        if audit["claimed_at"] is None:
            audit["claimed_at"] = timestamp
        if audit["status"] == "waiting_claim":
            audit["status"] = "investigating"
        if data["opinion_id"] is None:
            targets = audit["opinions"]
        else:
            priority = audit["priority"]
            opinions = audit["opinions"] + (priority["opinions"] if priority else [])
            opinion = _one(opinions, "opinion_id", data["opinion_id"])
            if opinion is None:
                raise APIError("not_found")
            targets = [opinion]
        for opinion in targets:
            if opinion["claimed_at"] is None:
                opinion.update(claimed_at=timestamp, claimed_by=caller.caller_scope)

    @staticmethod
    def _evidence_required(audit, data, caller, timestamp):
        if data["opinion_id"]:
            priority = audit["priority"]
            opinions = audit["opinions"] + (priority["opinions"] if priority else [])
            opinion = _one(opinions, "opinion_id", data["opinion_id"])
            _require(opinion is not None and opinion["claimed_at"], "opinion_not_claimed")
        else:
            _require(audit["status"] != "completed", "audit_completed")
        if audit["status"] in {"investigating", "needs_evidence"}:
            audit["status"] = "needs_evidence"
        audit["evidence_request"] = {**data, "created_at": timestamp}

    def _conclude(self, audit, data, caller, timestamp):
        self._scope(audit, data)
        _require(not data["needs_improvement"] or data["status"] == "upheld", "improvement_needs_upheld_finding")
        _require(data["observed_revision"] >= audit["seen_revision"], "older_than_reviewed_revision")
        self._registration(caller, audit["project_id"], audit["registration_id"], data["observed_revision"])
        previous_reply = None
        if data["opinion_id"]:
            opinion = _one(audit["opinions"], "opinion_id", data["opinion_id"])
            _require(opinion is not None and opinion["claimed_at"], "opinion_not_claimed")
            previous_reply = opinion["reply"]
            _require(previous_reply is None or data["observed_revision"] > previous_reply["observed_revision"],
                     "reply_requires_newer_registration")
            opinion["reply"] = {**data, "created_at": timestamp, "author": caller.caller_scope}
        else:
            unresolved = [x for x in audit["opinions"] if x["opinion"] == "disapprove" and x["reply"] is None]
            _require(not unresolved, "select_original_opinion")
        audit["evidence_request"] = None
        if audit["status"] == "completed" and (data["needs_improvement"] or previous_reply is not None):
            if audit["completion"]["mode"] == "no_improvement":
                audit["completion"] = None
                audit["effective_cases"] = []
            else:
                _require(not data["needs_improvement"], "open_new_claim_for_completed_improvement")
                return
        elif audit["status"] not in {"investigating", "needs_evidence"}:
            return
        audit["conclusion"] = {**data, "created_at": timestamp, "author": caller.caller_scope}
        if data["needs_improvement"]:
            audit["status"] = "waiting_maintainer"
        else:
            self._complete(audit, data, caller, timestamp, "no_improvement")

    @staticmethod
    def _scope(audit, data):
        _require(data["scope"] == audit["claim"]["scope"], "claim_scope_mismatch")

    @staticmethod
    def _handoff(audit, handoff_id):
        current = _one(audit["handoffs"], "handoff_id", handoff_id)
        _require(current is not None, "handoff_missing")
        return current

    @staticmethod
    def _active_handoff(audit, handoff_id):
        _require(audit["active_handoff_id"] == handoff_id, "handoff_not_current")
        return V2Audit._handoff(audit, handoff_id)

    @staticmethod
    def _handoff_prepare(audit, data, caller, timestamp):
        _require(audit["status"] in {"waiting_maintainer", "maintenance", "reviewing", "awaiting_retest", "priority"},
                 "handoff_not_needed")
        if audit["status"] == "priority":
            _require(audit["priority"]["resolution"] is not None, "final_disposition_pending")
        origin = audit["seen"].get("origin")
        _require(origin is not None and _parse(Thread, origin) == data["thread"]
                 and data["thread"]["project_id"] == audit["project_id"], "original_thread_mismatch")
        _require(data["sender"] != data["target"], "handoff_requires_distinct_target")
        if not data["body"].strip():
            raise APIError("invalid_request")
        previous_id = audit["active_handoff_id"]
        _require(data["supersedes_handoff_id"] == previous_id, "replacement_requires_original_handoff")
        if previous_id:
            original = V2Audit._active_handoff(audit, previous_id)
            _require(any(original[key] != data[key] for key in ("target", "sender", "action_version", "action_id")),
                     "use_existing_handoff")
            original["superseded_at"] = timestamp
        audit["handoffs"].append({**data, "status": "prepared", "created_at": timestamp,
                                  "delivery": None, "acknowledgement": None, "pending": None})
        audit["active_handoff_id"] = data["handoff_id"]

    @staticmethod
    def _comment(handoff, receipt, *, author, parents):
        _require(receipt["thread"] == handoff["thread"]
                 and receipt["author"] == author and receipt["parent_comment_id"] in parents
                 and receipt["comment_id"] not in {receipt["parent_comment_id"], handoff["thread"]["parent_comment_id"]},
                 "original_comment_mismatch")

    @staticmethod
    def _handoff_pending(audit, data, caller, timestamp):
        handoff = V2Audit._active_handoff(audit, data["handoff_id"])
        _require(handoff["status"] in {"prepared", "delivery_unknown", "delivered"}, "handoff_already_acknowledged")
        if handoff["delivery"] is None:
            handoff["status"] = "delivery_unknown"
        handoff["pending"] = {**data, "created_at": timestamp}

    @staticmethod
    def _handoff_sent(audit, data, caller, timestamp):
        handoff = V2Audit._handoff(audit, data["handoff_id"])
        V2Audit._same_action(handoff, data)
        receipt = data["receipt"]
        V2Audit._comment(handoff, receipt, author=handoff["sender"], parents={handoff["thread"]["parent_comment_id"]})
        handoff.update(delivery=receipt, status="delivered", pending=None)

    @staticmethod
    def _same_action(handoff, data):
        _require((handoff["action_id"], handoff["action_version"]) == (data["action_id"], data["action_version"]),
                 "handoff_action_or_version_mismatch")

    @staticmethod
    def _handoff_ack(audit, data, caller, timestamp):
        handoff = V2Audit._handoff(audit, data["handoff_id"])
        _require(handoff["delivery"] is not None, "handoff_delivery_unverified")
        V2Audit._same_action(handoff, data)
        receipt = data["receipt"]
        V2Audit._comment(handoff, receipt, author=handoff["target"], parents={handoff["delivery"]["comment_id"]})
        handoff.update(acknowledgement={**data, "created_at": timestamp}, status="acknowledged", pending=None)
        if audit["status"] == "waiting_maintainer" and audit["active_handoff_id"] == data["handoff_id"]:
            audit["status"] = "maintenance"

    @staticmethod
    def _maintainer_comment(audit, handoff_id, receipt):
        handoff = V2Audit._active_handoff(audit, handoff_id)
        _require(handoff["acknowledgement"] is not None, "maintainer_not_acknowledged")
        parents = {handoff["thread"]["parent_comment_id"], handoff["delivery"]["comment_id"],
                   handoff["acknowledgement"]["receipt"]["comment_id"]}
        V2Audit._comment(handoff, receipt, author=handoff["target"], parents=parents)
        return handoff

    @staticmethod
    def _submit(audit, data, caller, timestamp):
        submissions = audit["submissions"]
        _require(audit["status"] == "maintenance" and len(submissions) < 3, "formal_reviews_closed")
        V2Audit._maintainer_comment(audit, data["handoff_id"], data["receipt"])
        if submissions:
            prior = submissions[-1]
            _require(prior["review"] is not None and prior["review"]["verdict"] == "fail",
                     "previous_review_must_fail")
            _require((data["candidate_version"] != prior["candidate_version"]
                      or data["evidence_revision"] > prior["evidence_revision"])
                     and data["receipt"]["comment_id"] != prior["receipt"]["comment_id"],
                     "new_formal_submission_needs_changed_evidence")
        _require(not any(x["receipt"]["comment_id"] == data["receipt"]["comment_id"] for x in submissions),
                 "submission_comment_already_used")
        submissions.append({**data, "round": len(submissions) + 1, "review": None, "created_at": timestamp})
        audit["status"] = "reviewing"

    def _review(self, audit, data, caller, timestamp):
        self._scope(audit, data)
        _require(audit["status"] == "reviewing", "submission_not_awaiting_review")
        latest = audit["submissions"][-1]
        _require(latest["submission_id"] == data["submission_id"] and latest["review"] is None,
                 "submission_not_current")
        final_failure = latest["round"] == 3 and data["verdict"] == "fail"
        _require((data["proposal"] is not None) == final_failure
                 and (bool(data["remaining"]) == (data["verdict"] == "fail")), "review_evidence_incomplete")
        latest["review"] = {**data, "author": caller.caller_scope, "created_at": timestamp}
        audit["evidence_request"] = None
        if final_failure:
            self._scope(audit, data["proposal"])
            audit["status"] = "priority"
            audit["priority"] = {"priority_id": str(uuid4()), "created_at": timestamp,
                                 "claimed_by": None, "claimed_at": None, "opinions": [], "resolution": None,
                                 "proposal": {**data["proposal"], "revision": 1}}
        else:
            audit["status"] = "maintenance"

    @staticmethod
    def _priority_claim(audit, data, caller, timestamp):
        priority = _priority(audit)
        _require(priority["claimed_by"] is None, "priority_already_claimed")
        priority.update(claimed_by=caller.caller_scope, claimed_at=timestamp)

    @staticmethod
    def _reviewer(priority, caller):
        if priority["claimed_by"] != caller.caller_scope:
            raise APIError("forbidden_scope")

    def _final_opinion(self, audit, data, caller, timestamp):
        self._scope(audit, data)
        priority = _priority(audit)
        self._reviewer(priority, caller)
        proposal = priority["proposal"]
        _require(priority["resolution"] is None and data["seen_disposition_revision"] == proposal["revision"],
                 "disposition_version_changed")
        prior = priority["opinions"][-1] if priority["opinions"] else None
        _require(prior is None or prior["reply"] is not None, "existing_final_opinion_awaits_reply")
        opinion = {**data, "opinion_id": str(uuid4()), "author": caller.caller_scope,
                   "created_at": timestamp, "claimed_at": None, "claimed_by": None, "reply": None}
        priority["opinions"].append(opinion)
        if data["opinion"] == "approve":
            priority["resolution"] = {**proposal, "opinion_id": opinion["opinion_id"],
                                      "author": caller.caller_scope, "created_at": timestamp}

    def _final_reply(self, audit, data, caller, timestamp):
        self._scope(audit, data)
        priority = _priority(audit)
        opinion = _one(priority["opinions"], "opinion_id", data["opinion_id"])
        _require(opinion is not None and opinion["claimed_at"] and opinion["reply"] is None,
                 "final_opinion_not_claimed")
        _require((data["proposal"] is not None) == (data["outcome"] == "corrected"), "correction_needs_proposal")
        if data["proposal"]:
            _require(opinion["opinion"] == "disapprove" and priority["resolution"] is None, "final_already_resolved")
            self._scope(audit, data["proposal"])
            priority["proposal"] = {**data["proposal"], "revision": priority["proposal"]["revision"] + 1}
        opinion["reply"] = {**data, "author": caller.caller_scope, "created_at": timestamp}
        audit["evidence_request"] = None

    def _final_resolve(self, audit, data, caller, timestamp):
        self._scope(audit, data)
        priority = _priority(audit)
        self._reviewer(priority, caller)
        _require(priority["resolution"] is None and data["seen_disposition_revision"] == priority["proposal"]["revision"],
                 "disposition_version_changed")
        latest = priority["opinions"][-1] if priority["opinions"] else None
        _require(latest is not None and latest["opinion_id"] == data["opinion_id"]
                 and latest["opinion"] == "disapprove" and latest["reply"] is not None,
                 "original_final_dispute_unanswered")
        priority["resolution"] = {**data, "revision": priority["proposal"]["revision"] + 1,
                                  "author": caller.caller_scope, "created_at": timestamp}

    def _disposition(self, audit, data, caller, timestamp):
        self._scope(audit, data)
        previous = audit["disposition"]
        retests = audit["retest"]
        if previous is None:
            _require(audit["status"] in {"maintenance", "priority"}, "disposition_not_open")
        else:
            _require(audit["status"] == "awaiting_retest" and data["mode"] == "remediate" and retests
                     and retests[-1]["status"] == "failed"
                     and retests[-1]["disposition_audit_revision"] == previous["audit_revision"]
                     and data["rule_commit"] != previous["rule_commit"], "disposition_not_open")
        priority = audit["priority"]
        receipt = data["receipt"]
        if priority:
            chosen = priority["resolution"]
            _require(chosen is not None and chosen["revision"] == data["disposition_revision"]
                     and chosen["mode"] == data["mode"], "final_disposition_mismatch")
            opinion = _one(priority["opinions"], "opinion_id", chosen["opinion_id"])
            _require(opinion is not None and opinion["claimed_at"], "final_opinion_not_claimed")
            handoff = self._active_handoff(audit, data["handoff_id"])
            _require(handoff["acknowledgement"] is not None, "maintainer_not_acknowledged")
            self._comment(handoff, receipt, author=handoff["sender"],
                          parents={handoff["thread"]["parent_comment_id"], handoff["delivery"]["comment_id"],
                                   handoff["acknowledgement"]["receipt"]["comment_id"]})
        else:
            _require(data["disposition_revision"] is None, "unexpected_final_disposition")
            submissions = audit["submissions"]
            _require(submissions and submissions[-1]["review"]["verdict"] == "pass",
                     "formal_review_not_passed")
            self._maintainer_comment(audit, data["handoff_id"], receipt)
        if data["mode"] == "remediate":
            _require(all(data.get(field) for field in ("rule_commit", "clause_ids", "trigger_condition",
                                                       "expected_action", "success_criterion")),
                     "retest_requirements_incomplete")
            audit["status"] = "awaiting_retest"
        audit["disposition"] = {**data, "author": caller.caller_scope, "created_at": timestamp,
                                "audit_revision": audit["revision"] + 1}

    def _retest(self, audit, data, caller, timestamp):
        self._scope(audit, data)
        disposition = audit["disposition"]
        _require(audit["status"] == "awaiting_retest" and disposition is not None
                 and disposition["mode"] == "remediate", "retest_not_open")
        status = data["status"]
        concluded = status in {"passed", "failed"}
        sample = self._registration(caller, audit["project_id"], data["registration_id"],
                                    None if concluded else data["seen_revision"])
        _require(sample["revision"] == data["seen_revision"], "retest_revision_changed")
        rule = sample["rule"]
        original = audit["seen"]
        _require(sample["sample_kind"] == "natural" and sample["subject_ref"] != original["subject_ref"]
                 and sample["registered_at"] > original["registered_at"]
                 and sample["scene_id"] == original["scene_id"] and sample["goal"] == original["goal"]
                 and rule["repository"] == original["rule"]["repository"]
                 and rule["commit"] == disposition["rule_commit"]
                 and set(disposition["clause_ids"]) <= set(rule["clause_ids"]),
                 "retest_registration_unverified")
        attempt = [x for x in audit["retest"] if x["disposition_audit_revision"] == disposition["audit_revision"]
                   and x["status"] != "loaded"]
        if attempt:
            prior = attempt[-1]
            correction = (sample["registration_id"] == prior["registration_id"]
                          and data["seen_revision"] > prior["seen_revision"])
            _require(concluded and (prior["status"] == "triggered" or correction)
                     and self._continues_sample(caller, sample, prior),
                     "original_retest_sample_required")
        else:
            link = _one(sample.get("retest_links", []), "audit_id", audit["audit_id"])
            _require(link is not None and link["triggered"] == (status != "loaded") and link["evidence_refs"],
                     "retest_trigger_unverified")
        if concluded:
            result = sample.get("result") or {}
            application = sample.get("application") or {}
            _require(sample.get("node", {}).get("reached_at") is not None
                     and application.get("selection") in {"recommended", "other"} and application.get("evidence_refs")
                     and application.get("artifact_version") == sample["artifact_version"]
                     and result.get("outcome") == ("met" if status == "passed" else "not_met")
                     and result.get("artifact_version") == sample["artifact_version"]
                     and result.get("goal_id") == sample["goal"]["goal_id"] and result.get("evidence_refs")
                     and data["receipt"] is not None, "retest_result_unverified")
            self._maintainer_comment(audit, audit["active_handoff_id"], data["receipt"])
        audit["retest"].append({**data, "sample": sample, "author": caller.caller_scope, "created_at": timestamp,
                                "disposition_audit_revision": disposition["audit_revision"]})

    def _continues_sample(self, caller, current, prior):
        if current["subject_ref"] != prior["sample"]["subject_ref"]:
            return False
        while current["registration_id"] != prior["registration_id"]:
            previous = current["previous_registration_id"]
            if previous is None:
                return False
            current = self._registration(caller, current["project_id"], previous)
        return current["revision"] >= prior["seen_revision"]

    def _archive(self, audit, data, caller, timestamp):
        self._scope(audit, data)
        disposition = audit["disposition"]
        _require(audit["status"] in {"maintenance", "priority", "awaiting_retest"} and disposition is not None,
                 "archival_disposition_missing")
        handoff = self._active_handoff(audit, audit["active_handoff_id"])
        _require(handoff["acknowledgement"] is not None, "maintainer_not_acknowledged")
        if disposition["mode"] == "remediate":
            _require(audit["retest"] and audit["retest"][-1]["status"] == "passed"
                     and audit["retest"][-1]["disposition_audit_revision"] == disposition["audit_revision"],
                     "passing_retest_required")
            retest = audit["retest"][-1]
            current = self._registration(caller, audit["project_id"], retest["registration_id"])
            _require(current["revision"] == retest["seen_revision"], "retest_revision_changed")
        receipt = data["receipt"]
        self._comment(handoff, receipt, author=handoff["sender"],
                      parents={handoff["thread"]["parent_comment_id"], handoff["delivery"]["comment_id"],
                               handoff["acknowledgement"]["receipt"]["comment_id"]})
        self._complete(audit, data, caller, timestamp, disposition["mode"])

    @staticmethod
    def _complete(audit, data, caller, timestamp, mode):
        audit["status"] = "completed"
        audit["completion"] = {**data, "mode": mode, "audit_revision": audit["revision"] + 1,
                               "author": caller.caller_scope, "created_at": timestamp}
        audit["evidence_request"] = None

    def _case_revision(self, audit, data, caller, timestamp):
        self._scope(audit, data)
        _require(audit["status"] == "completed" and data["audit_revision"] == audit["completion"]["audit_revision"],
                 "case_needs_effective_audit_revision")
        bank = data["bank_id"]
        revisions = [x for x in audit["cases"] if (x["bank_id"], x["document_id"]) == (bank, data["document_id"])]
        _require(data["case_revision"] == len(revisions) + 1, "case_revision_not_next")
        _require((data["original_sha256"] is not None) == (data["status"] == "completed"),
                 "case_digest_required_for_completion")
        row = {**data, "author": caller.caller_scope, "created_at": timestamp}
        audit["cases"].append(row)
        audit["effective_cases"] = [x for x in audit["effective_cases"]
                                    if (x["bank_id"], x["document_id"]) != (bank, data["document_id"])]
        if data["status"] == "completed":
            audit["effective_cases"].append(row)

    def _require_case_bank(self, caller, project_id, bank):
        if (bank not in self.settings.default_banks.get(project_id, [])
                or bank not in self.settings.service_bank_ids or bank not in caller.bank_ids):
            raise APIError("forbidden_scope")

    def _reassign(self, audit, data, caller, timestamp):
        self._scope(audit, data)
        assignee = self.settings.auditor(audit["project_id"])
        _require(assignee is not None and assignee != audit["assigned_to"] and _requires_attention(audit),
                 "new_configured_auditor_required")
        audit["assigned_to"] = assignee
        audit["claimed_at"] = None
        if audit["status"] == "investigating":
            audit["status"] = "waiting_claim"
