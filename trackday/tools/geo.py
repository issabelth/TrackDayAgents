"""Narzędzia Agenta 2 (Nawigator): geokodowanie, odległość i czas dojazdu.

Bez modelu językowego - kod liczy fakty (współrzędne, km, minuty, godzina wyjazdu), a LLM dostaje
gotową tabelę do interpretacji. Dzięki temu liczby w odpowiedzi można sprawdzić z danymi.

Źródła danych (bez klucza API, dane OpenStreetMap, licencja ODbL):
* Nominatim (https://nominatim.openstreetmap.org) - geokodowanie miejsca startu; zasady użycia:
  max 1 zapytanie/s, własny User-Agent, wyniki zapisywane w pamięci podręcznej (tabela ``geocache``),
* OSRM (https://router.project-osrm.org) - serwer demonstracyjny: odległość drogowa i czas jazdy samochodem
  do wszystkich torów w jednym zapytaniu (usługa ``table``). Gdy nie odpowiada - szacunek z odległości
  w linii prostej (``ROAD_FACTOR``, ``AVG_SPEED_KMH``).
"""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta
from typing import Protocol

from trackday.models import GeoPoint, RouteMethod

NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
OSRM_TABLE_URL = "https://router.project-osrm.org/table/v1/driving/"
ATTRIBUTION = "Dane map: © OpenStreetMap contributors (ODbL); geokodowanie Nominatim, trasy OSRM"

EARTH_RADIUS_KM = 6371.0
ROAD_FACTOR = 1.3        # droga jest średnio ~30% dłuższa niż linia prosta (szacunek, gdy brak OSRM)
AVG_SPEED_KMH = 80.0     # średnia prędkość przy szacunku (drogi krajowe + autostrady)
NOMINATIM_MIN_INTERVAL_S = 1.0
BREAK_EVERY_MIN = 120    # przerwa co 2 h jazdy (motocykl na przyczepie / zmęczenie przed torem)
BREAK_MIN = 15
ARRIVAL_BUFFER_MIN = 30  # zapas na rozładunek, rejestrację i odprawę

HttpGet = Callable[[str, dict], object]


class GeoError(RuntimeError):
    """Błąd geokodowania lub wyznaczania trasy (komunikat po polsku, gotowy do UI)."""


class GeoCache(Protocol):
    def get_geocode(self, query: str) -> GeoPoint | None: ...
    def save_geocode(self, point: GeoPoint) -> None: ...


class MemoryGeoCache:
    def __init__(self) -> None:
        self._data: dict[str, GeoPoint] = {}

    def get_geocode(self, query: str) -> GeoPoint | None:
        return self._data.get(normalize_query(query))

    def save_geocode(self, point: GeoPoint) -> None:
        self._data[normalize_query(point.query)] = point


_WAWA_RX = re.compile(r"\bwaw(ie|a|y|ę|e|ą|o)\b", re.I)
_WAWA_FORMS = {"a": "Warszawa", "y": "Warszawy", "ie": "Warszawie", "ę": "Warszawę", "e": "Warszawę",
               "ą": "Warszawą", "o": "Warszawo"}


def expand_wawa(text: str) -> str:
    """„z Wawy” -> „z Warszawy” (Wawa to potoczna nazwa Warszawy) - także w formularzu."""
    return _WAWA_RX.sub(lambda m: _WAWA_FORMS[m.group(1).lower()], text)


def normalize_query(query: str) -> str:
    return re.sub(r"\s+", " ", query.strip().lower())


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
def default_http_get(user_agent: str = "TrackDayAgents/0.1", timeout: int = 15) -> HttpGet:
    import requests

    def get(url: str, params: dict) -> object:
        try:
            resp = requests.get(url, params=params, timeout=timeout, headers={"User-Agent": user_agent})
        except requests.RequestException as e:
            raise GeoError(f"Brak połączenia z serwisem map ({url.split('/')[2]}).") from e
        if resp.status_code >= 400:
            raise GeoError(f"Serwis map zwrócił błąd {resp.status_code} ({url.split('/')[2]}).")
        try:
            return resp.json()
        except ValueError as e:
            raise GeoError("Serwis map zwrócił niepoprawną odpowiedź.") from e

    return get


# ---------------------------------------------------------------------------
# Odległość
# ---------------------------------------------------------------------------
def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Odległość po powierzchni Ziemi (linia prosta) w km."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))


def estimate_route(straight_km: float) -> tuple[float, float]:
    """Szacunek (km drogą, minuty) z odległości w linii prostej - gdy OSRM nie odpowiada."""
    road = straight_km * ROAD_FACTOR
    return road, road / AVG_SPEED_KMH * 60


# ---------------------------------------------------------------------------
# Geokodowanie
# ---------------------------------------------------------------------------
_last_call = [0.0]


def _throttle(min_interval: float = NOMINATIM_MIN_INTERVAL_S) -> None:
    wait = _last_call[0] + min_interval - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    _last_call[0] = time.monotonic()


_COORDS_RX = re.compile(r"^\s*(-?\d{1,2}(?:\.\d+)?)\s*[,; ]\s*(-?\d{1,3}(?:\.\d+)?)\s*$")


def parse_coords(text: str) -> tuple[float, float] | None:
    """'52.23, 21.01' -> (52.23, 21.01) - użytkownik może podać współrzędne zamiast adresu."""
    m = _COORDS_RX.match(text or "")
    if not m:
        return None
    lat, lon = float(m.group(1)), float(m.group(2))
    return (lat, lon) if -90 <= lat <= 90 and -180 <= lon <= 180 else None


def geocode(query: str, http_get: HttpGet, cache: GeoCache | None = None,
            throttle: Callable[[], None] = _throttle) -> GeoPoint | None:
    """Miasto / adres -> współrzędne (Nominatim). ``None``, gdy nic nie znaleziono."""
    query = (query or "").strip()
    if not query:
        return None
    if coords := parse_coords(query):
        return GeoPoint(query=query, name=f"{coords[0]:.4f}, {coords[1]:.4f}", lat=coords[0], lon=coords[1],
                        source="wspolrzedne")
    if cache and (hit := cache.get_geocode(query)):
        return hit
    throttle()
    payload = http_get(NOMINATIM_URL, {"q": query, "format": "jsonv2", "limit": 1, "accept-language": "pl"})
    if not isinstance(payload, list) or not payload:
        return None
    first = payload[0]
    try:
        point = GeoPoint(query=query, name=str(first.get("display_name") or query),
                         lat=float(first["lat"]), lon=float(first["lon"]), source="nominatim")
    except (KeyError, TypeError, ValueError) as e:
        raise GeoError("Nominatim zwrócił niepełne dane.") from e
    if cache:
        cache.save_geocode(point)
    return point


# ---------------------------------------------------------------------------
# Trasy
# ---------------------------------------------------------------------------
def road_table(origin: tuple[float, float], targets: Sequence[tuple[float, float]],
               http_get: HttpGet) -> list[tuple[float, float, RouteMethod]]:
    """(km drogą, minuty, metoda) do każdego celu. Jedno zapytanie OSRM ``table``; gdy OSRM nie odpowiada
    albo nie zna trasy do celu - szacunek z linii prostej (metoda ``szacunek``)."""
    if not targets:
        return []
    straight = [haversine_km(origin[0], origin[1], lat, lon) for lat, lon in targets]
    fallback = [(*estimate_route(s), "szacunek") for s in straight]
    coords = ";".join(f"{lon:.5f},{lat:.5f}" for lat, lon in [origin, *targets])
    try:
        payload = http_get(OSRM_TABLE_URL + coords, {"sources": "0", "annotations": "duration,distance"})
    except GeoError:
        return fallback
    if not isinstance(payload, dict) or payload.get("code") != "Ok":
        return fallback
    try:
        durations = payload["durations"][0][1:]
        distances = payload["distances"][0][1:]
    except (KeyError, IndexError, TypeError):
        return fallback
    out: list[tuple[float, float, RouteMethod]] = []
    for i, fb in enumerate(fallback):
        d, s = (durations[i] if i < len(durations) else None), (distances[i] if i < len(distances) else None)
        out.append((s / 1000, d / 60, "osrm") if d is not None and s is not None else fb)
    return out


def departure_time(day: date, arrive_by: str, duration_min: float,
                   buffer_min: int = ARRIVAL_BUFFER_MIN) -> datetime | None:
    """Godzina wyjazdu, by być na torze o ``arrive_by`` (HH:MM): czas jazdy + przerwy co 2 h + zapas."""
    m = re.match(r"^\s*([01]?\d|2[0-3])[:.]([0-5]\d)\s*$", arrive_by or "")
    if not m:
        return None
    arrive = datetime.combine(day, datetime.min.time()) + timedelta(hours=int(m.group(1)), minutes=int(m.group(2)))
    breaks = int(duration_min // BREAK_EVERY_MIN) * BREAK_MIN
    return arrive - timedelta(minutes=duration_min + breaks + buffer_min)


def format_duration(minutes: float) -> str:
    total = int(round(minutes))
    h, m = divmod(total, 60)
    return f"{h} h {m:02d} min" if h else f"{m} min"
