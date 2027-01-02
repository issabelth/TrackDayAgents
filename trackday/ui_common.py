"""Wspólne elementy interfejsu Streamlit dla stron agentów (baza, lista modeli, wybór modelu)."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import date

import streamlit as st
from streamlit.runtime.scriptrunner import RerunData, get_script_run_ctx

from trackday.config import CLAUDE_MODELS, OLLAMA_PREFIX, Settings, get_settings
from trackday.llm import LLMError, is_local, list_ollama_models, ollama_loaded, ollama_warm_up
from trackday.models import TrackDayEvent
from trackday.sources import load_sources
from trackday.storage.db import EventRepository
from trackday.tools.normalize import default_track_defs
from trackday.ui_seats import watch_button


def get_repo(path: str) -> EventRepository:
    """Baza wspólna dla stron. Po zmianie plików .py Streamlit wczytuje moduły od nowa, a pamięć podręczna zostaje -
    dlatego kluczem jest też klasa: inaczej stara baza zwracałaby terminy starej klasy, których nowy kod nie przyjmuje."""
    return _open_repo(path, id(EventRepository))


@st.cache_resource(show_spinner=False)
def _open_repo(path: str, class_id: int) -> EventRepository:
    repo = EventRepository(path)
    repo.init_sources(load_sources())  # tylko przy pierwszym uruchomieniu
    repo.init_tracks(default_track_defs())
    return repo


@st.cache_data(ttl=60, show_spinner=False)
def model_options(ollama_url: str) -> dict[str, str]:
    """Modele lokalne (Ollama, darmowe) + modele Claude (płatne API)."""
    local = {f"{OLLAMA_PREFIX}{m}": f"{m} (lokalnie, za darmo)" for m in list_ollama_models(ollama_url)}
    return local | CLAUDE_MODELS


# ---------------------------------------------------------------- wczytywanie modelu lokalnego
WARMUP_RETRY_S = 30  # po błędzie (np. Ollama wyłączona) kolejna próba nie częściej niż co tyle sekund


@dataclass
class _Warmup:
    started: float = field(default_factory=time.time)
    thread: threading.Thread | None = None
    error: str | None = None
    done: float | None = None  # kiedy wczytanie się udało


@st.cache_resource
def _warmups() -> tuple[dict[str, _Warmup], threading.Lock]:
    """Wspólne dla wszystkich sesji: jeden wątek wczytujący na model, nawet gdy otwarto kilka stron."""
    return {}, threading.Lock()


def _warm(w: _Warmup, name: str, settings: Settings) -> None:
    try:
        ollama_warm_up(name, settings.ollama_url, settings.ollama_num_ctx)
        w.done = time.time()
    except LLMError as e:
        w.error = str(e)


def model_ready(model_id: str, settings: Settings) -> bool:
    """Czy model może od razu odpowiadać. Model lokalny spoza pamięci zaczyna się wczytywać w tle.

    Interfejs i dane z bazy są dostępne od razu - czeka tylko wysyłanie pytań do agenta.
    """
    if not model_id or not is_local(model_id):
        return True  # Claude (API) nie wymaga wczytywania
    name = model_id.removeprefix(OLLAMA_PREFIX)
    if ollama_loaded(name, settings.ollama_url, settings.ollama_num_ctx):
        return True
    state, lock = _warmups()
    with lock:
        w = state.get(name)
        if w is not None and w.done and time.time() - w.done < 60 and ollama_loaded(name, settings.ollama_url):
            return True  # właśnie wczytany z mniejszym oknem kontekstu (limit Ollamy) - bez pętli wczytywania
        running = w is not None and w.thread is not None and w.thread.is_alive()
        # nowe wczytanie: pierwszy raz, po wyładowaniu modelu przez Ollamę albo (po błędzie) co WARMUP_RETRY_S
        if w is None or (not running and (w.error is None or time.time() - w.started > WARMUP_RETRY_S)):
            w = state[name] = _Warmup()
            w.thread = threading.Thread(target=_warm, args=(w, name, settings), daemon=True,
                                        name=f"ollama-warmup-{name}")
            w.thread.start()
    return False


def _request_app_rerun() -> None:
    """Przeładowanie całej strony po zakończeniu bieżącego odświeżenia fragmentu.

    Odpowiednik st.rerun(), ale bez wyjątku RerunException w kodzie projektu, na którym zatrzymywał się
    debugger VS: zgłoszenie odbiera sam Streamlit, gdy fragment się zakończy. Po wywołaniu trzeba od razu
    wyjść z fragmentu - kolejne st.* przerwałoby go wyjątkiem.
    """
    ctx = get_script_run_ctx()
    # Przy przebiegu całej strony nic nie zgłaszamy (przerwałoby to skrypt) - zrobi to kolejne odświeżenie fragmentu.
    if ctx is None or ctx.script_requests is None or not ctx.fragment_ids_this_run:
        return
    ctx.script_requests.request_rerun(RerunData(
        query_string=ctx.query_string, page_script_hash=ctx.page_script_hash,
        cached_message_hashes=ctx.cached_message_hashes, context_info=ctx.context_info))


@st.fragment(run_every="2s")
def model_loading_notice(model_id: str, settings: Settings) -> None:
    """Komunikat „model się wczytuje”; gdy model jest gotowy - przeładowanie strony (włącza przycisk)."""
    if model_ready(model_id, settings):
        _request_app_rerun()  # cała strona: przycisk wysyłania przestaje być wyłączony
        return
    name = model_id.removeprefix(OLLAMA_PREFIX)
    w = _warmups()[0].get(name)
    if w is not None and w.error:
        st.warning(f"Nie udało się wczytać modelu {name}: {w.error} Kolejna próba za chwilę - możesz też wybrać "
                   "inny model.", icon=":material/error:")
    else:
        waited = f" ({time.time() - w.started:.0f} s)" if w else ""
        st.info(f"Wczytuję model **{name}** do pamięci{waited} - pierwsze pytanie po uruchomieniu lub po kilku "
                "minutach przerwy. Dane możesz już przeglądać; wysyłanie pytań włączy się samo.",
                icon=":material/hourglass_top:")


# ---------------------------------------------------------------- ustawienia agentów (zakładka Agent → Model)
AGENT_NAMES = {"scout": "Poszukiwacz Terminów", "nav": "Nawigator", "wx": "Meteorolog", "seats": "Strażnik Miejsc"}
SAME_MODEL = "— ten sam co wyżej —"


@dataclass
class AgentSettings:
    model: str
    api_key: str | None
    ref_date: date


def init_agent_settings(settings: Settings) -> None:
    """Wartości domyślne; model, którego już nie ma (np. usunięty z Ollamy), wraca do domyślnego."""
    model_ids = list(model_options(settings.ollama_url))
    if st.session_state.get("cfg_model") not in model_ids:
        st.session_state["cfg_model"] = settings.model if settings.model in model_ids else model_ids[0]
    if not st.session_state.get("cfg_ref_date"):
        st.session_state["cfg_ref_date"] = date.today()
    for agent in AGENT_NAMES:
        if st.session_state.get(f"cfg_model_{agent}") not in [SAME_MODEL, *model_ids]:
            st.session_state[f"cfg_model_{agent}"] = SAME_MODEL


def agent_settings(agent: str, settings: Settings) -> AgentSettings:
    """Model, klucz i data referencyjna wybrane dla agenta w zakładce Agent → Model."""
    init_agent_settings(settings)
    own = st.session_state[f"cfg_model_{agent}"]
    return AgentSettings(model=st.session_state["cfg_model"] if own == SAME_MODEL else own,
                         api_key=settings.api_key or st.session_state.get("cfg_api_key") or None,
                         ref_date=st.session_state["cfg_ref_date"])


def model_line(cfg: AgentSettings, settings: Settings) -> None:
    """Wiersz pod tytułem strony agenta: wybrany model, ewentualnie inna data „dziś” i link do ustawień."""
    name = model_options(settings.ollama_url).get(cfg.model, cfg.model)
    other_day = f" · „dziś” = {cfg.ref_date:%d.%m.%Y}" if cfg.ref_date != date.today() else ""
    with st.container(horizontal=True, vertical_alignment="center"):
        st.caption(f"Model: {name}{other_day}", width="content")
        st.page_link("app_pages/model.py", label="Zmień", icon=":material/tune:")


# bladoczerwony przycisk (ciemny tekst - czytelny w jasnym i ciemnym motywie)
REPORT_BUTTON_CSS = """<style>
[class*="st-key-report_"] button {background: #f6cfcf; border-color: #e5a3a3; color: #7a1f1f;}
[class*="st-key-report_"] button:is(:hover, :focus, :active) {background: #f0b9b9; border-color: #d98585;
 color: #7a1f1f;}
</style>"""


def report_button(e: TrackDayEvent) -> None:
    """„Zgłoś błędny termin” albo - dla zgłoszonego - znacznik „do weryfikacji” i cofnięcie zgłoszenia."""
    repo = get_repo(str(get_settings().db_path))
    # stan z bazy, a nie z ``e``: w oknie dialogowym po kliknięciu odświeża się tylko okno, ze starymi danymi
    saved = repo.get_event(e.id)
    if saved is None:
        return
    if saved.reported_at:
        st.badge(f"Do weryfikacji od {saved.reported_at:%d.%m.%Y}", icon=":material/flag:", color="orange")
        st.button("Cofnij zgłoszenie", key=f"unreport_{e.id}", icon=":material/undo:", type="tertiary",
                  on_click=repo.set_reported, args=(e.id, False))
    else:
        st.html(REPORT_BUTTON_CSS)
        st.button("Zgłoś błędny termin", key=f"report_{e.id}", icon=":material/flag:",
                  on_click=repo.set_reported, args=(e.id, True),
                  help="Oznacza termin jako „do weryfikacji”. Termin zostaje na liście, a oznaczenie "
                       "przetrwa kolejne wyszukiwania. Zgłoszone terminy są w zakładce „Do weryfikacji”.")


def event_details(e: TrackDayEvent, report: bool = True) -> None:
    """Karta szczegółów terminu (cena, miejsca, zapisy, przejście do Meteorologa i Strażnika) - Poszukiwacz i Nawigator.
    ``report=False`` - bez przycisku zgłoszenia (zakładka „Do weryfikacji” ma własne przyciski)."""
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
        st.page_link("app_pages/straznik.py", label="Sprawdź miejsca (Strażnik Miejsc)",
                     icon=":material/event_seat:", query_params={"termin": e.id},
                     help="Otwiera stronę Strażnika Miejsc z tym terminem.")
        if report:
            watch_button(e, get_repo(str(get_settings().db_path)))
            report_button(e)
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
