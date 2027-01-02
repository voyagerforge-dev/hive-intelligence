"""Restore a complete invented Hive into a database that has never run init-db."""

import os
import subprocess
import sys
from uuid import uuid4

import psycopg
import pytest
from cryptography.fernet import Fernet
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from hive.app import backup
from hive.app.db import Identity, Store


@pytest.fixture
def empty_database(postgres_dsn):
    name = f"hiveapp_restore_{uuid4().hex}"
    with psycopg.connect(postgres_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            yield make_conninfo(postgres_dsn, dbname=name)
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


def populate(dsn):
    with psycopg.connect(dsn) as db:
        db.execute("""
            INSERT INTO hive_app.hives VALUES ('Fictional Fair');
            INSERT INTO hive_app.projects (slug, name, hive_name, sign_in_group)
                VALUES ('kites', 'Paper kites', 'Fictional Fair', 'kite-makers');
            INSERT INTO hive_app.cards (project_slug, id, title, body, status, submitted_by)
                VALUES ('kites', 'blue', 'Blue kite', 'Fictional draft body', 'draft', 'invented-author'),
                       ('kites', 'green', 'Green kite', 'Fictional approved body', 'approved', 'invented-author');
            INSERT INTO hive_app.card_words VALUES ('kites', 'blue', 'The inventor used tissue paper.');
            INSERT INTO hive_app.retirement_requests (id, project_slug, card_id, submitted_by, reason)
                VALUES ('retire-green', 'kites', 'green', 'invented-author', 'The fair has ended.');
            INSERT INTO hive_app.sessions VALUES ('session-hash', 'invented-author', '["kite-makers"]',
                '2026-11-25T12:00:00Z');
            INSERT INTO hive_app.seen_people (subject, display_name, verified_email, groups,
                groups_read_at, last_pull_at, last_pull_platform, digest_settings)
                VALUES ('invented-reviewer', 'Sample Reviewer', 'reviewer@example.invalid', '["kite-makers"]',
                    '2026-11-24T09:00:00Z', '2026-11-25T08:00:00Z', 'Fictional assistant', '{"enabled": false}');
            INSERT INTO hive_app.oauth_clients (client_id, source, metadata)
                VALUES ('sample-client', 'settings', '{"client_name": "Fictional assistant"}');
            INSERT INTO hive_app.oauth_codes (code_hash, client_id, redirect_uri, challenge, resource, subject,
                groups, upstream_credential)
                VALUES ('code-hash', 'sample-client', 'https://assistant.example.invalid/return',
                    'sample-challenge', 'https://hive.example.invalid/mcp', 'invented-reviewer',
                    '["kite-makers"]', 'invented-encrypted-provider-credential');
            INSERT INTO hive_app.oauth_grants (access_hash, refresh_hash, client_id, resource, subject,
                groups, upstream_credential, access_expires_at)
                VALUES ('access-hash', 'refresh-hash', 'sample-client', 'https://hive.example.invalid/mcp',
                    'invented-reviewer', '["kite-makers"]', 'invented-encrypted-provider-credential',
                    '2026-11-25T10:00:00Z');
            INSERT INTO hive_app.oauth_spent_refresh (refresh_hash, grant_id)
                SELECT 'spent-hash', id FROM hive_app.oauth_grants;
            INSERT INTO hive_app.approver_roles VALUES ('Kite reviewer', 'kite-makers');
            INSERT INTO hive_app.approval_routes VALUES ('kites', ARRAY['Kite reviewer']);
            INSERT INTO hive_app.approval_decisions (project_slug, card_id, level, subject, display_name,
                action, status, decided_at, opened_at, level_since, first_pull_at, take_effect_at,
                assistant_client, confirmation, defaults)
                VALUES ('kites', 'green', 1, 'invented-reviewer', 'Sample Reviewer', 'approve', 'applied',
                    '2026-11-25T09:15:00Z', '2026-11-25T09:14:00Z', '2026-11-25T06:00:00Z',
                    '2026-11-25T08:00:00Z', '2026-11-25T09:16:00Z', 'Fictional assistant', 'enforced rules',
                    '{"project": "kept"}');
            INSERT INTO hive_app.review_sends VALUES ('kites', 'green', 'invented-reviewer', 1, 1,
                '2026-11-25T09:14:00Z', 'card', false);
            INSERT INTO hive_app.review_clarifications VALUES ('kites', 'blue', 1, '2026-11-25T09:00:00Z',
                'invented-reviewer', '[{"submitter_id": "invented-author", "card_content_display_name": "Sample Maker"}]');
            INSERT INTO hive_app.digest_log VALUES ('invented-reviewer', '2026-11-25',
                '2026-11-25T08:00:00Z', '2026-11-25T08:01:00Z');
            INSERT INTO hive_app.digest_scheduler (last_run_at) VALUES ('2026-11-25T08:15:00Z');
            INSERT INTO hive_app.contributor_display (enabled) VALUES (false);
            INSERT INTO hive_app.card_versions (card_id, client, content, changed_by, approvals,
                published_at, source, origin, summary)
                VALUES ('clients/kites/memory/green-kite', 'kites', 'Fictional approved body', 'Sample Maker',
                    '[{"level": 1, "name": "Sample Reviewer"}]', '2026-11-25T09:16:00Z', 'review',
                    'sample-job', 'Green kite');
            INSERT INTO hive_app.change_edits (project_slug, change_id, card_id, content, base_id)
                SELECT 'kites', 'blue', card_id, 'Fictional newer body', version_id FROM hive_app.card_versions;
            INSERT INTO hive_app.course_versions (course_id, files, changed_by, approvals, published_at,
                source, origin, summary)
                VALUES ('kites/first-flight', '{"course.yaml": "title: First flight"}', 'Sample Maker',
                    '[{"level": 1, "name": "Sample Reviewer"}]', '2026-11-25T09:20:00Z', 'review',
                    'sample-course-job', 'First flight');
            INSERT INTO hive_app.course_drafts (project_slug, draft_id, course_id, files, base_id)
                SELECT 'kites', 'blue', course_id, '{"course.yaml": "title: Second flight"}', version_id
                FROM hive_app.course_versions;
            INSERT INTO hive_app.learning_marks VALUES ('invented-reviewer', 'kites/first-flight', 'folding',
                'sample-hash', '{"state": 2}', '2026-11-28T09:00:00Z', true, '2026-11-25T09:30:00Z');
            INSERT INTO hive_app.learning_lessons VALUES ('invented-reviewer', 'kites/first-flight', 'paper',
                '2026-11-25T09:31:00Z');
            INSERT INTO hive_app.learning_tours VALUES ('invented-reviewer', 'kites/first-flight',
                '["Choose the paper"]', 'Choose the paper');
            INSERT INTO hive_app.learning_rounds VALUES ('invented-reviewer', 'kites/first-flight',
                '{"index": 1}');
            INSERT INTO hive_app.learning_flags VALUES ('invented-reviewer', 'kites/first-flight', 'lesson',
                'paper', 'sample-hash', '2026-11-25T09:32:00Z');
        """)


def snapshot(dsn):
    with psycopg.connect(dsn) as db:
        tables = db.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'hive_app'").fetchall()
        return {
            name: db.execute(sql.SQL("SELECT to_jsonb(t)::text FROM hive_app.{} t ORDER BY 1").format(
                sql.Identifier(name),
            )).fetchall()
            for name, in tables
        }


def cli(tmp_path, dsn, key, *args):
    return subprocess.run(
        [sys.executable, "-c", "from hive.app.cli import main; main()", *map(str, args)],
        cwd=tmp_path, env=os.environ | {"HIVE_APP_DATABASE_DSN": dsn, "HIVE_APP_BACKUP_KEY": key,
                                       "HIVE_APP_BACKUP_DIR": str(tmp_path / "copies")},
        capture_output=True, text=True, timeout=30, check=False,
    )


def test_backup_restore_drill(database, empty_database, tmp_path):
    source, runtime = database
    populate(source)
    original = snapshot(source)
    assert set(original) == {
        "hives", "projects", "cards", "card_words", "retirement_requests", "approval_decisions",
        "review_sends", "review_clarifications", "seen_people", "digest_log", "digest_scheduler",
        "approver_roles", "approval_routes", "contributor_display", "sessions", "oauth_clients",
        "oauth_codes", "oauth_grants", "oauth_spent_refresh", "card_versions", "change_edits",
        "course_versions", "course_drafts", "learning_marks", "learning_lessons", "learning_tours",
        "learning_rounds", "learning_flags",
    }
    assert all(original.values())
    assert len(original["cards"]) == 2
    assert not snapshot(empty_database)
    key = Fernet.generate_key().decode()
    copies = tmp_path / "copies"
    copies.mkdir()

    # A scoped web login must fail the dump, rather than silently exporting only a subset.
    assert cli(tmp_path, runtime, key, "backup").returncode != 0
    assert list(copies.iterdir()) == []
    result = cli(tmp_path, source, key, "backup")
    assert result.returncode == 0, result.stderr
    archive, = copies.iterdir()
    assert archive.stat().st_mode & 0o777 == 0o600
    assert not backup.backup_late(copies)
    ciphertext = archive.read_bytes()
    assert key.encode() not in ciphertext
    assert not ciphertext.startswith(b"PGDMP")
    assert Fernet(key).decrypt(ciphertext).startswith(b"PGDMP")

    damaged = tmp_path / "tampered.fernet"
    damaged.write_bytes(ciphertext[:len(ciphertext) // 2])
    for archive_path, restore_key in ((archive, Fernet.generate_key().decode()), (damaged, key)):
        failed = cli(tmp_path, empty_database, restore_key, "restore", archive_path)
        assert failed.returncode != 0 and "cannot be authenticated" in failed.stderr
        assert not snapshot(empty_database)

    restored = cli(tmp_path, empty_database, key, "restore", archive)
    assert restored.returncode == 0, restored.stderr
    assert snapshot(empty_database) == original
    # The restore preserves both the runtime grants and enforced row-level policies.
    target_runtime = make_conninfo(runtime, dbname=conninfo_to_dict(empty_database)["dbname"])
    store = Store(target_runtime)
    store.check()
    assert not store.projects(Identity("no-membership", ()))
    assert [row["slug"] for row in store.projects(Identity("invented-author", ("kite-makers",)))] == ["kites"]
    with psycopg.connect(empty_database) as db:
        assert db.execute("SELECT nextval('hive_app.oauth_grants_id_seq')").fetchone() == (2,)
    # A restored study record stays private to its learner.
    for subject, marks in (("invented-reviewer", 1), ("invented-author", 0)):
        with store.scope(Identity(subject, ("kite-makers",))) as conn:
            assert len(conn.execute("SELECT * FROM hive_app.learning_marks").fetchall()) == marks
    # A restored history stays private to its project and append-only.
    for groups, seen in (((), []), (("kite-makers",), [{"card_id": "clients/kites/memory/green-kite"}])):
        with store.scope(Identity("invented-author", groups)) as conn:
            assert conn.execute("SELECT card_id FROM hive_app.card_versions").fetchall() == seen
    for statement in ("UPDATE hive_app.card_versions SET content='x'", "DELETE FROM hive_app.card_versions",
                      "UPDATE hive_app.course_versions SET files=NULL", "DELETE FROM hive_app.course_versions"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege), psycopg.connect(target_runtime) as db:
            db.execute(statement)

    assert cli(tmp_path, empty_database, key, "restore", archive).returncode != 0
    assert snapshot(empty_database) == original


def test_backup_alarm_checks_only_complete_current_copies(tmp_path, monkeypatch):
    now = 100 * 60 * 60
    monkeypatch.setattr(backup.time, "time", lambda: now)
    directory = tmp_path / "copies"
    assert not backup.backup_late(None)
    assert backup.backup_late(directory)
    directory.mkdir()
    (directory / ".hive-backup-partial").write_bytes(b"partial")
    (directory / "hive-app-empty.dump.fernet").touch()
    (directory / "hive-app-link.dump.fernet").symlink_to(directory / ".hive-backup-partial")
    assert backup.backup_late(directory)
    finished = directory / "hive-app-finished.dump.fernet"
    finished.write_bytes(b"invented archive")
    cutoff = now - 26 * 60 * 60
    os.utime(finished, (cutoff, cutoff))
    assert backup.backup_late(directory)
    os.utime(finished, (cutoff + 1, cutoff + 1))
    assert not backup.backup_late(directory)
