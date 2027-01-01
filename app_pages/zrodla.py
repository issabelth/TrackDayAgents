"""Źródła: strony przeszukiwane przez Poszukiwacza oraz terminy dodawane ręcznie (zrzuty ekranu, opisy)."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from trackday.agents.event_scout import EventScoutAgent
from trackday.agents.event_scout import _parse_time as parse_time
from trackday.config import get_settings
from trackday.llm import create_llm, is_local, supports_vision
from trackday.models import ScoutReport
from trackday.sources import SourceError, is_facebook_url, make_source
from trackday.tools.images import MAX_IMAGES, ImageError, prepare_image
from trackday.tools.normalize import event_id
from trackday.ui_common import agent_settings, get_repo, model_options

settings = get_settings()
repo = get_repo(str(settings.db_path))
cfg = agent_settings("scout", settings)
model, api_key, ref_date = cfg.model, cfg.api_key, cfg.ref_date
models = model_options(settings.ollama_url)
model_ids = list(models)

st.title("Źródła")
st.subheader("Stała lista stron przeszukiwanych przez agenta")
st.caption("Agent przy każdym uruchomieniu przeszukuje wszystkie **aktywne** strony z tej listy. "
           "Dodaj wiersz (+ pod tabelą), wpisz adres strony z terminami i kliknij **Zapisz listę**. "
           "Wiersz usuwasz, zaznaczając go i naciskając Delete (ikona kosza).")
st.caption("**Podstrony:** jeśli strona to tylko lista wydarzeń, a szczegóły są po kliknięciu, wpisz w kolumnie "
           "*Wzorzec linków do podstron* fragment adresu podstron wydarzeń (np. `track-day`) albo wyrażenie "
           "regularne (np. `\\d{1,2}-\\d{1,2}-\\d{2}/?$` = adres kończący się datą). Agent wejdzie w każdą "
           "pasującą podstronę (max *Limit podstron*) i odczyta z niej szczegóły. Puste = analiza samej strony.")
saved = repo.list_sources()
sources_df = pd.DataFrame(
    [{"Aktywne": s.enabled, "Nazwa": s.name, "Organizator": s.organizer or "", "Adres strony": s.url,
      "Wzorzec linków do podstron": s.detail_link_pattern or "", "Limit podstron": s.max_detail_pages}
     for s in saved],
    columns=["Aktywne", "Nazwa", "Organizator", "Adres strony", "Wzorzec linków do podstron", "Limit podstron"],
).astype({"Aktywne": bool, "Nazwa": str, "Organizator": str, "Adres strony": str,
          "Wzorzec linków do podstron": str, "Limit podstron": "Int64"})
edited = st.data_editor(
    sources_df,
    key=f"sources_editor_{st.session_state.get('sources_version', 0)}",
    num_rows="dynamic",
    hide_index=True,
    column_config={
        "Aktywne": st.column_config.CheckboxColumn(default=True, width="small"),
        "Nazwa": st.column_config.TextColumn(help="Dowolna nazwa; puste = nazwa domeny"),
        "Organizator": st.column_config.TextColumn(help="Organizator torowań z tej strony (opcjonalnie)"),
        "Adres strony": st.column_config.TextColumn(required=True, help="https://... lub sample://plik.html",
                                                    width="large"),
        "Wzorzec linków do podstron": st.column_config.TextColumn(
            help="Opcjonalnie. Fragment adresu albo wyrażenie regularne - agent wejdzie w każdą podstronę, "
                 "której adres pasuje, i odczyta z niej szczegóły wydarzenia."),
        "Limit podstron": st.column_config.NumberColumn(
            min_value=1, max_value=100, step=1, default=20, width="small",
            help="Maksymalna liczba podstron odczytywanych z tej strony (każda to osobne zapytanie do modelu)."),
    },
    alt="Lista stron organizatorów przeszukiwanych przez agenta",
)
# Zapis w funkcji wywoływanej przy kliknięciu (on_click) - działa przed odświeżeniem strony, więc nie trzeba
# st.rerun() (ten przerywa skrypt wyjątkiem, na którym zatrzymuje się debugger VS).
def save_sources_cb(edited: pd.DataFrame, saved: list) -> None:
    old_by_url = {s.url: s for s in saved}
    new_sources, errors, seen = [], [], set()
    def cell(v) -> str:
        return "" if v is None or pd.isna(v) else str(v).strip()

    for i, row in enumerate(edited.to_dict("records"), start=1):
        url = cell(row.get("Adres strony"))
        if not url:
            continue
        if url in seen:
            errors.append(f"Wiersz {i}: adres {url} jest już na liście.")
            continue
        seen.add(url)
        try:
            prev = old_by_url.get(url)
            new_sources.append(make_source(
                url, name=cell(row.get("Nazwa")), organizer=cell(row.get("Organizator")),
                enabled=True if pd.isna(row.get("Aktywne")) else bool(row.get("Aktywne")),
                base_url=prev.base_url if prev else None,
                detail_link_pattern=cell(row.get("Wzorzec linków do podstron")),
                max_detail_pages=None if pd.isna(row.get("Limit podstron")) else int(row.get("Limit podstron"))))
        except SourceError as e:
            errors.append(f"Wiersz {i}: {e}")
    if errors:
        st.session_state["sources_errors"] = errors
    else:
        repo.save_sources(new_sources)
        st.session_state["sources_version"] = st.session_state.get("sources_version", 0) + 1
        st.toast(f"Zapisano listę źródeł ({len(new_sources)}).")

st.button("Zapisz listę", type="primary", icon=":material/save:", on_click=save_sources_cb, args=(edited, saved))
if errs := st.session_state.pop("sources_errors", None):
    for err in errs:
        st.error(err)
    st.warning("Nie zapisano zmian - popraw błędy i spróbuj ponownie.")

# ---------------------------------------------------------- terminy dodawane ręcznie
st.divider()
st.subheader("Dodaj terminy ręcznie")
st.caption("Dla organizatorów, którzy publikują terminy na Facebooku: kalendarz sezonu jako zdjęcie w poście "
           "albo wydarzenie przed konkretnym torowaniem. Facebook nie pozwala agentowi pobierać swoich stron, "
           "więc wgraj **zrzut ekranu** albo wklej **opis wydarzenia** - agent odczyta terminy, a Ty je "
           "przejrzysz i zatwierdzisz przed zapisem. Działa też dla zwykłych stron.")
http_sources = sorted([x for x in saved if x.url.startswith(("http://", "https://"))],
                      key=lambda x: (not is_facebook_url(x.url), x.name.lower()))
track_names = [t.name for t in repo.list_tracks()]
AUTO_TRACK = "— odczytaj z treści —"
vision = {m: supports_vision(m, settings.ollama_url) for m in model_ids}
default_vision = model if vision.get(model) else next(
    (m for m in model_ids if vision[m] and is_local(m) and "gemma4" in m),
    next((m for m in model_ids if vision[m] and is_local(m)), model_ids[0] if model_ids else None))

def save_manual(src_id: str, rep: ScoutReport, edited: pd.DataFrame) -> None:
    keep = []
    for ev, row in zip(rep.events, edited.to_dict("records")):
        if not row.get("Zapisz"):
            continue
        day = pd.Timestamp(row["Data"]).date() if pd.notna(row.get("Data")) else ev.date_start
        end = pd.Timestamp(row["Do dnia"]).date() if pd.notna(row.get("Do dnia")) else None
        hour = parse_time(str(row.get("Godzina") or "")) or None
        layout = (str(row.get("Odmiana") or "").strip()[:60]) or None
        name = str(row.get("Nazwa") or "").strip() or ev.name
        keep.append(ev.model_copy(update={
            "date_start": day, "date_end": end if end and end > day else None,
            "start_time": hour, "track_layout": layout, "name": name,
            "id": event_id(ev.organizer, ev.track, day, extra=f"manual {hour or ''} {layout or ''}".strip())}))
    res = repo.upsert_events(keep)
    st.session_state.pop(f"manual_result_{src_id}", None)
    st.session_state[f"manual_ver_{src_id}"] = st.session_state.get(f"manual_ver_{src_id}", 0) + 1
    st.toast(f"Zapisano terminy: {res.added} nowych, {res.updated} zaktualizowanych - widać je w zakładce "
             "Terminy.")

if not http_sources:
    st.info("Najpierw dodaj stronę organizatora do listy powyżej (np. adres jego wydarzeń na Facebooku).")
for src in http_sources:
    fb = is_facebook_url(src.url)
    ver = st.session_state.get(f"manual_ver_{src.id}", 0)
    with st.expander(f"{'📘' if fb else '🌐'} Dodaj terminy - **{src.name}**" + (" (Facebook)" if fb else ""),
                     key=f"manual_exp_{src.id}"):
        if fb:
            st.link_button("Otwórz wydarzenia na Facebooku", src.url, icon=":material/open_in_new:")
            st.caption("Kalendarz sezonu: zrób zrzut ekranu zdjęcia z posta (Win+Shift+S). Wydarzenie: zrzut "
                       "ekranu strony wydarzenia albo skopiowany opis (data, godzina, cena, grupy).")
        c1, c2 = st.columns(2)
        m_track = c1.selectbox("Tor, którego dotyczą terminy", [AUTO_TRACK] + track_names,
                               key=f"manual_track_{src.id}",
                               help="Wybrany tor zostanie przypisany wszystkim odczytanym terminom. Brakuje "
                                    "toru? Dodaj go w zakładce Tory.")
        m_model = c2.selectbox(
            "Model", model_ids, key=f"manual_model_{src.id}",
            index=model_ids.index(default_vision) if default_vision in model_ids else 0,
            format_func=lambda m: ("📷 " if vision.get(m) else "") + models.get(m, m),
            help="📷 = model czyta obrazy (potrzebne do zrzutów ekranu). Lokalnie: gemma4 / gemma3.")
        files = st.file_uploader("Zrzuty ekranu (PNG / JPG)", type=["png", "jpg", "jpeg", "webp"],
                                 accept_multiple_files=True, key=f"manual_files_{src.id}_{ver}")
        m_text = st.text_area("…i/lub wklej opis wydarzenia / treść posta", key=f"manual_text_{src.id}_{ver}",
                              height=100)
        if st.button("Odczytaj terminy", key=f"manual_read_{src.id}", icon=":material/document_scanner:",
                     type="primary"):
            images, img_errors = [], []
            for f in (files or [])[:MAX_IMAGES]:
                try:
                    images.append(prepare_image(f.getvalue(), f.name))
                except ImageError as err:
                    img_errors.append(str(err))
            if files and len(files) > MAX_IMAGES:
                img_errors.append(f"Naraz można odczytać {MAX_IMAGES} zrzutów - pozostałe pominięto.")
            for err in img_errors:
                st.error(err)
            if images and not vision.get(m_model):
                st.error("Wybrany model nie czyta obrazów - wybierz model oznaczony 📷.")
            elif not images and not (m_text or "").strip():
                st.warning("Dodaj zrzut ekranu albo wklej opis wydarzenia.")
            elif not is_local(m_model) and not api_key:
                st.error("Model Claude wymaga klucza API - wybierz model lokalny albo podaj klucz.")
            else:
                with st.spinner("Agent odczytuje terminy… (model lokalny: ok. 1 min na zrzut ekranu)"):
                    agent = EventScoutAgent(create_llm(m_model, settings, api_key), settings=settings,
                                            repository=repo)
                    st.session_state[f"manual_result_{src.id}"] = agent.import_manual(
                        src, images=images, text=m_text, reference_date=ref_date,
                        track=None if m_track == AUTO_TRACK else m_track)

        rep = st.session_state.get(f"manual_result_{src.id}")
        if rep is not None:
            sr = rep.sources[0]
            if not sr.ok:
                st.error(sr.error or "Nie udało się odczytać terminów.")
            for w in sr.warnings:
                st.caption(f"⚠️ {w}")
            if sr.suspicious_content:
                st.warning("Treść zawiera podejrzane instrukcje (możliwy prompt injection) - sprawdź terminy "
                           "szczególnie uważnie.")
            if rep.events:
                st.markdown(f"Odczytane terminy: **{len(rep.events)}** - popraw daty lub godziny, jeśli trzeba, "
                            "odznacz błędne i zapisz.")
                preview = pd.DataFrame([{
                    "Zapisz": True, "Data": e.date_start, "Do dnia": e.date_end, "Godzina": e.start_time or "",
                    "Odmiana": e.track_layout or "", "Nazwa": e.name, "Tor": e.track,
                    "Uwagi": "; ".join(i for i in e.issues if i != "dodane ręcznie przez użytkownika"),
                } for e in rep.events])
                edited_manual = st.data_editor(
                    preview, key=f"manual_editor_{src.id}_{rep.run_id}", hide_index=True, width="stretch",
                    num_rows="fixed", disabled=["Tor", "Uwagi"],
                    column_config={
                        "Zapisz": st.column_config.CheckboxColumn(width="small"),
                        "Data": st.column_config.DateColumn(format="DD.MM.YYYY", required=True),
                        "Do dnia": st.column_config.DateColumn(
                            format="DD.MM.YYYY", help="Ostatni dzień wydarzenia kilkudniowego (puste = "
                                                      "jednodniowe)"),
                        "Godzina": st.column_config.TextColumn(width="small", help="np. 13:30 (opcjonalnie)"),
                        "Odmiana": st.column_config.TextColumn(width="small", help="np. REVERS"),
                    },
                )
                st.button("Zapisz zaznaczone terminy", key=f"manual_save_{src.id}", type="primary",
                          icon=":material/save:", on_click=save_manual, args=(src.id, rep, edited_manual))
            elif sr.ok:
                st.info("Model nie znalazł żadnych terminów w tych materiałach.")
