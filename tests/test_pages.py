"""Każda zakładka menu otwiera się bez wyjątku (na pustej, tymczasowej bazie z danymi wzorcowymi)."""

from datetime import date
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from trackday import ui_common
from trackday.evaluation import golden_as_events
from trackday.storage.db import EventRepository

ROOT = Path(__file__).resolve().parents[1]
PAGES = ["poszukiwacz", "nawigator", "meteorolog", "terminy", "mapa", "zrodla", "tory", "raport", "o_agencie", "model",
         "obserwowane"]


@pytest.fixture
def app(tmp_path, monkeypatch):
    db = tmp_path / "t.db"
    EventRepository(db).upsert_events([e.model_copy(update={"date_start": date.today(), "date_end": None})
                                       for e in golden_as_events()])
    monkeypatch.setenv("TRACKDAY_DB_PATH", str(db))
    monkeypatch.setattr(ui_common, "list_ollama_models", lambda url: ["qwen2.5:7b"])
    monkeypatch.setattr(ui_common, "ollama_loaded", lambda *a, **k: True)
    ui_common.model_options.clear()
    ui_common.get_repo.clear()
    yield AppTest.from_file(str(ROOT / "app.py"), default_timeout=30).run()
    ui_common.model_options.clear()
    ui_common.get_repo.clear()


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
