"""LLM gateway: pass a chat request to Groq, Gemini or OpenRouter, streamed or not."""
import json
import os

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from router import ProviderError, ask_with_failover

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

app = FastAPI(title="LLM Gateway")
client = httpx.AsyncClient(timeout=httpx.Timeout(60, connect=5))


def error_body(message: str) -> dict:
    # OpenAI clients expect errors in this shape.
    return {"error": {"message": message, "type": "gateway_error"}}


def error(status: int, message: str) -> JSONResponse:
    return JSONResponse(error_body(message), status)


async def relay(response: httpx.Response, name: str):
    """Pass a streamed answer on as it arrives. If it breaks off, end with an error event."""
    unfinished = b""
    done = False
    problem = f"{name} stopped before the answer was complete."
    try:
        async for chunk in response.aiter_bytes():
            # Only send whole lines, so a break never leaves half a message.
            lines, newline, unfinished = (unfinished + chunk).rpartition(b"\n")
            if newline:
                done = done or any(line.strip() == b"data: [DONE]" for line in lines.split(b"\n"))
                yield lines + newline
    except httpx.TimeoutException:
        problem = f"{name} took too long to continue the answer."
    except httpx.RequestError:
        pass
    finally:
        await response.aclose()
    if not done:
        yield f"\ndata: {json.dumps(error_body(problem))}\n\n".encode()


def retry_after(response: httpx.Response) -> float:
    """Seconds the provider asked us to wait. It may also send a date, which we treat as too long."""
    try:
        return float(response.headers.get("retry-after", 0))
    except ValueError:
        return float("inf")


async def ask_provider(name: str, alias: str, body: dict):
    """Ask one provider. Returns the reply for the app, or raises ProviderError."""
    provider = PROVIDERS[name]
    key = os.getenv(provider["key_name"])
    if not key:
        raise ProviderError(500, f"{provider['key_name']} is missing. Add it to .env and restart the server.", can_retry=False)

    try:
        response = await client.send(
            client.build_request(
                "POST",
                provider["url"],
                headers={"Authorization": f"Bearer {key}"},
                json={**body, "model": provider["models"][alias]},
            ),
            stream=True,
        )
        if body.get("stream") and response.is_success:
            return StreamingResponse(
                relay(response, name), media_type="text/event-stream", headers={"X-Provider": name}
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


# shortcut: anyone who can reach the server can use it, keep it on 127.0.0.1 until API keys arrive on Day 4
@app.post("/v1/chat/completions")
async def chat(request: Request):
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

    # 3. Let the router find a provider that answers.
    try:
        return await ask_with_failover(names, lambda name: ask_provider(name, alias, body))
    except ProviderError as problem:
        return error(problem.status, problem.message)
