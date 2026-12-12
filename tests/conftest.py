import json
import os
import uuid
from datetime import UTC, date, datetime, time, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from app import auth, services
from app.config import Settings
from app.main import create_app
from app.models import Base

ADMIN = "catprogrammer.vlad@gmail.com"


@pytest.fixture
def system(tmp_path, monkeypatch):
    url = os.environ.get("FOF_TEST_DATABASE_URL", Settings().database_url)
    admin_engine = create_engine(url)
    schema = "test_" + uuid.uuid4().hex
    with admin_engine.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    Base.metadata.create_all(engine)
    settings = Settings(database_url=url, app_env="test",
                        google_client_id="test.apps.googleusercontent.com",
                        redis_url=os.environ.get("FOF_TEST_REDIS_URL", ""),
                        redis_prefix="fof:test:" + uuid.uuid4().hex,
                        upload_dir=tmp_path / "files")
    app = create_app(settings, engine)
    monkeypatch.setattr(auth, "verify_google", lambda token, audience: json.loads(token))
    # Tests move the group calendar by hand; a Monday keeps weekday rules predictable.
    clock = {"today": date(2026, 12, 7)}
    monkeypatch.setattr(services, "current_date", lambda _settings: clock["today"])
    monkeypatch.setattr("app.main.current_date", lambda _settings: clock["today"])
    monkeypatch.setattr("app.seed.current_date", lambda _settings: clock["today"])
    try:
        with TestClient(app) as client:
            def login(email, sub=None, activate=True, name=None):
                nonce = client.post("/auth/challenge").json()["nonce"]
                payload = {"sub": sub or email, "email": email, "email_verified": True,
                           "nonce": nonce,
                           "name": name or ("Влад" if email == ADMIN else email.split("@")[0])}
                response = client.post("/auth/google", json={
                    "id_token": json.dumps(payload), "nonce": nonce})
                assert response.status_code == 200, response.text
                data = response.json()
                header = {"Authorization": "Bearer " + data["access_token"]}
                # People join on the calendar the test controls, not on the real date.
                joined = datetime.combine(clock["today"], time(12), UTC).timestamp()
                with engine.begin() as connection:
                    connection.execute(text(
                        "UPDATE users SET created_at = :at WHERE id = :id AND created_at > :at"
                    ), {"at": int(joined), "id": data["user"]["id"]})
                if activate and data["user"]["status"] == "pending":
                    admin = login(ADMIN)
                    done = client.patch("/members/" + data["user"]["id"],
                                        json={"status": "active"}, headers=admin["headers"])
                    assert done.status_code == 200, done.text
                    data["user"] = done.json()
                return {**data, "headers": header, "id": data["user"]["id"]}

            def next_day(days=1):
                clock["today"] += timedelta(days=days)
                return clock["today"]

            yield {"client": client, "login": login, "engine": engine, "settings": settings,
                   "app": app, "clock": clock, "next_day": next_day}
    finally:
        cache = app.state.cache
        if cache.client:
            keys = list(cache.client.scan_iter(cache.key("*")))
            if keys:
                cache.client.delete(*keys)
            cache.close()
        engine.dispose()
        with admin_engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin_engine.dispose()


@pytest.fixture
def scenario(system):
    """Влад (admin, rated in points) and two friends who are paid."""
    client, login = system["client"], system["login"]
    admin = login(ADMIN, name="Влад")
    vanya = login("vanya@gmail.com", name="Ваня Петренко")
    ira = login("ira@gmail.com", name="Ира Мельник")

    def draft(author=vanya, content="SQL, JOIN\nПрошёл 3 урока.", minutes=120, operation_id=None):
        response = client.post("/reports", json={
            "operation_id": operation_id or str(uuid.uuid4()), "text": content,
            "minutes": minutes}, headers=author["headers"])
        assert response.status_code == 200, response.text
        return response.json()

    def publish(author=vanya, **kwargs):
        report = draft(author, **kwargs)
        response = client.post(f'/reports/{report["id"]}/publish', headers=author["headers"])
        assert response.status_code == 200, response.text
        return response.json()

    def rate(report, reviewer, value, comment="", expect=200):
        response = client.put(f'/reports/{report["id"]}/review',
                              json={"value": value, "comment": comment},
                              headers=reviewer["headers"])
        assert response.status_code == expect, response.text
        return response.json()

    def decide(report, amount, comment="", expect=200):
        response = client.post(f'/reports/{report["id"]}/decision',
                               json={"amount": amount, "comment": comment},
                               headers=admin["headers"])
        assert response.status_code == expect, response.text
        return response.json()

    return {**system, "admin": admin, "vanya": vanya, "ira": ira, "draft": draft,
            "publish": publish, "rate": rate, "decide": decide}
