"""The router: decides which provider answers. This is the part Prasoon writes."""
import asyncio
import random
from collections import defaultdict

from breaker import Breaker

MAX_TRIES = 3  # per provider
MAX_WAIT = 2  # seconds; if we must wait longer than this, switching is quicker

breakers = defaultdict(Breaker)  # one per provider name


class ProviderError(Exception):
    """A provider could not answer.

    status:      the error code to show the app
    retry_after: how many seconds the provider asked us to wait
    can_retry:   False when asking the same provider again cannot help, such as a wrong key
    """

    def __init__(self, status, message, retry_after=0, can_retry=True):
        super().__init__(message)
        self.status = status
        self.message = message
        self.retry_after = retry_after
        self.can_retry = can_retry


def wait_time(problem, attempt):
    """Seconds to wait before asking the same provider again, or None to stop asking it."""
    bad_request = problem.status != 429 and problem.status < 500
    if bad_request or not problem.can_retry or attempt >= MAX_TRIES:
        return None
    # About 0.5s, then 1s. The random part stops many apps from all coming back at the same moment.
    wait = 0.5 * 2 ** (attempt - 1) * random.uniform(0.5, 1)
    wait = max(wait, problem.retry_after)
    return wait if wait <= MAX_WAIT else None


async def ask_with_retry(name, ask):
    """Ask one provider, and ask it again after a short wait if it was only a brief problem."""
    attempt = 1
    while True:
        try:
            return await ask(name)
        except ProviderError as problem:
            wait = wait_time(problem, attempt)
            if wait is None:
                raise
            await asyncio.sleep(wait)
            attempt = attempt + 1


async def ask_with_failover(names, ask, breakers=breakers):
    """Return the first answer we can get.

    names: the providers to try, in order, such as ["groq", "gemini"]
    ask:   `await ask("groq")` returns Groq's answer, or raises ProviderError
    breakers: the demo page passes its own, so a visitor's pretend failures stay theirs
    """
    # Only switch when the provider has a problem (429, or 500 and above).
    # For any other error the request itself is bad, so stop and raise it at once.
    for name in names:
        breaker = breakers[name]
        if not breaker.allow():
            last_error = ProviderError(503, f"{name} keeps failing, so it is resting. Try again soon.")
            continue
        try:
            answer = await ask_with_retry(name, ask)
            breaker.worked()
            return answer
        except ProviderError as problem:
            if problem.status != 429 and problem.status < 500:
                breaker.worked()  # it rejected a bad request, so the provider itself is fine
                raise
            breaker.failed()
            last_error = problem
    raise last_error
