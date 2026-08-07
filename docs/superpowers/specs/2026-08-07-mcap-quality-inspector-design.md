# MCAP Quality Inspector 1.0.0 Design

## Goal

Create a new public repository named `mcap-quality-inspector` by integrating the current working copies of `mcap-web` and `mcap-agent` without modifying either source directory. The repository will provide local MCAP quality inspection, explicit file-safety validation, source and dependency security checks, MIT licensing, and a tagged `v1.0.0` release.

## Repository Boundary

The new repository is created at `/home/ls/mcap-quality-inspector` with this top-level layout:

- `web/`: the current `mcap-web` application, including its uncommitted product changes.
- `agent/`: the current `mcap-agent` local service and analysis tools.
- `docs/`: architecture, security, and development documentation.
- `.github/workflows/`: automated tests and security checks.
- Root project files: `README.md`, `LICENSE`, `SECURITY.md`, `CONTRIBUTING.md`, `CHANGELOG.md`, `.gitignore`, and version metadata.

Source Git metadata, `.agent-staging`, virtual environments, dependency caches, build outputs, logs, local runtime data, credentials, and MCAP recordings are excluded. The original `/home/ls/mcap-web` and `/home/ls/mcap-agent` directories remain unchanged.

## Runtime Architecture

The browser application remains a public, deployable frontend. MCAP bytes and derived data remain on the user's computer and are processed by the Agent bound to `127.0.0.1:8765`. The web application communicates only with the local Agent APIs for upload, job status, quality results, downloads, recording, and conversion.

The Agent retains the existing quality-analysis and media/LeRobot capabilities. A safety preflight becomes a required gate between upload persistence and all parsing, analysis, media export, or dataset conversion.

## MCAP Safety Preflight

Each uploaded file is validated independently before processing. The preflight produces a serializable `security` result with:

- status: `PASS` or `FAIL`;
- sanitized display filename;
- byte size and configured maximum size;
- SHA-256 digest;
- MCAP magic/header and footer validity;
- bounded structural readability using the MCAP reader;
- stable machine-readable reason codes and user-facing Chinese messages.

The gate rejects empty files, oversized files, non-MCAP content renamed with an `.mcap` suffix, truncated or structurally unreadable MCAP files, unsafe filenames, and paths that escape the job input directory. Validation reads in bounded chunks and does not execute embedded payloads. Failures do not launch analysis subprocesses, media decoders, or LeRobot conversion.

The maximum upload size is configurable through an environment variable and defaults to 20 GiB per file. The server also enforces a bounded filename length and never exposes absolute local paths in client-visible errors. User source files outside Agent-managed job storage are never modified or deleted.

## API and User Experience

Job responses include the safety result for every input. Safety failure returns a clear client error for jobs that cannot start and persists enough metadata for the UI to explain the rejection. Existing quality statuses remain distinct from safety status: safety answers whether processing is permitted, while quality answers whether valid sensor data meets quality expectations.

The upload and job views show safety state, hash, file size, and failure reason. A failed safety gate disables analysis, media export, retry, and LeRobot actions for that input. Existing Agent connection diagnostics and local-only processing language remain visible.

## Error Handling

Client errors use stable reason codes and Chinese explanations. Unexpected parser errors are converted into a generic invalid-MCAP response; detailed tracebacks remain in local logs and are not returned to the browser. Partial upload files and failed job artifacts remain confined to their generated job directory. Path resolution verifies containment before reads, downloads, or writes.

## Repository Security

The repository includes defense-in-depth checks for both committed code and dependencies:

- secret scanning over tracked content;
- Python dependency vulnerability auditing;
- Node dependency auditing using the locked dependency graph;
- Python static security analysis;
- frontend linting, build, and tests;
- Agent unit and integration tests.

GitHub Actions run these checks on pushes and pull requests. Workflow permissions are read-only unless a job explicitly requires more. Actions are pinned to stable release references, dependency caches contain no credentials, and local `.env` files, keys, runtime data, generated reports, recordings, and artifacts are ignored.

`SECURITY.md` documents private vulnerability reporting and supported versions. It does not promise a private reporting address that has not been configured; it directs users to GitHub private vulnerability reporting when enabled and otherwise to repository-owner contact channels.

## Testing Strategy

Agent tests cover valid MCAP input, empty files, disguised non-MCAP input, truncation, size limits, unsafe names, containment checks, stable error responses, and proof that rejected files never invoke downstream processing. Tests construct minimal fixtures and do not commit user recordings.

Web tests cover rendering of safety states and reasons, separation of safety and quality status, and disabled downstream actions for rejected files. Existing web regression tests remain in the suite.

Release verification requires all Agent tests, web lint, web build/tests, secret scanning, dependency audits, and static security checks to complete successfully. A failed audit blocks the release unless the finding is documented, narrowly suppressed with justification, and has no available safe remediation.

## Documentation and Versioning

The root README explains architecture, privacy properties, prerequisites, installation, development, security checks, and the local processing workflow. Existing detailed Agent and deployment documentation is retained under the appropriate subprojects and corrected for the new paths.

The project version is `1.0.0`. The MIT license uses `MCAP Quality Inspector contributors` as the copyright holder. `CHANGELOG.md` records the initial feature set and security boundary.

## Release Procedure

After fresh verification, create one intentional initial source commit on `main`. Create the public GitHub repository `mcap-quality-inspector` under the authenticated GitHub account, add it as `origin`, and push `main`. Create an annotated `v1.0.0` tag from the verified commit and push the tag. Create a GitHub Release from that tag with notes derived from `CHANGELOG.md` if repository access supports releases.

No existing repository remote, branch, tag, or working tree is changed by this procedure.
