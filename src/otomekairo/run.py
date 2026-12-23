from __future__ import annotations

import errno
import os
import re
import shutil
import signal
import ssl
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path

from otomekairo.data_dir import lock_data_dir
from otomekairo.http_server import OtomeKairoHttpServer
from otomekairo.migrations.memory_db import migrate_memory_db_if_needed
from otomekairo.service.app import OtomeKairoService
from otomekairo.service.common import configure_debug_log_file, debug_log
from otomekairo.tls import resolve_or_create_tls_files


def _configure_console_stdio() -> None:
    # Windows の cp932 コンソールでログ内の非 cp932 文字による出力例外を防ぐ。
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _default_base_dir() -> Path:
    # PyInstaller 実行時は exe 配置ディレクトリを基準にし、通常実行時は cwd 基準を維持する。
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path.cwd()


def _resolve_data_dir(base_dir: Path) -> Path:
    configured = os.environ.get("OTOMEKAIRO_DATA_DIR")
    if configured is not None and configured.strip():
        return Path(configured.strip())
    return base_dir / "var" / "otomekairo"


def _port_in_use_hint(host: str, port: int) -> str:
    # bind 失敗時に、誰が掴んでいるかと対処手順をまとめて出す。
    holders: list[str] = []
    if os.name == "nt":
        if shutil.which("netstat"):
            try:
                completed = subprocess.run(
                    ["netstat", "-ano", "-p", "tcp"],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=3,
                )
                for line in completed.stdout.splitlines():
                    if "LISTENING" in line.upper() and re.search(rf":{port}\b", line):
                        holders.append(line.strip())
            except (OSError, subprocess.SubprocessError):
                pass
        holder_text = (
            "\n".join(f"  {line}" for line in holders)
            if holders
            else "  (LISTEN プロセスを特定できませんでした)"
        )
        return (
            f"OtomeKairo server cannot listen on {host}:{port}: address is already in use.\n"
            f"LISTEN holders:\n{holder_text}\n"
            "対処:\n"
            "  1) すでに起動している OtomeKairo を終了する\n"
            "  2) 上記の PID をタスクマネージャーまたは taskkill /PID <PID> /F で終了する\n"
            "  3) 別ポートで起動する: 環境変数 OTOMEKAIRO_PORT=<空きポート> を指定\n"
        )

    if shutil.which("ss"):
        try:
            completed = subprocess.run(
                ["ss", "-tlnp"],
                check=False,
                capture_output=True,
                text=True,
                timeout=3,
            )
            for line in completed.stdout.splitlines():
                if re.search(rf":{port}\b", line):
                    holders.append(line.strip())
        except (OSError, subprocess.SubprocessError):
            pass

    holder_text = "\n".join(f"  {line}" for line in holders) if holders else "  (LISTEN プロセスを特定できませんでした)"
    return (
        f"OtomeKairo server cannot listen on {host}:{port}: address is already in use.\n"
        f"LISTEN holders:\n{holder_text}\n"
        "対処:\n"
        f"  1) ./scripts/free_server_port.sh {port}\n"
        f"  2) それでも残る場合: ./scripts/free_server_port.sh {port} --force\n"
        "  3) WSL2 でプロセスが無いのに失敗する場合: Windows 側で wsl --shutdown\n"
        f"  4) 別ポート: OTOMEKAIRO_PORT=<空きポート> を指定\n"
    )


def _display_url_host(host: str) -> str:
    if host in {"0.0.0.0", "::", ""}:
        return "127.0.0.1"
    return host


def _start_stdin_eof_shutdown_watcher(on_eof: Callable[[], None]) -> threading.Thread:
    # 親プロセス側が stdin パイプを閉じた（通常終了または異常終了）際に終了要求を送る。
    if sys.stdin is None:
        raise RuntimeError("OTOMEKAIRO_SHUTDOWN_ON_STDIN_EOF=1 requires a readable stdin handle.")
    stdin_fd = sys.stdin.fileno()

    def _watch() -> None:
        try:
            while True:
                chunk = os.read(stdin_fd, 1024)
                if not chunk:
                    break
        except (OSError, ValueError):
            pass
        on_eof()

    thread = threading.Thread(
        target=_watch,
        name="otomekairo-stdin-eof-watcher",
        daemon=True,
    )
    thread.start()
    return thread


# メイン
def main() -> None:
    _configure_console_stdio()

    # 環境
    base_dir = _default_base_dir()
    host = os.environ.get("OTOMEKAIRO_HOST", "0.0.0.0")
    port = int(os.environ.get("OTOMEKAIRO_PORT", "55601"))
    root_dir = _resolve_data_dir(base_dir)
    with lock_data_dir(root_dir):
        _run_server(base_dir, root_dir, host, port)


def _run_server(base_dir: Path, root_dir: Path, host: str, port: int) -> None:
    log_max_bytes = int(os.environ.get("OTOMEKAIRO_DEBUG_LOG_MAX_BYTES", str(5 * 1024 * 1024)))
    log_backup_count = int(os.environ.get("OTOMEKAIRO_DEBUG_LOG_BACKUP_COUNT", "3"))
    shutdown_on_stdin_eof = os.environ.get("OTOMEKAIRO_SHUTDOWN_ON_STDIN_EOF") == "1"
    if shutdown_on_stdin_eof and sys.stdin is None:
        raise SystemExit("OTOMEKAIRO_SHUTDOWN_ON_STDIN_EOF=1 requires a readable stdin handle.")

    # TLS解決（未指定時は base_dir/var/dev-tls に自己署名証明書を初回生成）
    try:
        cert_path, key_path, tls_created = resolve_or_create_tls_files(
            cert_file=os.environ.get("OTOMEKAIRO_TLS_CERT_FILE"),
            key_file=os.environ.get("OTOMEKAIRO_TLS_KEY_FILE"),
            default_tls_dir=base_dir / "var" / "dev-tls",
        )
    except (ValueError, OSError, RuntimeError) as exc:
        raise SystemExit(str(exc)) from None

    # ログファイル
    configure_debug_log_file(
        root_dir / "server.log",
        max_bytes=log_max_bytes,
        backup_count=log_backup_count,
    )
    if tls_created:
        debug_log("Run", f"generated self-signed tls cert={cert_path} key={key_path}")

    # TLSコンテキスト
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))

    # サービス
    debug_log("Run", f"starting host={host} port={port} data_dir={root_dir}")
    debug_log("Run", f"tls cert={cert_path} key={key_path}")
    try:
        server = OtomeKairoHttpServer((host, port), tls_context=context)
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            message = _port_in_use_hint(host, port)
            debug_log("Run", message.replace("\n", " | "))
            print(message, file=sys.stderr)
            raise SystemExit(2) from None
        raise

    with server:
        migration_result = migrate_memory_db_if_needed(root_dir)
        if migration_result["migrated"]:
            debug_log(
                "Run",
                f"memory_db migrated from={migration_result['from_version']} to={migration_result['to_version']}",
            )
        server.service = OtomeKairoService(root_dir=root_dir)
        _serve(server, root_dir, shutdown_on_stdin_eof)


def _serve(server: OtomeKairoHttpServer, root_dir: Path, shutdown_on_stdin_eof: bool) -> None:
    service = server.service
    host, port = server.server_address
    # 起動処理
    shutdown_started = threading.Event()
    serve_started = threading.Event()
    shutdown_reason: str | None = None

    def _trigger_shutdown(reason: str) -> None:
        nonlocal shutdown_reason
        if shutdown_started.is_set():
            return
        shutdown_reason = reason
        shutdown_started.set()
        debug_log("Run", f"shutdown requested by {reason}")

        def _stop_server() -> None:
            if serve_started.wait(timeout=5.0):
                server.shutdown()

        threading.Thread(
            target=_stop_server,
            name="otomekairo-shutdown",
            daemon=True,
        ).start()

    def _request_shutdown(signum: int, _frame) -> None:
        signal_name = signal.Signals(signum).name
        _trigger_shutdown(f"signal={signal_name}")

    handled_signals = [signal.SIGTERM]
    if hasattr(signal, "SIGBREAK"):
        handled_signals.append(signal.SIGBREAK)
    previous_handlers = {
        sig: signal.signal(sig, _request_shutdown)
        for sig in handled_signals
    }

    try:
        # 稼働セッション開始（bind 成功後にのみ開始し、重複起動失敗で既存セッションを壊さない）
        service.begin_runtime_session()

        # スケジューラー開始
        service.start_background_memory_postprocess_worker()
        service.start_background_visual_daily_worker()
        service.start_background_autonomous_run_scheduler()
        service.start_background_thinking_scheduler()
        debug_log("Run", "background workers started")

        debug_log("Run", f"listening https://{host}:{port}")
        if sys.stdout is not None:
            ui_url = f"https://{_display_url_host(host)}:{port}/ui/"
            print(
                f"OtomeKairo listening on https://{host}:{port} | Web UI: {ui_url} | Data: {root_dir} (Ctrl+C to stop)",
                flush=True,
            )
        if shutdown_on_stdin_eof:
            _start_stdin_eof_shutdown_watcher(lambda: _trigger_shutdown("stdin_eof"))
        # ループ
        if not shutdown_started.is_set():
            serve_started.set()
            server.serve_forever()
    except KeyboardInterrupt:
        if shutdown_reason is None:
            shutdown_reason = "keyboard_interrupt"
        debug_log("Run", "shutdown requested by keyboard interrupt")
    except Exception:
        if shutdown_reason is None:
            shutdown_reason = "error"
        raise
    finally:
        for sig, previous_handler in previous_handlers.items():
            signal.signal(sig, previous_handler)
        # 終了処理
        debug_log("Run", "shutdown begin")
        service.close_audio_runtime()
        service.close_tts_runtime()
        service.close_event_streams()
        service.close_log_streams()
        service.stop_background_thinking_scheduler()
        service.stop_background_autonomous_run_scheduler()
        service.stop_background_visual_daily_worker()
        service.stop_background_memory_postprocess_worker()
        service.end_runtime_session(reason=shutdown_reason or "normal")
        debug_log("Run", "shutdown complete")


if __name__ == "__main__":
    main()
