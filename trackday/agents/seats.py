"""Agent 4 - Strażnik Miejsc (Availability Monitor).

Rola: pilnowanie liczby wolnych miejsc na torowaniach i w ich grupach.

Przepływ:
    [pytanie tekstowe] -> LLM: interpretacja (SeatQuery: zakres roli, tor, organizator, grupa, daty, próg)
    -> terminy z bazy Agenta 1 -> check_page: aktualna liczba miejsc ze stron terminów (warianty sklepu albo opis
    przy dacie; bez modelu) -> zapis w historii -> tempo ubywania -> powiadomienia dla obserwowanych
    -> LLM: komentarz (SeatAnswer) -> walidacja względem danych -> SeatReport

Agent nie szuka nowych terminów: sprawdza tylko te, które Poszukiwacz zapisał wcześniej w bazie. Wynik
(``SeatStatus``: termin + grupa + miejsca + tempo) to kontrakt dla Doradcy.
"""

from __future__ import annotations

import re
import time
import uuid
from datetime import date, datetime
from difflib import SequenceMatcher
from typing import Callable

from trackday.agents.base import BaseAgent
from trackday.agents.navigator import _parse_date, dedupe_sentences, mentioned_days, month_calendar, plural
from trackday.agents.prompts import (
    SEAT_ANSWER_SYSTEM,
    SEAT_ANSWER_USER_TEMPLATE,
    SEAT_PARSE_SYSTEM,
    SEAT_PARSE_USER_TEMPLATE,
)
from trackday.agents.weather import WEEKDAYS, calendar, mentions_time
from trackday.config import Settings, get_settings
from trackday.llm import LLMError, StructuredLLM
from trackday.models import (
    SEAT_LABELS,
    AgentStep,
    SeatAlert,
    SeatAnswer,
    SeatInput,
    SeatQuery,
    SeatReport,
    SeatStatus,
    Source,
    TrackDayEvent,
)
from trackday.sources import is_facebook_url
from trackday.storage.db import EventRepository
from trackday.tools.dates import date_range, month_range, question_days, weekend_range
from trackday.tools.fetch import FetchError, FetchResult, fetch_source, fetch_url
from trackday.tools.normalize import (
    Track, _fold, base_source, build_tracks, default_track_defs, same_organizer, tracks_in_text)
from trackday.tools.security import detect_injection, sanitize_text
from trackday.tools.signup_page import is_signup_url
from trackday.tools.seats import (
    DEFAULT_THRESHOLD, SeatReading, alert_kind, choice_label, match_group, read_seats, seat_state, seat_trend)

MAX_QUESTION_CHARS = 2000
PARSE_MAX_TOKENS = 500
ANSWER_MAX_TOKENS = 600
MAX_PAGES = 12            # ile stron agent pobiera w jednym sprawdzeniu (uprzejmość wobec serwerów)
MAX_WATCHED_PAGES = 40    # obserwowanych nie można pominąć tylko dlatego, że są dalej w kalendarzu
MAX_ITEMS_FOR_LLM = 20
MAX_LOW_IN_LEAD = 6       # wybory z małą liczbą miejsc wymienione w odpowiedzi; pozostałe są w tabeli

PageFetcher = Callable[[TrackDayEvent], FetchResult]

# ---------------------------------------------------------------- rola: czego dotyczy pytanie (tekst po _fold)
_SEATS_RX = re.compile(r"miejsc|wyprzeda|dostepn|\bwoln|zapis|obserw|powiadom|sold out")
_OWN_RX = re.compile(_SEATS_RX.pattern + r"|\bcen[aeyi]?\b|kosztuj|ile zl|zosta[lj]|grup")
_WATCH_RX = re.compile(r"obserw|watchlist")
_EXTRACT_RX = re.compile(r"wyciagn|z (?:tego )?(?:posta|tekstu|ogloszenia)|przeszukaj|znajdz nowe")
_OTHER_ROLES = (
    (re.compile(r"pogod|padac|\bpada\b|deszcz|opad|mokr|temperatur"), "Meteorolog", "pogoda na torze"),
    (re.compile(r"daleko|odleg|dojaz|dojech|wyjech|\bkm\b|kilometr|ile sie jedzie"), "Nawigator", "dojazd na tor"),
    (re.compile(r"czy (?:warto|kupi|lepiej)|\bwarto\b|poczekac|polec|najlepsz|najtansz|ktory (?:termin )?wybra"),
     "Doradca", "wybór terminu i decyzja o zakupie"),
)
_AGENT_TASKS = {"Poszukiwacz Terminów": "wyszukiwanie i odczytywanie terminów", "Nawigator": "dojazd na tor",
                "Meteorolog": "pogoda na torze", "Doradca": "wybór terminu i decyzja o zakupie"}
# liczba miejsc i „teraz” to nie termin - bez tego model mógłby dopisać dzisiejszą datę
_NOT_TIME_RX = re.compile(r"\d+\s*(?:woln\w*\s+)?miejsc\w*|\b(?:teraz|obecnie|aktualnie)\b", re.I)

# ---------------------------------------------------------------- kontrola odpowiedzi modelu
_SEAT_COUNT_RX = re.compile(r"(?<![\d.,])(\d+)\s*(?:\w+\s+){0,2}?miejsc|miejsc\w*\s*(?:to|:|-|wynosi)?\s*(\d+)(?![\d.,])",
                            re.I)
_PRICE_RX = re.compile(r"(\d+(?:[ .]\d{3})*(?:,\d+)?)\s*(?:zł|pln|eur|€)", re.I)
_ADVICE_RX = re.compile(r"\bwarto|\bkup(?:i|n|uj|ic)?\b|kupic|zakup|pospiesz|polec|\bnajleps|zarezerw|rezerwuj|lepiej|\bzaleca|"
                        r"nie zwlekaj|\bradz")
_TREND_RX = re.compile(r"tempo|tempie|ubyw|dziennie|na dobe|na dzien|szybko")
_CHANGE_RX = re.compile(r"uby[lw]|przyby|spad|zmniejsz|zmal|wzros|zwieksz|zwolni|mniej o|wiecej o|\bbyl[oay]?\b|z \d+ (?:do|na) \d+")
_FREE_RX = re.compile(r"(?<!nie )\b(?:sa|jest|zostaly|pozostaly) (?:\w+ )?(?:woln|dostepn)")
_SOLD_RX = re.compile(r"wyprzedan|brak (?:\w+ )?miejsc|nie ma (?:juz |zadnych |wolnych )*miejsc")


def other_tasks(question: str) -> list[tuple[str, str]]:
    """(agent, zadanie) dla części pytania, które należą do innych agentów."""
    folded = _fold(question)
    return [(agent, task) for rx, agent, task in _OTHER_ROLES if rx.search(folded)]


def mentioned(name: str, question: str, any_word: bool = False) -> bool:
    """Czy nazwa podana przez model (w dowolnej odmianie) jest w pytaniu - model nie może niczego dopisać."""
    words = _fold(question).split()
    named = [w for w in _fold(name).split() if w not in ("tor", "grupa", "autodrom")]
    found = [w in words if len(w) < 3 else any(x.startswith(w[:3]) for x in words) for w in named]
    return any(found) if any_word else bool(found) and all(found)


def named_organizers(question: str, organizers: list[str], min_ratio: float = 1.0) -> list[str]:
    """Organizatorzy z bazy nazwani w pytaniu; spacje i łączniki bez znaczenia („crmoto” = „CR Moto”).

    min_ratio < 1 dopuszcza literówki - tylko do potwierdzenia nazwy, którą podał model."""
    words = _fold(question).split()
    found = []
    for o in organizers:
        name = _fold(o).replace(" ", "")
        size = len(_fold(o).split()) + 1  # nazwa bywa zapisana razem albo rozdzielona
        windows = {"".join(words[i:i + n]) for i in range(len(words)) for n in range(1, size + 1)}
        if name in windows or (min_ratio < 1 and len(name) >= 6 and any(
                SequenceMatcher(None, name, w).ratio() >= min_ratio for w in windows)):
            found.append(o)
    return found


def seats_text(n: int) -> str:
    """„1 wolne miejsce”, „2 wolne miejsca”, „5 wolnych miejsc”."""
    return f"{n} " + plural(n, "wolne miejsce", "wolne miejsca", "wolnych miejsc")


def trend_text(s: SeatStatus) -> str:
    """Zmiana liczby miejsc jednym zdaniem; pusty tekst, gdy odczytów jest za mało."""
    t = s.trend
    if t.kind == "za_malo_danych" or t.first_at is None:
        return ""
    since = f"od {t.first_at:%d.%m}"
    if t.kind == "bez_zmian":
        return f"bez zmian {since}"
    if t.kind == "przybywa":
        return f"przybyło {t.last - t.first} {since}"
    rate = f"{t.per_day:.1f}".replace(".", ",")
    return f"ubyło {t.first - t.last} {since} (ok. {rate} na dobę)" + (
        f", przy tym tempie wyprzedane ok. {t.sold_out_on:%d.%m.%Y}" if t.sold_out_on else "")


def item_label(s: SeatStatus) -> str:
    return " ".join(x for x in (date_range(s.date_start, s.date_end), s.start_time, s.track) if x) + \
        f" ({s.organizer})" + (f", {s.choice}" if s.choice else "")


def item_line(s: SeatStatus) -> str:
    """Jeden wybór: liczba miejsc, cena, zmiana i pochodzenie danych."""
    if s.seats_left is None:
        seats = "strona nie podaje liczby miejsc" + (f" (opis: „{s.note}”)" if s.note else "")
    elif s.seats_left == 0:
        seats = "wyprzedane"
    else:
        seats = seats_text(s.seats_left) + (f" z {s.seats_total}" if s.seats_total else "")
    parts = [f"{item_label(s)}: {seats}"]
    if s.price is not None:
        parts.append(f"{s.price:g} {s.currency or ''}".strip())
    if trend := trend_text(s):
        parts.append(trend)
    if s.source == "baza":
        parts.append("dane z bazy" + (f" z {s.checked_at:%d.%m.%Y}" if s.checked_at else ""))
    return "; ".join(parts)


class SeatGuardAgent(BaseAgent[SeatInput, SeatReport]):
    name = "Strażnik Miejsc (Availability Monitor)"
    role = "Pilnowanie liczby wolnych miejsc na torowaniach i powiadamianie, gdy się kończą."

    def __init__(self, llm: StructuredLLM | None, repository: EventRepository, settings: Settings | None = None,
                 fetch: PageFetcher | None = None, fetch_list: PageFetcher | None = None):
        """``llm=None`` wystarcza do sprawdzenia obserwowanych (bez pytania i bez komentarza)."""
        self.llm = llm
        self.repository = repository
        self.settings = settings or get_settings()
        self.live = fetch is None
        self.fetch = fetch or self._fetch_page
        self.fetch_list = fetch_list or (self._fetch_list if self.live else None)
        self._robots: dict = {}

    # ------------------------------------------------------------------ API
    def run(self, data: SeatInput) -> SeatReport:
        report = SeatReport(run_id=uuid.uuid4().hex[:8], started_at=datetime.now(),
                            model=self.llm.model if self.llm else "-", reference_date=data.reference_date,
                            question=data.question.strip(), threshold=data.threshold or DEFAULT_THRESHOLD)
        try:
            self._run(data, report)
        finally:
            report.finished_at = datetime.now()
        return report

    def watched_status(self) -> list[SeatStatus]:
        """Obserwowane wybory z danymi z bazy - sam podgląd: bez stron, modelu i powiadomień."""
        report = SeatReport(run_id="podglad", started_at=datetime.now(), model="-", reference_date=date.min,
                            watched_only=True)
        self._build_items(report, self._select(report, SeatInput(watched_only=True)), {})
        return report.items

    # ------------------------------------------------------------ kroki
    def _step(self, report: SeatReport, tool: str, detail: str, ok: bool = True) -> None:
        report.steps.append(AgentStep(tool=tool, detail=detail, ok=ok))

    def _run(self, data: SeatInput, report: SeatReport) -> None:
        self.repository.init_tracks(default_track_defs())
        self._known = build_tracks(self.repository.list_tracks())
        query: SeatQuery | None = None

        # 1. Interpretacja pytania (LLM) i kontrola roli
        if report.question:
            query = self._interpret(report)
            if query is None:
                return
            report.query = query
            if not query.in_scope:
                return self._refuse(report, query.other_agent)
        else:
            self._step(report, "input", "Brak pytania - dane z formularza.")

        # 2. Scalenie: formularz ma pierwszeństwo przed interpretacją pytania
        report.tracks = [data.track] if data.track else self._question_tracks(report.question)
        if query and query.track and not report.tracks:  # odmiana, której nie ma w aliasach, np. „na Moście”
            report.tracks = self._question_tracks(query.track)
        if query and query.track and not report.tracks:
            report.message = (f"Nie mam w bazie terminów na torze „{query.track}”. Tory z terminami: "
                              f"{', '.join(self.repository.distinct('track')) or 'brak'}.")
            self._step(report, "resolve_track", f"Nieznany tor: {query.track}.", ok=False)
            return
        report.organizer = data.organizer or (query.organizer if query else None)
        organizers = self.repository.distinct("organizer")
        if report.organizer and report.organizer not in organizers:
            if self._question_tracks(report.organizer):  # model wpisał tor w pole organizatora
                report.organizer = None
            else:
                report.message = (f"Nie mam w bazie terminów organizatora „{report.organizer}”. Organizatorzy z terminami: "
                                  f"{', '.join(organizers) or 'brak'}.")
                self._step(report, "resolve_organizer", f"Nieznany organizator: {report.organizer}.", ok=False)
                return
        report.group = data.group or (query.group if query else None)
        report.date_start = data.date_start or (_parse_date(query.date_start) if query else None)
        report.date_end = data.date_end or (_parse_date(query.date_end) if query and not data.date_start else None)
        if report.date_start and report.date_end and report.date_end < report.date_start:
            report.date_end = report.date_start
        if query and query.date_start and not query.date_end and not data.date_end:
            report.date_end = report.date_start  # „w sobotę” to jeden dzień
        if query and query.threshold and not data.threshold:
            report.threshold = query.threshold
        report.watched_only = data.watched_only or bool(_WATCH_RX.search(_fold(report.question)))
        if not (data.event_ids or report.tracks or report.organizer or report.date_start or report.date_end
                or report.watched_only):
            report.message = ("Doprecyzuj: o który termin chodzi? Podaj tor, organizatora albo datę, np. „Ile jest "
                              "wolnych miejsc na Torze Poznań w czerwcu?”, albo zapytaj o obserwowane terminy.")
            self._step(report, "input", "Brak danych: tor, organizator lub data.", ok=False)
            return

        # 3. Narzędzia (bez LLM)
        events = self._select(report, data)
        if not events:
            return
        fresh = self._check_pages(report, events) if data.refresh else {}
        self._build_items(report, events, fresh)
        if not report.items:
            report.message = f"W znalezionych terminach nie ma grupy „{report.group}”."
            self._step(report, "filter_group", f"Brak grupy {report.group}.", ok=False)
            return
        self._alerts(report)

        # 4. Odpowiedź: fakty wypisuje kod, model dodaje komentarz
        lead = self._lead(report)
        comment = self._comment(report) if data.comment and self.llm else None
        report.answer = self._validate(report, lead, comment)

    def _refuse(self, report: SeatReport, agent: str) -> None:
        report.in_scope = False
        who = f"To zadanie agenta „{agent}” ({_AGENT_TASKS[agent]}). " if agent in _AGENT_TASKS else \
            "To pytanie nie dotyczy dostępności miejsc. "
        report.message = who + ("Jestem Strażnikiem Miejsc - sprawdzam tylko wolne miejsca, ceny grup i obserwowane "
                                "terminy.")
        self._step(report, "scope", f"Pytanie poza zakresem roli (właściwy agent: {agent}) - bez sprawdzania stron.",
                   ok=False)

    def _question_tracks(self, question: str) -> list[str]:
        """Tory z pytania: z listy znanych oraz te spoza listy, na których są terminy w bazie."""
        if not question:
            return []
        known = {t.name for t in self._known}
        extra = []
        for name in self.repository.distinct("track"):
            if name not in known:
                folded = _fold(name)
                short = folded.split(" ", 1)[-1]
                extra.append(Track(name, "", 0.0, 0.0, tuple({folded, short})))
        return [t.name for t in tracks_in_text(question, (*self._known, *extra))]

    def _interpret(self, report: SeatReport) -> SeatQuery | None:
        question, notes = sanitize_text(report.question, MAX_QUESTION_CHARS)
        report.warnings.extend(notes)
        if detect_injection(question):
            report.warnings.append("Pytanie zawiera polecenia skierowane do AI - potraktowane wyłącznie jako dane.")
        ref = report.reference_date
        organizers = self.repository.distinct("organizer")
        user = SEAT_PARSE_USER_TEMPLATE.format(
            reference_date=ref.isoformat(), weekday=WEEKDAYS[ref.weekday()], calendar=calendar(ref),
            months=month_calendar(ref), tracks=", ".join(t.name for t in self._known),
            organizers=", ".join(organizers) or "-", question=question)
        try:
            if self.llm is None:
                raise LLMError("nie wybrano modelu językowego.")
            res = self.llm.extract(SEAT_PARSE_SYSTEM, user, SeatQuery, max_tokens=PARSE_MAX_TOKENS)
        except LLMError as e:
            report.message = f"Nie udało się zinterpretować pytania: {e}"
            self._step(report, "llm_interpret", str(e), ok=False)
            return None
        report.input_tokens += res.input_tokens
        report.output_tokens += res.output_tokens
        q = self._check_scope(report, res.parsed, question)
        if q.suspicious_instructions:
            report.warnings.append("Pytanie próbowało zmienić rolę agenta - zignorowano te polecenia.")
        if q.in_scope:
            q = self._check_query(report, q, question, organizers)
        self._step(report, "llm_interpret",
                   f"w zakresie: {'tak' if q.in_scope else 'nie (' + q.other_agent + ')'}; tor: {q.track or '-'}; "
                   f"organizator: {q.organizer or '-'}; grupa: {q.group or '-'}; daty: {q.date_start or '-'}"
                   f"{' - ' + q.date_end if q.date_end else ''}; próg: {q.threshold or '-'}.")
        return q

    @staticmethod
    def _check_scope(report: SeatReport, q: SeatQuery, question: str) -> SeatQuery:
        """Rozdzielenie ról pilnowane przez kod: oczywiste przypadki nie zależą od decyzji modelu."""
        folded = _fold(question)
        others = other_tasks(question)
        if q.suspicious_instructions or detect_injection(question):
            q = q.model_copy(update={"other_agent": "żaden"})  # próba zmiany roli to nie zadanie innego agenta
        if _EXTRACT_RX.search(folded):
            return q.model_copy(update={"in_scope": False, "other_agent": "Poszukiwacz Terminów"})
        if others and not _SEATS_RX.search(folded):
            return q.model_copy(update={"in_scope": False, "other_agent": others[0][0]})
        if q.in_scope and not _OWN_RX.search(folded):
            return q.model_copy(update={"in_scope": False})
        if not q.in_scope and re.search(r"woln\w* miejsc|wyprzeda|ile (?:jest )?(?:jeszcze )?miejsc", folded) \
                and not detect_injection(question):
            report.warnings.append("Model uznał pytanie za spoza roli, choć dotyczy ono wolnych miejsc - sprawdzono je.")
            q = q.model_copy(update={"in_scope": True, "other_agent": "żaden"})
        if q.in_scope:
            report.warnings += [f"Pominięto część pytania: {task} - to rola agenta „{agent}”." for agent, task in others]
        return q

    @staticmethod
    def _check_query(report: SeatReport, q: SeatQuery, question: str, organizers: list[str]) -> SeatQuery:
        """Model nie może dopisać niczego, czego nie ma w pytaniu; daty liczy kod, gdy tylko się da."""
        upd: dict = {}
        found = named_organizers(question, organizers)
        if not found and q.organizer:  # literówka: model podał organizatora z bazy, a w pytaniu jest podobna nazwa
            found = [o for o in named_organizers(question, organizers, min_ratio=0.85) if same_organizer(o, q.organizer)]
        for name, label in (("track", "tor"), ("organizer", "organizatora"), ("group", "grupę")):
            value = getattr(q, name)
            if value and _fold(value) in ("", "null", "none", "brak"):  # mały model wpisuje „null” jako tekst
                upd[name] = None
            elif name == "organizer" and found:
                continue
            elif value and not mentioned(value, question, any_word=name != "group"):  # „Brno”, „w Karliku”
                report.warnings.append(f"Model podał {label} „{value}”, choć nie ma tego w pytaniu - pominięto.")
                upd[name] = None
        if found:
            upd["organizer"] = found[0]
            if len(found) > 1:
                report.warnings.append(f"Agent sprawdza jednego organizatora naraz - pokazano {found[0]}, "
                                       f"pominięto: {', '.join(found[1:])}.")
        elif q.organizer and "organizer" not in upd:  # np. „Karlik” zamiast „Karlik Events”
            # nieznany zostaje w zapytaniu: _run odpowie, że go nie ma, zamiast pokazać terminy innych
            upd["organizer"] = next((o for o in organizers if same_organizer(o, q.organizer)), q.organizer)
        if q.threshold is not None and not (1 <= q.threshold <= 100
                                            and re.search(rf"(?<!\d){q.threshold}\s+(?:\w+\s+)?miejsc", question)):
            upd["threshold"] = None
        ref = report.reference_date
        if days := question_days(question, ref) or month_range(question, ref) or weekend_range(question, ref):
            upd |= {"date_start": days[0].isoformat(), "date_end": days[1].isoformat()}
        elif (q.date_start or q.date_end) and not mentions_time(_NOT_TIME_RX.sub(" ", question)):
            report.warnings.append(f"Model podał daty ({q.date_start} - {q.date_end}), choć pytanie nie określa "
                                   f"terminu - pominięto je.")
            upd |= {"date_start": None, "date_end": None}
        return q.model_copy(update=upd)

    def _select(self, report: SeatReport, data: SeatInput) -> list[TrackDayEvent]:
        """Terminy z bazy Poszukiwacza pasujące do pytania albo formularza."""
        self._watched = {(w.event_id, w.choice): w for w in self.repository.list_watched()}
        events = self.repository.list_events(
            date_from=report.date_start or report.reference_date, date_to=report.date_end,
            tracks=report.tracks or None, organizers=[report.organizer] if report.organizer else None,
            hide_missing=not (data.event_ids or report.watched_only))
        if data.event_ids:
            events = [e for e in events if e.id in data.event_ids]
        if report.watched_only:
            ids = {event_id for event_id, _ in self._watched}
            events = [e for e in events if e.id in ids]
        self._step(report, "events_db", f"{len(events)} terminów z bazy pasuje do zapytania.", ok=bool(events))
        if not events:
            report.message = ("Nie obserwujesz żadnego nadchodzącego terminu, który pasuje do zapytania. Wyszukaj termin "
                              "i wybierz „Obserwuj”." if report.watched_only else
                              "W bazie nie ma nadchodzących terminów, które pasują do zapytania. Uruchom Poszukiwacza "
                              "Terminów, by odświeżyć listę.")
        return events

    # ------------------------------------------------------------ odczyt stron
    def _source(self, e: TrackDayEvent) -> Source | None:
        return next((s for s in self.repository.list_sources() if s.id == base_source(e.source_id)), None)

    def _fetch_page(self, e: TrackDayEvent) -> FetchResult:
        """Strona terminu; dla źródeł przykładowych - plik lokalny (ich adresy nie istnieją)."""
        src = self._source(e)
        if src and src.url.startswith("sample://"):
            return fetch_source(src, self.settings)
        if is_facebook_url(e.url):
            raise FetchError("Facebook nie pozwala na automatyczne sprawdzanie.")
        return fetch_url(e.url, self.settings, self._robots)

    def _fetch_list(self, e: TrackDayEvent) -> FetchResult:
        """Lista terminów organizatora - gdy link terminu prowadzi np. do opisu toru, bez jego daty."""
        src = self._source(e)
        if src is None or is_facebook_url(src.url):
            raise FetchError("brak listy terminów organizatora")
        return fetch_url(src.url, self.settings, self._robots)

    def _check_pages(self, report: SeatReport, events: list[TrackDayEvent]) -> dict[str, SeatReading]:
        """Aktualna dostępność: strona terminu, a gdy nie ma na niej tej daty - lista organizatora. Każdy adres
        jest pobierany raz, z przerwą między stronami."""
        pages: dict[str, FetchResult | FetchError] = {}
        fresh: dict[str, SeatReading] = {}
        skipped = 0
        limit = MAX_WATCHED_PAGES if report.watched_only else MAX_PAGES
        failed: list[str] = []
        if report.watched_only:  # gdy obserwowanych jest więcej niż limit, kolejne sprawdzenie obejmie pominięte
            seen = {e.id: max((t for t, _ in self.repository.choice_history(e.id)), default=datetime.min) for e in events}
            events = sorted(events, key=lambda e: seen[e.id])

        def list_url(e: TrackDayEvent) -> str:
            src = self._source(e)
            return src.url if src else f"lista:{base_source(e.source_id)}"

        def load(key: str, get: PageFetcher, e: TrackDayEvent) -> FetchResult | FetchError | None:
            if key not in pages:
                if len(pages) >= limit:
                    return None
                if pages and self.live:
                    time.sleep(self.settings.crawl_delay_s)
                try:
                    pages[key] = get(e)
                except FetchError as err:
                    pages[key] = err
            return pages[key]

        for e in events:
            day = f"{date_range(e.date_start, e.date_end)} {e.track}"
            tries = [(e.url, self.fetch)]
            if self.fetch_list and is_signup_url(e.url):  # formularza zapisu nie wolno pobierać; miejsca są na liście
                tries = [(list_url(e), self.fetch_list)]
            elif self.fetch_list and not e.variants:  # liczbę miejsc w grupach podaje tylko strona terminu
                tries.append((list_url(e), self.fetch_list))
            reading, problem = SeatReading(), ""
            for key, get in tries:
                page = load(key, get, e)
                if page is None:
                    problem = problem or "limit"
                    break
                if isinstance(page, FetchError):
                    problem = problem or str(page)
                    continue
                reading = read_seats(page.content, e, report.reference_date, self._known, page.final_url)
                if reading.found:
                    break
                problem = "nie znaleziono tego terminu na stronie"
            if not reading.found:
                if problem == "limit":
                    skipped += 1
                else:
                    failed.append(f"{day}: {problem}")
                continue
            if reading.seats_left is None and not reading.variants and not reading.note and e.seats_left is not None:
                failed.append(f"{day}: strona nie podaje teraz liczby miejsc")
                continue
            fresh[e.id] = reading
            self.repository.record_seats(
                e.id, reading.seats_left, reading.variants, reading.seats_total,
                e.availability_note if reading.variants else
                reading.note or (e.availability_note if reading.seats_left is None else None))
        report.pages_checked = sum(isinstance(p, FetchResult) for p in pages.values())
        if failed:
            report.warnings.append("Nie sprawdzono na stronie (pokazano dane z bazy): " + "; ".join(failed[:5])
                                   + (f" i {len(failed) - 5} innych" if len(failed) > 5 else "") + ".")
        if skipped:
            report.warnings.append(f"Agent pobiera najwyżej {limit} stron naraz - dla {skipped} terminów pokazano "
                                   + ("dane z bazy. Sprawdź ponownie - agent zacznie od najdawniej sprawdzanych."
                                      if report.watched_only else
                                      "dane z bazy. Zawęź pytanie, by sprawdzić je na bieżąco."))
        self._step(report, "check_page", f"Pobrano {report.pages_checked} z {len(pages)} stron; odczytano {len(fresh)} "
                                         f"z {len(events)} terminów.", ok=not failed and not skipped)
        return fresh

    def _build_items(self, report: SeatReport, events: list[TrackDayEvent], fresh: dict[str, SeatReading]) -> None:
        """Jeden wiersz na wybór (sesja × grupa), a gdy strona nie ma wariantów - na termin."""
        no_split = 0
        for old in events:
            e = self.repository.get_event(old.id) or old
            rows: list[dict] = [{"choice": choice_label(v), "seats_left": v.seats_left, "price": v.price,
                                 "currency": v.currency, "note": v.availability_note} for v in e.variants]
            watched = {c for event_id, c in self._watched if event_id == e.id}
            if report.group and rows:
                rows = [r for r in rows if match_group(report.group, r["choice"])]
            elif report.group:
                if e.groups and not any(match_group(report.group, g) for g in e.groups):
                    continue
                no_split += 1
            whole = {"choice": "", "seats_left": e.seats_left, "seats_total": e.seats_total, "price": e.price,
                     "currency": e.currency, "note": e.availability_note}
            if not e.variants:
                rows = [whole]
            elif report.watched_only and not report.group:  # dokładnie to, co użytkownik obserwuje
                rows = [r for r in [whole, *rows] if r["choice"] in watched]
            for r in rows:
                history = self.repository.choice_history(e.id, r["choice"])
                trend = seat_trend(history, e.date_start)
                w = self._watched.get((e.id, r["choice"]))
                limit = w.threshold if w and report.watched_only else report.threshold
                report.items.append(SeatStatus(
                    event_id=e.id, name=e.name, date_start=e.date_start, date_end=e.date_end, start_time=e.start_time,
                    track=e.track, organizer=e.organizer, url=e.url, state=seat_state(r["seats_left"], limit),
                    source="strona" if e.id in fresh else "baza", watched=w is not None, trend=trend,
                    checked_at=history[-1][0] if history else e.last_seen, **r))
        if no_split:
            report.warnings.append(f"Strona nie podaje miejsc osobno dla grup - dla {no_split} "
                                   f"{plural(no_split, 'terminu', 'terminów', 'terminów')} pokazano cały termin.")
        self._step(report, "analyze", f"{len(report.items)} wyborów; " + ", ".join(
            f"{SEAT_LABELS[k]}: {n}" for k, n in self._counts(report).items() if n) + ".")

    def _alerts(self, report: SeatReport) -> None:
        """Powiadomienia dla obserwowanych ze sprawdzonych terminów. Porównanie z ostatnim sprawdzeniem Strażnika,
        żeby to samo zdarzenie nie wracało przy każdym uruchomieniu."""
        ids = {i.event_id for i in report.items}
        for (event_id, choice), w in self._watched.items():
            e = self.repository.get_event(event_id) if event_id in ids else None
            if e is None:
                continue
            seats, note = (e.seats_left, e.availability_note) if not choice else next(
                ((v.seats_left, v.availability_note) for v in e.variants if choice_label(v) == choice), (None, None))
            if seats is None:  # np. CR Moto: zamiast liczby „50% or more booked”
                if note is None:
                    continue
                if note != w.last_note and (w.last_note or w.last_seats is not None):
                    report.alerts.append(self.repository.add_alert(SeatAlert(
                        event_id=event_id, choice=choice, kind="opis", threshold=w.threshold, note=note)))
                self.repository.set_watch_seats(event_id, choice, None, note)
                continue
            if kind := alert_kind(w.last_seats, seats, w.threshold):
                report.alerts.append(self.repository.add_alert(SeatAlert(
                    event_id=event_id, choice=choice, kind=kind, seats_left=seats, threshold=w.threshold)))
            self.repository.set_watch_seats(event_id, choice, seats, note)
        if self._watched:
            self._step(report, "alerts", f"Nowe powiadomienia: {len(report.alerts)}.")

    # ------------------------------------------------------------ odpowiedź
    @staticmethod
    def _counts(report: SeatReport) -> dict[str, int]:
        return {k: sum(i.state == k for i in report.items) for k in SEAT_LABELS}

    def _lead(self, report: SeatReport) -> str:
        """Najważniejsze fakty pisze kod - model nie może ich przekręcić."""
        items = report.items
        if len(items) == 1:
            return item_line(items[0]) + "."
        n_ev = len({i.event_id for i in items})
        c = self._counts(report)
        text = f"{n_ev} {plural(n_ev, 'termin', 'terminy', 'terminów')}"
        if len(items) != n_ev:
            text += f", {len(items)} {plural(len(items), 'wybór', 'wybory', 'wyborów')} (sesja × grupa)"
        free = c["wolne"] + c["malo"]
        # same terminy bez liczby: „wolne miejsca: 0” brzmiałoby jak wyprzedane
        parts = [f"wolne miejsca: {free}"] if free or not c["brak_danych"] else []
        if c["malo"]:
            parts[0] += f" (w tym mniej niż {report.threshold}: {c['malo']})" if not report.watched_only else \
                f" (w tym poniżej progu: {c['malo']})"
        if c["wyprzedane"]:
            parts.append(f"wyprzedane: {c['wyprzedane']}")
        if c["brak_danych"]:
            parts.append(f"bez podanej liczby miejsc: {c['brak_danych']}")
        text = f"{text} - {', '.join(parts)}."
        low = [f"{date_range(i.date_start, i.date_end, year=False)} {i.track}" + (f", {i.choice}" if i.choice else "")
               + f" ({i.seats_left})" for i in items if i.state == "malo"]
        if low:
            text += f" Mało miejsc: {'; '.join(low[:MAX_LOW_IN_LEAD])}" + (
                f" i {len(low) - MAX_LOW_IN_LEAD} kolejnych" if len(low) > MAX_LOW_IN_LEAD else "") + "."
        # bez liczby, ale z opisem na stronie, np. „50% or more booked”
        notes = [f"{date_range(i.date_start, i.date_end, year=False)} {i.track} „{i.note}”"
                 for i in items if i.state == "brak_danych" and i.note]
        if notes:
            text += f" Opis na stronie: {'; '.join(notes[:MAX_LOW_IN_LEAD])}" + (
                f" i {len(notes) - MAX_LOW_IN_LEAD} kolejnych" if len(notes) > MAX_LOW_IN_LEAD else "") + "."
        return text

    def _comment(self, report: SeatReport) -> SeatAnswer | None:
        question, _ = sanitize_text(report.question, MAX_QUESTION_CHARS)
        items = report.items[:MAX_ITEMS_FOR_LLM]
        lines = [f"- [{SEAT_LABELS[i.state]}] {item_line(i)}" for i in items]
        if len(report.items) > len(items):
            lines.append(f"... i {len(report.items) - len(items)} kolejnych")
        user = SEAT_ANSWER_USER_TEMPLATE.format(
            reference_date=report.reference_date.isoformat(), threshold=report.threshold,
            question=question or "(brak - dane z formularza)", facts=self._lead(report), items="\n".join(lines))
        try:
            res = self.llm.extract(SEAT_ANSWER_SYSTEM, user, SeatAnswer, max_tokens=ANSWER_MAX_TOKENS)
        except LLMError as e:
            report.warnings.append(f"Model nie przygotował komentarza: {e}")
            self._step(report, "llm_answer", str(e), ok=False)
            return None
        report.input_tokens += res.input_tokens
        report.output_tokens += res.output_tokens
        self._step(report, "llm_answer", f"model {res.model} ({res.input_tokens} tok. wej.).")
        return res.parsed

    def _validate(self, report: SeatReport, lead: str, comment: SeatAnswer | None) -> SeatAnswer:
        """Z komentarza modelu zostają tylko zdania zgodne z danymi i z rolą."""
        if comment is None:
            return SeatAnswer(summary=lead, warnings=[])
        kept, reasons = [], []
        for sentence in re.split(r"(?<=[.!?])\s+(?=[A-ZĄĆĘŁŃÓŚŹŻ„])", dedupe_sentences(comment.summary.strip())):
            if reason := self._problem(report, sentence):
                reasons.append(reason)
            elif sentence:
                kept.append(sentence)
        warnings = [w for w in comment.warnings[:2] if not self._problem(report, w)]
        if reasons:
            report.warnings.append(f"Usunięto zdania modelu ({len(reasons)}): {', '.join(dict.fromkeys(reasons))}.")
        self._step(report, "validate", f"{len(reasons)} zdań usuniętych z komentarza modelu.", ok=not reasons)
        return SeatAnswer(summary=" ".join([lead, *kept]), warnings=warnings)

    @staticmethod
    def _problem(report: SeatReport, sentence: str) -> str | None:
        """Powód usunięcia zdania albo None. Zdanie o konkretnej grupie lub torze jest porównywane tylko z nimi."""
        folded = _fold(sentence)
        if _ADVICE_RX.search(folded):
            return "porada zakupowa (rola Doradcy)"
        items = report.items
        days = mentioned_days(sentence)
        known_days = {(d.month, d.day) for i in items for d in (
            i.date_start, i.date_end, i.trend.sold_out_on, i.trend.first_at, i.checked_at) if d}
        known_days |= {(d.month, d.day) for d in (report.date_start, report.date_end, report.reference_date) if d}
        if days - known_days:
            return "data spoza danych"
        free = [i.date_start for i in items if i.state in ("wolne", "malo")]
        if days and free and "najbliz" in folded and (min(free).month, min(free).day) not in days:
            return "błędnie wskazany najbliższy termin"
        # „żółta”, „Silesia” - zawężenie do wierszy, o których mówi zdanie
        for key in (lambda i: i.choice, lambda i: i.track):
            named = [i for i in items if any(len(w) >= 4 and re.search(rf"\b{w[:4]}", folded)
                                             for w in _fold(key(i)).split()[:6]
                                             if w not in ("sesja", "autodrom", "grupa"))]
            items = named or items
        on_day = [i for i in items if (i.date_start.month, i.date_start.day) in days]
        items = on_day or items
        seats = [i.seats_left for i in items if i.seats_left is not None]
        allowed = {*seats, sum(seats), report.threshold, *(i.seats_total for i in items)}
        if _CHANGE_RX.search(folded):  # „ubyło 7 miejsc” tak, ale „pozostaje 7 miejsc” już nie
            allowed |= {t for i in items if i.trend.first is not None for t in (
                i.trend.first, abs(i.trend.first - i.trend.last))}
        counts = {int(a or b) for a, b in _SEAT_COUNT_RX.findall(sentence)}
        if counts - allowed:
            return "liczba miejsc spoza danych"
        prices = {float(re.sub(r"[ .](?=\d{3})", "", p).replace(",", ".")) for p in _PRICE_RX.findall(sentence)}
        if prices - {i.price for i in items}:
            return "cena spoza danych"
        if _FREE_RX.search(folded) and all(i.state == "brak_danych" for i in items):
            return "strona nie podaje liczby miejsc"
        if _SOLD_RX.search(folded) and not any(i.state == "wyprzedane" or i.trend.sold_out_on for i in items):
            if not re.search(r"\bzad(?:en|ne|na)\b|nie (?:jest|sa|zostal)", folded):
                return "zdanie o wyprzedaniu niezgodne z danymi"
        if _TREND_RX.search(folded) and not any(i.trend.per_day for i in items):
            return "tempo bez danych"
        return None
