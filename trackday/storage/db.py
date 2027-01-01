"""Repozytorium SQLite: wydarzenia, historia liczby miejsc (pod Agenta 4) i przebiegi agenta."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterator

from trackday.models import (EventVariant, GeoPoint, ScoutReport, SeatAlert, Source, TrackDayEvent, TrackDef,
                             WatchItem)

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id            TEXT PRIMARY KEY,
    date_start    TEXT NOT NULL,
    date_end      TEXT,
    track         TEXT NOT NULL,
    organizer     TEXT NOT NULL,
    price_pln     REAL,
    seats_left    INTEGER,
    data          TEXT NOT NULL,          -- pełny JSON TrackDayEvent
    first_seen    TEXT NOT NULL,
    last_seen     TEXT NOT NULL,
    missing_since TEXT,                   -- od kiedy terminu nie ma na stronie źródła (NULL = jest)
    reported_at   TEXT,                   -- kiedy użytkownik zgłosił termin jako błędny (NULL = niezgłoszony)
    corrections   TEXT,                   -- JSON: {"original": termin od agenta, "fields": pola poprawione ręcznie}
    deleted_at    TEXT                    -- kiedy użytkownik usunął termin (NULL = nieusunięty)
);
CREATE INDEX IF NOT EXISTS idx_events_date ON events(date_start);

CREATE TABLE IF NOT EXISTS seat_history (
    event_id    TEXT NOT NULL REFERENCES events(id),
    checked_at  TEXT NOT NULL,
    seats_left  INTEGER,
    PRIMARY KEY (event_id, checked_at)
);

-- Historia miejsc na poziomie wyboru (sesja × grupa) - dla terminów ze sklepów z wariantami
CREATE TABLE IF NOT EXISTS choice_history (
    event_id    TEXT NOT NULL,
    choice      TEXT NOT NULL,
    checked_at  TEXT NOT NULL,
    seats_left  INTEGER,
    PRIMARY KEY (event_id, choice, checked_at)
);

-- Obserwowane terminy Strażnika Miejsc; choice = '' oznacza cały termin
CREATE TABLE IF NOT EXISTS watchlist (
    event_id    TEXT NOT NULL,
    choice      TEXT NOT NULL DEFAULT '',
    threshold   INTEGER NOT NULL,
    added_at    TEXT NOT NULL,
    last_seats  INTEGER,                  -- liczba miejsc przy ostatnim sprawdzeniu przez Strażnika
    PRIMARY KEY (event_id, choice)
);

CREATE TABLE IF NOT EXISTS alerts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id    TEXT NOT NULL,
    choice      TEXT NOT NULL DEFAULT '',
    kind        TEXT NOT NULL,
    seats_left  INTEGER NOT NULL,
    threshold   INTEGER NOT NULL,
    created_at  TEXT NOT NULL,
    read_at     TEXT
);

CREATE TABLE IF NOT EXISTS runs (
    run_id      TEXT PRIMARY KEY,
    started_at  TEXT NOT NULL,
    model       TEXT NOT NULL,
    n_events    INTEGER NOT NULL,
    report      TEXT NOT NULL             -- pełny JSON ScoutReport
);

-- Stała lista źródeł przeszukiwanych przez agenta (edytowana w zakładce "Źródła")
CREATE TABLE IF NOT EXISTS sources (
    id          TEXT PRIMARY KEY,
    position    INTEGER NOT NULL,
    data        TEXT NOT NULL             -- pełny JSON Source
);

-- Lista znanych torów z współrzędnymi (edytowana w zakładce "Tory")
CREATE TABLE IF NOT EXISTS tracks (
    position    INTEGER PRIMARY KEY,
    data        TEXT NOT NULL             -- pełny JSON TrackDef
);

-- Pamięć podręczna geokodowania Nawigatora (zasady Nominatim: nie pytać dwa razy o to samo)
CREATE TABLE IF NOT EXISTS geocache (
    query       TEXT PRIMARY KEY,         -- znormalizowane zapytanie (małe litery)
    data        TEXT NOT NULL,            -- pełny JSON GeoPoint
    saved_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key         TEXT PRIMARY KEY,
    value       TEXT
);
"""


@dataclass
class UpsertResult:
    added: int = 0
    updated: int = 0
    skipped: int = 0  # terminy usunięte wcześniej przez użytkownika
    ids: list[str | None] = field(default_factory=list)  # id w bazie, w kolejności terminów (None = pominięty)


# Pola poprawiane razem: po zmianie jednego zapamiętujemy całą grupę, żeby następne wyszukiwanie ich nie wymieszało.
CORRECTION_GROUPS = [("date_start", "date_end"), ("track", "track_known", "lat", "lon"),
                     ("price", "currency", "price_pln")]


def _apply_corrections(e: TrackDayEvent, fields: dict) -> TrackDayEvent:
    """Nakłada na termin pola poprawione przez użytkownika (mają pierwszeństwo przed wynikiem agenta)."""
    from trackday.tools.normalize import ISSUE_UNKNOWN_TRACK

    new = TrackDayEvent.model_validate(e.model_dump() | fields)
    if fields.get("track_known"):
        new.issues = [i for i in new.issues if i != ISSUE_UNKNOWN_TRACK]
    return new


def _event_from_row(row: tuple) -> TrackDayEvent:
    """(data, first_seen, last_seen, missing_since, reported_at) -> termin; daty z kolumn mają pierwszeństwo."""
    data, first, last, missing, reported = row
    return TrackDayEvent.model_validate_json(data).model_copy(update={
        "first_seen": datetime.fromisoformat(first), "last_seen": datetime.fromisoformat(last),
        "missing_since": datetime.fromisoformat(missing) if missing else None,
        "reported_at": datetime.fromisoformat(reported) if reported else None})


def _save_choices(c: sqlite3.Connection, event_id: str, at: datetime, variants: list[EventVariant]) -> None:
    from trackday.tools.seats import choice_label

    c.executemany("INSERT OR REPLACE INTO choice_history VALUES (?,?,?,?)",
                  [(event_id, choice_label(v), at.isoformat(), v.seats_left) for v in variants])


class EventRepository:
    def __init__(self, path: Path | str):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._mem_conn = sqlite3.connect(":memory:") if self.path == ":memory:" else None
        with self._conn() as c:
            c.executescript(SCHEMA)
            cols = {r[1] for r in c.execute("PRAGMA table_info(events)")}
            for col in ("missing_since", "reported_at", "corrections", "deleted_at"):
                if col not in cols:  # baza z wcześniejszej wersji aplikacji
                    c.execute(f"ALTER TABLE events ADD COLUMN {col} TEXT")
            for table, col in (("watchlist", "last_note"), ("alerts", "note")):
                if col not in {r[1] for r in c.execute(f"PRAGMA table_info({table})")}:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = self._mem_conn or sqlite3.connect(self.path)
        try:
            yield conn
            conn.commit()
        finally:
            if self._mem_conn is None:
                conn.close()

    # ---------------------------------------------------------------- zapis
    def upsert_events(self, events: list[TrackDayEvent]) -> UpsertResult:
        """Zapisuje terminy w bazie na stałe. Termin, który już jest zapisany u tego samego organizatora
        (ten sam dzień, tor i sesja - zob. ``same_stored_event``), jest aktualizowany pod dotychczasowym id,
        więc kolejne wyszukiwania nie tworzą duplikatów, a historia liczby miejsc jest ciągła.

        Decyzje użytkownika zostają: pola poprawione ręcznie nie są nadpisywane, a usunięty termin nie wraca
        (chyba że użytkownik sam doda go ręcznie w zakładce „Źródła”)."""
        from trackday.tools.normalize import merge_stored, same_stored_event

        now = datetime.now().replace(microsecond=0)
        res = UpsertResult()
        with self._conn() as c:
            # kandydaci do aktualizacji: zapisane terminy z tych samych dni
            dates = sorted({e.date_start.isoformat() for e in events})
            stored: dict[str, TrackDayEvent] = {}
            fixes: dict[str, dict] = {}  # id -> poprawki użytkownika
            originals: dict[str, TrackDayEvent] = {}  # id -> termin sprzed poprawek (taki znowu znajdzie agent)
            deleted: set[str] = set()

            def load(where: str, args: list[str]) -> None:
                for data, first, corr, gone in c.execute(
                        f"SELECT data, first_seen, corrections, deleted_at FROM events WHERE {where}", args):
                    ev = TrackDayEvent.model_validate_json(data)
                    stored[ev.id] = ev.model_copy(update={"first_seen": datetime.fromisoformat(first)})
                    if corr:
                        parsed = json.loads(corr)
                        fixes[ev.id] = parsed["fields"]
                        originals[ev.id] = TrackDayEvent.model_validate(parsed["original"])
                    if gone:
                        deleted.add(ev.id)

            load("corrections IS NOT NULL", [])  # poprawiony termin mógł mieć wcześniej inną datę
            for i in range(0, len(dates), 500):
                part = dates[i:i + 500]
                load(f"date_start IN ({','.join('?' * len(part))})", part)
            claimed: set[str] = set()  # zapisany termin aktualizuje co najwyżej jeden nowy z tej partii

            for e in events:
                cands = [o for o in [*stored.values(), *originals.values()]
                         if o.id not in claimed and same_stored_event(o, e)]
                # najpierw ten sam id, potem ta sama godzina, potem ten sam link, na końcu usunięte
                cands.sort(key=lambda o: (o.id != e.id, o.start_time != e.start_time, o.url != e.url,
                                          o.id in deleted))
                if cands and cands[0].id in deleted and not e.source_id.startswith("manual:"):
                    claimed.add(cands[0].id)
                    res.skipped += 1
                    res.ids.append(None)
                    continue
                if cands:
                    new = merge_stored(stored[cands[0].id], e)
                    if new.id in fixes:
                        new = _apply_corrections(new, fixes[new.id])
                    res.updated += 1
                else:
                    new_id, n = e.id, 0
                    while new_id in stored or new_id in claimed or c.execute(
                            "SELECT 1 FROM events WHERE id=?", (new_id,)).fetchone():
                        n += 1  # id zajęte przez inny termin (np. druga sesja tego dnia bez osobnej podstrony)
                        new_id = hashlib.sha1(f"{e.id}|{e.start_time}|{e.track_layout}|{e.url}|{n}".encode()
                                              ).hexdigest()[:12]
                    new = e.model_copy(update={"id": new_id, "first_seen": now})
                    res.added += 1
                new = new.model_copy(update={"first_seen": new.first_seen or now, "last_seen": now,
                                             "missing_since": None})
                claimed.add(new.id)
                stored[new.id] = new
                res.ids.append(new.id)
                c.execute(
                    """INSERT INTO events (id, date_start, date_end, track, organizer, price_pln, seats_left,
                                           data, first_seen, last_seen, missing_since)
                       VALUES (?,?,?,?,?,?,?,?,?,?,NULL)
                       ON CONFLICT(id) DO UPDATE SET
                         date_start=excluded.date_start, date_end=excluded.date_end, track=excluded.track,
                         organizer=excluded.organizer, price_pln=excluded.price_pln,
                         seats_left=excluded.seats_left, data=excluded.data, last_seen=excluded.last_seen,
                         reported_at=CASE WHEN deleted_at IS NULL THEN reported_at END,
                         missing_since=NULL, deleted_at=NULL""",
                    (new.id, new.date_start.isoformat(), new.date_end.isoformat() if new.date_end else None,
                     new.track, new.organizer, new.price_pln, new.seats_left, new.model_dump_json(),
                     new.first_seen.isoformat(timespec="seconds"), now.isoformat()),
                )
                c.execute("INSERT OR REPLACE INTO seat_history VALUES (?,?,?)",
                          (new.id, now.isoformat(), new.seats_left))
                _save_choices(c, new.id, now, new.variants)
        return res

    def save_run(self, report: ScoutReport) -> UpsertResult:
        """Zapisuje wynik przebiegu agenta. Terminy z wcześniejszych wyszukiwań zostają w bazie. Jeśli udany
        przebieg źródła nie znalazł już jakiegoś zapisanego terminu (odwołany, zdjęty ze strony), termin
        dostaje znacznik ``missing_since`` - widać go w widoku i można go ukryć filtrem."""
        res = self.upsert_events(report.events)
        report.events = [e.model_copy(update={"id": i}) for e, i in zip(report.events, res.ids) if i]
        ids = [i for i in res.ids if i]
        now = datetime.now().isoformat(timespec="seconds")
        with self._conn() as c:
            for sr in report.sources:
                if not sr.ok or sr.source_id == "pasted":
                    continue
                c.execute(f"""UPDATE events SET missing_since = ?
                              WHERE json_extract(data, '$.source_id') = ? AND missing_since IS NULL
                              AND id NOT IN ({",".join("?" * len(ids))})""", (now, sr.source_id, *ids))
            c.execute("INSERT OR REPLACE INTO runs VALUES (?,?,?,?,?)",
                      (report.run_id, report.started_at.isoformat(timespec="seconds"), report.model,
                       len(report.events), report.model_dump_json()))
        return res

    def set_reported(self, event_id: str, reported: bool) -> None:
        """Zgłoszenie terminu przez użytkownika jako błędnego („do weryfikacji”) albo cofnięcie zgłoszenia.
        Kolumny nie zmienia zapis wyników agenta, więc kolejne wyszukiwania zachowują zgłoszenie."""
        with self._conn() as c:
            c.execute("UPDATE events SET reported_at = ? WHERE id = ?",
                      (datetime.now().isoformat(timespec="seconds") if reported else None, event_id))

    def set_deleted(self, event_id: str, deleted: bool) -> None:
        """Usuwa termin na życzenie użytkownika albo go przywraca. Wiersz zostaje w bazie ze znacznikiem, bo bez
        niego następne wyszukiwanie znalazłoby ten sam termin na stronie i dodało go znowu."""
        with self._conn() as c:
            c.execute("UPDATE events SET deleted_at = ? WHERE id = ?",
                      (datetime.now().isoformat(timespec="seconds") if deleted else None, event_id))

    def correct_event(self, event_id: str, fields: dict) -> TrackDayEvent:
        """Zapisuje poprawki użytkownika i zdejmuje zgłoszenie. Zmienione pola są zapamiętywane, więc kolejne
        wyszukiwania ich nie nadpiszą - oprócz wolnych miejsc, które zmieniają się na bieżąco.
        Zgłasza ValueError przy niepoprawnych danych (np. koniec przed początkiem)."""
        with self._conn() as c:
            row = c.execute("SELECT data, corrections FROM events WHERE id = ? AND deleted_at IS NULL",
                            (event_id,)).fetchone()
            if row is None:
                raise ValueError("tego terminu nie ma już w bazie")
            old = TrackDayEvent.model_validate_json(row[0])
            new = _apply_corrections(old, fields)
            changed = {f for f in fields if getattr(new, f) != getattr(old, f)}
            for group in CORRECTION_GROUPS:
                if changed & set(group):
                    changed |= set(group)
            changed.discard("seats_left")
            corr = json.loads(row[1]) if row[1] else {"original": json.loads(row[0]), "fields": {}}
            corr["fields"] |= new.model_dump(mode="json", include=changed)
            c.execute("""UPDATE events SET date_start=?, date_end=?, track=?, organizer=?, price_pln=?, seats_left=?,
                                data=?, corrections=?, reported_at=NULL WHERE id=?""",
                      (new.date_start.isoformat(), new.date_end.isoformat() if new.date_end else None, new.track,
                       new.organizer, new.price_pln, new.seats_left, new.model_dump_json(),
                       json.dumps(corr, ensure_ascii=False) if corr["fields"] else None, event_id))
        return new

    def clear(self) -> None:
        """Usuwa zebrane terminy i przebiegi agenta. Lista źródeł zostaje."""
        with self._conn() as c:
            c.executescript("DELETE FROM seat_history; DELETE FROM choice_history; DELETE FROM watchlist; "
                            "DELETE FROM alerts; DELETE FROM events; DELETE FROM runs;")

    # ---------------------------------------------------------------- źródła
    def list_sources(self) -> list[Source]:
        with self._conn() as c:
            return [Source.model_validate_json(r[0])
                    for r in c.execute("SELECT data FROM sources ORDER BY position")]

    def save_sources(self, sources: list[Source]) -> None:
        """Zastępuje całą listę źródeł (kolejność = kolejność na liście)."""
        with self._conn() as c:
            c.execute("DELETE FROM sources")
            c.executemany("INSERT INTO sources VALUES (?,?,?)",
                          [(s.id, i, s.model_dump_json()) for i, s in enumerate(sources)])
            c.execute("INSERT OR REPLACE INTO meta VALUES ('sources_initialized', '1')")

    # ---------------------------------------------------------------- tory
    def list_tracks(self) -> list[TrackDef]:
        with self._conn() as c:
            return [TrackDef.model_validate_json(r[0]) for r in c.execute("SELECT data FROM tracks ORDER BY position")]

    def save_tracks(self, tracks: list[TrackDef]) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM tracks")
            c.executemany("INSERT INTO tracks VALUES (?,?)", [(i, t.model_dump_json()) for i, t in enumerate(tracks)])
            c.execute("INSERT OR REPLACE INTO meta VALUES ('tracks_initialized', '1')")

    def init_tracks(self, defaults: list[TrackDef]) -> None:
        """Przy pierwszym uruchomieniu wpisuje tory domyślne (data/tracks.json)."""
        with self._conn() as c:
            done = c.execute("SELECT 1 FROM meta WHERE key='tracks_initialized'").fetchone()
        if not done:
            self.save_tracks(defaults)

    def relink_tracks(self, tracks) -> int:
        """Ponownie dopasowuje tory zapisanych terminów do aktualnej listy torów (nazwa, współrzędne).
        Zwraca liczbę zmienionych terminów."""
        from trackday.tools.normalize import ISSUE_UNKNOWN_TRACK, match_track

        unknown = ISSUE_UNKNOWN_TRACK
        changed = []
        for e in self.list_events():
            t = match_track(e.track, tracks)
            if t:
                upd = {"track": t.name, "track_known": True, "lat": t.lat, "lon": t.lon,
                       "issues": [i for i in e.issues if i != unknown]}
            else:
                upd = {"track_known": False, "lat": None, "lon": None,
                       "issues": e.issues if unknown in e.issues else e.issues + [unknown]}
            new = e.model_copy(update=upd)
            if new != e:
                changed.append(new)
        with self._conn() as c:
            for e in changed:
                c.execute("UPDATE events SET track=?, data=? WHERE id=?", (e.track, e.model_dump_json(), e.id))
                corr = c.execute("SELECT corrections FROM events WHERE id=?", (e.id,)).fetchone()[0]
                if corr and "track" in (parsed := json.loads(corr))["fields"]:  # tor poprawiony ręcznie
                    parsed["fields"] |= e.model_dump(mode="json", include={"track", "track_known", "lat", "lon"})
                    c.execute("UPDATE events SET corrections=? WHERE id=?",
                              (json.dumps(parsed, ensure_ascii=False), e.id))
        return len(changed)

    def init_sources(self, defaults: list[Source]) -> None:
        """Przy pierwszym uruchomieniu wpisuje źródła domyślne. Później nie nadpisuje listy,
        nawet gdy użytkownik usunie wszystkie wpisy."""
        with self._conn() as c:
            done = c.execute("SELECT 1 FROM meta WHERE key='sources_initialized'").fetchone()
        if not done:
            self.save_sources(defaults)

    # ---------------------------------------------------------------- odczyt
    def list_events(self, date_from: date | None = None, date_to: date | None = None,
                    max_price_pln: float | None = None, tracks: list[str] | None = None,
                    organizers: list[str] | None = None, only_available: bool = False,
                    min_price_pln: float | None = None, weekdays: list[int] | None = None,
                    hide_missing: bool = False, only_reported: bool = False,
                    deleted: bool = False) -> list[TrackDayEvent]:
        """``weekdays`` - dni tygodnia jak w ``date.weekday()`` (0 = poniedziałek … 6 = niedziela).
        Wydarzenie kilkudniowe pasuje do zakresu dat i dni tygodnia, jeśli pasuje którykolwiek jego dzień.
        Filtry ceny nie odrzucają terminów bez ceny (lepiej je pokazać niż przeoczyć).
        ``deleted`` - zamiast zwykłych terminów zwraca usunięte przez użytkownika."""
        sql = "SELECT data, first_seen, last_seen, missing_since, reported_at FROM events WHERE deleted_at IS "
        sql += "NOT NULL" if deleted else "NULL"
        args: list = []
        if date_from:
            sql += " AND COALESCE(date_end, date_start) >= ?"
            args.append(date_from.isoformat())
        if date_to:
            sql += " AND date_start <= ?"
            args.append(date_to.isoformat())
        if max_price_pln is not None:
            sql += " AND (price_pln IS NULL OR price_pln <= ?)"
            args.append(max_price_pln)
        if tracks:
            sql += f" AND track IN ({','.join('?' * len(tracks))})"
            args.extend(tracks)
        if organizers:
            sql += f" AND organizer IN ({','.join('?' * len(organizers))})"
            args.extend(organizers)
        if min_price_pln is not None:
            sql += " AND (price_pln IS NULL OR price_pln >= ?)"
            args.append(min_price_pln)
        if only_available:
            sql += " AND (seats_left IS NULL OR seats_left > 0)"
        if hide_missing:
            sql += " AND missing_since IS NULL"
        if only_reported:
            sql += " AND reported_at IS NOT NULL"
        sql += " ORDER BY date_start, track"
        out = []
        with self._conn() as c:
            for row in c.execute(sql, args):
                ev = _event_from_row(row)
                if weekdays and not _on_weekdays(ev, set(weekdays)):
                    continue
                out.append(ev)
        return out

    def get_event(self, event_id: str) -> TrackDayEvent | None:
        """Jeden termin po id (np. szczegóły terminu wskazanego przez Nawigatora)."""
        with self._conn() as c:
            row = c.execute("SELECT data, first_seen, last_seen, missing_since, reported_at FROM events "
                            "WHERE id = ? AND deleted_at IS NULL", (event_id,)).fetchone()
        return _event_from_row(row) if row else None

    def distinct(self, column: str) -> list[str]:
        if column not in ("track", "organizer"):
            raise ValueError("niedozwolona kolumna")
        with self._conn() as c:
            return [r[0] for r in c.execute(f"SELECT DISTINCT {column} FROM events WHERE deleted_at IS NULL "
                                            "ORDER BY 1")]

    def last_run(self) -> ScoutReport | None:
        with self._conn() as c:
            row = c.execute("SELECT report FROM runs ORDER BY started_at DESC LIMIT 1").fetchone()
        return ScoutReport.model_validate_json(row[0]) if row else None

    # ---------------------------------------------------------- geokodowanie (Agent 2)
    def get_geocode(self, query: str) -> GeoPoint | None:
        from trackday.tools.geo import normalize_query
        with self._conn() as c:
            row = c.execute("SELECT data FROM geocache WHERE query = ?", (normalize_query(query),)).fetchone()
        return GeoPoint.model_validate_json(row[0]) if row else None

    def save_geocode(self, point: GeoPoint) -> None:
        from trackday.tools.geo import normalize_query
        with self._conn() as c:
            c.execute("INSERT OR REPLACE INTO geocache(query, data, saved_at) VALUES (?, ?, ?)",
                      (normalize_query(point.query), point.model_dump_json(), datetime.now().isoformat()))

    def seat_history(self, event_id: str) -> list[tuple[str, int | None]]:
        with self._conn() as c:
            return list(c.execute("SELECT checked_at, seats_left FROM seat_history WHERE event_id=? "
                                  "ORDER BY checked_at", (event_id,)))

    # ---------------------------------------------------------- miejsca (Agent 4)
    def choice_history(self, event_id: str, choice: str = "") -> list[tuple[datetime, int | None]]:
        """Odczyty liczby miejsc wyboru; pusty ``choice`` - całego terminu."""
        with self._conn() as c:
            rows = c.execute("SELECT checked_at, seats_left FROM choice_history WHERE event_id=? AND choice=? "
                             "ORDER BY checked_at", (event_id, choice)) if choice else \
                c.execute("SELECT checked_at, seats_left FROM seat_history WHERE event_id=? ORDER BY checked_at",
                          (event_id,))
            return [(datetime.fromisoformat(t), n) for t, n in rows]

    def record_seats(self, event_id: str, seats_left: int | None, variants: list[EventVariant] | None = None,
                     seats_total: int | None = None, note: str | None = None, at: datetime | None = None) -> None:
        """Zapisuje odczyt Strażnika: nowa liczba miejsc w terminie i wpis w historii. Pozostałych pól nie zmienia."""
        now = (at or datetime.now()).replace(microsecond=0)
        with self._conn() as c:
            row = c.execute("SELECT data FROM events WHERE id=? AND deleted_at IS NULL", (event_id,)).fetchone()
            if row is None:
                return
            upd: dict = {"seats_left": seats_left, "availability_note": note}
            if seats_total is not None:
                upd["seats_total"] = seats_total
            if variants:
                upd["variants"] = variants
            new = TrackDayEvent.model_validate_json(row[0]).model_copy(update=upd)
            c.execute("UPDATE events SET seats_left=?, data=? WHERE id=?", (seats_left, new.model_dump_json(), event_id))
            c.execute("INSERT OR REPLACE INTO seat_history VALUES (?,?,?)", (event_id, now.isoformat(), seats_left))
            _save_choices(c, event_id, now, variants or [])

    def watch(self, item: WatchItem) -> None:
        """Dodaje do obserwowanych albo zmienia próg już obserwowanego."""
        with self._conn() as c:
            c.execute("""INSERT INTO watchlist (event_id, choice, threshold, added_at, last_seats, last_note)
                         VALUES (?,?,?,?,?,?)
                         ON CONFLICT(event_id, choice) DO UPDATE SET threshold=excluded.threshold, last_seats=NULL""",
                      (item.event_id, item.choice, item.threshold, item.added_at.isoformat(timespec="seconds"),
                       item.last_seats, item.last_note))

    def unwatch(self, event_id: str, choice: str = "") -> None:
        with self._conn() as c:
            c.execute("DELETE FROM watchlist WHERE event_id=? AND choice=?", (event_id, choice))

    def set_watch_seats(self, event_id: str, choice: str, seats_left: int | None, note: str | None = None) -> None:
        with self._conn() as c:
            c.execute("UPDATE watchlist SET last_seats=?, last_note=? WHERE event_id=? AND choice=?",
                      (seats_left, note, event_id, choice))

    def list_watched(self) -> list[WatchItem]:
        """Obserwowane terminy, które są jeszcze w bazie (bez usuniętych przez użytkownika)."""
        with self._conn() as c:
            return [WatchItem(event_id=e, choice=ch, threshold=t, added_at=datetime.fromisoformat(a), last_seats=n,
                              last_note=note)
                    for e, ch, t, a, n, note in c.execute(
                        """SELECT w.event_id, w.choice, w.threshold, w.added_at, w.last_seats, w.last_note
                           FROM watchlist w
                           JOIN events e ON e.id = w.event_id AND e.deleted_at IS NULL
                           ORDER BY e.date_start, e.track, w.choice""")]

    def add_alert(self, a: SeatAlert) -> SeatAlert:
        with self._conn() as c:
            cur = c.execute("INSERT INTO alerts (event_id, choice, kind, seats_left, threshold, created_at, note) "
                            "VALUES (?,?,?,?,?,?,?)",
                            (a.event_id, a.choice, a.kind, -1 if a.seats_left is None else a.seats_left,  # -1: bez liczby
                             a.threshold, a.created_at.isoformat(timespec="seconds"), a.note))
            return a.model_copy(update={"id": cur.lastrowid})

    def list_alerts(self, unread_only: bool = False, limit: int = 50) -> list[SeatAlert]:
        with self._conn() as c:
            return [SeatAlert(id=i, event_id=e, choice=ch, kind=k, seats_left=None if n < 0 else n, threshold=t, note=note,
                              created_at=datetime.fromisoformat(a), read_at=datetime.fromisoformat(r) if r else None)
                    for i, e, ch, k, n, t, a, r, note in c.execute(
                        "SELECT id, event_id, choice, kind, seats_left, threshold, created_at, read_at, note FROM alerts "
                        + ("WHERE read_at IS NULL " if unread_only else "") + "ORDER BY id DESC LIMIT ?", (limit,))]

    def mark_alerts_read(self) -> None:
        with self._conn() as c:
            c.execute("UPDATE alerts SET read_at=? WHERE read_at IS NULL",
                      (datetime.now().isoformat(timespec="seconds"),))


def _on_weekdays(ev: TrackDayEvent, weekdays: set[int]) -> bool:
    """Czy któryś dzień wydarzenia (od date_start do date_end) wypada w jednym z ``weekdays``."""
    last = ev.date_end if ev.date_end and ev.date_end > ev.date_start else ev.date_start
    n = min((last - ev.date_start).days, 6) + 1  # tydzień wystarczy, by trafić każdy dzień tygodnia
    return any((ev.date_start + timedelta(days=i)).weekday() in weekdays for i in range(n))
