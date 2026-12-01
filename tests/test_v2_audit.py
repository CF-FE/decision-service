from copy import deepcopy
from uuid import uuid4

from decision_service.app import create_app
from decision_service.settings import Settings

from test_service import request
from test_v2_ledger import PROJECT_ID, auth, example, post


URL = f"/v2/projects/{PROJECT_ID}/audits"
SCOPE = "同版封面内部采用"
FINDING = {"scope": SCOPE, "reason": "核对原卡同版证据", "evidence_refs": ["original-evidence"]}
PROPOSAL = {**FINDING, "mode": "archive"}
SENDER = {"kind": "agent", "id": "original-audit-agent"}
MAINTAINER = {"kind": "agent", "id": "cover-maintainer"}
THREAD = example()["origin"]


def make_app(tmp_path):
    def caller(scope, project, grants, banks=()):
        return {"caller_scope": scope, "project_ids": [project], "bank_ids": list(banks),
                "v2_grants": {project: grants}}

    return create_app(Settings(db_path=tmp_path / "audit.sqlite", v2_auditors={PROJECT_ID: "dot"},
                               service_bank_ids=["cases"], default_banks={PROJECT_ID: ["cases"]}, callers={
                                   "producer": caller("producer", PROJECT_ID, ["register", "read"], ["cases"]),
                                   "reviewer": caller("reviewer", PROJECT_ID, ["read", "review"]),
                                   "other-reviewer": caller("other-reviewer", PROJECT_ID, ["read", "review"]),
                                   "dot": caller("dot", PROJECT_ID, ["audit"], ["cases"]),
                                   "dot-no-bank": caller("dot", PROJECT_ID, ["audit"]),
                                   "other-auditor": caller("other-auditor", PROJECT_ID, ["audit"]),
                                   "curator": caller("curator", PROJECT_ID, ["curate"], ["cases"]),
                                   "outside": caller("outside", "outside", ["read", "review", "audit"]),
                               }))


def comment(comment_id, parent=THREAD["parent_comment_id"], author=MAINTAINER, thread=THREAD):
    return {"thread": thread, "comment_id": comment_id, "parent_comment_id": parent,
            "author": author, "source_ref": f"original:{comment_id}"}


def open_data(original, *, source="human", opinion="disapprove"):
    return {"operation_id": str(uuid4()), "registration_id": original["registration_id"], "seen_revision": 1,
            "claim": {"step": "evidence", "statement": "小图版本与封面一致吗？", "scope": SCOPE,
                      "evidence_refs": ["original-evidence"]},
            "source": source, "opinion": opinion, "reason": "原卡小图版本须核查"}


def open_audit(app, original, *, source="human", opinion="disapprove", token="reviewer"):
    payload = open_data(original, source=source, opinion=opinion)
    return send(app, "POST", URL, token, payload)


def advance(app, audit, action, data=None, *, token="dot", status=200, operation_id=None):
    body = {"operation_id": operation_id or str(uuid4()), "expected_revision": audit["revision"],
            "action": action, "data": data or {}}
    return send(app, "POST", f"{URL}/{audit['audit_id']}", token, body, status=status)


def send(app, method, path, token, body=None, *, status=200, params=None):
    response = request(app, method, path, auth(token), json=body, params=params)
    assert response.status_code == status, response.text
    return response.json()


def original(app):
    payload = example(origin=THREAD)
    post(app, payload, headers=auth("producer"))
    return payload


def ready_to_submit(app, payload):
    audit = open_audit(app, payload)
    audit = advance(app, audit, "claim")
    opinion = audit["opinions"][0]["opinion_id"]
    audit = advance(app, audit, "conclude", {**FINDING, "opinion_id": opinion, "status": "upheld",
                                              "needs_improvement": True, "observed_revision": 1})
    handoff = {"handoff_id": "handoff", "thread": THREAD, "sender": SENDER, "target": MAINTAINER,
               "action_id": "verify-cover", "action_version": "cover-r1", "body": "核原卡同版小图 handoff",
               "review_condition": "下次有效原件到达"}
    error = advance(app, audit, "handoff_prepare", {**handoff, "thread": {**THREAD, "issue_id": str(uuid4())}},
                    status=409)
    assert error["error"]["reason_code"] == "original_thread_mismatch"
    audit = advance(app, audit, "handoff_prepare", handoff)
    audit = advance(app, audit, "handoff_pending", {"handoff_id": "handoff", "owner": "dot",
                                                    "review_condition": "完整读取原线程", "reason": "回包未知"})
    binding = {key: handoff[key] for key in ("handoff_id", "action_id", "action_version")}
    delivery = {**binding, "receipt": comment("delivery", author=SENDER)}
    audit = advance(app, audit, "handoff_sent", delivery)
    revision = audit["revision"]
    assert advance(app, audit, "handoff_sent", delivery)["revision"] == revision
    ack = {**binding, "receipt": comment("accept", parent="delivery"), "next_step": "补同版小图",
           "review_condition": "新证据完成"}
    advance(app, audit, "handoff_ack", {**ack, "receipt": comment("accept", parent="delivery", author=SENDER)},
            status=409)
    advance(app, audit, "handoff_ack", {**ack, "action_version": "cover-r2"}, status=409)
    return advance(app, audit, "handoff_ack", ack)


def submit_payload(round_number):
    return {"submission_id": f"round-{round_number}", "handoff_id": "handoff",
            "candidate_version": f"draft-{round_number}", "evidence_revision": round_number,
            "changes": f"round {round_number} verified changes", "evidence_refs": [f"change-{round_number}"],
            "receipt": comment(f"submission-{round_number}", parent="accept")}


def reject_three(app, audit, mode):
    for round_number in (1, 2, 3):
        body = submit_payload(round_number)
        prior = audit
        audit = advance(app, audit, "submit", body)
        assert advance(app, prior, "submit", body)["revision"] == audit["revision"]
        assert audit["submissions"][-1]["round"] == round_number
        audit = advance(app, audit, "evidence_required", {"missing": ["review evidence"], "owner": "maintainer",
                                                          "review_condition": "evidence arrives", "evidence_refs": []})
        assert len(audit["submissions"]) == round_number
        finding = {**FINDING, "submission_id": body["submission_id"], "verdict": "fail", "remaining": ["one gap"]}
        if round_number == 3:
            finding["proposal"] = {**PROPOSAL, "mode": mode}
        audit = advance(app, audit, "review", finding)
    assert audit["status"] == "priority" and audit["priority"]["priority_id"]
    advance(app, audit, "submit", submit_payload(4), status=409)
    return advance(app, audit, "priority_claim", token="reviewer")


def test_origin_version_human_opinion_dedup_pagination_and_restart(tmp_path):
    app = make_app(tmp_path)
    payload = original(app)
    update = deepcopy(payload)
    update["revision"] = 2
    update["node"]["recheck_at"] = "2026-12-01T12:00:00+08:00"
    post(app, update, headers=auth("producer"))
    body = open_data(payload)
    audit = send(app, "POST", URL, "reviewer", body)
    assert audit["seen"]["revision"] == 1
    assert audit["seen"]["node"]["recheck_at"] is None
    assert audit["status"] == "waiting_claim" and audit["assigned_to"] == "dot"
    send(app, "POST", URL, "outside", body, status=403)
    send(app, "POST", URL, "reviewer", {**body, "reason": "different from original"}, status=409)
    send(app, "POST", URL, "reviewer", {**body, "operation_id": "stale", "seen_revision": 3}, status=404)
    advance(app, audit, "claim", token="other-auditor", status=403)
    advance(app, audit, "claim", token="reviewer", status=403)
    advance(app, audit, "handoff_prepare", {"untrusted": "trim"}, status=400)
    claimed = advance(app, audit, "claim")
    assert claimed["opinions"][0]["claimed_by"] == "dot"
    assert advance(app, audit, "claim") == claimed
    app = make_app(tmp_path)
    assert send(app, "POST", URL, "reviewer", body) == audit
    assert send(app, "GET", f"{URL}/{audit['audit_id']}", "dot") == claimed
    same_claim = open_audit(app, payload, source="sample", opinion=None, token="dot")
    assert same_claim == claimed
    send(app, "POST", URL, "other-auditor", open_data(payload, source="sample", opinion=None), status=403)
    for revision in (1, 2):
        another = open_data(payload, source="sample", opinion=None)
        another["claim"]["statement"] = f"question {revision}"
        send(app, "POST", URL, "dot", another)
    params = {"assigned_to_me": True, "pending_only": True, "limit": 2}
    first = send(app, "GET", URL, "dot", params=params)
    second = send(app, "GET", URL, "dot", params={**params, "cursor": first["next_cursor"]})
    assert len(first["items"]) == 2 and len(second["items"]) == 1 and second["next_cursor"] is None
    assert len({r["audit_id"] for r in first["items"] + second["items"]}) == 3
    decision = {**FINDING, "opinion_id": claimed["opinions"][0]["opinion_id"], "status": "dismissed",
                "needs_improvement": False, "observed_revision": 1}
    initial_reply = advance(app, claimed, "conclude", decision)
    assert initial_reply["conclusion"]["observed_revision"] == 1
    advance(app, initial_reply, "conclude", decision, status=409)
    revised = advance(app, initial_reply, "conclude", {**decision, "observed_revision": 2})
    assert revised["seen_revision"] == 1 and revised["conclusion"]["observed_revision"] == 2
    assert len([event for event in revised["events"] if event["action"] == "conclude"]) == 2


def test_three_round_disagreement_archives_only_after_final_native_writeback(tmp_path):
    app = make_app(tmp_path)
    audit = ready_to_submit(app, original(app))
    advance(app, audit, "disposition", {**PROPOSAL, "handoff_id": "handoff", "receipt": comment("premature")},
            status=409)
    audit = reject_three(app, audit, "archive")
    objection = {**FINDING, "seen_disposition_revision": 1, "opinion": "disapprove"}
    advance(app, audit, "final_opinion", objection, token="other-reviewer", status=403)
    audit = advance(app, audit, "final_opinion", objection, token="reviewer")
    opinion_id = audit["priority"]["opinions"][0]["opinion_id"]
    resolution = {**PROPOSAL, "opinion_id": opinion_id, "seen_disposition_revision": 1}
    advance(app, audit, "final_resolve", resolution, token="reviewer", status=409)
    audit = advance(app, audit, "claim", {"opinion_id": opinion_id})
    audit = advance(app, audit, "final_reply", {**FINDING, "opinion_id": opinion_id, "outcome": "unresolved"})
    audit = advance(app, audit, "final_resolve", resolution, token="reviewer")
    assert audit["priority"]["resolution"]["revision"] == 2
    native = {**PROPOSAL, "handoff_id": "handoff", "receipt": comment("resolution", author=SENDER)}
    advance(app, audit, "disposition", {**native, "disposition_revision": 1}, status=409)
    audit = advance(app, audit, "disposition", {**native, "disposition_revision": 2})
    archive = {**FINDING, "receipt": comment("archive", author=SENDER)}
    advance(app, audit, "archive", {**archive, "receipt": comment("archive")}, status=409)
    audit = advance(app, audit, "archive", archive)
    assert audit["status"] == "completed"
    assert audit["completion"]["mode"] == "archive"
    assert len(audit["submissions"]) == 3
    assert audit["priority"]["opinions"][0]["reply"]["outcome"] == "unresolved"
    assert not send(app, "GET", URL, "dot", params={"pending_only": True})["items"]


def test_approved_remediation_needs_matching_natural_result_and_current_case_revision(tmp_path):
    app = make_app(tmp_path)
    payload = original(app)
    audit = reject_three(app, ready_to_submit(app, payload), "remediate")
    audit = advance(app, audit, "final_opinion", {**FINDING, "seen_disposition_revision": 1,
                                                  "opinion": "approve"}, token="reviewer")
    approval = audit["priority"]["opinions"][0]["opinion_id"]
    audit = advance(app, audit, "claim", {"opinion_id": approval})
    remediation = {**FINDING, "mode": "remediate", "handoff_id": "handoff", "disposition_revision": 1,
                   "rule_commit": "commit-new", "clause_ids": ["require-small-preview"],
                   "trigger_condition": "没有同版小图", "expected_action": "补同版小图",
                   "success_criterion": payload["goal"]["criterion"], "receipt": comment("resolution", author=SENDER)}
    audit = advance(app, audit, "disposition", remediation)
    archive = {**FINDING, "receipt": comment("archival-reply", author=SENDER)}
    advance(app, audit, "archive", archive, status=409)
    sample = deepcopy(payload)
    sample.update(registration_id="later~same-condition", registered_at="2026-12-01T11:00:00+08:00",
                  origin=None, retest_links=[{"audit_id": audit["audit_id"], "triggered": True,
                                               "evidence_refs": ["pre-supplement screenshot"]}])
    sample["subject_ref"]["task_id"] = "CLOU-201"
    sample["rule"]["commit"] = remediation["rule_commit"]
    post(app, sample, headers=auth("producer"))
    retest = {**FINDING, "registration_id": sample["registration_id"], "seen_revision": 1, "status": "passed",
              "receipt": comment("maintainer-retest", parent="accept")}
    advance(app, audit, "retest", retest, status=409)
    audit = advance(app, audit, "retest", {**retest, "status": "triggered", "receipt": None})
    witnessed = "2026-12-01T11:15:00+08:00"
    sample["node"].update(reached_at=witnessed, evidence_refs=["acceptance-node"])
    sample.update(previous_registration_id=sample["registration_id"], registration_id="after-supplement",
                  registered_at=witnessed, retest_links=[])
    common = {"revision": 1, "observed_at": witnessed, "artifact_version": sample["artifact_version"],
              "evidence_refs": ["authoritative-source"]}
    sample["application"] = {**common, "event_id": "cover.1.application", "selection": "recommended",
                             "effective_candidate_id": "adopt"}
    sample["result"] = {**common, "event_id": "cover.1.result", "goal_id": sample["goal"]["goal_id"], "outcome": "met"}
    sample["candidates"][0]["eligible"] = True
    sample["candidates"][0]["reason"] = None
    sample["decision"].update(path="rule", selected_candidate_id="adopt")
    sample["missing_evidence"] = []
    post(app, sample, headers=auth("producer"))
    audit = advance(app, audit, "retest", {**retest, "registration_id": sample["registration_id"]})
    correction = deepcopy(sample)
    correction["revision"] = 2
    correction["result"] = {**correction["result"], "revision": 2, "outcome": "not_met"}
    post(app, correction, headers=auth("producer"))
    stale = advance(app, audit, "archive", archive, status=409)
    assert stale["error"]["reason_code"] == "retest_revision_changed"
    current = {**retest, "registration_id": sample["registration_id"], "seen_revision": 2}
    audit = advance(app, audit, "retest", {**current, "status": "failed"})
    advance(app, audit, "archive", archive, status=409)
    correction["revision"] = 3
    correction["result"] = {**correction["result"], "revision": 3, "outcome": "met"}
    post(app, correction, headers=auth("producer"))
    audit = advance(app, audit, "retest", {**current, "seen_revision": 3})
    audit = advance(app, audit, "archive", archive)
    revision = audit["completion"]["audit_revision"]
    case = {**FINDING, "bank_id": "cases", "document_id": "cover-case", "audit_revision": revision,
            "case_revision": 1, "operation_ref": "original-bank-operation", "status": "pending"}
    advance(app, audit, "case_revision", case, token="dot", status=403)
    audit = advance(app, audit, "case_revision", case, token="curator")
    assert audit["effective_cases"] == []
    completion = {**case, "case_revision": 2, "status": "completed", "original_sha256": "a" * 64}
    audit = advance(app, audit, "case_revision", completion, token="curator")
    assert audit["effective_cases"][0]["audit_revision"] == revision
    assert len(audit["cases"]) == 2
    public = send(app, "GET", f"{URL}/{audit['audit_id']}", "reviewer")
    assert public["cases"] == public["effective_cases"] == []
    assert all(event["action"] != "case_revision" for event in public["events"])
    reference = {"bank_id": "cases", "document_id": case["document_id"], "audit_id": audit["audit_id"],
                 "audit_revision": revision, "case_revision": 2, "original_sha256": "a" * 64,
                 "evidence_refs": ["reused-case"], "applied_effect": "增加同版核验"}
    reuse = example(registration_id="case-used", origin=None, case_refs=[reference])
    reuse["subject_ref"]["task_id"] = "CLOU-202"
    post(app, reuse, headers=auth("producer"))
    reuse_body = open_data(reuse, source="sample", opinion=None)
    reused_audit = send(app, "POST", URL, "dot", reuse_body)
    assert reused_audit["seen"]["case_refs"] == [reference]
    for visible in (send(app, "GET", f"{URL}/{reused_audit['audit_id']}", "reviewer"),
                    send(app, "POST", URL, "dot-no-bank", reuse_body)):
        assert visible["seen"]["case_refs"] == []
    update = {**case, "case_revision": 3, "operation_ref": "case-correction"}
    audit = advance(app, audit, "case_revision", update, token="curator")
    assert not audit["effective_cases"] and len(audit["cases"]) == 3


def test_approval_after_completed_audit_recovers_without_reopening(tmp_path):
    app = make_app(tmp_path)
    payload = original(app)
    audit = open_audit(app, payload, source="sample", opinion=None, token="dot")
    audit = advance(app, audit, "claim")
    audit = advance(app, audit, "conclude", {**FINDING, "status": "dismissed", "needs_improvement": False,
                                              "observed_revision": 1})
    assert audit["status"] == "completed"
    completed = audit["completion"]
    audit = open_audit(app, payload, opinion="approve")
    assert audit["completion"] == completed
    pending = send(app, "GET", URL, "dot", params={"assigned_to_me": True, "pending_only": True})
    assert pending["items"][0]["audit_id"] == audit["audit_id"]
    audit = advance(app, audit, "claim", {"opinion_id": audit["opinions"][0]["opinion_id"]})
    assert audit["completion"] == completed
    assert not send(app, "GET", URL, "dot", params={"assigned_to_me": True, "pending_only": True})["items"]


def test_late_original_maintainer_ack_does_not_advance_replacement_handoff(tmp_path):
    app = make_app(tmp_path)
    audit = advance(app, open_audit(app, original(app)), "claim")
    audit = advance(app, audit, "conclude", {**FINDING, "opinion_id": audit["opinions"][0]["opinion_id"],
                                              "status": "upheld", "needs_improvement": True, "observed_revision": 1})
    old = {"handoff_id": "predecessor", "thread": THREAD, "sender": SENDER, "target": MAINTAINER,
           "action_id": "fix", "action_version": "v1", "body": "补查 v1", "review_condition": "到件"}
    audit = advance(app, audit, "handoff_prepare", old)
    replacement = {**old, "handoff_id": "successor", "action_version": "v2", "supersedes_handoff_id": "predecessor"}
    audit = advance(app, audit, "handoff_prepare", replacement)
    binding = {key: old[key] for key in ("handoff_id", "action_id", "action_version")}
    audit = advance(app, audit, "handoff_sent", {**binding, "receipt": comment("old-delivery", author=SENDER)})
    audit = advance(app, audit, "handoff_ack",
                    {**binding, "receipt": comment("old-ack", parent="old-delivery"),
                     "next_step": "补查 v1", "review_condition": "下一轮"})
    assert audit["active_handoff_id"] == "successor" and audit["status"] == "waiting_maintainer"
    assert audit["handoffs"][0]["status"] == "acknowledged"
    assert audit["handoffs"][1]["status"] == "prepared"
