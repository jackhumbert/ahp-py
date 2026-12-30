"""ACP's `elicitation/create` (unstable), put to the user as an AHP input request.

An agent asks the user for structured input with a form: ``requestedSchema``
is a flat JSON Schema object whose properties are each a string, number,
integer, boolean, single-select (a string with ``enum`` or ``oneOf``) or
multi-select (an array whose ``items`` has ``enum`` or ``anyOf``). That is
AHP's `chat/inputRequested` almost field for field, so each property becomes
one `InputQuestion`, its id the property name, and the answer comes back as
``{"action": "accept", "content": {name: value}}``.

Mapping, property -> question:

- ``string`` -> ``text``, with ``minLength``/``maxLength`` as ``min``/``max``,
  ``format`` and ``default``; with ``enum`` or ``oneOf`` -> ``single-select``.
- ``number`` / ``integer`` -> the question kind of the same name, with
  ``minimum``/``maximum``/``default``.
- ``boolean`` -> ``boolean``.
- ``array`` -> ``multi-select``, with ``minItems``/``maxItems``.
- ``title`` is the question's title and ``description`` its message (the
  title, or the property name, when there is none); a name in ``required`` is
  a required question.

The schema's choices are the only answers it allows, so free-form input is
never offered on a select. Only the form mode is advertised (the client
capability is ``{"form": {}}``): a URL elicitation, or a form with a property
of a kind not listed above, is answered ``cancel`` without asking, since the
spec says a client must not render a mode or field it does not understand.

The user's answer -> the response: accepted -> ``accept`` with the answered
properties (one skipped is left out); declined -> ``decline``; dismissed, or
the turn ending first -> ``cancel``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

from ahp_host.provider.base import InputOutcome, InputQuestion, InputRequest

__all__ = ["CANCEL", "CAPABILITIES", "DECLINE", "content_of", "input_request", "response"]

#: The client capability this host advertises: forms only.
CAPABILITIES: Final[dict[str, Any]] = {"form": {}}
CANCEL: Final[dict[str, Any]] = {"action": "cancel"}
DECLINE: Final[dict[str, Any]] = {"action": "decline"}


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _properties(params: Mapping[str, Any]) -> tuple[list[tuple[str, Mapping[str, Any]]], set[str]]:
    schema = params.get("requestedSchema")
    if not isinstance(schema, Mapping):
        return [], set()
    raw = schema.get("properties")
    props = [
        (name, prop)
        for name, prop in (raw.items() if isinstance(raw, Mapping) else ())
        if isinstance(name, str) and name and isinstance(prop, Mapping)
    ]
    required = schema.get("required")
    names = {r for r in required if isinstance(r, str)} if isinstance(required, Sequence) else set()
    return props, names


def _choices(prop: Mapping[str, Any], plain: str, titled: str) -> list[dict[str, Any]] | None:
    """The options of a select: ``plain`` holds bare values, ``titled`` EnumOptions."""
    options: list[dict[str, Any]] = []
    values = prop.get(plain)
    if isinstance(values, Sequence) and not isinstance(values, str):
        options = [{"id": v, "label": v} for v in values if isinstance(v, str) and v]
    entries = prop.get(titled)
    if not options and isinstance(entries, Sequence) and not isinstance(entries, str):
        for entry in entries:
            if not isinstance(entry, Mapping) or not _text(entry.get("const")):
                continue
            option: dict[str, Any] = {
                "id": entry["const"],
                "label": _text(entry.get("title")) or entry["const"],
            }
            if description := _text(entry.get("description")):
                option["description"] = description
            options.append(option)
    return options or None


def _question(name: str, prop: Mapping[str, Any], required: bool) -> InputQuestion | None:
    title, description = _text(prop.get("title")), _text(prop.get("description"))
    message = description or title or name
    extra: dict[str, Any] = {}
    if title and description:
        extra["title"] = title
    if required:
        extra["required"] = True
    kind = prop.get("type")
    if kind == "string":
        options = _choices(prop, "enum", "oneOf")
        if options is not None:
            return InputQuestion(
                name, "single-select", message, options, {**extra, "allowFreeformInput": False}
            )
        for key, wire in (("minLength", "min"), ("maxLength", "max")):
            if _number(prop.get(key)):
                extra[wire] = prop[key]
        if fmt := _text(prop.get("format")):
            extra["format"] = fmt
        if isinstance(prop.get("default"), str):
            extra["defaultValue"] = prop["default"]
        return InputQuestion(name, "text", message, extra=extra)
    if kind in ("number", "integer"):
        for key, wire in (("minimum", "min"), ("maximum", "max"), ("default", "defaultValue")):
            if _number(prop.get(key)):
                extra[wire] = prop[key]
        return InputQuestion(name, kind, message, extra=extra)
    if kind == "boolean":
        if isinstance(prop.get("default"), bool):
            extra["defaultValue"] = prop["default"]
        return InputQuestion(name, "boolean", message, extra=extra)
    if kind == "array":
        items = prop.get("items")
        options = _choices(items, "enum", "anyOf") if isinstance(items, Mapping) else None
        if options is None:
            return None
        for key, wire in (("minItems", "min"), ("maxItems", "max")):
            if _number(prop.get(key)):
                extra[wire] = prop[key]
        return InputQuestion(
            name, "multi-select", message, options, {**extra, "allowFreeformInput": False}
        )
    return None


def input_request(params: Mapping[str, Any], key: str | None = None) -> InputRequest | None:
    """The form as one input request, or None if it cannot be shown as asked.

    None for anything but the form mode, a form with no fields, or one with a
    field of a kind this host does not know: asking only part of it would hand
    the agent an answer to a different form.
    """
    if params.get("mode", "form") != "form":
        return None
    props, required = _properties(params)
    questions: list[InputQuestion] = []
    for name, prop in props:
        question = _question(name, prop, name in required)
        if question is None:
            return None
        questions.append(question)
    if not questions:
        return None
    return InputRequest(message=_text(params.get("message")), questions=questions, key=key)


def _value(prop: Mapping[str, Any], answer: Any) -> Any:
    """One `ChatInputAnswer` as the property's value, or None if unanswered."""
    if not isinstance(answer, Mapping) or answer.get("state") != "submitted":
        return None
    value = answer.get("value")
    if not isinstance(value, Mapping):
        return None
    kind, raw = value.get("kind"), value.get("value")
    if kind == "text" and isinstance(raw, str):
        return raw
    if kind == "selected" and isinstance(raw, str) and raw:
        return raw
    if kind == "selected-many" and isinstance(raw, Sequence) and not isinstance(raw, str):
        return [item for item in raw if isinstance(item, str) and item]
    if kind == "boolean" and isinstance(raw, bool):
        return raw
    if kind == "number" and isinstance(raw, int | float) and not isinstance(raw, bool):
        if prop.get("type") == "integer":
            return int(raw) if float(raw).is_integer() else None
        return raw
    return None


def content_of(params: Mapping[str, Any], outcome: InputOutcome) -> dict[str, Any]:
    """Property name -> value, for the questions the user answered."""
    content: dict[str, Any] = {}
    props, _ = _properties(params)
    for name, prop in props:
        value = _value(prop, outcome.answers.get(name))
        if value is not None:
            content[name] = value
    return content


def response(params: Mapping[str, Any], outcome: InputOutcome) -> dict[str, Any]:
    """The `elicitation/create` result for how the user answered."""
    if outcome.accepted:
        return {"action": "accept", "content": content_of(params, outcome)}
    if outcome.response == "decline":
        return dict(DECLINE)
    return dict(CANCEL)
