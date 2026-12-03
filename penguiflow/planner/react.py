"""JSON-only ReAct planner loop with pause/resume and summarisation."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal

from ..artifacts import ArtifactScope, ArtifactStore
from ..catalog import NodeSpec, build_catalog
from ..registry import ModelRegistry
from . import prompts
from .llm import (
    _estimate_size,
    _sanitize_json_schema,
    build_messages,
    critique_answer,
    generate_clarification,
    request_revision,
)
from .memory_integration import (
    _apply_memory_context,
    _maybe_record_memory_turn,
    _resolve_memory_key,
)
from .models import (
    BackgroundTasksConfig,
    FinalPayload,
    JoinInjection,
    JSONLLMClient,
    ObservationGuardrailConfig,
    ParallelCall,
    ParallelJoin,
    PlannerAction,
    PlannerEvent,
    PlannerEventCallback,
    PlannerFinish,
    PlannerPause,
    ReflectionConfig,
    ReflectionCriteria,
    ReflectionCritique,
    SkillsConfig,
    ToolExamplesConfig,
    ToolPolicy,
    ToolSearchConfig,
    ToolVisibilityPolicy,
)
from .parallel import execute_parallel_plan
from .pause_management import (
    _load_pause_record as _load_pause_record_impl,
)
from .pause_management import (
    _pause_from_context as _pause_from_context_impl,
)
from .pause_management import (
    _record_pause as _record_pause_impl,
)
from .pause_management import (
    pause as _pause_impl,
)
from .payload_builders import (
    _build_failure_payload as _build_failure_payload_impl,
)
from .payload_builders import (
    _build_final_payload as _build_final_payload_impl,
)
from .payload_builders import (
    _clamp_observation as _clamp_observation_impl,
)
from .react_init import default_loading_mode as _default_loading_mode
from .react_init import init_react_planner as _init_react_planner
from .react_runtime import (
    _guardrail_run_id as _guardrail_run_id_impl,
)
from .react_runtime import (
    resume as _resume_impl,
)
from .react_runtime import (
    run as _run_impl,
)
from .react_runtime import (
    run_loop as _run_loop_impl,
)
from .react_step import step as _step_impl
from .trajectory import Trajectory, TrajectoryStep, TrajectorySummary
from .validation_repair import (
    _apply_arg_validation as _apply_arg_validation_impl,
)
from .validation_repair import (
    _attempt_arg_fill as _attempt_arg_fill_impl,
)
from .validation_repair import (
    _attempt_finish_repair as _attempt_finish_repair_impl,
)
from .validation_repair import (
    _attempt_graceful_failure as _attempt_graceful_failure_impl,
)
from .validation_repair import (
    _ensure_structured_final as _ensure_structured_final_impl,
)
from .validation_repair import (
    _extract_field_descriptions as _extract_field_descriptions_impl,
)
from .validation_repair import (
    _is_arg_fill_eligible as _is_arg_fill_eligible_impl,
)
from .validation_repair import (
    _parse_arg_fill_response as _parse_arg_fill_response_impl,
)
from .validation_repair import (
    _parse_finish_repair_response as _parse_finish_repair_response_impl,
)
from .validation_repair import (
    _record_invalid_response as _record_invalid_response_impl,
)

if TYPE_CHECKING:
    from pydantic import BaseModel, ValidationError

    from ..llm import ModelFallbackConfig
    from ..llm.types import ContentPart, ReasoningDisplay
    from ..node import Node
    from ..skills.provider import SkillProvider, SkillProviderFactory
    from ..state import StateStore
    from ..steering import SteeringInbox
    from ..tools.mcp_pool import Principal
    from .artifact_handling import (
        _ArtifactCollector,
        _SourceCollector,
    )
    from .artifact_registry import ArtifactRegistry
    from .constraints import _ConstraintTracker, _CostTracker
    from .context import PlannerPauseReason
    from .error_recovery import ErrorRecoveryConfig
    from .guardrails import (
        GuardrailContext,
        GuardrailDecision,
        GuardrailEvent,
        GuardrailGateway,
    )
    from .hints import _PlanningHints
    from .llm_context_hooks import LLMContextHook
    from .memory import (
        MemoryKey,
        ShortTermMemory,
        ShortTermMemoryConfig,
    )
    from .pause import _PauseRecord
    from .tool_search_cache import ToolSearchCache

logger = logging.getLogger("penguiflow.planner")


_DEFAULT_GUARDRAIL_RULE_IDS = frozenset({"__default__", "__skip__"})


def _log_guardrail_decision(
    decision: GuardrailDecision, event: GuardrailEvent, *, enforced: bool
) -> None:
    """Log a rule's decision (and, when not enforced, its shadow)."""
    if decision.rule_id in _DEFAULT_GUARDRAIL_RULE_IDS:
        return  # No rule decided anything.
    extra = {
        "event_type": event.event_type,
        "run_id": event.run_id,
        "action": decision.action.value,
        "rule_id": decision.rule_id,
        "reason": decision.reason,
    }
    logger.info("guardrail_decision", extra={**extra, "enforced": enforced})
    if not enforced and decision.action.value != "ALLOW":
        logger.info("guardrail_decision_shadow", extra=extra)


class _GuardrailStreamHandler:
    """Serializes guardrail evaluation for streamed LLM chunks."""

    def __init__(self, planner: ReactPlanner, trajectory: Trajectory) -> None:
        """Start the task that evaluates chunks queued for ``trajectory``.

        Needs a running event loop.
        """
        self._planner = planner
        self._trajectory = trajectory
        self._queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._task = asyncio.create_task(self._run())

    def enqueue(self, payload: dict[str, Any]) -> None:
        """Queue a chunk payload for evaluation, without blocking."""
        self._queue.put_nowait(payload)

    async def close(self) -> None:
        """Wait until every queued chunk is handled, then stop the task.

        An exception raised while handling a chunk is raised here.
        """
        await self._queue.put(None)
        await self._task

    async def _run(self) -> None:
        """Evaluate and emit the queued chunks in order until ``close``."""
        while True:
            payload = await self._queue.get()
            if payload is None:
                break
            await self._planner.emit_guardrailed_llm_stream_chunk(
                self._trajectory, payload
            )


def _last_assistant_text(trajectory: Trajectory) -> str | None:
    """Return the last assistant output the guardrails should see."""
    summary = trajectory.summary
    if summary and summary.last_output_digest:
        return summary.last_output_digest
    if not trajectory.steps:
        return None
    last_step = trajectory.steps[-1]
    if last_step.action.is_terminal():
        answer = last_step.action.answer_text()
        return answer if isinstance(answer, str) and answer.strip() else None
    observation = last_step.observation
    if isinstance(observation, str) and observation.strip():
        return observation
    if isinstance(observation, Mapping):
        for key in ("answer", "raw_answer", "summary"):
            value = observation.get(key)
            if isinstance(value, str) and value.strip():
                return value
    return None


def _task_scope(trajectory: Trajectory) -> str | None:
    """Return the task (or agent) scope from the tool or LLM context."""
    for ctx in (trajectory.tool_context, trajectory.llm_context):
        if isinstance(ctx, Mapping):
            scope = ctx.get("task_scope") or ctx.get("agent_scope")
            if isinstance(scope, str) and scope.strip():
                return scope.strip()
    return None


def _conversation_history(
    trajectory: Trajectory, history_turns: int
) -> list[dict[str, str]]:
    """Return the last ``history_turns`` user/assistant turns from memory."""
    if history_turns <= 0 or not isinstance(trajectory.llm_context, Mapping):
        return []
    conversation_memory = trajectory.llm_context.get("conversation_memory")
    if not isinstance(conversation_memory, Mapping):
        return []
    recent_turns = conversation_memory.get("recent_turns")
    if not isinstance(recent_turns, list):
        return []
    history: list[dict[str, str]] = []
    for item in recent_turns[-history_turns:]:
        if not isinstance(item, Mapping):
            continue
        user = item.get("user")
        assistant = item.get("assistant")
        if isinstance(user, str) and isinstance(assistant, str):
            history.append({"user": user, "assistant": assistant})
    return history


def _ordering_violation(
    hints: _PlanningHints, trajectory: Trajectory, node_name: str
) -> str | None:
    """Warn once when a tool runs out of the hinted order."""
    state = trajectory.hint_state.setdefault(
        "ordering_state",
        {"completed": [], "warned": False},
    )
    completed = state.setdefault("completed", [])
    expected_index = len(completed)
    if expected_index >= len(hints.ordering_hints):
        return None
    expected_node = hints.ordering_hints[expected_index]
    if (
        node_name != expected_node
        and node_name in hints.ordering_hints
        and not state.get("warned", False)
    ):
        state["warned"] = True
        return prompts.render_ordering_hint_violation(
            hints.ordering_hints,
            node_name,
        )
    return None


class ReactPlanner:
    """JSON-only ReAct planner for autonomous multi-step workflows.

    Each step sends the trajectory to an LLM, which replies with a JSON
    action: call a tool (a PenguiFlow node), run a parallel plan, or
    finish. The planner validates and runs the action, records the
    observation in the trajectory, and repeats until the run finishes or
    pauses. It also repairs invalid LLM output, pauses and resumes for
    approvals, applies guardrails, keeps short-term memory and summarises
    long trajectories.

    Thread Safety:
        Concurrent asyncio calls to ``run`` and ``resume`` on one instance
        are safe. Calls with a session id (``tool_context["session_id"]``
        or ``memory_key.session_id``) run one at a time per session, on a
        forked planner kept for that session, and different sessions run
        concurrently. Calls without a session id run one at a time on this
        instance. The planner is not safe across OS threads or event loops.

    Args:
        llm: Model of the main client: a native LLM layer model id, whose
            prefix selects the provider (e.g. ``"openai/gpt-4o-mini"``), or
            a mapping with ``model`` and optional ``api_key``, ``base_url``
            and provider options. With ``use_native_llm=False`` it is a
            LiteLLM model name. Required unless ``llm_client`` is given.
            Some provider SDKs (OpenAI) check credentials when the client
            is built and raise their own error if they are missing.
        nodes: Nodes to expose as tools; needs ``registry``. Ignored when
            ``catalog`` is given.
        catalog: Pre-built tool specs. Takes precedence over ``nodes`` and
            ``registry``.
        registry: Model registry used to build the catalog from ``nodes``.
        llm_client: Custom main client. It replaces only the main client:
            ``llm`` still selects the action schema variant, and the
            summarizer, reflection and memory clients are still built from
            their own settings.
        max_iters: Maximum trajectory steps. When reached, the run finishes
            with ``no_path``, or ``budget_exhausted`` if the deadline or
            hop budget ran out first. Default: 8.
        temperature: Sampling temperature of the clients the planner
            builds. Default: 0.0.
        json_schema_mode: Request schema-constrained JSON: the action
            schema is sent as the ``response_format`` of each step.
            Default: True.
        system_prompt_extra: Instructions appended to the system prompt,
            typically how to read custom data passed in ``llm_context``
            (e.g. "memories holds the user's preferences as JSON").
        token_budget: When set, older history is replaced by a summary
            once the estimated prompt size (characters / 3.5) exceeds this
            many tokens.
        pause_enabled: Allow tools and guardrails to pause a run. When
            False, pausing raises ``RuntimeError`` and a guardrail PAUSE
            becomes a STOP. Default: True.
        state_store: Durable store for pause records, events, short-term
            memory and tool key-value data. Resuming in another process
            needs one.
        artifact_store: Store for binary artifacts and large observations.
            Defaults to one found on ``state_store``, else a no-op store.
        observation_guardrail: Size limits for tool observations, which
            are truncated or stored as artifacts. Defaults apply when None.
        summarizer_llm: Separate, cheaper model for the ``token_budget``
            summary. Without it the summary is rule-based.
        planning_hints: Mapping with ``ordering_hints``,
            ``parallel_groups``, ``sequential_only``, ``disallow_nodes``,
            ``prefer_nodes``, ``max_parallel`` and ``budget_hints``; other
            keys are ignored. All of them are rendered into the system
            prompt. ``disallow_nodes``, ``max_parallel`` and
            ``sequential_only`` are enforced, and ``ordering_hints``
            rejects the first out-of-order tool call once.
        repair_attempts: LLM attempts per step to get a valid action.
            Default: 3.
        max_consecutive_arg_failures: Consecutive argument validation
            failures of one tool before the run finishes with
            ``requires_followup=True``. Default: 3.
        arg_fill_enabled: When a tool call has missing or invalid
            arguments, make a short LLM call for only those values instead
            of repairing the whole action. Default: True.
        deadline_s: Wall-clock budget of a run, in seconds. It is checked
            before each step, so a call in progress is not interrupted;
            when it is spent, the run finishes with ``budget_exhausted``.
            Time spent paused does not count.
        hop_budget: Maximum tool executions of a run. Each parallel
            branch, each join and each failed call counts. Once spent,
            further tool calls are rejected and the run finishes with
            ``budget_exhausted``.
        time_source: Clock for deadlines and event timestamps. Default:
            ``time.monotonic``.
        event_callback: Called with every ``PlannerEvent``. Exceptions it
            raises are logged and ignored.
        llm_timeout_s: Timeout of each LLM call attempt, in seconds.
            Default: 360.0.
        llm_max_retries: Total attempts per LLM call. Only timeouts, rate
            limits and server errors are retried, with exponential
            backoff. Default: 3.
        use_native_reasoning: Request the provider's native reasoning and
            stream it as reasoning chunks. Default: True.
        reasoning_effort: Reasoning effort sent to the main client (e.g.
            ``"low"``, ``"medium"``, ``"high"``).
        reasoning_display: ``"summarized"`` or ``"omitted"``. None uses
            the model profile's default.
        llm_fallback: Ordered chain of models to fall back to on rate
            limits. Cannot be combined with ``llm_client``.
        absolute_max_parallel: Hard cap on the branches of a parallel
            plan, whatever the hints say. Default: ``DEFAULT_MAX_PARALLEL``
            (50).
        reflection_config: Critique, and optionally revise, the answer
            before the run finishes. Disabled when None.
        reflection_llm: Model (string or mapping) for critiques. Required,
            and used, only when ``reflection_config.use_separate_llm`` is
            True; otherwise the main client critiques.
        tool_policy: Filters the catalog at construction by allowed and
            denied tool names and required tags, e.g. per tenant.
        stream_final_response: Stream LLM output as ``llm_stream_chunk``
            events. Default: False.
        final_response_model: Pydantic model the ``structured`` field of
            the final answer must validate against.
        final_response_retries: Corrective LLM turns allowed when the
            structured answer does not validate. Default: 1.
        tool_call_mode: ``"prompted"`` (JSON actions in text) or
            ``"native"`` (provider tool calls; falls back to prompted when
            the model or configuration cannot use them). Default:
            ``"prompted"``.
        llm_transport: Transport for every client the planner builds,
            overriding the model profile's preferred one. Native LLM layer
            only.
        short_term_memory: A ``ShortTermMemory`` shared by every memory
            key, or a ``ShortTermMemoryConfig`` that creates one per key.
            Disabled when None.
        background_tasks: Background task settings: prompt guidance and
            whether tools may run in the background.
        error_recovery: Recovery from LLM errors: the trajectory is
            compressed and retried on context-length errors, and the run
            finishes with an apology on bad requests. Defaults apply when
            None.
        multi_action_sequential: When one LLM response holds several tool
            calls, queue the extra ones to run without another LLM call.
            Default: False.
        multi_action_read_only_only: Queue only read-only tools. Default:
            True.
        multi_action_max_tools: Maximum extra tool calls queued from one
            response. Default: 2.
        auto_seq_enabled: When exactly one ``auto_seq`` tool accepts the
            previous observation, select it without asking the LLM.
            Default: False.
        auto_seq_execute: Also run the selected tool without another LLM
            step; the tool must opt in with ``auto_seq_execute``. Default:
            False.
        auto_seq_read_only_only: Consider only read-only tools for auto
            sequencing. Default: True.
        use_native_llm: Build every client the planner builds itself
            (main, summarizer, reflection, memory summarizer) with the
            native LLM layer, ``penguiflow.llm``, which needs the ``llm``
            extra. False selects the deprecated LiteLLM client. Default:
            True.
        guardrail_gateway: Evaluates LLM output, tool calls and streamed
            chunks against guardrail rules, in enforce or shadow mode.
        guardrail_conversation_history_turns: Recent memory turns included
            in each guardrail event. Default: 1.
        tool_search: Deferred tool loading and the ``tool_search`` and
            ``tool_get`` tools. Disabled when None.
        tool_examples: How tool examples appear in the system prompt.
        skills: Skill discovery settings. Enabled automatically when a
            skill provider or factory is given.
        skills_provider: Runtime skill provider. Exclusive with
            ``skills_provider_factory``.
        skills_provider_factory: Builds the runtime skill provider from
            ``skills``.
        llm_context_hooks: Hooks run at the start of ``run`` (not
            ``resume``). The mappings they return are merged into
            ``llm_context``; their errors are logged and ignored.

    Raises:
        ValueError: If the configuration is inconsistent: no ``catalog``
            and not both ``nodes`` and ``registry``; neither ``llm`` nor
            ``llm_client``; ``llm_fallback`` with ``llm_client``;
            ``llm_transport`` with ``use_native_llm=False``, or an unknown
            transport; ``reflection_config.use_separate_llm`` without
            ``reflection_llm``; an unknown ``tool_call_mode`` or
            ``reasoning_display``; a negative
            ``guardrail_conversation_history_turns``; both skill provider
            arguments, or either one with skills disabled.
        ImportError: If the provider SDK a native client needs is not
            installed (the ``llm`` extra).

    Example:
        >>> planner = ReactPlanner(
        ...     llm="openai/gpt-4o-mini",
        ...     nodes=[triage_node, retrieve_node, summarize_node],
        ...     registry=my_registry,
        ...     max_iters=10,
        ... )
        >>> result = await planner.run("Explain PenguiFlow's architecture")
        >>> print(result.reason)
        # PlannerFinish: "answer_complete", "no_path" or "budget_exhausted"
        # PlannerPause: "approval_required", "await_input", ...
    """

    # Construction.
    DEFAULT_MAX_PARALLEL = 50
    """Default of ``absolute_max_parallel``."""

    init_kwargs: dict[str, Any] | None
    """Constructor arguments, kept by reference, that ``fork()`` replays."""

    # Per-session dispatch of run() and resume().
    _session_dispatch_enabled: bool
    """Route calls that have a session id to per-session forks.

    False on forks, so dispatch happens only on the planner callers hold.
    """

    _session_registry_lock: asyncio.Lock
    """Guards creating entries in ``_session_locks`` and
    ``_session_planners``."""

    _session_locks: dict[str, asyncio.Lock]
    """Lock per session id that runs the session's calls one at a time.

    Entries are created on first use and never removed.
    """

    _session_planners: dict[str, ReactPlanner]
    """Forked planner per session id; created on first use, never removed.
    """

    _fallback_run_lock: asyncio.Lock
    """Runs this instance's own calls one at a time: calls without a
    session id, and every call on a fork."""

    # LLM clients.
    client: JSONLLMClient
    """Main client: planning steps, and the fallback for critique,
    clarification, memory summaries and compression."""

    summarizer_client: JSONLLMClient | None
    """Client for the ``token_budget`` summary; None means rule-based."""

    reflection_client: JSONLLMClient | None
    """Client for critiques, used only with ``use_separate_llm``."""

    clarification_client: JSONLLMClient | None
    """DSPy-only client for clarifications, created on first use."""

    memory_summarizer_client: JSONLLMClient | None
    """Client for rolling memory summaries; None means ``client``."""

    use_native_llm: bool
    """Whether the planner's own clients use the native LLM layer."""

    use_native_reasoning: bool
    """Whether provider-native reasoning is requested and streamed."""

    cost_tracker: _CostTracker
    """LLM cost and call counts of the current run.

    Reset by ``run``; ``resume`` restores the count saved with the pause.
    """

    # Prompt and actions.
    system_prompt: str
    """System prompt, rebuilt each run from the visible tools and hints."""

    system_prompt_extra: str | None
    """Caller's extra instructions plus tool discovery, background task
    and rich output guidance."""

    _llm_context_hooks: list[LLMContextHook]
    """Hooks whose results ``run`` merges into ``llm_context``."""

    action_schema: Mapping[str, Any]
    """JSON schema of a planner action."""

    response_format: Mapping[str, Any] | None
    """Sent with each step: ``action_schema``, or None without
    ``json_schema_mode``."""

    tool_call_mode: str
    """``"prompted"`` (JSON actions in text) or ``"native"`` (tool calls).
    """

    planning_hints: _PlanningHints
    """Parsed planning hints, rendered into the prompt and enforced."""

    tool_examples_config: ToolExamplesConfig | None
    """How tool examples appear in the system prompt."""

    # Final answer.
    stream_final_response: bool
    """Stream LLM output as ``llm_stream_chunk`` events."""

    final_response_model: type[BaseModel] | None
    """Model the final answer's ``structured`` field must validate
    against."""

    final_response_retries: int
    """Corrective LLM turns allowed when the structured answer is invalid.
    """

    final_response_schema: dict[str, Any] | None
    """JSON schema of ``final_response_model`` used in prompts, or None."""

    reflection_config: ReflectionConfig | None
    """Critique-and-revise settings, or None when reflection is off."""

    # Tool catalog.
    execution_specs: list[NodeSpec]
    """Every tool the policy allows, deferred and built-in ones included:
    what a run can execute."""

    execution_spec_by_name: dict[str, NodeSpec]
    """``execution_specs`` by real tool name."""

    specs: list[NodeSpec]
    """Tools the LLM sees in the current run: always-loaded and activated
    deferred tools, after the run's visibility policy."""

    spec_by_name: dict[str, NodeSpec]
    """``specs`` by the name the LLM sees (an alias for renamed tools)."""

    catalog_records: list[dict[str, Any]]
    """Prompt records of ``specs``, under the names the LLM sees."""

    tool_aliases: dict[str, str]
    """Real name per alias, for tools renamed because their name is
    reserved (e.g. ``parallel``)."""

    tool_visibility_allowed_names: set[str] | None
    """Real tool names the current run may use, after its visibility
    policy."""

    active_tool_names: set[str] | None
    """Deferred tools activated in the current run; None without tool
    search."""

    session_tool_activations: dict[str, set[str]]
    """Deferred tools activated per session id, kept across runs when
    activation is session-scoped."""

    tool_search_config: ToolSearchConfig
    """Tool search settings; ``enabled`` turns on deferred loading."""

    tool_search_cache: ToolSearchCache | None
    """Search index of ``execution_specs``; None unless tool search is on.
    """

    tool_search_max_results: int
    """Maximum results of one ``tool_search`` call."""

    skills_config: SkillsConfig | None
    """Skill discovery settings."""

    skills_provider: SkillProvider | None
    """Resolved skill provider; None when skills are off."""

    # Limits.
    max_iters: int
    """Trajectory steps allowed before the run finishes."""

    repair_attempts: int
    """LLM attempts per step to get a valid action."""

    max_consecutive_arg_failures: int
    """Consecutive invalid-argument calls of one tool before a forced
    finish."""

    arg_fill_enabled: bool
    """Ask the LLM for only the missing arguments of a tool call."""

    deadline_s: float | None
    """Wall-clock budget of a run, in seconds, or None."""

    hop_budget: int | None
    """Tool executions allowed per run, or None."""

    token_budget: int | None
    """Estimated prompt tokens above which history is summarised."""

    absolute_max_parallel: int
    """Hard cap on the branches of a parallel plan."""

    time_source: Callable[[], float]
    """Clock for deadlines and event timestamps."""

    error_recovery_config: ErrorRecoveryConfig | None
    """LLM error recovery settings; None uses the defaults."""

    background_tasks: BackgroundTasksConfig
    """Background task settings; ``sessions.proactive`` may replace them.
    """

    # Multi-action responses and auto sequencing.
    multi_action_sequential: bool
    """Queue the extra tool calls of one LLM response to run without
    another LLM call."""

    multi_action_read_only_only: bool
    """Queue only read-only tools."""

    multi_action_max_tools: int
    """Maximum extra tool calls queued from one response."""

    auto_seq_enabled: bool
    """Select the only ``auto_seq`` tool that accepts the last
    observation, without the LLM."""

    auto_seq_execute: bool
    """Also run that tool without another LLM step."""

    auto_seq_read_only_only: bool
    """Consider only read-only tools for auto sequencing."""

    # Run state and events.
    active_trajectory: Trajectory | None
    """Trajectory of the run in progress, or None between runs."""

    active_tracker: _ConstraintTracker | None
    """Budget tracker of the run in progress, or None between runs."""

    action_seq: int
    """Step counter stamped on step, stream and finish events; never
    reset."""

    event_callback: PlannerEventCallback | None
    """Called with each ``PlannerEvent``. Session dispatch sets it on the
    session's fork for the duration of each call."""

    event_buffer: list[PlannerEvent]
    """Events of the current run; saved to ``state_store`` at the end when
    the run has a trace id, then cleared."""

    steering: SteeringInbox | None
    """Steering inbox of the current call, or None."""

    # Pause and artifacts.
    pause_enabled: bool
    """Whether runs may pause; when False, pausing raises and guardrail
    PAUSEs become STOPs."""

    pause_records: dict[str, _PauseRecord]
    """Pause records by resume token, removed when resumed.

    Per instance (each session fork has its own); ``state_store`` keeps
    the durable copy.
    """

    state_store: StateStore | None
    """Durable store for pauses, events, memory and tool key-value data.
    """

    _artifact_store: ArtifactStore
    """Backing field of the ``artifact_store`` property."""

    artifact_registry: ArtifactRegistry
    """Artifacts of the current run, restored from trajectory metadata."""

    observation_guardrail: ObservationGuardrailConfig
    """Size limits for tool observations."""

    # Short-term memory.
    memory_config: ShortTermMemoryConfig
    """Short-term memory settings; strategy ``"none"`` disables memory."""

    memory_singleton: ShortTermMemory | None
    """Memory passed by the caller and used for every key, or None."""

    memory_by_key: dict[str, ShortTermMemory]
    """Memory per composite key, created on first use; shared with the
    per-session forks."""

    memory_persist_tasks: dict[str, asyncio.Task[None]]
    """Background memory saves in progress, per composite key; shared with
    the per-session forks."""

    memory_ephemeral_key: MemoryKey | None
    """Key used by runs that have none, created on first use."""

    memory_summarizer: (
        Callable[[Mapping[str, Any]], Awaitable[Mapping[str, Any]]] | None
    )
    """Coroutine that summarises memory turns, created on first use."""

    # Guidance counters: kept across runs, each selects a prompt tier.
    finish_repair_history_count: int
    """Successful finish repairs on this instance."""

    arg_fill_repair_history_count: int
    """Successful argument fills on this instance."""

    multi_action_history_count: int
    """LLM responses that held several actions."""

    render_component_failure_history_count: int
    """Failed rich output component calls."""

    # Guardrails.
    guardrail_gateway: GuardrailGateway | None
    """Gateway that evaluates guardrail events, or None."""

    guardrail_context: GuardrailContext | None
    """Guardrail context shared by every run; its ``available_tools`` is
    rewritten each run."""

    guardrail_run_id: str | None
    """Id set once per instance; each run's id is in its trajectory
    metadata."""

    guardrail_conversation_history_turns: int
    """Recent memory turns included in guardrail events."""

    _guardrail_stream_handler: _GuardrailStreamHandler | None
    """Queue that checks the current LLM call's streamed chunks; None
    between calls."""

    guardrail_stream_decision: GuardrailDecision | None
    """Enforced STOP or PAUSE set by a streamed chunk of the current LLM
    attempt; a STOP is never replaced."""

    def __init__(
        self,
        llm: str | Mapping[str, Any] | None = None,
        *,
        nodes: Sequence[Node] | None = None,
        catalog: Sequence[NodeSpec] | None = None,
        registry: ModelRegistry | None = None,
        llm_client: JSONLLMClient | None = None,
        max_iters: int = 8,
        temperature: float = 0.0,
        json_schema_mode: bool = True,
        system_prompt_extra: str | None = None,
        token_budget: int | None = None,
        pause_enabled: bool = True,
        state_store: StateStore | None = None,
        artifact_store: ArtifactStore | None = None,
        observation_guardrail: ObservationGuardrailConfig | None = None,
        summarizer_llm: str | Mapping[str, Any] | None = None,
        planning_hints: Mapping[str, Any] | None = None,
        repair_attempts: int = 3,
        max_consecutive_arg_failures: int = 3,
        arg_fill_enabled: bool = True,
        deadline_s: float | None = None,
        hop_budget: int | None = None,
        time_source: Callable[[], float] | None = None,
        event_callback: PlannerEventCallback | None = None,
        llm_timeout_s: float = 360.0,
        llm_max_retries: int = 3,
        use_native_reasoning: bool = True,
        reasoning_effort: str | None = None,
        reasoning_display: ReasoningDisplay = None,
        llm_fallback: ModelFallbackConfig | None = None,
        absolute_max_parallel: int = DEFAULT_MAX_PARALLEL,
        reflection_config: ReflectionConfig | None = None,
        reflection_llm: str | Mapping[str, Any] | None = None,
        tool_policy: ToolPolicy | None = None,
        stream_final_response: bool = False,
        final_response_model: type[BaseModel] | None = None,
        final_response_retries: int = 1,
        tool_call_mode: str = "prompted",
        llm_transport: str | None = None,
        short_term_memory: ShortTermMemory
        | ShortTermMemoryConfig
        | None = None,
        background_tasks: BackgroundTasksConfig | None = None,
        error_recovery: ErrorRecoveryConfig | None = None,
        multi_action_sequential: bool = False,
        multi_action_read_only_only: bool = True,
        multi_action_max_tools: int = 2,
        auto_seq_enabled: bool = False,
        auto_seq_execute: bool = False,
        auto_seq_read_only_only: bool = True,
        use_native_llm: bool = True,
        guardrail_gateway: GuardrailGateway | None = None,
        guardrail_conversation_history_turns: int = 1,
        tool_search: ToolSearchConfig | None = None,
        tool_examples: ToolExamplesConfig | None = None,
        skills: SkillsConfig | None = None,
        skills_provider: SkillProvider | None = None,
        skills_provider_factory: SkillProviderFactory | None = None,
        llm_context_hooks: Sequence[LLMContextHook] | None = None,
    ) -> None:
        """Create a planner; the class docstring describes the arguments."""
        # A ReactPlanner holds mutable per-run state, so one instance cannot
        # run two calls at once. run() and resume() therefore route each
        # session id to its own forked planner and run that session's calls
        # one at a time, while different sessions run concurrently. Callers
        # can keep reusing a single ReactPlanner.
        self._session_dispatch_enabled = True
        self._session_registry_lock = asyncio.Lock()
        self._session_locks = {}
        self._session_planners = {}
        self._fallback_run_lock = asyncio.Lock()

        # Keep the constructor arguments so fork() can build an equivalent
        # planner. Objects are kept by reference, not copied.
        self.init_kwargs = {
            "llm": llm,
            "nodes": nodes,
            "catalog": catalog,
            "registry": registry,
            "llm_client": llm_client,
            "max_iters": max_iters,
            "temperature": temperature,
            "json_schema_mode": json_schema_mode,
            "system_prompt_extra": system_prompt_extra,
            "token_budget": token_budget,
            "pause_enabled": pause_enabled,
            "state_store": state_store,
            "artifact_store": artifact_store,
            "observation_guardrail": observation_guardrail,
            "summarizer_llm": summarizer_llm,
            "planning_hints": dict(planning_hints)
            if isinstance(planning_hints, Mapping)
            else planning_hints,
            "repair_attempts": repair_attempts,
            "max_consecutive_arg_failures": max_consecutive_arg_failures,
            "arg_fill_enabled": arg_fill_enabled,
            "deadline_s": deadline_s,
            "hop_budget": hop_budget,
            "time_source": time_source,
            "event_callback": event_callback,
            "llm_timeout_s": llm_timeout_s,
            "llm_max_retries": llm_max_retries,
            "use_native_reasoning": use_native_reasoning,
            "reasoning_effort": reasoning_effort,
            "reasoning_display": reasoning_display,
            "llm_fallback": llm_fallback,
            "absolute_max_parallel": absolute_max_parallel,
            "reflection_config": reflection_config,
            "reflection_llm": reflection_llm,
            "tool_policy": tool_policy,
            "stream_final_response": stream_final_response,
            "final_response_model": final_response_model,
            "final_response_retries": final_response_retries,
            "tool_call_mode": tool_call_mode,
            "llm_transport": llm_transport,
            "short_term_memory": short_term_memory,
            "background_tasks": background_tasks,
            "error_recovery": error_recovery,
            "multi_action_sequential": multi_action_sequential,
            "multi_action_read_only_only": multi_action_read_only_only,
            "multi_action_max_tools": multi_action_max_tools,
            "auto_seq_enabled": auto_seq_enabled,
            "auto_seq_execute": auto_seq_execute,
            "auto_seq_read_only_only": auto_seq_read_only_only,
            "use_native_llm": use_native_llm,
            "guardrail_gateway": guardrail_gateway,
            "guardrail_conversation_history_turns": (
                guardrail_conversation_history_turns
            ),
            "tool_search": tool_search,
            "tool_examples": tool_examples,
            "skills": skills,
            "skills_provider": skills_provider,
            "skills_provider_factory": skills_provider_factory,
            "llm_context_hooks": list(llm_context_hooks or []),
        }
        _init_react_planner(
            self,
            llm,
            nodes=nodes,
            catalog=catalog,
            registry=registry,
            llm_client=llm_client,
            max_iters=max_iters,
            temperature=temperature,
            json_schema_mode=json_schema_mode,
            system_prompt_extra=system_prompt_extra,
            token_budget=token_budget,
            pause_enabled=pause_enabled,
            state_store=state_store,
            artifact_store=artifact_store,
            observation_guardrail=observation_guardrail,
            summarizer_llm=summarizer_llm,
            planning_hints=planning_hints,
            repair_attempts=repair_attempts,
            max_consecutive_arg_failures=max_consecutive_arg_failures,
            arg_fill_enabled=arg_fill_enabled,
            deadline_s=deadline_s,
            hop_budget=hop_budget,
            time_source=time_source,
            event_callback=event_callback,
            llm_timeout_s=llm_timeout_s,
            llm_max_retries=llm_max_retries,
            use_native_reasoning=use_native_reasoning,
            reasoning_effort=reasoning_effort,
            reasoning_display=reasoning_display,
            llm_fallback=llm_fallback,
            absolute_max_parallel=absolute_max_parallel,
            reflection_config=reflection_config,
            reflection_llm=reflection_llm,
            tool_policy=tool_policy,
            stream_final_response=stream_final_response,
            final_response_model=final_response_model,
            final_response_retries=final_response_retries,
            tool_call_mode=tool_call_mode,
            llm_transport=llm_transport,
            short_term_memory=short_term_memory,
            background_tasks=background_tasks,
            error_recovery=error_recovery,
            multi_action_sequential=multi_action_sequential,
            multi_action_read_only_only=multi_action_read_only_only,
            multi_action_max_tools=multi_action_max_tools,
            auto_seq_enabled=auto_seq_enabled,
            auto_seq_execute=auto_seq_execute,
            auto_seq_read_only_only=auto_seq_read_only_only,
            use_native_llm=use_native_llm,
            guardrail_gateway=guardrail_gateway,
            guardrail_conversation_history_turns=guardrail_conversation_history_turns,
            tool_search_config=tool_search,
            tool_examples_config=tool_examples,
            skills_config=skills,
            skills_provider=skills_provider,
            skills_provider_factory=skills_provider_factory,
        )
        self._guardrail_stream_handler = None
        self.guardrail_stream_decision = None
        self._llm_context_hooks = list(llm_context_hooks or [])

    def fork(
        self,
        *,
        catalog_filter: Callable[[NodeSpec], bool] | None = None,
        tool_policy: ToolPolicy | None = None,
        inherit_policy: bool = True,
        background_tasks: BackgroundTasksConfig
        | None
        | Literal["inherit"] = "inherit",
    ) -> ReactPlanner:
        """Create a new planner with the same configuration.

        The child is built from ``init_kwargs``, so changes made to this
        planner after construction are not carried over. It starts with its
        own run state (pause records, cost tracker, history counters), has
        no ``event_callback`` and does no session dispatch of its own.
        ``run`` and ``resume`` use it to give each session its own planner,
        and it suits background tasks, which need a separate instance
        because a planner holds per-run state.

        Args:
            catalog_filter: Optional predicate applied to each NodeSpec to
                restrict which tools the forked planner exposes.
            tool_policy: Optional runtime policy applied to the forked planner.
                When ``inherit_policy`` is True it is intersected/merged with
                the parent's policy.
            inherit_policy: When True, merge ``tool_policy`` with the parent
                planner's policy (intersecting allowed tools, unioning denied
                tools and required tags). When False, ``tool_policy`` replaces
                the parent's policy outright. Default: True.
            background_tasks: Background tasks configuration for the forked
                planner. Defaults to ``"inherit"``, which reuses the parent's
                configuration.

        Returns:
            A new ReactPlanner built from this planner's configuration.
        """
        init_kwargs = dict(self.init_kwargs or {})
        if tool_policy is not None:
            base_policy = init_kwargs.get("tool_policy")
            if inherit_policy and isinstance(base_policy, ToolPolicy):
                allowed: set[str] | None
                if base_policy.allowed_tools is None:
                    allowed = tool_policy.allowed_tools
                elif tool_policy.allowed_tools is None:
                    allowed = base_policy.allowed_tools
                else:
                    allowed = (
                        base_policy.allowed_tools & tool_policy.allowed_tools
                    )
                init_kwargs["tool_policy"] = ToolPolicy(
                    allowed_tools=allowed,
                    denied_tools=set(base_policy.denied_tools)
                    | set(tool_policy.denied_tools),
                    require_tags=set(base_policy.require_tags)
                    | set(tool_policy.require_tags),
                )
            else:
                init_kwargs["tool_policy"] = tool_policy
        base_catalog = init_kwargs.get("catalog")
        nodes = init_kwargs.get("nodes")
        registry = init_kwargs.get("registry")

        specs: list[NodeSpec]
        if isinstance(base_catalog, Sequence):
            specs = list(base_catalog)
        elif isinstance(nodes, Sequence) and isinstance(
            registry, ModelRegistry
        ):
            tool_search = init_kwargs.get("tool_search")
            specs = list(
                build_catalog(
                    nodes,
                    registry,
                    default_loading_mode=_default_loading_mode(
                        tool_search
                        if isinstance(tool_search, ToolSearchConfig)
                        else None
                    ),
                )
            )
        else:
            # The catalog cannot be rebuilt from init_kwargs (catalog is not a
            # Sequence, or registry is not a ModelRegistry). Reuse the tools
            # visible now, which leaves out deferred tools.
            specs = list(getattr(self, "specs", []) or [])

        if catalog_filter is not None:
            specs = [spec for spec in specs if catalog_filter(spec)]

        # Force catalog-based init to avoid depending on registry merging
        # behaviour.
        init_kwargs["catalog"] = specs
        init_kwargs["nodes"] = None
        init_kwargs["registry"] = None
        init_kwargs["event_callback"] = None
        if background_tasks != "inherit":
            init_kwargs["background_tasks"] = background_tasks

        child = ReactPlanner(**init_kwargs)
        # Child planners created for background tasks and per-session dispatch
        # should not themselves perform session dispatch; the dispatch happens
        # at the owning/root planner.
        child._session_dispatch_enabled = False
        return child

    def _extract_session_id(
        self,
        *,
        tool_context: Mapping[str, Any] | None,
        memory_key: MemoryKey | None,
    ) -> str | None:
        """Return the session id that dispatches a call, or None.

        ``tool_context["session_id"]`` takes precedence over
        ``memory_key.session_id``.
        """
        if tool_context is not None:
            value = tool_context.get("session_id")
            if value is not None:
                return str(value)
        if memory_key is not None:
            return str(memory_key.session_id)
        return None

    async def _get_or_create_session_runtime(
        self, session_id: str
    ) -> tuple[asyncio.Lock, ReactPlanner]:
        """Return the lock and the forked planner of ``session_id``.

        Both are created on first use and kept for the planner's lifetime.
        """
        async with self._session_registry_lock:
            lock = self._session_locks.get(session_id)
            if lock is None:
                lock = asyncio.Lock()
                self._session_locks[session_id] = lock
            planner = self._session_planners.get(session_id)
            if planner is None:
                planner = self.fork()
                # Share the memory maps with this planner, so callers that
                # reuse one ReactPlanner can still read memory_by_key (and
                # its pending saves) after a session's run.
                planner.memory_by_key = self.memory_by_key
                planner.memory_persist_tasks = self.memory_persist_tasks
                self._session_planners[session_id] = planner
            return lock, planner

    @property
    def artifact_store(self) -> ArtifactStore:
        """Return the configured artifact store (NoOp when disabled)."""
        return self._artifact_store

    @artifact_store.setter
    def artifact_store(self, store: ArtifactStore) -> None:
        """Replace the artifact store used from now on.

        Forks are built from ``init_kwargs`` and keep the store given at
        construction.
        """
        self._artifact_store = store

    async def run(
        self,
        query: str,
        *,
        input_parts: Sequence[ContentPart] | None = None,
        llm_context: Mapping[str, Any] | None = None,
        context_meta: Mapping[str, Any] | None = None,  # Deprecated
        tool_context: Mapping[str, Any] | None = None,
        memory_key: MemoryKey | None = None,
        steering: SteeringInbox | None = None,
        tool_visibility: ToolVisibilityPolicy | None = None,
    ) -> PlannerFinish | PlannerPause:
        """Run the planner on a query until it finishes or pauses.

        Calls with a session id (``tool_context["session_id"]`` or
        ``memory_key.session_id``) run on that session's forked planner,
        one at a time per session. Other calls run one at a time on this
        instance.

        Args:
            query: Natural language task description.
            input_parts: Image or audio parts appended to the first user
                message. None keeps the message text-only.
            llm_context: Context visible to the LLM (memories, status
                history, etc.). Must be a JSON-serialisable mapping; keep
                internal metadata such as tenant_id or trace_id out of it.
            context_meta: Deprecated alias of ``llm_context``, used only
                when ``llm_context`` is None. Emits a DeprecationWarning.
            tool_context: Tool-only context (callbacks, loggers, telemetry
                objects). Not visible to the LLM. May contain non-serialisable
                objects.
            memory_key: Optional explicit short-term memory key. If omitted,
                the planner may derive a key from `tool_context` using the
                configured memory isolation paths. If no key is available and
                memory is configured to require an explicit key, memory behaves
                as disabled for this call.
            steering: Optional steering inbox for injecting mid-run guidance
                into the planning loop.
            tool_visibility: Optional policy restricting which tools are
                visible for this call.

        Returns:
            PlannerFinish if the run finished, PlannerPause if it paused for
            human input.

        Raises:
            TypeError: If ``llm_context`` is not a JSON-serialisable mapping
                or ``tool_context`` is not a mapping.
            SteeringCancelled: If the steering inbox cancels the run.
            LLMError: The LLM client's error once its retries are exhausted,
                e.g. ``LLMTimeoutError``, ``LLMRateLimitError`` or
                ``LLMAuthError``. Bad-request errors, and context-length
                errors that compressing the trajectory does not fix, do not
                raise: the run finishes with an apology answer.
        """
        session_id = None
        if self._session_dispatch_enabled:
            session_id = self._extract_session_id(
                tool_context=tool_context, memory_key=memory_key
            )

        if session_id:
            (
                session_lock,
                session_planner,
            ) = await self._get_or_create_session_runtime(session_id)
            async with session_lock:
                # Swap the callback only while holding the lock, so an
                # overlapping call cannot restore it mid-run.
                previous_callback = session_planner.event_callback
                session_planner.event_callback = self.event_callback
                try:
                    return await session_planner.run(
                        query,
                        input_parts=input_parts,
                        llm_context=llm_context,
                        context_meta=context_meta,
                        tool_context=tool_context,
                        memory_key=memory_key,
                        steering=steering,
                        tool_visibility=tool_visibility,
                    )
                finally:
                    session_planner.event_callback = previous_callback

        # Fallback: serialize when no session_id is provided to avoid
        # corrupting shared mutable state.
        async with self._fallback_run_lock:
            previous = getattr(self, "steering", None)
            self.steering = steering
            try:
                return await _run_impl(
                    self,
                    query,
                    input_parts=input_parts,
                    llm_context=llm_context,
                    context_meta=context_meta,
                    tool_context=tool_context,
                    memory_key=memory_key,
                    tool_visibility=tool_visibility,
                )
            finally:
                self.steering = previous

    async def resume(
        self,
        token: str,
        user_input: str | None = None,
        *,
        tool_context: Mapping[str, Any] | None = None,
        memory_key: MemoryKey | None = None,
        steering: SteeringInbox | None = None,
        tool_visibility: ToolVisibilityPolicy | None = None,
    ) -> PlannerFinish | PlannerPause:
        """Resume a paused run from its resume token.

        The run continues with the trajectory, budgets and LLM cost saved
        with the pause. Calls are dispatched per session id like ``run``.

        Args:
            token: Resume token from a previous PlannerPause.
            user_input: Optional user response to the pause (e.g., approval
                decision).
            tool_context: Tool-only context (callbacks, loggers, telemetry
                objects). Not visible to the LLM. May contain non-serialisable
                objects. Overrides any tool_context captured in the pause
                record.
            memory_key: Optional explicit short-term memory key for the resumed
                session. If omitted, the planner may derive a key from
                `tool_context` using the configured memory isolation paths. If
                no key is available and memory is configured to require an
                explicit key, memory behaves as disabled for this call.
            steering: Optional steering inbox for injecting mid-run guidance
                into the planning loop.
            tool_visibility: Optional policy restricting which tools are
                visible for this call.

        Returns:
            PlannerFinish if the run finished, PlannerPause if it paused
            again.

        Raises:
            KeyError: If no pause record is found for the token. Records in
                memory are removed when resumed and are held by the
                session's forked planner, so without a ``state_store`` a
                token works once, in the same process and with the same
                session id. Also raised when the store fails to load the
                record. Tokens do not expire. Errors of the resumed run
                are raised as in ``run``.
        """
        session_id = None
        if self._session_dispatch_enabled:
            session_id = self._extract_session_id(
                tool_context=tool_context, memory_key=memory_key
            )

        if session_id:
            (
                session_lock,
                session_planner,
            ) = await self._get_or_create_session_runtime(session_id)
            async with session_lock:
                previous_callback = session_planner.event_callback
                session_planner.event_callback = self.event_callback
                try:
                    return await session_planner.resume(
                        token,
                        user_input=user_input,
                        tool_context=tool_context,
                        memory_key=memory_key,
                        steering=steering,
                        tool_visibility=tool_visibility,
                    )
                finally:
                    session_planner.event_callback = previous_callback

        async with self._fallback_run_lock:
            previous = getattr(self, "steering", None)
            self.steering = steering
            try:
                return await _resume_impl(
                    self,
                    token,
                    user_input=user_input,
                    tool_context=tool_context,
                    memory_key=memory_key,
                    tool_visibility=tool_visibility,
                )
            finally:
                self.steering = previous

    def resolve_memory_key(
        self,
        explicit: MemoryKey | None,
        tool_context: Mapping[str, Any] | None,
    ) -> MemoryKey | None:
        """Return the memory key of a run, or None when memory is off.

        Uses ``explicit`` when given, else a key built from
        ``tool_context`` through the memory isolation paths, else this
        planner's ephemeral key. Returns None when memory is disabled, or
        when the config requires an explicit key and none was found.
        """
        return _resolve_memory_key(self, explicit, tool_context)

    async def apply_memory_context(
        self,
        llm_context: dict[str, Any] | None,
        key: MemoryKey | None,
    ) -> dict[str, Any] | None:
        """Merge the short-term memory of ``key`` into the llm_context.

        The memory is hydrated from ``state_store`` first. Memory entries
        replace context keys of the same name. On any failure the context
        is returned unchanged.
        """
        return await _apply_memory_context(self, llm_context, key)

    async def maybe_record_memory_turn(
        self,
        query: str,
        result: PlannerFinish | PlannerPause,
        trajectory: Trajectory,
        key: MemoryKey | None,
    ) -> None:
        """Record a finished run's turn in the short-term memory of ``key``.

        Pauses are not recorded. The memory is then persisted to
        ``state_store``.
        """
        await _maybe_record_memory_turn(self, query, result, trajectory, key)

    async def run_loop(
        self,
        trajectory: Trajectory,
        *,
        tracker: _ConstraintTracker | None,
    ) -> PlannerFinish | PlannerPause:
        """Run the step loop over ``trajectory`` until it finishes or pauses.

        Sets ``active_trajectory`` and ``active_tracker`` while it runs and
        builds a fresh tracker when ``tracker`` is None. Unlike ``run`` it
        does no setup: no memory, LLM context hooks, tool visibility,
        guardrail run id or persistence.
        """
        return await _run_loop_impl(
            self,
            trajectory,
            tracker=tracker,
            error_recovery_config=self.error_recovery_config,
        )

    async def step(self, trajectory: Trajectory) -> PlannerAction:
        """Ask the LLM for the next action.

        Makes up to ``repair_attempts`` calls, adding a repair prompt after
        each invalid reply; output that never parses becomes a
        ``final_response`` action built from the raw text. A guardrail STOP
        or PAUSE also returns a ``final_response`` action and stores the
        decision in ``trajectory.metadata``. Uses native tool calls when
        ``tool_call_mode`` is ``"native"`` and the model supports them. LLM
        errors propagate; ``run_loop`` applies error recovery.
        """
        return await _step_impl(self, trajectory)

    async def execute_parallel_plan(
        self,
        action: PlannerAction,
        trajectory: Trajectory,
        tracker: _ConstraintTracker,
        artifact_collector: _ArtifactCollector,
        source_collector: _SourceCollector,
        *,
        action_seq: int,
    ) -> tuple[Any | None, PlannerPause | None]:
        """Run the branches of a parallel plan action, then its join.

        Returns the observation, or the pause if a branch paused.
        """
        return await execute_parallel_plan(
            self,
            action,
            trajectory,
            tracker,
            action_seq=action_seq,
            artifact_collector=artifact_collector,
            source_collector=source_collector,
        )

    async def build_messages(
        self, trajectory: Trajectory
    ) -> list[dict[str, Any]]:
        """Build the chat messages for the next LLM call.

        Older history is replaced by a summary once ``token_budget`` is
        exceeded.
        """
        return await build_messages(self, trajectory)

    def estimate_size(self, messages: Sequence[Mapping[str, Any]]) -> int:
        """Estimate the token size of ``messages`` (characters / 3.5)."""
        return _estimate_size(messages)

    async def critique_answer(
        self,
        trajectory: Trajectory,
        candidate: object,
    ) -> ReflectionCritique:
        """Critique a candidate answer with the reflection LLM.

        Uses ``reflection_client`` when ``use_separate_llm`` is set, else
        ``client``. Raises ``RuntimeError`` when reflection is not
        configured.
        """
        return await critique_answer(self, trajectory, candidate)

    async def request_revision(
        self,
        trajectory: Trajectory,
        critique: ReflectionCritique,
        *,
        on_stream_chunk: Callable[[str, bool], None] | None = None,
    ) -> PlannerAction:
        """Ask the LLM to revise the answer from the critique."""
        return await request_revision(
            self, trajectory, critique, on_stream_chunk=on_stream_chunk
        )

    async def generate_clarification(
        self,
        trajectory: Trajectory,
        failed_answer: object,
        critique: ReflectionCritique,
        revision_attempts: int,
    ) -> str:
        """Ask the LLM to explain why the query cannot be answered well."""
        return await generate_clarification(
            self, trajectory, failed_answer, critique, revision_attempts
        )

    def check_action_constraints(
        self,
        action: PlannerAction,
        trajectory: Trajectory,
        tracker: _ConstraintTracker,
    ) -> str | None:
        """Return why ``action`` breaks a constraint, or ``None``.

        Checks the hop budget, disallowed tools, parallel plan limits and
        the ordering hints, in that order.
        """
        hints = self.planning_hints
        node_name = action.next_node if action.is_tool_call() else None
        if node_name is not None and not tracker.has_budget_for_next_tool():
            limit = self.hop_budget if self.hop_budget is not None else 0
            return prompts.render_hop_budget_violation(limit)
        if node_name is not None and node_name in hints.disallow_nodes:
            return prompts.render_disallowed_node(node_name)
        if action.next_node == "parallel":
            violation = self._parallel_violation(action)
            if violation is not None:
                return violation
        if hints.ordering_hints and node_name is not None:
            return _ordering_violation(hints, trajectory, node_name)
        return None

    def _parallel_violation(self, action: PlannerAction) -> str | None:
        """Return why a parallel plan breaks a limit, or ``None``.

        Checks ``absolute_max_parallel``, the ``max_parallel`` hint and the
        ``sequential_only`` tools.
        """
        hints = self.planning_hints
        steps = action.args.get("steps")
        plan_len = len(steps) if isinstance(steps, list) else 0
        # Absolute system-level safety limit
        if plan_len > self.absolute_max_parallel:
            logger.warning(
                "parallel_limit_absolute",
                extra={
                    "requested": plan_len,
                    "limit": self.absolute_max_parallel,
                },
            )
            return prompts.render_parallel_limit(self.absolute_max_parallel)
        # Hint-based limit
        if hints.max_parallel is not None and plan_len > hints.max_parallel:
            return prompts.render_parallel_limit(hints.max_parallel)
        if not hints.sequential_only or not isinstance(steps, list):
            return None
        for item in steps:
            candidate = item.get("node") if isinstance(item, Mapping) else None
            if (
                isinstance(candidate, str)
                and candidate in hints.sequential_only
            ):
                return prompts.render_sequential_only(candidate)
        return None

    def record_hint_progress(
        self, node_name: str, trajectory: Trajectory
    ) -> None:
        """Record that a tool ran, advancing the ordering hints."""
        hints = self.planning_hints
        if not hints.ordering_hints:
            return
        state = trajectory.hint_state.setdefault(
            "ordering_state",
            {"completed": [], "warned": False},
        )
        completed = state.setdefault("completed", [])
        expected_index = len(completed)
        if (
            expected_index < len(hints.ordering_hints)
            and node_name == hints.ordering_hints[expected_index]
        ):
            completed.append(node_name)
            state["warned"] = False

    def build_failure_payload(
        self, spec: NodeSpec, args: BaseModel, exc: Exception
    ) -> dict[str, Any]:
        """Build the failure payload of a tool that raised."""
        return _build_failure_payload_impl(spec, args, exc)

    async def clamp_observation(
        self,
        observation: dict[str, Any],
        spec_name: str,
        trajectory_step: int,
    ) -> tuple[dict[str, Any], bool]:
        """Clamp a large observation, storing it as an artifact if allowed.

        Returns the observation, reduced if needed, and whether it was
        clamped. Artifacts are scoped to the run's session when the tool
        context has a ``session_id``.
        """
        scope: ArtifactScope | None = None
        traj = self.active_trajectory
        if traj is not None:
            tool_ctx = traj.tool_context
            if tool_ctx and isinstance(tool_ctx, dict):
                session_id = tool_ctx.get("session_id")
                if session_id:
                    scope = ArtifactScope(
                        session_id=str(session_id),
                        tenant_id=tool_ctx.get("tenant_id"),
                        user_id=tool_ctx.get("user_id"),
                        trace_id=tool_ctx.get("trace_id"),
                    )
        return await _clamp_observation_impl(
            observation=observation,
            spec_name=spec_name,
            trajectory_step=trajectory_step,
            config=self.observation_guardrail,
            artifact_store=self._artifact_store,
            artifact_registry=self.artifact_registry,
            active_trajectory=self.active_trajectory,
            emit_event=self.emit_event,
            time_source=self.time_source,
            scope=scope,
        )

    def build_final_payload(
        self,
        args: object,
        last_observation: object,
        artifacts: Mapping[str, Any],
        sources: Sequence[Mapping[str, Any]] | None,
    ) -> FinalPayload:
        """Build the final payload of a finished run."""
        return _build_final_payload_impl(
            args=args,
            last_observation=last_observation,
            artifacts=artifacts,
            sources=sources,
        )

    async def pause(
        self,
        reason: PlannerPauseReason,
        payload: Mapping[str, Any] | None = None,
    ) -> PlannerPause:
        """Pause the active run and return the pause.

        Records the pause like ``ctx.pause`` does, but does not stop the
        run: the caller must return the ``PlannerPause``. Nothing in the
        library calls it; tools pause through ``ctx.pause``.

        Raises:
            RuntimeError: If no run is active or pausing is disabled.
        """
        return await _pause_impl(self, reason, payload)

    async def pause_from_context(
        self,
        reason: PlannerPauseReason,
        payload: dict[str, Any],
        trajectory: Trajectory,
    ) -> PlannerPause:
        """Record a pause and raise to unwind the current tool call.

        It never returns: it raises ``_PlannerPauseError``, which the
        planner turns into the run's ``PlannerPause``. Used by
        ``ctx.pause`` and by guardrail pauses.

        Raises:
            RuntimeError: If pausing is disabled.
        """
        return await _pause_from_context_impl(
            self, reason, payload, trajectory
        )

    async def record_pause(
        self,
        pause: PlannerPause,
        trajectory: Trajectory,
        tracker: _ConstraintTracker | None,
    ) -> None:
        """Record a pause so the run can be resumed later.

        Saves the trajectory, budgets and LLM cost under the resume token,
        in memory and in ``state_store`` when it supports planner state.
        """
        await _record_pause_impl(self, pause, trajectory, tracker)

    async def load_pause_record(self, token: str) -> _PauseRecord:
        """Return the pause record of a resume token.

        A record held in memory is removed; one loaded from ``state_store``
        stays there.

        Raises:
            KeyError: If no record exists or the store fails to load it.
        """
        return await _load_pause_record_impl(self, token)

    def emit_event(self, event: PlannerEvent) -> None:
        """Emit a planner event for observability.

        Appends it to ``event_buffer``, logs it (stream chunks at debug
        level) and calls ``event_callback``, logging any exception it
        raises.
        """
        self.event_buffer.append(event)

        # Log the event (strip reserved logging keys to avoid collisions)
        payload = event.to_payload()
        for reserved in ("args", "msg", "levelname", "levelno", "exc_info"):
            payload.pop(reserved, None)
        log_fn = (
            logger.debug
            if event.event_type == "llm_stream_chunk"
            else logger.info
        )
        log_fn(event.event_type, extra=payload)

        # Invoke callback if provided
        if self.event_callback is not None:
            try:
                self.event_callback(event)
            except Exception:
                logger.exception(
                    "event_callback_error",
                    extra={
                        "event_type": event.event_type,
                        "step": event.trajectory_step,
                    },
                )

    def guardrails_enabled(self) -> bool:
        """Whether a guardrail gateway is configured."""
        return (
            self.guardrail_gateway is not None
            and self.guardrail_context is not None
        )

    def guardrails_enforced(self) -> bool:
        """Whether guardrail decisions are enforced (not shadow mode)."""
        if not self.guardrails_enabled():
            return False
        mode = getattr(
            getattr(self.guardrail_gateway, "config", None), "mode", "enforce"
        )
        return mode == "enforce"

    def build_guardrail_event(
        self,
        *,
        event_type: str,
        text_content: str | None = None,
        tool_name: str | None = None,
        tool_args: dict[str, Any] | None = None,
        payload: Mapping[str, Any] | None = None,
        trajectory: Trajectory | None = None,
    ) -> GuardrailEvent:
        """Build a guardrail event, with context from ``trajectory``.

        With a trajectory, the payload gains the last assistant output,
        the task scope and recent conversation turns, and the run id comes
        from the trajectory. Without one, the run id is
        ``guardrail_run_id`` or ``"unknown"``.
        """
        from .guardrails import GuardrailEvent

        merged_payload = dict(payload or {})
        if trajectory is not None:
            for key, value in self._guardrail_context_payload(
                trajectory
            ).items():
                merged_payload.setdefault(key, value)

        run_id = (
            _guardrail_run_id_impl(trajectory)
            if trajectory is not None
            else None
        )
        return GuardrailEvent(
            event_type=event_type,
            run_id=run_id or self.guardrail_run_id or "unknown",
            text_content=text_content,
            tool_name=tool_name,
            tool_args=tool_args,
            payload=merged_payload,
        )

    def _guardrail_context_payload(
        self, trajectory: Trajectory
    ) -> dict[str, Any]:
        """Return the context guardrail rules receive about ``trajectory``.

        Holds ``last_assistant`` and ``task_scope`` when they are known,
        and always ``conversation_history``: the last
        ``guardrail_conversation_history_turns`` turns from memory.
        """
        payload: dict[str, Any] = {}
        last_assistant = _last_assistant_text(trajectory)
        if last_assistant is not None:
            payload["last_assistant"] = last_assistant
        task_scope = _task_scope(trajectory)
        if task_scope is not None:
            payload["task_scope"] = task_scope
        history_turns = int(
            getattr(self, "guardrail_conversation_history_turns", 0) or 0
        )
        payload["conversation_history"] = _conversation_history(
            trajectory, history_turns
        )
        return payload

    async def evaluate_guardrail(
        self, event: GuardrailEvent
    ) -> GuardrailDecision | None:
        """Evaluate a guardrail event, if guardrails are enabled.

        Returns None when guardrails are off. In shadow mode the decision
        is still returned, so callers check ``guardrails_enforced()``
        before acting on it. Every decision a rule made is logged as
        ``guardrail_decision``; in shadow mode a decision that would have
        changed the run is also logged as ``guardrail_decision_shadow``.
        """
        if not self.guardrails_enabled():
            return None
        gateway = self.guardrail_gateway
        ctx = self.guardrail_context
        if gateway is None or ctx is None:
            return None
        decision = await gateway.evaluate(ctx, event)
        _log_guardrail_decision(
            decision, event, enforced=self.guardrails_enforced()
        )
        return decision

    def guardrail_decision_payload(
        self, decision: GuardrailDecision
    ) -> dict[str, Any]:
        """Return a guardrail decision as a JSON-serializable dict."""
        stop = decision.stop
        pause = decision.pause
        return {
            "action": decision.action.value,
            "rule_id": decision.rule_id,
            "reason": decision.reason,
            "decision_id": decision.decision_id,
            "severity": decision.severity.value,
            "effects": list(decision.effects),
            "stop": {
                "error_code": stop.error_code,
                "user_message": stop.user_message,
                "internal_reason": stop.internal_reason,
            }
            if stop is not None
            else None,
            "pause": {
                "scope": pause.scope,
                "approver_roles": list(pause.approver_roles),
                "prompt": pause.prompt,
                "timeout_s": pause.timeout_s,
            }
            if pause is not None
            else None,
        }

    def clear_guardrail_stream_decision(self) -> None:
        """Forget the stream decision before a new LLM attempt."""
        self.guardrail_stream_decision = None

    def _ensure_guardrail_stream_handler(self, trajectory: Trajectory) -> None:
        """Start a guardrail stream handler for ``trajectory`` if none runs.

        Does nothing when guardrails are off.
        """
        if not self.guardrails_enabled():
            return
        if self._guardrail_stream_handler is None:
            self._guardrail_stream_handler = _GuardrailStreamHandler(
                self, trajectory
            )

    def enqueue_llm_stream_chunk(
        self, trajectory: Trajectory, payload: dict[str, Any]
    ) -> None:
        """Emit an LLM stream chunk, through the guardrails when enabled.

        Does nothing when there is no ``event_callback``. Without
        guardrails the chunk is emitted at once. With guardrails (enforced
        or shadow) it is queued for evaluation, and the caller must
        ``await finalize_guardrail_stream()`` once the LLM call is over.
        """
        if self.event_callback is None:
            return
        if not self.guardrails_enabled():
            self.emit_event(
                PlannerEvent(
                    event_type="llm_stream_chunk",
                    ts=payload["ts"],
                    trajectory_step=payload["trajectory_step"],
                    extra=payload["extra"],
                )
            )
            return
        self._ensure_guardrail_stream_handler(trajectory)
        if self._guardrail_stream_handler is not None:
            self._guardrail_stream_handler.enqueue(payload)

    async def emit_guardrailed_llm_stream_chunk(
        self, trajectory: Trajectory, payload: dict[str, Any]
    ) -> None:
        """Evaluate an LLM stream chunk against the guardrails, then emit it.

        In enforce mode a STOP or PAUSE drops the chunk and is stored in
        ``guardrail_stream_decision`` (a PAUSE never replaces a STOP), and
        a REDACT emits the redacted text. In shadow mode the decision is
        only logged and the chunk is emitted unchanged.
        """
        from .guardrails.utils import apply_redactions_to_text

        text = payload["extra"].get("text", "")
        event = self.build_guardrail_event(
            event_type="llm_stream_chunk",
            text_content=text,
            payload={
                "phase": payload["extra"].get("phase"),
                "channel": payload["extra"].get("channel"),
            },
            trajectory=trajectory,
        )
        decision = await self.evaluate_guardrail(event)
        if not self.guardrails_enforced():
            decision = None  # Shadow mode: evaluated and logged only.
        if decision and decision.action.value in {"STOP", "PAUSE"}:
            # The chunk is dropped; the step ends or pauses the run once
            # the stream is done. A STOP is never replaced by a PAUSE.
            current = self.guardrail_stream_decision
            if current is None or current.action.value != "STOP":
                self.guardrail_stream_decision = decision
            return
        if (
            decision
            and decision.action.value == "REDACT"
            and decision.redactions
        ):
            redacted = apply_redactions_to_text(text, decision.redactions)
            payload = dict(payload)
            extra = dict(payload["extra"])
            extra["text"] = redacted
            payload["extra"] = extra
        self.emit_event(
            PlannerEvent(
                event_type="llm_stream_chunk",
                ts=payload["ts"],
                trajectory_step=payload["trajectory_step"],
                extra=payload["extra"],
            )
        )

    async def finalize_guardrail_stream(self) -> None:
        """Flush and close the guardrail stream handler.

        Waits until every queued chunk is evaluated and emitted.
        """
        if self._guardrail_stream_handler is None:
            return
        handler = self._guardrail_stream_handler
        self._guardrail_stream_handler = None
        await handler.close()

    def register_resource_callbacks(self) -> None:
        """Wire ToolNode resource update callbacks into planner events.

        Each distinct ToolNode in ``specs`` gets one callback.
        """
        seen: set[int] = set()
        for spec in self.specs:
            tool_node = spec.extra.get("tool_node")
            if tool_node is None or id(tool_node) in seen:
                continue
            seen.add(id(tool_node))

            set_callback = getattr(
                tool_node, "set_resource_updated_callback", None
            )
            if not callable(set_callback):
                continue

            namespace = spec.extra.get("namespace") or getattr(
                getattr(tool_node, "config", None), "name", "unknown"
            )
            set_callback(self._resource_update_emitter(str(namespace)))

    def _resource_update_emitter(
        self, namespace: str
    ) -> Callable[[str, Principal | None], None]:
        """Return the callback that turns a ToolNode's updates into events.

        An update from one user's MCP session becomes a ``resource_updated``
        event only in a run of that user (the run's ``tenant_id`` and
        ``user_id``); otherwise it is dropped. An update with no principal
        applies to every caller and is always emitted.
        """
        from ..tools.mcp_pool import principal_from_tool_context

        def _emit(uri: str, principal: Principal | None) -> None:
            """Emit ``resource_updated`` unless it is another user's update."""
            trajectory = self.active_trajectory
            if principal is not None and (
                trajectory is None
                or principal_from_tool_context(trajectory.tool_context or {})
                != principal
            ):
                logger.debug(
                    "resource_update_dropped",
                    extra={"uri": uri, "namespace": namespace},
                )
                return
            self.emit_event(
                PlannerEvent(
                    event_type="resource_updated",
                    ts=self.time_source(),
                    trajectory_step=len(trajectory.steps) if trajectory else 0,
                    extra={"uri": uri, "namespace": namespace},
                )
            )

        return _emit

    def _record_arg_event(
        self,
        trajectory: Trajectory,
        *,
        event_type: str,
        spec: NodeSpec,
        error_summary: str | None,
        placeholders: Sequence[str],
        placeholder_paths: Sequence[str],
        autofilled_fields: Sequence[str],
        source: str,
    ) -> None:
        """Record an invalid or suspect tool argument event.

        Appends an entry to ``trajectory.metadata["invalid_args"]`` (for
        ``planner_args_invalid``) or ``["suspect_args"]`` and bumps the
        matching count. Invalid arguments also bump the consecutive
        failure counts, overall and per tool, and the autofill rejection
        counts when fields were autofilled. Then emits the event.
        """
        metadata = trajectory.metadata
        key = (
            "invalid_args"
            if event_type == "planner_args_invalid"
            else "suspect_args"
        )
        entries = metadata.get(key)
        if not isinstance(entries, list):
            entries = []
            metadata[key] = entries

        entry = {
            "step": len(trajectory.steps),
            "tool": spec.name,
            "error_summary": error_summary,
            "placeholders": list(placeholders),
            "placeholder_paths": list(placeholder_paths),
            "autofilled_fields": list(autofilled_fields),
            "source": source,
            "ts": self.time_source(),
        }
        entries.append(entry)

        count_key = (
            "args_invalid_count"
            if event_type == "planner_args_invalid"
            else "args_suspect_count"
        )
        metadata[count_key] = int(metadata.get(count_key, 0)) + 1

        if event_type == "planner_args_invalid":
            metadata["consecutive_arg_failures"] = (
                int(metadata.get("consecutive_arg_failures", 0)) + 1
            )
            # Also track per-tool failures so one tool's repeated failures
            # aren't reset by successful calls to other tools
            per_tool_key = f"consecutive_arg_failures_{spec.name}"
            metadata[per_tool_key] = int(metadata.get(per_tool_key, 0)) + 1
            if autofilled_fields:
                # Track both global (for metadata reporting) and per-tool (for
                # threshold checks)
                metadata["autofill_rejection_count"] = (
                    int(metadata.get("autofill_rejection_count", 0)) + 1
                )
                autofill_per_tool_key = f"autofill_rejection_count_{spec.name}"
                metadata[autofill_per_tool_key] = (
                    int(metadata.get(autofill_per_tool_key, 0)) + 1
                )

        self.emit_event(
            PlannerEvent(
                event_type=event_type,
                ts=self.time_source(),
                trajectory_step=len(trajectory.steps),
                extra={
                    "tool": spec.name,
                    "error_summary": error_summary,
                    "placeholders": list(placeholders),
                    "placeholder_paths": list(placeholder_paths),
                    "autofilled_fields": list(autofilled_fields),
                    "source": source,
                },
            )
        )

    def apply_arg_validation(
        self,
        trajectory: Trajectory,
        *,
        spec: NodeSpec,
        action: PlannerAction,
        parsed_args: BaseModel,
        autofilled_fields: Sequence[str],
    ) -> str | None:
        """Validate tool arguments beyond their schema (placeholders, etc.).

        Returns the error message for the LLM when the arguments are
        rejected, else None.
        """
        return _apply_arg_validation_impl(
            trajectory=trajectory,
            spec=spec,
            action=action,
            parsed_args=parsed_args,
            autofilled_fields=autofilled_fields,
            record_arg_event=self._record_arg_event,
        )

    def extract_field_descriptions(self, spec: NodeSpec) -> dict[str, str]:
        """Return hints describing each argument of the tool."""
        return _extract_field_descriptions_impl(spec)

    def is_arg_fill_eligible(
        self,
        spec: NodeSpec,
        missing_fields: Sequence[str],
        trajectory: Trajectory,
    ) -> bool:
        """Whether the missing fields can be filled with the LLM."""
        return _is_arg_fill_eligible_impl(
            spec,
            missing_fields,
            trajectory,
            arg_fill_enabled=self.arg_fill_enabled,
        )

    def parse_arg_fill_response(
        self,
        raw: str,
        expected_fields: Sequence[str],
    ) -> dict[str, Any] | None:
        """Parse an arg-fill response into field values."""
        return _parse_arg_fill_response_impl(raw, expected_fields)

    async def attempt_arg_fill(
        self,
        trajectory: Trajectory,
        spec: NodeSpec,
        missing_fields: list[str],
    ) -> dict[str, Any] | None:
        """Ask the LLM for the missing argument values."""
        return await _attempt_arg_fill_impl(
            trajectory=trajectory,
            spec=spec,
            missing_fields=missing_fields,
            build_messages=self.build_messages,
            client=self.client,
            cost_tracker=self.cost_tracker,
            emit_event=self.emit_event,
            time_source=self.time_source,
        )

    async def attempt_finish_repair(
        self,
        trajectory: Trajectory,
        action: PlannerAction,
        *,
        action_seq: int,
    ) -> str | None:
        """Ask the LLM for the answer a finish action left out."""
        return await _attempt_finish_repair_impl(
            trajectory=trajectory,
            action=action,
            build_messages=self.build_messages,
            client=self.client,
            cost_tracker=self.cost_tracker,
            emit_event=self.emit_event,
            time_source=self.time_source,
            system_prompt_extra=self.system_prompt_extra,
            action_seq=action_seq,
        )

    async def ensure_structured_final(
        self,
        trajectory: Trajectory,
        action: PlannerAction,
        *,
        action_seq: int,
    ) -> None:
        """Validate the finish action's structured payload, repairing it.

        Asks the LLM for up to ``final_response_retries`` corrections. If
        none validates, ``args["structured"]`` is removed and a warning is
        added to ``args["warnings"]``. Does nothing without
        ``final_response_model``.
        """
        if self.final_response_model is None:
            return
        await _ensure_structured_final_impl(
            trajectory=trajectory,
            action=action,
            final_response_model=self.final_response_model,
            final_response_schema=self.final_response_schema or {},
            retries=self.final_response_retries,
            build_messages=self.build_messages,
            client=self.client,
            cost_tracker=self.cost_tracker,
            emit_event=self.emit_event,
            time_source=self.time_source,
            action_seq=action_seq,
        )

    async def attempt_graceful_failure(
        self,
        trajectory: Trajectory,
        *,
        action_seq: int,
    ) -> str | None:
        """Ask the LLM for a user-facing message after repeated failures.

        Used when a tool's argument validation keeps failing. On success
        the message is streamed as answer chunks; returns None if the call
        fails or its reply cannot be parsed.
        """
        return await _attempt_graceful_failure_impl(
            trajectory=trajectory,
            build_messages=self.build_messages,
            client=self.client,
            cost_tracker=self.cost_tracker,
            emit_event=self.emit_event,
            time_source=self.time_source,
            system_prompt_extra=self.system_prompt_extra,
            action_seq=action_seq,
        )

    def parse_finish_repair_response(self, raw: str) -> str | None:
        """Parse a finish repair response into the answer."""
        return _parse_finish_repair_response_impl(raw)

    def record_invalid_response(
        self,
        trajectory: Trajectory,
        *,
        attempt: int,
        raw: str,
        error: ValidationError,
        salvage_action: PlannerAction | None,
        will_retry: bool,
    ) -> None:
        """Record an LLM response that failed action validation."""
        _record_invalid_response_impl(
            trajectory=trajectory,
            attempt=attempt,
            raw=raw,
            error=error,
            salvage_action=salvage_action,
            will_retry=will_retry,
            time_source=self.time_source,
            emit_event=self.emit_event,
        )

    def finish(
        self,
        trajectory: Trajectory,
        *,
        reason: Literal["answer_complete", "no_path", "budget_exhausted"],
        payload: object,
        thought: str,
        constraints: _ConstraintTracker | None = None,
        error: str | None = None,
        metadata_extra: Mapping[str, Any] | None = None,
    ) -> PlannerFinish:
        """Build the run's PlannerFinish and emit the ``finish`` event.

        Used for every finish reason, so ``payload`` is the answer or, for
        ``no_path`` and ``budget_exhausted``, the last observation or an
        error. The metadata holds the steps, artifacts, sources, cost,
        constraints and repair counts; an ``llm_context`` or
        ``tool_context`` that is not JSON-serialisable is reported as
        ``{}``. Successful repairs are added to the instance's history
        counters.
        """
        # Safely serialize contexts - they may contain non-JSON-serializable
        # objects
        llm_context_safe: dict[str, Any] | None = None
        if trajectory.llm_context is not None:
            try:
                llm_context_safe = json.loads(
                    json.dumps(
                        dict(trajectory.llm_context), ensure_ascii=False
                    )
                )
            except (TypeError, ValueError):
                llm_context_safe = None
        tool_context_safe: dict[str, Any] | None = None
        if trajectory.tool_context is not None:
            try:
                tool_context_safe = json.loads(
                    json.dumps(
                        dict(trajectory.tool_context), ensure_ascii=False
                    )
                )
            except (TypeError, ValueError):
                tool_context_safe = None

        metadata: dict[str, Any] = {
            "reason": reason,
            "thought": thought,
            "steps": trajectory.to_history(),
            "step_count": len(trajectory.steps),
            "artifacts": dict(trajectory.artifacts),
            "sources": list(trajectory.sources),
            "llm_context": llm_context_safe or {},
            "tool_context": tool_context_safe or {},
        }
        metadata["cost"] = self.cost_tracker.snapshot()
        if constraints is not None:
            metadata["constraints"] = constraints.snapshot()
        if error is not None:
            metadata["error"] = error
        if metadata_extra:
            metadata.update(metadata_extra)
        if trajectory.metadata:
            metadata["trajectory_metadata"] = dict(trajectory.metadata)

        metadata["validation_failures_count"] = int(
            trajectory.metadata.get("validation_failures_count", 0)
        )
        metadata["repair_attempts"] = int(
            trajectory.metadata.get("repair_attempts", 0)
        )
        metadata["salvage_used"] = bool(
            trajectory.metadata.get("salvage_used", False)
        )
        metadata["args_invalid_count"] = int(
            trajectory.metadata.get("args_invalid_count", 0)
        )
        metadata["args_suspect_count"] = int(
            trajectory.metadata.get("args_suspect_count", 0)
        )
        metadata["consecutive_arg_failures"] = int(
            trajectory.metadata.get("consecutive_arg_failures", 0)
        )
        metadata["autofill_rejection_count"] = int(
            trajectory.metadata.get("autofill_rejection_count", 0)
        )
        metadata["arg_fill_success_count"] = int(
            trajectory.metadata.get("arg_fill_success_count", 0)
        )
        metadata["arg_fill_failure_count"] = int(
            trajectory.metadata.get("arg_fill_failure_count", 0)
        )
        metadata["finish_repair_success_count"] = int(
            trajectory.metadata.get("finish_repair_success_count", 0)
        )
        metadata["finish_repair_failure_count"] = int(
            trajectory.metadata.get("finish_repair_failure_count", 0)
        )
        # Used by streaming UIs to correlate the final done event with the
        # step_start action_seq that began the finishing step.
        metadata["answer_action_seq"] = self.action_seq

        # Add this run's repairs to the instance's history counters, which
        # select the tier of repair guidance in later runs.
        self.finish_repair_history_count += int(
            metadata.get("finish_repair_success_count", 0) or 0
        )
        self.arg_fill_repair_history_count += int(
            metadata.get("arg_fill_success_count", 0) or 0
        )

        # Emit finish event
        extra_data: dict[str, Any] = {
            "reason": reason,
            "cost": metadata["cost"],
            "answer_action_seq": self.action_seq,
        }
        if error:
            extra_data["error"] = error
        self.emit_event(
            PlannerEvent(
                event_type="finish",
                ts=self.time_source(),
                trajectory_step=len(trajectory.steps),
                thought=thought,
                extra=extra_data,
            )
        )

        logger.info(
            "planner_finish",
            extra={
                "reason": reason,
                "step_count": len(trajectory.steps),
                "thought": thought,
            },
        )

        return PlannerFinish(reason=reason, payload=payload, metadata=metadata)


__all__ = [
    "FinalPayload",
    "JoinInjection",
    "ParallelCall",
    "ParallelJoin",
    "PlannerAction",
    "PlannerEvent",
    "PlannerEventCallback",
    "PlannerFinish",
    "PlannerPause",
    "ReactPlanner",
    "ReflectionConfig",
    "ReflectionCriteria",
    "ReflectionCritique",
    "Trajectory",
    "TrajectoryStep",
    "TrajectorySummary",
    "_sanitize_json_schema",
]
