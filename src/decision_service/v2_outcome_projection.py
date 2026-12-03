"""The current direct result derived from a registration and its observations."""

import json
from typing import Literal

from .storage import canonical


Outcome = Literal["met", "not_met", "pending", "undetermined"]
RegistrationOutcomeStatus = Literal[Outcome, "conflict", "unknown", "no_result"]
TERMINAL = {"met", "not_met"}


def ordered_after(later, earlier):
    if later["stream_id"] is not None and later["stream_id"] == earlier["stream_id"]:
        return later["occurred_at"] >= earlier["occurred_at"] and later["sequence"] > earlier["sequence"]
    return later["occurred_at"] > earlier["occurred_at"]


def observation_matches(observation, registration):
    application = registration["application"]
    action = registration["first_effective_action"]
    execution = observation["execution"]
    return (application == observation["application"] and action is not None
            and action["occurred_at"] == execution["occurred_at"]
            and execution["evidence_ref"] in action["evidence_refs"])


def project_observations(current, observations):
    matching = [item for item in observations if observation_matches(item, current)]
    superseded = {item["supersedes_revision"] for item in matching}
    current_observations = [item for item in matching if item["revision"] not in superseded]
    latest = current_observations[0] if current_observations else None
    # A correction inherits the original verification's position. Its own
    # event records when the evidence changed, without becoming a new test.
    decisions = [item for item in current_observations if item["outcome"] in TERMINAL]
    frontier = [item for item in decisions if not any(
        ordered_after(other["verification_basis"], item["verification_basis"]) for other in decisions
    )]
    statuses = {item["outcome"] for item in frontier}
    if len(statuses) > 1:
        return "conflict", latest, None, frontier
    if frontier:
        effective = max(frontier, key=lambda item: (item["verification_basis"]["occurred_at"], item["revision"]))
    else:
        withdrawal = next((item for item in current_observations if item["supersedes_revision"] is not None), None)
        effective = withdrawal or latest
    return effective["outcome"] if effective else "pending", latest, effective, frontier


def _overdue_verification(registration, target, as_of):
    application = registration["application"]
    action = registration["first_effective_action"]
    if (application is None or application["selection"] == "unknown"
            or application["effective_candidate_id"] is None or action is None):
        return None
    adopted_at, executed_at = application["observed_at"], action["occurred_at"]
    if not target["frozen_at"] < adopted_at <= executed_at <= as_of or (
        adopted_at == executed_at and not set(application["evidence_refs"]).intersection(action["evidence_refs"])
    ):
        return None
    node = registration["node"]
    if not any(instant is not None and instant <= as_of for instant in (node["recheck_at"], node["reached_at"])):
        return None
    return {
        "status": "pending",
        "registration_revision": target["registration_revision"],
        "frozen_at": target["frozen_at"],
        "artifact_version": registration["artifact_version"],
        "assignee": registration["assignee"],
        "frozen_assignee": target["frozen_assignee"],
        "node_id": node["node_id"],
        "recheck_at": node["recheck_at"],
        "reached_at": node["reached_at"],
        "evidence_refs": registration["evidence_refs"],
        "first_effective_action": action,
    }


def registration_outcomes(conn, project_id, registrations, *, due_as_of=None):
    """Read current statuses together for registrations already visible to the caller."""
    if not registrations:
        return {}
    histories = {}
    targets = {}
    for row in conn.execute("""
        SELECT target.registration_id, target.registration_revision,
               json_extract(target.body, '$.frozen_at') AS frozen_at,
               json_extract(frozen.body, '$.assignee') AS frozen_assignee, observation.body
        FROM v2_decision_outcome_targets AS target
        LEFT JOIN v2_registration_revisions AS frozen
            ON ? AND (frozen.project_id, frozen.registration_id, frozen.revision)
                = (target.project_id, target.registration_id, target.registration_revision)
        LEFT JOIN v2_decision_outcome_observations AS observation
            ON (observation.project_id, observation.registration_id) = (target.project_id, target.registration_id)
        WHERE target.project_id = ? AND target.registration_id IN (SELECT value FROM json_each(?))
        ORDER BY target.registration_id, observation.revision DESC
    """, (due_as_of is not None, project_id, canonical(list(registrations)))):
        history = histories.setdefault(row["registration_id"], [])
        targets.setdefault(row["registration_id"], row)
        if row["body"] is not None:
            history.append(json.loads(row["body"]))
    outcomes = {}
    for registration_id, registration in registrations.items():
        if registration_id in histories:
            status, _, _, _ = project_observations(registration, histories[registration_id])
            source = "direct"
        elif (result := registration["result"]) is not None:
            status, source = result["outcome"], "registration"
        else:
            status, source = "no_result", None
        outcome = {"outcome_status": status, "outcome_source": source}
        if due_as_of is not None and source == "direct" and status == "pending":
            due = _overdue_verification(registration, targets[registration_id], due_as_of)
            if due is not None:
                outcome["due_outcome"] = due
        outcomes[registration_id] = outcome
    return outcomes
