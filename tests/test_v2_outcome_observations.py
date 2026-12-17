"""Service-level tests of action outcomes using an isolated cover-review ledger."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime
from hashlib import sha256
import hmac
import json
import sqlite3
from threading import Barrier
from time import time

import pytest

from decision_service import v2_audit, v2_decision_outcomes, v2_ledger
from decision_service.app import create_app
from decision_service.settings import Settings
from decision_service.storage import canonical
from decision_service.v2_decision_outcomes import ObserveOutcome
from decision_service.v2_result_reports import ReportAttestation
from decision_service.workspace_directory import appointment_path
from test_service import evaluate, provider_choice, request, workflow
from test_v2_ledger import PROJECT_ID, REGISTRATIONS, ROOT, auth, example
from test_workspace_registration import A, FIRST, NEXT, USER, WS


OTHER_PROJECT = "20000000-0000-4000-8000-000000000002"
REGISTERED = "2026-12-01T01:00:00Z"
REWORK_RECORDED = "2026-12-01T01:05:00Z"
FROZEN = "2026-12-01T01:06:00.000000Z"
APPLIED = "2026-12-01T01:10:00Z"
EXECUTED = "2026-12-01T01:12:00Z"
VERIFIED = "2026-12-01T01:20:00Z"
AFTER_CHECKS = "2026-12-01T01:50:00Z"
INITIAL_REWORK_REASON = "修改前的 160px 封面无法辨识人物"
GOAL_CRITERION = "独立首读可从同版 160px 封面辨识指定人物"
EXECUTOR = "fixture-cover-executor"
READER = "fixture-cover-reader"
REVIEWER = "fixture-cover-reviewer"
OTHER_EXECUTOR = "fixture-other-executor"
REGISTER_ONLY = "fixture-register-only"
OUTSIDE_READER = "fixture-outside-reader"
SCENE_READBACK = f"{ROOT}/decision-outcomes"


def caller(scope, project, grants):
    return {"caller_scope": scope, "project_ids": [project], "bank_ids": [], "v2_grants": {project: grants}}


@pytest.fixture
def cover_review(tmp_path, monkeypatch):
    current = FROZEN

    def advance_clock(value):
        nonlocal current
        next_value = v2_ledger.timestamp(value)
        assert next_value >= current
        current = next_value

    monkeypatch.setattr(v2_decision_outcomes, "now", lambda: current)
    monkeypatch.setattr(v2_ledger, "now", lambda: current)
    monkeypatch.setattr(v2_audit, "now", lambda: current)
    settings = Settings(
        db_path=tmp_path / "cover-review.sqlite3",
        decision_outcome_pilot={"project_id": PROJECT_ID, "scene_id": "cover.internal_review",
                                "caller_scope": "cover-executor", "active_after": "2026-12-01T00:00:00Z"},
        callers={
            EXECUTOR: caller("cover-executor", PROJECT_ID, ["register", "read"]),
            READER: caller("cover-reader", PROJECT_ID, ["read"]),
            REVIEWER: caller("cover-reviewer", PROJECT_ID, ["read", "review"]),
            OTHER_EXECUTOR: caller("other-executor", PROJECT_ID, ["register", "read"]),
            REGISTER_ONLY: caller("registration-only", PROJECT_ID, ["register"]),
            OUTSIDE_READER: caller("outside-reader", OTHER_PROJECT, ["read"]),
        },
    )

    def unexpected_recall(*_args):
        pytest.fail("project-local outcome lookup unexpectedly invoked Hindsight")

    app = create_app(settings, decide=provider_choice, retrieve=unexpected_recall)
    original = example(
        registered_at=REGISTERED,
        registration_id="cover-rework-r1",
        artifact_version="cover-r1",
        goal={"goal_id": "independent-cover-read", "criterion": GOAL_CRITERION},
        candidates=[{"candidate_id": "replace-preview", "description": "制作同版新预览", "eligible": True, "reason": None}],
        decision={"path": "rule", "selected_candidate_id": "replace-preview", "decision_id": None, "request_id": None},
        missing_evidence=[],
        evidence_refs=["fixture://first-read/cover-r1/rework", f"fixture://rework-reason/{INITIAL_REWORK_REASON}"],
        expected_events=[{"kind": "application", "event_id": "cover-r1.application"},
                         {"kind": "result", "event_id": "cover-r1.result"}],
    )
    original["origin"]["instance_id"] = "isolated-cover-workflow"

    revised = deepcopy(original)
    revised.update(
        registration_id="cover-rework-r2",
        previous_registration_id=original["registration_id"],
        registered_at=REWORK_RECORDED,
        artifact_version="cover-r2",
        evidence_refs=["fixture://cover-r2/original"],
        expected_events=[{"kind": "application", "event_id": "cover-r2.application"},
                         {"kind": "result", "event_id": "cover-r2.result"}],
    )
    adopted = deepcopy(original)
    adopted.update(
        revision=2,
        application={"event_id": "cover-r1.application", "revision": 1, "observed_at": APPLIED,
                     "artifact_version": "cover-r1", "selection": "recommended",
                     "effective_candidate_id": "replace-preview", "evidence_refs": ["fixture://adoption/cover-r1"]},
        result={"event_id": "cover-r1.result", "revision": 1, "observed_at": REWORK_RECORDED,
                "goal_id": original["goal"]["goal_id"], "artifact_version": "cover-r1", "outcome": "not_met",
                "evidence_refs": ["fixture://first-read/cover-r1/rework"]},
        evidence_ready_at=APPLIED,
        first_effective_action={"occurred_at": EXECUTED, "evidence_refs": ["fixture://run/cover-r2/replace-preview"]},
    )
    adopted["node"].update(reached_at=REWORK_RECORDED, evidence_refs=["fixture://first-read/cover-r1/rework"])
    return settings, app, original, adopted, revised, advance_clock


def register(app, registration, *, token=EXECUTOR):
    response = request(app, "POST", REGISTRATIONS, auth(token), json=registration)
    assert response.status_code == 200, response.text
    return response.json()["registration"]


def outcome_url(registration):
    return f"{REGISTRATIONS}/{registration['registration_id']}/outcome"


def response(app, method, path, token=EXECUTOR, *, status=200, **kwargs):
    answer = request(app, method, path, auth(token), **kwargs)
    assert answer.status_code == status, answer.text
    return answer.json()


def test_frozen_target_is_pending_before_execution_and_scope_does_not_follow_register(cover_review):
    _, app, original, _, _, _ = cover_review
    register(app, original)
    resource = outcome_url(original)
    frozen = {"registration_revision": 1}
    assert response(app, "POST", f"{resource}/target", json=frozen)["duplicate"] is False
    assert response(app, "POST", f"{resource}/target", json=frozen)["duplicate"] is True

    pending = response(app, "GET", resource, READER)
    assert pending["status"] == "pending" and pending["reference"] is None
    response(app, "GET", resource, REGISTER_ONLY, status=403)
    response(app, "GET", SCENE_READBACK, REGISTER_ONLY, status=403, params={"scene_id": original["scene_id"]})
    response(app, "GET", resource, OUTSIDE_READER, status=403)
    response(app, "POST", f"{resource}/target", OTHER_EXECUTOR, status=403, json=frozen)
    assert response(app, "GET", f"{REGISTRATIONS}/{original['registration_id']}", READER)["result"] is None


def service_recommendation(app, original):
    """The real v1 service recommends one action. The project applies the other."""
    options = [
        {"candidate_id": "continue", "description": "保留旧预览", "parameters": {}},
        {"candidate_id": "replace-preview", "description": "制作同版新预览", "parameters": {}},
    ]
    decision = evaluate(app, workflow(project_id=PROJECT_ID, request_id="cover-action-service-decision", preset=None,
                                     subject_ref=original["subject_ref"], choices=options), headers=auth(EXECUTOR))
    assert decision["candidate_id"] == "continue"
    registration = {**original,
                    "candidates": [{"candidate_id": option["candidate_id"], "description": option["description"],
                                    "eligible": True, "reason": None} for option in options],
                    "decision": {"path": "service", "selected_candidate_id": decision["candidate_id"],
                                 "decision_id": decision["decision_id"], "request_id": decision["request_id"]}}
    register(app, registration)
    return registration


def provision(case, *, path="rule", after_freeze=AFTER_CHECKS):
    _, app, original, adopted, revised, advance_clock = case
    if path == "service":
        original = service_recommendation(app, original)
        adopted.update(candidates=original["candidates"], decision=original["decision"])
        adopted["application"]["selection"] = "other"
    else:
        register(app, original)
    resource = outcome_url(original)
    response(app, "POST", resource + "/target", json={"registration_revision": 1})
    advance_clock(after_freeze)
    register(app, adopted)
    register(app, revised)
    return app, resource, original, adopted, revised


def observation(adopted, verified, *, revision=1, verdict="not_met", occurred_at=VERIFIED):
    data = {
        "revision": revision,
        "application_registration_revision": adopted["revision"],
        "application_event_id": adopted["application"]["event_id"],
        "application_revision": adopted["application"]["revision"],
        "execution": {"event_id": "native-run-1", "occurred_at": EXECUTED,
                      "evidence_ref": adopted["first_effective_action"]["evidence_refs"][0]},
        "verification": {"event_id": f"independent-read-{revision}", "occurred_at": occurred_at,
                         "evidence_ref": f"fixture://independent-reader/verification/{revision}"},
        "verification_registration_id": verified["registration_id"],
        "verification_registration_revision": verified["revision"],
        "outcome": verdict,
        "reason": "独立首读在同一辨识标准下核验",
        "evidence_refs": [f"fixture://blind-read/original/{revision}"],
    }
    if verified["registration_id"] != adopted["registration_id"]:
        data["version_link_evidence_refs"] = ["fixture://native-receipt/cover-r1-to-cover-r2"]
    return data


def test_result_history_shows_actual_reporters_and_bounded_historical_views(cover_review):
    settings, _, original, adopted, revised, clock = cover_review
    signing_key = "dedicated-native-result-test-key-0000"
    config = settings.model_dump()
    config["decision_outcome_report_attesters"] = [
        {"project_id": PROJECT_ID, "caller_scope": "cover-executor", "secret": signing_key},
    ]
    settings = Settings.model_validate(config)
    adopted["result"]["outcome"] = "pending"
    early = "2026-12-01T01:24:00Z"
    app, resource, original, adopted, revised = provision(
        (settings, create_app(settings), original, adopted, revised, clock), after_freeze=early,
    )
    clock("2026-12-01T01:26:00Z")
    register(app, {**adopted, "revision": 3})
    history = resource.removesuffix("/outcome") + "/result-reports"
    [legacy] = response(app, "GET", history, READER)["items"]
    assert legacy["status"] == "pending" and not legacy["effective"]
    assert legacy["registration_revision"] == 2 and legacy["first_received_at"] == v2_ledger.timestamp(early)
    assert legacy["occurred_at"] == v2_ledger.timestamp(REWORK_RECORDED)
    assert legacy["verifier"] is None and legacy["reporter"] == {"scope": "cover-executor"}

    endpoint = resource + "/observations"
    owner = {"kind": "agent", "id": "10000000-0000-4000-8000-000000000001"}
    reviewer = {"kind": "agent", "id": "10000000-0000-4000-8000-000000000002"}
    delegate = {"kind": "member", "id": "10000000-0000-4000-8000-000000000003"}
    dot = {"kind": "agent", "id": "10000000-0000-4000-8000-000000000004"}
    proof = {"verifier": reviewer, "native_reporter": owner, "report_reference": "fixture://native-report/first"}

    def sign(payload, proof, registration_id=original["registration_id"]):
        business = ObserveOutcome.model_validate(payload).model_dump(exclude={"report_attestation"})
        native = ReportAttestation.model_validate({**proof, "signature": "0" * 64}).model_dump(exclude={"signature"})
        message = canonical(["decision-service.outcome-report.v1", PROJECT_ID, registration_id,
                             "cover-executor", business, native]).encode()
        return {**payload, "report_attestation": {**proof, "signature": hmac.new(signing_key.encode(), message,
                                                                               sha256).hexdigest()}}

    clock(AFTER_CHECKS)
    evidence = observation(adopted, revised)
    signed = sign(evidence, proof)
    response(app, "POST", endpoint, status=403, json={**signed, "reason": "Tampered"})
    response(app, "POST", endpoint, status=403, json=sign(evidence, proof, registration_id="different-registration"))
    response(app, "POST", endpoint, OTHER_EXECUTOR, status=403, json=signed)
    with_verdict = response(app, "POST", endpoint, json=signed)["observation"]
    assert "report_attestation" not in with_verdict and "report_provenance" not in with_verdict
    first_report, legacy_again = response(app, "GET", history, READER, params={"registration_revision": 3})["items"]
    assert first_report["status"] == "not_met" and first_report["effective"] is True
    assert first_report["report_method"] == "direct" and first_report["native_reporter"] == owner
    assert first_report["reporter"] == {"scope": "cover-executor"} and first_report["verifier"] == reviewer
    assert legacy_again == legacy
    assert response(app, "GET", history, READER, params={"registration_revision": 2})["items"] == [legacy]

    dot_followup = {"actor": dot, "reference": "fixture://native-followup/request"}
    delegated = {**proof, "native_reporter": delegate, "represented": owner, "dot_followup": dot_followup,
                 "report_reference": "fixture://native-report/delegated",
                 "delegation_reference": "fixture://native-report/authorization"}
    replay = response(app, "POST", endpoint, json=sign(evidence, delegated))
    assert replay["duplicate"] and response(app, "GET", history, READER)["items"][0] == first_report
    same_original = {**evidence, "revision": 2, "verification": {**evidence["verification"],
                                                                "event_id": "different-forwarded-event"}}
    response(app, "POST", endpoint, status=409, json=sign(same_original, delegated))
    correction = observation(adopted, revised, revision=2, verdict="met", occurred_at="2026-12-01T01:40:00Z")
    correction["supersedes_revision"] = 1
    clock("2026-12-01T01:51:00Z")
    missing_delegation = sign(correction, delegated)
    missing_delegation["report_attestation"].pop("delegation_reference")
    response(app, "POST", endpoint, status=400, json=missing_delegation)
    response(app, "POST", endpoint, json=sign(correction, delegated))
    page = response(app, "GET", history, READER, params={"limit": 1})
    [accepted] = page["items"]
    assert accepted["status"] == "met" and accepted["effective"] and accepted["supersedes_revision"] == 1
    assert accepted["native_reporter"] == delegate and accepted["represented"] == owner
    assert accepted["report_method"] == "delegated" and accepted["dot_followup"] == dot_followup
    assert accepted["delegation_reference"] == delegated["delegation_reference"]
    assert "signature" not in accepted and accepted["verification_artifact_version"] == revised["artifact_version"]
    next_page = response(app, "GET", history, READER, params={"cursor": page["next_cursor"]})
    assert next_page["items"] == [{**first_report, "effective": False}, legacy] and next_page["next_cursor"] is None
    clock("2026-12-01T01:52:00Z")
    latest = observation(adopted, revised, revision=3, occurred_at="2026-12-01T01:43:00Z")
    response(app, "POST", endpoint, json=sign(latest, {"verifier": reviewer}))
    [verified_only] = response(app, "GET", history, READER, params={"limit": 1})["items"]
    assert verified_only["verifier"] == reviewer and verified_only["native_reporter"] is None
    assert verified_only["reporter"] == {"scope": "cover-executor"} and verified_only["report_method"] == "unknown"
    response(app, "GET", history, READER, status=400, params={"cursor": "direct:999"})
    response(app, "GET", history, REGISTER_ONLY, status=403)
    response(app, "GET", history, OUTSIDE_READER, status=403)
    closed = create_app(Settings.model_validate({**config, "decision_outcome_pilot": None}))
    assert response(closed, "GET", history, READER) == response(app, "GET", history, READER)
    response(closed, "POST", endpoint, status=403, json=sign(latest, {"verifier": reviewer}))


def test_old_reports_do_not_infer_a_reporter_from_a_later_replay(cover_review):
    settings = cover_review[0]
    app, resource, _, adopted, revised = provision(cover_review)
    history = resource.removesuffix("/outcome") + "/result-reports"
    assert response(app, "GET", outcome_url(revised).removesuffix("/outcome") + "/result-reports", READER)["items"] == []
    evidence = observation(adopted, revised)
    response(app, "POST", resource + "/observations", json=evidence)
    with sqlite3.connect(settings.db_path) as conn:
        conn.execute("DELETE FROM v2_registration_result_reporters")
        conn.execute("DELETE FROM v2_decision_outcome_report_provenance")
    app = create_app(settings)
    historical = response(app, "GET", history, READER)["items"]
    assert len(historical) == 2 and all(item["verifier"] is None and item["reporter"] is None for item in historical)
    assert all(item["report_method"] == "unknown" for item in historical)
    register(app, {**adopted, "revision": 3})
    assert response(app, "POST", resource + "/observations", json=evidence)["duplicate"] is True
    assert response(app, "GET", history, READER)["items"] == historical


def test_result_report_count_matches_detail_through_current_and_archive_pages(cover_review):
    app, resource, original, adopted, revised = provision(cover_review)
    history = resource.removesuffix("/outcome") + "/result-reports"

    def page(path=REGISTRATIONS, **params):
        return response(app, "GET", path, READER, params=params)

    [pending] = page(archive_scope="current", outcome_status="pending")["items"]
    assert pending["result_report_count"] == 1
    register(app, {**adopted, "revision": 3})
    [same] = page(archive_scope="current", outcome_status="pending")["items"]
    assert same["revision"] == 3 and same["result_report_count"] == 1
    endpoint = resource + "/observations"
    response(app, "POST", endpoint, json=observation(adopted, revised))
    update = observation(adopted, revised, revision=2, verdict="met", occurred_at="2026-12-01T01:40:00Z")
    response(app, "POST", endpoint, json=update)
    response(app, "POST", outcome_url(revised) + "/target", json={"registration_revision": 1})
    newest = {**adopted, "revision": 4, "result": {**adopted["result"], "revision": 2, "outcome": "pending"}}
    register(app, newest)
    current = page(archive_scope="current", limit=1)
    [reported] = current["items"]
    [unreported] = page(archive_scope="current", limit=1, cursor=current["next_cursor"])["items"]
    assert (reported["registration_id"], reported["result_report_count"]) == (original["registration_id"], 4)
    assert (unreported["registration_id"], unreported["result_report_count"]) == (revised["registration_id"], 0)
    reports = page(history, registration_revision=newest["revision"])["items"]
    assert reported["result_report_count"] == len(reports)
    assert sorted((row["source"], row["revision"]) for row in reports) == [
        ("direct", 1), ("direct", 2), ("registration", 1), ("registration", 2),
    ]
    assert len(page(history, registration_revision=2)["items"]) == 1

    cover_review[-1]("2026-12-10T00:00:00Z")
    for path, params in (
        (REGISTRATIONS, {"archive_scope": "archived"}),
        ("/v2/archived-registrations", {}),
    ):
        [archived] = page(path, outcome_status="met", sample_kind="natural", **params)["items"]
        assert archived["registration_id"] == original["registration_id"] and archived["result_report_count"] == 4


def test_review_outcome_filters_and_batch_use_the_current_same_registration_outcome(cover_review):
    app, resource, original, adopted, revised = provision(cover_review)
    legacy = deepcopy(adopted)
    legacy.update(
        registration_id="legacy-outcome",
        revision=1,
        subject_ref={**legacy["subject_ref"], "unit_id": "legacy"},
    )
    register(app, legacy)
    legacy_unknown = deepcopy(legacy)
    legacy_unknown.update(
        registration_id="legacy-unknown",
        subject_ref={**legacy["subject_ref"], "unit_id": "legacy-unknown"},
        result={**legacy["result"], "outcome": "unknown"},
    )
    register(app, legacy_unknown)

    def filtered(status, **params):
        return response(app, "GET", REGISTRATIONS, READER, params={"outcome_status": status, **params})

    [pending] = filtered("pending", archive_scope="current")["items"]
    assert (pending["registration_id"], pending["outcome_source"]) == (original["registration_id"], "direct")
    assert pending["result"]["outcome"] == "not_met"
    [legacy_item] = filtered("not_met", limit=1)["items"]
    assert (legacy_item["registration_id"], legacy_item["outcome_source"]) == ("legacy-outcome", "registration")
    [unknown] = filtered("unknown")["items"]
    assert (unknown["registration_id"], unknown["outcome_status"]) == ("legacy-unknown", "unknown")
    [unreported] = filtered("no_result")["items"]
    assert (unreported["registration_id"], unreported["outcome_source"]) == (revised["registration_id"], None)
    detail_url = REGISTRATIONS + "/" + original["registration_id"]
    current = response(app, "GET", detail_url, READER, params={"revision": adopted["revision"]})
    historic = response(app, "GET", detail_url, READER, params={"revision": original["revision"]})
    assert (current["outcome_status"], current["outcome_source"]) == ("pending", "direct")
    assert "outcome_status" not in historic

    endpoint = resource + "/observations"
    response(app, "POST", endpoint, json=observation(adopted, revised))
    first = filtered("not_met", limit=1)
    second = filtered("not_met", limit=1, cursor=first["next_cursor"])
    assert [page["items"][0]["registration_id"] for page in (first, second)] == [
        original["registration_id"], legacy["registration_id"],
    ]
    assert second["next_cursor"] is None
    batch = ROOT + "/batch-approvals"
    filters = {"outcome_status": "not_met", "archive_scope": "current", "scene_query": "internal"}
    preview = response(app, "GET", batch, REVIEWER, params=filters)
    assert preview["outcome_status"] == "not_met"
    assert preview["items"] == [
        {"registration_id": original["registration_id"], "revision": adopted["revision"]},
        {"registration_id": legacy["registration_id"], "revision": legacy["revision"]},
    ]
    response(app, "POST", batch, REVIEWER, status=400, json={**preview, "outcome_status": "met"})

    response(app, "POST", endpoint, json=observation(
        adopted, revised, revision=2, verdict="met", occurred_at="2026-12-01T01:30:00Z"))
    body = {**preview, "operation_id": "outcome-filter-lost-response"}
    result = response(app, "POST", batch, REVIEWER, json=body)
    assert [item["status"] for item in result["items"]] == ["outcome_changed", "approved"]
    response(app, "POST", endpoint, json=observation(
        adopted, revised, revision=3, occurred_at="2026-12-01T01:40:00Z"))
    replay = response(app, "POST", batch, REVIEWER, json=body)
    assert [item["status"] for item in replay["items"]] == ["outcome_changed", "already_approved"]
    [audit] = response(app, "GET", ROOT + "/audits", REVIEWER)["items"]
    assert audit["registration_id"] == legacy["registration_id"]


@pytest.mark.parametrize("path", ["rule", "service"])
def test_rework_receipt_does_not_substitute_for_execution_or_cross_version_verification(cover_review, path):
    app, resource, original, adopted, revised = provision(cover_review, path=path)
    sibling = deepcopy(revised)
    sibling.update(registration_id="unrelated-cover-r2", previous_registration_id=None,
                   subject_ref={**revised["subject_ref"], "unit_id": "unrelated-cover-review"})
    register(app, sibling)
    original_url = f"{REGISTRATIONS}/{original['registration_id']}"
    before = response(app, "GET", original_url, READER)
    frozen_before = response(app, "GET", original_url, READER, params={"revision": 1})
    assert frozen_before["result"] is None and frozen_before["application"] is None
    assert frozen_before["evidence_refs"] == original["evidence_refs"]
    window = {"start": "2026-12-01T00:00:00Z", "end": "2026-12-02T00:00:00Z"}
    before_metrics = response(app, "GET", f"{ROOT}/metrics", READER, params=window)["groups"]
    assert not response(app, "GET", f"{ROOT}/audits", READER)["items"]
    assert before["result"]["outcome"] == "not_met"
    assert response(app, "GET", resource, READER)["status"] == "pending"
    payload = observation(adopted, revised)

    wrong_execution = {**payload["execution"], "evidence_ref": "fixture://rework-notice/not-an-execution"}
    response(app, "POST", resource + "/observations", status=400, json={**payload, "execution": wrong_execution})
    response(app, "POST", resource + "/observations", status=400,
             json={**payload, "application_event_id": original["expected_events"][1]["event_id"]})
    response(app, "POST", resource + "/observations", status=400, json={**payload, "version_link_evidence_refs": []})
    response(app, "POST", resource + "/observations", OTHER_EXECUTOR, status=403, json=payload)

    response(app, "POST", resource + "/observations", status=400,
             json={**payload, "verification_registration_id": sibling["registration_id"]})
    acknowledged = response(app, "POST", resource + "/observations", json=payload)
    assert not acknowledged["duplicate"] and acknowledged["current"]
    assert acknowledged["observation"]["application"]["effective_candidate_id"] == "replace-preview"
    assert acknowledged["observation"]["application_artifact_version"] == "cover-r1"
    assert acknowledged["observation"]["verification_artifact_version"] == "cover-r2"
    if path == "service":
        assert before["decision"]["selected_candidate_id"] == "continue"
    assert response(app, "GET", original_url, READER) == {**before, "outcome_status": "not_met"}
    assert response(app, "GET", f"{ROOT}/metrics", READER, params=window)["groups"] == before_metrics
    assert not response(app, "GET", f"{ROOT}/audits", READER)["items"]
    assert response(app, "GET", resource, READER)["status"] == "not_met"


def test_same_version_requires_later_original_evidence_and_exposes_pending(cover_review):
    app, resource, _, adopted, _ = provision(cover_review)
    endpoint = resource + "/observations"
    payload = observation(adopted, adopted, verdict="met")
    response(app, "POST", endpoint, status=400, json={**payload, "verification": None})
    response(app, "POST", endpoint, status=400, json={**payload, "evidence_refs": []})
    pending = {**payload, "verification": None, "evidence_refs": [], "outcome": "pending", "reason": "等待独立首读"}
    response(app, "POST", endpoint, json=pending)
    assert response(app, "GET", resource, READER)["status"] == "pending"
    [item] = response(app, "GET", SCENE_READBACK, READER,
                      params={"scene_id": adopted["scene_id"]})["items"]
    assert not item["eligible_for_reuse"] and item["reference"] is None
    payload = observation(adopted, adopted, revision=2, verdict="met", occurred_at=EXECUTED)
    response(app, "POST", endpoint, status=400, json=payload)
    payload["execution"].update(stream_id="native-output-thread", sequence=20)
    payload["verification"].update(stream_id="another-thread", sequence=21)
    response(app, "POST", endpoint, status=400, json=payload)
    payload["verification"].update(stream_id="native-output-thread", sequence=20)
    response(app, "POST", endpoint, status=400, json=payload)
    payload["verification"]["sequence"] = 21
    assert response(app, "POST", endpoint, json=payload)["observation"]["outcome"] == "met"
    assert response(app, "GET", resource, READER)["reference"]["revision"] == 2


def test_target_standard_cannot_be_retrofitted_or_edited_after_freeze(cover_review):
    _, app, original, adopted, _, advance_clock = cover_review
    register(app, original)
    resource = outcome_url(original)
    explicit = {"registration_revision": 1, "target": {
        "goal_id": original["goal"]["goal_id"], "criterion": "排除标题提示的 160px 测试中能辨识",
        "recheck_condition": "同版先发布到盲读组", "evidence_refs": ["fixture://before-action/acceptance-criteria"],
    }}
    wrong_goal = {**explicit, "target": {**explicit["target"], "goal_id": "whole-video-delivered"}}
    response(app, "POST", resource + "/target", status=400, json=wrong_goal)
    frozen = response(app, "POST", resource + "/target", json=explicit)["target"]
    assert frozen["criterion"] == explicit["target"]["criterion"]
    advance_clock(AFTER_CHECKS)
    register(app, adopted)
    replay = response(app, "POST", resource + "/target", json=explicit)
    assert replay["duplicate"] and replay["target"] == frozen
    retrofitted = {**explicit, "target": {**explicit["target"], "criterion": "任何尺寸均算通过"}}
    response(app, "POST", resource + "/target", status=409, json=retrofitted)

    already_executed = deepcopy(original)
    already_executed.update(registration_id="already-executed", subject_ref={**original["subject_ref"], "unit_id": "late"},
                            application=adopted["application"], evidence_ready_at=adopted["evidence_ready_at"],
                            first_effective_action=adopted["first_effective_action"])
    register(app, already_executed)
    response(app, "POST", outcome_url(already_executed) + "/target", status=409, json={"registration_revision": 1})


def test_delayed_registration_upload_cannot_make_an_earlier_adoption_prospective(cover_review):
    _, app, original, adopted, revised, advance_clock = cover_review
    register(app, original)
    resource = outcome_url(original)
    response(app, "POST", resource + "/target", json={"registration_revision": 1})
    advance_clock(AFTER_CHECKS)
    adopted["application"]["observed_at"] = REWORK_RECORDED
    register(app, adopted)
    register(app, revised)
    response(app, "POST", resource + "/observations", status=400, json=observation(adopted, revised))
    assert response(app, "GET", resource, READER)["status"] == "pending"


def test_recall_pages_by_registration_and_filters_exact_scene_and_sample(cover_review):
    settings = cover_review[0]
    app, resource, original, adopted, revised = provision(cover_review)
    response(app, "POST", resource + "/observations", json=observation(adopted, revised))

    def add(identifier, **changes):
        other = {**original, "registration_id": identifier,
                 "subject_ref": {**original["subject_ref"], "unit_id": identifier}, **changes}
        register(app, other)
        policy = settings.decision_outcome_pilot.model_copy(update=changes)
        isolated = create_app(settings.model_copy(update={"decision_outcome_pilot": policy}))
        response(isolated, "POST", outcome_url(other) + "/target", json={"registration_revision": 1})

    add("same-scene-pending")
    add("exercise-control", sample_kind="exercise")
    add("another-scene", scene_id="cover.internal_review-followup")
    query = {"scene_id": original["scene_id"], "limit": 1}
    first = response(app, "GET", SCENE_READBACK, READER, params=query)
    assert first["next_cursor"] == original["registration_id"]
    assert first["items"][0]["target"]["registration_id"] == original["registration_id"]
    assert first["items"][0]["eligible_for_reuse"]
    second = response(app, "GET", SCENE_READBACK, READER, params={**query, "cursor": first["next_cursor"]})
    assert second["next_cursor"] is None
    assert second["items"][0]["target"]["registration_id"] == "same-scene-pending"
    assert not second["items"][0]["eligible_for_reuse"]
    from fastapi.testclient import TestClient
    from test_mcp import call

    with TestClient(app, base_url="http://127.0.0.1") as client:
        args = dict(query, project_id=PROJECT_ID)
        for expected in (first, second):
            page, failed = call(client, "list_v2_decision_outcomes", args, auth=auth(READER))
            assert not failed and page["next_cursor"] == expected["next_cursor"]
            assert page["items"][0]["registration_id"] == expected["items"][0]["target"]["registration_id"]
            args["cursor"] = page["next_cursor"]
    exercise = response(app, "GET", SCENE_READBACK, READER, params={**query, "sample_kind": "exercise"})
    assert [entry["target"]["registration_id"] for entry in exercise["items"]] == ["exercise-control"]


def test_concurrent_replays_or_different_writes_to_one_revision_have_one_durable_winner(cover_review):
    settings, _, _, _, _, _ = cover_review
    app, resource, _, adopted, revised = provision(cover_review)
    endpoint = resource + "/observations"

    def race(*bodies):
        gate = Barrier(len(bodies), timeout=10)

        def send(body):
            gate.wait()
            return request(app, "POST", endpoint, auth(EXECUTOR), json=body)

        with ThreadPoolExecutor(max_workers=len(bodies)) as pool:
            return list(pool.map(send, bodies))

    first = observation(adopted, revised)
    replies = race(first, deepcopy(first))
    assert [reply.status_code for reply in replies] == [200, 200]
    assert sorted(reply.json()["duplicate"] for reply in replies) == [False, True]
    assert replies[0].json()["observation"] == replies[1].json()["observation"]
    second = observation(adopted, revised, revision=2)
    replies = race(second, {**second, "reason": "另一项并发事实"})
    assert sorted(reply.status_code for reply in replies) == [200, 409]

    restarted = create_app(settings)
    saved = response(restarted, "GET", f"{endpoint}/2", READER)["observation"]
    winner = next(reply.json()["observation"] for reply in replies if reply.status_code == 200)
    assert saved == winner
    response(restarted, "GET", f"{endpoint}/3", READER, status=404)


def test_later_native_retest_wins_and_late_arrival_cannot_replace_it(cover_review):
    app, resource, _, adopted, revised = provision(cover_review)
    endpoint = resource + "/observations"
    response(app, "POST", endpoint, json=observation(adopted, revised))
    response(app, "POST", endpoint, json=observation(
        adopted, revised, revision=2, verdict="met", occurred_at="2026-12-01T01:30:00Z"))
    response(app, "POST", endpoint, json=observation(
        adopted, revised, revision=3, verdict="not_met", occurred_at="2026-12-01T01:25:00Z"))
    result = response(app, "GET", resource, READER)
    assert result["status"] == "met" and result["reference"]["revision"] == 2
    assert result["latest_recorded_revision"] == 3

    response(app, "POST", endpoint, json=observation(
        adopted, revised, revision=4, verdict="not_met", occurred_at="2026-12-01T01:30:00Z"))
    result = response(app, "GET", resource, READER)
    assert result["status"] == "conflict" and result["reference"] is None
    assert {item["revision"] for item in result["conflicting_references"]} == {2, 4}
    [item] = response(app, "GET", SCENE_READBACK, READER, params={"scene_id": "cover.internal_review"})["items"]
    assert item["status"] == "conflict" and not item["eligible_for_reuse"] and item["reference"] is None
    [listed] = response(app, "GET", REGISTRATIONS, READER, params={"outcome_status": "conflict"})["items"]
    assert (listed["registration_id"], listed["outcome_source"]) == (adopted["registration_id"], "direct")
    assert response(app, "GET", f"{endpoint}/2", READER)["observation"]["outcome"] == "met"


def test_original_verification_can_be_withdrawn_with_later_evidence_and_remains_auditably_visible(cover_review):
    app, resource, _, adopted, revised = provision(cover_review)
    endpoint = resource + "/observations"
    response(app, "POST", endpoint, json=observation(adopted, revised))
    exact = response(app, "GET", endpoint + "/1", READER)
    assert exact["observation"]["outcome"] == "not_met"
    withdrawal = observation(adopted, revised, revision=2, verdict="undetermined",
                             occurred_at="2026-12-01T01:24:00Z")
    withdrawal.update(supersedes_revision=1, reason="原核验人撤回误看其他尺寸的记录")
    no_original = {**withdrawal, "verification": None}
    response(app, "POST", endpoint, status=400, json=no_original)
    response(app, "POST", endpoint, json=withdrawal)
    projected = response(app, "GET", resource, READER)
    assert projected["status"] == "undetermined" and projected["reference"] is None
    assert not projected["eligible_for_reuse"]
    [listed] = response(app, "GET", REGISTRATIONS, READER, params={"outcome_status": "undetermined"})["items"]
    assert (listed["registration_id"], listed["outcome_source"]) == (adopted["registration_id"], "direct")
    historic = response(app, "GET", endpoint + "/1", READER)
    assert historic["observation"] == exact["observation"]


@pytest.mark.parametrize("verdict", ["undetermined", "not_met"])
def test_later_correction_of_earlier_verification_keeps_the_newer_retest_current(cover_review, verdict):
    app, resource, _, adopted, revised = provision(cover_review)
    endpoint = resource + "/observations"
    first = observation(adopted, revised)
    response(app, "POST", endpoint, json=first)
    retest = observation(adopted, revised, revision=2, verdict="met", occurred_at="2026-12-01T01:30:00Z")
    response(app, "POST", endpoint, json=retest)
    correction = observation(adopted, revised, revision=3, verdict=verdict, occurred_at="2026-12-01T01:34:00Z")
    correction.update(supersedes_revision=1, reason="更正第一份首读原件，不重复执行第二次验收")
    response(app, "POST", endpoint, json=correction)

    projected = response(app, "GET", resource, READER)
    assert projected["status"] == "met" and projected["reference"]["revision"] == 2
    assert projected["latest_recorded_revision"] == 3
    assert response(app, "GET", endpoint + "/1", READER)["observation"]["outcome"] == "not_met"
    assert response(app, "GET", endpoint + "/3", READER)["observation"]["supersedes_revision"] == 1


def test_withdrawing_latest_verification_falls_back_to_latest_remaining_evidence(cover_review):
    app, resource, _, adopted, revised = provision(cover_review)
    endpoint = resource + "/observations"
    response(app, "POST", endpoint, json=observation(adopted, revised))
    response(app, "POST", endpoint, json=observation(
        adopted, revised, revision=2, verdict="met", occurred_at="2026-12-01T01:30:00Z"))
    withdrawal = observation(adopted, revised, revision=3, verdict="undetermined", occurred_at="2026-12-01T01:34:00Z")
    withdrawal.update(supersedes_revision=2, reason="复验者撤回错用的被测文件")
    response(app, "POST", endpoint, json=withdrawal)

    projected = response(app, "GET", resource, READER)
    assert projected["status"] == "not_met" and projected["reference"]["revision"] == 1
    assert response(app, "GET", endpoint + "/2", READER)["current"] is False


def test_future_execution_is_not_an_observed_action_even_when_the_outcome_is_pending(cover_review):
    app, resource, _, adopted, revised = provision(cover_review, after_freeze="2026-12-01T01:11:00Z")
    pending = observation(adopted, revised, verdict="pending")
    pending.update(verification=None, evidence_refs=[], reason="尚未到执行时间")
    response(app, "POST", resource + "/observations", status=400, json=pending)
    assert response(app, "GET", resource, READER)["latest_recorded_revision"] == 0


@pytest.mark.parametrize("adopted_at, shared_original, expected_status", [
    ("2026-12-01T01:13:00Z", True, 400), (EXECUTED, False, 400), (EXECUTED, True, 200),
])
def test_execution_must_follow_actual_adoption_or_share_a_same_time_original(
    cover_review, adopted_at, shared_original, expected_status,
):
    _, _, _, adopted, _, _ = cover_review
    adopted["application"]["observed_at"] = adopted_at
    if shared_original:
        adopted["application"]["evidence_refs"] = adopted["first_effective_action"]["evidence_refs"].copy()
    app, resource, _, adopted, revised = provision(cover_review)
    response(app, "POST", resource + "/observations", status=expected_status,
             json=observation(adopted, revised, verdict="met"))
    projected = response(app, "GET", resource, READER)
    if expected_status == 400:
        assert projected["latest_recorded_revision"] == 0 and projected["reference"] is None
    else:
        assert projected["status"] == "met" and projected["reference"]["revision"] == 1


def test_future_verification_cannot_be_reused_and_can_be_recorded_once_it_occurs(cover_review):
    _, _, _, _, _, advance_clock = cover_review
    app, resource, original, adopted, revised = provision(cover_review, after_freeze="2026-12-01T01:15:00Z")
    endpoint = resource + "/observations"
    future = observation(adopted, revised, verdict="met")
    response(app, "POST", endpoint, status=400, json=future)
    response(app, "GET", endpoint + "/1", READER, status=404)
    [item] = response(app, "GET", SCENE_READBACK, READER, params={"scene_id": original["scene_id"]})["items"]
    assert not item["eligible_for_reuse"] and item["reference"] is None

    next_unit = {**original, "registration_id": "next-before-verification", "registered_at": "2026-12-01T01:16:00Z",
                 "subject_ref": {**original["subject_ref"], "unit_id": "next-before-verification"}}
    advance_clock(next_unit["registered_at"])
    register(app, next_unit)
    use_url = f"{REGISTRATIONS}/{next_unit['registration_id']}/outcome-uses"
    use = {"registration_revision": 1, "source_registration_id": original["registration_id"],
           "source_observation_revision": 1, "applied_effect": "声称取用尚未发生的核验"}
    response(app, "POST", use_url, status=409, json=use)
    advance_clock(VERIFIED)
    assert response(app, "POST", endpoint, json=future)["current"]
    response(app, "POST", use_url, status=400, json=use)
    response(app, "GET", use_url, READER, status=404)


def test_late_upload_cannot_claim_use_of_an_outcome_unavailable_at_registration(cover_review):
    _, _, _, _, _, advance_clock = cover_review
    app, resource, original, adopted, revised = provision(cover_review, after_freeze=VERIFIED)
    registered_at = "2026-12-01T01:30:00Z"
    advance_clock(registered_at)
    endpoint = resource + "/observations"
    response(app, "GET", endpoint + "/1", READER, status=404)

    advance_clock("2026-12-01T01:40:00Z")
    published = response(app, "POST", endpoint, json=observation(adopted, revised, verdict="met"))
    assert published["current"]
    receipt = published["observation"]
    assert receipt["verification"]["occurred_at"] < v2_ledger.timestamp(registered_at) < receipt["recorded_at"]

    next_unit = {**original, "registration_id": "next-offline-cover", "registered_at": registered_at,
                 "subject_ref": {**original["subject_ref"], "unit_id": "next-offline-cover"}}
    advance_clock(AFTER_CHECKS)
    register(app, next_unit)
    use_url = f"{REGISTRATIONS}/{next_unit['registration_id']}/outcome-uses"
    response(app, "POST", use_url, status=400, json={
        "registration_revision": 1, "source_registration_id": original["registration_id"],
        "source_observation_revision": 1, "applied_effect": "声称取用登记后才可查的核验回执",
    })
    response(app, "GET", use_url, READER, status=404)


def test_latest_application_correction_invalidates_recall_but_keeps_exact_observation(cover_review):
    app, resource, original, adopted, revised = provision(cover_review, path="service")
    endpoint = resource + "/observations"
    first = observation(adopted, revised)
    response(app, "POST", endpoint, json=first)
    corrected = deepcopy(adopted)
    corrected["revision"] += 1
    corrected["application"].update(revision=2, effective_candidate_id="continue", selection="recommended",
                                    evidence_refs=["fixture://correction/actual-execution"])
    register(app, corrected)

    projected = response(app, "GET", resource, READER)
    assert projected["status"] == "pending" and projected["reference"] is None
    [item] = response(app, "GET", SCENE_READBACK, READER, params={"scene_id": original["scene_id"]})["items"]
    assert not item["eligible_for_reuse"] and item["reference"] is None
    exact = response(app, "GET", endpoint + "/1", READER)
    assert exact["current"] is False
    assert exact["observation"]["application"]["effective_candidate_id"] == "replace-preview"
    stale_new_write = observation(adopted, revised, revision=2)
    response(app, "POST", endpoint, status=409, json=stale_new_write)
    repeats = response(app, "POST", endpoint, json=first)
    assert repeats["duplicate"] is True and repeats["current"] is False


def test_revoking_the_original_registration_source_prevents_replay_and_readback(cover_review):
    settings, _, _, _, _, _ = cover_review
    app, resource, original, adopted, revised = provision(cover_review)
    payload = observation(adopted, revised)
    first = response(app, "POST", resource + "/observations", json=payload)
    revoked = settings.model_copy(deep=True)
    revoked.callers[EXECUTOR].v2_grants[PROJECT_ID] = []
    restarted = create_app(revoked)
    response(restarted, "POST", resource + "/observations", status=403, json=payload)
    response(restarted, "POST", resource + "/target", status=403, json={"registration_revision": 1})
    response(restarted, "GET", resource + "/observations/1", status=403)
    response(restarted, "GET", SCENE_READBACK, status=403, params={"scene_id": original["scene_id"]})
    assert response(restarted, "GET", resource + "/observations/1", READER)["observation"] == first["observation"]


def test_next_cover_decision_can_record_an_effect_without_rewriting_the_used_revision(cover_review):
    settings, _, rule_template, _, _, advance_clock = cover_review
    app, resource, original, adopted, revised = provision(cover_review, path="service",
                                                          after_freeze="2026-12-01T01:21:00Z")
    endpoint = resource + "/observations"
    advance_clock("2026-12-01T01:22:00Z")
    response(app, "POST", endpoint, json=observation(adopted, revised))
    settings = settings.model_copy(deep=True)
    settings.callers[EXECUTOR].v2_grants[PROJECT_ID] = ["register"]
    app = create_app(settings)
    [prior] = response(app, "GET", SCENE_READBACK, params={"scene_id": original["scene_id"]})["items"]
    assert prior["eligible_for_reuse"] and prior["status"] == "not_met" and prior["reference"]["revision"] == 1
    used_revision = response(app, "GET", f"{endpoint}/{prior['reference']['revision']}")
    response(app, "GET", REGISTRATIONS, status=403)

    # The next request starts as a normal new project record. Finding a result does not create use.
    next_unit = deepcopy(original)
    next_unit.update(registration_id="next-cover", registered_at="2026-12-01T01:31:00Z",
                     expected_events=[{"kind": "application", "event_id": "next.application"},
                                      {"kind": "result", "event_id": "next.result"}],
                     subject_ref={**original["subject_ref"], "unit_id": "next-cover-unit"})
    applied_effect = "保留独立首读，但不再把同样的替换预览视作已验有效"

    def choose_from_verified_history(body, evidence, settings):
        prior_use = body["context"]["prior_direct_outcome"]
        assert prior_use["reference"] == prior["reference"]
        assert prior_use["status"] == "not_met" and prior_use["applied_effect"] == applied_effect
        provider = provider_choice(body, evidence, settings)
        provider["answer"]["choice"] = "recompose"
        return provider

    app = create_app(settings, decide=choose_from_verified_history,
                     retrieve=lambda *_: pytest.fail("same-project outcome use should not require a Hindsight bank"))
    options = [
        {"candidate_id": "continue", "description": "沿用相同替换预览", "parameters": {}},
        {"candidate_id": "recompose", "description": "重排画面后再次首读", "parameters": {}},
    ]
    decision = evaluate(app, workflow(project_id=PROJECT_ID, subject_ref=next_unit["subject_ref"],
                                      request_id="next-cover-decision", preset=None, choices=options,
                                      context={"prior_direct_outcome": {"reference": prior["reference"],
                                               "status": prior["status"], "applied_effect": applied_effect}}),
                        headers=auth(EXECUTOR))
    assert decision["candidate_id"] == "recompose"
    next_unit["candidates"] = [{"candidate_id": item["candidate_id"], "description": item["description"],
                                "eligible": True, "reason": None} for item in options]
    next_unit["decision"] = {"path": "service", "selected_candidate_id": "recompose",
                             "decision_id": decision["decision_id"], "request_id": decision["request_id"]}
    advance_clock(next_unit["registered_at"])
    register(app, next_unit)
    next_url = f"{REGISTRATIONS}/{next_unit['registration_id']}"
    before_use = response(app, "GET", next_url, READER)
    use_url = next_url + "/outcome-uses"
    response(app, "GET", use_url, READER, status=404)

    use_body = {"registration_revision": 1, "source_registration_id": prior["reference"]["registration_id"],
                "source_observation_revision": prior["reference"]["revision"],
                "applied_effect": applied_effect}
    other = {**rule_template, "registration_id": "register-only-next", "registered_at": next_unit["registered_at"],
             "subject_ref": {**next_unit["subject_ref"], "unit_id": "other-cover-unit"},
             "candidates": [original["candidates"][1]],
             "decision": {"path": "rule", "selected_candidate_id": "replace-preview", "request_id": None, "decision_id": None}}
    register(app, other, token=REGISTER_ONLY)
    response(app, "POST", f"{REGISTRATIONS}/{other['registration_id']}/outcome-uses", REGISTER_ONLY, status=403,
             json=use_body)

    advance_clock("2026-12-01T01:33:00Z")
    recorded = response(app, "POST", use_url, json=use_body)
    assert recorded["duplicate"] is False
    assert recorded["use"]["applied_effect"] == use_body["applied_effect"]
    assert recorded["use"]["declared_by"] == settings.callers[EXECUTOR].caller_scope
    assert recorded["use"]["source_reference"] == prior["reference"] and recorded["use"]["source_outcome"] == "not_met"
    assert response(app, "GET", use_url)["use"] == recorded["use"]
    assert response(app, "GET", next_url, READER) == before_use

    # Prior failure informed this choice. Only a verified new result can become the next sample.
    target = outcome_url(next_unit)
    response(app, "POST", target + "/target", json={"registration_revision": 1})
    assert response(app, "GET", target)["status"] == "pending"
    advance_clock("2026-12-01T01:39:00Z")
    applied = deepcopy(next_unit)
    applied.update(revision=2, evidence_ready_at="2026-12-01T01:35:00Z",
                   application=dict(adopted["application"], event_id="next.application", selection="recommended", effective_candidate_id="recompose",
                                    observed_at="2026-12-01T01:35:00Z", evidence_refs=["fixture://next/applied"]),
                   first_effective_action={"occurred_at": "2026-12-01T01:36:00Z",
                                           "evidence_refs": ["fixture://next/execute"]})
    register(app, applied)
    verified = observation(applied, applied, verdict="met", occurred_at="2026-12-01T01:38:00Z")
    verified["execution"].update(event_id="next-execution", occurred_at="2026-12-01T01:36:00Z")
    verified["verification"].update(event_id="next-verification", evidence_ref="fixture://next/verified")
    verified["evidence_refs"] = ["fixture://next/original"]
    assert not response(app, "POST", target + "/observations", json=verified)["duplicate"]
    assert response(app, "POST", target + "/observations", json=verified)["duplicate"]
    samples = response(create_app(settings), "GET", SCENE_READBACK, params={"scene_id": original["scene_id"]})
    assert {item["reference"]["registration_id"]: item["status"] for item in samples["items"]
            if item["eligible_for_reuse"]} == {original["registration_id"]: "not_met", "next-cover": "met"}

    corrected = observation(adopted, revised, revision=2, verdict="met", occurred_at="2026-12-01T01:40:00Z")
    advance_clock("2026-12-01T01:42:00Z")
    response(app, "POST", endpoint, json={**corrected, "supersedes_revision": 1})
    restarted = create_app(settings)
    assert response(restarted, "GET", use_url, READER)["use"] == recorded["use"]
    assert response(restarted, "GET", endpoint + "/1", READER)["observation"] == used_revision["observation"]
    assert response(restarted, "GET", resource, READER)["reference"]["revision"] == 2
    assert response(restarted, "POST", use_url, json=use_body)["duplicate"] is True
    response(restarted, "POST", use_url, status=409, json={**use_body, "source_observation_revision": 2})
    off = create_app(settings.model_copy(update={"decision_outcome_pilot": None}))
    stored = response(off, "GET", resource, READER)
    assert stored["status"] == "met" and not stored["eligible_for_reuse"] and stored["reference"] is None
    assert response(off, "GET", endpoint + "/1", READER)["observation"] == used_revision["observation"]
    assert response(off, "GET", use_url, READER)["use"] == recorded["use"]
    response(off, "POST", use_url, status=403, json=use_body)


def test_pilot_bounds_and_stop_preserve_original_history(cover_review):
    settings, app, original, _, _, _ = cover_review
    register(app, original)
    body = {"registration_revision": 1}
    url = outcome_url(original)
    off = create_app(settings.model_copy(update={"decision_outcome_pilot": None}))
    response(off, "POST", url + "/target", status=403, json=body)
    for ident, changes in (("exercise", {"sample_kind": "exercise"}),
                           ("other-scene", {"scene_id": "cover.other"}),
                           ("pre-pilot", {"registered_at": "2026-11-30T23:00:00Z"})):
        different = {**original, **changes, "registration_id": ident,
                     "subject_ref": {**original["subject_ref"], "unit_id": ident}}
        register(app, different)
        response(app, "POST", outcome_url(different) + "/target", status=403, json=body)

    response(app, "POST", url + "/target", json=body)
    response(off, "POST", url + "/target", status=403, json=body)
    assert response(off, "GET", url, READER)["status"] == "pending"
    after = settings.model_copy(deep=True)
    after.callers[EXECUTOR].v2_grants[PROJECT_ID] = ["register"]
    after.callers[EXECUTOR].project_ids.append(OTHER_PROJECT)
    after.callers[EXECUTOR].v2_grants[OTHER_PROJECT] = ["register"]
    scoped = create_app(after)
    historical = {**original, "registration_id": "different-owner", "subject_ref": {
        **original["subject_ref"], "unit_id": "different-owner"}}
    register(scoped, historical, token=OTHER_EXECUTOR)
    earlier_policy = settings.decision_outcome_pilot.model_copy(update={"caller_scope": "other-executor"})
    earlier = create_app(after.model_copy(update={"decision_outcome_pilot": earlier_policy}))
    response(earlier, "POST", outcome_url(historical) + "/target", OTHER_EXECUTOR, json=body)
    response(scoped, "GET", outcome_url(historical), status=404)
    own_rows = response(scoped, "GET", SCENE_READBACK, params={"scene_id": original["scene_id"]})["items"]
    assert [row["target"]["registration_id"] for row in own_rows] == [original["registration_id"]]
    response(scoped, "GET", outcome_url(historical), READER)
    outside = f"/v2/projects/{OTHER_PROJECT}/registrations"
    response(scoped, "POST", outside, json={**original, "origin": None})
    response(scoped, "POST", f"{outside}/{original['registration_id']}/outcome/target", status=403, json=body)
    response(scoped, "GET", SCENE_READBACK, status=403, params={"scene_id": "cover.other"})
    response(scoped, "GET", SCENE_READBACK, status=403, params={"scene_id": original["scene_id"],
                                                               "sample_kind": "exercise"})
    assert response(scoped, "GET", url)["status"] == "pending"
    scoped_off = create_app(after.model_copy(update={"decision_outcome_pilot": None}))
    response(scoped_off, "GET", url, status=403)


def test_project_outcome_reader_can_use_another_author_without_general_read_or_write(cover_review):
    settings, _, original, adopted, revised, advance_clock = cover_review
    author_settings = settings.model_copy(update={
        "decision_outcome_pilot": settings.decision_outcome_pilot.model_copy(update={"caller_scope": "other-executor"})
    })
    author = create_app(author_settings)
    register(author, original, token=OTHER_EXECUTOR)
    resource = outcome_url(original)
    body = {"registration_revision": 1}
    response(author, "POST", resource + "/target", OTHER_EXECUTOR, json=body)
    advance_clock(AFTER_CHECKS)
    register(author, adopted, token=OTHER_EXECUTOR)
    register(author, revised, token=OTHER_EXECUTOR)
    observation_body = observation(adopted, revised)
    expected = response(author, "POST", resource + "/observations", OTHER_EXECUTOR,
                        json=observation_body)["observation"]

    scope = "multica-agent-" + FIRST
    settings = settings.model_copy(deep=True)
    settings.callers[A] = settings.callers.pop(EXECUTOR).model_copy(update={"caller_scope": scope, "v2_grants": {}})
    window = settings.decision_outcome_pilot.model_copy(update={"caller_scope": scope})
    directory = settings.db_path.with_name("directory.json")
    settings = Settings.model_validate({
        **settings.model_dump(),
        "decision_outcome_pilot": window,
        "decision_outcome_project_reader": {"project_id": PROJECT_ID, "caller_scope": scope},
        "workspace_registration": {"workspace_id": WS, "source_user_id": USER, "directory_path": directory,
                                   "active_after": "2026-12-01T00:00:00Z", "existing_projects": [PROJECT_ID]},
    })

    def appoint(lead):
        stamp = {"workspace_id": WS, "source_user_id": USER, "fetched_at": int(time())}
        project = {"project_id": PROJECT_ID, "name": "fixture"}
        directory.write_text(json.dumps({**stamp, "projects": [project]}))
        appointment_path(directory).write_text(json.dumps({**stamp, "projects": [
            {**project, "created_at": "2026-11-30T00:00:00Z", "lead_type": "agent", "lead_id": lead}
        ]}))

    appoint(FIRST)
    app = create_app(settings)
    [hit] = response(app, "GET", SCENE_READBACK, A, params={"scene_id": original["scene_id"]})["items"]
    assert hit["decisive"] == expected and hit["eligible_for_reuse"]
    assert hit["target"]["evidence_refs"] == []
    assert response(app, "GET", resource + "/observations/1", A)["observation"] == expected
    assert response(app, "GET", resource + "/observations/1", A)["target"]["evidence_refs"] == []
    assert response(app, "GET", resource, OTHER_EXECUTOR)["target"]["evidence_refs"] == original["evidence_refs"]
    assert response(app, "GET", SCENE_READBACK, A, params={"scene_id": "unopened.scene"})["items"] == []
    response(app, "GET", REGISTRATIONS, A, status=403)
    response(app, "GET", f"{REGISTRATIONS}/{original['registration_id']}", A, status=403)
    response(app, "GET", resource.removesuffix("/outcome") + "/outcome-uses", A, status=404)
    response(app, "GET", f"/v2/projects/{OTHER_PROJECT}/decision-outcomes", A, status=403,
             params={"scene_id": original["scene_id"]})
    response(app, "POST", resource + "/target", A, status=404, json=body)
    response(app, "POST", resource + "/observations", A, status=404, json=observation_body)
    response(app, "POST", resource + "/observations", OTHER_EXECUTOR, status=403, json=observation_body)

    consumer = {**original, "registration_id": "new-owner-consumer", "registered_at": "2026-12-01T01:51:00Z",
                "subject_ref": {**original["subject_ref"], "unit_id": "cross-author-consumer"}}
    advance_clock(consumer["registered_at"])
    register(app, consumer, token=A)
    use_path = outcome_url(consumer).removesuffix("/outcome") + "/outcome-uses"
    use = {"registration_revision": 1, "source_registration_id": original["registration_id"],
           "source_observation_revision": 1, "applied_effect": "更换执行候选"}
    closed_read = create_app(settings.model_copy(update={"decision_outcome_project_reader": None}))
    response(closed_read, "POST", use_path, A, status=404, json=use)
    response(closed_read, "GET", resource, A, status=404)
    response(app, "POST", use_path, A, status=409, json={**use, "source_observation_revision": 2})
    response(app, "POST", resource.removesuffix("/outcome") + "/outcome-uses", A, status=400, json=use)
    saved = response(app, "POST", use_path, A, json=use)["use"]
    assert saved["declared_by"] == scope and saved["source_reference"] == hit["reference"]
    assert response(app, "GET", use_path, A)["use"] == saved
    assert response(app, "POST", use_path, A, json=use)["duplicate"]
    appoint(NEXT)
    response(app, "GET", resource, A, status=403)
    response(app, "POST", use_path, A, status=403, json=use)


def test_audio_write_window_has_a_separate_start_and_can_close_without_cover(cover_review):
    settings, _, original, _, _, advance_clock = cover_review
    audio = settings.decision_outcome_pilot.model_copy(update={
        "scene_id": "audio.targeted-rework",
        "active_after": datetime.fromisoformat("2026-12-01T01:15:00Z"),
    })
    expanded = settings.model_copy(update={"decision_outcome_pilots": (audio,)})
    app = create_app(expanded)
    body = {"registration_revision": 1}
    register(app, original)
    response(app, "POST", outcome_url(original) + "/target", json=body)
    for ident, when, status in (("audio-existing", REGISTERED, 403),
                                ("audio-early-received", "2026-12-01T01:16:00Z", 403),
                                ("audio-new", "2026-12-01T01:16:00Z", 200)):
        if ident == "audio-new":
            advance_clock(when)
        candidate = {**original, "scene_id": audio.scene_id, "registration_id": ident, "registered_at": when,
                     "subject_ref": {**original["subject_ref"], "unit_id": ident}}
        register(app, candidate)
        response(app, "POST", outcome_url(candidate) + "/target", status=status, json=body)
    target = outcome_url(candidate)
    closed_audio = create_app(settings)
    response(closed_audio, "POST", target + "/target", status=403, json=body)
    assert response(closed_audio, "GET", target, READER)["status"] == "pending"
    assert response(closed_audio, "POST", outcome_url(original) + "/target", json=body)["duplicate"]


def test_readonly_recall_mcp_and_exact_revision(cover_review):
    from fastapi.testclient import TestClient
    from test_mcp import call, rpc

    app, resource, original, adopted, revised = provision(cover_review)
    response(app, "POST", resource + "/observations", json=observation(adopted, revised))
    args = {"project_id": PROJECT_ID, "scene_id": original["scene_id"]}
    exact = {"project_id": PROJECT_ID, "registration_id": original["registration_id"]}
    search, detail = "list_v2_decision_outcomes", "get_v2_decision_outcome"
    with TestClient(app, base_url="http://127.0.0.1") as client:
        def tools(token):
            return {t["name"]: t for t in rpc(client, "tools/list", auth=auth(token)).json()["result"]["tools"]}

        visible = tools(READER)
        for name in (search, detail, "get_v2_guard_reference"):
            assert visible[name]["annotations"]["readOnlyHint"] is True
            assert name not in tools(REGISTER_ONLY)
        page, failed = call(client, search, args, auth=auth(READER))
        assert not failed and page["next_cursor"] is None
        item, = page["items"]
        assert item["status"] == "not_met" and item["eligible_for_reuse"]
        assert item["reference"]["revision"] == 1 and "evidence_refs" not in item
        view, failed = call(client, detail, exact, auth=auth(READER))
        assert not failed and view["decisive"]["outcome"] == "not_met"
        precise, failed = call(client, detail, dict(exact, observation_revision=1), auth=auth(READER))
        assert not failed and precise["current"] and precise["reference"] == item["reference"]
        assert "report_attestation" not in json.dumps(precise)
        empty, failed = call(client, search, dict(args, sample_kind="exercise"), auth=auth(READER))
        assert not failed and empty == {"items": [], "next_cursor": None}
        for name, data, token, error in [
            (detail, dict(exact, observation_revision=2), READER, "not_found"),
            (detail, dict(exact, revision=1), READER, "invalid_request"),
            (detail, dict(exact, registration_id=revised["registration_id"]), READER, "not_found"),
            (detail, exact, OUTSIDE_READER, "forbidden_scope"),
            (search, args, REGISTER_ONLY, "forbidden_scope"),
            (search, dict(args, limit=101), READER, "invalid_request"),
            ("get_decision", exact, READER, "invalid_request"),
            ("get_v2_registration", dict(exact, decision_id="v1"), READER, "invalid_request"),
        ]:
            result, failed = call(client, name, data, auth=auth(token))
            assert failed and result["error"]["code"] == error, result
