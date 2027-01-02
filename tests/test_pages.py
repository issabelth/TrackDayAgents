"""Każda zakładka menu otwiera się bez wyjątku (na pustej, tymczasowej bazie z danymi wzorcowymi)."""

import importlib
import json
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from trackday import ui_common
from trackday.agents.event_scout import EventScoutAgent
from trackday.config import get_settings
from trackday.evaluation import golden_as_events
from trackday.models import EventVariant, SeatAlert, Source, SourceReport, WatchItem
from trackday.storage.db import EventRepository
from trackday.tools.normalize import alphabetical
from trackday.ui_seats import unwatch_many
from trackday.views import has_free_seats

ROOT = Path(__file__).resolve().parents[1]
PAGES = ["poszukiwacz", "nawigator", "meteorolog", "terminy", "mapa", "zrodla", "tory", "raport", "o_agencie", "model",
         "obserwowane", "weryfikacja", "straznik"]


@pytest.fixture
def app(tmp_path, monkeypatch):
    db = tmp_path / "t.db"
    EventRepository(db).upsert_events([e.model_copy(update={"date_start": date.today(), "date_end": None})
                                       for e in golden_as_events()])
    monkeypatch.setenv("TRACKDAY_DB_PATH", str(db))
    monkeypatch.setattr(ui_common, "list_ollama_models", lambda url: ["qwen2.5:7b"])
    monkeypatch.setattr(ui_common, "ollama_loaded", lambda *a, **k: True)
    ui_common.model_options.clear()
    ui_common._open_repo.clear()
    yield AppTest.from_file(str(ROOT / "app.py"), default_timeout=30).run()
    ui_common.model_options.clear()
    ui_common._open_repo.clear()


@pytest.mark.parametrize("name", PAGES)
def test_page_opens(app, name):
    app.switch_page(f"app_pages/{name}.py").run()
    assert not app.exception, app.exception
    assert app.title


def test_filters_are_kept_between_pages(app):
    assert not app.exception
    app.checkbox(key="f_avail").check().run()
    app.switch_page("app_pages/tory.py").run()
    app.switch_page("app_pages/mapa.py").run()
    assert app.checkbox(key="f_avail").value is True
    app.button(key="f_reset").click().run()
    assert app.checkbox(key="f_avail").value is False


def test_model_choice_reaches_agent_pages(app):
    app.switch_page("app_pages/model.py").run()
    app.date_input(key="cfg_ref_date").set_value(date(2027, 6, 1)).run()
    app.switch_page("app_pages/nawigator.py").run()
    assert any("01.06.2027" in c.value for c in app.caption)


def test_verification_page_accepts_corrects_and_deletes(app):
    repo = ui_common.get_repo(str(get_settings().db_path))
    a, b, c = [e for e in repo.list_events() if not e.variants][:3]
    for e in (a, b, c):
        repo.set_reported(e.id, True)
    app.switch_page("app_pages/weryfikacja.py").run()
    app.button(key=f"accept_{a.id}").click().run()
    assert repo.get_event(a.id).reported_at is None
    app.button(key=f"delete_{b.id}").click().run()
    assert repo.get_event(b.id) is None
    app.button(key=f"restore_{b.id}").click().run()
    assert repo.get_event(b.id)

    app.date_input(key=f"fix_end_{c.id}").set_value(date(2021, 1, 1))
    app.button(key=f"fix_save_{c.id}").click().run()
    assert app.error and repo.get_event(c.id).reported_at  # błędne dane nie są zapisywane
    app.date_input(key=f"fix_end_{c.id}").set_value(None)
    app.text_input(key=f"fix_name_{c.id}").set_value("Poprawiona nazwa")
    app.button(key=f"fix_save_{c.id}").click().run()
    assert not app.exception, app.exception
    new = repo.get_event(c.id)
    assert new.name == "Poprawiona nazwa" and new.reported_at is None
    assert (new.price, new.price_pln, new.seats_left, new.groups) == (c.price, c.price_pln, c.seats_left, c.groups)


def test_watched_page_shows_alerts_and_menu_counter(app):
    repo = ui_common.get_repo(str(get_settings().db_path))
    e = next(e for e in repo.list_events() if e.seats_left == 2)
    repo.watch(WatchItem(event_id=e.id))
    repo.add_alert(SeatAlert(event_id=e.id, kind="malo", seats_left=2, threshold=3))
    app.switch_page("app_pages/obserwowane.py").run()
    assert not app.exception, app.exception
    assert any("zostało tylko: 2 wolne miejsca" in m.value for m in app.markdown)
    assert len(app.dataframe) == 2  # do dodania + obserwowane


def test_watch_event_from_details_and_from_watched_page(app):
    repo = ui_common.get_repo(str(get_settings().db_path))
    app.session_state["cal_view"] = "list"
    app.switch_page("app_pages/terminy.py").run()
    eid = app.selectbox(key="list_event").value
    app.number_input(key=f"watch_{eid}_limit").set_value(5)
    app.button(key=f"watch_{eid}_save").click().run()
    assert not app.exception, app.exception
    assert [(w.event_id, w.choice, w.threshold) for w in repo.list_watched()] == [(eid, "", 5)]
    app.button(key=f"watch_{eid}_stop").click().run()
    assert not repo.list_watched()

    e = next(e for e in repo.list_events() if e.id != eid)
    repo.record_seats(e.id, 9, [EventVariant(group="A", seats_left=4), EventVariant(group="B", seats_left=5)])
    app.switch_page("app_pages/obserwowane.py").run()
    app.selectbox(key="watch_event").set_value(e.id).run()
    app.multiselect(key=f"add_{e.id}_what").set_value(["B"])
    app.button(key=f"add_{e.id}_save").click().run()
    assert not app.exception, app.exception
    assert [(w.choice, w.last_seats) for w in repo.list_watched()] == [("B", 5)] and len(app.dataframe) == 2  # do dodania + obserwowane


def test_bulk_watch_filtered_track(app):
    repo = ui_common.get_repo(str(get_settings().db_path))
    track = "Tor Poznań"
    ids = {e.id for e in repo.list_events() if e.track == track}
    others = {e.id for e in repo.list_events()} - ids
    mine = min(ids)
    repo.watch(WatchItem(event_id=mine, threshold=7))  # własny próg zostaje
    app.session_state["f_tracks"] = [track]
    app.switch_page("app_pages/terminy.py").run()
    app.number_input(key="bulk_limit").set_value(4)
    app.button(key="bulk_save").click().run()
    assert not app.exception, app.exception
    got = {w.event_id: w.threshold for w in repo.list_watched()}
    assert len(ids) > 1 and others and got == {i: 7 if i == mine else 4 for i in ids}
    assert app.button(key="bulk_save").disabled

    app.switch_page("app_pages/obserwowane.py").run()
    app.multiselect(key="bulk_tracks").set_value([track]).run()
    assert not app.exception and app.button(key="bulk_w_save").disabled
    assert not [b for b in app.button if b.key == "bulk_w_stop"]  # usuwanie dopiero po zaznaczeniu
    assert app.button(key="watch_stop_many").disabled  # nic nie zaznaczono
    unwatch_many([mine], repo)
    assert {w.event_id for w in repo.list_watched()} == ids - {mine}


def test_add_track_with_form(app):
    repo = ui_common.get_repo(str(get_settings().db_path))
    app.switch_page("app_pages/tory.py").run()
    before = [t.name for t in repo.list_tracks()]
    app.button(key="new_track_save").click().run()
    assert app.error and [t.name for t in repo.list_tracks()] == before  # bez nazwy nic się nie zapisuje
    app.text_input(key="new_track_name").set_value("Tor Testowy")
    app.text_input(key="new_track_coords").set_value("52.1, 21.2")
    app.text_input(key="new_track_aliases").set_value("testowy, tor test")
    app.button(key="new_track_save").click().run()
    assert not app.exception and not app.error
    new = next(t for t in repo.list_tracks() if t.name == "Tor Testowy")
    names = [t.name for t in repo.list_tracks()]
    assert names == sorted([*before, "Tor Testowy"], key=alphabetical)
    assert (new.lat, new.lon, new.country, new.aliases) == (52.1, 21.2, "PL", ["testowy", "tor test"])
    assert app.text_input(key="new_track_name").value == "" and app.text_input(key="new_track_country").value == "PL"
    assert app.button(key="tracks_delete").disabled and not app.button(key="tracks_save").disabled


def test_undo_track_delete_restores_order(app):
    repo = ui_common.get_repo(str(get_settings().db_path))
    app.switch_page("app_pages/tory.py").run()
    before = repo.list_tracks()
    gone = [before[0].name, before[3].name]
    repo.save_tracks([t for t in before if t.name not in gone])
    app.session_state["tracks_undo"] = (gone, before)
    app.run()
    app.button(key="tracks_undo_btn").click().run()
    assert not app.exception and repo.list_tracks() == sorted(before, key=lambda t: alphabetical(t.name))
    assert "tracks_undo_btn" not in [b.key for b in app.button]


def test_alphabetical_order_is_polish():
    assert sorted(["Tor Poznań", "Tor Łódź", "Żywiec", "Zator", "tor Lublin", "Ćmielów", "Czechy"], key=alphabetical) == [
        "Czechy", "Ćmielów", "tor Lublin", "Tor Łódź", "Tor Poznań", "Zator", "Żywiec"]


@pytest.mark.parametrize("seats, note, expected", [
    (5, None, True), (0, "wyprzedane", False), (None, "80% or more booked", True), (None, "duża ilość", True),
    (None, "tymczasowo niedostępny", None), (None, "Brak w magazynie", False), (None, None, None)])
def test_has_free_seats(seats, note, expected):
    e = golden_as_events()[0].model_copy(update={"seats_left": seats, "availability_note": note, "variants": []})
    assert has_free_seats(e) is expected
    sold_out = EventVariant(group="A", seats_left=0)
    variant = EventVariant(group="B", seats_left=seats, availability_note=note)
    assert has_free_seats(e.model_copy(update={"variants": [sold_out, variant]})) is expected
    assert has_free_seats(e.model_copy(update={"variants": [sold_out, variant]}), {"A"}) is False


def test_map_shows_all_tracks_and_marks_free_ones(app):
    repo = ui_common.get_repo(str(get_settings().db_path))
    tracks = repo.list_tracks()
    base = next(e for e in repo.list_events() if not e.variants)
    repo.clear()
    today = date.today()
    for i, (day, seats) in enumerate([(today, 4), (today, 0), (today - timedelta(days=9), 7)]):
        t = tracks[i]
        repo.upsert_events([base.model_copy(update={
            "id": f"m{i}", "track": t.name, "lat": t.lat, "lon": t.lon, "date_start": day, "date_end": None,
            "seats_left": seats, "availability_note": None})])
    app.switch_page("app_pages/mapa.py").run()
    app.date_input(key="f_range").set_value((today - timedelta(days=30), today + timedelta(days=30))).run()
    assert not app.exception
    data = json.loads(app.get("deck_gl_json_chart")[0].proto.json)["layers"][0]["data"]
    assert len(data) == len(tracks)
    assert [p["name"].split(" (")[0] for p in data if p["free"]] == [tracks[0].name]  # wyprzedany i miniony - nie


def test_pages_work_after_code_reload(app, monkeypatch):
    """Po zmianie plików Streamlit wczytuje moduły od nowa; baza z pamięci podręcznej nie może zwracać starych klas."""
    app.switch_page("app_pages/terminy.py").run()
    assert not app.exception
    for name in [m for m in sys.modules if m == "trackday" or m.startswith("trackday.")]:
        monkeypatch.delitem(sys.modules, name)  # po teście wracają poprzednie moduły
    fresh = importlib.import_module("trackday.ui_common")
    assert fresh is not ui_common
    monkeypatch.setattr(fresh, "list_ollama_models", lambda url: ["qwen2.5:7b"])
    monkeypatch.setattr(fresh, "ollama_loaded", lambda *a, **k: True)
    for name in PAGES:
        app.switch_page(f"app_pages/{name}.py").run()
        assert not app.exception, (name, app.exception)


def test_scout_updates_only_chosen_sources(app, monkeypatch):
    repo = ui_common.get_repo(str(get_settings().db_path))
    sources = [Source(id=i, name=i.upper(), url=f"https://{i}.example/") for i in ("a", "b", "c")]
    repo.save_sources([*sources, sources[0].model_copy(update={"id": "off", "name": "OFF", "enabled": False})])
    base = next(e for e in repo.list_events() if not e.variants)
    repo.clear()
    repo.upsert_events([base.model_copy(update={"id": f"e{s.id}", "source_id": s.id, "organizer": s.name, "url": s.url})
                        for s in sources])
    runs = []

    def empty_page(self, src, data, report):  # strona bez terminów: zapisane terminy źródła dostają „nie ma na stronie”
        runs.append(src.id)
        return SourceReport(source_id=src.id, source_name=src.name), []

    monkeypatch.setattr(EventScoutAgent, "_process_source", empty_page)
    app.switch_page("app_pages/poszukiwacz.py").run()
    search = next(b.key for b in app.button if b.label.startswith("Szukaj"))
    app.multiselect(key="scout_sources").set_value(["b"])
    app.button(key=search).click().run()
    assert not app.exception and runs == ["b"]
    assert {e.source_id for e in repo.list_events() if e.missing_since} == {"b"}
    app.multiselect(key="scout_sources").set_value([])
    app.button(key=search).click().run()
    assert runs == ["b", "a", "b", "c"]  # bez wyboru - wszystkie aktywne
