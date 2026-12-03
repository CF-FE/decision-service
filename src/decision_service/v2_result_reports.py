"""Result receipt history and provenance attested by an enrolled native adapter."""

from hashlib import sha256
import hmac
import json
from typing import Annotated, Literal

from pydantic import StringConstraints, model_validator

from .errors import APIError
from .models import NativeMulticaID, StrictModel
from .storage import canonical
from .v2_outcome_projection import project_observations


OriginalReference = Annotated[str, StringConstraints(min_length=1, max_length=4000, pattern=r"\S")]


class NativeActor(StrictModel):
    kind: Literal["agent", "member"]
    id: NativeMulticaID


class NativeFollowup(StrictModel):
    actor: NativeActor
    reference: OriginalReference


class ReportAttestation(StrictModel):
    verifier: NativeActor | None = None
    native_reporter: NativeActor | None = None
    represented: NativeActor | None = None
    report_reference: OriginalReference | None = None
    delegation_reference: OriginalReference | None = None
    dot_followup: NativeFollowup | None = None
    signature: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]

    @model_validator(mode="after")
    def check_native_reports(self):
        if (not any((self.verifier, self.native_reporter, self.dot_followup))
                or (self.native_reporter is None) != (self.report_reference is None)
                or (self.represented is None) != (self.delegation_reference is None)
                or (self.represented is not None
                    and (self.native_reporter is None or self.represented == self.native_reporter))):
            raise ValueError("Native reporting and delegation require matching identities and references")
        return self


def report_provenance(settings, caller, project_id, registration_id, business_payload, attestation):
    result = {"reporter": {"scope": caller.caller_scope}, "report_method": "unknown"}
    if attestation is None:
        return result
    attester = next((item for item in settings.decision_outcome_report_attesters
                     if (item.project_id, item.caller_scope) == (project_id, caller.caller_scope)), None)
    if attester is None:
        raise APIError("forbidden_scope")
    native = attestation.model_dump(exclude={"signature"})
    try:
        signed = canonical(["decision-service.outcome-report.v1", project_id, registration_id,
                            caller.caller_scope, business_payload, native]).encode("utf-8")
    except UnicodeError:
        raise APIError("invalid_request") from None
    signature = hmac.new(attester.secret.get_secret_value().encode("utf-8"), signed, sha256).hexdigest()
    if not hmac.compare_digest(signature, attestation.signature):
        raise APIError("forbidden_scope")
    if attestation.verifier is not None and business_payload["verification"] is None:
        raise APIError("invalid_request")
    if attestation.native_reporter is not None:
        result["report_method"] = "delegated" if attestation.represented is not None else "direct"
    return {**native, **result}


def _source_fields(provenance):
    return {
        "verifier": provenance.get("verifier"),
        "reporter": provenance.get("reporter"),
        "report_method": provenance.get("report_method", "unknown"),
        "native_reporter": provenance.get("native_reporter"),
        "represented": provenance.get("represented"),
        "report_reference": provenance.get("report_reference"),
        "delegation_reference": provenance.get("delegation_reference"),
        "dot_followup": provenance.get("dot_followup"),
    }


_FIRST_REGISTRATION_RECEIPTS = """
    SELECT registered.project_id, registered.registration_id,
           min(registered.revision) AS first_revision
    FROM requested
    CROSS JOIN v2_registration_revisions AS registered
    WHERE (registered.project_id, registered.registration_id) = (requested.project_id, requested.registration_id)
      AND registered.revision <= requested.revision
      AND json_type(registered.body, '$.result') = 'object'
    GROUP BY registered.project_id, registered.registration_id,
             json_extract(registered.body, '$.result.event_id'), json_extract(registered.body, '$.result.revision')
"""


def add_result_report_counts(conn, items):
    """Count the same history as latest detail for the authorized page rows."""
    if not items:
        return
    requested = [[item["project_id"], item["registration_id"], item["revision"]] for item in items]
    counts = {(row["project_id"], row["registration_id"]): row["total"] for row in conn.execute(f"""
        WITH requested(project_id, registration_id, revision) AS (
            SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]'), json_extract(value, '$[2]')
            FROM json_each(?)
        ),
        first_receipts AS ({_FIRST_REGISTRATION_RECEIPTS}),
        report_counts(project_id, registration_id, total) AS (
            SELECT project_id, registration_id, count(*)
            FROM first_receipts
            GROUP BY project_id, registration_id
            UNION ALL
            SELECT target.project_id, target.registration_id, count(*)
            FROM requested
            CROSS JOIN v2_decision_outcome_targets AS target
            CROSS JOIN v2_decision_outcome_observations AS observation
            WHERE (target.project_id, target.registration_id) = (requested.project_id, requested.registration_id)
              AND (observation.project_id, observation.registration_id) = (target.project_id, target.registration_id)
            GROUP BY target.project_id, target.registration_id
        )
        SELECT project_id, registration_id, sum(total) AS total
        FROM report_counts
        GROUP BY project_id, registration_id
    """, (canonical(requested),))}
    for item in items:
        item["result_report_count"] = counts.get((item["project_id"], item["registration_id"]), 0)


def _registration_reports(conn, key, registration, revision, has_target):
    current = registration["result"]
    rows = conn.execute(f"""
        WITH requested(project_id, registration_id, revision) AS (VALUES (?, ?, ?)),
             first_receipts AS ({_FIRST_REGISTRATION_RECEIPTS})
        SELECT registered.revision, registered.received_at,
               json_extract(registered.body, '$.result') AS result,
               reporter.caller_scope
        FROM first_receipts
        JOIN v2_registration_revisions AS registered
          ON (registered.project_id, registered.registration_id, registered.revision)
           = (first_receipts.project_id, first_receipts.registration_id, first_receipts.first_revision)
        LEFT JOIN v2_registration_result_reporters AS reporter
          ON (reporter.project_id, reporter.registration_id, reporter.revision)
           = (registered.project_id, registered.registration_id, registered.revision)
    """, (*key, revision))
    for row in rows:
        result = json.loads(row["result"])
        yield {
            "source": "registration",
            "revision": result["revision"],
            "registration_revision": row["revision"],
            "occurred_at": result["observed_at"],
            "first_received_at": row["received_at"],
            "status": result["outcome"],
            "effective": not has_target and result == current,
            "conflicting": False,
            "reason": None,
            "verification_registration_id": key[1],
            "verification_registration_revision": row["revision"],
            "verification_artifact_version": result["artifact_version"],
            "source_ref": None,
            "evidence_refs": result["evidence_refs"],
            "supersedes_revision": None,
            **_source_fields({"reporter": {"scope": row["caller_scope"]}} if row["caller_scope"] is not None else {}),
        }


def _direct_reports(conn, key, registration, cutoff):
    rows = conn.execute("""
        SELECT observation.body, provenance.body AS provenance
        FROM v2_decision_outcome_observations AS observation
        LEFT JOIN v2_decision_outcome_report_provenance AS provenance
          USING (project_id, registration_id, revision)
        WHERE observation.project_id = ? AND observation.registration_id = ?
          AND (? IS NULL OR json_extract(observation.body, '$.recorded_at') < ?)
        ORDER BY observation.revision DESC
    """, (*key, cutoff, cutoff)).fetchall()
    observations = [json.loads(row["body"]) for row in rows]
    status, _, current, frontier = project_observations(registration, observations)
    conflicting = {observation["revision"] for observation in frontier} if status == "conflict" else set()
    for observation, row in zip(observations, rows):
        verification = observation["verification"]
        yield {
            "source": "direct",
            "revision": observation["revision"],
            "registration_revision": observation["application_registration_revision"],
            "occurred_at": verification["occurred_at"] if verification is not None else None,
            "first_received_at": observation["recorded_at"],
            "status": observation["outcome"],
            "effective": observation is current,
            "conflicting": observation["revision"] in conflicting,
            "reason": observation["reason"],
            "verification_registration_id": observation["verification_registration_id"],
            "verification_registration_revision": observation["verification_registration_revision"],
            "verification_artifact_version": observation["verification_artifact_version"],
            "source_ref": verification["evidence_ref"] if verification is not None else None,
            "evidence_refs": observation["evidence_refs"],
            "supersedes_revision": observation["supersedes_revision"],
            **_source_fields(json.loads(row["provenance"]) if row["provenance"] is not None else {}),
        }


def result_reports(conn, key, row, *, limit, cursor):
    registration = json.loads(row["body"])
    cutoff = row["received_at"] if row["revision"] != row["latest_revision"] else None
    has_target = conn.execute("""
        SELECT 1 FROM v2_decision_outcome_targets
        WHERE project_id = ? AND registration_id = ?
          AND (? IS NULL OR json_extract(body, '$.frozen_at') < ?)
    """, (*key, cutoff, cutoff)).fetchone() is not None
    reports = list(_registration_reports(conn, key, registration, row["revision"], has_target))
    if has_target:
        reports.extend(_direct_reports(conn, key, registration, cutoff))
    reports.sort(key=lambda item: (item["first_received_at"], item["source"], item["revision"]), reverse=True)
    if cursor is not None:
        index = next((index for index, item in enumerate(reports) if _report_cursor(item) == cursor), None)
        if index is None:
            raise APIError("invalid_request")
        reports = reports[index + 1:]
    items = reports[:limit]
    return {"items": items, "next_cursor": _report_cursor(items[-1]) if len(reports) > limit else None}


def _report_cursor(item):
    return f'{item["source"]}:{item["revision"]}'
