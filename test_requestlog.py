import json
import time

import httpx
import pytest

import keys
import main
import router

ASK = {"model": "groq/fast", "messages": [{"role": "user", "content": "my secret question"}]}
USAGE = {"prompt_tokens": 1_000_000, "completion_tokens": 2_000_000}
HI = b'data: {"choices": [{"delta": {"content": "hi"}}]}\n\n'
COUNTS = b"data: " + json.dumps({"choices": [], "usage": USAGE}).encode() + b"\n\n"
DONE = b"data: [DONE]\n\n"


@pytest.fixture
def send(gateway, monkeypatch):
    """Sends a message to a gateway whose providers answer with whatever `reply` returns."""
    monkeypatch.setattr(router, "MAX_TRIES", 1)
    for name in ("GROQ_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.setenv(name, "x")
    router.breakers.clear()
    key = gateway.portal.call(keys.create, "app", "client", 3)["key"]

    def send(reply, **changes):
        monkeypatch.setattr(main, "client", httpx.AsyncClient(transport=httpx.MockTransport(reply)))
        return gateway.post("/v1/chat/completions", json={**ASK, **changes}, headers={"Authorization": f"Bearer {key}"})

    return send


def rows(gateway, count):
    """The logged rows. The writer works in the background, so give it a moment."""
    for _ in range(100):
        found = gateway.portal.call(keys.pool.fetch, "SELECT * FROM requests ORDER BY id")
        if len(found) >= count:
            break
        time.sleep(0.02)
    assert len(found) == count
    return found


def test_a_message_is_logged_with_its_cost_but_not_its_words(gateway, send):
    send(lambda request: httpx.Response(200, json={"usage": USAGE}))
    [row] = rows(gateway, 1)
    assert (row["model"], row["provider"], row["status"], row["attempts"]) == ("groq/fast", "groq", 200, 1)
    assert (row["tokens_in"], row["tokens_out"]) == (1_000_000, 2_000_000)
    assert row["cost"] == pytest.approx(0.075 + 2 * 0.30)
    assert row["latency_ms"] > 0
    assert "secret" not in str(dict(row))


def test_failover_is_logged(gateway, send):
    send(lambda request: httpx.Response(503 if "groq" in request.url.host else 200, json={}), model="fast")
    [row] = rows(gateway, 1)
    assert (row["provider"], row["status"], row["attempts"]) == ("gemini", 200, 2)


def test_cache_hits_are_logged_as_free(gateway, send):
    for _ in range(2):
        send(lambda request: httpx.Response(200, json={"usage": USAGE}), temperature=0)
    hit = rows(gateway, 2)[1]
    assert (hit["cache_hit"], hit["cost"], hit["attempts"], hit["provider"]) == (True, 0, 0, "groq")


@pytest.mark.parametrize("asked_for_counts", [False, True])
def test_streams_are_logged_and_only_show_counts_if_asked(gateway, send, asked_for_counts):
    def reply(request):
        assert json.loads(request.content)["stream_options"]["include_usage"] is True
        return httpx.Response(200, content=HI + COUNTS + DONE)

    changes = {"stream_options": {"include_usage": True}} if asked_for_counts else {}
    response = send(reply, stream=True, **changes)
    assert (b"usage" in response.content) == asked_for_counts
    assert HI in response.content and DONE in response.content
    [row] = rows(gateway, 1)
    assert (row["status"], row["tokens_out"]) == (200, 2_000_000)


def test_a_broken_stream_is_logged_as_an_error(gateway, send):
    send(lambda request: httpx.Response(200, content=HI), stream=True)
    assert rows(gateway, 1)[0]["status"] == 502


def test_refused_and_bad_messages_are_logged(gateway, send):
    for _ in range(4):  # the limit is 3
        send(None, model="nope")
    assert [row["status"] for row in rows(gateway, 4)] == [400, 400, 400, 429]


def test_stats_add_up(gateway, send):
    send(lambda request: httpx.Response(200, json={"usage": USAGE}), temperature=0)
    send(None, temperature=0)  # from the cache
    send(lambda request: httpx.Response(503, json={}))
    send(None)  # over the limit
    rows(gateway, 4)

    admin = {"Authorization": f"Bearer {gateway.portal.call(keys.create, 'me', 'admin')['key']}"}
    stats = gateway.get("/admin/stats?minutes=15", headers=admin).json()
    totals = stats["totals"]
    assert (totals["messages"], totals["errors"], totals["slowed_down"], totals["cache_hits"]) == (4, 1, 1, 1)
    assert totals["cost"] == pytest.approx(0.675)
    assert 0 < totals["p50_ms"] <= totals["p95_ms"]
    assert sum(slot["messages"] for slot in stats["timeline"]) == 4
    assert [(p["name"], p["messages"], p["errors"], p["breaker"]) for p in stats["providers"]] == [
        ("groq", 2, 1, "working"), ("gemini", 0, 0, "working"), ("openrouter", 0, 0, "working"),
    ]


def test_stats_are_for_admins_and_the_page_holds_no_data(gateway):
    client = {"Authorization": f"Bearer {gateway.portal.call(keys.create, 'app')['key']}"}
    assert gateway.get("/admin/stats").status_code == 401
    assert gateway.get("/admin/stats", headers=client).status_code == 403
    assert "text/html" in gateway.get("/dashboard").headers["content-type"]
