from __future__ import annotations

import threading
import unittest
from copy import deepcopy

from otomekairo.defaults import build_default_state
from otomekairo.service.common import ServiceError
from otomekairo.service.config.mixin import ServiceConfigMixin


class DummyStore:
    def __init__(self) -> None:
        self.state = build_default_state()
        self.state["console_access_token"] = "token"
        self.events: list[dict] = []

    def read_state(self) -> dict:
        return deepcopy(self.state)

    def write_state(self, state: dict) -> None:
        self.state = deepcopy(state)

    def append_events(self, *, events: list[dict]) -> None:
        self.events.extend(deepcopy(events))


class DummyService(ServiceConfigMixin):
    def __init__(self) -> None:
        self._config_update_lock = threading.RLock()
        self.store = DummyStore()
        self.now = "2026-07-27T12:00:00.000001+09:00"

    def _now_iso(self) -> str:
        return self.now


class ConsoleClientConfigApiTests(unittest.TestCase):
    def test_connect_creates_server_owned_defaults(self) -> None:
        service = DummyService()

        response = service.connect_console_client("token", "console-main")

        self.assertEqual(response["client_id"], "console-main")
        self.assertEqual(response["last_connected_at"], service.now)
        self.assertEqual(response["settings"]["client_id"], "console-main")
        self.assertEqual(response["settings"]["process"]["console_api_port"], 55600)
        self.assertEqual(response["settings"]["display"]["output_target"], "desktop")
        self.assertEqual(response["settings"]["display"]["avatar_position_x"], 0.0)
        self.assertEqual(response["settings"]["display"]["avatar_position_y"], 0.0)
        self.assertEqual(
            response["settings"]["avatar_presentations"][0]["model"],
            "default",
        )
        self.assertTrue(
            response["settings"]["avatar_presentations"][0]["shadow_exclusion_enabled"]
        )
        animations = response["settings"]["motion"]["animation_sets"][0]["animations"]
        self.assertEqual(len(animations), 215)
        self.assertEqual(animations[0]["animation_name"], "DT_01_wait_natural_F_001_FBX")

    def test_display_target_is_per_client_and_optional(self) -> None:
        service = DummyService()
        first = service.connect_console_client("token", "console-first")
        service.connect_console_client("token", "console-second")
        settings = deepcopy(first["settings"])
        display = settings["display"]
        display["output_target"] = "elf_mn1"
        service.replace_console_client_editor_state("token", "console-first", settings)
        reconnected = service.connect_console_client("token", "console-first")
        self.assertEqual(reconnected["settings"]["display"], display)
        other = service.get_console_client_editor_state("token", "console-second")
        self.assertEqual(other["settings"]["display"]["output_target"], "desktop")

        del display["output_target"]
        service.patch_console_client_settings("token", "console-first", {"display": display})
        updated = service.patch_console_client_settings(
            "token", "console-first", {"desktop_capture": {"enabled": True}}
        )
        self.assertEqual(updated["settings"]["display"], display)

    def test_display_rejects_unsupported_output_target(self) -> None:
        service = DummyService()
        connected = service.connect_console_client("token", "console-main")
        display = connected["settings"]["display"]
        for value in ("", "other", None, True, []):
            with self.subTest(value=value), self.assertRaises(ServiceError) as raised:
                service.patch_console_client_settings(
                    "token", "console-main", {"display": {**display, "output_target": value}}
                )
            self.assertEqual(raised.exception.error_code, "invalid_console_display_settings")

    def test_elf_mn1_view_is_per_client_and_optional(self) -> None:
        service = DummyService()
        first = service.connect_console_client("token", "console-first")["settings"]
        second = service.connect_console_client("token", "console-second")["settings"]
        display = first["display"]
        view = display["elf_mn1"]
        self.assertEqual(view["background"], "none")
        self.assertEqual(view["zoom"], 100)
        view["avatar"].update(x=30, y=-30, z=15)
        view["camera"].update(x=-0.5, y=12, z=-15)
        for background, zoom in (("living", 75), ("study", 105.5), ("terrace", 200), ("local", 100)):
            view.update(background=background, zoom=zoom)
            service.replace_console_client_editor_state("token", "console-first", first)
            saved = service.connect_console_client("token", "console-first")["settings"]
            self.assertEqual(saved["display"], display)
        other = service.connect_console_client("token", "console-second")["settings"]
        self.assertEqual(other["display"], second["display"])
        del display["elf_mn1"]
        patched = service.patch_console_client_settings("token", "console-first", {"display": display})
        self.assertEqual(patched["settings"]["display"], display)

    def test_invalid_elf_mn1_view_does_not_replace_saved_display(self) -> None:
        service = DummyService()
        display = service.connect_console_client("token", "console-main")["settings"]["display"]
        view = display["elf_mn1"]
        for invalid in (
            None, {}, {**view, "background": "unknown"}, {**view, "other": True},
            {**view, "background": "local", "local": {"path": "desk.glb"}},
            {**view, "zoom": 74}, {**view, "zoom": 201}, {**view, "zoom": float("nan")},
            {**view, "avatar": {"x": 1, "y": 2}}, {**view, "camera": None},
            {**view, "avatar": {**view["avatar"], "y": True}},
            {**view, "camera": {**view["camera"], "z": 15.1}},
            {**view, "camera": {**view["camera"], "x": -31}},
        ):
            with self.subTest(value=invalid), self.assertRaises(ServiceError) as raised:
                service.patch_console_client_settings(
                    "token", "console-main", {"display": {**display, "elf_mn1": invalid}}
                )
            self.assertEqual(raised.exception.error_code, "invalid_console_display_settings")
        saved = service.get_console_client_editor_state("token", "console-main")["settings"]
        self.assertEqual(saved["display"], display)

    def test_last_connected_uses_connect_operation_only(self) -> None:
        service = DummyService()
        service.connect_console_client("token", "console-first")
        service.now = "2026-07-27T12:00:01.000001+09:00"
        second = service.connect_console_client("token", "console-second")

        settings = deepcopy(second["settings"])
        settings["display"]["topmost"] = False
        service.replace_console_client_editor_state("token", "console-second", settings)

        response = service.get_last_connected_console_client_editor_state("token")

        self.assertEqual(response["client_id"], "console-second")
        self.assertEqual(response["last_connected_at"], second["last_connected_at"])
        self.assertFalse(response["settings"]["display"]["topmost"])

    def test_last_connected_fails_before_console_connects(self) -> None:
        service = DummyService()

        with self.assertRaises(ServiceError) as raised:
            service.get_last_connected_console_client_editor_state("token")

        self.assertEqual(
            raised.exception.error_code,
            "console_client_settings_not_found",
        )

    def test_patch_replaces_only_requested_top_level_section(self) -> None:
        service = DummyService()
        original = service.connect_console_client("token", "console-main")
        display = deepcopy(original["settings"]["display"])
        display["topmost"] = False

        response = service.patch_console_client_settings(
            "token",
            "console-main",
            {"display": display},
        )

        self.assertFalse(response["settings"]["display"]["topmost"])
        self.assertEqual(
            response["settings"]["desktop_capture"],
            original["settings"]["desktop_capture"],
        )

    def test_avatar_presentation_rejects_unknown_avatar(self) -> None:
        service = DummyService()
        response = service.connect_console_client("token", "console-main")
        settings = deepcopy(response["settings"])
        settings["avatar_presentations"][0]["avatar_id"] = "avatar:missing"

        with self.assertRaises(ServiceError) as raised:
            service.replace_console_client_editor_state(
                "token",
                "console-main",
                settings,
            )

        self.assertEqual(raised.exception.error_code, "avatar_not_found")

    def test_avatar_presentation_keeps_model_value_opaque(self) -> None:
        service = DummyService()
        response = service.connect_console_client("token", "console-main")
        settings = deepcopy(response["settings"])
        settings["avatar_presentations"][0]["model"] = r"C:\Models\alice.vrm"

        replaced = service.replace_console_client_editor_state(
            "token",
            "console-main",
            settings,
        )

        self.assertEqual(
            replaced["settings"]["avatar_presentations"][0]["model"],
            r"C:\Models\alice.vrm",
        )

    def test_avatar_presentation_rejects_empty_model(self) -> None:
        service = DummyService()
        response = service.connect_console_client("token", "console-main")
        settings = deepcopy(response["settings"])
        settings["avatar_presentations"][0]["model"] = " "

        with self.assertRaises(ServiceError) as raised:
            service.replace_console_client_editor_state(
                "token",
                "console-main",
                settings,
            )

        self.assertEqual(
            raised.exception.error_code,
            "invalid_console_avatar_presentations",
        )

    def test_avatar_presentation_rejects_resource_shape(self) -> None:
        service = DummyService()
        response = service.connect_console_client("token", "console-main")
        settings = deepcopy(response["settings"])
        presentation = settings["avatar_presentations"][0]
        presentation["resource"] = {"kind": "builtin", "name": "default"}
        del presentation["model"]

        with self.assertRaises(ServiceError) as raised:
            service.replace_console_client_editor_state(
                "token",
                "console-main",
                settings,
            )

        self.assertEqual(
            raised.exception.error_code,
            "invalid_console_avatar_presentation_fields",
        )

    def test_avatar_delete_prunes_console_presentation(self) -> None:
        service = DummyService()
        editor = service.get_avatar_speech_editor_state("token")
        second = deepcopy(editor["avatars"][0])
        second["avatar_id"] = "avatar:second"
        second["display_name"] = "2番目"
        editor["avatars"].append(second)
        service.replace_avatar_speech_editor_state("token", editor)
        connected = service.connect_console_client("token", "console-main")
        settings = deepcopy(connected["settings"])
        presentation = deepcopy(settings["avatar_presentations"][0])
        presentation["avatar_id"] = "avatar:second"
        settings["avatar_presentations"].append(presentation)
        service.replace_console_client_editor_state("token", "console-main", settings)

        editor["avatars"] = [editor["avatars"][0]]
        editor["selected_avatar_id"] = editor["avatars"][0]["avatar_id"]
        service.replace_avatar_speech_editor_state("token", editor)

        response = service.get_console_client_editor_state("token", "console-main")
        self.assertEqual(
            [item["avatar_id"] for item in response["settings"]["avatar_presentations"]],
            ["avatar:default"],
        )

    def test_legacy_selected_conversation_display_name_id_is_rejected(self) -> None:
        service = DummyService()

        with self.assertRaises(ServiceError) as raised:
            service.patch_current(
                "token",
                {"selected_conversation_display_name_id": "conversation_display_name:tanaka"},
            )

        self.assertEqual(raised.exception.error_code, "unsupported_current_config_fields")


if __name__ == "__main__":
    unittest.main()
