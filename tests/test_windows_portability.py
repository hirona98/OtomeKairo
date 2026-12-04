from __future__ import annotations

import errno
import os
import ssl
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from otomekairo.agent_skills import AgentSkillError, validate_agent_skill_source_definition
from otomekairo.http_server import OtomeKairoHttpServer
from otomekairo.run import _default_base_dir, _resolve_data_dir, _start_stdin_eof_shutdown_watcher
from otomekairo.service.input.wake_reference import ServiceInputWakeReferenceMixin
from otomekairo.tls import resolve_or_create_tls_files


class _DummyWakeReferenceService(ServiceInputWakeReferenceMixin):
    pass


class TlsResolutionTests(unittest.TestCase):
    def test_generates_self_signed_pair_when_env_omitted_and_reuses_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tls_dir = Path(tmp) / "var" / "dev-tls"

            cert_path, key_path, created = resolve_or_create_tls_files(
                cert_file=None,
                key_file=None,
                default_tls_dir=tls_dir,
            )

            self.assertTrue(created)
            self.assertEqual(cert_path, tls_dir / "cert.pem")
            self.assertEqual(key_path, tls_dir / "key.pem")
            self.assertTrue(cert_path.is_file())
            self.assertTrue(key_path.is_file())

            # 生成された証明書が実際に TLS サーバコンテキストへ読み込めること
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))

            cert_bytes = cert_path.read_bytes()
            key_bytes = key_path.read_bytes()

            cert_path2, key_path2, created2 = resolve_or_create_tls_files(
                cert_file=None,
                key_file=None,
                default_tls_dir=tls_dir,
            )

            self.assertFalse(created2)
            self.assertEqual(cert_path2, cert_path)
            self.assertEqual(key_path2, key_path)
            self.assertEqual(cert_path2.read_bytes(), cert_bytes)
            self.assertEqual(key_path2.read_bytes(), key_bytes)

    def test_rejects_partial_env_configuration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tls_dir = Path(tmp) / "var" / "dev-tls"
            with self.assertRaises(ValueError):
                resolve_or_create_tls_files(
                    cert_file=str(tls_dir / "cert.pem"),
                    key_file=None,
                    default_tls_dir=tls_dir,
                )
            with self.assertRaises(ValueError):
                resolve_or_create_tls_files(
                    cert_file=None,
                    key_file=str(tls_dir / "key.pem"),
                    default_tls_dir=tls_dir,
                )

    def test_rejects_missing_explicit_files_without_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tls_dir = Path(tmp) / "var" / "dev-tls"
            with self.assertRaises(FileNotFoundError):
                resolve_or_create_tls_files(
                    cert_file=str(Path(tmp) / "missing-cert.pem"),
                    key_file=str(Path(tmp) / "missing-key.pem"),
                    default_tls_dir=tls_dir,
                )
            self.assertFalse(tls_dir.exists())

    def test_rejects_incomplete_default_pair_without_overwriting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tls_dir = Path(tmp) / "var" / "dev-tls"
            tls_dir.mkdir(parents=True)
            (tls_dir / "cert.pem").write_text("partial", encoding="utf-8")

            with self.assertRaises(RuntimeError):
                resolve_or_create_tls_files(
                    cert_file=None,
                    key_file=None,
                    default_tls_dir=tls_dir,
                )
            self.assertEqual((tls_dir / "cert.pem").read_text(encoding="utf-8"), "partial")
            self.assertFalse((tls_dir / "key.pem").exists())


class RunBaseDirTests(unittest.TestCase):
    def test_uses_executable_parent_when_frozen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_exe = Path(tmp) / "OtomeKairo" / "OtomeKairo.exe"
            fake_exe.parent.mkdir(parents=True)
            fake_exe.write_bytes(b"")
            with patch.object(sys, "frozen", True, create=True), patch.object(sys, "executable", str(fake_exe)):
                base_dir = _default_base_dir()
                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("OTOMEKAIRO_DATA_DIR", None)
                    data_dir = _resolve_data_dir(base_dir)
            self.assertEqual(base_dir, fake_exe.parent.resolve())
            self.assertEqual(data_dir, fake_exe.parent.resolve() / "var" / "otomekairo")


class AgentSkillPathPortabilityTests(unittest.TestCase):
    def test_disabled_source_accepts_posix_and_windows_absolute_paths(self) -> None:
        posix_def = validate_agent_skill_source_definition(
            "posix-src",
            {
                "source_id": "posix-src",
                "enabled": False,
                "root_path": "/opt/elyth-remote-mcp-skills/skills",
            },
        )
        win_def = validate_agent_skill_source_definition(
            "win-src",
            {
                "source_id": "win-src",
                "enabled": False,
                "root_path": r"C:\OtomeKairo\skills",
            },
        )
        self.assertEqual(posix_def["root_path"], "/opt/elyth-remote-mcp-skills/skills")
        self.assertEqual(win_def["root_path"], r"C:\OtomeKairo\skills")

    def test_rejects_relative_path_even_when_disabled(self) -> None:
        for relative in ("skills", "./skills", "../skills", r"C:relative\skills"):
            with self.assertRaises(AgentSkillError) as raised:
                validate_agent_skill_source_definition(
                    "rel-src",
                    {
                        "source_id": "rel-src",
                        "enabled": False,
                        "root_path": relative,
                    },
                )
            self.assertEqual(raised.exception.code, "invalid_agent_skill_source_field")

    def test_enabled_source_requires_native_os_absolute_path(self) -> None:
        non_native = "/opt/elyth-remote-mcp-skills/skills" if os.name == "nt" else r"C:\OtomeKairo\skills"
        with self.assertRaises(AgentSkillError) as raised:
            validate_agent_skill_source_definition(
                "non-native",
                {
                    "source_id": "non-native",
                    "enabled": True,
                    "root_path": non_native,
                },
            )
        self.assertEqual(raised.exception.code, "invalid_agent_skill_source_field")


class WakeReferenceWindowsPathTests(unittest.TestCase):
    def test_reads_local_path_and_file_uri(self) -> None:
        service = _DummyWakeReferenceService()
        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "hello world.txt"
            sample.write_text("wake content", encoding="utf-8")

            raw_local, _, _ = service._read_wake_reference_bytes(str(sample))
            self.assertEqual(raw_local, b"wake content")

            raw_uri, _, _ = service._read_wake_reference_bytes(sample.as_uri())
            self.assertEqual(raw_uri, b"wake content")


class WindowsExclusiveBindTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows exclusive address bind test")
    def test_rejects_duplicate_bind_on_same_port(self) -> None:
        first = OtomeKairoHttpServer(("127.0.0.1", 0), object())
        try:
            port = first.server_address[1]
            with self.assertRaises(OSError) as raised:
                second = OtomeKairoHttpServer(("127.0.0.1", port), object())
                second.server_close()
            self.assertEqual(raised.exception.errno, errno.EADDRINUSE)
        finally:
            first.server_close()


class StdinEofShutdownWatcherTests(unittest.TestCase):
    def test_triggers_callback_only_after_stdin_pipe_closes(self) -> None:
        read_fd, write_fd = os.pipe()
        eof_triggered = threading.Event()

        class _PipeStdin:
            def fileno(self) -> int:
                return read_fd

        try:
            with patch.object(sys, "stdin", _PipeStdin()):
                watcher = _start_stdin_eof_shutdown_watcher(eof_triggered.set)

            os.write(write_fd, b"keepalive\n")
            self.assertFalse(eof_triggered.wait(timeout=0.1))

            os.close(write_fd)
            write_fd = -1
            self.assertTrue(eof_triggered.wait(timeout=2.0))
            watcher.join(timeout=2.0)
            self.assertFalse(watcher.is_alive())
        finally:
            if write_fd >= 0:
                os.close(write_fd)
            os.close(read_fd)

    def test_rejects_missing_stdin_handle(self) -> None:
        with patch.object(sys, "stdin", None):
            with self.assertRaises(RuntimeError):
                _start_stdin_eof_shutdown_watcher(lambda: None)


class LocalAudioPlatformSupportTests(unittest.TestCase):
    def test_windows_defaults_to_cocoro_console_and_reports_unsupported_local_audio(self) -> None:
        from otomekairo.defaults import (
            allowed_audio_output_destinations,
            allowed_microphone_input_sources,
            build_default_state,
            is_local_audio_supported,
        )

        with patch("otomekairo.defaults.os.name", "nt"):
            self.assertFalse(is_local_audio_supported())
            self.assertEqual(allowed_microphone_input_sources(), ("console_microphone", "web_microphone"))
            self.assertEqual(allowed_audio_output_destinations(), ("cocoro_console", "browser"))
            state = build_default_state()
            self.assertEqual(state["microphone_settings"]["input_source"], "console_microphone")
            self.assertEqual(state["audio_output_settings"]["destination"], "cocoro_console")

        with patch("otomekairo.defaults.os.name", "posix"):
            self.assertTrue(is_local_audio_supported())
            self.assertEqual(
                allowed_microphone_input_sources(),
                ("local_microphone", "console_microphone", "web_microphone"),
            )
            self.assertEqual(
                allowed_audio_output_destinations(),
                ("otomekairo", "cocoro_console", "browser"),
            )
            state = build_default_state()
            self.assertEqual(state["microphone_settings"]["input_source"], "local_microphone")
            self.assertEqual(state["audio_output_settings"]["destination"], "otomekairo")


if __name__ == "__main__":
    unittest.main()
