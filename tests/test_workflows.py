import io
import json
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.main import create_app
from app.models import Attachment, AuditEvent, Decision, Report, Review

ADMIN = "catprogrammer.vlad@gmail.com"


def picture(size=(1200, 800), color=(20, 120, 220), kind="JPEG"):
    data = io.BytesIO()
    Image.new("RGB", size, color).save(data, kind)
    return data.getvalue()


def attach(client, report, author, name, content, content_type):
    return client.post(f'/reports/{report["id"]}/attachments',
                       files={"file": (name, content, content_type)}, headers=author["headers"])


# ---- access ------------------------------------------------------------------------------


def test_google_bootstrap_and_pending_access(system):
    client, login = system["client"], system["login"]
    admin = login(ADMIN, sub="stable-google-sub", name="Влад")
    assert admin["user"]["role"] == "admin" and admin["user"]["scale"] == "score"
    pending = login("new@gmail.com", activate=False, name="Макс Коваль")
    assert pending["user"]["status"] == "pending"
    # A person who waits can see their own card and nothing else.
    assert client.get("/me", headers=pending["headers"]).json()["short_name"] == "Макс"
    for path in ("/feed", "/rating", "/review-queue", "/decisions", "/members"):
        assert client.get(path, headers=pending["headers"]).status_code == 403
    assert client.get("/feed").status_code == 401
    assert client.post("/auth/demo", json={"persona": "admin"}).status_code == 404
    # Authorization never trusts a role sent by the client.
    nonce = client.post("/auth/challenge").json()["nonce"]
    assert client.post("/auth/google", json={
        "id_token": "{}", "nonce": nonce, "role": "admin"}).status_code == 422


def test_unverified_email_nonce_replay_and_foreign_subject(system):
    client = system["client"]
    nonce = client.post("/auth/challenge").json()["nonce"]
    claims = {"email": ADMIN, "sub": "owner", "nonce": nonce, "email_verified": False}
    body = {"id_token": json.dumps(claims), "nonce": nonce}
    assert client.post("/auth/google", json=body).status_code == 401
    claims["email_verified"] = True
    body["id_token"] = json.dumps(claims)
    assert client.post("/auth/google", json=body).status_code == 200
    assert client.post("/auth/google", json=body).status_code == 401
    nonce2 = client.post("/auth/challenge").json()["nonce"]
    claims.update(sub="different-sub", nonce=nonce2)
    assert client.post("/auth/google", json={
        "id_token": json.dumps(claims), "nonce": nonce2}).status_code == 409


def test_demo_and_production_are_separated(system):
    with pytest.raises(ValidationError):
        Settings(app_env="production", demo_mode=True, google_client_id="configured")
    with pytest.raises(ValidationError):
        Settings(app_env="production", google_client_id="")
    demo = Settings(database_url=system["settings"].database_url, app_env="test", demo_mode=True,
                    upload_dir=system["settings"].upload_dir)
    with TestClient(create_app(demo, system["engine"])) as client:
        assert client.get("/config").json()["demo_mode"] is True
        admin = client.post("/auth/demo", json={"persona": "admin"}).json()
        assert admin["user"]["email"] == "admin@demo.invalid" and admin["user"]["role"] == "admin"
        vanya = client.post("/auth/demo", json={"persona": "vanya"}).json()
        headers = {"Authorization": "Bearer " + vanya["access_token"]}
        feed = client.get("/feed", headers=headers).json()
        # The seeded group is lived-in: two reports wait for Ваня and he has a history.
        assert feed["today"]["my_report"] is None and len(feed["to_review"]) == 3
        assert len(feed["sections"]) > 5 and feed["streak"] == 3
        rating = client.get("/rating", headers=headers).json()
        assert [row["user"]["short_name"] for row in rating["rows"]][0] == "Ира"
        assert {row["user"]["initials"] for row in rating["rows"]} == {"Вл", "Ва", "И", "О"}
        waiting = client.post("/auth/demo", json={"persona": "max"}).json()
        assert waiting["user"]["status"] == "pending"
        board = client.get("/decisions", headers={
            "Authorization": "Bearer " + admin["access_token"]}).json()
        assert board["pending_count"] == 2 and board["month_total"] > 0


def test_members_approve_disable_and_logout(scenario):
    client, admin, vanya = scenario["client"], scenario["admin"], scenario["vanya"]
    newcomer = scenario["login"]("max@gmail.com", activate=False, name="Макс Коваль")
    board = client.get("/members", headers=admin["headers"]).json()
    assert [p["short_name"] for p in board["pending"]] == ["Макс"]
    names = [p["short_name"] for p in board["members"]]
    assert names[0] == "Влад" and sorted(names[1:]) == ["Ваня", "Ира"]  # the admin goes first
    assert board["members"][0]["scale"] == "score" and board["members"][1]["scale"] == "money"
    assert board["members"][1]["daily_max"] == 500
    assert client.get("/members", headers=vanya["headers"]).status_code == 403
    assert client.patch(f'/members/{newcomer["id"]}', json={"status": "active"},
                        headers=vanya["headers"]).status_code == 403
    assert client.patch(f'/members/{newcomer["id"]}', json={"status": "active"},
                        headers=admin["headers"]).json()["status"] == "active"
    assert client.get("/feed", headers=newcomer["headers"]).status_code == 200
    assert client.patch(f'/members/{admin["id"]}', json={"status": "disabled"},
                        headers=admin["headers"]).status_code == 409
    assert client.patch(f'/members/{vanya["id"]}', json={"status": "disabled"},
                        headers=admin["headers"]).status_code == 200
    assert client.get("/feed", headers=vanya["headers"]).status_code == 403
    assert client.get("/me", headers=vanya["headers"]).status_code == 403
    # A switched-off member disappears from the rating but stays in the admin list.
    rating = client.get("/rating", headers=admin["headers"]).json()
    assert {row["user"]["short_name"] for row in rating["rows"]} == {"Влад", "Ира", "Макс"}
    statuses = {p["short_name"]: p["status"] for p in
                client.get("/members", headers=admin["headers"]).json()["members"]}
    assert statuses["Ваня"] == "disabled"
    assert client.post("/auth/logout", headers=admin["headers"]).status_code == 204
    assert client.get("/feed", headers=admin["headers"]).status_code == 401


def test_reminder_settings(scenario):
    client, vanya = scenario["client"], scenario["vanya"]
    saved = client.put("/me/reminder", json={"reminder_time": "21:30", "weekdays": [5, 0, 2],
                                             "timezone": "Europe/Kyiv"}, headers=vanya["headers"])
    assert saved.status_code == 200
    assert saved.json()["reminder_time"] == "21:30" and saved.json()["weekdays"] == [0, 2, 5]
    for bad in ({"reminder_time": "25:00", "weekdays": []},
                {"reminder_time": "20:00", "weekdays": [7]},
                {"reminder_time": "20:00", "weekdays": [1, 1]},
                {"reminder_time": "20:00", "weekdays": [1], "timezone": "Mars/Base"}):
        assert client.put("/me/reminder", json=bad, headers=vanya["headers"]).status_code == 422


# ---- reports -----------------------------------------------------------------------------


def test_one_report_a_day_with_safe_retries(scenario):
    client, vanya, ira = scenario["client"], scenario["vanya"], scenario["ira"]
    operation = str(uuid4())
    first = scenario["draft"](operation_id=operation, content="Черновик")
    again = scenario["draft"](operation_id=operation, content="SQL, JOIN\nПрошёл 3 урока.")
    assert first["id"] == again["id"] and again["status"] == "draft"
    assert again["title"] == "SQL, JOIN" and again["minutes"] == 120
    # A draft is invisible to everyone else.
    assert client.get(f'/reports/{first["id"]}', headers=ira["headers"]).status_code == 404
    assert client.post(f'/reports/{first["id"]}/publish', headers=ira["headers"]).status_code == 404
    assert client.get("/feed", headers=ira["headers"]).json()["sections"] == []
    done = client.post(f'/reports/{first["id"]}/publish', headers=vanya["headers"]).json()
    repeat = client.post(f'/reports/{first["id"]}/publish', headers=vanya["headers"]).json()
    assert done["status"] == repeat["status"] == "published" and done["scale"] == "money"
    assert done["date"] == "2026-12-07" and done["reviews_expected"] == 2
    # The same request repeated after publishing returns the report instead of an error.
    assert scenario["draft"](operation_id=operation)["status"] == "published"
    conflict = client.post("/reports", json={"operation_id": str(uuid4()), "text": "Ещё один"},
                           headers=vanya["headers"])
    assert conflict.status_code == 409 and "уже отправлен" in conflict.json()["detail"]
    scenario["next_day"]()
    assert scenario["publish"](content="SQL, индексы")["date"] == "2026-12-08"
    with Session(scenario["engine"]) as db:
        assert db.scalar(select(func.count()).select_from(Report)) == 2
        assert db.scalar(select(func.count()).select_from(AuditEvent).where(
            AuditEvent.action == "report_published")) == 2
    for bad in ({"operation_id": str(uuid4()), "text": "  "},
                {"operation_id": "nope", "text": "x"},
                {"operation_id": str(uuid4()), "text": "x", "minutes": 0},
                {"operation_id": str(uuid4()), "text": "x", "task_id": str(uuid4())}):
        assert client.post("/reports", json=bad, headers=vanya["headers"]).status_code == 422


def test_abandoned_draft_starts_clean_and_follows_the_day(scenario):
    client, vanya = scenario["client"], scenario["vanya"]
    old = scenario["draft"](content="Вчерашний черновик")
    assert attach(client, old, vanya, "old.txt", b"old", "text/plain").status_code == 200
    scenario["next_day"]()
    fresh = scenario["draft"](content="Новый день")
    # One draft per person: yesterday's text and files do not leak into today's report.
    assert fresh["id"] == old["id"] and fresh["attachments"] == [] and fresh["date"] == "2026-12-08"
    assert list(scenario["settings"].upload_dir.iterdir()) == []
    published = client.post(f'/reports/{fresh["id"]}/publish', headers=vanya["headers"]).json()
    assert published["date"] == "2026-12-08" and published["text"] == "Новый день"


def test_attachments_pictures_files_and_privacy(scenario):
    client, vanya, ira = scenario["client"], scenario["vanya"], scenario["ira"]
    report = scenario["draft"]()
    photo = attach(client, report, vanya, "IMG_1.PNG", picture((3000, 1500), kind="PNG"), "image/png")
    assert photo.status_code == 200, photo.text
    photo = photo.json()
    assert photo["kind"] == "image" and photo["name"] == "IMG_1.jpg" and photo["thumb_url"]
    pdf = attach(client, report, vanya, "../../konspekt-sql.pdf", b"%PDF-1.7 demo", "application/pdf")
    assert pdf.json()["kind"] == "file" and pdf.json()["name"] == "konspekt-sql.pdf"
    assert pdf.json()["content_type"] == "application/pdf" and pdf.json()["thumb_url"] is None
    odd = attach(client, report, vanya, "notes.weird", b"\x00\x01binary", "text/html; charset=x")
    assert odd.json()["content_type"] == "text/html"  # served as a download, never rendered
    # A network retry of the same file does not create a duplicate.
    assert attach(client, report, vanya, "copy.pdf", b"%PDF-1.7 demo", "application/pdf").json()["id"] \
        == pdf.json()["id"]
    assert attach(client, report, vanya, "empty.txt", b"", "text/plain").status_code == 422
    assert attach(client, report, ira, "x.txt", b"x", "text/plain").status_code == 404
    # Draft files are private to the author.
    assert client.get(photo["url"], headers=ira["headers"]).status_code == 404
    assert client.get(photo["url"]).status_code == 401
    removed = client.delete(f'/attachments/{odd.json()["id"]}', headers=vanya["headers"])
    assert removed.status_code == 204
    assert client.delete(f'/attachments/{odd.json()["id"]}', headers=vanya["headers"]).status_code == 204
    published = client.post(f'/reports/{report["id"]}/publish', headers=vanya["headers"]).json()
    assert [a["name"] for a in published["attachments"]] == ["IMG_1.jpg", "konspekt-sql.pdf"]
    full = client.get(photo["url"], headers=ira["headers"])
    assert full.status_code == 200 and full.headers["content-type"] == "image/jpeg"
    assert max(Image.open(io.BytesIO(full.content)).size) == 2560
    thumb = client.get(photo["thumb_url"], headers=ira["headers"])
    assert max(Image.open(io.BytesIO(thumb.content)).size) == 480
    download = client.get(pdf.json()["url"], headers=ira["headers"])
    assert download.content == b"%PDF-1.7 demo"
    assert download.headers["content-disposition"].startswith("attachment")
    assert download.headers["x-content-type-options"] == "nosniff"
    # Nothing can be added or removed after the report went to the group.
    assert attach(client, published, vanya, "late.txt", b"late", "text/plain").status_code == 409
    assert client.delete(f'/attachments/{photo["id"]}', headers=vanya["headers"]).status_code == 409
    waiting = scenario["login"]("max@gmail.com", activate=False)
    assert client.get(photo["url"], headers=waiting["headers"]).status_code == 403


def test_attachment_limits(scenario, monkeypatch):
    client, vanya = scenario["client"], scenario["vanya"]
    monkeypatch.setattr(scenario["settings"], "max_attachments", 2)
    report = scenario["draft"]()
    assert attach(client, report, vanya, "a.txt", b"a", "text/plain").status_code == 200
    assert attach(client, report, vanya, "b.txt", b"b", "text/plain").status_code == 200
    assert attach(client, report, vanya, "c.txt", b"c", "text/plain").status_code == 409
    big = b"x" * (21 * 1024 * 1024 + 2048)
    assert attach(client, report, vanya, "big.bin", big, "application/octet-stream").status_code == 413
    with Session(scenario["engine"]) as db:
        assert db.scalar(select(func.count()).select_from(Attachment)) == 2


# ---- ratings and decisions ---------------------------------------------------------------


def test_friends_are_rated_in_money_and_admin_decides(scenario):
    client, admin, vanya, ira = (scenario[k] for k in ("client", "admin", "vanya", "ira"))
    report = scenario["publish"]()
    queue = client.get("/review-queue", headers=ira["headers"]).json()
    assert [r["id"] for r in queue] == [report["id"]] and queue[0]["text"].startswith("SQL")
    assert queue[0]["can_review"] and queue[0]["reviews_hidden"]
    assert client.get("/review-queue", headers=vanya["headers"]).json() == []
    scenario["rate"](report, admin, 400)
    # Until Ира rates, other people's numbers are hidden from her.
    hidden = client.get(f'/reports/{report["id"]}', headers=ira["headers"]).json()
    assert hidden["reviews"] == [] and hidden["avg_amount"] is None and hidden["reviews_count"] == 1
    rated = scenario["rate"](report, ira, 350, "красавчик")
    assert rated["my_review"] == {"value": 350, "comment": "красавчик"}
    assert rated["avg_amount"] == 375 and not rated["reviews_hidden"]
    assert [(r["reviewer"]["short_name"], r["value"]) for r in rated["reviews"]] == [
        ("Влад", 400), ("Ира", 350)]
    assert scenario["rate"](report, ira, 500)["avg_amount"] == 450  # a rating can be changed
    assert client.get("/review-queue", headers=ira["headers"]).json() == []
    scenario["rate"](report, vanya, 500, expect=403)  # not your own report
    for bad in (-100, 550, 425, 12.5, "400", True):
        scenario["rate"](report, ira, bad, expect=422)
    author_view = client.get(f'/reports/{report["id"]}', headers=vanya["headers"]).json()
    assert author_view["state"] == "reviewing" and len(author_view["reviews"]) == 2
    # Only the admin decides, in the same 0..500 range.
    assert client.post(f'/reports/{report["id"]}/decision', json={"amount": 400},
                       headers=ira["headers"]).status_code == 403
    scenario["decide"](report, 525, expect=422)
    decided = scenario["decide"](report, 400, "Хороший день")
    assert decided["state"] == "decided" and decided["final_amount"] == 400
    assert decided["decision"]["comment"] == "Хороший день"
    assert decided["decision"]["decided_by"]["short_name"] == "Влад"
    assert scenario["decide"](report, 400)["final_amount"] == 400  # a repeated tap is harmless
    assert "уже принято" in scenario["decide"](report, 300, expect=409)["detail"]
    scenario["rate"](report, ira, 100, expect=409)  # ratings close with the decision
    with Session(scenario["engine"]) as db:
        snapshot = db.get(Decision, report["id"]).review_snapshot
        assert sorted(item["value"] for item in snapshot) == [400, 500]


def test_a_rating_opens_a_talk_between_reviewer_and_author(scenario):
    client, vanya, ira, admin = (scenario[key] for key in ("client", "vanya", "ira", "admin"))
    report = scenario["publish"]()
    base = f'/reports/{report["id"]}/reviews/{ira["id"]}'

    def talk(person, expect=200):
        response = client.get(base + "/thread", headers=person["headers"])
        assert response.status_code == expect, response.text
        return response.json()

    def say(person, words, operation_id=None, expect=200):
        response = client.post(base + "/messages", headers=person["headers"], json={
            "operation_id": operation_id or str(uuid4()), "text": words})
        assert response.status_code == expect, response.text
        return response.json()

    # No rating, no talk.
    assert client.get(base + "/thread", headers=vanya["headers"]).status_code == 404
    # The comment is the first line, and it is news for the report's author.
    scenario["rate"](report, ira, 300, "мало практики")
    thread = talk(vanya)
    assert [(m["kind"], m["text"], m["is_mine"]) for m in thread["messages"]] == [
        ("text", "мало практики", False)]
    assert thread["is_author"] and thread["can_write"] and not thread["can_change"]
    assert thread["value"] == 300 and thread["scale"] == "money"
    waiting = client.get("/threads", headers=vanya["headers"]).json()
    assert [(row["with"]["short_name"], row["unread"], row["is_mine"]) for row in waiting] == [
        ("Ира", 1, True)]
    feed = client.get("/feed", headers=vanya["headers"]).json()
    assert feed["threads"][0]["last"]["text"] == "мало практики"
    assert client.get("/threads", headers=ira["headers"]).json() == []
    mine = client.get(f'/reports/{report["id"]}', headers=vanya["headers"]).json()["reviews"][0]
    assert mine["can_discuss"] and mine["thread"]["count"] == 1 and mine["thread"]["unread"] == 1

    # Opening the talk marks it read.
    assert client.post(base + "/read", headers=vanya["headers"]).status_code == 204
    assert client.get("/threads", headers=vanya["headers"]).json() == []

    # The author objects; a retry of the same request writes one line, not two.
    operation = str(uuid4())
    say(vanya, "Там три урока и двенадцать задач.", operation)
    thread = say(vanya, "Там три урока и двенадцать задач.", operation)
    assert len(thread["messages"]) == 2 and thread["messages"][1]["is_mine"]
    assert client.get("/threads", headers=ira["headers"]).json()[0]["unread"] == 1
    assert client.get("/threads", headers=vanya["headers"]).json() == []

    # The reviewer changes the number: a "change" line, and the comment stays what it was.
    assert talk(ira)["can_change"]
    after = scenario["rate"](report, ira, 400)
    assert after["my_review"] == {"value": 400, "comment": "мало практики"}
    thread = talk(vanya)
    change = thread["messages"][2]
    assert (change["kind"], change["old_value"], change["new_value"]) == ("change", 300, 400)
    assert thread["value"] == 400
    assert client.get("/threads", headers=vanya["headers"]).json()[0]["unread"] == 1
    # Saving the same number with the same words adds nothing.
    scenario["rate"](report, ira, 400, "мало практики")
    assert len(talk(ira)["messages"]) == 3

    # Everyone else reads along but cannot write, and has nothing "new".
    assert not talk(admin)["can_write"]
    say(admin, "Я тоже скажу", expect=403)
    seen = client.get(f'/reports/{report["id"]}', headers=admin["headers"]).json()["reviews"][0]
    assert not seen["can_discuss"] and seen["thread"]["unread"] == 0
    assert seen["thread"]["count"] == 3

    # After the decision the talk goes on, but the number is closed.
    scenario["decide"](report, 400)
    assert not talk(ira)["can_change"]
    say(ira, "Ок, договорились.")
    scenario["rate"](report, ira, 500, expect=409)
    assert say(ira, "", expect=422)


def test_a_rating_without_words_can_be_questioned_by_the_author(scenario):
    client, vanya, ira = scenario["client"], scenario["vanya"], scenario["ira"]
    report = scenario["publish"]()
    scenario["rate"](report, ira, 200)
    base = f'/reports/{report["id"]}/reviews/{ira["id"]}'
    assert client.get(base + "/thread", headers=vanya["headers"]).json()["messages"] == []
    assert client.get("/threads", headers=vanya["headers"]).json() == []
    response = client.post(base + "/messages", headers=vanya["headers"], json={
        "operation_id": str(uuid4()), "text": "Почему так мало?"})
    assert response.status_code == 200, response.text
    waiting = client.get("/threads", headers=ira["headers"]).json()
    assert waiting[0]["last"]["text"] == "Почему так мало?" and not waiting[0]["is_mine"]
    # Until you rate, other people's numbers and talks stay hidden.
    newcomer = scenario["login"]("oleg@gmail.com", name="Олег Бондар")
    fresh = scenario["publish"](ira, content="Слова, 60 карточек")
    scenario["rate"](fresh, vanya, 300, "ок")
    hidden = client.get(f'/reports/{fresh["id"]}/reviews/{vanya["id"]}/thread',
                        headers=newcomer["headers"])
    assert hidden.status_code == 403


def test_admin_is_rated_in_points_without_money(scenario):
    client, admin, vanya, ira = (scenario[k] for k in ("client", "admin", "vanya", "ira"))
    report = scenario["publish"](admin, content="Kubernetes\nАвтоскейлинг нод.")
    assert report["scale"] == "score" and report["state"] == "reviewing"
    scenario["rate"](report, vanya, 11, expect=422)
    scenario["rate"](report, vanya, 8)
    partial = client.get(f'/reports/{report["id"]}', headers=admin["headers"]).json()
    assert partial["state"] == "reviewing" and partial["avg_score"] == 8.0
    done = scenario["rate"](report, ira, 9, "сильно")
    assert done["state"] == "scored" and done["avg_score"] == 8.5 and done["final_amount"] is None
    assert "баллы" in scenario["decide"](report, 400, expect=409)["detail"]


def test_review_and_decision_are_atomic_under_concurrency(scenario):
    client, ira, admin = scenario["client"], scenario["ira"], scenario["admin"]
    report = scenario["publish"]()

    def rate(value):
        return client.put(f'/reports/{report["id"]}/review', json={"value": value},
                          headers=ira["headers"]).status_code

    def decide(amount):
        return client.post(f'/reports/{report["id"]}/decision', json={"amount": amount},
                           headers=admin["headers"]).status_code

    with ThreadPoolExecutor(max_workers=6) as pool:
        ratings = list(pool.map(rate, [100, 200, 300]))
        decisions = list(pool.map(decide, [300, 400, 300]))
    assert ratings == [200, 200, 200]
    assert sorted(decisions)[0] == 200 and set(decisions) <= {200, 409}
    with Session(scenario["engine"]) as db:
        assert db.scalar(select(func.count()).select_from(Review)) == 1
        assert db.scalar(select(func.count()).select_from(Decision)) == 1


def test_newcomer_does_not_rate_reports_sent_before_joining(scenario):
    client = scenario["client"]
    report = scenario["publish"]()
    late = scenario["login"]("oleg@gmail.com", name="Олег")
    assert client.get("/review-queue", headers=late["headers"]).json() == []
    seen = client.get(f'/reports/{report["id"]}', headers=late["headers"]).json()
    assert not seen["can_review"] and seen["reviews_expected"] == 2
    scenario["rate"](report, late, 300, expect=403)


# ---- feed, rating, profile ---------------------------------------------------------------


def test_feed_shows_today_queue_and_history(scenario):
    client, admin, vanya, ira = (scenario[k] for k in ("client", "admin", "vanya", "ira"))
    first = scenario["publish"](ira, content="English B2, unit 6")
    scenario["rate"](first, vanya, 500)
    scenario["decide"](first, 500)
    scenario["next_day"]()
    second = scenario["publish"](ira, content="English B2, unit 7")
    own = scenario["publish"](admin, content="Kubernetes")
    feed = client.get("/feed", headers=vanya["headers"]).json()
    assert feed["today"] == {"date": "2026-12-08", "label": "Сегодня, 8 декабря",
                             "deadline": "23:59", "study_day": True, "my_report": None}
    assert {card["id"] for card in feed["to_review"]} == {second["id"], own["id"]}
    assert [section["title"] for section in feed["sections"]] == ["Сегодня", "Вчера"]
    today, yesterday = feed["sections"]
    assert {card["author"]["short_name"] for card in today["reports"]} == {"Ира", "Влад"}
    assert yesterday["reports"][0]["state"] == "decided"
    assert yesterday["reports"][0]["final_amount"] == 500
    assert yesterday["reports"][0]["when"].startswith("вчера, ")
    mine = scenario["publish"](vanya)
    feed = client.get("/feed", headers=vanya["headers"]).json()
    assert feed["today"]["my_report"]["id"] == mine["id"] and feed["streak"] == 1
    assert feed["today"]["my_report"]["is_mine"]
    ira_feed = client.get("/feed", headers=ira["headers"]).json()
    assert ira_feed["streak"] == 2 and len(ira_feed["to_review"]) == 2


def test_streak_skips_days_off_and_breaks_on_a_missed_study_day(scenario):
    client, vanya = scenario["client"], scenario["vanya"]

    def streak():
        return client.get("/feed", headers=vanya["headers"]).json()["streak"]

    scenario["publish"]()              # Monday
    scenario["next_day"](3)            # Thursday: Tuesday and Wednesday were missed
    assert streak() == 0
    scenario["publish"]()              # Thursday
    scenario["next_day"]()
    scenario["publish"]()              # Friday
    scenario["next_day"](2)            # Sunday: the weekend does not break the streak
    assert streak() == 2
    scenario["publish"]()              # a report on a day off still counts
    scenario["next_day"]()             # Monday, nothing sent yet
    assert streak() == 3
    scenario["next_day"]()             # Tuesday: Monday was missed
    assert streak() == 0


def test_rating_is_a_share_of_the_maximum(scenario):
    client, admin, vanya, ira = (scenario[k] for k in ("client", "admin", "vanya", "ira"))
    # Monday: Ваня 400 of 500, Ира 500, Влад 8 of 10.
    monday_v, monday_i = scenario["publish"](vanya), scenario["publish"](ira)
    monday_a = scenario["publish"](admin, content="Kubernetes")
    scenario["rate"](monday_v, ira, 400)
    scenario["decide"](monday_v, 400)
    scenario["decide"](monday_i, 500)
    scenario["rate"](monday_a, vanya, 7)
    scenario["rate"](monday_a, ira, 9)
    scenario["next_day"]()
    # Tuesday: Ваня 200, Ира skips the day; Влад's report has no ratings yet.
    tuesday_v = scenario["publish"](vanya)
    scenario["publish"](admin, content="Karpenter")
    scenario["decide"](tuesday_v, 200)
    scenario["next_day"]()
    # Wednesday: Ваня's report waits for a decision, so it does not move his percentage yet.
    scenario["publish"](vanya)
    rating = client.get("/rating?period=week", headers=vanya["headers"]).json()
    rows = {row["user"]["short_name"]: row for row in rating["rows"]}
    assert rows["Ваня"]["percent"] == 60 and rows["Ваня"]["total"] == 600      # (400+200)/1000
    assert rows["Ваня"]["days"] == 3 and rows["Ваня"]["is_me"]
    assert rows["Ира"]["percent"] == 50 and rows["Ира"]["total"] == 500        # missed Tuesday
    assert rows["Влад"]["percent"] == 80 and rows["Влад"]["avg_score"] == 8.0   # 8/10, 1 rated
    assert rows["Влад"]["total"] is None and rows["Влад"]["scale"] == "score"
    assert [row["user"]["short_name"] for row in rating["rows"]] == ["Влад", "Ваня", "Ира"]
    assert [row["place"] for row in rating["rows"]] == [1, 2, 3]
    hero = rating["hero"]
    assert rating["title"] == "Неделя" and hero["label"] == "Ты за неделю"
    assert (hero["place"], hero["members"], hero["total"], hero["average"]) == (2, 3, 600, 300)
    assert (hero["days"], hero["days_possible"]) == (3, 3)
    assert [cell["level"] for cell in hero["strip"]] == [3, 2, 2, 0, 0, 0, 0]
    assert hero["strip_caption"] == "7–13 декабря, ярче — выше оценка"
    month = client.get("/rating", headers=ira["headers"]).json()
    assert month["title"] == "Декабрь" and month["hero"]["label"] == "Ты в декабре"
    assert month["hero"]["place"] == 3 and len(month["hero"]["strip"]) == 9
    assert month["hero"]["days"] == 1 and month["hero"]["days_possible"] == 3
    everything = client.get("/rating?period=all", headers=admin["headers"]).json()
    assert everything["hero"]["strip"] == [] and everything["hero"]["avg_score"] == 8.0
    # Nobody is fined for the days before their first report.
    scenario["next_day"](5)
    late = scenario["login"]("oleg@gmail.com", name="Олег")
    fresh = client.get("/rating?period=all", headers=late["headers"]).json()["hero"]
    assert (fresh["percent"], fresh["days"], fresh["days_possible"]) == (0, 0, 0)
    started = scenario["publish"](late)
    scenario["decide"](started, 500)
    fresh = client.get("/rating?period=all", headers=late["headers"]).json()
    assert fresh["hero"]["percent"] == 100 and fresh["hero"]["place"] == 1
    # Ваня: 400 and 200, then two missed study days; Wednesday still waits for a decision.
    assert {row["user"]["short_name"]: row["percent"] for row in fresh["rows"]}["Ваня"] == 30
    assert client.get("/rating?period=year", headers=admin["headers"]).status_code == 422


def test_member_page(scenario):
    client, vanya, ira = scenario["client"], scenario["vanya"], scenario["ira"]
    for amount in (300, 500):
        report = scenario["publish"](ira, content=f"English, день на {amount}")
        scenario["decide"](report, amount)
        scenario["next_day"]()
    waiting = scenario["publish"](ira, content="Слова, 60 карточек")
    page = client.get(f'/users/{ira["id"]}/profile', headers=vanya["headers"]).json()
    assert page["user"]["short_name"] == "Ира" and page["hero"]["label"] == "Декабрь"
    assert page["streak"] == 3 and page["best"] == {"scale": "money", "value": 500}
    assert page["reports_total"] == 3 and page["hero"]["total"] == 800
    assert [card["id"] for card in page["reports"]][0] == waiting["id"]
    assert [card["final_amount"] for card in page["reports"]] == [None, 500, 300]
    assert page["reports"][0]["can_review"]
    assert client.get(f'/users/{uuid4()}/profile', headers=vanya["headers"]).status_code == 404
    empty = client.get(f'/users/{vanya["id"]}/profile', headers=ira["headers"]).json()
    assert empty["best"] is None and empty["reports"] == [] and empty["streak"] == 0


def test_admin_decisions_board(scenario):
    client, admin, vanya, ira = (scenario[k] for k in ("client", "admin", "vanya", "ira"))
    paid = scenario["publish"](vanya)
    scenario["decide"](paid, 400)
    scenario["publish"](admin, content="Kubernetes")  # points only, never on the board
    scenario["next_day"]()
    first, second = scenario["publish"](vanya), scenario["publish"](ira)
    scenario["rate"](first, ira, 300)
    scenario["rate"](first, admin, 200)
    board = client.get("/decisions", headers=admin["headers"]).json()
    assert board["month_title"] == "декабрь" and board["month_total"] == 400
    assert (board["people_count"], board["pending_count"], board["decided_count"]) == (2, 2, 1)
    pending = {card["id"]: card for card in board["pending"]}
    assert set(pending) == {first["id"], second["id"]}
    assert pending[first["id"]]["avg_amount"] == 250 and pending[first["id"]]["reviews_count"] == 2
    assert [(row["user"]["short_name"], row["total"]) for row in board["by_person"]] == [
        ("Ваня", 400), ("Ира", 0)]
    scenario["decide"](second, 500)
    board = client.get("/decisions", headers=admin["headers"]).json()
    assert board["month_total"] == 900 and board["pending_count"] == 1
    assert client.get("/decisions", headers=vanya["headers"]).status_code == 403
