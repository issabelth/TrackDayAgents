"""Strona Agenta 3 - Meteorolog (Weather Agent).

Część aplikacji TrackDayAgents (uruchomienie: streamlit run app.py). Logika agenta: trackday/agents/weather.py.
Agent działa niezależnie od Poszukiwacza Terminów - zebrane terminy służą tu tylko jako wygodny wybór
toru i daty (wybiera je użytkownik).
"""

from __future__ import annotations

from datetime import date

import streamlit as st

from trackday.agents.prompts import WEATHER_ASSESS_SYSTEM, WEATHER_PARSE_SYSTEM
from trackday.agents.weather import WeatherAgent, fallback_windows
from trackday.config import get_settings
from trackday.llm import create_llm, is_local
from trackday.models import PATTERN_LABELS, VERDICT_LABELS, WeatherAssessment, WeatherInput, WeatherQuery, \
    WeatherReport
from trackday.tools.weather import ATTRIBUTION, DEFAULT_RIDE_END, DEFAULT_RIDE_START
from trackday.ui_common import default_model_index, get_repo, model_loading_notice, model_options, model_ready
from trackday.ui_weather import climate_chart, day_chart, hours_frame, windows_frame

settings = get_settings()
repo = get_repo(str(settings.db_path))

NO_EVENT = "— bez wydarzenia —"
ASK, FORM = ":material/chat: Pytanie", ":material/edit_note: Formularz"
NO_TRACK = "— z terminu —"
BASIS_BADGES = {
    "prognoza": ":green-badge[:material/schedule: prognoza godzinowa]",
    "historia": ":gray-badge[:material/history: dane historyczne]",
    "statystyka": ":orange-badge[:material/query_stats: statystyka - nie prognoza]",
    "brak_danych": ":gray-badge[brak danych]",
}
VERDICT_ICONS = {"dobre": ":material/check_circle:", "dobre_z_zastrzezeniami": ":material/info:",
                 "ryzykowne": ":material/warning:", "nie_oplaca_sie": ":material/cancel:",
                 "brak_oceny": ":material/help:"}

# ============================================================== SIDEBAR
with st.sidebar:
    st.header(":material/partly_cloudy_day: Meteorolog", divider="orange")
    st.caption("Agent 3 · ocena pogody i warunków do jazdy na torze")
    models = model_options(settings.ollama_url)
    model_ids = list(models)
    model = st.selectbox("Model językowy", model_ids, format_func=models.get, key="wx_model",
                         index=default_model_index(model_ids, settings),
                         help="Ten sam wybór modeli co u Poszukiwacza Terminów. Modele lokalne (Ollama) są "
                              "darmowe; Claude wymaga klucza API.")
    api_key = settings.api_key or st.text_input("ANTHROPIC_API_KEY (tylko dla modeli Claude)", type="password",
                                                key="wx_api_key", help="Klucz nie jest zapisywany.")
    ready = model_ready(model, settings)  # model lokalny spoza pamięci wczytuje się w tle
    ref_date = st.date_input("Data referencyjna („dziś”)", value=date.today(), key="wx_ref_date",
                             help="Względem niej agent rozumie „jutro”, „w sobotę” i wybiera prognozę, "
                                  "dane historyczne albo statystykę.")
    st.caption(ATTRIBUTION)

# ============================================================== FORMULARZ
st.title("Pogoda na torze")
st.caption(":orange-badge[:material/partly_cloudy_day: Agent 3 · Meteorolog] Ocena warunków do jazdy godzina po "
           "godzinie: kiedy pada, kiedy tor wyschnie i do której warto zostać.")

tab_check, tab_about = st.tabs(["Sprawdź pogodę", "O agencie"])

events = repo.list_events(date_from=date.today())
events_by_id = {e.id: e for e in events}
tracks = [t.name for t in repo.list_tracks()]

# przejście z Poszukiwacza Terminów („Sprawdź pogodę” przy terminie): id terminu przychodzi w adresie (?termin=…);
# usuwamy go z adresu, żeby kolejne odświeżenia nie nadpisywały wyboru użytkownika.
pre = st.query_params.get("termin")
if pre is not None:
    del st.query_params["termin"]
if pre and pre in events_by_id:
    st.session_state["wx_event"] = pre
    st.session_state["wx_mode"] = FORM  # termin wybrany w formularzu
    st.session_state.pop("wx_report", None)  # stary wynik dotyczył innego terminu


def event_label(eid: str) -> str:
    if eid == NO_EVENT:
        return eid
    e = events_by_id[eid]
    when = f"{e.date_start:%d.%m.%Y}" + (f"-{e.date_end:%d.%m}" if e.date_end else "")
    return " · ".join(x for x in (when, e.start_time, e.track, e.name, e.organizer) if x)


with tab_check:
    if not ready:
        model_loading_notice(model, settings)
    mode = st.segmented_control(
        "Jak chcesz zapytać?", [ASK, FORM], default=ASK, required=True, key="wx_mode",
        help="Pytanie: agent sam odczyta tor, datę i godziny. Formularz: wybierasz termin z bazy albo tor i datę.")
    question, ev_id, track, day = "", NO_EVENT, NO_TRACK, None
    hours = (DEFAULT_RIDE_START, DEFAULT_RIDE_END)
    with st.form("weather"):
        if mode == ASK:
            question = st.text_area(
                "Pytanie", key="wx_question", height=80,
                placeholder="np. Czy w sobotę od 13:00 będzie sucho na Torze Poznań?",
                help="Agent sam odczyta tor, datę i godziny jazdy (domyślnie 8:00-18:00).")
        else:
            c1, c2, c3 = st.columns([3, 2, 2])
            ev_id = c1.selectbox("Termin z bazy (Poszukiwacz Terminów)", [NO_EVENT] + list(events_by_id),
                                 key="wx_event", format_func=event_label,
                                 help="Zebrane terminy - tor, data i godzina rozpoczęcia zostaną użyte do oceny.")
            track = c2.selectbox("Tor", [NO_TRACK] + tracks, key="wx_track",
                                 help="Zamiast terminu z bazy: dowolny tor (ma pierwszeństwo przed torem terminu).")
            day = c3.date_input("Data", value=None, key="wx_day", format="DD.MM.YYYY",
                                help="Zamiast terminu z bazy: dowolny dzień (ma pierwszeństwo przed datą terminu).")
            hours = st.slider("Godziny jazdy", 0, 24, (DEFAULT_RIDE_START, DEFAULT_RIDE_END), key="wx_hours",
                              format="%d:00", help="Domyślnie 8:00-18:00. Przy terminie z bazy, jeśli suwak "
                                                   "zostawisz bez zmian, początek to godzina rozpoczęcia terminu.")
        submitted = st.form_submit_button("Sprawdź pogodę", type="primary", icon=":material/partly_cloudy_day:",
                                          disabled=not ready,
                                          help=None if ready else "Poczekaj, aż model się wczyta.")

    if submitted:
        hours_changed = tuple(hours) != (DEFAULT_RIDE_START, DEFAULT_RIDE_END)
        data = WeatherInput(question=question.strip(), reference_date=ref_date,
                            start_hour=hours[0] if hours_changed else None,
                            end_hour=hours[1] if hours_changed else None)
        if ev_id != NO_EVENT:
            e = events_by_id[ev_id]
            data.track, data.date_start, data.date_end, data.event_name = e.track, e.date_start, e.date_end, e.name
            if e.start_time and not hours_changed:
                data.start_hour = int(e.start_time[:2])
        if track != NO_TRACK:
            data.track = track
        if day:
            data.date_start, data.date_end = day, None

        if mode == ASK and not data.question:
            st.warning("Wpisz pytanie albo przełącz na formularz.", icon=":material/edit_note:")
        elif mode == FORM and not (data.track and data.date_start):
            st.warning("Wybierz termin z bazy albo tor i datę.", icon=":material/edit_note:")
        elif not api_key and not is_local(model):
            st.error("Model Claude wymaga klucza ANTHROPIC_API_KEY - wpisz go w panelu bocznym albo wybierz model "
                     "lokalny (Ollama).", icon=":material/key_off:")
        else:
            agent = WeatherAgent(create_llm(model, settings, api_key=api_key), settings=settings, repository=repo)
            label = "Meteorolog sprawdza pogodę…" + (" (model lokalny - ok. 20-60 s)" if is_local(model) else "")
            with st.status(label, expanded=True) as status:
                report = agent.run(data)
                for step in report.steps:
                    st.write((":material/check: " if step.ok else ":material/warning: ")
                             + f"**{step.tool}** - {step.detail}")
                status.update(label="Gotowe" if report.assessment else "Zakończono - zobacz komunikat",
                              state="complete" if report.assessment else "error", expanded=False)
            st.session_state["wx_report"] = report

    r: WeatherReport | None = st.session_state.get("wx_report")
    if r is not None:
        st.divider()
        if not r.in_scope:
            st.warning(r.message, title="Poza zakresem Meteorologa", icon=":material/block:")
        elif r.message and not r.days and not r.climate:
            st.info(r.message, icon=":material/help:")
        else:
            st.subheader(f"{r.track} · {r.date_start:%d.%m.%Y}"
                         + (f" - {r.date_end:%d.%m.%Y}" if r.date_end and r.date_end != r.date_start else ""))
            st.markdown(BASIS_BADGES[r.data_basis] + f" :gray[model `{r.model}` · tokeny "
                        f"{r.input_tokens}/{r.output_tokens}]")
            if r.message:
                st.error(r.message, icon=":material/error:")
            a: WeatherAssessment | None = r.assessment
            if a:
                with st.container(border=True):
                    st.markdown(f"**Ocena Meteorologa:** {a.summary}")
                    st.caption(f"Pewność oceny: {a.confidence:.0%}")
            assess_by_day = {d.date: d for d in (a.days if a else [])}

            for dw in r.days:
                da = assess_by_day.get(dw.day.isoformat())
                verdict = da.verdict if da else dw.verdict
                with st.container(border=True):
                    st.markdown(f"#### {VERDICT_ICONS[verdict]} {dw.day:%d.%m.%Y} · {VERDICT_LABELS[verdict]}")
                    st.markdown(f":material/routine: Przebieg dnia: **{PATTERN_LABELS[dw.pattern]}**")
                    with st.container(horizontal=True):
                        st.metric("Najlepiej jeździć", (da.best_window if da and da.best_window else None)
                                  or (f"{dw.best_window[0]:%H:%M}-{dw.best_window[1]:%H:%M}" if dw.best_window
                                      else "brak 2 h suchej jazdy"))
                        st.metric("Spakuj się do", (da.leave_by if da and da.leave_by else None)
                                  or (f"{dw.leave_by:%H:%M}" if dw.leave_by else "—"))
                        st.metric("Temperatura", f"{round(dw.temp_min) + 0} do {round(dw.temp_max) + 0}°C"
                                  if dw.temp_min is not None else "?")  # +0: bez „-0”
                        st.metric("Opady przed startem", f"{dw.pre_rain_mm:.1f} mm",
                                  help="Suma opadów w 12 h przed rozpoczęciem jazdy (np. nocna ulewa).")
                    if da:
                        st.markdown(da.comment)
                    windows = da.time_windows if da and da.time_windows else fallback_windows(dw)
                    st.altair_chart(day_chart(dw, windows), alt=f"Pogoda godzinowa {dw.day:%d.%m} na torze "
                                    f"{r.track}: temperatura, opad i ocena jazdy")
                    st.dataframe(windows_frame(windows), hide_index=True, width="stretch",
                                 column_order=["Od", "Do", "Nawierzchnia", "Jazda", "Komentarz"],
                                 alt=f"Przedziały godzin jazdy {dw.day:%d.%m} z oceną")
                    for note in dw.notes:
                        st.caption(f":material/info: {note}")
                    with st.expander("Dane godzinowe (Open-Meteo)"):
                        st.dataframe(hours_frame(dw).drop(columns=["h", "h_end"]), hide_index=True,
                                     width="stretch", alt=f"Dane pogodowe godzina po godzinie {dw.day:%d.%m}")

            for c in r.climate:
                da = assess_by_day.get(c.day.isoformat())
                with st.container(border=True):
                    verdict = da.verdict if da else "brak_oceny"
                    st.markdown(f"#### {VERDICT_ICONS[verdict]} {c.day:%d.%m.%Y} · {VERDICT_LABELS[verdict]} "
                                f"(statystycznie)")
                    st.caption(f"Prognoza godzinowa będzie dostępna ok. 16 dni przed terminem. Poniżej: jak było w tym "
                               f"terminie (±3 dni) w latach {c.years[0]}-{c.years[-1]} ({c.samples} dni).")
                    with st.container(horizontal=True):
                        st.metric("Dni z deszczem", f"{c.rainy_day_pct:.0f}%", help="Opad ≥1 mm w godzinach jazdy")
                        st.metric("Mokry start", f"{c.wet_start_pct:.0f}%",
                                  help="≥2 mm w 12 h przed rozpoczęciem jazdy")
                        st.metric("Średnio maks.", f"{c.avg_tmax:.0f}°C" if c.avg_tmax is not None else "?")
                        st.metric("Średnio min.", f"{c.avg_tmin:.0f}°C" if c.avg_tmin is not None else "?")
                        st.metric("Porywy (średnio maks.)", f"{c.avg_max_gust:.0f} km/h"
                                  if c.avg_max_gust is not None else "?")
                    if da:
                        st.markdown(da.comment)
                    st.altair_chart(climate_chart(c), alt=f"Odsetek dni z opadem w porach dnia około {c.day:%d.%m}")

            if a and a.tips:
                st.markdown("**Wskazówki:**\n" + "\n".join(f"- {t}" for t in a.tips))
            notes = (a.warnings if a else []) + r.warnings
            if notes:
                with st.expander(f"Uwagi i ograniczenia ({len(notes)})", icon=":material/warning:"):
                    for n in (a.warnings if a else []):
                        st.markdown(f"- {n} :gray[(model)]")
                    for n in r.warnings:
                        st.markdown(f"- {n} :gray[(walidacja agenta)]")
            with st.expander("Ślad działania agenta (kroki i narzędzia)"):
                for step in r.steps:
                    st.write((":material/check: " if step.ok else ":material/warning: ")
                             + f"`{step.timestamp:%H:%M:%S}` **{step.tool}** - {step.detail}")
                if r.query:
                    st.caption("Interpretacja pytania przez model:")
                    st.json(r.query.model_dump(), expanded=False)
            st.download_button("Pobierz wynik (JSON - kontrakt dla Doradcy)", r.model_dump_json(indent=2),
                               file_name=f"pogoda_{r.run_id}.json", mime="application/json",
                               icon=":material/download:")

with tab_about:
    st.markdown("""
**Nazwa:** Meteorolog (Weather Agent) · **Rola:** ocena pogody i warunków do jazdy na torze w konkretnym terminie,
z rozbiciem na godziny (kiedy pada, kiedy tor wyschnie, do której warto zostać).

**Dane wejściowe:** pytanie w języku naturalnym albo formularz: termin z bazy lub tor i data, godziny jazdy.
**Wynik:** `WeatherReport` - dane godzinowe, okna opadów, wzorzec dnia i ocena modelu (`WeatherAssessment`).

**Przepływ:** `llm_interpret` (zakres roli, tor, daty) → `resolve_track` → Open-Meteo: prognoza (≤16 dni) /
archiwum / statystyka z 10 lat → analiza godzinowa w kodzie (model schnięcia toru) → `llm_assess` →
`validate` (zgodność godzin z danymi, limity pewności).

**Nie robi:** wyszukiwania terminów (Poszukiwacz Terminów), odległości (Nawigator), miejsc i cen (Strażnik Miejsc),
rekomendacji zakupu (Doradca) - na takie pytania odpowiada, że to poza jego rolą.
""")
    with st.expander("Instrukcja: interpretacja pytania"):
        st.code(WEATHER_PARSE_SYSTEM, language="markdown")
    with st.expander("Instrukcja: ocena warunków"):
        st.code(WEATHER_ASSESS_SYSTEM, language="markdown")
    with st.expander("Schematy wyniku modelu (JSON Schema)"):
        st.json({"WeatherQuery": WeatherQuery.model_json_schema(),
                 "WeatherAssessment": WeatherAssessment.model_json_schema()}, expanded=False)
