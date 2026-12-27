"""Measure the gateway, and break a provider on purpose. Usage: python loadtest.py [load|outage]

Runs the real gateway, with the test databases, against a pretend provider. So it uses no AI plan and costs nothing.
"""
import asyncio
import json
import multiprocessing
import os
import statistics
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from urllib.request import Request, urlopen

import asyncpg
import redis
from dotenv import load_dotenv

FAKE, GATEWAY = 8101, 8102  # ports
THINKING = 0.2  # seconds the pretend provider takes to answer
CLIENTS = 4  # processes that send messages, so that sending is not the slow part
MESSAGE = json.dumps({"model": "fast", "messages": [{"role": "user", "content": "hello"}]}).encode()
ANSWER = json.dumps({
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "Hello!"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 10, "completion_tokens": 2},
}).encode()

down = set()


async def fake_provider(scope, receive, send):
    """/groq answers like Groq would. /down/groq and /up/groq break and repair it."""
    if scope["type"] != "http":
        return
    while (await receive()).get("more_body"):
        pass
    *action, name = scope["path"].strip("/").split("/")
    status = 200
    if action:
        (down.add if action == ["down"] else down.discard)(name)
    elif name in down:
        status = 503
    else:
        await asyncio.sleep(THINKING)
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(ANSWER)).encode())]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": ANSWER})


def gateway():
    """The real gateway. Only the providers' addresses are different."""
    import main

    for name, provider in main.PROVIDERS.items():
        provider["url"] = f"http://127.0.0.1:{FAKE}/{name}"
    return main.app


async def one_app(port, path, key, end):
    """Sends a message, waits for the answer, sends the next. Returns (start, seconds, status, provider) for each."""
    request = (
        f"POST {path} HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {key}\r\n"
        f"Content-Type: application/json\r\nContent-Length: {len(MESSAGE)}\r\n\r\n"
    ).encode() + MESSAGE
    results = []
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    while (start := time.time()) < end:
        clock = time.perf_counter()
        writer.write(request)
        first, *lines = (await reader.readuntil(b"\r\n\r\n")).decode().lower().split("\r\n")
        headers = dict(line.split(": ", 1) for line in lines if line)
        await reader.readexactly(int(headers["content-length"]))
        results.append((start, time.perf_counter() - clock, int(first.split()[1]), headers.get("x-provider")))
    writer.close()
    return results


def client_process(port, path, key, apps, end):
    async def go():
        groups = await asyncio.gather(*(one_app(port, path, key, end) for _ in range(apps)))
        return [result for group in groups for result in group]

    return asyncio.run(go())


def send_messages(pool, port, path, key, apps, seconds):
    """`apps` apps, each sending one message after another. Returns the pending results."""
    end = time.time() + seconds
    return [pool.submit(client_process, port, path, key, apps // CLIENTS, end) for _ in range(CLIENTS)]


def collect(pending):
    return sorted(result for part in pending for result in part.result())


def p50_p95(results):
    cuts = statistics.quantiles([seconds * 1000 for _, seconds, _, _ in results], n=20)
    return cuts[9], cuts[18]


def load(pool, key):
    seconds, warm_up = 5, 1
    print(f"The pretend provider takes {THINKING * 1000:.0f} ms. 'Added' is the time through the gateway minus the time without it.\n")
    print("| Apps at once | Messages a second | Failed | Added, p50 | Added, p95 |\n| --- | --- | --- | --- | --- |")
    for apps in (20, 50, 100, 150, 200):
        measured = []
        for port, path in ((FAKE, "/groq"), (GATEWAY, "/v1/chat/completions")):
            began = time.time()
            results = collect(send_messages(pool, port, path, key, apps, seconds))
            measured.append([r for r in results if r[0] > began + warm_up])
        direct, through = measured
        failed = sum(status != 200 for _, _, status, _ in through)
        added = [b - a for a, b in zip(p50_p95(direct), p50_p95(through))]
        print(f"| {apps} | {len(through) / (seconds - warm_up):.0f} | {failed} | {added[0]:.1f} ms | {added[1]:.1f} ms |", flush=True)


def outage(pool, key):
    def switch(action):
        urlopen(Request(f"http://127.0.0.1:{FAKE}/{action}/groq", method="POST")).close()
        return time.time()

    print("20 apps keep sending. Groq breaks after 5 seconds and is repaired 10 seconds later. This takes 50 seconds.\n")
    began = time.time()
    pending = send_messages(pool, GATEWAY, "/v1/chat/completions", key, 20, 50)
    time.sleep(5)
    broken = switch("down")
    time.sleep(10)
    repaired = switch("up")
    results = collect(pending)

    print("| Seconds | Groq | Gemini | Failed | Slowest |\n| --- | --- | --- | --- | --- |")
    for slot in range(0, 50, 5):
        part = [r for r in results if slot <= r[0] - began < slot + 5]
        by = [sum(status == 200 and provider == name for _, _, status, provider in part) for name in ("groq", "gemini")]
        print(f"| {slot} to {slot + 5} | {by[0]} | {by[1]} | {sum(r[2] != 200 for r in part)} | {max(r[1] for r in part):.2f} s |")

    during = [r for r in results if broken <= r[0] < repaired]
    ended = [(start + seconds, provider) for start, seconds, status, provider in results if status == 200]
    first_switched = min(end for end, provider in ended if provider == "gemini")
    slow = [r for r in during if r[1] > THINKING * 2]
    back = min(r[0] for r in results if r[0] >= repaired and r[3] == "groq")
    print(f"\nAnswered while Groq was down: {sum(r[2] == 200 for r in during) / len(during):.2%} of {len(during)} messages")
    print(f"First answer from Gemini:     {first_switched - broken:.2f} s after Groq broke")
    print(f"Messages that felt it:        {len(slow)} took over {THINKING * 2:.1f} s, the slowest {max(r[1] for r in during):.2f} s")
    print(f"Groq used again:              {back - repaired:.1f} s after it was repaired")


async def make_key():
    import keys

    await keys.connect()
    try:
        return (await keys.create("load test", rate_limit=1_000_000_000))["key"]
    finally:
        await keys.pool.close()


def wait_until_up(port, path):
    for _ in range(100):
        try:
            return urlopen(Request(f"http://127.0.0.1:{port}{path}")).close()
        except OSError:
            time.sleep(0.1)
    sys.exit(f"Nothing started on port {port}. Are Postgres and Redis running?")


def main():
    tests = {"load": load, "outage": outage}
    chosen = sys.argv[1:] or list(tests)
    if not set(chosen) <= set(tests):
        sys.exit(__doc__)
    load_dotenv()
    os.environ["DATABASE_URL"] = os.environ["DATABASE_URL"].rpartition("/")[0] + "/gateway_test"
    os.environ["REDIS_URL"] = os.environ["REDIS_URL"].rpartition("/")[0] + "/15"
    os.environ.update({name: "pretend" for name in ("GROQ_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY")})
    try:
        key = asyncio.run(make_key())
        redis.from_url(os.environ["REDIS_URL"]).ping()
    except (OSError, asyncpg.PostgresError, redis.RedisError) as problem:
        sys.exit(f"Postgres and Redis must be running first: {problem!r}")

    def start(app, port, *options):
        command = [sys.executable, "-m", "uvicorn", f"loadtest:{app}", "--port", str(port), *options]
        return subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    servers = [start("fake_provider", FAKE, "--no-access-log"), start("gateway", GATEWAY, "--factory")]
    try:
        wait_until_up(FAKE, "/up/groq")
        wait_until_up(GATEWAY, "/health")
        with ProcessPoolExecutor(CLIENTS, multiprocessing.get_context("spawn")) as pool:
            for name in chosen:
                tests[name](pool, key)
                print()
    finally:
        for server in servers:
            server.terminate()


if __name__ == "__main__":
    main()
