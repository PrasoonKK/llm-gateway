<div align="center">

# 🚦 LLM Gateway

**When one AI provider breaks, your app keeps getting answers.**

[![Tests](https://github.com/PrasoonKK/llm-gateway/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/PrasoonKK/llm-gateway/actions/workflows/ci.yml)

### [▶ Try the live demo](https://llm-gateway-u1en.onrender.com)

No sign-up needed. Cut the line to Groq, and watch the switchboard connect you to Gemini instead.
Then find your call in the [live logbook](https://llm-gateway-u1en.onrender.com/logbook).

<a href="https://llm-gateway-u1en.onrender.com"><img src="docs/demo.jpg" width="720" alt="The demo page, drawn as a telephone switchboard. The line to Groq is cut, so the cable was moved to Gemini, which answered."></a>

<sub>The demo runs on a free server that sleeps when nobody uses it, so the first visit can take a minute.</sub>

</div>

## 🎯 The goal

Most apps that use AI depend on one provider. When that provider is down or too busy, the app stops working too.

This project puts one server, the **gateway**, between your apps and three AI providers: Groq, Gemini and OpenRouter.
Your app sends its message to one address. The gateway finds a provider that answers, controls who can use it,
and shows you what it costs.

## ✨ What it does

| | |
| --- | --- |
| 🔀 **Switches providers** | If one fails, it tries again, then moves to the next. One that keeps failing gets a rest. |
| 🔑 **Checks API keys** | Every app gets its own key, which you can cancel at any time. |
| 🚧 **Limits the speed** | No single app can use up everything. |
| ⚡ **Remembers answers** | The same question again is answered from memory, without asking a provider. |
| 💬 **Streams** | Answers can arrive word by word. |
| 📊 **Shows the numbers** | A dashboard with speed, errors and estimated cost. Your words are never logged. |

<a href="https://llm-gateway-u1en.onrender.com/logbook"><img src="docs/logbook.jpg" width="720" alt="The public logbook of the demo, with one lamp for each call. Yellow lamps were answered by Groq, orange ones were moved to another provider."></a>

This is the public logbook of the demo. The full dashboard covers all apps and needs an admin key.

## 🗺️ How a message travels

```mermaid
flowchart LR
    App([Your app]) --> Guard[Check key] --> Limit[Check speed limit] --> Cache[Seen it before?] --> Router{Router}
    Router --> Groq
    Router -. if Groq fails .-> Gemini
    Router -. if Gemini fails too .-> OpenRouter
```

**Built with** Python, FastAPI, Postgres (keys and log), Redis (limits and remembered answers), Docker and GitHub Actions.

## 📈 How well it works

| | |
| --- | --- |
| **850 of 850** | messages answered while a provider was broken for 10 seconds |
| **1.15 seconds** | until the next provider took over |
| **468 a second** | messages handled, with about 25 ms added or less for 95% of them |

Measured on a laptop with a pretend AI provider. The free demo server is much smaller, so expect less there.

<details>
<summary><b>All the measurements, and a slowdown they revealed</b></summary>

<br>

`loadtest.py` runs the real gateway, Postgres and Redis on one laptop (Core i7-12700H, Linux in WSL), with one gateway
process and a pretend provider that takes 200 ms to answer. December 2026.

**Load.** "Added" is the time through the gateway minus the time without it. Half of the messages are faster than p50,
and 95% are faster than p95.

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

**The slowdown.** With 200 apps at once, the gateway first managed only 279 messages a second. The HTTP library
compares all its open connections with each other on every message, and reconnected each time above 20 connections.
Splitting them into 20 small groups raised that to 756.

</details>

## 🚀 Run it yourself

You need [Docker](https://docs.docker.com/get-started/get-docker/) and one free key, from
[Groq](https://console.groq.com/keys), [Gemini](https://aistudio.google.com/apikey) or
[OpenRouter](https://openrouter.ai/keys). With two or more keys, the gateway can switch between them.

**1. Get the code**

```
git clone https://github.com/PrasoonKK/llm-gateway
cd llm-gateway
```

**2. Add your key.** Copy the file `.env.example`, name the copy `.env`, and paste your key into it.

**3. Start everything**

```
docker compose up --build
```

**4. Open http://localhost:8000** and send a message. 🎉

Press Ctrl+C to stop. Your keys and the log are kept for next time.

## 🔌 Use it in your app

While it runs, make a gateway key in a second terminal. It is shown only once:

```
docker compose exec gateway python keys.py "my app" admin
```

The gateway understands the same requests as OpenAI, so you can use their library (`pip install openai`).
Only the address and the key change:

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8000/v1", api_key="gw_...")
answer = client.chat.completions.create(model="fast", messages=[{"role": "user", "content": "Hello!"}])
print(answer.choices[0].message.content)
```

| Model name | Who answers |
| --- | --- |
| `fast` | the first provider that works |
| `groq/fast`, `gemini/fast`, `openrouter/fast` | only that provider |

**Good to know**

- An `admin` key also opens the dashboard at http://localhost:8000/dashboard. For an app that only sends messages,
  write `client` instead.
- Each key may send 60 messages a minute.
- Answers are remembered for an hour, but only for requests with `temperature=0` that are not streamed.

## 🔍 More details

<details>
<summary><b>What happens when something breaks</b></summary>

<br>

- **A provider fails:** the gateway tries it up to 3 times, then uses the next one. After 3 failed messages in a row,
  that provider is skipped for 30 seconds.
- **Redis is down:** each gateway counts messages in its own memory and forgets remembered answers. Limits get looser,
  but apps still get answers.
- **Postgres is down:** keys used in the last 10 minutes keep working. Other keys get error 503.
- **A streamed answer breaks off:** before the first word, another provider takes over. After that the app gets an
  error event, because a second model would not continue the same sentence.
- **Nobody answers:** the app gets an error after 90 seconds at most.

**Known limits:** a provider that hangs without answering is given up on only after 60 seconds, and each gateway
process remembers provider failures by itself.

</details>

<details>
<summary><b>How keys and messages are kept safe</b></summary>

<br>

- Only hashes of gateway keys are stored, so a stolen database does not reveal them.
- Provider keys stay on the server, in `.env` or the host's settings. Apps never see them.
- The words of messages are never logged. Remembered answers are kept separately for each key.
- The demo page needs no key, so it has its own limits: per visitor, for everyone together, and per day. Without Redis
  it cannot count, so it closes. Breaking Groq there only affects that visitor.

</details>

<details>
<summary><b>Work on the code without Docker</b></summary>

<br>

These commands are for Windows PowerShell. Postgres and Redis must be running, and their addresses must be in `.env`.

```powershell
python -m venv $HOME\venvs\llm-gateway
& $HOME\venvs\llm-gateway\Scripts\python.exe -m pip install -r requirements-dev.txt
& $HOME\venvs\llm-gateway\Scripts\python.exe -m uvicorn main:app
```

If they run inside Ubuntu (WSL), keep it awake in its own terminal, because Windows puts it to sleep when idle:

```powershell
wsl -d Ubuntu --exec sleep infinity
```

With a gateway key in `.env` as `GATEWAY_API_KEY`, these send a message, and show a remembered answer:

```powershell
& $HOME\venvs\llm-gateway\Scripts\python.exe hello.py "hello"
& $HOME\venvs\llm-gateway\Scripts\python.exe ask_twice.py
```

The tests, the failure demo and the load test need a second database named `gateway_test`. They use pretend
providers, so they cost nothing:

```powershell
& $HOME\venvs\llm-gateway\Scripts\python.exe -m pytest
& $HOME\venvs\llm-gateway\Scripts\python.exe loadtest.py outage
& $HOME\venvs\llm-gateway\Scripts\python.exe loadtest.py load
```

On Windows the load numbers are lower than on Linux.

</details>

<details>
<summary><b>Put it online</b></summary>

<br>

`render.yaml` tells [Render](https://render.com) to run the Docker image and a small Redis. Postgres is at
[Neon](https://neon.com). Render asks for the database address and the provider keys once, when you first set it up.

On every push, GitHub runs all the tests and starts everything with Docker as described above. A push to `main` goes
live only if that works.

</details>
