import json
import os
import uuid
from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from app import auth
from app.config import Settings
from app.main import create_app
from app.models import Base


@pytest.fixture
def system(tmp_path, monkeypatch):
    url = os.environ.get("FOF_TEST_DATABASE_URL", Settings().database_url)
    admin_engine = create_engine(url)
    schema = "test_" + uuid.uuid4().hex
    with admin_engine.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    Base.metadata.create_all(engine)
    settings = Settings(database_url=url, app_env="test", google_client_id="test.apps.googleusercontent.com",
                        redis_url=os.environ.get("FOF_TEST_REDIS_URL", ""),
                        redis_prefix="fof:test:" + uuid.uuid4().hex,
                        upload_dir=tmp_path / "photos")
    app = create_app(settings, engine)
    monkeypatch.setattr(auth, "verify_google", lambda token, audience: json.loads(token))
    try:
        with TestClient(app) as client:
            def login(email, sub=None, activate=True):
                nonce = client.post("/auth/challenge").json()["nonce"]
                payload = {"sub": sub or email, "email": email, "email_verified": True,
                           "nonce": nonce, "name": email.split("@")[0]}
                response = client.post("/auth/google", json={"id_token": json.dumps(payload), "nonce": nonce})
                assert response.status_code == 200, response.text
                data = response.json()
                header = {"Authorization": "Bearer " + data["access_token"]}
                if activate and data["user"]["status"] == "pending":
                    admin = login(settings.admin_email)
                    client.patch("/members/" + data["user"]["id"], json={"status": "active"}, headers=admin["headers"])
                return {**data, "headers": header}
            yield {"client": client, "login": login, "engine": engine, "settings": settings, "app": app}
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
    client, login = system["client"], system["login"]
    admin = login("catprogrammer.vlad@gmail.com")
    student = login("student@gmail.com")
    peer = login("peer@gmail.com")
    plan = client.post("/plans", json={"title": "Backend за год", "direction": "Backend",
                       "start_date": date.today().isoformat()}, headers=admin["headers"]).json()
    task_result = client.post(f'/plans/{plan["id"]}/tasks', json={"title": "API", "month": 1}, headers=admin["headers"])
    assert task_result.status_code == 201, task_result.text
    task = task_result.json()["tasks"][0]
    client.put(f'/plans/{plan["id"]}/assignments', json={"user_ids": [p["user"]["id"] for p in [admin, student, peer]]}, headers=admin["headers"])
    def draft(author=student, content="Изучил API", operation_id=None):
        response = client.post("/reports", json={"operation_id": operation_id or str(uuid.uuid4()),
            "task_id": task["id"], "learning_date": date.today().isoformat(), "text": content}, headers=author["headers"])
        assert response.status_code == 200, response.text
        return response.json()
    def publish(author=student):
        report = draft(author)
        response = client.post(f'/reports/{report["id"]}/publish', headers=author["headers"])
        assert response.status_code == 200, response.text
        return response.json()
    return {**system, "admin": admin, "student": student, "peer": peer, "plan": plan,
            "task": task, "draft": draft, "publish": publish}
