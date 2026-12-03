"""Tests for planner action schema."""

from __future__ import annotations

import pytest
from pydantic import BaseModel

from penguiflow.catalog import build_catalog, tool
from penguiflow.node import Node
from penguiflow.planner import ReactPlanner
from penguiflow.planner.llm import (
    _build_planner_action_schema_conditional_finish,
    _supports_conditional_finish_schema,
)
from penguiflow.registry import ModelRegistry


def test_planner_action_schema_requires_answer_on_final_response() -> None:
    """Planner action schema requires answer on final response."""
    schema = _build_planner_action_schema_conditional_finish()
    assert schema["type"] == "object"
    assert "allOf" in schema
    assert isinstance(schema["allOf"], list)
    assert len(schema["allOf"]) == 2

    conditional = schema["allOf"][1]
    assert "if" in conditional
    assert "then" in conditional
    assert conditional["if"]["properties"]["next_node"]["enum"] == [
        "final_response"
    ]

    then_args = conditional["then"]["properties"]["args"]
    assert then_args["required"] == ["answer"]
    assert then_args["properties"]["answer"]["type"] == "string"


def test_conditional_finish_schema_support_is_google_scoped() -> None:
    """Conditional finish schema support is Google scoped."""
    assert _supports_conditional_finish_schema("google/gemini-2.5-pro")
    assert _supports_conditional_finish_schema(
        "openrouter/google/gemini-2.5-pro"
    )
    assert not _supports_conditional_finish_schema("openrouter/openai/gpt-4.1")
    assert not _supports_conditional_finish_schema("openai/gpt-5")


class _Query(BaseModel):
    """Search query."""

    question: str


class _Answer(BaseModel):
    """Search answer."""

    text: str


@tool(desc="Search the knowledge base")
async def _search(args: _Query, _ctx: object) -> _Answer:  # pragma: no cover
    """Echo the question back."""
    return _Answer(text=args.question)


@pytest.mark.usefixtures("openai_test_key")
def test_planner_action_schema_is_not_strict() -> None:
    """The action schema opts out of strict mode, since ``args`` is open.

    OpenAI's strict structured outputs reject an open ``args`` object, so a
    strict schema fails on every planner call.
    """
    registry = ModelRegistry()
    registry.register("search", _Query, _Answer)
    planner = ReactPlanner(
        llm="openai/gpt-4o-mini",
        catalog=build_catalog([Node(_search, name="search")], registry),
    )

    assert planner.response_format is not None
    assert planner.response_format["json_schema"]["strict"] is False
