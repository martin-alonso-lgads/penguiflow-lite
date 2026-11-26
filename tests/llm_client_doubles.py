"""A recording ``JSONLLMClient`` for tests that never need a real model.

Many planner tests only check construction, catalogs or forks, so they need
an ``llm_client`` but never a reply worth reading. ``RecordingLLMClient``
records every call and answers with a fixed ``final_response`` action.
Pass it as ``llm_client=`` instead of a placeholder ``llm="..."`` string:
the planner builds a native client for a string, and that checks provider
credentials.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from typing_extensions import override

from penguiflow.planner.models import JSONLLMClient

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence


@dataclass(frozen=True, slots=True)
class RecordedCall:
    """The arguments of one ``complete`` call."""

    messages: list[Mapping[str, Any]]
    response_format: Mapping[str, Any] | None
    stream: bool
    on_stream_chunk: Callable[[str, bool], None] | None


class RecordingLLMClient(JSONLLMClient):
    """LLM client that records calls and always finishes with ``answer``."""

    def __init__(self, answer: str = "ok") -> None:
        """Answer every call with a ``final_response`` carrying ``answer``."""
        self._reply = json.dumps(
            {"next_node": "final_response", "args": {"answer": answer}}
        )
        self.calls: list[RecordedCall] = []

    @override
    async def complete(
        self,
        *,
        messages: Sequence[Mapping[str, Any]],
        response_format: Mapping[str, Any] | None = None,
        stream: bool = False,
        on_stream_chunk: Callable[[str, bool], None] | None = None,
    ) -> tuple[str, float]:
        self.calls.append(
            RecordedCall(
                messages=list(messages),
                response_format=response_format,
                stream=stream,
                on_stream_chunk=on_stream_chunk,
            )
        )
        return self._reply, 0.0
