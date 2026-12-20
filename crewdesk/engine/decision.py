"""Reading the dispatcher's decision out of its reply.

The decision is one JSON object at the very end of the reply, either bare or
inside a fenced code block. Nothing but whitespace may follow it. Anything
else is a malformed decision: the engine never guesses what was meant.
Three backticks inside a JSON string (a brief about a README's code block)
do not end the block.
"""

from __future__ import annotations

import json

from crewdesk.protocol import Decision, ProtocolError, decision_from_json

# Only the end of a reply is searched; a decision is never this long.
_SEARCH_WINDOW = 20000


class DecisionError(ValueError):
    """The reply does not end with a valid decision."""


def _block_body(text: str, opening: int, inner_end: int) -> str:
    """What lies between the fence at ``opening`` and ``inner_end``, without
    a first line that is only a language tag (none, json or jsonc)."""
    body = text[opening + 3:inner_end]
    newline = body.find("\n")
    if newline != -1 and body[:newline].strip().lower() in ("", "json", "jsonc"):
        body = body[newline + 1:]
    return body.strip()


def _opens_block(text: str, opening: int) -> bool:
    """Whether the ``` at ``opening`` reads like the start of a JSON block:
    nothing after it on its line but an optional json or jsonc tag."""
    line_end = text.find("\n", opening + 3)
    rest = text[opening + 3:] if line_end == -1 else text[opening + 3:line_end]
    return rest.strip().lower() in ("", "json", "jsonc")


def _fenced_value(text: str):
    """The JSON value in the code block that ``text`` ends with.

    The opening fence is the nearest ``` before the closing one after which
    the block holds exactly one JSON value. So three backticks inside a JSON
    string (a brief that mentions a ```text block) are passed over, and an
    earlier block never counts: its closing fence and the prose after it
    would be part of the value. Nothing is accepted that is not a whole JSON
    value between an opening fence and the closing one."""
    inner_end = len(text) - 3
    opening = text.rfind("```", 0, inner_end)
    if opening == -1:
        raise DecisionError("the reply ends with ``` but no code block was opened")
    # The nearest fence is always tried; others only near the end.
    limit = inner_end - _SEARCH_WINDOW
    nearest_error = block_error = None
    while True:
        try:
            return json.loads(_block_body(text, opening, inner_end))
        except ValueError as exc:
            nearest_error = nearest_error or exc
            if block_error is None and _opens_block(text, opening):
                block_error = exc
        opening = text.rfind("```", 0, opening)
        if opening == -1 or opening < limit:
            break
    # Report what is wrong inside the block as written (its ```json line),
    # not inside a piece of it cut at backticks in a string.
    raise DecisionError(f"the decision is not valid JSON: {block_error or nearest_error}")


def _trailing_object(text: str) -> str:
    """The JSON object that ``text`` ends with (outermost one)."""
    if not text.endswith("}"):
        raise DecisionError("the reply does not end with a JSON object")
    decoder = json.JSONDecoder()
    start = max(0, len(text) - _SEARCH_WINDOW)
    pos = text.find("{", start)
    while pos != -1:
        try:
            _, end = decoder.raw_decode(text, pos)
        except ValueError:
            pass
        else:
            if end == len(text):
                return text[pos:]
        pos = text.find("{", pos + 1)
    raise DecisionError("the reply ends with '}' but no complete JSON object could be read")


def extract_object(reply: str) -> dict:
    """The JSON object at the very end of ``reply`` (bare or in a fenced
    block), or ``DecisionError``. Also used for the dispatcher's verdict as
    a debate's judge and its proposed split (DESIGN section 19)."""
    text = (reply or "").rstrip()
    if not text:
        raise DecisionError("the reply is empty")
    if text.endswith("```"):
        obj = _fenced_value(text)
    else:
        candidate = _trailing_object(text)
        try:
            obj = json.loads(candidate)
        except ValueError as exc:
            raise DecisionError(f"the decision is not valid JSON: {exc}") from None
    if not isinstance(obj, dict):
        raise DecisionError("the decision must be a JSON object")
    return obj


def extract_decision(reply: str) -> Decision:
    """Parse the decision at the end of ``reply`` or raise ``DecisionError``
    with a message that can be shown to the dispatcher as is."""
    obj = extract_object(reply)
    try:
        return decision_from_json(obj)
    except ProtocolError as exc:
        raise DecisionError(str(exc)) from None

