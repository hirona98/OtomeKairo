from __future__ import annotations

import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
for _rel in (
    "connectors/mcp_client/src",
    "connectors/tapo_c220/src",
    "connectors/microphone/src",
    "scripts",
):
    _path = str(REPO_ROOT / _rel)
    if _path not in sys.path:
        sys.path.insert(0, _path)

import connector_runtime_config_ready  # noqa: E402
from otomekairo_mcp_client_connector import config as mcp_config  # noqa: E402
from otomekairo_mcp_client_connector import http as mcp_http  # noqa: E402
from otomekairo_mcp_client_connector import stdio_trace_proxy  # noqa: E402
from otomekairo_mcp_client_connector import stream as mcp_stream  # noqa: E402
from otomekairo_microphone_connector import config as mic_config  # noqa: E402
from otomekairo_tapo_c220_connector import config as tapo_config  # noqa: E402
from otomekairo_tapo_c220_connector import stream as tapo_stream  # noqa: E402


class _FakeSocket:
    def __init__(self, chunks: list[bytes | Exception]) -> None:
        self._chunks = list(chunks)
        self.sent: list[bytes] = []

    def recv(self, _size: int) -> bytes:
        if not self._chunks:
            return b""
        item = self._chunks.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def sendall(self, data: bytes) -> None:
        self.sent.append(data)


def test_mcp_stdio_trace_proxy_forwards_json_and_text_stderr_with_newlines(monkeypatch) -> None:
    captured_stderr = io.StringIO()
    monkeypatch.setattr(sys, "stderr", captured_stderr)
    traced: list[dict] = []

    class _Trace:
        def write(self, **kwargs) -> None:
            traced.append(kwargs)

    source = io.BytesIO(b'{"level":"info","msg":"hi"}\nplain line\n')
    stdio_trace_proxy._forward_stderr(source, _Trace())

    assert captured_stderr.getvalue() == '{"level":"info","msg":"hi"}\nplain line\n'
    assert traced[0]["payload"] == {"level": "info", "msg": "hi"}
    assert traced[1]["payload"] == "plain line"


@pytest.mark.parametrize("stream_mod", [mcp_stream, tapo_stream])
def test_event_stream_preserves_bytes_after_http_upgrade_headers(stream_mod) -> None:
    payload = b'{"type":"ping_test"}'
    frame = bytes([0x81, len(payload)]) + payload
    raw_http = (
        b"HTTP/1.1 101 Switching Protocols\r\n"
        b"Upgrade: websocket\r\n"
        b"Connection: Upgrade\r\n"
        b"Sec-WebSocket-Accept: dummy\r\n"
        b"\r\n"
    ) + frame
    client = stream_mod.EventStreamClient(
        base_url="https://127.0.0.1:55601",
        access_token="token",
        tls_verify=False,
        socket_timeout_seconds=5.0,
    )
    client._socket = _FakeSocket([raw_http])

    status_code, _headers = client._read_http_response()
    opcode, body = client._read_frame()

    assert status_code == 101
    assert opcode == 0x1
    assert json.loads(body.decode("utf-8")) == {"type": "ping_test"}


@pytest.mark.parametrize("stream_mod", [mcp_stream, tapo_stream])
def test_event_stream_times_out_on_half_open_keepalive_and_partial_frame(stream_mod, monkeypatch) -> None:
    now = [0.0]

    def fake_monotonic() -> float:
        now[0] += 20.0
        return now[0]

    monkeypatch.setattr(stream_mod.time, "monotonic", fake_monotonic)

    client = stream_mod.EventStreamClient(
        base_url="https://127.0.0.1:55601",
        access_token="token",
        tls_verify=False,
        socket_timeout_seconds=5.0,
    )
    fake_sock = _FakeSocket([socket.timeout(), socket.timeout(), socket.timeout(), socket.timeout()])
    client._socket = fake_sock

    with pytest.raises(stream_mod.StreamError, match="keepalive timed out"):
        client._read_frame()
    assert len(fake_sock.sent) == 1
    assert fake_sock.sent[0][0] == 0x89  # FIN + Ping opcode

    now[0] = 0.0
    client._socket = _FakeSocket([b"\x81", socket.timeout(), socket.timeout()])
    with pytest.raises(stream_mod.StreamError, match="frame read timed out"):
        client._read_frame()


def test_mcp_http_client_rejects_non_dict_data_envelope() -> None:
    class _FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def getcode(self) -> int:
            return 200

        def read(self) -> bytes:
            return b'{"ok": true, "data": ["not-an-object"]}'

    client = mcp_http.JsonApiClient(
        base_url="https://127.0.0.1:55601",
        access_token="token",
        tls_verify=False,
        timeout_seconds=5.0,
    )
    with patch("urllib.request.urlopen", return_value=_FakeResponse()):
        with pytest.raises(mcp_http.HttpError, match="invalid data payload"):
            client.get("/api/test")


def test_readonly_config_db_lookup_does_not_create_empty_files(tmp_path) -> None:
    missing = tmp_path / "missing_config.db"
    assert tapo_config._read_config_db_access_token(missing) == ""
    assert mcp_config._read_config_db_access_token(missing) == ""
    assert mic_config._read_config_db_token(missing) == ""
    assert connector_runtime_config_ready._read_config_db_access_token(missing) == ""
    assert not missing.exists()


@pytest.mark.parametrize(
    "directory_name",
    [
        "work#copy",
        pytest.param("work?copy", marks=pytest.mark.skipif(os.name == "nt", reason="'?' is forbidden in Windows filenames")),
        "work copy",
        "work%23copy",
    ],
)
def test_readonly_config_db_lookup_escapes_path(tmp_path, directory_name) -> None:
    path = tmp_path / directory_name / "config.db"
    path.parent.mkdir()
    connection = sqlite3.connect(path)
    try:
        with connection:
            connection.execute("CREATE TABLE server_identity (id INTEGER PRIMARY KEY, console_access_token TEXT)")
            connection.execute("INSERT INTO server_identity VALUES (1, 'fixture-token')")
    finally:
        connection.close()

    assert tapo_config._read_config_db_access_token(path) == "fixture-token"
    assert mcp_config._read_config_db_access_token(path) == "fixture-token"
    assert mic_config._read_config_db_token(path) == "fixture-token"


@pytest.mark.skipif(os.name == "nt", reason="POSIX bash script test")
def test_cocoro_notify_help_after_config_option_prints_usage() -> None:
    result = subprocess.run(
        ["bash", str(REPO_ROOT / "scripts" / "CocoroNotify.sh"), "--config", "/tmp/does-not-exist", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert "Usage: CocoroNotify.sh" in result.stdout


@pytest.mark.skipif(os.name == "nt", reason="POSIX bash script test")
@pytest.mark.parametrize("args", [[], ["--config"], ["--unknown"]])
def test_cocoro_notify_argument_errors_return_zero_silently(args) -> None:
    result = subprocess.run(
        ["bash", str(REPO_ROOT / "scripts" / "CocoroNotify.sh"), *args],
        capture_output=True, timeout=2, check=True,
    )
    assert result.stdout == result.stderr == b""


@pytest.mark.skipif(os.name == "nt", reason="POSIX bash script test")
def test_cocoro_notify_returns_while_curl_is_still_waiting(tmp_path) -> None:
    config = tmp_path / "notify.conf"
    config.write_text("OTOMEKAIRO_TOKEN=fixture-token\nOTOMEKAIRO_TIMEOUT_SECONDS=30\n")
    curl = tmp_path / "curl"
    curl.write_text(
        "#!/usr/bin/env bash\n"
        'printf "%s\\0" "$@" > "$OTOMEKAIRO_NOTIFY_TEST_DIR/args.tmp"\n'
        'mv "$OTOMEKAIRO_NOTIFY_TEST_DIR/args.tmp" "$OTOMEKAIRO_NOTIFY_TEST_DIR/args"\n'
        'for ((attempt = 0; attempt < 200; attempt++)); do\n'
        '  [[ -e "$OTOMEKAIRO_NOTIFY_TEST_DIR/release" ]] && exit 7\n'
        "  sleep 0.05\n"
        "done\n"
    )
    curl.chmod(0o755)
    env = {**os.environ, "OTOMEKAIRO_NOTIFY_TEST_DIR": str(tmp_path),
           "PATH": os.pathsep.join([str(tmp_path), os.environ["PATH"]])}

    args_path = tmp_path / "args"
    try:
        result = subprocess.run(
            ["bash", str(REPO_ROOT / "scripts" / "CocoroNotify.sh"),
             "--config", str(config), "Codex", "完了しました。"],
            env=env, capture_output=True, timeout=2, check=True,
        )
        assert result.stdout == result.stderr == b""
        deadline = time.monotonic() + 3
        while not args_path.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        args = args_path.read_bytes().decode().split("\0")
        body = json.loads(args[args.index("--data-binary") + 1])
        assert body["client_context"]["source"] == "Codex"
        assert body["message"].endswith("完了しました。")
        assert args[args.index("--max-time") + 1] == "30"
    finally:
        (tmp_path / "release").touch()
