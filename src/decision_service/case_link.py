"""Link a knowledge administrator's verified original case receipt to its v2 audit."""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from urllib.parse import quote, urlsplit
from uuid import NAMESPACE_URL, uuid5

import httpx

from .storage import canonical
from .v2_audit_models import Finding


def original_receipt(state_file, identity, request, invoke):
    """Keep the verified native receipt across a lost audit response or a new Run."""
    key, frozen = canonical(identity), canonical(request)
    with closing(sqlite3.connect(state_file)) as conn:
        with conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS v2_case_receipts (
                id TEXT PRIMARY KEY, request TEXT NOT NULL, receipt TEXT)""")
            conn.execute("INSERT OR IGNORE INTO v2_case_receipts VALUES (?,?,NULL)", (key, frozen))
            saved, receipt = conn.execute("SELECT request, receipt FROM v2_case_receipts WHERE id=?",
                                          (key,)).fetchone()
            if saved != frozen:
                raise ValueError("case intent changed; reconcile the original input")
            if receipt is not None:
                return json.loads(receipt)
        observed = invoke()
        if (observed.get("status") in ("confirmed", "already_covered")
                and (observed.get("receipt") or {}).get("status") == "posted"):
            with conn:
                conn.execute("UPDATE v2_case_receipts SET receipt=? WHERE id=? AND receipt IS NULL",
                             (canonical(observed), key))
                receipt = json.loads(conn.execute("SELECT receipt FROM v2_case_receipts WHERE id=?", (key,)).fetchone()[0])
                if any(observed.get(k) != receipt.get(k) for k in
                       ("bank_id", "document_id", "operation_id", "original_sha256")):
                    raise ValueError("conflicting native case receipt")
                return receipt
        return observed


def link_case(client, project, audit_id, issue, reviewed_revision, native_case, finding):
    path = f"v2/projects/{quote(project, safe='')}/audits/{quote(audit_id, safe='')}"
    response = client.get(path)
    response.raise_for_status()
    audit = response.json()
    if (audit["project_id"] != project or audit["audit_id"] != audit_id or audit["status"] != "completed"
            or audit["completion"]["audit_revision"] != reviewed_revision
            or audit["seen"]["subject_ref"]["task_id"] != issue or audit["claim"]["scope"] != finding.scope):
        raise ValueError("original audit, Issue, scope or completed revision does not match")

    native = native_case()
    status = native["status"]
    if status not in ("already_covered", "confirmed", "pending"):
        return {"status": status, "reason": native.get("reason")}
    confirmed = status in ("confirmed", "already_covered")
    if confirmed and (native.get("receipt") or {}).get("status") != "posted":
        return {"status":"pending", "reason":"original_issue_receipt_unconfirmed"}

    versions = [row for row in audit["cases"] if row["bank_id"] == native["bank_id"]
                and row["document_id"] == native["document_id"]]
    matching = [row for row in versions if row["operation_ref"] == native["operation_id"]
                and row["audit_revision"] == reviewed_revision]
    if matching and (matching[-1] != versions[-1] or matching[-1]["status"] == "completed" or not confirmed):
        row = matching[-1]
        if confirmed and row["status"] == "completed" and native["original_sha256"] != row["original_sha256"]:
            raise ValueError("stored receipt conflicts with verified original")
        return {"status": "superseded" if row != versions[-1] else row["status"], "case":row}

    evidence = list(finding.evidence_refs)
    if confirmed:
        evidence.append("multica:comment:" + native["receipt"]["comment_id"])
    data = {**finding.model_dump(), "evidence_refs": list(dict.fromkeys(evidence)),
            "audit_revision": reviewed_revision, "bank_id": native["bank_id"], "document_id": native["document_id"],
            "case_revision": len(versions)+1, "operation_ref": native["operation_id"],
            "status": "completed" if confirmed else "pending",
            "original_sha256": native["original_sha256"] if confirmed else None}
    op = str(uuid5(NAMESPACE_URL, canonical([project, audit_id, audit["revision"], data])))
    result = client.post(path, json={"operation_id":op, "expected_revision":audit["revision"],
                                     "action":"case_revision", "data":data})
    result.raise_for_status()
    stored = result.json()["cases"][-1]
    if any(stored.get(k) != v for k,v in data.items()):
        raise ValueError("case audit receipt could not be verified")
    return {"status":stored["status"], "case":stored}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("project","audit","issue","checkpoint"):
        parser.add_argument("--"+field, required=True)
    parser.add_argument("--audit-revision", required=True, type=int)
    parser.add_argument("--knowledge-cli", required=True, type=Path,
                        help="installed project-bound decision_loop launcher")
    parser.add_argument("--state", required=True, type=Path, help="private durable curator checkpoint database")
    args = parser.parse_args()
    if not (args.knowledge_cli.is_absolute() and args.knowledge_cli.is_file()):
        parser.error("an absolute installed knowledge CLI is required")
    if not args.state.is_absolute():
        parser.error("use an absolute private state path")
    url = os.environ["DECISION_PROJECT_SERVICE_URL"]
    target = urlsplit(url)
    if (target.username is not None or target.query or target.fragment or not target.hostname
            or (target.scheme != "https" and not (target.scheme == "http" and target.hostname in
                {"127.0.0.1","localhost","::1"}))):
        parser.error("use a trusted HTTPS or loopback service URL")
    request = json.load(sys.stdin)
    finding = Finding.model_validate(request["finding"])
    original = request["native"]
    def native_case():
        proc = subprocess.run([str(args.knowledge_cli),"case","--issue",args.issue,"--checkpoint",args.checkpoint],
                              input=canonical(original), text=True, capture_output=True, timeout=180)
        if proc.returncode:
            raise ValueError("original knowledge Run could not confirm the case")
        result = json.loads(proc.stdout)
        if any(result.get(k) != original["case"][k] for k in ("bank_id","document_id")):
            raise ValueError("knowledge receipt does not match requested document")
        return result
    try:
        with httpx.Client(base_url=url.rstrip("/")+"/", headers={
            "Authorization":"Bearer "+os.environ["DECISION_PROJECT_TOKEN"]}, follow_redirects=False,
            trust_env=False, timeout=30) as client:
            identity = client.get("v2/projects")
            identity.raise_for_status()
            actor = identity.json()
            if not any(p["project_id"] == args.project and "curate" in p["permissions"] for p in actor["projects"]):
                raise ValueError("configured identity lacks case publication authority")
            key = [url, actor["caller_scope"], args.project, args.audit, args.audit_revision, args.issue,
                   args.checkpoint, original["comment_id"], original["case"]["intent_key"]]
            result = link_case(client, args.project, args.audit, args.issue, args.audit_revision,
                               lambda: original_receipt(args.state, key, request, native_case), finding)
        print(canonical(result))
        return 0 if result["status"] in {"completed","superseded"} else 2
    except (httpx.HTTPError, ValueError, OSError, KeyError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
        print(canonical({"status":"unconfirmed","reason":type(exc).__name__}),file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
