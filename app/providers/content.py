"""Helpers for message content, images and tool calls, shared by the providers."""

import json
import re
import uuid
from typing import List, Tuple

# Gemini attaches a signature to each tool call and wants it back on the next
# turn. OpenAI's format has nowhere to put it, but clients return the call id
# unchanged, so it travels there.
_SIGNATURE = "__sig__"

_DATA_URL = re.compile(r"^data:(image/(?:png|jpeg|gif|webp));base64,([A-Za-z0-9+/]+={0,2})$")


def parse_data_url(url: str) -> Tuple[str, str]:
    """Return (media type, base64 data) of an inline image."""
    match = _DATA_URL.match(url)
    if not match:
        raise ValueError(
            "Images must be base64 data URLs (png, jpeg, gif or webp). "
            "The gateway does not download image links."
        )
    return match.group(1), match.group(2)


def text_of(content) -> str:
    """The text in a message's content, whether it is a string or a list of parts."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    return "\n".join(part.text for part in content if part.type == "text")


def images_of(content) -> list:
    if content is None or isinstance(content, str):
        return []
    return [part for part in content if part.type == "image_url"]


def uses_tools(request) -> bool:
    return bool(request.tools) or any(m.tool_calls or m.role == "tool" for m in request.messages)


def new_call_id() -> str:
    return f"call_{uuid.uuid4().hex[:24]}"


def pack_signature(call_id: str, signature: str) -> str:
    if not signature:
        return call_id
    return call_id + _SIGNATURE + signature.replace("+", "-").replace("/", "_").rstrip("=")


def unpack_signature(call_id: str) -> str:
    _, _, packed = call_id.partition(_SIGNATURE)
    if not packed:
        return ""
    return packed.replace("-", "+").replace("_", "/") + "=" * (-len(packed) % 4)


def wire_id(call_id: str) -> str:
    """A call id every provider accepts."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", call_id.partition(_SIGNATURE)[0])


def arguments_of(call) -> dict:
    return json.loads(call.function.arguments or "{}")


def choice_name(tool_choice) -> str:
    """The function named by a tool_choice object."""
    return tool_choice["function"]["name"]


def turns(messages) -> List[Tuple[str, list]]:
    """
    Group messages for APIs that have no "tool" role: results of parallel calls,
    and any user message right after them, form one user turn.
    """
    grouped: List[Tuple[str, list]] = []
    for message in messages:
        if message.role == "system":
            continue
        role = "user" if message.role == "tool" else message.role
        previous = grouped[-1] if grouped else None
        if previous and role == "user" and previous[0] == "user" and previous[1][-1].role == "tool":
            previous[1].append(message)
        else:
            grouped.append((role, [message]))
    return grouped
