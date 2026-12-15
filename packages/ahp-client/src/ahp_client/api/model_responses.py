"""One-off model calls (``ext-model-responses``): ``Client.create_model_response``.

A model response is one private ``x-model-response:`` channel. The helper mints its
URI, sends ``subscribe`` and ``x-createModelResponse`` back to back (the host admits
them in order and starts the provider once the subscription is in place), reduces
the channel's actions with :func:`~ahp_protocol.ext.model_responses.model_response_reducer`
and hands back a :class:`ModelResponse`:

```python
async with await client.create_model_response(
    provider="echo", model="echo-1", messages=[user_text("hello")]
) as response:
    async for state in response:
        print(state["parts"])
    final = await response.result()
```

Two ways to read it, usable together: iterate for the stream, or ``await result()`` for
the completed state. A ``failed`` lifecycle raises :class:`ModelResponseFailed` carrying
the ``ErrorInfo``; a refusal of the command itself raises the matching
:class:`~ahp_client.client.errors.RpcError` out of ``create_model_response``
(``MethodNotFound`` when the host has no such extension).

Leaving early (``aclose()``, leaving the ``async with``, or cancelling
``result()``) sends ``unsubscribe``, which makes the host cancel the call.

The channel is bound to its reducer by name, never by scheme, and deliberately kept
out of the runtime's reconnect bookkeeping: the host never resumes a model response.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Mapping, Sequence
from types import TracebackType
from typing import TYPE_CHECKING, Any, Self

from ahp_protocol.ext.model_responses import (
    CREATE_MODEL_RESPONSE_METHOD,
    LIFECYCLE_COMPLETED,
    LIFECYCLE_FAILED,
    is_hidden,
    new_model_response_uri,
    supports_model_responses,
    utility_model,
)
from ahp_protocol.types import JsonObject

from ahp_client.client.errors import AhpClientError, ClientClosed
from ahp_client.client.events import ActionEvent
from ahp_client.client.mirror import MODEL_RESPONSE_REDUCER

if TYPE_CHECKING:
    from ahp_client.api.client import Client

__all__ = [
    "ModelResponse",
    "ModelResponseCancelled",
    "ModelResponseFailed",
    "model_response_models",
    "model_response_params",
    "utility_model_of",
]


class ModelResponseFailed(AhpClientError):
    """The response ended ``failed``. ``error`` is the lifecycle's ``ErrorInfo``."""

    def __init__(self, error: Mapping[str, Any], state: Mapping[str, Any]) -> None:
        self.error: JsonObject = dict(error)
        #: What had streamed before the failure.
        self.state: JsonObject = dict(state)
        kind = self.error.get("errorType", "error")
        super().__init__(f"model response failed ({kind}): {self.error.get('message', '')}")


class ModelResponseCancelled(AhpClientError):
    """The response was released before it finished (``aclose()``, or the connection closed)."""


def model_response_params(
    uri: str,
    *,
    provider: str,
    model: str | Mapping[str, Any],
    messages: Sequence[Mapping[str, Any]],
    tools: Sequence[Mapping[str, Any]] | None = None,
    tool_mode: str | None = None,
    max_output_tokens: int | None = None,
    requester: Mapping[str, Any] | None = None,
    meta: Mapping[str, Any] | None = None,
) -> JsonObject:
    """The ``x-createModelResponse`` params. *model* may be a bare model id."""
    params: JsonObject = {
        "channel": uri,
        "provider": provider,
        "model": {"id": model} if isinstance(model, str) else dict(model),
        "messages": [dict(m) for m in messages],
    }
    if tools is not None:
        params["tools"] = [dict(t) for t in tools]
    if tool_mode is not None:
        params["toolMode"] = tool_mode
    if max_output_tokens is not None:
        params["maxOutputTokens"] = max_output_tokens
    if requester is not None:
        params["requester"] = dict(requester)
    if meta is not None:
        params["_meta"] = dict(meta)
    return params


def model_response_models(
    agents: Sequence[Mapping[str, Any]],
    provider: str | None = None,
    *,
    include_hidden: bool = False,
) -> list[JsonObject]:
    """Models that advertise ``x-modelResponses``, optionally of one *provider*.

    A model with ``_meta['x-isHidden'] == true`` is left out of a picker's list unless
    *include_hidden*: hidden models stay usable by id (the host's utility model is
    typically one), they are just not for people to choose from.
    """
    found: list[JsonObject] = []
    for agent in agents:
        if provider is not None and agent.get("provider") != provider:
            continue
        models = agent.get("models")
        for model in models if isinstance(models, list) else []:
            if not isinstance(model, dict) or not supports_model_responses(model):
                continue
            if is_hidden(model) and not include_hidden:
                continue
            found.append(model)
    return found


def utility_model_of(agents: Sequence[Mapping[str, Any]], provider: str) -> JsonObject | None:
    """``AgentInfo._meta['x-utilityModel']`` of *provider*'s agent, or ``None``."""
    for agent in agents:
        if agent.get("provider") == provider:
            return utility_model(agent)
    return None


def _status(state: Any) -> str | None:
    lifecycle = state.get("lifecycle") if isinstance(state, dict) else None
    status = lifecycle.get("status") if isinstance(lifecycle, dict) else None
    return status if isinstance(status, str) else None


class ModelResponse:
    """One live model response: an async iterator of states and an awaitable result.

    Iteration yields the reduced state (``{"parts": [...], "lifecycle": {...}}``) each
    time it has changed, ending after the final one. It is **latest-wins**: a slow
    reader sees the newest state, not every step in between, so an unread response never
    accumulates a copy per action. The ``completed`` or ``failed`` state is always
    yielded last. A ``failed`` response ends the iteration normally; ask
    :meth:`result` for the error.
    """

    def __init__(self, client: Client, uri: str) -> None:
        self._client = client
        self.uri = uri
        self._state: JsonObject = {}
        self._version = 0
        self._changed = asyncio.Event()
        self._done = asyncio.Event()
        self._error: BaseException | None = None
        self._driver: asyncio.Task[None] | None = None
        self._release_task: asyncio.Future[None] | None = None
        self._seen = 0

    # ── reading ──────────────────────────────────────────────────────────────

    @property
    def state(self) -> JsonObject:
        """The latest reduced state."""
        return self._state

    @property
    def done(self) -> bool:
        return self._done.is_set()

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> JsonObject:
        while True:
            if self._seen != self._version:
                self._seen = self._version
                return self._state
            if self._done.is_set():
                raise StopAsyncIteration
            self._changed.clear()
            if self._seen != self._version or self._done.is_set():
                continue
            await self._changed.wait()

    async def result(self) -> JsonObject:
        """The completed state; raises :class:`ModelResponseFailed` for a failed one.

        Cancelling the awaiting task releases the response (``unsubscribe``).
        """
        try:
            await self._done.wait()
        except asyncio.CancelledError:
            await asyncio.shield(self.aclose())
            raise
        if self._error is not None:
            raise self._error
        return self._state

    # ── lifetime ─────────────────────────────────────────────────────────────

    async def aclose(self) -> None:
        """Stop reading and release the channel; the host cancels an unfinished call."""
        if self._driver is not None and not self._driver.done():
            self._driver.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._driver
        await self._release()
        if not self._done.is_set():
            self._error = ModelResponseCancelled(f"model response {self.uri} was closed early")
            self._finish()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    # ── internals ────────────────────────────────────────────────────────────

    def _finish(self) -> None:
        self._done.set()
        self._changed.set()

    def _publish(self) -> None:
        state = self._client.mirror.confirmed(self.uri)
        if isinstance(state, dict) and state is not self._state:
            self._state = state
            self._version += 1
            self._changed.set()

    async def _release(self) -> None:
        # One release task, shielded: aclose() may cancel the driver while it is
        # inside this unsubscribe, and the unsubscribe must still reach the host.
        if self._release_task is None:
            self._release_task = asyncio.ensure_future(self._unsubscribe())
        await asyncio.shield(self._release_task)

    async def _unsubscribe(self) -> None:
        with contextlib.suppress(Exception):
            await self._client.protocol.unsubscribe(self.uri)
        self._client.mirror.drop(self.uri)

    async def _start(self, params: JsonObject) -> None:
        """Pipeline subscribe and the command; return once both were answered."""
        protocol = self._client.protocol
        self._client.mirror.bind(self.uri, MODEL_RESPONSE_REDUCER)
        # Both frames are queued in this order before either reply is awaited. The
        # host admits them in arrival order and runs the provider once the
        # subscription exists.
        create: asyncio.Task[Any] = asyncio.create_task(
            protocol.request(CREATE_MODEL_RESPONSE_METHOD, params)
        )
        subscribe = asyncio.create_task(protocol.subscribe(self.uri))
        try:
            await asyncio.wait((create, subscribe))
            # The command's own refusal is the more telling error: the subscribe of a
            # refused command fails with it, or with a bare NotFound. Both are read, so
            # neither is left as an unretrieved task exception.
            failures = [t.exception() for t in (create, subscribe) if not t.cancelled()]
            for failure in failures:
                if failure is not None:
                    raise failure
            result, subscription = subscribe.result()
            snapshot = result.get("snapshot")
            if isinstance(snapshot, Mapping):
                self._client.mirror.apply_snapshot(snapshot, reducer_name=MODEL_RESPONSE_REDUCER)
        except BaseException:
            create.cancel()
            subscribe.cancel()
            await asyncio.shield(self._release())
            raise
        self._publish()
        self._driver = asyncio.create_task(self._drive(subscription))

    async def _drive(self, subscription: Any) -> None:
        try:
            if not self._settled():
                async for event in subscription:
                    if isinstance(event, ActionEvent) and event.channel == self.uri:
                        self._publish()
                        if self._settled():
                            break
                else:
                    if not self._settled():
                        raise ClientClosed("the connection closed before the model response ended")
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            self._error = exc
        finally:
            await subscription.aclose()
        if self._error is None and _status(self._state) == LIFECYCLE_FAILED:
            lifecycle = self._state.get("lifecycle")
            error = lifecycle.get("error") if isinstance(lifecycle, dict) else None
            self._error = ModelResponseFailed(error if isinstance(error, dict) else {}, self._state)
        await self._release()
        self._finish()

    def _settled(self) -> bool:
        return _status(self._state) in (LIFECYCLE_COMPLETED, LIFECYCLE_FAILED)


async def start_model_response(
    client: Client,
    *,
    provider: str,
    model: str | Mapping[str, Any],
    messages: Sequence[Mapping[str, Any]],
    tools: Sequence[Mapping[str, Any]] | None = None,
    tool_mode: str | None = None,
    max_output_tokens: int | None = None,
    requester: Mapping[str, Any] | None = None,
    meta: Mapping[str, Any] | None = None,
    uri: str | None = None,
) -> ModelResponse:
    """Implementation of :meth:`Client.create_model_response`."""
    channel = uri or new_model_response_uri()
    params = model_response_params(
        channel,
        provider=provider,
        model=model,
        messages=messages,
        tools=tools,
        tool_mode=tool_mode,
        max_output_tokens=max_output_tokens,
        requester=requester,
        meta=meta,
    )
    response = ModelResponse(client, channel)
    await response._start(params)
    return response
