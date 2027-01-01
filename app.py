"""TrackDayAgents - aplikacja Streamlit (Lab 5: czterech niezależnych agentów).

Uruchomienie:  streamlit run app.py

Menu po lewej: agenci, wspólne dane (terminy, mapa, źródła, tory) i ustawienia. Agenci działają niezależnie -
nie przekazują sobie wyników automatycznie; wspólne są tylko baza i warstwa modelu językowego.
"""

import streamlit as st

from trackday.config import get_settings
from trackday.ui_common import get_repo
from trackday.ui_theme import theme_css

st.set_page_config(page_title="TrackDay Agents", page_icon="🏍️", layout="wide",
                   initial_sidebar_state=280)  # szerokość menu: „Poszukiwacz Terminów” w jednym wierszu


def pg(name: str, title: str, icon: str, url: str | None = None, **kwargs) -> st.Page:
    return st.Page(f"app_pages/{name}.py", title=title, icon=f":material/{icon}:", url_path=url or name, **kwargs)


# Kolejność pozycji menu; grupa (nazwa, ikona, strony) jest rozwijana.
MENU = [
    ("Agenci", ":material/groups:", [
        pg("poszukiwacz", "Poszukiwacz Terminów", "travel_explore",
           help="Agent 1: zbiera terminy torowań ze stron organizatorów i z wklejonych materiałów."),
        pg("nawigator", "Nawigator", "route", "dojazd",
           help="Agent 2: liczy odległość i czas dojazdu z Twojego miejsca na tory, godzinę wyjazdu "
                "i pokazuje torowania w zasięgu dojazdu."),
        pg("meteorolog", "Meteorolog", "partly_cloudy_day", "pogoda",
           help="Agent 3: ocenia pogodę i warunki do jazdy na torze - godzina po godzinie (prognoza) albo "
                "statystycznie (odległe terminy i całe miesiące)."),
        pg("straznik", "Strażnik Miejsc", "event_seat", "miejsca",
           help="Agent 4: sprawdza wolne miejsca w terminach i grupach, liczy tempo ich ubywania "
                "i powiadamia o obserwowanych terminach."),
    ]),
    pg("terminy", "Terminy", "calendar_month", default=True),
    pg("weryfikacja", "Do weryfikacji", "flag"),
    pg("mapa", "Mapa", "map"),
    pg("zrodla", "Źródła", "language"),
    pg("tory", "Tory", "sports_score"),
    ("Agent", ":material/smart_toy:", [
        pg("raport", "Raport agenta", "receipt_long"),
        pg("o_agencie", "O agencie", "info", "o-agencie"),
        pg("model", "Model", "tune"),
    ]),
    pg("obserwowane", "Obserwowane / Powiadomienia", "notifications"),
]
pages = [p for item in MENU for p in (item[2] if isinstance(item, tuple) else [item])]
# Gotowe menu Streamlita nie pozwala przeplatać grup ze zwykłymi pozycjami, więc rysujemy własne.
page = st.navigation(pages, position="hidden")

MENU_CSS = """<style>
.st-key-menu [data-testid="stExpander"] details {border: none; background: transparent;}
.st-key-menu [data-testid="stExpander"] summary {padding: 0.25rem 0.5rem; min-height: 0;}
.st-key-menu [data-testid="stExpanderDetails"] {padding: 0.25rem 0 0.25rem 0.75rem;}
.st-key-menu [data-testid="stExpanderDetails"] [data-testid="stVerticalBlock"] {gap: 0.25rem;}
.st-key-menu p, .st-key-menu [data-testid="stIconMaterial"] {font-size: 1.1rem; line-height: 1.5rem;}
.st-key-menu [data-testid="stElementContainer"] {margin: 0;}
.st-key-menu a {height: auto; min-height: 2rem; padding: 0.25rem 0.5rem;}
.st-key-menu a span, .st-key-menu a p {white-space: normal; overflow: visible;}
</style>"""
st.html(theme_css())
unread = len(get_repo(str(get_settings().db_path)).list_alerts(unread_only=True))  # powiadomienia Strażnika
with st.sidebar:
    st.html(MENU_CSS)
    st.markdown("## 🏍️ TrackDay Agents")
    with st.container(key="menu", gap="xxsmall"):
        for item in MENU:
            if isinstance(item, tuple):
                label, icon, children = item
                active = any(p.url_path == page.url_path for p in children)
                with st.expander(f"{icon} {label}", expanded=active):  # otwarta grupa z bieżącą stroną
                    for p in children:
                        st.page_link(p, width="stretch")
            elif item.url_path == "obserwowane" and unread:
                st.page_link(item, label=f"{item.title} ({unread})", width="stretch")
            else:
                st.page_link(item, width="stretch")
page.run()
