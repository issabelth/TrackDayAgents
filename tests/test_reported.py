"""Zgłaszanie błędnego terminu przez użytkownika („do weryfikacji”)."""

import sqlite3
from datetime import date

from trackday.models import TrackDayEvent
from trackday.storage.db import EventRepository
from trackday.views import chip_label, group_by_day


def event(eid="a", day=date(2027, 7, 5), **kw):
    return TrackDayEvent(id=eid, name="Track day", date_start=day, track="Autodrom Most", organizer="Org",
                         url="https://org.example/x", source_id="s", **kw)


def test_report_survives_next_search_and_can_be_undone():
    repo = EventRepository(":memory:")
    repo.upsert_events([event(), event("b", date(2027, 8, 6))])
    repo.set_reported("a", True)
    repo.upsert_events([event(price=1670, currency="PLN", price_pln=1670)])  # kolejne wyszukiwanie
    [e] = repo.list_events(only_reported=True)
    assert e.id == "a" and e.price == 1670 and e.reported_at and repo.get_event("a").reported_at
    assert len(repo.list_events()) == 2 and repo.get_event("b").reported_at is None

    repo.set_reported("a", False)
    assert repo.list_events(only_reported=True) == [] and repo.get_event("a").reported_at is None


def test_reported_event_is_marked_in_views():
    repo = EventRepository(":memory:")
    repo.upsert_events([event()])
    [plain] = group_by_day(repo.list_events())
    assert "weryfikacji" not in plain.label() and "flag" not in chip_label(plain, "blue")
    repo.set_reported("a", True)
    [d] = group_by_day(repo.list_events())
    assert "do weryfikacji" in d.label() and "flag" in chip_label(d, "blue")
    assert "do weryfikacji" in d.rows[0]["Uwagi"]


def test_database_from_older_version_gets_the_column(tmp_path):
    path = tmp_path / "old.db"
    EventRepository(path).upsert_events([event()])
    with sqlite3.connect(path) as c:
        c.execute("ALTER TABLE events DROP COLUMN reported_at")
    c.close()
    repo = EventRepository(path)
    repo.set_reported("a", True)
    assert repo.get_event("a").reported_at
