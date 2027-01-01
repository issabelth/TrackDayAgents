"""Elementy interfejsu Strażnika Miejsc: tabela dostępności, wykres historii i teksty powiadomień."""

from __future__ import annotations

from datetime import date, timedelta

import altair as alt
import pandas as pd
import streamlit as st

from trackday.agents.seats import seats_text, trend_text
from trackday.models import SEAT_LABELS, SeatAlert, SeatStatus, TrackDayEvent, WatchItem
from trackday.sources import is_facebook_url
from trackday.storage.db import EventRepository
from trackday.tools.dates import date_range
from trackday.tools.seats import DEFAULT_THRESHOLD, choice_label

STATE_ICONS = {"wolne": "🟢", "malo": "🟠", "wyprzedane": "🔴", "brak_danych": "⚪"}


def alert_text(a: SeatAlert, repo: EventRepository) -> str:
    e = repo.get_event(a.event_id)
    where = f"{date_range(e.date_start, e.date_end)} {e.track} ({e.organizer})" if e else "termin usunięty z bazy"
    if a.kind == "opis":
        return f"**{where}**" + (f", {a.choice}" if a.choice else "") + f" - nowy opis na stronie: „{a.note}”"
    what = {"malo": f"zostało tylko: {seats_text(a.seats_left)} (próg: mniej niż {a.threshold})",
            "wyprzedane": "wyprzedane",
            "zwolnione": f"zwolniło się miejsce: {seats_text(a.seats_left)}"}[a.kind]
    return f"**{where}**" + (f", {a.choice}" if a.choice else "") + f" - {what}"


def seat_rows(items: list[SeatStatus]) -> pd.DataFrame:
    return pd.DataFrame([{
        "Stan": f"{STATE_ICONS[i.state]} {SEAT_LABELS[i.state]}", "Wolne miejsca": i.seats_left, "Data": date_range(i.date_start, i.date_end),
        "Godzina": i.start_time, "Tor": i.track, "Sesja / grupa": i.choice or "cały termin", "Organizator": i.organizer,
        "Opis ze strony": None if i.seats_left is not None else i.note,
        "Cena": f"{i.price:g} {i.currency or ''}".strip() if i.price is not None else None,
        "Zmiana": trend_text(i) or "za mało odczytów",
        "Odczyt": ("ze strony " if i.source == "strona" else "z bazy ")
        + (f"{i.checked_at:%d.%m.%Y %H:%M}" if i.checked_at else ""),
        "Link": i.url} for i in items]).dropna(axis=1, how="all")


MAX_CHART_LINES = 7  # tyle kolorów ma paleta; przy większej liczbie legenda zajęłaby cały wykres


def history_chart(items: list[SeatStatus], repo: EventRepository) -> None:
    """Liczba miejsc w czasie - tylko wybory, których odczyty obejmują co najmniej godzinę."""
    series = []
    for i in items:
        history = [(t, n) for t, n in repo.choice_history(i.event_id, i.choice) if n is not None]
        if len(history) < 2 or history[-1][0] - history[0][0] < timedelta(hours=1):
            continue
        name = f"{i.date_start:%d.%m} {i.start_time or ''} {i.track} {i.choice}".replace("  ", " ").strip()
        numbers = [n for _, n in history]
        series.append((max(numbers) - min(numbers),
                       [{"Odczyt": t, "Wolne miejsca": n, "Termin": name} for t, n in history]))
    shown = sorted(series, key=lambda s: -s[0])[:MAX_CHART_LINES]  # przy równych zmianach - najbliższe terminy
    points = [p for _, rows in shown for p in rows]
    if points:
        st.markdown("**Liczba wolnych miejsc w czasie**")
        if len(series) > len(shown):
            st.caption(f"Pokazano {len(shown)} z {len(series)} terminów - te, w których liczba miejsc zmieniła się najbardziej.")
        chart = alt.Chart(pd.DataFrame(points)).mark_line(point=True).encode(
            x=alt.X("Odczyt:T", axis=alt.Axis(format="%d.%m %H:%M", labelOverlap=True, tickCount=6)),
            y=alt.Y("Wolne miejsca:Q", axis=alt.Axis(tickMinStep=1, format="d")),
            color=alt.Color("Termin:N", legend=alt.Legend(orient="bottom", columns=1, labelLimit=0, title=None)),
            tooltip=["Termin", alt.Tooltip("Odczyt:T", format="%d.%m.%Y %H:%M"), "Wolne miejsca"])
        st.altair_chart(chart.properties(height=280 + 30 * len(shown)), alt="Zmiana liczby wolnych miejsc w kolejnych odczytach")
    else:
        st.caption("Wykres zmian pojawi się, gdy odczyty obejmą co najmniej godzinę.")


WHOLE = "Cały termin"


def _save_watch(event_id: str, repo: EventRepository, key: str) -> None:
    """Zapisuje wybór z formularza: dodaje nowe, zmienia próg, usuwa odznaczone."""
    e = repo.get_event(event_id)
    if e is None:
        return
    chosen = st.session_state.get(f"{key}_what", [WHOLE])
    threshold = int(st.session_state[f"{key}_limit"])
    now = {"": (e.seats_left, e.availability_note)} | {
        choice_label(v): (v.seats_left, v.availability_note) for v in e.variants}
    old = {w.choice: w for w in repo.list_watched() if w.event_id == event_id}
    wanted = {"" if c == WHOLE else c for c in chosen}
    for choice in old.keys() - wanted:
        repo.unwatch(event_id, choice)
    for choice in wanted:
        if choice not in old or old[choice].threshold != threshold:
            seats, note = now.get(choice, (None, None))
            repo.watch(WatchItem(event_id=event_id, choice=choice, threshold=threshold, last_seats=seats, last_note=note))
    st.session_state[f"{key}_msg"] = "Zapisano obserwowanie."


def _stop_watch(event_id: str, repo: EventRepository, key: str) -> None:
    unwatch_many([event_id], repo)
    st.session_state[f"{key}_msg"] = "Termin nie jest już obserwowany."


def watch_form(e: TrackDayEvent, repo: EventRepository, key: str) -> None:
    """Co obserwować (cały termin albo wybrane sesje i grupy) i od ilu miejsc powiadamiać."""
    # komunikat tutaj, a nie w on_click: w oknie dialogowym Streamlit nie wspiera elementów z funkcji przycisku
    if msg := st.session_state.pop(f"{key}_msg", None):
        st.toast(msg, icon=":material/visibility:")
    watched = {w.choice: w for w in repo.list_watched() if w.event_id == e.id}
    labels = list(dict.fromkeys(choice_label(v) for v in e.variants))
    chosen = [WHOLE]
    if labels:
        old = [WHOLE if not c else c for c in watched if not c or c in labels]
        chosen = st.multiselect("Co obserwować?", [WHOLE, *labels], default=old or [WHOLE], key=f"{key}_what",
                                placeholder="Wybierz termin lub grupy",
                                help="„Cały termin” to suma miejsc we wszystkich grupach.")
    st.number_input("Powiadom, gdy miejsc jest mniej niż", 1, 100, key=f"{key}_limit",
                    value=next(iter(watched.values())).threshold if watched else DEFAULT_THRESHOLD)
    if is_facebook_url(e.url):
        st.caption("Tej strony (Facebook) agent nie może sprawdzać sam - liczba miejsc zmieni się tylko po ręcznym "
                   "dodaniu terminu.")
    elif e.seats_left is None and not any(v.seats_left is not None for v in e.variants):
        st.caption("Organizator nie podaje teraz liczby miejsc. Powiadomienie pojawi się, gdy termin się wyprzeda, "
                   "zmieni się opis na stronie albo pojawi się mała liczba miejsc.")
    with st.container(horizontal=True):
        st.button("Zapisz zmiany" if watched else "Obserwuj", key=f"{key}_save", type="primary",
                  icon=":material/visibility:", disabled=not chosen, on_click=_save_watch, args=(e.id, repo, key))
        if watched:
            st.button("Przestań obserwować", key=f"{key}_stop", icon=":material/visibility_off:",
                      on_click=_stop_watch, args=(e.id, repo, key))


def watch_button(e: TrackDayEvent, repo: EventRepository) -> None:
    """Przycisk „Obserwuj” w szczegółach terminu. Stan z bazy, bo w oknie ``e`` zostaje ze starymi danymi."""
    saved = repo.get_event(e.id)
    if saved is None or (saved.date_end or saved.date_start) < date.today():
        return
    watched = any(w.event_id == e.id for w in repo.list_watched())
    with st.popover("Obserwujesz" if watched else "Obserwuj",
                    icon=":material/visibility:" if watched else ":material/add_alert:", key=f"watch_{e.id}",
                    help="Powiadomienia o wolnych miejscach w tym terminie - strona „Obserwowane / Powiadomienia”."):
        watch_form(saved, repo, f"watch_{e.id}")


def watch_many(event_ids: list[str], threshold: int, repo: EventRepository) -> int:
    """Obserwuje całe terminy; już obserwowane (także tylko grupy) zostają bez zmian. Zwraca liczbę dodanych."""
    old = {w.event_id for w in repo.list_watched()}
    added = 0
    for event_id in event_ids:
        e = repo.get_event(event_id)
        if e is not None and event_id not in old:
            repo.watch(WatchItem(event_id=event_id, threshold=threshold, last_seats=e.seats_left,
                                 last_note=e.availability_note))
            added += 1
    return added


def unwatch_many(event_ids: list[str], repo: EventRepository) -> None:
    for w in repo.list_watched():
        if w.event_id in event_ids:
            repo.unwatch(w.event_id, w.choice)


def bulk_watch(events: list[TrackDayEvent], repo: EventRepository, key: str) -> None:
    """Obserwowanie wielu terminów naraz: wszystkich z listy albo zaznaczonych w tabeli."""
    if msg := st.session_state.pop(f"{key}_msg", None):
        st.toast(msg, icon=":material/visibility:")
    events = [e for e in events if (e.date_end or e.date_start) >= date.today()]
    if not events:
        st.caption("Brak nadchodzących terminów do obserwowania.")
        return
    watched = {w.event_id for w in repo.list_watched()}
    ids = [e.id for e in events]
    # Zaznaczenie to numery wierszy, więc po zmianie listy albo zapisie tabela zaczyna od nowa (inny klucz) -
    # inaczej zaznaczone byłyby inne terminy niż te, które wskazał użytkownik.
    table_key = f"{key}_rows_{st.session_state.get(f'{key}_round', 0)}_{abs(hash(tuple(ids)))}"
    picked = st.dataframe(pd.DataFrame([{
        "Obserwowany": "👁 tak" if e.id in watched else "", "Data": e.date_start, "Do": e.date_end or e.date_start,
        "Godzina": e.start_time, "Tor": e.track, "Wydarzenie": e.name, "Organizator": e.organizer,
        "Wolne miejsca": str(e.seats_left) if e.seats_left is not None else e.availability_note or "?",
        "Cena": f"{e.price:g} {e.currency or ''}".strip() if e.price is not None else None} for e in events]
    ).dropna(axis=1, how="all"), hide_index=True, on_select="rerun", selection_mode="multi-row", key=table_key,
        height=min(38 + 35 * len(events), 360), alt="Terminy do zaznaczenia",
        column_config={c: st.column_config.DateColumn(c, format="DD.MM.YYYY") for c in ("Data", "Do")})
    chosen = [ids[r] for r in picked.selection.rows if r < len(ids)]
    target = chosen or ids
    new, old = [i for i in target if i not in watched], [i for i in target if i in watched]

    def save() -> None:
        n = watch_many(new, int(st.session_state[f"{key}_limit"]), repo)
        st.session_state[f"{key}_msg"] = f"Dodano do obserwowanych: {n}."
        st.session_state[f"{key}_round"] = st.session_state.get(f"{key}_round", 0) + 1

    def stop() -> None:
        unwatch_many(old, repo)
        st.session_state[f"{key}_msg"] = f"Usunięto z obserwowanych: {len(old)}."
        st.session_state[f"{key}_round"] = st.session_state.get(f"{key}_round", 0) + 1

    with st.container(horizontal=True, vertical_alignment="bottom"):
        st.number_input("Powiadom, gdy miejsc jest mniej niż", 1, 100, DEFAULT_THRESHOLD, key=f"{key}_limit", width=270)
        st.button(f"Obserwuj {'zaznaczone' if chosen else 'wszystkie'} ({len(new)})", key=f"{key}_save",
                  type="primary", icon=":material/visibility:", disabled=not new, on_click=save)
        if chosen and old:  # usuwanie tylko po zaznaczeniu, żeby jednym kliknięciem nie skasować całej listy
            st.button(f"Przestań obserwować zaznaczone ({len(old)})", key=f"{key}_stop",
                      icon=":material/visibility_off:", on_click=stop)
    note = ("Pole w nagłówku tabeli zaznacza wszystkie wiersze; kliknięcie nazwy kolumny sortuje. Obserwowany jest cały "
            "termin - pojedyncze grupy wybierzesz w jego szczegółach. Już obserwowane terminy zachowują swoje ustawienia.")
    if n_fb := sum(is_facebook_url(e.url) for e in events):
        note += f" Strony na Facebooku (terminy: {n_fb}) agent nie może sprawdzać sam."
    st.caption(note)
