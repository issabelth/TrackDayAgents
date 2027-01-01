"""Narzędzia Agenta 3 (Meteorolog): dane Open-Meteo i deterministyczna analiza godzinowa.

Bez modelu językowego - kod liczy fakty (okna opadów, stan nawierzchni, wzorzec dnia, „spakuj się do”),
a LLM dostaje gotowe, zwięzłe dane do interpretacji. Dzięki temu lokalny model 7B nie musi
przeliczać ~150 liczb, a wynik modelu można sprawdzić z danymi (walidacja w agencie).

Źródło danych: Open-Meteo (https://open-meteo.com, licencja CC BY 4.0), bez klucza API.
* prognoza   - api.open-meteo.com/v1/forecast (do 16 dni naprzód),
* archiwum   - archive-api.open-meteo.com/v1/archive (reanaliza ERA5; dane historyczne i statystyka).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta
from statistics import mean

from trackday.models import (
    ClimateStats,
    DataBasis,
    DaySegment,
    DayWeather,
    HourPoint,
    PartOfDayStats,
    RainWindow,
)
from trackday.tools.dates import period_label

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
ATTRIBUTION = "Dane pogodowe: Open-Meteo.com (CC BY 4.0)"

FORECAST_DAYS = 16      # zasięg prognozy Open-Meteo (dziś + 15 dni)
ARCHIVE_LAG_DAYS = 5    # archiwum ERA5 jest uzupełniane z kilkudniowym opóźnieniem
RELIABLE_HOURLY_DAYS = 5  # dalej dokładne godziny opadów są coraz mniej pewne

DEFAULT_RIDE_START = 8
DEFAULT_RIDE_END = 18
PRE_HOURS = 12          # ile godzin przed startem liczy się do zmoczenia toru

HOURLY_VARS = ["temperature_2m", "relative_humidity_2m", "precipitation", "weather_code", "cloud_cover",
               "shortwave_radiation", "wind_speed_10m", "wind_gusts_10m"]

# Progi (opisane też w prompcie, żeby model i kod mówiły tym samym językiem)
RAIN_MM = 0.1           # godzina z opadem
RAIN_PROB = 50          # godzina z ryzykiem opadu (prognoza bez opadu, ale wysokie prawdopodobieństwo)
HEAVY_MM_H = 4.0        # ulewa
STEADY_MM_H = 1.0       # deszcz (jazda „nie”)
STORM_CODES = range(95, 100)
WATER_CAP_MM = 1.5      # więcej wody spływa z asfaltu
WET_MM = 0.3
DAMP_MM = 0.02
MAX_DRYING_MM_H = 0.6
COLD_TRACK_C = 10.0

PARTS_OF_DAY = [("rano", 8, 12), ("południe", 12, 15), ("popołudnie", 15, 18)]

HttpGet = Callable[[str, dict], dict]


class WeatherError(RuntimeError):
    """Błąd pobierania danych pogodowych (komunikat po polsku, gotowy do UI)."""


# ---------------------------------------------------------------------------
# Pobieranie danych
# ---------------------------------------------------------------------------
def default_http_get(user_agent: str = "TrackDayAgents/0.1", timeout: int = 15) -> HttpGet:
    import requests

    def get(url: str, params: dict) -> dict:
        try:
            resp = requests.get(url, params=params, timeout=timeout, headers={"User-Agent": user_agent})
        except requests.RequestException as e:
            raise WeatherError("Brak połączenia z Open-Meteo.") from e
        if resp.status_code >= 400:
            try:
                reason = resp.json().get("reason", "")
            except ValueError:
                reason = resp.text[:200]
            raise WeatherError(f"Open-Meteo zwróciło błąd ({resp.status_code}): {reason}")
        return resp.json()

    return get


def choose_basis(day: date, today: date) -> DataBasis:
    """Prognoza do 16 dni, archiwum dla przeszłości, statystyka dla odległych terminów."""
    delta = (day - today).days
    if delta < -ARCHIVE_LAG_DAYS:
        return "historia"
    if delta < FORECAST_DAYS:
        return "prognoza"
    return "statystyka"


def _hourly_params(lat: float, lon: float, start: date, end: date, forecast: bool) -> dict:
    vars_ = HOURLY_VARS + (["precipitation_probability"] if forecast else [])
    return {"latitude": lat, "longitude": lon, "start_date": start.isoformat(), "end_date": end.isoformat(),
            "hourly": ",".join(vars_), "timezone": "auto"}


def parse_hourly(payload: dict) -> list[HourPoint]:
    """JSON Open-Meteo -> godziny [t, t+1h).

    Opad, prawdopodobieństwo, kod pogody i promieniowanie w Open-Meteo dotyczą godziny POPRZEDZAJĄCEJ
    znacznik czasu, więc przesuwamy je o 1 h wstecz (wartość z 09:00 opisuje 08:00-09:00).
    Temperatura, wilgotność, zachmurzenie i wiatr są chwilowe - zostają przy swojej godzinie.
    """
    h = payload.get("hourly") or {}
    times = [datetime.fromisoformat(t) for t in h.get("time", [])]

    def col(name: str) -> list:
        return h.get(name) or [None] * len(times)

    temp, hum, cloud = col("temperature_2m"), col("relative_humidity_2m"), col("cloud_cover")
    wind, gust = col("wind_speed_10m"), col("wind_gusts_10m")
    precip, prob, code, rad = col("precipitation"), col("precipitation_probability"), col("weather_code"), \
        col("shortwave_radiation")
    out: list[HourPoint] = []
    for i, t in enumerate(times[:-1]):  # ostatnia godzina nie ma „następnej” wartości opadu
        nxt = i + 1
        out.append(HourPoint(
            time=t, temp_c=temp[i], humidity=hum[i], cloud_cover=cloud[i], wind_kmh=wind[i], gust_kmh=gust[i],
            precip_mm=precip[nxt] or 0.0, precip_prob=prob[nxt], weather_code=code[nxt], radiation=rad[nxt],
        ))
    return out


def fetch_hours(lat: float, lon: float, start: date, end: date, basis: DataBasis,
                http_get: HttpGet | None = None) -> list[HourPoint]:
    """Godziny od 00:00 dnia przed ``start`` do końca ``end`` (dzień wcześniej - nocne opady)."""
    http_get = http_get or default_http_get()
    forecast = basis == "prognoza"
    params = _hourly_params(lat, lon, start - timedelta(days=1), end + timedelta(days=1), forecast)
    payload = http_get(FORECAST_URL if forecast else ARCHIVE_URL, params)
    return parse_hourly(payload)


# ---------------------------------------------------------------------------
# Nawierzchnia i ocena godzin
# ---------------------------------------------------------------------------
def drying_rate(h: HourPoint) -> float:
    """Szacunkowe tempo schnięcia asfaltu [mm/h] - słońce, temperatura, wilgotność i wiatr.

    Heurystyka PoC (nie model fizyczny), skalibrowana tak, by: lekki deszcz + słońce 30°C schnie w ~1-2 h,
    a ulewa + 15°C i pochmurno zostawia tor mokry do końca dnia.
    """
    rad = h.radiation or 0.0
    temp = h.temp_c if h.temp_c is not None else 15.0
    rh = h.humidity if h.humidity is not None else 70.0
    wind = h.wind_kmh or 0.0
    f_temp = min(1.5, max(0.1, (temp - 5) / 20))
    f_hum = min(1.2, max(0.2, (100 - rh) / 50))
    f_wind = 1 + min(wind, 40) / 40
    return min(MAX_DRYING_MM_H, (0.03 + 0.0008 * rad) * f_temp * f_hum * f_wind)


def simulate_surface(hours: list[HourPoint]) -> None:
    """Uzupełnia water_mm / surface / ride w kolejnych godzinach (od pierwszej godziny listy)."""
    water = 0.0
    for h in hours:
        raining = h.precip_mm >= RAIN_MM
        if raining:
            water = min(WATER_CAP_MM, water + h.precip_mm)
        else:
            water = max(0.0, water - drying_rate(h))
        h.water_mm = round(water, 3)
        h.surface = "mokra" if raining or water > WET_MM else "wilgotna" if water > DAMP_MM else "sucha"
        h.ride = rate_hour(h)


def rate_hour(h: HourPoint) -> str:
    storm = h.weather_code in STORM_CODES
    gust = h.gust_kmh or 0.0
    temp = h.temp_c if h.temp_c is not None else 15.0
    if h.precip_mm >= STEADY_MM_H or storm or gust >= 70 or (h.surface == "mokra" and temp < 8):
        return "nie"
    if (h.precip_mm >= RAIN_MM or h.surface != "sucha" or (h.precip_prob or 0) >= RAIN_PROB
            or temp < COLD_TRACK_C or gust >= 50):
        return "ostroznie"
    return "tak"


def _is_rain_hour(h: HourPoint) -> bool:
    return h.precip_mm >= RAIN_MM or (h.precip_prob or 0) >= RAIN_PROB


def rain_windows(hours: list[HourPoint]) -> list[RainWindow]:
    windows: list[RainWindow] = []
    run: list[HourPoint] = []
    for h in hours + [None]:  # wartownik zamyka ostatnie okno
        if h is not None and _is_rain_hour(h) and (not run or h.time - run[-1].time == timedelta(hours=1)):
            run.append(h)
            continue
        if run:
            total = sum(x.precip_mm for x in run)
            peak = max(x.precip_mm for x in run)
            probs = [x.precip_prob for x in run if x.precip_prob is not None]
            storm = any(x.weather_code in STORM_CODES for x in run)
            kind = ("burza" if storm else "ulewa" if peak >= HEAVY_MM_H else "deszcz" if peak >= STEADY_MM_H
                    else "lekki" if total >= RAIN_MM else "ryzyko")
            windows.append(RainWindow(start=run[0].time, end=run[-1].time + timedelta(hours=1),
                                      total_mm=round(total, 1), max_mm_h=round(peak, 1),
                                      max_prob=max(probs) if probs else None, kind=kind))
            run = []
        if h is not None and _is_rain_hour(h):
            run = [h]
    # kiedy tor wyschnie po każdym oknie: pierwsza sucha godzina po jego końcu
    for w in windows:
        w.dry_by = next((h.time for h in hours if h.time >= w.end and h.surface == "sucha"), None)
    return windows


def segments(hours: list[HourPoint]) -> list[DaySegment]:
    out: list[DaySegment] = []
    for h in hours:
        end = h.time + timedelta(hours=1)
        if out and out[-1].surface == h.surface and out[-1].ride == h.ride and out[-1].end == h.time:
            out[-1].end = end
        else:
            out.append(DaySegment(start=h.time, end=end, surface=h.surface, ride=h.ride))
    return out


def _best_window(hours: list[HourPoint]) -> tuple[datetime, datetime] | None:
    """Najdłuższy ciąg godzin z oceną „tak” (min. 2 h). Godziny „ostrożnie” się nie liczą - inaczej
    mokry dzień wyglądałby na „najlepiej 08-18”."""
    best: tuple[datetime, datetime] | None = None
    start = None
    for h in hours:
        if h.ride == "tak":
            start = start or h.time
            end = h.time + timedelta(hours=1)
            if best is None or end - start > best[1] - best[0]:
                best = (start, end)
        else:
            start = None
    return best if best and best[1] - best[0] >= timedelta(hours=2) else None


def classify_day(day: DayWeather) -> None:
    """Wzorzec dnia, ocena wstępna i „spakuj się do” na podstawie godzin jazdy."""
    hours = day.hours
    if not hours:
        day.pattern, day.verdict = "brak_danych", "brak_oceny"
        return
    n = len(hours)
    ride_windows = [w for w in day.rain_windows if w.kind != "ryzyko"
                    and w.end > hours[0].time and w.start < hours[-1].time + timedelta(hours=1)]
    wet = [h.surface != "sucha" for h in hours]
    wet_share = sum(wet) / n
    mid = hours[0].time + (hours[-1].time - hours[0].time) / 2
    noon = hours[0].time.replace(hour=12)
    risky = [w for w in day.rain_windows if w.kind == "ryzyko" and w.start >= hours[0].time]

    heavy_later = next((w for w in ride_windows if w.kind in ("ulewa", "burza", "deszcz")
                        and w.start >= hours[0].time + timedelta(hours=2)), None)
    if heavy_later is not None:
        before = [h for h in hours if h.time < heavy_later.start]
        if before and sum(h.ride != "nie" for h in before) >= 2:
            day.leave_by = heavy_later.start

    if len(ride_windows) >= 3:
        day.pattern = "przelotne_caly_dzien"
    elif wet_share >= 0.75:
        day.pattern = "mokro_caly_dzien"
    elif not any(wet) and not ride_windows:
        day.pattern = "sucho"
    elif wet[0] and not any(w.start >= mid for w in ride_windows):
        first_dry = next((h.time for h in hours if h.surface == "sucha"), None)
        day.pattern = "mokry_poranek_schnie" if first_dry is not None and first_dry <= mid else "zmienne"
    elif not wet[0] and ride_windows and ride_windows[0].start >= noon:
        day.pattern = "pogorszenie_po_poludniu"
    else:
        day.pattern = "zmienne"

    nie_share = sum(h.ride == "nie" for h in hours) / n
    if day.pattern == "sucho":
        day.verdict = "dobre_z_zastrzezeniami" if day.cold_track or risky else "dobre"
    elif day.pattern in ("mokry_poranek_schnie", "pogorszenie_po_poludniu"):
        day.verdict = "dobre_z_zastrzezeniami"
    elif day.pattern == "przelotne_caly_dzien":
        day.verdict = "nie_oplaca_sie"
    elif day.pattern == "mokro_caly_dzien":
        day.verdict = "nie_oplaca_sie" if nie_share >= 0.5 else "ryzykowne"
    else:
        day.verdict = "ryzykowne" if wet_share >= 0.4 or nie_share >= 0.25 else "dobre_z_zastrzezeniami"


def analyze_day(all_hours: list[HourPoint], day: date, basis: DataBasis, today: date,
                ride_start: int = DEFAULT_RIDE_START, ride_end: int = DEFAULT_RIDE_END) -> DayWeather:
    """Pełna analiza jednego dnia. ``all_hours`` - godziny od dnia poprzedniego (nocne opady)."""
    start_dt = datetime.combine(day, datetime.min.time()).replace(hour=ride_start)
    end_dt = datetime.combine(day, datetime.min.time()) + timedelta(hours=ride_end)
    # symulacja od 12 h przed startem (wcześniejsza woda i tak by wyschła lub spłynęła)
    sim = [h.model_copy() for h in all_hours if start_dt - timedelta(hours=PRE_HOURS) <= h.time < end_dt]
    simulate_surface(sim)
    ride = [h for h in sim if h.time >= start_dt]
    out = DayWeather(day=day, data_basis=basis, lead_days=(day - today).days, ride_start=ride_start,
                     ride_end=ride_end, hours=ride)
    if not ride:
        out.notes.append("Brak danych godzinowych dla tego dnia.")
        return out
    out.pre_rain_mm = round(sum(h.precip_mm for h in sim if h.time < start_dt), 1)
    out.rain_windows = rain_windows(sim)
    out.segments = segments(ride)
    temps = [h.temp_c for h in ride if h.temp_c is not None]
    gusts = [h.gust_kmh for h in ride if h.gust_kmh is not None]
    out.temp_min, out.temp_max = (min(temps), max(temps)) if temps else (None, None)
    out.max_gust = max(gusts) if gusts else None
    out.cold_track = out.temp_max is not None and out.temp_max < 15
    out.best_window = _best_window(ride)
    classify_day(out)
    if basis == "prognoza" and out.lead_days > RELIABLE_HOURLY_DAYS:
        out.notes.append(f"Prognoza na {out.lead_days} dni naprzód - dokładne godziny opadów są jeszcze niepewne.")
    if out.cold_track:
        out.notes.append("Zimny asfalt (maks. < 15°C) - opony długo się rozgrzewają, mniejsza przyczepność.")
    return out


# ---------------------------------------------------------------------------
# Statystyka (termin poza zasięgiem prognozy)
# ---------------------------------------------------------------------------
def climate_stats(lat: float, lon: float, day: date, ride_start: int = DEFAULT_RIDE_START,
                  ride_end: int = DEFAULT_RIDE_END, years: int = 10, window_days: int = 3,
                  today: date | None = None, http_get: HttpGet | None = None,
                  day_end: date | None = None) -> ClimateStats:
    """Ten sam termin ±window_days z ostatnich ``years`` lat (archiwum Open-Meteo, dane godzinowe).

    ``day_end``: zamiast okna ±window_days cały okres day..day_end (np. miesiąc) z każdego roku."""
    http_get = http_get or default_http_get()
    today = today or date.today()
    archive_until = today - timedelta(days=ARCHIVE_LAG_DAYS)

    def in_year(d: date, year: int) -> date:
        return date(year, 2, 28) if _feb29(d) else d.replace(year=year)

    def window(year: int) -> tuple[date, date]:
        if day_end:
            return in_year(day, year), in_year(day_end, year)
        center = in_year(day, year)
        return center - timedelta(days=window_days), center + timedelta(days=window_days)

    # ostatnie lata, dla których całe okno (+1 dzień zapasu) jest już w archiwum
    last = today.year if window(today.year)[1] + timedelta(days=1) <= archive_until \
        else today.year - 1
    used: list[int] = []
    samples: list[list[HourPoint]] = []  # godziny dnia poprzedniego + dnia (jedna próbka = jeden dzień)
    for year in range(last - years + 1, last + 1):
        start, end = window(year)
        payload = http_get(ARCHIVE_URL, _hourly_params(lat, lon, start - timedelta(days=1), end + timedelta(days=1),
                                                       forecast=False))
        hours = parse_hourly(payload)
        by_day: dict[date, list[HourPoint]] = {}
        for h in hours:
            by_day.setdefault(h.time.date(), []).append(h)
        for i in range((end - start).days + 1):
            d = start + timedelta(days=i)
            prev = by_day.get(d - timedelta(days=1), [])
            if by_day.get(d):
                samples.append(prev + by_day[d])
        used.append(year)

    def ride_hours(s: list[HourPoint], a: int, b: int) -> list[HourPoint]:
        d = s[-1].time.date()
        return [h for h in s if h.time.date() == d and a <= h.time.hour < b]

    def pct(flags: list[bool]) -> float:
        return round(100 * sum(flags) / len(flags), 0) if flags else 0.0

    rainy, wet_start, storm, tmax, tmin, gmax = [], [], [], [], [], []
    for s in samples:
        rh = ride_hours(s, ride_start, ride_end)
        if not rh:
            continue
        start_dt = rh[0].time
        pre = [h for h in s if start_dt - timedelta(hours=PRE_HOURS) <= h.time < start_dt]
        rainy.append(sum(h.precip_mm for h in rh) >= 1.0)
        wet_start.append(sum(h.precip_mm for h in pre) >= 2.0)
        storm.append(any(h.weather_code in STORM_CODES for h in rh))
        temps = [h.temp_c for h in rh if h.temp_c is not None]
        if temps:
            tmax.append(max(temps))
            tmin.append(min(temps))
        gusts = [h.gust_kmh for h in rh if h.gust_kmh is not None]
        if gusts:
            gmax.append(max(gusts))

    parts: list[PartOfDayStats] = []
    for label, a, b in PARTS_OF_DAY:
        a, b = max(a, ride_start), min(b, ride_end)
        if a >= b:
            continue
        flags, temps = [], []
        for s in samples:
            ph = ride_hours(s, a, b)
            if ph:
                flags.append(sum(h.precip_mm for h in ph) >= 0.5)
                temps.extend(h.temp_c for h in ph if h.temp_c is not None)
        parts.append(PartOfDayStats(label=label, start_hour=a, end_hour=b, rain_pct=pct(flags),
                                    avg_temp=round(mean(temps), 1) if temps else None))

    return ClimateStats(
        day=day, day_end=day_end, years=used, samples=len(rainy), ride_start=ride_start, ride_end=ride_end,
        rainy_day_pct=pct(rainy), wet_start_pct=pct(wet_start), storm_pct=pct(storm),
        avg_tmax=round(mean(tmax), 1) if tmax else None, avg_tmin=round(mean(tmin), 1) if tmin else None,
        avg_max_gust=round(mean(gmax), 0) if gmax else None, parts=parts,
    )


def _feb29(d: date) -> bool:
    return d.month == 2 and d.day == 29


# ---------------------------------------------------------------------------
# Zwięzły opis dla modelu językowego
# ---------------------------------------------------------------------------
def _hm(t: datetime) -> str:
    return t.strftime("%H:%M")


def _num(v: float | None, fmt: str = "{:.0f}") -> str:
    return "?" if v is None else fmt.format(v)


def format_day_for_llm(d: DayWeather) -> str:
    src = "prognoza" if d.data_basis == "prognoza" else "dane historyczne (archiwum)"
    lines = [f"### {d.day.isoformat()} ({src}, {d.lead_days:+d} dni od dziś), godziny jazdy "
             f"{d.ride_start:02d}:00-{d.ride_end:02d}:00"]
    if not d.hours:
        lines.append("Brak danych godzinowych.")
        return "\n".join(lines)
    lines.append(f"Opady w {PRE_HOURS} h przed startem: {d.pre_rain_mm:.1f} mm")
    lines.append("godzina | temp | opad mm (szansa) | pogoda | chmury | słońce W/m² | wiatr/porywy km/h | "
                 "wilg. | nawierzchnia | ocena wstępna")
    for h in d.hours:
        prob = f" ({h.precip_prob}%)" if h.precip_prob is not None else ""
        lines.append(
            f"{_hm(h.time)}-{_hm(h.time + timedelta(hours=1))} | {_num(h.temp_c)}°C | {h.precip_mm:.1f}{prob} | "
            f"{weather_label(h.weather_code)} | {_num(h.cloud_cover)}% | {_num(h.radiation)} | "
            f"{_num(h.wind_kmh)}/{_num(h.gust_kmh)} | {_num(h.humidity)}% | {h.surface} | {h.ride}")
    if d.rain_windows:
        lines.append("Okna opadów (wyliczone przez kod):")
        for w in d.rain_windows:
            dry = f", tor suchy ok. {_hm(w.dry_by)}" if w.dry_by else ", tor nie wysycha do końca jazdy"
            lines.append(f"- {w.start:%d.%m} {_hm(w.start)}-{_hm(w.end)}: {w.kind}, {w.total_mm:.1f} mm "
                         f"(maks. {w.max_mm_h:.1f} mm/h){dry}")
    else:
        lines.append("Okna opadów: brak.")
    lines.append("Przedziały (kod): " + "; ".join(
        f"{_hm(s.start)}-{_hm(s.end)} {s.surface}/{s.ride}" for s in d.segments))
    lines.append(f"Wzorzec dnia (kod): {d.pattern}; ocena wstępna: {d.verdict}")
    if d.best_window:
        lines.append(f"Najdłuższe okno do jazdy: {_hm(d.best_window[0])}-{_hm(d.best_window[1])}")
    if d.leave_by:
        lines.append(f"Spakuj się do: {_hm(d.leave_by)} (początek silnych opadów)")
    lines.append(f"Temperatura w godzinach jazdy: {_num(d.temp_min)}-{_num(d.temp_max)}°C, "
                 f"maks. porywy {_num(d.max_gust)} km/h")
    lines.extend(f"Uwaga: {n}" for n in d.notes)
    return "\n".join(lines)


def format_climate_for_llm(c: ClimateStats) -> str:
    head, scope = c.day.isoformat(), "ten sam termin ±3 dni"
    if c.day_end:
        head = f"CAŁY MIESIĄC: {period_label(c.day, c.day_end)} (w polu date wpisz {c.day.isoformat()})"
        scope = "wszystkie dni tego miesiąca; pisz o miesiącu, nie o jednym dniu"
    lines = [f"### {head} - STATYSTYKA, NIE PROGNOZA (lata {c.years[0]}-{c.years[-1]}, "
             f"{c.samples} dni: {scope}), godziny jazdy {c.ride_start:02d}:00-{c.ride_end:02d}:00",
             f"- dni z opadem ≥1 mm w godzinach jazdy: {c.rainy_day_pct:.0f}%",
             f"- mokry start (≥2 mm w {PRE_HOURS} h przed startem): {c.wet_start_pct:.0f}%",
             f"- dni z burzą: {c.storm_pct:.0f}%",
             f"- średnia temp. maks. {_num(c.avg_tmax, '{:.1f}')}°C, min. {_num(c.avg_tmin, '{:.1f}')}°C, "
             f"średnie maks. porywy {_num(c.avg_max_gust)} km/h"]
    for p in c.parts:
        lines.append(f"- {p.label} ({p.start_hour:02d}-{p.end_hour:02d}): opad ≥0,5 mm w {p.rain_pct:.0f}% dni, "
                     f"średnio {_num(p.avg_temp, '{:.1f}')}°C")
    return "\n".join(lines)


_WMO = {0: "bezchmurnie", 1: "prawie bezchm.", 2: "częściowe zachm.", 3: "pochmurno", 45: "mgła", 48: "szadź",
        51: "mżawka", 53: "mżawka", 55: "gęsta mżawka", 56: "marznąca mżawka", 57: "marznąca mżawka",
        61: "słaby deszcz", 63: "deszcz", 65: "silny deszcz", 66: "marznący deszcz", 67: "marznący deszcz",
        71: "słaby śnieg", 73: "śnieg", 75: "silny śnieg", 77: "ziarna śniegu", 80: "przelotny deszcz",
        81: "przelotne opady", 82: "gwałtowne opady", 85: "przelotny śnieg", 86: "przelotny śnieg",
        95: "burza", 96: "burza z gradem", 99: "burza z gradem"}


def weather_label(code: int | None) -> str:
    return "?" if code is None else _WMO.get(int(code), f"kod {code}")
