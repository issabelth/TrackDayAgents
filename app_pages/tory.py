"""Tory: lista znanych torów ze współrzędnymi, wspólna dla wszystkich agentów."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from trackday.config import get_settings
from trackday.tools.normalize import (COL_ALIASES, COL_COORDS, COL_COUNTRY, COL_LINK, COL_NAME, GMAPS_COLUMN,
                                      TRACK_COLUMNS, build_tracks, google_maps_url, match_track, track_row,
                                      tracks_from_rows)
from trackday.ui_common import get_repo

repo = get_repo(str(get_settings().db_path))

st.title("Znane tory")
st.caption("Agent dopasowuje nazwę toru z ogłoszenia do tej listy (także po *innych nazwach*) i bierze stąd "
           "współrzędne do mapy. Dodaj wiersz (+ pod tabelą), wpisz nazwę i **wklej link do toru z Map Google** "
           "(przycisk „Udostępnij” → „Kopiuj link” albo adres z paska przeglądarki) - współrzędne zostaną "
           "odczytane z linku. Można też wpisać współrzędne ręcznie: kliknij tor prawym przyciskiem w Mapach "
           "Google i skopiuj liczby, np. `52.4176, 16.8089`. "
           "Po zapisaniu zebrane już terminy są dopasowywane ponownie.")
saved_tracks = repo.list_tracks()
known = build_tracks(saved_tracks)
missing = sorted({e.track for e in repo.list_events() if match_track(e.track, known) is None})
if missing:
    st.info("Tory z zebranych terminów, których nie ma na liście (brak na mapie): "
            + ", ".join(f"**{m}** ([szukaj w Mapach Google ↗]({google_maps_url(query=m)}))" for m in missing)
            + ". Dodaj je poniżej.", icon=":material/location_off:")
tracks_df = pd.DataFrame(
    [track_row(t) for t in saved_tracks],
    columns=TRACK_COLUMNS + [GMAPS_COLUMN],
).astype(str)
edited_tracks = st.data_editor(
    tracks_df,
    key=f"tracks_editor_{st.session_state.get('tracks_version', 0)}",
    num_rows="dynamic", hide_index=True,
    column_config={
        COL_NAME: st.column_config.TextColumn(required=True, help="Nazwa wyświetlana w terminach i na mapie"),
        COL_COUNTRY: st.column_config.TextColumn(width="small", help="Kod kraju, np. PL, CZ (opcjonalnie)"),
        COL_LINK: st.column_config.TextColumn(
            help="Link do toru w Mapach Google, np. https://maps.app.goo.gl/… - współrzędne zostaną odczytane "
                 "z linku przy zapisie (wtedy kolumnę współrzędnych można zostawić pustą)"),
        COL_COORDS: st.column_config.TextColumn(
            help="Szerokość i długość geograficzna, np. 52.4176, 16.8089 (format z Map Google). "
                 "Puste, jeśli podano link - wypełnią się po zapisaniu"),
        COL_ALIASES: st.column_config.TextColumn(
            width="large", help="Nazwy używane przez organizatorów, np. „Poznań, Tor Poznań, Przeźmierowo”"),
        GMAPS_COLUMN: st.column_config.LinkColumn(
            display_text="otwórz ↗", disabled=True,
            help="Otwiera tor w Mapach Google (nowe tory - po zapisaniu)"),
    },
    alt="Lista znanych torów z współrzędnymi",
)
def save_tracks_cb(edited: pd.DataFrame, saved: list) -> None:
    new_tracks, t_errors = tracks_from_rows(
        edited.to_dict("records"), known_links={t.maps_url: (t.lat, t.lon) for t in saved if t.maps_url})
    if t_errors:
        st.session_state["tracks_errors"] = t_errors
        return
    repo.save_tracks(new_tracks)
    n = repo.relink_tracks(build_tracks(new_tracks))
    st.session_state["tracks_version"] = st.session_state.get("tracks_version", 0) + 1
    st.toast(f"Zapisano tory ({len(new_tracks)}); zaktualizowano terminy: {n}.")

st.button("Zapisz tory", type="primary", icon=":material/save:", on_click=save_tracks_cb,
          args=(edited_tracks, saved_tracks))
if t_errs := st.session_state.pop("tracks_errors", None):
    for err in t_errs:
        st.error(err)
    st.warning("Nie zapisano zmian - popraw błędy i spróbuj ponownie.")
