"""Narzędzie agenta: odczyt strony zapisów z kalendarzem i kartami terminów (np. zapisy.ok2race.pl) - bez modelu.

Strona ma dwie części:
* karty „Najbliższe terminy”: data, godziny, miejsce, cena „od”, wolne miejsca w każdej grupie, link do zapisu,
* kalendarz bieżącego miesiąca: opisy przycisków (``aria-label``) z nazwą, godzinami i tym, czy są miejsca.

Terminów z kalendarza, które nie mają karty, strona nie opisuje szerzej: miejsce bierzemy z karty o tej samej nazwie,
a ceny i liczby miejsc nie podajemy. Stron zapisu (/zapis/…) i kolejnych miesięcy (/api/…) nie pobieramy -
zabrania tego robots.txt.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from urllib.parse import urljoin

from bs4 import BeautifulSoup, Tag

from trackday.models import EventVariant
from trackday.tools.html_clean import reveal_streamed

MAX_TEXT = 120
SOLD_OUT_NOTE = "brak miejsc lub zapisy zamknięte"

_MONTHS = ["stycznia", "lutego", "marca", "kwietnia", "maja", "czerwca", "lipca", "sierpnia", "września",
           "października", "listopada", "grudnia"]
_DATE = rf"(\d{{1,2}}) ({'|'.join(_MONTHS)}) (\d{{4}})"
_DATE_RX = re.compile(_DATE, re.I)
_DAY_RX = re.compile(rf"^\w+, {_DATE}: (.+)$", re.I | re.S)
_MARK_RX = re.compile(r"(?:^|; )(.+?), (\d{1,2}:\d{2})\s*[–-]\s*\d{1,2}:\d{2} — ([^;]+)")
_TIME_RX = re.compile(r"\b(\d{1,2}:\d{2})\b")
_PRICE_RX = re.compile(r"^(?:od\s+)?(\d[\d\s]*(?:[.,]\d{1,2})?)\s*zł$", re.I)
_SEATS_RX = re.compile(r"(\d+)\s*/\s*(\d+)\s+woln", re.I)
_SIGNUP_URL_RX = re.compile(r"/zapis/[a-z0-9]{20,}/?$")


@dataclass
class SignupEvent:
    name: str
    day: date
    start_time: str
    place: str
    url: str | None = None  # None = tylko w kalendarzu, bez karty
    price: float | None = None
    price_note: str | None = None
    variants: list[EventVariant] = field(default_factory=list)
    seats_left: int | None = None
    note: str | None = None


@dataclass
class SignupPage:
    events: list[SignupEvent] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def find(self, day: date, start_time: str | None, name: str, url: str) -> SignupEvent | None:
        """Termin o tym linku, a bez niego - z tego samego dnia, o tej samej godzinie i nazwie."""
        by_url = next((e for e in self.events if e.url == url), None)
        return by_url or next((e for e in self.events if e.day == day and e.name == name
                               and (start_time is None or e.start_time == start_time)), None)


def is_signup_url(url: str) -> bool:
    """Adres formularza zapisu na jeden termin (robots.txt nie pozwala go pobierać)."""
    return bool(_SIGNUP_URL_RX.search(url))


def _text(tag: Tag | None) -> str:
    return " ".join(tag.get_text(" ", strip=True).split())[:MAX_TEXT] if tag else ""


def _date(day: str, month: str, year: str) -> date | None:
    try:
        return date(int(year), _MONTHS.index(month.lower()) + 1, int(day))
    except ValueError:
        return None


def _hhmm(text: str) -> str:
    return text.zfill(5)


def _group(li: Tag) -> EventVariant | None:
    label = _text(li.find("span"))
    info = " ".join(li.get_text(" ", strip=True).split())
    info = info.removeprefix(label).lstrip(" :")[:MAX_TEXT]
    if not label:
        return None
    m = _SEATS_RX.search(info)
    seats = int(m[1]) if m else 0 if info.lower().startswith("brak miejsc") else None
    return EventVariant(options={"Grupa": label}, group=label, seats_left=seats, availability_note=info or None)


def _card(art: Tag, base_url: str) -> SignupEvent | None:
    """Karta terminu; None, gdy brakuje daty, godziny, miejsca albo linku do zapisu."""
    link = next((a for a in art.find_all("a", href=True) if is_signup_url(a["href"])), None)
    time_tag = art.find("time")
    when = _DATE_RX.search(art.get_text(" ", strip=True))
    hour = _TIME_RX.search(_text(time_tag))
    day = _date(*when.groups()) if when else None
    place = _text(time_tag.find_next_sibling("span")).lstrip("· ").split(",")[0].strip() if time_tag else ""
    name = _text(art.find(["h2", "h3", "h4"]))
    if not (link and day and hour and place and name):
        return None
    ev = SignupEvent(name, day, _hhmm(hour[1]), place, urljoin(base_url, link["href"]))
    for p in art.find_all("p"):
        if m := _PRICE_RX.match(_text(p)):
            ev.price, ev.price_note = float(re.sub(r"\s", "", m[1]).replace(",", ".")), _text(p)
            break
    ev.variants = [v for v in map(_group, art.select("ul > li")) if v]
    return ev


def read_signup_page(html: str, base_url: str) -> SignupPage | None:
    """Terminy ze strony zapisów albo None, gdy to inna strona (wtedy czyta ją model)."""
    if "/zapis/" not in html or "<article" not in html:
        return None
    soup = BeautifulSoup(html, "html.parser")
    reveal_streamed(soup)
    arts = [a for a in soup.find_all("article")
            if a.find("time") and not a.find_parent(hidden=True)]
    page = SignupPage([ev for a in arts if (ev := _card(a, base_url))])
    if not page.events:
        return None
    if len(page.events) < len(arts):
        page.warnings.append(f"Nie odczytano {len(arts) - len(page.events)} z {len(arts)} kart terminów - "
                             f"sprawdź je na stronie.")
    places: dict[str, set[str]] = {}
    for e in page.events:
        places.setdefault(e.name, set()).add(e.place)
    have = {(e.day, e.start_time, e.name) for e in page.events}
    unplaced = []
    for b in soup.find_all("button", attrs={"aria-label": True}):
        m = _DAY_RX.match(b["aria-label"])
        day = _date(*m.groups()[:3]) if m and not b.find_parent(hidden=True) else None
        if day is None:
            continue
        for name, hour, status in _MARK_RX.findall(m[4]):
            name, hour, status = name[:MAX_TEXT], _hhmm(hour), status.strip()[:MAX_TEXT]
            if (day, hour, name) in have:
                continue
            have.add((day, hour, name))
            if len(places.get(name, ())) != 1:  # nie zgadujemy, na którym torze
                unplaced.append(f"{day:%d.%m.%Y} {name}")
                continue
            page.events.append(SignupEvent(name, day, hour, next(iter(places[name])), note=status,
                                           seats_left=0 if status.lower().startswith("brak miejsc") else None))
    if unplaced:
        page.warnings.append("Kalendarz nie podaje toru tych terminów - pominięto: " + ", ".join(unplaced[:10]))
    page.events.sort(key=lambda e: (e.day, e.start_time))
    return page


def without_numbers(variants: list[EventVariant], ev: SignupEvent) -> list[EventVariant]:
    """Znane wcześniej grupy terminu, który jest teraz tylko w kalendarzu: stare liczby miejsc są nieaktualne."""
    return [v.model_copy(update={"seats_left": ev.seats_left, "availability_note": ev.note}) for v in variants]
