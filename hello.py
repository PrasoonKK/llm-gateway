"""Chat with the running gateway. Usage: python hello.py "your message" openrouter/fast"""
import json
import os
import sys

import httpx
from dotenv import load_dotenv

sys.stdout.reconfigure(encoding="utf-8")  # Windows may crash on emoji otherwise
load_dotenv()
headers = {"Authorization": f"Bearer {os.getenv('GATEWAY_API_KEY') or 'missing'}"}
message = sys.argv[1] if len(sys.argv) > 1 else "hello"
model = sys.argv[2] if len(sys.argv) > 2 else "fast"
request = {"model": model, "stream": True, "messages": [{"role": "user", "content": message}]}

url = "http://127.0.0.1:8000/v1/chat/completions"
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
