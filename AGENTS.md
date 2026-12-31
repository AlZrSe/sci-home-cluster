# Scientific Home Cluster — Agent Instructions

## MANDATORY: Use Agent Team Workflow
All development work MUST follow the agent-team workflow with PM, SWE, QA, and On-Call Engineer roles. Direct implementation without proper grooming, implementation, and verification cycles is prohibited. See the "Agent-Team Workflow" section below for details.

## Quick Reference
Distributed platform for running scientific workloads on a home GPU cluster.
**Phase 1**: Backend Foundation (FastAPI + SQLite + Syncthing sync). Frontend ✅ Complete. Worker Agent ✅ Implemented. MCP ✅ Implemented. Docker/Production ✅ Done.

| Area | Command |
|------|---------|
| Frontend dev | `cd frontend && npm run dev` |
| Frontend build | `cd frontend && npm run build` (type-blind; `vite build` does not check types) |
| Frontend typecheck | `cd frontend && npm run typecheck` (the gate) |
| Frontend e2e types | `cd frontend && npm run typecheck:e2e` (advisory report; prints 8 known errors, exits 0) |
| Frontend lint | `cd frontend && npm run lint` |
| Frontend test | `cd frontend && npm test` (vitest unit + integration; e2e is `npm run test:e2e`) |
| Backend lint | `ruff check . && ruff format --check . && mypy .` (all three from the repository **root**; `--check`, not the bare formatter — see below) |
| Backend test | `pytest --cov=backend` |
| Build agent exe | `python scripts/build_agent.py` (wrappers: `scripts\build-agent.cmd`, `scripts\build-agent.ps1`, `scripts/build-agent.sh`) |
| Build app exe | `python scripts/build_app.py` (after building frontend) |
| **After agent code changes** | **MANDATORY**: Run the publish wrapper (`scripts\publish-agent.cmd` on Windows, `scripts/publish-agent.sh` on Linux) which builds the agent and publishes `run-agent.exe` to the **Syncthing folder root** (`syncthing/run-agent.exe` on Windows, `syncthing/run-agent` on Linux) so all nodes pick up the updated agent. The CI `build-agent` job does this on merge, but local changes must be published manually before testing. |
| **CI** | `.github/workflows/ci.yml` — six jobs, no edges: `backend-gates`, `frontend-gates`, `compose-suite`, `e2e` (required) plus `build-agent`, `build-app` (non-required). Push or PR to `main`; weekly Monday 06:17 UTC; manual dispatch. Four required status checks on `main`. |
| Compose test | `make test-compose` (**opt-in, destructive-adjacent** — creates and deletes `shc-e2e-*` volumes, never `shc-data`/`shc-state`; needs Docker; see `docker/README.md` §"Testing the compose file") |
| API server | `uvicorn backend.main:app --reload` |
| Worker agent | `run-agent --node-id node-01` (needs `SYNCTHING_ROOT` set; see README "Worker Agent") |

### The gates are only meaningful on the pinned toolchain

`pyproject.toml` pins `ruff==0.5.0`, `mypy==1.0.0`, `pytest==8.0.0`, `pytest-asyncio==0.23.8`.
**A virtualenv that does not honour those pins reports a false red.** A venv on Python 3.14
with current starlette yields "19 failed / 28 errors" in `test_cors`/`test_auth`/`test_main`/
`test_websocket`, purely because `starlette.testclient.Client(app=...)` is no longer accepted —
and on ruff 0.17 the formatter wants to reformat 14 already-correct files while mypy 2.4
reports 17 errors in untouched code. None of that is real.

Build the environment from the pins before trusting any gate result:

```bash
uv venv --python 3.12 .venv-gates
uv pip install --python .venv-gates/bin/python -e ".[dev]"
```

`.venv-gates/`, `.venv/` and `venv/` are all excluded from mypy and gitignored. If a gate looks
red, check the tool versions (`ruff --version`, `mypy --version`, `pytest --version`) **before**
investigating the code — a version mismatch is the likeliest explanation and the most expensive
one to chase.

### Two spellings of the lint gate that are not the gate

- **`ruff format .` is a formatter, not a check.** It rewrites files and exits 0, so wired into a
  pipeline it would pass on unformatted code. The gate is `ruff format --check .`, which is what
  `ci.yml` runs.
- **`make lint` and `make typecheck` are materially weaker than `mypy .`.** Both `cd backend`
  first, and mypy resolves its configuration against the invocation CWD without walking up, so
  from `backend/` it finds no `pyproject.toml` and silently drops `warn_return_any`,
  `mypy_path = "stubs"`, `python_version = "3.11"` and the whole `exclude` list. Run the three
  gates from the repository **root**. (`cd backend && pytest --cov=backend` is fine by contrast:
  coverage resolves `source = ["backend", "agent"]` by package name, which is why `make test`
  reports 92% rather than 0%.)

---

## Agent-Team Workflow
This project uses the [agent-team skill](.opencode/skills/agent-team/SKILL.md) with four roles:

### When to Invoke Each Subagent
| Role | Trigger | Example Prompt |
|------|---------|----------------|
| **PM** | New issue in `ready-for-grooming`, or need spec/acceptance criteria | "Groom issue #3: create spec for API Server Core" |
| **SWE** | Issue is `groomed`, need implementation + tests | "Implement API Server Core per spec in docs/spec.md" |
| **QA** | PR opened, issue in `needs-review` | "Verify PR #42 against acceptance criteria for issue #3" |
| **On-Call** | CI/CD fails on `main` branch | "Fix failing pipeline after merge to main" |
| **On-Call (Post-Commit)** | **After every commit to `main`** | "Check GitHub CI status for latest commit and fix any failures" |

### Post-Commit On-Call Engineer Rule
**MANDATORY**: After each commit is pushed to `main` (or merged via PR), the orchestrator MUST invoke the On-Call Engineer subagent to:

1. **Check GitHub CI status** for the latest commit on `main` using `gh run list --limit 5` and `gh run view <run-id>`
2. **Wait for all CI jobs to complete** (the four jobs: `backend-gates`, `frontend-gates`, `compose-suite`, `e2e`)
3. **If any job fails**:
   - Analyze the failure logs
   - Identify the root cause
   - Implement a fix (following the agent-team workflow: create issue if needed, then SWE → QA → PM)
   - Push the fix and re-verify CI passes
4. **Report status** back to the orchestrator (pass/fail, any fixes applied)

This ensures the `main` branch always stays green. The On-Call Engineer should be invoked **automatically** by the orchestrator after every `git push origin main`.

### Feature Branch & Merge Condition (MANDATORY)
New features (and bug fixes / chores) must follow a branch-and-merge flow, never a direct commit to `main`:
- **Branch**: The SWE creates a dedicated feature branch `task/<issue-number>-<short-desc>` (e.g. `task/3-api-server-core`) and implements + commits there. Direct commits/pushes to `main` for feature work are prohibited.
- **Pull Request**: The SWE opens a PR from the feature branch targeting `main`, including tests.
- **Merge gate**: The branch is merged to `main` **only after** (a) all CI checks pass — the four required jobs `backend-gates`, `frontend-gates`, `compose-suite`, `e2e` — and (b) PM has performed final acceptance. A failing required check blocks the merge.
- **Human approval to merge (MANDATORY)**: an agent must NOT merge a PR, close an issue, or push to a shared branch (`main` here, or `main` of the `frontend` submodule) unless the user explicitly asked for that specific action. Words like "finish the issue", "заверши issue", "open a PR", "сделай PR" authorize **opening a PR only** — not merging it, and not closing the issue (beware `Closes #N` in a PR body auto-closes on merge). When required checks are green and PM acceptance is done, stop, report, and ask the user to review and merge. Agent-side PM/QA acceptance does not replace human approval.
- **Post-merge**: After a successful merge, the orchestrator invokes the On-Call Engineer to verify `main` stays green (see "Post-Commit On-Call Engineer Rule").

### Issue Label Flow
`ready-for-grooming` → `groomed` (PM) → `in-progress` (SWE) → `needs-review` (QA) → `done` (PM accepts)

See: `PROCESS.md#role-workflow` and `.opencode/skills/agent-team/SKILL.md`

### Issue Management
All tasks and bugs should be managed exclusively through GitHub Issues, not local files. This ensures:
- Transparency across the team
- Proper tracking of work states
- Integration with the agent-team workflow
- Clear audit trail of decisions and changes
- Automatic linking of commits, branches, and PRs to issues

Never create or modify local task files (e.g., .todo.md, .groomed.md) as they will be ignored by the workflow.

**Labeling on creation (mandatory):** Every newly created GitHub issue must be assigned the
corresponding labels at creation time, not after the fact. At minimum, set a type label
(`enhancement`, `bug`, `documentation`, `chore`, etc.) and the initial workflow-state label
`ready-for-grooming` (or the appropriate state if the issue is filed mid-flow). Use
`gh issue create --label "..."` (or add labels immediately after creation) so the issue
enters the label flow with the correct type and state. Issues created without labels are
not considered groomed/tracked and must be corrected before work proceeds.

### Code Commit Convention
After every agent team cycle (PM grooming, SWE implementation, QA verification), the orchestrator should commit any code changes to the repository with a descriptive commit message following conventional commits format. This ensures that progress is tracked and the main branch remains stable.

**Commit Message Format:**
- `feat: <description>` for new features
- `fix: <description>` for bug fixes
- `docs: <description>` for documentation changes
- `refactor: <description>` for code refactoring
- `test: <description>` for test additions/changes
- `chore: <description>` for maintenance tasks

**Example:** After completing work on issue #8 (Backend Project Setup):
```
feat: set up backend project structure with FastAPI and dependencies
```

---

## Project Structure
```
scientific-home-cluster/
├── frontend/          # git SUBMODULE — see "Frontend lives in another repo" below
├── backend/           # FastAPI + SQLite API server (COMPLETE)
│   ├── api/v1/        # REST endpoints (jobs, nodes, profiles, auth, syncthing, mcp)
│   ├── mcp/           # MCP server (stdio + SSE/HTTP)
│   └── profiles/      # Built-in job profiles (YAML)
├── shared/            # Shared schemas, types, utilities (COMPLETE)
├── agent/             # Worker node agent (implemented)
├── cli/               # Typer CLI for job submission (stub)
├── samples/           # Sample calculation program (issue #181)
├── scripts/           # Build/publish/run helpers
├── docker/            # Dockerfile + container reference
├── observability/     # Separate Compose project: OTel Collector + Grafana Cloud
├── backend/tests/     # Unit & integration tests
├── docs/              # Architecture specs
├── openapi.yaml       # API contract
├── PROCESS.md         # Development workflow
└── AGENTS.md          # This file
```

---

## Frontend lives in another repo

`frontend/` is a **git submodule** pointing at `https://github.com/AlZrSe/rendering-replicate.git`.
It is not vendored into this repository and must not be.

**A pull request here carries a gitlink bump only** — a one-line change to the SHA recorded for
`frontend/`. It contains no frontend code. Frontend work has two steps:

1. Commit the code in the submodule (`git -C frontend ...`), per decision 4 straight to `main` of
   `rendering-replicate` unless a branch is called for.
2. Commit the resulting gitlink bump here, or the change is invisible to anyone cloning this
   repository.

Verify delivery with a clean recursive clone — `git clone --recurse-submodules` must yield the
new frontend code. `frontend/AGENTS.md` also carries a Lovable sync notice: commits pushed to
`main` of the submodule appear in the Lovable editor, so keep each one in a working state.

---

## Code Conventions

### TypeScript (Frontend)
- **Imports**: `@/` alias for `src/`, relative for siblings
- **Naming**: PascalCase components, camelCase hooks/utils, kebab-case files
- **Types**: Zod schemas for validation, infer types from schemas
- **Services**: Import the wrappers from `@/services` (`src/services/index.ts`), never an implementation. `VITE_CLUSTER_BACKEND=mock` — exactly that string — is the only way to reach `mockService`; unset or anything else resolves to `httpService`. There is no reachability probe. `mockService` / `httpService` are only importable from `src/services/testing.ts`, which ESLint restricts to tests.

### Python (Backend)
- **Style**: `ruff` (format + lint), `mypy` (lenient; not strict mode)
- **Imports**: Absolute from package root (`from backend.api import routes`)
- **Naming**: snake_case functions/vars, PascalCase classes, UPPER_CASE constants
- **Types**: Full type hints, Pydantic models for API schemas
- **Async**: `async def` for I/O, `await` all async calls

---

## Testing
| Level | Target | Command |
|-------|--------|---------|
| Backend unit | >80% coverage | `pytest --cov=backend` |
| Backend integration | API endpoints, service layer | `pytest backend/tests/integration` |
| Backend type | Pydantic + hints | `mypy .` (part of `ruff check . && ruff format --check . && mypy .`) |
| Signing-key hygiene | git on PATH + repo checkout | `backend/tests/unit/test_signing_key_hygiene.py` skips otherwise (issue #113) |
| Frontend unit + integration | vitest in jsdom | `cd frontend && npm test` |
| Frontend type | `src/` + the vitest suite | `cd frontend && npm run typecheck` |
| Frontend lint | — | `cd frontend && npm run lint` |
| E2E | Critical user flows | `cd frontend && npm run test:e2e` (Playwright; needs a live backend + dev server) |
| Compose | The checked-in `docker-compose.yaml` | `make test-compose` (**opt-in**: `SHC_COMPOSE_TESTS=1`; needs Docker; destructive-adjacent) |

**The compose suite is opt-in and destructive-adjacent. Read this before running
it.** `backend/tests/compose/` runs the checked-in `docker-compose.yaml` against a
real Docker daemon — it builds the image, publishes a port, bind-mounts
`./syncthing`, and issues `docker compose down -v`. Without `SHC_COMPOSE_TESTS=1`
every test in it is **SKIPPED**, which is why `pytest` and `make test` are
unaffected (collecting the 48 skipped tests costs ≈0.2 s — 0.17–0.43 s across
five measurements on Windows, the spread being collection noise).

It creates and deletes volumes named `shc-e2e-*` and **never** `shc-data` or
`shc-state`. That containment is structural, not conventional: both volumes in
`docker-compose.yaml` are pinned with `name:` (`:327-330`) and — measured —
`COMPOSE_PROJECT_NAME` does not namespace them, so a `down -v` resolving to the
checked-in file would delete a developer's live cluster and JWT signing key. The
helper that issues a destructive verb therefore **requires the override path as
an argument**, so passing only `-f docker-compose.yaml` is unreachable rather
than discouraged, and `down -v` additionally needs `SHC_COMPOSE_ALLOW_DESTRUCTIVE=1`.
Never point it at anything but your own checkout. Full detail, including what
each layer asserts and two caveats about what it does *not* prove:
`docker/README.md` § "Testing the compose file".

**Frontend types are checked, with one recorded gap that is not a gate.**
`npm run typecheck` runs `tsc --noEmit` over `frontend/tsconfig.json` and covers
`src/**` *and the whole vitest suite* (`src/**/*.test.ts` plus
`tests/integration/**`) plus `vitest.config.ts` / `vite.config.ts`. It is
ratcheted against `frontend/scripts/typecheck-baseline.json`, and **that baseline
is empty** (`"count": 0`, `"diagnostics": []`) — it held 16 entries until commit
`1e22580` emptied it (issue #46). So the gate is strict: **any** new error in
`src/` fails, and the baseline can never absorb one. The file is kept rather than
deleted precisely so the gate still runs on a regression; its own `$comment` says
so. Test files carry no baseline at all, so a type error in one fails outright.

The last entry it held was a real bug, not type debt — an `async`
`streamJobLogs` wrapper in `src/services/index.ts` that made
`jobs.$jobId.tsx` invoke a Promise as its unmount cleanup and leak the log
WebSocket. It is fixed (issue #45); `streamJobLogs` is `export function` again
(`src/services/index.ts:104`). **If that `TS2322` ever reappears, the fix is the
wrapper — never a baseline entry.**

The gate also asserts the *file set*, not just the diagnostics, so deleting a
test file from `tsconfig.json`'s `include` fails loudly instead of quietly
un-checking it. See `frontend/README.md#type-checking`.

**`tests/e2e/**` is NOT type-checked.** It is a separate program (`frontend/tsconfig.e2e.json`,
`npm run typecheck:e2e`) with 8 known errors, deliberately excluded from the main program because
Playwright runs in Node against a live backend rather than in jsdom. `npm run typecheck:e2e` prints
all 8 with their `file:line` and **exits 0** — it is an advisory report, not a gate, because a
permanently red npm target gets routed around rather than fixed; `npm run typecheck` is the gate.
The 8 are unfixed, so the gap is recorded in `tsconfig.e2e.json` and nowhere else. So *"`npm run
typecheck` passes" does not mean "everything is checked"* — and `typecheck:e2e` exiting 0 does not
change that. It also does not mean the build is checked: `npm run build` is `vite build`, which
strips types without checking them.

**Definition of Done**: All tests pass + no lint/type errors (backend `ruff`/`mypy`, frontend
`npm run lint` + `npm run typecheck`) + PM acceptance. See:
`PROCESS.md#definition-of-done`, `docs/spec.md#testing-strategy`

---

## Git & PR Conventions
- **Branches**: `task/<issue-number>-<short-desc>` (e.g., `task/3-api-server-core`). All feature/bugfix/chore work happens on a dedicated branch, never directly on `main`.
- **PRs**: Target `main`, include tests, pass CI (all four required jobs: `backend-gates`, `frontend-gates`, `compose-suite`, `e2e`), 1 approval, squash merge. A feature branch is merged to `main` only after CI passes and PM acceptance.
- **Commits**: Conventional commits (`feat:`, `fix:`, `refactor:`, `test:`, `docs:`)

See: `PROCESS.md#branch-naming-convention`, `PROCESS.md#pull-request-requirements`

---

## Environment & Auth
- **Syncthing**: Required on all nodes. Set `SYNCTHING_ROOT` env var.
- **Database**: one canonical, CWD-independent SQLite file at `<repo-root>/data/scientific_home_cluster.db` (default of `Settings.DATABASE_URL`, anchored on `Path(__file__).resolve().parents[2]`). `data/` is created lazily on first connect. `DATABASE_URL` overrides it; `SHC_STATE_DIR` (default `<repo-root>/.shc`) holds the generated JWT signing key — which is generated on first use, **never committed** (`.shc/` is gitignored at any depth), and rotated on next start if its digest is in `PUBLISHED_KEY_SHA256` (`backend/core/config.py`), because two keys were committed to this public repo (issue #56). App and Alembic share one resolver, `backend/core/database.py:resolve_database_url()`. See README "Which database am I using?" (issue #34).
- **Python**: `python -m venv venv && pip install -e .`
- **Auth**: Single shared Bearer token. **Localhost bypass**: On `localhost`, `127.0.0.1`, `::1`, `.local`, `.lovable.app` → token auto-set to `"localhost-no-auth"` (case-insensitive, IPv6 brackets stripped; see `docs/spec.md#authentication`). The backend also accepts `0.0.0.0` and `testserver`; the frontend does not. The list is duplicated in `backend/core/utils.py` and `frontend/src/lib/settings.ts` — the shared entries live in `shared/auth/localhost_hosts.json` and a test fails if they drift, so **change both lists together**. It is a developer-convenience list keyed on the client-supplied `Host` header, not a security boundary.
- **Settings**: Frontend uses `localStorage` (`shc.settings`, `shc.profiles`)

---

## Important References
- **Frontend spec**: `docs/spec.md`
- **API contract**: `openapi.yaml`
- **Workflow**: `PROCESS.md`
- **Frontend AGENTS.md**: `frontend/AGENTS.md` (Lovable connection note)
- **Agent-team skill**: `.opencode/skills/agent-team/SKILL.md`