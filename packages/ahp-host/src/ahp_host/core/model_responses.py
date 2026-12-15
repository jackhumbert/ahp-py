"""Model responses (``ext-model-responses``): one-off model calls, one private channel each.

A client names an ``x-model-response:`` channel in ``x-createModelResponse``,
subscribes to it, and reads the response as the provider streams it. The host
keeps three promises here, each of which the rest of the host would break by
accident:

* **Private.** Only the creating connection can subscribe, and only its
  ``unsubscribe`` (or its disconnect) cancels the call.
* **Nothing kept.** The channel is registered with the sequencer as a *private*
  channel, which keeps no replay log, and it is never persisted or resumed by
  ``reconnect``. Releasing it drops the state with the content.
* **Ordered admission.** The command reserves the URI synchronously, in the order
  the requests arrived, before any other work; a ``subscribe`` that arrives first
  waits (a bounded time) for the command, and one that arrives while the command
  is still validating waits for its result. The provider call starts once the
  creating connection's subscription is in place.

The routing is by the registry in this module, not by the URI's scheme, with one
exception: a ``subscribe`` for a URI nobody has reserved yet is recognised by the
extension's own scheme so that it can wait for the command (the scheme is fixed by
the extension, unlike a session's client-chosen URI).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import Any, Final

from ahp_protocol import errors
from ahp_protocol.ext.model_responses import (
    LIFECYCLE_COMPLETED,
    LIFECYCLE_FAILED,
    TOOL_MODE_NONE,
    TYPE_DELTA,
    TYPE_LIFECYCLE_CHANGED,
    TYPE_PART,
    TYPE_REASONING,
    initial_model_response_state,
    model_response_reducer,
)
from ahp_protocol.types import AHP_ERROR_CODES

from ahp_host.core.connection import Connection
from ahp_host.core.sequencer import Sequencer
from ahp_host.provider.base import ModelResponseRequest, RunsModelResponses

__all__ = ["REDUCER_NAME", "ModelResponses"]

_log = logging.getLogger(__name__)

#: What `Sequencer.reducer_of` reports for a model response channel.
REDUCER_NAME: Final = "x-model-response"

#: ``ErrorInfo.errorType`` for a provider that raised. Hosts MAY send other values.
#: Seconds a refused command's reservation is remembered, for a pipelined subscribe.
_REFUSAL_GRACE: Final = 1.0
_PROVIDER_ERROR: Final = "providerError"
_INVALID_TOOL_CALL: Final = "invalidToolCall"


class _Response:
    """One reserved model response."""

    def __init__(self, uri: str, owner: Connection) -> None:
        self.uri = uri
        self.owner = owner
        self.provider: RunsModelResponses | None = None
        self.request: ModelResponseRequest | None = None
        #: Set once the command finished validating (or failed: see `error`).
        self.ready = asyncio.Event()
        self.error: errors.AhpError | None = None
        self.subscribed = False
        self.released = False
        self.task: asyncio.Task[None] | None = None
        self.idle: asyncio.TimerHandle | None = None


class _Sink:
    """The `ModelResponseSink` a provider writes one response through."""

    def __init__(self, owner: ModelResponses, response: _Response) -> None:
        self._owner = owner
        self._response = response
        self._part_ids: set[str] = set()
        self.finished = False

    def _live(self) -> bool:
        return not self.finished and not self._response.released

    async def _send(self, action: Mapping[str, Any]) -> None:
        await self._owner.sequencer.publish(self._response.uri, action)

    async def part(self, part: Mapping[str, Any]) -> None:
        if not self._live():
            return
        kind = part.get("kind")
        if kind == "toolCall":
            call = part.get("toolCall")
            name = call.get("toolName") if isinstance(call, Mapping) else None
            request = self._response.request
            known = {t.get("name") for t in request.tools} if request is not None else set()
            mode_none = request is not None and request.tool_mode == TOOL_MODE_NONE
            if mode_none or name not in known:
                await self.fail(
                    {
                        "errorType": _INVALID_TOOL_CALL,
                        "message": f"The model called a tool the request does not offer: {name}",
                    }
                )
                return
        else:
            part_id = part.get("id")
            if not isinstance(part_id, str):
                raise ValueError("a part needs a string id")
            if part_id in self._part_ids:
                raise ValueError(f"duplicate part id {part_id!r}")
            self._part_ids.add(part_id)
        await self._send({"type": TYPE_PART, "part": dict(part)})

    async def text_delta(self, part_id: str, content: str) -> None:
        if self._live():
            await self._send({"type": TYPE_DELTA, "partId": part_id, "content": content})

    async def reasoning_delta(
        self,
        part_id: str,
        content: str,
        *,
        started_at: str | None = None,
        duration: int | None = None,
    ) -> None:
        if not self._live():
            return
        action: dict[str, Any] = {"type": TYPE_REASONING, "partId": part_id, "content": content}
        if started_at is not None:
            action["startedAt"] = started_at
        if duration is not None:
            action["duration"] = duration
        await self._send(action)

    async def complete(
        self,
        reason: str = "endTurn",
        *,
        usage: Mapping[str, Any] | None = None,
        continuation: str | None = None,
    ) -> None:
        if not self._live():
            return
        self.finished = True
        lifecycle: dict[str, Any] = {"status": LIFECYCLE_COMPLETED, "reason": reason}
        if usage is not None:
            lifecycle["usage"] = dict(usage)
        if continuation is not None:
            lifecycle["continuation"] = continuation
        await self._send({"type": TYPE_LIFECYCLE_CHANGED, "lifecycle": lifecycle})

    async def fail(self, error: Mapping[str, Any]) -> None:
        if not self._live():
            return
        self.finished = True
        await self._send(
            {
                "type": TYPE_LIFECYCLE_CHANGED,
                "lifecycle": {"status": LIFECYCLE_FAILED, "error": dict(error)},
            }
        )


class ModelResponses:
    """The registry of live model responses, and the one task each runs on."""

    def __init__(
        self,
        sequencer: Sequencer,
        *,
        subscribe_wait: float = 5.0,
        idle_release: float = 60.0,
    ) -> None:
        self.sequencer = sequencer
        #: How long a `subscribe` for a URI nobody has created waits for the
        #: command before it fails with `NotFound`.
        self.subscribe_wait = subscribe_wait
        #: How long a created response may go unsubscribed before the host
        #: releases it ("a time the host chooses").
        self.idle_release = idle_release
        self._responses: dict[str, _Response] = {}
        self._arrivals: dict[str, list[asyncio.Future[None]]] = {}

    def __len__(self) -> int:
        """Live responses (a refused one lingers briefly, see `_forget`, and is not counted)."""
        return sum(1 for r in self._responses.values() if r.error is None)

    def knows(self, uri: str) -> bool:
        return uri in self._responses

    # ─── the command ─────────────────────────────────────────────────────

    def reserve(self, connection: Connection, uri: str) -> _Response:
        """Take *uri* for *connection*. Synchronous: this is what orders admission."""
        existing = self._responses.get(uri)
        if (existing is not None and existing.error is None) or self.sequencer.has_channel(uri):
            raise errors.AhpError(
                AHP_ERROR_CODES["AlreadyExists"], f"Channel already in use: {uri}"
            )
        response = _Response(uri, connection)
        self._responses[uri] = response
        for waiter in self._arrivals.pop(uri, []):
            if not waiter.done():
                waiter.set_result(None)
        return response

    async def open(
        self,
        response: _Response,
        provider: RunsModelResponses,
        request: ModelResponseRequest,
    ) -> None:
        """Finish admission: run the provider's own check, then create the channel.

        Any failure releases the reservation and is re-raised; a `subscribe`
        that was waiting on it fails with the same error.
        """
        try:
            validate = getattr(provider, "validate_model_response", None)
            if validate is not None:
                await validate(request)
            if response.released:
                return
            response.provider = provider
            response.request = request
            await self.sequencer.register_private_channel(
                response.uri,
                initial_model_response_state(),
                model_response_reducer,
                name=REDUCER_NAME,
            )
        except BaseException as exc:
            if isinstance(exc, errors.AhpError):
                response.error = exc
            else:
                response.error = errors.AhpError(-32603, "The model response could not be created")
            self._forget(response, refused=True)
            raise
        finally:
            response.ready.set()
        if response.released:
            await self.sequencer.drop_channel(response.uri)
            return
        if not response.subscribed:
            response.idle = asyncio.get_running_loop().call_later(
                self.idle_release, self._idle_expired, response
            )

    def fail_reservation(self, response: _Response, error: errors.AhpError) -> None:
        """Release a reservation the command refused before `open`."""
        response.error = error
        self._forget(response, refused=True)
        response.ready.set()

    # ─── subscribe / release ─────────────────────────────────────────────

    async def subscribe(self, connection: Connection, uri: str) -> dict[str, Any]:
        """Subscribe the creating connection; start the provider call. Returns the snapshot."""
        response = self._responses.get(uri)
        if response is None:
            response = await self._await_arrival(uri)
        if response.owner is not connection:
            raise errors.AhpError(-32009, f"Not permitted to observe {uri}")
        await response.ready.wait()
        if response.error is not None:
            raise response.error
        snapshot = await self.sequencer.subscribe(connection, uri)
        if snapshot is None or response.released:
            raise errors.AhpError(AHP_ERROR_CODES["NotFound"], f"No such model response: {uri}")
        if not response.subscribed:
            response.subscribed = True
            if response.idle is not None:
                response.idle.cancel()
                response.idle = None
            # Created here but first run after the caller has queued the
            # subscribe response, so no action can precede the snapshot.
            response.task = asyncio.create_task(self._run(response))
        return snapshot

    async def _await_arrival(self, uri: str) -> _Response:
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        waiters = self._arrivals.setdefault(uri, [])
        waiters.append(future)
        try:
            await asyncio.wait_for(future, self.subscribe_wait)
        except TimeoutError:
            raise errors.AhpError(
                AHP_ERROR_CODES["NotFound"],
                f"No such model response: {uri} (x-createModelResponse not received)",
            ) from None
        finally:
            if future in waiters:
                waiters.remove(future)
            if not waiters:
                self._arrivals.pop(uri, None)
        return self._responses[uri]

    async def release(self, uri: str, connection: Connection | None = None) -> None:
        """Cancel and forget a response (the owner's `unsubscribe`, or a disconnect)."""
        response = self._responses.get(uri)
        if response is None or (connection is not None and response.owner is not connection):
            return
        self._forget(response)
        await self.sequencer.drop_channel(uri)

    async def release_connection(self, connection: Connection) -> None:
        for uri in [u for u, r in self._responses.items() if r.owner is connection]:
            await self.release(uri, connection)

    async def aclose(self) -> None:
        for uri in list(self._responses):
            await self.release(uri)

    def _forget(self, response: _Response, *, refused: bool = False) -> None:
        """Release *response*.

        A *refused* command stays in the registry, marked with its error, for a
        moment: a `subscribe` pipelined behind it is scheduled before the command
        has even finished, and must fail with the command's error rather than
        wait for a command that already came and went.
        """
        response.released = True
        if self._responses.get(response.uri) is response:
            if refused:
                asyncio.get_running_loop().call_later(_REFUSAL_GRACE, self._expire, response)
            else:
                del self._responses[response.uri]
        if response.idle is not None:
            response.idle.cancel()
            response.idle = None
        if response.task is not None and not response.task.done():
            response.task.cancel()

    def _expire(self, response: _Response) -> None:
        if self._responses.get(response.uri) is response:
            del self._responses[response.uri]

    def _idle_expired(self, response: _Response) -> None:
        response.idle = None
        if not response.subscribed:
            _log.info("model response %s released: never subscribed", response.uri)
            self._forget(response)
            asyncio.get_running_loop().create_task(self.sequencer.drop_channel(response.uri))

    # ─── the provider call ───────────────────────────────────────────────

    async def _run(self, response: _Response) -> None:
        provider, request = response.provider, response.request
        assert provider is not None
        assert request is not None
        sink = _Sink(self, response)
        try:
            await provider.run_model_response(request, sink)
        except asyncio.CancelledError:
            raise
        except errors.AhpError as exc:
            await sink.fail(
                {"errorType": _PROVIDER_ERROR, "errorCode": exc.code, "message": exc.message}
            )
        except Exception:
            # Logged here, never sent: an exception's text can name paths and
            # internals, and the wire is not where an operator reads them.
            _log.exception("model response provider failed on %s", response.uri)
            await sink.fail({"errorType": _PROVIDER_ERROR, "message": "The model call failed."})
        else:
            if not sink.finished:
                _log.error("model response provider returned without finishing %s", response.uri)
                await sink.fail(
                    {
                        "errorType": _PROVIDER_ERROR,
                        "message": "The model call ended without a result.",
                    }
                )
