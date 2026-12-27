import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

import main
import router

HELLO = {"model": "groq/fast", "messages": [{"role": "user", "content": "hello"}]}
gateway = TestClient(main.app)


@pytest.fixture(autouse=True)
def logged_in():
    """These tests are not about keys or limits, so let everyone in."""
    main.app.dependency_overrides[main.limited] = lambda: {"id": 1}
    main.app.state.cache = None  # tested in test_cache.py
    yield
    main.app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def fake_key(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "groq-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-key")
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-key")
    monkeypatch.setattr(router, "MAX_TRIES", 1)  # retries are tested in test_router.py
    router.breakers.clear()


def fake_provider(monkeypatch, handler):
    """Replace the real providers with a function, so tests need no key or internet."""
    monkeypatch.setattr(main, "client", httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def send(body=HELLO):
    return gateway.post("/v1/chat/completions", json=body)


def test_health():
    assert gateway.get("/health").json() == {"status": "ok"}


@pytest.mark.parametrize("model, name, auth", [
    ("fast", "groq", "Bearer groq-key"),
    ("groq/fast", "groq", "Bearer groq-key"),
    ("openrouter/fast", "openrouter", "Bearer openrouter-key"),
    ("gemini/fast", "gemini", "Bearer gemini-key"),
])
def test_passes_request_on_and_returns_answer(monkeypatch, model, name, auth):
    seen = []
    answer = {"choices": [{"message": {"role": "assistant", "content": "hi"}}]}

    def provider(request):
        seen.append(request)
        return httpx.Response(200, json=answer)

    fake_provider(monkeypatch, provider)
    response = send({**HELLO, "model": model, "temperature": 0.5})
    assert (response.status_code, response.json()) == (200, answer)
    assert response.headers["x-provider"] == name
    assert str(seen[0].url) == main.PROVIDERS[name]["url"]
    assert seen[0].headers.get("authorization") == auth
    assert json.loads(seen[0].content) == {
        **HELLO, "temperature": 0.5, "model": main.PROVIDERS[name]["models"]["fast"]
    }


@pytest.mark.parametrize("body", [
    [],
    {"model": "fast"},
    {**HELLO, "messages": []},
    {**HELLO, "model": "unknown"},
    {**HELLO, "model": ["fast"]},
    {**HELLO, "model": "unknown/fast"},
])
def test_bad_requests_are_rejected(body):
    assert send(body).status_code == 400


def test_invalid_json_is_rejected():
    assert gateway.post("/v1/chat/completions", content="not json").status_code == 400


def test_extra_space_around_a_pasted_key_is_ignored(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", " groq-key\n")
    seen = []
    fake_provider(monkeypatch, lambda request: seen.append(request) or httpx.Response(200, json={}))
    assert send().status_code == 200
    assert seen[0].headers["authorization"] == "Bearer groq-key"


def test_one_provider_key_is_enough(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    fake_provider(monkeypatch, lambda request: httpx.Response(200, json={}))
    assert send({**HELLO, "model": "fast"}).headers["x-provider"] == "openrouter"


def test_missing_key(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY")
    assert send().status_code == 500


@pytest.mark.parametrize("provider_status, our_status", [(400, 400), (429, 429), (500, 500), (401, 502), (402, 502), (403, 502), (404, 502)])
def test_provider_errors(monkeypatch, provider_status, our_status):
    fake_provider(monkeypatch, lambda request: httpx.Response(provider_status, json={"error": {"message": "x"}}))
    assert send().status_code == our_status


@pytest.mark.parametrize("answer, message", [
    ({"error": {"message": "busy"}, "user_id": "secret"}, "groq: busy"),
    ([{"error": {"message": "busy"}}], "groq: busy"),  # Gemini wraps errors in a list
    ({"error": "busy"}, "groq: unknown error"),
    ([], "groq: unknown error"),
])
def test_provider_errors_get_one_shape(monkeypatch, answer, message):
    fake_provider(monkeypatch, lambda request: httpx.Response(429, json=answer))
    assert send().json() == {"error": {"message": message, "type": "gateway_error"}}


def test_gemini_bad_key_is_our_problem(monkeypatch):
    answer = [{"error": {"message": "Please pass a valid API key"}}]
    fake_provider(monkeypatch, lambda request: httpx.Response(400, json=answer))
    assert send().status_code == 502


@pytest.mark.parametrize("status, headers, wait, can_retry", [
    (429, {"retry-after": "7"}, 7, True),
    (503, {}, 0, True),
    (429, {"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"}, float("inf"), True),
    (401, {}, 0, False),
])
def test_router_is_told_if_and_when_to_retry(monkeypatch, status, headers, wait, can_retry):
    fake_provider(monkeypatch, lambda request: httpx.Response(status, headers=headers, json={}))
    with pytest.raises(router.ProviderError) as caught:
        asyncio.run(main.ask_provider("groq", "fast", HELLO, main.requestlog.Entry(1)))
    assert (caught.value.retry_after, caught.value.can_retry) == (wait, can_retry)


def test_provider_sends_non_json(monkeypatch):
    fake_provider(monkeypatch, lambda request: httpx.Response(200, text="<html>"))
    assert send().status_code == 502


@pytest.mark.parametrize("problem, status", [(httpx.ReadTimeout, 504), (httpx.ConnectError, 502)])
def test_provider_unreachable(monkeypatch, problem, status):
    def provider(request):
        raise problem("x")

    fake_provider(monkeypatch, provider)
    assert send().status_code == status


HI = b'data: {"choices": [{"delta": {"content": "hi"}}]}\n\n'
DONE = b"data: [DONE]\n\n"


class FakeStream(httpx.AsyncByteStream):
    """Sends chunks one by one, then breaks if given a problem."""

    def __init__(self, chunks, problem=None):
        self.chunks, self.problem, self.closed = chunks, problem, False

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk
        if self.problem:
            raise self.problem("x")

    async def aclose(self):
        self.closed = True


def send_stream(monkeypatch, stream, status=200):
    fake_provider(monkeypatch, lambda request: httpx.Response(status, stream=stream))
    response = send({**HELLO, "stream": True})
    assert stream.closed
    return response


def test_stream_is_passed_on_unchanged(monkeypatch):
    # The chunks split a message, and even [DONE], in the middle.
    response = send_stream(monkeypatch, FakeStream([HI[:20], HI[20:] + DONE[:9], DONE[9:]]))
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.content == HI + DONE


@pytest.mark.parametrize("problem", [httpx.ReadError, httpx.ReadTimeout, None])
def test_broken_stream_ends_with_error_event(monkeypatch, problem):
    response = send_stream(monkeypatch, FakeStream([HI, HI[:20]], problem))
    events = [json.loads(e.removeprefix("data: ")) for e in response.text.split("\n") if e]
    assert events[0]["choices"][0]["delta"]["content"] == "hi"
    assert "error" in events[1] and len(events) == 2


def test_error_before_stream_starts_keeps_its_status(monkeypatch):
    response = send_stream(monkeypatch, FakeStream([b'{"error": {"message": "slow down"}}']), 429)
    assert (response.status_code, response.json()["error"]["message"]) == (429, "groq: slow down")


@pytest.mark.parametrize("stream", [
    FakeStream([], httpx.ReadError),
    FakeStream([b": still thinking\n\n"], httpx.ReadTimeout),
    FakeStream([]),
    FakeStream([b'data: {"id": "1", "error": {"message": "overloaded"}}\n\n']),
])
def test_stream_that_dies_before_it_starts_moves_to_the_next_provider(monkeypatch, stream):
    def provider(request):
        groq = str(request.url) == main.PROVIDERS["groq"]["url"]
        return httpx.Response(200, stream=stream if groq else FakeStream([HI, DONE]))

    fake_provider(monkeypatch, provider)
    response = send({**HELLO, "model": "fast", "stream": True})
    assert (response.headers["x-provider"], response.content) == ("gemini", HI + DONE)
    assert stream.closed


@pytest.mark.parametrize("streaming", [False, True])
def test_total_time_limit(monkeypatch, streaming):
    async def provider(request):
        await asyncio.sleep(5)

    monkeypatch.setattr(main, "TIME_LIMIT", 0.05)
    fake_provider(monkeypatch, provider)
    response = send({**HELLO, "stream": streaming})
    assert (response.status_code, response.json()["error"]["type"]) == (504, "gateway_error")


def test_connection_groups_take_turns():
    transport = main.ConnectionGroups(groups=2, each=1)
    used = []
    for number in range(2):
        transport.groups[number].handle_async_request = lambda request, number=number: asyncio.sleep(0, used.append(number))
    for _ in range(4):
        asyncio.run(transport.handle_async_request(None))
    assert used == [0, 1, 0, 1]
