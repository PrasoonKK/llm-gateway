import asyncio

import pytest

import router
from router import ProviderError, ask_with_failover


@pytest.fixture(autouse=True)
def one_try_each(monkeypatch):
    """Steps 1 and 2 are only about switching, so each provider gets one try."""
    monkeypatch.setattr(router, "MAX_TRIES", 1)
    router.breakers.clear()


@pytest.fixture
def waits(monkeypatch):
    """Allow three tries, and note the waits instead of really waiting."""
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(router, "MAX_TRIES", 3)
    monkeypatch.setattr(router.asyncio, "sleep", sleep)
    return waits


def run(names, broken=(), status=503):
    """Ask pretend providers. Returns the answer and the list of who was asked."""
    asked = []

    async def ask(name):
        asked.append(name)
        if name in broken:
            raise ProviderError(status, f"{name} is down")
        return f"answer from {name}"

    try:
        return asyncio.run(ask_with_failover(names, ask)), asked
    except ProviderError as problem:
        return problem.message, asked


def test_step1_uses_first_provider_when_it_works():
    assert run(["groq", "gemini"]) == ("answer from groq", ["groq"])


def test_step1_moves_on_when_first_provider_fails():
    assert run(["groq", "gemini", "openrouter"], broken=["groq"]) == ("answer from gemini", ["groq", "gemini"])


def test_step1_keeps_moving_on():
    answer, asked = run(["groq", "gemini", "openrouter"], broken=["groq", "gemini"])
    assert (answer, asked) == ("answer from openrouter", ["groq", "gemini", "openrouter"])


def test_step1_gives_last_error_when_all_fail():
    assert run(["groq", "gemini"], broken=["groq", "gemini"]) == ("gemini is down", ["groq", "gemini"])


def test_step1_does_not_hide_bugs_in_our_own_code():
    async def ask(name):
        raise ZeroDivisionError

    with pytest.raises(ZeroDivisionError):
        asyncio.run(ask_with_failover(["groq", "gemini"], ask))


@pytest.mark.parametrize("status", [400, 404, 422, 499])
def test_step2_stops_when_the_request_is_bad(status):
    assert run(["groq", "gemini"], broken=["groq"], status=status) == ("groq is down", ["groq"])


@pytest.mark.parametrize("status", [429, 500, 503, 504])
def test_step2_still_switches_when_the_provider_has_a_problem(status):
    assert run(["groq", "gemini"], broken=["groq"], status=status) == ("answer from gemini", ["groq", "gemini"])


def run_with(problem, failures):
    """Groq fails this many times and then works. Gemini always works."""
    asked = []

    async def ask(name):
        asked.append(name)
        if name == "groq" and len(asked) <= failures:
            raise problem
        return f"answer from {name}"

    return asyncio.run(ask_with_failover(["groq", "gemini"], ask)), asked


def test_step3_asks_again_after_a_brief_problem(waits):
    assert run_with(ProviderError(503, "busy"), failures=1) == ("answer from groq", ["groq", "groq"])
    assert len(waits) == 1


def test_step3_switches_after_three_tries_and_waits_longer_each_time(waits):
    answer, asked = run_with(ProviderError(503, "busy"), failures=99)
    assert (answer, asked) == ("answer from gemini", ["groq", "groq", "groq", "gemini"])
    assert 0.25 <= waits[0] <= 0.5 <= waits[1] <= 1


def test_step3_waits_as_long_as_the_provider_asks(waits):
    run_with(ProviderError(429, "busy", retry_after=1.5), failures=1)
    assert waits == [1.5]


@pytest.mark.parametrize("problem", [
    ProviderError(429, "busy for a minute", retry_after=60),
    ProviderError(502, "wrong key", can_retry=False),
])
def test_step3_switches_at_once_when_waiting_cannot_help(waits, problem):
    assert run_with(problem, failures=99) == ("answer from gemini", ["groq", "gemini"])
    assert waits == []


def test_step3_does_not_repeat_a_bad_request(waits):
    with pytest.raises(ProviderError):
        run_with(ProviderError(400, "bad request"), failures=99)
    assert waits == []
