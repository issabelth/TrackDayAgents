"""Terminy: filtry, kalendarz i lista torowań zebranych przez Poszukiwacza Terminów."""

from __future__ import annotations

from datetime import date, timedelta

import pandas as pd
import streamlit as st

from trackday.config import get_settings
from trackday.models import ScoutReport
from trackday.tools.dates import date_range
from trackday.ui_common import event_details, get_repo
from trackday.ui_events import filters_panel
from trackday.ui_seats import bulk_watch
from trackday.ui_theme import theme_css
from trackday.views import (MONTHS, WEEKDAYS, DayGroup, by_date, chip_label, day_key, month_weeks, overlaps,
                            period_title, shift_month, track_colors, week_of)

# Animacja ładowania na środku okna głównego, zanim pojawią się dane (pierwsze uruchomienie: baza).
# Kontener znika (loading.empty()) tuż przed wyświetleniem właściwej treści strony.
loading = st.empty()
with loading.container(horizontal_alignment="center"):
    st.space(160)
    with st.spinner("Ładowanie terminów…"):
        repo = get_repo(str(get_settings().db_path))
        n_saved = len(repo.list_events())
loading.empty()

today = date.today()
st.title("Torowania motocyklowe")
st.caption("Jedna lista terminów od wielu organizatorów - dane zebrane przez agenta „Poszukiwacz Terminów”.")
metrics = st.container()  # liczby zależą od filtrów, które są niżej
found = filters_panel(repo)
events, days, n_hidden = found.events, found.days, found.n_hidden

# Miesiące mają różną długość: w krótkim widok dobijał do końca strony i przyciski ◀ ▶ skakały. Kalendarz ma więc
# minimalną wysokość: gdy przyciski są na ekranie, strona nigdy nie jest przewinięta do samego dołu.
CALENDAR_CSS = "<style>.st-key-cal_body {min-height: calc(100vh - 280px);}</style>"

c1, c2, c3, c4 = metrics.columns(4)
c1.metric("Dni z terminami", len({day for d in days for day in d.dates}))
c2.metric("Wybory (sesja × grupa)", sum(len(d.rows) for d in days))
c3.metric("Organizatorzy", len({e.organizer for e in events}))
low = [r for d in days for r in d.rows if isinstance(r["Wolne miejsca"], int) and 0 < r["Wolne miejsca"] < 3]
c4.metric("Prawie wyprzedane (<3 miejsca)", len(low))
if not n_saved:
    st.info("Brak zapisanych terminów. Sprawdź listę stron w zakładce **Źródła**, a potem w **Agenci → "
            "Poszukiwacz Terminów** kliknij **Szukaj terminów** (albo wczytaj tryb demo).")
elif not events:
    st.info(f"Żaden z zapisanych terminów ({n_saved}) nie pasuje do filtrów - zmień je powyżej "
            "albo kliknij **Wyczyść filtry**.")
else:
    with st.expander(f"Obserwuj grupowo terminy z filtrów ({len(events)})", icon=":material/add_alert:", key="bulk_box"):
        bulk_watch(events, repo, "bulk")
    colors = track_colors(days)
    on_date = by_date(days)
    watched_ids = {w.event_id for w in repo.list_watched()}

    def choices_table(d: DayGroup, compact: bool) -> None:
        cols = (["Godzina", "Grupa", "Wolne miejsca", "Cena"] if compact else
                ["Godzina", "Wydarzenie", "Nitka / odmiana", "Grupa", "Wolne miejsca", "Cena", "Sesja",
                 "Organizator", "Link", "Uwagi"])
        st.dataframe(
            pd.DataFrame(d.rows).astype({"Wolne miejsca": str}), width="stretch", hide_index=True,
            column_order=cols,
            column_config={
                "Link": st.column_config.LinkColumn("Link", display_text="otwórz ↗"),
                "Cena [zł]": None,
                "Organizator": None if len(d.organizers) == 1 else st.column_config.TextColumn(),
                "Wolne miejsca": st.column_config.TextColumn(),
            },
            alt=f"Wybory: {date_range(d.day, d.end)}, tor {d.track}",
        )

    # po zamknięciu okna strona się odświeża - w kalendarzu od razu widać zgłoszone terminy
    @st.dialog("Szczegóły terminu", width="large", on_dismiss="rerun")
    def day_dialog(d: DayGroup) -> None:
        st.html(theme_css())  # odświeżenie samego okna gubi style strony (wspólne miejsce na same style)
        st.markdown(f"### :{colors[d.track]}[●] {d.track}")
        st.caption(f"{d.date_label()} · {', '.join(d.organizers)}")
        choices_table(d, compact=False)
        for e in d.events:
            with st.container(border=True):
                event_details(e)

    def open_details(key: str, card_key: str) -> None:
        st.session_state[card_key] = False  # zamknij kartę, zanim pokaże się okno
        st.session_state["cal_dialog"] = key

    def day_card(d: DayGroup, card_key: str) -> None:
        """Rozwinięty wpis (jak karta wydarzenia w Kalendarzu Google)."""
        with st.container(width=560):
            st.markdown(f"**:{colors[d.track]}[●] {d.track}**")
            st.caption(f"{d.date_label()} · {', '.join(d.organizers)}")
            st.markdown("\n".join(f"- {e.start_time + ' · ' if e.start_time else ''}{e.name}" for e in d.events))
            choices_table(d, compact=True)
            links = {e.url: e.start_time for e in d.events}
            with st.container(horizontal=True):
                for url, time in links.items():
                    st.link_button(f"Zapisy {time}" if time and len(links) > 1 else "Zapisy", url,
                                   icon=":material/open_in_new:")
                st.button("Pełne szczegóły", key=f"more_{card_key}", icon=":material/info:",
                          on_click=open_details, args=(day_key(d), card_key))

    # ---- pasek nawigacji (jak w Kalendarzu Google)
    if "cal_anchor" not in st.session_state:
        upcoming = [max(d.day, today) for d in days if d.last_day >= today]
        st.session_state["cal_anchor"] = upcoming[0] if upcoming else days[0].day

    def move(step: int) -> None:
        a = st.session_state["cal_anchor"]
        st.session_state["cal_anchor"] = (a + timedelta(days=7 * step) if st.session_state.get("cal_view") == "week"
                                          else shift_month(a, step))

    def go_to(day: date) -> None:
        st.session_state["cal_anchor"] = day

    view_names = {"month": ":material/calendar_month: Miesiąc", "week": ":material/view_week: Tydzień",
                  "list": ":material/list: Lista"}
    with st.container(horizontal=True, vertical_alignment="center"):
        view = st.session_state.get("cal_view", "month")
        anchor: date = st.session_state["cal_anchor"]
        if view != "list":
            st.button("Dziś", on_click=go_to, args=(today,))
            st.button("", icon=":material/chevron_left:", key="cal_prev", on_click=move, args=(-1,),
                      help="Poprzedni okres", type="tertiary")
            st.button("", icon=":material/chevron_right:", key="cal_next", on_click=move, args=(1,),
                      help="Następny okres", type="tertiary")
            st.markdown(f"#### {period_title(anchor, view)}")
        st.space("stretch")
        view = st.segmented_control("Widok", list(view_names), format_func=view_names.get, default="month",
                                    required=True, key="cal_view", label_visibility="collapsed",
                                    persist_state="session")

    if view == "list":
        st.caption("Jeden wiersz na dzień i tor - rozwiń, aby zobaczyć każdy wybór (wydarzenie, godzina, sesja, "
                   "grupa) z liczbą wolnych miejsc.")
        for d in days:
            with st.expander(d.label(), key=f"day_{day_key(d)}"):
                choices_table(d, compact=False)

        st.subheader("Szczegóły wydarzenia")
        by_id = {e.id: e for e in events}
        # Opcje to identyfikatory terminów; gdy filtr usunie wybrany termin, wybór wraca do pierwszego.
        if st.session_state.get("list_event") not in by_id:
            st.session_state.pop("list_event", None)

        def event_option(eid: str) -> str:
            e = by_id[eid]
            when = date_range(e.date_start, e.date_end)
            return " · ".join(x for x in (when, e.start_time, e.track, e.name, e.organizer) if x)

        chosen = st.selectbox("Wybierz termin", list(by_id), key="list_event", format_func=event_option)
        with st.container(border=True):
            event_details(by_id[chosen])
    else:
        st.html(CALENDAR_CSS)
        with st.container(key="cal_body"):
            weeks = month_weeks(anchor) if view == "month" else [week_of(anchor)]
            header = st.columns(7, gap="xsmall")
            for i, name in enumerate(WEEKDAYS):
                header[i].markdown(f"**{name}**" if i < 5 else f":gray[**{name}**]", text_alignment="center")
            for week in weeks:
                cells = st.columns(7, gap="xsmall")
                for cell, day in zip(cells, week):
                    in_month = view == "week" or day.month == anchor.month
                    kind = ("today" if day == today else "other" if not in_month
                            else "weekend" if day.weekday() >= 5 else "work")  # kolor tła: ui_theme.py
                    with cell.container(border=True, height="stretch" if view == "month" else 360, gap="xxsmall",
                                        key=f"cell_{kind}_{day:%Y%m%d}"):
                        num = f"{day.day}" if day.day != 1 else f"{day.day} {MONTHS[day.month - 1][:3]}"
                        if day == today:
                            num = f":primary-background[**{num}**]"
                        elif not in_month:
                            num = f":gray[{num}]"
                        st.markdown(num)
                        for d in on_date.get(day, []):
                            card_key = f"cal_{day_key(d)}_{day:%Y%m%d}_track-{colors[d.track]}"
                            card = st.popover(chip_label(d, colors[d.track], day,
                                                         any(e.id in watched_ids for e in d.events)), type="tertiary",
                                              width="stretch", key=card_key, on_change="rerun")
                            if card.open:  # treść karty liczona tylko po rozwinięciu
                                with card:
                                    day_card(d, card_key)

            # podpowiedź, gdy w widocznym okresie nie ma nic
            first, last = weeks[0][0], weeks[-1][-1]
            if not any(overlaps(d, first, last) for d in days):
                nxt = next((d.day for d in days if d.day > last), None)
                prev = next((d.day for d in reversed(days) if d.day < first), None)
                with st.container(horizontal=True, vertical_alignment="center"):
                    st.caption("Brak terminów w tym okresie.")
                    if prev:
                        st.button(f"Poprzedni: {prev:%d.%m.%Y}", icon=":material/arrow_back:", on_click=go_to,
                                  args=(prev,), key="cal_go_prev")
                    if nxt:
                        st.button(f"Najbliższy: {nxt:%d.%m.%Y}", icon=":material/arrow_forward:", on_click=go_to,
                                  args=(nxt,), key="cal_go_next")
            visible = {d.track for d in days if overlaps(d, first, last)}
            if visible:
                st.caption("Kliknij termin w kalendarzu, aby go rozwinąć. Kolor oznacza tor: "
                           + " · ".join(f":{c}[●] {t}" for t, c in colors.items() if t in visible)
                           + (" · :violet[:material/visibility:] obserwowany" if watched_ids else ""))

        wanted = st.session_state.pop("cal_dialog", None)
        if wanted:
            match = next((d for d in days if day_key(d) == wanted), None)
            if match:
                day_dialog(match)

    st.caption(f"Pokazano terminy pasujące do filtrów spośród **{n_saved}** zapisanych w bazie. Każde "
               "wyszukiwanie dopisuje nowe terminy i aktualizuje już zapisane (bez duplikatów u tego samego "
               "organizatora)."
               + (f" Ukryte, bo nie ma ich już na stronie organizatora: **{n_hidden}** (filtr nad kalendarzem)."
                  if n_hidden else ""))
    st.download_button("⬇️ Pobierz JSON (kontrakt dla kolejnych agentów)",
                       data=ScoutReport(run_id="export", started_at=pd.Timestamp.now().to_pydatetime(),
                                        model="-", reference_date=date.today(), events=events).to_json_events(),
                       file_name="torowania.json", mime="application/json")

# Czat - pytanie w języku naturalnym obsłuży Agent 5 (Doradca). W kontenerze, bo przypięty do dołu okna sprawiał,
# że strona otwierała się przewinięta na koniec, bez filtrów i kalendarza na ekranie.
with st.container():
    st.chat_input("Zapytaj, np. „Co jest w czerwcu do 300 km od Warszawy do 600 zł?” (Doradca - kolejny etap)",
                  disabled=True)
