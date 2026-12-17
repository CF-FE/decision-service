import json
import re
from contextlib import closing
from datetime import datetime, timedelta, timezone
from heapq import merge
from itertools import islice
from typing import Annotated, Literal, Self

from fastapi import Depends, Query, Response
from pydantic import AfterValidator, Field, StringConstraints, model_validator

from .errors import APIError
from .models import MulticaOrigin, Revision, StrictModel, Version
from .project_rules import stable_id
from .settings import Caller, Name
from .storage import canonical
from .guard_import import SCHEMA as GUARD_SCHEMA
from .v2_auth import require_audit_read, require_project
from .v2_cases import verify_case_reference
from .v2_metrics import summarize
from .v2_outcome_projection import RegistrationOutcomeStatus, registration_outcomes
from .v2_registration_archive import ARCHIVED_REGISTRATION_SQL, REGISTRATION_ARCHIVE_SCHEMA
from .v2_result_reports import add_result_report_counts, result_reports
from .v2_review_opinions import ReviewOpinion, latest_review_opinions

Kind = Literal["application", "result"]
RegistrationArchiveScope = Literal["current", "archived"]
RegistrationID = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._~-]{0,127}$")]
_REGISTRATION_ACTIVE_AGE = timedelta(days=7)
_COVER_REQUIREMENTS = frozenset({
    "approved-source", "original-version", "sample-version", "actual-160px",
    "same-source-proof", "independent-review", "series-reference", "mandatory-check-outcome",
})
_NATIVE_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"


def timestamp(value: str) -> str:
    if not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)",
        value,
    ):
        raise ValueError("Timestamp must include time and offset")
    try:
        instant = datetime.fromisoformat(value).astimezone(timezone.utc)
    except OverflowError as exc:
        raise ValueError("Timestamp outside supported range") from exc
    return instant.isoformat(timespec="microseconds").replace("+00:00", "Z")


Timestamp = Annotated[str, AfterValidator(timestamp)]
Evidence = Annotated[list[Name], Field(min_length=1)]


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def registration_archive_cutoff(as_of: str) -> str:
    return timestamp((datetime.fromisoformat(as_of) - _REGISTRATION_ACTIVE_AGE).isoformat())


def archive_query(as_of, scope, viewed_at):
    if viewed_at is not None and (scope is None or viewed_at > as_of):
        raise APIError("invalid_request")
    if scope is None:
        return None
    viewed_at = viewed_at or as_of
    try:
        return registration_archive_cutoff(viewed_at), viewed_at, viewed_at
    except OverflowError as exc:
        raise APIError("invalid_request") from exc


class Subject(StrictModel):
    task_id: Name
    unit_id: Name
    unit_id_source: Literal["native", "adapter"]


class Rule(StrictModel):
    repository: Name
    commit: Name
    clause_ids: list[Name]


class Goal(StrictModel):
    goal_id: Name
    criterion: Name


class Candidate(StrictModel):
    candidate_id: Name
    description: Name
    eligible: bool
    reason: Name | None


class Decision(StrictModel):
    path: Literal["needs_evidence", "blocked", "rule", "service"]
    selected_candidate_id: Name | None
    decision_id: Name | None
    request_id: Name | None


class Node(StrictModel):
    node_id: Name
    recheck_at: Timestamp | None
    recheck_condition: Name
    reached_at: Timestamp | None
    evidence_refs: list[Name]

    @model_validator(mode="after")
    def check_evidence(self) -> Self:
        if self.reached_at and not self.evidence_refs:
            raise ValueError("A reached node requires evidence")
        return self


class ExpectedEvent(StrictModel):
    kind: Kind
    event_id: Name


class FeedbackPointer(ExpectedEvent):
    revision: Revision
    receipt_id: Name


class Observation(StrictModel):
    event_id: Name
    revision: Revision
    observed_at: Timestamp
    artifact_version: Name
    evidence_refs: Evidence


class Application(Observation):
    selection: Literal["recommended", "other", "unknown"]
    effective_candidate_id: Name | None


class Result(Observation):
    goal_id: Name
    outcome: Literal["met", "not_met", "pending", "unknown"]


class Action(StrictModel):
    occurred_at: Timestamp
    evidence_refs: Evidence


class CaseReference(StrictModel):
    bank_id: Name
    document_id: Name
    audit_id: Name
    audit_revision: Revision
    case_revision: Revision
    original_sha256: Name = Field(pattern=r"^[0-9a-f]{64}$")
    evidence_refs: Evidence
    applied_effect: Name


class RetestLink(StrictModel):
    audit_id: Name
    triggered: bool
    evidence_refs: list[Name]


class Registration(StrictModel):
    schema_version: Version
    registration_id: RegistrationID
    revision: Revision
    scene_id: Name
    registered_at: Timestamp
    sample_kind: Literal["natural", "exercise"]
    subject_ref: Subject
    previous_registration_id: RegistrationID | None
    rule: Rule
    goal: Goal
    assignee: Name
    artifact_version: Name
    evidence_refs: list[Name]
    missing_evidence: list[Name]
    candidates: list[Candidate]
    decision: Decision
    node: Node
    expected_events: Annotated[list[ExpectedEvent], Field(max_length=2)]
    feedback: Annotated[list[FeedbackPointer], Field(max_length=2)]
    application: Application | None
    result: Result | None
    evidence_ready_at: Timestamp | None
    first_effective_action: Action | None
    case_refs: list[CaseReference]
    origin: MulticaOrigin | None = None
    retest_links: list[RetestLink] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_snapshot(self) -> Self:
        candidates = {candidate.candidate_id: candidate.eligible for candidate in self.candidates}
        if len(candidates) != len(self.candidates):
            raise ValueError("Duplicate candidate")
        eligible = {key for key, value in candidates.items() if value}
        decision = self.decision
        if bool(decision.decision_id) != bool(decision.request_id) or (
            decision.decision_id and decision.path != "service"
        ):
            raise ValueError("A service decision needs both references")
        if decision.selected_candidate_id is not None and decision.selected_candidate_id not in eligible:
            raise ValueError("Selection must be eligible")
        if decision.path in ("needs_evidence", "blocked") and decision.selected_candidate_id is not None:
            raise ValueError("Blocked selection cannot recommend a candidate")
        if decision.path == "rule" and eligible != {decision.selected_candidate_id}:
            raise ValueError("Rule selection needs exactly one eligible candidate")
        if decision.path == "needs_evidence" and not self.missing_evidence:
            raise ValueError("Missing evidence must be recorded")
        if decision.path in ("rule", "service") and self.missing_evidence:
            raise ValueError("A selection requires ready evidence")

        expected = {event.kind: event.event_id for event in self.expected_events}
        feedback = {event.kind: event for event in self.feedback}
        if len(expected) != len(self.expected_events) or len(set(expected.values())) != len(expected):
            raise ValueError("Expected event kinds and IDs must be unique")
        if len(feedback) != len(self.feedback) or (feedback and not decision.decision_id):
            raise ValueError("Feedback requires a service decision and unique kinds")
        for kind, event in feedback.items():
            if event.event_id != expected.get(kind):
                raise ValueError("Feedback must match the expected event")

        for kind, observed in (("application", self.application), ("result", self.result)):
            if observed is None:
                continue
            if observed.event_id != expected.get(kind) or observed.artifact_version != self.artifact_version:
                raise ValueError("Observation must match the expected event and artifact")
            if kind in feedback and observed.revision != feedback[kind].revision:
                raise ValueError("Observation and feedback revisions must agree")
            if observed.observed_at < self.registered_at:
                raise ValueError("Observation precedes registration")
        if self.application:
            actual = self.application.effective_candidate_id
            selected = decision.selected_candidate_id
            selection = self.application.selection
            if ((selection == "recommended" and (actual is None or actual != selected))
                    or (selection == "other" and (actual is None or actual == selected))):
                raise ValueError("Application selection conflicts with the actual candidate")
        if self.node.reached_at and self.node.reached_at < self.registered_at:
            raise ValueError("Node precedes registration")
        if self.result and (self.result.goal_id != self.goal.goal_id or (
            self.result.outcome in ("met", "not_met") and (
                self.node.reached_at is None or self.node.reached_at > self.result.observed_at
            )
        )):
            raise ValueError("Result must match the goal and reached node")
        if self.first_effective_action and (self.evidence_ready_at is None
                or self.first_effective_action.occurred_at < self.evidence_ready_at):
            raise ValueError("Action requires evidence ready at or before the action")
        if len({link.audit_id for link in self.retest_links}) != len(self.retest_links) or any(
            link.triggered and not link.evidence_refs for link in self.retest_links
        ):
            raise ValueError("Retest links need unique audit IDs and trigger evidence")
        return self


class V2Ledger:
    def __init__(self, store, settings):
        self.store = store
        self.settings = settings
        self.service_banks = set(settings.service_bank_ids)

    def initialize(self):
        with closing(self.store.connect()) as conn:
            conn.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS v2_registrations (
                    project_id TEXT NOT NULL,
                    registration_id TEXT NOT NULL,
                    owner_scope TEXT NOT NULL,
                    scene_id TEXT NOT NULL,
                    registered_at TEXT NOT NULL,
                    sample_kind TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    unit_id TEXT NOT NULL,
                    goal_id TEXT NOT NULL,
                    previous_registration_id TEXT,
                    root_registration_id TEXT NOT NULL,
                    latest_revision INTEGER NOT NULL,
                    PRIMARY KEY (project_id, registration_id),
                    FOREIGN KEY (project_id, previous_registration_id)
                        REFERENCES v2_registrations(project_id, registration_id)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS v2_registration_roots
                    ON v2_registrations(project_id, scene_id, sample_kind, task_id, unit_id, goal_id)
                    WHERE previous_registration_id IS NULL;
                CREATE INDEX IF NOT EXISTS v2_registration_time
                    ON v2_registrations(project_id, registered_at, registration_id);
                CREATE INDEX IF NOT EXISTS v2_registration_metrics
                    ON v2_registrations(project_id, sample_kind, scene_id, goal_id);
                CREATE TABLE IF NOT EXISTS v2_registration_revisions (
                    project_id TEXT NOT NULL,
                    registration_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    received_at TEXT NOT NULL,
                    body TEXT NOT NULL,
                    PRIMARY KEY (project_id, registration_id, revision),
                    FOREIGN KEY (project_id, registration_id)
                        REFERENCES v2_registrations(project_id, registration_id)
                );
                CREATE TABLE IF NOT EXISTS v2_registration_result_reporters (
                    project_id TEXT NOT NULL,
                    registration_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    caller_scope TEXT NOT NULL,
                    PRIMARY KEY (project_id, registration_id, revision),
                    FOREIGN KEY (project_id, registration_id, revision)
                        REFERENCES v2_registration_revisions(project_id, registration_id, revision)
                );
            """ + REGISTRATION_ARCHIVE_SCHEMA + GUARD_SCHEMA + "COMMIT;")

    def mount(self, app, authenticate):
        Auth = Annotated[Caller, Depends(authenticate)]
        path = "/v2/projects/{project_id}/registrations"

        @app.get("/v2/projects/{project_id}/guard-references/{decision_id}")
        def guard_reference(project_id: str, decision_id: str, caller: Auth, response: Response):
            response.headers["Cache-Control"] = "no-store"
            return self.get_guard_reference(caller, project_id, decision_id)

        @app.get("/v2/archived-registrations")
        def archived_registrations(caller: Auth, scene_query: str | None = None,
                                   review_status: ReviewOpinion | None = None,
                                   outcome_status: RegistrationOutcomeStatus | None = None,
                                   feedback_missing: bool | None = None,
                                   sample_kind: Literal["natural", "exercise"] | None = None,
                                   limit: Annotated[int, Query(ge=1, le=100)] = 50,
                                   cursor: str | None = None, archive_as_of: Timestamp | None = None):
            return self.list_archived_registrations(caller, scene_query=scene_query, sample_kind=sample_kind,
                                                   feedback_missing=feedback_missing, review_status=review_status,
                                                   outcome_status=outcome_status,
                                                   cursor=cursor, limit=limit, archive_as_of=archive_as_of)

        @app.post(path)
        def register(project_id: str, body: Registration, caller: Auth):
            return self.register(caller, project_id, body)

        @app.post(path + "/{registration_id}/cover-evidence")
        def supplement_cover_evidence(project_id: str, registration_id: RegistrationID, body: Registration,
                                      caller: Auth):
            if (body.registration_id, body.revision) != (registration_id, 2):
                raise APIError("invalid_request")
            return self.register(caller, project_id, body, cover_evidence=True)

        @app.get(path)
        def registrations(project_id: str, caller: Auth, scene_id: str | None = None,
                          scene_query: str | None = None,
                          review_status: ReviewOpinion | None = None,
                          outcome_status: RegistrationOutcomeStatus | None = None,
                          feedback_missing: bool | None = None,
                          limit: Annotated[int, Query(ge=1, le=100)] = 50,
                          cursor: RegistrationID | None = None,
                          archive_scope: RegistrationArchiveScope | None = None,
                          archive_as_of: Timestamp | None = None,
                          sample_kind: Literal["natural", "exercise"] | None = None):
            return self.list_registrations(caller, project_id, scene_id=scene_id, limit=limit,
                                           cursor=cursor, feedback_missing=feedback_missing,
                                           sample_kind=sample_kind, scene_query=scene_query, review_status=review_status,
                                           outcome_status=outcome_status,
                                           archive_scope=archive_scope, archive_as_of=archive_as_of)

        @app.get(path + "/{registration_id}")
        def registration(project_id: str, registration_id: RegistrationID, caller: Auth,
                         revision: Annotated[int, Query(gt=0, le=2**63 - 1)] | None = None):
            return self.get_registration(caller, project_id, registration_id, revision=revision, include_review=True)

        @app.get(path + "/{registration_id}/result-reports")
        def registration_result_reports(project_id: str, registration_id: RegistrationID, caller: Auth,
                                        registration_revision: Annotated[int, Query(gt=0, le=2**63 - 1)] | None = None,
                                        limit: Annotated[int, Query(ge=1, le=100)] = 50,
                                        cursor: str | None = None):
            self._require_read(caller, project_id)
            key = project_id, registration_id
            with self.store.transaction() as conn:
                row = self._registration_row(conn, *key, revision=registration_revision)
                if row is None:
                    raise APIError("not_found")
                return result_reports(conn, key, row, limit=limit, cursor=cursor)

        @app.get("/v2/projects/{project_id}/metrics")
        def metrics(project_id: str, caller: Auth, start: Timestamp, end: Timestamp,
                    scene_id: str | None = None, goal_id: str | None = None, scene_query: str | None = None):
            return self.metrics(caller, project_id, start=start, end=end, scene_id=scene_id, goal_id=goal_id,
                                scene_query=scene_query)

    @staticmethod
    def _open_selection(data):
        return (data["decision"]["path"] == "service"
                and data["decision"]["selected_candidate_id"] is None
                and not any(data[k] for k in ("application", "first_effective_action", "result", "feedback"))
                and data["node"]["reached_at"] is None)

    def check_recovery(self, conn, caller, project_id, registration_id, record, request):
        """Return True for an already claimed recovery. Never replay uncertain provider work."""
        require_project(caller, project_id, "register", self.settings)
        row = self._registration_row(conn, project_id, registration_id)
        if row is None or row["owner_scope"] != caller.caller_scope:
            raise APIError("not_found")
        data = json.loads(row["body"])
        link = data["decision"]
        if (link["decision_id"], link["request_id"]) != (record["decision_id"], record["request_id"]):
            raise APIError("revision_conflict")
        context = request.get("context") or {}
        facts = context.get("facts")
        if (not isinstance(facts, dict) or context.get("scene") != data["scene_id"]
                or facts.get("target_version") != data["artifact_version"]
                or {choice["candidate_id"] for choice in request.get("choices") or []} !=
                   {c["candidate_id"] for c in data["candidates"] if c["eligible"]}):
            raise APIError("revision_conflict")
        attempts = record["attempts"]
        if len(attempts) == 2 and attempts[-1].get("recovery_registration_id") == registration_id:
            return True
        retrieval = record["retrieval"]
        if not (
            self._open_selection(data) and len(attempts) == 1 and attempts[0]["status"] == "complete"
            and record["status"] == "complete" and record["disposition"] == "unavailable"
            and record["reason_codes"] == ["decision_budget_exhausted"]
            and record["decision_model"]["status"] == "not_invoked"
            and retrieval["status"] == "failed" and retrieval["banks"] and not retrieval["evidence"]
            and all(b["status"] == "failed" and b.get("reason_code") == "hindsight_timeout"
                    for b in retrieval["banks"])
            and all(record.get(key) is None for key in ("candidate_id", "parameters", "answer", "usage"))
            and not self.store.related_feedback(conn, record["decision_id"])
        ):
            raise APIError("revision_conflict")
        return False

    def _recovered_selection(self, conn, previous, data):
        # _verify_references has already checked scope, project, subject, IDs,
        # successful disposition and exact candidate against the decision.
        selected = data["decision"]["selected_candidate_id"]
        decision_id = previous["decision"]["decision_id"]
        if not decision_id or not selected or not self._open_selection(previous):
            return False
        expected = {**previous, "revision": previous["revision"] + 1,
                    "decision": {**previous["decision"], "selected_candidate_id": selected}}
        if data != expected:
            return False
        row = conn.execute("SELECT record FROM decisions WHERE id=?", (decision_id,)).fetchone()
        attempts = json.loads(row["record"])["attempts"]
        return (len(attempts) == 2 and attempts[-1].get("recovery_registration_id") == data["registration_id"]
                and not self.store.related_feedback(conn, decision_id))

    def register(self, caller, project_id, body: Registration, *, cover_evidence=False):
        require_project(caller, project_id, "register", self.settings)
        if body.origin is not None and (
            body.origin.project_id != project_id or body.origin.issue_id != body.subject_ref.task_id
        ):
            raise APIError("invalid_request")
        data = body.model_dump()
        try:
            encoded = canonical(data)
            encoded.encode("utf-8")
        except (ValueError, UnicodeError):
            raise APIError("invalid_request") from None
        as_of = now()
        key = (project_id, body.registration_id)
        with self.store.transaction(write=True) as conn:
            require_project(caller, project_id, "register", self.settings)
            current = self._registration_row(conn, *key)
            if current is not None and current["owner_scope"] != caller.caller_scope:
                raise APIError("not_found")
            if cover_evidence:
                self._check_cover_evidence(conn, caller, key, data)
            self._verify_references(conn, caller, project_id, data)
            prior = self._registration_row(conn, *key, revision=body.revision)
            if prior is not None:
                if prior["body"] != encoded:
                    raise APIError("revision_conflict")
                return {"registration": self._project(conn, prior, as_of, caller), "duplicate": True}
            if body.revision != (1 if current is None else current["revision"] + 1):
                raise APIError("revision_conflict")

            previous = json.loads(current["body"]) if current is not None else None
            if previous is None:
                for case in data["case_refs"]:
                    verify_case_reference(conn, caller, case)
                self._insert_registration(conn, caller, project_id, body)
            else:
                if not cover_evidence and not self._recovered_selection(conn, previous, data):
                    self._check_update(previous, data)
                conn.execute("""
                    UPDATE v2_registrations SET latest_revision = ?
                    WHERE project_id = ? AND registration_id = ?
                """, (body.revision, *key))
            conn.execute("""
                INSERT INTO v2_registration_revisions
                    (project_id, registration_id, revision, received_at, body)
                VALUES (?, ?, ?, ?, ?)
            """, (*key, body.revision, as_of, encoded))
            if data["result"] is not None and (previous is None or previous["result"] != data["result"]):
                conn.execute("INSERT INTO v2_registration_result_reporters VALUES (?, ?, ?, ?)",
                             (*key, body.revision, caller.caller_scope))
            row = self._registration_row(conn, *key)
            return {"registration": self._project(conn, row, as_of, caller), "duplicate": False}

    def _check_cover_evidence(self, conn, caller, key, data):
        # Only the enrolled native reporter can attest a completed evidence
        # chain. The adapter reads the comment authors and hashes the PNG bytes.
        project_id, registration_id = key
        window = next((window for window in self.settings.outcome_windows
                       if (window.project_id, window.caller_scope, window.scene_id, window.sample_kind) ==
                       (project_id, caller.caller_scope, "cover.internal_review", "natural")), None)
        if window is None or not caller._program_authenticated or caller._oauth_principal is not None:
            raise APIError("forbidden_scope")
        row = self._registration_row(conn, *key, revision=1)
        if row is None or row["owner_scope"] != caller.caller_scope:
            raise APIError("not_found")
        previous = json.loads(row["body"])
        candidates = previous["candidates"]
        origin = previous["origin"]
        missing = set(previous["missing_evidence"])
        boundary = timestamp(window.active_after.isoformat())
        if (
            data["revision"] != 2 or origin is None
            or previous["scene_id"] != "cover.internal_review" or previous["sample_kind"] != "natural"
            or previous["registered_at"] < boundary or row["received_at"] < boundary
            or previous["decision"]["path"] != "needs_evidence"
            or not missing or not missing <= _COVER_REQUIREMENTS
            or len(candidates) != 1 or candidates[0]["candidate_id"] != "revise" or candidates[0]["eligible"]
            or any(previous[field] for field in ("expected_events", "feedback", "application",
                                                "result", "first_effective_action"))
        ):
            raise APIError("revision_conflict")
        target = conn.execute("""
            SELECT registration_revision FROM v2_decision_outcome_targets
            WHERE project_id = ? AND registration_id = ?
        """, key).fetchone()
        if target is None or target["registration_revision"] != 1:
            raise APIError("revision_conflict")

        original = previous["evidence_refs"]
        refs = data["evidence_refs"]
        added = refs[len(original):]
        comment = re.compile(re.escape(f"multica:{origin['instance_id']}:{origin['issue_id']}:comment:")
                             + _NATIVE_UUID)
        comments = [ref for ref in added if comment.fullmatch(ref)]
        hashes = [ref for ref in added if re.fullmatch(r"sha256:[0-9a-f]{64}", ref)]
        attachments = [ref for ref in added if re.fullmatch(r"attachment:" + _NATIVE_UUID, ref)]
        if (
            refs[:len(original)] != original or len(set(added)) != len(added) or set(original).intersection(added)
            or len(comments) < 4 or len(hashes) < 3 or len(added) != len(comments) + len(hashes) + len(attachments)
        ):
            raise APIError("invalid_request")
        expected = {
            **previous,
            "revision": 2,
            "missing_evidence": [],
            "candidates": [{**candidates[0], "eligible": True, "reason": None}],
            "decision": {"path": "rule", "selected_candidate_id": "revise", "decision_id": None, "request_id": None},
            "evidence_refs": refs,
            "expected_events": [
                {"kind": kind, "event_id": stable_id(kind, registration_id)} for kind in ("application", "result")
            ],
        }
        if data != expected:
            raise APIError("revision_conflict")

    @staticmethod
    def _registration_row(conn, project_id, registration_id, *, revision=None):
        return conn.execute("""
            SELECT r.project_id, r.owner_scope, r.root_registration_id, r.latest_revision,
                   v.revision, v.received_at, v.body
            FROM v2_registrations r
            JOIN v2_registration_revisions v
              ON (v.project_id, v.registration_id, v.revision) =
                 (r.project_id, r.registration_id, COALESCE(?, r.latest_revision))
            WHERE r.project_id = ? AND r.registration_id = ?
        """, (revision, project_id, registration_id)).fetchone()

    @staticmethod
    def _latest_registration_rows(conn, project_id, registration_ids, *, archive_window=None):
        archived = f"({ARCHIVED_REGISTRATION_SQL})" if archive_window is not None else "NULL"
        return {row["registration_id"]: row for row in conn.execute(f"""
            SELECT r.registration_id, v.revision, v.body, {archived} AS archived
            FROM v2_registrations AS r
            JOIN v2_registration_revisions AS v
              ON (v.project_id, v.registration_id, v.revision) =
                 (r.project_id, r.registration_id, r.latest_revision)
            WHERE r.project_id = ? AND r.registration_id IN (SELECT value FROM json_each(?))
        """, (*(archive_window or ()), project_id, canonical(registration_ids)))}

    @staticmethod
    def _check_update(previous, data):
        frozen = ("scene_id", "registered_at", "sample_kind", "subject_ref", "previous_registration_id",
                  "rule", "goal", "artifact_version", "evidence_refs", "missing_evidence",
                  "candidates", "case_refs", "expected_events", "origin", "retest_links")
        previous_decision = previous["decision"]
        decision = data["decision"]
        if (any(previous[field] != data[field] for field in frozen)
                or previous_decision["path"] != decision["path"]
                or (previous_decision["decision_id"] and previous_decision != decision)
                or (decision["path"] != "service" and previous_decision != decision)
                or previous["node"]["node_id"] != data["node"]["node_id"]):
            raise APIError("revision_conflict")
        if previous["node"]["reached_at"] and not data["node"]["reached_at"]:
            # A changed occurrence can be recorded with its new time and evidence.
            raise APIError("revision_conflict")
        for kind in ("application", "result"):
            old, updated = previous[kind], data[kind]
            if old is not None and (updated is None or
                    (updated != old and updated["revision"] <= old["revision"])):
                raise APIError("revision_conflict")
        pointers = {event["kind"]: event for event in data["feedback"]}
        for prior in previous["feedback"]:
            kind = prior["kind"]
            pointer = pointers.get(kind)
            if pointer is None:
                # The adapter can record newer native evidence before v1
                # confirms that revision. Leave that expected receipt open.
                observation = data[kind]
                if observation is None or observation["revision"] <= prior["revision"]:
                    raise APIError("revision_conflict")
            elif pointer["revision"] < prior["revision"]:
                raise APIError("revision_conflict")

    def _insert_registration(self, conn, caller, project_id, body):
        root = body.registration_id
        if body.previous_registration_id:
            previous = self._registration_row(conn, project_id, body.previous_registration_id)
            if previous is None or previous["owner_scope"] != caller.caller_scope:
                raise APIError("not_found")
            current = json.loads(previous["body"])
            if (current["scene_id"] != body.scene_id or current["sample_kind"] != body.sample_kind
                    or current["subject_ref"] != body.subject_ref.model_dump()
                    or current["goal"] != body.goal.model_dump()
                    or current["node"]["node_id"] != body.node.node_id
                    or current["registered_at"] > body.registered_at):
                raise APIError("revision_conflict")
            root = previous["root_registration_id"]
        elif conn.execute("""
            SELECT 1 FROM v2_registrations
            WHERE project_id = ? AND scene_id = ? AND sample_kind = ? AND task_id = ? AND unit_id = ?
              AND goal_id = ? AND previous_registration_id IS NULL
        """, (project_id, body.scene_id, body.sample_kind, body.subject_ref.task_id,
              body.subject_ref.unit_id, body.goal.goal_id)).fetchone():
            raise APIError("revision_conflict")

        conn.execute("""
            INSERT INTO v2_registrations (project_id, registration_id, owner_scope, scene_id, registered_at,
                sample_kind, task_id, unit_id, goal_id, previous_registration_id, root_registration_id,
                latest_revision)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
        """, (project_id, body.registration_id, caller.caller_scope, body.scene_id, body.registered_at,
              body.sample_kind, body.subject_ref.task_id, body.subject_ref.unit_id, body.goal.goal_id,
              body.previous_registration_id, root))

    def _verify_references(self, conn, caller, project_id, data):
        banks = self.service_banks.intersection(caller.bank_ids)
        if any(case["bank_id"] not in banks for case in data["case_refs"]):
            raise APIError("forbidden_scope")
        decision = data["decision"]
        decision_id = decision["decision_id"]
        if decision_id is None:
            return
        if project_id not in caller.project_ids:
            raise APIError("not_found")
        row = conn.execute("""
            SELECT frozen, record FROM decisions
            WHERE project_id = ? AND scope = ? AND id = ? AND request_id = ?
        """, (project_id, caller.caller_scope, decision_id, decision["request_id"])).fetchone()
        if row is None:
            raise APIError("not_found")
        frozen = json.loads(row["frozen"])
        subject = frozen["request"].get("subject_ref") or {}
        if (not set(frozen["bank_ids"]) <= banks
                or any(subject.get(key) != value for key, value in data["subject_ref"].items())):
            raise APIError("not_found")
        record = json.loads(row["record"])
        recovery = record["attempts"][-1].get("recovery_registration_id")
        if recovery and recovery != data["registration_id"]:
            raise APIError("revision_conflict")
        if decision["selected_candidate_id"] is not None and (
            decision["selected_candidate_id"] != record["candidate_id"]
            or record["disposition"] != "suggested"
            or record["status"] != "complete"
        ):
            raise APIError("invalid_request")

        for pointer in data["feedback"]:
            receipt = conn.execute("""
                SELECT f.body FROM feedback f
                JOIN feedback_decisions fd ON fd.receipt_id = f.receipt_id
                WHERE fd.decision_id = ? AND f.scope = ? AND f.project_id = ?
                  AND f.receipt_id = ? AND f.event_id = ? AND f.revision = ?
            """, (decision_id, caller.caller_scope, project_id, pointer["receipt_id"],
                  pointer["event_id"], pointer["revision"])).fetchone()
            if receipt is None:
                raise APIError("not_found")
            event = json.loads(receipt["body"])
            if (event["kind"] != pointer["kind"] or any(event["subject_ref"].get(key) != value
                    for key, value in data["subject_ref"].items())):
                raise APIError("not_found")
            if pointer["kind"] == "application" and data["application"] and (
                data["application"]["effective_candidate_id"] != event["payload"]["effective_candidate_id"]
            ):
                raise APIError("invalid_request")

    def _project(self, conn, row, as_of, caller, *, data=None):
        if data is None:
            data = json.loads(row["body"])
        readable_banks = (self.service_banks.intersection(caller.bank_ids)
                          if row["project_id"] in caller.project_ids else set())
        data["case_refs"] = [case for case in data["case_refs"] if case["bank_id"] in readable_banks]
        project_id = row["project_id"]
        accepted = []
        for pointer in data["feedback"]:
            latest = conn.execute("""
                SELECT max(revision) FROM feedback
                WHERE scope = ? AND project_id = ? AND event_id = ?
            """, (row["owner_scope"], project_id, pointer["event_id"])).fetchone()[0]
            accepted.append({**pointer, "is_current": latest == pointer["revision"]})
        received = {item["kind"] for item in accepted if item["is_current"]}
        if data["decision"]["path"] != "service":
            received.update(kind for kind in ("application", "result") if data[kind] is not None)
        node = data["node"]
        due = (node["reached_at"] is not None or
               (node["recheck_at"] is not None and node["recheck_at"] <= as_of))
        outstanding = [{**event, "due": due} for event in data["expected_events"]
                       if event["kind"] not in received]
        return {**data, "project_id": project_id, "received_at": row["received_at"],
                "accepted_feedback": accepted, "outstanding_events": outstanding}

    def _require_read(self, caller, project_id):
        require_audit_read(caller, project_id, self.settings)

    def get_guard_reference(self, caller, project_id, decision_id):
        self._require_read(caller, project_id)
        with self.store.transaction() as conn:
            row = conn.execute("SELECT body FROM guard_references WHERE project_id=? AND decision_id=?",
                               (project_id, decision_id)).fetchone()
        if row is None:
            raise APIError("not_found")
        return {"reference": json.loads(row["body"]), "grants_execution": False}

    @staticmethod
    def _linked_decision(conn, row, item):
        # Follow only a server-verified registration. Never accept caller-supplied v1 lookup keys here.
        ref = item["decision"]
        decision = conn.execute("""
            SELECT status, json_extract(record, '$.disposition') AS disposition,
                   json_extract(record, '$.candidate_id') AS candidate,
                   json_extract(frozen, '$.request.subject_ref') AS subject
            FROM decisions WHERE id=? AND request_id=? AND scope=? AND project_id=?
        """, (ref["decision_id"], ref["request_id"], row["owner_scope"], row["project_id"])).fetchone()
        if not decision or not decision["subject"]:
            return None
        subject = json.loads(decision["subject"])
        if not item["subject_ref"] or any(subject.get(k) != v for k, v in item["subject_ref"].items()):
            return None
        selected = ref["selected_candidate_id"]
        if selected is not None and (decision["candidate"] != selected or decision["status"] != "complete"
                                     or decision["disposition"] != "suggested"):
            return None
        if (decision["status"] not in {"complete", "processing", "unknown"}
                or decision["disposition"] not in {None, "suggested", "unavailable", "needs_replan",
                                                    "needs_review", "abstain"}):
            return None
        return {"decision_id": ref["decision_id"], "status": decision["status"],
                "disposition": decision["disposition"], "grants_execution": False}

    def get_registration(self, caller, project_id, registration_id, *, revision=None, include_review=False):
        self._require_read(caller, project_id)
        with self.store.transaction() as conn:
            row = self._registration_row(conn, project_id, registration_id, revision=revision)
            if row is None:
                raise APIError("not_found")
            item = self._project(conn, row, now(), caller)
            if item["decision"]["decision_id"]:
                item["linked_decision"] = self._linked_decision(conn, row, item)
            if include_review:
                self._add_review_opinions(conn, caller, project_id, [item], detail=True)
                if row["revision"] == row["latest_revision"]:
                    outcomes = registration_outcomes(conn, project_id, {registration_id: item})
                    item.update(outcomes[registration_id])
            return item

    @staticmethod
    def _add_review_opinions(conn, caller, project_id, items, *, detail=False, opinions=None):
        if "review" not in caller.v2_grants.get(project_id, ()):
            return
        if opinions is None:
            targets = [{"registration_id": item["registration_id"], "revision": item["revision"]} for item in items]
            opinions = latest_review_opinions(conn, project_id, caller.caller_scope, targets)
        for item in items:
            latest = opinions.get(item["registration_id"])
            item["review_opinion"] = latest["opinion"] if latest else None
            if detail:
                item["review_reason"] = latest["reason"] if latest else None

    def list_registrations(self, caller, project_id, *, scene_id=None, limit=50, cursor=None,
                           feedback_missing=None, sample_kind=None, scene_query=None, review_status=None,
                           outcome_status=None, include_due_outcome=False, archive_scope=None, archive_as_of=None):
        self._require_read(caller, project_id)
        if review_status is not None:
            require_project(caller, project_id, "review")
        if not 1 <= limit <= 100:
            raise APIError("invalid_request")
        as_of = now()
        archive_window = archive_query(as_of, archive_scope, archive_as_of)
        page = {}
        with self.store.transaction() as conn:
            opinions = latest_review_opinions(conn, project_id, caller.caller_scope) if review_status else None
            after = ("~", "~") if archive_scope == "archived" else ("", "")
            if cursor is not None:
                anchor = conn.execute("""
                    SELECT registered_at FROM v2_registrations WHERE project_id = ? AND registration_id = ?
                """, (project_id, cursor)).fetchone()
                if anchor is None:
                    raise APIError("invalid_request")
                after = (anchor["registered_at"], cursor)
            items = []
            next_cursor = None
            for item in self._matching_registrations(
                conn, caller, project_id, as_of, scene_id=scene_id, scene_query=scene_query,
                sample_kind=sample_kind, feedback_missing=feedback_missing, after=after,
                review_status=review_status, opinions=opinions, outcome_status=outcome_status,
                include_due_outcome=include_due_outcome,
                archive_scope=archive_scope, archive_window=archive_window,
            ):
                if len(items) == limit:
                    next_cursor = items[-1]["registration_id"]
                    break
                items.append(item)
            self._add_review_opinions(conn, caller, project_id, items, opinions=opinions)
            add_result_report_counts(conn, items)
            if archive_window is not None:
                page = self._archive_page(conn, [project_id], archive_window, archive_as_of or as_of)
        return {"items": items, "next_cursor": next_cursor, "as_of": as_of, **page}

    @staticmethod
    def _archive_page(conn, projects, archive_window, viewed_at):
        next_current = conn.execute(f"""
            SELECT min(r.registered_at) FROM v2_registrations AS r
            WHERE r.project_id IN (SELECT value FROM json_each(?))
              AND NOT ({ARCHIVED_REGISTRATION_SQL})
        """, (canonical(projects), *archive_window)).fetchone()[0]
        next_archive = None
        if next_current is not None:
            try:
                deadline = datetime.fromisoformat(next_current) + _REGISTRATION_ACTIVE_AGE
                next_archive = timestamp(deadline.isoformat())
            except OverflowError:
                pass
        return {"archive_as_of": viewed_at, "archive_refresh_at": next_archive}

    def list_archived_registrations(self, caller, *, scene_query, sample_kind, feedback_missing, review_status,
                                    outcome_status, cursor, limit, archive_as_of):
        projects = [project for project in caller.project_ids
                    if set(caller.v2_grants.get(project, ())) & {"read", "audit"}]
        projects = list(dict.fromkeys(projects))
        if review_status:
            projects = [project for project in projects if "review" in caller.v2_grants[project]]
        as_of = now()
        archive_window = archive_query(as_of, "archived", archive_as_of)
        with self.store.transaction() as conn:
            anchor_time, anchor_project, anchor_id = "~", "", ""
            if cursor is not None:
                anchor_project, sep, anchor_id = cursor.rpartition(":")
                if not sep or anchor_project not in projects:
                    raise APIError("invalid_request")
                anchor = conn.execute("""
                    SELECT registered_at FROM v2_registrations WHERE project_id = ? AND registration_id = ?
                """, (anchor_project, anchor_id)).fetchone()
                if anchor is None:
                    raise APIError("invalid_request")
                anchor_time = anchor["registered_at"]

            matches = {}
            project_opinions = {}
            for project in projects:
                if review_status:
                    project_opinions[project] = latest_review_opinions(conn, project, caller.caller_scope)
                position = anchor_id if project == anchor_project else "~" if project < anchor_project else ""
                matches[project] = self._matching_registrations(
                    conn, caller, project, as_of, scene_query=scene_query, sample_kind=sample_kind,
                    feedback_missing=feedback_missing, review_status=review_status, opinions=project_opinions.get(project),
                    outcome_status=outcome_status,
                    after=(anchor_time, position), archive_scope="archived", archive_window=archive_window,
                )
            sorted_matches = merge(*matches.values(), reverse=True, key=lambda item:
                                   (item["registered_at"], item["project_id"], item["registration_id"]))
            items = list(islice(sorted_matches, limit + 1))
            next_cursor = None
            if len(items) > limit:
                items.pop()
                last = items[-1]
                next_cursor = f'{last["project_id"]}:{last["registration_id"]}'
            for project in dict.fromkeys(item["project_id"] for item in items):
                self._add_review_opinions(conn, caller, project, [item for item in items if item["project_id"] == project],
                                          opinions=project_opinions.get(project))
            add_result_report_counts(conn, items)
            page = self._archive_page(conn, projects, archive_window, archive_as_of or as_of)
        return {"items": items, "next_cursor": next_cursor, "as_of": as_of, **page}

    def approval_targets(self, caller, project_id, *, scene_query=None, sample_kind=None, feedback_missing=None,
                         review_status=None, outcome_status=None, archive_scope=None, archive_as_of=None):
        self._require_read(caller, project_id)
        if review_status is not None:
            require_project(caller, project_id, "review")
        as_of = now()
        archive_window = archive_query(as_of, archive_scope, archive_as_of)
        with self.store.transaction() as conn:
            opinions = latest_review_opinions(conn, project_id, caller.caller_scope) if review_status else None
            return [{"registration_id": item["registration_id"], "revision": item["revision"]}
                    for item in self._matching_registrations(conn, caller, project_id, as_of, scene_query=scene_query,
                                                           sample_kind=sample_kind, feedback_missing=feedback_missing,
                                                           review_status=review_status, opinions=opinions,
                                                           outcome_status=outcome_status,
                                                           archive_scope=archive_scope, archive_window=archive_window,
                                                           include_outcome=False,
                                                           after=("~", "~") if archive_scope == "archived" else ("", ""))]

    def _matching_registrations(self, conn, caller, project_id, as_of, *, scene_id=None, scene_query=None,
                                sample_kind=None, feedback_missing=None, after=("", ""),
                                review_status=None, opinions=None, outcome_status=None, include_outcome=True,
                                include_due_outcome=False, archive_scope=None, archive_window=None):
        scene_query = (scene_query or "").strip()
        descending = archive_scope == "archived"
        comparison, direction = ("<", "DESC") if descending else (">", "ASC")
        archive_condition = ""
        if archive_window is not None:
            archive_condition = f"AND {'' if descending else 'NOT '}({ARCHIVED_REGISTRATION_SQL})"
        rows = conn.execute(f"""
            SELECT r.project_id, r.registration_id, r.owner_scope, v.received_at, v.body
            FROM v2_registrations r
            JOIN v2_registration_revisions v
              ON (v.project_id, v.registration_id, v.revision) =
                 (r.project_id, r.registration_id, r.latest_revision)
            WHERE r.project_id = ? AND (? IS NULL OR r.scene_id = ?)
              AND (? = '' OR instr(lower(r.scene_id), lower(?)) > 0)
              AND (? IS NULL OR r.sample_kind = ?)
              {archive_condition}
              AND (r.registered_at, r.registration_id) {comparison} (?, ?)
            ORDER BY r.registered_at {direction}, r.registration_id {direction}
        """, (project_id, scene_id, scene_id, scene_query, scene_query, sample_kind, sample_kind,
              *(archive_window or ()), *after))
        while page := rows.fetchmany(100):
            if review_status:
                page = [row for row in page if row["registration_id"] in opinions
                        and opinions[row["registration_id"]]["opinion"] == review_status]
            snapshots = {row["registration_id"]: json.loads(row["body"]) for row in page}
            outcomes = (registration_outcomes(conn, project_id, snapshots,
                                              due_as_of=as_of if include_due_outcome else None)
                        if include_outcome or outcome_status is not None else {})
            for row in page:
                registration_id = row["registration_id"]
                outcome = outcomes.get(registration_id, {})
                if outcome_status is not None and outcome["outcome_status"] != outcome_status:
                    continue
                item = self._project(conn, row, as_of, caller, data=snapshots[registration_id])
                is_due = "due_outcome" in outcome or any(event["due"] for event in item["outstanding_events"])
                if feedback_missing is None or feedback_missing == is_due:
                    if include_outcome:
                        item.update(outcome)
                    yield item

    def metrics(self, caller, project_id, *, start, end, scene_id=None, goal_id=None, scene_query=None):
        require_project(caller, project_id, "read")
        try:
            start, end = timestamp(start), timestamp(end)
        except (ValueError, TypeError):
            raise APIError("invalid_request") from None
        if start >= end:
            raise APIError("invalid_request")
        as_of = now()
        scene_query = (scene_query or "").strip()
        with self.store.transaction() as conn:
            rows = conn.execute("""
                SELECT r.root_registration_id, v.body
                FROM v2_registrations r
                JOIN v2_registration_revisions v
                  ON (v.project_id, v.registration_id, v.revision) =
                     (r.project_id, r.registration_id, r.latest_revision)
                WHERE r.project_id = ? AND r.sample_kind = 'natural'
                  AND (? IS NULL OR r.scene_id = ?) AND (? IS NULL OR r.goal_id = ?)
                  AND (? = '' OR instr(lower(r.scene_id), lower(?)) > 0)
            """, (project_id, scene_id, scene_id, goal_id, goal_id, scene_query, scene_query))
            groups = summarize(rows, start, end)
        return {"project_id": project_id, "start": start, "end": end, "as_of": as_of,
                "scope": "synced_registrations", "groups": groups}
