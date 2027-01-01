"""Zgłaszanie błędnego terminu przez użytkownika („do weryfikacji”)."""

import sqlite3
from datetime import date, datetime

import pytest

from trackday.models import ScoutReport, SourceReport, TrackDayEvent, TrackDef
from trackday.storage.db import EventRepository
from trackday.tools.normalize import build_tracks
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


# ---------------------------------------------------------------- usuwanie i poprawianie
def report_of(*events):
    return ScoutReport(run_id="r", started_at=datetime.now(), model="m", reference_date=date(2027, 1, 1),
                       events=list(events), sources=[SourceReport(source_id="s", source_name="S")])


def test_deleted_event_does_not_come_back_with_next_search():
    repo = EventRepository(":memory:")
    repo.upsert_events([event(), event("b", date(2027, 8, 6))])
    repo.set_reported("a", True)
    repo.set_deleted("a", True)
    report = report_of(event(), event("b", date(2027, 8, 6)))
    res = repo.save_run(report)
    assert (res.added, res.updated, res.skipped) == (0, 1, 1)
    assert [e.id for e in report.events] == ["b"] == [e.id for e in repo.list_events()]
    assert repo.get_event("a") is None and repo.distinct("track") == ["Autodrom Most"]
    assert repo.get_event("b").missing_since is None

    assert [e.id for e in repo.list_events(deleted=True)] == ["a"]
    repo.set_deleted("a", False)
    assert repo.get_event("a").reported_at  # wraca w takim stanie, w jakim był


def test_deleted_event_does_not_hide_another_session_of_that_day():
    repo = EventRepository(":memory:")
    repo.upsert_events([event("rano", start_time="09:00"), event("pop", start_time="14:00")])
    repo.set_deleted("rano", True)
    repo.upsert_events([event("rano", start_time="09:00"), event("pop", start_time="14:00")])
    assert [e.start_time for e in repo.list_events()] == ["14:00"]


def test_event_added_by_hand_returns_after_deletion():
    repo = EventRepository(":memory:")
    repo.upsert_events([event()])
    repo.set_reported("a", True)
    repo.set_deleted("a", True)
    repo.upsert_events([event("x").model_copy(update={"source_id": "manual:s"})])
    [e] = repo.list_events()
    assert e.id == "a" and e.reported_at is None


def test_correction_survives_next_search():
    repo = EventRepository(":memory:")
    repo.upsert_events([event(price=100, currency="EUR", price_pln=430, seats_left=5)])
    repo.set_reported("a", True)
    repo.correct_event("a", {"date_start": date(2027, 7, 12), "date_end": date(2027, 7, 13), "price": 120.0,
                             "currency": "EUR", "price_pln": 516.0, "seats_left": 3})
    assert repo.get_event("a").reported_at is None
    # agent znowu czyta ze strony stare (błędne) dane, a potem już poprawne
    for day in (date(2027, 7, 5), date(2027, 7, 12)):
        res = repo.save_run(report_of(event(day=day, price=100, currency="EUR", price_pln=430, seats_left=1)
                                      .model_copy(update={"name": "Nowa nazwa"})))
        [e] = repo.list_events()
        assert (res.added, res.updated) == (0, 1) and e.missing_since is None
        assert (e.date_start, e.date_end, e.price, e.price_pln) == (date(2027, 7, 12), date(2027, 7, 13), 120, 516)
        assert e.seats_left == 1 and e.name == "Nowa nazwa"  # niepoprawiane pola są aktualizowane
    assert [e.id for e in repo.list_events(date_from=date(2027, 7, 10))] == ["a"]


def test_second_correction_keeps_the_first_and_wrong_dates_are_rejected():
    repo = EventRepository(":memory:")
    repo.upsert_events([event()])
    repo.correct_event("a", {"name": "Inna"})
    repo.correct_event("a", {"start_time": "09:00"})
    with pytest.raises(ValueError):
        repo.correct_event("a", {"date_end": date(2027, 7, 1)})
    repo.upsert_events([event()])
    [e] = repo.list_events()
    assert (e.name, e.start_time, e.date_end) == ("Inna", "09:00", None)


def test_corrected_track_follows_the_track_list():
    repo = EventRepository(":memory:")
    repo.upsert_events([event()])
    repo.correct_event("a", {"track": "Poznań", "track_known": False, "lat": None, "lon": None})
    repo.relink_tracks(build_tracks([TrackDef(name="Tor Poznań", lat=52.4, lon=16.8, aliases=["Poznań"])]))
    repo.upsert_events([event()])
    [e] = repo.list_events()
    assert (e.track, e.track_known, e.lat) == ("Tor Poznań", True, 52.4)
