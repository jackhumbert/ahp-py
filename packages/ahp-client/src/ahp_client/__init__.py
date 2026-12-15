"""A Python client for the Agent Host Protocol.

The wire types, the seven reducers, version negotiation, the error codes and the
transport abstraction all come from `ahp_protocol`, the layer this shares
with the sibling host. Nothing protocol-shaped is defined here (ADR 0001).

```python
import asyncio
from ahp_client import connect, Delta, ToolCallReady, TurnCompleted


async def main() -> None:
    async with connect("ws://localhost:4321") as client:
        async with await client.create_session(provider="echo", cwd=".") as session:
            async for event in session.prompt("Summarise README.md"):
                match event:
                    case Delta(text=t):
                        print(t, end="", flush=True)
                    case ToolCallReady() as call:
                        call.approve()
                    case TurnCompleted():
                        print()
```
"""

from __future__ import annotations

from ahp_client.api import (
    AgentUpdate,
    ApprovalPolicy,
    Changeset,
    ChangesetFile,
    ChangesetInfo,
    ChangesetOperation,
    Chat,
    ChatMoved,
    ChatWatch,
    Client,
    ClientClaim,
    Delta,
    FileSide,
    InputRequested,
    MessageRedacted,
    PartRedacted,
    Reasoning,
    Reconnected,
    ResponsePartAdded,
    Session,
    SessionClaim,
    Terminal,
    TerminalClaim,
    TerminalClaimed,
    TerminalCleared,
    TerminalCommand,
    TerminalCommandDetected,
    TerminalCommandExecuted,
    TerminalCommandFinished,
    TerminalCwdChanged,
    TerminalEvent,
    TerminalExited,
    TerminalInfo,
    TerminalNotHeld,
    TerminalOutput,
    TerminalRefused,
    TerminalResized,
    TerminalStream,
    TerminalTitleChanged,
    TitleChanged,
    ToolCallCompleted,
    ToolCallContentChanged,
    ToolCallDelta,
    ToolCallReady,
    ToolCallResultReview,
    ToolCallRunning,
    ToolCallStarted,
    ToolInfo,
    TurnCancelled,
    TurnCompleted,
    TurnEvent,
    TurnFailed,
    TurnInProgress,
    TurnStarted,
    TurnStream,
    UnansweredToolCallError,
    UnknownEvent,
    UnknownTerminalEvent,
    Usage,
    approve_all,
    ask,
    auto,
    claim_from_wire,
    connect,
    deny_all,
    describe_claim,
    event_for,
    new_terminal_uri,
    terminal_uris,
    text_range,
)
from ahp_client.client import (
    AhpClient,
    AhpClientError,
    ClientClosed,
    ClientConfig,
    InvalidArgument,
    RequestTimeout,
    RpcError,
    Subscription,
    TransportError,
    is_session_gone,
)
from ahp_client.client.actions import embedded_resource_attachment
from ahp_client.serve.inputs import WaitingEntry

# The one place the version is written. `pyproject.toml` declares `version` as
# dynamic and hatch reads it from this line at build time.
__version__ = "0.1.0"

__all__ = [
    "AgentUpdate",
    "AhpClient",
    "AhpClientError",
    "ApprovalPolicy",
    "Changeset",
    "ChangesetFile",
    "ChangesetInfo",
    "ChangesetOperation",
    "Chat",
    "ChatMoved",
    "ChatWatch",
    "Client",
    "ClientClaim",
    "ClientClosed",
    "ClientConfig",
    "Delta",
    "FileSide",
    "InputRequested",
    "InvalidArgument",
    "MessageRedacted",
    "PartRedacted",
    "Reasoning",
    "Reconnected",
    "RequestTimeout",
    "ResponsePartAdded",
    "RpcError",
    "Session",
    "SessionClaim",
    "Subscription",
    "Terminal",
    "TerminalClaim",
    "TerminalClaimed",
    "TerminalCleared",
    "TerminalCommand",
    "TerminalCommandDetected",
    "TerminalCommandExecuted",
    "TerminalCommandFinished",
    "TerminalCwdChanged",
    "TerminalEvent",
    "TerminalExited",
    "TerminalInfo",
    "TerminalNotHeld",
    "TerminalOutput",
    "TerminalRefused",
    "TerminalResized",
    "TerminalStream",
    "TerminalTitleChanged",
    "TitleChanged",
    "ToolCallCompleted",
    "ToolCallContentChanged",
    "ToolCallDelta",
    "ToolCallReady",
    "ToolCallResultReview",
    "ToolCallRunning",
    "ToolCallStarted",
    "ToolInfo",
    "TransportError",
    "TurnCancelled",
    "TurnCompleted",
    "TurnEvent",
    "TurnFailed",
    "TurnInProgress",
    "TurnStarted",
    "TurnStream",
    "UnansweredToolCallError",
    "UnknownEvent",
    "UnknownTerminalEvent",
    "Usage",
    "WaitingEntry",
    "__version__",
    "approve_all",
    "ask",
    "auto",
    "claim_from_wire",
    "connect",
    "deny_all",
    "describe_claim",
    "embedded_resource_attachment",
    "event_for",
    "is_session_gone",
    "new_terminal_uri",
    "terminal_uris",
    "text_range",
]
