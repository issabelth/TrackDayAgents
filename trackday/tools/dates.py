"""Daty w interfejsie i odpowiedziach oraz odczytywanie dat z pytań - wspólne dla wszystkich agentów."""

from __future__ import annotations

import re
from datetime import date, timedelta

from trackday.tools.normalize import _fold

MONTHS = ["styczeń", "luty", "marzec", "kwiecień", "maj", "czerwiec", "lipiec", "sierpień", "wrzesień",
          "październik", "listopad", "grudzień"]


def date_range(start: date, end: date | None = None, year: bool = True) -> str:
    """„21.06.2027”, „21-22.06.2027”, „31.05-01.06.2027” (bez roku: „21-22.06”) - zawsze widać ostatni dzień."""
    tail = "%d.%m.%Y" if year else "%d.%m"
    if end is None or end <= start:
        return f"{start:{tail}}"
    if start.year != end.year:
        return f"{start:%d.%m.%Y}-{end:%d.%m.%Y}"
    return f"{start:%d}-{end:{tail}}" if start.month == end.month else f"{start:%d.%m}-{end:{tail}}"


def period_label(start: date, end: date | None = None) -> str:
    """Cały miesiąc -> „czerwiec 2027”, inaczej zakres dat."""
    if end and start.day == 1 and start.month == end.month and (end + timedelta(days=1)).day == 1:
        return f"{MONTHS[start.month - 1]} {start.year}"
    return date_range(start, end)


_MONTH_RX = re.compile(r"\b(stycz|lut|mar[cz]|kwie[ct]|maj|czerw[ci]|lip|sierp|wrzes|pazdz|listop|grud)")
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


# ---------------------------------------------------------------- konkretne dni w pytaniu
_MONTH_NAME = r"(stycz|lut|mar[cz]|kwie[ct]|maj|czerw[ci]|lip|sierp|wrze[sś]|pa[zź]dz|listop|grud)[a-ząćęłńóśźż]*"
_JOIN = r"\s*(-|–|do|i|oraz)\s*"
_NAMED_RX = re.compile(rf"(?<![\d.:])(?:(\d{{1,2}})\.?(?:\s+{_MONTH_NAME})?{_JOIN})?"
                       rf"(\d{{1,2}})(?:-?e?go)?\.?\s+{_MONTH_NAME}(?:\s+(20\d\d))?", re.I)
_NUMERIC_RX = re.compile(rf"(?<![\d.:])(?:(\d{{1,2}})(?:\.(\d{{1,2}}))?\.?{_JOIN})?"
                         r"(\d{1,2})\.(\d{1,2})(?:\.(20\d\d))?(?![\d:])(?!\s*(?:°|stop|mm|km|zł))", re.I)
_ISO_RX = re.compile(r"\b(20\d\d)-(\d\d)-(\d\d)\b")
_CLOCK_BEFORE_RX = re.compile(r"(?:\bo|\bgodz\w*\.?)\s*$", re.I)
_PAST_RX = re.compile(r"\b(by[lł][aoy]?|pada[lł]o?)\b", re.I)


def _with_year(month: int, day: int, year: int | None, ref: date, past: bool) -> date | None:
    """Data bez roku: najbliższa przyszła, a w pytaniu o przeszłość („jaka była pogoda”) - ostatnia miniona."""
    for y in ([year] if year else range(ref.year, ref.year - 9, -1) if past else range(ref.year, ref.year + 9)):
        try:
            d = date(y, month, day)
        except ValueError:  # 29.02 poza rokiem przestępnym albo nie data („od 10.30”)
            continue
        if year or (d <= ref if past else d >= ref):
            return d
    return None


def question_days(question: str, ref: date) -> tuple[date, date] | None:
    """Dzień albo zakres dni podany w pytaniu: „24 czerwca”, „24-25.06”, „31 maja - 1 czerwca”, „2027-06-24”.

    Liczy kod, bo lokalny model gubi daty spoza kalendarza najbliższych dni. ``None``, gdy dat nie ma albo jest
    kilka osobnych - wtedy decyduje model.
    """
    past = bool(_PAST_RX.search(question))
    found: list[tuple[date, date]] = []

    def month_no(name: str) -> int:
        return next(i for i, s in enumerate(_MONTH_STEMS, 1) if _fold(name).startswith(s))

    def add(d1, m1, join, d2, m2, year) -> None:
        end = _with_year(m2, d2, year, ref, past)
        if end is None:
            return
        start = end
        if d1 is not None:
            start = _with_year(m1 or m2, d1, end.year, ref, past)
            if start and start > end:  # 31.12 - 1.01
                start = _with_year(m1 or m2, d1, end.year - 1, ref, past)
            if start is None or (join in ("i", "oraz") and (end - start).days > 1):
                found.extend([(end, end), (end, end)])  # „7 i 24 czerwca” - osobne dni
                return
        found.append((start, end))

    for m in _ISO_RX.finditer(question):
        add(None, None, None, int(m[3]), int(m[2]), int(m[1]))
    text = _ISO_RX.sub(" ", question)
    for m in _NAMED_RX.finditer(text):
        add(int(m[1]) if m[1] else None, month_no(m[2]) if m[2] else None, (m[3] or "").lower(),
            int(m[4]), month_no(m[5]), int(m[6]) if m[6] else None)
    for m in _NUMERIC_RX.finditer(_NAMED_RX.sub(" ", text)):
        if 1 <= int(m[5]) <= 12 and not _CLOCK_BEFORE_RX.search(m.string[:m.start()]):
            add(int(m[1]) if m[1] else None, int(m[2]) if m[2] else None, (m[3] or "").lower(),
                int(m[4]), int(m[5]), int(m[6]) if m[6] else None)
    return found[0] if len(found) == 1 else None


_WEEKEND_RX = re.compile(r"\b(?:(?:w|na)\s+|(?=(?:ten|najblizsz\w+|nadchodzac\w+)\s))"
                         r"(?:(?:ten|najblizsz\w+|nadchodzac\w+)\s+)?weekend\b")
# inny niż najbliższy („w przyszły weekend”, „w weekend za dwa tygodnie”, „jaka była pogoda”) - decyduje model
_OTHER_WEEKEND_RX = re.compile(r"\b(?:przyszl|nastepn|kolejn|ostatni|zeszl|minion|poprzedni|pierwsz|drug|trzeci|dlug|"
                               r"swiat|wielkan|za\s+(?:\w+\s+)?(?:tydzien|tygodni))")
_HOURS_NUMBER_RX = re.compile(r"\d+[.,]\d+\s*(?:h\b|godz)", re.I)


def weekend_range(question: str, ref: date) -> tuple[date, date] | None:
    """„w weekend” -> (sobota, niedziela) najbliższego weekendu; w sobotę i niedzielę - trwającego.

    Liczy kod, bo lokalny model potrafi przepisać z kalendarza inne dni (np. czwartek i piątek). ``None``, gdy
    pytanie podaje też miesiąc lub konkretny dzień albo chodzi o inny weekend.
    """
    folded = _fold(question)
    if (not _WEEKEND_RX.search(folded) or _OTHER_WEEKEND_RX.search(folded) or _PAST_RX.search(question)
            or _MONTH_RX.search(folded) or _ISO_RX.search(question)
            or _NUMERIC_RX.search(_HOURS_NUMBER_RX.sub(" ", question))):
        return None
    saturday = ref - timedelta(days=1) if ref.weekday() == 6 else ref + timedelta(days=5 - ref.weekday())
    return max(saturday, ref), saturday + timedelta(days=1)
