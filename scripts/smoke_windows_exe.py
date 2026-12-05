from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE_DIR = (REPO_ROOT / ".." / ".." / "Pulish" / "CocoroAI" / "OtomeKairo").resolve()


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _insecure_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _http_request(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    payload: dict[str, Any] | None = None,
    timeout: float = 15.0,
) -> tuple[int, dict[str, str], bytes]:
    headers: dict[str, str] = {}
    body: bytes | None = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if payload is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=_insecure_ssl_context()) as response:
            return response.status, dict(response.headers.items()), response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} from {method} {url}: {detail}") from exc


def _http_json(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    payload: dict[str, Any] | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    status, _, raw = _http_request(url, method=method, token=token, payload=payload, timeout=timeout)
    if status != 200:
        raise RuntimeError(f"Expected HTTP 200 from {method} {url}, got {status}")
    decoded = json.loads(raw.decode("utf-8"))
    if not decoded.get("ok"):
        raise RuntimeError(f"API error from {method} {url}: {decoded}")
    return decoded["data"]


def _wait_until_ready(base_url: str, process: subprocess.Popen[str], timeout: float = 45.0) -> None:
    deadline = time.monotonic() + timeout
    last_error: str | None = None
    while time.monotonic() < deadline:
        if process.poll() is not None:
            stdout, stderr = process.communicate(timeout=5)
            raise RuntimeError(
                f"OtomeKairo.exe exited prematurely with code {process.returncode}.\n"
                f"stdout:\n{stdout}\nstderr:\n{stderr}"
            )
        try:
            data = _http_json(f"{base_url}/api/bootstrap/probe", timeout=2.0)
            if data.get("bootstrap_available") is True:
                return
        except (urllib.error.URLError, OSError, TimeoutError, RuntimeError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        time.sleep(0.3)
    raise RuntimeError(f"Timed out waiting for OtomeKairo.exe at {base_url} (last error: {last_error})")


def _build_clean_env(port: int) -> dict[str, str]:
    env = dict(os.environ)
    for key in (
        "OTOMEKAIRO_DATA_DIR",
        "OTOMEKAIRO_TLS_CERT_FILE",
        "OTOMEKAIRO_TLS_KEY_FILE",
        "PYTHONPATH",
    ):
        env.pop(key, None)
    env["OTOMEKAIRO_HOST"] = "127.0.0.1"
    env["OTOMEKAIRO_PORT"] = str(port)
    env["OTOMEKAIRO_DEBUG_LOG_MIN_LEVEL"] = "INFO"
    return env


def run_smoke(source_dir: Path) -> None:
    source_exe = source_dir / "OtomeKairo.exe"
    if not source_exe.is_file():
        raise SystemExit(f"OtomeKairo.exe not found in source directory: {source_dir}")

    api_set_dlls = sorted((source_dir / "_internal").rglob("api-ms-win-core-*.dll"))
    if api_set_dlls:
        raise RuntimeError(f"Windows API Set DLLs are bundled: {len(api_set_dlls)} ({api_set_dlls[0].name}, ...)")

    with tempfile.TemporaryDirectory(prefix="otomekairo-win-smoke-") as temp_root_str:
        temp_root = Path(temp_root_str)
        portable_dir = temp_root / "portable" / "OtomeKairo"
        other_cwd = temp_root / "unrelated-cwd"
        other_cwd.mkdir(parents=True, exist_ok=True)

        # 既存の var があっても隔離環境へは持ち込まない
        shutil.copytree(
            source_dir,
            portable_dir,
            ignore=shutil.ignore_patterns("var"),
        )
        exe_path = portable_dir / "OtomeKairo.exe"
        port = _find_free_port()
        base_url = f"https://127.0.0.1:{port}"
        env = _build_clean_env(port)

        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        process = subprocess.Popen(
            [str(exe_path)],
            cwd=str(other_cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=creationflags,
        )

        try:
            _wait_until_ready(base_url, process)
            print(f"[OK] server ready on {base_url}")

            # 1. ポータブル基準ディレクトリ（exe 配置先）に var が生成され、別 cwd には作られないこと
            cert_path = portable_dir / "var" / "dev-tls" / "cert.pem"
            key_path = portable_dir / "var" / "dev-tls" / "key.pem"
            data_dir = portable_dir / "var" / "otomekairo"
            for expected in (cert_path, key_path, data_dir / "config.db", data_dir / "memory.db", data_dir / "server.log"):
                if not expected.is_file():
                    raise RuntimeError(f"Expected portable file was not created: {expected}")
            if (other_cwd / "var").exists():
                raise RuntimeError(f"Unexpected var directory created in unrelated cwd: {other_cwd / 'var'}")
            print("[OK] portable data and self-signed TLS files created beside exe")

            # 2. bootstrap / server identity / token
            identity = _http_json(f"{base_url}/api/bootstrap/server-identity")
            if identity.get("api_version") != "0.11.0":
                raise RuntimeError(f"Unexpected api_version: {identity}")
            token_data = _http_json(
                f"{base_url}/api/bootstrap/acquire-console-access-token",
                method="POST",
                payload={},
            )
            token = token_data["console_access_token"]
            print("[OK] bootstrap and console token acquisition succeeded")

            # 3. Web UI static files
            ui_status, ui_headers, ui_body = _http_request(f"{base_url}/ui/")
            content_type = ui_headers.get("Content-Type", "")
            if ui_status != 200 or "text/html" not in content_type or not ui_body:
                raise RuntimeError(f"Unexpected /ui/ response: status={ui_status}, headers={ui_headers}")
            print("[OK] Web UI static delivery succeeded")

            # 4. Console docs (api_wake.txt via importlib.resources)
            docs_data = _http_json(f"{base_url}/api/docs", token=token)
            sections = docs_data.get("sections", [])
            if not sections or "POST {BASE_URL}/api/wake" not in sections[0].get("body_text", ""):
                raise RuntimeError(f"Unexpected /api/docs payload: {docs_data}")
            print("[OK] /api/docs resource loaded from bundled package")

            # 5. AudioModelRuntime (onnxruntime + kaldi_native_fbank + numpy + ONNX models)
            status_data = _http_json(f"{base_url}/api/status", token=token)
            if status_data.get("runtime_summary", {}).get("local_audio_supported") is not False:
                raise RuntimeError(f"Expected local_audio_supported=False on Windows exe: {status_data}")
            avatar_speech = _http_json(f"{base_url}/api/config/avatar-speech/editor-state", token=token)
            if (
                avatar_speech.get("microphone_settings", {}).get("input_source") != "console_microphone"
                or avatar_speech.get("audio_output_settings", {}).get("destination") != "cocoro_console"
            ):
                raise RuntimeError(f"Unexpected Windows default audio settings: {avatar_speech}")
            audio_state = _http_json(f"{base_url}/api/audio/input-state", token=token)
            startup_log = (data_dir / "server.log").read_text(encoding="utf-8")
            if (
                "configured_source" not in audio_state
                or "model runtime ready vad=silero-vad-v5-16k-opset15 speaker=eres2netv2-zh-cn-16k-v1" not in startup_log
            ):
                raise RuntimeError(
                    f"AudioModelRuntime is unavailable in bundled exe: state={audio_state}\n"
                    f"server.log:\n{startup_log}"
                )
            print("[OK] AudioModelRuntime (Silero VAD + ERes2NetV2 + onnxruntime + kaldi-native-fbank) ready")

            # 6. Mock conversation + sqlite-vec memory postprocess
            editor_state = _http_json(f"{base_url}/api/config/editor-state", token=token)
            for persona in editor_state["personas"]:
                persona["wake_words"] = []
            for preset in editor_state["model_presets"]:
                preset["model"] = "mock/smoke"
            for memory_set in editor_state["memory_sets"]:
                memory_set["embedding"]["model"] = "mock/embedding"
                memory_set["embedding"]["embedding_dimension"] = 8
            _http_json(
                f"{base_url}/api/config/editor-state",
                method="PUT",
                token=token,
                payload=editor_state,
            )
            persons = _http_json(f"{base_url}/api/persons", token=token)["persons"]
            person = persons[0]
            conv = _http_json(
                f"{base_url}/api/conversation",
                method="POST",
                token=token,
                payload={
                    "message_id": "chat_message:smoke-1",
                    "text": "こんにちは、Windowsスモークテストだよ。",
                    "interaction_context": {
                        "interaction_ref": person["direct_interaction_ref"],
                        "speaker_ref": person["person_ref"],
                        "participants": [
                            {
                                "person_ref": person["person_ref"],
                                "display_name": person["display_name"],
                            }
                        ],
                    },
                    "client_context": {
                        "source": "windows-smoke",
                        "client_id": "windows-smoke-client",
                        "locale": "ja-JP",
                    },
                },
            )
            if not conv.get("cycle_id"):
                raise RuntimeError(f"Conversation did not produce a cycle_id: {conv}")
            print(f"[OK] mock conversation and sqlite-vec pipeline succeeded (cycle={conv['cycle_id']})")

            # 7. LiteLLM 実行時ロード検証（未接続ローカル先へ1回試し、ImportError/FileNotFoundErrorが出ないこと）
            for preset in editor_state["model_presets"]:
                if preset["model_preset_id"] == editor_state["current"]["selected_model_preset_id"]:
                    preset["model"] = "openai/gpt-4o-mini"
                    preset["api_base"] = "http://127.0.0.1:1/v1"
                    preset["api_key"] = "sk-smoke-dummy"
                    preset["timeout_seconds"] = 5
            _http_json(
                f"{base_url}/api/config/editor-state",
                method="PUT",
                token=token,
                payload=editor_state,
            )
            litellm_conv = _http_json(
                f"{base_url}/api/conversation",
                method="POST",
                token=token,
                payload={
                    "message_id": "chat_message:smoke-litellm",
                    "text": "litellm load check",
                    "interaction_context": {
                        "interaction_ref": person["direct_interaction_ref"],
                        "speaker_ref": person["person_ref"],
                        "participants": [
                            {
                                "person_ref": person["person_ref"],
                                "display_name": person["display_name"],
                            }
                        ],
                    },
                    "client_context": {
                        "source": "windows-smoke",
                        "client_id": "windows-smoke-client",
                        "locale": "ja-JP",
                    },
                },
            )
            log_text_mid = (data_dir / "server.log").read_text(encoding="utf-8")
            for forbidden in ("ModuleNotFoundError", "ImportError", "No module named", "FileNotFoundError"):
                if forbidden in log_text_mid:
                    raise RuntimeError(f"Bundled LiteLLM runtime hit missing dependency ({forbidden}):\n{log_text_mid}")
            if litellm_conv.get("result_kind") != "internal_failure":
                raise RuntimeError(f"Expected connection failure for unreachable api_base, got: {litellm_conv}")
            print("[OK] bundled LiteLLM imported and executed without missing modules/data")

            # 8. 同一ポート二重起動が終了コード 2 で拒否されること
            dup = subprocess.run(
                [str(exe_path)],
                cwd=str(other_cwd),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
            )
            if dup.returncode != 2:
                raise RuntimeError(
                    f"Expected duplicate bind exit code 2, got {dup.returncode}.\n"
                    f"stdout:\n{dup.stdout}\nstderr:\n{dup.stderr}"
                )
            print("[OK] duplicate port bind rejected with exit code 2")

            # 9. グレースフルシャットダウン
            if os.name == "nt":
                process.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                process.send_signal(signal.SIGTERM)
            stdout, stderr = process.communicate(timeout=20)
            if process.returncode != 0:
                raise RuntimeError(
                    f"Expected clean shutdown exit code 0, got {process.returncode}.\n"
                    f"stdout:\n{stdout}\nstderr:\n{stderr}"
                )
            log_text = (data_dir / "server.log").read_text(encoding="utf-8")
            if "shutdown complete" not in log_text:
                raise RuntimeError(f"Missing 'shutdown complete' in server.log:\n{log_text}")
            print("[OK] graceful shutdown completed cleanly")

            # 10. コンソール非表示 + stdin EOF 監視によるグレースフルシャットダウン
            stdin_env = dict(env)
            stdin_env["OTOMEKAIRO_SHUTDOWN_ON_STDIN_EOF"] = "1"
            stdin_creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            stdin_process = subprocess.Popen(
                [str(exe_path)],
                cwd=str(other_cwd),
                env=stdin_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=stdin_creationflags,
            )
            try:
                _wait_until_ready(base_url, stdin_process)
                assert stdin_process.stdin is not None
                stdin_process.stdin.close()
                stdin_stdout, stdin_stderr = stdin_process.communicate(timeout=20)
                if stdin_process.returncode != 0:
                    raise RuntimeError(
                        f"Expected clean stdin-EOF shutdown exit code 0, got {stdin_process.returncode}.\n"
                        f"stdout:\n{stdin_stdout}\nstderr:\n{stdin_stderr}"
                    )
            finally:
                if stdin_process.poll() is None:
                    stdin_process.kill()
                    stdin_process.wait(timeout=10)
            log_text_after_stdin = (data_dir / "server.log").read_text(encoding="utf-8")
            if "shutdown requested by stdin_eof" not in log_text_after_stdin:
                raise RuntimeError(f"Missing 'shutdown requested by stdin_eof' in server.log:\n{log_text_after_stdin}")
            if log_text_after_stdin.count("shutdown complete") < 2:
                raise RuntimeError(f"Missing second 'shutdown complete' in server.log:\n{log_text_after_stdin}")
            print("[OK] stdin-EOF graceful shutdown with CREATE_NO_WINDOW completed cleanly")
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10)


def main() -> int:
    parser = argparse.ArgumentParser(description="Smoke test the built Windows portable OtomeKairo.exe.")
    parser.add_argument(
        "--source",
        type=Path,
        default=DEFAULT_SOURCE_DIR,
        help=f"Directory containing OtomeKairo.exe (default: {DEFAULT_SOURCE_DIR})",
    )
    args = parser.parse_args()
    run_smoke(args.source.resolve())
    print("ALL WINDOWS PORTABLE EXE SMOKE CHECKS PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
