# 05 — Model Gateway and Inference Fabric

## 1. Purpose

The Model Gateway is the only supported path from agents/runtime code to inference providers. Agents request capabilities or a logical model profile; the gateway chooses and invokes a concrete model under policy.

## 2. Request contract

A normalized `ModelRequest` includes:

- request ID;
- run/turn/task/agent IDs;
- correlation and causation IDs;
- logical profile;
- required modalities;
- messages/content blocks;
- tool definitions;
- structured-output schema;
- minimum context size;
- latency preference;
- maximum cost;
- privacy/data class;
- provider allow/deny list;
- local-only/remote-allowed;
- retry/fallback policy;
- streaming preference;
- deterministic/cache policy;
- cancellation token;
- context manifest ID.
- optional provider-native reasoning effort.

The request must not contain raw provider credentials.

## 3. Model catalog

Persist for each model:

- provider and provider model ID;
- model version/alias;
- modalities;
- context window;
- maximum output;
- tool-calling support;
- parallel tool support;
- structured-output support;
- streaming support;
- reasoning controls;
- pricing;
- rate limits;
- region/data handling;
- trust/privacy class;
- measured health;
- latency history;
- quality/evaluation profile;
- local resource requirements;
- enabled/deprecated state.

## 4. Logical model profiles

Ship examples:

- `reasoning-large`
- `reasoning-medium`
- `coding-large`
- `coding-fast`
- `research-fast`
- `vision-large`
- `embedding-default`
- `reranker-default`
- `local-private`
- `cheap-worker`

A profile defines constraints and ranking weights, not one hardcoded provider.

## 5. Routing algorithm

1. Resolve logical profile.
2. Filter disabled/unhealthy models.
3. Filter by required modality/capabilities.
4. Filter by provider/workspace/privacy policy.
5. Filter by context size.
6. Filter by budget and rate state.
7. Check local GPU/model availability if relevant.
8. Score candidates by quality, task fit, latency, cost, cache state, health, and operator preference.
9. Reserve resource/quota lease.
10. Choose primary and ordered fallbacks.
11. Emit route decision with explanation.
12. Invoke through provider adapter.

Routing must be deterministic for the same state snapshot where possible.

## 6. Provider adapter interface

Each adapter implements:

- health check;
- capability discovery;
- request translation;
- tool-schema translation;
- structured-output strategy;
- streaming;
- usage extraction;
- error normalization;
- cancellation;
- provider metadata redaction.

Initial adapters:

- Anthropic
- OpenAI
- Google Gemini
- Amazon Bedrock Converse
- OpenAI-compatible endpoint
- OpenRouter
- Ollama local and Ollama Cloud
- vLLM

OpenRouter uses the OpenAI-compatible wire adapter plus explicit catalog, reasoning, and
continuation metadata handling. The OpenAI, Anthropic, Google, and Bedrock adapters use their
installed LangChain integrations; those integrations are optional dependencies and the API
reports them unavailable rather than pretending they are configured.

Health separates discovery reachability, credential configuration, authentication, and
invocation readiness. A public catalog response is not proof that inference is usable:
OpenRouter may return its model library without a key, but the provider remains
`missing_credential` and unhealthy for invocation until `OPENROUTER_API_KEY` is configured.

### Provider-native reasoning controls

Reasoning is a route capability, not a generic prompt modifier. Each registered route may
advertise:

- capability `reasoning`;
- `metadata.reasoning_control`, describing the native provider control;
- an exact, non-empty `metadata.reasoning_efforts` list;
- provenance for the discovered/profile-derived metadata.

An omitted/null request value means the provider default. Boolean-native Ollama models expose
`none` and `enabled`; those values are not relabeled as medium/high. Tiered models accept only
their advertised native levels. Unsupported values fail validation before the provider call.

When a reasoning response enters a tool loop, opaque provider continuation state—such as
signed Anthropic blocks, Gemini thought signatures, or OpenRouter reasoning details—is kept
out of canonical/user-visible content, carried to the next causal call, and pinned to the
provider/model route that created it. It must never cross a fallback adapter.

## 7. Response contract

Normalized `ModelResponse`:

- request ID;
- provider/model/version;
- content blocks;
- tool calls;
- structured response;
- finish reason;
- input/output/cache/reasoning token counts where available;
- cost;
- latency;
- provider request ID;
- warnings;
- route attempts;
- trace/event references;
- validation state.

Streaming deltas must be composable into this final response.

## 8. Structured output

Prefer provider-native structured output when compatible. Otherwise use a tool/schema strategy.

All structured responses must:

- validate against Pydantic/JSON Schema;
- record validation/repair attempts;
- stop after configured retry limit;
- expose validation failure to the agent/runtime as a typed error.

## 9. Retry and fallback

Error classes:

- transient provider;
- rate limited;
- timeout;
- overloaded;
- invalid request;
- policy denial;
- content/data policy;
- context overflow;
- schema validation;
- cancellation.

Fallback is allowed only when:

- request policy permits;
- privacy/provider restrictions remain satisfied;
- structured/tool capability remains compatible;
- cost ceiling remains satisfied.

Every attempt emits events.

## 10. Caching

V1 may support:

- deterministic embedding cache;
- model response cache only for explicitly cacheable requests;
- provider prompt caching metadata;
- route-decision cache for short-lived health snapshots.

Cache keys must include model/version, normalized request, tool schema, structured-output schema, and policy-relevant context.

Do not cache secret-bearing or high-sensitivity requests unless policy explicitly permits encrypted caching.

## 11. Local inference resource manager

Track:

- model loaded/unloaded;
- GPU/CPU/RAM requirement;
- compatible worker;
- queue;
- load time;
- idle timeout;
- exclusive/shared lease;
- current requests;
- health.

The gateway requests a lease; it does not manage GPU processes directly.

## 12. Events

Minimum:

- `model.route_requested`
- `model.route_selected`
- `model.request_started`
- `model.response_delta`
- `model.request_completed`
- `model.request_failed`
- `model.request_cancelled`
- `model.fallback_started`
- `model.rate_limited`
- `model.usage_recorded`
- `model.health_changed`

## 13. Acceptance

- route same logical profile to different providers based on policy;
- deny disallowed provider;
- fail over on transient error;
- preserve structured-output validation;
- cancel a streaming call;
- meter and display usage/cost;
- explain route choice;
- handle local unavailable model;
- pass fake-provider integration tests without external billing.
