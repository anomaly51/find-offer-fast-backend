import io
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.main import create_app
from app.models import AuditEvent, Decision, Notification, Report, User, now


def test_google_bootstrap_and_pending_access(system):
    client, login = system["client"], system["login"]
    admin = login("catprogrammer.vlad@gmail.com", sub="stable-google-sub")
    assert admin["user"]["role"] == "admin"
    pending = login("new@gmail.com", activate=False)
    assert pending["user"]["status"] == "pending"
    assert client.get("/plans", headers=pending["headers"]).status_code == 403
    assert client.get("/reports").status_code == 401
    assert client.post("/auth/demo", json={"persona": "admin"}).status_code == 404
    # Authorization never trusts a role sent by the client.
    nonce = client.post("/auth/challenge").json()["nonce"]
    assert client.post("/auth/google", json={"id_token": "{}", "nonce": nonce, "role": "admin"}).status_code == 422


def test_unverified_email_nonce_replay_and_foreign_subject(system):
    client = system["client"]
    nonce = client.post("/auth/challenge").json()["nonce"]
    claims = {"email": "catprogrammer.vlad@gmail.com", "sub": "owner", "nonce": nonce, "email_verified": False}
    body = {"id_token": json.dumps(claims), "nonce": nonce}
    assert client.post("/auth/google", json=body).status_code == 401
    claims["email_verified"] = True
    body["id_token"] = json.dumps(claims)
    assert client.post("/auth/google", json=body).status_code == 200
    assert client.post("/auth/google", json=body).status_code == 401
    nonce2 = client.post("/auth/challenge").json()["nonce"]
    claims.update(sub="different-sub", nonce=nonce2)
    assert client.post("/auth/google", json={"id_token": json.dumps(claims), "nonce": nonce2}).status_code == 409


def test_demo_and_production_are_separated(system):
    with pytest.raises(ValidationError):
        Settings(app_env="production", demo_mode=True, google_client_id="configured")
    with pytest.raises(ValidationError):
        Settings(app_env="production", google_client_id="")
    demo = Settings(database_url=system["settings"].database_url, app_env="test", demo_mode=True,
                    upload_dir=system["settings"].upload_dir)
    with TestClient(create_app(demo, system["engine"])) as client:
        data = client.post("/auth/demo", json={"persona": "admin"}).json()
        assert data["user"]["email"] == "admin@demo.invalid"
        assert data["user"]["role"] == "admin"


def test_roles_assignments_and_reminders(scenario):
    c, admin, student = scenario["client"], scenario["admin"], scenario["student"]
    assert c.post("/plans", json={"title": "No", "direction": "No", "start_date": str(date.today())}, headers=student["headers"]).status_code == 403
    payload = {"reminder_time": "23:00", "timezone": "Europe/Kyiv", "weekdays": [0, 3, 5]}
    target = student["user"]["id"]
    updated = c.put(f"/members/{target}/reminder", json=payload, headers=admin["headers"])
    assert updated.status_code == 200
    assert updated.json()["settings_updated_by"] == admin["user"]["id"]
    assert updated.json()["settings_revision"] == 2
    assert c.get("/me", headers=student["headers"]).json()["reminder_time"] == "23:00"
    payload["weekdays"] = [1, 1]
    assert c.put("/me/reminder", json=payload, headers=student["headers"]).status_code == 422
    payload.update(weekdays=[1], timezone="Not/AZone")
    assert c.put("/me/reminder", json=payload, headers=student["headers"]).status_code == 422


def test_report_retries_and_notification_targets(scenario):
    c, student = scenario["client"], scenario["student"]
    operation = str(uuid4())
    draft = scenario["draft"](operation_id=operation)
    assert scenario["draft"](operation_id=operation)["id"] == draft["id"]
    for _ in range(2):
        assert c.post(f'/reports/{draft["id"]}/publish', headers=student["headers"]).status_code == 200
    with Session(scenario["engine"]) as db:
        assert db.scalar(select(func.count()).select_from(Report)) == 1
        assert db.scalar(select(func.count()).select_from(Notification)) == 2
        assert student["user"]["id"] not in db.scalars(select(Notification.user_id)).all()
        assert db.scalar(select(func.count()).select_from(AuditEvent).where(AuditEvent.action == "report_published")) == 1
    duplicate = scenario["draft"](content="Второй отчёт")
    assert c.post(f'/reports/{duplicate["id"]}/publish', headers=student["headers"]).status_code == 409


def test_zero_missing_votes_and_self_review(scenario):
    c, report = scenario["client"], scenario["publish"]()
    path = f'/reports/{report["id"]}/review'
    assert report["average_minor"] is None
    assert c.put(path, json={"amount_minor": 10000}, headers=scenario["student"]["headers"]).status_code == 403
    first = c.put(path, json={"amount_minor": 0}, headers=scenario["admin"]["headers"]).json()
    assert first["average_minor"] == 0
    assert len(first["reviews"]) == 1
    final = c.put(path, json={"amount_minor": 50000}, headers=scenario["peer"]["headers"]).json()
    assert final["average_minor"] == 25000
    assert len(final["reviews"]) == 2
    changed = c.put(path, json={"amount_minor": 10000}, headers=scenario["admin"]["headers"]).json()
    assert len(changed["reviews"]) == 2
    own = scenario["publish"](scenario["admin"])
    assert c.put(f'/reports/{own["id"]}/review', json={"amount_minor": 0}, headers=scenario["admin"]["headers"]).status_code == 403


def test_review_queue_is_independent_and_clears_after_vote(scenario):
    c, report = scenario["client"], scenario["publish"]()
    header = scenario["admin"]["headers"]
    queue = c.get("/review-queue", headers=header)
    assert queue.status_code == 200, queue.text
    assert [r["id"] for r in queue.json()] == [report["id"]]
    assert c.get("/review-queue", headers=scenario["student"]["headers"]).json() == []
    c.put(f'/reports/{report["id"]}/review', json={"amount_minor": 0}, headers=header)
    assert c.get("/review-queue", headers=header).json() == []


@pytest.mark.parametrize("amount", [-100, 50100, 1, 100.0, "100"])
def test_rating_validation(scenario, amount):
    report = scenario["publish"]()
    assert scenario["client"].put(f'/reports/{report["id"]}/review', json={"amount_minor": amount}, headers=scenario["admin"]["headers"]).status_code == 422


def test_decision_and_external_payment_are_separate_and_idempotent(scenario):
    c, report = scenario["client"], scenario["publish"]()
    base = f'/reports/{report["id"]}'
    admin, student = scenario["admin"]["headers"], scenario["student"]["headers"]
    c.put(base+"/review", json={"amount_minor": 32000}, headers=admin)
    assert c.post(base+"/decision", json={"amount_minor": 40000}, headers=student).status_code == 403
    for _ in range(2):
        decision = c.post(base+"/decision", json={"amount_minor": 40000}, headers=admin).json()
        assert decision["average_minor"] == 32000
        assert decision["decision"]["amount_minor"] == 40000
        assert decision["transfer"] is None
    assert c.post(base+"/decision", json={"amount_minor": 30000}, headers=admin).status_code == 409
    assert c.put(base+"/review", json={"amount_minor": 0}, headers=scenario["peer"]["headers"]).status_code == 409
    assert c.post(base+"/receipt", json={"received": True}, headers=student).status_code == 409
    for _ in range(2):
        sent = c.post(base+"/transfer", json={"sent_at": now()}, headers=admin).json()
        assert sent["payment_status"] == "sent"
    assert c.post(base+"/receipt", json={"received": True}, headers=scenario["peer"]["headers"]).status_code == 403
    disputed = c.post(base+"/receipt", json={"received": False}, headers=student).json()
    assert disputed["payment_status"] == "disputed"
    for _ in range(2):
        assert c.post(base+"/receipt", json={"received": True}, headers=student).json()["payment_status"] == "received"
    assert c.post(base+"/receipt", json={"received": False}, headers=student).status_code == 409
    with Session(scenario["engine"]) as db:
        assert db.scalar(select(func.count()).select_from(Decision)) == 1
        assert db.scalar(select(func.count()).select_from(AuditEvent).where(AuditEvent.action == "receipt_confirmed")) == 1


def test_no_payment_and_transparent_self_approval(scenario):
    c, report = scenario["client"], scenario["publish"](scenario["admin"])
    base = f'/reports/{report["id"]}'
    result = c.post(base+"/decision", json={"amount_minor": 0}, headers=scenario["admin"]["headers"]).json()
    assert result["payment_status"] == "no_payment"
    assert result["decision"]["self_approved"] is True
    assert c.post(base+"/transfer", json={"sent_at": now()}, headers=scenario["admin"]["headers"]).status_code == 409


def test_photos_are_private_validated_and_retry_safe(scenario):
    c, draft = scenario["client"], scenario["draft"]()
    data = io.BytesIO()
    Image.new("RGB", (16, 16), "red").save(data, format="PNG")
    image = data.getvalue()
    path = f'/reports/{draft["id"]}/photos'
    first = c.post(path, files={"file": ("../../unsafe.png", image)}, headers=scenario["student"]["headers"])
    assert first.status_code == 200, first.text
    repeated = c.post(path, files={"file": ("file.png", image)}, headers=scenario["student"]["headers"])
    assert repeated.json()["id"] == first.json()["id"]
    photo_url = first.json()["url"]
    assert c.get(photo_url).status_code == 401
    assert c.get(photo_url, headers=scenario["peer"]["headers"]).status_code == 404
    assert c.post(path, files={"file": ("fake.jpg", b"not an image")}, headers=scenario["student"]["headers"]).status_code == 422
    c.post(f'/reports/{draft["id"]}/publish', headers=scenario["student"]["headers"])
    photo = c.get(photo_url, headers=scenario["peer"]["headers"])
    assert photo.status_code == 200
    assert photo.headers["content-type"] == "image/jpeg"
    outsider = scenario["login"]("outsider@gmail.com")
    with Session(scenario["engine"]) as db:
        db.get(User, outsider["user"]["id"]).group_id = 2
        db.commit()
    assert c.get(photo_url, headers=outsider["headers"]).status_code == 404


def test_review_and_decision_are_atomic_under_concurrency(scenario):
    c, report = scenario["client"], scenario["publish"]()
    base = f'/reports/{report["id"]}'
    with ThreadPoolExecutor(max_workers=2) as pool:
        rating = pool.submit(c.put, base+"/review", json={"amount_minor": 25000}, headers=scenario["peer"]["headers"])
        approval = pool.submit(c.post, base+"/decision", json={"amount_minor": 40000}, headers=scenario["admin"]["headers"])
        assert rating.result().status_code in {200, 409}
        assert approval.result().status_code == 200
    with Session(scenario["engine"]) as db:
        snapshot = db.get(Decision, report["id"]).review_snapshot
    current = c.get(base, headers=scenario["admin"]["headers"]).json()
    assert len(snapshot) == len(current["reviews"])


def test_disable_member_and_logout_revoke_access(scenario):
    c = scenario["client"]
    target = scenario["student"]["user"]["id"]
    assert c.patch(f"/members/{target}", json={"status": "disabled"}, headers=scenario["admin"]["headers"]).status_code == 200
    assert c.get("/reports", headers=scenario["student"]["headers"]).status_code == 403
    assert c.post("/auth/logout", headers=scenario["peer"]["headers"]).status_code == 204
    assert c.get("/me", headers=scenario["peer"]["headers"]).status_code == 401
