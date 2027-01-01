"""Strona Agenta 4 - Strażnik Miejsc (Availability Monitor).

Część aplikacji TrackDayAgents (uruchomienie: streamlit run app.py). Logika agenta: trackday/agents/seats.py.
Agent działa niezależnie od pozostałych - z bazy bierze terminy zebrane wcześniej przez Poszukiwacza Terminów
i sam sprawdza liczbę miejsc na stronach tych terminów.
"""

from __future__ import annotations

import streamlit as st

from trackday.agents.seats import SeatGuardAgent
from trackday.config import get_settings
from trackday.llm import create_llm, is_local
from trackday.models import SeatInput, SeatReport, WatchItem
from trackday.tools.dates import date_range
from trackday.tools.seats import DEFAULT_THRESHOLD
from trackday.ui_common import agent_settings, get_repo, model_line, model_loading_notice, model_ready
from trackday.ui_seats import alert_text, history_chart, seat_rows

settings = get_settings()
repo = get_repo(str(settings.db_path))
ASK, FORM = ":material/chat: Pytanie", ":material/edit_note: Formularz"
WATCH, WATCHED = ":material/visibility: Obserwuj", ":material/visibility_off: Przestań"

cfg = agent_settings("seats", settings)
model, api_key, ref_date = cfg.model, cfg.api_key, cfg.ref_date
ready = model_ready(model, settings)


def toggle_watch() -> None:
    """Klik „Obserwuj” / „Przestań” w tabeli wyników."""
    click, report = st.session_state.get("seat_click"), st.session_state.get("seat_report")
    if click is None or report is None or not 0 <= click.row < len(report.items):
        return
    item = report.items[click.row]
    if item.watched:
        repo.unwatch(item.event_id, item.choice)
    else:
        # bieżąca liczba miejsc jest już widoczna - powiadomienie dopiero przy następnej zmianie
        repo.watch(WatchItem(event_id=item.event_id, choice=item.choice, threshold=report.threshold,
                             last_seats=item.seats_left, last_note=item.note))
    item.watched = not item.watched


# ============================================================== FORMULARZ
st.title("Wolne miejsca")
st.caption(":violet-badge[:material/event_seat: Agent 4 · Strażnik Miejsc] Ile miejsc zostało w terminie i w każdej "
           "grupie, jak szybko ich ubywa i kiedy się kończą.")
model_line(cfg, settings)

events = repo.list_events(date_from=ref_date, hide_missing=True)
by_id = {e.id: e for e in events}

# przejście ze szczegółów terminu („Sprawdź miejsca”): id terminu w adresie (?termin=…)
pre = st.query_params.get("termin")
if pre is not None:
    del st.query_params["termin"]
if pre and pre in by_id:
    st.session_state["seat_events"] = [pre]
    st.session_state["seat_mode"] = FORM
    st.session_state.pop("seat_report", None)


def event_label(eid: str) -> str:
    e = by_id[eid]
    return " · ".join(x for x in (date_range(e.date_start, e.date_end), e.start_time, e.track, e.name, e.organizer) if x)


if not ready:
    model_loading_notice(model, settings)
mode = st.segmented_control(
    "Jak chcesz zapytać?", [ASK, FORM], default=ASK, required=True, key="seat_mode",
    help="Pytanie: agent sam odczyta tor, organizatora, grupę i daty. Formularz: wybierasz je z list.")
data = SeatInput(reference_date=ref_date)
with st.form("seats"):
    if mode == ASK:
        data.question = st.text_area(
            "Pytanie", key="seat_question", height=80,
            placeholder="np. Ile jest wolnych miejsc na Silesia Ring w czerwcu?  ·  Czy w grupie żółtej są jeszcze "
                        "miejsca w JC Group w styczniu?  ·  Co słychać w obserwowanych terminach?",
            help="Podaj tor, organizatora albo datę. Agent sprawdza terminy, które są już w bazie.").strip()
    else:
        data.event_ids = st.multiselect("Terminy z bazy", list(by_id), key="seat_events", format_func=event_label,
                                        placeholder="wszystkie pasujące do pól poniżej")
        c1, c2, c3 = st.columns(3)
        data.track = c1.selectbox("Tor", repo.distinct("track"), index=None, key="seat_track", placeholder="dowolny")
        data.organizer = c2.selectbox("Organizator", repo.distinct("organizer"), index=None, key="seat_org",
                                      placeholder="dowolny")
        data.group = c3.text_input("Grupa / poziom", key="seat_group", placeholder="np. żółta, A").strip() or None
        c4, c5, c6 = st.columns(3)
        data.date_start = c4.date_input("Terminy od", value=None, key="seat_from", format="DD.MM.YYYY")
        data.date_end = c5.date_input("Terminy do", value=None, key="seat_to", format="DD.MM.YYYY")
        data.threshold = c6.number_input("Mało miejsc: mniej niż", 1, 100, DEFAULT_THRESHOLD, key="seat_threshold",
                                         help="Ten próg dostaną też terminy, które zaczniesz obserwować.")
    data.refresh = st.toggle("Sprawdź teraz na stronach organizatorów", value=True, key="seat_refresh",
                             help="Wyłączone: liczby z ostatniego odczytu zapisanego w bazie.")
    submitted = st.form_submit_button("Sprawdź miejsca", type="primary", icon=":material/event_seat:",
                                      disabled=not ready, help=None if ready else "Poczekaj, aż model się wczyta.")

if submitted:
    chosen = data.event_ids or data.track or data.organizer or data.date_start or data.date_end
    if mode == ASK and not data.question:
        st.warning("Wpisz pytanie albo przełącz na formularz.", icon=":material/edit_note:")
    elif mode == FORM and not chosen:
        st.warning("Wybierz termin, tor, organizatora albo daty.", icon=":material/edit_note:")
    elif not api_key and not is_local(model):
        st.error("Model Claude wymaga klucza ANTHROPIC_API_KEY - wpisz go w zakładce Agent → Model albo wybierz model "
                 "lokalny (Ollama).", icon=":material/key_off:")
    else:
        agent = SeatGuardAgent(create_llm(model, settings, api_key=api_key), repo, settings)
        with st.status("Strażnik Miejsc sprawdza dostępność…", expanded=True) as status:
            report = agent.run(data)
            for step in report.steps:
                st.write((":material/check: " if step.ok else ":material/warning: ") + f"**{step.tool}** - {step.detail}")
            status.update(label="Gotowe" if report.answer else "Zakończono - zobacz komunikat",
                          state="complete" if report.answer else "error", expanded=False)
        st.session_state["seat_report"] = report

r: SeatReport | None = st.session_state.get("seat_report")
if r is not None:
    st.divider()
    if not r.in_scope:
        st.warning(r.message, title="Poza zakresem Strażnika Miejsc", icon=":material/block:")
    elif r.message:
        st.info(r.message, icon=":material/help:")
    else:
        badges = [f":green-badge[:material/public: sprawdzono stron: {r.pages_checked}]" if r.pages_checked
                  else ":gray-badge[:material/database: dane z bazy]"]
        badges += [f":blue-badge[{x}]" for x in (", ".join(r.tracks), r.organizer, r.group and f"grupa: {r.group}") if x]
        if r.date_start:
            badges.append(f":gray-badge[terminy {date_range(r.date_start, r.date_end)}]")
        used = f" :gray[model `{r.model}` · tokeny {r.input_tokens}/{r.output_tokens}]" if r.input_tokens else ""
        st.markdown(" ".join(badges) + used)
        for a in r.alerts:
            st.warning(alert_text(a, repo), icon=":material/notifications_active:")
        with st.container(horizontal=True):
            st.metric("Terminy", len({i.event_id for i in r.items}))
            st.metric("Z wolnymi miejscami", sum(i.state in ("wolne", "malo") for i in r.items),
                      help="Liczba wyborów: termin albo sesja × grupa.")
            st.metric(f"Mało miejsc (< {r.threshold})", sum(i.state == "malo" for i in r.items))
            st.metric("Wyprzedane", sum(i.state == "wyprzedane" for i in r.items))
            st.metric("Bez liczby miejsc", sum(i.state == "brak_danych" for i in r.items))
        if r.answer:
            with st.container(border=True, key="answer_seats"):
                st.markdown(f"**Odpowiedź Strażnika Miejsc:** {r.answer.summary}")
        table = seat_rows(r.items)
        table["Obserwuj"] = [WATCHED if i.watched else WATCH for i in r.items]
        st.dataframe(table, hide_index=True, alt="Wolne miejsca w terminach i grupach",
                     column_config={
                         "Link": st.column_config.LinkColumn(display_text="zapisy ↗"),
                         "Obserwuj": st.column_config.ButtonColumn(
                             "Obserwuj", type="tertiary", pinned=True, on_click=toggle_watch, key="seat_click",
                             help="Obserwowane terminy są w zakładce „Obserwowane / Powiadomienia”.")})
        history_chart(r.items, repo)
        notes = [f"{n} :gray[(model)]" for n in (r.answer.warnings if r.answer else [])] + \
            [f"{n} :gray[(walidacja agenta)]" for n in r.warnings]
        if notes:
            with st.expander(f"Uwagi i ograniczenia ({len(notes)})", icon=":material/warning:"):
                st.markdown("\n".join(f"- {n}" for n in notes))
        st.download_button("Pobierz wynik (JSON - kontrakt dla Doradcy)", r.model_dump_json(indent=2),
                           file_name=f"miejsca_{r.run_id}.json", mime="application/json", icon=":material/download:")
    with st.expander("Ślad działania agenta (kroki i narzędzia)"):
        for step in r.steps:
            st.write((":material/check: " if step.ok else ":material/warning: ")
                     + f"`{step.timestamp:%H:%M:%S}` **{step.tool}** - {step.detail}")
        if r.query:
            st.caption("Interpretacja pytania przez model:")
            st.json(r.query.model_dump(), expanded=False)
