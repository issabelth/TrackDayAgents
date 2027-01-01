"""Elementy interfejsu Strażnika Miejsc: tabela dostępności, wykres historii i teksty powiadomień."""

from __future__ import annotations

from datetime import timedelta

import altair as alt
import pandas as pd
import streamlit as st

from trackday.agents.seats import seats_text, trend_text
from trackday.models import SEAT_LABELS, SeatAlert, SeatStatus
from trackday.storage.db import EventRepository
from trackday.tools.dates import date_range

STATE_ICONS = {"wolne": "🟢", "malo": "🟠", "wyprzedane": "🔴", "brak_danych": "⚪"}


def alert_text(a: SeatAlert, repo: EventRepository) -> str:
    e = repo.get_event(a.event_id)
    where = f"{date_range(e.date_start, e.date_end)} {e.track} ({e.organizer})" if e else "termin usunięty z bazy"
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


def history_chart(items: list[SeatStatus], repo: EventRepository) -> None:
    """Liczba miejsc w czasie - tylko wybory, których odczyty obejmują co najmniej godzinę."""
    points = []
    for i in items:
        history = [(t, n) for t, n in repo.choice_history(i.event_id, i.choice) if n is not None]
        if len(history) < 2 or history[-1][0] - history[0][0] < timedelta(hours=1):
            continue
        name = f"{i.date_start:%d.%m} {i.start_time or ''} {i.track} {i.choice}".replace("  ", " ").strip()
        points += [{"Odczyt": t, "Wolne miejsca": n, "Termin": name} for t, n in history]
    if points:
        st.markdown("**Liczba wolnych miejsc w czasie**")
        chart = alt.Chart(pd.DataFrame(points)).mark_line(point=True).encode(
            x=alt.X("Odczyt:T", axis=alt.Axis(format="%d.%m %H:%M", labelOverlap=True, tickCount=6)),
            y=alt.Y("Wolne miejsca:Q", axis=alt.Axis(tickMinStep=1, format="d")),
            color=alt.Color("Termin:N", legend=alt.Legend(orient="bottom", columns=1, labelLimit=0, title=None)),
            tooltip=["Termin", alt.Tooltip("Odczyt:T", format="%d.%m.%Y %H:%M"), "Wolne miejsca"])
        st.altair_chart(chart.properties(height=340), alt="Zmiana liczby wolnych miejsc w kolejnych odczytach")
    else:
        st.caption("Wykres zmian pojawi się, gdy odczyty obejmą co najmniej godzinę.")
