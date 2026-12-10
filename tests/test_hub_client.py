"""Hub client helpers (no network beyond a loopback test server)."""

from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from coup import hub_client
from coup.agent_api import Event
from coup.hub_client import (
    HubError,
    _parse_agent,
    download_agent,
    ensure_player_uid,
    load_player_file,
    load_repo_dotenv,
    new_player_uid,
    save_player_file,
    validate_full_name,
    validate_local_name,
    validate_player_uid,
)
from coup.serialize import from_data, to_data


def test_load_repo_dotenv_does_not_override(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "COUP_MASTER_URL=https://example.test\nCOUP_MASTER_API_KEY=from-file\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("COUP_MASTER_API_KEY", "already-set")
    monkeypatch.delenv("COUP_MASTER_URL", raising=False)
    load_repo_dotenv(env_file)
    assert os.environ["COUP_MASTER_URL"] == "https://example.test"
    assert os.environ["COUP_MASTER_API_KEY"] == "already-set"


def test_parse_public_agent_row_without_hash_or_uid():
    agent = _parse_agent(
        {
            "name": "hub_bot",
            "size_bytes": 10,
            "uploaded_at": "2026-01-01T00:00:00+00:00",
            "full_name": "Ada Lovelace",
            "status": "approved",
        }
    )
    assert agent.name == "hub_bot"
    assert agent.sha256 is None
    assert agent.player_uid is None
    assert agent.full_name == "Ada Lovelace"


def test_download_agent_needs_admin_key(tmp_path, monkeypatch):
    monkeypatch.delenv("COUP_MASTER_ADMIN_KEY", raising=False)
    monkeypatch.setenv("COUP_MASTER_API_KEY", "player-upload-key")
    with pytest.raises(HubError, match="COUP_MASTER_ADMIN_KEY"):
        download_agent("hub_bot", tmp_path / "agent.py", base_url="http://127.0.0.1:9")
    assert not (tmp_path / "agent.py").exists()


def test_name_charset():
    validate_local_name("Milo_1-bot")
    with pytest.raises(HubError):
        validate_local_name("bad name")
    with pytest.raises(HubError):
        validate_local_name("bad.name")
    with pytest.raises(HubError):
        validate_local_name("-leading")
    with pytest.raises(HubError):
        validate_local_name("template")


def test_full_name():
    validate_full_name("Ada Lovelace")
    validate_full_name("Mary-Jane O'Brien")
    validate_full_name("Jean Claude Van Damme")
    with pytest.raises(HubError, match="first and last name"):
        validate_full_name("")
    with pytest.raises(HubError, match="last name"):
        validate_full_name("Ada")
    with pytest.raises(HubError, match="letters, spaces"):
        validate_full_name("Ada_Lovelace")


def test_player_uid():
    uid = new_player_uid()
    assert uid.startswith("p_")
    validate_player_uid(uid)
    with pytest.raises(HubError, match="required"):
        validate_player_uid("")
    with pytest.raises(HubError, match="p_"):
        validate_player_uid("u_" + ("0" * 24))
    with pytest.raises(HubError, match="hex"):
        validate_player_uid("p_ABCDEF0123456789abcdef01")


def test_ensure_player_uid_mints_and_reuses(tmp_path):
    path = tmp_path / ".coup-player.json"
    assert not path.is_file()
    first = ensure_player_uid(path=path)
    validate_player_uid(first)
    assert path.is_file()
    assert load_player_file(path)["player_uid"] == first
    second = ensure_player_uid(path=path)
    assert second == first
    explicit = "p_" + ("c" * 24)
    assert ensure_player_uid(explicit, path=path) == explicit
    # Explicit does not rewrite the file.
    assert load_player_file(path)["player_uid"] == first
    save_player_file({"player_uid": first, "name": "milo"}, path)
    assert ensure_player_uid(path=path) == first
    assert load_player_file(path)["name"] == "milo"


@pytest.fixture()
def hub(monkeypatch: pytest.MonkeyPatch):
    seen: list[tuple[str, str | None, int]] = []

    class Hub(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _reply(self, payload: object) -> None:
            seen.append((f"{self.command} {self.path}", self.headers.get("X-API-Key"), self.client_address[1]))
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            self._reply({"agents": []})

        def do_POST(self):  # noqa: N802
            if self.path == "/v1/sessions":
                self._reply({"session_id": "s1", "agents": ["bot"]})
            else:
                self._reply({"ok": True, "result": None})

        def log_message(self, format, *args):  # noqa: A003
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Hub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("COUP_MASTER_API_KEY", "player-key")
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", seen
    finally:
        server.shutdown()
        server.server_close()


def test_player_routes_send_key_over_one_connection(hub):
    base, seen = hub
    hub_client.list_remote_agents(base_url=base)
    session_id = hub_client.start_session(["bot"], base_url=base)
    for _ in range(3):
        hub_client.session_act(session_id, "choose_action", {"view": None}, base_url=base)

    assert [route for route, _, _ in seen] == [
        "GET /v1/agents",
        "POST /v1/sessions",
        "POST /v1/sessions/s1/act",
        "POST /v1/sessions/s1/act",
        "POST /v1/sessions/s1/act",
    ]
    assert {key for _, key, _ in seen} == {"player-key"}
    assert len({port for _, _, port in seen}) == 1


def test_event_payload_reuse_keeps_values():
    event = Event(type="income", message="seat 0 took income", turn=1, seat=0)
    assert to_data(event) is to_data(event)
    other = Event(type="income", message="seat 1 took income", turn=2, seat=1)
    assert from_data(to_data(other)) == other
    assert from_data(to_data(event)) == event
