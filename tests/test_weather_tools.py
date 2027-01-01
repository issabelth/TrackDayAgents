"""Narzędzia Meteorologa: analiza godzinowa (4 scenariusze z założeń), parsowanie Open-Meteo, statystyka.

Bez sieci - dane godzinowe są budowane w teście, a HTTP podmienione atrapą.
"""

from datetime import date, datetime, timedelta

from trackday.models import HourPoint
from trackday.tools import weather as w

DAY = date(2027, 6, 12)
TODAY = date(2027, 6, 10)


def make_hours(base: dict | None = None, overrides: dict[int, dict] | None = None,
               prev_overrides: dict[int, dict] | None = None) -> list[HourPoint]:
    """Doba poprzednia + dzień jazdy. Domyślnie: sucho, słonecznie, 24°C."""
    base = {"temp_c": 24, "humidity": 50, "precip_mm": 0.0, "precip_prob": 5, "weather_code": 1,
            "cloud_cover": 20, "radiation": 600, "wind_kmh": 10, "gust_kmh": 25} | (base or {})
    out = []
    for day, ov in ((DAY - timedelta(days=1), prev_overrides or {}), (DAY, overrides or {})):
        for hour in range(24):
            fields = dict(base)
            if not 7 <= hour <= 19:
                fields["radiation"] = 0
            fields |= ov.get(hour, {})
            out.append(HourPoint(time=datetime.combine(day, datetime.min.time()).replace(hour=hour), **fields))
    return out


def hm(t: datetime | None) -> str | None:
    return t.strftime("%H:%M") if t else None


def rain(mm: float, code: int = 61, prob: int = 90, **kw) -> dict:
    return {"precip_mm": mm, "weather_code": code, "precip_prob": prob, "radiation": 50, "cloud_cover": 100} | kw


def test_dry_day():
    d = w.analyze_day(make_hours(), DAY, "prognoza", TODAY)
    assert d.pattern == "sucho" and d.verdict == "dobre"
    assert d.rain_windows == [] and d.leave_by is None
    assert (hm(d.best_window[0]), hm(d.best_window[1])) == ("08:00", "18:00")


def test_scenario1_light_morning_rain_then_hot_sun():
    """Lekki deszcz 08-10, potem słońce i 30°C -> mokry początek, szybko schnie."""
    hours = make_hours(base={"temp_c": 30, "humidity": 40, "radiation": 750},
                       overrides={8: rain(0.4, temp_c=22, humidity=90), 9: rain(0.5, temp_c=23, humidity=90)})
    d = w.analyze_day(hours, DAY, "prognoza", TODAY)
    assert d.pattern == "mokry_poranek_schnie"
    assert d.verdict == "dobre_z_zastrzezeniami"
    win = d.rain_windows[0]
    assert (hm(win.start), hm(win.end), win.kind) == ("08:00", "10:00", "lekki")
    assert win.dry_by is not None and win.dry_by <= datetime(2027, 6, 12, 11)  # wysycha w ~1 h
    assert d.hours[0].surface == "mokra" and d.hours[0].ride != "tak"
    assert hm(d.best_window[0]) == hm(win.dry_by) and hm(d.best_window[1]) == "18:00"
    assert d.leave_by is None


def test_scenario2_downpour_at_15_means_pack_up():
    """Ulewa o 15:00 -> do 15:00 trzeba się spakować."""
    hours = make_hours(overrides={15: rain(12, code=95), 16: rain(6, code=95), 17: rain(1.5)})
    d = w.analyze_day(hours, DAY, "prognoza", TODAY)
    assert d.pattern == "pogorszenie_po_poludniu"
    assert hm(d.leave_by) == "15:00"
    assert d.rain_windows[0].kind == "burza"
    assert (hm(d.best_window[0]), hm(d.best_window[1])) == ("08:00", "15:00")
    assert all(h.ride == "tak" for h in d.hours if h.time.hour < 15)
    assert all(h.ride == "nie" for h in d.hours if 15 <= h.time.hour < 17)


def test_scenario3_showers_all_day_not_worth_it():
    """Przelotne opady przez cały dzień -> raczej się nie opłaca."""
    shower = rain(0.8, code=80, prob=70)
    hours = make_hours(base={"temp_c": 19, "humidity": 70, "radiation": 300, "precip_prob": 40},
                       overrides={9: shower, 11: shower, 12: shower, 14: shower, 16: shower})
    d = w.analyze_day(hours, DAY, "prognoza", TODAY)
    assert d.pattern == "przelotne_caly_dzien"
    assert d.verdict == "nie_oplaca_sie"
    assert len([x for x in d.rain_windows if x.kind != "ryzyko"]) >= 3
    assert d.best_window is None  # brak 2 h suchej jazdy pod rząd


def test_scenario4_downpour_until_8_then_cool_stays_wet():
    """Ulewa do 08:00, potem 15°C i pochmurno -> tor mokry cały dzień, ryzykownie."""
    downpour = {h: rain(5, code=65, temp_c=14, humidity=95) for h in range(3, 8)}
    hours = make_hours(base={"temp_c": 15, "humidity": 85, "radiation": 150, "cloud_cover": 90},
                       overrides=downpour)
    d = w.analyze_day(hours, DAY, "prognoza", TODAY)
    assert d.pre_rain_mm == 25.0
    assert d.pattern == "mokro_caly_dzien"
    assert d.verdict in ("ryzykowne", "nie_oplaca_sie")
    assert all(h.surface != "sucha" for h in d.hours)
    assert d.rain_windows[0].dry_by is None  # nie wysycha do końca jazdy
    assert d.best_window is None


def test_night_rain_from_previous_day_counts():
    hours = make_hours(prev_overrides={22: rain(3), 23: rain(3)},
                       base={"temp_c": 12, "humidity": 90, "radiation": 100})
    d = w.analyze_day(hours, DAY, "prognoza", TODAY)
    assert d.pre_rain_mm == 6.0
    assert d.hours[0].surface == "mokra"


def test_custom_ride_hours_and_cold_track():
    d = w.analyze_day(make_hours(base={"temp_c": 9}), DAY, "prognoza", TODAY, ride_start=13, ride_end=17)
    assert [h.time.hour for h in d.hours] == [13, 14, 15, 16]
    assert d.cold_track and d.verdict == "dobre_z_zastrzezeniami"
    assert all(h.ride == "ostroznie" for h in d.hours)


def test_far_forecast_warns_about_hour_precision():
    d = w.analyze_day(make_hours(), DAY, "prognoza", DAY - timedelta(days=10))
    assert any("niepewne" in n for n in d.notes)


def test_choose_basis():
    today = date(2026, 12, 6)
    assert w.choose_basis(today, today) == "prognoza"
    assert w.choose_basis(today + timedelta(days=15), today) == "prognoza"
    assert w.choose_basis(today + timedelta(days=16), today) == "statystyka"
    assert w.choose_basis(today - timedelta(days=2), today) == "prognoza"
    assert w.choose_basis(today - timedelta(days=30), today) == "historia"


def test_parse_hourly_shifts_precipitation_to_hour_start():
    payload = {"hourly": {
        "time": ["2027-06-12T08:00", "2027-06-12T09:00", "2027-06-12T10:00"],
        "temperature_2m": [15, 16, 17], "precipitation": [0.0, 2.5, 0.0],
        "precipitation_probability": [10, 80, 20], "weather_code": [1, 63, 2],
    }}
    hours = w.parse_hourly(payload)
    assert len(hours) == 2
    assert hours[0].time.hour == 8 and hours[0].precip_mm == 2.5 and hours[0].precip_prob == 80
    assert hours[0].temp_c == 15  # temperatura chwilowa - bez przesunięcia
    assert hours[1].precip_mm == 0.0


def test_fetch_hours_uses_forecast_or_archive_endpoint():
    calls = []

    def fake(url, params):
        calls.append((url, params))
        return {"hourly": {"time": []}}

    w.fetch_hours(52.4, 16.8, DAY, DAY, "prognoza", http_get=fake)
    w.fetch_hours(52.4, 16.8, DAY, DAY, "historia", http_get=fake)
    assert calls[0][0] == w.FORECAST_URL and "precipitation_probability" in calls[0][1]["hourly"]
    assert calls[1][0] == w.ARCHIVE_URL and "precipitation_probability" not in calls[1][1]["hourly"]
    assert calls[0][1]["start_date"] == "2027-06-11"  # dzień wcześniej - nocne opady


def test_climate_stats_from_archive():
    requested = []

    def fake(url, params):
        assert url == w.ARCHIVE_URL
        requested.append(params["start_date"])
        start = date.fromisoformat(params["start_date"])
        end = date.fromisoformat(params["end_date"])
        times, precip = [], []
        t = datetime.combine(start, datetime.min.time())
        while t <= datetime.combine(end, datetime.min.time()).replace(hour=23):
            times.append(t.isoformat(timespec="minutes"))
            # deszcz zawsze 16-17 (wartość opisuje godzinę poprzednią) - czyli „popołudnie” w każdy dzień
            precip.append(2.0 if t.hour == 17 else 0.0)
            t += timedelta(hours=1)
        n = len(times)
        return {"hourly": {"time": times, "precipitation": precip, "temperature_2m": [20] * n,
                           "weather_code": [1] * n, "wind_gusts_10m": [30] * n}}

    c = w.climate_stats(52.4, 16.8, date(2027, 6, 12), years=3, today=date(2026, 12, 6), http_get=fake)
    assert c.years == [2024, 2025, 2026]
    assert c.samples == 21
    assert c.rainy_day_pct == 100
    parts = {p.label: p.rain_pct for p in c.parts}
    assert parts == {"rano": 0, "południe": 0, "popołudnie": 100}
    assert c.avg_tmax == 20
    assert "STATYSTYKA, NIE PROGNOZA" in w.format_climate_for_llm(c)


def test_format_day_for_llm_lists_hours_windows_and_leave_by():
    hours = make_hours(overrides={15: rain(12, code=95), 16: rain(6, code=95)})
    text = w.format_day_for_llm(w.analyze_day(hours, DAY, "prognoza", TODAY))
    assert "15:00-16:00" in text and "burza" in text
    assert "Spakuj się do: 15:00" in text
    assert "pogorszenie_po_poludniu" in text
