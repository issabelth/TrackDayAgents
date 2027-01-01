"""Obserwowane / Powiadomienia - lista terminów pilnowanych przez Agenta 4 (Strażnik Miejsc)."""

from datetime import date

import streamlit as st

from trackday.agents.seats import SeatGuardAgent
from trackday.config import get_settings
from trackday.models import SeatInput
from trackday.tools.dates import date_range
from trackday.ui_common import get_repo
from trackday.ui_seats import alert_text, bulk_watch, history_chart, seat_rows, watch_form

settings = get_settings()
repo = get_repo(str(settings.db_path))
REMOVE = ":material/visibility_off: Przestań"


def stop_watching() -> None:
    click, rows = st.session_state.get("watch_click"), st.session_state.get("watch_rows", [])
    if click is not None and 0 <= click.row < len(rows):
        repo.unwatch(*rows[click.row])


def stop_watching_many(rows: list[tuple[str, str]]) -> None:
    for event_id, choice in rows:
        repo.unwatch(event_id, choice)
    st.session_state["watch_removed"] = len(rows)


st.title("Obserwowane / Powiadomienia")
st.caption(":violet-badge[:material/event_seat: Agent 4 · Strażnik Miejsc] Pilnuje wybranych terminów i grup. "
           "Powiadomienie pojawia się, gdy miejsc jest mniej niż próg, gdy termin się wyprzeda, gdy miejsce się "
           "zwolni albo gdy zmieni się opis na stronie.")

watched = repo.list_watched()
if st.button("Sprawdź teraz", type="primary", icon=":material/refresh:", disabled=not watched,
             help="Agent odczytuje liczbę miejsc ze stron organizatorów. Model językowy nie jest potrzebny."):
    with st.spinner("Strażnik Miejsc sprawdza obserwowane terminy…"):
        st.session_state["watch_report"] = SeatGuardAgent(None, repo, settings).run(
            SeatInput(watched_only=True, comment=False))
    st.rerun()  # licznik powiadomień w menu

report = st.session_state.get("watch_report")
if report is not None:
    if report.message:
        st.info(report.message, icon=":material/help:")
    else:
        st.success(f"Sprawdzono o {report.finished_at:%H:%M}: {report.answer.summary} Nowe powiadomienia: "
                   f"{len(report.alerts)}.", icon=":material/check_circle:")
    for w in report.warnings:
        st.caption(w)

st.subheader("Powiadomienia")
alerts = repo.list_alerts()
if not alerts:
    st.caption("Brak powiadomień.")
for a in alerts[:20]:
    with st.container(border=a.read_at is None, horizontal=True, vertical_alignment="center"):
        st.markdown((":material/notifications_active: " if a.read_at is None else ":material/notifications: ")
                    + alert_text(a, repo) + f" :gray[{a.created_at:%d.%m.%Y %H:%M}]")
if any(a.read_at is None for a in alerts):
    st.button("Oznacz jako przeczytane", icon=":material/done_all:", on_click=repo.mark_alerts_read)

st.subheader("Obserwowane terminy")
if removed := st.session_state.pop("watch_removed", 0):
    st.toast(f"Usunięto z obserwowanych: {removed}.", icon=":material/visibility_off:")
upcoming = {e.id: e for e in repo.list_events(date_from=date.today(), hide_missing=True)}
with st.expander("Dodaj wiele terminów naraz", icon=":material/playlist_add:", key="watch_bulk"):
    c1, c2 = st.columns(2)
    tracks = c1.multiselect("Tory", sorted({e.track for e in upcoming.values()}), key="bulk_tracks",
                            placeholder="wszystkie")
    orgs = c2.multiselect("Organizatorzy", sorted({e.organizer for e in upcoming.values()}), key="bulk_orgs",
                          placeholder="wszyscy")
    bulk_watch([e for e in upcoming.values() if (not tracks or e.track in tracks)
                and (not orgs or e.organizer in orgs)], repo, "bulk_w")
with st.expander("Dodaj jeden termin lub grupę", icon=":material/add_alert:", key="watch_add"):
    picked = st.selectbox(
        "Termin", list(upcoming), index=None, key="watch_event", placeholder="Wpisz tor, datę lub organizatora",
        format_func=lambda i: " · ".join(x for x in (
            date_range(upcoming[i].date_start, upcoming[i].date_end), upcoming[i].start_time, upcoming[i].track,
            upcoming[i].name, upcoming[i].organizer) if x))
    if picked:
        watch_form(upcoming[picked], repo, f"add_{picked}")
if not watched:
    st.info("Nie obserwujesz jeszcze żadnego terminu. Wybierz „Obserwuj” w szczegółach terminu (Terminy), dodaj "
            "go powyżej albo zapytaj Strażnika.", icon=":material/visibility:")
    st.page_link("app_pages/straznik.py", label="Otwórz Strażnika Miejsc", icon=":material/event_seat:")
else:
    # same dane z bazy: bez stron, bez modelu i bez zapisywania powiadomień
    items = SeatGuardAgent(None, repo, settings).watched_status()
    limits = {(w.event_id, w.choice): w.threshold for w in watched}
    st.session_state["watch_rows"] = [(i.event_id, i.choice) for i in items]
    table = seat_rows(items)
    table.insert(1, "Próg", [f"mniej niż {limits[i.event_id, i.choice]}" for i in items])
    table["Usuń"] = REMOVE
    # Zaznaczenie to numery wierszy, więc klucz tabeli zależy od jej zawartości: po zmianie listy zaczyna się od nowa
    # i nie wskaże innych terminów niż wybrane.
    picked = st.dataframe(
        table, hide_index=True, on_select="rerun", selection_mode="multi-row",
        key=f"watch_table_{abs(hash(tuple(st.session_state['watch_rows'])))}",
        alt="Obserwowane terminy i liczba wolnych miejsc",
        column_config={"Link": st.column_config.LinkColumn(display_text="zapisy ↗"),
                       "Usuń": st.column_config.ButtonColumn("Usuń", type="tertiary", pinned=True,
                                                             on_click=stop_watching, key="watch_click")})
    chosen = [st.session_state["watch_rows"][r] for r in picked.selection.rows if r < len(items)]
    with st.container(horizontal=True, vertical_alignment="center"):
        st.button(f"Przestań obserwować zaznaczone ({len(chosen)})", key="watch_stop_many", disabled=not chosen,
                  icon=":material/visibility_off:", on_click=stop_watching_many, args=(chosen,))
        st.caption("Zaznacz wiersze po lewej; pole w nagłówku zaznacza wszystkie.")
    history_chart(items, repo)
st.caption("Sprawdzanie uruchamia użytkownik. Cykliczne sprawdzanie w tle i powiadomienia e-mail to kolejny etap.")
