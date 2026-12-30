"""Zapis dat wydarzeń w interfejsie i odpowiedziach - jeden dla wszystkich agentów."""

from __future__ import annotations

from datetime import date


def date_range(start: date, end: date | None = None, year: bool = True) -> str:
    """„21.06.2027”, „21-22.06.2027”, „31.05-01.06.2027” (bez roku: „21-22.06”) - zawsze widać ostatni dzień."""
    tail = "%d.%m.%Y" if year else "%d.%m"
    if end is None or end <= start:
        return f"{start:{tail}}"
    if start.year != end.year:
        return f"{start:%d.%m.%Y}-{end:%d.%m.%Y}"
    return f"{start:%d}-{end:{tail}}" if start.month == end.month else f"{start:%d.%m}-{end:{tail}}"
