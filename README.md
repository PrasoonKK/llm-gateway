# LLM Gateway

One server between your apps and AI model providers. So far it passes chat requests
to Groq, OpenRouter or Gemini, and can stream the answer word by word.

## Run it (Windows PowerShell)

    python -m venv $HOME\venvs\llm-gateway
    & $HOME\venvs\llm-gateway\Scripts\python.exe -m pip install -r requirements.txt

Copy `.env.example` to `.env` and add your three keys. Then start the server:

    & $HOME\venvs\llm-gateway\Scripts\python.exe -m uvicorn main:app

In a second terminal:

    & $HOME\venvs\llm-gateway\Scripts\python.exe hello.py "hello"

`fast` goes to Groq. To choose a provider, add its name:

    & $HOME\venvs\llm-gateway\Scripts\python.exe hello.py "hello" openrouter/fast
    & $HOME\venvs\llm-gateway\Scripts\python.exe hello.py "hello" gemini/fast

## Test it

    & $HOME\venvs\llm-gateway\Scripts\python.exe -m pytest
