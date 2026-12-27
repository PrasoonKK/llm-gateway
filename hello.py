"""Chat with the running gateway. Usage: python hello.py "your message" openrouter/fast

Add --online to talk to the one on the internet instead of the one on this computer.
"""
import json
import os
import sys

import httpx
from dotenv import load_dotenv

sys.stdout.reconfigure(encoding="utf-8")  # Windows may crash on emoji otherwise
load_dotenv()
words = [word for word in sys.argv[1:] if word != "--online"]
online = "--online" in sys.argv
server = "https://llm-gateway-u1en.onrender.com" if online else "http://127.0.0.1:8000"
key = os.getenv("ONLINE_GATEWAY_API_KEY" if online else "GATEWAY_API_KEY")
headers = {"Authorization": f"Bearer {key or 'missing'}"}
message = words[0] if words else "hello"
model = words[1] if len(words) > 1 else "fast"
request = {"model": model, "stream": True, "messages": [{"role": "user", "content": message}]}

url = f"{server}/v1/chat/completions"
with httpx.stream("POST", url, headers=headers, json=request, timeout=90) as response:
    if not response.is_success:
        sys.exit(response.read().decode())
    print(f"[{response.headers['x-provider']}] ", end="")
    for line in response.iter_lines():
        if not line.startswith("data: ") or line == "data: [DONE]":
            continue
        event = json.loads(line.removeprefix("data: "))
        if "error" in event:
            sys.exit(f"\n{event['error']['message']}")
        if event["choices"]:
            print(event["choices"][0]["delta"].get("content") or "", end="", flush=True)
print()
