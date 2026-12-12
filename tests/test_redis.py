import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from redis import ConnectionError
from starlette.requests import Request

from app.auth import digest
from app.main import auth_address, create_app


def redis_cache(system):
    cache = system["app"].state.cache
    if not cache.client:
        pytest.skip("Set FOF_TEST_REDIS_URL to run real Redis integration tests")
    return cache


@pytest.mark.parametrize("peer,forwarded,expected", [
    ("10.42.3.10", "198.51.100.5", "198.51.100.5"),
    ("198.51.100.7", "198.51.100.5", "198.51.100.7"),
    ("10.42.3.10", "invalid", "10.42.3.10"),
    ("10.42.3.10", "", "10.42.3.10"),
])
def test_auth_rate_limit_trusts_only_cluster_proxy(peer, forwarded, expected):
    request = Request({"type": "http", "client": (peer, 1234),
                       "headers": [(b"cf-connecting-ip", forwarded.encode())]})
    assert auth_address(request, ["10.42.0.0/16"]) == expected


def test_nonce_is_consumed_once_across_concurrent_requests(system):
    cache = redis_cache(system)
    c = system["client"]
    nonce = c.post("/auth/challenge").json()["nonce"]
    assert 0 < cache.client.ttl(cache.key("nonce:" + digest(nonce))) <= 300
    claims = {"email": "catprogrammer.vlad@gmail.com", "sub": "owner",
              "email_verified": True, "nonce": nonce}
    body = {"id_token": json.dumps(claims), "nonce": nonce}
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(c.post, "/auth/google", json=body) for _ in range(2)]
        assert sorted(f.result().status_code for f in futures) == [200, 401]


def test_expired_nonce_cannot_log_in(system):
    cache = redis_cache(system)
    c = system["client"]
    nonce = c.post("/auth/challenge").json()["nonce"]
    cache.client.delete(cache.key("nonce:" + digest(nonce)))
    claims = {"email": "catprogrammer.vlad@gmail.com", "sub": "owner",
              "email_verified": True, "nonce": nonce}
    assert c.post("/auth/google", json={"id_token": json.dumps(claims), "nonce": nonce}).status_code == 401


def test_rate_limit_shared_between_replicas_and_bounded(system):
    cache = redis_cache(system)
    c = system["client"]
    for _ in range(30):
        assert c.post("/auth/challenge").status_code == 200
    response = c.post("/auth/challenge")
    assert response.status_code == 429
    keys = list(cache.client.scan_iter(cache.key("rate:*")))
    assert len(keys) == 1 and 0 < cache.client.ttl(keys[0]) <= 60


def test_redis_outage_blocks_auth_but_not_liveness(system, monkeypatch):
    cache = redis_cache(system)

    def unavailable(*args, **kwargs):
        raise ConnectionError("test outage")

    monkeypatch.setattr(cache, "allow_auth", unavailable)
    monkeypatch.setattr(cache, "ready", unavailable)
    assert system["client"].post("/auth/challenge").status_code == 503
    assert system["client"].get("/health/ready").status_code == 503
    assert system["client"].get("/health/live").status_code == 200


def test_cache_hits_invalidation_and_access_revocation(scenario):
    cache = redis_cache(scenario)
    c = scenario["client"]
    admin, vanya = scenario["admin"]["headers"], scenario["vanya"]["headers"]
    assert c.get("/rating", headers=vanya).json()["hero"]["days"] == 0
    assert list(cache.client.scan_iter(cache.key("data:*")))
    report = scenario["publish"]()
    # A write drops cached numbers before anyone is told to refresh.
    assert c.get("/rating", headers=vanya).json()["hero"]["days"] == 1
    scenario["decide"](report, 400)
    assert c.get("/rating", headers=vanya).json()["hero"]["total"] == 400
    # Cached responses still run current database authorization on every request.
    target = scenario["vanya"]["id"]
    assert c.patch(f"/members/{target}", json={"status": "disabled"}, headers=admin).status_code == 200
    assert c.get("/rating", headers=vanya).status_code == 403
    assert c.post("/auth/logout", headers=admin).status_code == 204
    assert c.get("/rating", headers=admin).status_code == 401


def test_events_cross_replicas_through_redis(scenario):
    """A report published on one API process pops up on a phone connected to another."""
    redis_cache(scenario)
    other = create_app(scenario["settings"], scenario["engine"])
    with TestClient(other) as replica:
        with replica.websocket_connect("/ws", headers=scenario["ira"]["headers"]) as phone:
            report = scenario["publish"](scenario["vanya"])
            assert phone.receive_json() == {"type": "new_report", "report_id": report["id"],
                                            "author_name": "Ваня"}
