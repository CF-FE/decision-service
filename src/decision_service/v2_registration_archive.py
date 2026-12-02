"""Preview, archive, or restore an explicit list of legacy natural registrations."""

import argparse
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated

from pydantic import Field, TypeAdapter, ValidationError

from .models import Revision, StrictModel
from .settings import Name
from .storage import canonical, digest


ARCHIVED_REGISTRATION_SQL = """
    r.registered_at < ? OR EXISTS (
        SELECT 1 FROM v2_registration_archive_entries AS entry
        JOIN v2_registration_archive_batches AS batch USING (project_id, operation_id)
        WHERE entry.project_id = r.project_id AND entry.registration_id = r.registration_id
          AND batch.archived_at <= ? AND (batch.restored_at IS NULL OR batch.restored_at > ?)
    )
"""

REGISTRATION_ARCHIVE_SCHEMA = """
    CREATE TABLE IF NOT EXISTS v2_registration_archive_batches (
        project_id TEXT NOT NULL,
        operation_id TEXT NOT NULL,
        scene_id TEXT NOT NULL,
        manifest_sha256 TEXT NOT NULL,
        archived_at TEXT NOT NULL,
        restored_at TEXT,
        PRIMARY KEY (project_id, operation_id)
    );
    CREATE TABLE IF NOT EXISTS v2_registration_archive_entries (
        project_id TEXT NOT NULL,
        registration_id TEXT NOT NULL,
        revision INTEGER NOT NULL,
        operation_id TEXT NOT NULL,
        PRIMARY KEY (project_id, registration_id, operation_id),
        FOREIGN KEY (project_id, registration_id, revision)
            REFERENCES v2_registration_revisions(project_id, registration_id, revision),
        FOREIGN KEY (project_id, operation_id)
            REFERENCES v2_registration_archive_batches(project_id, operation_id)
    );
"""


class ArchiveTarget(StrictModel):
    registration_id: Name
    revision: Revision


def archive_manifest(db_path, action, project_id, scene_id, operation_id, targets):
    targets = sorted(targets, key=lambda item: item.registration_id)
    revisions = {item.registration_id: item.revision for item in targets}
    if not targets or len(revisions) != len(targets):
        raise ValueError("Manifest must contain unique registration IDs")
    manifest = [item.model_dump() for item in targets]
    fingerprint = digest([project_id, scene_id, manifest])
    report = {"project_id": project_id, "scene_id": scene_id, "operation_id": operation_id,
              "manifest_sha256": fingerprint, "count": len(manifest), "items": manifest}
    mode = "ro" if action == "preview" else "rw"
    with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + f"?mode={mode}", uri=True)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN" if action == "preview" else "BEGIN IMMEDIATE")
        timestamp = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
        batch = conn.execute("""
            SELECT manifest_sha256, archived_at, restored_at
            FROM v2_registration_archive_batches WHERE project_id = ? AND operation_id = ?
        """, (project_id, operation_id)).fetchone()
        if batch:
            if batch["manifest_sha256"] != fingerprint:
                raise ValueError("Operation ID already belongs to another manifest")
            restored_at = batch["restored_at"]
            if action == "restore" and restored_at is None:
                restored_at = timestamp
                conn.execute("""
                    UPDATE v2_registration_archive_batches SET restored_at = ?
                    WHERE project_id = ? AND operation_id = ?
                """, (restored_at, project_id, operation_id))
            if action == "apply" and restored_at is not None:
                raise ValueError("Operation was restored. A new operation ID is required to archive again")
            return {**report, "state": "restored" if restored_at else "archived",
                    "archived_at": batch["archived_at"], "restored_at": restored_at}
        if action == "restore":
            raise ValueError("Archive operation not found")

        rows = conn.execute("""
            SELECT r.registration_id, r.latest_revision, r.scene_id, r.sample_kind,
                   EXISTS (SELECT 1 FROM v2_decision_outcome_targets AS outcome
                           WHERE outcome.project_id = r.project_id
                             AND outcome.registration_id = r.registration_id) AS has_target,
                   EXISTS (SELECT 1 FROM v2_registration_archive_entries AS entry
                           JOIN v2_registration_archive_batches AS existing USING (project_id, operation_id)
                           WHERE entry.project_id = r.project_id AND entry.registration_id = r.registration_id
                             AND existing.restored_at IS NULL) AS manually_archived
            FROM v2_registrations AS r
            WHERE r.project_id = ? AND r.registration_id IN (SELECT value FROM json_each(?))
        """, (project_id, canonical(list(revisions))))
        registrations = {row["registration_id"]: row for row in rows}
        problems = []
        for registration_id, revision in revisions.items():
            row = registrations.get(registration_id)
            if row is None:
                problems.append(f"{registration_id}: missing from project")
            elif row["scene_id"] != scene_id or row["sample_kind"] != "natural":
                problems.append(f"{registration_id}: wrong scene or sample type")
            elif row["latest_revision"] != revision:
                problems.append(f"{registration_id}: current revision is {row['latest_revision']}, expected {revision}")
            elif row["has_target"] or row["manually_archived"]:
                problems.append(f"{registration_id}: has an independent target or is already manually archived")
        if problems:
            raise ValueError("Manifest no longer matches the ledger: " + "; ".join(problems))
        if action == "preview":
            return {**report, "state": "ready"}
        conn.execute("""
            INSERT INTO v2_registration_archive_batches
                (project_id, operation_id, scene_id, manifest_sha256, archived_at)
            VALUES (?, ?, ?, ?, ?)
        """, (project_id, operation_id, scene_id, fingerprint, timestamp))
        conn.executemany("""
            INSERT INTO v2_registration_archive_entries (project_id, registration_id, revision, operation_id)
            VALUES (?, ?, ?, ?)
        """, ((project_id, registration_id, revision, operation_id) for registration_id, revision in revisions.items()))
        return {**report, "state": "archived", "archived_at": timestamp, "restored_at": None}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("preview", "apply", "restore"))
    parser.add_argument("--db", required=True, type=Path, help="Existing Decision Service SQLite ledger")
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--scene-id", required=True)
    parser.add_argument("--operation-id", required=True, help="Stable ID for retries and restoration")
    parser.add_argument("--manifest", required=True, type=Path, help="JSON array of registration_id and revision pairs")
    args = parser.parse_args(argv)
    try:
        names = TypeAdapter(Name)
        targets = TypeAdapter(Annotated[list[ArchiveTarget], Field(min_length=1)]).validate_json(
            args.manifest.read_bytes()
        )
        report = archive_manifest(
            args.db, args.action, names.validate_python(args.project_id), names.validate_python(args.scene_id),
            names.validate_python(args.operation_id), targets,
        )
    except (OSError, ValidationError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"{error}\n")
    print(canonical(report))


if __name__ == "__main__":
    main()
