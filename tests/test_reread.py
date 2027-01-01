"""Drugie czytanie: terminy, których daty są na stronie, a których model nie zwrócił za pierwszym razem."""

from datetime import date

from tests.test_agent import ev
from trackday.agents import event_scout
from trackday.agents.event_scout import EventScoutAgent, ScoutInput
from trackday.config import PROJECT_ROOT, Settings
from trackday.llm import FakeLLM, LLMError
from trackday.models import ExtractionResult
from trackday.sources import make_source
from trackday.tools.fetch import FetchError, FetchResult
from trackday.tools.html_clean import html_to_text
from trackday.tools.page_dates import PageDates, price_in_block

REF = date(2026, 12, 30)
FIRST = ev(date_start="2027-06-21", track="Tor Poznań", price=1090, currency="PLN")
LISTING = """<p>2027-06-21 Track Day Tor Poznań <a href="/p/poznan">Zapisz</a></p>
<p>2027-01-16 Trening Pit Bike <a href="/p/pit-16">Zapisz</a></p>"""
DETAIL = """<h1>2027-01-16 Trening Pit Bike</h1><p>Hala w Chojnicach, od 249 zł</p>
<h2>Podobne produkty</h2><p>2027-06-21 Track Day Tor Poznań</p>"""


def run(monkeypatch, second, listing=LISTING, detail=DETAIL, first=(FIRST,)):
    """``second`` - odpowiedź modelu w drugim czytaniu (lista wydarzeń albo wyjątek)."""
    fetched = []

    def fake_fetch(url, settings, robots=None):
        fetched.append(url)
        if isinstance(detail, Exception):
            raise detail
        return FetchResult(detail, url, "text/html")

    def responder(system, user):
        if "Poniższy fragment dotyczy terminu" not in user:
            return ExtractionResult(events=list(first), warnings=[], suspicious_instructions=False)
        if isinstance(second, Exception):
            raise second
        return ExtractionResult(events=[e.model_copy() for e in second], warnings=[], suspicious_instructions=False)

    monkeypatch.setattr(event_scout, "fetch_source", lambda src, s: FetchResult(listing, src.url, "text/html"))
    monkeypatch.setattr(event_scout, "fetch_url", fake_fetch)
    llm = FakeLLM(responder)
    src = make_source("https://org.example/terminy", organizer="Org")
    report = EventScoutAgent(llm, settings=Settings(api_key=None, crawl_delay_s=0)).run(
        ScoutInput(sources=[src], reference_date=REF))
    return report, llm, fetched


def test_place_is_read_from_event_page(monkeypatch):
    r, llm, fetched = run(monkeypatch, [ev(date_start="2027-01-16", track="Hala Chojnice", price=249, currency="PLN")])
    assert fetched == ["https://org.example/p/pit-16"]  # tylko podstrona pominiętego terminu
    asked = llm.calls[1][1]
    assert "Chojnicach" in asked and "Poznań" not in asked  # bez „podobnych produktów”
    e = r.events[0]
    assert (e.date_start, e.track, e.price, e.url) == (date(2027, 1, 16), "Hala Chojnice", 249, fetched[0])
    assert "odczytano w drugim czytaniu strony" in e.issues
    assert len(r.events) == 2 and r.sources[0].warnings == []


def test_long_list_is_reread_by_excerpt(monkeypatch):
    listing = "<p>21.06.2027 Tor Poznań</p><p>5-6.07.2027 Autodrom Most, 1670 zł</p><p>6-8.08.2027 Autodrom Most, 2506 zł</p>"
    r, llm, fetched = run(monkeypatch, [ev(date_start="2027-08-06", date_end="2027-08-08", track="Autodrom Most",
                                           price=2506, currency="PLN")], listing,
                          first=(FIRST, ev(date_start="2027-07-05", date_end="2027-07-06", track="Autodrom Most")))
    assert fetched == [] and len(llm.calls) == 2
    asked = llm.calls[1][1]
    assert "2506" in asked and "1670" not in asked  # model widzi tylko ten jeden termin
    assert [e.date_start for e in r.events] == [date(2027, 6, 21), date(2027, 7, 5), date(2027, 8, 6)]


PRICES = "<p>5-6.07.2027 Autodrom Most, 101 db, 1,670.00zł</p><p>10.07.2027 Brno 900 zł</p><p>12.07.2027 Brno 950 zł</p>" \
         "<p>14.07.2027 Brno od 450 do 650 zł</p><p>6-8.08.2027 Autodrom Most, 2,506.00zł</p>"


def priced(day, price, track="Brno", end=None):
    return ev(date_start=day, date_end=end, track=track, price=price, currency="PLN")


FOREIGN = (priced("2027-07-05", 2506, "Autodrom Most", "2027-07-06"), priced("2027-07-10", 900),
           priced("2027-07-12", 950), priced("2027-07-14", 450), priced("2027-08-06", 2506, "Autodrom Most", "2027-08-08"))


def test_price_of_another_event_is_reread(monkeypatch):
    r, llm, _ = run(monkeypatch, [priced("2027-07-05", 1670, "Autodrom Most", "2027-07-06")], PRICES, first=FOREIGN)
    assert len(llm.calls) == 2  # tylko jeden termin czytany ponownie
    assert [(e.price, e.price_pln) for e in r.events] == [(p, p) for p in (1670, 900, 950, 450, 2506)]
    assert any("cena poprawiona" in i for i in r.events[0].issues) and r.sources[0].warnings == []


def test_price_that_cannot_be_confirmed_is_dropped(monkeypatch):
    for second in ([priced("2027-07-05", 2506, "Autodrom Most", "2027-07-06")], LLMError("brak modelu")):
        r, _, _ = run(monkeypatch, second, PRICES, first=FOREIGN)
        assert [e.price for e in r.events] == [None, 900, 950, 450, 2506]
        assert any("nie udało się odczytać ceny" in w for w in r.sources[0].warnings)


def test_price_above_date_is_not_questioned(monkeypatch):
    page = "<p>600 zł</p><p>10.07.2027 Brno</p><p>700 zł</p><p>12.07.2027 Brno</p><p>800 zł</p><p>14.07.2027 Brno</p>"
    r, llm, _ = run(monkeypatch, [], page, first=(priced("2027-07-10", 600), priced("2027-07-12", 700),
                                                  priced("2027-07-14", 800)))
    assert [e.price for e in r.events] == [600, 700, 800] and len(llm.calls) == 1


def test_price_in_block_formats():
    for text, price in [("1,222.00zł", 1222), ("1 260,00 zł", 1260), ("289 EUR", 289), ("249,00\nzł", 249), ("€ 199", 199),
                        ("od 450 do 650 zł", 450)]:
        assert price_in_block(text, price) is True, text
        assert price_in_block(text, 98) is False
    assert price_in_block("98 db, 950 zł", 98) is False and price_in_block("bez ceny", 98) is None


def test_one_day_event_is_not_hidden_by_two_day_one(monkeypatch):
    listing = "<p>maj 10 <a href='/e/199'>Zapisz</a></p><p>maj 10 - 11 <a href='/e/189'>Zapisz</a></p>"
    r, llm, _ = run(monkeypatch, [ev(date_start="2027-05-10", track="Tor Poznań")], listing, detail=FetchError("404"),
                    first=(ev(date_start="2027-05-10", date_end="2027-05-11", track="Tor Poznań",
                              url="https://org.example/e/189"),))
    assert len(llm.calls) == 2
    assert {e.date_end for e in r.events} == {None, date(2027, 5, 11)}


def test_wrong_date_from_second_reading_is_not_saved(monkeypatch):
    r, _, _ = run(monkeypatch, [ev(date_start="2027-06-21", track="Hala Chojnice")])
    assert len(r.events) == 1
    assert any("bez odczytanego terminu (1)" in w for w in r.sources[0].warnings)


def test_errors_in_second_reading_keep_first_results(monkeypatch):
    for kw in ({"second": LLMError("brak modelu")}, {"second": [], "detail": FetchError("404")}):
        r, _, _ = run(monkeypatch, **kw)
        assert r.sources[0].ok and len(r.events) == 1
        assert any("16.01.2027" in w for w in r.sources[0].warnings)


def test_no_second_reading_when_page_has_no_events(monkeypatch):
    r, llm, fetched = run(monkeypatch, [ev(date_start="2027-06-21", track="Tor Poznań")], first=())
    assert r.events == [] and len(llm.calls) == 1 and fetched == []


OWN = """<p>2027-06-21 Tor Poznań <a href="/p/a">Zapisz</a></p><p>2027-07-05 Autodrom Most <a href="/p/b">Zapisz</a></p>"""
OWN_EVENTS = (FIRST, ev(date_start="2027-07-05", track="Autodrom Most"))
FRIENDS = '<p>Nasi znajomi organizują torowanie na Silesia Ring 22.05.2027 - <a href="%s">szczegóły</a></p>'


def test_event_of_another_organizer_is_not_reread(monkeypatch):
    r, llm, fetched = run(monkeypatch, [ev(date_start="2027-05-22", track="Silesia Ring")],
                          OWN + FRIENDS % "https://inny.example/22-05", first=OWN_EVENTS)
    assert len(llm.calls) == 1 and fetched == [] and len(r.events) == 2
    warnings = r.sources[0].warnings
    assert len(warnings) == 1 and "innych organizatorów" in warnings[0] and "https://inny.example/22-05" in warnings[0]


def test_sign_up_on_social_media_is_still_own_event(monkeypatch):
    r, llm, _ = run(monkeypatch, [ev(date_start="2027-05-22", track="Silesia Ring")],
                    OWN + FRIENDS % "https://www.facebook.com/events/1", first=OWN_EVENTS)
    assert len(llm.calls) == 2 and len(r.events) == 3


def test_organizer_with_all_sign_ups_elsewhere_keeps_events(monkeypatch):
    listing = OWN.replace("/p/", "https://bilety.example/") + FRIENDS % "https://bilety.example/c"
    r, llm, _ = run(monkeypatch, [ev(date_start="2027-05-22", track="Silesia Ring")], listing, first=OWN_EVENTS)
    assert len(llm.calls) == 2 and len(r.events) == 3


def test_only_friends_event_on_sample_page_is_foreign():
    base = "https://trackriders.example/blog/"
    html = (PROJECT_ROOT / "data" / "samples" / "track_riders_club.html").read_text(encoding="utf-8")
    dates = PageDates(html_to_text(html, base).text, date(2026, 11, 14))
    foreign = [(p.start, link) for p in dates.dates if (link := dates.other_site_link(p, base))]
    assert foreign == [(date(2027, 5, 22), "https://mototor.example/terminy/2027-05-22-silesia")]
