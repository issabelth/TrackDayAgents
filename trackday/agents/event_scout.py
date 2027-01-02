"""Agent 1 - Poszukiwacz Terminów (Event Scout).

Rola: zbieranie informacji o torowaniach ze stron organizatorów.

Przepływ dla każdego źródła:
    fetch_source -> [tryb podstron: find_detail_links -> fetch_detail dla każdej podstrony]
    -> html_to_text (+ extract_variants: warianty sesja × grupa ze sklepu) -> detect_injection -> sanitize -> (chunking)
    -> LLM (structured output: ExtractionResult) -> sprawdzenie dat, miejsc i cen ze stroną (PageDates)
    (strona zapisów z kalendarzem i kartami: read_signup_page zamiast modelu)
    -> walidacja/normalizacja -> TrackDayEvent -> [drugie czytanie: daty ze strony, których model nie zwrócił]
Na końcu: deduplikacja między źródłami i (opcjonalnie) zapis do SQLite.
"""

from __future__ import annotations

import re
import time
import uuid
from datetime import date, datetime
from urllib.parse import urljoin

from pydantic import BaseModel, Field, ValidationError

from trackday.agents.base import BaseAgent
from trackday.agents.prompts import (
    EVENT_SCOUT_REREAD_TEMPLATE, EVENT_SCOUT_SYSTEM, EVENT_SCOUT_USER_TEMPLATE, MANUAL_IMPORT_USER_TEMPLATE)
from trackday.config import Settings, get_settings
from trackday.llm import LLMError, StructuredLLM
from trackday.models import (
    AgentStep,
    EventVariant,
    ExtractedEvent,
    ExtractionResult,
    ScoutReport,
    Source,
    SourceReport,
    TrackDayEvent,
)
from trackday.sources import is_facebook_url
from trackday.storage.db import EventRepository
from trackday.tools.fetch import FetchError, fetch_source, fetch_url
from trackday.tools.images import PreparedImage
from trackday.tools.html_clean import extract_links, html_to_text, split_into_chunks
from trackday.tools.normalize import (
    ISSUE_FOREIGN_PRICE, ISSUE_NOISE_PRICE, ISSUE_ONE_DAY, ISSUE_UNKNOWN_TRACK, build_tracks, deduplicate,
    default_track_defs, event_id, match_track)
from trackday.tools.page_dates import (
    PageDate, PageDates, is_sold_out, lowest_price, number_used_otherwise, price_in_block)
from trackday.tools.signup_page import SignupPage, read_signup_page
from trackday.tools.variants import extract_variants
from trackday.tools.security import detect_injection, same_site, sanitize_text, wrap_untrusted

# Ile pominiętych terminów jednego źródła agent czyta drugi raz (każdy to osobne zapytanie do modelu)
MAX_REREAD = 15

# Przybliżone kursy do przeliczeń w PoC (do zastąpienia API kursów walut).
FX_TO_PLN = {"PLN": 1.0, "EUR": 4.30, "CZK": 0.17, "HUF": 0.011}


_TIME_RX = re.compile(r"(?<![\d.])([01]?\d|2[0-3])[.:]([0-5]\d)(?![\d.])")
_TIME_HINT_RX = re.compile(r"(?:godz\.?|godzina|start|o)\s*([01]?\d|2[0-3])[.:]([0-5]\d)(?![\d.])", re.I)


_URL_RX = re.compile(r"https?://[^\s<>\"'()\[\]]+")


def single_url(text: str | None) -> str | None:
    """Jedyny adres http(s) w tekście (bez końcowej interpunkcji) albo None, gdy linków jest 0 lub kilka."""
    urls = {u.rstrip(".,;:!?") for u in _URL_RX.findall(text or "")}
    return urls.pop() if len(urls) == 1 else None


def _parse_time(text: str | None, require_hint: bool = False) -> str | None:
    """'13.30' / 'godz. 13:30' -> '13:30'. Z nazwy wydarzenia tylko po słowie 'godz.' (żeby nie brać dat)."""
    if not text:
        return None
    m = (_TIME_HINT_RX if require_hint else _TIME_RX).search(text)
    return f"{int(m.group(1)):02d}:{m.group(2)}" if m else None


class ScoutInput(BaseModel):
    sources: list[Source] = Field(default_factory=list)
    pasted_text: str | None = None
    reference_date: date = Field(default_factory=date.today)


class EventScoutAgent(BaseAgent[ScoutInput, ScoutReport]):
    name = "Poszukiwacz Terminów (Event Scout)"
    role = "Zbieranie informacji o torowaniach ze stron organizatorów."

    def __init__(self, llm: StructuredLLM, settings: Settings | None = None,
                 repository: EventRepository | None = None):
        self.llm = llm
        self.settings = settings or get_settings()
        self.repository = repository

    # ------------------------------------------------------------------ API
    def run(self, data: ScoutInput) -> ScoutReport:
        report = ScoutReport(
            run_id=uuid.uuid4().hex[:8],
            started_at=datetime.now(),
            model=self.llm.model,
            reference_date=data.reference_date,
        )
        # Lista znanych torów: z bazy (edytowana w zakładce „Tory”), a bez bazy - z data/tracks.json
        self._tracks = None
        if self.repository is not None:
            self.repository.init_tracks(default_track_defs())
            self._tracks = build_tracks(self.repository.list_tracks())
        sources = [s for s in data.sources if s.enabled]
        if data.pasted_text and data.pasted_text.strip():
            sources.append(Source(id="pasted", name="Tekst wklejony przez użytkownika", url="text://pasted",
                                  kind="text"))
        if not sources:
            report.steps.append(AgentStep(tool="agent", detail="Brak źródeł do przeszukania.", ok=False))
            report.finished_at = datetime.now()
            return report

        all_events: list[TrackDayEvent] = []
        for src in sources:
            src_report, events = self._process_source(src, data, report)
            report.sources.append(src_report)
            all_events.extend(events)

        own = {s.id: s.organizer for s in sources if s.organizer}
        report.events, report.duplicates_removed = deduplicate(all_events, own)
        report.steps.append(AgentStep(
            tool="deduplicate",
            detail=f"{len(all_events)} wydarzeń -> {len(report.events)} po usunięciu "
                   f"{report.duplicates_removed} duplikatów."))

        if self.repository is not None:
            saved = self.repository.save_run(report)
            report.steps.append(AgentStep(
                tool="sqlite", detail=f"Zapisano w bazie: {saved.added} nowych terminów, {saved.updated} "
                                      f"zaktualizowanych (już zapisanych u tego samego organizatora)."
                                      + (f" Pominięto usunięte przez użytkownika: {saved.skipped}."
                                         if saved.skipped else "")))
        report.finished_at = datetime.now()
        return report

    def import_manual(self, src: Source, *, images: list[PreparedImage] | None = None, text: str | None = None,
                      track: str | None = None, reference_date: date | None = None) -> ScoutReport:
        """Terminy dodane ręcznie przez użytkownika: zrzuty ekranu (np. kalendarz z Facebooka) i/lub wklejony
        opis wydarzenia. ``track`` - tor wybrany przez użytkownika (dotyczy wszystkich terminów).

        Zwraca raport z terminami do przejrzenia - NIE zapisuje ich w bazie (robi to UI po akceptacji).
        Terminy mają ``source_id = "manual:<id źródła>"``, więc automatyczne przeszukanie strony ich nie usuwa.
        """
        ref = reference_date or date.today()
        images = images or []
        report = ScoutReport(run_id="manual-" + uuid.uuid4().hex[:6], started_at=datetime.now(),
                             model=self.llm.model, reference_date=ref)
        self._tracks = None
        if self.repository is not None:
            self.repository.init_tracks(default_track_defs())
            self._tracks = build_tracks(self.repository.list_tracks())
        msrc = src.model_copy(update={"id": f"manual:{src.id}"})
        sr = SourceReport(source_id=msrc.id, source_name=f"{src.name} (dodane ręcznie)")
        report.sources.append(sr)

        clean, warns = sanitize_text(text or "", self.settings.max_pasted_chars)
        sr.warnings.extend(warns)
        if not images and not clean.strip():
            sr.ok, sr.error = False, "Dodaj zrzut ekranu albo wklej opis wydarzenia."
            report.finished_at = datetime.now()
            return report
        if hits := detect_injection(clean):
            sr.suspicious_content = True
            sr.warnings.append(f"Wykryto {len(hits)} podejrzanych fragmentów (możliwy prompt injection): "
                               + " || ".join(h[:120] for h in hits[:3]))

        materials = ", ".join(x for x in (f"{len(images)} zrzut(y) ekranu" if images else "",
                                          "wklejony tekst" if clean.strip() else "") if x)
        user = MANUAL_IMPORT_USER_TEMPLATE.format(
            reference_date=ref.isoformat(),
            organizer=src.organizer or src.name,
            track_info=track or "odczytaj z treści",
            materials=materials,
            track_rule=(f"Wszystkie terminy dotyczą toru „{track}” - wpisz go w polu track."
                        if track else "Nazwę toru odczytaj z treści; bez toru nie twórz wydarzenia."),
            document=wrap_untrusted(clean, "tekst wklejony przez użytkownika") if clean.strip()
            else "(brak tekstu - tylko obrazy)",
        )
        sr.chars_sent_to_llm = len(user)
        report.steps.append(AgentStep(tool="input", detail=f"{src.name}: {materials}."))
        try:
            result = self.llm.extract(EVENT_SCOUT_SYSTEM, user, ExtractionResult, images=images)
        except LLMError as e:
            sr.ok, sr.error = False, str(e)
            report.steps.append(AgentStep(tool="llm_extract", detail=f"{src.name}: {e}", ok=False))
            report.finished_at = datetime.now()
            return report
        report.input_tokens, report.output_tokens = result.input_tokens, result.output_tokens
        parsed: ExtractionResult = result.parsed
        sr.warnings.extend(parsed.warnings)
        sr.suspicious_content = sr.suspicious_content or parsed.suspicious_instructions
        sr.raw_events = len(parsed.events)
        report.steps.append(AgentStep(tool="llm_extract", detail=f"model {result.model} zwrócił "
                                      f"{len(parsed.events)} terminów ({result.input_tokens} tok. wej.)."))

        page_url = src.url if src.url.startswith(("http://", "https://")) else None
        # sam tekst można sprawdzić wzorcami; dat ze zrzutów ekranu kod nie widzi
        dates = PageDates(clean, ref, self._tracks) if clean.strip() and not images else None
        events: list[TrackDayEvent] = []
        for ev in parsed.events:
            if track:
                ev.track = track
            converted, problem = self._to_event(ev, msrc, page_url, ref, dates=dates)
            if converted is None and dates is not None:
                # terminy przegląda użytkownik, więc niepotwierdzoną datę pokazujemy z uwagą zamiast odrzucać
                converted, other = self._to_event(ev, msrc, page_url, ref)
                if converted is not None:
                    converted.issues.append(f"sprawdź termin: {problem}")
                    sr.warnings.append(f"Sprawdź wpis '{ev.name}': {problem}")
                problem = other or problem
            if converted is None:
                sr.rejected_events += 1
                sr.warnings.append(f"Odrzucono wpis '{ev.name}': {problem}")
                continue
            issues = [i for i in converted.issues if i != "brak linku do wydarzenia - użyto strony organizatora"]
            # kilka sesji jednego dnia (różne godziny) to osobne terminy
            events.append(converted.model_copy(update={
                "issues": ["dodane ręcznie przez użytkownika"] + issues,
                "id": event_id(converted.organizer, converted.track, converted.date_start,
                               extra=f"manual {converted.start_time or ''} {converted.track_layout or ''}".strip()),
            }))
        report.events, report.duplicates_removed = deduplicate(events, {msrc.id: src.organizer} if src.organizer else {})
        sr.valid_events = len(report.events)
        report.steps.append(AgentStep(tool="validate", detail=f"{len(report.events)} poprawnych, "
                                                              f"{sr.rejected_events} odrzuconych."))
        report.finished_at = datetime.now()
        return report

    # ------------------------------------------------------------ internals
    def _process_source(self, src: Source, data: ScoutInput, report: ScoutReport
                        ) -> tuple[SourceReport, list[TrackDayEvent]]:
        sr = SourceReport(source_id=src.id, source_name=src.name)

        # 1. Pobranie treści -> lista stron do analizy: (etykieta, tekst, ukryty tekst, adres strony, warianty)
        pages: list[tuple[str, str, str, str | None, list[EventVariant]]] = []
        detail_mode = False
        if src.kind == "text":
            text, warns = sanitize_text(data.pasted_text or "", self.settings.max_pasted_chars)
            sr.warnings.extend(warns)
            pages.append((src.name, text, "", None, []))
            report.steps.append(AgentStep(tool="input", detail=f"{src.name}: {len(text)} znaków."))
        elif is_facebook_url(src.url):
            sr.warnings.append("Facebook nie pozwala robotom pobierać stron (robots.txt) i wymaga zalogowania - "
                               "terminy tego organizatora dodaj ręcznie: zakładka Źródła → Dodaj terminy "
                               "(zrzut ekranu kalendarza albo opis wydarzenia).")
            report.steps.append(AgentStep(tool="fetch_source", detail=f"{src.name}: Facebook - pominięto "
                                                                      "(terminy dodaje się ręcznie)."))
            return sr, []
        else:
            try:
                fetched = fetch_source(src, self.settings)
            except FetchError as e:
                sr.ok, sr.error = False, str(e)
                report.steps.append(AgentStep(tool="fetch_source", detail=f"{src.name}: {e}", ok=False))
                return sr, []
            report.steps.append(AgentStep(tool="fetch_source",
                                          detail=f"{src.name}: pobrano {len(fetched.content)} znaków."))
            base_url = src.base_url or (fetched.final_url if fetched.final_url.startswith("http") else None)
            if signup := read_signup_page(fetched.content, base_url or src.url):
                return sr, self._from_signup(src, signup, fetched.content, base_url or src.url, data, sr, report)
            links = self._detail_links(src, fetched.content, base_url, sr, report) if src.detail_link_pattern else []
            if links:
                detail_mode = True
                pages.extend(self._fetch_details(src, links, sr, report))
            else:
                pages.append(self._clean_page(src.name, fetched.content, base_url, sr, report))

        # 2-3. Detekcja prompt injection i ekstrakcja przez LLM (każda strona osobno, długie - fragmentami)
        extracted: list[tuple[ExtractedEvent, str | None, list[EventVariant], PageDates]] = []
        checked: list[tuple[str, PageDates, list[TrackDayEvent]]] = []
        for label, text, hidden_text, page_url, variants in pages:
            got = self._extract_page(src, label, text, hidden_text, data, sr, report)
            if got is None:  # błąd modelu - przerywamy to źródło
                return sr, []
            # Warianty (sesja × grupa) dotyczą wydarzenia ze strony - przypisujemy je, gdy wydarzenie jest jedno
            if variants and len(got) != 1:
                sr.warnings.append(f"{label}: model zwrócił {len(got)} wydarzeń, a strona ma {len(variants)} "
                                   f"wariantów - warianty pominięto.")
                variants = []
            dates = PageDates(text, data.reference_date, getattr(self, "_tracks", None),
                              detail_url=page_url if detail_mode else None)
            checked.append((label, dates, []))
            extracted.extend((ev, page_url, variants, dates) for ev in got)
        sr.raw_events = len(extracted)

        # 4. Walidacja i normalizacja
        # Wklejony tekst nie ma strony źródła, na którą można by wskazać. Gdy jest w nim dokładnie jeden link
        # (np. wspólne „Zapisy: https://…” dla kilku terminów), a model go nie przypisał - używamy go.
        shared_url = single_url(data.pasted_text) if src.kind == "text" else None
        events: list[TrackDayEvent] = []
        for ev, page_url, variants, dates in extracted:
            filled = False
            if shared_url and not (ev.url or "").strip():
                ev, filled = ev.model_copy(update={"url": shared_url}), True
            converted, problem = self._to_event(ev, src, page_url, data.reference_date, detail_page=detail_mode,
                                                variants=variants, dates=dates)
            if converted is None:
                sr.rejected_events += 1
                sr.warnings.append(f"Odrzucono wpis '{ev.name}': {problem}")
            else:
                next(evs for _, d, evs in checked if d is dates).append(converted)
                if filled:
                    converted.issues.append("link uzupełniony z treści (jedyny link w tekście)")
                events.append(converted)
        if extracted and not detail_mode and src.kind != "text":
            for label, dates, evs in checked:
                found = self._reread_missing(src, label, dates, evs, data, sr, report)
                evs.extend(found)
                events.extend(found)
                self._recheck_prices(src, label, dates, evs, data, sr, report)
        sr.valid_events = len(events)
        report.steps.append(AgentStep(tool="validate",
                                      detail=f"{src.name}: {len(events)} poprawnych, {sr.rejected_events} odrzuconych."))
        self._check_completeness(src, checked, detail_mode, sr, report)
        return sr, events

    def _reread_missing(self, src: Source, label: str, dates: PageDates, events: list[TrackDayEvent],
                        data: ScoutInput, sr: SourceReport, report: ScoutReport) -> list[TrackDayEvent]:
        """Drugie czytanie: dla każdej pominiętej daty model dostaje tylko fragment strony o tym terminie.

        Mały model gubi pojedyncze terminy w długiej liście. Gdy przy dacie nie ma toru, a jest link do podstrony
        terminu, czytana jest podstrona (miejsce bywa podane dopiero tam).
        """
        missing = dates.missing_dates([(e.date_start, e.date_end, e.track) for e in events])
        found: list[TrackDayEvent] = []
        robots: dict = {}
        base = src.base_url or src.url
        # termin, który odsyła na stronę innego organizatora, nie jest wydarzeniem tego źródła
        foreign = [(p, link) for p in missing if (link := dates.other_site_link(p, base))]
        if foreign:
            missing = [p for p in missing if all(p is not q for q, _ in foreign)]
            sr.warnings.append(f"{label}: pominięto terminy innych organizatorów ({len(foreign)}): "
                               + ", ".join(f"{dates.describe(p)} ({link})" for p, link in foreign))
            report.steps.append(AgentStep(
                tool="skip_foreign", detail=f"{src.name}: {len(foreign)} terminów z linkiem do innej strony."))
        for p in missing[:MAX_REREAD]:
            text, link = dates.excerpt(p), next(iter(dates.near_links(p)), None)
            # gdy użytkownik podał wzorzec podstron, agent nie wchodzi na inne
            page = dates.own_page(p) if not p.tracks and not src.detail_link_pattern else None
            if page and page.startswith(("http://", "https://")) and same_site(page, base):
                try:
                    if robots:
                        time.sleep(self.settings.crawl_delay_s)
                    fetched = fetch_url(page, self.settings, robots)
                    sr.detail_pages += 1
                    _, full, hidden, _, _ = self._clean_page(f"{src.name} → {page}", fetched.content,
                                                             fetched.final_url, sr, report)
                    if detect_injection(full) or detect_injection(hidden):
                        sr.suspicious_content = True
                        sr.warnings.append(f"{page}: wykryto podejrzane fragmenty (możliwy prompt injection).")
                    about = PageDates(full, data.reference_date, getattr(self, "_tracks", None)).text_about(p.start)
                    if about:
                        text, link = about, fetched.final_url
                except FetchError as e:
                    sr.warnings.append(f"Nie pobrano podstrony {page}: {e}")
            if ev := self._reread_one(src, label, dates, p, text, link, data, sr, report):
                found.append(ev)
        if missing:
            report.steps.append(AgentStep(
                tool="reread_missing", ok=len(found) == len(missing),
                detail=f"{src.name}: drugie czytanie {min(len(missing), MAX_REREAD)} pominiętych terminów, "
                       f"odczytano {len(found)}."))
        return found

    def _recheck_prices(self, src: Source, label: str, dates: PageDates, events: list[TrackDayEvent],
                        data: ScoutInput, sr: SourceReport, report: ScoutReport) -> None:
        """Cena, której nie ma przy danym terminie, pochodzi z sąsiedniego - termin jest czytany osobno.
        Gdy i to nie da ceny stojącej przy terminie, zostaje on bez ceny."""
        wrong = dates.foreign_prices([(e.date_start, e.date_end, e.track, e.price) for e in events])
        fixed = 0
        for n, (i, p) in enumerate(wrong):
            e = events[i]
            again = self._reread_one(src, label, dates, p, dates.excerpt(p), None, data, sr, report) \
                if n < MAX_REREAD else None
            if again is not None and again.price is not None and price_in_block(p.block, again.price):
                e.issues.append(f"cena poprawiona według strony (model podał {e.price:g})")
                e.price, e.currency = again.price, again.currency
                e.price_pln, e.price_note = again.price_pln, again.price_note
                fixed += 1
            else:
                e.issues.append(ISSUE_FOREIGN_PRICE)
                e.price = e.currency = e.price_pln = e.price_note = None
                sr.warnings.append(f"{label}: nie udało się odczytać ceny terminu {dates.describe(p)}")
        if wrong:
            report.steps.append(AgentStep(
                tool="recheck_prices", ok=fixed == len(wrong),
                detail=f"{src.name}: {len(wrong)} cen z innego terminu, poprawiono {fixed}."))

    def _reread_one(self, src: Source, label: str, dates: PageDates, p: PageDate, text: str, link: str | None,
                    data: ScoutInput, sr: SourceReport, report: ScoutReport) -> TrackDayEvent | None:
        limit = getattr(self.llm, "max_chunk_chars", None) or self.settings.max_chunk_chars
        user = EVENT_SCOUT_REREAD_TEMPLATE.format(
            reference_date=data.reference_date.isoformat(), source_name=label,
            organizer=src.organizer or "nieznany", event_date=p.label, document=wrap_untrusted(text[:limit], label))
        sr.chars_sent_to_llm += len(user)
        try:
            result = self.llm.extract(EVENT_SCOUT_SYSTEM, user, ExtractionResult)
        except LLMError as e:  # terminy z pierwszego czytania zostają
            sr.warnings.append(f"Drugie czytanie terminu {p.label}: {e}")
            return None
        report.input_tokens += result.input_tokens
        report.output_tokens += result.output_tokens
        for ev in result.parsed.events:
            sr.raw_events += 1
            if not (ev.url or "").strip():
                ev.url = link
            converted, _ = self._to_event(ev, src, src.base_url or None, data.reference_date, dates=dates)
            if converted is not None and (converted.date_start, converted.date_end) == (p.start, p.end):
                converted.issues.append("odczytano w drugim czytaniu strony")
                return converted
            sr.rejected_events += 1
        return None

    @staticmethod
    def _check_completeness(src: Source, checked: list[tuple[str, PageDates, list[TrackDayEvent]]],
                            detail_mode: bool, sr: SourceReport, report: ScoutReport) -> None:
        """Ostrzega o terminach, których daty są na stronie, a których model nie zwrócił (albo je odrzucono)."""
        skipped = 0
        for label, dates, events in checked:
            if detail_mode and events:
                continue  # podstrona opisuje jedno wydarzenie; inne daty to np. „zobacz też”
            missing = [dates.describe(p)
                       for p in dates.missing_dates([(e.date_start, e.date_end, e.track) for e in events])
                       if detail_mode or not dates.other_site_link(p, src.base_url or src.url)]
            if missing:
                skipped += len(missing)
                sr.warnings.append(f"{label}: na stronie są daty bez odczytanego terminu ({len(missing)}) - sprawdź "
                                   f"je ręcznie: {', '.join(missing[:15])}{' …' if len(missing) > 15 else ''}")
        if any(d.dates for _, d, _ in checked):
            report.steps.append(AgentStep(
                tool="check_completeness", ok=not skipped,
                detail=f"{src.name}: " + (f"{skipped} dat ze strony bez odczytanego terminu." if skipped
                                          else "każda przyszła data ze strony ma odczytany termin.")))

    def _from_signup(self, src: Source, page: SignupPage, html: str, page_url: str, data: ScoutInput,
                     sr: SourceReport, report: ScoutReport) -> list[TrackDayEvent]:
        """Terminy ze strony zapisów odczytane kodem - bez modelu, więc bez ryzyka pomyłki w liczbach."""
        cleaned = html_to_text(html, page_url)
        self._flag_injection(src.name, cleaned.text, cleaned.hidden_text, sr, report)
        sr.warnings.extend(page.warnings)
        upcoming = [e for e in page.events if e.day >= data.reference_date]
        n_cards = sum(e.url is not None for e in upcoming)
        report.steps.append(AgentStep(
            tool="read_signup_page", detail=f"{src.name}: {n_cards} terminów z kart i {len(upcoming) - n_cards} tylko "
                                            f"z kalendarza bieżącego miesiąca (bez modelu)."))
        events = []
        sr.raw_events = len(upcoming)
        for e in upcoming:
            raw = ExtractedEvent(
                name=e.name, date_start=e.day.isoformat(), date_end=None, start_time=e.start_time, track=e.place,
                organizer=None, price=e.price, currency="PLN" if e.price is not None else None,
                price_note=e.price_note, groups=[], url=e.url or page_url, seats_left=e.seats_left, seats_total=None,
                availability_note=e.note, confidence=1.0, notes=None)
            ev, problem = self._to_event(raw, src, page_url, data.reference_date, variants=e.variants)
            if ev is None:
                sr.rejected_events += 1
                sr.warnings.append(f"Odrzucono wpis '{e.name}': {problem}")
                continue
            if e.url is None:
                ev.issues.append("termin z kalendarza strony - cena i miejsca w grupach pojawią się bliżej terminu")
            events.append(ev)
        sr.valid_events = len(events)
        report.steps.append(AgentStep(tool="validate", detail=f"{src.name}: {len(events)} poprawnych, "
                                                              f"{sr.rejected_events} odrzuconych."))
        return events

    def _clean_page(self, label: str, html: str, page_url: str | None, sr: SourceReport,
                    report: ScoutReport) -> tuple[str, str, str, str | None, list[EventVariant]]:
        cleaned = html_to_text(html, page_url)
        text, warns = sanitize_text(cleaned.text, self.settings.max_pasted_chars * 4)
        sr.warnings.extend(warns)
        report.steps.append(AgentStep(
            tool="html_to_text",
            detail=f"{label}: {len(text)} znaków tekstu, usunięto {cleaned.hidden_elements} ukrytych elementów."))
        found = extract_variants(html)
        sr.warnings.extend(f"{label}: {w}" for w in found.warnings)
        if found.variants:
            report.steps.append(AgentStep(
                tool="extract_variants",
                detail=f"{label}: {len(found.variants)} wariantów (sesja × grupa) z liczbą miejsc."))
        return label, text, cleaned.hidden_text, page_url, found.variants

    def _detail_links(self, src: Source, html: str, base_url: str | None, sr: SourceReport,
                      report: ScoutReport) -> list[str]:
        """Tryb 'lista -> podstrony': linki do podstron wydarzeń pasujące do wzorca źródła."""
        if not base_url or not base_url.startswith("http"):
            sr.warnings.append("Tryb podstron wymaga adresu http(s) - analizuję tylko stronę główną źródła.")
            return []
        pattern = src.detail_link_pattern or ""
        try:
            rx = re.compile(pattern, re.I)
        except re.error:
            rx = re.compile(re.escape(pattern), re.I)  # zwykły fragment adresu zamiast wyrażenia regularnego
        own = {base_url.rstrip("/"), src.url.rstrip("/")}
        links = [u for u in extract_links(html, base_url)
                 if u.startswith(("http://", "https://")) and same_site(u, base_url)
                 and u.rstrip("/") not in own and rx.search(u)]
        report.steps.append(AgentStep(
            tool="find_detail_links",
            detail=f"{src.name}: {len(links)} linków pasujących do wzorca '{pattern}'.", ok=bool(links)))
        if not links:
            sr.warnings.append(f"Żaden link nie pasuje do wzorca '{pattern}' - analizuję tylko stronę główną źródła.")
        elif len(links) > src.max_detail_pages:
            sr.warnings.append(f"Znaleziono {len(links)} podstron - odczytano pierwsze {src.max_detail_pages} "
                               f"(limit ustawiony dla źródła).")
            links = links[:src.max_detail_pages]
        return links

    def _fetch_details(self, src: Source, links: list[str], sr: SourceReport, report: ScoutReport
                       ) -> list[tuple[str, str, str, str | None, list[EventVariant]]]:
        pages = []
        robots: dict = {}
        for i, url in enumerate(links):
            if i:
                time.sleep(self.settings.crawl_delay_s)
            try:
                fetched = fetch_url(url, self.settings, robots)
            except FetchError as e:
                sr.warnings.append(f"Nie pobrano podstrony {url}: {e}")
                report.steps.append(AgentStep(tool="fetch_detail", detail=f"{url}: {e}", ok=False))
                continue
            sr.detail_pages += 1
            pages.append(self._clean_page(f"{src.name} → {url}", fetched.content, fetched.final_url, sr, report))
        report.steps.append(AgentStep(tool="fetch_detail",
                                      detail=f"{src.name}: pobrano {sr.detail_pages} z {len(links)} podstron."))
        return pages

    @staticmethod
    def _flag_injection(label: str, text: str, hidden_text: str, sr: SourceReport, report: ScoutReport) -> None:
        # Heurystyczna detekcja prompt injection (tylko ostrzeżenie - dane i tak idą jako niezaufane)
        hits = detect_injection(text) + [f"(ukryty element) {h}" for h in detect_injection(hidden_text)]
        if hits:
            sr.suspicious_content = True
            sr.warnings.append(f"Wykryto {len(hits)} podejrzanych fragmentów (możliwy prompt injection): "
                               + " || ".join(h[:120] for h in hits[:3]))
            report.steps.append(AgentStep(tool="detect_injection", detail=f"{label}: {len(hits)} trafień.", ok=False))

    def _extract_page(self, src: Source, label: str, text: str, hidden_text: str, data: ScoutInput,
                      sr: SourceReport, report: ScoutReport) -> list[ExtractedEvent] | None:
        self._flag_injection(label, text, hidden_text, sr, report)
        if not text.strip():
            sr.warnings.append(f"{label}: brak treści do analizy.")
            return []

        chunks = split_into_chunks(text, getattr(self.llm, "max_chunk_chars", None) or self.settings.max_chunk_chars)
        sr.chunks += len(chunks)
        extracted: list[ExtractedEvent] = []
        for i, chunk in enumerate(chunks, start=1):
            chunk_info = f"Fragment {i} z {len(chunks)}." if len(chunks) > 1 else ""
            user = EVENT_SCOUT_USER_TEMPLATE.format(
                reference_date=data.reference_date.isoformat(),
                source_name=label,
                organizer=src.organizer or "nieznany",
                chunk_info=chunk_info,
                document=wrap_untrusted(chunk, label),
            )
            sr.chars_sent_to_llm += len(user)
            try:
                result = self.llm.extract(EVENT_SCOUT_SYSTEM, user, ExtractionResult)
            except LLMError as e:
                sr.ok, sr.error = False, str(e)
                report.steps.append(AgentStep(tool="llm_extract", detail=f"{label}: {e}", ok=False))
                return None
            report.input_tokens += result.input_tokens
            report.output_tokens += result.output_tokens
            parsed: ExtractionResult = result.parsed
            extracted.extend(parsed.events)
            sr.warnings.extend(parsed.warnings)
            if parsed.suspicious_instructions:
                sr.suspicious_content = True
            report.steps.append(AgentStep(
                tool="llm_extract",
                detail=f"{label} [{i}/{len(chunks)}]: model {result.model} zwrócił {len(parsed.events)} wydarzeń "
                       f"({result.input_tokens} tok. wej. / {result.output_tokens} tok. wyj.)."))
        return extracted

    def _to_event(self, ev: ExtractedEvent, src: Source, base_url: str | None, ref: date,
                  detail_page: bool = False, variants: list[EventVariant] | None = None,
                  dates: PageDates | None = None) -> tuple[TrackDayEvent | None, str]:
        """``dates`` - daty odczytane ze strony przez kod; bez nich (np. zrzut ekranu) data nie jest sprawdzana."""
        issues: list[str] = []
        try:
            start = date.fromisoformat(ev.date_start.strip())
        except (ValueError, AttributeError):
            return None, f"nieprawidłowa data '{ev.date_start}'"
        end = None
        if ev.date_end:
            try:
                end = date.fromisoformat(ev.date_end.strip())
            except ValueError:
                issues.append("nieprawidłowa data zakończenia - pominięto")
            if end is not None and end < start:
                issues.append("data zakończenia przed rozpoczęciem - pominięto")
                end = None
            if end == start:
                end = None
        start_time = (_parse_time(ev.start_time) or _parse_time(ev.name, require_hint=True)
                      or _parse_time(ev.notes, require_hint=True))
        track_layout = (ev.track_layout or "").strip()[:60] or None
        if track_layout is None and re.search(r"\brevers(e)?\b", ev.name, re.I):
            track_layout = "REVERS"

        if not ev.track or not ev.track.strip():
            return None, "brak nazwy toru"
        track = match_track(ev.track, getattr(self, "_tracks", None))
        if track is None:
            issues.append(ISSUE_UNKNOWN_TRACK)

        block = ""  # fragment strony opisujący ten termin
        if dates is not None:
            link = urljoin(base_url, ev.url.strip()) if base_url and ev.url else ev.url
            checked = dates.check(start, end, name=ev.name, url=link, track=track.name if track else None,
                                  track_text=ev.track)
            if checked.problem:
                return None, checked.problem
            start, end = checked.start, checked.end
            if checked.note:
                issues.append(checked.note)
            if checked.end_removed:
                issues.append(ISSUE_ONE_DAY)
            if checked.approximate:
                ev.confidence = min(ev.confidence, 0.6)
            if checked.match is not None:
                block = checked.match.block
        if start < ref:
            issues.append("termin w przeszłości")

        organizer = (ev.organizer or "").strip() or src.organizer or "nieznany"

        # Link: tylko http(s); dla stron organizatora - tylko ta sama domena (ochrona przed podmianą linków)
        page_url = base_url or (src.url if src.url.startswith("http") else None)
        # na podstronie jednego wydarzenia jej adres JEST linkiem do wydarzenia (model bywa mylony
        # linkami „udostępnij na Facebooku” itp.)
        url = page_url if detail_page and page_url else (ev.url or "").strip()
        if url and base_url:
            url = urljoin(base_url, url)
        if url and not url.startswith(("http://", "https://")):
            issues.append("nieprawidłowy link - zastąpiono stroną źródła")
            url = ""
        if url and page_url and not same_site(url, page_url):
            issues.append(f"link do obcej domeny ({url}) - zastąpiono stroną źródła")
            url = ""
        if not url:
            if page_url:
                if not ev.url and not detail_page:
                    issues.append("brak linku do wydarzenia - użyto strony organizatora")
                url = page_url
            else:
                return None, "brak linku do wydarzenia"

        variants = variants or []
        noise = dates.noise if dates is not None else set()
        price = ev.price if ev.price is not None and ev.price >= 0 else None
        if price in noise and not number_used_otherwise(dates.text, int(price), "price"):
            price = None
            issues.append(ISSUE_NOISE_PRICE)
        v_prices = [v.price for v in variants if v.price is not None]
        if v_prices:  # cena ze sklepu (najniższa z wariantów) jest pewniejsza niż odczyt modelu
            price, ev.currency = min(v_prices), next(v.currency for v in variants if v.price == min(v_prices))
        if price is None and ev.price is None and (low := lowest_price(ev.price_note, (block or dates.text)
                                                                       if dates is not None else None)):
            price, ev.currency = low
            issues.append("najniższa cena odczytana z opisu ceny")
        if ev.price is not None and ev.price < 0:
            issues.append("ujemna cena - pominięto")
        currency = (ev.currency or "").upper().strip() or None
        if currency in ("ZŁ", "ZL", "PLZ"):
            currency = "PLN"
        if price is not None and currency is None:
            currency = "PLN"
            issues.append("brak waluty - przyjęto PLN")
        price_pln = None
        if price is not None and currency in FX_TO_PLN:
            price_pln = round(price * FX_TO_PLN[currency], 2)
            if currency != "PLN":
                issues.append(f"cena przeliczona z {currency} po kursie orientacyjnym")
        if price is None:
            issues.append("brak ceny")

        seats_left = ev.seats_left if ev.seats_left is None or ev.seats_left >= 0 else None
        seats_total = ev.seats_total if ev.seats_total is None or ev.seats_total > 0 else None
        if seats_left in noise and not number_used_otherwise(dates.text, seats_left, "seats"):
            issues.append(f"model podał limit hałasu ({seats_left} dB) jako wolne miejsca - pominięto")
            seats_left = 0 if is_sold_out(block) else None
        if seats_total in noise and not number_used_otherwise(dates.text, seats_total, "seats"):
            seats_total = None
        if seats_left is not None and seats_total is not None and seats_left > seats_total:
            issues.append("wolnych miejsc więcej niż puli - pominięto pulę")
            seats_total = None
        groups = [g.strip() for g in ev.groups if g and g.strip()]
        availability_note = ev.availability_note
        if variants:
            # suma wolnych miejsc wszystkich wariantów; grupy = grupy, które naprawdę można wybrać
            known = [v.seats_left for v in variants if v.seats_left is not None]
            seats_left = sum(known) if len(known) == len(variants) else seats_left
            seats_total = None if len(known) == len(variants) else seats_total
            groups = list(dict.fromkeys(v.group for v in variants if v.group)) or groups
            availability_note = f"{len(variants)} wariantów (sesja × grupa) - szczegóły po rozwinięciu"
        if seats_left is None and not availability_note:
            issues.append("brak informacji o miejscach")

        if ev.confidence < 0.7:
            issues.append("niska pewność ekstrakcji")

        try:
            return TrackDayEvent(
                # adres podstrony odróżnia sesje tego samego dnia na tym samym torze (np. rano / po południu)
                id=event_id(organizer, track.name if track else ev.track, start, extra=url if detail_page else ""),
                name=ev.name.strip() or f"Torowanie {ev.track}",
                date_start=start,
                date_end=end,
                track=track.name if track else ev.track.strip(),
                start_time=start_time,
                track_layout=track_layout,
                track_known=track is not None,
                organizer=organizer,
                price=price,
                currency=currency if price is not None else None,
                price_pln=price_pln,
                price_note=ev.price_note,
                groups=groups,
                url=url,
                seats_left=seats_left,
                seats_total=seats_total,
                availability_note=availability_note,
                confidence=ev.confidence,
                lat=track.lat if track else None,
                lon=track.lon if track else None,
                source_id=src.id,
                issues=issues + ([f"uwaga modelu: {ev.notes}"] if ev.notes else []),
                variants=variants,
            ), ""
        except ValidationError as e:
            return None, "; ".join(err["msg"] for err in e.errors())
