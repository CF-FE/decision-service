from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Event

import httpx
import pytest

from decision_service import app as app_module
from decision_service.app import create_app
from decision_service.settings import Settings
from test_service import evaluate, feedback, program_event, provider_choice, request, workflow
from test_v2_ledger import PROJECT_ID, REGISTRATIONS, auth, example, post


SCENE = "audio.targeted-rework"
BANK = "source-bank"
TOTAL = 45
REGISTRATION = "audio-successor"
RECOVER = f"{REGISTRATIONS}/{REGISTRATION}/recover-decision"


def _configuration(tmp_path, timeout=TOTAL):
    grants = {PROJECT_ID: ["register", "read"]}
    return Settings(
        db_path=tmp_path / "decisions.sqlite",
        timeout_seconds=timeout,
        callers={
            "test-token": {"caller_scope": "producer", "project_ids": [PROJECT_ID], "bank_ids": [BANK],
                           "v2_grants": grants},
            "other": {"caller_scope": "other", "project_ids": [PROJECT_ID], "bank_ids": [BANK],
                      "v2_grants": grants},
        },
        service_bank_ids=[BANK],
        default_banks={PROJECT_ID: [BANK]},
        decision_outcome_pilot={"project_id": PROJECT_ID, "scene_id": SCENE, "caller_scope": "producer",
                                "active_after": "2026-11-30T00:00:00Z"},
    )


def _decision_input():
    # Matches the project adapter contract. The already authorized action and a hold remain distinct choices.
    body = workflow(project_id=PROJECT_ID, recall="auto", subject_ref=example()["subject_ref"],
                    context={"scene": SCENE, "facts": {"target_version": "retake-r2"}}, choices=[
                        {"candidate_id": "retake-segment", "description": "Retake the approved segment",
                         "parameters": {"take_count": 1}},
                        {"candidate_id": "hold-for-listening", "description": "Hold for independent listening",
                         "parameters": {}, "metadata": {"executable": False}},
                    ])
    del body["preset"]
    return body


def _seed_decision(app, body, **latest):
    common = example(
        registration_id="audio-predecessor", scene_id=SCENE, artifact_version="retake-r1",
        missing_evidence=[], candidates=[{k: choice[k] for k in ("candidate_id", "description")} | {
            "eligible": True, "reason": None,
        } for choice in body["choices"]],
        decision={"path": "service", "selected_candidate_id": None, "decision_id": None, "request_id": None},
    )
    post(app, common)
    first = deepcopy(common)
    first.update(registration_id=REGISTRATION, previous_registration_id=common["registration_id"],
                 artifact_version="retake-r2", registered_at="2026-12-01T09:05:00+08:00",
                 expected_events=[{"kind": "application", "event_id": "audio-r2.application"},
                                  {"kind": "result", "event_id": "audio-r2.result"}])
    post(app, first)
    decision = evaluate(app, body)
    second = deepcopy(first)
    second.update(revision=2, decision={**first["decision"], "request_id": decision["request_id"],
                                      "decision_id": decision["decision_id"]}, **latest)
    post(app, second)
    return decision, first, second


def _failed_banks(banks):
    return {"banks": [{"bank_id": bank, "status": "failed", "reason_code": "hindsight_timeout"}
                      for bank in banks], "evidence": []}


def _attach_recommendation(body, result):
    return {**body, "revision": body["revision"] + 1,
            "decision": {**body["decision"], "selected_candidate_id": result["candidate_id"]}}


def _recover(app, body, headers=None):
    return request(app, "POST", RECOVER, **({"headers": headers} if headers is not None else {}), json=body)


def _suggest(*args):
    reply = provider_choice(*args)
    reply["answer"]["choice"] = "retake-segment"
    return reply


def _legacy_failure(tmp_path, monkeypatch, *, decide=None, **latest):
    # Drive the old request to the previously observed state using the real request handler.
    # Subsequent recall advances only the time allotted by the current handler.
    clock = [100.0]
    retrieval_budgets = []
    model_budgets = []
    monkeypatch.setattr(app_module, "monotonic", lambda: clock[0])

    def retrieve(_body, banks, settings):
        budget = settings["timeout_seconds"]
        clock[0] += TOTAL + 0.25 if not retrieval_budgets else budget
        retrieval_budgets.append(budget)
        return _failed_banks(banks)

    def model(body, evidence, settings):
        model_budgets.append(settings["timeout_seconds"])
        return (decide or _suggest)(body, evidence, settings)

    app = create_app(_configuration(tmp_path), retrieve=retrieve, decide=model)
    body = _decision_input()
    decision, first, second = _seed_decision(app, body, **latest)
    assert decision["status"] == "complete"
    assert decision["disposition"] == "unavailable"
    assert decision["reason_codes"] == ["decision_budget_exhausted"]
    assert decision["decision_model"]["status"] == "not_invoked"
    assert decision["retrieval"]["banks"] == _failed_banks([BANK])["banks"]
    assert model_budgets == []
    return app, body, decision, first, second, retrieval_budgets, model_budgets


@pytest.mark.parametrize(("timeout", "elapsed", "expected_recall"), [(45, 3, 8), (20, 4, 5)])
def test_optional_recall_budget_reserves_time_for_original_model(
    tmp_path, monkeypatch, timeout, elapsed, expected_recall,
):
    clock = [10.0]
    seen = []
    monkeypatch.setattr(app_module, "monotonic", lambda: clock[0])

    def recall(_body, banks, settings):
        seen.append(("recall", settings["timeout_seconds"]))
        clock[0] += elapsed
        return _failed_banks(banks)

    def model(body, evidence, settings):
        assert evidence == []
        seen.append(("model", settings["timeout_seconds"]))
        return _suggest(body, evidence, settings)

    app = create_app(_configuration(tmp_path, timeout=timeout), retrieve=recall, decide=model)
    result = evaluate(app, _decision_input())
    assert result["disposition"] == "suggested"
    assert result["retrieval"]["banks"] == _failed_banks([BANK])["banks"]
    assert seen == [("recall", expected_recall), ("model", timeout - elapsed)]


def test_same_ids_survive_lost_reply_and_only_original_v2_candidate_can_be_filled(tmp_path, monkeypatch):
    app, body, old, first, second, budgets, model_calls = _legacy_failure(tmp_path, monkeypatch)
    assert evaluate(app, body) == old
    assert _recover(app, {**body, "question": "changed frozen question"}).status_code == 409
    assert _recover(app, body, auth("other")).status_code in (403, 404)
    assert model_calls == []

    def call_with_lost_reply():
        response = _recover(app, body)
        assert response.status_code == 200, response.text
        raise httpx.ReadError("service committed before acknowledgement was lost")

    with pytest.raises(httpx.ReadError, match="acknowledgement was lost"):
        call_with_lost_reply()
    visible = request(app, "GET", "/v1/decisions", params={"request_id": old["request_id"]}).json()
    result = _recover(app, body)
    assert result.status_code == 200, result.text
    recovered = result.json()
    assert recovered["decision_id"] == visible["decision_id"] == old["decision_id"]
    for field in ("request_id", "subject_ref", "snapshot", "input_digest", "candidate_digest", "evidence_refs"):
        assert recovered[field] == old[field]
    original_attempt = recovered["attempts"][0]
    assert {key: original_attempt[key] for key in old["attempts"][0]} == old["attempts"][0]
    original_failure = original_attempt["prior_result"]
    for field in ("disposition", "reason_codes", "retrieval", "decision_model"):
        assert original_failure[field] == old[field]
    assert len(recovered["attempts"]) == 2
    assert recovered["attempts"][0]["attempt_id"] != recovered["attempts"][1]["attempt_id"]
    assert recovered["candidate_id"] == "retake-segment"
    assert recovered["parameters"] == {"take_count": 1}
    assert evaluate(app, body) == recovered
    assert budgets == [8, 8]
    assert model_calls == [TOTAL - 8]

    third = _attach_recommendation(second, recovered)
    wrong = deepcopy(third)
    wrong["decision"]["selected_candidate_id"] = "hold-for-listening"
    assert request(app, "POST", REGISTRATIONS, json=wrong).status_code in (400, 409)
    wrong = {**third, "artifact_version": "different-r2"}
    assert request(app, "POST", REGISTRATIONS, json=wrong).status_code == 409
    wrong = {**third, "application": {"event_id": "audio-r2.application", "revision": 1,
                                      "observed_at": "2026-12-01T09:15:00+08:00",
                                      "artifact_version": "retake-r2", "selection": "recommended",
                                      "effective_candidate_id": "retake-segment", "evidence_refs": ["other-action"]}}
    assert request(app, "POST", REGISTRATIONS, json=wrong).status_code == 409

    assert post(app, third)["registration"]["decision"] == third["decision"]
    assert post(app, third)["duplicate"] is True
    url = f"{REGISTRATIONS}/{REGISTRATION}"
    assert request(app, "GET", url, params={"revision": 1}).json()["decision"] == first["decision"]
    assert request(app, "GET", url, params={"revision": 2}).json()["decision"] == second["decision"]
    assert request(app, "GET", url).json()["decision"] == third["decision"]


def test_recovered_decision_cannot_be_wired_to_another_version(tmp_path, monkeypatch):
    app, body, _, first, second, _, calls = _legacy_failure(tmp_path, monkeypatch)
    sibling = {**first, "registration_id": "other-successor", "artifact_version": "other-version"}
    post(app, sibling)
    alternative = {**sibling, "revision": 2, "decision": second["decision"]}
    post(app, alternative)
    other_recovery = RECOVER.replace(f"/{REGISTRATION}/", "/other-successor/")
    assert request(app, "POST", other_recovery, json=body).status_code == 409
    assert calls == []

    response = _recover(app, body)
    assert response.status_code == 200, response.text
    hijacked = _attach_recommendation(alternative, response.json())
    assert request(app, "POST", REGISTRATIONS, json=hijacked).status_code == 409
    assert calls == [TOTAL - 8]


def test_concurrent_recovery_admits_only_one_model_invocation(tmp_path, monkeypatch):
    started, release = Event(), Event()

    def decide(*args):
        started.set()
        assert release.wait(5)
        return _suggest(*args)

    app, body, old, _, _, _, calls = _legacy_failure(tmp_path, monkeypatch, decide=decide)
    with ThreadPoolExecutor(max_workers=1) as pool:
        attempting = pool.submit(_recover, app, body)
        try:
            assert started.wait(5)
            assert evaluate(app, body, status=409)["error"]["code"] == "request_in_progress"
            racing = _recover(app, body)
            assert racing.status_code == 409, racing.text
            assert racing.json()["error"]["code"] == "request_in_progress"
        finally:
            release.set()
        response = attempting.result(5)

    assert response.status_code == 200, response.text
    assert response.json()["decision_id"] == old["decision_id"]
    assert _recover(app, body).json() == response.json()
    assert len(calls) == 1


def test_interrupted_recovery_remains_unknown_across_service_restart(tmp_path, monkeypatch):
    class ProcessInterrupted(BaseException):
        pass

    def interrupted(*_args):
        raise ProcessInterrupted

    app, body, old, _, _, _, calls = _legacy_failure(tmp_path, monkeypatch, decide=interrupted)
    with pytest.raises(ProcessInterrupted):
        _recover(app, body)
    assert len(calls) == 1
    processing = request(app, "GET", "/v1/decisions", params={"request_id": old["request_id"]}).json()
    assert processing["status"] == "processing"
    assert processing["attempts"][0]["status"] == "complete"
    assert processing["attempts"][1]["recovery_registration_id"] == REGISTRATION

    def never(*_args):
        pytest.fail("a restart must not invoke a provider for interrupted recovery")

    restarted = create_app(_configuration(tmp_path), retrieve=never, decide=never)
    recovered = _recover(restarted, body)
    assert recovered.status_code == 200, recovered.text
    decision = recovered.json()
    assert decision == evaluate(restarted, body)
    assert decision["decision_id"] == old["decision_id"] and decision["status"] == "unknown"
    assert decision["reason_codes"] == ["interrupted"]
    assert [a["attempt_id"] for a in decision["attempts"]] == [a["attempt_id"] for a in processing["attempts"]]
    assert decision["attempts"][1]["status"] == "unknown"


def test_recovered_hold_is_preserved_and_cannot_become_an_executable_choice(tmp_path, monkeypatch):
    def hold(*args):
        reply = provider_choice(*args)
        reply["answer"]["choice"] = "hold-for-listening"
        return reply

    app, body, _, _, second, _, calls = _legacy_failure(tmp_path, monkeypatch, decide=hold)
    response = _recover(app, body)
    assert response.status_code == 200, response.text
    decision = response.json()
    assert decision["candidate_id"] == "hold-for-listening"
    assert decision["disposition"] == "needs_review" and decision["parameters"] is None
    assert _recover(app, body).json() == decision
    assert len(calls) == 1
    attempted = _attach_recommendation(second, decision)
    assert request(app, "POST", REGISTRATIONS, json=attempted).status_code in (400, 409)


@pytest.mark.parametrize("failure", ["unknown", "refused", "suggested"])
def test_uncertain_submission_or_definitive_model_record_is_never_recomputed(tmp_path, failure):
    calls = []

    def decide(body, evidence, settings):
        calls.append(body["request_id"])
        reply = _suggest(body, evidence, settings)
        if failure == "unknown":
            return {**reply, "status": "unavailable", "answer": None, "reason_codes": ["openai_timeout"]}
        if failure == "refused":
            return {**reply, "status": "refused", "answer": {"type": "refusal", "reason": "provider_refusal"}}
        return reply

    app = create_app(_configuration(tmp_path), retrieve=lambda _, banks, __: _failed_banks(banks), decide=decide)
    body = _decision_input()
    old, _, _ = _seed_decision(app, body)
    response = _recover(app, body)
    assert response.status_code == 409, response.text
    assert evaluate(app, body) == old
    assert len(calls) == 1


@pytest.mark.parametrize("existing", ["application", "action", "feedback"])
def test_existing_business_action_or_feedback_blocks_recovery(tmp_path, monkeypatch, existing):
    observed_at = "2026-12-01T09:15:00+08:00"
    facts = {}
    if existing == "application":
        facts["application"] = {"event_id": "audio-r2.application", "revision": 1, "observed_at": observed_at,
                                "artifact_version": "retake-r2", "selection": "unknown",
                                "effective_candidate_id": None, "evidence_refs": ["manual-adoption"]}
    elif existing == "action":
        facts["evidence_ready_at"] = observed_at
        facts["first_effective_action"] = {"occurred_at": observed_at, "evidence_refs": ["original-job"]}

    app, body, old, _, _, _, calls = _legacy_failure(tmp_path, monkeypatch, **facts)
    if existing == "feedback":
        # Even before v2 acknowledgement, a recorded v1 feedback event binds the old decision.
        event = {**program_event(old, "result"), "project_id": PROJECT_ID}
        feedback(app, event)
    response = _recover(app, body)
    assert response.status_code == 409, response.text
    assert evaluate(app, body) == old
    assert calls == []
