"""Narzędzia Nawigatora: odległość, geokodowanie, trasy OSRM, godzina wyjazdu.

Bez sieci - HTTP podmienione atrapą.
"""

from datetime import date, datetime

import pytest

from trackday.models import GeoPoint
from trackday.storage.db import EventRepository
from trackday.tools import geo

WARSZAWA = (52.2297, 21.0122)
POZNAN_TOR = (52.4176, 16.8089)
SLOMCZYN = (51.9445, 21.1167)


def no_throttle() -> None:
    pass


class FakeHttp:
    def __init__(self, responses: dict[str, object] | None = None, error: bool = False):
        self.responses = responses or {}
        self.error = error
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, url: str, params: dict) -> object:
        self.calls.append((url, params))
        if self.error:
            raise geo.GeoError("brak sieci")
        for prefix, payload in self.responses.items():
            if url.startswith(prefix):
                return payload
        raise AssertionError(f"nieoczekiwany URL {url}")


# ---------------------------------------------------------------- odległość
def test_haversine_warszawa_poznan():
    km = geo.haversine_km(*WARSZAWA, *POZNAN_TOR)
    assert 285 < km < 295  # ~290 km w linii prostej


def test_haversine_zero_and_symmetry():
    assert geo.haversine_km(*WARSZAWA, *WARSZAWA) == 0
    assert geo.haversine_km(*WARSZAWA, *SLOMCZYN) == pytest.approx(geo.haversine_km(*SLOMCZYN, *WARSZAWA))


def test_estimate_route():
    km, minutes = geo.estimate_route(100)
    assert km == pytest.approx(130)
    assert minutes == pytest.approx(130 / 80 * 60)


# ---------------------------------------------------------------- geokodowanie
def test_geocode_nominatim_and_cache():
    http = FakeHttp({geo.NOMINATIM_URL: [{"lat": "52.2297", "lon": "21.0122", "display_name": "Warszawa, Polska"}]})
    cache = geo.MemoryGeoCache()
    p = geo.geocode("Warszawa", http, cache, throttle=no_throttle)
    assert p and p.source == "nominatim" and p.name == "Warszawa, Polska" and p.lat == pytest.approx(52.2297)
    assert http.calls[0][1]["q"] == "Warszawa"
    # drugie zapytanie (inna wielkość liter, spacje) - z pamięci podręcznej, bez HTTP
    assert geo.geocode("  warszawa ", http, cache, throttle=no_throttle) == p
    assert len(http.calls) == 1


def test_geocode_not_found():
    assert geo.geocode("Xyzzyqq", FakeHttp({geo.NOMINATIM_URL: []}), throttle=no_throttle) is None


def test_geocode_coordinates_without_http():
    http = FakeHttp()
    p = geo.geocode("52.1, 21.5", http, throttle=no_throttle)
    assert p and p.source == "wspolrzedne" and (p.lat, p.lon) == (52.1, 21.5)
    assert http.calls == []


def test_parse_coords_rejects_out_of_range():
    assert geo.parse_coords("95.0, 21.0") is None
    assert geo.parse_coords("Łódź") is None


def test_geocode_cache_in_sqlite():
    repo = EventRepository(":memory:")
    point = GeoPoint(query="Łódź", name="Łódź, Polska", lat=51.76, lon=19.46, source="nominatim")
    repo.save_geocode(point)
    assert repo.get_geocode("ŁÓDŹ ") == point
    assert repo.get_geocode("Kraków") is None


# ---------------------------------------------------------------- trasy
def test_road_table_osrm():
    http = FakeHttp({geo.OSRM_TABLE_URL: {"code": "Ok", "durations": [[0, 10800, 1800]],
                                          "distances": [[0, 310000, 40000]]}})
    res = geo.road_table(WARSZAWA, [POZNAN_TOR, SLOMCZYN], http)
    assert res == [(310.0, 180.0, "osrm"), (40.0, 30.0, "osrm")]
    url = http.calls[0][0]
    assert url.endswith("21.01220,52.22970;16.80890,52.41760;21.11670,51.94450")  # lon,lat


def test_road_table_unreachable_target_falls_back():
    http = FakeHttp({geo.OSRM_TABLE_URL: {"code": "Ok", "durations": [[0, None]], "distances": [[0, None]]}})
    (km, minutes, method), = geo.road_table(WARSZAWA, [POZNAN_TOR], http)
    assert method == "szacunek" and km == pytest.approx(geo.haversine_km(*WARSZAWA, *POZNAN_TOR) * 1.3)


def test_road_table_network_error_falls_back():
    res = geo.road_table(WARSZAWA, [POZNAN_TOR, SLOMCZYN], FakeHttp(error=True))
    assert [m for *_, m in res] == ["szacunek", "szacunek"]


def test_road_table_empty():
    assert geo.road_table(WARSZAWA, [], FakeHttp()) == []


# ---------------------------------------------------------------- wyjazd
def test_departure_time_with_breaks_and_buffer():
    # 3 h 10 min jazdy -> 1 przerwa (15 min) + 30 min zapasu => wyjazd 3:55 przed 8:00 = 4:05
    dep = geo.departure_time(date(2027, 6, 12), "08:00", 190)
    assert dep == datetime(2027, 6, 12, 4, 5)


def test_departure_time_previous_day():
    dep = geo.departure_time(date(2027, 6, 12), "7:30", 7 * 60)  # 7 h + 3 przerwy + zapas
    assert dep == datetime(2027, 6, 11, 23, 15)


def test_departure_time_invalid():
    assert geo.departure_time(date(2027, 6, 12), "rano", 60) is None


def test_format_duration():
    assert geo.format_duration(190) == "3 h 10 min"
    assert geo.format_duration(45) == "45 min"
