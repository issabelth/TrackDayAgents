"""Do weryfikacji: terminy zgłoszone jako błędne - akceptacja, poprawa albo usunięcie.

Na razie bez ograniczeń dostępu (aplikacja nie ma kont użytkowników).
"""

from __future__ import annotations

from datetime import date, time

import streamlit as st

from trackday.agents.event_scout import FX_TO_PLN
from trackday.config import get_settings
from trackday.models import TrackDayEvent
from trackday.tools.dates import date_range
from trackday.tools.normalize import build_tracks, match_track
from trackday.ui_common import event_details, get_repo

repo = get_repo(str(get_settings().db_path))


def headline(e: TrackDayEvent) -> str:
    return f"{date_range(e.date_start, e.date_end)} · {e.track}"


def accept(e: TrackDayEvent) -> None:
    repo.set_reported(e.id, False)
    st.toast(f"Zaakceptowano: {headline(e)}.", icon=":material/check_circle:")


def delete(e: TrackDayEvent) -> None:
    repo.set_deleted(e.id, True)
    st.toast(f"Usunięto: {headline(e)}. Możesz go przywrócić na dole strony.", icon=":material/delete:")


def restore(e: TrackDayEvent) -> None:
    repo.set_deleted(e.id, False)
    st.toast(f"Przywrócono: {headline(e)}.", icon=":material/restore_from_trash:")


def save_correction(e: TrackDayEvent) -> None:
    def val(name: str):
        return st.session_state[f"fix_{name}_{e.id}"]

    def text(name: str) -> str | None:
        return (val(name) or "").strip() or None

    day, end, start = val("day"), val("end"), val("time")
    errors = []
    if not day:
        errors.append("Podaj datę.")
    elif end and end < day:
        errors.append("Ostatni dzień jest wcześniejszy niż pierwszy.")
    for name, label in (("name", "nazwę"), ("track", "tor"), ("organizer", "organizatora"), ("url", "link")):
        if not text(name):
            errors.append(f"Podaj {label}.")
    if text("url") and not text("url").startswith(("http://", "https://")):
        errors.append("Link musi zaczynać się od http:// lub https://.")
    if errors:
        st.session_state[f"fix_errors_{e.id}"] = errors
        return

    fields: dict = {"name": text("name"), "date_start": day, "date_end": end if end and end > day else None,
                    "start_time": start.strftime("%H:%M") if start else None, "track_layout": text("layout"),
                    "organizer": text("organizer"), "url": text("url")}
    if text("track") != e.track:
        known = match_track(text("track"), build_tracks(repo.list_tracks()))
        fields |= {"track": known.name if known else text("track"), "track_known": known is not None,
                   "lat": known.lat if known else None, "lon": known.lon if known else None}
    if not e.variants:
        price, currency = val("price"), val("currency")
        if (price, currency if price is not None else None) != (e.price, e.currency if e.price is not None else None):
            fields |= {"price": price, "currency": currency if price is not None else None,
                       "price_pln": round(price * FX_TO_PLN[currency], 2)
                       if price is not None and currency in FX_TO_PLN else None}
        fields["seats_left"] = val("seats")
        fields["groups"] = [g.strip() for g in (val("groups") or "").split(",") if g.strip()]
    try:
        new = repo.correct_event(e.id, fields)
    except ValueError as err:
        st.session_state[f"fix_errors_{e.id}"] = [f"Nie zapisano zmian: {err}"]
        return
    st.toast(f"Zapisano poprawki: {headline(new)}.", icon=":material/save:")


def start_time(e: TrackDayEvent) -> time | None:
    try:
        return time.fromisoformat(e.start_time) if e.start_time else None
    except ValueError:
        return None


def correction_form(e: TrackDayEvent) -> None:
    def key(name: str) -> str:
        return f"fix_{name}_{e.id}"

    tracks = list(dict.fromkeys([e.track] + [t.name for t in repo.list_tracks()]))
    currencies = list(dict.fromkeys([e.currency or "PLN", *FX_TO_PLN]))
    with st.form(f"fix_{e.id}"):
        st.text_input("Nazwa", e.name, key=key("name"))
        c1, c2, c3 = st.columns(3)
        c1.date_input("Pierwszy dzień", e.date_start, key=key("day"), format="DD.MM.YYYY", min_value=date(2020, 1, 1))
        c2.date_input("Ostatni dzień", e.date_end, key=key("end"), format="DD.MM.YYYY", min_value=date(2020, 1, 1),
                      help="Puste = wydarzenie jednodniowe.")
        c3.time_input("Godzina rozpoczęcia", start_time(e), key=key("time"), step=900)
        c4, c5, c6 = st.columns(3)
        c4.selectbox("Tor", tracks, key=key("track"), accept_new_options=True,
                     help="Wybierz z listy albo wpisz nazwę. Współrzędne mają tylko tory z zakładki „Tory”.")
        c5.text_input("Nitka / odmiana", e.track_layout or "", key=key("layout"), placeholder="np. REVERS")
        c6.text_input("Organizator", e.organizer, key=key("organizer"))
        if e.variants:
            st.caption("Ten termin ma kilka sesji lub grup z osobnymi cenami i miejscami, odczytanymi wprost ze "
                       "strony organizatora - tych wartości nie można tu zmienić.")
        else:
            c7, c8, c9, c10 = st.columns([2, 1, 2, 4])
            c7.number_input("Cena", min_value=0.0, value=e.price, step=10.0, format="%g", key=key("price"))
            c8.selectbox("Waluta", currencies, key=key("currency"))
            c9.number_input("Wolne miejsca", min_value=0, value=e.seats_left, step=1, key=key("seats"),
                            help="Następne wyszukiwanie wpisze tu aktualną liczbę ze strony.")
            c10.text_input("Grupy / poziom (po przecinku)", ", ".join(e.groups), key=key("groups"))
        st.text_input("Link do wydarzenia", e.url, key=key("url"))
        st.form_submit_button("Zapisz poprawki", type="primary", icon=":material/save:", key=f"fix_save_{e.id}",
                              on_click=save_correction, args=(e,),
                              help="Zapisuje zmiany i zdejmuje znacznik „do weryfikacji”.")
    for err in st.session_state.pop(f"fix_errors_{e.id}", []):
        st.error(err)


st.title("Terminy do weryfikacji")
st.caption("Terminy zgłoszone przyciskiem „Zgłoś błędny termin”. Porównaj termin ze stroną organizatora, a potem go "
           "zaakceptuj, popraw albo usuń. Kolejne wyszukiwania nie cofną tych decyzji.")

reported = repo.list_events(only_reported=True)
if not reported:
    st.info("Nie ma terminów do weryfikacji.", icon=":material/check_circle:")
else:
    st.markdown(f"Do sprawdzenia: **{len(reported)}**")
for e in reported:
    with st.container(border=True, key=f"verify_{e.id}"):
        st.markdown(f"#### {headline(e)}")
        st.caption(f"Zgłoszony {e.reported_at:%d.%m.%Y %H:%M}")
        event_details(e, report=False)
        with st.container(horizontal=True):
            st.button("Akceptuj", key=f"accept_{e.id}", type="primary", icon=":material/check:", on_click=accept,
                      args=(e,), help="Termin jest poprawny - zdejmuje znacznik „do weryfikacji”.")
            st.button("Usuń termin", key=f"delete_{e.id}", icon=":material/delete:", on_click=delete, args=(e,),
                      help="Termin znika z aplikacji i nie wróci przy kolejnym wyszukiwaniu. Można go przywrócić.")
        with st.expander("Popraw dane", icon=":material/edit:", key=f"fix_box_{e.id}",
                         expanded=f"fix_errors_{e.id}" in st.session_state):
            correction_form(e)

removed = repo.list_events(deleted=True)
if removed:
    with st.expander(f"Usunięte terminy ({len(removed)})", icon=":material/delete:", key="deleted_box"):
        for e in removed:
            with st.container(horizontal=True, vertical_alignment="center"):
                st.markdown(f"**{headline(e)}** · {e.name} · {e.organizer}", width="stretch")
                st.button("Przywróć", key=f"restore_{e.id}", icon=":material/restore_from_trash:",
                          on_click=restore, args=(e,))
