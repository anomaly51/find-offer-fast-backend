import base64
import hashlib

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app import release


def _key(system):
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(serialization.Encoding.Raw,
                                           serialization.PublicFormat.Raw)
    system["settings"].release_public_key = base64.b64encode(public).decode()
    return key


def _publish(client, key, content, version_code, signed_version=None):
    digest = hashlib.sha256(content).hexdigest()
    signature = key.sign(release.statement(signed_version or version_code, digest))
    return client.put("/app/release", files={"file": ("app.apk", content)}, data={
        "version_code": str(version_code), "signature": base64.b64encode(signature).decode()})


def test_release_is_published_only_with_the_key_and_only_forward(system):
    client, key = system["client"], _key(system)
    assert client.get("/app/release").json() == {"version_code": 0, "sha256": "", "size": 0}
    assert client.get("/app/release.apk").status_code == 404

    first = b"PK first build"
    assert _publish(client, Ed25519PrivateKey.generate(), first, 12).status_code == 403
    assert _publish(client, key, first, 13, signed_version=12).status_code == 403
    assert _publish(client, key, b"not an archive", 12).status_code == 422
    assert client.get("/app/release").json()["version_code"] == 0

    done = _publish(client, key, first, 12)
    assert done.status_code == 200, done.text
    info = client.get("/app/release").json()
    assert info == {"version_code": 12, "sha256": hashlib.sha256(first).hexdigest(),
                    "size": len(first)}
    assert client.get("/app/release.apk").content == first

    assert _publish(client, key, b"PK same again", 12).status_code == 409
    assert _publish(client, key, b"PK older", 11).status_code == 409
    assert _publish(client, key, b"PK second build", 13).status_code == 200
    assert client.get("/app/release.apk").content == b"PK second build"


def test_publishing_is_off_without_a_key(system):
    client, key = system["client"], Ed25519PrivateKey.generate()
    system["settings"].release_public_key = ""
    assert _publish(client, key, b"PK build", 12).status_code == 403


def test_open_apps_hear_about_a_new_release(system):
    client, key = system["client"], _key(system)
    person = system["login"]("vanya@gmail.com")
    with client.websocket_connect("/ws", headers=person["headers"]) as socket:
        assert _publish(client, key, b"PK build", 12).status_code == 200
        assert socket.receive_json() == {"type": "app_update", "version_code": 12}
