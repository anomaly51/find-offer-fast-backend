import uuid

import pytest

from app.assistant import AppTools

ADMIN = "catprogrammer.vlad@gmail.com"


def published(client, who, text="Docker, сети\nПоднял три контейнера."):
    draft = client.post("/reports", headers=who["headers"], json={
        "operation_id": str(uuid.uuid4()), "text": text, "minutes": 60})
    assert draft.status_code == 200, draft.text
    sent = client.post(f"/reports/{draft.json()['id']}/publish", headers=who["headers"])
    assert sent.status_code == 200, sent.text
    return draft.json()["id"]


def test_assistant_is_off_without_a_token(system, monkeypatch):
    client, login = system["client"], system["login"]
    for name in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "FOF_ASSISTANT_LOCAL", "OPENAI_API_KEY",
                 "FOF_LOCAL_WHISPER_MODEL"):
        monkeypatch.delenv(name, raising=False)
    friend = login("ira@gmail.com")
    config = client.get("/config").json()
    assert config["assistant"] is False and config["voice"] is False
    body = {"messages": [{"role": "user", "text": "привет"}]}
    assert client.post("/assistant", json=body).status_code == 401
    assert client.post("/assistant", json=body, headers=friend["headers"]).status_code == 503
    assert client.post("/voice", files={"file": ("a.m4a", b"x", "audio/mp4")},
                       headers=friend["headers"]).status_code == 503
    # The last word is the person's.
    wrong = {"messages": [{"role": "assistant", "text": "привет"}]}
    assert client.post("/assistant", json=wrong, headers=friend["headers"]).status_code == 422


def test_tools_prepare_and_never_save(system):
    client, login = system["client"], system["login"]
    admin, ira, vanya = login(ADMIN), login("ira@gmail.com"), login("vanya@gmail.com")
    report = published(client, ira)
    engine, settings = client.app.state.engine, client.app.state.settings

    tools = AppTools(engine, settings, vanya["id"])
    assert report in tools.known()
    tools.rate_report(report, 400, "мало практики")
    tools.send_message(report, "а на своих данных?")
    assert [c["kind"] for c in tools.changes] == ["review", "message"]
    assert tools.changes[0]["value"] == 400 and tools.changes[0]["scale"] == "money"
    with pytest.raises(ValueError):
        tools.rate_report(report, 425)          # not a step of the scale
    with pytest.raises(ValueError):
        tools.rate_report(str(uuid.uuid4()), 400)  # no such report
    with pytest.raises(ValueError):
        tools.decide_report(report, 300)        # only the admin decides
    with pytest.raises(ValueError):
        AppTools(engine, settings, ira["id"]).rate_report(report, 400)  # one's own report

    boss = AppTools(engine, settings, admin["id"])
    boss.decide_report(report, 350, "хорошо")
    assert boss.changes[0]["kind"] == "decision" and boss.changes[0]["amount"] == 350
    boss.show_rating("month")
    assert boss.cards[0]["type"] == "rating"

    # Nothing was written: the report still has no ratings and no decision.
    card = client.get(f"/reports/{report}", headers=admin["headers"]).json()
    assert card["reviews"] == [] and card["decision"] is None and card["chat"]["messages"] == []
