from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier

import pytest

from decision_service.project_rules import stable_id

from test_service import request
from test_v2_ledger import REGISTRATIONS, auth
from test_v2_outcome_observations import (
    AFTER_CHECKS,
    APPLIED,
    EXECUTED,
    EXECUTOR,
    OTHER_EXECUTOR,
    OTHER_PROJECT,
    READER,
    REGISTERED,
    VERIFIED,
    cover_review,
    outcome_url,
    register,
    response,
)


def setup_original(cover_review, *, freeze=True, **overrides):
    _, app, initial, _, _, advance_clock = cover_review
    missing = ["original-version", "sample-version", "actual-160px", "independent-review"]
    initial.update(
        candidates=[{"candidate_id": "revise", "description": "Original approved repair",
                     "eligible": False, "reason": ", ".join(missing)}],
        decision={"path": "needs_evidence", "selected_candidate_id": None,
                  "request_id": None, "decision_id": None},
        expected_events=[],
        missing_evidence=missing,
        evidence_ready_at=REGISTERED,
    )
    initial.update(overrides)
    register(app, initial)
    if freeze:
        response(app, "POST", outcome_url(initial) + "/target", json={"registration_revision": 1})
    advance_clock(AFTER_CHECKS)
    return app, initial, f"{REGISTRATIONS}/{initial['registration_id']}/cover-evidence"


def supplementation(original):
    body = deepcopy(original)
    reg = body["registration_id"]
    origin = body["origin"]
    native = f"multica:{origin['instance_id']}:{origin['issue_id']}:comment:"
    additional = [f"{native}ba74430d-395b-4b59-8134-{i:012d}" for i in range(4)]
    additional += ["sha256:" + x * 64 for x in "abc"]
    body.update(revision=2, missing_evidence=[],
                evidence_refs=body["evidence_refs"] + additional,
                decision={"path": "rule", "selected_candidate_id": "revise",
                          "request_id": None, "decision_id": None},
                expected_events=[{"kind": kind, "event_id": stable_id(kind, reg)}
                                 for kind in ("application", "result")])
    body["candidates"][0].update(eligible=True, reason=None)
    return body


def test_only_explicit_supplement_can_append_r2_and_restore_original_outcome(cover_review):
    app, original, path = setup_original(cover_review)
    original_url = path.removesuffix("/cover-evidence")
    initial = response(app, "GET", original_url, READER)
    target = response(app, "GET", outcome_url(original), READER)["target"]
    body = supplementation(original)
    response(app, "POST", REGISTRATIONS, status=409, json=body)
    response(app, "POST", path, OTHER_EXECUTOR, status=404, json=body)
    response(app, "POST", path, READER, status=403, json=body)
    wrong_project = path.replace(REGISTRATIONS, f"/v2/projects/{OTHER_PROJECT}/registrations")
    response(app, "POST", wrong_project, status=403, json=body)
    accepted = response(app, "POST", path, json=body)
    assert accepted["duplicate"] is False
    assert accepted["registration"]["evidence_ready_at"] == initial["evidence_ready_at"]
    r1 = response(app, "GET", original_url, READER, params={"revision": 1})
    assert all(r1[field] == initial[field] for field in original)
    assert response(app, "POST", path, json=body)["duplicate"] is True
    assert response(app, "GET", outcome_url(original), READER)["target"] == target

    applied = deepcopy(body)
    refs = body["evidence_refs"][-7:]
    applied.update(revision=3,
                   application={"event_id": stable_id("application", body["registration_id"]), "revision": 1,
                                "observed_at": APPLIED, "artifact_version": body["artifact_version"],
                                "selection": "recommended", "effective_candidate_id": "revise",
                                "evidence_refs": [refs[0]]},
                   first_effective_action={"occurred_at": EXECUTED, "evidence_refs": [refs[1]]})
    register(app, applied)
    observation = {
        "revision": 1,
        "application_registration_revision": 3,
        "application_event_id": applied["application"]["event_id"],
        "application_revision": 1,
        "execution": {"event_id": refs[1], "occurred_at": EXECUTED, "evidence_ref": refs[1]},
        "verification": {"event_id": refs[2], "occurred_at": VERIFIED, "evidence_ref": refs[2]},
        "verification_registration_id": body["registration_id"],
        "verification_registration_revision": 3,
        "outcome": "not_met",
        "reason": "The independently assessed thumbnail did not meet the frozen criterion",
        "evidence_refs": refs[4:],
    }
    observed = response(app, "POST", outcome_url(original) + "/observations", json=observation)
    assert observed["current"] and observed["observation"]["outcome"] == "not_met"
    assert response(app, "POST", path, json=body)["duplicate"] is True


@pytest.mark.parametrize("change", ["foreign-ref", "missing-role", "bad-ref", "new-goal", "no-target",
                                    "new-owner", "swapped-candidate", "unexpected-rule", "new-ready-time",
                                    "event-id", "unexpected-proof", "existing-application"])
def test_supplement_cannot_mutate_scope_or_replace_historical_proofs(cover_review, change):
    original_changes = {}
    if change == "unexpected-rule":
        original_changes["missing_evidence"] = ["new-mandatory-project-gate"]
    app, original, path = setup_original(cover_review, freeze=change != "no-target", **original_changes)
    body = supplementation(original)
    expected = 409
    match change:
        case "foreign-ref":
            body["evidence_refs"][-4] = "multica:foreign:foreign:comment:ba74430d-395b-4b59-8134-000000000003"
            expected = 400
        case "missing-role":
            del body["evidence_refs"][-4]
            expected = 400
        case "bad-ref":
            body["evidence_refs"][-1] = "unrecognized"
            expected = 400
        case "new-goal":
            body["goal"]["criterion"] = "different"
        case "new-owner":
            body["assignee"] = "different"
        case "swapped-candidate":
            body["candidates"][0]["description"] = "different"
        case "new-ready-time":
            body["evidence_ready_at"] = APPLIED
        case "event-id":
            body["expected_events"][0]["event_id"] = "different"
        case "unexpected-proof":
            body["evidence_refs"].reverse()
            expected = 400
        case "existing-application":
            body["application"] = {"event_id": body["expected_events"][0]["event_id"], "revision": 1,
                                   "artifact_version": body["artifact_version"], "observed_at": APPLIED,
                                   "selection": "recommended", "effective_candidate_id": "revise",
                                   "evidence_refs": body["evidence_refs"][-7:-6]}
    response(app, "POST", path, status=expected, json=body)
    assert response(app, "GET", path.removesuffix("/cover-evidence"), READER)["revision"] == 1


def test_two_different_supplements_cannot_both_enter_the_same_revision(cover_review):
    app, original, path = setup_original(cover_review)
    first = supplementation(original)
    second = deepcopy(first)
    second["evidence_refs"][-1] = "sha256:" + "d" * 64
    gate = Barrier(2, timeout=10)

    def submit(body):
        gate.wait()
        return request(app, "POST", path, auth(EXECUTOR), json=body)

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = list(pool.map(submit, (first, second)))
    assert sorted(reply.status_code for reply in attempts) == [200, 409]
    accepted = next(body for body, reply in zip((first, second), attempts) if reply.status_code == 200)
    assert response(app, "POST", path, json=accepted)["duplicate"] is True
    assert response(app, "GET", path.removesuffix("/cover-evidence"), READER)["evidence_refs"] == accepted["evidence_refs"]


def test_scoped_flush_cannot_consume_another_units_pending_receipt(tmp_path):
    import json
    import httpx
    from decision_service.project_rules import ProjectRules
    from test_project_rules import input_snapshot, project_config, rule_repo

    rules = ProjectRules(project_config(rule_repo(tmp_path)), tmp_path / "source.db")
    other = rules.register(input_snapshot())["registration_id"]
    selected = rules.register(input_snapshot(task_id="task-2"))["registration_id"]
    posted = []

    def service(request):
        data = json.loads(request.content)
        posted.append(data["registration_id"])
        return httpx.Response(200, json={"registration": {**data, "project_id": "p"}})

    with httpx.Client(base_url="https://example.invalid", transport=httpx.MockTransport(service)) as client:
        for _ in range(2):
            assert not rules.flush(client, only_site=selected)["errors"]
        assert posted == [selected]
        with rules.transaction() as conn:
            row = conn.execute("SELECT attempted,receipt FROM outbox WHERE site_id=?", (other,)).fetchone()
            assert tuple(row) == (0, None)
        rules.flush(client)
        assert posted == [selected, other]
