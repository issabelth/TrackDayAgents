"""Narzędzia Strażnika Miejsc: odczyt liczby miejsc ze strony, tempo ubywania i próg powiadomienia (bez modelu)."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from trackday.models import AlertKind, EventVariant, SeatState, SeatTrend, TrackDayEvent
from trackday.tools.html_clean import html_to_text
from trackday.tools.normalize import Track, _fold
from trackday.tools.page_dates import PageDates, is_sold_out
from trackday.tools.signup_page import read_signup_page, without_numbers
from trackday.tools.variants import extract_variants

DEFAULT_THRESHOLD = 3          # projekt z Lab 1: powiadomienie, gdy miejsc jest mniej niż 3
MIN_TREND_SPAN = timedelta(days=1)
TREND_WINDOW = timedelta(days=30)

_LINK_RX = re.compile(r"\[link:[^\]]*\]|https?://\S+")
_SEATS = r"(?:miejsc(?:a|e)?|spots?|seats?|places?)\b"
_COUNT_RXS = [
    re.compile(rf"(?:woln\w+|dostępn\w+)\s+{_SEATS}\s*[:\-–]?\s*(\d{{1,3}})\b(?!\s*/)", re.I),
    re.compile(rf"(?:został\w*|pozostał\w*|mamy|ostatni\w*|jeszcze)\s+(?:\w+\s+){{0,2}}?(\d{{1,3}})\s+(?:woln\w+\s+)?{_SEATS}",
               re.I),
    re.compile(rf"\b(\d{{1,3}})\s+(?:woln\w+|dostępn\w+|ostatni\w*)\s+{_SEATS}", re.I),
    re.compile(r"\b(\d{1,3})\s+(?:spots?|seats?|places?)\s+(?:left|available)", re.I),
]
_OF_TOTAL_RX = re.compile(r"(?<![\d./])(\d{1,3})\s*/\s*(\d{1,3})(?![\d./])")
_NOTE_RX = re.compile(r"(?:less than|more than)?\s*\d{1,3}\s*%(?:\s+or more)?\s+booked|ostatnie (?:wolne )?miejsca|"
                      r"mało miejsc|few (?:spots|places) left", re.I)


@dataclass
class SeatReading:
    """Co o dostępności mówi strona. ``found=False`` - nie znaleziono na niej terminu."""

    found: bool = False
    seats_left: int | None = None
    seats_total: int | None = None
    note: str | None = None
    variants: list[EventVariant] = field(default_factory=list)


def choice_label(v: EventVariant) -> str:
    """Nazwa wyboru: „sesja · grupa”, a gdy sklep ma inne opcje - „opcja: wartość”."""
    label = " · ".join(x for x in (v.session, v.group) if x)
    return label or " · ".join(f"{k}: {val}" for k, val in v.options.items()) or "wariant"


def total_seats(variants: list[EventVariant]) -> int | None:
    """Suma miejsc; None, gdy choć jeden wariant nie podaje liczby."""
    known = [v.seats_left for v in variants if v.seats_left is not None]
    return sum(known) if variants and len(known) == len(variants) else None


def seats_in_text(block: str, per_total: bool = False) -> SeatReading:
    """Liczba wolnych miejsc z opisu jednego terminu. ``per_total`` - strona ma kolumnę „wolne miejsca”,
    więc „18 / 45” znaczy 18 wolnych z 45."""
    text = _LINK_RX.sub(" ", block)
    if is_sold_out(text):
        return SeatReading(True, 0, note="wyprzedane")
    for rx in _COUNT_RXS:
        if m := rx.search(text):
            return SeatReading(True, int(m.group(1)))
    if per_total and (m := _OF_TOTAL_RX.search(text)) and int(m[1]) <= int(m[2]):
        return SeatReading(True, int(m[1]), int(m[2]))
    note = _NOTE_RX.search(text)
    return SeatReading(True, note=" ".join(note.group(0).split()) if note else None)


def read_seats(html: str, event: TrackDayEvent, ref: date, tracks: tuple[Track, ...] | None = None,
               page_url: str | None = None) -> SeatReading:
    """Dostępność terminu ze strony: warianty sklepu albo opis stojący przy dacie i torze tego terminu."""
    if signup := read_signup_page(html, page_url or event.url):
        ev = signup.find(event.date_start, event.start_time, event.name, event.url)
        if ev is None:
            return SeatReading()
        if ev.url:
            return SeatReading(True, total_seats(ev.variants), variants=ev.variants)
        return SeatReading(True, ev.seats_left, note=ev.note, variants=without_numbers(event.variants, ev))
    variants = extract_variants(html).variants
    if variants:
        return SeatReading(True, total_seats(variants), variants=variants)
    if event.variants:
        return SeatReading()  # formularz zniknął ze strony - nie zgadujemy z tekstu
    text = html_to_text(html, page_url).text
    place = PageDates(text, ref, tracks).at(event.date_start, event.date_end, event.track)
    if place is None:
        return SeatReading()
    return seats_in_text(place.block, per_total="wolne miejsca" in text.lower())


def seat_state(seats: int | None, threshold: int) -> SeatState:
    """0 -> wyprzedane, mniej niż próg -> mało (próg 3: 2 miejsca - tak, 3 - nie)."""
    if seats is None:
        return "brak_danych"
    if seats == 0:
        return "wyprzedane"
    return "malo" if seats < threshold else "wolne"


def alert_kind(previous: int | None, now: int | None, threshold: int) -> AlertKind | None:
    """Czy zmiana od ostatniego sprawdzenia wymaga powiadomienia (bez powtarzania tego samego)."""
    if now is None or now == previous:
        return None
    if previous == 0 and now > 0:
        return "zwolnione"
    if now == 0:
        return "wyprzedane"
    if now < threshold and (previous is None or now < previous):
        return "malo"
    return None


def seat_trend(history: list[tuple[datetime, int | None]], event_day: date) -> SeatTrend:
    """Zmiana między pierwszym a ostatnim odczytem z 30 dni. Tempo na dobę tylko przy odstępie co najmniej doby."""
    points = sorted((t, n) for t, n in history if n is not None)
    if points:
        points = [p for p in points if points[-1][0] - p[0] <= TREND_WINDOW]
    if not points:
        return SeatTrend()
    (t0, first), (t1, last) = points[0], points[-1]
    out = SeatTrend(readings=len(points), first_at=t0, last_at=t1, first=first, last=last)
    if t1 - t0 < MIN_TREND_SPAN:
        return out
    out.kind = "ubywa" if last < first else "przybywa" if last > first else "bez_zmian"
    if last < first:
        out.per_day = round((first - last) / ((t1 - t0).total_seconds() / 86400), 2)
        if last > 0 and out.per_day > 0:
            day = t1.date() + timedelta(days=min(math.ceil(last / out.per_day), 3650))
            out.sold_out_on = day if day < event_day else None
    return out


def match_group(wanted: str, label: str) -> bool:
    """„żółtej” pasuje do „Żółta - średniozaawansowani”; krótkie nazwy („A”) tylko dokładnie."""
    words = [w for w in _fold(wanted).split() if not w.startswith("grup")]
    if not words:
        return False
    word = max(words, key=len)
    have = _fold(label).split()
    return word in have if len(word) < 3 else any(w.startswith(word[:4]) for w in have)
