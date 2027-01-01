"""Narzędzia Strażnika Miejsc: odczyt miejsc ze strony, próg, tempo ubywania, baza obserwowanych."""

import json
from datetime import date, datetime, timedelta

import pytest

from trackday.config import SAMPLES_DIR
from trackday.evaluation import golden_as_events
from trackday.models import EventVariant, SeatAlert, TrackDayEvent, WatchItem
from trackday.storage.db import EventRepository
from trackday.tools.seats import (alert_kind, choice_label, match_group, read_seats, seat_state, seat_trend,
                                  seats_in_text, total_seats)

REF = date(2026, 11, 14)
T0 = datetime(2027, 5, 1, 12)
PAGES = {"MotoTor Events": "mototor_events.html", "Speed Academy": "speed_academy.html",
         "Track Riders Club": "track_riders_club.html"}


def shop_page(*variants: tuple[str, int | None]) -> str:
    """Strona sklepu WooCommerce z wariantami (grupa, liczba miejsc; 0 = brak w magazynie)."""
    data = [{"attributes": {"attribute_poziom": g}, "display_price": 450, "is_in_stock": n != 0,
             "availability_html": f"<p>{n} w magazynie</p>" if n else ""} for g, n in variants]
    return f"<form class='variations_form' data-product_variations='{json.dumps(data)}'></form>"


def event(**kw) -> TrackDayEvent:
    base = dict(id="e1", name="Torowanie", date_start=date(2027, 6, 12), track="Tor Poznań", organizer="X",
                url="https://x.example/e1", source_id="s")
    return TrackDayEvent(**(base | kw))


@pytest.mark.parametrize("text, seats", [
    ("Pozostały 4 miejsca", 4), ("Wolnych miejsc: 9", 9), ("zostało jeszcze 7 miejsc.", 7), ("wolnych miejsc 15.", 15),
    ("zostały ostatnie 3 miejsca!", 3), ("mamy 10 wolnych miejsc", 10), ("WYPRZEDANE", 0), ("Brak miejsc", 0),
    ("5 spots left", 5), ("Ostatnie miejsca!", None), ("80% or more booked", None), ("690 zł, start 8:00", None),
    ("pula 40 miejsc", None), ("18 / 45", None)])
def test_seats_in_text(text, seats):
    assert seats_in_text(text).seats_left == seats


def test_note_and_total():
    assert seats_in_text("Less than 30% booked").note == "Less than 30% booked"
    r = seats_in_text("690 zł | 18 / 45", per_total=True)
    assert (r.seats_left, r.seats_total) == (18, 45)


def test_sample_pages_match_golden_set():
    """Kod odczytuje ze stron przykładowych te same liczby miejsc, co zestaw wzorcowy odczytany ręcznie."""
    checked = 0
    for e in golden_as_events():
        r = read_seats((SAMPLES_DIR / PAGES[e.organizer]).read_text(encoding="utf-8"), e, REF)
        if r.found and r.seats_left is not None:
            assert r.seats_left == e.seats_left, e
            checked += 1
    assert checked >= 15


def test_read_variants_and_missing_event():
    r = read_seats(shop_page(("Żółta", 6), ("Zielona", 0)), event(), REF)
    assert r.found and r.seats_left == 6 and [v.seats_left for v in r.variants] == [6, 0]
    assert not read_seats("<p>12.07.2027 Tor Poznań, zostało 5 miejsc</p>", event(), REF).found
    # formularz wariantów zniknął: nie czytamy liczby z tekstu
    old = event(variants=[EventVariant(group="Żółta", seats_left=6)])
    assert not read_seats("<p>12.06.2027 Tor Poznań, zostało 5 miejsc</p>", old, REF).found


def test_total_unknown_when_one_variant_has_no_number():
    assert total_seats([EventVariant(seats_left=3), EventVariant(seats_left=None)]) is None
    assert choice_label(EventVariant(options={"Motocykl": "własny"})) == "Motocykl: własny"


def test_threshold_three():
    assert [seat_state(n, 3) for n in (None, 0, 2, 3)] == ["brak_danych", "wyprzedane", "malo", "wolne"]


@pytest.mark.parametrize("before, now, kind", [
    (None, 2, "malo"), (None, 3, None), (5, 2, "malo"), (2, 2, None), (2, 1, "malo"), (1, 2, None), (2, 0, "wyprzedane"),
    (0, 0, None), (0, 4, "zwolnione"), (5, None, None)])
def test_alert_only_on_change(before, now, kind):
    assert alert_kind(before, now, 3) == kind


def test_trend():
    day = date(2027, 6, 12)
    t = seat_trend([(T0, 20), (T0 + timedelta(days=2), None), (T0 + timedelta(days=5), 10)], day)
    assert (t.kind, t.per_day, t.readings) == ("ubywa", 2.0, 2) and t.sold_out_on == date(2027, 5, 11)
    assert seat_trend([(T0, 20), (T0 + timedelta(hours=3), 10)], day).kind == "za_malo_danych"
    assert seat_trend([(T0, 5), (T0 + timedelta(days=3), 8)], day).kind == "przybywa"
    # wyprzedanie dopiero po terminie - bez daty
    assert seat_trend([(T0, 40), (T0 + timedelta(days=10), 39)], day).sold_out_on is None
    assert seat_trend([], day).readings == 0


@pytest.mark.parametrize("wanted, label, ok", [
    ("żółtej", "Sesja popołudniowa · Żółta - średniozaawansowani", True), ("żółta", "Zielona - początkujący", False),
    ("A", "A", True), ("grupa B", "A", False), ("zaawansowani", "Żółta - średniozaawansowani", False)])
def test_match_group(wanted, label, ok):
    assert match_group(wanted, label) is ok


def test_watchlist_alerts_and_history_in_db():
    repo = EventRepository(":memory:")
    repo.upsert_events([event(variants=[EventVariant(group="A", seats_left=4)], seats_left=4)])
    eid = repo.list_events()[0].id
    repo.record_seats(eid, 2, [EventVariant(group="A", seats_left=2)], at=datetime.now() + timedelta(days=1))
    assert [n for _, n in repo.choice_history(eid, "A")] == [4, 2] == [n for _, n in repo.choice_history(eid)]
    assert repo.get_event(eid).seats_left == 2 and repo.get_event(eid).name == "Torowanie"

    repo.watch(WatchItem(event_id=eid, choice="A", threshold=5, last_seats=4))
    repo.watch(WatchItem(event_id=eid, choice="A", threshold=3))
    assert [(w.choice, w.threshold) for w in repo.list_watched()] == [("A", 3)]
    repo.add_alert(SeatAlert(event_id=eid, choice="A", kind="malo", seats_left=2, threshold=3))
    assert len(repo.list_alerts(unread_only=True)) == 1
    repo.mark_alerts_read()
    assert not repo.list_alerts(unread_only=True) and len(repo.list_alerts()) == 1
    repo.set_deleted(eid, True)
    assert repo.list_watched() == []
