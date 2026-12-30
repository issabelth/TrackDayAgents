"""Strona Agenta 2 - Nawigator (Location Agent).

Część aplikacji TrackDayAgents (uruchomienie: streamlit run app.py). Logika agenta: trackday/agents/navigator.py.
Agent działa niezależnie od pozostałych - ze wspólnej bazy bierze tylko listę torów i terminy zebrane wcześniej
przez Poszukiwacza Terminów.
"""

from __future__ import annotations

import math
from datetime import date

import pandas as pd
import pydeck as pdk
import streamlit as st

from trackday.agents.navigator import NavigatorAgent
from trackday.agents.prompts import NAV_ANSWER_SYSTEM, NAV_PARSE_SYSTEM
from trackday.config import get_settings
from trackday.llm import create_llm, is_local
from trackday.models import EventRoute, NavigationAnswer, NavigationQuery, NavigationReport, NavigatorInput
from trackday.tools.geo import ATTRIBUTION, departure_time, format_duration
from trackday.ui_common import default_model_index, event_details, get_repo, model_loading_notice, model_options, \
    model_ready

settings = get_settings()
repo = get_repo(str(settings.db_path))

NO_TRACK = "— wszystkie tory —"
ASK, FORM = ":material/chat: Pytanie", ":material/edit_note: Formularz"
COLOR_START, COLOR_IN, COLOR_OUT = [30, 136, 229], [46, 125, 50], [158, 158, 158]  # RGB dla pydeck


def route_map(r: NavigationReport) -> pdk.Deck:
    """Mapa startu i torów; po najechaniu na punkt - nazwa toru i dojazd z miejsca startu."""
    start = r.origin.name.split(",")[0] if r.origin else None
    pts = []
    if r.origin:
        pts.append({"lat": r.origin.lat, "lon": r.origin.lon, "color": COLOR_START, "radius": 6000,
                    "name": f"Start: {start}", "dist": r.origin.name, "status": "miejsce startu"})
    for x in r.routes:
        # wartości pól deck.gl wstawia jako tekst (bez HTML) - każda linia dymka to osobne pole
        status = ["w zasięgu" if x.in_range else "poza limitem"]
        if x.departure:
            status.append(f"wyjazd {x.departure:%d.%m %H:%M}")
        if x.events:
            status.append(f"terminów: {x.events}")
        pts.append({"lat": x.lat, "lon": x.lon, "color": COLOR_IN if x.in_range else COLOR_OUT, "radius": 4000,
                    "name": x.track + (f" ({x.country})" if x.country else ""),
                    "dist": f"{x.road_km:.0f} km drogą · {format_duration(x.duration_min)} jazdy"
                            + (" (szacunek)" if x.method != "osrm" else "") + (f" z: {start}" if start else ""),
                    "status": " · ".join(status)})
    return points_deck(pts)


def events_map(r: NavigationReport) -> tuple[pdk.Deck | None, list[str]]:
    """Mapa torów, na których są terminy (bez miejsca startu - bez dojazdu) i tory bez współrzędnych."""
    where = {t.name: t for t in repo.list_tracks()}
    pts, missing = [], []
    for track in dict.fromkeys(e.track for e in r.events):
        t = where.get(track)
        if t is None:
            missing.append(track)
            continue
        days = [e for e in r.events if e.track == track]
        pts.append({"lat": t.lat, "lon": t.lon, "color": COLOR_IN, "radius": 4000,
                    "name": track + (f" ({t.country})" if t.country else ""),
                    "dist": ", ".join(f"{e.date_start:%d.%m}" for e in days),
                    "status": f"terminów: {len(days)} · podaj miejsce startu, by policzyć dojazd"})
    return (points_deck(pts) if pts else None), missing


def fit_view(lats: list[float], lons: list[float], width_px: int = 600, height_px: int = 380) -> pdk.ViewState:
    """Środek i przybliżenie tak, by wszystkie punkty zmieściły się w mapie (z marginesem)."""
    lat_span = max(max(lats) - min(lats), 0.05)
    lon_span = max(max(lons) - min(lons), 0.05)
    mid_lat = (max(lats) + min(lats)) / 2
    # deck.gl (Web Mercator): 512 px na 360° długości przy zoom 0; szerokość geogr. rozciągnięta o 1/cos(lat)
    z_lon = math.log2(width_px * 360 / (512 * lon_span))
    z_lat = math.log2(height_px * 360 * math.cos(math.radians(mid_lat)) / (512 * lat_span))
    zoom = max(2.5, min(min(z_lon, z_lat) - 0.4, 9))
    return pdk.ViewState(latitude=mid_lat, longitude=(max(lons) + min(lons)) / 2, zoom=zoom)


def points_deck(pts: list[dict]) -> pdk.Deck:
    df = pd.DataFrame(pts)
    view = fit_view(df["lat"].tolist(), df["lon"].tolist())
    layer = pdk.Layer("ScatterplotLayer", df, id="tory", get_position=["lon", "lat"], get_fill_color="color",
                      get_radius="radius", radius_min_pixels=5, radius_max_pixels=14, stroked=True,
                      get_line_color=[255, 255, 255], line_width_min_pixels=1, pickable=True)
    # podkład jak w st.map: jasny lub ciemny zgodnie z motywem aplikacji
    style = "dark" if st.context.theme.type == "dark" else "light"
    return pdk.Deck(layers=[layer], initial_view_state=view, map_provider="carto", map_style=style,
                    tooltip={"html": "<b>{name}</b><br/>{dist}<br/>{status}",
                             "style": {"fontSize": "13px", "padding": "6px 8px"}})


DETAILS = ":material/info: Szczegóły"


def open_event() -> None:
    """Klik „Szczegóły” w tabeli terminów - zapamiętaj, który termin pokazać w oknie."""
    click = st.session_state.get("nav_ev_click")
    rows = st.session_state.get("nav_ev_ids", [])
    if click is not None and 0 <= click.row < len(rows):
        st.session_state["nav_ev_open"] = rows[click.row]


@st.dialog("Szczegóły terminu", width="large")
def event_dialog(ev: EventRoute, r: NavigationReport) -> None:
    when = f"{ev.date_start:%d.%m.%Y}" + (f" - {ev.date_end:%d.%m.%Y}" if ev.date_end else "")
    st.markdown(f"### {ev.track}")
    st.caption(f"{when} · {ev.organizer}")
    if r.origin is None or ev.road_km is None:
        st.info("Podaj miejsce startu, by zobaczyć odległość, czas jazdy i godzinę wyjazdu.",
                icon=":material/route:")
    else:
        with st.container(border=True):
            st.markdown(f"**Dojazd** z: {r.origin.name if r.origin else '-'}")
            m1, m2, m3 = st.columns(3)
            m1.metric("Km drogą", f"{ev.road_km:.0f} km")
            m2.metric("Czas jazdy", format_duration(ev.duration_min),
                      help="OSRM - samochód, bez korków i bez przyczepy." if ev.method == "osrm"
                      else "Szacunek z linii prostej - serwis tras nie odpowiedział.")
            dep = departure_time(ev.date_start, r.arrive_by, ev.duration_min) if r.arrive_by else None
            m3.metric(f"Wyjazd (na {r.arrive_by})" if dep else "Wyjazd", f"{dep:%d.%m %H:%M}" if dep else "-",
                      help="Czas jazdy + 15 min przerwy co 2 h + 30 min zapasu." if dep
                      else "Podaj godzinę przyjazdu w formularzu, by policzyć godzinę wyjazdu.")
            route = next((x for x in r.routes if x.track == ev.track), None)
            if r.origin and route:
                st.link_button("Trasa na mapie (OpenStreetMap)", icon=":material/map:",
                               url="https://www.openstreetmap.org/directions?engine=fossgis_osrm_car&route="
                                   f"{r.origin.lat:.5f},{r.origin.lon:.5f};{route.lat:.5f},{route.lon:.5f}")
    full = repo.get_event(ev.event_id)
    if full:
        with st.container(border=True):
            event_details(full)
    else:
        st.warning("Tego terminu nie ma już w bazie Poszukiwacza Terminów - uruchom wyszukiwanie ponownie.")

# ============================================================== SIDEBAR
with st.sidebar:
    st.header(":material/route: Nawigator", divider="blue")
    st.caption("Agent 2 · odległość i dojazd na tory")
    models = model_options(settings.ollama_url)
    model_ids = list(models)
    model = st.selectbox("Model językowy", model_ids, format_func=models.get, key="nav_model",
                         index=default_model_index(model_ids, settings),
                         help="Ten sam wybór modeli co u pozostałych agentów. Modele lokalne (Ollama) są "
                              "darmowe; Claude wymaga klucza API.")
    api_key = settings.api_key or st.text_input("ANTHROPIC_API_KEY (tylko dla modeli Claude)", type="password",
                                                key="nav_api_key", help="Klucz nie jest zapisywany.")
    ready = model_ready(model, settings)  # model lokalny spoza pamięci wczytuje się w tle
    ref_date = st.date_input("Data referencyjna („dziś”)", value=date.today(), key="nav_ref_date",
                             help="Względem niej agent rozumie „w czerwcu”, „w sobotę” i wybiera nadchodzące terminy.")
    st.caption(ATTRIBUTION)

# ============================================================== FORMULARZ
st.title("Dojazd na tor")
st.caption(":blue-badge[:material/route: Agent 2 · Nawigator] Jak daleko są tory, ile się jedzie, o której wyjechać, "
           "które torowania są w zasięgu dojazdu - albo po prostu jakie są torowania w danym okresie.")

tab_check, tab_about = st.tabs(["Sprawdź dojazd", "O agencie"])
tracks = [t.name for t in repo.list_tracks()]

with tab_check:
    if not ready:
        model_loading_notice(model, settings)
    mode = st.segmented_control(
        "Jak chcesz zapytać?", [ASK, FORM], default=ASK, required=True, key="nav_mode",
        help="Pytanie: agent sam odczyta miejsce startu, tor, limit, daty i godzinę. Formularz: wypełniasz pola, "
             "model tylko pisze odpowiedź. Bez miejsca startu agent pokaże same terminy torowań.")
    question, origin, track, arrive, max_km, max_h, d_from, d_to = "", "", NO_TRACK, None, None, None, None, None
    with st.form("navigation"):
        if mode == ASK:
            question = st.text_area(
                "Pytanie", key="nav_question", height=80,
                placeholder="np. Jakie torowania w czerwcu do 300 km od Warszawy?  ·  O której wyjechać z Łodzi, "
                            "żeby być na Torze Poznań na 8:00?  ·  Jakie torowania w czerwcu?",
                help="Agent sam odczyta miejsce startu, tor, limit odległości, daty i godzinę przyjazdu. "
                     "Bez miejsca startu poda listę terminów torowań z bazy.")
        else:
            c1, c2, c3 = st.columns([3, 2, 1])
            origin = c1.text_input("Miejsce startu", key="nav_origin",
                                   placeholder="miasto, adres albo „52.23, 21.01”",
                                   help="Zostaw puste, by zobaczyć same terminy torowań (bez dojazdu).")
            track = c2.selectbox("Tor", [NO_TRACK] + tracks, key="nav_track")
            arrive = c3.time_input("Przyjazd na", value=None, key="nav_arrive", step=900,
                                   help="Godzina, na którą chcesz być na torze - agent poda godzinę wyjazdu.")
            c4, c5, c6, c7 = st.columns(4)
            max_km = c4.number_input("Maks. km drogą", min_value=1, value=None, step=50, key="nav_max_km")
            max_h = c5.number_input("Maks. godzin jazdy", min_value=0.5, value=None, step=0.5, key="nav_max_h")
            d_from = c6.date_input("Terminy od", value=None, key="nav_from", format="DD.MM.YYYY")
            d_to = c7.date_input("Terminy do", value=None, key="nav_to", format="DD.MM.YYYY")
        submitted = st.form_submit_button("Sprawdź", type="primary", icon=":material/route:", disabled=not ready,
                                          help=None if ready else "Poczekaj, aż model się wczyta.")

    if submitted:
        data = NavigatorInput(question=question.strip(), reference_date=ref_date, origin=origin.strip() or None,
                              track=None if track == NO_TRACK else track, max_km=max_km, max_hours=max_h,
                              date_start=d_from, date_end=d_to,
                              arrive_by=arrive.strftime("%H:%M") if arrive else None)
        uses_llm = bool(data.question or data.origin)  # bez pytania i bez startu: same terminy, bez modelu
        if mode == ASK and not data.question:
            st.warning("Wpisz pytanie albo przełącz na formularz.", icon=":material/edit_note:")
        elif uses_llm and not api_key and not is_local(model):
            st.error("Model Claude wymaga klucza ANTHROPIC_API_KEY - wpisz go w panelu bocznym albo wybierz model "
                     "lokalny (Ollama).", icon=":material/key_off:")
        else:
            agent = NavigatorAgent(create_llm(model, settings, api_key=api_key), settings=settings, repository=repo)
            label = "Nawigator liczy dojazd…" + (" (model lokalny - ok. 20-60 s)" if is_local(model) and uses_llm
                                                  else "")
            with st.status(label, expanded=True) as status:
                report = agent.run(data)
                for step in report.steps:
                    st.write((":material/check: " if step.ok else ":material/warning: ")
                             + f"**{step.tool}** - {step.detail}")
                status.update(label="Gotowe" if report.answer else "Zakończono - zobacz komunikat",
                              state="complete" if report.answer else "error", expanded=False)
            st.session_state["nav_report"] = report

    r: NavigationReport | None = st.session_state.get("nav_report")
    if r is not None:
        st.divider()
        single = r.routes[0] if r.target_track and len(r.routes) == 1 else None
        if not r.in_scope:
            st.warning(r.message, title="Poza zakresem Nawigatora", icon=":material/block:")
        elif r.message and not r.routes:
            st.info(r.message, icon=":material/help:")
        else:
            # ---------------------------------------------------- nagłówek i odznaki
            limit = ", ".join(x for x in (f"do {r.max_km:.0f} km" if r.max_km else "",
                                          f"do {format_duration(r.max_hours * 60)}" if r.max_hours else "") if x)
            if r.origin is None:
                st.subheader(f"Torowania: {r.target_track}" if r.target_track else "Torowania")
                badges = [":gray-badge[:material/location_off: bez miejsca startu - bez dojazdu]"]
            else:
                st.subheader(f"{r.origin.name.split(',')[0]} → {single.track}" if single else f"Z: {r.origin.name}")
                if single:
                    st.caption(f"Start: {r.origin.name}")
                badges = [":green-badge[:material/route: trasy OSRM]" if all(x.method == "osrm" for x in r.routes)
                          else ":orange-badge[:material/straighten: część tras szacowana]"]
            if limit:
                badges.append(f":blue-badge[limit {limit}]")
            if r.date_start:
                badges.append(f":gray-badge[terminy {r.date_start:%d.%m.%Y}"
                              + (f" - {r.date_end:%d.%m.%Y}" if r.date_end and r.date_end != r.date_start else "")
                              + "]")
            used = f" :gray[model `{r.model}` · tokeny {r.input_tokens}/{r.output_tokens}]" if r.input_tokens else ""
            st.markdown(" ".join(badges) + used)
            if r.message:
                st.error(r.message, icon=":material/error:")

            # ---------------------------------------------------- liczby
            with st.container(horizontal=True):
                if r.origin is None:
                    st.metric("Terminy", len(r.events))
                    st.metric("Tory z terminami", len({e.track for e in r.events}))
                    if r.events:
                        st.metric("Najbliższy termin", f"{r.events[0].date_start:%d.%m.%Y}",
                                  help=f"{r.events[0].track} - {r.events[0].name}")
                elif single:
                    st.metric("Odległość drogą", f"{single.road_km:.0f} km",
                              help=f"W linii prostej {single.straight_km:.0f} km")
                    st.metric("Czas jazdy", format_duration(single.duration_min),
                              help="OSRM - samochód, bez korków i bez przyczepy." if single.method == "osrm"
                              else "Szacunek z linii prostej - serwis tras nie odpowiedział.")
                    if limit:
                        st.metric("Limit", "mieści się" if single.in_range else "poza limitem", help=f"limit {limit}")
                    if single.departure:
                        st.metric(f"Wyjazd (na {r.arrive_by})", f"{single.departure:%d.%m %H:%M}",
                                  help="Czas jazdy + 15 min przerwy co 2 h + 30 min zapasu.")
                    st.metric("Terminy na torze", len(r.events))
                else:
                    inside = [x for x in r.routes if x.in_range]
                    nearest = r.routes[0] if r.routes else None
                    st.metric("Tory w zasięgu", f"{len(inside)} z {len(r.routes)}")
                    if nearest:
                        st.metric("Najbliżej", nearest.track,
                                  help=f"{nearest.road_km:.0f} km, {format_duration(nearest.duration_min)}")
                        st.metric("Dojazd do najbliższego", format_duration(nearest.duration_min),
                                  help=f"{nearest.road_km:.0f} km drogą")
                    st.metric("Terminy w zasięgu", len(r.events))
                    if r.arrive_by and nearest and nearest.departure:
                        st.metric(f"Wyjazd ({nearest.track})", f"{nearest.departure:%H:%M}",
                                  help=f"By być na torze o {r.arrive_by} w dniu {nearest.departure:%d.%m} lub "
                                       "następnym: czas jazdy + 15 min przerwy co 2 h + 30 min zapasu.")

            a: NavigationAnswer | None = r.answer
            if a:
                with st.container(border=True):
                    st.markdown(f"**Odpowiedź Nawigatora:** {a.summary}")
                    if a.highlights and r.origin is not None:
                        st.markdown("\n".join(f"- {h}" for h in a.highlights))

            # ---------------------------------------------------- mapa (i tabela torów)
            if r.origin is None:
                deck, no_coords = events_map(r)
                if deck is not None:
                    st.pydeck_chart(deck, height=380, alt="Tory, na których są terminy torowań")
                    st.caption(":green[●] tor z terminami · najedź na punkt, by zobaczyć tor i daty"
                               + (f" · bez współrzędnych (brak na mapie): {', '.join(no_coords)} - dodaj je w "
                                  f"zakładce „Tory” Poszukiwacza" if no_coords else ""))
            elif single:
                route_osm = ("https://www.openstreetmap.org/directions?engine=fossgis_osrm_car&route="
                             f"{r.origin.lat:.5f},{r.origin.lon:.5f};{single.lat:.5f},{single.lon:.5f}")
                st.pydeck_chart(route_map(r), height=380, alt=f"Miejsce startu (niebieski) i {single.track}")
                st.caption(":blue[●] start · " + (":green[●]" if single.in_range else ":gray[●]")
                           + f" {single.track} · najedź na punkt, by zobaczyć dojazd")
                st.link_button("Trasa na mapie (OpenStreetMap)", url=route_osm, icon=":material/map:")
            else:
                col_map, col_table = st.columns([2, 3])
                with col_map:
                    st.pydeck_chart(route_map(r), height=430,
                                    alt="Miejsce startu (niebieski) i tory: w zasięgu na zielono, poza limitem na szaro")
                    st.caption(":blue[●] start · :green[●] w zasięgu · :gray[●] poza limitem · najedź na punkt, "
                               "by zobaczyć tor i dojazd")
                with col_table:
                    routes_df = pd.DataFrame([{
                        "Tor": x.track, "Kraj": x.country, "Km drogą": round(x.road_km),
                        "Czas jazdy": format_duration(x.duration_min), "Linia prosta (km)": round(x.straight_km),
                        "W zasięgu": x.in_range, "Wyjazd": f"{x.departure:%d.%m %H:%M}" if x.departure else None,
                        "Terminy": x.events, "Źródło": "OSRM" if x.method == "osrm" else "szacunek"}
                        for x in r.routes])
                    st.dataframe(routes_df, hide_index=True, width="stretch",
                                 column_config={"W zasięgu": st.column_config.CheckboxColumn()},
                                 alt="Tory posortowane według czasu dojazdu z odległością drogową")

            # ---------------------------------------------------- terminy
            if r.events:
                title = ("Terminy torowań" if r.origin is None
                         else f"Terminy na torze {single.track}" if single else "Terminy torowań w zasięgu")
                st.markdown(f"**{title} ({len(r.events)})** :gray[(z bazy Poszukiwacza Terminów - kliknij "
                            f"**Szczegóły**, by zobaczyć cenę, miejsca, zapisy i pogodę)]")
                full = {e.event_id: repo.get_event(e.event_id) for e in r.events}

                def price(eid: str) -> str | None:
                    f = full.get(eid)
                    return f"{f.price:g} {f.currency}" if f and f.price is not None else None

                def seats(eid: str) -> str | None:
                    f = full.get(eid)
                    if not f:
                        return None
                    return str(f.seats_left) if f.seats_left is not None else f.availability_note

                rows = []
                for e in r.events:
                    row = {"Data": e.date_start, "Tor": e.track, "Wydarzenie": e.name, "Organizator": e.organizer,
                           "Cena": price(e.event_id), "Wolne miejsca": seats(e.event_id)}
                    if r.origin is not None and e.road_km is not None:
                        row |= {"Km": round(e.road_km), "Czas jazdy": format_duration(e.duration_min)}
                    rows.append(row | {"Link": e.url, "Szczegóły": DETAILS})
                ev_df = pd.DataFrame(rows)
                if single:
                    ev_df = ev_df.drop(columns=["Tor", "Km", "Czas jazdy"], errors="ignore")
                st.session_state["nav_ev_ids"] = [e.event_id for e in r.events]
                st.dataframe(ev_df, hide_index=True, width="stretch",
                             column_config={
                                 "Data": st.column_config.DateColumn(format="DD.MM.YYYY"),
                                 "Link": st.column_config.LinkColumn(display_text="zapisy ↗"),
                                 "Szczegóły": st.column_config.ButtonColumn(
                                     "Szczegóły", type="tertiary", pinned=True, on_click=open_event,
                                     key="nav_ev_click", help="Cena, miejsca, dojazd i przejście do Meteorologa"),
                             },
                             alt="Terminy torowań z bazy Poszukiwacza Terminów")
                wanted = st.session_state.pop("nav_ev_open", None)
                match = next((e for e in r.events if e.event_id == wanted), None)
                if match:
                    event_dialog(match, r)

            if a and a.tips:
                st.markdown("**Wskazówki:**\n" + "\n".join(f"- {t}" for t in a.tips))
            notes = (a.warnings if a else []) + r.warnings
            if notes:
                with st.expander(f"Uwagi i ograniczenia ({len(notes)})", icon=":material/warning:"):
                    for n in (a.warnings if a else []):
                        st.markdown(f"- {n} :gray[(model)]")
                    for n in r.warnings:
                        st.markdown(f"- {n} :gray[(walidacja agenta)]")
            with st.expander("Ślad działania agenta (kroki i narzędzia)"):
                for step in r.steps:
                    st.write((":material/check: " if step.ok else ":material/warning: ")
                             + f"`{step.timestamp:%H:%M:%S}` **{step.tool}** - {step.detail}")
                if r.query:
                    st.caption("Interpretacja pytania przez model:")
                    st.json(r.query.model_dump(), expanded=False)
            st.download_button("Pobierz wynik (JSON - kontrakt dla Doradcy)", r.model_dump_json(indent=2),
                               file_name=f"dojazd_{r.run_id}.json", mime="application/json",
                               icon=":material/download:")

with tab_about:
    st.markdown("""
**Nazwa:** Nawigator (Location Agent) · **Rola:** odległość i dojazd z miejsca użytkownika na tory oraz wybór
torowań w zasięgu dojazdu.

**Dane wejściowe:** pytanie w języku naturalnym albo formularz: miejsce startu, tor, limit km lub godzin jazdy,
zakres dat i godzina przyjazdu na tor. Bez miejsca startu agent podaje same terminy torowań z bazy (bez dojazdu).
**Wynik:** `NavigationReport` - tory z odległością drogową, czasem jazdy i godziną wyjazdu, terminy w zasięgu
(`EventRoute` - kontrakt dla Doradcy) i odpowiedź modelu (`NavigationAnswer`).

**Przepływ:** `llm_interpret` (zakres roli, skąd, tor, limit, daty, godzina) → `geocode` (Nominatim, pamięć
podręczna w SQLite) → `osrm_table` (km i czas jazdy do wszystkich torów jednym zapytaniem; szacunek, gdy OSRM nie
odpowiada) → filtr limitu i godzina wyjazdu → `events_db` (terminy Poszukiwacza na torach w zasięgu) →
`llm_answer` → `validate` (km i godziny w odpowiedzi tylko z danych).

**Nie robi:** wyszukiwania nowych terminów (Poszukiwacz Terminów), pogody (Meteorolog), miejsc i cen
(Strażnik Miejsc), rankingu i rekomendacji zakupu (Doradca) - na takie pytania odpowiada, że to poza jego rolą.
""")
    with st.expander("Instrukcja: interpretacja pytania"):
        st.code(NAV_PARSE_SYSTEM, language="markdown")
    with st.expander("Instrukcja: odpowiedź"):
        st.code(NAV_ANSWER_SYSTEM, language="markdown")
    with st.expander("Schematy wyniku modelu (JSON Schema)"):
        st.json({"NavigationQuery": NavigationQuery.model_json_schema(),
                 "NavigationAnswer": NavigationAnswer.model_json_schema()}, expanded=False)
