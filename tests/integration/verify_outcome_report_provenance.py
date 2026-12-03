"""Run the Fanren native signer and Decision Service against an isolated ledger.

Set FANREN_OWNER_CHECKOUT to the candidate's checkout directory, then run
python -m pytest -q tests/integration/verify_outcome_report_provenance.py.
"""

import importlib.util
import os
import sqlite3
import sys
from contextlib import closing, contextmanager
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from decision_service import v2_decision_outcomes, v2_ledger
from decision_service.app import create_app
from decision_service.settings import Settings

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_v2_ledger import auth, example


@pytest.fixture
def isolated_pipeline(tmp_path, monkeypatch):
    checkout = Path(os.environ["FANREN_OWNER_CHECKOUT"])
    spec = importlib.util.spec_from_file_location(
        "host_outcome_report_fixture", checkout / "tests" / "test_outcome_report_provenance.py",
    )
    host = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(host)
    native = host.build_original_thread(monkeypatch)
    site, body = native.thread.site, native.body
    clock = ["2026-12-02T14:20:00.000000Z"]
    monkeypatch.setattr(v2_ledger, "now", lambda: clock[0])
    monkeypatch.setattr(v2_decision_outcomes, "now", lambda: clock[0])

    def caller(scope, grants):
        return {"caller_scope": scope, "project_ids": [site.project_id], "bank_ids": [],
                "v2_grants": {site.project_id: grants}}

    settings = Settings(
        db_path=tmp_path / "result-reports.sqlite3",
        callers={"owner": caller("owner-scope", ["register", "read"]), "dot": caller("dot-scope", ["audit"])},
        decision_outcome_pilot={"project_id": site.project_id, "scene_id": site.scene,
                                "caller_scope": "owner-scope", "active_after": "2026-12-02T00:00:00Z"},
        decision_outcome_report_attesters=[{
            "project_id": site.project_id, "caller_scope": "owner-scope", "secret": os.environ[host.KEY_ENV],
        }],
    )
    registration = example(
        scene_id=site.scene, registration_id=native.registration, artifact_version=site.target_version,
        registered_at="2026-12-02T14:15:00Z", origin={
            "instance_id": site.origin.instance_id, "workspace_id": site.workspace_id, "project_id": site.project_id,
            "issue_id": site.task_id, "parent_comment_id": site.origin.parent_comment_id,
        },
        assignee=site.owner_ref,
        subject_ref={"task_id": site.task_id, "unit_id": site.unit_id, "unit_id_source": "native"},
        decision={"path": "rule", "selected_candidate_id": "revise", "decision_id": None, "request_id": None},
        candidates=[{"candidate_id": "revise", "description": "Rework", "eligible": True, "reason": None}],
        missing_evidence=[], expected_events=[{"kind": "application", "event_id": body["application_event_id"]}],
    )
    base = f"/v2/projects/{site.project_id}/registrations"
    resource = base + "/" + native.registration
    with TestClient(create_app(settings)) as http:
        http.post(base, headers=auth("owner"), json=registration).raise_for_status()
        http.post(resource + "/outcome/target", headers=auth("owner"),
                  json={"registration_revision": 1}).raise_for_status()
        clock[0] = "2026-12-02T14:43:00.000000Z"
        applied = {
            **registration,
            "evidence_ready_at": "2026-12-02T14:25:00Z",
            "application": {
                "event_id": body["application_event_id"], "revision": 1, "observed_at": "2026-12-02T14:25:00Z",
                "artifact_version": site.target_version, "selection": "recommended", "effective_candidate_id": "revise",
                "evidence_refs": ["fixture:actual-native-adoption"],
            },
            "first_effective_action": {
                "occurred_at": body["execution"]["occurred_at"], "evidence_refs": [body["execution"]["evidence_ref"]],
            },
        }
        for revision in range(2, 7):
            http.post(base, headers=auth("owner"), json={**applied, "revision": revision}).raise_for_status()
        clock[0] = "2026-12-02T15:12:00.000000Z"
        yield native, host.signed, http, resource, clock


def read_reports(http, resource):
    return http.get(resource + "/result-reports", headers=auth("owner")).raise_for_status().json()["items"]


def test_dot_reminder_proxy_upload_and_lost_response_are_one_original_observation(isolated_pipeline, tmp_path):
    native, sign, http, resource, clock = isolated_pipeline
    from cover_outcome import Pilot

    request_id = str(uuid4())
    mention = f"[@审计接手人](mention://agent/{native.deputy})"
    dot = native.event(
        "result_followup", native.dot, "2026-12-02T15:09:00Z", request_id=request_id, target_id=native.deputy,
        header=f"{mention}\n`audit-handoff:{request_id}:{uuid4()}`\n\n", author_type="member",
    )
    # This original reminder alone has no authenticated observation submission.
    assert read_reports(http, resource) == []
    assert http.get(resource + "/outcome", headers=auth("owner")).json()["status"] == "pending"
    deputy = {"kind": "agent", "id": native.deputy}
    invalid = native.event("result_report_delegation", native.reviewer, "2026-12-02T15:09:30Z", delegate=deputy)
    request = {"delegation_comment_id": invalid["id"], "dot_followup_comment_id": dot["id"]}
    unauthorized = native.event("result_report", native.deputy, "2026-12-02T15:11:00Z", **request)
    assert sign(native)["native_reporter"] is None
    assert read_reports(http, resource) == []
    del native.thread.comments[unauthorized["id"]]
    delegation = native.event("result_report_delegation", native.owner, "2026-12-02T15:10:00Z", delegate=deputy)
    report = native.event("result_report", native.deputy, "2026-12-02T15:11:00Z",
                          **{**request, "delegation_comment_id": delegation["id"]})
    proof = sign(native)
    payload = {**native.body, "report_attestation": proof}
    endpoint = resource + "/outcome/observations"
    bad = deepcopy(payload)
    bad["report_attestation"]["signature"] = "0" * 64
    assert http.post(endpoint, headers=auth("owner"), json=bad).status_code == 403
    assert http.post(endpoint, headers=auth("dot"), json=payload).status_code == 403
    assert read_reports(http, resource) == []

    class Checkpoint:
        @contextmanager
        def transaction(self):
            with closing(sqlite3.connect(tmp_path / "host.sqlite3")) as conn, conn:
                conn.row_factory = sqlite3.Row
                yield conn

    class Transport:
        def __init__(self, lose_response):
            self.lose_response = lose_response

        def request(self, method, path, **kwargs):
            saved = http.request(method, path, headers=auth("owner"), **kwargs)
            saved.raise_for_status()
            if self.lose_response:
                raise httpx.ReadError("fixture drops response after service commit")
            return saved

    checkpoint = Checkpoint()
    with checkpoint.transaction() as conn:
        conn.execute("""
            CREATE TABLE fanren_outcome_outbox(
                id TEXT, operation TEXT, revision INTEGER, body TEXT, receipt TEXT,
                PRIMARY KEY(id, operation, revision)
            )
        """)

    def restart(lose_response):
        pilot = object.__new__(Pilot)
        pilot.rules = checkpoint
        pilot.client = Transport(lose_response)
        pilot.root = resource.split("/registrations/", 1)[0]
        pilot.policy = {"project_id": native.thread.site.project_id}
        pilot.state = lambda _conn, key: pytest.fail("wrong checkpoint owner") if key != native.registration else None
        return pilot

    before_loss = restart(True)
    before_loss.stage(native.registration, "observe", 1, payload)
    with pytest.raises(httpx.ReadError):
        before_loss.flush(native.registration)
    with checkpoint.transaction() as conn:
        assert conn.execute("SELECT receipt FROM fanren_outcome_outbox").fetchone()["receipt"] is None
    # Resume the original ordinary outbox from a new process. Fresh or edited
    # native comments cannot change an already staged provenance claim.
    report["updated_at"] = "2026-12-02T15:14:00Z"
    clock[0] = "2026-12-02T15:15:00.000000Z"
    [retry] = restart(False).flush(native.registration)
    assert retry["duplicate"] is True
    assert restart(False).flush(native.registration) == []
    [entry] = read_reports(http, resource)
    assert entry["status"] == "not_met" and entry["report_method"] == "delegated"
    assert entry["reporter"] == {"scope": "owner-scope"}
    assert entry["native_reporter"] == deputy and entry["represented"] == {"kind": "agent", "id": native.owner}
    assert entry["verifier"] == {"kind": "agent", "id": native.reviewer}
    assert entry["first_received_at"] == "2026-12-02T15:12:00.000000Z"
    assert entry["occurred_at"] == "2026-12-02T15:08:36.000000Z"
    assert entry["delegation_reference"] == native.thread.reference(delegation["id"])
    assert entry["report_reference"] == native.thread.reference(report["id"])
    assert entry["dot_followup"] == {"actor": {"kind": "member", "id": native.dot},
                                     "reference": native.thread.reference(dot["id"])}
    assert "signature" not in entry


def test_checked_verifier_is_visible_when_native_reporting_evidence_is_absent(isolated_pipeline):
    native, sign, http, resource, _ = isolated_pipeline
    proof = sign(native)
    assert proof["native_reporter"] is None and proof["report_reference"] is None
    http.post(resource + "/outcome/observations", headers=auth("owner"),
              json={**native.body, "report_attestation": proof}).raise_for_status()
    [entry] = read_reports(http, resource)
    assert entry["report_method"] == "unknown"
    assert entry["verifier"] == {"kind": "agent", "id": native.reviewer}
    assert entry["reporter"] == {"scope": "owner-scope"}
    assert [entry[field] for field in ("native_reporter", "report_reference", "represented", "dot_followup")] == [None] * 4
