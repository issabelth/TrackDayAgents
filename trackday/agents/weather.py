"""Agent 3 - Meteorolog (Weather Agent).

Rola: ocena pogody i warunków do jazdy na torze w konkretnym terminie, z rozbiciem na godziny.

Przepływ:
    [pytanie tekstowe] -> LLM: interpretacja (WeatherQuery: zakres roli, tor, daty, godziny)
    -> resolve_track (lista torów) -> choose_basis (prognoza / historia / statystyka)
    -> Open-Meteo: fetch_hours + analyze_day  albo  climate_stats
    -> LLM: ocena (WeatherAssessment) -> walidacja oceny względem danych -> WeatherReport

Agent działa niezależnie od Agenta 1: tor i termin podaje użytkownik (pytanie lub formularz,
ewentualnie wybierając wydarzenie z bazy). Wynik ma typowany format, który w docelowym systemie
przyjmie Agent 5 (Doradca).
"""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime, timedelta

from trackday.agents.base import BaseAgent
from trackday.agents.prompts import (
    WEATHER_ASSESS_SYSTEM,
    WEATHER_ASSESS_USER_TEMPLATE,
    WEATHER_PARSE_SYSTEM,
    WEATHER_PARSE_USER_TEMPLATE,
)
from trackday.config import Settings, get_settings
from trackday.llm import LLMError, StructuredLLM
from trackday.models import (
    PATTERN_LABELS,
    AgentStep,
    ClimateStats,
    DayAssessment,
    TimeWindow,
    DayWeather,
    WeatherAssessment,
    WeatherInput,
    WeatherQuery,
    WeatherReport,
)
from trackday.storage.db import EventRepository
from trackday.tools import geo
from trackday.tools import weather as wx
from trackday.tools.dates import month_range, period_label, question_days, weekend_range
from trackday.tools.normalize import Track, _fold, build_tracks, default_track_defs, load_tracks, match_track, \
    tracks_in_text
from trackday.tools.security import detect_injection, sanitize_text

MAX_DAYS = 4
CITY_RADIUS_KM = 30  # tor „w mieście”: do tylu km w linii prostej od jego środka
MAX_QUESTION_CHARS = 2000
# Limity długości odpowiedzi: bez nich model lokalny potrafi „zapętlić się” w generowaniu JSON
PARSE_MAX_TOKENS = 600
ASSESS_MAX_TOKENS = 3000
WEEKDAYS = ["poniedziałek", "wtorek", "środa", "czwartek", "piątek", "sobota", "niedziela"]
VERDICT_RANK = {"dobre": 0, "dobre_z_zastrzezeniami": 1, "ryzykowne": 2, "nie_oplaca_sie": 3}


# Określenia czasu w pytaniu (cyfry, dni tygodnia, miesiące, „jutro”, „weekend”...) - tylko wtedy model może
# podać datę. Chroni przed zgadywaniem („Jak zwykle jest z pogodą?” -> model wpisywał jutrzejszą datę).
_TIME_HINT_RX = re.compile(
    r"\d|jutr|pojutr|dzi[sś]|dzisiaj|teraz|weekend|tydzie|tygodni|"
    r"poniedzia|wtor|[sś]rod|czwart|pi[aą]t|sobot|niedziel|"
    r"stycz|lut|marc|marz|kwie|maj|czerw|lip|sierp|wrze[sś]|pa[zź]dziern|listopad|grud", re.I)


_WEATHER_RX = re.compile(r"pogod|pada|opad|deszcz|burz|such[oy]|mokr|temperatur|ciep[lł]|zimn|upa[lł]|wiatr|wia[lć]|"
                         r"s[lł]o[nń][cn]|[sś]nieg|stopni|warunk", re.I)


def mentions_time(question: str) -> bool:
    return bool(_TIME_HINT_RX.search(question))


def calendar(ref: date, days: int = 14) -> str:
    """Kalendarz najbliższych dni dla modelu - małe modele mylą się, licząc dni tygodnia."""
    labels = {0: "dziś", 1: "jutro", 2: "pojutrze"}
    return "; ".join(f"{WEEKDAYS[d.weekday()]} {d.isoformat()}" + (f" ({labels[i]})" if i in labels else "")
                     for i, d in enumerate(ref + timedelta(days=k) for k in range(days)))


def climate_verdict(c: ClimateStats) -> str:
    """Ocena bazowa dla statystyki (do porównania z oceną modelu)."""
    if c.rainy_day_pct <= 20 and (c.avg_tmax or 0) >= 15:
        verdict = "dobre"
    elif c.rainy_day_pct <= 40:
        verdict = "dobre_z_zastrzezeniami"
    elif c.rainy_day_pct <= 60:
        verdict = "ryzykowne"
    else:
        verdict = "nie_oplaca_sie"
    if c.avg_tmax is not None and c.avg_tmax < 12 and verdict in ("dobre", "dobre_z_zastrzezeniami"):
        verdict = "ryzykowne"  # zimny asfalt przez większość dnia
    return verdict


def fallback_windows(dw: DayWeather) -> list[TimeWindow]:
    """Przedziały wyliczone przez kod - gdy model nie podał poprawnych."""
    surf = {"sucha": "sucho", "wilgotna": "tor wilgotny", "mokra": "tor mokry"}
    out = []
    for s in dw.segments:
        hrs = [h for h in dw.hours if s.start <= h.time < s.end]
        rain = sum(h.precip_mm for h in hrs)
        temps = [h.temp_c for h in hrs if h.temp_c is not None]
        temp = f", {min(temps):.0f}-{max(temps):.0f}°C" if temps else ""
        out.append(TimeWindow(start=f"{s.start:%H:%M}", end=f"{s.end:%H:%M}", surface=s.surface, ride=s.ride,
                              comment=f"{surf[s.surface]}{temp}" + (f", opad {rain:.1f} mm" if rain else "")
                                      + " (z danych)"))
    return out


def _parse_date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


_HM_RX = re.compile(r"\b([01]?\d|2[0-4])[:.]([0-5]\d)\b")


def _parse_hm(value: str | None, day: date, last: bool = False) -> datetime | None:
    """'HH:MM' -> datetime danego dnia ('24:00' -> północ następnego dnia).

    Małe modele wpisują czasem cały przedział w jedno pole („08:00-09:00”) - wtedy bierzemy pierwszą
    godzinę (początek przedziału) albo ostatnią (``last=True``, koniec przedziału).
    """
    found = _HM_RX.findall(value or "")
    if not found:
        return None
    hh, mm = (int(x) for x in found[-1 if last else 0])
    if not (0 <= hh <= 24 and 0 <= mm < 60):
        return None
    return datetime.combine(day, datetime.min.time()) + timedelta(hours=hh, minutes=mm)


def confidence_cap(basis: str, lead_days: int) -> float:
    if basis == "statystyka":
        return 0.4
    if basis == "historia":
        return 0.95
    if lead_days <= 2:
        return 0.9
    return 0.75 if lead_days <= wx.RELIABLE_HOURLY_DAYS else 0.6


class WeatherAgent(BaseAgent[WeatherInput, WeatherReport]):
    name = "Meteorolog (Weather Agent)"
    role = "Ocena pogody i warunków do jazdy na torze w konkretnym terminie, z rozbiciem na godziny."

    def __init__(self, llm: StructuredLLM, settings: Settings | None = None,
                 repository: EventRepository | None = None, http_get: wx.HttpGet | None = None,
                 geo_http_get: geo.HttpGet | None = None):
        self.llm = llm
        self.settings = settings or get_settings()
        self.repository = repository
        # własne http_get (testy) bez geo_http_get = bez wyszukiwania miast w sieci
        self.geo_http_get = geo_http_get or (
            None if http_get else geo.default_http_get(self.settings.user_agent, self.settings.http_timeout_s))
        self.http_get = http_get or wx.default_http_get(self.settings.user_agent, self.settings.http_timeout_s)

    # ------------------------------------------------------------------ API
    def run(self, data: WeatherInput) -> WeatherReport:
        report = WeatherReport(run_id=uuid.uuid4().hex[:8], started_at=datetime.now(), model=self.llm.model,
                               reference_date=data.reference_date, question=data.question.strip())
        try:
            self._run(data, report)
        finally:
            report.finished_at = datetime.now()
        return report

    # ------------------------------------------------------------ kroki
    def _tracks(self) -> tuple[Track, ...]:
        if self.repository is not None:
            self.repository.init_tracks(default_track_defs())
            return build_tracks(self.repository.list_tracks())
        return load_tracks()

    def _step(self, report: WeatherReport, tool: str, detail: str, ok: bool = True) -> None:
        report.steps.append(AgentStep(tool=tool, detail=detail, ok=ok))

    def _run(self, data: WeatherInput, report: WeatherReport) -> None:
        tracks = self._tracks()
        query: WeatherQuery | None = None

        # 1. Interpretacja pytania (LLM) - tylko gdy użytkownik coś napisał
        if report.question:
            query = self._interpret(report, tracks)
            if query is None:
                return
            report.query = query
            if not query.in_scope:
                report.in_scope = False
                report.message = (query.out_of_scope_reason or "To pytanie nie dotyczy pogody na torze.") + \
                    " Jestem Meteorologiem - oceniam tylko pogodę i warunki do jazdy na torze."
                self._step(report, "scope", "Pytanie poza zakresem roli - agent nie pobiera danych.", ok=False)
                return
        else:
            self._step(report, "input", "Brak pytania - tor i termin z formularza.")

        # 2. Scalenie: formularz ma pierwszeństwo przed interpretacją pytania
        track_name = data.track or (query.track if query else None)
        d_start = data.date_start or (_parse_date(query.date_start) if query else None)
        d_end = data.date_end or (_parse_date(query.date_end) if query and not data.date_start else None)
        start_h = data.start_hour if data.start_hour is not None else (query.start_hour if query else None)
        end_h = data.end_hour if data.end_hour is not None else (query.end_hour if query else None)

        missing = []
        if not track_name:
            missing.append("tor")
        if d_start is None:
            missing.append("data")
        if missing:
            report.message = (f"Doprecyzuj: brakuje {' i '.join(missing)}. Np. „Jaka pogoda na Torze Poznań "
                              f"14 czerwca?” albo wybierz tor i datę w formularzu.")
            self._step(report, "input", f"Brak danych: {', '.join(missing)}.", ok=False)
            return

        track = match_track(track_name, tracks)
        near = ""
        if track is None and not data.track:
            track, near = self._track_near_city(report, track_name, tracks)
        if track is None:
            report.message = (f"Nie znam toru „{track_name}”.{near} Znane tory: {', '.join(t.name for t in tracks)}. "
                              f"Nowy tor można dodać w zakładce „Tory”.")
            self._step(report, "resolve_track", f"Nieznany tor: {track_name}.", ok=False)
            return
        report.track, report.lat, report.lon = track.name, track.lat, track.lon
        self._step(report, "resolve_track", f"{track_name} -> {track.name} ({track.lat:.4f}, {track.lon:.4f}).")

        d_end = d_end if d_end and d_end >= d_start else d_start
        report.whole_month = (not data.date_start and query is not None
                              and period_label(d_start, d_end)[0].isalpha())
        if not report.whole_month and (d_end - d_start).days + 1 > MAX_DAYS:
            d_end = d_start + timedelta(days=MAX_DAYS - 1)
            report.warnings.append(f"Sprawdzam maksymalnie {MAX_DAYS} dni (do {d_end.isoformat()}).")
        report.date_start, report.date_end = d_start, d_end
        start_h = wx.DEFAULT_RIDE_START if start_h is None else start_h
        end_h = wx.DEFAULT_RIDE_END if end_h is None else end_h
        if end_h <= start_h:
            report.warnings.append(f"Nieprawidłowe godziny jazdy ({start_h}-{end_h}) - przyjmuję "
                                   f"{wx.DEFAULT_RIDE_START}-{wx.DEFAULT_RIDE_END}.")
            start_h, end_h = wx.DEFAULT_RIDE_START, wx.DEFAULT_RIDE_END

        # 3. Dane pogodowe (narzędzia, bez LLM)
        if not self._collect_weather(report, start_h, end_h):
            return

        # 4. Ocena (LLM) i walidacja względem danych
        assessment = self._assess(report, data.event_name)
        if assessment is not None:
            report.assessment = self._validate(report, assessment)

    def _track_near_city(self, report: WeatherReport, city: str,
                         tracks: tuple[Track, ...]) -> tuple[Track | None, str]:
        """Miasto z pytania -> najbliższy znany tor w promieniu CITY_RADIUS_KM (oraz dopisek do komunikatu)."""
        if self.geo_http_get is None or not tracks:
            return None, ""
        try:
            point = geo.geocode(city, self.geo_http_get, self.repository)
        except geo.GeoError as e:
            self._step(report, "geocode", str(e), ok=False)
            return None, ""
        if point is None:
            self._step(report, "geocode", f"Brak wyniku dla „{city}”.", ok=False)
            return None, ""
        ranked = sorted(((geo.haversine_km(point.lat, point.lon, t.lat, t.lon), t) for t in tracks),
                        key=lambda x: x[0])
        km, nearest = ranked[0]
        self._step(report, "geocode", f"{city} -> {point.name}; najbliższy tor: {nearest.name}, {km:.0f} km.")
        if km > CITY_RADIUS_KM:
            return None, (f" W promieniu {CITY_RADIUS_KM} km od tego miejsca też nie ma znanego toru - najbliższy to "
                          f"{nearest.name} ({km:.0f} km w linii prostej).")
        others = [t.name for d, t in ranked[1:] if d <= CITY_RADIUS_KM]
        report.warnings.append(f"„{city}”: przyjęto najbliższy tor {nearest.name} ({km:.0f} km w linii prostej)."
                               + (f" W pobliżu są też: {', '.join(others)}." if others else ""))
        return nearest, ""

    def _interpret(self, report: WeatherReport, tracks: tuple[Track, ...]) -> WeatherQuery | None:
        question, notes = sanitize_text(report.question, MAX_QUESTION_CHARS)
        question = geo.expand_wawa(question)
        report.warnings.extend(notes)
        injected = detect_injection(question)
        if injected:
            report.warnings.append("Pytanie zawiera polecenia skierowane do AI - potraktowane wyłącznie jako dane.")
        ref = report.reference_date
        user = WEATHER_PARSE_USER_TEMPLATE.format(
            reference_date=ref.isoformat(), weekday=WEEKDAYS[ref.weekday()], calendar=calendar(ref),
            tracks=", ".join(t.name for t in tracks), question=question)
        try:
            res = self.llm.extract(WEATHER_PARSE_SYSTEM, user, WeatherQuery, max_tokens=PARSE_MAX_TOKENS)
        except LLMError as e:
            report.message = f"Nie udało się zinterpretować pytania: {e}"
            self._step(report, "llm_interpret", str(e), ok=False)
            return None
        report.input_tokens += res.input_tokens
        report.output_tokens += res.output_tokens
        q = self._facts_from_question(report, res.parsed, question, tracks, bool(injected))
        if q.in_scope and q.date_start and not mentions_time(question):
            report.warnings.append(f"Model podał datę {q.date_start}, choć pytanie nie określa terminu - pominięto ją.")
            q = q.model_copy(update={"date_start": None, "date_end": None,
                                     "missing": sorted(set(q.missing) | {"data"})})
        if q.suspicious_instructions:
            report.warnings.append("Pytanie próbowało zmienić rolę agenta - zignorowano te polecenia.")
        self._step(report, "llm_interpret",
                   f"w zakresie: {'tak' if q.in_scope else 'nie'}; tor: {q.track or '-'}; daty: "
                   f"{q.date_start or '-'}{' - ' + q.date_end if q.date_end else ''}"
                   f"{'; brakuje: ' + ', '.join(q.missing) if q.missing else ''}.")
        return q

    def _facts_from_question(self, report: WeatherReport, q: WeatherQuery, question: str,
                             tracks: tuple[Track, ...], injected: bool) -> WeatherQuery:
        """Tor i daty zapisane wprost w pytaniu czyta kod - lokalny model potrafi je zgubić („brakuje data”)
        albo uznać pytanie o pogodę w mieście czy miesiącu za obce."""
        named = tracks_in_text(question, tracks)
        folded = _fold(question).split()
        # miasto musi być w pytaniu (porównanie po 3 literach, bez odmiany) - inaczej model je dopisał
        city = q.city if q.city and any(w.startswith(_fold(q.city)[:3]) for w in folded) else None
        place = named[0].name if named else city
        if (not q.in_scope and place and _WEATHER_RX.search(question)
                and not injected and not q.suspicious_instructions):
            q = q.model_copy(update={"in_scope": True, "out_of_scope_reason": None})
            self._step(report, "scope", f"Model uznał pytanie za obce, ale dotyczy pogody w miejscu: {place} - "
                                        f"agent odpowiada.")
        if not q.in_scope:
            return q
        upd: dict = {}
        if len(named) == 1:
            upd["track"] = named[0].name
        elif len(named) > 1:
            known = match_track(q.track or "", tracks)
            chosen = known if known in named else named[0]
            upd["track"] = chosen.name
            report.warnings.append(f"Pytanie wymienia kilka torów - sprawdzam {chosen.name}. O pozostałe zapytaj "
                                   f"osobno.")
        elif city and (not q.track or not any(w.startswith(_fold(q.track)[:3]) for w in folded)):
            upd["track"] = city  # tor w tym mieście (lub najbliższy) znajdzie _track_near_city
        period = (question_days(question, report.reference_date) or month_range(question, report.reference_date)
                  or weekend_range(question, report.reference_date))
        # „7 i 24 czerwca”: osobne dni - zostaje wybór modelu, o ile podał datę
        if period and not (q.date_start and re.search(r"\d\s*(?:i|oraz|,)\s*\d", question)
                           and question_days(question, report.reference_date) is None):
            upd["date_start"], upd["date_end"] = period[0].isoformat(), period[1].isoformat()
        q = q.model_copy(update=upd)
        have = ({"tor"} if q.track else set()) | ({"data"} if q.date_start else set())
        return q.model_copy(update={"missing": [m for m in q.missing if m not in have]})

    def _collect_weather(self, report: WeatherReport, start_h: int, end_h: int) -> bool:
        ref = report.reference_date
        if report.whole_month:
            return self._collect_month(report, start_h, end_h)
        days = [report.date_start + timedelta(days=i) for i in range((report.date_end - report.date_start).days + 1)]
        bases = {d: wx.choose_basis(d, ref) for d in days}
        if len(set(bases.values())) > 1:
            # np. pierwszy dzień w zasięgu prognozy, drugi już nie - całość jako statystyka byłaby myląca
            report.warnings.append("Część dni jest poza zasięgiem prognozy - dla nich podano statystykę.")
        report.data_basis = bases[days[0]]
        try:
            hourly_days = [d for d in days if bases[d] != "statystyka"]
            if hourly_days:
                basis = bases[hourly_days[0]]
                hours = wx.fetch_hours(report.lat, report.lon, hourly_days[0], hourly_days[-1], basis,
                                       http_get=self.http_get)
                for d in hourly_days:
                    report.days.append(wx.analyze_day(hours, d, bases[d], ref, start_h, end_h))
                self._step(report, "open_meteo",
                           f"{'Prognoza' if basis == 'prognoza' else 'Archiwum'} godzinowa: {len(hours)} h; "
                           + "; ".join(f"{d.day:%d.%m} {d.pattern}" for d in report.days) + ".")
            for d in days:
                if bases[d] == "statystyka":
                    c = wx.climate_stats(report.lat, report.lon, d, start_h, end_h, today=ref,
                                         http_get=self.http_get)
                    report.climate.append(c)
                    self._step(report, "open_meteo_climate",
                               f"{d:%d.%m}: statystyka z lat {c.years[0]}-{c.years[-1]} ({c.samples} dni), "
                               f"deszcz w {c.rainy_day_pct:.0f}% dni.")
        except wx.WeatherError as e:
            report.message = str(e)
            self._step(report, "open_meteo", str(e), ok=False)
            return False
        if report.data_basis == "statystyka":
            report.warnings.append(f"Termin jest dalej niż {wx.FORECAST_DAYS} dni - prognozy jeszcze nie ma, "
                                   f"pokazuję statystykę z poprzednich lat (to nie jest prognoza).")
        return True

    def _collect_month(self, report: WeatherReport, start_h: int, end_h: int) -> bool:
        """Pytanie o cały miesiąc: jak bywało w tym miesiącu przez ostatnie lata."""
        ref, label = report.reference_date, period_label(report.date_start, report.date_end)
        report.data_basis = "statystyka"
        try:
            c = wx.climate_stats(report.lat, report.lon, report.date_start, start_h, end_h, today=ref,
                                 http_get=self.http_get, day_end=report.date_end)
        except wx.WeatherError as e:
            report.message = str(e)
            self._step(report, "open_meteo_climate", str(e), ok=False)
            return False
        report.climate.append(c)
        self._step(report, "open_meteo_climate", f"{label}: statystyka z lat {c.years[0]}-{c.years[-1]} "
                                                 f"({c.samples} dni), deszcz w {c.rainy_day_pct:.0f}% dni.")
        report.warnings.append("Pytanie dotyczy całego miesiąca - pokazuję statystykę z poprzednich lat (to nie jest "
                               f"prognoza). Prognozę godzinową sprawdzisz dla konkretnego dnia, do {wx.FORECAST_DAYS} "
                               "dni naprzód.")
        return True

    def _assess(self, report: WeatherReport, event_name: str | None) -> WeatherAssessment | None:
        weather = "\n\n".join([wx.format_day_for_llm(d) for d in report.days]
                              + [wx.format_climate_for_llm(c) for c in report.climate])
        question, _ = sanitize_text(report.question, MAX_QUESTION_CHARS)
        basis = {"prognoza": "prognoza", "historia": "dane historyczne", "statystyka": "STATYSTYKA (nie prognoza)",
                 "brak_danych": "brak"}[report.data_basis]
        user = WEATHER_ASSESS_USER_TEMPLATE.format(
            reference_date=report.reference_date.isoformat(), track=report.track, lat=report.lat, lon=report.lon,
            event=event_name or "-", data_basis=basis, question=question or "(brak - ocena ogólna)",
            weather=weather)
        try:
            res = self.llm.extract(WEATHER_ASSESS_SYSTEM, user, WeatherAssessment, max_tokens=ASSESS_MAX_TOKENS)
        except LLMError as e:
            report.message = f"Dane pogodowe pobrane, ale model nie przygotował oceny: {e}"
            self._step(report, "llm_assess", str(e), ok=False)
            return None
        report.input_tokens += res.input_tokens
        report.output_tokens += res.output_tokens
        self._step(report, "llm_assess", f"model {res.model}: ocena {len(res.parsed.days)} dni "
                                         f"({res.input_tokens} tok. wej.).")
        return res.parsed

    # ------------------------------------------------------------ walidacja
    def _validate(self, report: WeatherReport, a: WeatherAssessment) -> WeatherAssessment:
        """Sprawdza ocenę modelu z danymi: godziny, nawierzchnia, pewność, tryb statystyki."""
        by_day: dict[date, DayWeather] = {d.day: d for d in report.days}
        stat_days = {c.day for c in report.climate}
        issues: list[str] = []
        penalty = 0.0
        kept: list[DayAssessment] = []
        if report.whole_month and a.days:  # jedna ocena na miesiąc, niezależnie od daty wpisanej przez model
            a = a.model_copy(update={"days": [a.days[0].model_copy(update={"date": report.date_start.isoformat()})]})
        for da in a.days:
            day = _parse_date(da.date)
            if day is None or (day not in by_day and day not in stat_days):
                issues.append(f"Model ocenił dzień spoza zapytania ({da.date}) - pominięto.")
                continue
            if day in stat_days:
                if da.time_windows or da.best_window or da.leave_by:
                    issues.append(f"{da.date}: usunięto godziny podane przez model - to statystyka, nie prognoza.")
                base = climate_verdict(next(c for c in report.climate if c.day == day))
                if da.verdict in VERDICT_RANK and abs(VERDICT_RANK[da.verdict] - VERDICT_RANK[base]) >= 2:
                    issues.append(f"{da.date}: ocena modelu ({da.verdict}) nie pasuje do statystyki "
                                  f"(wynika z niej: {base}).")
                    penalty += 0.15
                kept.append(da.model_copy(update={"time_windows": [], "best_window": None, "leave_by": None}))
                continue
            dw = by_day[day]
            p, msgs, coverage = self._check_windows(da, dw)
            penalty += p
            issues.extend(msgs)
            fixed = da
            if dw.hours and coverage < 0.5:
                fixed = fixed.model_copy(update={"time_windows": fallback_windows(dw)})
                issues.append(f"{da.date}: przedziały modelu były niepełne lub nieczytelne - "
                              f"pokazano przedziały wyliczone z danych.")
            if dw.leave_by and not da.leave_by:
                fixed = fixed.model_copy(update={"leave_by": dw.leave_by.strftime("%H:%M")})
                issues.append(f"{da.date}: uzupełniono „spakuj się do {fixed.leave_by}” z danych (silne opady).")
            if da.leave_by and _parse_hm(da.leave_by, day) is None:
                fixed = fixed.model_copy(update={"leave_by": None})
            if (da.verdict in VERDICT_RANK and dw.verdict in VERDICT_RANK
                    and abs(VERDICT_RANK[da.verdict] - VERDICT_RANK[dw.verdict]) >= 2):
                issues.append(f"{da.date}: ocena modelu ({da.verdict}) mocno różni się od wyliczonej "
                              f"z danych ({dw.verdict}).")
                penalty += 0.15
            kept.append(fixed)
        evaluated = {_parse_date(k.date) for k in kept}
        for day in list(by_day) + sorted(stat_days):
            if day not in evaluated:
                issues.append(f"Model nie ocenił dnia {day.isoformat()} - zobacz dane godzinowe.")

        lead = min((d.lead_days for d in report.days), default=99)
        cap = confidence_cap(report.data_basis, lead)
        conf = max(0.1, min(a.confidence, cap) - penalty)
        if conf < a.confidence:
            self._step(report, "validate", f"Pewność {a.confidence:.2f} -> {conf:.2f} "
                                           f"(limit dla źródła danych {cap:.2f}, kara {penalty:.2f}).")
        summary = a.summary.strip()
        if len(summary) < 40:  # małe modele potrafią zwrócić jedno słowo
            parts = [f"{d.day:%d.%m}: {PATTERN_LABELS[d.pattern].lower()}"
                     + (f", spakuj się do {d.leave_by:%H:%M}" if d.leave_by else "") for d in report.days]
            parts += [f"{period_label(c.day, c.day_end) if c.day_end else format(c.day, '%d.%m')}: statystycznie deszcz w {c.rainy_day_pct:.0f}% dni, średnio do "
                      f"{c.avg_tmax:.0f}°C" for c in report.climate if c.avg_tmax is not None]
            summary = (summary + " - " if summary else "") + "; ".join(parts) + "."
            issues.append("Podsumowanie modelu było zbyt krótkie - uzupełniono je danymi.")
        report.warnings.extend(issues)
        self._step(report, "validate", f"{len(kept)} dni po walidacji, {len(issues)} uwag.", ok=not penalty)
        return a.model_copy(update={"days": kept, "confidence": round(conf, 2), "summary": summary})

    @staticmethod
    def _check_windows(da: DayAssessment, dw: DayWeather) -> tuple[float, list[str], float]:
        """Okna godzinowe modelu vs godziny z danych. Zwraca (kara do pewności, uwagi, pokrycie godzin 0-1)."""
        issues: list[str] = []
        conflicts = 0
        hours = {h.time: h for h in dw.hours}
        covered: set[datetime] = set()
        for tw in da.time_windows:
            start, end = _parse_hm(tw.start, dw.day), _parse_hm(tw.end, dw.day, last=True)
            if start is None or end is None or end <= start:
                issues.append(f"{da.date}: nieczytelny przedział {tw.start}-{tw.end}.")
                conflicts += 1
                continue
            # zapis w jednolitym formacie (np. „08:00-09:00” / „09:00-10:00” -> 08:00 / 10:00)
            tw.start = f"{start:%H:%M}"
            tw.end = "24:00" if end.date() > dw.day else f"{end:%H:%M}"
            t = start.replace(minute=0)
            while t < end:
                h = hours.get(t)
                if h is not None:
                    covered.add(t)
                    if tw.surface == "sucha" and h.precip_mm >= wx.RAIN_MM:
                        issues.append(f"{da.date} {t:%H:%M}: model podał suchą nawierzchnię, a w danych "
                                      f"jest opad {h.precip_mm:.1f} mm.")
                        conflicts += 1
                    elif tw.ride == "tak" and h.ride == "nie":
                        issues.append(f"{da.date} {t:%H:%M}: model zaleca jazdę, a dane wskazują „nie” "
                                      f"(opad {h.precip_mm:.1f} mm, porywy {h.gust_kmh or 0:.0f} km/h).")
                        conflicts += 1
                t += timedelta(hours=1)
        if dw.hours and da.time_windows:
            gaps = [h.time for h in dw.hours if h.time not in covered]
            if gaps:
                issues.append(f"{da.date}: przedziały modelu nie obejmują godzin "
                              + ", ".join(f"{t:%H:%M}" for t in gaps[:5]) + ("…" if len(gaps) > 5 else "") + ".")
        elif dw.hours and not da.time_windows:
            conflicts += 1
        coverage = len(covered) / len(dw.hours) if dw.hours else 1.0
        return min(0.5, 0.15 * conflicts), issues, coverage
