import json
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

from decision_service.app import create_app
from decision_service.settings import Settings

from test_service import AUTH, evaluate, feedback, program_event, request, workflow

PROJECT_ID = "10000000-0000-4000-8000-000000000002"
ROOT = f"/v2/projects/{PROJECT_ID}"
REGISTRATIONS = f"{ROOT}/registrations"
WINDOW = {"start": "2026-12-01T00:00:00Z", "end": "2026-12-02T00:00:00Z"}


def app_for(tmp_path):
    def caller(scope, project, permissions, banks=()):
        return {
            "caller_scope": scope,
            "project_ids": [project],
            "bank_ids": list(banks),
            "v2_grants": {project: permissions},
        }

    config = Settings(db_path=tmp_path / "ledger.sqlite", service_bank_ids=["a"],
                      callers={
                          "test-token": caller("producer", PROJECT_ID, ["register", "read"], ["a"]),
                          "review": caller("reviewer", PROJECT_ID, ["read"]),
                          "audit": caller("dot", PROJECT_ID, ["audit"]),
                          "other": caller("other", PROJECT_ID, ["register", "read"], ["a"]),
                          "foreign": caller("foreign", "other-project", ["read"]),
                          "old": caller("old", PROJECT_ID, []),
                          "no-bank": caller("producer", PROJECT_ID, ["register", "read"]),
                      })
    return create_app(config)


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def example(**overrides):
    contract = Path(__file__).parents[1] / "docs/v2/registration-contract.md"
    payload = json.loads(contract.read_text().split("```json\n", 1)[1].split("```", 1)[0])
    return {**payload, **overrides}


def post(app, payload, *, headers=AUTH, status=200):
    reply = request(app, "POST", REGISTRATIONS, headers, json=payload)
    assert reply.status_code == status, reply.text
    return reply.json()


def test_registration_replays_original_revision_and_protects_project_and_source(tmp_path):
    app = app_for(tmp_path)
    payload = example()
    first = post(app, payload)
    assert first["duplicate"] is False
    assert first["registration"]["decision"]["decision_id"] is None
    assert post(app, payload, headers=auth("other"), status=404)["error"]["code"] == "not_found"

    update = deepcopy(payload)
    update["revision"] = 2
    update["node"]["recheck_at"] = "2026-12-01T12:00:00+08:00"
    post(app, update)
    assert post(app, payload) == {**first, "duplicate": True}
    post(app, {**update, "assignee": "other-owner"}, status=409)

    url = f"{REGISTRATIONS}/{payload['registration_id']}"
    assert request(app, "GET", url, auth("review")).json()["revision"] == 2
    assert request(app, "GET", url, auth("review"), params={"revision": 1}).json()["revision"] == 1
    assert request(app, "GET", url, auth("foreign")).status_code == 403
    assert request(app, "GET", REGISTRATIONS, auth("old")).status_code == 403
    assert request(app, "GET", REGISTRATIONS, auth("audit")).status_code == 200


def test_v1_links_require_exact_scope_banks_unit_and_receipt(tmp_path):
    app = app_for(tmp_path)
    evaluated = evaluate(app, workflow(project_id=PROJECT_ID, bank_ids=["a"], choices=workflow()["choices"][:1]))
    event = {**program_event(evaluated, "result"), "project_id": PROJECT_ID}
    receipt = feedback(app, event)
    payload = example(
        subject_ref=event["subject_ref"],
        origin=None,
        candidates=[{"candidate_id": "continue", "description": "Proceed", "eligible": True, "reason": None}],
        missing_evidence=[],
        expected_events=[{"kind": "result", "event_id": event["event_id"]}],
        decision={"path": "service", "selected_candidate_id": "continue",
                  "request_id": evaluated["request_id"], "decision_id": evaluated["decision_id"]},
        feedback=[{"kind": "result", "event_id": event["event_id"],
                   "revision": 1, "receipt_id": receipt["receipt_id"]}],
    )
    post(app, payload, headers=auth("other"), status=404)
    post(app, payload, headers=auth("no-bank"), status=404)
    post(app, {**payload, "subject_ref": {**event["subject_ref"], "unit_id": "another"}}, status=404)
    wrong_receipt = {**payload["feedback"][0], "receipt_id": "unrelated"}
    post(app, {**payload, "feedback": [wrong_receipt]}, status=404)
    created = post(app, payload)["registration"]
    projected = request(app, "GET", f"{REGISTRATIONS}/{payload['registration_id']}", auth("review")).json()
    assert projected["accepted_feedback"] == [{**payload["feedback"][0], "is_current": True}]
    assert created["outstanding_events"] == []
    assert projected["linked_decision"] == {
        "decision_id": evaluated["decision_id"], "status": "complete", "disposition": "suggested",
        "grants_execution": False,
    }
    for token in ("foreign", "old"):
        assert request(app, "GET", f"{REGISTRATIONS}/{payload['registration_id']}", auth(token)).status_code == 403
    assert "record" not in projected and "frozen" not in projected
    assert request(app, "GET", f"/v1/decisions/{evaluated['decision_id']}", auth("review")).status_code == 404

    revision_two = feedback(app, {**event, "revision": 2, "supersedes_revision": 1})
    projected = request(app, "GET", f"{REGISTRATIONS}/{payload['registration_id']}", auth("review")).json()
    assert projected["accepted_feedback"][0]["is_current"] is False
    assert projected["outstanding_events"][0]["event_id"] == event["event_id"]

    native_second = {**payload, "revision": 2, "feedback": [],
                     "result": {"event_id": event["event_id"], "revision": 2,
                                "goal_id": payload["goal"]["goal_id"],
                                "observed_at": "2026-12-01T09:15:00+08:00",
                                "artifact_version": payload["artifact_version"],
                                "outcome": "pending", "evidence_refs": ["native-receipt"]}}
    assert post(app, native_second)["registration"]["outstanding_events"]
    pointer = {**payload["feedback"][0], "revision": 2, "receipt_id": revision_two["receipt_id"]}
    completed = post(app, {**native_second, "revision": 3, "feedback": [pointer]})["registration"]
    assert completed["accepted_feedback"] == [{**pointer, "is_current": True}]
    assert completed["outstanding_events"] == []
    import sqlite3
    with sqlite3.connect(tmp_path/"ledger.sqlite") as db:
        db.row_factory = sqlite3.Row
        original = db.execute("SELECT * FROM decisions").fetchone()
        for col, value in (("project_id", None), ("project_id", "other"), ("scope", "foreign"),
                           ("request_id", "foreign"), ("frozen", '{"request":{"subject_ref":{}}}')):
            db.execute(f"UPDATE decisions SET {col}=?", (value,))
            db.commit()
            detail = request(app, "GET", f"{REGISTRATIONS}/{payload['registration_id']}", auth("review")).json()
            assert detail["linked_decision"] is None
            db.execute(f"UPDATE decisions SET {col}=?", (original[col],))
            db.commit()


def test_origin_and_retest_links_are_project_scoped_and_frozen(tmp_path):
    app = app_for(tmp_path)
    payload = example(retest_links=[{"audit_id": "audit-1", "triggered": True, "evidence_refs": ["sample"]}])
    url = f"{REGISTRATIONS}/{payload['registration_id']}"
    for field, label in (("workspace_id", "cloud-work"), ("project_id", "p"),
                         ("issue_id", "CLOU-200"), ("parent_comment_id", "comment-1")):
        invalid = {**payload, "origin": {**payload["origin"], field: label}}
        if field == "issue_id":
            invalid["subject_ref"] = {**payload["subject_ref"], "task_id": label}
        post(app, invalid, status=400)
        assert request(app, "GET", url, auth("audit")).status_code == 404
    post(app, {**payload, "origin": {**payload["origin"], "project_id": str(uuid4())}}, status=400)
    post(app, {**payload, "retest_links": [{**payload["retest_links"][0], "evidence_refs": []}]}, status=400)
    post(app, payload)
    changed = deepcopy(payload)
    changed.update(revision=2, retest_links=[])
    post(app, changed, status=409)
    changed.update(retest_links=payload["retest_links"])
    changed["origin"]["parent_comment_id"] = str(uuid4())
    post(app, changed, status=409)
    answer = request(app, "GET", f"{REGISTRATIONS}/{payload['registration_id']}",
                     auth("audit"), params={"revision": 1}).json()
    assert answer["origin"] == payload["origin"]
    assert answer["retest_links"] == payload["retest_links"]

    generic = example(registration_id="ordinary-task", origin=None,
                      subject_ref={**payload["subject_ref"], "task_id": "CLOU-200"},
                      evidence_refs=["multica://CLOU-200/comment/reference"])
    accepted = post(app, generic)["registration"]
    assert accepted["origin"] is None
    assert accepted["evidence_refs"] == generic["evidence_refs"]


def test_case_references_require_bank_permission_even_for_project_reader(tmp_path):
    app = app_for(tmp_path)
    case = {"bank_id": "a", "document_id": "verified-case", "audit_id": "audit-one",
            "audit_revision": 2, "evidence_refs": ["verified-evidence"],
            "case_revision": 1, "original_sha256": "a"*64,
            "applied_effect": "require a same-version screenshot"}
    payload = example(case_refs=[case])
    post(app, payload, headers=auth("no-bank"), status=403)
    post(app, payload, status=404)


def test_list_pages_past_same_time_using_stable_id_and_applies_filters(tmp_path):
    app = app_for(tmp_path)
    sample = example()
    awaiting = deepcopy(sample)
    awaiting["node"]["recheck_at"] = "2026-12-01T09:15:00+08:00"
    awaiting["node"]["reached_at"] = "2026-12-01T09:15:00+08:00"
    awaiting["node"]["evidence_refs"] = ["verified-node"]
    for suffix in ("c", "b", "a"):
        post(app, {**awaiting, "registration_id": suffix,
                   "sample_kind": "exercise" if suffix == "b" else "natural",
                   "subject_ref": {**sample["subject_ref"], "unit_id": suffix}})

    params = {"limit": 1, "sample_kind": "natural", "feedback_missing": "true"}
    first = request(app, "GET", REGISTRATIONS, params=params).json()
    assert [item["registration_id"] for item in first["items"]] == ["a"]
    assert first["next_cursor"] == "a"
    second = request(app, "GET", REGISTRATIONS, params={**params, "cursor": "a"}).json()
    assert [item["registration_id"] for item in second["items"]] == ["c"]
    assert second["next_cursor"] is None


def test_metric_windows_deduplicate_followup_and_apply_late_correction(tmp_path):
    app = app_for(tmp_path)
    root = example()
    post(app, root)
    linked = deepcopy(root)
    linked.update(registration_id="after-evidence", previous_registration_id=root["registration_id"],
                  registered_at="2026-12-01T09:10:00+08:00", missing_evidence=[],
                  decision={**root["decision"], "path": "rule", "selected_candidate_id": "adopt"},
                  candidates=[{**root["candidates"][0], "eligible": True, "reason": None}],
                  evidence_ready_at="2026-12-01T09:10:00+08:00",
                  first_effective_action={"occurred_at": "2026-12-01T09:10:25+08:00",
                                          "evidence_refs": ["action"]})
    linked["node"].update(reached_at="2026-12-01T09:11:00+08:00", evidence_refs=["signoff"])
    linked["result"] = {"event_id": "cover.1.result", "revision": 1, "observed_at": "2026-12-01T09:12:00+08:00",
                        "goal_id": root["goal"]["goal_id"], "artifact_version": root["artifact_version"],
                        "outcome": "met", "evidence_refs": ["signoff"]}
    post(app, linked)

    missing = deepcopy(root)
    missing.update(registration_id="pending", subject_ref={**root["subject_ref"], "unit_id": "unit-pending"})
    missing["node"].update(reached_at=linked["node"]["reached_at"], evidence_refs=["node"])
    post(app, missing)

    excluded = deepcopy(missing)
    excluded.update(sample_kind="exercise", registration_id="exercise")
    post(app, excluded)
    boundary = deepcopy(missing)
    boundary.update(registration_id="at-end", subject_ref={**root["subject_ref"], "unit_id": "boundary"})
    boundary["node"]["reached_at"] = WINDOW["end"]
    post(app, boundary)

    def metrics(window):
        reply = request(app, "GET", f"{ROOT}/metrics", params=window)
        assert reply.status_code == 200, reply.text
        return reply.json()["groups"][0]

    group = metrics(WINDOW)
    assert group["due"] == 2 and group["pending"] == 1
    assert group["target_attainment"] == {"numerator": 1, "denominator": 1, "rate": 1.0}
    assert group["result_coverage"] == {"numerator": 1, "denominator": 2, "rate": 0.5}
    assert group["efficiency"] == {"sample_count": 1, "median_seconds": 25.0}
    assert metrics({"start": WINDOW["end"], "end": "2026-12-03T00:00:00Z"})["due"] == 1

    corrected = deepcopy(linked)
    corrected["revision"] = 2
    corrected["result"].update(revision=2, outcome="not_met", observed_at="2026-12-03T00:00:00Z")
    post(app, corrected)
    assert metrics(WINDOW)["target_attainment"] == {"numerator": 0, "denominator": 1, "rate": 0.0}
    assert post(app, linked)["duplicate"]
    assert metrics(WINDOW)["due"] == 2
