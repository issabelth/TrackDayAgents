"""Mapa wszystkich znanych torów; zielone - te, na których są terminy z wolnymi miejscami."""

from datetime import date

import streamlit as st

from trackday.config import get_settings
from trackday.ui_common import get_repo
from trackday.ui_events import filters_panel
from trackday.ui_map import points_deck
from trackday.views import has_free_seats

COLOR_FREE, COLOR_OTHER = [30, 158, 82], [140, 137, 158]  # RGB dla pydeck
MAP_HEIGHT = 600
MAX_DATES = 6  # tyle dat w dymku

repo = get_repo(str(get_settings().db_path))


def track_point(track, events: list, groups: set[str]) -> dict:
    """Punkt toru: zielony, gdy choć jeden nadchodzący termin ma wolne miejsca."""
    upcoming = [e for e in events if (e.date_end or e.date_start) >= date.today()]
    states = [has_free_seats(e, groups) for e in upcoming]
    days = list(dict.fromkeys(f"{e.date_start:%d.%m.%Y}" for e, s in zip(upcoming, states) if s))
    if days:
        status = "wolne miejsca: " + ", ".join(days[:MAX_DATES])
        if len(days) > MAX_DATES:
            status += f" i {len(days) - MAX_DATES} więcej"
    elif not upcoming:
        status = "brak nadchodzących terminów dla wybranych filtrów"
    else:
        status = "brak danych o wolnych miejscach" if None in states else "wszystkie terminy wyprzedane"
    return {"lat": track.lat, "lon": track.lon, "free": bool(days),
            "color": COLOR_FREE if days else COLOR_OTHER, "radius": 5000 if days else 3500,
            "name": track.name + (f" ({track.country})" if track.country else ""),
            "dist": f"nadchodzące terminy: {len(upcoming)}", "status": status}


st.title("Mapa torów")
st.caption("Wszystkie tory z zakładki **Tory**. Filtry są wspólne z zakładką **Terminy** i decydują, które terminy są "
           "brane pod uwagę. Najedź na kropkę, aby zobaczyć daty.")
events = filters_panel(repo).events
chosen, groups = st.session_state["f_tracks"], set(st.session_state["f_groups"])
tracks = repo.list_tracks()
pts = [track_point(t, [e for e in events if e.track == t.name], groups)
       for t in tracks if not chosen or t.name in chosen]
pts.sort(key=lambda p: p["free"])  # zielone na wierzchu
if pts:
    n_free = sum(p["free"] for p in pts)
    dot = '<span style="color:rgb({},{},{});font-size:1.3em">●</span>'
    st.html(f"{dot.format(*COLOR_FREE)} są terminy z wolnymi miejscami ({n_free}) &nbsp;&nbsp; "
            f"{dot.format(*COLOR_OTHER)} pozostałe tory ({len(pts) - n_free})")
    st.pydeck_chart(points_deck(pts, width_px=700, height_px=MAP_HEIGHT), height=MAP_HEIGHT,
                    alt=f"Mapa torów: {len(pts)}, w tym z wolnymi miejscami: {n_free}")
    st.caption("Za wolne miejsca uznajemy podaną liczbę większą od zera albo opis ze strony, np. „50% or more booked”. "
               "Gdy strona nic nie podaje, tor zostaje szary.")
else:
    st.info("Brak torów ze współrzędnymi dla wybranych filtrów.")
known = {t.name for t in tracks}
if missing := sorted({e.track for e in events} - known):
    st.info(f"Tych torów z zebranych terminów nie ma na mapie, bo nie ma ich na liście torów: **{', '.join(missing)}**. "
            "Dodaj je w zakładce **Tory**.", icon=":material/location_off:")
