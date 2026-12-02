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


def registration_outcomes(conn, project_id, registrations):
    """Read current statuses together for registrations already visible to the caller."""
    if not registrations:
        return {}
    histories = {}
    for row in conn.execute("""
        SELECT target.registration_id, observation.body
        FROM v2_decision_outcome_targets AS target
        LEFT JOIN v2_decision_outcome_observations AS observation
            USING (project_id, registration_id)
        WHERE target.project_id = ? AND target.registration_id IN (SELECT value FROM json_each(?))
        ORDER BY target.registration_id, observation.revision DESC
    """, (project_id, canonical(list(registrations)))):
        history = histories.setdefault(row["registration_id"], [])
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
        outcomes[registration_id] = {"outcome_status": status, "outcome_source": source}
    return outcomes
