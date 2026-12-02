"""Project-owned observations of what an executed decision actually affected."""

import json
from typing import Annotated, Literal

from fastapi import Depends, Query
from pydantic import Field, StringConstraints, model_validator

from .errors import APIError
from .models import Revision, StrictModel
from .settings import Caller, Name
from .storage import canonical
from .v2_auth import require_audit_read, require_project
from .v2_ledger import RegistrationID, Timestamp, V2Ledger, now, timestamp


Text = Annotated[str, StringConstraints(min_length=1, max_length=4000, pattern=r"\S")]
Evidence = Annotated[list[Text], Field(max_length=32)]
Sequence = Annotated[int, Field(ge=0, le=2**63 - 1)]
Outcome = Literal["met", "not_met", "pending", "undetermined"]
Sample = Literal["natural", "exercise"]
TERMINAL = {"met", "not_met"}


class ExplicitTarget(StrictModel):
    goal_id: Text
    criterion: Text
    recheck_condition: Text
    evidence_refs: Evidence = Field(min_length=1)


class FreezeTarget(StrictModel):
    registration_revision: Revision
    target: ExplicitTarget | None = None


class NativeEvent(StrictModel):
    event_id: Text
    occurred_at: Timestamp
    evidence_ref: Text
    stream_id: Text | None = None
    sequence: Sequence | None = None

    @model_validator(mode="after")
    def check_order(self):
        if (self.stream_id is None) != (self.sequence is None):
            raise ValueError("Native stream and sequence must be supplied together")
        return self


class ObserveOutcome(StrictModel):
    revision: Revision
    application_registration_revision: Revision
    application_event_id: Text
    application_revision: Revision
    execution: NativeEvent
    verification: NativeEvent | None = None
    verification_registration_id: RegistrationID
    verification_registration_revision: Revision
    outcome: Outcome
    reason: Text
    evidence_refs: Evidence = Field(default_factory=list)
    version_link_evidence_refs: Evidence = Field(default_factory=list)
    supersedes_revision: Revision | None = None

    @model_validator(mode="after")
    def check_observation(self):
        if self.outcome in TERMINAL and (self.verification is None or not self.evidence_refs):
            raise ValueError("A definite outcome requires verification and evidence")
        if self.supersedes_revision is not None and (
            self.supersedes_revision >= self.revision or self.outcome == "pending"
            or self.verification is None or not self.evidence_refs
        ):
            raise ValueError("A correction or withdrawal requires a new original and a prior revision")
        if self.verification is not None:
            execution, verification = self.execution, self.verification
            same_stream = execution.stream_id is not None and execution.stream_id == verification.stream_id
            if (verification.event_id == execution.event_id or verification.occurred_at < execution.occurred_at
                    or (same_stream and verification.sequence <= execution.sequence)
                    or (verification.occurred_at == execution.occurred_at and not same_stream)):
                raise ValueError("Verification must follow execution in the native evidence")
        return self


class OutcomeUse(StrictModel):
    registration_revision: Revision
    source_registration_id: RegistrationID
    source_observation_revision: Revision
    applied_effect: Text


def _ordered_after(later, earlier):
    if later["stream_id"] is not None and later["stream_id"] == earlier["stream_id"]:
        return later["occurred_at"] >= earlier["occurred_at"] and later["sequence"] > earlier["sequence"]
    return later["occurred_at"] > earlier["occurred_at"]


class DecisionOutcomes:
    def __init__(self, store, settings):
        self.store = store
        self.settings = settings
        with store.transaction(write=True) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS v2_decision_outcome_targets (
                    project_id TEXT NOT NULL, registration_id TEXT NOT NULL,
                    registration_revision INTEGER NOT NULL, request TEXT NOT NULL, body TEXT NOT NULL,
                    PRIMARY KEY (project_id, registration_id),
                    FOREIGN KEY (project_id, registration_id, registration_revision)
                        REFERENCES v2_registration_revisions(project_id, registration_id, revision)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS v2_decision_outcome_observations (
                    project_id TEXT NOT NULL, registration_id TEXT NOT NULL, revision INTEGER NOT NULL,
                    verification_event_id TEXT, request TEXT NOT NULL, body TEXT NOT NULL,
                    PRIMARY KEY (project_id, registration_id, revision),
                    UNIQUE (project_id, verification_event_id),
                    FOREIGN KEY (project_id, registration_id)
                        REFERENCES v2_decision_outcome_targets(project_id, registration_id)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS v2_decision_outcome_uses (
                    project_id TEXT NOT NULL, registration_id TEXT NOT NULL,
                    registration_revision INTEGER NOT NULL,
                    source_registration_id TEXT NOT NULL, source_observation_revision INTEGER NOT NULL,
                    request TEXT NOT NULL, body TEXT NOT NULL,
                    PRIMARY KEY (project_id, registration_id),
                    FOREIGN KEY (project_id, registration_id, registration_revision)
                        REFERENCES v2_registration_revisions(project_id, registration_id, revision),
                    FOREIGN KEY (project_id, source_registration_id, source_observation_revision)
                        REFERENCES v2_decision_outcome_observations(project_id, registration_id, revision)
                )
            """)

    def mount(self, app, authenticate):
        Auth = Annotated[Caller, Depends(authenticate)]
        path = "/v2/projects/{project_id}/registrations/{registration_id}/outcome"

        @app.post(path + "/target")
        def freeze(project_id: str, registration_id: RegistrationID, body: FreezeTarget, caller: Auth):
            return self.freeze(caller, project_id, registration_id, body)

        @app.post(path + "/observations")
        def observe(project_id: str, registration_id: RegistrationID, body: ObserveOutcome, caller: Auth):
            return self.observe(caller, project_id, registration_id, body)

        @app.get(path)
        def outcome(project_id: str, registration_id: RegistrationID, caller: Auth):
            return self.read(caller, project_id, registration_id)

        @app.get(path + "/observations/{revision}")
        def observation(project_id: str, registration_id: RegistrationID, revision: Revision, caller: Auth):
            return self.read(caller, project_id, registration_id, revision=revision)

        @app.get("/v2/projects/{project_id}/decision-outcomes")
        def outcomes(project_id: str, scene_id: Name, caller: Auth, sample_kind: Sample = "natural",
                     limit: Annotated[int, Query(ge=1, le=100)] = 50, cursor: RegistrationID | None = None):
            return self.search(caller, project_id, scene_id, sample_kind, limit, cursor)

        use_path = "/v2/projects/{project_id}/registrations/{registration_id}/outcome-uses"

        @app.post(use_path)
        def record_use(project_id: str, registration_id: RegistrationID, body: OutcomeUse, caller: Auth):
            return self.record_use(caller, project_id, registration_id, body)

        @app.get(use_path)
        def outcome_use(project_id: str, registration_id: RegistrationID, caller: Auth):
            owner, _ = self._read_access(caller, project_id)
            with self.store.transaction() as conn:
                if owner:
                    row = self._owned_registration(conn, caller, project_id, registration_id)
                    self._require_pilot_sample(self._require_pilot(caller, project_id), json.loads(row["body"]))
                use = self._use_row(conn, (project_id, registration_id))
                if use is None:
                    raise APIError("not_found")
                return {"use": json.loads(use["body"])}

    @staticmethod
    def _encode(model):
        encoded = canonical(model.model_dump())
        try:
            encoded.encode("utf-8")
        except UnicodeError as exc:
            raise APIError("invalid_request") from exc
        return encoded

    def _owned_registration(self, conn, caller, project_id, registration_id, *, revision=None):
        row = V2Ledger._registration_row(conn, project_id, registration_id, revision=revision)
        if row is None or row["owner_scope"] != caller.caller_scope:
            raise APIError("not_found")
        return row

    def _require_pilot(self, caller, project_id):
        windows = tuple(window for window in self.settings.outcome_windows
                        if (window.project_id, window.caller_scope) == (project_id, caller.caller_scope))
        if not windows or not caller._program_authenticated or caller._oauth_principal is not None:
            raise APIError("forbidden_scope")
        require_project(caller, project_id, "register", self.settings)
        return windows

    @staticmethod
    def _require_pilot_sample(windows, sample):
        for window in windows:
            if (sample["scene_id"], sample["sample_kind"]) == (window.scene_id, window.sample_kind):
                return window
        raise APIError("forbidden_scope")

    @staticmethod
    def _require_new_sample(window, sample, first_received_at):
        boundary = timestamp(window.active_after.isoformat())
        if sample["registered_at"] < boundary or timestamp(first_received_at) < boundary:
            raise APIError("forbidden_scope")

    def _is_project_reader(self, caller, project_id):
        reader = self.settings.decision_outcome_project_reader
        return (reader is not None and (project_id, caller.caller_scope) == (reader.project_id, reader.caller_scope)
                and self.settings.workspace_registration_granted(caller, project_id))

    def _read_access(self, caller, project_id, *, direct_results=False):
        try:
            require_audit_read(caller, project_id, self.settings)
        except APIError as error:
            if error.code != "forbidden_scope":
                raise
            if direct_results and self._is_project_reader(caller, project_id):
                return None, True
            self._require_pilot(caller, project_id)
            return caller.caller_scope, False
        return None, False

    @staticmethod
    def _visible_target(target, *, limited, own):
        # An implicit target copies the registration's general evidence list.
        if limited and not own and target["source"] == "registration":
            return {**target, "evidence_refs": []}
        return target

    def freeze(self, caller, project_id, registration_id, body):
        self._require_pilot(caller, project_id)
        encoded = self._encode(body)
        key = project_id, registration_id
        with self.store.transaction(write=True) as conn:
            windows = self._require_pilot(caller, project_id)
            row = self._owned_registration(conn, caller, *key)
            registration = json.loads(row["body"])
            window = self._require_pilot_sample(windows, registration)
            old = conn.execute("""
                SELECT request, body FROM v2_decision_outcome_targets
                WHERE project_id=? AND registration_id=?
            """, key).fetchone()
            if old is not None:
                if old["request"] != encoded:
                    raise APIError("revision_conflict")
                return {"target": json.loads(old["body"]), "duplicate": True}
            if row["revision"] != body.registration_revision or conn.execute("""
                SELECT 1 FROM v2_registration_revisions WHERE project_id=? AND registration_id=?
                AND (json_extract(body, '$.application') IS NOT NULL OR
                     json_extract(body, '$.first_effective_action') IS NOT NULL) LIMIT 1
            """, key).fetchone():
                raise APIError("revision_conflict")
            first = self._owned_registration(conn, caller, *key, revision=1)
            self._require_new_sample(window, registration, first["received_at"])
            goal, node = registration["goal"], registration["node"]
            frozen_at = now()
            if registration["registered_at"] > frozen_at:
                raise APIError("invalid_request")
            target = body.target.model_dump() if body.target is not None else {
                **goal, "recheck_condition": node["recheck_condition"],
                "evidence_refs": registration["evidence_refs"],
            }
            if target["goal_id"] != goal["goal_id"]:
                raise APIError("invalid_request")
            target.update(project_id=project_id, registration_id=registration_id, source=(
                "explicit" if body.target is not None else "registration"
            ), registration_revision=row["revision"], scene_id=registration["scene_id"],
                sample_kind=registration["sample_kind"], artifact_version=registration["artifact_version"],
                node_id=node["node_id"], frozen_at=frozen_at)
            conn.execute("INSERT INTO v2_decision_outcome_targets VALUES (?,?,?,?,?)",
                         (*key, row["revision"], encoded, canonical(target)))
            return {"target": target, "duplicate": False}

    @staticmethod
    def _current(observation, registration):
        application = registration["application"]
        action = registration["first_effective_action"]
        execution = observation["execution"]
        return (application == observation["application"] and action is not None
                and action["occurred_at"] == execution["occurred_at"]
                and execution["evidence_ref"] in action["evidence_refs"])

    @staticmethod
    def _descends_from(conn, project_id, registration_id, ancestor):
        return conn.execute("""
            WITH RECURSIVE lineage(registration_id, previous_registration_id) AS (
                SELECT registration_id, previous_registration_id FROM v2_registrations
                WHERE project_id=? AND registration_id=?
                UNION ALL
                SELECT parent.registration_id, parent.previous_registration_id
                FROM v2_registrations AS parent JOIN lineage AS child
                  ON parent.registration_id=child.previous_registration_id
                WHERE parent.project_id=? AND child.registration_id<>?
            )
            SELECT 1 FROM lineage WHERE registration_id=?
        """, (project_id, registration_id, project_id, ancestor, ancestor)).fetchone() is not None

    def observe(self, caller, project_id, registration_id, body):
        self._require_pilot(caller, project_id)
        encoded = self._encode(body)
        key = project_id, registration_id
        with self.store.transaction(write=True) as conn:
            windows = self._require_pilot(caller, project_id)
            current = self._owned_registration(conn, caller, *key)
            self._require_pilot_sample(windows, json.loads(current["body"]))
            row = conn.execute("""
                SELECT body FROM v2_decision_outcome_targets WHERE project_id=? AND registration_id=?
            """, key).fetchone()
            if row is None:
                raise APIError("not_found")
            target = json.loads(row["body"])
            current_registration = json.loads(current["body"])
            old = conn.execute("""
                SELECT revision, request, body FROM v2_decision_outcome_observations
                WHERE project_id=? AND registration_id=? AND revision>=? ORDER BY revision LIMIT 1
            """, (*key, body.revision)).fetchone()
            if old is not None:
                if old["revision"] == body.revision and old["request"] == encoded:
                    evidence = json.loads(old["body"])
                    state = self._project(target, current_registration, self._observations(conn, key))
                    return {"observation": evidence, "duplicate": True,
                            "current": state["reference"] == self._reference(evidence)}
                raise APIError("revision_conflict")
            last = conn.execute("""
                SELECT COALESCE(max(revision),0) FROM v2_decision_outcome_observations
                WHERE project_id=? AND registration_id=?
            """, key).fetchone()[0]
            if body.revision != last + 1:
                raise APIError("revision_conflict")
            applied_row = self._owned_registration(conn, caller, *key, revision=body.application_registration_revision)
            applied = json.loads(applied_row["body"])
            application = applied["application"]
            if application is None or (application["event_id"], application["revision"]) != (
                body.application_event_id, body.application_revision
            ) or application["selection"] == "unknown" or application["effective_candidate_id"] is None:
                raise APIError("invalid_request")
            evidence = body.model_dump()
            evidence["application"] = application
            received_at = now()
            adopted_at = application["observed_at"]
            executed_at = body.execution.occurred_at
            verified_at = body.verification.occurred_at if body.verification is not None else None
            if (body.application_registration_revision < target["registration_revision"]
                    or not self._current(evidence, applied)
                    or not target["frozen_at"] < adopted_at <= executed_at <= received_at
                    or (executed_at == adopted_at
                        and body.execution.evidence_ref not in application["evidence_refs"])
                    or (verified_at is not None and not adopted_at < verified_at <= received_at)):
                raise APIError("invalid_request")
            if not self._current(evidence, current_registration):
                raise APIError("revision_conflict")
            verified_row = self._owned_registration(conn, caller, project_id, body.verification_registration_id,
                                                    revision=body.verification_registration_revision)
            verified = json.loads(verified_row["body"])
            if body.verification_registration_id != registration_id and (
                not body.version_link_evidence_refs or not self._descends_from(
                    conn, project_id, body.verification_registration_id, registration_id
                )
            ):
                raise APIError("invalid_request")
            if verified["registered_at"] > received_at or (body.verification_registration_id == registration_id
                    and body.verification_registration_revision < body.application_registration_revision) or (
                verified_at is not None and verified_at < verified["registered_at"]
            ):
                raise APIError("invalid_request")
            verification_event = body.verification.event_id if body.verification is not None else None
            if verification_event is not None and conn.execute("""
                SELECT 1 FROM v2_decision_outcome_observations WHERE project_id=? AND verification_event_id=?
            """, (project_id, verification_event)).fetchone():
                raise APIError("revision_conflict")
            verification_basis = evidence["verification"]
            verification_basis_revision = body.revision if verification_basis is not None else None
            if body.supersedes_revision is not None:
                history = self._observations(conn, key)
                superseded = next((item for item in history if item["revision"] == body.supersedes_revision), None)
                if (superseded is None or not self._current(superseded, applied)
                        or superseded["verification"] is None
                        or (superseded["verification_registration_id"], superseded["verification_registration_revision"])
                        != (body.verification_registration_id, body.verification_registration_revision)
                        or not _ordered_after(evidence["verification"], superseded["verification"])
                        or any(item["supersedes_revision"] == body.supersedes_revision for item in history)):
                    raise APIError("revision_conflict")
                verification_basis = superseded["verification_basis"]
                verification_basis_revision = superseded["verification_basis_revision"]
            evidence.update(project_id=project_id, registration_id=registration_id,
                            application_artifact_version=applied["artifact_version"],
                            verification_artifact_version=verified["artifact_version"], recorded_at=received_at,
                            verification_basis=verification_basis, verification_basis_revision=verification_basis_revision)
            conn.execute("INSERT INTO v2_decision_outcome_observations VALUES (?,?,?,?,?,?)",
                         (*key, body.revision, verification_event, encoded, canonical(evidence)))
            state = self._project(target, current_registration, self._observations(conn, key))
            return {"observation": evidence, "duplicate": False,
                    "current": state["reference"] == self._reference(evidence)}

    @staticmethod
    def _reference(evidence):
        return {"project_id": evidence["project_id"], "registration_id": evidence["registration_id"],
                "revision": evidence["revision"]}

    @staticmethod
    def _observations(conn, key):
        return [json.loads(row["body"]) for row in conn.execute("""
            SELECT body FROM v2_decision_outcome_observations
            WHERE project_id=? AND registration_id=? ORDER BY revision DESC
        """, key)]

    def _project(self, target, current, observations):
        matching = [item for item in observations if self._current(item, current)]
        superseded = {item["supersedes_revision"] for item in matching}
        current_observations = [item for item in matching if item["revision"] not in superseded]
        latest = current_observations[0] if current_observations else None
        # A correction inherits the original verification's position. Its own
        # event records when the evidence changed, without becoming a new test.
        decisions = [item for item in current_observations if item["outcome"] in TERMINAL]
        frontier = [item for item in decisions if not any(
            _ordered_after(other["verification_basis"], item["verification_basis"]) for other in decisions
        )]
        statuses = {item["outcome"] for item in frontier}
        effective = None
        if len(statuses) > 1:
            status = "conflict"
        elif frontier:
            effective = max(frontier, key=lambda item: (item["verification_basis"]["occurred_at"], item["revision"]))
            status = effective["outcome"]
        else:
            withdrawal = next((item for item in current_observations if item["supersedes_revision"] is not None), None)
            effective = withdrawal or latest
            status = effective["outcome"] if effective else "pending"
        decisive = effective if status in TERMINAL else None
        eligible = decisive is not None and any((
            target["project_id"], target["scene_id"], target["sample_kind"]
        ) == (window.project_id, window.scene_id, window.sample_kind) for window in self.settings.outcome_windows)
        return {"target": target, "status": status, "latest": latest, "effective": effective, "decisive": decisive,
                "latest_recorded_revision": observations[0]["revision"] if observations else 0,
                "reference": self._reference(decisive) if eligible else None,
                "eligible_for_reuse": eligible,
                "conflicting_references": [self._reference(item) for item in frontier] if status == "conflict" else []}

    def read(self, caller, project_id, registration_id, *, revision=None):
        owner, limited = self._read_access(caller, project_id, direct_results=True)
        key = project_id, registration_id
        with self.store.transaction() as conn:
            if owner:
                registration = json.loads(self._owned_registration(conn, caller, *key)["body"])
                self._require_pilot_sample(self._require_pilot(caller, project_id), registration)
            row = conn.execute("""
                SELECT body FROM v2_decision_outcome_targets WHERE project_id=? AND registration_id=?
            """, key).fetchone()
            if row is None:
                raise APIError("not_found")
            current = V2Ledger._registration_row(conn, *key)
            target = self._visible_target(json.loads(row["body"]), limited=limited,
                                          own=current["owner_scope"] == caller.caller_scope)
            registration = json.loads(current["body"])
            observations = self._observations(conn, key)
            projected = self._project(target, registration, observations)
            if revision is not None:
                exact = conn.execute("""
                    SELECT body FROM v2_decision_outcome_observations
                    WHERE project_id=? AND registration_id=? AND revision=?
                """, (*key, revision)).fetchone()
                if exact is None:
                    raise APIError("not_found")
                evidence = json.loads(exact["body"])
                reference = self._reference(evidence)
                return {"target": target, "observation": evidence, "reference": reference,
                        "current": projected["reference"] == reference,
                        "status": projected["status"]}
            return projected

    def search(self, caller, project_id, scene_id, sample_kind, limit, cursor):
        owner, limited = self._read_access(caller, project_id, direct_results=True)
        if owner:
            self._require_pilot_sample(self._require_pilot(caller, project_id),
                                       {"scene_id": scene_id, "sample_kind": sample_kind})
        with self.store.transaction() as conn:
            rows = conn.execute("""
                SELECT r.registration_id, r.owner_scope, target.body AS target, active.body AS registration
                FROM v2_registrations AS r
                JOIN v2_decision_outcome_targets AS target USING (project_id, registration_id)
                JOIN v2_registration_revisions AS active
                  ON (active.project_id, active.registration_id, active.revision) =
                     (r.project_id, r.registration_id, r.latest_revision)
                WHERE r.project_id=? AND r.scene_id=? AND r.sample_kind=? AND r.registration_id>?
                AND (? IS NULL OR r.owner_scope=?)
                ORDER BY r.registration_id LIMIT ?
            """, (project_id, scene_id, sample_kind, cursor or "", owner, owner, limit + 1)).fetchall()
            by_registration = {row["registration_id"]: [] for row in rows[:limit]}
            if by_registration:
                placeholders = ",".join("?" for _ in by_registration)
                for item in conn.execute(f"""
                    SELECT registration_id, body FROM v2_decision_outcome_observations
                    WHERE project_id=? AND registration_id IN ({placeholders})
                    ORDER BY registration_id, revision DESC
                """, (project_id, *by_registration)):
                    by_registration[item["registration_id"]].append(json.loads(item["body"]))
            return {"items": [self._project(
                self._visible_target(json.loads(row["target"]), limited=limited,
                                     own=row["owner_scope"] == caller.caller_scope),
                json.loads(row["registration"]), by_registration[row["registration_id"]]
            ) for row in rows[:limit]],
                    "next_cursor": rows[limit - 1]["registration_id"] if len(rows) > limit else None}

    @staticmethod
    def _use_row(conn, key):
        return conn.execute("""
            SELECT request, body FROM v2_decision_outcome_uses WHERE project_id=? AND registration_id=?
        """, key).fetchone()

    def record_use(self, caller, project_id, registration_id, body):
        self._require_pilot(caller, project_id)
        encoded = self._encode(body)
        key = project_id, registration_id
        source_key = project_id, body.source_registration_id
        if key == source_key:
            raise APIError("invalid_request")
        with self.store.transaction(write=True) as conn:
            windows = self._require_pilot(caller, project_id)
            consumer = self._owned_registration(conn, caller, *key, revision=body.registration_revision)
            snapshot = json.loads(consumer["body"])
            window = self._require_pilot_sample(windows, snapshot)
            old = self._use_row(conn, key)
            if old is not None:
                if old["request"] != encoded:
                    raise APIError("revision_conflict")
                return {"use": json.loads(old["body"]), "duplicate": True}
            if self._is_project_reader(caller, project_id):
                source = V2Ledger._registration_row(conn, *source_key)
                if source is None:
                    raise APIError("not_found")
            else:
                source = self._owned_registration(conn, caller, *source_key)
            target = conn.execute("""
                SELECT body FROM v2_decision_outcome_targets WHERE project_id=? AND registration_id=?
            """, source_key).fetchone()
            if target is None:
                raise APIError("not_found")
            source_target = json.loads(target["body"])
            if (snapshot["scene_id"], snapshot["sample_kind"]) != (
                source_target["scene_id"], source_target["sample_kind"]
            ):
                raise APIError("invalid_request")
            state = self._project(source_target, json.loads(source["body"]), self._observations(conn, source_key))
            if state["reference"] is None or state["reference"]["revision"] != body.source_observation_revision:
                raise APIError("revision_conflict")
            observation = state["decisive"]
            first = self._owned_registration(conn, caller, *key, revision=1)
            self._require_new_sample(window, snapshot, first["received_at"])
            used_at = now()
            source_received_at = observation["recorded_at"]
            if (not observation["verification"]["occurred_at"] <= source_received_at
                    < snapshot["registered_at"] <= used_at
                    or source_received_at >= first["received_at"]):
                raise APIError("invalid_request")
            use = {
                **body.model_dump(), "project_id": project_id, "registration_id": registration_id,
                "source_reference": state["reference"], "source_outcome": state["status"],
                "declared_by": caller.caller_scope, "recorded_at": used_at,
            }
            conn.execute("INSERT INTO v2_decision_outcome_uses VALUES (?,?,?,?,?,?,?)",
                         (*key, body.registration_revision, body.source_registration_id,
                          body.source_observation_revision, encoded, canonical(use)))
            return {"use": use, "duplicate": False}
