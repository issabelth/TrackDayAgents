"""Wspólne elementy interfejsu Streamlit dla stron agentów (baza, lista modeli, wybór modelu)."""

from __future__ import annotations

import streamlit as st

from trackday.config import CLAUDE_MODELS, OLLAMA_PREFIX, Settings
from trackday.llm import list_ollama_models
from trackday.models import TrackDayEvent
from trackday.sources import load_sources
from trackday.storage.db import EventRepository
from trackday.tools.normalize import default_track_defs


@st.cache_resource
def get_repo(path: str) -> EventRepository:
    repo = EventRepository(path)
    repo.init_sources(load_sources())  # tylko przy pierwszym uruchomieniu
    repo.init_tracks(default_track_defs())
    return repo


@st.cache_data(ttl=60, show_spinner=False)
def model_options(ollama_url: str) -> dict[str, str]:
    """Modele lokalne (Ollama, darmowe) + modele Claude (płatne API)."""
    local = {f"{OLLAMA_PREFIX}{m}": f"{m} (lokalnie, za darmo)" for m in list_ollama_models(ollama_url)}
    return local | CLAUDE_MODELS


def default_model_index(model_ids: list[str], settings: Settings) -> int:
    return model_ids.index(settings.model) if settings.model in model_ids else 0


def event_details(e: TrackDayEvent) -> None:
    """Karta szczegółów terminu (cena, miejsca, zapisy, przejście do Meteorologa) - Poszukiwacz i Nawigator."""
    st.markdown(f"**{e.name}**" + (f" · {e.start_time}" if e.start_time else "")
                + (f" · {e.track_layout}" if e.track_layout else "") + f" · {e.organizer}")
    m1, m2, m3 = st.columns(3)
    m1.metric("Cena", f"{e.price:g} {e.currency}" if e.price is not None else "brak")
    m2.metric("Wolne miejsca", e.seats_left if e.seats_left is not None else (e.availability_note or "?"))
    m3.metric("Pewność ekstrakcji", f"{e.confidence:.0%}")
    with st.container(horizontal=True):
        st.link_button("Strona wydarzenia / zapisy", e.url, icon=":material/open_in_new:")
        # Przejście do drugiego agenta uruchamia UŻYTKOWNIK - agenci nie współpracują automatycznie.
        # Link (a nie przycisk + st.switch_page): nawigacja odbywa się w przeglądarce, bez wyjątku
        # RerunException w skrypcie, na którym zatrzymywał się debugger VS. Termin trafia w adresie strony.
        st.page_link("app_pages/meteorolog.py", label="Sprawdź pogodę (Meteorolog)",
                     icon=":material/partly_cloudy_day:", query_params={"termin": e.id},
                     help="Otwiera stronę Meteorologa z tym terminem i torem.")
    if e.first_seen and e.last_seen:
        st.caption(f"W bazie od {e.first_seen:%d.%m.%Y %H:%M} · ostatnio potwierdzony na stronie "
                   f"{e.last_seen:%d.%m.%Y %H:%M}")
    if e.missing_since:
        st.warning(f"Ostatnie wyszukiwanie ({e.missing_since:%d.%m.%Y}) nie znalazło już tego terminu na "
                   "stronie organizatora - mógł zostać odwołany lub zdjęty.")
    if e.price_note:
        st.caption(f"Cena: {e.price_note}")
    if e.issues:
        st.warning("Uwagi walidacji: " + "; ".join(e.issues))
