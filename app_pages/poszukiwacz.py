"""Strona Agenta 1 - Poszukiwacz Terminów (Event Scout): uruchamianie wyszukiwania.

Logika agenta: trackday/agents/event_scout.py. Zebrane terminy są w zakładce Terminy (app_pages/terminy.py).
"""

from __future__ import annotations

from datetime import date

import pandas as pd
import streamlit as st

from trackday.agents.event_scout import EventScoutAgent, ScoutInput
from trackday.config import get_settings
from trackday.evaluation import golden_as_events
from trackday.llm import create_llm, is_local
from trackday.models import ScoutReport
from trackday.ui_common import agent_settings, get_repo, model_line, model_loading_notice, model_ready

settings = get_settings()
repo = get_repo(str(settings.db_path))
cfg = agent_settings("scout", settings)
model, api_key, ref_date = cfg.model, cfg.api_key, cfg.ref_date
ready = model_ready(model, settings)  # model lokalny spoza pamięci wczytuje się w tle

st.title("Poszukiwacz Terminów")
st.caption(":blue-badge[:material/travel_explore: Agent 1 · Poszukiwacz Terminów] Zbiera terminy torowań ze stron "
           "organizatorów i zapisuje je w bazie.")
model_line(cfg, settings)
if not ready:
    model_loading_notice(model, settings)

active_sources = [s for s in repo.list_sources() if s.enabled]
names = {s.id: s.name for s in active_sources}
if "scout_sources" in st.session_state:  # wybrane źródło mogło zostać w międzyczasie usunięte lub wyłączone
    st.session_state["scout_sources"] = [i for i in st.session_state["scout_sources"] if i in names]
# Formularz: zmiany pól nie uruchamiają agenta - dopiero przycisk lub Ctrl+Enter w polu tekstowym.
with st.form("scout"):
    if active_sources:
        picked = st.multiselect("Źródła do przeszukania", list(names), format_func=names.get, key="scout_sources",
                                placeholder=f"wszystkie aktywne ({len(names)})",
                                help="Wybierz jedno lub kilka, aby zaktualizować tylko ich terminy. Terminy "
                                     "z pozostałych źródeł zostają bez zmian. Nic nie wybrane = wszystkie aktywne.")
    else:
        picked = []
        st.markdown("Brak aktywnych źródeł.")
    st.caption("Listę stron edytujesz w zakładce **Źródła**; tu widać tylko aktywne.")
    pasted = st.text_area("Dodatkowo: wklej treść ogłoszenia / posta (jednorazowo)", height=120, key="scout_pasted",
                          placeholder="np. treść posta z Facebooka z terminem torowania")
    run_clicked = st.form_submit_button("Szukaj terminów (uruchom agenta)", type="primary",
                                        icon=":material/search:", disabled=not ready,
                                        help=None if ready else "Poczekaj, aż model się wczyta.")
    st.caption("Ctrl+Enter w polu tekstowym też uruchamia wyszukiwanie.")


def load_demo(reference_date: date) -> None:
    events = golden_as_events()
    repo.save_run(ScoutReport(run_id="demo", started_at=pd.Timestamp.now().to_pydatetime(),
                              model="demo (bez LLM)", reference_date=reference_date, events=events))
    st.session_state["report"] = repo.last_run()
    st.toast(f"Wczytano {len(events)} wydarzeń demonstracyjnych.")


def clear_events() -> None:
    repo.clear()
    st.session_state.pop("report", None)
    st.toast("Usunięto zebrane terminy.")


with st.container(horizontal=True):
    st.button("Tryb demo: wczytaj zestaw wzorcowy (bez LLM)", on_click=load_demo, args=(ref_date,))
    st.button("Wyczyść zebrane terminy", help="Lista źródeł i torów zostaje bez zmian.", on_click=clear_events)

if run_clicked:
    srcs = [s for s in active_sources if not picked or s.id in picked]
    if not srcs and not pasted.strip():
        msg = "Brak aktywnych źródeł - dodaj stronę w zakładce Źródła lub wklej treść."
        st.error(msg, icon=":material/error:")
        st.toast(msg, icon=":material/error:")
    elif not api_key and not is_local(model):
        msg = ("Agent nie wystartował: brak klucza ANTHROPIC_API_KEY. Wpisz go w pole „ANTHROPIC_API_KEY” "
               "w zakładce Agent → Model albo zapisz w pliku .env (wzór: .env.example) i uruchom aplikację ponownie. "
               "Możesz też wybrać model lokalny (Ollama) - działa za darmo, bez klucza.")
        st.error(msg, icon=":material/key_off:")
        st.toast("Brak klucza ANTHROPIC_API_KEY", icon=":material/key_off:")
    else:
        agent = EventScoutAgent(create_llm(model, settings, api_key=api_key), settings=settings, repository=repo)
        label = "Agent przeszukuje źródła…" + (" (model lokalny - może to potrwać kilka minut)" if is_local(model) else "")
        with st.status(label, expanded=True) as status:
            st.write(f"Źródła: {', '.join(s.name for s in srcs) or '-'}" + (" + wklejony tekst" if pasted.strip() else ""))
            report = agent.run(ScoutInput(sources=srcs, pasted_text=pasted or None, reference_date=ref_date))
            for step in report.steps:
                st.write(("✅ " if step.ok else "⚠️ ") + f"**{step.tool}** - {step.detail}")
            status.update(label=f"Gotowe: {len(report.events)} wydarzeń", state="complete")
        st.session_state["report"] = report
        with st.container(horizontal=True):
            st.page_link("app_pages/terminy.py", label="Zobacz terminy", icon=":material/calendar_month:")
            st.page_link("app_pages/raport.py", label="Raport agenta", icon=":material/receipt_long:")
