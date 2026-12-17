import base64
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest

path = Path(__file__).resolve().parents[1] / "deploy/decision-authority/authority.py"
spec = importlib.util.spec_from_file_location("authority", path)
authority = importlib.util.module_from_spec(spec)
spec.loader.exec_module(authority)


def test_authority(tmp_path, monkeypatch):
    # Test key and psql capture stay in the fixture. No database connection.
    binary = shutil.which("openssl")
    if not binary or not subprocess.check_output([binary, "version"]).startswith(b"OpenSSL 3"):
        pytest.skip("put OpenSSL 3 on PATH for authority verification")
    (tmp_path / "openssl").symlink_to(binary)
    psql = tmp_path / "psql"
    psql.write_text('#!/bin/sh\n/bin/cat > "$0.sql"\necho stored\n')
    psql.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    signer = Ed25519PrivateKey.generate()
    p = {k: str(uuid4()) for k in ("workspace", "project", "agent", "issue", "approver")}
    p.update(action="register", purpose="fixture", candidate="a"*64, policy="b"*64, level=3,
             independent=True, max_uses=2, valid_from="2026-01-01T00:00:00Z", valid_until="2027-01-01T00:00:00Z")
    answer = dict(channel="codex", question_id="q-1", reply_id="reply-1",
                  question_revision=1, reply_revision=1, respondent=p["approver"], meaning="explicit_grant",
                  question_sha256=hashlib.sha256("是否授权此范围内两次登记？".encode()).hexdigest(),
                  reply_sha256=hashlib.sha256("可以".encode()).hexdigest())
    base = dict(logical_id="fixture.1", source_id=str(uuid4()), payload=p, confirmation=answer)
    anchor = dict(base, public_key=base64.b64encode(signer.public_key().public_bytes_raw()).decode())
    registry = tmp_path / "issuers.json"
    registry.write_text("[]")
    doc = dict(base, state="active", revision=1)

    def signed(body):
        msg = b"decision-service/grant/v1\n" + json.dumps(body, separators=(",", ":"), sort_keys=True).encode()
        return dict(body, signature=base64.b64encode(signer.sign(msg)).decode())

    def run(data):
        return authority.apply(json.dumps(data).encode(), registry)

    with pytest.raises(ValueError):
        run(signed(doc))
    registry.write_text(json.dumps([anchor]))
    for key, value in dict(logical_id="other", source_id=str(uuid4()), payload=dict(p, project=str(uuid4())),
                           state="yes", revision=True, approval="spoof").items():
        with pytest.raises(ValueError):
            run(signed(doc | {key: value}))
    for change in (dict(state="revoked"), dict(revision=2)):
        with pytest.raises(subprocess.CalledProcessError):
            run(signed(doc) | change)
    for change in (dict(meaning="ambiguous"), dict(respondent=str(uuid4())), dict(channel="dot"),
                   dict(reply_revision=2), dict(question_id="q-2"), dict(reply_sha256="f"*64)):
        with pytest.raises(ValueError):
            run(signed(doc | dict(confirmation=answer | change)))
    with pytest.raises(ValueError):
        run(signed({k: v for k, v in doc.items() if k != "confirmation"}))
    capture = tmp_path / "psql.sql"
    assert not capture.exists()
    for rev, state in enumerate(("active", "paused", "active", "revoked"), 1):
        original = signed(dict(doc, revision=rev, state=state))
        assert run(original) == "stored"
        assert hashlib.sha256(authority.message(original)).hexdigest() in capture.read_text()
