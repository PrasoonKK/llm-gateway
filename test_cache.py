import httpx
import pytest

import cache
import keys
import main
import router

ASK = {"model": "groq/fast", "temperature": 0, "messages": [{"role": "user", "content": "hello"}]}


@pytest.fixture
def asked(gateway, monkeypatch):
    """A pretend provider that numbers its answers, and notes each request it gets."""
    asked = []

    def provider(request):
        asked.append(request)
        return httpx.Response(200, json={"answer": len(asked)})

    monkeypatch.setenv("GROQ_API_KEY", "x")
    monkeypatch.setattr(router, "MAX_TRIES", 1)
    router.breakers.clear()
    monkeypatch.setattr(main, "client", httpx.AsyncClient(transport=httpx.MockTransport(provider)))
    return asked


@pytest.fixture
def user(gateway):
    """Makes a new key, and returns a function that sends messages with it."""
    def new_user():
        key = gateway.portal.call(keys.create, "test")["key"]
        return lambda **changes: gateway.post(
            "/v1/chat/completions", json={**ASK, **changes}, headers={"Authorization": f"Bearer {key}"}
        )

    return new_user


def test_same_question_is_answered_from_the_cache(user, asked):
    bob = user()
    first, second = bob(), bob()
    assert first.json() == second.json() == {"answer": 1}
    assert len(asked) == 1
    assert "x-cache" not in first.headers
    assert (second.headers["x-cache"], second.headers["x-provider"]) == ("hit", "groq")


def test_one_user_never_gets_anothers_answer(user, asked):
    assert user()().json() == {"answer": 1}
    assert user()().json() == {"answer": 2}


@pytest.mark.parametrize("changes", [
    {"messages": [{"role": "user", "content": "hello!"}]},
    {"model": "gemini/fast"},
    {"max_tokens": 5},
])
def test_any_difference_asks_again(user, asked, monkeypatch, changes):
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    bob = user()
    bob()
    assert bob(**changes).json() == {"answer": 2}


@pytest.mark.parametrize("temperature", [0.7, None])
def test_only_temperature_0_is_saved(user, asked, temperature):
    bob = user()
    bob(temperature=temperature)
    assert bob(temperature=temperature).json() == {"answer": 2}


def test_streams_skip_the_cache(user, asked):
    bob = user()
    bob()
    bob(stream=True)
    assert len(asked) == 2


def test_errors_are_not_saved(user, asked, monkeypatch):
    bob = user()
    good = main.client
    broken = httpx.MockTransport(lambda request: httpx.Response(503, json={}))
    monkeypatch.setattr(main, "client", httpx.AsyncClient(transport=broken))
    assert bob().status_code == 503
    monkeypatch.setattr(main, "client", good)
    assert bob().json() == {"answer": 1}


def test_saved_answers_expire(user, asked, gateway):
    user()()
    client = main.app.state.cache.redis
    [name] = gateway.portal.call(client.keys, "cache:*")
    assert 0 < gateway.portal.call(client.ttl, name) <= cache.KEEP
    assert b"hello" not in name  # the question itself is not stored


def test_still_answers_when_redis_is_down(user, asked, monkeypatch):
    bob = user()
    monkeypatch.setitem(main.app.state.cache.redis.connection_pool.connection_kwargs, "port", 1)
    main.app.state.cache.redis.connection_pool.reset()
    assert [bob().json()["answer"] for _ in range(3)] == [1, 2, 3]
