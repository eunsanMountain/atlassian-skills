from __future__ import annotations

import json
import re
from typing import Any

from pydantic import BaseModel

from atlassian_skills.core.errors import _VISIBLY_ESCAPED_CODEPOINTS

# Characters `json.dumps(ensure_ascii=False)` leaves raw but a terminal acts on: DEL and
# C1 controls, directional controls, and U+2028/U+2029. They can only occur inside JSON
# strings, so writing them as `\uXXXX` keeps the document valid and its values equal.
_DISPLAY_CONTROLS_RE = re.compile(
    r"[\x7f-\x9f" + "".join(rf"\u{codepoint:04x}" for codepoint in sorted(_VISIBLY_ESCAPED_CODEPOINTS)) + "]"
)


def _escape_display_controls(text: str) -> str:
    return _DISPLAY_CONTROLS_RE.sub(lambda match: f"\\u{ord(match.group()):04x}", text)


def format_json(data: Any) -> str:
    """Return a minified JSON string.

    - pydantic BaseModel → model_dump_json()
    - list of pydantic models → serialize each item
    - dict / list / scalar → json.dumps
    """
    if isinstance(data, BaseModel):
        return _escape_display_controls(data.model_dump_json(exclude_none=True))
    if isinstance(data, list) and data and isinstance(data[0], BaseModel):
        items = [json.loads(item.model_dump_json(exclude_none=True)) for item in data]
        return _escape_display_controls(json.dumps(items, ensure_ascii=False, separators=(",", ":")))
    return _escape_display_controls(json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str))
