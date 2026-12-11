"""Project-owned rules, frozen decisions and durable source-side delivery."""

import argparse
from contextlib import contextmanager
from datetime import datetime
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import subprocess
import sys
from time import monotonic, sleep
from typing import Annotated, Literal
from urllib.parse import quote
from uuid import NAMESPACE_URL, uuid5

import httpx
from pydantic import Field, JsonValue, TypeAdapter, ValidationError, field_validator, model_validator

from .models import Candidate, Evaluate, ExecutionRef, Feedback, JSONObject, MulticaOrigin, Revision, StrictModel
from .settings import Name
from .storage import canonical, digest


class RuleError(ValueError):
    pass


_FEEDBACK_RETRY_DELAYS = (5, 10)
_FEEDBACK_RETRY_BUDGET = 30


Scene = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")]
Evidence = Annotated[list[Name], Field(min_length=1)]


def instant(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("timestamp requires timezone")
    return parsed


class Binding(StrictModel):
    workspace_id: Name
    project_id: Name
    scene: Scene
    repository: Name
    repository_id: Name | None = None
    multica_instance_id: Name | None = None
    ref: Name
    directory: Name
    project_file: Name | None = None
    enabled_at: Name
    disabled_at: Name | None = None
    route_version: Name

    @model_validator(mode="after")
    def validate_binding(self):
        if not Path(self.repository).is_absolute():
            raise ValueError("repository must be an absolute host path")
        if not self.ref.startswith(("refs/heads/", "refs/remotes/", "refs/tags/")):
            raise ValueError("published ref must be a fully qualified Git ref")
        for value in (self.directory, self.project_file):
            if value is None:
                continue
            path = PurePosixPath(value)
            if path.is_absolute() or any(part in ("", ".", "..") for part in value.split("/")):
                raise ValueError("rule paths must be relative to the repository")
        enabled = instant(self.enabled_at)
        if self.disabled_at is not None and instant(self.disabled_at) <= enabled:
            raise ValueError("disabled_at must follow enabled_at")
        return self


class Configuration(StrictModel):
    bindings: list[Binding]


class RetestLink(StrictModel):
    audit_id: Name
    triggered: bool
    evidence_refs: list[Name]

    @model_validator(mode="after")
    def triggered_requires_evidence(self):
        if self.triggered and not self.evidence_refs:
            raise ValueError("a triggered retest needs evidence")
        return self


class CaseRef(StrictModel):
    bank_id: Name
    document_id: Name
    audit_id: Name
    audit_revision: Revision
    case_revision: Revision
    original_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    case_revision: Revision
    original_sha256: Name = Field(pattern=r"^[0-9a-f]{64}$")
    evidence_refs: Evidence
    applied_effect: Name


class Site(StrictModel):
    workspace_id: Name
    project_id: Name
    scene: Scene
    task_id: Name
    unit_id: Name
    unit_id_source: Literal["native", "adapter"]
    question_key: Name
    question: Name
    target_version: Name
    goal_scope: Name
    success_criteria: Name
    owner_ref: Name
    acceptance_node: Name
    recheck_at: Name | None = None
    recheck_condition: Name | None = None
    native_ref: Name
    native_action_ref: Name | None = None
    observed_at: Name
    evidence_ready_at: Name | None = None
    facts: JSONObject
    evidence_refs: Evidence
    choices: Annotated[list[Candidate], Field(max_length=255)]
    prior_registration_id: Name | None = None
    sample_kind: Literal["natural", "exercise"] = "natural"
    origin: MulticaOrigin | None = None
    retest_links: list[RetestLink] = Field(default_factory=list)
    case_refs: list[CaseRef] = Field(default_factory=list)
    recall: Literal["auto", "skip"] = "skip"
    bank_ids: list[Name] | None = None

    @field_validator("observed_at", "recheck_at", "evidence_ready_at")
    @classmethod
    def valid_time(cls, value):
        if value is not None:
            instant(value)
        return value

    @field_validator("choices")
    @classmethod
    def unique_choices(cls, choices):
        if len({choice.candidate_id for choice in choices}) != len(choices):
            raise ValueError("duplicate candidate")
        return choices

    @model_validator(mode="after")
    def matching_origin(self):
        if self.origin is not None and (
            self.origin.workspace_id, self.origin.project_id, self.origin.issue_id
        ) != (self.workspace_id, self.project_id, self.task_id):
            raise ValueError("origin must match the native workspace, project and task")
        if self.evidence_ready_at is not None and instant(self.evidence_ready_at) > instant(self.observed_at):
            raise ValueError("evidence cannot be ready after the frozen observation")
        if len({link.audit_id for link in self.retest_links}) != len(self.retest_links):
            raise ValueError("duplicate retest audit ID")
        if any(not choice.description.strip() for choice in self.choices):
            raise ValueError("each candidate requires a description")
        return self

    def identity(self):
        return self.workspace_id, self.project_id, self.scene, self.task_id, self.unit_id, self.question_key

    def subject(self):
        return {"task_id": self.task_id, "unit_id": self.unit_id, "unit_id_source": self.unit_id_source}


class Condition(StrictModel):
    field: Name
    equals: JsonValue = None
    equals_field: Name | None = None

    @model_validator(mode="after")
    def validate_target(self):
        if "equals" in self.model_fields_set and self.equals_field is not None:
            raise ValueError("choose equals or equals_field")
        return self

    def matches(self, facts):
        value = facts.get(self.field)
        if value is None:
            return False
        if self.equals_field is not None:
            target = facts.get(self.equals_field)
            return target is not None and canonical(value) == canonical(target)
        return "equals" not in self.model_fields_set or canonical(value) == canonical(self.equals)


class Required(Condition):
    id: Name


class Exclusion(StrictModel):
    id: Name
    candidate_id: Name
    when: Condition


class RetestRule(StrictModel):
    audit_id: Name
    when: Condition | None = None
    missing_required: Name | None = None
    evidence_refs: list[Name] = Field(default_factory=list)

    @model_validator(mode="after")
    def one_trigger(self):
        if (self.when is None) == (self.missing_required is None):
            raise ValueError("retest requires exactly one of when or missing_required")
        return self


class RuleSet(StrictModel):
    scene: Scene | None = None
    required: list[Required] = Field(default_factory=list)
    exclude: list[Exclusion] = Field(default_factory=list)
    preferences: list[Name] = Field(default_factory=list)
    retests: list[RetestRule] = Field(default_factory=list)


class NativeObservation(StrictModel):
    task_id: Name
    unit_id: Name
    artifact_version: Name
    observed_at: Name
    revision: Revision
    evidence_refs: Evidence

    @field_validator("observed_at")
    @classmethod
    def valid_time(cls, value):
        instant(value)
        return value


class NodeObservation(NativeObservation):
    kind: Literal["node"]
    node_id: Name


class EffectiveAction(StrictModel):
    occurred_at: Name
    evidence_refs: Evidence

    @field_validator("occurred_at")
    @classmethod
    def valid_time(cls, value):
        instant(value)
        return value


class ApplicationObservation(NativeObservation):
    kind: Literal["application"]
    selection: Literal["recommended", "other", "unknown"]
    effective_candidate_id: Name | None
    reason: Name
    first_effective_action: EffectiveAction | None = None

    @model_validator(mode="after")
    def selection_has_candidate(self):
        if self.selection != "unknown" and self.effective_candidate_id is None:
            raise ValueError("known selections require the effective candidate ID")
        return self


class ResultObservation(NativeObservation):
    kind: Literal["result"]
    goal_id: Name
    action_ref: Name
    outcome: Literal["met", "not_met", "pending", "unknown"]
    execution_status: Literal["completed", "failed", "cancelled", "unknown"]
    quality_status: Literal["passed", "failed", "pending", "unknown"]
    result_refs: list[Name]
    execution_ref: ExecutionRef | None = None
    first_effective_action: EffectiveAction | None = None


OBSERVATION = TypeAdapter(Annotated[
    NodeObservation | ApplicationObservation | ResultObservation, Field(discriminator="kind")
])


def git(repository, *arguments):
    # Project rules are read from tracked Git objects. The checkout is irrelevant.
    command = ["git", "-C", str(repository), *arguments]
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    result = subprocess.run(command, env=environment, capture_output=True, text=True, encoding="utf-8", check=False)
    if result.returncode != 0:
        raise RuleError(f"cannot read configured Git object ({arguments[0]})")
    return result.stdout


def unique_object(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise RuleError("duplicate JSON object field")
    return values


def load_rules(binding, ref):
    repository = Path(binding.repository).resolve()
    if Path(git(repository, "rev-parse", "--show-toplevel").strip()).resolve() != repository:
        raise RuleError("configured repository is not a repository root")
    commit = git(repository, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").strip()
    paths = [f"{binding.directory}/{binding.scene}.json"]
    if binding.project_file is not None:
        paths.insert(0, binding.project_file)
    documents = []
    for path in paths:
        try:
            body = json.loads(git(repository, "show", f"{commit}:{path}"), object_pairs_hook=unique_object)
            document = RuleSet.model_validate(body)
        except ValueError as exc:
            raise RuleError(f"invalid or missing project rules at {path}") from exc
        expected = binding.scene if path == paths[-1] else None
        if document.scene != expected:
            raise RuleError(f"rule scene does not match configured path {path}")
        documents.append(document)
    required = [rule for document in documents for rule in document.required]
    exclusions = [rule for document in documents for rule in document.exclude]
    retests = [rule for document in documents for rule in document.retests]
    ids = [rule.id for rule in (*required, *exclusions)]
    if len(set(ids)) != len(ids):
        raise RuleError("duplicate rule ID across project and scene")
    if len({rule.audit_id for rule in retests}) != len(retests):
        raise RuleError("duplicate retest audit ID across project and scene")
    required_ids = {rule.id for rule in required}
    if any(rule.missing_required is not None and rule.missing_required not in required_ids for rule in retests):
        raise RuleError("retest missing_required must name a published required rule")
    literals = {}
    for rule in required:
        if "equals" in rule.model_fields_set:
            previous = literals.setdefault(rule.field, (rule.id, canonical(rule.equals)))
            if previous[1] != canonical(rule.equals):
                raise RuleError(f"conflicting required rules {previous[0]} and {rule.id}")
    preferences = [preference for doc in documents for preference in doc.preferences]
    return commit, paths, required, exclusions, preferences, retests


def evaluate_retests(site, rules, facts, missing):
    links = {link.audit_id: link.model_dump() for link in site.retest_links}
    for rule in rules:
        triggered = rule.when.matches(facts) if rule.when is not None else rule.missing_required in missing
        explicit = links.get(rule.audit_id)
        if explicit is not None and explicit["triggered"] != triggered:
            raise RuleError(f"retest link conflicts with published rule for {rule.audit_id}")
        refs = [site.native_ref, *site.evidence_refs, *rule.evidence_refs]
        if explicit is not None:
            refs.extend(explicit["evidence_refs"])
        links[rule.audit_id] = {
            "audit_id": rule.audit_id, "triggered": triggered, "evidence_refs": list(dict.fromkeys(refs)),
        }
    return list(links.values())


def evaluate_rules(site, loaded):
    commit, paths, required, exclusions, preferences, retests = loaded
    facts = {**site.facts, "target_version": site.target_version}
    missing = [rule.id for rule in required if not rule.matches(facts)]
    excluded = {}
    legal = []
    for candidate in site.choices:
        reasons = [rule.id for rule in exclusions if not missing and rule.candidate_id == candidate.candidate_id
                   and rule.when.matches(facts)]
        if (candidate.metadata or {}).get("executable") is False:
            reasons.insert(0, "source:not-executable")
        if reasons:
            excluded[candidate.candidate_id] = reasons
        else:
            legal.append(candidate.model_dump(exclude_none=True))
    status = "needs_evidence" if missing else ("blocked", "direct", "needs_model")[min(len(legal), 2)]
    selected = legal[0]["candidate_id"] if status == "direct" else None
    return {
        "status": status, "commit": commit, "rule_paths": paths, "missing": missing,
        "excluded": excluded, "legal_candidates": legal, "preferences": preferences,
        "rule_ids": [rule.id for rule in (*required, *exclusions)],
        "recommended_candidate_id": selected,
        "retest_links": evaluate_retests(site, retests, facts, missing),
    }


def stable_id(kind, key):
    return str(uuid5(NAMESPACE_URL, f"urn:decision-service:project-rules:{kind}:{canonical(key)}"))


class ProjectRules:
    def __init__(self, config, checkpoint):
        self.config = Configuration.model_validate(config)
        self.checkpoint = Path(checkpoint)
        try:
            fd = os.open(self.checkpoint, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        with self.transaction() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS sites (
                    id TEXT PRIMARY KEY,
                    input TEXT NOT NULL,
                    state TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS outbox (
                    site_id TEXT NOT NULL REFERENCES sites(id),
                    operation TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    body TEXT NOT NULL,
                    receipt TEXT,
                    attempted INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    PRIMARY KEY (site_id, operation, revision)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS observations (
                    site_id TEXT NOT NULL REFERENCES sites(id),
                    kind TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    body TEXT NOT NULL,
                    PRIMARY KEY (site_id, kind, revision)
                )
            """)
            conn.execute("CREATE TABLE IF NOT EXISTS delivery_target (id INTEGER PRIMARY KEY, service_url TEXT NOT NULL)")

    @contextmanager
    def transaction(self):
        conn = sqlite3.connect(self.checkpoint)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
        finally:
            conn.close()

    def binding(self, site):
        matching = [binding for binding in self.config.bindings
                    if (binding.workspace_id, binding.project_id, binding.scene) == site.identity()[:3]]
        if not matching:
            raise RuleError("no trusted project and scene binding")
        at = instant(site.observed_at)
        enabled = [binding for binding in matching if instant(binding.enabled_at) <= at and
                   (binding.disabled_at is None or at < instant(binding.disabled_at))]
        if len(enabled) > 1:
            raise RuleError("ambiguous project and scene binding")
        if enabled and site.origin is not None and site.origin.instance_id != enabled[0].multica_instance_id:
            raise RuleError("origin does not match the trusted Multica instance")
        return enabled[0] if enabled else None

    def preview(self, raw, draft_ref):
        site = Site.model_validate(raw)
        binding = self.binding(site)
        if binding is None:
            raise RuleError("scene is outside its configured activation window")
        baseline = load_rules(binding, binding.ref)
        draft = load_rules(binding, draft_ref)
        return {
            "baseline": evaluate_rules(site, baseline),
            "draft": evaluate_rules(site, draft),
            "before": rules_for_preview(baseline),
            "after": rules_for_preview(draft),
        }

    def register(self, raw):
        site = Site.model_validate(raw)
        site_id = stable_id("registration", site.identity())
        frozen = canonical(site.model_dump())
        with self.transaction() as conn:
            prior = conn.execute("SELECT input, state FROM sites WHERE id = ?", (site_id,)).fetchone()
            if prior is not None:
                if prior["input"] != frozen:
                    raise RuleError("different frozen input; use a new question key")
                return json.loads(prior["state"])
            binding = self.binding(site)
            if site.prior_registration_id is not None:
                previous = conn.execute("SELECT input, state FROM sites WHERE id = ?",
                                        (site.prior_registration_id,)).fetchone()
                if previous is None or json.loads(previous["state"])["route"] != "v2":
                    raise RuleError("prior registration is not from the same source unit")
                original = Site.model_validate_json(previous["input"])
                if original.identity()[:5] != site.identity()[:5] or (
                    original.goal_scope, original.success_criteria, original.acceptance_node,
                    original.sample_kind, original.unit_id_source,
                ) != (
                    site.goal_scope, site.success_criteria, site.acceptance_node,
                    site.sample_kind, site.unit_id_source,
                ) or instant(site.observed_at) < instant(original.observed_at):
                    raise RuleError("prior registration is not from the same source unit, goal or node")
            elif binding is not None:
                have_root = conn.execute("""
                    SELECT 1 FROM sites
                    WHERE json_extract(state, '$.route') = 'v2'
                    AND json_extract(input, '$.prior_registration_id') IS NULL
                    AND json_extract(input, '$.workspace_id') = ?
                    AND json_extract(input, '$.project_id') = ?
                    AND json_extract(input, '$.scene') = ?
                    AND json_extract(input, '$.task_id') = ?
                    AND json_extract(input, '$.unit_id') = ?
                    AND json_extract(input, '$.goal_scope') = ?
                    AND json_extract(input, '$.sample_kind') = ?
                    LIMIT 1
                """, (*site.identity()[:5], site.goal_scope, site.sample_kind)).fetchone()
                if have_root:
                    raise RuleError("a frozen root already exists for this unit and goal; link the original registration")
            if binding is None:
                state = {"route": "legacy", "registration_id": None, "checkpoint_key": site_id,
                         "status": "use_original_workflow"}
            else:
                rules = load_rules(binding, binding.ref)
                state = evaluate_rules(site, rules)
                state.update({
                    "route": "v2", "route_version": binding.route_version, "registration_id": site_id,
                    "repository": binding.repository_id or Path(binding.repository).name,
                    "ref": binding.ref, "decision_id": None,
                    "request_id": stable_id("model", site.identity()) if state["status"] == "needs_model" else None,
                    "expected_events": (
                        ["application", "result"] if state["status"] in ("direct", "needs_model") else []
                    ),
                    "feedback": {},
                })
                state["expected_event_ids"] = {
                    kind: stable_id(kind, site_id) for kind in state["expected_events"]
                }
            conn.execute("INSERT INTO sites VALUES (?, ?, ?)", (site_id, frozen, canonical(state)))
            if binding is not None:
                self.queue_registration(conn, site, state)
                if state["request_id"] is not None:
                    self.enqueue(conn, site_id, "evaluate", 1, decision_request(site, state))
            return state

    @staticmethod
    def enqueue(conn, site_id, operation, revision, body):
        conn.execute("INSERT INTO outbox (site_id, operation, revision, body) VALUES (?, ?, ?, ?)",
                     (site_id, operation, revision, canonical(body)))

    def queue_registration(self, conn, site, state):
        site_id = state["registration_id"]
        revision = conn.execute("""
            SELECT coalesce(max(revision), 0) + 1 FROM outbox
            WHERE site_id = ? AND operation = 'registration'
        """, (site_id,)).fetchone()[0]
        self.enqueue(conn, site_id, "registration", revision, registration_request(site, state, revision))

    @staticmethod
    def load_site(conn, registration_id):
        row = conn.execute("SELECT input, state FROM sites WHERE id = ?", (registration_id,)).fetchone()
        if row is None:
            raise RuleError("unknown local registration")
        return Site.model_validate_json(row["input"]), json.loads(row["state"])

    def inspect(self, registration_id):
        with self.transaction() as conn:
            site, state = self.load_site(conn, registration_id)
            return {**state, "frozen": site.model_dump()}

    def record(self, registration_id, raw):
        observation = OBSERVATION.validate_python(raw)
        with self.transaction() as conn:
            site, state = self.load_site(conn, registration_id)
            if state["route"] != "v2":
                raise RuleError("legacy feedback belongs to the original workflow")
            if (observation.task_id, observation.unit_id, observation.artifact_version) != (
                site.task_id, site.unit_id, site.target_version
            ) or instant(observation.observed_at) < instant(site.observed_at):
                raise RuleError("observation does not match the frozen task, unit, version or time")
            kind = observation.kind
            body = canonical(observation.model_dump())
            event_id = state["expected_event_ids"].get(kind)
            if kind != "node" and event_id is None:
                raise RuleError("no such outcome expected for this registration")
            old = conn.execute("""
                SELECT revision, body FROM observations WHERE site_id = ? AND kind = ?
                ORDER BY revision DESC
            """, (registration_id, kind)).fetchall()
            for item in old:
                if item["revision"] == observation.revision:
                    if item["body"] != body:
                        raise RuleError("native observation revision conflict")
                    return {"status": "recorded", "duplicate": True, "event_id": event_id,
                            "revision": observation.revision}
            previous = json.loads(old[0]["body"]) if old else None
            if observation.revision != (old[0]["revision"] + 1 if old else 1):
                raise RuleError("native observation requires the next complete revision")
            if previous and instant(observation.observed_at) < instant(previous["observed_at"]):
                raise RuleError("new native revision predates the previous observation")
            if isinstance(observation, NodeObservation):
                if observation.node_id != site.acceptance_node:
                    raise RuleError("observation does not match the frozen node")
                result = state.get("result")
                if result and result["outcome"] in ("met", "not_met") and (
                    instant(observation.observed_at) > instant(result["observed_at"])
                ):
                    raise RuleError("node correction would postdate the definitive result")
            elif isinstance(observation, ApplicationObservation):
                effective = observation.effective_candidate_id
                if effective is not None and effective not in {
                    candidate["candidate_id"] for candidate in state["legal_candidates"]
                }:
                    raise RuleError("effective candidate is not one of the frozen legal candidates")
                if observation.selection == "recommended" and effective != state["recommended_candidate_id"]:
                    raise RuleError("effective candidate does not match the frozen recommendation")
                if observation.selection == "other" and (
                    effective == state["recommended_candidate_id"] or state["status"] == "needs_model"
                ):
                    raise RuleError("alternate selection needs a settled comparison; use unknown before it")
            else:
                if observation.goal_id != site.goal_scope:
                    raise RuleError("observation does not match the frozen goal scope")
                if site.native_action_ref is not None and observation.action_ref != site.native_action_ref:
                    raise RuleError("result does not match the frozen native action")
                if previous and observation.action_ref != previous["action_ref"]:
                    raise RuleError("a result revision cannot refer to a different native action")
                if observation.outcome in ("met", "not_met") and (
                    "node" not in state or instant(state["node"]["observed_at"]) > instant(observation.observed_at)
                ):
                    raise RuleError("a definitive result requires a matching reached node")
            action = getattr(observation, "first_effective_action", None)
            if action is not None:
                if (
                    site.evidence_ready_at is None
                    or not instant(site.evidence_ready_at) <= instant(action.occurred_at) <= instant(observation.observed_at)
                ):
                    raise RuleError("effective action must follow known evidence readiness")
                if "first_effective_action" in state and state["first_effective_action"] != action.model_dump():
                    raise RuleError("conflicting first effective action")
                state["first_effective_action"] = action.model_dump()
            conn.execute("INSERT INTO observations VALUES (?, ?, ?, ?)",
                         (registration_id, kind, observation.revision, body))
            state[kind] = json.loads(body)
            state.get("recovery", {}).pop(kind, None)
            state["feedback"].pop(kind, None)
            if kind != "node" and state["decision_id"] is not None:
                self.enqueue(conn, registration_id, kind, observation.revision,
                             feedback_request(site, state, observation))
            self.update_registration(conn, site, state)
            return {"status": "recorded", "duplicate": False, "event_id": event_id,
                    "revision": observation.revision}

    def recover(self, registration_id, kind, rows):
        with self.transaction() as conn:
            site, state = self.load_site(conn, registration_id)
        if state["route"] != "v2" or kind not in ("node", *state["expected_events"]):
            raise RuleError("this registration does not expect that recovery action")
        matches = []
        for raw in rows:
            item = OBSERVATION.validate_python(raw)
            if item.kind != kind or (item.task_id, item.unit_id, item.artifact_version) != (
                site.task_id, site.unit_id, site.target_version
            ):
                continue
            if isinstance(item, ResultObservation):
                if item.goal_id != site.goal_scope or (
                    site.native_action_ref is not None and item.action_ref != site.native_action_ref
                ):
                    continue
            if isinstance(item, NodeObservation) and item.node_id != site.acceptance_node:
                continue
            matches.append(raw)
        if len(matches) != 1:
            issue = {"status": "needs_check", "matches": len(matches), "registration_id": registration_id}
            with self.transaction() as conn:
                _, latest = self.load_site(conn, registration_id)
                if kind not in latest:
                    latest.setdefault("recovery", {})[kind] = issue
                    conn.execute("UPDATE sites SET state = ? WHERE id = ?", (canonical(latest), registration_id))
            return issue
        return self.record(registration_id, matches[0])

    def update_registration(self, conn, site, state):
        conn.execute("UPDATE sites SET state = ? WHERE id = ?",
                     (canonical(state), state["registration_id"]))
        self.queue_registration(conn, site, state)

    def record_legacy(self, checkpoint_key, raw):
        event = Feedback.model_validate(raw)
        with self.transaction() as conn:
            site, state = self.load_site(conn, checkpoint_key)
            if state["route"] != "legacy" or event.project_id != site.project_id or any(
                event.subject_ref.get(key) != value for key, value in site.subject().items()
            ):
                raise RuleError("legacy event must belong to the original project and unit")
            operation = f"legacy:{event.event_id}"
            body = event.model_dump(exclude_none=True)
            previous = conn.execute("""
                SELECT body FROM outbox WHERE site_id = ? AND operation = ? AND revision = ?
            """, (checkpoint_key, operation, event.revision)).fetchone()
            if previous is not None and previous["body"] != canonical(body):
                raise RuleError("legacy event revision conflict")
            if previous is None:
                self.enqueue(conn, checkpoint_key, operation, event.revision, body)
            return {"status": "recorded", "event_id": event.event_id,
                    "revision": event.revision, "duplicate": previous is not None}

    def pending(self):
        with self.transaction() as conn:
            return [dict(row) for row in conn.execute("""
                SELECT site_id AS registration_id, operation, revision, attempted, last_error
                FROM outbox WHERE receipt IS NULL ORDER BY rowid
            """)]

    def flush(self, client, *, retry_feedback=False, only_site=None):
        """Deliver eligible rows and optionally retry feedback transport failures."""
        base = client.base_url
        if base.scheme not in ("http", "https") or not base.host or base.userinfo or base.query or base.fragment:
            raise RuleError("service URL must identify an HTTP endpoint without credentials, query or fragment")
        if base.scheme == "http" and base.host not in ("127.0.0.1", "::1", "localhost"):
            raise RuleError("remote service URL requires HTTPS")
        with self.transaction() as conn:
            service_url = str(base)
            conn.execute("INSERT OR IGNORE INTO delivery_target VALUES (1, ?)", (service_url,))
            if conn.execute("SELECT service_url FROM delivery_target WHERE id = 1").fetchone()[0] != service_url:
                raise RuleError("delivery endpoint differs from the original checkpoint endpoint")
        visited = set()
        confirmed = []
        issues = {}
        retryable = set()
        retrying = set()
        delays = iter(_FEEDBACK_RETRY_DELAYS if retry_feedback else ())
        deadline = None
        while True:
            with self.transaction() as conn:
                pending = conn.execute("""
                    SELECT work.*, sites.input,
                           json_extract(sites.state, '$.cover_evidence.comment') AS supplement
                    FROM outbox AS work JOIN sites ON sites.id = work.site_id
                    WHERE work.receipt IS NULL AND (? IS NULL OR work.site_id = ?)
                        AND (work.operation NOT IN ('registration', 'evaluate') OR NOT EXISTS (
                            SELECT 1 FROM outbox AS prior
                            WHERE prior.site_id = work.site_id AND prior.operation = 'registration'
                                AND prior.receipt IS NULL
                                AND prior.revision < CASE WHEN work.operation = 'evaluate' THEN 2
                                                          ELSE work.revision END
                        ))
                    ORDER BY work.rowid
                """, (only_site, only_site)).fetchall()
                item = next((row for row in pending if outbox_key(row) not in visited), None)
                if item is not None:
                    key = outbox_key(item)
                    visited.add(key)
                    conn.execute("""
                        UPDATE outbox SET attempted = 1 WHERE site_id = ? AND operation = ? AND revision = ?
                    """, key)
            if item is None:
                delay = next(delays, None)
                if not retryable or delay is None:
                    break
                if deadline is None:
                    deadline = monotonic() + _FEEDBACK_RETRY_BUDGET
                if deadline - monotonic() <= delay:
                    break
                sleep(delay)
                retrying, retryable = retryable, set()
                visited.difference_update(retrying)
                continue
            try:
                project_id = Site.model_validate_json(item["input"]).project_id
                initial_registration = None
                if item["operation"] == "evaluate":
                    with self.transaction() as conn:
                        first = conn.execute("""
                            SELECT body FROM outbox
                            WHERE site_id = ? AND operation = 'registration' AND revision = 1
                        """, (item["site_id"],)).fetchone()
                    initial_registration = json.loads(first["body"])
                response = deliver(client, item, project_id, initial_registration,
                                   feedback_deadline=deadline if key in retrying else None)
                with self.transaction() as conn:
                    row = conn.execute("""
                        SELECT receipt FROM outbox WHERE site_id = ? AND operation = ? AND revision = ?
                    """, key).fetchone()
                    if row["receipt"] is None:
                        self.acknowledge(conn, item, response)
                        conn.execute("""
                            UPDATE outbox SET receipt = ?, last_error = NULL
                            WHERE site_id = ? AND operation = ? AND revision = ?
                        """, (canonical(response), *key))
                confirmed.append(dict(zip(("registration_id", "operation", "revision"), key)))
                issues.pop(key, None)
            except (httpx.HTTPError, RuleError) as exc:
                error = type(exc).__name__ if isinstance(exc, httpx.HTTPError) else str(exc)
                with self.transaction() as conn:
                    conn.execute("""
                        UPDATE outbox SET last_error = ?
                        WHERE site_id = ? AND operation = ? AND revision = ? AND receipt IS NULL
                    """, (error, *key))
                issues[key] = {"registration_id": key[0], "operation": key[1],
                               "revision": key[2], "error": error}
                if (retry_feedback and (key[1] in ("application", "result") or key[1].startswith("legacy:"))
                        and isinstance(exc, (httpx.NetworkError, httpx.RemoteProtocolError))):
                    retryable.add(key)
        return {"confirmed": confirmed, "pending": self.pending(), "errors": list(issues.values())}

    def acknowledge(self, conn, item, response):
        operation = item["operation"]
        if operation == "registration" or operation.startswith("legacy:"):
            return
        site, state = self.load_site(conn, item["site_id"])
        body = json.loads(item["body"])
        if operation == "evaluate":
            candidate_id = response.get("candidate_id")
            state["service_candidate_id"] = candidate_id
            state["decision_id"] = response["decision_id"]
            if response["status"] == "complete" and response.get("disposition") == "suggested":
                candidate = next((candidate for candidate in state["legal_candidates"]
                                  if candidate["candidate_id"] == candidate_id), None)
                if candidate is None or response.get("parameters") != candidate["parameters"]:
                    raise RuleError("recommendation differs from the frozen legal choices")
                state["recommended_candidate_id"] = candidate_id
                state["status"] = "suggested"
            else:
                state["status"] = "unresolved"
            for row in conn.execute("""
                SELECT body FROM observations WHERE site_id = ? AND kind IN ('application', 'result')
                ORDER BY rowid
            """, (item["site_id"],)).fetchall():
                native = OBSERVATION.validate_json(row["body"])
                self.enqueue(conn, item["site_id"], native.kind, native.revision, feedback_request(site, state, native))
        else:
            if state[operation]["revision"] != body["revision"]:
                return
            state["feedback"][operation] = {
                "kind": operation, "event_id": body["event_id"], "revision": body["revision"],
                "receipt_id": response["receipt_id"],
            }
        self.update_registration(conn, site, state)


def rules_for_preview(loaded):
    _, _, required, exclusions, preferences, retests = loaded
    return {
        "required": [rule.model_dump(exclude_unset=True) for rule in required],
        "exclude": [rule.model_dump(exclude_unset=True) for rule in exclusions],
        "preferences": preferences,
        "retests": [rule.model_dump(exclude_unset=True) for rule in retests],
    }


def decision_request(site, state):
    context = {
        "scene": site.scene, "rule_commit": state["commit"], "rule_ids": state["rule_ids"],
        "preferences": state["preferences"], "success_criteria": site.success_criteria,
        "facts": {**site.facts, "target_version": site.target_version}, "evidence_refs": site.evidence_refs,
    }
    return Evaluate(
        schema_version=1, request_id=state["request_id"], project_id=site.project_id,
        kind="choice", question=site.question, subject_ref=site.subject(), context=context,
        snapshot={"state_digest": digest(context), "candidate_digest": digest(state["legal_candidates"])},
        choices=[Candidate.model_validate(choice) for choice in state["legal_candidates"]],
        recall=site.recall, bank_ids=site.bank_ids, expects_application=True,
    ).model_dump(exclude_none=True)


def registration_request(site, state, revision):
    excluded = state["excluded"]
    missing = state["missing"]
    candidates = []
    for candidate in site.choices:
        reasons = [*excluded.get(candidate.candidate_id, ()), *missing]
        candidates.append({
            "candidate_id": candidate.candidate_id, "description": candidate.description,
            "eligible": not reasons, "reason": ", ".join(reasons) if reasons else None,
        })
    application = state.get("application")
    result = state.get("result")
    node = state.get("node")
    ids = state["expected_event_ids"]
    body = {
        "schema_version": 1, "registration_id": state["registration_id"], "revision": revision,
        "scene_id": site.scene, "registered_at": site.observed_at, "sample_kind": site.sample_kind,
        "subject_ref": site.subject(), "previous_registration_id": site.prior_registration_id,
        "rule": {"repository": state["repository"], "commit": state["commit"], "clause_ids": state["rule_ids"]},
        "goal": {"goal_id": site.goal_scope, "criterion": site.success_criteria},
        "assignee": site.owner_ref, "artifact_version": site.target_version,
        "evidence_refs": list(dict.fromkeys([site.native_ref, *site.evidence_refs,
                                             *state.get("cover_evidence", {}).get("refs", [])])),
        "missing_evidence": missing, "candidates": candidates,
        "decision": {
            "path": ("service" if state["request_id"] is not None
                     else "rule" if state["status"] == "direct" else state["status"]),
            "selected_candidate_id": state["recommended_candidate_id"],
            "decision_id": state["decision_id"],
            "request_id": state["request_id"] if state["decision_id"] is not None else None,
        },
        "node": {
            "node_id": site.acceptance_node, "recheck_at": site.recheck_at,
            "recheck_condition": site.recheck_condition or site.acceptance_node,
            "reached_at": node["observed_at"] if node else None,
            "evidence_refs": node["evidence_refs"] if node else [],
        },
        "expected_events": [{"kind": kind, "event_id": event_id} for kind, event_id in ids.items()],
        "feedback": [state["feedback"][kind] for kind in sorted(state["feedback"])],
        "application": None if application is None else {
            "event_id": ids["application"],
            **{key: application[key] for key in ("revision", "observed_at", "artifact_version",
                                                  "selection", "effective_candidate_id", "evidence_refs")},
        },
        "result": None if result is None else {
            "event_id": ids["result"],
            **{key: result[key] for key in ("revision", "observed_at", "goal_id", "artifact_version",
                                             "outcome", "evidence_refs")},
        },
        "evidence_ready_at": site.evidence_ready_at, "first_effective_action": state.get("first_effective_action"),
        "case_refs": [case.model_dump() for case in site.case_refs],
    }
    if site.origin is not None:
        body["origin"] = site.origin.model_dump()
    links = state.get("retest_links")
    if links is None:
        links = [link.model_dump() for link in site.retest_links]
    if links:
        body["retest_links"] = links
    return body


def feedback_request(site, state, observation):
    kind = observation.kind
    is_result = isinstance(observation, ResultObservation)
    ended = is_result and observation.execution_status != "unknown"
    execution_state = "ended" if ended else "unknown"
    execution_ref = observation.execution_ref if is_result else None
    if is_result:
        payload = {
            "execution_status": observation.execution_status, "quality_status": observation.quality_status,
            "result_refs": observation.result_refs, "evidence_refs": observation.evidence_refs,
        }
    else:
        payload = {
            "application_status": {"recommended": "applied", "other": "not_applied", "unknown": "unknown"}[
                observation.selection
            ],
            "recommended_candidate_id": state["service_candidate_id"],
            "effective_candidate_id": observation.effective_candidate_id,
            "reason_codes": [observation.reason], "evidence_refs": observation.evidence_refs,
        }
    return Feedback.model_validate({
        "schema_version": 1, "event_id": state["expected_event_ids"][kind],
        "revision": observation.revision,
        "supersedes_revision": observation.revision - 1 if observation.revision > 1 else None,
        "kind": kind, "project_id": site.project_id, "decision_ids": [state["decision_id"]],
        "subject_ref": site.subject(), "observed_at": observation.observed_at,
        "execution_ref": None if execution_ref is None else execution_ref.model_dump(),
        "execution_state": execution_state,
        "coverage_observation": {
            "scope_ref": site.task_id, "observed_at": observation.observed_at, "scope_complete": False,
            "units": [{
                "unit_id": site.unit_id, "state": "ended" if ended else "unknown",
                "expects_result": "result" in state["expected_event_ids"],
                "execution_ref": None if execution_ref is None else execution_ref.model_dump(),
            }],
        },
        "payload": payload,
    }).model_dump(exclude_none=True)


def outbox_key(item):
    return item["site_id"], item["operation"], item["revision"]


def response_json(response):
    try:
        body = response.json()
    except ValueError:
        body = None
    if not response.is_success:
        error = body.get("error") if isinstance(body, dict) else None
        code = error.get("code") if isinstance(error, dict) else None
        suffix = f" ({code})" if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,60}", code) else ""
        raise RuleError(f"service returned HTTP {response.status_code}{suffix}")
    if not isinstance(body, dict):
        raise RuleError("service returned an invalid JSON response")
    return body


def same_fields(expected, received):
    """Check a read-back's frozen fields; v2 may return normalized timestamps."""
    if isinstance(expected, dict):
        if not isinstance(received, dict):
            return False
        for key, value in expected.items():
            if key not in received:
                if value is None:
                    continue
                return False
            other = received[key]
            if key.endswith("_at") and isinstance(value, str) and isinstance(other, str):
                try:
                    if instant(value) == instant(other):
                        continue
                except ValueError:
                    pass
            if not same_fields(value, other):
                return False
        return True
    if isinstance(expected, list):
        return isinstance(received, list) and len(expected) == len(received) and all(
            same_fields(left, right) for left, right in zip(expected, received)
        )
    return type(expected) is type(received) and expected == received


def post_registration(client, collection, project_id, body):
    receipt = response_json(client.post(collection, json=body))
    registration = receipt.get("registration")
    if not isinstance(registration, dict) or registration.get("project_id") != project_id or not same_fields(
        body, registration
    ):
        raise RuleError("registration acknowledgement does not match the frozen revision")
    return receipt


def deliver(client, item, project_id, initial_registration=None, *, feedback_deadline=None):
    body = json.loads(item["body"])
    operation = item["operation"]
    attempted = item["attempted"]
    collection = f"/v2/projects/{quote(project_id, safe='')}/registrations"
    if operation == "registration":
        if attempted:
            response = client.get(
                f"{collection}/{quote(body['registration_id'], safe='')}", params={"revision": body["revision"]},
            )
            if response.status_code not in (403, 404):
                remote = response_json(response)
                if remote.get("project_id") != project_id or not same_fields(body, remote):
                    raise RuleError("registration read-back does not match the frozen revision")
                return {"registration_id": body["registration_id"], "revision": body["revision"]}
        if (body["revision"] == 2 and body["scene_id"] == "cover.internal_review"
                and "supplement" in item.keys() and item["supplement"]):
            collection += f"/{quote(body['registration_id'], safe='')}/cover-evidence"
        post_registration(client, collection, project_id, body)
        return {"registration_id": body["registration_id"], "revision": body["revision"]}

    if operation == "evaluate":
        response = client.get("/v1/decisions", params={"request_id": body["request_id"]}) if attempted else None
        if response is None or response.status_code == 404:
            # A v2 project reader may see another caller's registration. A replayed write
            # proves this credential is still the original producer before opening a v1 decision.
            receipt = post_registration(client, collection, project_id, initial_registration)
            if receipt.get("duplicate") is not True:
                raise RuleError("the original registration must be available before requesting a decision")
            response = client.post("/v1/decisions/evaluate", json=body)
        decision = response_json(response)
        if (
            decision.get("request_id") != body["request_id"] or decision.get("project_id") != project_id
            or not same_fields(body["subject_ref"], decision.get("subject_ref"))
            or not same_fields(body["snapshot"], decision.get("snapshot"))
            or decision.get("candidate_digest") != digest(body["choices"])
            or not isinstance(decision.get("decision_id"), str) or not decision["decision_id"]
        ):
            raise RuleError("decision does not match the frozen request")
        if decision.get("status") == "processing":
            raise RuleError("decision is still processing")
        if decision.get("status") not in ("complete", "unknown"):
            raise RuleError("unrecognized decision status")
        return {key: decision.get(key) for key in ("decision_id", "status", "disposition", "candidate_id", "parameters")}

    def feedback_request(method, path, **kwargs):
        if feedback_deadline is not None:
            remaining = feedback_deadline - monotonic()
            if remaining <= 0:
                raise httpx.TimeoutException("feedback retry budget elapsed")
            kwargs["timeout"] = httpx.Timeout(**{
                name: remaining if value is None else min(remaining, value)
                for name, value in client.timeout.as_dict().items()
            })
        return method(path, **kwargs)

    if attempted or operation.startswith("legacy:"):
        original = response_json(feedback_request(client.get, f"/v1/decisions/{quote(body['decision_ids'][0], safe='')}"))
        if original.get("project_id") != project_id or not same_fields(
            body["subject_ref"], original.get("subject_ref")
        ):
            raise RuleError("feedback does not match the original project and unit")
        for event in original.get("feedback", []):
            if event.get("event_id") == body["event_id"] and event.get("revision") == body["revision"]:
                if not same_fields(body, event) or not isinstance(event.get("receipt_id"), str):
                    raise RuleError("v1 feedback read-back conflicts with the frozen event")
                return {"receipt_id": event["receipt_id"]}
    receipt = response_json(feedback_request(client.post, "/v1/decision-feedback", json=body))
    if (
        receipt.get("received") is not True or receipt.get("event_id") != body["event_id"]
        or receipt.get("revision") != body["revision"]
        or not isinstance(receipt.get("receipt_id"), str) or not receipt["receipt_id"]
    ):
        raise RuleError("v1 feedback acknowledgement does not match the frozen event")
    return {"receipt_id": receipt["receipt_id"]}


def cli(argv=None):
    parser = argparse.ArgumentParser(description="Freeze, preview and synchronize project decision rules.")
    parser.add_argument("--config", type=Path, required=True, help="trusted host bindings JSON")
    parser.add_argument("--checkpoint", type=Path, required=True, help="private, durable source SQLite path")
    parser.add_argument("--offline", action="store_true", help="only write the local checkpoint")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("register", help="read a native assessment snapshot from stdin")
    preview = commands.add_parser("preview", help="compare published rules with an explicit draft revision")
    preview.add_argument("--draft-ref", required=True)
    for command in ("inspect", "record", "recover", "legacy-feedback"):
        subparser = commands.add_parser(command)
        subparser.add_argument("registration_id", help="registration ID, or checkpoint key for legacy-feedback")
        if command == "recover":
            subparser.add_argument("kind", choices=("application", "result", "node"))
    commands.add_parser("pending", help="list unresolved local deliveries")
    commands.add_parser("flush", help="read back and deliver frozen outbox entries")
    args = parser.parse_args(argv)
    try:
        tool = ProjectRules(
            json.loads(args.config.read_text(encoding="utf-8"), object_pairs_hook=unique_object),
            args.checkpoint,
        )
        command = args.command
        if command == "preview":
            output = tool.preview(json.load(sys.stdin), args.draft_ref)
        elif command == "register":
            output = tool.register(json.load(sys.stdin))
        elif command == "inspect":
            output = tool.inspect(args.registration_id)
        elif command == "record":
            output = tool.record(args.registration_id, json.load(sys.stdin))
        elif command == "legacy-feedback":
            output = tool.record_legacy(args.registration_id, json.load(sys.stdin))
        elif command == "recover":
            rows = json.load(sys.stdin)
            if not isinstance(rows, list):
                raise RuleError("recover requires a list of native observations")
            output = tool.recover(args.registration_id, args.kind, rows)
        else:
            output = {"pending": tool.pending()}
        error = False
        if command in ("register", "record", "legacy-feedback", "recover", "flush") and not args.offline:
            url = os.environ.get("DECISION_PROJECT_SERVICE_URL")
            token = os.environ.get("DECISION_PROJECT_TOKEN")
            if url and token:
                with httpx.Client(base_url=url, headers={"Authorization": f"Bearer {token}"},
                                  timeout=15, follow_redirects=False, trust_env=False) as client:
                    delivery = tool.flush(client, retry_feedback=True)
                if command == "register" and output["registration_id"] is not None:
                    output = tool.inspect(output["registration_id"])
                output = delivery if command == "flush" else {**output, "delivery": delivery}
                error = bool(delivery["pending"])
            elif command == "flush" or url or token:
                output["error"] = "both service URL and source credential are required for online delivery"
                error = True
        print(canonical(output))
        return 2 if error else 0
    except (OSError, sqlite3.Error, ValueError, httpx.InvalidURL) as exc:
        if isinstance(exc, ValidationError):
            message = exc.json(include_url=False, include_input=False, include_context=False)
        else:
            message = str(exc)
        print(canonical({"error": message}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(cli())
