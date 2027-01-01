"""Tory: lista znanych torów ze współrzędnymi, wspólna dla wszystkich agentów."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from trackday.config import get_settings
from trackday.tools.normalize import (COL_ALIASES, COL_COORDS, COL_COUNTRY, COL_LINK, COL_NAME, GMAPS_COLUMN,
                                      TRACK_COLUMNS, alphabetical, build_tracks, google_maps_url, match_track,
                                      track_row, tracks_from_rows)
from trackday.ui_common import get_repo

COL_DELETE = "Usuń"
DEFAULT_COUNTRY = "PL"

repo = get_repo(str(get_settings().db_path))

st.title("Znane tory")
st.caption("Agent dopasowuje nazwę toru z ogłoszenia do tej listy (także po *innych nazwach*) i bierze stąd "
           "współrzędne do mapy. **Kliknij nagłówek kolumny, aby posortować**; kliknij dwukrotnie komórkę, aby ją "
           "zmienić, i zapisz przyciskiem „Zapisz tory”. Aby usunąć tory, zaznacz je w kolumnie „Usuń”. Nowy tor "
           "dodasz nad tabelą. Po zapisaniu zebrane już terminy są dopasowywane ponownie.")

NEW_TRACK_FIELDS = {COL_NAME: "new_track_name", COL_COUNTRY: "new_track_country", COL_LINK: "new_track_link",
                    COL_COORDS: "new_track_coords", COL_ALIASES: "new_track_aliases"}


def save_tracks_cb(edited: pd.DataFrame, saved: list, add: bool = False) -> None:
    """Zapisuje tabelę, a z ``add`` - także tor z formularza (razem, żeby nie przepadły niezapisane zmiany)."""
    rows = edited.to_dict("records")
    removed = [] if add else [t.name for t, r in zip(saved, rows) if r[COL_DELETE]]  # nazwy zapisane, nie z tabeli
    if removed:
        rows = [r for r in rows if not r[COL_DELETE]]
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
    new_tracks = sorted(new_tracks, key=lambda t: alphabetical(t.name))
    repo.save_tracks(new_tracks)
    st.session_state["tracks_undo"] = (removed, saved) if removed else None
    n = repo.relink_tracks(build_tracks(new_tracks))
    st.session_state["tracks_version"] = st.session_state.get("tracks_version", 0) + 1
    if add:
        for key in NEW_TRACK_FIELDS.values():
            st.session_state[key] = DEFAULT_COUNTRY if key == NEW_TRACK_FIELDS[COL_COUNTRY] else ""
    st.toast((f"Usunięto tory: {len(removed)}. " if removed else "")
             + f"Zapisano tory ({len(new_tracks)}); zaktualizowano terminy: {n}.")


def undo_delete_cb() -> None:
    """Przywraca usunięte tory; zmiany innych torów, zapisane razem z usunięciem, zostają."""
    removed, before = st.session_state.pop("tracks_undo")
    current = repo.list_tracks()
    names = {t.name for t in current}
    current = sorted([*current, *(t for t in before if t.name in removed and t.name not in names)],
                     key=lambda t: alphabetical(t.name))
    repo.save_tracks(current)
    repo.relink_tracks(build_tracks(current))
    st.session_state["tracks_version"] = st.session_state.get("tracks_version", 0) + 1
    st.toast(f"Przywrócono tory: {len(removed)}.")


saved_tracks = sorted(repo.list_tracks(), key=lambda t: alphabetical(t.name))
known = build_tracks(saved_tracks)
missing = sorted({e.track for e in repo.list_events() if match_track(e.track, known) is None})
if missing:
    st.info("Tory z zebranych terminów, których nie ma na liście (brak na mapie): "
            + ", ".join(f"**{m}** ([szukaj w Mapach Google ↗]({google_maps_url(query=m)}))" for m in missing)
            + ". Dodaj je poniżej.", icon=":material/location_off:")
above_table = st.container()  # formularz i przyciski: potrzebują danych z tabeli, ale mają być nad nią
tracks_df = pd.DataFrame(
    [track_row(t) for t in saved_tracks],
    columns=TRACK_COLUMNS + [GMAPS_COLUMN],
).astype(str)
tracks_df.insert(0, COL_DELETE, False)
edited_tracks = st.data_editor(
    tracks_df,
    key=f"tracks_editor_{st.session_state.get('tracks_version', 0)}",
    height="content",  # cała lista bez osobnego przewijania
    num_rows="fixed", hide_index=True,  # „dynamic” (dodawanie wierszy w tabeli) wyłącza sortowanie
    column_config={
        COL_DELETE: st.column_config.CheckboxColumn(width="small", pinned=True, help="Zaznacz tory do usunięcia"),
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

n_delete = int(edited_tracks[COL_DELETE].sum())
with above_table:
    st.session_state.setdefault(NEW_TRACK_FIELDS[COL_COUNTRY], DEFAULT_COUNTRY)
    with st.expander("Dodaj tor", icon=":material/add_location_alt:", key="new_track_box"):
        with st.form("new_track"):
            c1, c2 = st.columns([4, 1])
            c1.text_input("Nazwa toru", key=NEW_TRACK_FIELDS[COL_NAME], help="Nazwa wyświetlana w terminach i na mapie")
            c2.text_input("Kraj", key=NEW_TRACK_FIELDS[COL_COUNTRY], help="Kod kraju, np. PL, CZ")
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
    with st.container(horizontal=True):
        st.button("Zapisz tory", type="primary", icon=":material/save:", on_click=save_tracks_cb, key="tracks_save",
                  args=(edited_tracks, saved_tracks), disabled=n_delete > 0,
                  help="Nieaktywne, gdy zaznaczono tory do usunięcia - „Usuń zaznaczone” zapisuje też pozostałe zmiany."
                  if n_delete else None)
        st.button(f"Usuń zaznaczone ({n_delete})", icon=":material/delete:", on_click=save_tracks_cb, key="tracks_delete",
                  args=(edited_tracks, saved_tracks), disabled=not n_delete)
    if undo := st.session_state.get("tracks_undo"):
        with st.container(horizontal=True, vertical_alignment="center"):
            st.markdown(f"Usunięto: **{', '.join(undo[0])}**. Zebrane terminy z tych torów zostają w bazie.")
            st.button("Cofnij usunięcie", key="tracks_undo_btn", icon=":material/undo:", on_click=undo_delete_cb)
    if t_errs := st.session_state.pop("tracks_errors", None):
        for err in t_errs:
            st.error(err)
        st.warning("Nie zapisano zmian - popraw błędy i spróbuj ponownie.")
