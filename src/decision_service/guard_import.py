"""Import one redacted Guard observation from trusted local stdin. Never issue authorizations."""
import argparse
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import re
import sqlite3
import sys
from uuid import UUID

from .storage import canonical

# Reader enrollment only. Changes require reviewing the source binding before rollout.
SOURCE = dict(schema=1, source="multica", scope="fanren.p023",
              workspace_id="e25be43b-82b6-419d-9085-bb5c5700b1af",
              project_id="be3d81b3-9bbd-4b58-98f6-6180911cea96",
              issue_id="01a22d2f-8464-7f12-a083-6c92e2bb12c9",
              decision_id="01a278bd-bf16-77f3-b2f0-076000bea8b6",
              action="representative.register", purpose="c053_representative_only",
              candidate="42b97b3341384b00d31ca4bb1971a031b721ccb198bf39c294a96c740b8796ae",
              agent_id="24b84d8a-54b6-4a42-8bf1-221ee61930cd", max_uses=1)

SCHEMA = """
CREATE TABLE IF NOT EXISTS guard_references (
    project_id TEXT NOT NULL, decision_id TEXT PRIMARY KEY, body TEXT NOT NULL,
    highest_revision INTEGER, revision_sha TEXT
);
CREATE TABLE IF NOT EXISTS guard_executions (
    execution_id TEXT PRIMARY KEY, decision_id TEXT NOT NULL REFERENCES guard_references(decision_id),
    registered_at TEXT NOT NULL
);
"""


def require(ok):
    if not ok:
        raise ValueError("invalid or conflicting Guard observation")


def timestamp(value):
    require(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)", value))
    return datetime.fromisoformat(value).isoformat(timespec="microseconds")


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def ingest(path, raw):
    require(len(raw) <= 8192)
    item = json.loads(raw, object_pairs_hook=unique)
    require(set(item) == set(SOURCE) | {"revision", "source_sha256", "sequence", "observed_at", "state", "executions"})
    require(all(type(item[k]) is type(v) and item[k] == v for k, v in SOURCE.items()))
    seq, revision, sha = item["sequence"], item["revision"], item["source_sha256"]
    require(type(seq) is int and 0 <= seq < 2**63)
    require(item["state"] in ("blocked", "review_required", "unknown"))
    require((revision is None and sha is None) or (
        type(revision) is int and 0 < revision < 2**63 and isinstance(sha, str)
        and re.fullmatch("[0-9a-f]{64}", sha)))
    item["observed_at"] = timestamp(item["observed_at"])
    events = item["executions"]
    require(type(events) is list and len(events) <= item["max_uses"])
    for event in events:
        require(set(event) == {"execution_id", "registered_at", "status"} and event["status"] == "registered")
        eid = UUID(event["execution_id"])
        require(eid.int and str(eid) == event["execution_id"])
        event["registered_at"] = timestamp(event["registered_at"])
        require(event["registered_at"] <= item["observed_at"])
    key = item["decision_id"]
    # Never instantiate Store here: startup recovery owns in-flight service decisions.
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT body, highest_revision, revision_sha FROM guard_references WHERE decision_id=?",
                         (key,)).fetchone()
        high, fingerprint = revision, sha
        if row:
            old = json.loads(row[0])
            if old == item:
                return "unchanged"
            require(old["sequence"] <= seq and old["observed_at"] < item["observed_at"])
            require(all(e in events for e in old["executions"]))
            if revision is None:
                high, fingerprint = row[1:]
            elif row[1] is not None:
                require(revision > row[1] or (revision == row[1] and sha == row[2]))
            require(all(old[k] == item[k] for k in SOURCE))
        db.execute("""INSERT INTO guard_references VALUES (?,?,?,?,?)
            ON CONFLICT(decision_id) DO UPDATE SET body=excluded.body,
            highest_revision=excluded.highest_revision, revision_sha=excluded.revision_sha""",
                   (item["project_id"], key, canonical(item), high, fingerprint))
        for event in events:
            payload = (event["execution_id"], key, event["registered_at"])
            db.execute("INSERT INTO guard_executions VALUES (?,?,?) ON CONFLICT(execution_id) DO NOTHING", payload)
            require(db.execute("SELECT * FROM guard_executions WHERE execution_id=?", payload[:1]).fetchone() == payload)
    return "stored"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, required=True)
    args = parser.parse_args()
    try:
        print(ingest(args.db, sys.stdin.buffer.read(8193)))
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, sqlite3.Error, OSError):
        sys.exit("Guard import rejected or unavailable")


if __name__ == "__main__":
    main()
