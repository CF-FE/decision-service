from hashlib import sha256
import importlib.util
import json
from pathlib import Path

from fastapi.testclient import TestClient
import httpx
from pydantic import ValidationError
import pytest

from decision_service.providers import retrieve_evidence

spec = importlib.util.spec_from_file_location(
    "hindsight_private_reader",
    Path(__file__).parents[1] / "deploy" / "hindsight-private-reader.py",
)
reader = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reader)
create_reader = reader.create_reader


P = "/v1/default/banks/fanren-work"
AUTH = {"Authorization": "Bearer private-test-credential"}
TOK = sha256(b"private-test-credential").hexdigest()
SOURCE = "10.207.56.1"
ORIGINAL = "isolated provenance test"
RAW = json.dumps({"id": "signed-doc", "bank_id": "fanren-work", "original_text": ORIGINAL}).encode()


def configured():
    requests = []

    def handle(request):
        requests.append(request)
        assert request.url.host == "127.0.0.1"
        assert request.headers["Authorization"] == "Bearer native-backend-fixture"
        if request.url.path.endswith("/memories/recall"):
            payload = json.loads(request.content)
            assert payload == {"query": "same query", "max_tokens": 4096}
            return httpx.Response(200, json={"results": [{"id": "m1", "document_id": "signed-doc", "text": "fixture"}]})
        assert request.url.path == f"{P}/documents/signed-doc"
        return httpx.Response(200, content=RAW)

    app = create_reader(client_ip=SOURCE, token_digest=TOK, allowed_banks={"fanren-work", "multica-4-dot"},
                        upstream_key="native-backend-fixture", transport=httpx.MockTransport(handle))
    return app, requests


def test_native_read_contract_and_original_bytes():
    app, calls = configured()
    with TestClient(app, client=(SOURCE, 12345)) as client:
        recall = client.post(f"{P}/memories/recall", headers=AUTH,
                             json={"query": "same query", "max_tokens": 4096})
        assert recall.status_code == 200
        assert len(recall.json()["results"]) == 1
        exact = client.get(f"{P}/documents/signed-doc", headers=AUTH)
        assert exact.status_code == 200 and exact.content == RAW
    assert len(calls) == 2


def test_private_link_compression_preserves_recall_bytes():
    raw = json.dumps({"results": [{"text": "same evidence " * 500}]}).encode()
    app = create_reader(client_ip=SOURCE, token_digest=TOK, allowed_banks={"fanren-work"},
                        upstream_key="native-backend-fixture",
                        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=raw)))
    with TestClient(app, client=(SOURCE, 12345)) as client:
        for encoding in ("gzip", "identity"):
            reply = client.post(f"{P}/memories/recall", headers={**AUTH, "Accept-Encoding": encoding},
                                json={"query": "same query", "max_tokens": 4096})
            assert reply.content == raw
            if encoding == "gzip":
                assert reply.headers["content-encoding"] == "gzip"
                assert int(reply.headers["content-length"]) < len(raw)
            else:
                assert "content-encoding" not in reply.headers


def test_rejects_unauthorized_source_bearer_bank_and_mutations():
    app, calls = configured()
    with TestClient(app, client=("10.207.56.3", 12345)) as client:
        assert client.get(f"{P}/documents/signed-doc", headers={**AUTH, "X-Forwarded-For": SOURCE}).status_code == 403
    with TestClient(app, client=(SOURCE, 12345)) as client:
        assert client.get(f"{P}/documents/signed-doc").status_code == 401
        assert client.get("/v1/default/banks/private-project/documents/signed-doc", headers=AUTH).status_code == 403
        assert client.get("/v1/default/banks", headers=AUTH).status_code == 404
        assert client.post(f"{P}/memories", headers=AUTH, json={"items": []}).status_code == 404
        assert client.delete(f"{P}/documents/signed-doc", headers=AUTH).status_code == 405
        assert client.post(f"{P}/memories/recall", headers=AUTH,
                           json={"query": "same query", "max_tokens": 4097}).status_code == 400
        assert client.post(f"{P}/memories/recall", headers=AUTH,
                           json={"query": "same query", "max_tokens": 4096, "bank_id": "override"}).status_code == 400
        assert client.get(f"{P}/documents/signed-doc?target=alternate", headers=AUTH).status_code == 400
    assert calls == []


def test_install_config_rejects_wildcard_or_public_listeners(tmp_path):
    settings = {
        "bind_ip": "10.31.0.2", "source_ip": "10.31.0.1", "port": 18888,
        "token_sha256": TOK, "allowed_banks": ["fanren-work"],
        "upstream_key_file": str(tmp_path / "upstream.key"),
    }
    assert str(reader.ReaderSettings.model_validate(settings).bind_ip) == "10.31.0.2"
    for address in ("0.0.0.0", "127.0.0.1", "8.8.8.8", "::"):
        with pytest.raises(ValidationError):
            reader.ReaderSettings.model_validate({**settings, "bind_ip": address})


def test_installed_service_native_adapters_over_loopback_http():
    from asyncio import run
    import socket
    from threading import Thread
    from time import monotonic, sleep
    from types import SimpleNamespace
    import uvicorn
    from decision_service.hindsight_outcomes import OutcomeInbox

    calls = []
    def native_stub(request):
        calls.append((request.method, request.url.path))
        if request.url.path.endswith("/memories/recall"):
            assert json.loads(request.content)["max_tokens"] == 4096
            return httpx.Response(200, json={"results": [{"id": "m1", "document_id": "signed-doc", "text": "fixture"}]})
        return httpx.Response(200, content=RAW)

    app = create_reader(client_ip="127.0.0.1", token_digest=TOK, allowed_banks={"fanren-work", "multica-4-dot"},
                        upstream_key="native-backend-fixture", transport=httpx.MockTransport(native_stub))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        base_url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        cfg = uvicorn.Config(app, log_level="error", access_log=False, proxy_headers=False)
        server = uvicorn.Server(cfg)
        worker = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        try:
            end = monotonic() + 4
            while not server.started and monotonic() < end and worker.is_alive():
                sleep(.01)
            assert server.started
            banks = ["fanren-work", "multica-4-dot"]
            result = retrieve_evidence({"question": "same query", "recall": "auto"}, banks, {
                "evidence_max_chars": 6000, "hindsight_base_url": base_url, "hindsight_api_mode": "native",
                "hindsight_api_key": "private-test-credential", "timeout_seconds": 45, "max_parallel_banks": 1,
            })
            assert [row["status"] for row in result["banks"]] == ["ok", "ok"]
            assert len(result["evidence"]) == 2

            async def exact():
                settings = SimpleNamespace(hindsight_api_mode="native", timeout_seconds=45)
                async with httpx.AsyncClient(base_url=base_url, headers=AUTH, trust_env=False) as client:
                    return await OutcomeInbox.read_document(SimpleNamespace(settings=settings), client, "fanren-work", "signed-doc")
            assert run(exact()) == ORIGINAL
            assert len(calls) == 3
        finally:
            server.should_exit = True
            worker.join(timeout=5)
            assert not worker.is_alive()
