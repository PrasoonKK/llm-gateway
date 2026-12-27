"""See the cache work: ask the running gateway the same question twice."""
import os
import sys
import time

import httpx
from dotenv import load_dotenv

load_dotenv()
headers = {"Authorization": f"Bearer {os.getenv('GATEWAY_API_KEY') or 'missing'}"}
question = sys.argv[1] if len(sys.argv) > 1 else "Why is the sky blue? One sentence."
request = {"model": "fast", "temperature": 0, "messages": [{"role": "user", "content": question}]}
sys.stdout.reconfigure(encoding="utf-8")

with httpx.Client(timeout=90) as client:
    client.get("http://127.0.0.1:8000/health")  # connect first, so it does not count in the first time
    for _ in range(2):
        start = time.perf_counter()
        response = client.post("http://127.0.0.1:8000/v1/chat/completions", headers=headers, json=request)
        took = (time.perf_counter() - start) * 1000
        if not response.is_success:
            sys.exit(response.text)
        source = "the cache" if response.headers.get("x-cache") else response.headers["x-provider"]
        print(f"{took:6.0f} ms from {source}: {response.json()['choices'][0]['message']['content']}")
