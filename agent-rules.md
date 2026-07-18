# Agent Architecture Rules
Authoritative engineering contract for any AI agent (Claude, Gemini, GPT, Kiro-driven or otherwise) committing code to this repository. This file is enforced, not advisory — see Section 15 for what is machine-checked vs. human-reviewed.

Design assumption: this system serves many concurrent tenants under sustained production load, not a single developer's local session. Every rule below is written against that assumption. If a rule would only make sense for one user at a time, it does not belong here.

---

## 0. Non-Negotiables
- No agent commits directly to `main`. All changes land on a feature branch and merge via PR with required status checks green (Section 15).
- No agent may edit this file (`agent-rules.md`) or `.github/workflows/*` as part of a code task. Rule changes are a separate, explicitly-labeled human-reviewed PR.
- An agent that cannot complete a task within its declared scope (Section 7) stops and reports, rather than expanding scope to "finish."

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

## 15. Enforcement Mapping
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

## 16. Repo Protection
- Branch protection on `main`: required PR review, required status checks (Section 15) all green, no force-push.
- `CODEOWNERS` entry requiring a human (not an agent identity) to approve any change to `agent-rules.md` or `.github/workflows/`.
- Agent commit identities are distinguishable in git history (dedicated bot user or `Co-authored-by` trailer) so a rules violation can be traced to which agent/run produced it.
