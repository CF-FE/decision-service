"""Bounded service-side polling of ordinary opinions under the current Dot identity."""

import json
import re
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field, model_validator

from .errors import APIError
from .models import StrictModel
from .settings import Name
from .storage import canonical, digest
from .v2_audit_models import Ref, Revision
from .v2_auth import require_project


_PAGE_SIZE = 25
PageLimit = Annotated[int, Field(ge=1, le=_PAGE_SIZE)]


class PollTarget(StrictModel):
    audit_id: Ref
    opinion_id: Ref
    registration_revision: Revision


class ManagedPollInput(StrictModel):
    mode: Literal["preview", "prepare", "execute", "status"]
    view: Literal["projects", "audits", "feedback"] | None = None
    project_id: Name | None = None
    limit: PageLimit | None = None
    cursor: Ref | None = None
    targets: Annotated[list[PollTarget], Field(min_length=1, max_length=_PAGE_SIZE)] | None = None
    idempotency_key: Ref | None = None
    poll_id: Ref | None = None

    @model_validator(mode="after")
    def validate_mode(self):
        supplied = self.model_fields_set - {"mode"}
        if self.mode == "preview":
            allowed = {"view", "limit", "cursor"}
            if self.view in ("audits", "feedback"):
                allowed.add("project_id")
            valid = self.view is not None and (self.view == "projects" or self.project_id is not None)
        elif self.mode == "prepare":
            allowed = {"project_id", "targets", "idempotency_key"}
            if self.targets is None:
                allowed |= {"limit", "cursor"}
            valid = self.project_id is not None
            if self.targets is not None:
                identities = {(target.audit_id, target.opinion_id) for target in self.targets}
                valid = valid and len(identities) == len(self.targets)
        else:
            allowed = {"poll_id"}
            valid = self.poll_id is not None
        if not valid or supplied - allowed:
            raise ValueError("invalid managed poll inputs for mode")
        return self


class ManagedPoll:
    def __init__(self, audits, ledger, settings, list_projects):
        self.audits, self.ledger, self.settings = audits, ledger, settings
        self.store = audits.store
        self.list_projects = list_projects
        with self.store.transaction(write=True) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS v2_managed_polls (
                    id TEXT PRIMARY KEY NOT NULL, actor TEXT NOT NULL, principal TEXT NOT NULL,
                    project_id TEXT NOT NULL, prepare_key TEXT, request_digest TEXT NOT NULL,
                    receipt TEXT NOT NULL, UNIQUE (actor, principal, prepare_key)
                )
            """)

    def call(self, caller, request):
        if not self.settings.workspace_audit_actor(caller):
            raise APIError("forbidden_scope")
        if request.mode == "preview":
            return self._preview(caller, request)
        if request.mode == "prepare":
            return self._prepare(caller, request)
        return self._ticket(caller, request.poll_id, execute=request.mode == "execute")

    def _require_project(self, caller, project_id):
        route = self.settings.audit_route(project_id, self.settings.audit_directory())
        if not route or route["caller_scope"] != caller.caller_scope:
            raise APIError("forbidden_scope")
        if route["source"] == "explicit":
            require_project(caller, project_id, "audit")

    def _authorize_execute(self, project, targets):
        policy = self.settings.managed_poll
        if policy.write_mode == "disabled":
            raise APIError("forbidden_scope", reason_code="managed_poll_writes_disabled")
        if policy.write_mode == "pilot":
            allowed = {(item.audit_id, item.opinion_id, item.registration_revision) for item in policy.targets}
            requested = {(item["audit_id"], item["opinion_id"], item["registration_revision"]) for item in targets}
            if project != policy.project_id or not requested <= allowed:
                raise APIError("forbidden_scope", reason_code="managed_poll_outside_pilot")

    def _preview(self, caller, request):
        limit = request.limit or _PAGE_SIZE
        coverage = self._coverage("preview", request.view)
        if request.view == "projects":
            discovery = self.list_projects(caller)
            projects = [project for project in discovery.pop("projects")
                        if not request.cursor or project["project_id"] > request.cursor]
            page = projects[:limit]
            cursor = page[-1]["project_id"] if len(projects) > limit else None
            coverage["decision_service"]["workspace_directory"] = discovery.get("workspace_directory", {}).get(
                "status", "explicit_only"
            )
            return {**discovery, "view": request.view, "items": page, "next_cursor": cursor, "coverage": coverage}

        project = request.project_id
        self._require_project(caller, project)
        if request.view == "audits":
            page = self.audits.list_audits(caller, project, assigned_to_me=True, pending_only=True,
                                           limit=limit, cursor=request.cursor)
        else:
            page = self.ledger.list_registrations(caller, project, feedback_missing=True, include_due_outcome=True,
                                                  limit=limit, cursor=request.cursor)
            page["items"] = [
                {"registration_id": item["registration_id"], "revision": item["revision"],
                 "scene_id": item["scene_id"], "origin": item.get("origin"),
                 "outstanding_events": [event for event in item["outstanding_events"] if event["due"]],
                 **({"due_outcome": item["due_outcome"]} if "due_outcome" in item else {})}
                for item in page["items"]
            ]
        return {**page, "project_id": project, "view": request.view, "coverage": coverage}

    @staticmethod
    def _coverage(kind, view=None):
        return {"decision_service": {"range": kind, "view": view, "full_audit_scan": False,
                                      "full_feedback_scan": False, "complete_poll_report": False},
                "multica": {"source_identity": "unverified", "original_evidence": "not_checked",
                            "delivery": "not_attempted"}}

    @staticmethod
    def _position(cursor):
        if cursor is None:
            return 0, -1
        match = re.fullmatch(r"opinion:([1-9][0-9]{0,18}):([0-9]{1,19})", cursor)
        if not match:
            raise APIError("invalid_request")
        position = tuple(map(int, match.groups()))
        if max(position) > 2**63 - 1:
            raise APIError("invalid_request")
        return position

    def _automatic_targets(self, conn, caller, project, limit, cursor):
        position = self._position(cursor)
        rows = conn.execute("""
            SELECT a.rowid AS audit_position, opinion.key AS opinion_position, a.id AS audit_id,
                   json_extract(opinion.value, '$.opinion_id') AS opinion_id,
                   revision.revision AS registration_revision
            FROM v2_audits a
            JOIN json_each(a.record, '$.opinions') opinion
            JOIN v2_registration_revisions revision ON (revision.project_id, revision.registration_id, revision.revision)
                = (a.project_id, a.registration_id, json_extract(opinion.value, '$.seen_revision'))
            WHERE a.project_id = ? AND a.pending = 1 AND (a.assigned_to = ? OR a.assigned_to IS NULL)
              AND a.rowid >= ? AND (a.rowid, opinion.key) > (?, ?)
              AND json_extract(opinion.value, '$.claimed_at') IS NULL
              AND revision.revision = json_extract(a.record, '$.seen_revision')
            ORDER BY a.rowid, opinion.key
            LIMIT ?
        """, (project, caller.caller_scope, position[0], *position, limit + 1)).fetchall()
        targets = [{key: row[key] for key in ("audit_id", "opinion_id", "registration_revision")}
                   for row in rows[:limit]]
        next_cursor = None
        if len(rows) > limit:
            edge = rows[limit - 1]
            next_cursor = f"opinion:{edge['audit_position']}:{edge['opinion_position']}"
        return targets, next_cursor

    def _prepare(self, caller, request):
        project = request.project_id
        key = request.idempotency_key
        limit = request.limit or _PAGE_SIZE
        targets = [target.model_dump() for target in request.targets] if request.targets is not None else None
        body_digest = digest([project, targets, limit if targets is None else None, request.cursor])
        owner = caller.caller_scope, caller._oauth_principal
        with self.store.transaction(write=True) as conn:
            self._require_project(caller, project)
            if key is not None:
                previous = conn.execute("""
                    SELECT request_digest, receipt FROM v2_managed_polls
                    WHERE actor = ? AND principal = ? AND prepare_key = ?
                """, (*owner, key)).fetchone()
                if previous is not None:
                    if previous["request_digest"] != body_digest:
                        raise APIError("input_conflict")
                    return json.loads(previous["receipt"])

            next_cursor = None
            if targets is None:
                targets, next_cursor = self._automatic_targets(conn, caller, project, limit, request.cursor)
            else:
                for target in targets:
                    _, _, reason = self._target(conn, caller, project, target)
                    if reason is not None:
                        if reason == "not_assigned":
                            raise APIError("forbidden_scope")
                        if reason == "target_not_found":
                            raise APIError("not_found")
                        raise APIError("revision_conflict", reason_code=reason)

            ticket = {"poll_id": str(uuid4()), "project_id": project, "scope": "opinion_claims", "status": "prepared",
                      "targets": targets, "next_cursor": next_cursor, "results": [],
                      "counts": self._counts(targets, []), "coverage": self._coverage("opinion_claims")}
            conn.execute("INSERT INTO v2_managed_polls VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (ticket["poll_id"], *owner, project, key, body_digest, canonical(ticket)))
        return ticket

    def _target(self, conn, caller, project, target):
        try:
            audit = self.audits._read(conn, project, target["audit_id"])
        except APIError as error:
            if error.code != "not_found":
                raise
            return None, None, "target_not_found"
        if audit["assigned_to"] != caller.caller_scope and audit["assigned_to"] is not None:
            return None, None, "not_assigned"
        opinion = next((item for item in audit["opinions"] if item["opinion_id"] == target["opinion_id"]), None)
        if opinion is None:
            return None, None, "target_not_found"
        if audit["assigned_to"] is None and opinion["claimed_at"] is not None:
            return None, None, "not_assigned"
        registration = conn.execute("""
            SELECT 1 FROM v2_registration_revisions WHERE project_id = ? AND registration_id = ? AND revision = ?
        """, (project, audit["registration_id"], target["registration_revision"])).fetchone()
        if (registration is None or audit["seen_revision"] != target["registration_revision"]
                or opinion["seen_revision"] != target["registration_revision"]):
            return None, None, "registration_revision_mismatch"
        return audit, opinion, None

    def _claim(self, conn, caller, ticket, target):
        project = ticket["project_id"]
        audit, opinion, reason = self._target(conn, caller, project, target)
        if reason is not None:
            return {**target, "status": "unconfirmed", "reason": reason}
        state = "already_claimed" if opinion["claimed_at"] is not None else "newly_claimed"
        if state == "newly_claimed":
            operation = "managed-poll:" + digest([ticket["poll_id"], target["audit_id"], target["opinion_id"]])
            audit = self.audits.claim_poll_opinion(conn, caller, audit, target["opinion_id"], operation)
            opinion = next(item for item in audit["opinions"] if item["opinion_id"] == target["opinion_id"])
        event = next((event for event in reversed(audit["events"])
                      if event["action"] == "claim" and event["created_at"] == opinion["claimed_at"]
                      and event["actor"] == opinion["claimed_by"]
                      and event["data"].get("opinion_id") in (None, opinion["opinion_id"])), None)
        if event is None:
            if state == "newly_claimed":
                raise APIError("unavailable")
            return {**target, "status": "unconfirmed", "reason": "claim_evidence_missing"}
        return {**target, "status": state, "event": {"operation_id": event["operation_id"],
                "audit_revision": event["revision"], "claimed_by": event["actor"], "claimed_at": event["created_at"]}}

    @staticmethod
    def _counts(targets, results):
        new = sum(result["status"] == "newly_claimed" for result in results)
        existing = sum(result["status"] == "already_claimed" for result in results)
        return {"targeted": len(targets), "confirmed": new + existing, "newly_claimed": new,
                "already_claimed": existing, "unconfirmed": len(targets) - new - existing}

    def _ticket(self, caller, poll_id, *, execute):
        with self.store.transaction(write=execute) as conn:
            row = conn.execute("""
                SELECT project_id, receipt FROM v2_managed_polls WHERE id = ? AND actor = ? AND principal = ?
            """, (poll_id, caller.caller_scope, caller._oauth_principal)).fetchone()
            if row is None:
                raise APIError("not_found")
            self._require_project(caller, row["project_id"])
            ticket = json.loads(row["receipt"])
            if execute:
                self._authorize_execute(row["project_id"], ticket["targets"])
                if ticket["status"] == "prepared":
                    results = [self._claim(conn, caller, ticket, target) for target in ticket["targets"]]
                    counts = self._counts(ticket["targets"], results)
                    ticket.update(results=results, counts=counts,
                                  status="incomplete" if counts["unconfirmed"] else "complete")
                    conn.execute("UPDATE v2_managed_polls SET receipt = ? WHERE id = ?", (canonical(ticket), poll_id))
        return ticket
