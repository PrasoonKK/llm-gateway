# LLM Gateway

One server between your apps and AI providers. Apps send every message to the gateway. It checks who is asking,
passes the message to Groq, Gemini or OpenRouter, and switches to another one when a provider fails.
It accepts OpenAI-style chat requests, streamed or not.

```mermaid
flowchart LR
    App -->|API key| Guard[Check key] --> Limit[Rate limit] --> Cache[Cache] --> Router[Router: retries,<br>failover, circuit breaker]
    Router --> Groq & Gemini & OpenRouter
    Guard -.- Postgres[(Postgres:<br>keys, request log)]
    Limit & Cache -.- Redis[(Redis)]
```

**[Try the live demo](https://llm-gateway-u1en.onrender.com)**: break Groq and watch your message go to Gemini.
It runs on a free server that sleeps when unused, so the first visit can take a minute.

## Measured results

From `loadtest.py`: the real gateway, Postgres and Redis on one laptop (Core i7-12700H, Linux in WSL),
one gateway process, against a pretend provider that takes 200 ms to answer. December 2026.
The free server it is hosted on is much smaller, so expect less there.

**Load.** "Added" is the time through the gateway minus the time without it.

| Apps at once | Messages a second | Failed | Added, p50 | Added, p95 |
| --- | --- | --- | --- | --- |
| 20 | 95 | 0 | 4.8 ms | 9.7 ms |
| 50 | 228 | 0 | 6.1 ms | 12.5 ms |
| 100 | 468 | 0 | 4.7 ms | 25.2 ms |
| 150 | 647 | 0 | 14.1 ms | 40.6 ms |
| 200 | 756 | 0 | 55.5 ms | 112.1 ms |

**Outage.** 20 apps keep sending while the first provider answers every message with error 503 for 10 seconds.

| | |
| --- | --- |
| Answered during the outage | all 850 messages |
| Until the next provider answered | 1.15 s |
| Messages that were slowed down | 20, the slowest took 1.6 s |
| Until the repaired provider was used again | 21.6 s (it rests for 30 s after its last failure) |

**What the load test found.** With 200 apps at once, the gateway first managed only 279 messages a second. The HTTP library
compares all its open connections with each other on every message, and reconnected each time above 20 connections.
Splitting them into 20 small groups raised that to 756.

## Design choices

- **When Redis is down,** each gateway counts messages in its own memory and skips the cache. Limits get looser, but apps still get answers.
- **When Postgres is down,** keys used in the last 10 minutes keep working. Other keys get error 503.
- **A streamed answer** can move to another provider only before its first word. After that the app gets an error event,
  because a second model would not continue the same sentence.
- **Every message has 90 seconds** to get an answer, over all tries and providers.
- **The demo page needs no key,** so it has its own limits: per visitor, for everyone together, and per day. Without Redis
  it cannot count, so it closes. Breaking Groq there only affects that visitor.
- **Only hashes of API keys are stored,** and the words of messages are never logged. The cache keeps answers for an hour, separately per key.

Known limits: a provider that hangs without answering is given up on only after 60 seconds, and each gateway
process remembers provider failures by itself.

## Run it (Windows PowerShell)

    python -m venv $HOME\venvs\llm-gateway
    & $HOME\venvs\llm-gateway\Scripts\python.exe -m pip install -r requirements-dev.txt

Copy `.env.example` to `.env` and add your three provider keys.

Postgres and Redis run inside Ubuntu (WSL). Windows puts Ubuntu to sleep when it is idle, so keep it awake
in its own terminal:

    wsl -d Ubuntu --exec sleep infinity

Make yourself a key, and put it in `.env` as `GATEWAY_API_KEY`:

    & $HOME\venvs\llm-gateway\Scripts\python.exe keys.py "my laptop" admin

Then start the server:

    & $HOME\venvs\llm-gateway\Scripts\python.exe -m uvicorn main:app

In another terminal:

    & $HOME\venvs\llm-gateway\Scripts\python.exe hello.py "hello"

`fast` goes to Groq. To choose a provider, add its name:

    & $HOME\venvs\llm-gateway\Scripts\python.exe hello.py "hello" openrouter/fast
    & $HOME\venvs\llm-gateway\Scripts\python.exe hello.py "hello" gemini/fast

Each key has a limit of messages per minute. At temperature 0, a repeated question is answered from the cache
for an hour. To see that:

    & $HOME\venvs\llm-gateway\Scripts\python.exe ask_twice.py

To talk to the one on the internet, put its key in `.env` as `ONLINE_GATEWAY_API_KEY` and add `--online`:

    & $HOME\venvs\llm-gateway\Scripts\python.exe hello.py "hello" --online

## Dashboard

Every message is logged in Postgres: who, which provider, how long, tokens and estimated cost, but never the words.
Open http://127.0.0.1:8000/dashboard and enter an admin key to see the numbers.

## Load test and failure demo

Both use the test databases and a pretend provider, so they cost nothing. Each takes about a minute:

    & $HOME\venvs\llm-gateway\Scripts\python.exe loadtest.py outage
    & $HOME\venvs\llm-gateway\Scripts\python.exe loadtest.py load

On Windows the load numbers are lower than on Linux.

## Test it

    & $HOME\venvs\llm-gateway\Scripts\python.exe -m pytest

GitHub runs the same tests on every push, then builds the Docker image and checks that it starts.

## Put it online

`render.yaml` tells [Render](https://render.com) to run the Docker image and a small Redis. Postgres is at
[Neon](https://neon.com). Render asks for the database address and the provider keys once, when you first set it up.
A push to `main` goes live only after the tests pass.
