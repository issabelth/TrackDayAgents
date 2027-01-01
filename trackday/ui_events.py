"""Filtry terminów - wspólne dla zakładek Terminy i Mapa."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

import streamlit as st

from trackday.models import TrackDayEvent
from trackday.storage.db import EventRepository
from trackday.views import WEEKDAYS, DayGroup, all_groups, group_by_day

MAX_PRICE = 2000


@dataclass
class FilteredEvents:
    events: list[TrackDayEvent]
    days: list[DayGroup]
    n_hidden: int  # ukryte, bo nie ma ich już na stronie organizatora


def filter_defaults() -> dict:
    today = date.today()
    return {"f_range": (today, today + timedelta(days=365)), "f_weekdays": [], "f_price": (0, MAX_PRICE),
            "f_tracks": [], "f_orgs": [], "f_groups": [], "f_avail": False, "f_hide": True, "f_reported": False}


def reset_filters() -> None:
    """Przywraca wartości domyślne (ustawione jawnie, żeby odświeżyły się też widżety)."""
    st.session_state.update(filter_defaults())


def filters_panel(repo: EventRepository) -> FilteredEvents:
    """Panel filtrów nad kalendarzem / mapą; zwraca terminy, które do nich pasują."""
    defaults = filter_defaults()
    for k, v in defaults.items():
        st.session_state.setdefault(k, v)
    options = {"f_tracks": repo.distinct("track"), "f_orgs": repo.distinct("organizer"),
               "f_groups": all_groups(repo.list_events())}
    for k, opts in options.items():  # wybór, którego nie ma już w bazie (np. po jej wyczyszczeniu)
        st.session_state[k] = [x for x in st.session_state[k] if x in opts]

    with st.container(border=True, key="filters", gap="small"):
        c1, c2, c3 = st.columns([3, 4, 3])
        d_range = c1.date_input("Zakres dat", key="f_range", format="DD.MM.YYYY", persist_state="session")
        weekdays = c2.pills("Dni tygodnia", list(range(7)), selection_mode="multi", key="f_weekdays",
                            format_func=lambda d: WEEKDAYS[d], persist_state="session",
                            help="Np. tylko sobota i niedziela. Nic nie zaznaczone = wszystkie dni.")
        min_price, max_price = c3.slider("Koszt [zł]", 0, MAX_PRICE, step=50, key="f_price", persist_state="session",
                                         help="Terminy bez podanej ceny są pokazywane zawsze.")
        c4, c5, c6 = st.columns([3, 4, 3])
        tracks = c4.multiselect("Tory", options["f_tracks"], key="f_tracks", placeholder="wszystkie",
                                persist_state="session")
        orgs = c5.multiselect("Organizatorzy", options["f_orgs"], key="f_orgs", placeholder="wszyscy",
                              persist_state="session")
        groups = c6.multiselect("Grupy / poziom", options["f_groups"], key="f_groups", placeholder="wszystkie",
                                persist_state="session",
                                help="Pokazuje tylko wybory (sesja × grupa) z zaznaczonych grup.")
        with st.container(horizontal=True, vertical_alignment="center"):
            only_available = st.checkbox("Tylko z wolnymi miejscami", key="f_avail", persist_state="session")
            hide_missing = st.checkbox("Ukryj zdjęte ze strony organizatora", key="f_hide", persist_state="session",
                                       help="Terminy są zapisywane na stałe. Jeśli kolejne wyszukiwanie nie znajdzie "
                                            "terminu na stronie (odwołany, zdjęty), zostaje on w bazie z adnotacją. "
                                            "Odznacz, aby zobaczyć także takie terminy.")
            only_reported = st.checkbox("Tylko do weryfikacji", key="f_reported", persist_state="session",
                                        help="Terminy zgłoszone jako błędne przyciskiem „Zgłoś błędny termin” "
                                             "w szczegółach terminu.")
            st.space("stretch")
            changed = any(st.session_state[k] != v for k, v in defaults.items())
            st.button("Wyczyść filtry", icon=":material/filter_alt_off:", type="tertiary", on_click=reset_filters,
                      disabled=not changed, key="f_reset")

    d_from, d_to = d_range if isinstance(d_range, tuple) and len(d_range) == 2 else (None, None)
    events = repo.list_events(date_from=d_from, date_to=d_to, max_price_pln=None if max_price >= MAX_PRICE else max_price,
                              min_price_pln=min_price or None, weekdays=weekdays or None, tracks=tracks or None,
                              organizers=orgs or None, only_available=only_available, only_reported=only_reported)
    n_hidden = sum(1 for e in events if e.missing_since) if hide_missing else 0
    if hide_missing:
        events = [e for e in events if not e.missing_since]
    days = group_by_day(events, set(groups) or None, only_available)
    return FilteredEvents([e for d in days for e in d.events], days, n_hidden)  # terminy po filtrze grup
