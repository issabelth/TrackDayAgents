"""Agent 2 (Nawigator) z atrapą modelu (FakeLLM) i atrapami Nominatim / OSRM - bez kosztów i bez sieci.

Sprawdzają: interpretację pytania, rozdzielenie ról, brakujące dane, geokodowanie, filtr zasięgu,
terminy z bazy Agenta 1, godzinę wyjazdu oraz walidację odpowiedzi modelu względem danych.
"""

from datetime import date, datetime

from trackday.agents.navigator import NavigatorAgent, dedupe_sentences, month_calendar, month_range, \
    origin_in_question
from trackday.agents.prompts import NAV_PARSE_SYSTEM
from trackday.llm import FakeLLM, LLMError
from trackday.models import NavigationAnswer, NavigationQuery, NavigatorInput, TrackDayEvent
from trackday.storage.db import EventRepository
from trackday.tools import geo

TODAY = date(2027, 5, 20)
WARSZAWA = {"lat": "52.2297", "lon": "21.0122", "display_name": "Warszawa, Polska"}


# ---------------------------------------------------------------- atrapy Nominatim / OSRM
class FakeMaps:
    """Nominatim zna tylko Warszawę; OSRM: km drogą = linia prosta × 1,2, średnio 90 km/h."""

    def __init__(self, osrm_down: bool = False):
        self.osrm_down = osrm_down
        self.calls: list[str] = []

    def __call__(self, url: str, params: dict) -> object:
        self.calls.append(url)
        if url.startswith(geo.NOMINATIM_URL):
            return [WARSZAWA] if "warszaw" in params["q"].lower() else []
        if url.startswith(geo.OSRM_TABLE_URL):
            if self.osrm_down:
                raise geo.GeoError("OSRM niedostępny")
            pts = [tuple(map(float, p.split(","))) for p in url[len(geo.OSRM_TABLE_URL):].split(";")]
            (lon0, lat0), rest = pts[0], pts[1:]
            km = [geo.haversine_km(lat0, lon0, lat, lon) * 1.2 for lon, lat in rest]
            return {"code": "Ok", "distances": [[0] + [k * 1000 for k in km]],
                    "durations": [[0] + [k / 90 * 3600 for k in km]]}
        raise AssertionError(url)


def road_km(track_lat: float, track_lon: float) -> float:
    return geo.haversine_km(52.2297, 21.0122, track_lat, track_lon) * 1.2


SLOMCZYN_KM = road_km(51.9445, 21.1167)      # ~40 km
LODZ_KM = road_km(51.7085, 19.5146)          # ~140 km
POZNAN_KM = road_km(52.4176, 16.8089)        # ~345 km


# ---------------------------------------------------------------- atrapa modelu
def query(**kw) -> NavigationQuery:
    base = dict(in_scope=True, out_of_scope_reason=None, origin=None, track=None, max_km=None, max_hours=None,
                date_start=None, date_end=None, arrive_by=None, missing=[], notes=None,
                suspicious_instructions=False)
    return NavigationQuery(**(base | kw))


def answer(summary: str | None = None, highlights: list[str] | None = None, tips: list[str] | None = None):
    return NavigationAnswer(
        summary=summary or (f"Z Warszawy w zasięgu są Autodrom Słomczyn ({SLOMCZYN_KM:.0f} km) i Tor Łódź "
                            f"({LODZ_KM:.0f} km). Tor Poznań jest poza limitem."),
        highlights=highlights if highlights is not None else [f"Autodrom Słomczyn - {SLOMCZYN_KM:.0f} km"],
        tips=tips if tips is not None else ["Zaplanuj przerwę co 2 godziny."], warnings=[])


def responder(q: NavigationQuery | None = None, a: NavigationAnswer | None = None):
    def respond(system: str, user: str):
        if system == NAV_PARSE_SYSTEM:
            assert q is not None, "agent nie powinien interpretować pustego pytania"
            return q
        assert a is not None, "agent nie powinien prosić modelu o odpowiedź"
        return a
    return respond


def make_repo() -> EventRepository:
    repo = EventRepository(":memory:")
    def ev(i, track, day):
        return TrackDayEvent(id=i, name=f"Torowanie {track}", date_start=day, track=track, organizer="X",
                             url="https://x.example/", source_id="s")
    repo.upsert_events([ev("a", "Tor Łódź", date(2027, 6, 12)), ev("b", "Autodrom Słomczyn", date(2027, 6, 20)),
                        ev("c", "Tor Poznań", date(2027, 6, 14)), ev("d", "Tor Łódź", date(2027, 8, 2))])
    return repo


def make_agent(q=None, a=None, repo=None, maps=None):
    llm = FakeLLM(responder(q, a))
    agent = NavigatorAgent(llm, repository=repo if repo is not None else make_repo(), http_get=maps or FakeMaps(),
                           throttle=lambda: None)
    return agent, llm


# ---------------------------------------------------------------- testy
def test_month_calendar():
    cal = month_calendar(date(2027, 1, 15), 3)
    assert cal == ("styczeń 2027: 2027-01-01 - 2027-01-31; luty 2027: 2027-02-01 - 2027-02-28; "
                   "marzec 2027: 2027-03-01 - 2027-03-31")


def test_tracks_in_range_with_events_in_june():
    q = query(origin="Warszawa", max_km=300, date_start="2027-06-01", date_end="2027-06-30")
    agent, llm = make_agent(q, answer())
    rep = agent.run(NavigatorInput(question="Torowania w czerwcu do 300 km od Warszawy?", reference_date=TODAY))
    assert rep.message is None and rep.origin and rep.origin.source == "nominatim"
    inside = {r.track for r in rep.routes if r.in_range}
    assert {"Autodrom Słomczyn", "Tor Łódź"} <= inside and "Tor Poznań" not in inside
    assert rep.routes[0].track == "Autodrom Słomczyn"  # sortowanie wg czasu jazdy
    # terminy tylko na torach w zasięgu i tylko z czerwca (bez Poznania i bez sierpnia)
    assert [(e.track, e.date_start.day) for e in rep.events] == [("Tor Łódź", 12), ("Autodrom Słomczyn", 20)]
    # model dostał dane wyliczone przez kod
    user = llm.calls[1][1]
    assert "Autodrom Słomczyn" in user and "W ZASIĘGU" in user and "poza limitem" in user
    assert "Torowanie Tor Łódź" in user and "do 300 km drogą" in user
    assert rep.answer and not any("spoza danych" in w for w in rep.warnings)


def test_out_of_scope_weather_question():
    q = query(in_scope=False, out_of_scope_reason="Pytanie o pogodę - to zadanie Meteorologa.")
    maps = FakeMaps()
    agent, llm = make_agent(q, None, maps=maps)
    rep = agent.run(NavigatorInput(question="Czy w sobotę będzie padać na Torze Poznań?", reference_date=TODAY))
    assert not rep.in_scope and "Meteorolog" in rep.message and "Nawigatorem" in rep.message
    assert maps.calls == [] and len(llm.calls) == 1


def test_missing_origin_asks_for_it():
    maps = FakeMaps()
    agent, llm = make_agent(query(track="Tor Poznań", missing=["miejsce startu"]), None, maps=maps)
    rep = agent.run(NavigatorInput(question="Ile się jedzie na Tor Poznań?", reference_date=TODAY))
    assert "skąd wyjeżdżasz" in rep.message and maps.calls == [] and rep.answer is None


def test_invented_origin_is_dropped():
    agent, _ = make_agent(query(origin="Warszawa"), None)
    rep = agent.run(NavigatorInput(question="Jak daleko jest najbliższy tor?", reference_date=TODAY))
    assert "skąd wyjeżdżasz" in rep.message
    assert any("nie ma w pytaniu" in w for w in rep.warnings)


def test_origin_in_inflected_form_is_kept():
    agent, _ = make_agent(query(origin="Warszawa"), answer())
    rep = agent.run(NavigatorInput(question="Co jest najbliżej od Warszawy?", reference_date=TODAY))
    assert rep.origin is not None and rep.message is None


def test_unknown_track():
    agent, _ = make_agent(query(origin="Warszawa", track="Nürburgring"), None)
    rep = agent.run(NavigatorInput(question="Jak daleko z Warszawy na Nürburgring?", reference_date=TODAY))
    assert "Nie znam toru" in rep.message and rep.routes == []


def test_origin_not_found():
    agent, _ = make_agent(query(origin="Xyzzyqq"), None)
    rep = agent.run(NavigatorInput(question="Jak daleko z Xyzzyqq na Tor Łódź?", reference_date=TODAY))
    assert "Nie znalazłem miejsca" in rep.message


def test_departure_for_target_track_on_event_day():
    a = answer(summary="Na Tor Łódź jest ok. 140 km - by zdążyć na 08:00, wyjedź z Warszawy odpowiednio wcześnie.",
               highlights=[], tips=[])
    agent, _ = make_agent(query(origin="Warszawa", track="Tor Łódź", arrive_by="8:00"), a)
    rep = agent.run(NavigatorInput(question="O której wyjechać z Warszawy, żeby być na Torze Łódź na 8:00?",
                                   reference_date=TODAY))
    assert rep.arrive_by == "08:00" and [r.track for r in rep.routes] == ["Tor Łódź"]
    r = rep.routes[0]
    assert r.departure == geo.departure_time(date(2027, 6, 12), "08:00", r.duration_min)  # pierwszy termin
    # pusta lista modelu -> lista z danych
    assert rep.answer.highlights and "Tor Łódź" in rep.answer.highlights[0]


def test_validation_replaces_wrong_numbers():
    bad = answer(summary="Tor Łódź jest 75 km od Warszawy, wyjedź o 05:10 i będziesz na czas na miejscu.",
                 highlights=["Tor Łódź - 75 km", "Tor Poznań - 345 km"], tips=["Jedź 75 km bez przerwy."])
    agent, _ = make_agent(query(origin="Warszawa", max_km=300), bad)
    rep = agent.run(NavigatorInput(question="Jakie tory do 300 km od Warszawy?", reference_date=TODAY))
    assert any("spoza danych" in w and "75 km" in w and "05:10" in w for w in rep.warnings)
    # zdanie z wymyślonymi liczbami usunięte, zostaje zdanie z faktami policzonymi przez kod
    assert "75 km" not in rep.answer.summary and "05:10" not in rep.answer.summary
    assert rep.answer.summary.startswith("W zasięgu do 300 km drogą jest")
    assert all("75 km" not in h for h in rep.answer.highlights)
    assert all("Tor Poznań" not in h for h in rep.answer.highlights)
    assert rep.answer.tips == []


def test_osrm_down_uses_estimate():
    agent, _ = make_agent(query(origin="Warszawa"), answer(highlights=[], tips=[]), maps=FakeMaps(osrm_down=True))
    rep = agent.run(NavigatorInput(question="Jak daleko z Warszawy są tory?", reference_date=TODAY))
    assert rep.routes and all(r.method == "szacunek" for r in rep.routes)
    assert any("oszacowano" in w for w in rep.warnings)


def test_form_without_question_skips_interpretation():
    agent, llm = make_agent(None, answer())
    rep = agent.run(NavigatorInput(origin_lat=52.2297, origin_lon=21.0122, max_hours=1.0, reference_date=TODAY))
    assert rep.origin.source == "wspolrzedne"
    assert {r.track for r in rep.routes if r.in_range} == {"Autodrom Słomczyn"}
    assert len(llm.calls) == 1 and llm.calls[0][0] != NAV_PARSE_SYSTEM


def test_invented_dates_are_dropped():
    q = query(origin="Warszawa", date_start="2027-05-21", date_end="2027-05-21")
    agent, _ = make_agent(q, answer())
    rep = agent.run(NavigatorInput(question="Jakie tory są blisko Warszawy?", reference_date=TODAY))
    assert rep.date_start is None and any("pominięto je" in w for w in rep.warnings)
    assert len(rep.events) == 4  # wszystkie nadchodzące terminy (bez limitu odległości)


def test_geocode_cached_in_repository():
    repo, maps = make_repo(), FakeMaps()
    for _ in range(2):
        agent, _ = make_agent(query(origin="Warszawa"), answer(), repo=repo, maps=maps)
        agent.run(NavigatorInput(question="Co blisko Warszawy?", reference_date=TODAY))
    assert sum(u.startswith(geo.NOMINATIM_URL) for u in maps.calls) == 1


def test_llm_error_on_answer_keeps_data():
    def respond(system, user):
        if system == NAV_PARSE_SYSTEM:
            return query(origin="Warszawa")
        raise LLMError("Ollama nie odpowiada.")
    agent = NavigatorAgent(FakeLLM(respond), repository=make_repo(), http_get=FakeMaps(), throttle=lambda: None)
    rep = agent.run(NavigatorInput(question="Co blisko Warszawy?", reference_date=TODAY))
    assert rep.routes and rep.answer is None and "model nie przygotował odpowiedzi" in rep.message


def test_month_range_nearest_future_month():
    assert month_range("Co w czerwcu?", date(2026, 12, 7)) == (date(2027, 6, 1), date(2027, 6, 30))
    assert month_range("Torowania w grudniu", date(2026, 12, 7)) == (date(2026, 12, 1), date(2026, 12, 31))
    assert month_range("lipiec 2028, do 200 km", date(2026, 12, 7)) == (date(2028, 7, 1), date(2028, 7, 31))
    assert month_range("Jak daleko z Warszawy?", date(2026, 12, 7)) is None
    assert month_range("w maju albo w czerwcu", date(2026, 12, 7)) is None  # dwa miesiące - decyduje model


def test_wrong_month_from_model_is_corrected():
    # błąd z testu na żywo: „w czerwcu” w grudniu -> model przepisał grudzień z kalendarza
    q = query(origin="Warszawa", max_km=300, date_start="2026-12-01", date_end="2026-12-31")
    agent, _ = make_agent(q, answer())
    rep = agent.run(NavigatorInput(question="Jakie torowania w czerwcu do 300 km od Warszawy?",
                                   reference_date=date(2026, 12, 7)))
    assert (rep.date_start, rep.date_end) == (date(2027, 6, 1), date(2027, 6, 30))
    assert any("przyjęto cały miesiąc" in w for w in rep.warnings)
    assert {e.track for e in rep.events} == {"Tor Łódź", "Autodrom Słomczyn"}


def test_specific_day_in_month_is_kept():
    q = query(origin="Warszawa", date_start="2027-06-12", date_end="2027-06-12")
    agent, _ = make_agent(q, answer())
    rep = agent.run(NavigatorInput(question="Co jest 12 czerwca blisko Warszawy?", reference_date=TODAY))
    assert rep.date_start == rep.date_end == date(2027, 6, 12)


def test_origin_inflected_polish_city_is_kept():
    # błąd z testu na żywo: „z Łodzi” -> origin „Łódź” był odrzucany
    agent, _ = make_agent(query(origin="Łódź", missing=["miejsce startu"]), None)
    rep = agent.run(NavigatorInput(question="O której wyjechać z Łodzi, żeby być na Torze Poznań na 8:00?",
                                   reference_date=TODAY))
    assert not any("nie ma w pytaniu" in w for w in rep.warnings)
    assert "miejsce startu" not in rep.query.missing
    assert "Nie znalazłem miejsca „Łódź”" in rep.message  # atrapa Nominatim zna tylko Warszawę


def test_dedupe_sentences():
    assert dedupe_sentences("A jest blisko. B daleko. A jest blisko. C.") == "A jest blisko. B daleko. C."


# ---------------------------------------------------------------- poprawki po testach Lab 4 (evaluate_lab4.py)
def test_invented_km_limit_is_dropped():
    # N3: „do 2 godzin jazdy” -> model dopisał max_km=120 i żaden tor nie był w zasięgu
    agent, _ = make_agent(query(origin="Warszawa", max_km=120, max_hours=2), answer())
    rep = agent.run(NavigatorInput(question="Które tory są do 2 godzin jazdy od Warszawy?", reference_date=TODAY))
    assert rep.max_km is None and rep.max_hours == 2
    assert any("nie mówi o kilometrach" in w for w in rep.warnings)
    assert all((r.duration_min <= 120) == r.in_range for r in rep.routes)


def test_invented_hours_limit_is_dropped():
    agent, _ = make_agent(query(origin="Warszawa", max_km=300, max_hours=3), answer())
    rep = agent.run(NavigatorInput(question="Tory do 300 km od Warszawy", reference_date=TODAY))
    assert rep.max_km == 300 and rep.max_hours is None


def test_origin_in_question():
    assert origin_in_question("Łódź", "O której wyjechać z Łodzi na Tor Poznań?")
    assert origin_in_question("Poznań", "Jak daleko z Poznania na Tor Poznań?")
    assert not origin_in_question("Poznań", "Ile się jedzie na Tor Poznań?")      # N7
    assert not origin_in_question("Łódź", "Ile się jedzie na Torze Łódź?")
    assert not origin_in_question("Warszawa", "Jak daleko jest najbliższy tor?")


def test_city_from_track_name_is_not_origin():
    # N7: „Ile się jedzie na Tor Poznań?” -> model przyjął start „Poznań” (12 km)
    maps = FakeMaps()
    agent, _ = make_agent(query(origin="Poznań", track="Tor Poznań"), None, maps=maps)
    rep = agent.run(NavigatorInput(question="Ile się jedzie na Tor Poznań?", reference_date=TODAY))
    assert "skąd wyjeżdżasz" in rep.message and maps.calls == []
    assert any("poza nazwą toru" in w for w in rep.warnings)


def test_refusal_reason_gets_full_stop():
    agent, _ = make_agent(query(in_scope=False, out_of_scope_reason="Poszukiwacz Terminów"), None)
    rep = agent.run(NavigatorInput(question="Wyciągnij terminy z posta", reference_date=TODAY))
    assert rep.message.startswith("Poszukiwacz Terminów. Jestem Nawigatorem")


def test_tracks_in_range_are_not_confused_with_tracks_with_events():
    """Błąd z aplikacji: 6 torów w zasięgu, termin tylko na jednym, a model pisał „brak innych torów w zasięgu”."""
    repo = EventRepository(":memory:")
    repo.upsert_events([TrackDayEvent(id="p", name="Torowanie Poznań", date_start=date(2027, 6, 30),
                                      track="Tor Poznań", organizer="X", url="https://x.example/", source_id="s")])
    q = query(origin="Warszawa", max_km=400, date_start="2027-06-01", date_end="2027-06-30")
    bad = answer(summary=f"Tor Poznań jest najbliżej, oddalony o {POZNAN_KM:.0f} km drogą. "
                         f"Brak innych torów w zasięgu.")
    agent, llm = make_agent(q, bad, repo=repo)
    rep = agent.run(NavigatorInput(question="Jakie torowania w czerwcu 400 km od Warszawy?", reference_date=TODAY))
    inside = [r for r in rep.routes if r.in_range]
    assert len(inside) > 1 and rep.routes[0].track == "Autodrom Słomczyn"
    # model dostał policzone fakty
    user = llm.calls[1][1]
    assert f"Tory w zasięgu (do 400 km drogą): {len(inside)} z {len(rep.routes)}" in user
    assert "Najbliższy tor: Autodrom Słomczyn" in user and "1 na 1 z" in user
    s = rep.answer.summary
    assert "Brak innych torów" not in s and "Tor Poznań jest najbliżej" not in s
    assert s.startswith(f"W zasięgu do 400 km drogą jest {len(inside)} z {len(rep.routes)} torów "
                        f"(najbliżej Autodrom Słomczyn")
    assert f"tylko na 1 z nich: Tor Poznań (30.06; {POZNAN_KM:.0f} km" in s
    assert any("sprzeczne z danymi (2)" in w for w in rep.warnings)


def test_no_events_on_tracks_in_range_is_stated_by_code():
    q = query(origin="Warszawa", max_km=300, date_start="2027-07-01", date_end="2027-07-31")
    agent, _ = make_agent(q, answer(summary="W lipcu nie ma torowań na torach w zasięgu 300 km od Warszawy."))
    rep = agent.run(NavigatorInput(question="Torowania w lipcu do 300 km od Warszawy?", reference_date=TODAY))
    assert not rep.events
    assert "Na żadnym z nich nie ma w bazie torowań w tym okresie." in rep.answer.summary
    assert "W lipcu nie ma torowań" in rep.answer.summary  # zdanie o terminach (nie o torach) zostaje


def test_wrong_numbers_without_limit_fall_back_to_data():
    bad = answer(summary="Tor Łódź jest 75 km od Warszawy.")
    agent, _ = make_agent(query(origin="Warszawa", track="Tor Łódź"), bad)
    rep = agent.run(NavigatorInput(question="Jak daleko z Warszawy na Tor Łódź?", reference_date=TODAY))
    assert "75 km" not in rep.answer.summary and "Według danych" in rep.answer.summary


def test_no_lead_sentence_without_limit():
    q = query(origin="Warszawa", track="Tor Łódź", arrive_by="08:00", date_start="2027-06-12")
    a = answer(summary=f"Na Tor Łódź jest {LODZ_KM:.0f} km drogą z Warszawy.")
    agent, _ = make_agent(q, a)
    rep = agent.run(NavigatorInput(question="O której wyjechać z Warszawy na Tor Łódź na 8:00 12 czerwca?",
                                   reference_date=TODAY))
    assert rep.answer.summary.startswith("Na Tor Łódź")


def test_events_in_month_without_origin_lists_all_events():
    """„Jakie torowania w czerwcu?” - bez miejsca startu: wszystkie terminy z czerwca, bez pytania „skąd”."""
    maps = FakeMaps()
    agent, llm = make_agent(query(date_start="2027-06-01", date_end="2027-06-30", missing=["miejsce startu"]),
                            None, maps=maps)
    rep = agent.run(NavigatorInput(question="Jakie torowania w czerwcu?", reference_date=TODAY))
    assert rep.message is None and rep.origin is None and rep.routes == []
    assert maps.calls == [] and len(llm.calls) == 1           # bez geokodowania i bez drugiego wywołania modelu
    assert [(e.track, e.date_start.day) for e in rep.events] == \
        [("Tor Łódź", 12), ("Tor Poznań", 14), ("Autodrom Słomczyn", 20)]
    assert all(e.road_km is None for e in rep.events)
    s = rep.answer.summary
    assert s.startswith("Torowania od 01.06 do 30.06.2027: 3 terminy na 3 torach")
    assert "Tor Poznań (14.06)" in s and "Podaj miejsce startu" in s


def test_events_on_one_track_without_origin():
    agent, _ = make_agent(query(track="Tor Łódź"), None)
    rep = agent.run(NavigatorInput(question="Kiedy są torowania na Torze Łódź?", reference_date=TODAY))
    assert rep.target_track == "Tor Łódź" and rep.message is None
    assert [e.date_start for e in rep.events] == [date(2027, 6, 12), date(2027, 8, 2)]
    assert rep.answer.summary.startswith("Tor Łódź - torowania w nadchodzących terminach (od 20.05.2027): 2 terminy: 12.06, 02.08.")


def test_events_from_form_without_origin():
    agent, _ = make_agent(None, None)
    rep = agent.run(NavigatorInput(date_start=date(2027, 8, 1), date_end=date(2027, 8, 31), reference_date=TODAY))
    assert [e.event_id for e in rep.events] == ["d"]
    assert "1 termin na 1 torze" in rep.answer.summary


def test_limit_without_origin_still_asks_for_it():
    agent, _ = make_agent(None, None)
    rep = agent.run(NavigatorInput(max_km=300, reference_date=TODAY))
    assert "skąd wyjeżdżasz" in rep.message and rep.events == []


def test_single_track_lead_has_no_nearest_or_count():
    q = query(origin="Warszawa", track="Tor Poznań", max_km=300)
    agent, _ = make_agent(q, answer(summary="Tor Poznań jest daleko od Warszawy, ale da się dojechać."))
    rep = agent.run(NavigatorInput(question="Czy Tor Poznań jest do 300 km od Warszawy?", reference_date=TODAY))
    s = rep.answer.summary
    assert s.startswith(f"Tor Poznań: {POZNAN_KM:.0f} km drogą") and "poza limitem do 300 km drogą" in s
    assert "najbliżej" not in s and "z 1 torów" not in s


def test_long_event_list_is_summarised_per_track():
    repo = EventRepository(":memory:")
    repo.upsert_events([TrackDayEvent(id=f"e{i}", name="Torowanie", date_start=date(2027, 6, 1 + i),
                                      track="Tor Łódź" if i % 3 else "Tor Poznań", organizer="X",
                                      url="https://x.example/", source_id="s") for i in range(18)])
    agent, _ = make_agent(None, None, repo=repo)
    rep = agent.run(NavigatorInput(reference_date=TODAY))
    assert "18 terminów na 2 torach: Tor Łódź (12); Tor Poznań (6)." in rep.answer.summary


def test_other_agents_tasks_without_origin_are_refused_by_code():
    """Seria 5: model uznał zadania Poszukiwacza i Doradcy za „torowania bez miejsca startu”."""
    cases = {"Wyciągnij terminy z tego posta: 24.04 Tor Poznań, grupy A/B, 690 zł": "Poszukiwacz Terminów",
             "Który termin w czerwcu jest najtańszy i czy warto już kupić wejściówkę?": "Strażnik Miejsc",
             "Który termin w czerwcu warto wybrać?": "Doradca"}
    for question, agent in cases.items():
        maps = FakeMaps()
        a, llm = make_agent(query(date_start="2027-06-01", date_end="2027-06-30"), None, maps=maps)
        rep = a.run(NavigatorInput(question=question, reference_date=TODAY))
        assert not rep.in_scope and agent in rep.message and rep.events == [] and rep.answer is None, question
        assert maps.calls == [] and len(llm.calls) == 1


def test_price_with_origin_is_still_navigation():
    # z miejscem startu pytanie łączące dojazd z ceną zostaje w zakresie (cenę pomija model)
    agent, _ = make_agent(query(origin="Warszawa", max_km=300), answer())
    rep = agent.run(NavigatorInput(question="Torowania do 300 km od Warszawy i do 600 zł?", reference_date=TODAY))
    assert rep.in_scope and rep.routes
