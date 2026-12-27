"""Shared by the tests. They use the real Postgres and Redis, but separate test databases."""
import os

import pytest
import redis
from fastapi.testclient import TestClient

import keys
import main


@pytest.fixture
def redis_url():
    url = os.environ["REDIS_URL"].rpartition("/")[0] + "/15"
    with redis.from_url(url) as client:
        client.flushdb()
    return url


@pytest.fixture
def gateway(monkeypatch, redis_url):
    monkeypatch.setenv("REDIS_URL", redis_url)
    monkeypatch.setenv("DATABASE_URL", os.environ["DATABASE_URL"].rpartition("/")[0] + "/gateway_test")
    with TestClient(main.app) as gateway:
        gateway.portal.call(keys.pool.execute, "TRUNCATE api_keys, requests RESTART IDENTITY")
        yield gateway
