from __future__ import annotations

from importlib import resources
from typing import Any

from otomekairo.service.common import ServiceError


CONSOLE_DOCS_PACKAGE = "otomekairo.console_docs"
CONSOLE_DOC_SECTIONS = (
    {
        "section_id": "wake",
        "title": "API起床",
        "file_name": "api_wake.txt",
    },
)


class ServiceDocsMixin:
    def get_docs(self, token: str | None) -> dict[str, Any]:
        self._require_token(token)
        sections = []
        for section in CONSOLE_DOC_SECTIONS:
            try:
                body_text = (
                    resources.files(CONSOLE_DOCS_PACKAGE)
                    .joinpath(section["file_name"])
                    .read_text(encoding="utf-8")
                )
            except (FileNotFoundError, ModuleNotFoundError, OSError) as exc:
                raise ServiceError(
                    500,
                    "docs_unavailable",
                    "The selected documentation file is not available.",
                ) from exc
            sections.append(
                {
                    "section_id": section["section_id"],
                    "title": section["title"],
                    "body_text": body_text,
                }
            )

        return {
            "document_set_id": "console_docs",
            "title": "OtomeKairo Docs",
            "format": "plain_text",
            "sections": sections,
        }
