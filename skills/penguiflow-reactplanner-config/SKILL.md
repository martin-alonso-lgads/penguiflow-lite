---
name: penguiflow-reactplanner-config
description: Configure PenguiFlow ReactPlanner in production codebases (native LLM adapter, tool discovery + deferred activation, skills packs, allowlists/visibility policies, rich output, A2A router integration, guardrails, and background tasks) with safe defaults and troubleshooting.
---

# PenguiFlow ReactPlanner Config (Enterprise)

Use this skill when you need to **wire, audit, or harden** a ReactPlanner integration:
- Keep the **native LLM layer** (the default, `use_native_llm=True`) and keep JSON schema mode reliable.
- Explain or rollout the built-in **reflection loop** for post-answer quality control via [[penguiflow-reflection-loop]].
- Turn on **tool discovery** (`tool_search`/`tool_get`) with **deferred tool activation**.
- Enable **skills** (`skill_search`/`skill_get`/`skill_list`) and keep them safe under allowlists.
- Wire **runtime skills providers** (`skills_provider` / `skills_provider_factory`) for persona- or request-scoped skills.
- Optionally enable **draft-only skill authoring** with `skill_propose`.
- Enforce **tool allowlists / per-tenant visibility** without breaking discovery.
- Expose agents over **A2A** inside an existing FastAPI app using router-first integration.
- (Optional) Enable **rich output** tools and **background tasks** safely.

For copy/paste-ready templates and a full “golden config”, read:
- `references/reactplanner-config-templates.md`
  - Includes thinking effort (`reasoning_effort`), budgeting (`deadline_s`/`hop_budget`/`token_budget`), HITL (pause/resume + `state_store`), steering, and background tasks (`tasks.*`).
  - Includes pre-flight `llm_context_hooks` pattern for injecting external memory context.

## Workflow (do this in order)

### 1) Find the single source of truth for planner config
- Locate where `ReactPlanner(...)` is constructed (often a factory like `build_planner()` or `AppConfig.planner()`).
- Consolidate planner knobs into one place (avoid sprinkling params across call sites).
- If your app is multi-tenant or session-based, ensure you have a stable `session_id` you can pass in `tool_context`.

### 2) Use the native LLM adapter (the default)
- `use_native_llm` defaults to `True`; `False` selects the deprecated LiteLLM client for every client the planner builds. A custom `llm_client` replaces only the main client; string `summarizer_llm`, `reflection_llm` and memory `summarizer_model` still get native clients. It needs `penguiflow-lite[llm]`, and provider credentials are checked when the planner is built. LLM tracing (`PENGUIFLOW_LLM_TRACING`) only works on the native adapter.
- Pass `llm` as either a string (e.g. `"openai/gpt-4o"`) or a dict with credentials:
  - `{"model": "openai/gpt-4o", "api_key": "...", "base_url": "..."}`.
- Keep `json_schema_mode=True` and `temperature=0.0` for planner stability.

### 3) Enable tool discovery + deferred activation (so prompts stay small)
Use `ToolSearchConfig(enabled=True, default_loading_mode=DEFERRED, activation_scope="session")` and **require**:
- `tool_context["session_id"]` is present for every `run()` / `resume()` call (string).
- An **always-visible** tool set stays visible even when most tools are deferred.

Always-visible tools (best practice; keep visible and allowed):
- Discovery: `tool_search`, `tool_get`
- Skills: `skill_search`, `skill_get`, `skill_list`
- Background tasks (only if your catalog has them): `tasks.*`
- Rich output (only if enabled): the `RICH_OUTPUT_TOOLS` set in `references/reactplanner-config-templates.md`; see [[penguiflow-rich-output]] for the tools themselves.

There is no `finish` tool to keep visible: the planner ends a run with the `final_response` opcode (`next_node: "final_response"`), which isn't a catalog tool, so policies and deferred loading can't hide it.

Scoping discovery without rewriting the query (optional):
- `tool_search(args={"query": "send", "tags": ["mail", "write"]})` — AND match against the
  tool's **declared** tags (auto-expanded name tokens are ignored by this filter).
- `tool_search(args={"query": "send", "namespace": "microsoft_365"})` — match tools whose
  name equals the namespace or starts with `<namespace>.`. Dot-prefix only; `_` and `:` are
  not separators.
- Filters compose as AND with each other, with the query, and with `task_type` (skills).
  Empty defaults preserve legacy behavior.
- `skill_search` accepts the same `tags` / `namespace` args with identical semantics.

### 4) Enforce allowlists without breaking discovery (ToolPolicy + ToolVisibilityPolicy)
Use both layers when needed:
- `ToolPolicy` (planner init): coarse, global allow/deny list and tag requirements.
- `ToolVisibilityPolicy` (per `run()`): dynamic filtering per tenant/user/request **without** rebuilding the planner.

Hard rule: if you apply a visibility policy, it must still include the always-visible tools listed above, or the planner will lose discovery/skills mid-run.

### 5) Enable Skills (PenguiFlow skills subsystem)
- Configure `SkillsConfig(enabled=True, skill_packs=[...], redact_pii=True, top_k=...)` and pass it as `ReactPlanner(skills=...)`.
- Packs are loaded into the SQLite skill store at planner init when `SkillsConfig.enabled=True`; the relevant skills then go into the system prompt at the start of each run.
- Pack skills are **global**: every tenant and project sees them, whatever the pack's `scope_mode`. Don't put tenant-private guidance in packs. For per-tenant skills use a runtime provider that filters on `tool_context["tenant_id"]` and returns nothing when it's missing. See [[penguiflow-runtime-skills-pack]].
- For runtime/persona skills, pass `skills_provider=...` or `skills_provider_factory=...` into `ReactPlanner(...)`.
- Runtime providers are Python API only; they compose with local packs, and runtime skills win on name collisions.
- Skills can declare applicability metadata:
  - `required_tool_names`
  - `required_namespaces`
  - `required_tags`
- Applicability is enforced against the request's allowed capability set, so skills only surface when the matching tools/namespaces/tags are active.

### 5a) Draft new skills safely (optional)
- Enable `SkillsConfig(..., proposal=SkillProposalConfig(enabled=True))` to expose `skill_propose`.
- `skill_propose` drafts a structured skill only; it does **not** persist anything.
- Keep persistence/review in the host product (for example, your own admin UI/API).

### 6) Enable rich output (optional)
Rich output (charts, tables, forms, interactive HITL components) is owned by [[penguiflow-rich-output]]. From the planner-config side, two things matter: call `attach_rich_output_nodes(registry, config=RichOutputConfig(enabled=True, ...))` and include the returned nodes in your catalog; and add rich-output tool names to the always-visible set **only if** rich output is enabled. Everything else (components, schemas, builders, interactive HITL) lives in the rich-output skill.

### 7) Background tasks + steering (optional)
- Pass `background_tasks=BackgroundTasksConfig(enabled=True)` if your host app wires `tasks.*` tools (e.g., `tasks.spawn`) and a task service. On the planner, `enabled` only adds the background-task guidance to the system prompt; the tools come from your catalog and need `tool_context["task_service"]`.
- Task limits (concurrency, counts per session, runtime) are `SessionLimits` on `SessionManager(limits=...)`, not planner config. `BackgroundTasksConfig` rejects unknown fields.
- Provide `steering=SteeringInbox(...)` to `run()` / `resume()` if you need live operator steering or external cancellation.

### 7a) Streaming final responses (optional)
- Set `stream_final_response=True` on `ReactPlanner` to stream the synthesized final answer to clients.
- The underlying `JSONLLMClient` protocol accepts `stream` and `on_stream_chunk` parameters; the planner wires these through automatically when streaming is enabled.
- Frontends consume the stream as `llm_stream_chunk` planner events (with `extra["channel"] == "answer"`) delivered through your `event_callback`; see [[penguiflow-streaming]] for shipping them over SSE/WebSocket.
- Hard rule: streaming is a final-response affordance; intermediate planner steps remain non-streamed JSON.

### 8) Expose the agent over A2A without a standalone server
Wrap the planner in an `A2AService` and mount it with the router-first binding:

```python
from penguiflow.planner import ToolVisibilityPolicy
from penguiflow_a2a import A2AConfig, A2AService, install_a2a_http

service = A2AService(
    planner,
    agent_card=agent_card,
    config=A2AConfig(agent_url="https://agent.example.com"),
    tool_visibility=a2a_visibility,   # ToolVisibilityPolicy applied to every A2A run
)
install_a2a_http(app, service)
```

- Use `install_a2a_http(app, service)` when the host app owns the FastAPI instance.
- Use `create_a2a_http_router(service)` when the host app wants explicit `include_router(...)` composition.
- Keep `create_a2a_http_app(service)` only as the convenience path for standalone agents.

Each A2A task is one `planner.run()`: the A2A `contextId` becomes `tool_context["session_id"]` (per-conversation serialization and memory), a `PlannerPause` becomes `input-required` and the next message to that task resumes it, and a cancel request (`CancelTask`) cancels through steering. The tenant (or `A2AConfig.default_tenant`) lands in both `tool_context["tenant_id"]` and `tool_context["tenant"]`, so short-term memory, artifacts and session KV are scoped per tenant with the default `MemoryIsolation`. A2A carries no user identity, so the memory user is `"anonymous"` unless you pass a `user_id` in `A2AService(tool_context=...)`. Details in [[penguiflow-a2a-integration]].

Practical rules:
- Keep `/.well-known/agent-card.json` installed at the app level, not inside a reusable router.
- Let the A2A router own `A2AService` startup/shutdown via router lifespan when directly included.
- Do not add app-global validation handlers just for A2A routes; parse and map A2A request errors inside the binding so unrelated host routes keep normal FastAPI behavior.

### 9) Adapt planner behavior for A2A callers
If the same planner serves both human UI traffic and downstream A2A callers:
- `A2AService` sets `tool_context["delivery_channel"] = "a2a"` on every A2A run (override it via the service's static `tool_context=` if needed). Add `tool_context={"response_mode": "text_only"}` when useful.
- Pass `tool_visibility=ToolVisibilityPolicy(...)` to `A2AService` to hide UI-only and rich-output tools such as `render_component`, `describe_component`, `ui_form`, `ui_confirm`, and `ui_select_option`.
- Add matching prompt or `llm_context` guidance (keyed on `delivery_channel`) so the planner returns fully materialized text or JSON instead of relying on rendered components the downstream agent cannot see.

Use this pattern when:
- an agent serves a UI client and is also exposed through A2A
- a background-task agent delegates to another planner agent over A2A
- rich output is valuable for humans but lossy for machine-to-machine callers

## Troubleshooting (fast checks)
- `tool_search is not configured`: `ToolSearchConfig.enabled` is False or you didn’t include planner init that builds the `ToolSearchCache`.
- `activation_scope='session' requires tool_context['session_id']`: you enabled session activation but aren’t passing `session_id`.
- `skill_search is not configured`: the tool ran on a planner with no skill provider (you added the skill tools to your own catalog with `SkillsConfig.enabled=False`). With skills enabled, check that the `skill_*` tools aren't filtered out and that packs loaded (`skill_pack_missing` / `skill_pack_invalid` warnings).
- The LLM calls `skill_propose` but no such tool exists: `skills.proposal.enabled` is False, so the tool isn't registered.
- `ValidationError` on `BackgroundTasksConfig`: the config still sets a removed field (limits now live in `SessionLimits`).
- Runtime skills not appearing: confirm the custom provider is injected, the request's `ToolVisibilityPolicy` still allows the relevant tools, and the skill's applicability metadata matches those allowed tools/tags/namespaces.
- Rich output tools missing: you didn’t attach nodes via `attach_rich_output_nodes(...)` or they were filtered out by policy.
- A2A routes return `422` instead of A2A problem details: confirm route handlers still use FastAPI `Request` injection and that A2A validation is handled inside the binding, not via host-app exception overrides.
- Downstream A2A callers get incomplete answers: confirm UI/rich-output tools are hidden via `A2AService(tool_visibility=...)` and your prompt guidance keys on `delivery_channel="a2a"`.

## References
- Templates and knob-by-knob guidance: `references/reactplanner-config-templates.md`
