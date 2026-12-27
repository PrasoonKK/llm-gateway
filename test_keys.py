import asyncio
import os

import asyncpg
import pytest

import keys

CHAT = {"model": "nope", "messages": [{"role": "user", "content": "hello"}]}  # 400 once past the guard


def make(gateway, role):
    key = gateway.portal.call(keys.create, "test", role)["key"]
    return {"Authorization": f"Bearer {key}"}


def test_only_the_hash_is_stored(gateway):
    key = make(gateway, "client")["Authorization"].removeprefix("Bearer ")
    row = gateway.portal.call(keys.pool.fetchrow, "SELECT * FROM api_keys")
    assert key not in str(dict(row))
    assert row["key_hash"] == keys.hash_key(key)


def test_chat_needs_a_valid_key(gateway):
    def status(headers):
        return gateway.post("/v1/chat/completions", json=CHAT, headers=headers).status_code

    assert status({}) == 401
    assert status({"Authorization": "Bearer wrong"}) == 401
    assert status({"Authorization": "Basic abc"}) == 401
    assert status(make(gateway, "client")) == 400  # the guard let it in


def test_health_needs_no_key(gateway):
    assert gateway.get("/health").status_code == 200


def test_client_cannot_use_admin_endpoints(gateway):
    client = make(gateway, "client")
    for headers, status in [({}, 401), (client, 403)]:
        assert gateway.post("/admin/keys", json={"name": "x"}, headers=headers).status_code == status
        assert gateway.delete("/admin/keys/1", headers=headers).status_code == status


def test_admin_makes_a_key_and_revokes_it(gateway):
    admin = make(gateway, "admin")
    made = gateway.post("/admin/keys", json={"name": "app", "rate_limit": 5}, headers=admin)
    assert made.status_code == 201
    assert (made.json()["role"], made.json()["rate_limit"]) == ("client", 5)

    new = {"Authorization": f"Bearer {made.json()['key']}"}
    assert gateway.post("/v1/chat/completions", json=CHAT, headers=new).status_code == 400
    assert gateway.delete(f"/admin/keys/{made.json()['id']}", headers=admin).status_code == 200
    refused = gateway.post("/v1/chat/completions", json=CHAT, headers=new)
    assert (refused.status_code, refused.json()["error"]["type"]) == (401, "gateway_error")
    assert gateway.delete(f"/admin/keys/{made.json()['id']}", headers=admin).status_code == 404


@pytest.mark.parametrize("bad", [{}, {"name": ""}, {"name": "x", "role": "boss"}, {"name": "x", "rate_limit": 0}])
def test_bad_new_keys_are_rejected(gateway, bad):
    assert gateway.post("/admin/keys", json=bad, headers=make(gateway, "admin")).status_code == 422


@pytest.mark.parametrize("problem", [ConnectionRefusedError, TimeoutError, asyncpg.InterfaceError("closed")])
def test_postgres_down_gives_a_clear_error(gateway, monkeypatch, problem):
    async def find(key):
        raise problem

    monkeypatch.setattr(keys, "find", find)
    response = gateway.post("/v1/chat/completions", json=CHAT, headers={"Authorization": "Bearer x"})
    assert response.status_code == 503


def test_accepts_the_kind_of_address_neon_gives(monkeypatch):
    async def go():
        await keys.connect()
        await keys.pool.close()

    monkeypatch.setenv("DATABASE_URL", os.environ["DATABASE_URL"] + "?sslmode=prefer&channel_binding=require")
    asyncio.run(go())


def test_known_key_still_works_for_a_while_when_postgres_is_down(gateway, monkeypatch):
    def status(headers):
        return gateway.post("/v1/chat/completions", json=CHAT, headers=headers).status_code

    class Down:
        async def fetchrow(self, *args):
            raise ConnectionRefusedError

        executemany = fetchrow  # the request log uses this one

    known, unknown, revoked = (make(gateway, "client") for _ in range(3))
    assert status(known) == status(revoked) == 400
    gateway.portal.call(keys.revoke, 3)
    assert status(revoked) == 401

    with monkeypatch.context() as patch:
        patch.setattr(keys, "pool", Down())
        assert status(known) == 400
        assert status(unknown) == status(revoked) == 503
        patch.setattr(keys, "REMEMBER", 0)
        assert status(known) == 503
