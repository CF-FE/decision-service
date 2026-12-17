"""Private decision authority importer. No signing keys, network listeners or caller overrides."""
import base64
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from uuid import UUID

ISSUERS = Path("/etc/decision-authority/issuers.json")
DOMAIN = b"decision-service/grant/v1\n"
FIELDS = set("workspace project issue agent action purpose candidate policy level independent "
             "max_uses valid_from valid_until approver".split())


def check(ok):
    if not ok:
        raise ValueError("invalid grant")


def unique(pairs):
    result = dict(pairs)
    check(len(result) == len(pairs))
    return result


def message(doc):
    body = {k: v for k, v in doc.items() if k != "signature"}
    return DOMAIN + json.dumps(body, sort_keys=True, separators=(",", ":")).encode()


def verify(raw, registry):
    check(len(raw) <= 16384)
    doc = json.loads(raw, object_pairs_hook=unique)
    check(type(doc) is dict and set(doc) == {"logical_id", "source_id", "revision", "state", "payload",
                                             "confirmation", "signature"})
    key = doc["logical_id"]
    check(re.fullmatch("[a-zA-Z0-9._:-]{1,128}", key))
    check(key not in ("fanren.p023", "clou121-assembly-01a278bd-bf16-77f3-b2f0-076000bea8b6"))
    check(type(doc["revision"]) is int and 1 <= doc["revision"] < 2**63)
    check(doc["state"] in ("active", "paused", "revoked"))
    p = doc["payload"]
    check(type(p) is dict and set(p) == FIELDS)
    for uid in [doc["source_id"], *(p[k] for k in ("workspace", "project", "issue", "agent", "approver"))]:
        parsed = UUID(uid)
        check(parsed.int and str(parsed) == uid)
    check(doc["source_id"] != "01a278bd-bf16-77f3-b2f0-076000bea8b6")
    check(p["approver"] != p["agent"])
    check(p["issue"] != "01a22d2f-8464-7f12-a083-6c92e2bb12c9")
    for name in ("action", "purpose"):
        check(re.fullmatch("[a-zA-Z0-9._:-]{1,128}", p[name]))
    for name in ("candidate", "policy"):
        check(re.fullmatch("[0-9a-f]{64}", p[name]))
    check(type(p["max_uses"]) is int and 0 < p["max_uses"] < 2**31)
    check(type(p["level"]) is int and p["level"] in (2, 3) and type(p["independent"]) is bool)
    start, end = (datetime.strptime(p[f], "%Y-%m-%dT%H:%M:%SZ") for f in ("valid_from", "valid_until"))
    check(start < end)
    evidence = doc["confirmation"]
    check(type(evidence) is dict and set(evidence) == {
        "channel", "question_id", "reply_id", "question_revision", "reply_revision",
        "question_sha256", "reply_sha256", "respondent", "meaning"})
    check(evidence["channel"] in ("codex", "dot", "multica"))
    check(evidence["respondent"] == p["approver"] and evidence["meaning"] == "explicit_grant")
    check(evidence["question_id"] != evidence["reply_id"])
    for kind in ("question", "reply"):
        check(re.fullmatch("[a-zA-Z0-9._:-]{1,256}", evidence[kind + "_id"]))
        version = evidence[kind + "_revision"]
        check(type(version) is int and 0 < version < 2**63)
        check(re.fullmatch("[a-f0-9]{64}", evidence[kind + "_sha256"]))
    entries = json.loads(registry.read_bytes(), object_pairs_hook=unique)
    check(type(entries) is list)
    anchors = [a for a in entries if a["logical_id"] == key]
    check(len(anchors) == 1)
    anchor = anchors[0]
    check(set(anchor) == {"logical_id", "source_id", "payload", "public_key", "confirmation"})
    check(anchor["source_id"] == doc["source_id"] and json.dumps(anchor["payload"], sort_keys=True)
          == json.dumps(p, sort_keys=True))
    check(json.dumps(anchor["confirmation"], sort_keys=True) == json.dumps(evidence, sort_keys=True))
    public = base64.b64decode(anchor["public_key"], validate=True)
    signature = base64.b64decode(doc["signature"], validate=True)
    check(len(public) == 32 and len(signature) == 64 and base64.b64encode(signature).decode() == doc["signature"])
    data = message(doc)
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "key").write_bytes(bytes.fromhex("302a300506032b6570032100") + public)
        (root / "sig").write_bytes(signature)
        (root / "msg").write_bytes(data)
        subprocess.run(["openssl", "pkeyutl", "-verify", "-rawin", "-pubin", "-keyform", "DER",
                        "-inkey", "key", "-sigfile", "sig", "-in", "msg"], cwd=root,
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=5, check=True)
    return doc, hashlib.sha256(data).hexdigest()


def apply(raw, registry):
    doc, digest = verify(raw, registry)
    encoded = json.dumps(doc, sort_keys=True).encode().hex()
    sql = ("SELECT decision_authority.accept_verified("
           f"convert_from(decode('{encoded}', 'hex'),'UTF8')::jsonb,'{digest}');")
    result = subprocess.run(["psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1"], input=sql,
                            capture_output=True, text=True, check=True, timeout=30)
    check(result.stdout.strip() in ("stored", "unchanged"))
    return result.stdout.strip()


if __name__ == "__main__":
    try:
        print(apply(sys.stdin.buffer.read(16385), ISSUERS))
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, OSError, subprocess.SubprocessError):
        sys.exit("Grant rejected or import unavailable. Reconcile original ID and revision before retry.")
