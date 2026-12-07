"""TrackDayAgents - aplikacja Streamlit (Lab 4: trzech niezależnych agentów).

Uruchomienie:  streamlit run app.py

Każdy agent ma własną stronę (wybór w panelu bocznym). Agenci działają niezależnie - nie przekazują
sobie wyników automatycznie; wspólne są tylko baza (tory, zebrane terminy) i warstwa modelu językowego.
"""

import streamlit as st

st.set_page_config(page_title="TrackDay Agents", page_icon="🏍️", layout="wide")

page = st.navigation(
    {
        "Agenci": [
            st.Page("app_pages/poszukiwacz.py", title="Poszukiwacz Terminów", icon=":material/travel_explore:",
                    url_path="terminy", default=True,
                    help="Agent 1: zbiera terminy torowań ze stron organizatorów i z wklejonych materiałów, "
                         "pokazuje je w kalendarzu, na liście i na mapie."),
            st.Page("app_pages/nawigator.py", title="Nawigator", icon=":material/route:",
                    url_path="dojazd",
                    help="Agent 2: liczy odległość i czas dojazdu z Twojego miejsca na tory, godzinę wyjazdu "
                         "i pokazuje torowania w zasięgu dojazdu."),
            st.Page("app_pages/meteorolog.py", title="Meteorolog", icon=":material/partly_cloudy_day:",
                    url_path="pogoda",
                    help="Agent 3: ocenia pogodę i warunki do jazdy na torze w danym terminie - godzina po "
                         "godzinie (prognoza) albo statystycznie (odległe terminy)."),
        ],
    },
    position="sidebar",
)
with st.sidebar:
    st.caption("TrackDay Agents · agenci działają niezależnie (Lab 4). Pozostali agenci - kolejne etapy.")
page.run()
