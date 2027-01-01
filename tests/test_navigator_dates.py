"""Nawigator: komplet terminów i pełne daty wydarzeń kilkudniowych, „Wawa” = Warszawa, uruchamianie pod debuggerem."""

import sys
from datetime import date

import pytest

import run_app
from test_navigator_agent import TODAY, FakeMaps, answer, make_agent, query
from trackday.agents.navigator import expand_wawa, mentioned_days
from trackday.models import NavigatorInput, TrackDayEvent
from trackday.storage.db import EventRepository
from trackday.tools.dates import date_range, weekend_range


@pytest.mark.parametrize("start,end,year,text", [
    (date(2027, 6, 21), None, True, "21.06.2027"),
    (date(2027, 6, 21), date(2027, 6, 21), True, "21.06.2027"),
    (date(2027, 6, 21), date(2027, 6, 22), True, "21-22.06.2027"),
    (date(2027, 6, 21), date(2027, 6, 22), False, "21-22.06"),
    (date(2027, 5, 31), date(2027, 6, 1), True, "31.05-01.06.2027"),
    (date(2027, 12, 31), date(2028, 1, 1), False, "31.12.2027-01.01.2028"),
])
def test_date_range(start, end, year, text):
    assert date_range(start, end, year) == text


def june_repo() -> EventRepository:
    repo = EventRepository(":memory:")
    repo.upsert_events([
        TrackDayEvent(id=org + str(a), name=name, date_start=a, date_end=b, track="Tor Poznań", organizer=org,
                      url="https://x.example/", source_id="s")
        for org, name, a, b in [("CR Moto", "Tor Poznan", date(2027, 5, 31), date(2027, 6, 1)),
                                ("Speed Day", "Speed Day", date(2027, 6, 7), date(2027, 6, 8)),
                                ("3MM Racing", "Track Day Tor Poznań", date(2027, 6, 21), date(2027, 6, 22)),
                                ("Speed Day", "Speed Day", date(2027, 6, 24), date(2027, 6, 25))]])
    return repo


def test_all_events_are_listed_with_last_day():
    """Przypadek z aplikacji: model wymienił 2 z 4 terminów i nazwał Tor Poznań najbliższym."""
    q = query(origin="Warszawa", max_km=400, date_start="2027-06-01", date_end="2027-06-30")
    a = answer(summary="Tor Poznań jest najbliżej i ma terminy w czerwcu. Na torze są terminy w dniach 7-8 i 24-25 "
                       "czerwca. Dojazd zaplanuj z przerwami.",
               highlights=["Tor Poznań - 7-8 czerwca, Speed Day", "Tor Poznań - 24-25 czerwca, Speed Day"])
    agent, _ = make_agent(q, a, repo=june_repo())
    rep = agent.run(NavigatorInput(question="jakie torowanie w czerwcu 400 km od warszawy?", reference_date=TODAY))
    s = rep.answer.summary
    assert "(31.05-01.06, 07-08.06, 21-22.06, 24-25.06;" in s
    assert "7-8 i 24-25" not in s and "Tor Poznań jest najbliżej" not in s and "Dojazd zaplanuj" in s
    assert [h.split(" Tor")[0] for h in rep.answer.highlights] == ["31.05-01.06", "07-08.06", "21-22.06", "24-25.06"]
    assert "3MM Racing" in rep.answer.highlights[2]


def test_complete_list_and_nearest_event_sentences_stay():
    q = query(origin="Warszawa", max_km=400, date_start="2027-06-01", date_end="2027-06-30")
    text = ("Terminy na torze to 31.05, 07.06, 21.06 i 24.06. Najbliższy termin to 31.05 na Torze Poznań.")
    agent, _ = make_agent(q, answer(summary=text), repo=june_repo())
    rep = agent.run(NavigatorInput(question="torowania w czerwcu do 400 km od Warszawy", reference_date=TODAY))
    assert text in rep.answer.summary and not any("spoza danych" in w for w in rep.warnings)


def test_invented_day_is_removed():
    q = query(origin="Warszawa", max_km=400, date_start="2027-06-01", date_end="2027-06-30")
    a = answer(summary="Tor jest dostępny 3, 7, 21 i 24 czerwca. Drugi dzień jazd to 22 czerwca.")
    agent, _ = make_agent(q, a, repo=june_repo())
    s = agent.run(NavigatorInput(question="torowania w czerwcu do 400 km od Warszawy", reference_date=TODAY)).answer.summary
    assert "3, 7" not in s and "Drugi dzień jazd to 22 czerwca." in s


def test_mentioned_days():
    assert mentioned_days("w dniach 7-8 i 24-25 czerwca") == {(6, 7), (6, 24)}
    assert mentioned_days("07.06, 21-22.06 oraz 2027-06-24") == {(6, 7), (6, 21), (6, 24)}
    assert mentioned_days("Wyjedź o 02:43, 10 maja 2027 roku, by być na 08:00") == {(5, 10)}
    assert mentioned_days("341 km, 4 h 17 min") == set()


def test_wawa_means_warsaw():
    assert expand_wawa("Jak daleko z Wawy na Tor Łódź?") == "Jak daleko z Warszawy na Tor Łódź?"
    assert expand_wawa("wawa, pod Wawą, w Wawie") == "Warszawa, pod Warszawą, w Warszawie"
    assert expand_wawa("Wawer i Wawel") == "Wawer i Wawel"
    agent, llm = make_agent(query(origin="Warszawa", max_km=300), answer(), maps=FakeMaps())
    rep = agent.run(NavigatorInput(question="Jakie tory do 300 km z Wawy?", reference_date=TODAY))
    assert rep.origin.name.startswith("Warszawa") and "z Warszawy" in llm.calls[0][1]
    assert rep.question == "Jakie tory do 300 km z Wawy?"


def test_wawa_in_form():
    agent, _ = make_agent(None, answer())
    assert agent.run(NavigatorInput(origin="Wawa", max_km=300, reference_date=TODAY)).origin.query == "Warszawa"


def test_script_interruption_is_silent_only_under_debugger(monkeypatch):
    from streamlit.runtime.scriptrunner.script_runner import ScriptRunner
    original = ScriptRunner._maybe_handle_execution_control_request  # zmiana nazwy w Streamlicie = błąd testu
    monkeypatch.setattr(ScriptRunner, "_maybe_handle_execution_control_request", original)
    for name in ("debugpy", "pydevd"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    run_app.quiet_debugger()
    assert ScriptRunner._maybe_handle_execution_control_request is original
    monkeypatch.setitem(sys.modules, "debugpy", object())
    run_app.quiet_debugger()
    assert ScriptRunner._maybe_handle_execution_control_request is not original


NEW_YEAR = date(2027, 1, 1)  # piątek


@pytest.mark.parametrize("text,ref,start,end", [
    ("Chcę pojechać gdzieś blisko z Wrocławia w weekend", NEW_YEAR, date(2027, 1, 2), date(2027, 1, 3)),
    ("Jakie torowania w najbliższy weekend?", date(2027, 1, 4), date(2027, 1, 9), date(2027, 1, 10)),
    ("Co na weekend do 2,5 godziny od Krakowa?", NEW_YEAR, date(2027, 1, 2), date(2027, 1, 3)),
    ("Gdzie w ten weekend?", date(2027, 1, 2), date(2027, 1, 2), date(2027, 1, 3)),
    ("Gdzie w weekend?", date(2027, 1, 3), date(2027, 1, 3), date(2027, 1, 3)),
])
def test_weekend_range(text, ref, start, end):
    assert weekend_range(text, ref) == (start, end)


@pytest.mark.parametrize("text", [
    "w przyszły weekend", "w weekend za dwa tygodnie", "w weekend 12-13.06", "w pierwszy weekend czerwca",
    "na weekend majowy", "Jaka była pogoda w weekend?", "w weekendy", "jutro", "w długi weekend"])
def test_other_weekends_are_left_to_model(text):
    assert weekend_range(text, NEW_YEAR) is None


def test_wrong_weekend_from_model_is_corrected():
    """Błąd z testu N8: model przepisał z kalendarza czwartek i piątek."""
    agent, _ = make_agent(query(origin="Warszawa", date_start="2027-01-07", date_end="2027-01-08"), answer())
    rep = agent.run(NavigatorInput(question="Gdzie blisko z Warszawy w weekend?", reference_date=NEW_YEAR))
    assert (rep.date_start, rep.date_end) == (date(2027, 1, 2), date(2027, 1, 3))
    assert any("02-03.01.2027" in w for w in rep.warnings)
