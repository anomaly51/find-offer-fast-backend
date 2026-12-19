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
    # Nothing can be added or removed once the result is final.
    scenario["decide"](published, 400)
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
    scenario["rate"](report, ira, 100, expect=409)  # ratings close with the decision
    with Session(scenario["engine"]) as db:
        snapshot = db.get(Decision, report["id"]).review_snapshot
        assert sorted(item["value"] for item in snapshot) == [400, 500]


def test_the_admin_can_change_a_decision(scenario):
    client, vanya, ira = (scenario[key] for key in ("client", "vanya", "ira"))
    report = scenario["publish"]()
    scenario["rate"](report, ira, 300)
    scenario["decide"](report, 400, "Хороший день")
    changed = scenario["decide"](report, 300)
    # The new sum is the result; what was said with the first decision stays.
    assert changed["final_amount"] == 300 and changed["state"] == "decided"
    assert changed["decision"]["amount"] == 300 and changed["decision"]["comment"] == "Хороший день"
    lines = [(m["kind"], m["old_value"], m["new_value"]) for m in changed["chat"]["messages"]]
    assert lines == [("decision", None, 400), ("decision", 400, 300)]
    assert scenario["decide"](report, 200, "Передумал")["decision"]["comment"] == "Передумал"
    # The author sees the latest sum, in the report and in the month's total.
    seen = client.get(f'/reports/{report["id"]}', headers=vanya["headers"]).json()
    assert seen["final_amount"] == 200 and len(seen["chat"]["messages"]) == 3
    assert client.get("/rating?period=month", headers=vanya["headers"]).json()["hero"]["total"] == 200
    scenario["decide"](report, 525, expect=422)
    scenario["rate"](report, ira, 500, expect=409)  # ratings stay closed
    with Session(scenario["engine"]) as db:
        actions = list(db.scalars(select(AuditEvent.action).where(
            AuditEvent.object_id == report["id"], AuditEvent.action.like("decision%"))))
        assert sorted(actions) == ["decision_changed", "decision_changed", "decision_made"]


def test_a_sent_report_can_be_fixed_until_its_result_is_final(scenario):
    client, admin, vanya, ira = (scenario[k] for k in ("client", "admin", "vanya", "ira"))
    report = scenario["publish"]()
    base = f'/reports/{report["id"]}'
    assert report["can_edit"] and report["edited_at"] is None

    def edit(person, words, minutes=180, expect=200):
        response = client.patch(base, json={"text": words, "minutes": minutes},
                                headers=person["headers"])
        assert response.status_code == expect, response.text
        return response.json()

    edit(ira, "чужой отчёт", expect=403)
    edit(vanya, "", expect=422)
    # Saving the same words is not an edit.
    assert edit(vanya, "SQL, JOIN\nПрошёл 3 урока.", 120)["edited_at"] is None
    scenario["rate"](report, ira, 300)
    fixed = edit(vanya, "SQL, JOIN\nПрошёл 4 урока.")
    assert fixed["text"].endswith("4 урока.") and fixed["minutes"] == 180 and fixed["edited_at"]
    assert fixed["title"] == "SQL, JOIN" and fixed["preview"] == "Прошёл 4 урока."
    # A forgotten file can be added, and a wrong one taken off.
    added = attach(client, report, vanya, "notes.txt", b"notes", "text/plain")
    assert added.status_code == 200, added.text
    assert attach(client, report, ira, "x.txt", b"x", "text/plain").status_code == 403
    seen = client.get(base, headers=ira["headers"]).json()
    assert seen["text"].endswith("4 урока.") and seen["edited_at"] and not seen["can_edit"]
    assert [item["name"] for item in seen["attachments"]] == ["notes.txt"]
    assert seen["my_review"]["value"] == 300  # ratings given before the edit stay
    assert client.delete(f'/attachments/{added.json()["id"]}',
                         headers=vanya["headers"]).status_code == 204
    assert client.get(base, headers=ira["headers"]).json()["attachments"] == []
    # The decision closes the report for good.
    scenario["decide"](report, 400)
    assert not client.get(base, headers=vanya["headers"]).json()["can_edit"]
    assert "нельзя менять" in edit(vanya, "поздно", expect=409)["detail"]
    assert attach(client, report, vanya, "late.txt", b"late", "text/plain").status_code == 409
    # The admin's own report is rated in points: it closes once everyone has rated it.
    own = scenario["publish"](admin, content="Kubernetes")
    scenario["rate"](own, vanya, 8)
    assert client.patch(f'/reports/{own["id"]}', json={"text": "Kubernetes, HPA"},
                        headers=admin["headers"]).status_code == 200
    scenario["rate"](own, ira, 9)
    assert client.patch(f'/reports/{own["id"]}', json={"text": "поздно"},
                        headers=admin["headers"]).status_code == 409
    with Session(scenario["engine"]) as db:
        edits = db.scalar(select(func.count()).select_from(AuditEvent).where(
            AuditEvent.action == "report_edited"))
        assert edits == 4  # two saves of the text, a file added, a file removed


def test_older_reports_come_page_by_page(scenario):
    client, vanya, ira = (scenario[k] for k in ("client", "vanya", "ira"))
    # Forty days of reports: Ваня every day, Ира every third day.
    for day in range(40):
        scenario["publish"](vanya, content=f"День {day}")
        if day % 3 == 0:
            scenario["publish"](ira, content=f"Ира {day}")
        scenario["next_day"]()
    feed = client.get("/feed", headers=vanya["headers"]).json()
    shown = [card for section in feed["sections"] for card in section["reports"]]
    assert feed["since"] == "2027-01-03" and min(card["date"] for card in shown) >= feed["since"]

    def page(person, scope, before=None):
        query = f"/reports?scope={scope}" + (f"&before={before}" if before else "")
        response = client.get(query, headers=person["headers"])
        assert response.status_code == 200, response.text
        return response.json()

    first = page(vanya, "mine")
    titles = [card["title"] for card in first["reports"]]
    # The feed ends on 3 January; the page before it holds the fourteen days up to 2 January.
    assert titles[0] == "День 26" and titles[-1] == "День 13" and len(titles) == 14
    assert all(card["is_mine"] for card in first["reports"]) and first["next"] == "2026-12-20"
    second = page(vanya, "mine", first["next"])
    assert [card["title"] for card in second["reports"]][0] == "День 12"
    assert len(second["reports"]) == 13 and second["next"] is None
    assert page(vanya, "mine", "2026-12-07") == {"reports": [], "next": None}
    # Other people's reports are a list of their own: the two weeks that end on the newest one.
    others = page(vanya, "group")
    assert [card["title"] for card in others["reports"]] == [
        "Ира 24", "Ира 21", "Ира 18", "Ира 15", "Ира 12"]
    assert not any(card["is_mine"] for card in others["reports"])
    rest = page(vanya, "group", others["next"])
    assert [card["title"] for card in rest["reports"]] == [
        "Ира 9", "Ира 6", "Ира 3", "Ира 0"] and rest["next"] is None
    # A date inside the feed's two weeks never repeats what the feed already shows.
    assert page(vanya, "mine", "2027-01-10")["reports"][0]["title"] == "День 26"
    assert client.get("/reports?scope=all", headers=vanya["headers"]).status_code == 422
    assert client.get("/reports?before=вчера", headers=vanya["headers"]).status_code == 422


def test_the_whole_group_talks_under_a_report(scenario):
    client, vanya, ira, admin = (scenario[key] for key in ("client", "vanya", "ira", "admin"))
    report = scenario["publish"]()
    base = f'/reports/{report["id"]}'

    def chat(person):
        response = client.get(base, headers=person["headers"])
        assert response.status_code == 200, response.text
        return response.json()["chat"]

    def say(person, words, operation_id=None, expect=200):
        response = client.post(base + "/messages", headers=person["headers"], json={
            "operation_id": operation_id or str(uuid4()), "text": words})
        assert response.status_code == expect, response.text
        return response.json()

    def waiting(person):
        return client.get("/chats", headers=person["headers"]).json()

    assert chat(vanya)["messages"] == [] and chat(vanya)["can_write"]
    # What is said with a rating is the first line, and it is news for everyone else.
    scenario["rate"](report, ira, 300, "мало практики")
    lines = chat(vanya)["messages"]
    assert [(m["kind"], m["text"], m["new_value"], m["is_mine"]) for m in lines] == [
        ("rating", "мало практики", 300, False)]
    assert [(row["author"]["short_name"], row["unread"], row["is_mine"])
            for row in waiting(vanya)] == [("Ваня", 1, True)]
    assert [(row["unread"], row["is_mine"]) for row in waiting(admin)] == [(1, False)]
    assert waiting(ira) == []
    feed = client.get("/feed", headers=vanya["headers"]).json()
    assert feed["chats"][0]["last"]["text"] == "мало практики"
    card = feed["sections"][0]["reports"][0]["chat"]
    assert (card["count"], card["unread"]) == (1, 1) and "messages" not in card

    # Opening the report marks its chat read.
    assert client.post(base + "/read", headers=vanya["headers"]).status_code == 204
    assert waiting(vanya) == []

    # Anyone in the group answers; a retry of the same request writes one line, not two.
    operation = str(uuid4())
    say(vanya, "Там три урока и двенадцать задач.", operation)
    after = say(vanya, "Там три урока и двенадцать задач.", operation)["chat"]
    assert len(after["messages"]) == 2 and after["messages"][1]["is_mine"]
    say(admin, "Согласен с Ваней.")
    assert waiting(ira)[0]["unread"] == 2 and waiting(vanya)[0]["unread"] == 1

    # A changed rating is a line of its own, and the comment stays what it was.
    after = scenario["rate"](report, ira, 400)
    assert after["my_review"] == {"value": 400, "comment": "мало практики"}
    change = chat(vanya)["messages"][3]
    assert (change["kind"], change["old_value"], change["new_value"]) == ("change", 300, 400)
    # Saving the same number with the same words adds nothing; an event is not a message.
    scenario["rate"](report, ira, 400, "мало практики")
    assert len(chat(ira)["messages"]) == 4 and chat(ira)["count"] == 3

    # The final sum lands in the same chat, and the talk goes on after it.
    scenario["decide"](report, 400, "Хороший день.")
    final = chat(vanya)["messages"][4]
    assert (final["kind"], final["new_value"], final["text"]) == ("decision", 400, "Хороший день.")
    say(vanya, "Спасибо!")
    scenario["rate"](report, ira, 500, expect=409)
    say(ira, "", expect=422)
    assert len(chat(admin)["messages"]) == 6


def test_words_said_with_ratings_stay_hidden_until_you_rate(scenario):
    client, vanya, ira, admin = (scenario[key] for key in ("client", "vanya", "ira", "admin"))
    oleg = scenario["login"]("oleg@gmail.com", name="Олег Бондар")
    report = scenario["publish"](ira, content="Слова, 60 карточек")
    base = f'/reports/{report["id"]}'

    def chat(person):
        return client.get(base, headers=person["headers"]).json()["chat"]

    scenario["rate"](report, vanya, 300, "ок")
    sent = client.post(base + "/messages", headers=admin["headers"], json={
        "operation_id": str(uuid4()), "text": "Привет всем"})
    assert sent.status_code == 200, sent.text
    # Олег still has to rate: he reads the talk, but not what was said with a number.
    seen = chat(oleg)
    assert [m["kind"] for m in seen["messages"]] == ["text"]
    assert (seen["hidden"], seen["unread"]) == (1, 1)
    waiting = client.get("/chats", headers=oleg["headers"]).json()
    assert [(row["unread"], row["last"]["text"]) for row in waiting] == [(1, "Привет всем")]
    # The admin pays, so he sees everything from the start.
    assert [m["kind"] for m in chat(admin)["messages"]] == ["rating", "text"]
    scenario["rate"](report, oleg, 200)
    seen = chat(oleg)
    assert [m["kind"] for m in seen["messages"]] == ["rating", "text"]
    assert (seen["hidden"], seen["unread"]) == (0, 2)

    # A draft has no chat yet.
    draft = scenario["draft"](vanya)
    early = client.post(f'/reports/{draft["id"]}/messages', headers=vanya["headers"], json={
        "operation_id": str(uuid4()), "text": "рано"})
    assert early.status_code == 409
    assert not client.get(f'/reports/{draft["id"]}',
                          headers=vanya["headers"]).json()["chat"]["can_write"]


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


def test_payouts_for_a_month_or_for_picked_days(scenario):
    client, admin, vanya, ira = (scenario[k] for k in ("client", "admin", "vanya", "ira"))
    reports = []
    for amount in (400, 300, 500):            # 7, 8 and 9 December
        reports.append(scenario["publish"]())
        scenario["decide"](reports[-1], amount)
        scenario["next_day"]()
    waiting = scenario["publish"]()           # 10 December: no decision yet, nothing to pay

    def pay(days, person=admin, expect=200):
        response = client.post("/payouts", json={"user_id": vanya["id"], "days": days},
                               headers=person["headers"])
        assert response.status_code == expect, response.text
        return response.json()

    def board():
        return client.get("/decisions", headers=admin["headers"]).json()["statements"]

    def mine():
        return client.get("/feed", headers=vanya["headers"]).json()["statements"]

    assert [(m["month"], m["open"], m["earned"], m["paid"], m["due"]) for m in mine()] == [
        ("2026-12", True, 1200, 0, 1200)]
    assert client.get("/feed", headers=admin["headers"]).json()["statements"] == []
    # The running month can be paid too, day by day.
    month = board()[0]
    assert (month["month"], month["open"], month["total"], month["left"]) == (
        "2026-12", True, 1200, 1200)
    assert [(d["date"], d["day"], d["due"]) for d in month["rows"][0]["days"]] == [
        ("2026-12-07", 7, 400), ("2026-12-08", 8, 300), ("2026-12-09", 9, 500)]
    pay(["2026-12-07"], ira, expect=403)
    pay([], expect=422)
    row = pay(["2026-12-07", "2026-12-09", "2026-12-10"])["statements"][0]["rows"][0]
    assert (row["paid"], row["due"], [d["day"] for d in row["days"]]) == (900, 300, [8])
    assert row["paid_on"]  # stamped with the real clock, not the scenario's
    assert pay(["2026-12-07"])["statements"][0]["left"] == 300  # paying twice pays nothing
    card = client.get(f'/reports/{reports[0]["id"]}', headers=vanya["headers"]).json()
    assert card["paid"] and not client.get(
        f'/reports/{reports[1]["id"]}', headers=vanya["headers"]).json()["paid"]
    assert not waiting["paid"]
    # A decision raised after its day was paid leaves the difference to pay.
    scenario["decide"](reports[0], 500)
    row = board()[0]["rows"][0]
    assert (row["due"], [(d["day"], d["due"]) for d in row["days"]]) == (400, [(7, 100), (8, 300)])
    # The whole month at once is just all of its unpaid days.
    done = pay([d["date"] for d in row["days"]])["statements"]
    assert done == [] and mine()[0] | {"paid_on": 0} == {
        "month": "2026-12", "title": "Декабрь 2026", "open": True, "reports": 4,
        "earned": 1300, "paid": 1300, "due": 0, "paid_on": 0}
    scenario["next_day"](30)
    assert [(s["month"], s["left"]) for s in board()] == [("2026-12", 0)]
    with Session(scenario["engine"]) as db:
        assert db.scalar(select(func.count()).select_from(AuditEvent).where(
            AuditEvent.action == "payout")) == 2
    # A payout marked by mistake is taken back: exactly what it covered is owed again.
    first, second = sorted(board()[0]["rows"][0]["payouts"], key=lambda p: -p["amount"])
    assert (first["amount"], first["days"], second["amount"]) == (900, 3, 400)
    assert client.delete(f'/payouts/{second["id"]}', headers=ira["headers"]).status_code == 403
    row = client.delete(f'/payouts/{second["id"]}',
                        headers=admin["headers"]).json()["statements"][0]["rows"][0]
    assert (row["paid"], [(d["day"], d["due"]) for d in row["days"]], len(row["payouts"])) == (
        900, [(7, 100), (8, 300)], 1)
    client.delete(f'/payouts/{second["id"]}', headers=admin["headers"])   # twice changes nothing
    row = client.delete(f'/payouts/{first["id"]}',
                        headers=admin["headers"]).json()["statements"][0]["rows"][0]
    assert (row["paid"], row["due"], row["paid_on"], row["payouts"]) == (0, 1300, None, [])
    assert not client.get(f'/reports/{reports[0]["id"]}', headers=vanya["headers"]).json()["paid"]


def test_a_missed_day_can_be_made_up_or_excused(scenario):
    client, admin, vanya, ira = (scenario[k] for k in ("client", "admin", "vanya", "ira"))
    scenario["publish"]()                     # Monday
    scenario["next_day"](2)                   # Wednesday: Tuesday was missed

    def feed():
        return client.get("/feed", headers=vanya["headers"]).json()

    missed = feed()["missed"]
    assert [(m["date"], m["can_fix"], m["excuse"]) for m in missed] == [("2026-12-08", True, None)]
    assert missed[0]["fix_until"] == "10 декабря" and feed()["streak"] == 0
    asked = client.post("/excuses", json={"day": "2026-12-08", "reason": "Болел"},
                        headers=vanya["headers"])
    assert asked.status_code == 200, asked.text
    assert asked.json()["missed"][0]["excuse"]["status"] == "pending"
    assert not asked.json()["missed"][0]["can_fix"]
    assert client.post("/excuses", json={"day": "2026-12-01", "reason": "давно"},
                       headers=vanya["headers"]).status_code == 409
    waiting = client.get("/decisions", headers=admin["headers"]).json()["excuses"]
    assert [(e["user"]["short_name"], e["date"], e["reason"]) for e in waiting] == [
        ("Ваня", "2026-12-08", "Болел")]
    answer = f'/excuses/{waiting[0]["id"]}/decision'
    assert client.post(answer, json={"approve": True}, headers=ira["headers"]).status_code == 403
    done = client.post(answer, json={"approve": True}, headers=admin["headers"])
    assert done.status_code == 200 and done.json()["excuses"] == []
    # The excused day is as good as a day off: the streak goes through it.
    assert feed()["streak"] == 1 and feed()["missed"][0]["excuse"]["status"] == "approved"
    scenario["next_day"]()                    # Thursday: Wednesday was missed too
    late = client.post("/reports", json={"operation_id": str(uuid4()), "text": "SQL, поздно",
                                         "minutes": 60, "day": "2026-12-09"},
                       headers=vanya["headers"])
    assert late.status_code == 200, late.text
    sent = client.post(f'/reports/{late.json()["id"]}/publish', headers=vanya["headers"]).json()
    assert sent["date"] == "2026-12-09" and sent["late"] and feed()["streak"] == 2
    assert [m["date"] for m in feed()["missed"]] == ["2026-12-08"]
    # Today's report is still an ordinary one, and an old day cannot be made up.
    today = scenario["publish"](vanya, content="Сегодня")
    assert today["date"] == "2026-12-10" and not today["late"] and feed()["streak"] == 3
    assert client.post("/reports", json={"operation_id": str(uuid4()), "text": "давно",
                                         "day": "2026-12-01"},
                       headers=vanya["headers"]).status_code == 409
    rating = client.get("/rating?period=week", headers=vanya["headers"]).json()["hero"]
    assert rating["days"] == 3 and rating["days_possible"] == 3


def test_a_plan_follows_what_really_happened(scenario):
    client, admin, vanya, ira = (scenario[k] for k in ("client", "admin", "vanya", "ira"))
    mine = f'/users/{vanya["id"]}/plan'

    def call(method, path, body=None, person=admin, expect=200):
        response = client.request(method, path, json=body, headers=person["headers"])
        assert response.status_code == expect, response.text
        return response.json()

    def plan():
        return call("GET", "/plan", person=vanya)

    assert plan()["exists"] is False
    call("PUT", mine, {"title": "DevOps", "start_date": "2026-12-07"}, person=ira, expect=403)
    made = call("PUT", mine, {"title": "DevOps", "goal": "Работа", "start_date": "2026-12-07"})
    assert made["exists"] and made["stages"] == [] and made["can_edit"]
    call("POST", f'/plans/{made["id"]}/stages', {"title": "Linux"})
    stages = call("POST", f'/plans/{made["id"]}/stages', {"title": "Docker"})["stages"]
    linux, docker = stages[0]["id"], stages[1]["id"]
    call("POST", f"/plan-stages/{linux}/topics", {"title": "Терминал", "days": 2, "task": "30 команд"})
    call("POST", f"/plan-stages/{linux}/topics", {"title": "Права"})
    call("POST", f"/plan-stages/{docker}/topics", {"title": "Образы", "days": 2})
    full = call("POST", f"/plan-stages/{docker}/topics", {"title": "Сети"})
    assert (full["total_days"], full["done_days"], full["lag_days"]) == (6, 0, 0)
    # Six study days from Monday the 7th, five a week: the last is Monday the 14th.
    assert (full["baseline"], full["finish"]) == ("2026-12-14", "2026-12-14")
    assert (full["today"]["title"], full["today"]["part"], full["today"]["done"]) == (
        "Терминал", 1, False)
    assert [(u["date"], u["title"], u["part"]) for u in full["upcoming"][:2]] == [
        ("2026-12-08", "Терминал", 2), ("2026-12-09", "Права", 1)]
    assert plan()["can_edit"] is False and call("GET", mine, person=ira)["title"] == "DevOps"

    report = scenario["publish"]()            # Monday: the report answers the day's topic
    assert report["topic"] == "Linux · Терминал"
    assert plan()["today"]["done"] and plan()["done_days"] == 1
    scenario["next_day"](2)                   # Wednesday: Tuesday was missed
    late = plan()
    assert (late["lag_days"], late["finish"], late["missed"]) == (1, "2026-12-15", 1)
    assert [(s["kind"], s["days"], s["start"]) for s in late["shifts"]] == [
        ("missed", 1, "2026-12-08")]
    assert (late["today"]["title"], late["today"]["part"]) == ("Терминал", 2)
    assert [(d["label"], d["kind"], d["rel"], d.get("title"), d.get("stage")) for d in late["days"][:6]] == [
        ("пн 7 дек", "done", "", "Терминал", "Linux"), ("вт 8 дек", "missed", "", None, None),
        ("ср 9 дек", "todo", "сегодня", "Терминал", "Linux"), ("чт 10 дек", "todo", "завтра", "Права", "Linux"),
        ("пт 11 дек", "todo", "", "Образы", "Docker"), ("сб–вс", "off", "", None, None)]
    # Made up within two days: the plan is back where it was.
    fixed = call("POST", "/reports", {"operation_id": str(uuid4()), "text": "Терминал, часть 2",
                                      "minutes": 60, "day": "2026-12-08"}, person=vanya)
    sent = call("POST", f'/reports/{fixed["id"]}/publish', person=vanya)
    assert sent["topic"] == "Linux · Терминал"
    back = plan()
    assert (back["lag_days"], back["shifts"], back["today"]["title"]) == (0, [], "Права")
    assert [t["state"] for t in back["stages"][0]["topics"]] == ["done", "current"]

    # A pause of two study days from Thursday: nothing is expected, the finish moves.
    paused = call("POST", f'/plans/{made["id"]}/pauses',
                  {"day": "2026-12-10", "days": 2, "reason": "Экзамены"})
    assert (paused["finish"], paused["lag_days"]) == ("2026-12-16", 2)
    scenario["publish"]()                     # Wednesday: «Права»
    scenario["next_day"](3)                   # Saturday: Thu and Fri were the pause
    rest = plan()
    assert [(s["kind"], s["days"], s["words"]) for s in rest["shifts"]] == [
        ("pause", 2, "Экзамены")]
    assert (rest["paused"], rest["missed"], rest["today"]) == (2, 0, None)
    # Studying on a day off pulls the plan a day closer.
    assert scenario["publish"]()["topic"] == "Docker · Образы"
    scenario["next_day"](2)                   # Monday
    ahead = plan()
    assert (ahead["lag_days"], ahead["extra"], ahead["finish"]) == (1, 1, "2026-12-15")
    assert ahead["shifts"][0]["days"] == -1
    call("DELETE", f'/plan-pauses/{ahead["pauses"][0]["id"]}')
    # Without the pause those two days are plain misses: the dates stay, the reason changes.
    assert (plan()["missed"], plan()["paused"], plan()["finish"]) == (2, 0, "2026-12-15")

    # The editor: length, order, skipping, moving between stages, removing.
    topics = {t["title"]: t["id"] for stage in plan()["stages"] for t in stage["topics"]}
    longer = call("PATCH", f'/plan-topics/{topics["Сети"]}', {"days": 3, "links": ["https://docs.docker.com"]})
    assert (longer["total_days"], longer["finish"]) == (8, "2026-12-17")
    skipped = call("PATCH", f'/plan-topics/{topics["Сети"]}', {"skipped": True})
    assert (skipped["total_days"], skipped["finish"]) == (5, "2026-12-14")
    assert skipped["stages"][1]["topics"][1]["state"] == "skipped"
    moved = call("PATCH", f'/plan-topics/{topics["Сети"]}', {"skipped": False, "move": -1})
    assert [t["title"] for t in moved["stages"][1]["topics"]] == ["Сети", "Образы"]
    across = call("PATCH", f'/plan-topics/{topics["Сети"]}', {"stage_id": linux})
    assert [t["title"] for t in across["stages"][0]["topics"]] == ["Терминал", "Права", "Сети"]
    swapped = call("PATCH", f"/plan-stages/{docker}", {"move": -1, "title": "Контейнеры"})
    assert [s["title"] for s in swapped["stages"]] == ["Контейнеры", "Linux"]
    call("PATCH", f'/plan-topics/{topics["Сети"]}', {"skipped": True}, person=ira, expect=403)
    gone = call("DELETE", f'/plan-topics/{topics["Сети"]}')
    assert gone["total_days"] == 5
    assert [s["title"] for s in call("DELETE", f"/plan-stages/{docker}")["stages"]] == ["Linux"]

    # Everyone's plans in one list; the ready road and a copy of someone's plan.
    board = call("GET", "/plans", person=ira)["rows"]
    assert board[0]["user"]["short_name"] == "Ваня" and board[0]["finish"]
    assert {(r["user"]["short_name"], r["exists"]) for r in board} == {
        ("Ваня", True), ("Влад", False), ("Ира", False)}
    own = call("PUT", f'/users/{admin["id"]}/plan',
               {"title": "DevOps", "start_date": "2026-12-14", "template": "devops"})
    assert len(own["stages"]) == 12 and own["total_days"] > 150 and own["is_mine"]
    assert own["today"]["stage"] == "Linux" and own["finish"] > "2027-07"
    twin = call("PUT", f'/users/{ira["id"]}/plan',
                {"title": "Как у Вани", "start_date": "2026-12-14", "copy_from": vanya["id"]})
    assert [s["title"] for s in twin["stages"]] == ["Linux"] and twin["done_days"] == 0
    assert call("DELETE", f'/users/{ira["id"]}/plan')["exists"] is False
