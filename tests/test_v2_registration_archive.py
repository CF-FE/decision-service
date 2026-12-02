import json
import sqlite3
from contextlib import closing
from datetime import datetime

import pytest

from decision_service import v2_audit, v2_ledger, v2_registration_archive as archive
from test_v2_review_controls import AUDITS, BATCH, REG, auth, client, register


SCENE = "cover.internal_review"
ARCHIVE = "/v2/archived-registrations"
REVIEWER = auth("reviewer")


def test_explicit_archive_preserves_frozen_pages_and_registration_evidence(tmp_path, monkeypatch):
    clock = ["2026-12-09T00:00:00.000000Z"]

    class ArchiveClock:
        @staticmethod
        def now(timezone):
            return datetime.fromisoformat(clock[0]).astimezone(timezone)

    monkeypatch.setattr(archive, "datetime", ArchiveClock)
    monkeypatch.setattr(v2_ledger, "now", lambda: clock[0])
    monkeypatch.setattr(v2_audit, "now", lambda: clock[0])
    db = tmp_path / "test.sqlite3"
    targets = [archive.ArchiveTarget(registration_id="legacy", revision=1)]

    def manage(action, project="p"):
        return archive.archive_manifest(db, action, project, SCENE, "old-cover", targets)

    with client(tmp_path, archive_reader=True) as http:
        for project in ("p", "q", "r"):
            register(http, "legacy", SCENE, project=project, kind="natural", registered_at="2026-12-03T00:00:00Z")
        register(http, "auto", SCENE, kind="natural", registered_at="2026-12-01T00:00:00Z")
        register(http, "fresh", SCENE, kind="natural", registered_at="2026-12-08T00:00:00Z")

        def get(path, **params):
            return http.get(path, headers=REVIEWER, params=params).raise_for_status().json()

        def identities(page):
            return [(row["project_id"], row["registration_id"]) for row in page["items"]]

        initial = get(REG, archive_scope="current", limit=1)
        old_as_of = initial["archive_as_of"]
        assert initial["archive_refresh_at"] == "2026-12-10T00:00:00.000000Z"
        registration = get(REG + "/legacy")
        batch = get(BATCH, archive_scope="current", outcome_status="no_result")
        [selected] = [item for item in batch["items"] if item["registration_id"] == "legacy"]
        body = {**batch, "operation_id": "recent-stale", "selected": [selected]}

        clock[0] = "2026-12-09T00:01:00.000000Z"
        assert manage("preview")["state"] == "ready"
        assert identities(get(ARCHIVE)) == [("p", "auto")]
        applied = manage("apply")
        assert applied["state"] == "archived"
        assert manage("apply") == applied
        assert manage("apply", "r")["state"] == "archived"
        assert manage("apply", "q")["state"] == "archived"
        assert get(REG + "/legacy") == registration
        assert ("p", "legacy") in identities(get(REG))
        assert identities(get(REG, archive_scope="current", archive_as_of=old_as_of)) == [
            ("p", "legacy"), ("p", "fresh"),
        ]
        recent = get(REG, archive_scope="current")
        assert identities(recent) == [("p", "fresh")]
        assert recent["archive_refresh_at"] == "2026-12-15T00:00:00.000000Z"
        assert identities(get(REG, archive_scope="archived", outcome_status="no_result")) == [
            ("p", "legacy"), ("p", "auto"),
        ]
        archive_batch = get(BATCH, archive_scope="archived", outcome_status="no_result")
        assert [item["registration_id"] for item in archive_batch["items"]] == ["legacy", "auto"]
        assert http.post(BATCH, headers=REVIEWER, json=body).raise_for_status().json()["items"][0] == {
            **selected, "status": "scope_changed",
        }

        first = get(ARCHIVE, limit=1, outcome_status="no_result")
        assert identities(first) == [("r", "legacy")]
        clock[0] = "2026-12-09T00:02:00.000000Z"
        restored = manage("restore")
        assert restored["state"] == "restored"
        assert manage("restore") == restored
        second = get(ARCHIVE, limit=1, cursor=first["next_cursor"], archive_as_of=first["archive_as_of"],
                     outcome_status="no_result")
        assert identities(second) == [("p", "legacy")]
        assert identities(get(ARCHIVE)) == [("r", "legacy"), ("p", "auto")]
        restored_result = http.post(BATCH, headers=REVIEWER, json=body).raise_for_status().json()
        assert restored_result["items"][0]["status"] == "scope_changed"
        restored_batch = {**archive_batch, "operation_id": "archive-stale", "selected": [selected]}
        assert http.post(BATCH, headers=REVIEWER, json=restored_batch).raise_for_status().json()["items"][0] == {
            **selected, "status": "scope_changed",
        }
        assert get(AUDITS)["items"] == []
        assert identities(get(REG, archive_scope="current")) == [("p", "legacy"), ("p", "fresh")]


def test_archive_refuses_changed_or_out_of_scope_entries_as_one_batch(tmp_path):
    db = tmp_path / "test.sqlite3"
    with client(tmp_path) as http:
        for key, project, scene, kind in [
            ("good", "p", SCENE, "natural"),
            ("new-revision", "p", SCENE, "natural"),
            ("independent", "p", SCENE, "natural"),
            ("exercise", "p", SCENE, "exercise"),
            ("other-scene", "p", "audio.targeted-rework", "natural"),
            ("other-project", "q", SCENE, "natural"),
        ]:
            register(http, key, scene, project=project, kind=kind)
        register(http, "new-revision", SCENE, kind="natural", revision=2)

        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("""
                INSERT INTO v2_decision_outcome_targets
                    (project_id, registration_id, registration_revision, request, body)
                VALUES ('p', 'independent', 1, '{}', '{}')
            """)

        def manage(action, operation_id, *ids):
            targets = [archive.ArchiveTarget(registration_id=key, revision=1) for key in ids]
            return archive.archive_manifest(db, action, "p", SCENE, operation_id, targets)

        with pytest.raises(ValueError, match="exercise.*independent.*new-revision.*other-project.*other-scene"):
            manage("apply", "guard", "exercise", "good", "independent", "new-revision", "other-project", "other-scene")
        with closing(sqlite3.connect(db)) as conn:
            assert conn.execute("SELECT count(*) FROM v2_registration_archive_batches").fetchone()[0] == 0
            assert conn.execute("SELECT count(*) FROM v2_registration_archive_entries").fetchone()[0] == 0
        with pytest.raises(ValueError, match="unique"):
            manage("preview", "guard", "good", "good")
        assert manage("apply", "guard", "good")["state"] == "archived"
        with pytest.raises(ValueError, match="another manifest"):
            manage("restore", "guard", "good", "exercise")
        with pytest.raises(ValueError, match="already manually archived"):
            manage("apply", "overlapping", "good")
        assert manage("restore", "guard", "good")["state"] == "restored"
        with pytest.raises(ValueError, match="new operation ID"):
            manage("apply", "guard", "good")
        assert manage("apply", "separate-operation", "good")["state"] == "archived"


def test_operator_previews_an_existing_ledger_using_a_manifest_file(tmp_path, capsys):
    db = tmp_path / "test.sqlite3"
    manifest = tmp_path / "batch.json"
    manifest.write_text('[{"registration_id": "legacy", "revision": 1}]')
    args = ["--db", str(db), "--project-id", "p", "--scene-id", SCENE,
            "--operation-id", "legacy-cover", "--manifest", str(manifest)]

    with pytest.raises(SystemExit) as failure:
        archive.main(["preview", *args])
    assert failure.value.code == 1 and not db.exists()
    with client(tmp_path) as http:
        register(http, "legacy", SCENE, kind="natural")
        archive.main(["preview", *args])
        assert json.loads(capsys.readouterr().out)["state"] == "ready"
        archive.main(["apply", *args])
        assert json.loads(capsys.readouterr().out)["state"] == "archived"
        archive.main(["restore", *args])
        assert json.loads(capsys.readouterr().out)["state"] == "restored"
