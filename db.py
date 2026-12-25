import hashlib
import json
import secrets
import time
from typing import Any, Optional

import aiosqlite

import config


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tx_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chain TEXT NOT NULL,
    tx_hash TEXT NOT NULL,
    timestamp INTEGER NOT NULL,
    date_str TEXT NOT NULL,
    direction TEXT NOT NULL,
    asset TEXT NOT NULL,
    amount REAL NOT NULL,
    usd_price REAL NOT NULL,
    usd_value REAL NOT NULL,
    irt_rate REAL NOT NULL,
    irt_value REAL NOT NULL,
    note TEXT DEFAULT '',
    UNIQUE(chain, tx_hash, asset, direction)
);

CREATE TABLE IF NOT EXISTS price_cache (
    series TEXT NOT NULL,
    date_str TEXT NOT NULL,
    price REAL NOT NULL,
    PRIMARY KEY(series, date_str)
);

CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp INTEGER NOT NULL,
    date_str TEXT NOT NULL,
    usd_irt_rate REAL NOT NULL,
    total_usd REAL NOT NULL,
    total_irt REAL NOT NULL,
    cost_usd REAL NOT NULL,
    cost_irt REAL NOT NULL,
    pnl_usd REAL NOT NULL,
    pnl_irt REAL NOT NULL,
    breakdown_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS auth_tokens (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    used INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS sessions (
    session_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tx_chain_ts ON tx_events(chain, timestamp);
CREATE INDEX IF NOT EXISTS idx_snapshots_ts ON snapshots(timestamp);
"""


def _hash_secret(raw: str) -> str:
    return hashlib.sha256((config.AUTH_SECRET + ":" + raw).encode("utf-8")).hexdigest()


async def init_db() -> None:
    config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(config.DB_PATH) as conn:
        await conn.execute("PRAGMA journal_mode=WAL;")
        await conn.executescript(SCHEMA_SQL)
        await conn.commit()


async def get_sync_state(key: str) -> Optional[str]:
    async with aiosqlite.connect(config.DB_PATH) as conn:
        async with conn.execute("SELECT value FROM sync_state WHERE key = ?", (key,)) as cur:
            row = await cur.fetchone()
            return row[0] if row else None


async def set_sync_state(key: str, value: str) -> None:
    async with aiosqlite.connect(config.DB_PATH) as conn:
        await conn.execute(
            "INSERT INTO sync_state(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        await conn.commit()


async def upsert_prices(series: str, items: list[tuple[str, float]]) -> None:
    if not items:
        return
    async with aiosqlite.connect(config.DB_PATH) as conn:
        await conn.executemany(
            "INSERT INTO price_cache(series, date_str, price) VALUES(?, ?, ?) "
            "ON CONFLICT(series, date_str) DO UPDATE SET price=excluded.price",
            [(series, d, float(p)) for d, p in items if p is not None and p > 0],
        )
        await conn.commit()


async def get_price_for_date(series: str, date_str: str) -> Optional[float]:
    async with aiosqlite.connect(config.DB_PATH) as conn:
        async with conn.execute(
            "SELECT price FROM price_cache WHERE series = ? AND date_str <= ? "
            "ORDER BY date_str DESC LIMIT 1",
            (series, date_str),
        ) as cur:
            row = await cur.fetchone()
            if row:
                return float(row[0])
        # Fallback: earliest available price after date_str if older than cache
        async with conn.execute(
            "SELECT price FROM price_cache WHERE series = ? AND date_str > ? "
            "ORDER BY date_str ASC LIMIT 1",
            (series, date_str),
        ) as cur:
            row = await cur.fetchone()
            return float(row[0]) if row else None


async def get_price_series(series: str) -> dict[str, float]:
    async with aiosqlite.connect(config.DB_PATH) as conn:
        async with conn.execute(
            "SELECT date_str, price FROM price_cache WHERE series = ? ORDER BY date_str ASC",
            (series,),
        ) as cur:
            rows = await cur.fetchall()
            return {r[0]: float(r[1]) for r in rows}


async def insert_tx_events(events: list[dict[str, Any]]) -> int:
    if not events:
        return 0
    inserted = 0
    async with aiosqlite.connect(config.DB_PATH) as conn:
        for ev in events:
            cur = await conn.execute(
                """
                INSERT OR IGNORE INTO tx_events
                (chain, tx_hash, timestamp, date_str, direction, asset, amount, usd_price, usd_value, irt_rate, irt_value, note)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ev["chain"],
                    ev["tx_hash"],
                    int(ev["timestamp"]),
                    ev["date_str"],
                    ev["direction"],
                    ev["asset"],
                    float(ev["amount"]),
                    float(ev["usd_price"]),
                    float(ev["usd_value"]),
                    float(ev["irt_rate"]),
                    float(ev["irt_value"]),
                    ev.get("note", ""),
                ),
            )
            inserted += cur.rowcount
        await conn.commit()
    return inserted


async def get_all_tx_events(chain: Optional[str] = None) -> list[dict[str, Any]]:
    async with aiosqlite.connect(config.DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        if chain:
            cur = await conn.execute(
                "SELECT * FROM tx_events WHERE chain = ? ORDER BY timestamp ASC", (chain,)
            )
        else:
            cur = await conn.execute("SELECT * FROM tx_events ORDER BY timestamp ASC")
        rows = await cur.fetchall()
        return [dict(r) for r in rows]


async def clear_tx_events_for_chain(chain: str) -> None:
    async with aiosqlite.connect(config.DB_PATH) as conn:
        await conn.execute("DELETE FROM tx_events WHERE chain = ?", (chain,))
        await conn.commit()


async def reprice_tx_events(rows: list[tuple[float, float, float, float, int]]) -> None:
    async with aiosqlite.connect(config.DB_PATH) as conn:
        await conn.executemany(
            """
            UPDATE tx_events
            SET usd_price = ?, usd_value = ?, irt_rate = ?, irt_value = ?
            WHERE id = ?
            """,
            rows,
        )
        await conn.commit()


async def save_snapshot(
    timestamp: int,
    date_str: str,
    usd_irt_rate: float,
    total_usd: float,
    total_irt: float,
    cost_usd: float,
    cost_irt: float,
    pnl_usd: float,
    pnl_irt: float,
    breakdown: dict[str, Any],
) -> None:
    async with aiosqlite.connect(config.DB_PATH) as conn:
        await conn.execute(
            """
            INSERT INTO snapshots
            (timestamp, date_str, usd_irt_rate, total_usd, total_irt, cost_usd, cost_irt, pnl_usd, pnl_irt, breakdown_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(timestamp),
                date_str,
                float(usd_irt_rate),
                float(total_usd),
                float(total_irt),
                float(cost_usd),
                float(cost_irt),
                float(pnl_usd),
                float(pnl_irt),
                json.dumps(breakdown, ensure_ascii=False),
            ),
        )
        await conn.commit()


async def get_snapshots() -> list[dict[str, Any]]:
    async with aiosqlite.connect(config.DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute("SELECT * FROM snapshots ORDER BY timestamp ASC")
        rows = await cur.fetchall()
        result = []
        for r in rows:
            d = dict(r)
            try:
                d["breakdown"] = json.loads(d.pop("breakdown_json"))
            except Exception:
                d["breakdown"] = {}
            result.append(d)
        return result


async def get_latest_snapshot() -> Optional[dict[str, Any]]:
    async with aiosqlite.connect(config.DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute("SELECT * FROM snapshots ORDER BY timestamp DESC LIMIT 1")
        row = await cur.fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            d["breakdown"] = json.loads(d.pop("breakdown_json"))
        except Exception:
            d["breakdown"] = {}
        return d


async def create_auth_token(user_id: int, ttl_seconds: int = 600) -> str:
    raw = secrets.token_urlsafe(32)
    tok_hash = _hash_secret(raw)
    now = int(time.time())
    async with aiosqlite.connect(config.DB_PATH) as conn:
        await conn.execute("DELETE FROM auth_tokens WHERE expires_at < ?", (now - 3600,))
        await conn.execute(
            "INSERT INTO auth_tokens(token_hash, user_id, created_at, expires_at, used) "
            "VALUES(?, ?, ?, ?, 0)",
            (tok_hash, user_id, now, now + ttl_seconds),
        )
        await conn.commit()
    return raw


async def check_auth_token(raw_token: str, user_id: int, consume: bool = False) -> bool:
    if not raw_token or len(raw_token) < 16:
        return False
    tok_hash = _hash_secret(raw_token)
    now = int(time.time())
    async with aiosqlite.connect(config.DB_PATH) as conn:
        async with conn.execute(
            "SELECT user_id, expires_at, used FROM auth_tokens WHERE token_hash = ?",
            (tok_hash,),
        ) as cur:
            row = await cur.fetchone()
        if not row:
            return False
        t_uid, expires_at, used = row
        if t_uid != user_id or expires_at < now:
            return False
        if consume and used:
            return False
        if consume:
            cur = await conn.execute(
                "UPDATE auth_tokens SET used = 1 WHERE token_hash = ? AND used = 0",
                (tok_hash,),
            )
            await conn.commit()
            return cur.rowcount == 1
        return True


async def create_session(user_id: int, ttl_seconds: int = 1800) -> str:
    raw = secrets.token_urlsafe(32)
    sess_hash = _hash_secret(raw)
    now = int(time.time())
    async with aiosqlite.connect(config.DB_PATH) as conn:
        await conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now - 3600,))
        await conn.execute(
            "INSERT INTO sessions(session_hash, user_id, created_at, expires_at) "
            "VALUES(?, ?, ?, ?)",
            (sess_hash, user_id, now, now + ttl_seconds),
        )
        await conn.commit()
    return raw


async def validate_session(raw_session: str, user_id: int) -> bool:
    if not raw_session or len(raw_session) < 16:
        return False
    sess_hash = _hash_secret(raw_session)
    now = int(time.time())
    async with aiosqlite.connect(config.DB_PATH) as conn:
        async with conn.execute(
            "SELECT user_id, expires_at FROM sessions WHERE session_hash = ?",
            (sess_hash,),
        ) as cur:
            row = await cur.fetchone()
        if not row:
            return False
        s_uid, expires_at = row
        return s_uid == user_id and expires_at >= now
