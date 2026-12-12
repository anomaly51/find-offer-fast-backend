"""The live channel: who hears about what. Runs through Redis when FOF_TEST_REDIS_URL is set."""
import pytest
from starlette.websockets import WebSocketDisconnect


def listen(client, person):
    return client.websocket_connect("/ws", headers=person["headers"])


def test_socket_requires_a_session(system):
    client = system["client"]
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws"):
            pass
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws", headers={"Authorization": "Bearer nope"}):
            pass


def test_new_report_reaches_everyone_but_the_author(scenario):
    client, admin, vanya, ira = (scenario[k] for k in ("client", "admin", "vanya", "ira"))
    with listen(client, admin) as boss, listen(client, ira) as friend, listen(client, vanya) as me:
        report = scenario["publish"](vanya)
        expected = {"type": "new_report", "report_id": report["id"], "author_name": "Ваня"}
        assert boss.receive_json() == expected
        assert friend.receive_json() == expected
        assert me.receive_json() == {"type": "refresh"}  # the author is not asked to rate
        scenario["rate"](report, ira, 400)
        for socket in (boss, friend, me):
            assert socket.receive_json() == {"type": "review", "report_id": report["id"]}
        scenario["decide"](report, 400)
        assert me.receive_json() == {"type": "decision", "report_id": report["id"], "amount": 400}
        assert boss.receive_json() == {"type": "refresh"}
        assert friend.receive_json() == {"type": "refresh"}


def test_talk_about_a_rating_reaches_only_its_two_people(scenario):
    client, admin, vanya, ira = (scenario[k] for k in ("client", "admin", "vanya", "ira"))
    report = scenario["publish"](vanya)
    with listen(client, admin) as boss, listen(client, ira) as friend, listen(client, vanya) as me:
        scenario["rate"](report, ira, 300, "мало практики")
        for socket in (boss, friend, me):
            assert socket.receive_json() == {"type": "review", "report_id": report["id"]}
        # The comment is a message: both people in the talk hear it, the admin does not.
        for socket in (friend, me):
            event = socket.receive_json()
            assert (event["type"], event["text"], event["first"]) == (
                "message", "мало практики", True)
            assert event["from"]["short_name"] == "Ира" and event["value"] == 300
            assert event["reviewer_id"] == ira["id"] and event["title"] == "SQL, JOIN"
        sent = client.post(f'/reports/{report["id"]}/reviews/{ira["id"]}/messages',
                           json={"operation_id": "5b0d2f0c-6f1e-4a52-9a43-0d5b7e7a1c11",
                                 "text": "Там двенадцать задач."}, headers=vanya["headers"])
        assert sent.status_code == 200, sent.text
        for socket in (friend, me):
            event = socket.receive_json()
            assert (event["kind"], event["from"]["short_name"], event["first"]) == (
                "text", "Ваня", False)
        scenario["rate"](report, ira, 400)
        assert boss.receive_json()["type"] == "review"  # nothing about the talk in between
        for socket in (friend, me):
            assert socket.receive_json()["type"] == "review"
            event = socket.receive_json()
            assert (event["kind"], event["old_value"], event["new_value"]) == ("change", 300, 400)
        # Reading is told only to the reader's own screens.
        assert client.post(f'/reports/{report["id"]}/reviews/{ira["id"]}/read',
                           headers=vanya["headers"]).status_code == 204
        assert me.receive_json() == {"type": "refresh"}


def test_waiting_person_hears_about_access_and_admin_about_requests(scenario):
    client, admin = scenario["client"], scenario["admin"]
    with listen(client, admin) as boss:
        newcomer = scenario["login"]("max@gmail.com", activate=False, name="Макс Коваль")
        assert boss.receive_json() == {"type": "member_pending", "name": "Макс Коваль"}
        with listen(client, newcomer) as waiting:
            done = client.patch(f'/members/{newcomer["id"]}', json={"status": "active"},
                                headers=admin["headers"])
            assert done.status_code == 200
            assert waiting.receive_json() == {"type": "access", "status": "active"}
            assert boss.receive_json() == {"type": "refresh"}
            # A person who was waiting never hears about reports sent before the approval…
            scenario["publish"](scenario["vanya"])
            assert waiting.receive_json()["type"] == "new_report"


def test_two_phones_of_one_person_both_hear(scenario):
    client, ira = scenario["client"], scenario["ira"]
    with listen(client, ira) as phone, listen(client, ira) as tablet:
        report = scenario["publish"](scenario["vanya"])
        assert phone.receive_json()["report_id"] == report["id"]
        assert tablet.receive_json()["report_id"] == report["id"]
    hub = scenario["app"].state.hub
    assert ira["id"] not in hub.queues  # closed sockets are forgotten
