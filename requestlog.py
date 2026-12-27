"""The request log: one row in Postgres per message, and the numbers the dashboard shows.

Messages and answers are never saved, only facts about them such as time and cost.
"""
import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import asyncpg

import keys

# Dollars per million tokens (question, answer), checked December 2026. On free plans you pay nothing,
# so this shows what the same traffic would cost on a paid plan.
PRICES = {
    "openai/gpt-oss-20b": (0.075, 0.30),
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free": (0, 0),
}

# Rows are kept forever, so delete old ones if the table gets big.
TABLE = """
CREATE TABLE IF NOT EXISTS requests (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at         timestamptz NOT NULL,
    key_id     integer NOT NULL,
    model      text,                       -- the name the app asked for
    provider   text,                       -- who answered, or who was asked last
    status     integer NOT NULL,
    latency_ms double precision NOT NULL,  -- until the last word of the answer
    tokens_in  integer NOT NULL,
    tokens_out integer NOT NULL,
    cost       double precision NOT NULL,  -- dollars, estimated
    cache_hit  boolean NOT NULL,
    attempts   integer NOT NULL            -- how many times a provider was asked
);
CREATE INDEX IF NOT EXISTS requests_at ON requests (at);
"""

queue = asyncio.Queue(10_000)
writer = None


@dataclass
class Entry:
    """What we note down about one message while handling it."""

    key_id: int
    model: str | None = None
    provider: str | None = None
    status: int = 500
    tokens_in: int = 0
    tokens_out: int = 0
    cost: float = 0
    cache_hit: bool = False
    attempts: int = 0
    at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    started: float = field(default_factory=time.perf_counter)

    def count_tokens(self, usage, model: str):
        """`usage` is the provider's own count, if it sent one."""
        if isinstance(usage, dict):
            self.tokens_in = usage.get("prompt_tokens") or 0
            self.tokens_out = usage.get("completion_tokens") or 0
            price_in, price_out = PRICES.get(model, (0, 0))
            self.cost = (self.tokens_in * price_in + self.tokens_out * price_out) / 1_000_000

    def save(self):
        """Hand the row to the writer. This never waits, so logging cannot slow an answer down."""
        row = (
            self.at, self.key_id, self.model, self.provider, self.status,
            (time.perf_counter() - self.started) * 1000,
            self.tokens_in, self.tokens_out, self.cost, self.cache_hit, self.attempts,
        )
        try:
            queue.put_nowait(row)
        except asyncio.QueueFull:
            logging.warning("Request log is full, one row was lost")


async def start():
    global queue, writer
    await keys.pool.execute(TABLE)
    queue = asyncio.Queue(10_000)
    writer = asyncio.create_task(write_rows())


async def stop():
    """Write what is left, then finish."""
    await queue.put(None)
    await writer


async def write_rows():
    """Runs in the background: takes waiting rows and writes them to Postgres together."""
    stopping = False
    while not stopping:
        rows = [await queue.get()]
        while not queue.empty() and len(rows) < 1000:
            rows.append(queue.get_nowait())
        stopping = None in rows
        try:
            await keys.pool.executemany(
                "INSERT INTO requests (at, key_id, model, provider, status, latency_ms, tokens_in, tokens_out, "
                "cost, cache_hit, attempts) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)",
                [row for row in rows if row],
            )
        except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError) as problem:
            logging.warning("Could not write %d request log rows: %r", len(rows), problem)


SPEED = "percentile_cont(ARRAY[0.5, 0.95]) WITHIN GROUP (ORDER BY latency_ms) FILTER (WHERE status = 200)"


async def stats(minutes: int) -> dict:
    """Totals, a timeline and one line per provider, for the last `minutes`."""
    step = timedelta(minutes=1 if minutes <= 60 else 30)
    since = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    totals = await keys.pool.fetchrow(
        f"""SELECT count(*) AS messages,
                   count(*) FILTER (WHERE status >= 500) AS errors,
                   count(*) FILTER (WHERE status = 429) AS slowed_down,
                   count(*) FILTER (WHERE cache_hit) AS cache_hits,
                   coalesce(sum(tokens_in), 0) AS tokens_in,
                   coalesce(sum(tokens_out), 0) AS tokens_out,
                   coalesce(sum(cost), 0) AS cost,
                   {SPEED} AS speed
            FROM requests WHERE at > $1""", since)
    timeline = await keys.pool.fetch(
        f"""SELECT slot AS at, count(r.id) AS messages, {SPEED} AS speed
            FROM generate_series(date_bin($2, $1, 'epoch'), now(), $2) AS slot
            LEFT JOIN requests r ON r.at >= slot AND r.at < slot + $2 AND r.at > $1
            GROUP BY slot ORDER BY slot""", since, step)
    providers = await keys.pool.fetch(
        f"""SELECT provider AS name, count(*) AS messages,
                   count(*) FILTER (WHERE status >= 500) AS errors, {SPEED} AS speed
            FROM requests WHERE at > $1 AND provider IS NOT NULL AND NOT cache_hit
            GROUP BY provider""", since)

    def tidy(row) -> dict:
        row = dict(row)
        p50, p95 = row.pop("speed") or (None, None)
        return {**row, "p50_ms": p50, "p95_ms": p95}

    return {
        "minutes": minutes,
        "step_minutes": step.seconds // 60,
        "totals": tidy(totals),
        "timeline": [tidy(row) for row in timeline],
        "providers": [tidy(row) for row in providers],
    }


async def demo_stats() -> dict:
    """The public numbers: only messages from the demo page (key number 0), for the last 30 days."""
    since = datetime.now(timezone.utc) - timedelta(days=30)
    typical = "percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms) FILTER (WHERE status = 200) AS typical_ms"
    totals = await keys.pool.fetchrow(
        f"""SELECT count(*) AS questions, count(*) FILTER (WHERE status = 200) AS answered,
                   coalesce(sum(cost), 0) AS cost, {typical}
            FROM requests WHERE key_id = 0 AND at > $1""", since)
    providers = await keys.pool.fetch(
        f"""SELECT provider AS name, count(*) AS answered, {typical}
            FROM requests WHERE key_id = 0 AND at > $1 AND status = 200 GROUP BY provider""", since)
    recent = await keys.pool.fetch(
        """SELECT at, CASE WHEN status = 200 THEN provider END AS provider, latency_ms AS ms, cost
           FROM requests WHERE key_id = 0 AND at > $1 ORDER BY at DESC LIMIT 100""", since)
    return {
        "totals": dict(totals),
        "providers": [dict(row) for row in providers],
        "recent": [dict(row) for row in recent],
    }
