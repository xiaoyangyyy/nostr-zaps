"""Public Nostr zap receipts and the notes they point at.

Kind 9735 receipts are collected from public relays, from 2025-09-15 forward.
Encrypted messages (kind 4) are never stored. The crawl resumes from sqlite.
"""

from __future__ import annotations

import json
import queue as queue_module
import re
import shutil
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import websocket

ROOT = Path(__file__).resolve().parent
# D: is nearly full. The database lives on the Seagate drive.
DATA = Path(r"E:\qu\q\social\nostr-zaps\data")
DB_PATH = DATA / "zaps.sqlite"
STATUS_PATH = ROOT / "status.json"
LOCK_PATH = ROOT / "crawl.lock"

FLOOR = int(datetime(2025, 9, 15, tzinfo=timezone.utc).timestamp())
PAGE_LIMIT = 500
MIN_FREE = 80 * 1024 * 1024
HEX_ID = re.compile(r"^[0-9a-fA-F]{64}$")
BOLT_AMOUNT = re.compile(r"^lnbc(\d+)([munp])?", re.IGNORECASE)
MSAT = {
    "": 100_000_000_000,
    "m": 100_000_000,
    "u": 100_000,
    "n": 100,
    "p": 0,
}

# Relays that answered a public read on 2026-12-11. Paid or login-only relays are left out.
RELAYS = [
    "wss://relay.primal.net",
    "wss://nostr.bitcoiner.social",
    "wss://nos.lol",
    "wss://nostr.mom",
    "wss://offchain.pub",
    "wss://relay.nostr.net",
    "wss://relay.damus.io",
    "wss://relay.snort.social",
    "wss://nostr.oxtr.dev",
]


def amount_msat(bolt11: str) -> int | None:
    match = BOLT_AMOUNT.match(bolt11 or "")
    if not match:
        return None
    number = int(match.group(1))
    unit = (match.group(2) or "").lower()
    if unit == "p":
        return number // 10
    return number * MSAT[unit]


assert amount_msat("lnbc210n1pxxx") == 21_000
assert amount_msat("lnbc1u1pxxx") == 100_000
assert amount_msat("lnbc50n1pxxx") == 5_000


def log(message: str) -> None:
    print(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} {message}", flush=True)


def free_bytes() -> int:
    last: Exception | None = None
    for attempt in range(18):
        try:
            return shutil.disk_usage(DATA.anchor).free
        except FileNotFoundError as exc:
            last = exc
            log(f"drive {DATA.anchor} missing, waiting ({attempt + 1}/18)")
            time.sleep(10)
    raise FileNotFoundError(f"{DATA.anchor} not available") from last


def connect_db() -> sqlite3.Connection:
    DATA.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=120)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS zaps (
            id TEXT PRIMARY KEY,
            created_at INTEGER NOT NULL,
            sender TEXT,
            recipient TEXT,
            target_event TEXT,
            target_addr TEXT,
            amount_msat INTEGER,
            comment TEXT,
            relay TEXT
        );
        CREATE INDEX IF NOT EXISTS zaps_created ON zaps(created_at);
        CREATE INDEX IF NOT EXISTS zaps_target ON zaps(target_event);
        CREATE TABLE IF NOT EXISTS notes (
            id TEXT PRIMARY KEY,
            created_at INTEGER,
            pubkey TEXT,
            kind INTEGER,
            content TEXT,
            root_id TEXT,
            reply_id TEXT,
            deleted INTEGER NOT NULL DEFAULT 0,
            reaction_count INTEGER
        );
        CREATE TABLE IF NOT EXISTS cursors (
            relay TEXT PRIMARY KEY,
            until_ts INTEGER,
            done INTEGER NOT NULL DEFAULT 0,
            pages INTEGER NOT NULL DEFAULT 0,
            error TEXT
        );
        """
    )
    return conn


def write_status(conn: sqlite3.Connection, note: str) -> None:
    zaps = conn.execute("SELECT COUNT(*) FROM zaps").fetchone()[0]
    notes = conn.execute("SELECT COUNT(*) FROM notes WHERE kind IS NOT NULL").fetchone()[0]
    missing = conn.execute("SELECT COUNT(*) FROM notes WHERE kind IS NULL").fetchone()[0]
    row = conn.execute("SELECT MIN(created_at), MAX(created_at) FROM zaps").fetchone()
    oldest = datetime.fromtimestamp(row[0], timezone.utc).date().isoformat() if row[0] else None
    newest = datetime.fromtimestamp(row[1], timezone.utc).date().isoformat() if row[1] else None
    done = conn.execute("SELECT COUNT(*) FROM cursors WHERE done=1").fetchone()[0]
    reactions = conn.execute(
        "SELECT COUNT(*) FROM notes WHERE reaction_count IS NOT NULL"
    ).fetchone()[0]
    payload = {
        "zaps": zaps,
        "notes": notes,
        "notes_missing": missing,
        "reaction_counts": reactions,
        "oldest": oldest,
        "newest": newest,
        "relays_done": done,
        "relays_total": len(RELAYS),
        "free_mb": round(free_bytes() / 1024 / 1024),
        "note": note,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    tmp = STATUS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATUS_PATH)
    log(
        f"zaps={zaps} notes={notes} reactions={reactions} "
        f"relays={done}/{len(RELAYS)} free={payload['free_mb']}MB {note}"
    )


def disk_ok() -> bool:
    return free_bytes() >= MIN_FREE


def tag_value(tags: list, name: str) -> str | None:
    for tag in tags:
        if tag and tag[0] == name and len(tag) > 1 and tag[1]:
            return tag[1]
    return None


def hex_or_none(value: str | None) -> str | None:
    if value and HEX_ID.match(value):
        return value.lower()
    return None


def clip(text: str | None, limit: int) -> str:
    if not text:
        return ""
    return text.replace("\x00", "")[:limit]


def parse_zap(event: dict, relay: str) -> tuple | None:
    tags = event.get("tags") or []
    recipient = hex_or_none(tag_value(tags, "p"))
    if recipient is None:
        return None
    sender = hex_or_none(tag_value(tags, "P"))
    target = hex_or_none(tag_value(tags, "e"))
    addr = tag_value(tags, "a")
    if addr:
        addr = addr[:200]
    paid = amount_msat(tag_value(tags, "bolt11") or "")
    comment = ""
    raw = tag_value(tags, "description") or ""
    if raw:
        try:
            request = json.loads(raw)
        except json.JSONDecodeError:
            request = None
        if isinstance(request, dict):
            comment = clip(request.get("content"), 500)
            if sender is None:
                sender = hex_or_none(request.get("pubkey"))
            if paid is None:
                for tag in request.get("tags") or []:
                    if tag and tag[0] == "amount" and len(tag) > 1:
                        try:
                            paid = int(tag[1])
                        except (TypeError, ValueError):
                            paid = None
                        break
    created = event.get("created_at")
    event_id = hex_or_none(event.get("id"))
    if event_id is None or not isinstance(created, int):
        return None
    if created < FLOOR:
        return None
    return (event_id, created, sender, recipient, target, addr, paid, comment, relay)


def open_relay(url: str) -> websocket.WebSocket:
    delay = 2.0
    last = "connect failed"
    for _ in range(5):
        try:
            ws = websocket.create_connection(url, timeout=25)
            ws.settimeout(40)
            return ws
        except Exception as exc:
            last = f"{type(exc).__name__}: {exc}"
            log(f"{url} {last}")
            time.sleep(delay)
            delay = min(delay * 2, 60)
    raise RuntimeError(last)


def read_messages(ws: websocket.WebSocket, sub: str, seconds: float = 40.0) -> list[dict]:
    events = []
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            raw = ws.recv()
        except Exception as exc:
            raise RuntimeError(f"recv {type(exc).__name__}: {exc}") from exc
        if not raw:
            continue
        msg = json.loads(raw)
        kind = msg[0]
        if kind == "EVENT" and msg[1] == sub:
            events.append(msg[2])
        elif kind in {"EOSE", "CLOSED"} and msg[1] == sub:
            return events
        elif kind == "NOTICE":
            log(f"notice {msg[1][:200]}")
            return events
    raise RuntimeError("page timed out")


def crawl_relay(conn: sqlite3.Connection, url: str) -> None:
    row = conn.execute(
        "SELECT until_ts, done FROM cursors WHERE relay=?", (url,)
    ).fetchone()
    if row and row[1]:
        return
    until = row[0] if row and row[0] else int(time.time())
    if row is None:
        conn.execute("INSERT INTO cursors (relay, until_ts) VALUES (?, ?)", (url, until))
        conn.commit()
    ws = None
    try:
        ws = open_relay(url)
        while until > FLOOR:
            if not disk_ok():
                conn.execute(
                    "UPDATE cursors SET error=?, until_ts=? WHERE relay=?",
                    ("disk", until, url),
                )
                conn.commit()
                write_status(conn, "stopped, disk low")
                return
            sub = f"z{until % 100000}"
            ws.send(
                json.dumps(
                    [
                        "REQ",
                        sub,
                        {
                            "kinds": [9735],
                            "since": FLOOR,
                            "until": until,
                            "limit": PAGE_LIMIT,
                        },
                    ]
                )
            )
            try:
                events = read_messages(ws, sub)
            except RuntimeError as exc:
                log(f"{url} {exc}; reconnect")
                try:
                    ws.close()
                except Exception:
                    pass
                ws = open_relay(url)
                continue
            try:
                ws.send(json.dumps(["CLOSE", sub]))
            except Exception:
                pass
            usable = [ev for ev in events if isinstance(ev.get("created_at"), int) and ev["created_at"] <= until]
            if not usable:
                conn.execute(
                    "UPDATE cursors SET done=1, until_ts=?, error=NULL WHERE relay=?",
                    (until, url),
                )
                conn.commit()
                write_status(conn, f"{url} finished")
                return
            rows = []
            for ev in usable:
                parsed = parse_zap(ev, url)
                if parsed is not None:
                    rows.append(parsed)
            if rows:
                conn.executemany(
                    """
                    INSERT INTO zaps (
                        id, created_at, sender, recipient, target_event,
                        target_addr, amount_msat, comment, relay
                    ) VALUES (?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(id) DO NOTHING
                    """,
                    rows,
                )
            oldest = min(ev["created_at"] for ev in usable)
            conn.execute(
                "UPDATE cursors SET pages=pages+1, until_ts=?, error=NULL WHERE relay=?",
                (oldest - 1, url),
            )
            conn.commit()
            if conn.execute("SELECT pages FROM cursors WHERE relay=?", (url,)).fetchone()[0] % 10 == 0:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                write_status(conn, f"{url} until {datetime.fromtimestamp(oldest, timezone.utc).date()}")
            nxt = oldest - 1
            if nxt >= until:
                conn.execute(
                    "UPDATE cursors SET done=1, error=? WHERE relay=?",
                    ("stuck", url),
                )
                conn.commit()
                write_status(conn, f"{url} stuck")
                return
            until = nxt
            if oldest <= FLOOR:
                conn.execute("UPDATE cursors SET done=1 WHERE relay=?", (url,))
                conn.commit()
                write_status(conn, f"{url} reached floor")
                return
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass


def parse_note(event: dict) -> tuple | None:
    event_id = hex_or_none(event.get("id"))
    kind = event.get("kind")
    created = event.get("created_at")
    if event_id is None or not isinstance(kind, int) or not isinstance(created, int):
        return None
    if kind == 4:
        return None
    pubkey = hex_or_none(event.get("pubkey"))
    root_id = None
    reply_id = None
    for tag in event.get("tags") or []:
        if not tag or tag[0] != "e" or len(tag) < 2:
            continue
        marker = tag[3] if len(tag) > 3 else ""
        pointed = hex_or_none(tag[1])
        if pointed is None:
            continue
        if marker == "root":
            root_id = pointed
        elif marker == "reply":
            reply_id = pointed
        elif reply_id is None:
            reply_id = pointed
    content = "" if kind in {9734, 9735} else clip(event.get("content"), 2000)
    return (event_id, created, pubkey, kind, content, root_id, reply_id)


def fetch_by_ids(ws: websocket.WebSocket, ids: list[str], kinds: list[int] | None) -> list[dict]:
    sub = f"n{ids[0][:8]}"
    filt: dict = {"ids": ids, "limit": len(ids)}
    if kinds is not None:
        filt = {"kinds": kinds, "#e": ids, "limit": 500}
    ws.send(json.dumps(["REQ", sub, filt]))
    return read_messages(ws, sub, seconds=30)


def note_phase(conn: sqlite3.Connection) -> None:
    pending = [
        row[0]
        for row in conn.execute(
            """
            SELECT DISTINCT target_event FROM zaps
            WHERE target_event IS NOT NULL
              AND target_event NOT IN (SELECT id FROM notes)
            """
        )
    ]
    if not pending:
        write_status(conn, "notes already fetched")
        return
    log(f"notes to fetch: {len(pending)}")
    for url in RELAYS:
        if not pending or not disk_ok():
            break
        try:
            ws = open_relay(url)
        except RuntimeError as exc:
            log(f"{url} notes skipped: {exc}")
            continue
        still: list[str] = []
        try:
            for start in range(0, len(pending), 40):
                if not disk_ok():
                    still.extend(pending[start:])
                    break
                batch = pending[start : start + 40]
                try:
                    events = fetch_by_ids(ws, batch, None)
                except RuntimeError as exc:
                    log(f"{url} notes {exc}")
                    still.extend(pending[start:])
                    break
                found = set()
                rows = []
                for ev in events:
                    parsed = parse_note(ev)
                    if parsed is None:
                        continue
                    found.add(parsed[0])
                    rows.append(parsed)
                if rows:
                    conn.executemany(
                        """
                        INSERT INTO notes (
                            id, created_at, pubkey, kind, content, root_id, reply_id
                        ) VALUES (?,?,?,?,?,?,?)
                        ON CONFLICT(id) DO NOTHING
                        """,
                        rows,
                    )
                    conn.commit()
                still.extend([item for item in batch if item not in found])
                if start and start % 2000 == 0:
                    write_status(conn, f"notes via {url}")
        finally:
            try:
                ws.close()
            except Exception:
                pass
        pending = still
    if pending and disk_ok():
        conn.executemany(
            "INSERT OR IGNORE INTO notes (id, kind) VALUES (?, NULL)",
            [(item,) for item in pending],
        )
        conn.commit()
    write_status(conn, "notes pass done")


def deletion_phase(conn: sqlite3.Connection) -> None:
    ids = [
        row[0]
        for row in conn.execute(
            "SELECT id FROM notes WHERE kind IS NOT NULL AND deleted=0 AND pubkey IS NOT NULL"
        )
    ]
    if not ids:
        return
    authors = {
        row[0]: row[1]
        for row in conn.execute("SELECT id, pubkey FROM notes WHERE pubkey IS NOT NULL")
    }
    try:
        ws = open_relay(RELAYS[0])
    except RuntimeError as exc:
        log(f"deletions skipped: {exc}")
        return
    try:
        for start in range(0, len(ids), 40):
            batch = ids[start : start + 40]
            sub = f"d{start}"
            ws.send(json.dumps(["REQ", sub, {"kinds": [5], "#e": batch, "limit": 500}]))
            try:
                events = read_messages(ws, sub, seconds=25)
            except RuntimeError as exc:
                log(f"deletions {exc}")
                break
            wipe = []
            for ev in events:
                author = hex_or_none(ev.get("pubkey"))
                for tag in ev.get("tags") or []:
                    if not tag or tag[0] != "e" or len(tag) < 2:
                        continue
                    pointed = hex_or_none(tag[1])
                    if pointed and authors.get(pointed) == author:
                        wipe.append((pointed,))
            if wipe:
                conn.executemany(
                    "UPDATE notes SET content=NULL, deleted=1 WHERE id=?",
                    wipe,
                )
                conn.commit()
    finally:
        try:
            ws.close()
        except Exception:
            pass
    write_status(conn, "deletions applied")


def reaction_worker(queue: "queue.Queue[str]", out: list[tuple[int, str]], lock: threading.Lock) -> None:
    try:
        ws = open_relay(RELAYS[0])
    except RuntimeError as exc:
        log(f"reaction worker down: {exc}")
        return
    try:
        while True:
            try:
                eid = queue.get_nowait()
            except queue_module.Empty:
                return
            sub = "c" + eid[:12]
            count = None
            try:
                ws.send(json.dumps(["COUNT", sub, {"kinds": [7], "#e": [eid]}]))
                deadline = time.time() + 20
                while time.time() < deadline:
                    msg = json.loads(ws.recv())
                    if msg[0] == "COUNT" and msg[1] == sub:
                        count = msg[2].get("count")
                        break
                    if msg[0] in {"NOTICE", "CLOSED"}:
                        break
            except Exception:
                queue.put(eid)
                try:
                    ws.close()
                except Exception:
                    pass
                try:
                    ws = open_relay(RELAYS[0])
                except RuntimeError:
                    return
                continue
            if isinstance(count, int):
                with lock:
                    out.append((count, eid))
            else:
                queue.put(eid)
                return
    finally:
        try:
            ws.close()
        except Exception:
            pass


def reaction_phase(conn: sqlite3.Connection) -> None:
    ids = [
        row[0]
        for row in conn.execute(
            """
            SELECT id FROM notes
            WHERE kind IS NOT NULL AND deleted=0 AND reaction_count IS NULL
            """
        )
    ]
    if not ids:
        write_status(conn, "reactions already counted")
        return
    log(f"reaction counts: {len(ids)}")
    pending: queue_module.Queue[str] = queue_module.Queue()
    for eid in ids:
        pending.put(eid)
    out: list[tuple[int, str]] = []
    lock = threading.Lock()
    workers = []
    for _ in range(4):
        thread = threading.Thread(
            target=reaction_worker, args=(pending, out, lock), daemon=True
        )
        thread.start()
        workers.append(thread)
    last = 0
    while any(thread.is_alive() for thread in workers):
        time.sleep(5)
        with lock:
            batch = out[last:]
            last = len(out)
        if batch:
            conn.executemany(
                "UPDATE notes SET reaction_count=? WHERE id=?",
                batch,
            )
            conn.commit()
            if last % 500 < 40:
                write_status(conn, "counting reactions")
    with lock:
        batch = out[last:]
    if batch:
        conn.executemany("UPDATE notes SET reaction_count=? WHERE id=?", batch)
        conn.commit()
    for thread in workers:
        thread.join(timeout=5)
    write_status(conn, "reactions done")


def main() -> None:
    if LOCK_PATH.exists():
        raise SystemExit(f"already running: {LOCK_PATH}")
    LOCK_PATH.write_text(str(time.time()), encoding="utf-8")
    conn = connect_db()
    try:
        write_status(conn, "starting")
        for url in RELAYS:
            if not disk_ok():
                write_status(conn, "stopped, disk low")
                return
            try:
                crawl_relay(conn, url)
            except RuntimeError as exc:
                conn.execute(
                    "UPDATE cursors SET error=? WHERE relay=?",
                    (str(exc)[:200], url),
                )
                conn.commit()
                write_status(conn, f"{url} failed")
        if disk_ok():
            note_phase(conn)
        if disk_ok():
            deletion_phase(conn)
        if disk_ok():
            reaction_phase(conn)
        unfinished = conn.execute("SELECT COUNT(*) FROM cursors WHERE done=0").fetchone()[0]
        note = "complete" if unfinished == 0 else f"{unfinished} relays unfinished"
        write_status(conn, note)
    finally:
        conn.close()
        LOCK_PATH.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
