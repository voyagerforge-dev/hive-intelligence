import csv
from datetime import UTC, datetime, timedelta
from io import StringIO

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from hive.app import app_pages
from hive.app.cards import CardType, Draft
from hive.app.db import Identity, Store
from hive.app.review import Review
from hive.app.web import build_http_app
from tests.app.test_shell import Provider, csrf_from

NOW = datetime(2026, 11, 25, 12, tzinfo=UTC)
PROJECT = 'paper-lanterns'
ADMIN = Identity('organizer', ('sample-admins', 'lantern-team'))
LEAD = Identity('second-reviewer', ('lantern-team', 'second-level'), 'Kai Lake')
DUAL = Identity('dual-reviewer', ('sample-admins', 'second-level', 'lantern-team'))
AUTHOR = Identity('lantern-author', ('lantern-team',), '=Fictional Lantern Maker')


@pytest.fixture(scope='module')
def cards(database):
    store = Store(database[1], 'sample-admins')
    store.add_project(ADMIN, slug=PROJECT, name='Paper Lanterns', hive_name='Invented Fair', sign_in_group='lantern-team')
    store.add_project(ADMIN, slug='hidden', name='Private Kites', hive_name='Invented Fair', sign_in_group='kites')
    store.save_role(ADMIN, 'Second review', 'second-level')
    store.save_approval_route(ADMIN, PROJECT, ['Administrator', 'Second review'])

    def file(title, project=PROJECT, author=AUTHOR):
        return store.file_draft(author, Draft(project, CardType.MEMORY, title, title, (), None, (), None, title),
                                title, display_author=author.display_name)

    waiting = file('Paint the paper lantern handles blue')
    declined = file('Set out extra blank signs')
    approved = file('Keep spare lanterns under the table')
    private = file('Private draft', 'hidden', Identity('another-author', ('kites',)))
    blind = file('Blind draft must not appear')
    for user in (ADMIN, LEAD, AUTHOR):
        store.see_proxy_person(user)
    with psycopg.connect(database[0]) as db:
        db.execute("UPDATE hive_app.cards SET created_at=%s", (NOW - timedelta(days=2),))
        db.execute("UPDATE hive_app.cards SET status='declined', decline_reason='already_known' WHERE id=%s", (declined,))
        db.execute("UPDATE hive_app.cards SET status='approved', review_level=2 WHERE id=%s", (approved,))
        db.execute("UPDATE hive_app.cards SET review_level=2, level_since=%s WHERE id=%s", (NOW - timedelta(hours=3), waiting))
        db.execute("UPDATE hive_app.cards SET blind_kind='decoy' WHERE id=%s", (blind,))
        db.execute("UPDATE hive_app.seen_people SET last_pull_at=%s,last_pull_platform='Fixture' WHERE subject=%s",
                   (NOW - timedelta(minutes=60), LEAD.subject))
        db.execute("INSERT INTO hive_app.review_clarifications VALUES (%s,%s,2,%s,%s,%s)",
                   (PROJECT, waiting, NOW - timedelta(hours=1), LEAD.subject,
                    Jsonb([{'submitter_id': AUTHOR.subject, 'card_content_display_name': AUTHOR.display_name}])))
        for card_id, level, reviewer, action, state, seconds in (
            (waiting, 1, ADMIN, 'approve', 'applied', 45),
            (declined, 1, ADMIN, 'decline', 'applied', 1200),
            (approved, 2, LEAD, 'approve', 'applied', 75),
            (approved, 2, ADMIN, 'approve', 'undone', 10),
        ):
            decided = NOW - timedelta(hours=4 if card_id == waiting else 2)
            db.execute("""INSERT INTO hive_app.approval_decisions
                (project_slug,card_id,level,subject,display_name,action,status,decided_at,opened_at,level_since,first_pull_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                       (PROJECT, card_id, level, reviewer.subject, reviewer.display_name or 'Fixture Organizer',
                        action, state, decided, decided - timedelta(seconds=seconds),
                        decided - timedelta(hours=2), decided - timedelta(hours=1)))
    return {'waiting': waiting, 'declined': declined, 'approved': approved, 'blind': blind, 'private': private}


@pytest.fixture
def signed_in(settings, monkeypatch):
    provider = Provider(settings, monkeypatch)
    monkeypatch.setattr(app_pages, 'clock', lambda _: NOW)

    def sign_in(client, user):
        provider.overrides = {'sub': user.subject, 'name': user.display_name or user.subject}
        provider.sign_in(client, list(user.groups))

    with TestClient(build_http_app(settings), base_url=settings.public_origin, follow_redirects=False) as client:
        yield client, lambda user: sign_in(client, user)


def test_notes_and_review_reports_use_the_existing_records(settings, database, cards, signed_in):
    browser, sign_in = signed_in
    assert browser.get('/overview/decisions').headers['location'] == '/login'
    sign_in(LEAD)
    notes = browser.get('/notes')
    assert notes.status_code == 200
    assert 'Decide in your assistant' in notes.text
    assert 'Waiting for clarification' in notes.text
    assert '3h waiting' in notes.text
    assert 'Already known' in notes.text and 'already_known' not in notes.text
    assert 'Decline reason: Already known' in browser.get(f"/memos/{cards['declined']}").text
    assert AUTHOR.display_name in notes.text
    assert 'Blind draft must not appear' not in notes.text
    assert 'Private draft' not in notes.text
    assert 'Set out extra blank signs' in notes.text
    assert 'Paint the paper lantern' not in browser.get('/notes?level=1').text
    detail = browser.get(f"/memos/{cards['waiting']}").text
    assert f'Clarification requested from {AUTHOR.display_name}' in detail
    assert 'Fixture Organizer' in detail and 'Approval trail' in detail
    assert browser.post(f"/memos/{cards['waiting']}").status_code == 405
    assert browser.get(f"/memos/{cards['blind']}").status_code == 404
    assert browser.get(f"/memos/{cards['private']}").status_code == 404
    assert browser.get('/projects/hidden/overview').status_code == 404

    report = app_pages.overview(Store(database[1], settings.admin_group), LEAD, PROJECT)
    assert report['daily'][NOW.date()] == [2, 1]
    assert report['typical'] == 60 and report['interrupted'] == 1
    assert report['requests']['total'] == 1 and report['requests']['decided'] == 0
    assert report['current_cards'][0]['current_cards'] == 1
    assert report['levels'][1]['reach_seconds'] == report['levels'][1]['after_reach_seconds'] == 3600
    assert report['reach'] == {'pulled': 1, 'digest_only': 0, 'unreached': 1, 'day': NOW.date()}
    assert report['summary']['waiting'] == 2
    assert report['summary']['by_level'][0]['waiting'] == 1
    overview = browser.get(f'/projects/{PROJECT}/overview')
    assert overview.status_code == 200
    assert '1m</strong>' in overview.text and '1 interrupted' in overview.text
    decisions = browser.get('/overview/decisions?slowest=true').text
    assert 'Interrupted' in decisions and '(undone)' in decisions
    assert '(undone)' not in browser.get(f'/overview/decisions?day={NOW.date()}').text
    with psycopg.connect(database[0]) as db:
        assert db.execute('SELECT count(*) FROM hive_app.review_sends').fetchone() == (0,)
        assert db.execute('SELECT count(*) FROM hive_app.approval_decisions').fetchone() == (4,)
        assert db.execute('SELECT last_pull_at FROM hive_app.seen_people WHERE subject=%s', (LEAD.subject,)).fetchone() == (
            NOW - timedelta(minutes=60),)
    # The connector and web share the waiting summary, but only the connector records the pull.
    review = Review(Store(database[1], settings.admin_group), 'fixture-secret', '/notes')
    connector = review.tasks(DUAL, counts_only=True, project=PROJECT)
    assert connector['waiting'] == report['summary']['waiting'] == 2
    assert [(r['level'], r['waiting']) for r in connector['by_level']] == [
        (r['level'], r['waiting']) for r in report['summary']['by_level']]
    assert connector['waiting_for_clarification']['count'] == report['summary']['waiting_for_clarification']['count']
    assert 'Blind draft must not appear' not in browser.get(f'/projects/{PROJECT}/overview').text


def test_only_workspace_administrators_see_the_backup_alarm(settings, cards, tmp_path, monkeypatch):
    settings.backup_dir = tmp_path
    provider = Provider(settings, monkeypatch)
    alarm = 'No encrypted backup from the past 26 hours was found.'
    with TestClient(build_http_app(settings), base_url=settings.public_origin, follow_redirects=False) as browser:
        assert browser.get('/overview').status_code == 303
        provider.overrides = {'sub': LEAD.subject}
        provider.sign_in(browser, list(LEAD.groups))
        member_overview = browser.get('/overview')
        assert member_overview.status_code == 200 and alarm not in member_overview.text
        browser.cookies.clear()
        provider.overrides = {'sub': ADMIN.subject}
        provider.sign_in(browser, list(ADMIN.groups))
        assert alarm in browser.get('/overview').text
        project_overview = browser.get(f'/projects/{PROJECT}/overview')
        assert project_overview.status_code == 200 and alarm not in project_overview.text
        (tmp_path / 'hive-app-invented.dump.fernet').write_bytes(b'invented archive')
        assert alarm not in browser.get('/overview').text


def test_plain_members_see_complete_counts_but_only_the_decisions_they_can_read(settings, database, cards, signed_in):
    browser, sign_in = signed_in
    member = Identity('other-member', ('lantern-team',), 'Plain Member')
    store = Store(database[1], settings.admin_group)
    assert app_pages.overview(store, member, PROJECT)['daily'][NOW.date()] == [2, 1]
    assert app_pages.overview(store, member, PROJECT)['summary']['waiting'] == 2
    sign_in(member)
    overview = browser.get(f'/projects/{PROJECT}/overview')
    assert overview.status_code == 200
    assert 'Set out extra blank signs' not in overview.text and 'Blind draft must not appear' not in overview.text
    decisions = browser.get('/overview/decisions').text
    assert 'Keep spare lanterns under the table' in decisions
    assert 'Set out extra blank signs' not in decisions
    assert browser.get('/projects/hidden/overview').status_code == 404


def test_reviewers_reached_is_not_counted_on_weekends(settings, database, cards, signed_in, monkeypatch):
    browser, sign_in = signed_in
    monkeypatch.setattr(app_pages, 'clock', lambda _: datetime(2026, 11, 28, 12, tzinfo=UTC))
    assert app_pages.overview(Store(database[1], settings.admin_group), LEAD, PROJECT)['reach'] is None
    sign_in(LEAD)
    assert 'Not counted on weekends' in browser.get(f'/projects/{PROJECT}/overview').text


def test_reviewers_reached_keeps_finished_work_on_a_working_day(settings, database, cards, monkeypatch):
    friday = datetime(2026, 11, 27, tzinfo=UTC)
    monkeypatch.setattr(app_pages, 'clock', lambda _: friday + timedelta(hours=12))
    with psycopg.connect(database[0], autocommit=True) as db:
        db.execute("UPDATE hive_app.seen_people SET last_pull_at=%s,last_pull_platform='Fixture' WHERE subject=%s", (friday + timedelta(hours=10), LEAD.subject))
        db.execute("UPDATE hive_app.seen_people SET last_pull_at=%s,last_pull_platform='Fixture' WHERE subject=%s", (friday + timedelta(hours=9), AUTHOR.subject))
        db.execute("""INSERT INTO hive_app.approval_decisions
            (project_slug,card_id,level,subject,display_name,action,status,decided_at,opened_at,level_since)
            VALUES (%s,%s,2,%s,'Finished Reviewer','approve','applied',%s,%s,%s)""",
                   (PROJECT, cards['declined'], AUTHOR.subject, friday + timedelta(hours=9, minutes=30),
                    friday + timedelta(hours=9, minutes=29), friday + timedelta(hours=8)))
    try:
        report = app_pages.overview(Store(database[1], settings.admin_group), LEAD, PROJECT)
        assert report['reach'] == {'pulled': 2, 'digest_only': 0, 'unreached': 1, 'day': friday.date()}
    finally:
        with psycopg.connect(database[0], autocommit=True) as db:
            db.execute('DELETE FROM hive_app.approval_decisions WHERE subject=%s', (AUTHOR.subject,))
            db.execute('UPDATE hive_app.seen_people SET last_pull_at=%s WHERE subject=%s',
                       (NOW - timedelta(minutes=60), LEAD.subject))
            db.execute('UPDATE hive_app.seen_people SET last_pull_at=NULL, last_pull_platform=NULL WHERE subject=%s', (AUTHOR.subject,))


def test_reviewers_reached_counts_a_digest_send_only_without_a_pull(settings, database, cards, monkeypatch):
    monkeypatch.setattr(app_pages, 'clock', lambda _: NOW)
    with psycopg.connect(database[0], autocommit=True) as db:
        for person, sent in ((ADMIN, NOW - timedelta(hours=3)), (LEAD, NOW - timedelta(hours=4)),
                             (AUTHOR, NOW - timedelta(hours=5))):
            db.execute('INSERT INTO hive_app.digest_log (subject, local_day, claimed_at, sent_at) VALUES (%s,%s,%s,%s)',
                       (person.subject, NOW.date(), sent, sent))
        db.execute('INSERT INTO hive_app.digest_log (subject, local_day, claimed_at, sent_at) VALUES (%s,%s,%s,%s)',
                   (ADMIN.subject, NOW.date() - timedelta(days=1), NOW - timedelta(days=1), NOW - timedelta(days=1)))
    try:
        report = app_pages.overview(Store(database[1], settings.admin_group), LEAD, PROJECT)
        assert report['reach'] == {'pulled': 1, 'digest_only': 1, 'unreached': 0, 'day': NOW.date()}
    finally:
        with psycopg.connect(database[0], autocommit=True) as db:
            db.execute('DELETE FROM hive_app.digest_log')


def test_unpaused_wait_stops_at_the_first_clarification_request(settings, database, cards):
    with psycopg.connect(database[0], autocommit=True) as db:
        db.execute("UPDATE hive_app.approval_decisions SET clarification_at=%s WHERE card_id=%s AND subject=%s AND status='applied'",
                   (NOW - timedelta(hours=3), cards['approved'], LEAD.subject))
        for asked in (NOW - timedelta(hours=3, minutes=30), NOW - timedelta(hours=3)):
            db.execute("INSERT INTO hive_app.review_clarifications VALUES (%s,%s,2,%s,%s,%s)",
                       (PROJECT, cards['approved'], asked, LEAD.subject, Jsonb([])))
    try:
        with Store(database[1], settings.admin_group).scope(LEAD) as conn:
            rows = app_pages.decision_rows(conn, [PROJECT])
        row = next(r for r in rows if r['card_id'] == cards['approved'] and r['status'] == 'applied')
        assert row['wait_seconds'] == 7200
        assert row['unpaused_seconds'] == 1800
    finally:
        with psycopg.connect(database[0], autocommit=True) as db:
            db.execute("DELETE FROM hive_app.review_clarifications WHERE card_id=%s", (cards['approved'],))
            db.execute("UPDATE hive_app.approval_decisions SET clarification_at=NULL WHERE card_id=%s", (cards['approved'],))


@pytest.mark.parametrize(('seconds', 'label'), [(0, '0s'), (3120, '52m'), (7200, '2h'),
                                                 (172800, '2d'), (5400, '1h 30m'), (2757, '45m 57s')])
def test_duration_labels(seconds, label):
    assert app_pages.duration(seconds) == label


def test_contributor_access_export_and_preference(cards, signed_in):
    browser, sign_in = signed_in
    directory = '/overview/contributors'
    profile = f'{directory}/{app_pages.contributor_key(AUTHOR.subject)}'
    export = f'{directory}.csv'
    sign_in(Identity('another-viewer', ('lantern-team',)))
    assert AUTHOR.display_name not in browser.get(directory).text
    assert browser.get(profile).status_code == 404
    assert AUTHOR.display_name in browser.get('/notes').text
    assert profile not in browser.get('/notes').text
    assert browser.post('/settings/contributors', data={'csrf': 'irrelevant', 'enabled': 'false'}).status_code == 404
    browser.cookies.clear()
    sign_in(AUTHOR)
    assert browser.get(profile).status_code == 200
    browser.cookies.clear()
    sign_in(ADMIN)
    assert AUTHOR.display_name in browser.get(directory).text
    page = browser.get(profile)
    assert 'Filed cards' in page.text and 'Keep spare lanterns under the table' in page.text
    assert 'Decline reason: Already known' in page.text and 'already_known' not in page.text
    response = browser.get(export)
    assert 'attachment' in response.headers['Content-Disposition']
    assert list(csv.reader(StringIO(response.text)))[1] == [f"'{AUTHOR.display_name}", 'Paper Lanterns', '1', '1', '1']
    settings = browser.get('/settings')
    assert browser.post('/settings/contributors', data={'csrf': 'wrong', 'enabled': 'false'}).status_code == 403
    csrf = csrf_from(settings)
    assert browser.post('/settings/contributors', data={'csrf': csrf, 'enabled': 'false'}).status_code == 303
    for path in (directory, profile, export):
        assert browser.get(path).status_code == 404
    notes = browser.get('/notes').text
    assert AUTHOR.display_name in notes and profile not in notes
    assert browser.post('/settings/contributors', data={'csrf': csrf, 'enabled': 'true'}).status_code == 303
    assert browser.get(profile).status_code == 200
