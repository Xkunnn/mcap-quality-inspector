# MCAP Quality Inspector 1.0.0 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build and publish a new `mcap-quality-inspector` monorepo containing the existing web and Agent products, with mandatory MCAP safety validation, repository security automation, MIT licensing, and a verified `v1.0.0` release.

**Architecture:** Copy the current source snapshots into isolated `web/` and `agent/` packages while excluding Git and runtime artifacts. Add a focused `agent/backend/file_security.py` validator that gates every upload before queuing, then expose its evidence in job JSON and the existing job UI. Root documentation and least-privilege GitHub Actions define and enforce the public release boundary.

**Tech Stack:** Python 3.10+, FastAPI, `mcap`, `unittest`, Node.js 22, TypeScript, React 19, Next.js/vinext, Node test runner, GitHub Actions.

## Global Constraints

- Do not modify `/home/ls/mcap-web` or `/home/ls/mcap-agent`.
- Preserve current source snapshots, including uncommitted web product work; exclude `.git`, `.agent-staging`, secrets, caches, virtual environments, generated output, logs, `web_data`, and MCAP recordings.
- Keep the Agent on `127.0.0.1:8765` and all MCAP content local.
- Require safety `PASS` before analysis, media export, retry, or LeRobot conversion.
- Default `MCAP_MAX_UPLOAD_BYTES` is exactly `20 * 1024**3` per file.
- Client errors use stable codes and Chinese messages without absolute paths or tracebacks.
- Version is `1.0.0`, tag is `v1.0.0`, and the MIT holder is `MCAP Quality Inspector contributors`.
- Publish a new public GitHub repository named exactly `mcap-quality-inspector` without changing either existing repository.

---

### Task 1: Import isolated source snapshots

**Files:**
- Create: `web/**` from `/home/ls/mcap-web`
- Create: `agent/**` from `/home/ls/mcap-agent`
- Create: `.gitignore`

**Interfaces:**
- Consumes: current filesystem snapshots of both projects.
- Produces: runnable `web/` and `agent/` packages with no nested Git or runtime data.

- [ ] **Step 1: Record source state**

Run `git -C /home/ls/mcap-web status --short` and a sorted `find` manifest for Agent files so the copied scope is auditable.

- [ ] **Step 2: Define and test exclusions**

Create `.gitignore` covering `.env*` except examples, keys, `.venv`, `node_modules`, caches, build directories, `.agent-staging`, `web_data`, logs, coverage, archives, reports, and `*.mcap`. Before copying, verify each exclusion against the two source trees.

- [ ] **Step 3: Copy intended files**

Use `rsync -a` into `web/` and `agent/` with matching explicit exclusions. Never move source files.

- [ ] **Step 4: Verify isolation and baseline**

Run forbidden-file searches, `diff -qr` with the documented exclusions, both source status checks, `cd web && pnpm test`, and `cd agent && python -m unittest discover -p 'test_*.py'`. Expected: no forbidden files, only excluded diffs, unchanged sources, passing baseline suites.

- [ ] **Step 5: Commit**

Run `git add .gitignore web agent && git commit -m "chore: import web and agent sources"`.

### Task 2: Build the standalone MCAP safety validator

**Files:**
- Create: `agent/backend/file_security.py`
- Create: `agent/test_file_security.py`

**Interfaces:**
- Produces: immutable `SecurityResult(status, code, message, filename, size, max_size, sha256)`; `SecurityValidationError(code, message)`; `validate_filename(name: str) -> str`; `validate_mcap(path: Path, root: Path, max_bytes: int) -> SecurityResult`; `security_result_dict(result) -> dict[str, object]`.
- Consumes: `mcap.reader.make_reader` from existing requirements.

- [ ] **Step 1: Write failing tests**

Test a minimal valid MCAP generated with the library writer plus empty, oversized, disguised, truncated, outside-root, unsafe-name, overlong-name, and SHA-256 cases. Example assertions:

```python
result = validate_mcap(fake_path, managed_root, 1024)
self.assertEqual((result.status, result.code), ("FAIL", "INVALID_MAGIC"))
with self.assertRaises(SecurityValidationError) as caught:
    validate_mcap(outside_path, managed_root, 1024)
self.assertEqual(caught.exception.code, "UNSAFE_PATH")
```

- [ ] **Step 2: Verify RED**

Run `cd agent && python -m unittest test_file_security.py -v`; expected failure is the missing `backend.file_security` module.

- [ ] **Step 3: Implement minimally**

Use resolved-path containment, a 160-character sanitized basename, chunked SHA-256, MCAP header/footer magic checks, and a bounded structural pass through `make_reader(...).iter_messages()`. Return stable codes `EMPTY_FILE`, `FILE_TOO_LARGE`, `INVALID_MAGIC`, `TRUNCATED_MCAP`, `INVALID_MCAP`, `UNSAFE_FILENAME`, and `UNSAFE_PATH`.

- [ ] **Step 4: Verify GREEN and refactor**

Run the focused test, then `python -m unittest discover -p 'test_*.py' -v`; both must pass without warnings.

- [ ] **Step 5: Commit**

Run `git add agent/backend/file_security.py agent/test_file_security.py && git commit -m "feat: validate mcap file safety"`.

### Task 3: Gate Agent upload and downstream operations

**Files:**
- Modify: `agent/backend.py`
- Create: `agent/test_file_security_api.py`

**Interfaces:**
- Consumes: Task 2 validator.
- Produces: `files[].security`, top-level `security_status`, HTTP 400 `{code, message, filename}`, and `require_safe_inputs(data, inputs) -> None`.

- [ ] **Step 1: Write failing API tests**

With FastAPI `TestClient` and temporary data storage, assert fake `.mcap` upload returns 400/`INVALID_MAGIC`, leaves no queue/job directory, and never invokes processing. Build a rejected stored-job fixture and assert retry, analyze, and LeRobot endpoints return 409 without downstream calls.

- [ ] **Step 2: Verify RED**

Run `cd agent && python -m unittest test_file_security_api.py -v`; expected failures show safety is neither returned nor enforced.

- [ ] **Step 3: Implement bounded upload and validation**

Read `MCAP_MAX_UPLOAD_BYTES` once with default `20 * 1024**3`; stop streaming immediately after the limit. Validate every destination before `write_job()` or `job_queue.put()`, attach the serialized result to its file, and derive `security_status`.

- [ ] **Step 4: Gate downstream routes**

Call `require_safe_inputs()` before state mutation or queuing in retry, analysis, and LeRobot routes. Preserve prior evidence and never infer safety from a suffix.

- [ ] **Step 5: Verify GREEN and commit**

Run focused and complete Agent suites, then commit `agent/backend.py` and its API test as `feat: gate processing on file safety`.

### Task 4: Display safety evidence in the web UI

**Files:**
- Modify: `web/app/types.ts`
- Modify: `web/app/lib/jobAdapter.ts`
- Modify: `web/app/components/JobList.tsx`
- Modify: `web/app/globals.css`
- Modify: `web/tests/job-display.test.mjs`
- Modify: `web/tests/rendered-html.test.mjs`

**Interfaces:**
- Consumes: `files[].security` and `security_status`.
- Produces: `FileSecurityResult`; `isJobSecurityRejected(job: Job) -> boolean`; safety badges/evidence; disabled downstream actions.

- [ ] **Step 1: Write failing UI tests**

Add a rejected job fixture and assert `isJobSecurityRejected(job)` is true. Assert rendered source contains `文件安全`, the failure reason, SHA-256 evidence, and `securityRejected` in analysis, retry, and LeRobot disabled expressions.

- [ ] **Step 2: Verify RED**

Run `cd web && node --test tests/job-display.test.mjs tests/rendered-html.test.mjs`; expect missing export and rendering assertions.

- [ ] **Step 3: Implement types and compatibility**

Type the exact Agent payload, normalize missing metadata as `UNKNOWN`, and reject only explicit `FAIL` so historical jobs still work.

- [ ] **Step 4: Implement rendering and controls**

Show a summary badge plus expanded per-file status, hash, size, and reason. Compute `securityRejected` once and add it to analysis, retry, and LeRobot button guards with Chinese titles.

- [ ] **Step 5: Verify GREEN and commit**

Run `node --test tests/*.test.mjs`, `pnpm lint`, and `pnpm build`; then commit the listed files as `feat: show mcap safety results`.

### Task 5: Add licensing, documentation, and security automation

**Files:**
- Create: `README.md`, `LICENSE`, `SECURITY.md`, `CONTRIBUTING.md`, `CHANGELOG.md`, `VERSION`
- Create: `.github/workflows/ci.yml`, `.github/workflows/security.yml`
- Create: `tests/test_repository_metadata.py`
- Modify: `web/package.json`, `web/README.md`, `web/DEPLOY.md`, `agent/README_AGENT.md`, `agent/README_USER.md`

**Interfaces:**
- Produces: public project contract, exact version metadata, least-privilege release gates.

- [ ] **Step 1: Write failing metadata tests**

Assert `VERSION` and `web/package.json` equal `1.0.0`, MIT contains 2026 and the chosen holder, documentation uses `web/`/`agent/` paths, workflows declare `permissions: contents: read` and timeouts, and `.gitignore` covers `.env`, keys, `web_data`, and `.mcap`.

- [ ] **Step 2: Verify RED**

Run `python -m unittest tests/test_repository_metadata.py -v`; expect missing metadata failures.

- [ ] **Step 3: Write project metadata and docs**

Add standard MIT text; document architecture, privacy, setup, tests, `1.x` security support, GitHub private vulnerability reporting, and the initial change set. Correct copied documentation paths.

- [ ] **Step 4: Add CI/security workflows**

CI runs locked web install, Agent tests, frontend lint/build/tests. Security runs secret scanning, `pip-audit`, `bandit`, and production Node audit. Use top-level `permissions: contents: read`, explicit timeouts, stable action references, and no write tokens.

- [ ] **Step 5: Verify GREEN and commit**

Run metadata tests, tracked-secret/artifact search, full Agent tests, web lint/test/build, then commit as `docs: prepare secure 1.0.0 release`.

### Task 6: Verify and publish `v1.0.0`

**Files:**
- Modify only for defects found by verification, each through a new red-green cycle.

**Interfaces:**
- Consumes: authenticated `gh`, clean verified `main`.
- Produces: public repository, pushed `main`, annotated `v1.0.0`, GitHub Release.

- [ ] **Step 1: Confirm scope, target absence, and authentication**

Run `git status -sb`, `git diff --check`, recent log, `gh --version`, `gh auth status`, and `gh repo view mcap-quality-inspector`. The target must not exist; if it exists, stop instead of overwriting.

- [ ] **Step 2: Run fresh release verification**

Run Agent tests, web lint/test/build, metadata tests, tracked-artifact scan, Python dependency audit, Node production audit, Bandit, and secret scan. Record exact results and versions.

- [ ] **Step 3: Create the public repository and push**

Run `gh repo create mcap-quality-inspector --public --source=. --remote=origin`, verify the remote, then `git push -u origin main`.

- [ ] **Step 4: Tag and release**

Run `git tag -a v1.0.0 -m "MCAP Quality Inspector 1.0.0"`, push the tag, and create a GitHub Release using the `CHANGELOG.md` 1.0.0 section.

- [ ] **Step 5: Verify remote state**

Confirm repository visibility, default branch, release commit, remote tag, release URL, Actions status, and clean local worktree with fresh read-only Git/GitHub commands.
