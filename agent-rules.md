# Agent Architecture Rules
Authoritative engineering contract for any AI agent (Claude, Gemini, GPT, Kiro-driven or otherwise) committing code to this repository. This file is enforced, not advisory — see Section 15 for what is machine-checked vs. human-reviewed.

Design assumption: this system serves many concurrent tenants under sustained production load, not a single developer's local session. Every rule below is written against that assumption. If a rule would only make sense for one user at a time, it does not belong here.

---

## 0. Non-Negotiables
- No agent commits directly to `main`. All changes land on a feature branch and merge via PR with required status checks green (Section 15).
- No agent may edit this file (`agent-rules.md`) or `.github/workflows/*` as part of a code task. Rule changes are a separate, explicitly-labeled human-reviewed PR.
- An agent that cannot complete a task within its declared scope (Section 7) stops and reports, rather than expanding scope to "finish."
- No agent identity may approve or merge its own PR. Merge requires a human reviewer, full stop — a green CI run is necessary, not sufficient.

---

## 1. FastAPI & Pydantic V2
- 100% strict type hinting. No `def` without full parameter and return type annotations. Enforced by `mypy --strict`, not `--ignore-missing-imports`.
- Pydantic v2 models exclusively for request/response bodies. No raw `dict`, no `**kwargs` passthrough to a route body, no bare `JSONResponse(content=some_dict)` for structured data.
- Every route declares `response_model` explicitly. An endpoint returning an ORM object directly (leaking internal columns) is a violation.
- Business domains are isolated into their own `APIRouter` with their own Pydantic schema module — no shared "god schema" file.
- Every route has an explicit error contract: which HTTP status codes it can return and under what Pydantic error model, not ad hoc `HTTPException(500, str(e))`.

## 2. PostgreSQL & Supabase (via Supavisor Pooler)
- Production connection strings route through port 6543 (Transaction Mode) only. Port 5432 direct connections are test/migration-only and must be labeled as such in config.
- SQLAlchemy engine initialized with `poolclass=NullPool` in production — Supavisor already pools; a client-side pool on top of a serverless pooler is a resource-exhaustion bug, not an optimization.
- Every filtered or joined column (`.where()`, `.join()`, foreign keys) has a matching index. A migration that adds a filter column without an accompanying index is rejected.
- `statement_timeout` set at the connection/session level (e.g. 5s for request-path queries) so one runaway query cannot hold a pooled connection under load.

## 3. Asynchronous SQLAlchemy 2.0
- `select()` + `execute()` only. `session.query()` is a rejected pattern, checked automatically (Section 15).
- Eliminate N+1 proactively: any relationship accessed inside a loop must be pre-loaded with `selectinload()` or `joinedload()`.
- All transactions run inside `async with AsyncSession(engine) as session:` or via FastAPI `Depends` — no module-level session, no session held across an `await` boundary that involves an external HTTP call.
- No blocking (sync) DB or I/O calls inside an `async def` route or LangGraph node without `run_in_executor` / `asyncio.to_thread`. A sync call blocking the event loop degrades every concurrent tenant, not just the caller.

## 4. LangGraph & LangChain Orchestration
- Graph state is a bounded, strongly declared `TypedDict` — no open-ended `dict[str, Any]` state.
- Every graph run is checkpointed with a unique `thread_id` scoped to `(tenant_id, user_id, session_id)`, not just a random UUID — memory isolation must be traceable back to a tenant, not merely unique.
- Graphs stream via `async for event in graph.astream(...)`. Synchronous `.invoke()` in a request path is a violation unless the endpoint is explicitly documented as batch/offline.
- Node functions must be idempotent or explicitly marked non-idempotent with a retry guard — LangGraph checkpoint replay will re-run nodes on failure recovery.

## 5. LlamaIndex & High-Volume Vector Search
- Every retrieval call is pre-filtered by `tenant_id` (and `user_id` where applicable) at the vector store query layer, not filtered post-hoc in Python after an unfiltered fetch. Post-hoc filtering is a data leak waiting to happen.
- Hybrid retrieval (BM25 + dense embeddings) is the default; a pure dense-only retriever requires an explicit documented exception.
- Vector index metadata must include `tenant_id` as an indexed/filterable field, not a payload-only field — filterable at the ANN layer, not scanned.

## 6. LangSmith Observability
- Every LLM-backed chain/graph carries `.with_config({"run_name": ..., "tags": [...], "metadata": {"tenant_id": ...}}))`. Tagging without tenant_id in metadata makes traces useless for multi-tenant debugging.
- Exceptions and Pydantic validation failures propagate with full stack — no bare `except Exception: pass` or `except Exception: return None` swallowing trace-relevant failures.

---

## 7. Change Scope & Diff Containment
- Every agent task declares its file scope before writing code. Touching a file outside declared scope is a violation, even for "obviously related" cleanup.
- Diff budget: 40 changed lines / 3 files per commit by default. A task requiring more must be explicitly labeled `[scope:large]` in the commit/PR description — unlabeled oversized diffs fail CI (Section 15).
- No speculative abstraction — no new base classes, plugin systems, or config layers unless the current task requires them today.
- The diff budget is a size proxy, not a complexity check — a diff under budget can still be over-engineered for the task described. Reviewers reject unexplained padding (added abstractions, unrequested refactors, extra config) even when the line count passes CI. If the PR description doesn't explain why every changed line was necessary for the stated task, that's a review-block, independent of the automated check.

## 8. Testing & Coverage Gate
- No merge without a passing test run. Minimum one test per new/changed endpoint or function: primary path + one failure path.
- Coverage floor enforced in CI (`--cov-fail-under`); a PR that drops coverage below the floor fails, not just "new code untested."
- Multi-tenant isolation must have an explicit test class: tenant A's request can never read/mutate tenant B's rows. This is not optional given Section 13.

## 9. Secrets & Config
- No credentials, connection strings, or keys in code — not as defaults, not in comments, not in test fixtures.
- All config loaded via a Pydantic `BaseSettings` class reading environment variables. `.env` gitignored; `.env.example` committed with keys only.
- Secret scanning runs on every push (Section 15); a detected secret fails the build regardless of branch.

## 10. Migrations
- All schema changes via Alembic. No `Base.metadata.create_all()` outside test bootstrap.
- Every migration implements a real `downgrade()` — not `pass`.
- CI applies every migration against a clean test database (`alembic upgrade head`) before tests run; a migration that doesn't apply cleanly fails the build.

## 11. Dependency Management
- Dependencies pinned via lockfile (`requirements.lock` / `poetry.lock` / `uv.lock`). An agent adding a dependency must update the lockfile in the same commit.
- Dependency vulnerability scan (`pip-audit` or equivalent) runs in CI; a new high/critical CVE fails the build.

## 12. Security
- Input validation is Pydantic's job, not manual `if` checks scattered through handlers.
- CORS allowlist is explicit origins — `allow_origins=["*"]` with credentials enabled is a rejected pattern.
- Rate limiting on any endpoint that triggers an LLM call or a DB write, scoped per-tenant, not global — one noisy tenant should not throttle every other tenant.
- AuthN/AuthZ resolved via a FastAPI dependency, not re-implemented per route. Every route handler receives a typed `CurrentUser`/`CurrentTenant` object, never a raw token to parse itself.

## 13. Multi-Tenancy & Isolation
- Every tenant-scoped table carries a `tenant_id` column with a composite index `(tenant_id, id)` at minimum.
- No query reaches the database without a `tenant_id` filter applied at the repository/query-builder layer — not left to the route handler to remember.
- Postgres Row-Level Security (RLS) enabled as defense-in-depth on tenant tables, in addition to (not instead of) application-layer filtering.
- Cross-tenant access is tested explicitly (Section 8), not assumed safe because the ORM layer "should" filter correctly.

## 14. Concurrency & Load Characteristics
- Given `NullPool` + Supavisor, define and document the max concurrent DB connections this service can open under peak load, so an autoscaling event doesn't exhaust the pooler's connection ceiling.
- DB-heavy or LLM-call-heavy endpoints get an explicit concurrency guard (semaphore or queue), not unlimited fan-out per request.
- No sync/blocking call inside an async request path or LangGraph node without offloading — restated from Section 3 because under load this is the single most common way a "working" service falls over.

## 15. Enforcement Severity Tiers
Not every violation deserves the same response. Treating all of them identically either makes the pipeline too brittle to use (everything hard-blocks, humans start disabling checks out of friction) or too soft to trust (everything is overridable, so nothing is actually enforced). Split by reversibility and blast radius, not by convenience:

**Hard-block — no override exists, ever, regardless of label or commit message:**
- Secret/credential literal detected (Section 9)
- Migration missing a real `downgrade()` (Section 10)
- Tenant-isolation test failure (Section 13)
- CORS wildcard origin combined with `allow_credentials=True` (Section 12)
- Critical/high dependency CVE (Section 11)
- `agent-rules.md` or `.github/workflows/*` modified outside a dedicated rules-change PR (Section 0)

**Flexible — overridable, but only via a human-applied signal, never an agent-authored one:**
- Diff budget (Section 7) — override requires a human-applied PR label, not a commit message the agent itself writes. (The `[scope:large]` commit-tag approach described earlier in this doc is a starting point only — treat it as gameable until it's wired to a label a human applies, not text an agent can add to its own commit.)
- Coverage floor on generated/boilerplate code (Section 8)
- Missing `response_model` on a documented streaming route (Section 1)

If a check isn't clearly in one of these two lists, that's a sign the check is underspecified — fix that before adding it to CI.

## 16. Human Escalation Triggers
An agent stops and requests explicit human sign-off — rather than proceeding, however confident — when a task touches:
- Authentication or authorization logic (login, token issuance/validation, permission checks)
- Billing, payment, or usage-metering code
- A column/table drop or rename in a migration
- Row-Level Security policy changes
- Any weakening or disabling of an existing CI check, including this compliance script
- Cross-tenant query logic (anything touching how `tenant_id` filtering is applied or bypassed)

These are stop-conditions, not slow-down-and-be-careful conditions. The agent does not attempt a "safe version" of the change unilaterally — it produces a plan and waits.

## 17. Liability & Accountability
This file enforces *process* — traceable authorship, required review, automated gates. It does not and cannot make an AI agent liable for anything; liability is an organizational/legal concept, not a CI outcome. Say the ownership explicitly so it isn't silently unassigned:
- The human who approves and merges a PR is the accountable owner of record for that change, regardless of which agent authored it.
- Agent commit identities (Section 18) exist so a bad change can be traced to which agent/run produced it — for debugging and process improvement, not to assign it blame in place of the approving human.
- If your organization needs actual liability allocation (contractual, insurance, compliance), that's a decision for legal/leadership to document separately — this file cannot substitute for it.

## 18. Cost & Resource Guardrails
Multi-tenant load makes unbounded resource use a production incident, not just a slow response:
- Per-request cap on LLM calls (e.g. a single request may not fan out into unbounded chain-of-chain calls without an explicit max-call ceiling).
- Retry loops on chain/node failure have a max attempt count and capped exponential backoff — no unbounded retry-until-success.
- Vector search `top_k` has a hard ceiling enforced at the query layer, not left to caller discretion.
- Per-tenant rate limiting (Section 12) doubles as a cost control — one tenant's runaway usage should degrade gracefully, not consume budget/capacity meant for others.

## 19. Tool Use & Function Calling
- Every tool exposed to an LLM has a strict Pydantic/JSON-schema signature — no tool with an untyped or all-optional schema is registered.
- Tool-call arguments are validated against schema before execution. Malformed arguments are rejected and returned to the model as a typed error, never silently coerced or best-effort parsed.
- Tools are idempotent, or explicitly guarded against duplicate execution — a model retrying a call after a timeout must not double-write or double-charge.
- Destructive tools (delete, payment, schema change) require a gate that is not itself LLM-decidable. "Ask the model if it's sure" is not a confirmation step; a hard-coded policy check or human approval is.

## 20. Output Validation & Prompt-Injection Defense
- Any LLM output destined for structured use (API response, DB write, tool argument) is parsed against a Pydantic schema. Unparseable output is a handled error path, not passed through.
- Untrusted content — retrieved documents, tool results, user input — is never concatenated into a system-level instruction without clear delimitation, and a model's tool permissions never expand based on content it merely reads. (Full rationale and injection patterns: `llm-engineering-standards.md`.)

## 21. Evaluation Gate
- A versioned golden dataset (representative inputs + expected behavior) exists per agent/chain.
- CI runs the eval suite on any change touching a prompt, chain, or model/version string. A regression against the eval baseline fails the build the same as a failing unit test — including on a bare model-version bump, which is a behavior change, not a config no-op.

## 22. MCP Server Usage
- An agent is granted only the specific MCP tools its task requires — not a blanket connection to every registered server.
- MCP tool calls go through the same schema-validation and destructive-action gating as Section 19.
- Every MCP call has a timeout and circuit breaker; an unresponsive MCP server must not hang the agent run indefinitely.

## 23. Enforcement Mapping
Every rule above is either machine-checked or human-reviewed. If it's neither, it's not actually a rule — it's a hope.

| Rule area | Enforced by | Mechanism |
|---|---|---|
| Strict typing (1) | CI | `mypy --strict` |
| Lint/style | CI | `ruff check` + `ruff format --check` |
| `session.query()` ban (3) | CI | custom AST check (`scripts/check_agent_compliance.py`) |
| `NullPool` present (2) | CI | custom check |
| Secrets in code (9) | CI | secret scan (gitleaks) |
| Dependency CVEs (11) | CI | `pip-audit` |
| Migration validity (10) | CI | `alembic upgrade head` against clean DB |
| Coverage floor (8) | CI | `pytest --cov-fail-under` |
| Diff budget (7) | CI | custom diff-size check against base ref |
| Tenant isolation (13) | CI + review | required test class + human review on any query-layer change |
| Vector pre-filtering (5) | Human review | not reliably AST-checkable; flagged in PR template checklist |
| Rules-file integrity (Sec 0) | Repo settings | branch protection + CODEOWNERS on `agent-rules.md` |
| No self-merge (Sec 0) | Repo settings | branch protection requiring reviewer ≠ author |
| Escalation triggers (16) | Human review | PR template checklist; not reliably auto-detectable, treat as reviewer responsibility |
| Cost/resource ceilings (18) | CI + human review | static check for missing max-retry/top_k config where feasible; otherwise reviewer checklist |
| Tool schema strictness (19) | CI | schema-lint on tool registration; reject untyped/all-optional tool signatures |
| Destructive-tool gating (19) | Human review | not automatable — reviewer verifies gate isn't LLM-decidable |
| Output schema validation (20) | CI | static check: any DB write / tool arg path must pass through a Pydantic model |
| Prompt-injection handling (20) | Human review | design judgment, see `llm-engineering-standards.md` |
| Eval regression (21) | CI | golden-dataset eval run; fails build on regression or on prompt/model-version diff with no eval run |
| MCP least privilege (22) | Human review | reviewer verifies tool grant list matches task scope |

**Note:** chunking, retrieval re-ranking, context-window budgeting, agent memory design, multi-agent coordination, and latency/cost strategy are intentionally *not* in this table — they're design judgment, not something CI can mechanically pass/fail. They're covered as reviewed (not machine-gated) guidance in the companion document `llm-engineering-standards.md`. Putting them in this file as unenforced prose would just recreate the "curl and forget" problem this file exists to avoid.

## 24. Repo Protection
- Branch protection on `main`: required PR review, required status checks (Section 15) all green, no force-push.
- `CODEOWNERS` entry requiring a human (not an agent identity) to approve any change to `agent-rules.md` or `.github/workflows/`.
- Agent commit identities are distinguishable in git history (dedicated bot user or `Co-authored-by` trailer) so a rules violation can be traced to which agent/run produced it.
