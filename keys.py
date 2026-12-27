"""API keys, stored in Postgres. To make one by hand: python keys.py "my laptop" admin"""
import asyncio
import hashlib
import os
import secrets
import sys
import time

import asyncpg
from dotenv import load_dotenv

TABLE = """
CREATE TABLE IF NOT EXISTS api_keys (
    id         integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name       text NOT NULL,
    key_hash   text NOT NULL UNIQUE,
    role       text NOT NULL CHECK (role IN ('client', 'admin')),
    rate_limit integer NOT NULL CHECK (rate_limit > 0),  -- messages per minute
    created_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz
)
"""

REMEMBER = 600  # seconds a key keeps working after Postgres goes down
remembered = {}  # key hash -> (details, when we last checked). Only used while Postgres is down.
pool = None  # a few open connections to Postgres, shared by all requests


async def connect():
    global pool
    # Neon adds this setting to its addresses, but asyncpg does not know it and would refuse to connect.
    url = os.environ["DATABASE_URL"].replace("&channel_binding=require", "")
    pool = await asyncpg.create_pool(url, min_size=1, timeout=5, command_timeout=5)
    await pool.execute(TABLE)


def hash_key(key: str) -> str:
    # A plain fast hash is enough here because keys are long and random, unlike passwords.
    return hashlib.sha256(key.encode()).hexdigest()


async def create(name: str, role: str = "client", rate_limit: int = 60) -> dict:
    """Make a key. This is the only time the real key is seen: we store just its hash."""
    key = "gw_" + secrets.token_urlsafe(32)
    row = await pool.fetchrow(
        "INSERT INTO api_keys (name, key_hash, role, rate_limit) VALUES ($1, $2, $3, $4) "
        "RETURNING id, name, role, rate_limit",
        name, hash_key(key), role, rate_limit,
    )
    return {**row, "key": key}


async def find(key: str):
    """The key's details, or None if it does not exist or was revoked."""
    key_hash = hash_key(key)
    try:
        found = await pool.fetchrow(
            "SELECT id, name, role, rate_limit FROM api_keys WHERE key_hash = $1 AND revoked_at IS NULL", key_hash
        )
    except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError):  # OSError includes timeouts
        found, checked = remembered.get(key_hash, (None, 0))
        if not found or time.monotonic() - checked >= REMEMBER:
            raise
        return found
    if found:
        remembered[key_hash] = found, time.monotonic()
    else:
        remembered.pop(key_hash, None)
    return found


async def revoke(key_id: int) -> bool:
    """Cancel a key. The row stays, so old logs still make sense. False if there is no such active key."""
    return await pool.fetchval(
        "UPDATE api_keys SET revoked_at = now() WHERE id = $1 AND revoked_at IS NULL RETURNING true", key_id
    ) or False


async def main():
    if len(sys.argv) not in (2, 3) or sys.argv[2:] not in ([], ["client"], ["admin"]):
        sys.exit('Usage: python keys.py "name" [client|admin]')
    load_dotenv()
    await connect()
    made = await create(*sys.argv[1:])
    await pool.close()
    print(f"Made {made['role']} key number {made['id']}. Copy it now, it cannot be shown again:\n\n{made['key']}")


if __name__ == "__main__":
    asyncio.run(main())
