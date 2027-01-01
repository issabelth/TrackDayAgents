"""Mapa torów, na których są terminy pasujące do filtrów."""

import pandas as pd
import streamlit as st

from trackday.config import get_settings
from trackday.ui_common import get_repo
from trackday.ui_events import filters_panel

repo = get_repo(str(get_settings().db_path))

st.title("Mapa torów")
st.caption("Tory, na których są zebrane terminy. Filtry są wspólne z zakładką **Terminy**.")
events = filters_panel(repo).events
pts = pd.DataFrame([{"lat": e.lat, "lon": e.lon, "tor": e.track} for e in events if e.lat is not None])
if pts.empty:
    st.info("Brak torów ze współrzędnymi dla wybranych filtrów.")
else:
    st.map(pts.drop_duplicates(), size=4000, color="#c9405f")
    st.caption("Współrzędne pochodzą z zakładki **Tory**. Odległość i czas dojazdu liczy Nawigator.")
