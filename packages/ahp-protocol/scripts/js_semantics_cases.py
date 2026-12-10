"""Adversarial cases the fixture corpus cannot express.

Every case here targets one of the two defect classes the audit named:
undefined-vs-null on an unconditional spread, and `===` vs `==` on an id lookup.
"""

from __future__ import annotations

import json
import sys
from typing import Any

CASES: list[dict[str, Any]] = []


def case(name: str, reducer: str, initial: Any, actions: list[dict[str, Any]]) -> None:
    CASES.append({"name": name, "reducer": reducer, "initial": initial, "actions": actions})


# ── terminal: unconditional spread, explicit null vs absent ──────────────────

_TERM = {"claim": {"kind": "session"}, "content": [], "title": "bash", "cols": 80, "rows": 24}

case("term/title=null", "terminal", _TERM, [{"type": "terminal/titleChanged", "title": None}])
case("term/title-absent", "terminal", _TERM, [{"type": "terminal/titleChanged"}])
case("term/claim=null", "terminal", _TERM, [{"type": "terminal/claimed", "claim": None}])
case("term/claim-absent", "terminal", _TERM, [{"type": "terminal/claimed"}])
case("term/resize=null", "terminal", _TERM, [{"type": "terminal/resized", "cols": None}])
case("term/resize-absent", "terminal", _TERM, [{"type": "terminal/resized"}])
case("term/cwd=null", "terminal", _TERM, [{"type": "terminal/cwdChanged", "cwd": None}])
case(
    "term/exit=null",
    "terminal",
    {**_TERM, "exitCode": 3},
    [{"type": "terminal/exited", "exitCode": None}],
)
case("term/exit-absent", "terminal", {**_TERM, "exitCode": 3}, [{"type": "terminal/exited"}])
case(
    "term/commandExecuted-absent-fields",
    "terminal",
    _TERM,
    [{"type": "terminal/commandExecuted"}],
)
case(
    "term/commandExecuted-null-fields",
    "terminal",
    _TERM,
    [
        {
            "type": "terminal/commandExecuted",
            "commandId": None,
            "commandLine": None,
            "timestamp": None,
        }
    ],
)

# commandId matching is `===`: absent id vs explicit null must not match.
case(
    "term/finish-null-id-vs-absent-part",
    "terminal",
    {
        **_TERM,
        "content": [{"type": "command", "commandLine": "a", "output": "", "isComplete": False}],
    },
    [{"type": "terminal/commandFinished", "commandId": None, "exitCode": 9}],
)
case(
    "term/finish-object-id",
    "terminal",
    {
        **_TERM,
        "content": [
            {
                "type": "command",
                "commandId": {"a": 1},
                "commandLine": "a",
                "output": "",
                "isComplete": False,
            }
        ],
    },
    [{"type": "terminal/commandFinished", "commandId": {"a": 1}, "exitCode": 0}],
)
case(
    "term/finish-absent-both",
    "terminal",
    {
        **_TERM,
        "content": [{"type": "command", "commandLine": "a", "output": "", "isComplete": False}],
    },
    [{"type": "terminal/commandFinished", "exitCode": 7}],
)
case(
    "term/finish-no-exit-clears",
    "terminal",
    {
        **_TERM,
        "content": [
            {
                "type": "command",
                "commandId": "c1",
                "commandLine": "a",
                "output": "",
                "isComplete": False,
                "exitCode": 4,
                "durationMs": 12,
            }
        ],
    },
    [{"type": "terminal/commandFinished", "commandId": "c1"}],
)

# terminal/data: JS `+` stringifies whatever it is handed.
case(
    "term/data-number",
    "terminal",
    {**_TERM, "content": [{"type": "unclassified", "value": "x"}]},
    [{"type": "terminal/data", "data": 5}],
)
case(
    "term/data-null",
    "terminal",
    {**_TERM, "content": [{"type": "unclassified", "value": "x"}]},
    [{"type": "terminal/data", "data": None}],
)
case(
    "term/data-absent",
    "terminal",
    {**_TERM, "content": [{"type": "unclassified", "value": "x"}]},
    [{"type": "terminal/data"}],
)
case("term/data-into-empty", "terminal", _TERM, [{"type": "terminal/data", "data": "hi"}])
case(
    "term/data-tail-no-isComplete",
    "terminal",
    {**_TERM, "content": [{"type": "command", "commandId": "c", "output": "o"}]},
    [{"type": "terminal/data", "data": "!"}],
)

# ── changeset ────────────────────────────────────────────────────────────────

case(
    "cs/review-null-id-vs-absent",
    "changeset",
    {"status": "ready", "files": [{"edit": {}}, {"id": "a", "edit": {}}]},
    [{"type": "changeset/filesReviewChanged", "files": [None], "reviewed": True}],
)
case(
    "cs/review-string-not-array",
    "changeset",
    {"status": "ready", "files": [{"id": "a", "edit": {}}]},
    [{"type": "changeset/filesReviewChanged", "files": "a", "reviewed": True}],
)
case(
    "cs/review-reviewed-absent",
    "changeset",
    {"status": "ready", "files": [{"id": "a", "edit": {}, "reviewed": None}]},
    [{"type": "changeset/filesReviewChanged", "files": ["a"]}],
)
case(
    "cs/remove-null-fileId",
    "changeset",
    {"status": "ready", "files": [{"edit": 1}, {"id": "a"}]},
    [{"type": "changeset/fileRemoved", "fileId": None}],
)
case(
    "cs/remove-absent-fileId",
    "changeset",
    {"status": "ready", "files": [{"id": None}, {"id": "a"}]},
    [{"type": "changeset/fileRemoved"}],
)
case(
    "cs/remove-bool-vs-zero",
    "changeset",
    {"status": "ready", "files": [{"id": 0}]},
    [{"type": "changeset/fileRemoved", "fileId": False}],
)
case(
    "cs/fileSet-object-id",
    "changeset",
    {"status": "ready", "files": [{"id": {"k": 1}, "v": "old"}]},
    [{"type": "changeset/fileSet", "file": {"id": {"k": 1}, "v": "new"}}],
)
case(
    "cs/opStatus-null-id",
    "changeset",
    {"status": "ready", "files": [], "operations": [{"label": "x"}]},
    [{"type": "changeset/operationStatusChanged", "operationId": None, "status": "running"}],
)

# ── annotations ──────────────────────────────────────────────────────────────

case(
    "ann/removed-null-id-vs-absent",
    "annotations",
    {"annotations": [{"turnId": "t", "resource": "file:///a", "resolved": False, "entries": []}]},
    [{"type": "annotations/removed", "annotationId": None}],
)
case(
    "ann/removed-absent-id",
    "annotations",
    {"annotations": [{"id": None, "entries": []}, {"id": "real", "entries": []}]},
    [{"type": "annotations/removed"}],
)
case(
    "ann/removed-true-vs-one",
    "annotations",
    {"annotations": [{"id": 1, "entries": []}, {"id": "real", "entries": []}]},
    [{"type": "annotations/removed", "annotationId": True}],
)
case(
    "ann/set-object-id-never-matches",
    "annotations",
    {"annotations": [{"id": {"k": "v"}, "entries": [{"id": "e", "text": "keep"}]}]},
    [{"type": "annotations/set", "annotation": {"id": {"k": "v"}, "entries": []}}],
)
case(
    "ann/primitive-member-participates",
    "annotations",
    {"annotations": ["nope", {"id": "a1", "entries": []}]},
    [{"type": "annotations/removed"}],
)
case(
    "ann/entryRemoved-null-entryId",
    "annotations",
    {"annotations": [{"id": "a", "entries": [{"text": "no id"}, {"id": "e", "text": "x"}]}]},
    [{"type": "annotations/entryRemoved", "annotationId": "a", "entryId": None}],
)
case(
    "ann/updated-null-is-written",
    "annotations",
    {"annotations": [{"id": "a", "origin": {"session": "s"}, "entries": []}]},
    [{"type": "annotations/updated", "annotationId": "a", "origin": None}],
)
# `turnId` stopped being copied in 0.9.0 (`origin` replaced it): a peer still
# sending one must not rewrite anything.
case(
    "ann/updated-legacy-turnId-ignored",
    "annotations",
    {"annotations": [{"id": "a", "origin": {"session": "s"}, "entries": []}]},
    [{"type": "annotations/updated", "annotationId": "a", "turnId": "t9"}],
)

# ── session (the pre-existing helpers) ───────────────────────────────────────

_SESSION = {
    "provider": "p",
    "title": "T",
    "status": 1,
    "lifecycle": "ready",
    "activeClients": [],
    "chats": [],
}

case("sess/title=null", "session", _SESSION, [{"type": "session/titleChanged", "title": None}])
case("sess/title-absent", "session", _SESSION, [{"type": "session/titleChanged"}])
case(
    "sess/activity=null",
    "session",
    {**_SESSION, "activity": "thinking"},
    [{"type": "session/activityChanged", "activity": None}],
)
case(
    "sess/defaultChat=null",
    "session",
    {**_SESSION, "defaultChat": "c"},
    [{"type": "session/defaultChatChanged", "defaultChat": None}],
)
case(
    "sess/meta=null",
    "session",
    {**_SESSION, "_meta": {"a": 1}},
    [{"type": "session/metaChanged", "_meta": None}],
)
case(
    "sess/chatRemoved-null",
    "session",
    {**_SESSION, "chats": [{"resource": None}, {"resource": "c1"}]},
    [{"type": "session/chatRemoved", "chat": None}],
)
case(
    "sess/activeClientRemoved-absent",
    "session",
    {**_SESSION, "activeClients": [{"clientId": None}, {"clientId": "c1"}]},
    [{"type": "session/activeClientRemoved"}],
)
case(
    "sess/inputNeededRemoved-bool",
    "session",
    {**_SESSION, "inputNeeded": [{"id": 1}, {"id": "x"}]},
    [{"type": "session/inputNeededRemoved", "id": True}],
)

# ── session: 0.8.0 branches ──────────────────────────────────────────────────
#
# `workingDirectoryReplaced` is two `indexOf`s and a `!==` filter: an absent
# replacement becomes a null array element, and `true` never matches `1`.
# `applyCustomizationEnablement` reads `enablement` unguarded -- only the
# non-throwing shapes can be asked of the oracle.

_DIRS = {**_SESSION, "workingDirectories": ["a", "b", "c"]}

case(
    "sess/workingDirectoryReplaced-absent-replacement",
    "session",
    _DIRS,
    [{"type": "session/workingDirectoryReplaced", "directory": "b"}],
)
case(
    "sess/workingDirectoryReplaced-null-replacement-dedupes",
    "session",
    {**_SESSION, "workingDirectories": ["a", None, "b"]},
    [{"type": "session/workingDirectoryReplaced", "directory": "b", "replacement": None}],
)
case(
    "sess/workingDirectoryReplaced-bool-vs-int",
    "session",
    {**_SESSION, "workingDirectories": [1, "b", True]},
    [{"type": "session/workingDirectoryReplaced", "directory": "b", "replacement": True}],
)
case(
    "sess/workingDirectoryReplaced-self",
    "session",
    {**_SESSION, "workingDirectories": ["a", "b", "a"]},
    [{"type": "session/workingDirectoryReplaced", "directory": "a", "replacement": "a"}],
)

_CUSTOMIZATIONS = {
    **_SESSION,
    "customizations": [
        {"type": "plugin", "id": "p", "enablement": [{"kind": "global", "enabled": False}]},
        {
            "type": "directory",
            "id": "d",
            "enabled": False,
            "children": [{"type": "agent", "id": "k"}],
        },
    ],
}

case(
    "sess/customizationToggled-plugin-empty-clears",
    "session",
    _CUSTOMIZATIONS,
    [{"type": "session/customizationToggled", "id": "p", "enablement": []}],
)
case(
    "sess/customizationToggled-plugin-string-spreads",
    "session",
    _CUSTOMIZATIONS,
    [{"type": "session/customizationToggled", "id": "p", "enablement": "ab"}],
)
case(
    "sess/customizationToggled-plugin-number-clears",
    "session",
    _CUSTOMIZATIONS,
    [{"type": "session/customizationToggled", "id": "p", "enablement": 3}],
)
case(
    "sess/customizationToggled-directory-null-first-defaults-true",
    "session",
    _CUSTOMIZATIONS,
    [{"type": "session/customizationToggled", "id": "d", "enablement": [None]}],
)
case(
    "sess/customizationToggled-child-null-enabled-defaults-true",
    "session",
    _CUSTOMIZATIONS,
    [
        {
            "type": "session/customizationToggled",
            "id": "k",
            "enablement": [{"kind": "session", "enabled": None}],
        }
    ],
)
case(
    "sess/customizationToggled-child-object-index",
    "session",
    _CUSTOMIZATIONS,
    [
        {
            "type": "session/customizationToggled",
            "id": "k",
            "enablement": {"0": {"kind": "global", "enabled": False}},
        }
    ],
)

# A client-execution entry does not raise InputNeeded; any other kind -- or a
# kind-less entry -- still does.
case(
    "sess/inputNeededSet-client-execution-only",
    "session",
    {**_SESSION, "status": 8},
    [
        {
            "type": "session/inputNeededSet",
            "request": {"id": "r", "kind": "toolClientExecution"},
        }
    ],
)
case(
    "sess/inputNeededSet-kindless-raises",
    "session",
    {**_SESSION, "status": 8},
    [{"type": "session/inputNeededSet", "request": {"id": "r"}}],
)

# ── chat: strict ids, spread-of-anything answers, truthiness gates ───────────
#
# Each case pins one hazard the review found ported wrong once: `===` on
# peer-controlled ids (bool-vs-int, structurally-equal objects), the JS
# object-spread of a non-object (`{...'ab'}` has index keys, `{...42}` is
# empty), the null image of an `undefined` array element under
# JSON.stringify, and `if (action.approved)` being ToBoolean, not `is None`.

_CHAT = {"turns": [], "status": 1, "modifiedAt": "1970-01-01T00:00:00.000Z"}


def _chat_tool_call(status: str, **extra: Any) -> dict[str, Any]:
    return {
        "activeTurn": {
            "id": "t1",
            "startedAt": "1970-01-01T00:00:00.000Z",
            "message": {"text": "hi", "origin": {"kind": "user"}},
            "responseParts": [
                {
                    "kind": "toolCall",
                    "toolCall": {
                        "toolCallId": "c1",
                        "status": status,
                        "invocationMessage": "running",
                        "toolInput": '{"arg": 1}',
                        **extra,
                    },
                }
            ],
        },
        **_CHAT,
    }


# turns.findIndex(t => t.id === action.turnId): true === 1 is false in JS,
# True == 1 is True in Python -- the no-op must survive the port.
case(
    "chat/truncated-true-vs-1",
    "chat",
    {**_CHAT, "turns": [{"id": 1, "startedAt": "1970-01-01T00:00:00.000Z"}]},
    [{"type": "chat/truncated", "turnId": True}],
)
# filter(m => m.id !== action.id): object identity, so a structurally-equal
# id parsed from a different frame removes nothing.
case(
    "chat/pendingMessageRemoved-object-id",
    "chat",
    {
        **_CHAT,
        "queuedMessages": [{"id": {"a": 1}, "message": {"text": "m", "origin": {"kind": "user"}}}],
    },
    [{"type": "chat/pendingMessageRemoved", "id": {"a": 1}}],
)
# One absent append pins the null image; a second in the SAME process would
# no-op upstream (`includes` finds the in-memory `undefined`) but append again
# here, because our state never holds the sentinel -- a documented divergence,
# pinned by a unit test rather than by this oracle. The explicit-null case has
# no such split: both sides store null and dedupe on it.
case(
    "chat/workingDirectorySet-absent-appends-null-image",
    "chat",
    _CHAT,
    [{"type": "chat/workingDirectorySet"}],
)
case(
    "chat/workingDirectorySet-null-dedupes-against-parsed-null",
    "chat",
    {**_CHAT, "workingDirectories": [None]},
    [{"type": "chat/workingDirectorySet", "directory": None}],
)
# {...(part.request.answers ?? {}), ...(action.answers ?? {})} over a string
# yields index keys; over a number it yields {} and the answers key drops.
case(
    "chat/inputCompleted-string-answers",
    "chat",
    {
        **_CHAT,
        "activeTurn": {
            "id": "t1",
            "startedAt": "1970-01-01T00:00:00.000Z",
            "message": {"text": "hi", "origin": {"kind": "user"}},
            "responseParts": [{"kind": "inputRequest", "request": {"id": "r1", "questions": []}}],
        },
    },
    [{"type": "chat/inputCompleted", "requestId": "r1", "response": "accept", "answers": "ab"}],
)
case(
    "chat/inputCompleted-number-answers",
    "chat",
    {
        **_CHAT,
        "activeTurn": {
            "id": "t1",
            "startedAt": "1970-01-01T00:00:00.000Z",
            "message": {"text": "hi", "origin": {"kind": "user"}},
            "responseParts": [{"kind": "inputRequest", "request": {"id": "r1", "questions": []}}],
        },
    },
    [{"type": "chat/inputCompleted", "requestId": "r1", "response": "accept", "answers": 42}],
)
# `if (action.approved)` is ToBoolean: {} approves, and the call runs.
case(
    "chat/toolCallConfirmed-approved-empty-object",
    "chat",
    _chat_tool_call("pending-confirmation"),
    [
        {
            "type": "chat/toolCallConfirmed",
            "turnId": "t1",
            "toolCallId": "c1",
            "approved": {},
            "confirmed": "user",
        }
    ],
)
# refineToolCallContributor: `if (!next)` keeps the existing contributor for
# every falsy replacement, '' included -- not only for null/absent.
case(
    "chat/toolCallReady-empty-contributor",
    "chat",
    _chat_tool_call("streaming", contributor={"kind": "mcpServer", "serverName": "srv"}),
    [
        {
            "type": "chat/toolCallReady",
            "turnId": "t1",
            "toolCallId": "c1",
            "contributor": "",
            "confirmed": "not-needed",
        }
    ],
)

# ── 0.9.0: automation channels ───────────────────────────────────────────────

_CATALOGUE = {"entries": [{"resource": None, "name": "nul"}, {"resource": "ahp-automation:/a"}]}

case(
    "auto/removed-absent-vs-null-resource",
    "automation",
    _CATALOGUE,
    [{"type": "automation/removed"}],
)
case(
    "auto/removed-null-resource",
    "automation",
    _CATALOGUE,
    [{"type": "automation/removed", "resource": None}],
)
case(
    "auto/set-object-resource-never-matches",
    "automation",
    {"entries": [{"resource": {"k": 1}, "v": "old"}]},
    [{"type": "automation/set", "automation": {"resource": {"k": 1}, "v": "new"}}],
)

_RUN = {
    "resource": "ahp-automation-run:/r",
    "automation": "ahp-automation:/a",
    "origin": {"kind": "manual"},
    "lifecycle": "running",
    "sessions": ["ahp-session:/1"],
    "primarySession": "ahp-session:/1",
}

case(
    "run/primarySession-null-is-stored",
    "automationRun",
    _RUN,
    [{"type": "automationRun/primarySessionChanged", "primarySession": None}],
)
case(
    "run/primarySession-absent-deletes",
    "automationRun",
    _RUN,
    [{"type": "automationRun/primarySessionChanged"}],
)
case(
    "run/sessionSet-absent-appends-null-image",
    "automationRun",
    _RUN,
    [{"type": "automationRun/sessionSet"}],
)
case(
    "run/sessionRemoved-primary-is-cleared",
    "automationRun",
    _RUN,
    [{"type": "automationRun/sessionRemoved", "session": "ahp-session:/1"}],
)
case(
    "run/lifecycle-absent-drops-key",
    "automationRun",
    _RUN,
    [{"type": "automationRun/lifecycleChanged"}],
)

# ── 0.9.0: chat turn errors, resume and derived modifiedAt ───────────────────

_ERRORED: dict[str, Any] = {
    "resource": "ahp-chat:/c",
    "title": "t",
    "status": 2,
    "modifiedAt": "2024-01-01T00:00:01.000Z",
    "turns": [
        {
            "id": "t1",
            "message": {"text": "hi"},
            "responseParts": [
                {"kind": "markdown", "id": "m", "content": "partial"},
                {
                    "kind": "error",
                    "error": {"errorType": "x", "message": "boom"},
                    "resumable": True,
                },
            ],
            "state": "error",
            "duration": 5,
        }
    ],
}

# No `startedAt` on the turn: the reopened one takes the chat's `modifiedAt`.
case(
    "chat/turnResume-without-startedAt",
    "chat",
    _ERRORED,
    [{"type": "chat/turnResume", "turnId": "t1"}],
)
# `resumable === true` -- the string "true" is not enough.
case(
    "chat/turnResume-resumable-string-is-not-true",
    "chat",
    {
        **_ERRORED,
        "turns": [
            {
                **_ERRORED["turns"][0],
                "responseParts": [{"kind": "error", "error": {}, "resumable": "true"}],
            }
        ],
    },
    [{"type": "chat/turnResume", "turnId": "t1"}],
)
case(
    "chat/turnResume-bool-vs-int-id",
    "chat",
    {**_ERRORED, "turns": [{**_ERRORED["turns"][0], "id": 1}]},
    [{"type": "chat/turnResume", "turnId": True}],
)

_ACTIVE = {
    "resource": "ahp-chat:/c",
    "title": "t",
    "status": 8,
    "modifiedAt": "2024-01-01T00:00:00.000Z",
    "turns": [],
    "activeTurn": {
        "id": "t1",
        "startedAt": "2024-01-01T00:00:00.000-05:00",
        "message": {"text": "hi"},
        "responseParts": [],
    },
}

case(
    "chat/turnStarted-absent-startedAt-drops-modifiedAt",
    "chat",
    {**_ACTIVE, "activeTurn": None},
    [{"type": "chat/turnStarted", "turnId": "t2", "message": {"text": "x"}}],
)
case(
    "chat/turnComplete-null-duration-is-zero",
    "chat",
    _ACTIVE,
    [{"type": "chat/turnComplete", "turnId": "t1", "duration": None}],
)
case(
    "chat/turnComplete-fractional-duration-truncates",
    "chat",
    _ACTIVE,
    [{"type": "chat/turnComplete", "turnId": "t1", "duration": 1.9}],
)
case(
    "chat/error-null-part-appends-nothing",
    "chat",
    _ACTIVE,
    [{"type": "chat/error", "turnId": "t1", "duration": 3, "part": None}],
)
case(
    "chat/responsePart-error-kind-dropped",
    "chat",
    _ACTIVE,
    [
        {
            "type": "chat/responsePart",
            "turnId": "t1",
            "part": {"kind": "error", "error": {}, "resumable": True},
        }
    ],
)

# ── 0.9.0: terminal lifecycle ────────────────────────────────────────────────

case(
    "term/exit-keeps-legacy-exitCode",
    "terminal",
    {**_TERM, "lifecycle": {"status": "running"}, "exitCode": 3},
    [{"type": "terminal/exited", "exitCode": 0}],
)

# ── 1.0.0: chat-owned catalogues and status ─────────────────────────────────

case("chat/movable=null", "chat", _CHAT, [{"type": "chat/movableChanged", "movable": None}])
case("chat/movable-absent", "chat", {**_CHAT, "movable": True}, [{"type": "chat/movableChanged"}])
# Destructure-and-re-add on truthiness: `[]` keeps an empty catalogue, null clears.
_WITH_CATALOGUES = {**_CHAT, "changesets": [{"resource": "c"}], "canvases": [{"resource": "v"}]}
case(
    "chat/changesets=null",
    "chat",
    _WITH_CATALOGUES,
    [{"type": "chat/changesetsChanged", "changesets": None}],
)
case(
    "chat/changesets=[]",
    "chat",
    _WITH_CATALOGUES,
    [{"type": "chat/changesetsChanged", "changesets": []}],
)
case("chat/canvases-absent", "chat", _WITH_CATALOGUES, [{"type": "chat/canvasesChanged"}])
case(
    "chat/canvases=[]",
    "chat",
    _WITH_CATALOGUES,
    [{"type": "chat/canvasesChanged", "canvases": []}],
)
# `set ? status | flag : status & ~flag` -- JS truthiness, and an absent status.
case("chat/isRead=[]", "chat", _CHAT, [{"type": "chat/isReadChanged", "isRead": []}])
case(
    "chat/isRead=0", "chat", {**_CHAT, "status": 33}, [{"type": "chat/isReadChanged", "isRead": 0}]
)
case(
    "chat/isArchived-no-status",
    "chat",
    {"turns": []},
    [{"type": "chat/isArchivedChanged", "isArchived": True}],
)
# Background work is keyed with `===`: `true` is not `1`, absent matches absent.
_WORK = {**_CHAT, "backgroundWork": [{"id": 1, "kind": "shell"}, {"kind": "subagent"}]}
case(
    "chat/backgroundWorkSet-true-vs-1",
    "chat",
    _WORK,
    [{"type": "chat/backgroundWorkSet", "work": {"id": True, "kind": "shell"}}],
)
case(
    "chat/backgroundWorkSet-replaces-1",
    "chat",
    _WORK,
    [{"type": "chat/backgroundWorkSet", "work": {"id": 1, "kind": "subagent"}}],
)
case(
    "chat/backgroundWorkRemoved-null-vs-absent",
    "chat",
    _WORK,
    [{"type": "chat/backgroundWorkRemoved", "id": None}],
)
case(
    "chat/backgroundWorkRemoved-absent-matches-absent",
    "chat",
    _WORK,
    [{"type": "chat/backgroundWorkRemoved"}],
)

# ── 1.0.0: session chat order and MCP backgrounding ──────────────────────────

# A Map keyed by resource is SameValueZero: `1` and `"1"` are different chats.
_ORDERED = {**_SESSION, "chats": [{"resource": 1, "title": "n"}, {"resource": "1", "title": "s"}]}
case(
    "sess/chatsReordered-1-vs-'1'",
    "session",
    _ORDERED,
    [{"type": "session/chatsReordered", "chats": ["1", 1]}],
)
case(
    "sess/chatsReordered-true-is-unknown",
    "session",
    _ORDERED,
    [{"type": "session/chatsReordered", "chats": ["1", True]}],
)
case(
    "sess/chatsReordered-duplicate",
    "session",
    _ORDERED,
    [{"type": "session/chatsReordered", "chats": [1, 1]}],
)
_STARTING = {
    **_SESSION,
    "customizations": [
        {"type": "mcpServer", "id": "a", "state": {"kind": "starting", "blocking": 1}},
        {"type": "mcpServer", "id": "b", "state": {"kind": "starting", "blocking": []}},
        {"type": "mcpServer", "id": "c", "state": {"kind": "starting", "blocking": 0}},
        {"type": "mcpServer", "id": "d", "state": {"kind": "running", "blocking": True}},
    ],
}
for _id in "abcd":
    case(
        f"sess/mcpServerBackgroundRequested-{_id}",
        "session",
        _STARTING,
        [{"type": "session/mcpServerBackgroundRequested", "id": _id}],
    )

# ── 1.0.0: canvas ────────────────────────────────────────────────────────────

case(
    "canvas/stateChanged=null",
    "canvas",
    {"instanceId": "i", "extensionId": "e", "canvasId": "c", "url": "https://example.com"},
    [{"type": "canvas/stateChanged", "canvas": None}],
)

# ── 1.1.0: one pending list for both kinds, and per-chat config ──────────────

_PENDING = {"text": "m", "origin": {"kind": "user"}}


def _pending(identifier: Any, *kind: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {"id": identifier, "message": _PENDING}
    if kind:
        entry["kind"] = kind[0]
    return entry


# `{ id, kind: action.kind, message }`: an absent kind is dropped, a null one kept.
case(
    "chat/pendingMessageSet-steering-appends-and-mirrors",
    "chat",
    {**_CHAT, "queuedMessages": [_pending("q1")]},
    [{"type": "chat/pendingMessageSet", "kind": "steering", "id": "s1", "message": _PENDING}],
)
case(
    "chat/pendingMessageSet-kind-absent",
    "chat",
    _CHAT,
    [{"type": "chat/pendingMessageSet", "id": "q1", "message": _PENDING}],
)
case(
    "chat/pendingMessageSet-kind-null",
    "chat",
    _CHAT,
    [{"type": "chat/pendingMessageSet", "kind": None, "id": "q1", "message": _PENDING}],
)
# Re-set as queued, the mirror is assigned `undefined`: the key goes, not null.
case(
    "chat/pendingMessageSet-requeue-clears-mirror",
    "chat",
    {
        **_CHAT,
        "steeringMessage": _pending("s1", "steering"),
        "queuedMessages": [_pending("s1", "steering")],
    },
    [{"type": "chat/pendingMessageSet", "kind": "queued", "id": "s1", "message": _PENDING}],
)
# `null?.id === undefined` is true for an id-less action, so a null mirror goes.
case(
    "chat/pendingMessageSet-null-mirror-absent-id",
    "chat",
    {**_CHAT, "steeringMessage": None},
    [{"type": "chat/pendingMessageSet", "kind": "queued", "message": _PENDING}],
)
case(
    "chat/pendingMessageSet-true-vs-1",
    "chat",
    {**_CHAT, "queuedMessages": [_pending(1)]},
    [{"type": "chat/pendingMessageSet", "kind": "queued", "id": True, "message": _PENDING}],
)
case(
    "chat/pendingMessageRemoved-last-drops-key",
    "chat",
    {**_CHAT, "queuedMessages": [_pending("q1")]},
    [{"type": "chat/pendingMessageRemoved", "kind": "queued", "id": "q1"}],
)
# A kindless entry is queued: a steering removal clears the mirror and no more.
case(
    "chat/pendingMessageRemoved-steering-vs-kindless-entry",
    "chat",
    {**_CHAT, "steeringMessage": _pending("x"), "queuedMessages": [_pending("x")]},
    [{"type": "chat/pendingMessageRemoved", "kind": "steering", "id": "x"}],
)
case(
    "chat/pendingMessageRemoved-null-kind-entry-is-queued",
    "chat",
    {**_CHAT, "queuedMessages": [_pending("x", None)]},
    [{"type": "chat/pendingMessageRemoved", "kind": "queued", "id": "x"}],
)
case(
    "chat/pendingMessageRemoved-kind-absent",
    "chat",
    {**_CHAT, "queuedMessages": [_pending("x")]},
    [{"type": "chat/pendingMessageRemoved", "id": "x"}],
)
# `findIndex` + `splice(idx, 1)`: only the first of two equal ids goes.
case(
    "chat/pendingMessageRemoved-first-duplicate-only",
    "chat",
    {
        **_CHAT,
        "queuedMessages": [
            {"id": "d", "message": {"text": "1", "origin": {"kind": "user"}}},
            {"id": "d", "message": {"text": "2", "origin": {"kind": "user"}}},
        ],
    },
    [{"type": "chat/pendingMessageRemoved", "kind": "queued", "id": "d"}],
)
_STARTED = {
    "type": "chat/turnStarted",
    "turnId": "t2",
    "startedAt": "1970-01-01T00:00:01.000Z",
    "message": _PENDING,
}
# `queuedMessageId !== undefined`: "" consumes now, and so does an explicit null.
case(
    "chat/turnStarted-empty-queued-id",
    "chat",
    {**_CHAT, "queuedMessages": [_pending(""), _pending("q")]},
    [{**_STARTED, "queuedMessageId": ""}],
)
case(
    "chat/turnStarted-null-queued-id",
    "chat",
    {**_CHAT, "steeringMessage": _pending(None, "steering"), "queuedMessages": []},
    [{**_STARTED, "queuedMessageId": None}],
)
case(
    "chat/turnStarted-consumes-mirror",
    "chat",
    {
        **_CHAT,
        "steeringMessage": _pending("s1", "steering"),
        "queuedMessages": [_pending("s1", "steering")],
    },
    [{**_STARTED, "queuedMessageId": "s1"}],
)
case(
    "chat/turnStarted-no-queued-id-keeps-empty-list",
    "chat",
    {**_CHAT, "queuedMessages": []},
    [_STARTED],
)
# `{...state.config, values: ...}`: an overlay, merged unless `replace` or none.
case(
    "chat/configChanged-merge-keeps-null-and-siblings",
    "chat",
    {**_CHAT, "config": {"values": {"a": 1, "b": 2}, "extra": True}},
    [{"type": "chat/configChanged", "config": {"b": None, "c": 3}}],
)
case(
    "chat/configChanged-replace",
    "chat",
    {**_CHAT, "config": {"values": {"a": 1}}},
    [{"type": "chat/configChanged", "config": {"c": 3}, "replace": True}],
)
case(
    "chat/configChanged-replace-zero-merges",
    "chat",
    {**_CHAT, "config": {"values": {"a": 1}}},
    [{"type": "chat/configChanged", "config": {"c": 3}, "replace": 0}],
)
case(
    "chat/configChanged-null-config-creates",
    "chat",
    {**_CHAT, "config": None},
    [{"type": "chat/configChanged", "config": {"a": 1}}],
)
case(
    "chat/configChanged-config-absent",
    "chat",
    {**_CHAT, "config": {"values": {"a": 1}}},
    [{"type": "chat/configChanged"}],
)
case(
    "chat/configChanged-values-absent",
    "chat",
    {**_CHAT, "config": {"other": 1}},
    [{"type": "chat/configChanged", "config": {"a": 1}}],
)
case(
    "chat/configChanged-string-config",
    "chat",
    {**_CHAT, "config": {"values": {"a": 1}}},
    [{"type": "chat/configChanged", "config": "ab"}],
)

# ── 1.1.0 absorb: chat/moved, reasoning timing, resultMetadata, chatUpdated ──
_SCHEMA = {"type": "object", "properties": {}}
_MOVED_CFG = {**_CHAT, "provider": "p0", "config": {"schema": {"old": 1}, "values": {"a": 1}}}
case(
    "chat/moved-null-provider-and-schema",
    "chat",
    _MOVED_CFG,
    [{"type": "chat/moved", "session": "s2", "provider": None, "schema": None}],
)
case(
    "chat/moved-null-schema-no-config",
    "chat",
    _CHAT,
    [{"type": "chat/moved", "session": "s2", "schema": None}],
)
case(
    "chat/moved-absent-clears-both",
    "chat",
    _MOVED_CFG,
    [{"type": "chat/moved", "session": "s2"}],
)
case(
    "chat/moved-config-without-values",
    "chat",
    {**_CHAT, "config": {"schema": {"old": 1}}},
    [{"type": "chat/moved", "session": "s2", "provider": "p1", "schema": _SCHEMA}],
)
case(
    "chat/moved-config-without-values-no-schema",
    "chat",
    {**_CHAT, "config": {}},
    [{"type": "chat/moved", "session": "s2"}],
)
case(
    "chat/moved-null-config-with-schema",
    "chat",
    {**_CHAT, "config": None},
    [{"type": "chat/moved", "session": "s2", "schema": _SCHEMA}],
)
case(
    "chat/moved-creates-config",
    "chat",
    _CHAT,
    [{"type": "chat/moved", "session": "s2", "provider": "p1", "schema": _SCHEMA}],
)


def _reasoning_chat(**part: Any) -> dict[str, Any]:
    return {
        **_CHAT,
        "activeTurn": {
            "id": "t1",
            "startedAt": "1970-01-01T00:00:00.000Z",
            "message": {"text": "hi", "origin": {"kind": "user"}},
            "responseParts": [{"kind": "reasoning", "id": "r1", "content": "a", **part}],
        },
    }


def _reasoning(**extra: Any) -> dict[str, Any]:
    return {"type": "chat/reasoning", "turnId": "t1", "partId": "r1", "content": "b", **extra}


case("chat/reasoning-duration-zero", "chat", _reasoning_chat(), [_reasoning(duration=0)])
case("chat/reasoning-duration-null", "chat", _reasoning_chat(), [_reasoning(duration=None)])
case(
    "chat/reasoning-duration-null-over-value",
    "chat",
    _reasoning_chat(duration=5, startedAt="x"),
    [_reasoning(duration=None, startedAt=None)],
)
case(
    "chat/reasoning-timing-absent-keeps",
    "chat",
    _reasoning_chat(duration=5, startedAt="x"),
    [_reasoning()],
)
case(
    "chat/reasoning-timing-overwrites",
    "chat",
    _reasoning_chat(duration=5, startedAt="x"),
    [_reasoning(duration=0, startedAt="y")],
)


def _confirm(approved: bool) -> dict[str, Any]:
    return {
        "type": "chat/toolCallResultConfirmed",
        "turnId": "t1",
        "toolCallId": "c1",
        "approved": approved,
    }


case(
    "chat/toolCallResultConfirmed-result-metadata",
    "chat",
    _chat_tool_call(
        "pending-result-confirmation",
        success=True,
        pastTenseMessage="done",
        resultMetadata={"k": 1},
    ),
    [_confirm(True)],
)
case(
    "chat/toolCallResultConfirmed-result-metadata-null",
    "chat",
    _chat_tool_call(
        "pending-result-confirmation",
        success=True,
        pastTenseMessage="done",
        resultMetadata=None,
    ),
    [_confirm(True)],
)
case(
    "chat/toolCallResultConfirmed-result-metadata-absent",
    "chat",
    _chat_tool_call("pending-result-confirmation", success=True, pastTenseMessage="done"),
    [_confirm(True)],
)
case(
    "chat/toolCallResultConfirmed-denied-drops-result-metadata",
    "chat",
    _chat_tool_call(
        "pending-result-confirmation",
        success=True,
        pastTenseMessage="done",
        resultMetadata={"k": 1},
    ),
    [_confirm(False)],
)
case(
    "sess/chatUpdated-drops-provider",
    "session",
    {**_SESSION, "chats": [{"resource": "c", "title": "n", "provider": "p0"}]},
    [{"type": "session/chatUpdated", "chat": "c", "changes": {"provider": "p1", "title": "m"}}],
)
case(
    "sess/chatUpdated-null-provider-dropped",
    "session",
    {**_SESSION, "chats": [{"resource": "c", "title": "n"}]},
    [{"type": "session/chatUpdated", "chat": "c", "changes": {"provider": None}}],
)

# ── session/customizationToggled reaching MCP-served skills (1.1.0) ─────────
#
# `toggleMcpServerSkill` writes the legacy `enabled` flag whatever the skill's
# own `type`, a direct container child beats a skill with the same id, and the
# first server serving the id wins.


def _server(server_id: str, *skill_ids: Any) -> dict[str, Any]:
    skills = [{"type": "skill", "id": skill_id} for skill_id in skill_ids]
    return {"type": "mcpServer", "id": server_id, "name": server_id, "children": skills}


_MCP_SKILLS = {
    **_SESSION,
    "customizations": [
        {
            "type": "mcpServer",
            "id": "m",
            "name": "m",
            "children": [{"type": "skill", "id": "s1"}, {"type": "plugin", "id": "s2"}],
        },
        _server("empty"),
        {
            "type": "plugin",
            "id": "p",
            "children": [
                _server("pm", "dup"),
                {"type": "skill", "id": "dup"},
                _server("pm2", "s3"),
                _server("pm3", "s3"),
            ],
        },
        _server("n", None),
    ],
}

case(
    "sess/customizationToggled-mcp-skill-null-enabled-defaults-true",
    "session",
    _MCP_SKILLS,
    [
        {
            "type": "session/customizationToggled",
            "id": "s1",
            "enablement": [{"kind": "session", "enabled": None}],
        }
    ],
)
case(
    "sess/customizationToggled-mcp-skill-plugin-typed-gets-enabled",
    "session",
    _MCP_SKILLS,
    [
        {
            "type": "session/customizationToggled",
            "id": "s2",
            "enablement": [{"kind": "session", "enabled": False}],
        }
    ],
)
case(
    "sess/customizationToggled-mcp-skill-empty-enablement-defaults-true",
    "session",
    _MCP_SKILLS,
    [{"type": "session/customizationToggled", "id": "s1", "enablement": []}],
)
case(
    "sess/customizationToggled-direct-child-beats-skill",
    "session",
    _MCP_SKILLS,
    [
        {
            "type": "session/customizationToggled",
            "id": "dup",
            "enablement": [{"kind": "session", "enabled": False}],
        }
    ],
)
case(
    "sess/customizationToggled-first-server-serving-skill-wins",
    "session",
    _MCP_SKILLS,
    [
        {
            "type": "session/customizationToggled",
            "id": "s3",
            "enablement": [{"kind": "session", "enabled": False}],
        }
    ],
)
case(
    "sess/customizationToggled-mcp-skill-null-id",
    "session",
    _MCP_SKILLS,
    [
        {
            "type": "session/customizationToggled",
            "id": None,
            "enablement": [{"kind": "session", "enabled": False}],
        }
    ],
)
case(
    "sess/customizationToggled-mcp-skill-unknown-id-no-op",
    "session",
    _MCP_SKILLS,
    [
        {
            "type": "session/customizationToggled",
            "id": "nope",
            "enablement": [{"kind": "session", "enabled": False}],
        }
    ],
)

# ── deferred turns, model sources and search (1.2.0, unreleased) ────────────


def _turn(turn_id: Any, **extra: Any) -> dict[str, Any]:
    return {"id": turn_id, "message": {"text": "hi"}, "state": "complete", **extra}


def _materialize(*turns: Any) -> list[dict[str, Any]]:
    return [{"type": "chat/turnsMaterialized", "turns": list(turns)}]


_FULL: dict[str, Any] = {"responseParts": []}

# Deliberately ill-typed wire values, so the loop variables take anything.
_sources: Any
_source: Any
_state: Any
_action: Any

for _name, _existing, _incoming in (
    ("last-duplicate-wins", _turn("a", isDeferred=True), [_turn("a", n=1), _turn("a", n=2)]),
    ("truthy-marker-is-deferred", _turn("a", isDeferred={}), [_turn("a", **_FULL)]),
    ("null-marker-is-full", _turn("a", isDeferred=None), [_turn("a", **_FULL)]),
    ("true-id-is-not-one", _turn(True, isDeferred=True), [_turn(1, **_FULL)]),
    ("null-id-matches-null", _turn(None, isDeferred=True), [_turn(None, **_FULL)]),
    (
        "absent-id-is-not-null",
        {"isDeferred": True, "state": "complete"},
        [_turn(None, **_FULL)],
    ),
    ("object-id-never-matches", _turn({}, isDeferred=True), [_turn({}, **_FULL)]),
):
    case(
        f"chat/turnsMaterialized-{_name}",
        "chat",
        {"turns": [_existing]},
        _materialize(*_incoming),
    )

case(
    "chat/turnResume-deferred-with-parts-no-op",
    "chat",
    {
        "turns": [
            {
                **_turn("a"),
                "state": "error",
                "isDeferred": True,
                "responseParts": [{"kind": "error", "resumable": True}],
            }
        ]
    },
    [{"type": "chat/turnResume", "turnId": "a"}],
)

for _name, _sources, _source in (
    ("null-registry", None, {"id": "a"}),
    ("true-id-is-not-one", [{"id": 1}], {"id": True}),
    ("absent-id-matches-absent", [{"displayName": "old"}], {"displayName": "new"}),
    ("absent-id-is-not-null", [{"id": None}], {"displayName": "new"}),
    ("keeps-explicit-null", [{"id": "a", "accountId": "x"}], {"id": "a", "accountId": None}),
):
    case(
        f"root/modelSourceSet-{_name}",
        "root",
        {"agents": [], "modelSources": _sources},
        [{"type": "root/modelSourceSet", "modelSource": _source}],
    )

for _name, _sources, _action in (
    ("null-registry-kept", None, {"modelSourceId": "a"}),
    ("last-one-leaves-empty-list", [{"id": "a"}], {"modelSourceId": "a"}),
    ("absent-id-matches-absent", [{"id": None}, {"displayName": "x"}], {}),
    ("true-id-is-not-one", [{"id": 1}], {"modelSourceId": True}),
):
    case(
        f"root/modelSourceRemoved-{_name}",
        "root",
        {"agents": [], "modelSources": _sources},
        [{"type": "root/modelSourceRemoved", **_action}],
    )

_SEARCH = {
    "query": {"text": "a", "targets": []},
    "results": [{"kind": "session"}],
    "lifecycle": {"status": "pending"},
}

for _name, _state, _action in (
    ("queryChanged-absent-query", _SEARCH, {"type": "search/queryChanged"}),
    ("queryChanged-null-query", _SEARCH, {"type": "search/queryChanged", "query": None}),
    (
        "resultsChanged-truthy-replace",
        _SEARCH,
        {"type": "search/resultsChanged", "replace": [], "results": []},
    ),
    (
        "resultsChanged-null-replace-appends",
        _SEARCH,
        {"type": "search/resultsChanged", "replace": None, "results": [{"kind": "x"}]},
    ),
    (
        "resultsChanged-replace-absent-results",
        _SEARCH,
        {"type": "search/resultsChanged", "replace": True},
    ),
    (
        "resultsChanged-append-keeps-pending",
        _SEARCH,
        {"type": "search/resultsChanged", "results": []},
    ),
    (
        "resultsChanged-replace-keeps-unknown-lifecycle",
        {**_SEARCH, "lifecycle": {"status": "future", "x": None}},
        {"type": "search/resultsChanged", "replace": True, "results": []},
    ),
    ("lifecycleChanged-absent", _SEARCH, {"type": "search/lifecycleChanged"}),
    ("lifecycleChanged-null", _SEARCH, {"type": "search/lifecycleChanged", "lifecycle": None}),
):
    case(f"search/{_name}", "search", _state, [_action])

# ── repository-scoped changesets (1.2.0, unreleased) ────────────────────────
#
# `session/repositoriesChanged` and `chat/repositoriesChanged` destructure the
# key out and re-add it on JS truthiness. Absent and null both CLEAR it ("the
# host doesn't report repositories"), `[]` keeps an empty list ("it has
# none"), and `0` / `""` are falsy in JS too. The list goes in whole: no
# per-entry checks, unknown members survive.
_REPOS = [{"id": "r1", "root": "file:///w/app", "x": None}, {"id": "r2", "root": "file:///w/b"}]
for _scope, _base in (("session", _SESSION), ("chat", _CHAT)):
    _with = {**_base, "repositories": [{"id": "old", "root": "file:///w/old"}]}
    _type = f"{_scope}/repositoriesChanged"
    for _name, _state, _action in (
        ("absent-clears", _with, {"type": _type}),
        ("null-clears", _with, {"type": _type, "repositories": None}),
        ("empty-keeps-empty", _with, {"type": _type, "repositories": []}),
        ("empty-from-none", _base, {"type": _type, "repositories": []}),
        ("zero-clears", _with, {"type": _type, "repositories": 0}),
        ("replaces-whole", _with, {"type": _type, "repositories": _REPOS}),
        ("object-is-truthy", _base, {"type": _type, "repositories": {}}),
    ):
        case(f"{_scope}/repositories-{_name}", _scope, _state, [_action])

if __name__ == "__main__":
    for entry in CASES:
        sys.stdout.write(json.dumps(entry) + "\n")
