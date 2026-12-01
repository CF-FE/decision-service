"""Verify the online project CLI retries only transport failures of frozen feedback."""
import json

import httpx
import pytest

from decision_service import project_rules
from decision_service.project_rules import ProjectRules
from test_project_rules import input_snapshot, observed, project_config, rule_repo
from test_project_rules_integration import AUTH, service


class FaultTransport(httpx.BaseTransport):
    def __init__(self, timeline, result_failure, *, expire=False):
        self.delegate = httpx.HTTPTransport()
        self.timeline = timeline
        self.result_failure = result_failure
        self.expire = expire
        self.failed_read = False

    def handle_request(self, request):
        path = request.url.path
        if request.method == "POST" and path == "/v1/decision-feedback":
            event = json.loads(request.content)
            self.timeline.append(("post", event["kind"], event["event_id"], event["revision"]))
            if self.result_failure == "terminal":
                if event["kind"] == "result":
                    raise httpx.ReadTimeout("fixture timeout", request=request)
                return httpx.Response(403, json={"error": {"code": "forbidden_scope"}})
            if self.result_failure == "precommit" and event["kind"] == "result" and not self.failed_read:
                self.failed_read = True
                raise httpx.WriteError("fixture disconnected before sending the event", request=request)
            response = self.delegate.handle_request(request)
            if self.result_failure == "transport" and event["kind"] == "result":
                assert response.status_code == 200
                response.close()
                raise httpx.ReadError("fixture lost a reply after commit", request=request)
            return response
        if path.startswith("/v1/decisions/") and request.method == "GET":
            if ("sleep", 5) in self.timeline and not self.failed_read:
                self.failed_read = True
                self.timeline.append(("failed-read",))
                if self.expire:
                    self.timeline.append(("advance-clock", 20))
                raise httpx.ConnectError("fixture unavailable ledger", request=request)
            self.timeline.append(("read",))
        if path == "/v1/decisions/evaluate" and request.method == "POST":
            pytest.fail("feedback retry must not evaluate another decision")
        return self.delegate.handle_request(request)

    def close(self):
        self.delegate.close()


@pytest.mark.parametrize("failure,expire,expected_delays", [
    ("transport", False, [5, 10]),
    ("terminal", False, []),
    ("transport", True, [5]),
    ("precommit", False, [5]),
])
def test_cli_feedback_retries_after_other_events_and_obeys_elapsed_budget(
        tmp_path, monkeypatch, capsys, failure, expire, expected_delays):
    config = project_config(rule_repo(tmp_path))
    checkpoint = tmp_path / "checkpoint.sqlite"
    bindings = tmp_path / "bindings.json"
    bindings.write_text(json.dumps(config), encoding="utf-8")
    source = ProjectRules(config, checkpoint)
    request = input_snapshot(
        facts={"display_px": 160, "sample_px": 160, "sample_version": "r1", "recognizable": False},
        choices=[*input_snapshot()["choices"],
                 {"candidate_id": "recompose", "description": "Recompose", "parameters": {}}],
    )
    registration_id = source.register(request)["registration_id"]
    calls = []

    def decide(body, evidence, settings):
        calls.append(body["request_id"])
        return {"status": "ok", "answer": {"type": "choice", "choice": "revise", "probabilities": []},
                "model": {"status": "fixture"}}

    with service(tmp_path, decide) as url:
        real_client = httpx.Client
        with real_client(base_url=url, headers=AUTH) as client:
            assert source.flush(client)["pending"] == []
        source.record(registration_id, observed("result"))
        source.record(registration_id, observed("application"))
        timeline = []
        fault = FaultTransport(timeline, failure, expire=expire)
        monkeypatch.setattr(project_rules.httpx, "Client", lambda **kwargs: real_client(transport=fault, **kwargs))
        monkeypatch.setattr(project_rules, "sleep", lambda seconds: timeline.append(("sleep", seconds)), raising=False)
        monkeypatch.setattr(project_rules, "monotonic", lambda: sum(
            row[1] for row in timeline if row[0] in {"sleep", "advance-clock"}), raising=False)
        monkeypatch.setenv("DECISION_PROJECT_SERVICE_URL", url)
        monkeypatch.setenv("DECISION_PROJECT_TOKEN", "test-source")

        code = project_rules.cli(["--config", str(bindings), "--checkpoint", str(checkpoint), "flush"])
        output = json.loads(capsys.readouterr().out)
        assert [row[1] for row in timeline if row[0] == "sleep"] == expected_delays
        posts = [row for row in timeline if row[0] == "post"]
        assert [row[1] for row in posts[:2]] == ["result", "application"]
        if expected_delays:
            assert timeline.index(("sleep", 5)) > timeline.index(posts[1])
        if failure == "precommit":
            assert len(posts) == 3 and posts[2] == posts[0]
            assert ("read",) in timeline[timeline.index(("sleep", 5)) + 1:-1]
        else:
            assert len(posts) == 2
        assert len(calls) == 1
        if failure in {"transport", "precommit"} and not expire:
            assert code == 0 and output["pending"] == [] and output["errors"] == []
        else:
            assert code == 2 and output["pending"]
