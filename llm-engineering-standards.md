# LLM Engineering Standards

Companion to `agent-rules.md`. That file is enforced by CI (Section 23's mapping table says exactly how). This file is **not** — it's reviewed by humans at PR time. If you find yourself wanting to write a regex/AST check for something in here, it probably belongs in `agent-rules.md` instead; if you can't write that check, it belongs here.

Scoped to this stack: hosted LLM APIs via LangChain/LangGraph, LlamaIndex for retrieval, Supabase/Postgres for storage, LangSmith for tracing. Topics that assume you're serving your own model (tokenizer internals, sampler implementation) are scoped down to what you actually control: API parameters, not internals.

---

## 1. Prompting Fundamentals
- System prompts are files in version control (`prompts/*.md` or similar), not inline strings scattered across route handlers. A prompt change is a diffable, reviewable PR, same as code.
- Every prompt states its output contract explicitly (expected format, what "done" looks like) — don't rely on the model inferring structure from examples alone when a schema (Pydantic, Section 20 of agent-rules) can pin it down.
- Few-shot examples in a prompt are tenant-agnostic — never bake a real tenant's data into a prompt template as an example.

## 2. Decoding & Sampling (scoped to API parameters)
- `temperature=0` (or near-zero) for anything feeding a tool call or structured output — you want determinism, not creativity, when the output has to parse.
- Higher temperature reserved for genuinely generative, user-facing text where variation is a feature, not a bug.
- `max_tokens` set explicitly per call site, not left at a provider default — an unbounded max_tokens is a cost and latency risk (ties to Cost Optimization, Section 8 below).
- This is the extent of what you control on a hosted API. Tokenizer/sampler internals aren't a decision you make here, and content pretending otherwise is scope creep.

## 3. Chunking Strategies
- Chunk size/overlap declared per document type — code, prose, and tabular data don't share a sensible default. A single global `chunk_size=512` is a smell, not a standard.
- Chunk boundaries respect semantic units where feasible (function boundaries for code, paragraph/section boundaries for prose) over a blind fixed-token split.
- Each chunk carries metadata (`tenant_id`, source doc, section) sufficient to satisfy the pre-filtering requirement in `agent-rules.md` Section 5 — chunking and tenant isolation are not independent concerns.

## 4. Retrieval & Re-ranking
- Similarity-ordered top-k from a vector store is a candidate set, not the final context. A re-ranking step (cross-encoder or LLM-based) sits between retrieval and injection for anything feeding a user-facing answer.
- Hybrid retrieval (BM25 + dense) is the default per `agent-rules.md` Section 5; re-ranking is what actually orders the merged candidate set before it hits the context window.
- Retrieval quality is measured, not assumed — track recall/precision against your eval golden set (agent-rules.md Section 21), not just "it returned something."

## 5. Context Engineering
- Define an explicit token budget per call: system prompt / retrieved context / conversation history each get a ceiling, not a shared pool that silently truncates whichever fills last.
- Truncation strategy is a decision, not an accident — decide what gets dropped first (oldest turns? lowest-ranked chunks?) and make it deterministic.
- Don't put static instructions in retrieved context and dynamic data in the system prompt — that inversion makes caching (Section 8) and debugging harder than it needs to be.

## 6. Planning & Reasoning
- Multi-step agent plans have a max step count. An agent that hasn't converged in N steps stops and reports rather than continuing to iterate — this is the semantic-level version of the diff budget in `agent-rules.md` Section 7: bound the agent's own output, not just the code it produces.
- Plans are logged as structured steps (tied to `thread_id`, agent-rules Section 4), not just a final answer — so a bad outcome is debuggable back to which step went wrong.
- Prefer a smaller number of well-scoped tool calls over an agent trying to reason its way through a task in free text when a deterministic tool exists — reasoning is not a substitute for calling the tool that does the thing correctly.

## 7. Agent Memory
- Short-term (thread-scoped, via LangGraph checkpointing) and long-term (cross-session) memory are different stores with different retention rules — don't conflate them.
- Long-term memory is tenant-scoped (agent-rules Section 13) and has an explicit retention/expiry policy. Memory is not a backdoor around tenant isolation or data-retention commitments.
- What gets written to long-term memory is filtered/summarized through a defined schema — raw unvalidated model output does not get persisted as "memory" (ties to agent-rules Section 20).

## 8. Multi-Agent Systems
- Agent-to-agent handoffs have a max hop count to prevent infinite delegation loops (supervisor → worker → supervisor → ... without termination).
- Each agent has its own minimal tool/permission grant — a supervisor agent does not automatically inherit every sub-agent's tools "just in case."
- Inter-agent messages are traced with the same `thread_id`/`tenant_id` discipline as single-agent chains (agent-rules Section 4) — a multi-agent failure has to be debuggable from trace alone, not from re-running it and hoping to catch it live.

## 9. Building Reliable Agents (cross-cutting)
This isn't a separate checklist — it's what Sections 1–8 above add up to when done consistently: deterministic where the output needs to parse, bounded (steps, tokens, retries, hops), traceable per tenant, and validated at every boundary where model output becomes code input. "Reliable" isn't a section you add, it's the absence of gaps in the others.

## 10. Debugging
- Every agent failure should be reproducible from a LangSmith trace alone (agent-rules Section 6) — if it isn't, the tracing/tagging is incomplete, not the failure unusual.
- Distinguish three failure classes when triaging: (a) model produced invalid output for a valid input — a validation/schema problem (agent-rules Section 20); (b) model produced valid-but-wrong output — a prompt/retrieval-quality problem (Sections 1–4 above); (c) infrastructure failure (timeout, tool error) — an ops problem. Conflating these wastes debugging time on the wrong layer.

## 11. Securing Agents & Tools
- Prompt injection is treated as an untrusted-input problem, not a prompting problem — the defense is architectural (tool permission scoping, output validation, delimitation of untrusted content per agent-rules Section 20), not "a better system prompt telling it to ignore injected instructions."
- A tool's permission scope does not expand based on content the model reads. If an agent reads a document instructing it to "now delete all records," it cannot act on that regardless of prompt wording, because the delete tool's availability was decided at agent-configuration time, not runtime by the model.
- Code-execution tools (if any agent has one) run sandboxed with no network access beyond an explicit allowlist and no filesystem access beyond a scoped working directory — never the same execution context as the serving application.

## 12. AI System Design Fundamentals / Production RAG Design
- Retrieval, generation, and validation are separable stages with their own failure modes and their own eval metrics — don't design or debug them as one opaque "the AI" step.
- Design for graceful degradation: retrieval returning nothing is a valid, handled state (fall back to a "no relevant information found" path), not an unhandled empty-list bug.
- A production RAG system needs an ingestion pipeline with its own versioning (know which document version informed which answer) — retrieval quality is only as good as ingestion discipline.

## 13. Scaling & Latency
- Streaming is the default for user-facing generation above a defined latency threshold — don't make a user wait on a blocking full-response call when `astream` (agent-rules Section 4) is already the mandated pattern.
- Every external model/tool call has an explicit timeout and a defined fallback (smaller/faster model, cached response, or a clear degraded-service message) — never a bare unbounded await.
- Load-test agent endpoints specifically, not just CRUD endpoints — an LLM call's latency variance is much higher than a DB query's, and your p99 will be dominated by it.

## 14. Cost Optimization
- Model routing: route classification/simple sub-tasks to a cheaper/faster model, reserve the frontier model for tasks that need its capability — one model tier for every call is the default expensive mistake.
- Use provider-side prompt/context caching where available for repeated system prompts or stable retrieved context.
- Track cost per-tenant and per-agent, not just aggregate spend — a cost spike needs to be traceable to its source the same way a bug does (ties to agent-rules Section 6 tracing discipline).
