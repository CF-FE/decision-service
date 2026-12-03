from concurrent.futures import ThreadPoolExecutor
import sqlite3
from types import SimpleNamespace

from fastapi.testclient import TestClient
from fastmcp.server.auth.providers.github import GitHubProvider

from decision_service import v2_decision_outcomes, v2_ledger
from decision_service.app import create_app
from decision_service.settings import Settings

from test_mcp import call, oauth_settings, rpc
from test_v2_audit import open_data
from test_v2_ledger import PROJECT_ID, auth, example
from test_v2_outcome_observations import APPLIED, EXECUTED, FROZEN, REGISTERED, VERIFIED, observation
from test_workspace_audit import FUTURE, WORKSPACE, directory


def _setup(tmp_path, monkeypatch, *, write_mode="assigned"):
    async def verify_token(_, token):
        if token in ("cloud-oauth", "local-oauth"):
            return SimpleNamespace(claims={"login": "fixture"}, scopes=["read:user"])
        return None

    monkeypatch.setattr(GitHubProvider, "verify_token", verify_token)
    catalog = tmp_path / "trusted-directory.json"
    directory(catalog, {PROJECT_ID: "Pilot", FUTURE: "Different project"})
    configuration = oauth_settings(tmp_path).model_dump()
    dot = {"caller_scope": "source", "project_ids": [], "bank_ids": []}
    configuration["callers"] = {
        "same-scope-program": dot,
        "producer": {"caller_scope": "producer", "project_ids": [PROJECT_ID], "bank_ids": [],
                     "v2_grants": {PROJECT_ID: ["register"]}},
        "reviewer": {"caller_scope": "reviewer", "project_ids": [PROJECT_ID], "bank_ids": [],
                     "v2_grants": {PROJECT_ID: ["review", "read"]}},
    }
    configuration["workspace_audit"] = {
        "workspace_id": WORKSPACE, "default_scope": "source", "oauth_principal": "github:fixture",
        "directory_path": catalog,
    }
    configuration["managed_poll"] = {"write_mode": write_mode}
    settings = Settings.model_validate(configuration)
    return settings, catalog


def _client(settings):
    return TestClient(create_app(settings), base_url="https://gateway.test")


def _poll(client, mode, *, token="cloud-oauth", error=None, **arguments):
    result, failed = call(client, "run_v2_poll", {"mode": mode, **arguments}, auth=auth(token))
    assert failed == (error is not None), result
    if error is not None:
        assert result["error"]["code"] == error, result
    return result


def _registration(client, payload):
    client.post(f"/v2/projects/{PROJECT_ID}/registrations", json=payload,
                headers=auth("producer")).raise_for_status()


def _opinion(client, registration, revision=1):
    payload = {**open_data(registration, opinion="approve"), "seen_revision": revision}
    audit = client.post(f"/v2/projects/{PROJECT_ID}/audits", json=payload,
                        headers=auth("reviewer")).raise_for_status().json()
    return {"audit_id": audit["audit_id"], "opinion_id": audit["opinions"][-1]["opinion_id"],
            "registration_revision": revision}


def test_feedback_preview_unions_overdue_verification_and_receipts_without_duplicate_rows(tmp_path, monkeypatch):
    settings, _ = _setup(tmp_path, monkeypatch, write_mode="disabled")
    config = settings.model_dump()
    config["decision_outcome_pilot"] = {
        "project_id": PROJECT_ID, "scene_id": "cover.internal_review", "caller_scope": "producer",
        "active_after": "2026-12-01T00:00:00Z",
    }
    settings = Settings.model_validate(config)
    clock = [FROZEN]
    monkeypatch.setattr(v2_ledger, "now", lambda: clock[0])
    monkeypatch.setattr(v2_decision_outcomes, "now", lambda: clock[0])
    root = f"/v2/projects/{PROJECT_ID}/registrations"
    records = {}
    names = ("both", "due-only", "receipt-only", "no-target", "not-executed", "future-action",
             "future-check", "before-target", "met", "not-met", "undetermined", "conflict")
    with _client(settings) as client:
        for name in names:
            record = example(
                registration_id=name, registered_at=REGISTERED,
                subject_ref={**example()["subject_ref"], "unit_id": name},
                missing_evidence=[],
                candidates=[{"candidate_id": "adopt", "description": "内部采用", "eligible": True, "reason": None}],
                decision={"path": "rule", "selected_candidate_id": "adopt", "decision_id": None, "request_id": None},
            )
            records[name] = record
            _registration(client, record)
            if name not in ("receipt-only", "no-target"):
                client.post(f"{root}/{name}/outcome/target", json={"registration_revision": 1},
                            headers=auth("producer")).raise_for_status()

        clock[0] = "2026-12-01T01:30:00.000000Z"
        for name, record in records.items():
            app_id, result_id = (event["event_id"] for event in record["expected_events"])
            artifact = record["artifact_version"]
            adopted_at = REGISTERED if name == "before-target" else APPLIED
            executed_at = "2026-12-01T01:45:00Z" if name == "future-action" else EXECUTED
            node = {**record["node"], "recheck_at": clock[0], "reached_at": None}
            if name == "due-only":
                node.update(recheck_at=None, reached_at=VERIFIED, evidence_refs=["native://node"])
            if name == "future-check":
                node.update(recheck_at="2026-12-01T01:31:00Z")
            applied = dict(
                record, revision=2, node=node, evidence_ready_at=adopted_at,
                assignee="current-cover-owner" if name == "due-only" else record["assignee"],
                application={"event_id": app_id, "revision": 1, "observed_at": adopted_at, "artifact_version": artifact,
                             "selection": "recommended", "effective_candidate_id": "adopt",
                             "evidence_refs": ["native://application"]},
                first_effective_action=None if name == "not-executed" else {
                    "occurred_at": executed_at, "evidence_refs": ["native://execution"],
                },
                result=None if name in ("both", "receipt-only") else {
                    "event_id": result_id, "revision": 1, "observed_at": VERIFIED, "artifact_version": artifact,
                    "goal_id": record["goal"]["goal_id"], "outcome": "pending", "evidence_refs": ["native://result"],
                },
            )
            _registration(client, applied)
            if name in ("met", "not-met", "undetermined", "conflict"):
                verdict = "met" if name == "conflict" else name.replace("-", "_")
                evidence = observation(applied, applied, verdict=verdict)
                evidence["verification"]["event_id"] = f"independent-{name}"
                endpoint = f"{root}/{name}/outcome/observations"
                client.post(endpoint, json=evidence, headers=auth("producer")).raise_for_status()
                if name == "conflict":
                    other = observation(applied, applied, revision=2, verdict="not_met")
                    client.post(endpoint, json=other, headers=auth("producer")).raise_for_status()

        cursor = None
        pages = []
        for expected in ("both", "due-only", "receipt-only"):
            args = {"cursor": cursor} if cursor else {}
            page = _poll(client, "preview", view="feedback", project_id=PROJECT_ID, limit=1, **args)
            [item] = page["items"]
            assert item["registration_id"] == expected
            pages.append(item)
            cursor = page["next_cursor"]
        assert cursor is None
        both, due_only, receipt_only = pages
        assert [event["kind"] for event in both["outstanding_events"]] == ["result"]
        assert due_only["outstanding_events"] == []
        assert "due_outcome" not in receipt_only and receipt_only["outstanding_events"]
        assert due_only["due_outcome"] == {
            "status": "pending", "registration_revision": 1, "frozen_at": FROZEN,
            "artifact_version": records["due-only"]["artifact_version"], "assignee": "current-cover-owner",
            "frozen_assignee": records["due-only"]["assignee"],
            "node_id": records["due-only"]["node"]["node_id"], "recheck_at": None,
            "reached_at": v2_ledger.timestamp(VERIFIED), "evidence_refs": records["due-only"]["evidence_refs"],
            "first_effective_action": {"occurred_at": v2_ledger.timestamp(EXECUTED),
                                       "evidence_refs": ["native://execution"]},
        }
        assert due_only["origin"] == records["due-only"]["origin"] and due_only["revision"] == 2
        arguments = {"project_id": PROJECT_ID, "feedback_missing": True}
        for flag, expected in (({}, ["both", "receipt-only"]), ({"include_due_outcome": True},
                                                              ["both", "due-only", "receipt-only"])):
            mcp, failed = call(client, "list_v2_registrations", {**arguments, **flag}, auth=auth("cloud-oauth"))
            assert not failed and [item["registration_id"] for item in mcp["items"]] == expected
            assert all(("due_outcome" in item) == (bool(flag) and item["registration_id"] != "receipt-only")
                       for item in mcp["items"])
        _, forbidden = call(client, "list_v2_registrations", {**arguments, "include_due_outcome": True},
                            auth=auth("same-scope-program"))
        assert forbidden
        _poll(client, "preview", view="feedback", project_id="outside", error="forbidden_scope")
        with sqlite3.connect(settings.db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM v2_managed_polls").fetchone() == (0,)
            assert conn.execute("SELECT COUNT(*) FROM v2_poll_runs").fetchone() == (0,)


def test_managed_poll_auto_paginates_same_audit_and_preserves_historical_opinions(tmp_path, monkeypatch):
    settings, _ = _setup(tmp_path, monkeypatch)
    with _client(settings) as client:
        record = example()
        _registration(client, record)
        original = [_opinion(client, record) for _ in range(3)]
        _registration(client, {**record, "revision": 2})
        additional = _opinion(client, record, revision=2)
        page = _poll(client, "preview", view="projects", limit=1)
        page2 = _poll(client, "preview", view="projects", limit=1, cursor=page["next_cursor"])
        assert {page["items"][0]["project_id"], page2["items"][0]["project_id"]} == {PROJECT_ID, FUTURE}
        pending = _poll(client, "preview", view="audits", project_id=PROJECT_ID, limit=1)
        assert pending["items"][0]["audit_id"] == original[0]["audit_id"] and pending["next_cursor"]
        feedback = _poll(client, "preview", view="feedback", project_id=PROJECT_ID)
        assert feedback["view"] == "feedback"
        assert feedback["coverage"]["multica"]["original_evidence"] == "not_checked"

        first = _poll(client, "prepare", project_id=PROJECT_ID, limit=2, idempotency_key="work.1")
        assert first["targets"] == original[:2]
        second = _poll(client, "prepare", project_id=PROJECT_ID, limit=2, cursor=first["next_cursor"])
        assert second["targets"] == [original[2], additional] and second["next_cursor"] is None
        assert _poll(client, "status", poll_id=first["poll_id"])["status"] == "prepared"
        assert _poll(client, "prepare", project_id=PROJECT_ID, limit=2, idempotency_key="work.1") == first
        _poll(client, "prepare", project_id=PROJECT_ID, limit=1, idempotency_key="work.1", error="input_conflict")
        for ticket in (first, second):
            completed = _poll(client, "execute", poll_id=ticket["poll_id"])
            assert completed["counts"] == {"targeted": 2, "confirmed": 2, "newly_claimed": 2,
                                           "already_claimed": 0, "unconfirmed": 0}
            assert completed["coverage"]["decision_service"]["complete_poll_report"] is False
            assert _poll(client, "status", poll_id=ticket["poll_id"], token="local-oauth") == completed
            assert _poll(client, "execute", poll_id=ticket["poll_id"]) == completed
        again = _poll(client, "prepare", project_id=PROJECT_ID)
        assert again["targets"] == []

    with _client(settings) as client:
        assert _poll(client, "status", poll_id=first["poll_id"])["status"] == "complete"
        assert _poll(client, "execute", poll_id=again["poll_id"])["counts"]["targeted"] == 0
        with sqlite3.connect(settings.db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM v2_poll_runs").fetchone() == (0,)


def test_managed_poll_scope_and_separate_tickets_contend_on_exact_original_opinion(tmp_path, monkeypatch):
    settings, catalog = _setup(tmp_path, monkeypatch)
    with _client(settings) as client:
        oauth_tools = rpc(client, "tools/list", auth=auth("cloud-oauth")).json()["result"]["tools"]
        program_tools = rpc(client, "tools/list", auth=auth("same-scope-program")).json()["result"]["tools"]
        assert "run_v2_poll" in {tool["name"] for tool in oauth_tools}
        assert "run_v2_poll" not in {tool["name"] for tool in program_tools}
        _poll(client, "preview", view="projects", token="same-scope-program", error="forbidden_scope")
        _poll(client, "preview", view="audits", project_id="outside", error="forbidden_scope")
        record = example()
        _registration(client, record)
        target = _opinion(client, record)
        work = _poll(client, "prepare", project_id=PROJECT_ID, targets=[target])
        rest = _poll(client, "prepare", project_id=PROJECT_ID, targets=[target])
        other = _opinion(client, record)
        _poll(client, "prepare", project_id=PROJECT_ID, targets=[{**target, "registration_revision": 2}],
              error="revision_conflict")
        _poll(client, "prepare", project_id=FUTURE, targets=[target], error="not_found")
        with ThreadPoolExecutor(max_workers=2) as executor:
            tickets = [work, rest]
            receipts = list(executor.map(lambda ticket: _poll(client, "execute", poll_id=ticket["poll_id"]), tickets))
        assert sorted(receipt["counts"]["newly_claimed"] for receipt in receipts) == [0, 1]
        assert receipts[0]["results"][0]["event"] == receipts[1]["results"][0]["event"]
        audit, failed = call(client, "get_v2_audit", {"project_id": PROJECT_ID, "audit_id": target["audit_id"]},
                             auth=auth("cloud-oauth"))
        assert not failed
        claims = [event for event in audit["events"] if event["action"] == "claim"]
        assert [event["data"]["opinion_id"] for event in claims] == [target["opinion_id"]]
        assert audit["opinions"][-1]["opinion_id"] == other["opinion_id"]
        assert audit["opinions"][-1]["claimed_at"] is None
        orphan = _poll(client, "prepare", project_id=PROJECT_ID, targets=[other])
        directory(catalog, {FUTURE: "Only authorized project"})
        _poll(client, "execute", poll_id=orphan["poll_id"], error="forbidden_scope")
        _poll(client, "status", poll_id=work["poll_id"], error="forbidden_scope")
        directory(catalog, {}, age=86400)
        assert _poll(client, "preview", view="projects")["workspace_directory"]["status"] == "unavailable"


def test_disconnect_after_atomic_execute_does_not_leave_partial_claims(tmp_path, monkeypatch):
    settings, _ = _setup(tmp_path, monkeypatch)
    with _client(settings) as client:
        record = example()
        _registration(client, record)
        targets = [_opinion(client, record) for _ in range(2)]
        ticket = _poll(client, "prepare", project_id=PROJECT_ID, targets=targets)
        with sqlite3.connect(settings.db_path) as conn:
            conn.execute("""CREATE TRIGGER prevent_managed_completion BEFORE UPDATE ON v2_managed_polls
                            BEGIN SELECT RAISE(ABORT, 'test rollback'); END""")
        _poll(client, "execute", poll_id=ticket["poll_id"], error="unavailable")
        assert _poll(client, "status", poll_id=ticket["poll_id"]) == ticket
        audit, failed = call(client, "get_v2_audit", {"project_id": PROJECT_ID, "audit_id": targets[0]["audit_id"]},
                             auth=auth("cloud-oauth"))
        assert not failed and all(opinion["claimed_at"] is None for opinion in audit["opinions"])
        with sqlite3.connect(settings.db_path) as conn:
            conn.execute("DROP TRIGGER prevent_managed_completion")
        assert _poll(client, "execute", poll_id=ticket["poll_id"])["counts"]["newly_claimed"] == 2


def test_default_deny_pilot_exact_scope_and_rollback_retains_status(tmp_path, monkeypatch):
    settings, _ = _setup(tmp_path, monkeypatch, write_mode="disabled")
    with _client(settings) as client:
        record = example()
        _registration(client, record)
        allowed, additional = [_opinion(client, record) for _ in range(2)]
        pilot_ticket = _poll(client, "prepare", project_id=PROJECT_ID, targets=[allowed])
        mixed_ticket = _poll(client, "prepare", project_id=PROJECT_ID, targets=[allowed, additional])
        _poll(client, "execute", poll_id=pilot_ticket["poll_id"], error="forbidden_scope")
        assert _poll(client, "status", poll_id=pilot_ticket["poll_id"]) == pilot_ticket
    config = settings.model_dump()
    config["managed_poll"] = {"write_mode": "pilot", "project_id": PROJECT_ID, "targets": [allowed]}
    with _client(Settings.model_validate(config)) as client:
        _poll(client, "execute", poll_id=mixed_ticket["poll_id"], error="forbidden_scope")
        assert _poll(client, "status", poll_id=mixed_ticket["poll_id"]) == mixed_ticket
        result = _poll(client, "execute", poll_id=pilot_ticket["poll_id"])
        assert result["counts"]["newly_claimed"] == 1
        pending = _poll(client, "prepare", project_id=PROJECT_ID)
        assert pending["targets"] == [additional]
        _poll(client, "execute", poll_id=pending["poll_id"], error="forbidden_scope")
    with _client(settings) as client:
        assert _poll(client, "status", poll_id=pilot_ticket["poll_id"]) == result
        _poll(client, "execute", poll_id=pilot_ticket["poll_id"], error="forbidden_scope")
