# LLM Gateway

One server between your apps and AI model providers. So far it passes chat requests
to Groq, OpenRouter or Gemini, and can stream the answer word by word.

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

## Test it

    & $HOME\venvs\llm-gateway\Scripts\python.exe -m pytest

GitHub runs the same tests on every push, then builds the Docker image and checks that it starts.

## Put it online

`render.yaml` tells [Render](https://render.com) to run the Docker image and a small Redis. Postgres is at
[Neon](https://neon.com). Render asks for the database address and the provider keys once, when you first set it up.
A push to `main` goes live only after the tests pass.
