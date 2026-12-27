import json
import re

import httpx
import pytest

import main
import router


@pytest.fixture
def demo(gateway, monkeypatch):
    """Sends a demo message. Every provider answers with its own address, unless `reply` says otherwise."""
    for name in ("GROQ_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.setenv(name, "x")
    monkeypatch.setattr(router, "MAX_TRIES", 1)
    router.breakers.clear()
    main.demo_breakers.clear()
    asked = []

    def reply(request):
        asked.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": request.url.host}}]})

    def send(reply=reply, headers=None, **changes):
        monkeypatch.setattr(main, "client", httpx.AsyncClient(transport=httpx.MockTransport(reply)))
        return gateway.post("/demo/chat", json={"message": "hi", "visitor": "ann", **changes}, headers=headers)

    send.asked = asked
    return send


def route(response):
    return [(step["provider"], step["result"]) for step in response.json()["route"]]


def test_page_opens_without_a_key(gateway):
    page = gateway.get("/")
    assert page.status_code == 200
    fonts = re.findall(r'url\("(/fonts/[^"]+)"\)', page.text)
    assert fonts and all(gateway.get(font).status_code == 200 for font in fonts)


def test_answers_without_a_key_and_keeps_answers_short(demo):
    response = demo()
    assert (response.json()["answer"], route(response)) == ("api.groq.com", [("groq", "answered")])
    assert json.loads(demo.asked[0].content)["max_tokens"] == 1000


def test_breaking_groq_only_affects_that_visitor(demo):
    for _ in range(3):
        assert route(demo(break_groq=True)) == [("groq", "failed"), ("gemini", "answered")]
    assert route(demo(break_groq=True)) == [("groq", "resting"), ("gemini", "answered")]
    assert route(demo(visitor="bob")) == [("groq", "answered")]
    assert router.breakers["groq"].failures == 0  # apps with a real key notice nothing


@pytest.mark.parametrize("bad", [{"message": ""}, {"message": "x" * 301}, {"visitor": ""}])
def test_bad_messages_are_refused(demo, bad):
    assert demo(**bad).status_code == 422
    assert not demo.asked


@pytest.mark.parametrize("limit, addresses, allowed", [
    ("DEMO_VISITOR", ["1.1.1.1"] * 4, 2),
    ("DEMO_VISITOR", ["1.1.1.1", "2.2.2.2"] * 2, 4),
    ("DEMO_EVERYONE", ["1.1.1.1", "2.2.2.2", "3.3.3.3"], 2),
    ("DEMO_DAY", ["1.1.1.1", "2.2.2.2", "3.3.3.3"], 2),
])
def test_limits(demo, monkeypatch, limit, addresses, allowed):
    monkeypatch.setattr(main, limit, 2)
    statuses = [demo(headers={"cf-connecting-ip": address}).status_code for address in addresses]
    assert statuses == [200] * allowed + [429] * (len(addresses) - allowed)
    assert len(demo.asked) == allowed


def test_closed_when_redis_cannot_count(demo, monkeypatch):
    async def count_today(name):
        raise ConnectionError

    monkeypatch.setattr(main.app.state.limiter, "count_today", count_today)
    assert demo().status_code == 503
    assert not demo.asked


@pytest.mark.parametrize("answer", [
    httpx.Response(429, json={"error": {"message": "limit reached for org_secret"}}),
    httpx.Response(200, json={"choices": [{"message": {"content": None}}]}),
])
def test_failures_do_not_show_provider_details(demo, answer):
    response = demo(lambda request: answer)
    assert response.status_code == 503
    assert "org_secret" not in response.text
