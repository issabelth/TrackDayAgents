"""Mapa punktów (tory, miejsce startu) z dymkami - wspólna dla Mapy i Nawigatora."""

from __future__ import annotations

import math

import pandas as pd
import pydeck as pdk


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


def points_deck(pts: list[dict], width_px: int = 600, height_px: int = 380) -> pdk.Deck:
    """Punkty: lat, lon, color, radius oraz teksty dymka name, dist, status. Późniejsze leżą na wierzchu."""
    df = pd.DataFrame(pts)
    view = fit_view(df["lat"].tolist(), df["lon"].tolist(), width_px, height_px)
    layer = pdk.Layer("ScatterplotLayer", df, id="tory", get_position=["lon", "lat"], get_fill_color="color",
                      get_radius="radius", radius_min_pixels=5, radius_max_pixels=14, stroked=True,
                      get_line_color=[255, 255, 255], line_width_min_pixels=1, pickable=True)
    # map_style=None: podkład dobiera przeglądarka do motywu aplikacji (st.context.theme przy pierwszym
    # wczytaniu strony podaje motyw systemu)
    return pdk.Deck(layers=[layer], initial_view_state=view, map_provider="carto", map_style=None,
                    tooltip={"html": "<b>{name}</b><br/>{dist}<br/>{status}",
                             "style": {"fontSize": "13px", "padding": "6px 8px"}})
