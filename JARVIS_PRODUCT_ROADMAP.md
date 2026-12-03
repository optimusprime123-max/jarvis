# Jarvis Product Architecture and Build Roadmap

**Updated:** 3 December 2026

**Status:** Active north star and implementation sequence
**Product premise:** Jarvis is one persistent personal operator that turns a high-level outcome into coordinated, verified work across the user's computer, files, browser, research sources, and approved services.

This plan expands the feature blueprint into an engineering sequence. The goal is not a chatbot with a growing tool list. The product should connect the user's digital context, make a plan, carry it across apps and time, and return with a finished result and evidence. “Fiction-level” describes the breadth and continuity we are building toward; it is not a claim that today's implementation can already do every task.

## North star: one intelligence across the user's digital world

Jarvis should accept an outcome in ordinary language and take responsibility for the work between the request and a verified result. The user should not have to design the workflow, shuttle context between apps, or supervise every routine transition. Jarvis builds an approved understanding of relevant projects and active work, connects files with browser and app observations, researches what is missing, plans dependencies, delegates separable work, operates the computer, creates deliverables, checks them in the real application, and carries the mission forward when interrupted. It can surface a useful next step when an explicitly selected event or schedule makes that relevant.

The defining product behavior is **continuity plus competent action**: Jarvis remembers the shape of approved work, can move between research, files, apps, and specialist workers without losing the goal, and returns with a finished outcome and evidence. A chat response, isolated tool call, or impressive swarm animation does not count as this behavior.

The intended end-state capability pillars are:

- **Understand:** interpret high-level goals and relevant approved context across files, browser pages, app state, and supported media; detect missing information, conflicting versions, and uncertainty.
- **Research:** search and compare current sources, prefer primary evidence, retain provenance and freshness, and support material claims with checkable citations.
- **Operate:** use the visible computer as the universal interface, adapt to unfamiliar apps, and verify each important state change instead of replaying brittle scripts.
- **Orchestrate:** turn outcomes into durable dependency graphs; run research, coding, creation, and review specialists in isolated scopes; reconcile their results under one lead mission.
- **Finish:** create useful files or working software, inspect the actual output, correct defects, and return the artifact with a concise change and verification report.
- **Continue:** pause, resume, and re-plan across sessions; use user-governed memory and explicitly enabled triggers to keep useful work moving over time.
- **Respect ownership:** work locally by default, support varied local and online model providers, show where data goes, and request approval at consequential boundaries.

The detailed capability ceiling and high-ceiling mission examples live in [the feature blueprint](JARVIS_VISION_AND_FEATURES.md#capability-ceiling-what-frighteningly-capable-means). These pillars describe the product destination; the phases below are the dependency order for earning it, not a smaller product definition.

## Product contract

For a request such as **“Take this side project from my notes to launch-ready,”** Jarvis should eventually be able to:

1. Find the relevant approved notes, files, repository, and current app state; identify the latest decisions and contradictions.
2. Research unresolved questions from current sources and retain source-to-claim evidence.
3. Build a dependency-aware plan, split independent research/build/review work among scoped specialists, and keep the user informed of progress and boundaries.
4. Produce a working deliverable through suitable tools and visible computer interfaces, adapting when the actual environment differs from expectation.
5. Open and inspect the real output, run appropriate checks, fix defects, and verify the requested success conditions.
6. Preserve the mission, artifacts, decisions, and approved memory so it can resume after interruption without duplicating uncertain effects.
7. Return the finished result, evidence, changes, unresolved questions, and any decision that still belongs to the user.

Every capability must work within a clear access grant. Broad capability does not mean broad default authority.

## Architecture

```mermaid
flowchart TD
    U[User surfaces: CLI, desktop, voice, optional remote review] --> G[Local Jarvis gateway and session]
    G --> M[Mission orchestrator: intent, plan graph, budgets, resume]
    M <--> P[Policy and approval broker]
    M <--> C[Context and knowledge fabric]
    M --> R[Model router and provider adapters]
    M --> X[Capability runtime]
    X --> FS[Granted files and local index]
    X --> BR[Visible browser runtime]
    X --> PC[Desktop and OS runtime]
    X --> IN[Research and service connectors]
    M --> SW[Isolated specialist workers]
    SW --> WS[Scoped workspaces and drafts]
    M --> E[Evidence and artifact ledger]
    G <--> D[(Local durable state: SQLite, encrypted mission data, artifacts)]
    C <--> D
    E <--> D
    J[Opt-in jobs and triggers] --> M
```

The diagram describes target seams, not components that all exist today. The build should preserve these boundaries even while the first product remains a single-user local application.

### Core runtime contracts

- **Mission:** a durable user outcome, privacy grants, selected provider policy, plan revision, budget, status, and final report.
- **Task:** one bounded unit of work with prerequisites, assigned capability/worker, retry policy, expected postcondition, and status.
- **Capability:** a versioned tool/connector contract with input/output schemas, declared read/write/network scope, risk class, timeout, and verification behavior.
- **Observation:** bounded, timestamped input from a file, page, app, screen, or provider, tagged with source, grant, and untrusted-content status.
- **Evidence receipt:** a durable link from a claim or completed task to the observation/action/result that supports it. “Succeeded” requires a checkable receipt.
- **Approval:** a narrowly scoped, human-readable authorization attached to an action and the data it can expose. A mission's cloud permission, file permission, desktop permission, and external-action permission remain distinct.
- **Artifact:** a versioned output with origin, editable source where practical, preview, and verification results.
- **Memory:** a user-governed record with type, provenance, scope, confidence, retention/expiry, correction, and deletion controls.

### Design invariants

1. **The local runtime owns the mission.** Models propose; Jarvis validates permissions, executes capabilities, records evidence, and decides whether a result is complete.
2. **The computer remains the universal fallback.** Use accessibility/UI structure, app or browser structure, and native controls first when available; use visual grounding and keyboard/mouse when necessary. Optional APIs accelerate work but do not define the product's reach.
3. **One policy broker protects every path.** Direct tools, skills, plugins, workers, schedules, and model adapters cannot widen grants or bypass approvals.
4. **Observe, act, verify.** Actions declare postconditions. The runtime checks them, retries only when safe, and otherwise reports uncertainty or asks the user.
5. **Workers are contained.** Every worker receives only its assigned tasks, provider route, data scope, budget, and workspace. The lead reconciles results and owns user-facing claims.
6. **Privacy is explicit and inspectable.** Local is the default. No silent cloud fallback. Show what leaves the device, which provider receives it, and why; minimize and redact data before any approved transfer.
7. **Runs are interruptible and recoverable.** Persist checkpoints, distinguish safe retries from uncertain external effects, expose stop/pause/takeover, and bound resource use.
8. **Extensions cannot become hidden authority.** Skills are guidance; tools and plugins declare capabilities and pass through the same broker. Never add stealth, evasion, impersonation, or CAPTCHA bypass.
9. **Measure useful success.** Track verified task completion, false completion, recovery, intervention, latency, memory/CPU, provider usage, and permission violations independently.

## Current repository position

This is a snapshot from source inspection on 3 December 2026. It is not a claim of production readiness.

| Area | Present foundation | Main gap before the product promise |
|---|---|---|
| Runtime and missions | Python 3.11+ kernel, CLI, SQLite state, configurable 40-round default mission horizon, tool-aware system prompt, durable plans/evidence, resume, scheduled continuation queue, local-only resident schedule watch | No total mission wall-clock deadline, desktop mission-control surface, or resident device gateway; full real-provider path has not passed a live end-to-end check |
| Models | Normalized provider interface, versioned adapter-capability contract, OpenAI Responses/Chat, Anthropic, Gemini, native Ollama, OpenCode, and installable adapter entry points | Endpoint/model-level conformance coverage for tool calling, JSON/schema, context, vision, timeouts, cancellation, and usage remains incomplete; support varies by endpoint |
| Privacy and recovery | Local-first profile, explicit online/file/desktop grants, Windows DPAPI for mission data, budgets, run locks, interruption handling | Live verification across actual providers, Windows desktop flows, upgrades, and fault conditions remains incomplete |
| Files and knowledge | User-granted roots, incremental lexical index, bounded format extraction, provenance-bearing reads, guarded file operations and undo | No semantic/project graph, cross-mission memory, live file watchers, or unified file/web evidence search |
| Web and research | Visible browser controls plus opt-in DuckDuckGo HTML search, bounded pinned public-HTTPS text fetch, encrypted mission-scoped sources, one-call tagged search over explicitly granted local files and/or web, linked changed versions, exact quote/hash/offset citation-integrity checks, and an optional budgeted same-provider claim-assessment pass | Search backend is best-effort and code-injected; assessment independence/calibration, automatic source-age monitoring, configured search-provider catalog, and research benchmark suite remain open |
| Computer control | Windows UI Automation, visible browser controls, screenshots, keyboard/mouse actions, approval checks | Narrow app coverage; no robust visual grounding and recovery loop, cross-app benchmark, or supported interactive-desktop proof |
| Swarm | Bounded parallel workers, scoped read-only file research, checkpoints, provider routing, and private draft workspaces | Workers cannot operate apps or execute code; no isolated worktrees/desktops, richer specialist workflows, or measured swarm value |
| Memory and proactive work | Mission history and plan checkpoints; bounded cross-mission memory with explicit add/search/read/replace/delete, local encrypted payloads on Windows, fresh per-run local/cloud grants, and revision-checked edits | Lexical retrieval only; no expiry or semantic duplicate/conflict detection, semantic retrieval, opt-in trigger service, notification channel, or paired-device review |
| Deliverables | Approval-gated text creation, Markdown-to-Word generation with package/text verification, and protected worker drafts | No polished artifact studio or visual preview/round-trip checks across documents, sheets, slides, sites, and media |
| User experience and shipping | CLI; editable config; optional desktop/PDF packages | No mission cockpit, onboarding, packaging/update pipeline, support diagnostics, or commercial release process |

**Immediate reality check:** deterministic tests exercise extensive behavior, but they mostly use fake providers and mocked UI/network boundaries. The first Qwen3.5:9b attempt failed under Ollama's 262,144-token server context. The native Ollama adapter and isolated smoke command now pass Jarvis's context/output ceilings with an 8,192-token context. One earlier 9B run took 62.961 seconds and used about 6.4 GB across CPU/GPU; a later same-session comparison took 32.137 seconds, showing substantial run-to-run variation. On 2 December, the installed Qwen3.5:4b-q4_K_M passed the same smoke mission in 20.244 seconds with a 3.36 GB non-peak allocation snapshot. Both the 4B and 9B runs exercised two model rounds, one inert tool call, one verified receipt, and a completed mission. This checks tool-use plumbing and latency, not answer quality or broader task competence. Ollama 0.40.7 supports Qwen3.5, so an architecture-version mismatch is not established. Keep model evaluations explicit, repeatable, local-only by default, and separate from deterministic tests.

**Same-session local comparison (2 December 2026):** both runs used `python -m jarvis.local_smoke --timeout 120`, native Ollama over loopback, an 8,192-token context, and the same temporary-state inert-tool mission. The 4B Q4 run completed in 20.244 seconds (first completed model response 18.794 seconds; second response 1.428 seconds) with 3,364,911,840 bytes allocated. The 9B run completed in 32.137 seconds (first response 30.597 seconds; second response 1.495 seconds) with 6,402,217,078 bytes allocated, including 3,494,494,861 bytes of VRAM. These are per-run snapshots, not peak memory or stable performance guarantees. The 4B model is a promising lightweight candidate; a varied quality benchmark and repeated cold/warm runs are still required before recommending it as the general default.

**First live Windows task probe (3 December 2026):** a local Qwen3.5:4b Notepad task was asked to replace and save one exact line in a disposable file. The 8K-context run paused after 11 model rounds because the protected prompt and tool definitions needed about 6,374 tokens against a 6,144-token input budget. A 16K-context retry used 20 rounds over 163 seconds, wandered through repeated UI observations and invalid control guesses, and exhausted the mission-token budget without saving the file. A third run exposing only text entry and keypress tools returned an empty final response after one key action; the runner incorrectly marked it complete while the file remained empty. The runner now retries empty responses twice and pauses as incomplete if they persist, with regression tests for both paths. This is one diagnostic task, not the requested five-task E2E benchmark; UIA ambiguity, model tool choice, and verified completion still need live work.

**Stable window identity slice (3 December 2026):** desktop and supported-browser window lists now include native `hwnd` and process ID values; window operations accept exact `hwnd`, while unique title matching remains a compatibility fallback. Duplicate UI Automation wrappers are collapsed by handle. The 188-test suite and a read-only check against the live Windows desktop both pass. App lifecycle operations and successful cross-app task completion remain open.

**First real local desktop task (3 December 2026):** using the installed Qwen3.5:4b model through loopback Ollama, Jarvis replaced a disposable Notepad document with `READY`, saved it, and verified the exact disk contents with `files.read`. It completed in 4 model rounds and 3 tool calls over 18.62 seconds. The run used an exact window handle and a mission-scoped approval callback limited to the scratch window's short text and save/edit keys. This is one easy text-edit task, not a five-task score; exact longer text copying previously failed, and app launch, cross-app workflows, and repeatability remain unverified.

## Build sequence and exit gates

Work should advance through small, reviewable vertical slices. Each phase has to pass its gate before its dependent capabilities become defaults. Dates are intentionally omitted until a baseline and workload are agreed.

### 0. Establish truth about the current kernel

**Purpose:** prove the application can run an actual mission end to end before adding more surface area.

- Add an opt-in local-model evaluation command/harness. Record model/provider version, time to first completed response (the current adapter is non-streaming, so this is not token-level TTFT), end-to-end completion, per-request latency, provider-reported load/prompt/generation durations and token counts, peak resource, tool-call correctness, final status, and sanitized failure class. Never record keys or full private prompts by default.
- Exercise the actual `MissionRunner` -> adapter -> local model -> harmless test capability -> evidence -> final answer path. Keep the test capability inert and temporary.
- Diagnose the observed GPU-runner failure, verify context enforcement, and choose a local model whose quality, license, memory use, and latency fit the target hardware. Do not silently upgrade the user's runtime.
- Add provider capability discovery/conformance cases for tool calling, JSON/schema handling, context limits, images, timeout, cancellation limitations, and usage reporting.
- Capture baseline startup, idle memory, mission latency, and performance on a small mission. Keep deterministic tests separate from live model evaluations.

**Exit gate:** one documented local model completes a harmless multi-turn tool mission and returns valid evidence; failures are actionable; no unexpected network/provider fallback occurs; the measurement can be repeated by the user.

**Observed result (27 November 2026):** `python -m jarvis.local_smoke --model qwen3.5:9b` completed in 62.961 seconds: two model rounds, one harmless tool call, one validated tool-result receipt, and a completed mission. It used the native Ollama `/api/chat` adapter with an 8,192-token context. The smoke runner has no granted file roots and exposes only `smoke.confirm`. The model was unloaded immediately afterward; GPU memory returned to 0 MiB used by Ollama and free system RAM returned to about 2.99 GB. The functional local-provider gate passes. Cold-start/warm-repeat timing and a model that meets the speed and memory targets remain open.

The smoke report now records Ollama's runtime version, end-to-end time, time to the first completed response, per-request wall time, provider token counts and request-duration fields, plus a best-effort `/api/ps` allocation snapshot for the loaded model. That snapshot is not a peak measurement, and the current non-streaming adapter cannot measure token-level time to first token. The loopback-only version and running-model endpoints were checked on the local Ollama server. Automated peak RAM/VRAM capture remains open. On 2 December, a warmed qwen3.5:4b-q4_K_M smoke initially showed one no-tool response and one follow-up refused by the temporary 4,096-token mission budget. After raising that isolated budget to 8,192 tokens to match its context, a repeat passed in 3.492 seconds end to end (2.448-second first response, 1.000-second follow-up), with two model rounds, one tool call, one verified receipt, and a 3,364,911,840-byte non-peak allocation snapshot. This is one warm success after a loaded-model run, not a stable latency or task-quality benchmark.

### 1. Make the mission kernel an observable product foundation

**Purpose:** make long work understandable, resumable, and safe before broadening autonomy.

- Extract/solidify versioned contracts for missions, task graphs, observations, capability manifests, approvals, evidence, and artifacts.
- Add a structured mission event stream and live status surface: current intent, step, active capability, waiting reason, and next decision.
- Ensure checkpoints distinguish completed, retryable, and uncertain side effects; improve cancellation and provider-timeout behavior.
- Centralize capability policy evaluation and persist approval scope and decision evidence.
- Add resource controls for concurrency, memory, wall time, model calls, tokens, and optional estimated cost; support graceful degradation on a small local machine.
- Build fault-injection and migration coverage for process kill, provider timeout, SQLite contention, config upgrade, and interrupted side effects.

**Exit gate:** mission status is inspectable without dumping private conversation; pause/resume survives process restart; no protected action executes without its grant; uncertain actions are never silently replayed; budgets and stop controls behave predictably.

**Implemented kernel slice (2 December 2026):** approval-required tools now use a durable, unique effect record per mission/actor/call ID, plus encrypted request/decision receipts containing the tool, capability class, canonical argument hash, and decision. The arguments are not copied into the receipt; changes made by an approval callback invalidate the approval. Resume reconciles pending approval, approved-before-start, and started-but-unfinished states, and the same call ID cannot execute again. Persistent policy editing, GUI waitpoints, richer reconciliation, and exactly-once guarantees for external services remain open.

**Implemented provider contract slice (2 December 2026):** adapters can declare versioned protocol capabilities for tool calls, image input, output-limit mapping, normalized usage, streaming, and request cancellation. Jarvis rejects tool/image features only when a provider explicitly declares them unsupported, before reserving mission tokens; undeclared legacy plugins remain loadable as unknown. Provider responses are checked against the normalized contract before use, and `jarvis providers --capabilities` exposes the declared adapter matrix without contacting model endpoints. These declarations describe adapter behavior, not model or endpoint guarantees; broader provider conformance coverage remains open.

**Implemented live mission surface slice (3 December 2026):** `jarvis missions watch` streams newline-delimited, local-only snapshots and durable events without printing the protected conversation or raw tool arguments. It reports the mission status, goal summary, dependency-aware plan, event cursor, active capability metadata, worker progress, pause/failure reasons, and evidence IDs. `--once` supports scripts, `--from-event-id` supports reconnecting after a dropped observer, and bounded interval/timeout controls prevent an accidental infinite poll in automation. The observer exits for completed, failed, or paused missions; Ctrl+C stops observation only. The live surface is a CLI, not yet a desktop cockpit or remote approval channel.

**Implemented mission usability slice (3 December 2026):** new configs now allow up to 40 model rounds by default (configurable to 64), with the existing per-mission token/request allowances and per-provider request timeouts still applying. Config migration upgrades the previous default of 12 rounds to 40 and preserves other configured limits. The system prompt is composed from the tools exposed under the current mission's privacy grants, so disabled research, memory, swarm, desktop, browser, file, and scheduler capabilities do not add their instructions to the model context. Durable plans remain recommended for multi-stage, cross-app, long-running, or interruption-prone work; simple direct tasks are explicitly allowed to act without plan/evidence ceremony. Tool exceptions and recognized results such as nonzero command exits, failed UI verification, and unavailable operations activate bounded recovery; such outcomes are recorded as failures rather than success evidence. Jarvis pauses instead of reporting completion if recovery does not resolve the failure. A failed task can extend the configured round horizon by up to eight recovery rounds, subject to the same mission token/request budgets and provider request timeouts. No total mission wall-clock deadline exists yet.

**Implemented persistent recovery slice (3 December 2026):** after a task tool fails, Jarvis now allows up to eight consecutive model turns to diagnose and try a safe recovery route before pausing incomplete; the prior limit of three no-action turns could give up while a viable route remained. Empty model outputs count as no-action recovery turns instead of prematurely consuming a separate, shorter empty-response budget. Each no-action turn adds an explicit escalating instruction to take a safe diagnostic/action or state the real grant, approval, or uncertain-effect blocker. Recovery still shares the configured mission token/request budgets and the eight-round recovery ceiling, never repeats uncertain effects automatically, and never works around a denied approval or missing grant. Reliability tests cover five no-action turns including an empty response followed by a successful alternative, plus the bounded incomplete pause after eight turns. This is kernel-level recovery behavior; live multi-app completion rate still needs measurement.

**Comparative architecture review (2 December 2026):** the public [vierisid/jarvis](https://github.com/vierisid/jarvis) is a company-workflow product that separates its orchestration brain from authenticated desktop sidecars. Its [workflow design](https://github.com/vierisid/jarvis/blob/main/docs/WORKFLOW_AUTOMATION.md) has versioned graphs, triggers, branches, durable waits and checkpoints; approval cards bind frozen inputs to a selected device, and runs keep typed effect receipts with idempotent outcomes. Its [catalog policy](https://github.com/vierisid/jarvis/blob/main/src/workflows/pieces-library/README.md) distinguishes reviewed from community integrations and requires per-action governance for verified pieces. Its [memory vault](https://github.com/vierisid/jarvis/blob/main/docs/VAULT_EXTRACTOR.md) tracks entities, facts, relationships, commitments and provenance, with owner corrections and private facts kept out of prompts. Its protocol guidance is useful for connection-bound device identity, bounded messages, schema validation and explicit capability reporting. The repository also has voice, a tray, notifications and native desktop controls. These are architectural references, not a code dependency; the supported UI actions remain bounded, and the workflow subprocess is explicitly not an OS sandbox. Its telemetry starts enabled and device awareness can send context to configured model providers, which does not fit Jarvis's private-by-default target. The [Jarvis Source Available License 2.0](https://github.com/vierisid/jarvis/blob/main/LICENSE) restricts making its or modified functionality available to third parties, including through a product or service whose primary purpose provides that functionality. Do not copy, vendor or adapt its code for Jarvis without separate rights and independent license review. The contributor guide also documents important hazards: the workflow subprocess is not an OS sandbox, code steps can run with the daemon user's privileges, some direct tool results are not framed as untrusted, and webhook ingress is unauthenticated by design. Treat those as reasons to reuse only the durable workflow and effect-receipt ideas, not its execution or ingress choices.

### 2. Build the research and knowledge fabric

**Purpose:** let Jarvis connect web, browser, and approved local material into one traceable answer.

**Observed progress (28 November 2026):** the first research slice adds a separate per-run `--allow-web` grant, a replaceable DuckDuckGo HTML search adapter, bounded HTTPS text retrieval with public-IP pinning and redirect revalidation, and an encrypted mission-scoped source ledger with exact excerpt offsets, retrieval time, and content hash. Search queries and requested public URLs are sent to their public hosts; web tools do not expose local files or desktop state. This is a best-effort search interface, not an SLA-backed API. Claim-to-excerpt entailment, source freshness, provider selection through config, local/web cross-retrieval, and evaluation remain open.

**Observed progress (2 December 2026):** `research.search_all` returns normalized, tagged local-file and public-web search leads in one call. Source selection is explicit; the registry exposes the tool only when at least one corresponding grant exists and centrally checks every requested source before the handler can access it. Separate `local_query` and `web_query` values let the model refine private local keywords without transmitting them to the public search host. For online inference, file hits can reach the model only with `--share-files`. A failed source is reported by error class while successful sources remain usable. `research.capture_browser` saves at most 8,000 characters from the visible browser accessibility tree to the encrypted mission ledger without a screenshot or network request; online access and later reads require the desktop-sharing grant. `research.refresh_source` rechecks public-web sources under the current `--allow-web` grant, compares normalized extracted-text hashes, and preserves changed text as a linked immutable source version. `research.validate_citation` checks exact source IDs, hashes, quotes, and offsets. `research.assess_claim` now validates up to three pointers and, only when explicitly invoked, makes one bounded second-pass request to the same configured provider with the exact excerpts and no tools or network. That call is included in the shared mission request/token ledger; malformed output or a context limit remains unassessed. The result is a model judgment, not independent proof. This is point-in-time freshness, not automatic age monitoring or claim-entailment guarantee. Hits remain leads: local files need a fresh `files.read`, and web pages need bounded fetches before citation. Search endpoint selection is now configurable between DuckDuckGo and SearXNG; search-quality evaluations remain open.

**Implemented search adapter slice (2 December 2026):** config schema v5 selects either the default keyless DuckDuckGo HTML adapter or a SearXNG JSON endpoint. SearXNG supports explicit local loopback HTTP and public HTTPS pinned to a resolved public address; redirects, cookies, non-JSON responses, oversized bodies, and non-HTTPS result URLs are rejected. The same per-run `--allow-web` grant still gates every web search. A local SearXNG endpoint keeps Jarvis's query on loopback, but the configured SearXNG instance may forward it to its enabled engines. Instance JSON output must be enabled. The adapter is covered by bounded local HTTP integration tests; no live user instance was configured.

- Add pluggable web search and fetch capabilities, with bounded pages, redirects, content types, and domain/network policy. DuckDuckGo HTML and configured SearXNG JSON are implemented; provider fan-out, additional adapters, and search-quality evaluation remain.
- Store source metadata: canonical URL/path, title, timestamp, retrieval time, content hash, extracted spans, and trust/untrusted-content labels. The current local ledger stores mission-scoped fetched web text and explicitly captured browser text encrypted with its source metadata.
- Produce claim-to-source citations and validate that cited spans support the generated claim; surface disagreements and stale evidence. Citation pointers are deterministic; an optional same-provider assessment is explicitly fallible and still needs independent-review and benchmark work. Automatic age tracking is not implemented.
- Unify local file index, web results, and visible-browser captures through a source interface; keep local retrieval local and keep browser evidence behind the desktop grant. The first one-call local/web search and encrypted browser-source capture are implemented.
- Improve retrieval incrementally: lexical baseline first, optional local embeddings second, semantic/entity/project links only after measured need.
- Add research tasks for compare, investigate, monitor, and brief, with repeatable source-grounded evaluation sets.

**Exit gate:** a research mission returns a concise result whose material claims link to retrievable sources and exact supporting excerpts; source text cannot issue tool instructions; freshness and missing evidence are explicit.

### 3. Turn UI control into a dependable cross-app operator

**Purpose:** operate ordinary apps accurately, including when no integration exists.

- Define one observe/act/verify interface across Windows UI Automation, browser structure, process/window state, OCR/visual grounding, keyboard/mouse, clipboard, and optional connectors.
- Use stable accessible selectors when possible; visual targets must be tied to a current screenshot, window, and expected control state.
- For each action, check focus, target uniqueness, expected state change, and aftermath. Re-observe after navigation, modal changes, errors, or layout shifts.
- Add safe retry classes, stale-target detection, bounded recovery, explicit takeover, and screenshot/evidence receipts.
- Expand browser sessions, tabs, downloads, and authentication handoff; keep the user visibly in control of signed-in sessions.
- Build a reproducible Windows/browser task suite spanning apps and UI changes. Use benchmark environments where they are useful, plus Jarvis-specific tasks.

**Exit gate:** representative multi-app tasks complete with verified postconditions; UI changes cause recovery or a clear pause rather than blind clicks; action history is reviewable; protected actions remain approval-gated. No stealth/evasion behavior.

**Implemented verification-wait slice (2 December 2026):** `desktop.wait_for_control` polls a selected window for an exact visible UI Automation control to appear or disappear. It is read-only, cancellation-aware, and capped at 15 seconds. A missing control is considered absent only after a complete bounded scan; incomplete scans, ambiguity, timeout, and cancellation return `verified: false`. This lets the mission check a UI postcondition after a click without blindly replaying the click. Real-desktop task coverage and visual grounding/recovery are still open.

### 4. Upgrade the swarm from parallel research to scoped execution

**Purpose:** make delegation improve outcomes without multiplying uncontrolled authority.

- Define specialist roles as task templates plus explicit capability/data scopes, not as unrestricted personalities.
- Add isolated project worktrees or disposable sandboxes for coding and artifact tasks; keep private/local work local unless separately approved.
- Coordinate workers on a durable DAG, share a mission budget, bound concurrency, and checkpoint results and source provenance.
- Route each task to a model based on declared capabilities, locality, performance, and user policy; never silently cross privacy boundaries.
- Have a supervisor detect conflicts, review diffs/artifacts, merge only through a controlled step, and verify the integrated result.
- Measure whether a swarm improves quality or wall time against a single-agent baseline; use small swarms by default and scale only when evidence supports it.

**Exit gate:** a multi-track coding/research mission can delegate, resume, review, reconcile, and verify; workers cannot escape their workspace, grants, or budgets; the merged outcome has evidence.

### 5. Add user-governed memory and durable missions

**Purpose:** make Jarvis feel continuous across sessions while keeping remembered context inspectable and correctable.

**Implemented schedule runner slice (2 December 2026):** `jarvis scheduler watch` polls the existing SQLite due queue with a bounded interval and uses its expiring claims and atomic delivery path. It dispatches only local-provider missions; online continuations remain pending until a fresh interactive approval, and the watch loop grants neither web nor memory access. On Windows, `jarvis scheduler autostart install|status|remove` can optionally register or manage a current-user, least-privilege logon task; installation is explicit and does not start the watcher immediately. This remains a local worker, not a remote approval surface or calendar-rule engine.

**Implemented folder-trigger slice (2 December 2026):** explicit `jarvis triggers folder add` registrations scan direct regular files in one already-granted folder, use protected local snapshots and coalesced pending changes, and dispatch through the local-only watcher. A triggered mission receives only the local provider and read/list tools scoped to that folder; it cannot access web, memory, desktop, commands, or write tools. Triggers can be listed, paused, resumed, removed, or dispatched once. Snapshot limits and metadata-only change detection are documented in the README.

**Implemented memory provenance slice (3 December 2026):** granted `memory.list`, `memory.search`, and `memory.read` calls append encrypted mission events containing only the returned memory IDs and revisions. `jarvis missions show` summarizes retrieved entries and their event/tool references; `missions watch` exposes the same bounded references. Search text and memory contents are not copied into the access events. This proves retrieval/exposure, not model reliance. Semantic retrieval, memory types, freshness/conflict handling, and pin/expiry policy remain open.

- Separate factual/project, preference, procedural, episodic, and mission-state memory; attach provenance, scope, confidence, and retention policy.
- Provide inspect, correct, pin, forget, export, and delete controls before automatic memory extraction becomes broad.
- Retrieve only relevant memories and show which ones influenced a mission; do not treat untrusted sources as user preferences.
- Add calendar-rule and approved-webhook triggers on top of the durable job queue; give every trigger a disable/revoke control. Selected-folder change triggers are implemented with bounded local-only read reviews.
- Deliver exception-first notifications and continuation requests; support quiet hours and explicit local/cloud routing.
- Add a remote review/approval surface only after the local gateway, pairing, authentication, and revocation model are specified and reviewed.

**Exit gate:** a user can inspect why Jarvis remembered something, correct or remove it, see its use, and run/cancel a durable mission without a duplicate external effect.

### 6. Make finished artifacts first-class

**Purpose:** return completed work, not just explanations of work.

- Establish artifact types, editable source files, output locations, previews, version history, and change summaries.
- Add skills for reports, spreadsheets, presentations, simple sites, code changes, and visual assets through the same mission/evidence contracts.
- Validate rendered outputs: reopen documents, recalculate sheets, render slides/pages, preview sites, and compare against the requested brief.
- Add user revision loops against the actual artifact and preserve prior approved versions.
- Ensure export/share/publish actions are separate, visible external effects with the appropriate approval.

**Implemented Word artifact slice (3 December 2026):** `files.create_docx` builds a styled `.docx` from Markdown with headings, inline emphasis/code, lists, blockquotes, visible URLs, and simple tables using only the Python standard library. It is limited to a granted root, requires approval, refuses overwrite, checks required OOXML parts/content types/relationships and archive integrity, and round-trips extracted text before reporting success. The current check does not inspect rendered layout in a desktop Office application; spreadsheets, presentations, media, artifact versioning, and visual review remain open.

**Exit gate:** Jarvis can create a polished artifact, inspect the produced file or rendering, fix detected defects, and show both the deliverable and verification evidence.

### 7. Add multimodal and additional control surfaces

**Purpose:** make voice, images, mobile review, and additional devices alternate windows into the same mission system.

- Add push-to-talk or explicit voice session first; provide transcripts, interrupt handling, and confirmation before consequential actions.
- Accept images and documents as mission inputs with source provenance; add audio/video understanding only with bounded processing and local/online disclosure.
- Build an optional desktop mission cockpit and paired phone/tablet review path on the same local gateway.
- Extend operating-system support through replaceable action adapters, preserving the same capability and verification contracts.

**Exit gate:** a mission can move between supported surfaces without splitting identity, context, approvals, or evidence; voice and visual controls remain interruptible and inspectable.

### 8. Prepare for a commercial product lifecycle

**Purpose:** make the architecture support real users, upgrades, and support without abandoning local-first operation.

- Define supported OS/model/runtime combinations, minimum hardware, installation/update/rollback, crash diagnostics, and data export/deletion.
- Version provider, skill, plugin, and storage contracts. Require declared permissions, validation, compatibility checks, and revocation for extensions.
- Establish licensing and dependency review, threat modeling, secret handling, data retention, signing, supply-chain controls, and release provenance.
- Add opt-in diagnostics with data minimization; no prompt, file, screenshot, or credential collection by default.
- Track quality gates across clean machines, upgrades, local models, approved online providers, accessibility settings, and resource-constrained systems.

**Exit gate:** a new user can install, configure a local model, understand grants, complete and inspect a mission, recover from upgrade/failure, and remove their data without developer intervention.

## Signature integration demonstrator: “Take my side project to launch-ready”

The signature demo should make the north star visible through one ordinary request, not a staged sequence of unrelated tool calls:

- Start from a granted project folder and repository; connect notes, decisions, current files, and relevant app/browser state, while identifying conflicting or stale material.
- Research the important unknowns from current sources, compare evidence, and keep citations attached to the claims they support.
- Form a durable plan and delegate independent research, implementation, and verification tasks to isolated specialists with explicit scopes and shared budgets.
- Create or improve a working project deliverable, then operate its real UI or browser preview, run applicable checks, find defects, and iterate on the result.
- Prepare launch materials and a reviewable release candidate; keep publishing, sending, purchasing, deleting, and account changes behind distinct approvals.
- Persist progress across an injected interruption and resume without repeating uncertain external effects.
- Present the plan, current step, meaningful observations, worker results, source evidence, changed files, verified outcomes, approvals, and open decisions in one mission view.

This is the eventual integration target for phases 0–7, with each dependency proven in smaller slices first. The first version should use a modest, user-selected project and a clearly granted workspace. It must preserve a human-readable permission boundary and stop before consequential external actions unless explicitly approved.

## Release scorecard

Every milestone reports these measurements separately; do not hide a failing dimension inside one blended score.

- Verified task completion and false-completion rate.
- Evidence coverage: fraction of material claims/actions with validated receipts.
- Recovery success after interruption, timeout, changed UI, and stale source.
- Human interventions and approvals per successful task.
- Median and tail latency, cold start, peak RAM/VRAM, idle CPU, and disk footprint.
- Local-model success by model/runtime/hardware; online usage and estimated cost by provider.
- Privacy/policy violations, secret leaks, out-of-scope file attempts, and unapproved external effects. Any protected action without authorization blocks release.
- Artifact quality and repeatability on the same task set.
- Supervision removed per correctly completed mission, including intervention count and the number of steps completed without the user having to prescribe a workflow.

## Working rule

For each active work session: inspect the current branch and unfinished gates, choose the highest-impact dependency, implement one complete slice, add deterministic regression coverage, run the relevant checks, and update this plan with evidence and blockers. Live-model and real-desktop evaluations are explicit opt-in experiments; deterministic tests must remain fast, private, and independent of provider availability.
