"""Sprawdzanie dat, miejsc i cen z modelu z treścią strony (regresje z porównania bazy ze stronami, 30.12.2026)."""

from datetime import date

import pytest

from tests.test_agent import ev
from trackday.agents import event_scout
from trackday.agents.event_scout import EventScoutAgent, ScoutInput
from trackday.config import Settings
from trackday.llm import FakeLLM
from trackday.models import ExtractionResult
from trackday.sources import make_source
from trackday.storage.db import EventRepository
from trackday.tools.fetch import FetchResult
from trackday.tools.page_dates import find_dates, lowest_price, month_weekends, season_year

REF = date(2026, 12, 30)
D = date


def spans(text, ref=REF):
    return [(p.start, p.end) for p in find_dates(text, ref)]


@pytest.mark.parametrize("text,expected", [
    ("2027-06-21/22 Track Day", [(D(2027, 6, 21), D(2027, 6, 22))]),
    ("31 Maj – 2 Czerwiec, 2027 (Pon – Śr)", [(D(2027, 5, 31), D(2027, 6, 2))]),
    ("30.06-01.07.2027", [(D(2027, 6, 30), D(2027, 7, 1))]),
    ("PIT BIKE godz. 13.30; 9.01.27", [(D(2027, 1, 9), None)]),
    ("9 styczeń 2027\n450,00", [(D(2027, 1, 9), None)]),
    ("maj 10 - 11 Zapisz się", [(D(2027, 5, 10), D(2027, 5, 11))]),
    ("May 1-2, 2 days", [(D(2027, 5, 1), D(2027, 5, 2))]),
    ("1-3 Maja - Majówka 2028 na Kisielinie", [(D(2028, 5, 1), D(2028, 5, 3))]),
    ("30 grudnia - 2 stycznia 2027", [(D(2026, 12, 30), D(2027, 1, 2))]),
    ("10, 12 i 13 maja", [(D(2027, 5, 10), None), (D(2027, 5, 12), D(2027, 5, 13))]),
    ("Bilety 2026\n30.04\n29.06", [(D(2026, 4, 30), None), (D(2026, 6, 29), None)]),  # rok sezonu z nagłówka
    # to nie są terminy
    ("925.00zł ważna do 2027-02-08", []),
    ("cena 1.10 zł, 5.06 km, godz. 9.05, tel. 501.02.03, sesje o 13:15 / 14:15", []),
    ("Zapisy [link: https://x.example/2027-05-20-21-poznan]", []),
])
def test_find_dates(text, expected):
    assert spans(text) == expected


def test_season_year_only_when_unambiguous():
    assert season_year("Plan na sezon 2027") == 2027
    assert season_year("Sezon 2026 za nami. Terminy 2027:") is None


def run(monkeypatch, page, *events, url="https://org.example/terminy", repo=None):
    monkeypatch.setattr(event_scout, "fetch_source", lambda src, s: FetchResult(page, src.url, "text/html"))
    llm = FakeLLM(lambda system, user: ExtractionResult(events=[e.model_copy() for e in events], warnings=[],
                                                        suspicious_instructions=False))
    return EventScoutAgent(llm, settings=Settings(api_key=None), repository=repo).run(
        ScoutInput(sources=[make_source(url, organizer="Org")], reference_date=REF))


def test_year_is_corrected_from_page(monkeypatch):
    page = ('<p>maj 10 <a href="/e/199">Zapisz się</a></p><p>maj 10 - 11 <a href="/e/189">Zapisz się</a></p>')
    r = run(monkeypatch, page,
            ev(date_start="2026-05-10", date_end="2026-05-11", track="Tor Poznań", url="https://org.example/e/199"),
            ev(date_start="2026-05-10", date_end="2026-05-11", track="Tor Poznań", url="https://org.example/e/189"))
    got = {e.url[-3:]: (e.date_start, e.date_end) for e in r.events}
    assert got == {"199": (D(2027, 5, 10), None), "189": (D(2027, 5, 10), D(2027, 5, 11))}
    assert all(any("data poprawiona według strony (rok" in i for i in e.issues) for e in r.events)
    assert all("termin w przeszłości" not in e.issues for e in r.events)


def test_date_not_on_page_is_rejected(monkeypatch):
    r = run(monkeypatch, "<p>Szkolenia na torze, ul. Westerplatte 12C, Mysłowice</p>",
            ev(date_start="2026-12-30", track="Tor Mysłowice"))
    assert r.events == [] and r.sources[0].rejected_events == 1
    assert "daty 30.12.2026 nie ma na stronie" in r.sources[0].warnings[0]


def test_invented_event_is_not_moved_to_another_date(monkeypatch):
    menu = '<a href="https://org.example/terminy">TrackDay</a>'
    page = f"<p>Bilety 2027</p><p>30.04</p><p>31.08</p><p>Regulamin</p>{menu}"
    for day, html in [("2026-12-30", page), ("2026-12-30", menu + page), ("2027-02-02", menu + page)]:
        r = run(monkeypatch, html, ev(date_start=day, track="Tor Poznań", url="https://org.example/terminy"))
        assert r.events == [], (day, html)


def test_date_is_corrected_by_its_own_link(monkeypatch):
    page = '<p>10.05.2027 <a href="/e/1">Zapisz</a></p><p>24.05.2027 <a href="/e/2">Zapisz</a></p>'
    r = run(monkeypatch, page, ev(date_start="2027-05-25", track="Tor Poznań", url="https://org.example/e/2"))
    assert r.events[0].date_start == D(2027, 5, 24)


def test_date_of_another_track_is_rejected(monkeypatch):
    page = "<p>21-22.06.2027 Autodrom Most</p><p>1-2.07.2027 Tor Poznań</p>"
    r = run(monkeypatch, page, ev(date_start="2027-06-21", date_end="2027-06-22", track="Tor Poznań"),
            ev(date_start="2027-07-01", track="Tor Poznań"))
    assert [(e.date_start, e.date_end) for e in r.events] == [(D(2027, 7, 1), D(2027, 7, 2))]
    assert any("dotyczy innego toru (Autodrom Most)" in w for w in r.sources[0].warnings)


def test_tracks_outside_known_list_are_told_apart(monkeypatch):
    page = "".join(f"<p>{d}.2027<br>{t}</p>" for d, t in [
        ("3-4.05", "Silesia Ring"), ("3-5.05", "Tor Nowy"), ("28-29.06", "Tor Inny"), ("1-2.07", "Tor Poznań"),
        ("5-6.07", "Autodrom Most")])
    r = run(monkeypatch, page, ev(date_start="2027-05-03", track="Tor Nowy"),
            ev(date_start="2027-05-03", track="Silesia Ring"), ev(date_start="2027-06-28", track="Autodrom Most"),
            ev(date_start="2027-06-28", track="Tor Inny"))
    assert {e.track: e.date_end for e in r.events} == {
        "Tor Nowy": D(2027, 5, 5), "Silesia Ring": D(2027, 5, 4), "Tor Inny": D(2027, 6, 29)}
    assert any("spoza listy torów" in w for w in r.sources[0].warnings)


def test_skipped_dates_are_reported(monkeypatch):
    page = "<p>16.01.2027 Pit Bike</p><p>17.01.2027 Pit Bike</p><p>3.10.2026 Pit Bike</p>"
    r = run(monkeypatch, page, ev(date_start="2027-01-16", track="Tor Poznań"))
    w = next(w for w in r.sources[0].warnings if "bez odczytanego terminu" in w)
    assert "(1)" in w and "17.01.2027" in w and "2026" not in w  # minionych terminów nie zgłaszamy
    assert any(s.tool == "check_completeness" and not s.ok for s in r.steps)


def test_no_warning_when_everything_was_read(monkeypatch):
    r = run(monkeypatch, "<p>16.01.2027 Tor Poznań</p>", ev(date_start="2027-01-16", track="Tor Poznań"))
    assert r.sources[0].warnings == [] and all(s.ok for s in r.steps)


def test_vague_date_is_kept_with_note(monkeypatch):
    r = run(monkeypatch, "<p>W pierwszy weekend lipca 2027 torowanie, Tor Poznań</p>",
            ev(date_start="2027-07-03", track="Tor Poznań", confidence=0.5))
    assert len(r.events) == 1 and any("data przybliżona" in i for i in r.events[0].issues)


def test_noise_limit_is_not_seats_or_price(monkeypatch):
    page = ("<p>17-18.05.2027 Brno<br>Wyprzedane<br>98 db</p><p>28-29.06.2027 Oschersleben<br>98 db<br>1,855.00zł</p>"
            "<p>1-2.07.2027 Tor Poznań<br>107 db</p>")
    r = run(monkeypatch, page, ev(date_start="2027-05-17", track="Brno", seats_left=98),
            ev(date_start="2027-06-28", track="Oschersleben", seats_left=98, price=98, currency="PLN"),
            ev(date_start="2027-07-01", track="Tor Poznań", seats_left=12))
    assert [(e.seats_left, e.price) for e in r.events] == [(0, None), (None, None), (12, None)]


def test_real_seats_equal_to_noise_limit_are_kept(monkeypatch):
    r = run(monkeypatch, "<p>17.05.2027 Brno, limit 98 dB, zostało 98 miejsc, cena 98 EUR</p>",
            ev(date_start="2027-05-17", track="Brno", seats_left=98, price=98, currency="EUR"))
    assert (r.events[0].seats_left, r.events[0].price) == (98, 98)


def test_update_does_not_restore_wrong_values_from_db(monkeypatch):
    repo = EventRepository(":memory:")
    bad = ev(date_start="2027-05-17", date_end="2027-05-18", track="Brno", price=98, currency="PLN")
    run(monkeypatch, "<p>17-18.05.2027 Brno 98 zł</p>", bad, repo=repo)
    run(monkeypatch, "<p>17.05.2027 Brno, 98 db</p>", bad, repo=repo)
    [e] = repo.list_events()
    assert (e.date_end, e.price, e.price_pln) == (None, None, None)


def test_manual_text_is_checked_but_not_rejected():
    llm = FakeLLM(lambda s, u: ExtractionResult(events=[
        ev(date_start="2026-04-24", track="Tor Poznań"), ev(name="Zły", date_start="2027-08-01", track="Tor Poznań")],
        warnings=[], suspicious_instructions=False))
    src = make_source("https://www.facebook.com/org/events", organizer="Org")
    r = EventScoutAgent(llm, settings=Settings(api_key=None)).import_manual(
        src, text="Tor Poznań 24 kwietnia", reference_date=REF)
    assert [e.date_start for e in r.events] == [D(2027, 4, 24), D(2027, 8, 1)]
    assert any("sprawdź termin" in i for i in r.events[1].issues)


@pytest.mark.parametrize("text", ["Słomczyn 14.08.2027. Cena 450 zł", "Słomczyn 14.08.2027.", "Termin: 14.08.27.\nZapisy"])
def test_date_at_end_of_sentence(text):
    assert [p.start for p in find_dates(text, REF, ())] == [D(2027, 8, 14)]


@pytest.mark.parametrize("text, day", [
    ("pierwszy weekend lipca 2027", D(2027, 7, 3)), ("w drugi weekend lipca 2027", D(2027, 7, 10)),
    ("ostatni weekend maja 2027", D(2027, 5, 29)), ("First weekend of May 2027", D(2027, 5, 1)),
    ("Terminy 2028: pierwszy weekend lipca", D(2028, 7, 1)), ("pierwszy weekend lipca", D(2027, 7, 3))])
def test_month_weekends(text, day):
    assert [d for d, _ in month_weekends(text, REF)] == [day]


def test_first_weekend_is_counted_by_code(monkeypatch):
    """Przypadek B5: model podał 1 lipca (czwartek)."""
    r = run(monkeypatch, "<p>W pierwszy weekend lipca 2027 torowanie, Tor Poznań</p>",
            ev(date_start="2027-07-01", track="Tor Poznań", confidence=0.9))
    [e] = r.events
    assert (e.date_start, e.date_end, e.confidence) == (D(2027, 7, 3), None, 0.6)
    assert any("wyliczono 03.07.2027" in i for i in e.issues)


@pytest.mark.parametrize("note, text, expected", [
    ("Cena od 450 do 650 zł zależnie od grupy", None, (450, "PLN")), ("od 1 260,00 zł", None, (1260, "PLN")),
    ("od 99-149 €", None, (99, "EUR")), ("od 450 zł", "cena od 500 zł", None), ("zaliczka od 100 zł", None, None),
    ("cena wkrótce", None, None), (None, None, None), ("od 8 do 16, 450 zł", None, None)])
def test_lowest_price(note, text, expected):
    assert lowest_price(note, text) == expected


def test_price_range_from_note(monkeypatch):
    """Przypadek B2: model zapisał sam opis ceny, a data stoi na końcu zdania."""
    page = "<p>Torowanie Słomczyn 14.08.2027. Cena od 450 do 650 zł zależnie od grupy.</p>"
    r = run(monkeypatch, page, ev(date_start="2027-08-14", track="Słomczyn",
                                  price_note="Cena od 450 do 650 zł zależnie od grupy"))
    [e] = r.events
    assert (e.price, e.currency, e.price_pln) == (450, "PLN", 450) and "brak ceny" not in e.issues
