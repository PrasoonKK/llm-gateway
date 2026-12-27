"""LLM gateway: pass a chat request to Groq, Gemini or OpenRouter, streamed or not."""
import asyncio
import itertools
import json
import math
import os
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

import asyncpg
import httpx
import redis
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import keys
import requestlog
from breaker import Breaker
from cache import Cache, cache_key, can_cache
from ratelimit import RateLimiter
from router import ProviderError, ask_with_failover, breakers

load_dotenv()

# Tried in this order. All three accept the same OpenAI-style request. "models" maps our name to the provider's name.
PROVIDERS = {
    "groq": {
        "url": "https://api.groq.com/openai/v1/chat/completions",
        "key_name": "GROQ_API_KEY",
        "models": {"fast": "openai/gpt-oss-20b"},
    },
    "gemini": {
        "url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "key_name": "GEMINI_API_KEY",
        "models": {"fast": "gemini-3.5-flash-lite"},
    },
    "openrouter": {
        "url": "https://openrouter.ai/api/v1/chat/completions",
        "key_name": "OPENROUTER_API_KEY",
        "models": {"fast": "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free"},
    },
}

TIME_LIMIT = 90  # seconds to get an answer, or the start of a streamed one, over all tries and providers


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Runs when the server starts, and after `yield` when it stops."""
    await keys.connect()
    await requestlog.start()
    app.state.limiter = limiter = RateLimiter(os.environ["REDIS_URL"])
    app.state.cache = Cache(limiter.redis, limiter.breaker)
    app.state.demo_numbers = None, 0
    app.state.demo_lock = asyncio.Lock()
    yield
    await requestlog.stop()
    await limiter.redis.aclose()
    await keys.pool.close()


app = FastAPI(title="LLM Gateway", lifespan=lifespan)
app.mount("/fonts", StaticFiles(directory=Path(__file__).with_name("fonts")))


class ConnectionGroups(httpx.AsyncBaseTransport):
    """Open connections to the providers, in small groups that take turns.

    httpx compares all connections in a group with each other on every message. One group of 300 took so long
    that the gateway handled 32 messages a second; 20 groups of 10 handle over 700 (see loadtest.py).
    """

    def __init__(self, groups: int = 20, each: int = 10):
        ssl = httpx.create_ssl_context()
        # Both limits must be equal: above the second one, httpx reconnects for every message.
        limits = httpx.Limits(max_connections=each, max_keepalive_connections=each)
        self.groups = [httpx.AsyncHTTPTransport(verify=ssl, limits=limits) for _ in range(groups)]
        self.turns = itertools.cycle(self.groups)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await next(self.turns).handle_async_request(request)


client = httpx.AsyncClient(transport=ConnectionGroups(), timeout=httpx.Timeout(60, connect=5))


def error_body(message: str) -> dict:
    # OpenAI clients expect errors in this shape.
    return {"error": {"message": message, "type": "gateway_error"}}


def error(status: int, message: str, headers: dict | None = None) -> JSONResponse:
    return JSONResponse(error_body(message), status, headers)


@app.exception_handler(HTTPException)
async def http_error(request: Request, problem: HTTPException) -> JSONResponse:
    return error(problem.status_code, problem.detail, problem.headers)


async def caller(request: Request):
    """The guard: who is calling? Stops the request unless it carries a valid key."""
    scheme, _, key = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not key:
        raise HTTPException(401, "Send your API key in the header 'Authorization: Bearer YOUR_KEY'.")
    try:
        found = await keys.find(key.strip())
    except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError):  # OSError includes timeouts
        raise HTTPException(503, "Cannot check API keys right now. Try again soon.")
    if not found:
        raise HTTPException(401, "This API key is not valid.")
    return found


async def limited(request: Request, who=Depends(caller)):
    """The rate limit: stops a key that has sent too many messages."""
    wait = await request.app.state.limiter.take(who["id"], who["rate_limit"])
    if wait > 0:
        requestlog.Entry(who["id"], status=429).save()
        seconds = math.ceil(wait)
        raise HTTPException(
            429,
            f"Too many messages: this key may send {who['rate_limit']} a minute. Try again in {seconds}s.",
            {"Retry-After": str(seconds)},
        )
    return who


async def admin(who=Depends(caller)):
    if who["role"] != "admin":
        raise HTTPException(403, "Only an admin key can do this.")


def read_usage(line: bytes):
    """From one streamed line: the token counts, and whether the line holds nothing else."""
    try:
        event = json.loads(line.strip().removeprefix(b"data:"))
        return event.get("usage"), event.get("choices") == []
    except (ValueError, AttributeError):
        return None, False


async def read_start(chunks) -> tuple[bytes, bool]:
    """Read a streamed answer up to its first event. Returns what we read, and whether the answer really started."""
    start = b""
    async for chunk in chunks:
        start += chunk
        for line in start.split(b"\n")[:-1]:  # the last piece may be half a line
            if line.startswith(b"data:"):
                try:
                    return start, "error" not in json.loads(line.removeprefix(b"data:"))
                except (ValueError, TypeError):
                    return start, True  # not ours to judge, pass it on
    return start, False


async def with_start(start: bytes, chunks):
    yield start
    async for chunk in chunks:
        yield chunk


async def relay(response: httpx.Response, chunks, name: str, model: str, wants_usage: bool, log: requestlog.Entry):
    """Pass a streamed answer on as it arrives. If it breaks off, end with an error event."""
    unfinished = b""
    done = False
    problem = f"{name} stopped before the answer was complete."
    log.status = 499  # what we log if the app hangs up before the end
    try:
        async for chunk in chunks:
            # Only send whole lines, so a break never leaves half a message.
            lines, newline, unfinished = (unfinished + chunk).rpartition(b"\n")
            if not newline:
                continue
            send = []
            for line in lines.split(b"\n"):
                if line.strip() == b"data: [DONE]":
                    done = True
                elif b'"usage"' in line:
                    usage, nothing_else = read_usage(line)
                    log.count_tokens(usage, model)
                    if nothing_else and not wants_usage:
                        continue  # we asked for this line, not the app
                send.append(line)
            yield b"\n".join(send) + newline
        log.status = 200 if done else 502
    except httpx.TimeoutException:
        problem = f"{name} took too long to continue the answer."
        log.status = 200 if done else 504
    except httpx.RequestError:
        log.status = 200 if done else 502
    finally:
        log.save()
        await response.aclose()
    if not done:
        yield f"\ndata: {json.dumps(error_body(problem))}\n\n".encode()


def retry_after(response: httpx.Response) -> float:
    """Seconds the provider asked us to wait. It may also send a date, which we treat as too long."""
    try:
        return float(response.headers.get("retry-after", 0))
    except ValueError:
        return float("inf")


async def ask_provider(name: str, alias: str, body: dict, log: requestlog.Entry):
    """Ask one provider. Returns the reply for the app, or raises ProviderError."""
    provider = PROVIDERS[name]
    model = provider["models"][alias]
    log.provider = name
    log.attempts += 1
    key = os.getenv(provider["key_name"], "").strip()  # a pasted key often brings a space or new line along
    if not key:
        raise ProviderError(500, f"{provider['key_name']} is missing. Add it to the gateway's settings and restart it.", can_retry=False)

    body = {**body, "model": model}
    options = body.get("stream_options") if isinstance(body.get("stream_options"), dict) else {}
    if body.get("stream"):
        # Ask for token counts, so we can log the cost.
        body["stream_options"] = {**options, "include_usage": True}

    try:
        response = await client.send(
            client.build_request(
                "POST",
                provider["url"],
                headers={"Authorization": f"Bearer {key}"},
                json=body,
            ),
            stream=True,
        )
        if body.get("stream") and response.is_success:
            # Until the first event nothing has reached the app, so another provider can still take over.
            chunks = response.aiter_bytes()
            started = False
            try:
                start, started = await read_start(chunks)
            finally:
                if not started:
                    await response.aclose()
            if not started:
                raise ProviderError(502, f"{name} stopped before the answer began.")
            return StreamingResponse(
                relay(response, with_start(start, chunks), name, model, bool(options.get("include_usage")), log),
                media_type="text/event-stream",
                headers={"X-Provider": name},
            )
        await response.aread()
    except httpx.TimeoutException:
        # It already used up a full minute, so do not wait for it again.
        raise ProviderError(504, f"{name} took too long to answer.", can_retry=False)
    except httpx.RequestError:
        raise ProviderError(502, f"Could not reach {name}.")

    if response.status_code in (401, 402, 403, 404):
        # The gateway's key, account or model name is the problem, not the app's request.
        raise ProviderError(
            502, f"{name} refused the gateway's key, account or model (status {response.status_code}).", can_retry=False
        )
    try:
        data = response.json()
    except ValueError:
        raise ProviderError(502, f"{name} sent back something that is not JSON.")
    if response.is_success:
        log.count_tokens(data.get("usage") if isinstance(data, dict) else None, model)
        return JSONResponse(data, headers={"X-Provider": name})
    # Keep only the message: the rest differs per provider and can include our account ID.
    try:
        message = (data[0] if isinstance(data, list) else data)["error"]["message"]
    except (KeyError, IndexError, TypeError):
        message = "unknown error"
    if response.status_code == 400 and "api key" in str(message).lower():
        # Gemini reports a bad key as 400 instead of 401.
        raise ProviderError(502, f"{name} refused the gateway's key.", can_retry=False)
    raise ProviderError(response.status_code, f"{name}: {message}", retry_after(response))


@app.get("/health")
def health():
    return {"status": "ok"}


class NewKey(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    role: Literal["client", "admin"] = "client"
    rate_limit: int = Field(60, ge=1, le=100_000)  # messages per minute


@app.post("/admin/keys", status_code=201, dependencies=[Depends(admin)])
async def create_key(new: NewKey):
    return await keys.create(new.name, new.role, new.rate_limit)


@app.delete("/admin/keys/{key_id}", dependencies=[Depends(admin)])
async def revoke_key(key_id: int):
    if not await keys.revoke(key_id):
        raise HTTPException(404, "There is no active key with that number.")
    return {"id": key_id, "revoked": True}


@app.get("/admin/stats", dependencies=[Depends(admin)])
async def stats(minutes: Annotated[int, Query(ge=1, le=1440)] = 60):
    numbers = await requestlog.stats(minutes)
    seen = {provider["name"]: provider for provider in numbers["providers"]}
    nothing = {"messages": 0, "errors": 0, "p50_ms": None, "p95_ms": None}
    numbers["providers"] = [
        {"name": name, **nothing, **seen.get(name, {}), "breaker": breakers[name].state()} for name in PROVIDERS
    ]
    return numbers


@app.get("/dashboard")
def dashboard():
    # The page itself holds no data. It asks for an admin key, then calls /admin/stats.
    return FileResponse(Path(__file__).with_name("dashboard.html"))


# The demo page needs no key, so these limits protect our provider plans.
DEMO_VISITOR = 8  # messages a minute
DEMO_EVERYONE = 15  # messages a minute, all visitors together
DEMO_DAY = 300  # messages a day, all visitors together
DEMO_RULES = "You are a demo on a web page. Answer in at most three short sentences of plain text, without Markdown."
demo_breakers = {}  # visitor -> their own circuit breakers


@app.get("/")
def demo():
    return FileResponse(Path(__file__).with_name("demo.html"))


@app.get("/logbook")
def logbook():
    return FileResponse(Path(__file__).with_name("logbook.html"))


@app.get("/demo/stats")
async def demo_stats(request: Request):
    """Anyone may read these numbers, so Postgres is asked at most once every 3 seconds."""
    state = request.app.state
    async with state.demo_lock:
        numbers, until = state.demo_numbers
        if time.monotonic() >= until:
            try:
                numbers = await requestlog.demo_stats()
            except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError):
                raise HTTPException(503, "The logbook cannot be read right now. Try again soon.")
            seen = {provider["name"]: provider for provider in numbers["providers"]}
            numbers["providers"] = [
                {"name": name, "answered": 0, "typical_ms": None, **seen.get(name, {})} for name in PROVIDERS
            ]
            state.demo_numbers = numbers, time.monotonic() + 3
    return numbers


class DemoMessage(BaseModel):
    message: str = Field(min_length=1, max_length=300)
    visitor: str = Field(min_length=1, max_length=40)  # a random name made by the page
    break_groq: bool = False


@app.post("/demo/chat")
async def demo_chat(request: Request, sent: DemoMessage):
    """One message from the demo page. Also tells which providers were tried, so the page can draw the route."""
    limiter = request.app.state.limiter
    # Render sits behind Cloudflare, which puts the visitor's real address here.
    address = request.headers.get("cf-connecting-ip") or request.client.host
    for who, limit in ((address, DEMO_VISITOR), ("everyone", DEMO_EVERYONE)):
        wait = math.ceil(await limiter.take(f"demo:{who}", limit))
        if wait:
            raise HTTPException(429, f"The demo is busy. Try again in {wait} s.", {"Retry-After": str(wait)})
    try:
        today = await limiter.count_today("demo")
    except (redis.RedisError, OSError):
        raise HTTPException(503, "The demo is closed for a moment. Try again soon.")
    if today > DEMO_DAY:
        raise HTTPException(429, "The demo has used up its free messages for today. Come back tomorrow.")

    if len(demo_breakers) >= 1000:
        demo_breakers.clear()
    breakers = demo_breakers.setdefault(sent.visitor, defaultdict(Breaker))
    body = {
        "messages": [{"role": "system", "content": DEMO_RULES}, {"role": "user", "content": sent.message}],
        "max_tokens": 1000,  # some models think first, and that counts too
    }
    log = requestlog.Entry(0, model="demo")  # no key has number 0
    tries = dict.fromkeys(PROVIDERS, 0)

    async def ask(name):
        tries[name] += 1
        if name == "groq" and sent.break_groq:
            log.provider = name
            raise ProviderError(503, "Switched off by the visitor.")
        response = await ask_provider(name, "fast", body, log)
        try:
            text = json.loads(response.body)["choices"][0]["message"]["content"].strip()
        except (KeyError, IndexError, TypeError, AttributeError):
            text = ""
        if not text:
            raise ProviderError(502, f"{name} sent an empty answer.", can_retry=False)
        return name, text

    try:
        async with asyncio.timeout(TIME_LIMIT):
            provider, text = await ask_with_failover(list(PROVIDERS), ask, breakers)
        log.status = 200
    except (ProviderError, TimeoutError):
        # No details here: a provider's own message can name our account.
        log.status = 503
        raise HTTPException(503, "No provider could answer just now. Try again soon.")
    finally:
        log.save()

    route = []
    for name in PROVIDERS:
        result = "answered" if name == provider else "failed" if tries[name] else "resting"
        route.append({"provider": name, "result": result, "tries": tries[name]})
        if name == provider:
            break
    return {"answer": text, "provider": provider, "ms": (time.perf_counter() - log.started) * 1000, "route": route}


@app.post("/v1/chat/completions")
async def chat(request: Request, who=Depends(limited)):
    log = requestlog.Entry(who["id"])
    streaming = False
    try:
        response = await answer(request, who, log)
        streaming = isinstance(response, StreamingResponse)  # then relay() logs it at the end
        log.status = response.status_code
        return response
    finally:
        if not streaming:
            log.save()


async def answer(request: Request, who, log: requestlog.Entry):
    # 1. Check the request.
    try:
        body = await request.json()
    except ValueError:
        return error(400, "The request body must be valid JSON.")
    if not isinstance(body, dict) or not isinstance(body.get("messages"), list) or not body["messages"]:
        return error(400, "'messages' must be a non-empty list.")
    if not isinstance(body.get("model"), str):
        return error(400, "'model' must be text, such as 'fast'.")

    # 2. "fast" may use any provider; "gemini/fast" means only Gemini.
    name, _, alias = body["model"].rpartition("/")
    names = [n for n in PROVIDERS if name in ("", n) and alias in PROVIDERS[n]["models"]]
    if not names:
        return error(400, "Unknown model. Use 'fast', or name a provider, such as 'openrouter/fast'.")

    log.model = body["model"]

    # 3. Has this key asked exactly this before?
    saved_as = cache_key(who["id"], body) if can_cache(body) else None
    cache = request.app.state.cache
    if saved_as and (saved := await cache.get(saved_as)):
        log.provider, saved_answer = saved
        log.cache_hit = True
        return Response(saved_answer, media_type="application/json", headers={"X-Provider": log.provider, "X-Cache": "hit"})

    # 4. Let the router find a provider that answers.
    try:
        async with asyncio.timeout(TIME_LIMIT):
            response = await ask_with_failover(names, lambda name: ask_provider(name, alias, body, log))
    except TimeoutError:
        return error(504, f"No provider answered within {TIME_LIMIT} seconds.")
    except ProviderError as problem:
        return error(problem.status, problem.message)
    if saved_as:
        await cache.save(saved_as, response.headers["x-provider"], response.body)
    return response
