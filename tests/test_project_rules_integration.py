"""Exercise the CLI and durable source queue against the real HTTP application."""

from contextlib import contextmanager
from copy import deepcopy
import json
import os
import socket
import subprocess
import sys
import threading
import time

import httpx
import uvicorn

from decision_service.app import create_app
from decision_service.project_rules import ProjectRules
from decision_service.settings import Settings
from test_project_rules import input_snapshot, observed, project_config, rule_repo
from test_service import program_event, workflow
from test_v2_ledger import PROJECT_ID, example


AUTH = {"Authorization": "Bearer test-source"}


@contextmanager
def service(tmp_path, decide, project_id="p"):
    settings = Settings(
        db_path=tmp_path / "service.sqlite3",
        callers={
            "test-source": {"caller_scope": "cover-producer", "project_ids": [project_id], "bank_ids": [],
                            "v2_grants": {project_id: ["register", "read"]}},
            "test-reviewer": {"caller_scope": "cover-review", "project_ids": [project_id], "bank_ids": [],
                              "v2_grants": {project_id: ["read"]}},
            "test-replacement": {"caller_scope": "replacement", "project_ids": [project_id], "bank_ids": [],
                                 "v2_grants": {project_id: ["register", "read"]}},
        },
    )
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(create_app(settings, decide=decide), log_level="error", lifespan="off"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            until = time.monotonic() + 5
            while not server.started and thread.is_alive() and time.monotonic() < until:
                time.sleep(0.01)
            assert server.started
            yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(5)
            assert not thread.is_alive()


class DropDeliveredReply(httpx.BaseTransport):
    def __init__(self, path):
        self.transport = httpx.HTTPTransport()
        self.path = path
        self.dropped = False

    def handle_request(self, request):
        response = self.transport.handle_request(request)
        if request.method == "POST" and request.url.path == self.path and not self.dropped:
            assert response.status_code == 200, response.read()
            response.read()
            response.close()
            self.dropped = True
            raise httpx.ReadError("lost reply after service commit", request=request)
        return response

    def close(self):
        self.transport.close()


def test_cli_sync_model_native_feedback_and_late_quality(tmp_path):
    repo = rule_repo(tmp_path)
    config = project_config(repo)
    origin = example()["origin"]
    config["bindings"][0].update(workspace_id=origin["workspace_id"], project_id=PROJECT_ID,
                                 multica_instance_id=origin["instance_id"])
    checkpoint = tmp_path / "checkpoint.sqlite"
    config_path = tmp_path / "bindings.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    action = [0]

    def decide(body, evidence, settings):
        action[0] += 1
        assert [candidate["candidate_id"] for candidate in body["choices"]] == ["revise", "recompose"]
        return {
            "status": "ok", "answer": {"type": "choice", "choice": "revise", "probabilities": []},
            "model": {"provider": "fixture", "model_type": "decision", "requested_model": "fixture",
                      "model": None, "reasoning_effort": None, "configuration_status": "unconfirmed",
                      "effort_status": "not_applicable"},
        }

    request = input_snapshot(
        workspace_id=origin["workspace_id"], project_id=PROJECT_ID, task_id=origin["issue_id"], origin=origin,
        facts={"display_px": 160, "sample_px": 160, "sample_version": "r1", "recognizable": False},
        choices=[*input_snapshot()["choices"],
                 {"candidate_id": "recompose", "description": "Recompose", "parameters": {}}],
        retest_links=[{"audit_id": "audit-old", "triggered": True,
                       "evidence_refs": ["multica:comment:initial-condition"]}],
    )
    args = [sys.executable, "-m", "decision_service.project_rules", "--config", str(config_path),
            "--checkpoint", str(checkpoint)]
    env = {key: val for key, val in os.environ.items() if not key.startswith("DECISION_PROJECT_")}
    registered = subprocess.run(
        [*args, "register"], input=json.dumps(request), text=True, capture_output=True, env=env, check=True,
    )
    staged = json.loads(registered.stdout)
    key = staged["registration_id"]
    project_path = f"/v2/projects/{PROJECT_ID}/registrations/{key}"
    with service(tmp_path, decide, PROJECT_ID) as base_url:
        source = ProjectRules(config, checkpoint)
        dropped_model = DropDeliveredReply("/v1/decisions/evaluate")
        with httpx.Client(base_url=base_url, headers=AUTH, transport=dropped_model) as lossy:
            assert source.flush(lossy)["pending"][0]["last_error"] == "ReadError"
            assert dropped_model.dropped
        with httpx.Client(base_url=base_url, headers={"Authorization": "Bearer test-replacement"}) as different:
            blocked = source.flush(different)
            assert blocked["pending"]
            assert blocked["errors"][0]["error"] == "service returned HTTP 404 (not_found)"
            assert action[0] == 1
        env.update(DECISION_PROJECT_SERVICE_URL=base_url, DECISION_PROJECT_TOKEN="test-source")
        flushed = subprocess.run([*args, "flush"], text=True, capture_output=True, env=env, check=True)
        assert json.loads(flushed.stdout)["pending"] == []
        assert action[0] == 1

        resumed = ProjectRules(config, checkpoint)
        frozen = resumed.inspect(key)
        assert frozen["recommended_candidate_id"] == "revise"
        assert frozen["frozen"]["origin"] == request["origin"]
        first = observed("result", task_id=origin["issue_id"])
        resumed.record(key, first)
        dropped_feedback = DropDeliveredReply("/v1/decision-feedback")
        with httpx.Client(base_url=base_url, headers=AUTH, transport=dropped_feedback) as lossy:
            assert resumed.flush(lossy)["pending"]
            assert dropped_feedback.dropped
        with httpx.Client(base_url=base_url, headers=AUTH) as client:
            assert resumed.flush(client)["pending"] == []
            first_read = client.get(f"/v1/decisions/{frozen['decision_id']}").json()["feedback"]
            assert [event["kind"] for event in first_read] == ["result"]
            resumed.record(key, observed("application", task_id=origin["issue_id"]))
            resumed.record(key, observed("node", task_id=origin["issue_id"]))
            late = {**first, "revision": 2, "outcome": "met", "quality_status": "passed",
                    "observed_at": "2026-12-02T11:00:00+08:00"}
            resumed.record(key, late)
            assert resumed.flush(client)["pending"] == []
            feedback = client.get(f"/v1/decisions/{frozen['decision_id']}").json()["feedback"]
            result_versions = sorted((event["revision"], event["event_id"]) for event in feedback
                                     if event["kind"] == "result")
            assert result_versions == [(1, first_read[0]["event_id"]), (2, first_read[0]["event_id"])]
            assert len(feedback) == 3
            projection = client.get(project_path, headers={"Authorization": "Bearer test-reviewer"}).json()
            assert projection["result"]["outcome"] == "met"
            assert projection["origin"] == request["origin"]
            assert projection["retest_links"] == request["retest_links"]
            assert {item["kind"]: item["revision"] for item in projection["accepted_feedback"]} == {
                "application": 1, "result": 2,
            }
            assert projection["outstanding_events"] == []


def test_offline_local_and_pre_cutover_requests_follow_frozen_route(tmp_path):
    repo = rule_repo(tmp_path)
    config = project_config(repo)
    checkpoint = tmp_path / "checkpoint.sqlite"
    first = ProjectRules(config, checkpoint)
    old = input_snapshot(observed_at="2026-11-30T10:00:00+08:00")
    legacy = first.register(old)
    assert legacy["route"] == "legacy"
    missing = first.register(input_snapshot(question_key="missing"))
    direct = first.register(input_snapshot(
        question_key="after", prior_registration_id=missing["registration_id"],
        facts={"display_px": 160, "sample_px": 160, "sample_version": "r1", "recognizable": False},
    ))
    first.record(direct["registration_id"], observed("application"))
    rolled_back = deepcopy(config)
    rolled_back["bindings"][0]["disabled_at"] = "2026-12-01T10:35:00+08:00"
    resumed = ProjectRules(rolled_back, checkpoint)
    assert resumed.register(old)["route"] == "legacy"
    assert resumed.register(input_snapshot(question_key="missing")) == missing
    assert resumed.register(input_snapshot(question_key="post-rollback", unit_id="new",
                                           observed_at="2026-12-01T11:30:00+08:00"))["route"] == "legacy"

    def no_model(*args):
        raise AssertionError("local paths must not evaluate a model")

    with service(tmp_path, no_model) as base_url:
        dropped_registration = DropDeliveredReply("/v2/projects/p/registrations")
        with httpx.Client(base_url=base_url, headers=AUTH, transport=dropped_registration) as lossy:
            assert resumed.flush(lossy)["pending"]
            assert dropped_registration.dropped
        with httpx.Client(base_url=base_url, headers=AUTH) as client:
            old_request = workflow(choices=workflow()["choices"][:1])
            old_request["subject_ref"].update(unit_id="cover-r1", unit_id_source="native")
            reply = client.post("/v1/decisions/evaluate", json=old_request)
            assert reply.status_code == 200, reply.text
            old_decision = reply.json()
            event = program_event(old_decision, "result")
            resumed.record_legacy(legacy["checkpoint_key"], event)
            assert resumed.flush(client)["pending"] == []
            assert resumed.flush(client)["pending"] == []
            rows = client.get("/v2/projects/p/registrations").json()["items"]
            assert {row["decision"]["path"] for row in rows} == {"needs_evidence", "rule"}
            assert {row["registration_id"] for row in rows} == {missing["registration_id"], direct["registration_id"]}
            missing_row = next(row for row in rows if row["decision"]["path"] == "needs_evidence")
            assert missing_row["rule"]["repository"] == "rules-repo"
            assert missing_row["revision"] == 1
            direct_row = next(row for row in rows if row["decision"]["path"] == "rule")
            assert direct_row["application"]["effective_candidate_id"] == "revise"
            assert direct_row["decision"]["decision_id"] is None
            feedback = client.get(f"/v1/decisions/{old_decision['decision_id']}").json()["feedback"]
            assert [row["event_id"] for row in feedback] == [event["event_id"]]
