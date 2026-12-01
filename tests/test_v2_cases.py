from copy import deepcopy
from hashlib import sha256
from unittest.mock import AsyncMock
from fastapi.testclient import TestClient
from decision_service.app import create_app
from decision_service.case_link import link_case, original_receipt
from decision_service.v2_audit_models import Finding
from decision_service.settings import Settings
from test_service import request
from test_v2_ledger import PROJECT_ID, REGISTRATIONS, auth, example, post
from test_v2_audit import advance, FINDING, original, open_audit
import pytest


def test_saved_native_receipt_survives_lost_audit_ack(tmp_path):
    state = tmp_path / "curator.db"
    key = ["origin", "scope", "audit", 1, "original-intent"]
    native = {"status":"confirmed", "receipt":{"status":"posted","comment_id":"original"},
              "document_id":"doc", "bank_id":"bank", "operation_id":"op", "original_sha256":"b"*64}
    assert original_receipt(state,key,{"source":"v1"},lambda: native) == native
    def no_business_replay():
        pytest.fail("confirmed publication should be read from the original checkpoint")
    assert original_receipt(state,key,{"source":"v1"},no_business_replay) == native
    with pytest.raises(ValueError,match="intent changed"):
        original_receipt(state,key,{"source":"v2"},no_business_replay)


def test_confirmed_case_recalled_and_corrected_without_changing_original_registration(tmp_path, monkeypatch):
    def caller(scope, grants, banks):
        return {"caller_scope":scope, "project_ids":[PROJECT_ID], "bank_ids":banks, "v2_grants":{PROJECT_ID:grants}}
    settings = Settings(db_path=tmp_path/"case.db", service_bank_ids=["cases"], default_banks={PROJECT_ID:["cases"]},
                        v2_auditors={PROJECT_ID:"dot"}, hindsight_base_url="http://127.0.0.1:1", callers={
                            "producer":caller("producer", ["register","read"], ["cases"]),
                            "dot":caller("dot", ["audit"], ["cases"]),
                            "reviewer":caller("reviewer", ["review","read"], []),
                            "curator":caller("curator", ["curate","read"], ["cases"])})
    doc = "sample-case"
    body = "Only the signed thumbnail condition was verified."
    exact = AsyncMock(return_value=body)
    monkeypatch.setattr("decision_service.hindsight_outcomes.OutcomeInbox.read_document", exact)
    def retrieve(query, banks, cfg):
        assert banks == ["cases"]
        return {"banks":[{"bank_id":"cases","status":"ok"}],"evidence":[
            {"bank_id":"cases","document_id":doc,"text":"old memory fragment"}]}
    app = create_app(settings, retrieve=retrieve)
    reg = original(app)
    audit = open_audit(app, reg, source="sample", opinion=None, token="dot")
    audit = advance(app, audit, "claim")
    audit = advance(app, audit, "conclude", {**FINDING, "status":"dismissed", "needs_improvement":False,
                                              "observed_revision":1})
    base = {**FINDING, "bank_id":"cases","document_id":doc,
            "audit_revision":audit["completion"]["audit_revision"], "operation_ref":"hindsight-op",
            "case_revision":1, "status":"completed","original_sha256":sha256(body.encode()).hexdigest()}
    verified = {"bank_id":"cases","document_id":doc,"operation_id":"hindsight-op","status":"confirmed",
                "original_sha256":base["original_sha256"],"receipt":{"status":"posted","comment_id":"case-note"}}
    with TestClient(app, headers=auth("curator")) as curator:
        def link():
            return link_case(curator, PROJECT_ID, audit["audit_id"], reg["subject_ref"]["task_id"],
                             audit["completion"]["audit_revision"], lambda: verified, Finding(**FINDING))
        assert link()["status"] == "completed"
        assert link()["case"]["case_revision"] == 1
        audit = curator.get(f"/v2/projects/{PROJECT_ID}/audits/{audit['audit_id']}").json()
    path = f"/v2/projects/{PROJECT_ID}/cases/recall"
    response = request(app,"POST",path,auth("producer"),json={"query":"which evidence?"})
    assert response.status_code == 200, response.text
    hit, = response.json()["items"]
    assert hit.pop("text") == body
    hit.pop("scope")
    case = dict(hit, applied_effect="select actual thumbnail")
    new = example(registration_id="next", subject_ref={**reg["subject_ref"], "unit_id":"next"}, case_refs=[case])
    assert post(app,new,headers=auth("producer"))["registration"]["case_refs"] == [case]
    assert request(app,"GET",REGISTRATIONS+"/next",auth("reviewer")).json()["case_refs"] == []
    exact.return_value = body + "correction"
    assert request(app,"POST",path,auth("producer"),json={"query":"changed?"}).json()["items"] == []
    advance(app,audit,"case_revision",{**base,"case_revision":2,"original_sha256":None,"status":"pending"},
            token="curator")
    again = deepcopy(new)
    again.update(registration_id="later", subject_ref={**new["subject_ref"], "unit_id":"later"})
    post(app,again,headers=auth("producer"),status=409)
    assert post(app,new,headers=auth("producer"))["duplicate"]
