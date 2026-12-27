import asyncio

import pytest

import breaker
import router


@pytest.fixture
def clock(monkeypatch):
    """A pretend clock, so tests can skip 30 seconds without waiting."""
    clock = {"time": 1000}
    monkeypatch.setattr(breaker, "now", lambda: clock["time"])
    return clock


@pytest.fixture
def resting(clock):
    """A breaker whose provider just failed three times in a row."""
    b = breaker.Breaker()
    for _ in range(3):
        b.failed()
    return b


def test_step4_allows_a_new_provider(clock):
    assert breaker.Breaker().allow()


def test_step4_two_failures_are_not_enough(clock):
    b = breaker.Breaker()
    b.failed()
    b.failed()
    assert b.allow()


def test_step4_rests_after_three_failures(resting, clock):
    assert not resting.allow()
    clock["time"] += 29
    assert not resting.allow()


def test_step4_an_answer_resets_the_count(clock):
    b = breaker.Breaker()
    b.failed()
    b.failed()
    b.worked()
    b.failed()
    b.failed()
    assert b.allow()


def test_step4_lets_one_test_message_through_after_the_rest(resting, clock):
    clock["time"] += 31
    assert resting.allow()
    assert not resting.allow()  # everyone else waits for the test's result


def test_step4_opens_up_again_when_the_test_works(resting, clock):
    clock["time"] += 31
    resting.allow()
    resting.worked()
    assert resting.allow() and resting.allow()


def test_step4_rests_again_when_the_test_fails(resting, clock):
    clock["time"] += 31
    resting.allow()
    resting.failed()
    clock["time"] += 29
    assert not resting.allow()


def test_step4_router_skips_a_resting_provider(clock, monkeypatch):
    monkeypatch.setattr(router, "MAX_TRIES", 1)
    router.breakers.clear()
    asked = []

    async def ask(name):
        asked.append(name)
        if name == "groq":
            raise router.ProviderError(503, "down")
        return "answer"

    for _ in range(4):
        assert asyncio.run(router.ask_with_failover(["groq", "gemini"], ask)) == "answer"
    assert asked == ["groq", "gemini"] * 3 + ["gemini"]


def test_step4_a_bad_request_does_not_count_as_a_failure(clock, monkeypatch):
    router.breakers.clear()

    async def ask(name):
        raise router.ProviderError(400, "bad request")

    for _ in range(5):
        with pytest.raises(router.ProviderError, match="bad request"):
            asyncio.run(router.ask_with_failover(["groq"], ask))
