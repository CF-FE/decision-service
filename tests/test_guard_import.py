import json
from uuid import uuid4

import pytest

from decision_service.guard_import import SOURCE, ingest
from test_service import request
import test_v2_ledger as ledger


def test_reference(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger, "PROJECT_ID", SOURCE["project_id"])
    app = ledger.app_for(tmp_path)
    db = tmp_path / "ledger.sqlite"
    path = "/v2/projects/{project_id}/guard-references/{decision_id}".format(**SOURCE)
    data = dict(SOURCE, sequence=5, revision=2, source_sha256="a"*64, state="blocked",
                observed_at="2026-12-17T01:00:00Z", executions=[])

    def send(**changes):
        return ingest(db, json.dumps(data | changes).encode())

    def read(token="review"):
        return request(app, "GET", path, ledger.auth(token))

    assert read().status_code == 404
    assert send() == "stored"
    assert send(observed_at="2026-12-17T01:00:00.000000+00:00") == "unchanged"
    for token in ("foreign", "old"):
        assert read(token).status_code == 403
    assert read("invalid").status_code == 401
    assert read("audit").headers["cache-control"] == "no-store"
    data.update(observed_at="2026-12-17T01:01:00Z")
    for change in (dict(scope="grant_" + uuid4().hex), dict(sequence=4), dict(source_sha256=None), dict(revision=None),
                   dict(revision=1), dict(source_sha256="b"*64), dict(state="approved"),
                   dict(sequence=6, observed_at="2026-12-17T00:59:59Z"), dict(comment="text"),
                   *(dict([(k, str(uuid4()))]) for k in SOURCE)):
        with pytest.raises(ValueError):
            send(**change)
    assert send(revision=None, source_sha256=None) == "stored"
    data.update(observed_at="2026-12-17T01:02:00Z", sequence=6)
    with pytest.raises(ValueError):
        send(revision=1)
    event = dict(execution_id=str(uuid4()), status="registered", registered_at="2026-12-17T01:01:00Z")
    for events in ([event, event], [dict(event, status="issued")], [dict(event, decision_id="unrelated")]):
        with pytest.raises(ValueError):
            send(executions=events)
    data.update(executions=[event])
    assert send() == "stored"
    assert send() == "unchanged"
    data.update(observed_at="2026-12-17T01:03:00Z")
    for events in ([], [dict(event, execution_id=str(uuid4()))]):
        with pytest.raises(ValueError):
            send(executions=events)
    assert send(state="unknown") == "stored"
    body = read().json()
    assert body["grants_execution"] is False
    assert body["reference"]["executions"][0]["execution_id"] == event["execution_id"]
    from fastapi.testclient import TestClient
    from test_mcp import call

    with TestClient(app, base_url="http://127.0.0.1") as client:
        args = {"project_id": SOURCE["project_id"], "source_id": SOURCE["decision_id"]}
        lookup = "get_v2_guard_reference"
        result, failed = call(client, lookup, args, auth=ledger.auth("review"))
        assert not failed and result["grants_execution"] is False
        assert result["reference"]["observed_at"] == body["reference"]["observed_at"]
        assert "source_sha256" not in result["reference"]
        for actor, data in [("foreign", args), ("old", args), ("review", dict(args, source_id=str(uuid4())))]:
            assert call(client, lookup, data, auth=ledger.auth(actor))[1]
