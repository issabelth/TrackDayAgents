"""Daty odczytane z treści strony przez kod (bez modelu) - do sprawdzania tego, co zwrócił model.

Model językowy bywa zawodny przy datach: zmienia rok, przepisuje datę sąsiedniego terminu, a gdy na stronie
nie ma dat - wstawia datę wyszukiwania. Ten moduł znajduje daty w tekście wzorcami i pozwala:

* ustalić rok, gdy strona go nie podaje (rok sezonu z nagłówka albo najbliższa przyszła data),
* odrzucić datę, której na stronie nie ma,
* wskazać terminy ze strony, których model nie zwrócił.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from urllib.parse import urljoin

from trackday.tools.normalize import Track, _fold, load_tracks
from trackday.tools.security import same_site

MAX_EVENT_DAYS = 14  # dłuższy zakres to raczej okres zapisów lub promocji niż torowanie

_MONTH_STEMS = [
    (r"stycz\w*|sty|january|jan|januar", 1), (r"lut(?:y|ego|ym)?|february|feb|februar", 2),
    (r"marz\w*|marc\w*|mar|march|märz", 3), (r"kwie\w*|kwi|april|apr", 4), (r"maj(?:a|u)?|may|mai", 5),
    (r"czerw(?:iec|ca|cu)|cze|june|jun|juni", 6), (r"lip(?:iec|ca|cu)?|july|jul|juli", 7),
    (r"sierp\w*|sie|august|aug", 8), (r"wrze\w*|wrz|september|sept|sep", 9),
    (r"październik\w*|paź|october|oct|oktober|okt", 10), (r"listopad\w*|lis|november|nov", 11),
    (r"grud(?:zień|nia|niu)|gru|december|dec|dezember|dez", 12),
]
_MONTH = "(?:" + "|".join(p for p, _ in _MONTH_STEMS) + r")(?!\w)\.?"

_D = r"(?<![\d.,:/])(?:0?[1-9]|[12]\d|3[01])(?!\d)"
_D2 = r"(?:0?[1-9]|[12]\d|3[01])(?!\d)"
_M = r"(?:0?[1-9]|1[0-2])(?!\d)"
_SEP = r"[ \t]*(?:[-–—/]|do|to|bis|i|oraz|and|und|&)[ \t]*"
_YEAR_AFTER = r"(?:,?[ \t]*(?P<y>20\d\d)(?!\d))?"
# Czego nie brać za datę „10.05”: kwoty, odległości, czasy
_NOT_UNIT = r"(?![ \t]*(?:zł|pln|eur|€|czk|km|m\b|l\b|s\b|sek|min|h\b|%))"

_PATTERNS = [
    # 2027-06-21, 2027-06-21/22, 2027-06-21 – 2027-06-23
    ("iso", re.compile(r"(?<!\d)(?P<y>20\d\d)[-./](?P<m1>\d\d)[-./](?P<d1>\d\d)(?!\d)"
                       r"(?:[ \t]*[-–—/][ \t]*(?:(?P<y2>20\d\d)[-./](?P<m2>\d\d)[-./])?(?P<d2>\d\d)(?![\d.:]))?")),
    # 21-22.08.2027, 30.06-01.07.2027, 24.04.2027, 9.01.27, 01/05/2027
    ("num", re.compile(rf"(?:(?P<d1>{_D})(?:(?P<x>[./])(?P<m1>{_M})\.?(?:(?P=x)?(?P<y1>20\d\d))?)?{_SEP})?"
                       rf"(?<![\d,:])(?P<d2>{_D2})(?P<s>[./-])(?P<m2>{_M})(?P=s)(?P<y>20\d\d|\d\d)(?!\d|[.:]\d)", re.I)),
    # 5–6 czerwca 2027, 31 Maj – 1 Czerwiec, 2027, 10, 11 i 12 maja
    ("dmon", re.compile(rf"(?P<list>(?:{_D}[ \t]*,[ \t]*)*)(?:(?P<d1>{_D})\.?[ \t]*(?P<m1>{_MONTH})?{_SEP})?"
                        rf"(?<![\d.,:/])(?P<d2>{_D2})\.?[ \t]*(?P<m2>{_MONTH}){_YEAR_AFTER}", re.I)),
    # maj 10 - 11, May 1-2, 2027
    ("mond", re.compile(rf"(?<!\w)(?P<m1>{_MONTH})[ \t]+(?P<d1>{_D2})(?![:.]\d)"
                        rf"(?:{_SEP}(?:(?P<m2>{_MONTH})[ \t]+)?(?P<d2>{_D2})(?![:.]\d))?{_YEAR_AFTER}", re.I)),
    # 21-22.08, 30.06-01.07, 10.05 (bez roku; miesiąc dwucyfrowy)
    ("short", re.compile(rf"(?:(?P<d1>{_D})(?:\.(?P<m1>0[1-9]|1[0-2]))?{_SEP})?"
                         rf"(?<![\d.,:/])(?P<d2>{_D2})\.(?P<m2>0[1-9]|1[0-2])(?!\d|[.,:]\d){_NOT_UNIT}", re.I)),
]

_LINK_RX = re.compile(r"\[link:[^\]]*\]|https?://\S+")
_SEASON_RX = re.compile(r"\b(?:sezon\w*|season|saison|termin\w*|kalendarz\w*|calendar|harmonogram\w*|bilet\w*|"
                        r"track[ -]?days?|torowania)[ \t]+(?:na[ \t]+)?(20\d\d)(?!\d|[-./]\d)", re.I)
# Daty, które nie są terminem jazdy: koniec promocji, zapisy, aktualizacja strony
_DEADLINE_RX = re.compile(r"(?:\b(?:do|until|till|by)|ważn\w*|aktualizac\w*|zaktualizowan\w*|opublikowan\w*|dodano|"
                          r"zapisy od|sprzedaż od)(?:[ \t]+dnia)?[ \t:]*$", re.I)
_CLOCK_RX = re.compile(r"(?:\bgodz(?:\.|ina|inie|iny)?|\bstart|\bo)[ \t:]*$", re.I)
_VAGUE_RX = re.compile(
    r"\b(?:pierwsz|drug|trzeci|czwart|ostatni|przyszł|najbliższ|następn)\w*[ \t]+"
    r"(?:weekend|poniedział|wtor|śro|czwart|piąt|sobot|niedziel)|\b(?:jutro|pojutrze|za tydzień)\b|"
    r"\b(?:first|last|next)[ \t]+(?:weekend|saturday|sunday)", re.I)
_NOISE_RX = re.compile(r"(?<![\d.,])(\d{2,3})[ \t]*db\b", re.I)
_ACCOUNT_RX = re.compile(r"log-?in|logowanie|zaloguj|register|rejestracja|koszyk|basket|cart", re.I)
# serwisy, do których linkuje też sam organizator (zapisy, media społecznościowe)
_SHARED_SITE_RX = re.compile(r"//(?:[\w-]+\.)*(?:facebook|fb|instagram|youtube|youtu|tiktok|whatsapp|wa|google|goo|"
                             r"forms|eventbrite|messenger)\.\w+", re.I)
# opłaty, które nie są ceną udziału
_EXTRA_COST_RX = re.compile(r"zalicz|zadat|kaucj|wypoż|wynaj|dopłat|ubezpiecz|deposit|rental", re.I)
_SOLD_OUT_RX = re.compile(r"wyprzedan|brak (?:wolnych )?miejsc|sold[ -]?out|ausverkauft", re.I)


@dataclass
class PageDate:
    start: date
    end: date | None
    pos: int
    stop: int
    tracks: set[str] = field(default_factory=set)  # znane tory wymienione przy tej dacie
    near: str = ""                                 # tekst obok daty, w którym szukano toru (uproszczony)
    block: str = ""                                # tekst (z linkami) od tej daty do następnej

    def names(self, track: str | None, track_text: str = "") -> bool:
        """Czy przy tej dacie stoi dany tor - z listy znanych albo dosłownie tak, jak podał go model."""
        folded = _fold(track_text)
        return bool(track and track in self.tracks) or bool(
            len(folded) >= 4 and re.search(rf"\b{re.escape(folded)}\b", self.near))

    @property
    def label(self) -> str:
        if self.end is None:
            return self.start.strftime("%d.%m.%Y")
        return f"{self.start:%d.%m}–{self.end:%d.%m.%Y}"


def _month(text: str | None) -> int | None:
    text = (text or "").strip().rstrip(".").lower()
    return next((n for p, n in _MONTH_STEMS if text and re.fullmatch(p, text)), None)


def _date(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def season_year(text: str) -> int | None:
    """Rok sezonu z nagłówka („Terminy 2027”, „sezon 2027”) - tylko gdy strona podaje dokładnie jeden."""
    years = {int(y) for y in _SEASON_RX.findall(_LINK_RX.sub(" ", text))}
    return years.pop() if len(years) == 1 else None


def _resolve_year(m: int, d: int, ref: date, season: int | None) -> int:
    if season:
        return season
    this_year = _date(ref.year, m, d)
    return ref.year if this_year is not None and this_year >= ref else ref.year + 1


def _year_later_in_line(text: str, pos: int) -> int | None:
    """„1-3 Maja - Majówka 2027”: rok kilka słów po dacie, w tej samej linii i bez innych cyfr pomiędzy."""
    m = re.match(r"[^\d\n]{0,30}(?<!\d)(20\d\d)(?![\d]|[-./]\d)", text[pos:pos + 40])
    return int(m.group(1)) if m else None


def _parse(kind: str, m: re.Match, text: str, ref: date, season: int | None) -> list[tuple[date, date | None]]:
    g = m.groupdict()
    if kind == "iso":
        y = int(g["y"])
        start = _date(y, int(g["m1"]), int(g["d1"]))
        end = _date(int(g["y2"] or y), int(g["m2"] or g["m1"]), int(g["d2"])) if g["d2"] else None
        return [(start, end)] if start else []

    if kind == "mond":
        m1 = _month(g["m1"])
        m2 = _month(g.get("m2")) or m1
        d1, d2 = int(g["d1"]), int(g["d2"]) if g["d2"] else None
    else:
        m2 = _month(g["m2"]) if kind == "dmon" else int(g["m2"])
        m1 = (_month(g["m1"]) if kind == "dmon" else int(g["m1"]) if g["m1"] else None) or m2
        d1, d2 = (int(g["d1"]), int(g["d2"])) if g["d1"] else (int(g["d2"]), None)
        if not g["d1"]:
            m1 = m2
    if not m1 or not m2:
        return []

    raw = g.get("y")
    if raw:
        year = int(raw) + (2000 if len(raw) == 2 else 0)
        # rok stoi przy dacie końcowej: „30.12-2.01.2027” zaczyna się rok wcześniej
        y1, y2 = (year - 1 if m1 > m2 else year), year
    else:
        y1 = _year_later_in_line(text, m.end()) or _resolve_year(m1, d1, ref, season)
        y2 = y1 + 1 if m1 > m2 else y1
    start = _date(y1, m1, d1)
    if start is None:
        return []
    out: list[tuple[date, date | None]] = []
    for extra in re.findall(r"\d+", g.get("list") or ""):
        if single := _date(y1, m1, int(extra)):
            out.append((single, None))
    out.append((start, _date(y2, m2, d2) if d2 else None))
    return out


def find_dates(text: str, ref: date, tracks: tuple[Track, ...] | None = None) -> list[PageDate]:
    """Wszystkie terminy z tekstu strony w kolejności występowania. Adresy linków są pomijane (bywają
    skopiowane ze starego wydarzenia), podobnie końce promocji („ważna do 2027-02-08”)."""
    plain = _LINK_RX.sub(lambda m: " " * len(m.group()), text)
    season = season_year(text)
    masked = plain
    found: list[PageDate] = []
    for kind, rx in _PATTERNS:
        taken: list[tuple[int, int]] = []
        for m in rx.finditer(masked):
            parsed = _parse(kind, m, plain, ref, season)
            if not parsed:
                continue
            taken.append(m.span())
            line_start = plain.rfind("\n", 0, m.start()) + 1
            before = plain[max(line_start, m.start() - 30):m.start()]
            if _DEADLINE_RX.search(before) or (kind == "short" and _CLOCK_RX.search(before)):
                continue
            for start, end in parsed:
                if end is not None and (end <= start or end - start > timedelta(days=MAX_EVENT_DAYS)):
                    if end != start:
                        continue
                    end = None
                found.append(PageDate(start, end, m.start(), m.end()))
        for a, b in taken:
            masked = masked[:a] + "#" * (b - a) + masked[b:]
    found.sort(key=lambda p: (p.pos, p.start))
    _describe(found, text, plain, load_tracks() if tracks is None else tracks)
    return found


def _tracks_in(text: str, tracks: tuple[Track, ...]) -> set[str]:
    folded = _fold(text)
    return {t.name for t in tracks for a in t.aliases if len(a) >= 4 and re.search(rf"\b{re.escape(a)}\b", folded)}


def _lines_above(text: str, prev_stop: int, line_start: int) -> list[str]:
    """Do 2 linii nad datą, bez linii z poprzednią datą (jej reszta opisuje poprzedni termin)."""
    if prev_stop:
        prev_stop = text.find("\n", prev_stop) + 1 or len(text)
    return text[prev_stop:line_start].splitlines()[-2:] if line_start > prev_stop else []


def _describe(found: list[PageDate], text: str, plain: str, tracks: tuple[Track, ...]) -> None:
    """Dopisuje do każdej daty tekst do następnej daty oraz tory wymienione tuż obok."""
    positions = sorted({p.pos for p in found})
    for p in found:
        nxt = next((x for x in positions if x > p.pos), len(text))
        prev_stop = max((q.stop for q in found if q.pos < p.pos), default=0)
        p.block = text[p.pos:nxt]
        line_a = plain.rfind("\n", 0, p.pos) + 1
        line_b = plain.find("\n", p.stop)
        line_b = len(plain) if line_b < 0 else line_b
        around = plain[max(line_a, prev_stop):min(line_b, nxt)]
        p.near, p.tracks = _fold(around), _tracks_in(around, tracks)
        if not p.tracks:  # tor w sąsiednich liniach: do 2 wyżej i 3 niżej, bez wchodzenia w inny termin
            above = _lines_above(plain, prev_stop, line_a)
            below = plain[line_b:nxt].splitlines()[:4] if nxt > line_b else []
            around = "\n".join([*above, around, *below])
            p.near, p.tracks = _fold(around), _tracks_in(around, tracks)


def has_vague_date(text: str) -> bool:
    """Czy tekst podaje termin opisowo („pierwszy weekend lipca”, „w przyszłą sobotę”)."""
    return bool(_VAGUE_RX.search(_LINK_RX.sub(" ", text)))


_ORDINALS = {"pierwsz": 1, "first": 1, "drug": 2, "second": 2, "trzeci": 3, "third": 3, "czwart": 4, "fourth": 4,
             "ostatni": -1, "last": -1}
_MONTH_WEEKEND_RX = re.compile(rf"\b(?P<n>{'|'.join(_ORDINALS)})\w*[ \t]+weekend(?:[ \t]+(?:w|of|in))?[ \t]+"
                               rf"(?P<m>{_MONTH})(?:,?[ \t]*(?P<y>20\d\d)(?!\d))?", re.I)


def month_weekends(text: str, ref: date) -> list[tuple[date, str]]:
    """„pierwszy weekend lipca 2027” -> (sobota, opis). Pierwszy weekend to ten z pierwszą sobotą miesiąca."""
    plain = _LINK_RX.sub(" ", text)
    season = season_year(text)
    out: dict[date, str] = {}
    for m in _MONTH_WEEKEND_RX.finditer(plain):
        month, n = _month(m["m"]), _ORDINALS[m["n"].lower()]
        if month is None:
            continue

        def saturday(year: int) -> date:
            first = date(year, month, 1)
            first += timedelta(days=(5 - first.weekday()) % 7)
            if n > 0:
                return first + timedelta(weeks=n - 1)
            return max(d for w in range(5) if (d := first + timedelta(weeks=w)).month == month)

        year = int(m["y"]) if m["y"] else season
        day = saturday(year or ref.year)
        if not year and day < ref:
            day = saturday(ref.year + 1)
        out.setdefault(day, " ".join(m.group().split()))
    return list(out.items())


def noise_limits(text: str) -> set[int]:
    """Limity hałasu ze strony („98 db”) - model bierze je za liczbę miejsc albo cenę."""
    return {int(n) for n in _NOISE_RX.findall(text)}


def number_used_otherwise(text: str, n: int, what: str) -> bool:
    """Czy liczba ``n`` występuje na stronie jako miejsca (``seats``) lub cena (``price``), a nie tylko jako dB."""
    if what == "price":
        rx = rf"(?<![\d.,]){n}(?:[.,]00)?[ \t\n]*(?:zł|pln|eur|€|czk|huf)"
    else:
        rx = (rf"(?<![\d.,]){n}[ \t]*(?:/[ \t]*\d+|(?:\w+[ \t]+)?(?:miejsc|spots?|seats?|places?))"
              rf"|(?:miejsc\w*|spots?|seats?)[^\d\n]{{0,15}}{n}(?![\d.,]\d|[ \t]*db)")
    return re.search(rx, text, re.I) is not None


_NUMBER = r"(?<![\d.,])(?:\d{1,3}(?:[ \u00a0.,]\d{3})+|\d+)(?:[.,]\d{1,2})?(?![\d])"
_AMOUNT_RX = re.compile(rf"{_NUMBER}\s*(?:zł|pln|eur|€|czk|huf)|€\s*{_NUMBER}", re.I)


def _to_number(text: str) -> float:
    """„1,222.00”, „1 260,00”, „1090” -> liczba (ostatni separator z 1-2 cyframi to grosze)."""
    m = re.fullmatch(r"(.*?)(?:[.,](\d{1,2}))?", text)
    return float(re.sub(r"\D", "", m.group(1)) + "." + (m.group(2) or "0"))


def price_in_block(block: str, price: float) -> bool | None:
    """Czy cena stoi przy tym terminie; None - przy terminie nie ma żadnych cen, więc nie da się sprawdzić."""
    plain = _LINK_RX.sub(" ", block)
    if not _AMOUNT_RX.search(plain):
        return None
    return any(abs(_to_number(n) - price) < 0.01 for n in re.findall(_NUMBER, _NOISE_RX.sub(" ", plain)))


_PRICE_RANGE_RX = re.compile(rf"\b(?:od|from|ab)[ \t]+(?P<a>{_NUMBER})(?:[ \t]*(?:zł|pln|eur|€|czk|huf))?"
                             rf"(?:[ \t]*(?:do|to|bis|[-–—])[ \t]*{_NUMBER})?[ \t]*(?P<c>zł|pln|eur|€|czk|huf)", re.I)
_CURRENCIES = {"zł": "PLN", "€": "EUR"}


def lowest_price(note: str | None, text: str | None = None) -> tuple[float, str] | None:
    """Najniższa cena z opisu „od 450 do 650 zł zależnie od grupy” -> (450, „PLN”).

    Model zapisuje czasem sam opis, bez liczby. Gdy znany jest tekst strony, cena musi w nim stać. Inne opisy
    (np. „zaliczka 100 zł”) zostają bez liczby - nie wiadomo, czy to cena udziału.
    """
    m = _PRICE_RANGE_RX.search(note or "")
    if m is None or _EXTRA_COST_RX.search(note):
        return None
    price = _to_number(m["a"])
    if text is not None and not price_in_block(text, price):
        return None
    return price, _CURRENCIES.get(m["c"].lower(), m["c"].upper())


def is_sold_out(block: str) -> bool:
    return bool(_SOLD_OUT_RX.search(block))


@dataclass
class DateCheck:
    """Wynik sprawdzenia daty z modelu ze stroną."""

    start: date
    end: date | None
    match: PageDate | None = None
    note: str | None = None     # co poprawiono
    approximate: bool = False   # strona podaje termin tylko opisowo
    end_removed: bool = False   # model podał zakres, a na stronie jest jeden dzień
    problem: str | None = None  # powód odrzucenia


class PageDates:
    """Daty jednej strony i sprawdzanie z nimi terminów zwróconych przez model."""

    def __init__(self, text: str, ref: date, tracks: tuple[Track, ...] | None = None,
                 detail_url: str | None = None):
        self.text = text
        self.ref = ref
        self.dates = find_dates(text, ref, tracks)
        self.noise = noise_limits(text)
        self.vague = has_vague_date(text)
        # strona, która zwykle podaje tor przy terminie (część torów może być spoza listy) - można sprawdzić
        # parę data + tor
        self.names_tracks = bool(self.dates) and 2 * sum(bool(p.tracks) for p in self.dates) >= len(self.dates)
        # przy długiej liście brak szukanego toru obok daty też jest znaczący (tam stoi tor spoza listy)
        self.long_list = len(self.dates) >= 5
        # podstrona jednego wydarzenia: data z jej adresu, o ile potwierdza ją treść
        self.own: PageDate | None = None
        if detail_url:
            slug = re.sub(r"(?<=\d)-(?=\d)", ".", detail_url.rstrip("/").rsplit("/", 1)[-1])
            m = re.search(r"(?<!\d)(\d{1,2})\.(\d{1,2})\.(20\d\d|\d\d)$", slug)
            if m:
                y = int(m.group(3)) + (2000 if len(m.group(3)) == 2 else 0)
                day = _date(y, int(m.group(2)), int(m.group(1)))
                self.own = next((p for p in self.dates if p.start == day), None)

    def check(self, start: date, end: date | None, *, name: str = "", url: str | None = None,
              track: str | None = None, track_text: str = "") -> DateCheck:
        hit, why = self._find(start, end, name, url, track, track_text)
        if hit is None:
            if self.vague:
                return self._from_description(start, end)
            return DateCheck(start, end, problem=f"daty {start:%d.%m.%Y} nie ma na stronie źródła")
        if self.names_tracks and track:
            same_day = [p for p in self.dates if p.start == hit.start]
            if not any(p.names(track, track_text) or not (p.tracks or self.long_list) for p in same_day):
                there = ", ".join(sorted(set().union(*(p.tracks for p in same_day)))) or "spoza listy torów"
                return DateCheck(start, end, problem=f"na stronie termin {hit.label} dotyczy innego toru ({there}), "
                                                     f"a nie: {track}")
        new_end = hit.end
        if hit.end is None and end is not None and any(p.start == end for p in self.dates) \
                and timedelta(0) < end - hit.start <= timedelta(days=MAX_EVENT_DAYS) and hit.start == start \
                and not self._own_link(hit, url):
            new_end = end  # „10 i 11 maja” - strona wymienia oba dni osobno
        note = None
        if hit.start != start:
            note = f"data poprawiona według strony ({why}; model podał {start:%d.%m.%Y})"
        elif new_end != end and new_end is not None:
            note = "data zakończenia poprawiona według strony"
        return DateCheck(hit.start, new_end, match=hit, note=note, end_removed=end is not None and new_end is None)

    def _from_description(self, start: date, end: date | None) -> DateCheck:
        """Termin podany opisowo: „pierwszy weekend lipca” liczy kod, resztę („za tydzień”) wyznacza model."""
        note = "data przybliżona - strona nie podaje dokładnego dnia"
        weekends = [(d, text) for d, text in month_weekends(self.text, self.ref) if d.month == start.month]
        if len(weekends) == 1:
            saturday, text = weekends[0]
            sunday = saturday + timedelta(days=1)
            if start not in (saturday, sunday) or end not in (None, sunday):
                return DateCheck(saturday, sunday if end else None, approximate=True,
                                 note=f"{note}; z opisu „{text}” wyliczono {saturday:%d.%m.%Y} "
                                      f"(model podał {start:%d.%m.%Y})")
        return DateCheck(start, end, note=note, approximate=True)

    def _own_link(self, p: PageDate, url: str | None) -> bool:
        """Czy link wydarzenia stoi przy tej dacie i przy żadnej innej."""
        link = f"[link: {url}]"
        if not url or link not in p.block[:1000]:  # dalej to już raczej stopka strony niż opis terminu
            return False
        same = {q.pos: q.block for q in self.dates if (q.start, q.end) == (p.start, p.end)}
        return self.text.count(link) == sum(b.count(link) for b in same.values())

    def _find(self, start: date, end: date | None, name: str, url: str | None, track: str | None,
              track_text: str) -> tuple[PageDate | None, str]:
        if self.own is not None:
            return self.own, "data z adresu podstrony"

        def best(cands: list[PageDate]) -> PageDate:
            # ten sam dzień kilka razy na stronie: najpierw pasujący link, potem tor, potem data końca z modelu
            return max(cands, key=lambda p: (self._own_link(p, url), p.names(track, track_text),
                                             end is not None and p.end == end, p.end is not None))

        named = find_dates(name, self.ref, ()) if name else []
        if len(named) == 1:  # data w samej nazwie wydarzenia, np. „PIT BIKE; 23.01.27”
            n = named[0].start
            if cands := [p for p in self.dates if (p.start.day, p.start.month) == (n.day, n.month)]:
                return best(cands), "data z nazwy"
        if cands := [p for p in self.dates if p.start == start]:
            return best(cands), ""
        if cands := [p for p in self.dates if (p.start.day, p.start.month) == (start.day, start.month)]:
            return best(cands), "rok"
        # data wyszukiwania, której nie ma na stronie, to zmyślony termin - nie szukamy dla niej innej daty
        if start != self.ref and (cands := [p for p in self.dates if self._own_link(p, url)]):
            return cands[0], "data przy linku"
        return None, ""

    def missing_dates(self, events: list[tuple[date, date | None, str]]) -> list[PageDate]:
        """Przyszłe terminy ze strony, których nie ma wśród ``events`` (początek, koniec, tor)."""
        spans = {(p.start, p.end) for p in self.dates}
        out: dict[str, PageDate] = {}
        for p in self.dates:
            if p.start < self.ref:
                continue
            # termin dwudniowy nie zastępuje jednodniowego z tego samego dnia, jeśli strona podaje oba
            if any((e == p.end or (p.end is None and (s, e) not in spans))
                   and (not (p.tracks and self.names_tracks) or p.names(t, t))
                   for s, e, t in events if s == p.start):
                continue
            out.setdefault(self.describe(p), p)
        return list(out.values())

    def at(self, start: date, end: date | None, track: str) -> PageDate | None:
        """Miejsce na stronie opisujące termin; None, gdy tego dnia jest kilka różnych i nie wiadomo, które."""
        cands = [p for p in self.dates if (p.start, p.end) == (start, end)]
        named = [p for p in cands if p.names(track, track)] or cands
        return named[0] if len({(tuple(sorted(p.tracks)), p.block) for p in named}) == 1 else None

    def foreign_prices(self, events: list[tuple[date, date | None, str, float | None]]) -> list[tuple[int, PageDate]]:
        """Numery terminów z ceną, której przy nich na stronie nie ma (model przepisał ją z innego terminu).

        Tylko dla stron, na których cena stoi po dacie: tam zgadza się ona dla zdecydowanej większości terminów.
        """
        wrong, right = [], 0
        for i, (start, end, track, price) in enumerate(events):
            p = self.at(start, end, track) if price is not None else None
            ok = price_in_block(p.block, price) if p else None
            if ok:
                right += 1
            elif ok is False:
                wrong.append((i, p))
        return wrong if right >= 2 and right >= 3 * len(wrong) else []

    @staticmethod
    def describe(p: PageDate) -> str:
        return p.label + (f" {next(iter(p.tracks))}" if len(p.tracks) == 1 else "")

    def own_page(self, p: PageDate) -> str | None:
        """Podstrona terminu: link przy dacie, który nie występuje przy innych terminach (i nie jest logowaniem)."""
        return next((u for u in self.near_links(p) if self._own_link(p, u) and not _ACCOUNT_RX.search(u)), None)

    def near_links(self, p: PageDate) -> list[str]:
        """Linki z linii z datą i 4 następnych (bez wchodzenia w kolejny termin)."""
        return re.findall(r"\[link: ([^\]\s]+)\]", "\n".join(p.block.split("\n")[:5]))

    def other_site_link(self, p: PageDate, base: str) -> str | None:
        """Link do innej strony, gdy termin należy do kogoś innego („nasi znajomi organizują…”), inaczej None.

        Tylko na stronach, których terminy mają zwykle własne podstrony: organizator, który wszystkie zapisy
        prowadzi w obcym serwisie, dalej ma swoje terminy.
        """
        def links(q: PageDate) -> list[str]:
            return [u for u in (urljoin(base, u) for u in self.near_links(q))
                    if u.startswith(("http://", "https://")) and not _SHARED_SITE_RX.search(u)]

        mine = links(p)
        if not mine or any(same_site(u, base) for u in mine):
            return None
        others = [q for q in self.dates if (q.start, q.end) != (p.start, p.end)]
        own = sum(any(same_site(u, base) for u in links(q)) for q in others)
        return mine[0] if own >= 2 and 2 * own > len(others) else None

    def excerpt(self, p: PageDate) -> str:
        """Fragment strony o jednym terminie: dwie linie przed datą (bywa tam tytuł) i tekst do następnej daty."""
        prev_stop = max((q.stop for q in self.dates if q.pos < p.pos), default=0)
        line_a = self.text.rfind("\n", 0, p.pos) + 1
        above = _lines_above(self.text, prev_stop, line_a)
        head = self.text[max(line_a, prev_stop):p.pos]
        return "\n".join([*above, head + p.block[:2000]])

    def text_about(self, start: date) -> str | None:
        """Tekst podstrony bez końcówki o innych terminach („podobne produkty”); None, gdy nie ma na niej tej daty."""
        first = next((p.pos for p in self.dates if p.start == start), None)
        if first is None:
            return None
        return self.text[:next((p.pos for p in self.dates if p.pos > first and p.start != start), len(self.text))]
