from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from otomekairo.defaults import (
    build_default_periodic_thought_topics,
    build_default_state,
)
from otomekairo.service.common import debug_log


CONFIG_DB_FILE_NAME = "config.db"
CURRENT_CONFIG_DB_VERSION = 22
SUPPORTED_CONFIG_DB_VERSIONS = {0, CURRENT_CONFIG_DB_VERSION}


class ConfigStore:
    def __init__(self, root_dir: Path) -> None:
        # パス群
        self.root_dir = root_dir
        self.config_db_path = root_dir / CONFIG_DB_FILE_NAME

        # 初期化
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self._initialize_config_db()

    def read_state(self) -> dict[str, Any]:
        # 設定DBから既存 service shape の state を組み立てる。
        with self._config_db() as conn:
            # 全SELECTを同じsnapshotに固定し、選択値と定義の世代を揃える。
            conn.execute("BEGIN")
            identity = conn.execute(
                """
                SELECT server_id, server_display_name, api_version, console_access_token
                FROM server_identity
                WHERE id = 1
                """
            ).fetchone()
            current = conn.execute(
                """
                SELECT
                    selected_persona_id,
                    selected_memory_set_id,
                    selected_model_preset_id,
                    pre_send_check_model_preset_id,
                    selected_avatar_id,
                    thinking_speech_level,
                    wake_policy_json,
                    periodic_thought_topics_json,
                    audio_output_settings_json,
                    microphone_settings_json,
                    environment_settings_json
                FROM current_config
                WHERE id = 1
                """
            ).fetchone()
            if identity is None or current is None:
                raise RuntimeError("config.db is missing required singleton rows.")
            return {
                "server_id": identity["server_id"],
                "server_display_name": identity["server_display_name"],
                "api_version": identity["api_version"],
                "console_access_token": identity["console_access_token"],
                "selected_persona_id": current["selected_persona_id"],
                "selected_memory_set_id": current["selected_memory_set_id"],
                "selected_model_preset_id": current["selected_model_preset_id"],
                "pre_send_check_model_preset_id": current[
                    "pre_send_check_model_preset_id"
                ],
                "selected_avatar_id": current["selected_avatar_id"],
                "thinking_speech_level": current[
                    "thinking_speech_level"
                ],
                "wake_policy": json.loads(current["wake_policy_json"]),
                "periodic_thought_topics": json.loads(current["periodic_thought_topics_json"]),
                "audio_output_settings": json.loads(
                    current["audio_output_settings_json"]
                ),
                "microphone_settings": json.loads(current["microphone_settings_json"]),
                "environment_settings": json.loads(current["environment_settings_json"]),
                "personas": self._read_payload_table(conn, "personas", "persona_id"),
                "memory_sets": self._read_payload_table(conn, "memory_sets", "memory_set_id"),
                "model_presets": self._read_payload_table(conn, "model_presets", "model_preset_id"),
                "avatars": self._read_payload_table(conn, "avatars", "avatar_id"),
                "camera_sources": self._read_payload_table(conn, "camera_sources", "vision_source_id"),
                "mcp_servers": self._read_payload_table(conn, "mcp_servers", "mcp_server_id"),
                "agent_skill_sources": self._read_payload_table(
                    conn,
                    "agent_skill_sources",
                    "source_id",
                ),
                "desktop_capture_settings": self._read_desktop_capture_settings(conn),
                "console_client_settings": self._read_console_client_settings(conn),
            }

    def write_state(self, state: dict[str, Any]) -> None:
        # 設定 state 全体を単一 transaction で置き換える。
        with self._config_db() as conn:
            self._write_state(conn, state)

    def _initialize_config_db(self) -> None:
        # 現行 schema 以外は受け付けない。WAL mode は初期化時に一度だけ設定する。
        conn = self._open_config_db(enable_wal=True)
        try:
            with conn:
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if version not in SUPPORTED_CONFIG_DB_VERSIONS:
                    debug_log("Store", f"config_db unsupported_schema user_version={version}", level="ERROR")
                    raise RuntimeError(
                        f"Unsupported config.db schema version: {version}. "
                        f"Expected {CURRENT_CONFIG_DB_VERSION}."
                    )

                self._apply_current_schema(conn)
                if version == 0:
                    state = build_default_state()
                    self._write_state(conn, state)
                    conn.execute(f"PRAGMA user_version = {CURRENT_CONFIG_DB_VERSION}")
                    debug_log("Store", f"config_db initialized user_version={CURRENT_CONFIG_DB_VERSION}")
                else:
                    debug_log("Store", f"config_db schema ready user_version={version}")
        finally:
            conn.close()

    def _open_config_db(self, *, enable_wal: bool = False) -> sqlite3.Connection:
        # 接続
        conn = sqlite3.connect(self.config_db_path)
        conn.row_factory = sqlite3.Row

        # pragma群
        conn.execute("PRAGMA foreign_keys = ON")
        if enable_wal:
            conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    @contextmanager
    def _config_db(self) -> sqlite3.Connection:
        # 接続ライフサイクル
        conn = self._open_config_db()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _apply_current_schema(self, conn: sqlite3.Connection) -> None:
        # 設定DB schema 全体
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS server_identity (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                server_id TEXT NOT NULL,
                server_display_name TEXT NOT NULL,
                api_version TEXT NOT NULL,
                console_access_token TEXT
            );

            CREATE TABLE IF NOT EXISTS current_config (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                selected_persona_id TEXT NOT NULL,
                selected_memory_set_id TEXT NOT NULL,
                selected_model_preset_id TEXT NOT NULL,
                pre_send_check_model_preset_id TEXT NOT NULL,
                selected_avatar_id TEXT NOT NULL,
                thinking_speech_level INTEGER NOT NULL DEFAULT 5,
                wake_policy_json TEXT NOT NULL,
                periodic_thought_topics_json TEXT NOT NULL,
                audio_output_settings_json TEXT NOT NULL,
                microphone_settings_json TEXT NOT NULL,
                environment_settings_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS personas (
                persona_id TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS memory_sets (
                memory_set_id TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS model_presets (
                model_preset_id TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS avatars (
                avatar_id TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS camera_sources (
                vision_source_id TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS mcp_servers (
                mcp_server_id TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS agent_skill_sources (
                source_id TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS console_client_settings (
                client_id TEXT PRIMARY KEY,
                last_connected_at TEXT,
                payload_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS desktop_capture_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                payload_json TEXT NOT NULL
            );
            """
        )

    def _write_state(self, conn: sqlite3.Connection, state: dict[str, Any]) -> None:
        conn.execute("DELETE FROM server_identity")
        conn.execute("DELETE FROM current_config")
        for table_name in (
            "personas",
            "memory_sets",
            "model_presets",
            "avatars",
            "camera_sources",
            "mcp_servers",
            "agent_skill_sources",
            "console_client_settings",
        ):
            conn.execute(f"DELETE FROM {table_name}")

        conn.execute(
            """
            INSERT INTO server_identity (
                id, server_id, server_display_name, api_version, console_access_token
            )
            VALUES (1, ?, ?, ?, ?)
            """,
            (
                state["server_id"],
                state["server_display_name"],
                state["api_version"],
                state.get("console_access_token"),
            ),
        )
        conn.execute(
            """
            INSERT INTO current_config (
                id,
                selected_persona_id,
                selected_memory_set_id,
                selected_model_preset_id,
                pre_send_check_model_preset_id,
                selected_avatar_id,
                thinking_speech_level,
                wake_policy_json,
                periodic_thought_topics_json,
                audio_output_settings_json,
                microphone_settings_json,
                environment_settings_json
            )
            VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                state["selected_persona_id"],
                state["selected_memory_set_id"],
                state["selected_model_preset_id"],
                state["pre_send_check_model_preset_id"],
                state["selected_avatar_id"],
                state["thinking_speech_level"],
                self._to_json(state["wake_policy"]),
                self._to_json(state.get("periodic_thought_topics") or build_default_periodic_thought_topics()),
                self._to_json(state["audio_output_settings"]),
                self._to_json(state["microphone_settings"]),
                self._to_json(state["environment_settings"]),
            ),
        )
        self._write_payload_table(conn, "personas", "persona_id", state["personas"])
        self._write_payload_table(conn, "memory_sets", "memory_set_id", state["memory_sets"])
        self._write_payload_table(conn, "model_presets", "model_preset_id", state["model_presets"])
        self._write_payload_table(conn, "avatars", "avatar_id", state["avatars"])
        self._write_payload_table(conn, "camera_sources", "vision_source_id", state.get("camera_sources", {}))
        self._write_payload_table(conn, "mcp_servers", "mcp_server_id", state.get("mcp_servers", {}))
        self._write_payload_table(
            conn,
            "agent_skill_sources",
            "source_id",
            state.get("agent_skill_sources", {}),
        )
        self._write_desktop_capture_settings(conn, state["desktop_capture_settings"])
        self._write_console_client_settings(conn, state.get("console_client_settings", {}))

    def _read_payload_table(self, conn: sqlite3.Connection, table_name: str, id_column: str) -> dict[str, dict[str, Any]]:
        rows = conn.execute(
            f"""
            SELECT {id_column}, payload_json
            FROM {table_name}
            ORDER BY {id_column} ASC
            """
        ).fetchall()
        return {
            row[id_column]: json.loads(row["payload_json"])
            for row in rows
        }

    def _write_payload_table(
        self,
        conn: sqlite3.Connection,
        table_name: str,
        id_column: str,
        entries: dict[str, dict[str, Any]],
    ) -> None:
        for entry_id, payload in entries.items():
            conn.execute(
                f"""
                INSERT INTO {table_name} ({id_column}, payload_json)
                VALUES (?, ?)
                """,
                (entry_id, self._to_json(payload)),
            )

    def _read_desktop_capture_settings(self, conn: sqlite3.Connection) -> dict[str, Any]:
        row = conn.execute(
            """
            SELECT payload_json
            FROM desktop_capture_settings
            WHERE id = 1
            """
        ).fetchone()
        if row is None:
            raise RuntimeError("config.db is missing desktop capture settings.")
        payload = json.loads(row["payload_json"])
        if not isinstance(payload, dict):
            raise RuntimeError("config.db has invalid desktop capture settings.")
        return payload

    def _write_desktop_capture_settings(
        self,
        conn: sqlite3.Connection,
        definition: dict[str, Any],
    ) -> None:
        conn.execute("DELETE FROM desktop_capture_settings")
        conn.execute(
            """
            INSERT INTO desktop_capture_settings (id, payload_json)
            VALUES (1, ?)
            """,
            (self._to_json(definition),),
        )

    def _read_console_client_settings(self, conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT client_id, last_connected_at, payload_json
            FROM console_client_settings
            ORDER BY client_id ASC
            """
        ).fetchall()
        return {
            row["client_id"]: {
                "last_connected_at": row["last_connected_at"],
                "settings": json.loads(row["payload_json"]),
            }
            for row in rows
        }

    def _write_console_client_settings(
        self,
        conn: sqlite3.Connection,
        entries: dict[str, dict[str, Any]],
    ) -> None:
        for client_id, entry in entries.items():
            conn.execute(
                """
                INSERT INTO console_client_settings (
                    client_id,
                    last_connected_at,
                    payload_json
                )
                VALUES (?, ?, ?)
                """,
                (
                    client_id,
                    entry.get("last_connected_at"),
                    self._to_json(entry["settings"]),
                ),
            )

    def _to_json(self, payload: Any) -> str:
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)
