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
           "współrzędne do mapy. **Kliknij nagłówek kolumny, aby posortować**; kliknij dwukrotnie komórkę, aby ją "
           "zmienić; zaznacz wiersz po lewej, aby go usunąć. Zmiany zapisuje przycisk „Zapisz tory”. Nowy tor "
           "dodasz pod tabelą. Po zapisaniu zebrane już terminy są dopasowywane ponownie.")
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
    num_rows="delete", hide_index=True,  # „dynamic” (dodawanie wierszy w tabeli) wyłącza sortowanie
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
NEW_TRACK_FIELDS = {COL_NAME: "new_track_name", COL_COUNTRY: "new_track_country", COL_LINK: "new_track_link",
                    COL_COORDS: "new_track_coords", COL_ALIASES: "new_track_aliases"}


def save_tracks_cb(edited: pd.DataFrame, saved: list, add: bool = False) -> None:
    """Zapisuje tabelę, a z ``add`` - także tor z formularza (razem, żeby nie przepadły niezapisane zmiany)."""
    rows = edited.to_dict("records")
    if add:
        new = {col: st.session_state[key] for col, key in NEW_TRACK_FIELDS.items()}
        if not new[COL_NAME].strip():
            st.session_state["tracks_errors"] = ["Nowy tor: wpisz nazwę."]
            return
        rows.append(new)
    new_tracks, t_errors = tracks_from_rows(
        rows, known_links={t.maps_url: (t.lat, t.lon) for t in saved if t.maps_url})
    if t_errors:
        st.session_state["tracks_errors"] = t_errors
        return
    repo.save_tracks(new_tracks)
    n = repo.relink_tracks(build_tracks(new_tracks))
    st.session_state["tracks_version"] = st.session_state.get("tracks_version", 0) + 1
    if add:
        for key in NEW_TRACK_FIELDS.values():
            st.session_state[key] = ""
    st.toast(f"Zapisano tory ({len(new_tracks)}); zaktualizowano terminy: {n}.")


st.button("Zapisz tory", type="primary", icon=":material/save:", on_click=save_tracks_cb,
          args=(edited_tracks, saved_tracks))
if t_errs := st.session_state.pop("tracks_errors", None):
    for err in t_errs:
        st.error(err)
    st.warning("Nie zapisano zmian - popraw błędy i spróbuj ponownie.")

with st.expander("Dodaj tor", icon=":material/add_location_alt:", key="new_track_box"):
    with st.form("new_track"):
        c1, c2 = st.columns([4, 1])
        c1.text_input("Nazwa toru", key=NEW_TRACK_FIELDS[COL_NAME], help="Nazwa wyświetlana w terminach i na mapie")
        c2.text_input("Kraj", key=NEW_TRACK_FIELDS[COL_COUNTRY], placeholder="np. PL")
        st.text_input("Link do toru z Map Google", key=NEW_TRACK_FIELDS[COL_LINK],
                      placeholder="https://maps.app.goo.gl/…",
                      help="Przycisk „Udostępnij” → „Kopiuj link” albo adres z paska przeglądarki. Współrzędne zostaną "
                           "odczytane z linku.")
        st.text_input("albo współrzędne", key=NEW_TRACK_FIELDS[COL_COORDS], placeholder="np. 52.4176, 16.8089",
                      help="Kliknij tor prawym przyciskiem w Mapach Google i skopiuj liczby.")
        st.text_input("Inne nazwy (po przecinku)", key=NEW_TRACK_FIELDS[COL_ALIASES],
                      help="Nazwy używane przez organizatorów, np. „Poznań, Tor Poznań, Przeźmierowo”")
        st.form_submit_button("Dodaj tor", key="new_track_save", icon=":material/add:", on_click=save_tracks_cb,
                              args=(edited_tracks, saved_tracks, True),
                              help="Zapisuje też zmiany zrobione w tabeli.")
