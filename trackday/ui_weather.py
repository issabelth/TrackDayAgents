"""Wykresy i tabele dla strony Meteorologa (Altair - ten sam silnik co wykresy Streamlit).

Oś czasu to godziny dnia jako liczby (8 = 08:00) - bez stref czasowych przeglądarki, które
przesuwałyby godziny prognozy.
"""

from __future__ import annotations

import altair as alt
import pandas as pd

from trackday.models import ClimateStats, DayWeather, TimeWindow
from trackday.tools.weather import weather_label

RIDE_LABELS = {"tak": "jazda", "ostroznie": "ostrożnie", "nie": "nie jeździć"}
RIDE_COLORS = ["#8fd3ac", "#f7d27a", "#f2a3a9"]
SURFACE_LABELS = {"sucha": "sucha", "wilgotna": "wilgotna", "mokra": "mokra"}


def _h(value: str) -> float | None:
    try:
        hh, mm = value.split(":")[:2]
        return int(hh) + int(mm) / 60
    except (ValueError, AttributeError):
        return None


def hours_frame(d: DayWeather) -> pd.DataFrame:
    return pd.DataFrame([{
        "h": h.time.hour, "h_end": h.time.hour + 1, "Godzina": f"{h.time:%H:%M}",
        "Temperatura [°C]": h.temp_c, "Opad [mm]": round(h.precip_mm, 1),
        "Szansa opadu [%]": h.precip_prob, "Pogoda": weather_label(h.weather_code),
        "Zachmurzenie [%]": h.cloud_cover, "Słońce [W/m²]": h.radiation, "Wiatr [km/h]": h.wind_kmh,
        "Porywy [km/h]": h.gust_kmh, "Wilgotność [%]": h.humidity,
        "Nawierzchnia": SURFACE_LABELS[h.surface], "Ocena": RIDE_LABELS[h.ride],
    } for h in d.hours])


def _chart_hours(d: DayWeather) -> pd.DataFrame:
    """Dane do wykresu - proste nazwy kolumn (Vega-Lite traktuje „[...]” i „.” w nazwie pola jako ścieżkę)."""
    return pd.DataFrame([{
        "h": h.time.hour, "h_end": h.time.hour + 1, "mid": h.time.hour + 0.5, "godzina": f"{h.time:%H:%M}",
        "temp": h.temp_c, "opad": round(h.precip_mm, 1), "szansa": h.precip_prob,
        "pogoda": weather_label(h.weather_code), "porywy": h.gust_kmh,
        "nawierzchnia": SURFACE_LABELS[h.surface], "ocena": RIDE_LABELS[h.ride],
    } for h in d.hours])


TOOLTIP = [alt.Tooltip("godzina:N", title="Godzina"), alt.Tooltip("temp:Q", title="Temperatura °C", format=".1f"),
           alt.Tooltip("opad:Q", title="Opad mm"), alt.Tooltip("szansa:Q", title="Szansa opadu %"),
           alt.Tooltip("pogoda:N", title="Pogoda"), alt.Tooltip("nawierzchnia:N", title="Nawierzchnia"),
           alt.Tooltip("ocena:N", title="Ocena"), alt.Tooltip("porywy:Q", title="Porywy km/h")]


def windows_frame(windows: list[TimeWindow]) -> pd.DataFrame:
    rows = []
    for w in windows:  # kolumny „start”/„end”/„jazda” dla wykresu, reszta do tabeli
        a, b = _h(w.start), _h(w.end)
        if a is None or b is None or b <= a:
            continue
        rows.append({"Od": w.start, "Do": w.end, "start": a, "end": b, "Nawierzchnia": SURFACE_LABELS[w.surface],
                     "Jazda": RIDE_LABELS[w.ride], "Komentarz": w.comment, "jazda": RIDE_LABELS[w.ride],
                     "komentarz": w.comment, "od": w.start, "do": w.end, "nawierzchnia": SURFACE_LABELS[w.surface]})
    return pd.DataFrame(rows, columns=["Od", "Do", "start", "end", "Nawierzchnia", "Jazda", "Komentarz", "jazda",
                                       "komentarz", "od", "do", "nawierzchnia"])


def day_chart(d: DayWeather, windows: list[TimeWindow]) -> alt.VConcatChart:
    """Dwa wykresy jeden nad drugim (wspólna oś godzin): temperatura oraz opad + szansa opadu.

    Tło: przedziały oceny jazdy (zielony / żółty / czerwony); pionowa linia: „spakuj się do”.
    """
    hours = _chart_hours(d)
    win = windows_frame(windows)
    x_scale = alt.Scale(domain=[d.ride_start, d.ride_end], nice=False)
    x_axis = alt.Axis(title=None, values=list(range(d.ride_start, d.ride_end + 1)),
                      labelExpr="(datum.value < 10 ? '0' : '') + datum.value + ':00'")

    def background() -> alt.Chart:
        return alt.Chart(win).mark_rect(opacity=0.4).encode(
            x=alt.X("start:Q", scale=x_scale, axis=x_axis), x2="end:Q",
            color=alt.Color("jazda:N", scale=alt.Scale(domain=list(RIDE_LABELS.values()), range=RIDE_COLORS),
                            legend=alt.Legend(title="Ocena jazdy", orient="top", symbolOpacity=0.8)),
            tooltip=[alt.Tooltip("od:N", title="Od"), alt.Tooltip("do:N", title="Do"),
                     alt.Tooltip("nawierzchnia:N", title="Nawierzchnia"), alt.Tooltip("jazda:N", title="Jazda"),
                     alt.Tooltip("komentarz:N", title="Komentarz")])

    def leave_rule() -> alt.Chart | None:
        if not d.leave_by:
            return None
        df = pd.DataFrame([{"h": d.leave_by.hour + d.leave_by.minute / 60,
                            "label": f"spakuj się do {d.leave_by:%H:%M}"}])
        rule = alt.Chart(df).mark_rule(color="#b0434f", strokeWidth=2, strokeDash=[6, 3]).encode(
            x=alt.X("h:Q", scale=x_scale))
        text = alt.Chart(df).mark_text(align="left", dx=4, dy=-4, color="#b0434f", fontWeight="bold").encode(
            x=alt.X("h:Q", scale=x_scale), y=alt.value(10), text="label:N")
        return rule + text

    tip = TOOLTIP
    temp = alt.Chart(hours).mark_line(point=alt.OverlayMarkDef(color="#dd7f3b"), color="#dd7f3b", interpolate="monotone").encode(
        x=alt.X("h:Q", scale=x_scale, axis=x_axis),
        y=alt.Y("temp:Q", scale=alt.Scale(zero=False), title="°C"), tooltip=tip)
    top_layers = [background(), temp]
    if (rule := leave_rule()) is not None:
        top_layers.append(rule)
    top = alt.layer(*top_layers).properties(height=150, title="Temperatura")

    max_mm = max(2.0, float(hours["opad"].max() or 0) * 1.15)
    bars = alt.Chart(hours).mark_bar(color="#74a9de", opacity=0.85).encode(
        x=alt.X("h:Q", scale=x_scale, axis=x_axis), x2="h_end:Q",
        y=alt.Y("opad:Q", scale=alt.Scale(domain=[0, max_mm]), title="opad mm/h"), tooltip=tip)
    rain_layers = [background(), bars]
    if hours["szansa"].notna().any():
        prob = alt.Chart(hours).mark_line(
            color="#8467c9", strokeDash=[4, 3], point=alt.OverlayMarkDef(size=20, color="#8467c9")).encode(
            x=alt.X("mid:Q", scale=x_scale, axis=x_axis),
            y=alt.Y("szansa:Q", scale=alt.Scale(domain=[0, 100]),
                    axis=alt.Axis(title="szansa %", orient="right")), tooltip=tip)
        bottom = alt.layer(alt.layer(*rain_layers), prob).resolve_scale(y="independent")
    else:
        bottom = alt.layer(*rain_layers)
    if (rule := leave_rule()) is not None:
        bottom = alt.layer(bottom, rule)
    bottom = bottom.properties(height=150, title="Opad (słupki) i szansa opadu (linia przerywana)")
    return alt.vconcat(top, bottom).resolve_scale(color="shared")


def climate_chart(c: ClimateStats) -> alt.Chart:
    df = pd.DataFrame([{"pora": f"{p.label} ({p.start_hour:02d}-{p.end_hour:02d})", "deszcz": p.rain_pct,
                        "temp": p.avg_temp, "kolejnosc": i} for i, p in enumerate(c.parts)])
    return alt.Chart(df).mark_bar(color="#74a9de").encode(
        x=alt.X("pora:N", sort=alt.SortField("kolejnosc"), title=None, axis=alt.Axis(labelAngle=0)),
        y=alt.Y("deszcz:Q", scale=alt.Scale(domain=[0, 100]), title="dni z opadem ≥0,5 mm [%]"),
        tooltip=[alt.Tooltip("pora:N", title="Pora dnia"), alt.Tooltip("deszcz:Q", title="Dni z opadem %"),
                 alt.Tooltip("temp:Q", title="Średnia temp. °C")],
    ).properties(height=220)
