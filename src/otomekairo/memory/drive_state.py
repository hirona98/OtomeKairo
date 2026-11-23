from __future__ import annotations

from hashlib import sha256
from typing import Any

from otomekairo.memory.utils import stable_json


INTEREST_DRIVE_KIND = "interest"
COMMITMENT_DRIVE_KINDS = ("follow_through", "resume_when_ready")
DRIVE_MAX_ACTIVE = 3


def drive_persona_key(state: dict[str, Any]) -> str:
    persona_id = state["selected_persona_id"]
    persona_prompt = state["personas"][persona_id]["persona_prompt"]
    return sha256(stable_json([persona_id, persona_prompt]).encode()).hexdigest()
