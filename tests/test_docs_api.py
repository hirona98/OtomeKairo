import unittest

from otomekairo.defaults import build_default_state
from otomekairo.service.common import ServiceError
from otomekairo.service.config.mixin import ServiceConfigMixin
from otomekairo.service.docs import ServiceDocsMixin


class DummyStore:
    def __init__(self) -> None:
        self.state = build_default_state()
        self.state["console_access_token"] = "token"

    def read_state(self) -> dict:
        return dict(self.state)


class DummyService(ServiceDocsMixin, ServiceConfigMixin):
    def __init__(self) -> None:
        self.store = DummyStore()


class DocsApiTests(unittest.TestCase):
    def test_server_identity_uses_running_code_api_version(self) -> None:
        service = DummyService()
        service.store.state["api_version"] = "0.3.0"

        identity = service.read_server_identity()

        self.assertEqual(identity["api_version"], "0.11.0")

    def test_docs_requires_token(self) -> None:
        service = DummyService()

        with self.assertRaises(ServiceError) as raised:
            service.get_docs(None)

        self.assertEqual(raised.exception.error_code, "invalid_token")

    def test_docs_returns_selected_console_sections(self) -> None:
        service = DummyService()

        response = service.get_docs("token")

        self.assertEqual(response["document_set_id"], "console_docs")
        self.assertEqual(response["format"], "plain_text")
        self.assertEqual([section["section_id"] for section in response["sections"]], ["wake"])
        self.assertIn("POST {BASE_URL}/api/wake", response["sections"][0]["body_text"])
        self.assertNotIn("body_markdown", response["sections"][0])
        joined = "\n".join(section["body_text"] for section in response["sections"])
        self.assertIn("POST {BASE_URL}/api/bootstrap/acquire-console-access-token", joined)
        self.assertNotIn("tok_", joined)
        self.assertNotIn("API_KEY", joined)
        self.assertNotIn("CocoroNotify", joined)
        self.assertNotIn("cocoro-box", joined)
        self.assertNotIn("/tmp/", joined)


if __name__ == "__main__":
    unittest.main()
