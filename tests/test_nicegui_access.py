"""The local server requires its launch token and rejects foreign origins."""

import pytest

pytest.importorskip("nicegui")

from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from cutnest.nicegui.access import LocalAccess


@pytest.fixture
def client():
    app = FastAPI()
    app.add_middleware(LocalAccess, token="a" * 48, port=8765)

    @app.get("/")
    def index():
        return {"ok": True}

    @app.websocket("/ws")
    async def websocket(socket: WebSocket):
        await socket.accept()
        await socket.send_text("ok")
        await socket.close()

    return TestClient(app, base_url="http://127.0.0.1:8765")


def test_token_exchange_and_host_origin_checks(client):
    assert client.get("/").status_code == 403
    assert client.get("/?token=wrong").status_code == 403
    assert client.get("/?token=" + "a" * 48).json() == {"ok": True}
    assert client.get("/", headers={"Origin": "https://example.com"}).status_code == 403
    assert client.get("/", headers={"Host": "example.com"}).status_code == 403


def test_websocket_requires_cookie_and_origin(client):
    client.get("/?token=" + "a" * 48)
    with client.websocket_connect(
        "ws://127.0.0.1:8765/ws", headers={"Origin": "http://127.0.0.1:8765"}
    ) as socket:
        assert socket.receive_text() == "ok"
    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect(
            "ws://127.0.0.1:8765/ws", headers={"Origin": "https://example.com"}
        ),
    ):
        pass
