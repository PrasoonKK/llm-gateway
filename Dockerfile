# The recipe for a box that holds the gateway and everything it needs to run.
FROM python:3.14-slim

WORKDIR /app

# Packages first: they rarely change, so Docker can reuse this step when only our code changed.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Only these files go in. Keys are never in the box; the host passes them in when it starts.
COPY main.py router.py breaker.py keys.py ratelimit.py cache.py requestlog.py dashboard.html demo.html logbook.html ./
COPY fonts ./fonts

# Do not run as the all-powerful root user.
USER nobody

CMD ["sh", "-c", "exec uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000}"]
