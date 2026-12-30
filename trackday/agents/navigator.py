"""Agent 2 - Nawigator (Location Agent).

Rola: odległość i dojazd z miejsca użytkownika na tory oraz wybór torowań w zasięgu dojazdu.

Przepływ:
    [pytanie tekstowe] -> LLM: interpretacja (NavigationQuery: zakres roli, skąd, tor, limit km / h, daty,
    godzina przyjazdu) -> geocode (Nominatim, pamięć podręczna w SQLite) -> lista torów
    -> road_table (OSRM: km drogą i czas jazdy do wszystkich torów naraz; szacunek, gdy brak OSRM)
    -> filtr limitu + godzina wyjazdu -> terminy z bazy Agenta 1 na torach w zasięgu
    -> LLM: odpowiedź (NavigationAnswer) -> walidacja liczb względem danych -> NavigationReport

Agent działa niezależnie od pozostałych: korzysta tylko ze wspólnej bazy (lista torów i terminy zebrane
wcześniej przez Poszukiwacza). Wynik (``EventRoute``: termin + km + czas jazdy) to kontrakt dla Doradcy.
"""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime, timedelta

from trackday.agents.base import BaseAgent
from trackday.agents.prompts import (
    NAV_ANSWER_SYSTEM,
    NAV_ANSWER_USER_TEMPLATE,
    NAV_PARSE_SYSTEM,
    NAV_PARSE_USER_TEMPLATE,
)
from trackday.agents.weather import WEEKDAYS, calendar, mentions_time
from trackday.config import Settings, get_settings
from trackday.llm import LLMError, StructuredLLM
from trackday.models import (
    AgentStep,
    EventRoute,
    GeoPoint,
    NavigationAnswer,
    NavigationQuery,
    NavigationReport,
    NavigatorInput,
    TrackRoute,
)
from trackday.storage.db import EventRepository
from trackday.tools import geo
from trackday.tools.dates import date_range
from trackday.tools.normalize import Track, _fold, build_tracks, default_track_defs, load_tracks, match_track
from trackday.tools.security import detect_injection, sanitize_text

MAX_QUESTION_CHARS = 2000
PARSE_MAX_TOKENS = 600
ANSWER_MAX_TOKENS = 1500
MAX_ROUTES_FOR_LLM = 12
MAX_EVENTS_FOR_LLM = 20
MAX_HIGHLIGHTS = 10     # terminy wypisane pod odpowiedzią; pozostałe są w tabeli
MAX_DATES_IN_SUMMARY = 15   # powyżej: w odpowiedzi bez listy samych terminów liczba terminów na torze
KM_TOLERANCE = 0.05     # liczba km w odpowiedzi może różnić się od danych o 5% (zaokrąglenia)

MONTHS = ["styczeń", "luty", "marzec", "kwiecień", "maj", "czerwiec", "lipiec", "sierpień", "wrzesień",
          "październik", "listopad", "grudzień"]


def month_calendar(ref: date, count: int = 12) -> str:
    """Kalendarz miesięcy z pierwszym i ostatnim dniem - model nie liczy długości miesięcy sam."""
    out = []
    y, m = ref.year, ref.month
    for _ in range(count):
        first = date(y, m, 1)
        y2, m2 = (y + 1, 1) if m == 12 else (y, m + 1)
        last = date(y2, m2, 1) - timedelta(days=1)
        out.append(f"{MONTHS[m - 1]} {y}: {first.isoformat()} - {last.isoformat()}")
        y, m = y2, m2
    return "; ".join(out)


_MONTH_RX = re.compile(r"\b(stycz|lut|mar[cz]|kwie[ct]|maj|czerw|lip|sierp|wrzes|pazdz|listop|grud)")
_MONTH_STEMS = ["stycz", "lut", "mar", "kwie", "maj", "czerw", "lip", "sierp", "wrzes", "pazdz", "listop", "grud"]


def month_range(question: str, ref: date) -> tuple[date, date] | None:
    """Jedyny miesiąc wymieniony w pytaniu -> (pierwszy, ostatni dzień) najbliższego takiego miesiąca.

    Liczone przez kod: lokalny model potrafi przepisać z kalendarza miesiąc bieżący zamiast podanego.
    Rok z pytania (np. „czerwiec 2028”) ma pierwszeństwo.
    """
    folded = _fold(question)
    found = {next(i for i, s in enumerate(_MONTH_STEMS, 1) if m.startswith(s)) for m in _MONTH_RX.findall(folded)}
    if len(found) != 1:
        return None
    month = found.pop()
    year_m = re.search(r"\b(20\d\d)\b", question)
    year = int(year_m.group(1)) if year_m else (ref.year if month >= ref.month else ref.year + 1)
    first = date(year, month, 1)
    last = (date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)) - timedelta(days=1)
    return first, last


_KM_RX = re.compile(r"\bkm\b|kilometr|\d\s*km")
_HOURS_RX = re.compile(r"godz|\d\s*h\b|minut|\bmin\b|poltor|kwadrans")
_TRACK_WORDS = ("tor", "autodrom", "automotodrom")
# pytania, na które bez miejsca startu nie da się odpowiedzieć (odległość, czas jazdy, wyjazd, zasięg)
_NEEDS_ORIGIN_RX = re.compile(r"daleko|odleg|dojaz|dojech|dojad|jedz|jecha|jazd|wyjech|wyjaz|najbliz|zasieg"
                              r"|\bkm\b|kilometr|\d\s*km|godzin|\d\s*h\b|\bmin\b|minut")


def origin_in_question(origin: str, question: str) -> bool:
    """Czy miejsce startu podane przez model występuje w pytaniu - i to nie jako część nazwy toru.

    Porównanie po 3 pierwszych literach bez polskich znaków, więc obejmuje odmianę („z Łodzi” -> „Łódź”).
    Wystąpienie tuż po słowie „tor/torze/autodrom” to nazwa toru („na Torze Poznań”), nie miejsce startu.
    """
    stem = _fold(origin)[:3]
    if not stem:
        return False
    words = _fold(question).split()
    return any(w.startswith(stem) and not (i and words[i - 1].startswith(_TRACK_WORDS))
               for i, w in enumerate(words))


_WAWA_RX = re.compile(r"\bwaw(ie|a|y|ę|e|ą|o)\b", re.I)
_WAWA_FORMS = {"a": "Warszawa", "y": "Warszawy", "ie": "Warszawie", "ę": "Warszawę", "e": "Warszawę",
               "ą": "Warszawą", "o": "Warszawo"}


def expand_wawa(text: str) -> str:
    """„z Wawy” -> „z Warszawy” (Wawa to potoczna nazwa Warszawy) - także w formularzu."""
    return _WAWA_RX.sub(lambda m: _WAWA_FORMS[m.group(1).lower()], text)


# „7 czerwca”, „7-8 czerwca”, „07.06”, „2027-06-07”
_DAY_RX = re.compile(r"\b\d{4}-(?P<im>\d\d)-(?P<id>\d\d)\b"
                     r"|(?<![\d:])\b(?P<d>\d{1,2})(?:\s*(?:-|–|i|do)\s*\d{1,2})?"
                     r"(?:\.(?P<m>\d{1,2})\b|\.?\s+(?P<name>stycz|lut|mar[cz]|kwie[ct]|maj|czerw|lip|sierp|wrze[sś]"
                     r"|pa[zź]dz|listop|grud))", re.I)


def mentioned_days(text: str) -> set[tuple[int, int]]:
    """(miesiąc, dzień) początku każdej daty wymienionej w tekście odpowiedzi modelu."""
    out = set()
    # „7-8 i 24-25 czerwca”: miesiąc podany raz dotyczy też wcześniejszych dni
    text = re.sub(r"(?<![\d:])(\d{1,2}(?:\s*[-–]\s*\d{1,2})?)(?=(?:\s*(?:,|i|oraz)\s*\d{1,2}(?:\s*[-–]\s*\d{1,2})?)+"
                  r"\s+([a-ząćęłńóśźż]{3,}))", r"\1 \2", text)
    for m in _DAY_RX.finditer(text):
        if m["im"]:
            out.add((int(m["im"]), int(m["id"])))
        elif m["m"]:
            out.add((int(m["m"]), int(m["d"])))
        else:
            stem = _fold(m["name"])
            out.add((next(i for i, s in enumerate(_MONTH_STEMS, 1) if stem.startswith(s)), int(m["d"])))
    return out


def event_days(e: EventRoute) -> str:
    """Dni wydarzenia bez roku: „21-22.06”."""
    return date_range(e.date_start, e.date_end, year=False)


def dedupe_sentences(text: str) -> str:
    """Małe modele potrafią powtórzyć całe zdania - zostawia pierwsze wystąpienie każdego."""
    seen, out = set(), []
    for s in re.split(r"(?<=[.!?])\s+", text):
        key = _fold(s)
        if key and key in seen:
            continue
        seen.add(key)
        out.append(s)
    return " ".join(out)


# słowa zadań innych agentów - bez miejsca startu (sama lista terminów) takie pytanie to cudza rola
_OTHER_ROLES = (
    (re.compile(r"wyciagn|ogloszen|post|z tekstu|z tego tekstu|z tej strony"), "Poszukiwacz Terminów",
     "wyszukiwanie i odczytywanie terminów z tekstu"),
    (re.compile(r"pogod|pada|padac|deszcz|opad|mokr|sloneczn|temperatur"), "Meteorolog", "pogoda na torze"),
    (re.compile(r"najtan|tanio|tansz|cen[aeyi]?|koszt|zl|wolne miejsc|wolnych miejsc|zapis"),
     "Strażnik Miejsc", "ceny, wolne miejsca i zapisy"),
    (re.compile(r"kupi|kupn|warto|polec|najlepsz|wybra"), "Doradca", "wybór wydarzenia i decyzja o zakupie"),
)


def other_role(question: str) -> tuple[str, str] | None:
    """(agent, zadanie), gdy pytanie bez miejsca startu dotyczy zadania innego agenta."""
    folded = _fold(question)
    for rx, agent, task in _OTHER_ROLES:
        if rx.search(folded):
            return agent, task
    return None


def plural(n: int, one: str, few: str, many: str) -> str:
    """Polska odmiana po liczebniku: 1 termin, 2 terminy, 5 terminów, 22 terminy."""
    if n == 1:
        return one
    return few if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else many


def _parse_date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def _norm_hm(value: str | None) -> str | None:
    m = re.match(r"^\s*([01]?\d|2[0-3])[:.]([0-5]\d)\s*$", value or "")
    return f"{int(m.group(1)):02d}:{m.group(2)}" if m else None


def route_line(r: TrackRoute, ref_day: date | None = None) -> str:
    """Jeden tor w tabeli dla modelu (i w podsumowaniu awaryjnym)."""
    src = "OSRM" if r.method == "osrm" else "SZACUNEK"
    parts = [f"- {r.track}{f' ({r.country})' if r.country else ''}: {r.road_km:.0f} km drogą, "
             f"{geo.format_duration(r.duration_min)} jazdy [{src}]; w linii prostej {r.straight_km:.0f} km; "
             + ("W ZASIĘGU" if r.in_range else "poza limitem")]
    if r.departure:
        day_note = "" if ref_day is None or r.departure.date() >= ref_day else " (dzień wcześniej)"
        parts.append(f"wyjazd {r.departure:%H:%M}{day_note} ({r.departure:%Y-%m-%d})")
    if r.events:
        parts.append(f"terminów w zakresie: {r.events}")
    return "; ".join(parts)


class NavigatorAgent(BaseAgent[NavigatorInput, NavigationReport]):
    name = "Nawigator (Location Agent)"
    role = "Odległość i dojazd z miejsca użytkownika na tory oraz wybór torowań w zasięgu dojazdu."

    def __init__(self, llm: StructuredLLM, settings: Settings | None = None,
                 repository: EventRepository | None = None, http_get: geo.HttpGet | None = None,
                 throttle=None):
        self.llm = llm
        self.settings = settings or get_settings()
        self.repository = repository
        self.http_get = http_get or geo.default_http_get(self.settings.user_agent, self.settings.http_timeout_s)
        self.throttle = throttle or geo._throttle
        self.cache = repository if repository is not None else geo.MemoryGeoCache()

    # ------------------------------------------------------------------ API
    def run(self, data: NavigatorInput) -> NavigationReport:
        report = NavigationReport(run_id=uuid.uuid4().hex[:8], started_at=datetime.now(), model=self.llm.model,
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

    def _step(self, report: NavigationReport, tool: str, detail: str, ok: bool = True) -> None:
        report.steps.append(AgentStep(tool=tool, detail=detail, ok=ok))

    def _run(self, data: NavigatorInput, report: NavigationReport) -> None:
        tracks = self._tracks()
        query: NavigationQuery | None = None

        # 1. Interpretacja pytania (LLM) - tylko gdy użytkownik coś napisał
        if report.question:
            if expand_wawa(report.question) != report.question:
                self._step(report, "alias", "Wawa = Warszawa.")
            query = self._interpret(report, tracks)
            if query is None:
                return
            report.query = query
            if not query.in_scope:
                report.in_scope = False
                reason = (query.out_of_scope_reason or "To pytanie nie dotyczy dojazdu na tor.").strip()
                if not reason.endswith((".", "!", "?")):
                    reason += "."  # model potrafi zwrócić samą nazwę agenta („Poszukiwacz Terminów”)
                report.message = reason + \
                    " Jestem Nawigatorem - odpowiadam tylko na pytania o odległość i dojazd na tory."
                self._step(report, "scope", "Pytanie poza zakresem roli - agent nie pobiera danych.", ok=False)
                return
        else:
            self._step(report, "input", "Brak pytania - dane z formularza.")

        # 2. Scalenie: formularz ma pierwszeństwo przed interpretacją pytania
        origin_text = expand_wawa(data.origin or (query.origin if query else None) or "") or None
        has_coords = data.origin_lat is not None and data.origin_lon is not None
        track_name = data.track or (query.track if query else None)
        report.max_km = data.max_km or (float(query.max_km) if query and query.max_km and query.max_km > 0 else None)
        report.max_hours = data.max_hours or (query.max_hours if query and query.max_hours and query.max_hours > 0
                                              else None)
        d_start = data.date_start or (_parse_date(query.date_start) if query else None)
        d_end = data.date_end or (_parse_date(query.date_end) if query and not data.date_start else None)
        if d_start and d_end and d_end < d_start:
            d_end = d_start
        report.date_start, report.date_end = d_start, d_end
        arrive_raw = data.arrive_by or (query.arrive_by if query else None)
        report.arrive_by = _norm_hm(arrive_raw)
        if arrive_raw and not report.arrive_by:
            report.warnings.append(f"Nieczytelna godzina przyjazdu „{arrive_raw}” - pominięto ją.")

        target: Track | None = None
        if track_name:
            target = match_track(track_name, tracks)
            if target is None:
                report.message = (f"Nie znam toru „{track_name}”. Znane tory: {', '.join(t.name for t in tracks)}. "
                                  f"Nowy tor można dodać w zakładce „Tory” Poszukiwacza.")
                self._step(report, "resolve_track", f"Nieznany tor: {track_name}.", ok=False)
                return
            report.target_track = target.name
            self._step(report, "resolve_track", f"{track_name} -> {target.name}.")

        if not origin_text and not has_coords:
            if self._needs_origin(report):
                report.message = ("Doprecyzuj: skąd wyjeżdżasz? Np. „Jak daleko z Łodzi na Tor Poznań?” "
                                  "albo wpisz miejsce startu w formularzu.")
                self._step(report, "input", "Brak danych: miejsce startu.", ok=False)
                return
            # „jakie torowania w czerwcu?” - lista terminów z bazy, bez liczenia dojazdu
            if report.question and (other := other_role(report.question)):
                # bez dojazdu w pytaniu nie ma nic dla Nawigatora (błąd z testów N5, N6 w serii 5)
                agent, task = other
                report.in_scope = False
                report.message = (f"To zadanie agenta „{agent}” ({task}). Jestem Nawigatorem - odpowiadam tylko na "
                                  f"pytania o odległość i dojazd na tory oraz podaję terminy torowań w zasięgu.")
                self._step(report, "scope", f"Bez miejsca startu, pytanie o: {task} - rola: {agent}.", ok=False)
                return
            self._events_only(report, target)
            return

        # 3. Narzędzia (bez LLM): geokodowanie, trasy, terminy z bazy
        if not self._locate(report, data, origin_text):
            return
        self._routes(report, [target] if target else list(tracks))
        self._events(report)

        # 4. Odpowiedź (LLM) i walidacja względem danych
        answer = self._answer(report)
        if answer is not None:
            report.answer = self._validate(report, answer)

    @staticmethod
    def _needs_origin(report: NavigationReport) -> bool:
        """Czy bez miejsca startu nie da się odpowiedzieć: limit dojazdu, godzina przyjazdu albo pytanie o dojazd."""
        if report.max_km or report.max_hours or report.arrive_by:
            return True
        return bool(report.question and _NEEDS_ORIGIN_RX.search(_fold(report.question)))

    def _events_only(self, report: NavigationReport, target: Track | None) -> None:
        """Terminy z bazy w okresie (opcjonalnie na jednym torze) - bez geokodowania i bez tras."""
        self._step(report, "input", "Bez miejsca startu - lista terminów z bazy, bez liczenia dojazdu.")
        if self.repository is None:
            report.message = "Brak bazy terminów - podaj miejsce startu, by policzyć dojazd na tory."
            self._step(report, "events_db", "Brak bazy terminów.", ok=False)
            return
        events = self.repository.list_events(date_from=report.date_start or report.reference_date,
                                             date_to=report.date_end, tracks=[target.name] if target else None,
                                             hide_missing=True)
        report.events = [EventRoute(event_id=e.id, name=e.name, date_start=e.date_start, date_end=e.date_end,
                                    track=e.track, organizer=e.organizer, url=e.url) for e in events]
        on = self._events_on(report)
        self._step(report, "events_db", f"{len(report.events)} terminów na {len(on)} torach "
                                        f"({self._dates_text(report)}).")
        period = self._period_text(report)
        n = len(report.events)
        if not report.events:
            summary = (f"W bazie nie ma torowań {period}" + (f" na torze {target.name}" if target else "")
                       + ". Uruchom Poszukiwacza Terminów, by odświeżyć listę.")
        elif target:
            summary = (f"{target.name} - torowania {period}: {n} {plural(n, 'termin', 'terminy', 'terminów')}: "
                       + ", ".join(event_days(e) for e in report.events) + ".")
        else:
            if n > MAX_DATES_IN_SUMMARY:  # długa lista: liczba terminów na torze, daty są w tabeli
                items = [f"{t} ({k})" for t, k in sorted(on, key=lambda x: -x[1])]
            else:
                items = [f"{t} ({', '.join(dict.fromkeys(event_days(e) for e in report.events if e.track == t))})"
                         for t, _ in on]
            summary = (f"Torowania {period}: {n} {plural(n, 'termin', 'terminy', 'terminów')} na {len(on)} "
                       f"{'torze' if len(on) == 1 else 'torach'}: " + "; ".join(items) + ".")
        report.answer = NavigationAnswer(
            summary=summary + " Podaj miejsce startu, by policzyć odległość i czas dojazdu.",
            highlights=[f"{event_days(e)} {e.track} - {e.name} ({e.organizer})" for e in report.events[:5]],
            tips=[], warnings=[])
        self._step(report, "summary", "Odpowiedź z danych (bez modelu - nie ma czego liczyć).")

    @staticmethod
    def _period_text(report: NavigationReport) -> str:
        if report.date_start and report.date_end and report.date_end != report.date_start:
            return f"od {report.date_start:%d.%m} do {report.date_end:%d.%m.%Y}"
        if report.date_start and report.date_end:
            return f"w dniu {report.date_start:%d.%m.%Y}"
        if report.date_start:
            return f"od {report.date_start:%d.%m.%Y}"
        return f"w nadchodzących terminach (od {report.reference_date:%d.%m.%Y})"

    def _interpret(self, report: NavigationReport, tracks: tuple[Track, ...]) -> NavigationQuery | None:
        question, notes = sanitize_text(expand_wawa(report.question), MAX_QUESTION_CHARS)
        report.warnings.extend(notes)
        if detect_injection(question):
            report.warnings.append("Pytanie zawiera polecenia skierowane do AI - potraktowane wyłącznie jako dane.")
        ref = report.reference_date
        user = NAV_PARSE_USER_TEMPLATE.format(
            reference_date=ref.isoformat(), weekday=WEEKDAYS[ref.weekday()], calendar=calendar(ref),
            months=month_calendar(ref), tracks=", ".join(t.name for t in tracks), question=question)
        try:
            res = self.llm.extract(NAV_PARSE_SYSTEM, user, NavigationQuery, max_tokens=PARSE_MAX_TOKENS)
        except LLMError as e:
            report.message = f"Nie udało się zinterpretować pytania: {e}"
            self._step(report, "llm_interpret", str(e), ok=False)
            return None
        report.input_tokens += res.input_tokens
        report.output_tokens += res.output_tokens
        q = res.parsed
        if q.in_scope and (q.date_start or q.date_end) and not mentions_time(question):
            report.warnings.append(f"Model podał daty ({q.date_start} - {q.date_end}), choć pytanie nie określa "
                                   f"terminu - pominięto je.")
            q = q.model_copy(update={"date_start": None, "date_end": None})
        if q.in_scope and (rng := month_range(question, ref)):
            first, last = rng
            ds = _parse_date(q.date_start)
            if ds is None or not (first <= ds <= last):
                # model pomylił miesiąc (np. wziął bieżący z kalendarza zamiast „czerwca”) - zakres liczy kod
                if q.date_start:
                    report.warnings.append(f"Model podał daty {q.date_start} - {q.date_end}, a pytanie dotyczy "
                                           f"{first:%m.%Y} - przyjęto cały miesiąc.")
                q = q.model_copy(update={"date_start": first.isoformat(), "date_end": last.isoformat()})
        if q.in_scope and q.max_km and not _KM_RX.search(_fold(question)):
            # np. „do 2 godzin jazdy” -> model dopisał też 120 km (błąd z testu N3)
            report.warnings.append(f"Model podał limit {q.max_km} km, choć pytanie nie mówi o kilometrach - pominięto.")
            q = q.model_copy(update={"max_km": None})
        if q.in_scope and q.max_hours and not _HOURS_RX.search(_fold(question)):
            report.warnings.append(f"Model podał limit {q.max_hours} h, choć pytanie nie mówi o czasie jazdy - "
                                   f"pominięto.")
            q = q.model_copy(update={"max_hours": None})
        if q.in_scope and q.origin and not origin_in_question(q.origin, question):
            # model „dopisał” miejsce startu, którego nie ma w pytaniu (np. Warszawę jako domyślną)
            # albo wziął miasto z nazwy toru („na Tor Poznań” -> start Poznań; błąd z testu N7)
            report.warnings.append(f"Model podał miejsce startu „{q.origin}”, którego nie ma w pytaniu "
                                   f"(poza nazwą toru) - pominięto.")
            q = q.model_copy(update={"origin": None, "missing": sorted(set(q.missing) | {"miejsce startu"})})
        elif q.origin:
            q = q.model_copy(update={"missing": [m for m in q.missing if "start" not in m.lower()]})
        if q.suspicious_instructions:
            report.warnings.append("Pytanie próbowało zmienić rolę agenta - zignorowano te polecenia.")
        self._step(report, "llm_interpret",
                   f"w zakresie: {'tak' if q.in_scope else 'nie'}; skąd: {q.origin or '-'}; tor: {q.track or '-'}; "
                   f"limit: {q.max_km or '-'} km / {q.max_hours or '-'} h; daty: {q.date_start or '-'}"
                   f"{' - ' + q.date_end if q.date_end else ''}; przyjazd: {q.arrive_by or '-'}"
                   f"{'; brakuje: ' + ', '.join(q.missing) if q.missing else ''}.")
        return q

    def _locate(self, report: NavigationReport, data: NavigatorInput, origin_text: str | None) -> bool:
        if data.origin_lat is not None and data.origin_lon is not None:
            report.origin = GeoPoint(query=origin_text or "współrzędne", name=origin_text or
                                     f"{data.origin_lat:.4f}, {data.origin_lon:.4f}",
                                     lat=data.origin_lat, lon=data.origin_lon, source="wspolrzedne")
            self._step(report, "geocode", f"Współrzędne z formularza ({data.origin_lat:.4f}, {data.origin_lon:.4f}).")
            return True
        try:
            point = geo.geocode(origin_text or "", self.http_get, self.cache, throttle=self.throttle)
        except geo.GeoError as e:
            report.message = f"Nie udało się znaleźć miejsca startu: {e}"
            self._step(report, "geocode", str(e), ok=False)
            return False
        if point is None:
            report.message = (f"Nie znalazłem miejsca „{origin_text}”. Podaj miasto (np. „Łódź”) lub pełniejszy "
                              f"adres.")
            self._step(report, "geocode", f"Brak wyniku dla „{origin_text}”.", ok=False)
            return False
        report.origin = point
        self._step(report, "geocode", f"{origin_text} -> {point.name} ({point.lat:.4f}, {point.lon:.4f}; "
                                      f"{point.source}).")
        return True

    def _routes(self, report: NavigationReport, targets: list[Track]) -> None:
        o = report.origin
        table = geo.road_table((o.lat, o.lon), [(t.lat, t.lon) for t in targets], self.http_get)
        routes = []
        for t, (km, minutes, method) in zip(targets, table):
            in_range = (report.max_km is None or km <= report.max_km) and \
                       (report.max_hours is None or minutes <= report.max_hours * 60)
            routes.append(TrackRoute(track=t.name, country=t.country, lat=t.lat, lon=t.lon,
                                     straight_km=round(geo.haversine_km(o.lat, o.lon, t.lat, t.lon), 1),
                                     road_km=round(km, 1), duration_min=round(minutes, 1), method=method,
                                     in_range=in_range))
        routes.sort(key=lambda r: r.duration_min)
        report.routes = routes
        n_est = sum(r.method == "szacunek" for r in routes)
        if n_est:
            report.warnings.append(f"Serwis tras (OSRM) nie podał trasy dla {n_est} z {len(routes)} torów - "
                                   f"odległość i czas oszacowano z linii prostej (×{geo.ROAD_FACTOR}, "
                                   f"{geo.AVG_SPEED_KMH:.0f} km/h).")
        limit = self._limit_text(report)
        self._step(report, "osrm_table" if n_est < len(routes) else "route_estimate",
                   f"{len(routes)} torów; w zasięgu ({limit}): {sum(r.in_range for r in routes)}; najbliżej: "
                   + (f"{routes[0].track} {routes[0].road_km:.0f} km" if routes else "-") + ".",
                   ok=n_est == 0)

    def _events(self, report: NavigationReport) -> None:
        in_range = {r.track: r for r in report.routes if r.in_range}
        if self.repository is None:
            report.warnings.append("Brak bazy terminów - pokazuję tylko odległości do torów.")
            events = []
        elif not in_range:
            events = []
        else:
            events = self.repository.list_events(date_from=report.date_start or report.reference_date,
                                                 date_to=report.date_end, tracks=list(in_range), hide_missing=True)
        for ev in events:
            r = in_range[ev.track]
            r.events += 1
            report.events.append(EventRoute(event_id=ev.id, name=ev.name, date_start=ev.date_start,
                                            date_end=ev.date_end, track=ev.track, organizer=ev.organizer,
                                            url=ev.url, road_km=r.road_km, duration_min=r.duration_min,
                                            method=r.method))
        # godzina wyjazdu: na pierwszy termin na torze, inaczej na początek zakresu dat / jutro
        if report.arrive_by:
            first_event = {}
            for e in report.events:
                first_event.setdefault(e.track, e.date_start)
            for r in report.routes:
                day = first_event.get(r.track) or report.date_start or report.reference_date + timedelta(days=1)
                r.departure = geo.departure_time(day, report.arrive_by, r.duration_min)
        if self.repository is not None:
            self._step(report, "events_db", f"{len(report.events)} terminów na {len(in_range)} torach w zasięgu "
                                            f"({self._dates_text(report)}).")
            if in_range and not report.events:
                report.warnings.append("W bazie nie ma terminów na torach w zasięgu w tym okresie - uruchom "
                                       "Poszukiwacza Terminów, by odświeżyć listę.")

    def _answer(self, report: NavigationReport) -> NavigationAnswer | None:
        question, _ = sanitize_text(expand_wawa(report.question), MAX_QUESTION_CHARS)
        routes = report.routes[:MAX_ROUTES_FOR_LLM]
        events = report.events[:MAX_EVENTS_FOR_LLM]
        ref_day = report.date_start or report.reference_date
        ev_lines = [f"- {e.date_start.isoformat()}{' - ' + e.date_end.isoformat() if e.date_end else ''} "
                    f"{e.track}: {e.name} ({e.organizer}); {e.road_km:.0f} km, {geo.format_duration(e.duration_min)}"
                    for e in events]
        if len(report.events) > len(events):
            ev_lines.append(f"... i {len(report.events) - len(events)} kolejnych terminów")
        user = NAV_ANSWER_USER_TEMPLATE.format(
            reference_date=report.reference_date.isoformat(),
            origin=f"{report.origin.name} ({report.origin.lat:.4f}, {report.origin.lon:.4f})",
            limits=self._limit_text(report), dates=self._dates_text(report), arrive_by=report.arrive_by or "-",
            question=question or "(brak - pytanie z formularza)",
            facts=self._facts(report),
            routes="\n".join(route_line(r, ref_day) for r in routes) or "(brak torów)",
            events="\n".join(ev_lines) or "(brak terminów w bazie)")
        try:
            res = self.llm.extract(NAV_ANSWER_SYSTEM, user, NavigationAnswer, max_tokens=ANSWER_MAX_TOKENS)
        except LLMError as e:
            report.message = f"Odległości policzone, ale model nie przygotował odpowiedzi: {e}"
            self._step(report, "llm_answer", str(e), ok=False)
            return None
        report.input_tokens += res.input_tokens
        report.output_tokens += res.output_tokens
        self._step(report, "llm_answer", f"model {res.model}: {len(res.parsed.highlights)} pozycji "
                                         f"({res.input_tokens} tok. wej.).")
        return res.parsed

    # ------------------------------------------------------------ walidacja
    def _validate(self, report: NavigationReport, a: NavigationAnswer) -> NavigationAnswer:
        """Liczby km i godziny w odpowiedzi muszą pochodzić z danych; tory poza limitem nie jako „w zasięgu”."""
        issues: list[str] = []
        km_ok = [v for r in report.routes for v in (r.road_km, r.straight_km)] + \
                ([report.max_km] if report.max_km else [])
        hm_ok = {f"{r.departure:%H:%M}" for r in report.routes if r.departure} | \
                ({report.arrive_by} if report.arrive_by else set())

        def bad_km(text: str) -> list[float]:
            vals = [float(x.replace(" ", "").replace(",", "."))
                    for x in re.findall(r"(\d[\d ]*(?:[.,]\d+)?)\s*km\b", text)]
            return [v for v in vals if not any(abs(v - ok) <= max(3.0, ok * KM_TOLERANCE) for ok in km_ok)]

        # „21.06” to dzień terminu, a nie godzina 21:06
        days_ok = {f"{d.day:02d}:{d.month:02d}" for e in report.events for d in (e.date_start, e.date_end) if d} | \
                  {f"{d.day:02d}:{d.month:02d}" for d in (report.date_start, report.date_end, report.reference_date,
                                                         *(r.departure for r in report.routes)) if d}

        def bad_hm(text: str) -> list[str]:
            found = [f"{int(h):02d}:{m}" for h, sep, m in re.findall(r"\b([01]?\d|2[0-3])([:.])([0-5]\d)\b", text)
                     if sep == ":" or f"{int(h):02d}:{m}" not in days_ok]
            return [t for t in found if t not in hm_ok]

        summary = dedupe_sentences(a.summary.strip())
        if summary != a.summary.strip():
            issues.append("Usunięto powtórzone zdania z odpowiedzi modelu.")
        summary, dropped = self._drop_false_claims(report, summary)
        if dropped:
            issues.append(f"Usunięto zdania sprzeczne z danymi ({dropped}): liczba torów w zasięgu "
                          f"albo najbliższy tor.")
        summary, partial = self._drop_partial_dates(report, summary)
        if partial:
            issues.append(f"Usunięto zdania z niepełną listą terminów lub datą spoza danych ({partial}) - komplet "
                          f"terminów wypisuje kod.")
        wrong = bad_km(summary)
        wrong_hm = bad_hm(summary)
        lead = self._lead(report)
        if wrong or wrong_hm:
            # zdania z wymyślonymi liczbami usuwamy (a nie tylko oznaczamy)
            summary = " ".join(s for s in re.split(r"(?<=[.!?])\s+", summary)
                               if not bad_km(s) and not bad_hm(s)).strip()
            issues.append("Usunięto zdania z liczbami spoza danych ("
                          + ", ".join([f"{v:.0f} km" for v in wrong] + wrong_hm) + ").")
            if len(summary) < 40 and not lead:
                summary = (summary + " " if summary else "") + "Według danych: " + self._data_summary(report)
        elif len(summary) < 40 and not lead:
            summary = (summary + " - " if summary else "") + self._data_summary(report)
            issues.append("Odpowiedź modelu była zbyt krótka - uzupełniono ją danymi.")

        out_of_range = [r.track for r in report.routes if not r.in_range]
        highlights = a.highlights
        bad_hl = [h for h in highlights if bad_km(h) or bad_hm(h)
                  or any(t in h for t in out_of_range) and "poza" not in h.lower()]
        if report.events or bad_hl or not highlights:  # terminy zawsze wypisuje kod - model potrafi któryś pominąć
            if bad_hl:
                issues.append(f"{len(bad_hl)} pozycji z listy modelu nie zgadzało się z danymi - pokazano listę "
                              f"wyliczoną przez kod.")
            highlights = self._data_highlights(report)
        tips = [t for t in a.tips if not bad_km(t) and not bad_hm(t)]
        if len(tips) < len(a.tips):
            issues.append("Usunięto wskazówki z liczbami spoza danych.")
        if lead:
            summary = lead + (" " + summary if summary else "")
        report.warnings.extend(issues)
        self._step(report, "validate", f"{len(issues)} uwag do odpowiedzi modelu.", ok=not issues)
        return a.model_copy(update={"summary": summary, "highlights": highlights, "tips": tips})

    @staticmethod
    def _drop_false_claims(report: NavigationReport, text: str) -> tuple[str, int]:
        """Usuwa zdania sprzeczne z danymi: „brak (innych) torów w zasięgu” albo zły „najbliższy” tor.

        Małe modele mylą „tory w zasięgu” z „torami, na których są terminy”.
        """
        inside = [r for r in report.routes if r.in_range]
        nearest = _fold(report.routes[0].track) if report.routes else ""
        names = [_fold(r.track) for r in report.routes]
        out, dropped = [], 0
        for sent in re.split(r"(?<=[.!?])\s+", text):
            f = _fold(sent)
            no_tracks = bool(re.search(r"\b(brak|zaden|zadnych|nie ma)\b[^.]*\btor(y|ow|u)?\b", f))
            others = bool(re.search(r"\b(innych|inne|innego)\b", f))
            false_count = no_tracks and (len(inside) > 1 if others else bool(inside))
            false_count = false_count or (bool(re.search(r"\bjedyny\b[^.]*\btor", f)) and len(inside) > 1)
            about_events = bool(re.search(r"\bnajblizs\w* termin|\bz termin", f))
            false_nearest = ("najbliz" in f and not about_events and bool(nearest) and nearest not in f
                             and any(n in f for n in names))
            if false_count or false_nearest:
                dropped += 1
                continue
            out.append(sent)
        return " ".join(out).strip(), dropped

    @staticmethod
    def _drop_partial_dates(report: NavigationReport, text: str) -> tuple[str, int]:
        """Usuwa zdania z datą spoza danych oraz takie, które wymieniają tylko część terminów (np. 2 z 4)."""
        starts = {(e.date_start.month, e.date_start.day) for e in report.events}
        known = {(d.month, d.day) for d in (report.date_start, report.date_end, report.reference_date,
                                            *(r.departure for r in report.routes)) if d}
        for e in report.events:
            n = ((e.date_end or e.date_start) - e.date_start).days
            known |= {(d.month, d.day) for d in (e.date_start + timedelta(days=i) for i in range(n + 1))}
        out, dropped = [], 0
        for sent in re.split(r"(?<=[.!?])\s+(?=[^\d\s])", text):
            f = _fold(sent)
            found = mentioned_days(sent)
            if found - known:
                dropped += 1
                continue
            days = found & starts
            if days and days != starts and re.search(r"termin|torowan|wydarze", f) \
                    and not re.search(r"najblizs|pierwsz|na przyklad|m in\b|wyja|wyje", f):
                dropped += 1
                continue
            out.append(sent)
        return " ".join(out).strip(), dropped

    @staticmethod
    def _events_on(report: NavigationReport) -> list[tuple[str, int]]:
        """Tory w zasięgu, na których są terminy, z liczbą terminów (kolejność jak w liście terminów)."""
        counts: dict[str, int] = {}
        for e in report.events:
            counts[e.track] = counts.get(e.track, 0) + 1
        return list(counts.items())

    def _facts(self, report: NavigationReport) -> str:
        """Liczby dla modelu - żeby nie mylił torów w zasięgu z torami, na których są terminy."""
        if report.target_track and report.routes:
            r = report.routes[0]
            lines = [f"- Pytanie dotyczy jednego toru: {r.track} - {r.road_km:.0f} km drogą, "
                     f"{geo.format_duration(r.duration_min)} jazdy"
                     + (f"; {'mieści się' if r.in_range else 'NIE mieści się'} w limicie {self._limit_text(report)}"
                        if report.max_km or report.max_hours else "")]
            if r.departure:
                lines.append(f"- Wyjazd: {r.departure:%Y-%m-%d %H:%M}")
            lines.append(f"- Terminy na tym torze ({self._dates_text(report)}): {len(report.events)}")
            return "\n".join(lines)
        inside = [r for r in report.routes if r.in_range]
        lines = [f"- Tory w zasięgu ({self._limit_text(report)}): {len(inside)} z {len(report.routes)}"
                 + (": " + ", ".join(r.track for r in inside) if inside else "")]
        if report.routes:
            r = report.routes[0]
            lines.append(f"- Najbliższy tor: {r.track} - {r.road_km:.0f} km, {geo.format_duration(r.duration_min)}")
        on = self._events_on(report)
        lines.append(f"- Terminy w bazie ({self._dates_text(report)}): {len(report.events)} na {len(on)} z "
                     f"{len(inside)} torów w zasięgu" + (": " + ", ".join(f"{t} ({n})" for t, n in on) if on else ""))
        return "\n".join(lines)

    def _lead(self, report: NavigationReport) -> str:
        """Pierwsze zdanie odpowiedzi z faktami liczonymi przez kod - przy pytaniu z limitem dojazdu."""
        if not report.routes or not (report.max_km or report.max_hours):
            return ""
        if report.target_track:
            return self._lead_single(report)
        inside = [r for r in report.routes if r.in_range]
        near = report.routes[0]
        near_txt = f"{near.track} - {near.road_km:.0f} km, {geo.format_duration(near.duration_min)}"
        limit = self._limit_text(report)
        if not inside:
            return f"Żaden z {len(report.routes)} torów nie mieści się w limicie {limit}; najbliżej jest {near_txt}."
        text = f"W zasięgu {limit} jest {len(inside)} z {len(report.routes)} torów (najbliżej {near_txt})."
        on = self._events_on(report)
        period = "w tym okresie" if report.date_start else "w nadchodzących terminach"
        if not on:
            text += f" Na żadnym z nich nie ma w bazie torowań {period}."
        else:
            by_track = {r.track: r for r in inside}
            items = []
            for t, n in on[:3]:
                r = by_track.get(t)
                days = ", ".join(event_days(e) for e in report.events if e.track == t)
                items.append(f"{t} ({days}" + (f"; {r.road_km:.0f} km, {geo.format_duration(r.duration_min)}"
                                               if r else "") + ")")
            more = f" i {len(on) - 3} kolejnych" if len(on) > 3 else ""
            text += (f" Torowania {period} są w bazie " + (f"tylko na {len(on)} z nich: " if len(on) < len(inside)
                                                           else f"na {len(on)} z nich: ")
                     + ", ".join(items) + more + ".")
        return text

    def _lead_single(self, report: NavigationReport) -> str:
        """Pierwsze zdanie przy pytaniu o jeden tor z limitem - bez „torów w zasięgu” i „najbliższego”."""
        r = report.routes[0]
        text = f"{r.track}: {r.road_km:.0f} km drogą, {geo.format_duration(r.duration_min)} jazdy"
        if report.max_km or report.max_hours:
            text += (" - mieści się w limicie " if r.in_range else " - poza limitem ") + self._limit_text(report)
        text += "."
        if r.departure:
            text += f" Wyjazd: {r.departure:%d.%m} o {r.departure:%H:%M}, by być na miejscu na {report.arrive_by}."
        period = self._period_text(report)
        if report.events:
            text += f" Torowania {period}: " + ", ".join(event_days(e) for e in report.events) + "."
        elif self.repository is not None and r.in_range:
            text += f" W bazie nie ma torowań na tym torze {period}."
        return text

    # ------------------------------------------------------------ teksty z danych
    @staticmethod
    def _limit_text(report: NavigationReport) -> str:
        parts = []
        if report.max_km:
            parts.append(f"do {report.max_km:.0f} km drogą")
        if report.max_hours:
            parts.append(f"do {geo.format_duration(report.max_hours * 60)} jazdy")
        return ", ".join(parts) or "bez limitu"

    @staticmethod
    def _dates_text(report: NavigationReport) -> str:
        if report.date_start and report.date_end and report.date_end != report.date_start:
            return f"{report.date_start.isoformat()} - {report.date_end.isoformat()}"
        if report.date_start:
            return report.date_start.isoformat()
        return f"wszystkie nadchodzące (od {report.reference_date.isoformat()})"

    @staticmethod
    def _data_highlights(report: NavigationReport) -> list[str]:
        if report.events:
            more = len(report.events) - MAX_HIGHLIGHTS
            return [f"{event_days(e)} {e.track} - {e.name}" + (f" ({e.organizer})" if e.organizer != e.name else "")
                    + f": {e.road_km:.0f} km, {geo.format_duration(e.duration_min)}"
                    for e in report.events[:MAX_HIGHLIGHTS]] + \
                ([f"i {more} {plural(more, 'kolejny termin', 'kolejne terminy', 'kolejnych terminów')} - w tabeli"]
                 if more > 0 else [])
        return [f"{r.track}: {r.road_km:.0f} km, {geo.format_duration(r.duration_min)}"
                + (f", wyjazd {r.departure:%H:%M}" if r.departure else "")
                + ("" if r.in_range else " (poza limitem)") for r in report.routes[:5]]

    @staticmethod
    def _data_summary(report: NavigationReport) -> str:
        inside = [r for r in report.routes if r.in_range]
        if not report.routes:
            return "brak torów do porównania."
        if not inside:
            r = report.routes[0]
            return (f"żaden tor nie mieści się w limicie; najbliżej jest {r.track} - {r.road_km:.0f} km, "
                    f"{geo.format_duration(r.duration_min)}.")
        parts = [f"{r.track} {r.road_km:.0f} km ({geo.format_duration(r.duration_min)}"
                 + (f", wyjazd {r.departure:%H:%M}" if r.departure else "") + ")" for r in inside[:3]]
        text = "w zasięgu: " + "; ".join(parts)
        if report.events:
            text += f"; terminów na tych torach: {len(report.events)}"
        return text + "."
