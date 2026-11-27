# Jarvis: Vision and Feature Blueprint

**Research snapshot:** 22 November 2026
**Status:** The first execution-kernel slice is implemented. Its standard-library test suite covers privacy gates, file scopes, storage/config upgrades, provider normalization, bounded resources and context, Windows drive discovery and grant coverage, offline/incomplete drive indexing, approval-gated desktop scrolling/dragging, browser link clicks, and approval-gated verified browser/desktop UIA text, checkbox, and dropdown controls, bounded desktop-window screenshot capture and multimodal payload mapping, combined desktop observation with an opt-in screenshot layer and independent layer failures, redacted browser UIA inspection, bounded directory listing, approval-gated copy/move verification and cross-volume fallback, hash-guarded UTF-8 text replacement with protected original-byte undo backups, ACL-preserving Windows file replacement, the local file-operation journal (DPAPI-protected on Windows) with path-checked undo and crash recovery, inspectable mission traces, cross-process mission run exclusion, CLI diagnostics, interrupted-action recovery, and worker-swarm scope boundaries. The bounded worker swarm supports reasoning-only tasks by default and explicitly scoped, read-only file research when the mission privacy policy permits it; workers cannot write files or operate apps. Each worker has model-round and tool-call limits, and its actions are recorded in the mission trace. File operations now list one granted folder and copy or move individual regular files between granted folders; copy destinations cannot overwrite existing files, and cross-volume moves record the verified destination before removing the source. `files.read` returns a content hash for supported text files, and approval-gated `files.replace_text` accepts only a matching hash and keeps a protected undo copy; changed files are refused. `files.operations` exposes recent operations within current grants, and approval-gated `files.undo` refuses changed files and restore-path collisions. Screenshots from any visible desktop window flow into supported vision-capable provider formats with bounded JPEG capture and desktop-sharing privacy gates. Ctrl+C checkpoints missions as paused, interrupted tool calls are not replayed, and provider requests compact older turns while retaining the full local transcript and preserving earlier user follow-ups. Provider profiles carry a configurable context window; oversized protected context pauses before a model call. Config schema v4 migrates older profiles. A durable per-mission token allowance now covers lead and worker calls across resumes; OpenAI, Anthropic, and Gemini adapters receive output ceilings, successful calls without usage consume their full reservation, interrupted calls remain reserved, and `jarvis missions show` exposes usage. This is an estimated-token guard rather than a dollar cap, and OpenCode's stateless generation route does not document per-request output or usage controls. Live provider compatibility, interactive Windows UI and screenshot capture, removable/network-drive behavior on real hardware, and extended fault/stress behavior still need verification. The broader vision below remains the target; each capability should be marked complete only after implementation and verification.

Durable dependency-aware mission plans are implemented. `mission.get_plan`, `mission.set_plan`, and `mission.update_step` persist bounded acyclic plans and transitions as protected mission events, with revision checks and guarded status transitions; a step cannot become active until its prerequisites succeed, and independent steps can proceed independently. Marking a step succeeded requires evidence IDs that point to saved successful task-tool results in the same mission; protected result digests detect transcript changes, and reads return a success to pending when its receipt no longer validates. Legacy success states without receipts also return to pending for re-verification. Revising a step resets it and its downstream dependents. `jarvis missions show` exposes the current plan and bounded event trace without the saved conversation, while `jarvis missions evidence` prints a validated, bounded receipt for review and labels tool output as untrusted.

Scheduled continuations use a SQLite-backed due queue, expiring claims, atomic transcript delivery, and list/cancel/run-due CLI commands. A continuation can repeat at a fixed interval for up to 365 additional runs; the next due time is measured from successful completion, and paused or failed runs stop the series. Local jobs can be dispatched by an explicit command or OS scheduler; online jobs require fresh command-line and per-run interactive approval. This remains a lightweight dispatch hook, not a persistent service or wall-clock calendar scheduler. Storage schema v7 migrates existing schedules as one-shot jobs and preserves mission state.

Provider usage controls are implemented across missions. Each call reserves estimated input plus a bounded output allowance in a shared SQLite ledger before network dispatch; successful responses settle against reported provider usage, while missing usage or an interrupted call consumes the full reservation. Parallel workers share the same atomic allowance as the lead agent, and mission inspection reports both accounted tokens and outstanding reservations. OpenAI, Anthropic, and Gemini adapters enforce output ceilings. Storage schema v5 adds the ledger. This does not guarantee a dollar ceiling because token estimates and provider prices differ; OpenCode's one-shot route also lacks a documented request-level output cap and token usage report, and plugin adapters must implement the request cap themselves.

The indexed `files.search` tool can filter granted-root results by filename/content keywords, extension, and explicit-timezone ISO 8601 modification bounds. The underlying index already stores modification times, so this query path adds no schema migration or third-party dependency.

The browser toolset also provides `browser.observe`: one bounded UI Automation snapshot with the browser's redacted HTTP(S) URL, plus opt-in screenshot and accessible page-text layers. Page text is capped at 8,000 characters, includes its source URL/time/hash, is labeled untrusted, and excludes form values. Screenshots stay off by default, and each layer can fail independently. This reads only text exposed by the visible browser's UI Automation tree; it is not a web crawler or a full-page fetcher.

`browser.navigate` can load an HTTP(S) URL in an already selected visible browser window through the ordinary address-bar keyboard shortcut. It blocks embedded URL credentials and non-HTTP(S) schemes, requires approval, and reports only a redacted URL; the mission must inspect the resulting page before treating navigation as successful.

`browser.open_in_new_tab` follows the same validation and approval rules while creating a new tab in the selected visible window, preserving the user's current page.

`browser.select_tab` selects a unique visible browser tab by its accessible name through UI Automation's selection pattern, with a click fallback and an explicit verified/unverified result. It requires approval and refuses ambiguous tab names.

## The vision

Jarvis is not a chatbot with a few buttons. It is a personal operator for your digital life: it can understand the state of your chosen workspace, take a large outcome, work it across applications for hours or days, learn the way you like recurring work done, and return with proof of what changed. It should feel startlingly capable because it sees the connections between files, apps, projects, and unfinished work that normally make a person do all the coordination by hand.

The north star is broad: if a person can complete a task through a computer, Jarvis should be able to learn and attempt that task through the same visible interfaces, then verify the outcome. No task should be excluded just because there is no prebuilt integration. This is a capability ceiling to build toward, not a claim that every task will work on day one.

**The signature promise:** “Tell Jarvis what your digital world should look like when it is done. It figures out what that requires, carries the work across your computer, and comes back with the finished result and proof.”

## Product principles

1. **The computer is the universal interface.** Start with what a person can see and do: desktop, browser, keyboard, mouse, files, windows, and accessibility controls. Add app-specific connectors or APIs as optional speed and reliability boosts, never as prerequisites for the product to work.
2. **Unbounded capability, bounded authority.** Make the range of tasks broad; make access and permissions precise. Every action has an expected result; Jarvis observes the result, retries safely, or stops with a useful explanation.
3. **Local-first and user-owned.** Keep the control service and task history on the user’s PC by default. Make cloud models, remote machines, and syncing explicit choices. Let users inspect, edit, export, and delete stored memories and activity.
4. **Visible autonomy.** Show the goal, current step, active app, important observations, files changed, and next decision. Let the user pause, interrupt, take over, or redirect a run at any time.
5. **Permission follows consequence.** Reading and drafting can usually proceed within an approved workspace. Sending, buying, publishing, deleting, installing, or changing account/security settings needs a clear confirmation unless the user has made a narrow standing rule.
6. **Honest capability.** Keep evidence for completed work, identify what was not verified, and never claim success when the UI or output does not support it.
7. **No stealth or evasion.** Build accurate, ordinary computer control. Do not add bot-detection evasion, human impersonation, or CAPTCHA bypass.
8. **Build for a product lifecycle.** Treat Jarvis as software that may be shipped to real users: version provider/tool/plugin contracts and stored data, support safe configuration and database upgrades, produce reproducible packages, expose actionable diagnostics, and keep privacy and security reviewable. Do not assume a specific pricing, hosting, or enterprise model before the product needs one.

## Capability ceiling: what “frighteningly capable” means

Jarvis should eventually be able to do these kinds of work without the user having to design a workflow first:

- **Take an outcome, not a recipe.** “Get this product launch ready” can mean inspect the project, find the latest decisions, identify missing assets, update the release checklist, prepare draft copy, validate the build, and return a short list of decisions only the user can make.
- **Understand the user’s computer as a whole.** With permission, search and connect files across every granted drive, project folder, calendar, notes, open work, and relevant messages. Find the latest version, notice contradictions, and carry context between tasks without making the user re-explain it.
- **Operate unfamiliar software.** Inspect an app it has not seen before, identify its controls, learn the local interaction pattern, and complete useful work through its visible interface. When a window or flow changes, re-observe and adapt instead of blindly replaying clicks.
- **Stay on a mission through setbacks.** Continue across app restarts, waiting periods, new files, and multi-day work. Preserve checkpoints, notice when the original plan is no longer valid, and ask a focused question only when a human decision is truly needed.
- **Learn from one demonstration.** The user performs a recurring task once; Jarvis turns that demonstration into an editable procedure, tests it against a safe copy or preview, and improves it when the user corrects a step.
- **Act before being asked, inside a chosen perimeter.** Watch a user-selected project, folder, or schedule; notice an important change; prepare the next useful step; and either perform pre-authorized reversible work or surface a concise approval request. Never silently expand what is watched or what it is allowed to change.
- **Build, test, and operate the thing it creates.** Make a code change or document, open the real application, inspect the result, find what is wrong, fix it, and repeat until the user’s success condition is met.
- **Spawn a real agent swarm for large work.** Create specialist workers for research, coding, document batches, and independent verification; give each a scoped assignment and isolated workspace; coordinate dependencies; and have a lead agent resolve disagreements and deliver one checked result. Scale the swarm to the task and available resources rather than using a fixed showy agent count.
- **Know when it is uncertain.** Detect that it is in the wrong account, that the screen differs from expectation, that a source is untrustworthy, or that the action could have an external consequence. Stop at the right boundary and present the exact decision.

The unsettling feeling should come from Jarvis remembering the shape of the work, navigating the computer fluidly, and finishing chains of tasks that usually require a person to supervise every transition. It should never come from hidden access, covert monitoring, impersonation, or actions beyond the user’s authority.

### High-ceiling missions

- **“Get my week back under control.”** Review the selected inbox, calendar, project folders, and task lists; identify deadlines, stalled conversations, and work that conflicts; prepare a prioritized plan; draft routine responses; and create the briefings and calendar changes needed to execute it. Ask before sending or moving commitments.
- **“Take this side project from notes to launch-ready.”** Gather the user’s notes, map unknowns, research alternatives, build the first working version, generate the needed assets and documentation, test the app in its real interface, find and fix issues, and prepare a release package. Publishing remains a separate, explicit approval.
- **“Make this repository boringly reliable.”** Inspect the project structure and recent changes, run the existing checks, reproduce failures, trace likely causes, fix them in an isolated worktree, verify the app from the user’s point of view, and return a reviewable diff with evidence.
- **“Handle this application process.”** Find relevant opportunities in approved sources, compare them to the user’s criteria, prepare tailored documents from approved information, fill forms, track missing items, and stop at declarations, signatures, or submission.
- **“Reconcile this month.”** Gather statements and receipts from user-selected locations, match transactions, explain anomalies, create a sourced spreadsheet and summary, and prepare—but do not initiate—payments or filings.

The ambition metric is **supervision removed per correctly completed mission**, not number of tools exposed or number of autonomous actions taken. Jarvis should eventually handle dozens of dependent steps while asking for fewer, better-timed decisions.

## Feature list

### 1. One command surface for real work

- Natural-language task box plus push-to-talk voice input; voice tasks can be interrupted naturally.
- A mission view that shows a short plan, current action, progress, elapsed time, blockers, approvals, and final artifacts.
- Follow-up messages can change the goal while preserving the task’s relevant context.
- Tasks can be started from the desktop, a hotkey, a tray icon, or later from a phone companion.
- Continue the same mission from desktop, web, phone, or an approved messaging channel; preserve state, artifacts, approvals, and history across surfaces.
- Send useful notifications with a short status, relevant artifact, and direct controls to approve, redirect, pause, or resume.
- A quick command mode handles simple questions without launching a full multi-step mission.

### 2. Universal PC control

- Find, open, switch, resize, and close applications and windows.
- Read the computer as a changing environment using Windows UI Automation/accessibility information, screenshots, OCR, application structure, and visual grounding together.
- Click, type, scroll, drag, select text, use keyboard shortcuts, and interact with menus and dialogs.
- Use clipboard and file-picker flows where they improve reliability.
- Search and index files across every drive the user grants, including large content libraries and removable or network drives where available. Search by name, type, content, date, project, and related files.
- Build a fast, incremental local index with keyword and semantic retrieval, duplicate/version relationships, file provenance, and user-controlled exclusions; make re-indexing and index deletion obvious.
- Read, create, copy, move, rename, organize, compare, and restore files across approved locations. Offer whole-drive access as an explicit, inspectable scope; respect Windows permissions and user-configured exclusions.
- Find duplicates, stale versions, large files, downloads, and related material; propose cleanup and keep a recovery path for changes.
- Use the browser as an ordinary user would: navigate, search, inspect pages, fill forms, and move between tabs.
- Support an isolated agent browser profile as well as an explicitly paired user profile; make active sign-in and session use visible and let the user take over login or multi-factor prompts.
- Capture and replay browser task state with screenshots, page structure, URLs, downloads, and navigation history so interrupted tasks can resume accurately.
- Use command line, scripts, and developer tools for suitable tasks, inside a scoped workspace or isolated run environment.
- Generalize to unfamiliar apps by observing controls and testing its understanding against the live UI, instead of requiring a hand-written script for every app.
- Run in a dedicated/virtual desktop so Jarvis can work without taking over the user’s active screen.

### 3. Goal planning and execution

- Convert a high-level outcome into a dependency-aware mission plan with clear success conditions, alternative routes, deadlines, and points that require user judgment.
- Track task state as durable steps: pending, active, waiting for user, succeeded, failed, or skipped.
- Choose the right action method per step: visual UI, accessibility control, browser structure, file operation, shell, or an explicitly connected tool.
- Verify important transitions, such as a file appearing, a form showing the entered values, or an application displaying the expected result.
- Diagnose and recover from stale windows, changed layouts, timeouts, login prompts, unexpected dialogs, partial writes, and app crashes; revise the plan when the environment changes.
- Save checkpoints and resume interrupted tasks without blindly repeating external actions.
- Provide a swarm orchestrator that can spawn, assign, monitor, pause, and stop specialist agents; share task context safely; enforce per-agent tool and file scopes; coordinate dependencies; prevent conflicting writes; set per-mission time/token/worker budgets; and review the combined result.
- Parallelize research, read-only analysis, file batches, and isolated code work. Serialize actions on a shared desktop unless workers have separate desktops or sessions.

### 4. Research and knowledge work

- Search the web, inspect source pages, compare claims, and return links and evidence with the result.
- Run deep research as a staged workflow: expand queries, search primary sources, fetch full pages, deduplicate, resolve conflicts, verify quotations and facts, then produce a cited deliverable.
- Extract structured data in batches from user-granted files, websites, or desktop forms into a spreadsheet or database-ready output with source and timestamp per row.
- Read common office and media files, including PDF, DOCX, XLSX, PPTX, images, audio, and video.
- Work across a user-selected project folder and its instructions, notes, and reference files.
- Produce finished deliverables: reports, summaries, spreadsheets, presentations, PDFs, email drafts, code changes, and organized folders.
- Keep source-to-claim links for research work and distinguish sourced facts from Jarvis’s own inferences.

### 5. Memory that users can govern

- **Task memory:** short-lived context for the current mission.
- **Project memory:** chosen files, instructions, decisions, and facts for a project.
- **Preference memory:** writing style, preferred folders, recurring choices, and corrections.
- **Procedure memory:** reusable steps for tasks the user repeats.
- Show where a remembered item came from, when it was learned, and whether it is certain or inferred.
- Ask before saving sensitive or highly personal information; offer one-click correction, expiration, export, and deletion.
- Never store passwords, authentication tokens, or secrets as conversational memory.
- Build a navigable map of a selected project’s files, people, decisions, deadlines, and recurring procedures; keep links back to the originals instead of relying on opaque summaries.
- Learn preferences from corrections and successful work, but show the proposed change and let the user disable or reset learned behavior.
- Search previous missions and their outcomes when a new request resembles earlier work; distinguish recalled history from general knowledge.
- Periodically propose useful memories or skills based on repeated work, but stage those changes for review instead of silently rewriting Jarvis’s behavior.

### 6. Skills and integrations

- Ship a useful built-in skill kit from the start, not just a skill editor. First skills: whole-drive file search; safe file organization, duplicate review, archive, and format conversion; document/PDF reading and drafting; spreadsheet analysis and charts; presentation creation; sourced web research; browser form filling; email/calendar preparation; screenshot/OCR, transcription, and clipboard tasks; code edits and project checks; app/system diagnostics; backup/restore; and meeting or daily brief preparation.
- Turn a successful workflow into a reusable, reviewable skill with inputs, steps, expected results, and failure handling.
- Let users edit, disable, share, import, and export skills.
- Use the portable Agent Skills folder format (`SKILL.md` plus optional references, scripts, and assets); validate metadata and dependencies on import, keep versions, and support rollback.
- Bundle skills, specialist-agent profiles, connectors, reference material, and UI workflows into installable job packs.
- Support standard tool protocols such as MCP for optional connectors, with per-tool permissions and clear provenance.
- Keep UI automation available when no connector exists or an integration is unavailable.
- Organize skills into a discoverable library with clear descriptions, required permissions, and examples; allow trusted community skills later without weakening the core permission rules.
- Scan imported community skills and plugins for declared permissions and executable code, explain their behavior, and require approval before installing or granting secrets.

### 7. Automations that keep working

- Run approved tasks on a schedule or in response to clear local events, such as a file arriving in a watched folder.
- Support event triggers from local file changes, timers, webhooks, and optional connected-app events; show exactly what is monitored and provide a one-click pause.
- Display automation triggers, inputs, last run, next run, outputs, and failures.
- Apply the same permissions to background runs as interactive ones; pause for approval when a task reaches a consequential action.
- Resume long tasks, notify the user when they finish or need a decision, and make every run auditable.
- Maintain a user-approved “work queue” of opportunities and blockers found in watched areas; offer next actions with their reason and evidence.
- Run cloud-safe work while the PC sleeps if the user opts into a hosted worker; route tasks that need local drives or desktop apps to the paired PC and show when that device must be awake.

### 8. Multi-model and multimodal support

- Use a provider-neutral model interface so Jarvis can use hosted models, local models, or a mixture.
- Route perception, planning, coding, and summarization to models suited to each task, while showing cost and latency controls.
- Route between cloud and local models based on user policy, data sensitivity, task capability, availability, cost, and latency; support provider failover without losing task state.
- Accept screenshots, documents, voice, audio, and video as task inputs; add opt-in live camera or screen context with a persistent visible indicator.
- Speak results aloud, transcribe voice notes, summarize recordings, and create or edit images and media through installed tools or providers.
- Keep the action protocol independent from any one model so models can be changed without rebuilding the runtime.

### 9. Trust, control, and recovery

- Permission levels such as **Observe**, **Draft**, **Act in approved workspace**, and **Ask before external or destructive actions**.
- Let the user set a mission delegation envelope: allowed drives/apps/sites, permitted action classes, time and cost budget, completion criteria, excluded actions, and where Jarvis must stop for a decision.
- Support reusable, narrow standing authorizations for low-risk routine work while retaining confirmation checkpoints for external commitments and irreversible changes.
- Preview proposed sends, purchases, publishing, deletions, installs, and account changes before confirmation.
- Protect against malicious instructions found in web pages and files; treat outside content as data, not authority to change the user’s request or permissions.
- Keep an event log of observations, actions, approvals, results, and affected files, with sensitive values redacted.
- Provide stop, pause, undo where available, retry, and take-over controls.
- Keep secrets separate from prompts and constrain local file, network, and shell access by policy.
- Give every worker and skill an explicit capability manifest: files, apps, network destinations, commands, and external actions it may use.
- Keep a protected user-instruction layer above web pages, emails, documents, and skills; outside content can inform a task but cannot expand its authority.
- Provide isolated workspaces, worktrees, virtual desktops, and disposable sandboxes for parallel work and risky code execution.
- Use a local permission broker for drive, microphone, camera, screen capture, browser profile, network, and remote-device access; show active grants and revoke them immediately.
- Retain a tamper-evident mission ledger with before/after evidence, approvals, model/tool versions, costs, and a replayable action trace, while redacting secrets.

### 10. Mission control across devices

- Keep one local gateway as the source of truth for devices, active runs, schedules, permissions, connectors, and notifications.
- Pair a phone or tablet to start missions, view live status, receive screenshots and artifacts, answer questions, approve gated actions, pause the agent, or take over the PC.
- Add optional messaging channels as thin remote controls that point back to the same mission, not independent agents with fragmented memory.
- Support an always-on home PC or self-hosted server for background work; make remote access private, authenticated, revocable, and disabled until configured.

### 11. Builder and developer mode

- Inspect a repository, understand project instructions, issue a plan, edit files, run commands and existing checks, inspect diffs, and explain each change.
- Use isolated Git worktrees for competing or parallel code tasks; review and merge only after integration checks.
- Launch local apps and browser previews, inspect screenshots, compare against the requested design, and iterate on UI defects.
- Work with multiple repositories, terminals, remote development machines, pull requests, issue trackers, and CI status through UI-first workflows plus optional integrations.
- Build small utilities or apps from a natural-language goal, package them for review, and only install, deploy, or publish after the user grants that step.

### 12. Artifact studio

- Preview, edit, compare, and version generated DOCX, XLSX, PPTX, PDF, images, code diffs, websites, dashboards, and reports inside the mission.
- Preserve editable source files and provide clear output locations; let users ask for revisions against the actual rendered artifact.
- Generate interactive dashboards/widgets for ongoing goals, with the data sources and refresh triggers visible.

### 13. System caretaker

- Inspect startup apps, storage usage, app versions, updates, logs, and common configuration problems when asked.
- Diagnose a computer issue from symptoms, event logs, screenshots, and recent changes; propose a reversible fix and verify after applying it.
- Install, update, or remove software only through normal user-visible OS mechanisms and the permission rules; provide rollback guidance and keep a change record.

## What should make Jarvis feel like Jarvis

- **“Make sure I’m ready for tomorrow.”** Reconcile the calendar with the selected project folders, gather current decisions, spot missing preparation, draft materials, and leave a compact briefing with links and only the unresolved choices.
- **“Take this idea to a working demo.”** Inspect the project, plan the work, build the feature, create or update assets, run checks, launch it, inspect the actual interface, fix defects, and return a demo plus a precise change log.
- **“Find out why this keeps breaking.”** Observe a user-approved app or workflow over a bounded period, connect failures to logs and recent changes, reproduce the issue safely, identify likely causes, and prepare a tested fix for review.
- **“Turn my files into a decision.”** Search a selected library of documents, reconcile conflicting versions, trace each conclusion to its source, calculate the alternatives, and create a report, workbook, and recommended next steps.
- **“Run this process every Friday.”** Learn the process from a demonstration, draft the reusable skill, test it on a safe sample, then run it on schedule within the chosen permission limits and report only exceptions.
- **“Find everything I have about this.”** Search across granted drives and supported file types, cluster related versions, map where each item came from, and produce a linked dossier without making the user know where the files were saved.
- **“Make my workspace sane.”** Map duplicate, stale, and active work across granted drives; propose a reversible cleanup; group files and create an index; preserve originals until the user approves any permanent deletion.
- **“Keep this project moving.”** Track an explicitly selected project for new files, approaching dates, failed checks, and unanswered decisions; prepare routine next steps and bring the user the smallest useful set of approvals.

## Build order

The detailed implementation sequence, repository gap assessment, architecture contracts, phase dependencies, demonstrator, and release gates are maintained in [JARVIS_PRODUCT_ROADMAP.md](JARVIS_PRODUCT_ROADMAP.md). Its order is: prove the live local-model path; harden the mission kernel; build evidence-backed research; make cross-app UI operation reliable; expand isolated swarms; add governed memory and durable triggers; make verified artifacts first-class; add multimodal/paired surfaces; then meet commercial release requirements. The phases are gated by evidence, not by feature counts.

## System architecture Jarvis needs

| System | Responsibility |
|---|---|
| **Gateway and device registry** | Own durable mission state, paired devices, channels, model profiles, permissions, schedules, and notifications. The local PC remains the source of truth unless the user chooses a hosted runtime. |
| **Mission orchestrator** | Turn outcomes into a dependency graph, dispatch tools and agents, track evidence and budgets, re-plan after changes, and decide when to continue, retry, or ask the user. |
| **Windows action runtime** | Combine UI Automation, window/process APIs, browser structure, OCR, visual grounding, keyboard/mouse, clipboard, and native app controls. Prefer the most reliable ordinary interface available for each step. |
| **Filesystem and knowledge index** | Index user-granted drives incrementally; parse formats; retain file provenance and metadata; provide lexical, semantic, and relationship search; watch only selected paths. |
| **Browser runtime** | Manage visible agent sessions, isolated profiles, page state, downloads, screenshots, and user sign-in handoff; persist enough state to resume safely. |
| **Swarm scheduler** | Create specialist agents, allocate models and tool permissions, isolate files/worktrees/desktops, coordinate dependencies, limit resource use, and require a supervisor to reconcile and verify. |
| **Skill/plugin registry** | Discover and validate portable skills, version changes, describe permissions, package agents/connectors/assets, and let users enable or revoke capabilities. |
| **Memory and context store** | Manage task, project, preference, procedural, and episodic memory with provenance, search, retention rules, and user correction. |
| **Job and trigger service** | Run durable tasks, schedules, file watchers, webhooks, retries, and notifications. Route local-computer work to the paired PC and cloud-safe work to an opted-in worker. |
| **Artifact and evidence store** | Save editable outputs, previews, diffs, screenshots, action traces, approvals, sources, and verification results under the mission. |
| **Policy and audit broker** | Enforce file/app/network/tool grants, external-action approvals, untrusted-content handling, secret redaction, stop controls, and auditable history in code. |

## Landscape research: current products

These are feature patterns described in official product pages and documentation checked on 22 November 2026. Product plans, rollout status, and platform support can change; the table records published capabilities rather than independently benchmarked performance.

| Product | Published capability pattern | What Jarvis should take from it |
|---|---|---|
| [Claude Cowork and Claude Code](https://claude.com/product/cowork) | Local files, connected apps, browser, cross-app Office work, projects, persistent context, plugins combining skills/connectors/subagents, long-running tasks, schedules, phone handoff, and a separate software-engineering agent. | One mission can cross local files, browser, and tools; reusable job packs should combine expertise, data access, and specialist workers. |
| [ChatGPT Work and Codex](https://help.openai.com/en/articles/20001275-chatgpt-work-and-codex) | Research and finished artifacts, local desktop files/apps, background computer use, voice, projects, schedules/event triggers/change monitoring, memory, mobile task steering, and a developer workflow spanning repos, diffs, PRs, worktrees, and remote machines. | A single task system needs both knowledge work and coding, with mobile review, computer use, automation, and project context connected. |
| [Kimi Work and Agent](https://www.kimi.ai/help/kimi-work/overview) | Local file/folder work, browser and desktop operation, professional skills, scheduled tasks, long-horizon goal mode, swarm execution, dashboards/widgets, and deliverable documents, spreadsheets, slides, and websites. Kimi describes a swarm of up to 300 agents and tasks spanning tens of hours; these are vendor-stated ceilings, not independent benchmarks. | Treat swarm, long-running goals, a persistent project dashboard, and local artifacts as first-class capabilities; expose budgets and verified results rather than chasing raw agent counts. |
| [Google Gemini Spark and computer use](https://blog.google/innovation-and-ai/products/gemini-app/next-evolution-gemini-app/) | Google describes proactive daily briefs, 24/7 task support, recurring/event-driven work, taught skills, connected apps, mobile/voice continuity, and computer-use model support for browser, mobile, and desktop agent tasks. | Add an opt-in daily brief and proactive task queue; make voice and computer use surfaces of the same mission engine. |
| [Perplexity Computer](https://www.perplexity.ai/en-GB/products/computer) and [Personal Computer](https://www.perplexity.ai/personal-computer-setup) | General-purpose workflows, subagents, parallel research/browser work, recurring monitoring, connectors, local files/native apps, and a paired phone for remote starts and approvals. Its product page describes workflows that can run for hours or months. | Pair the desktop with a remote review surface and combine research, local files, and actions in one mission; long runs need checkpoints, stop controls, and transparent budgets. |
| [Microsoft Copilot Studio computer use](https://learn.microsoft.com/en-us/microsoft-copilot-studio/computer-use) | Vision-driven browser and Windows desktop interaction without requiring an app API, use on hosted or customer machines, visible action history/screenshots, and deterministic agent flows for schedules/events and human approvals. | Blend adaptive computer use with deterministic workflows, and retain run history suitable for debugging and trust. |

## Open-source projects, standards, and benchmarks reviewed

| Project or standard | What the primary source documents | Jarvis design implication |
|---|---|---|
| [Shiva's original Jarvis](https://github.com/2505a21058-jpg/-jarvis) | The existing codebase combines RawVision's process/UIA/CDP/OCR/screenshot perception layers, action routing across multiple control engines, a shared retry/timeout executor, parallel research, and a broad built-in skill catalog. | Reuse the layered perception and failure-policy patterns in this provider-neutral kernel; audit individual action handlers before porting code, then package the strongest workflows as portable skills. |
| [Microsoft UFO²](https://github.com/microsoft/UFO) | Windows desktop-agent architecture with a host agent and app agents, UI Automation, vision-based element detection, native controls, task traces, and multi-app workflows. | Use a layered desktop runtime and combine accessibility/control metadata with visual grounding; do not bet on screenshots alone. |
| [OpenHands Agent Canvas and SDK](https://github.com/OpenHands/OpenHands) | Separate frontend and agent server, configurable local/remote backends, conversations/workspaces, isolated Docker runtimes, and scheduled/event automations. | Keep UI, mission runtime, and execution environment as separate replaceable components. Make workspace and backend choice visible. |
| [OpenClaw](https://github.com/openclaw/openclaw) | Self-hosted gateway for messaging channels, sessions, tools, memory, multi-agent routing, mobile nodes, schedules, webhooks, and skills. | A local gateway can unify desktop, phone, messaging, and always-on work without fragmenting task state. |
| [Hermes Agent](https://github.com/NousResearch/hermes-agent) | Cross-session memory search, skill creation and improvement from experience, isolated subagents, cron delivery to multiple platforms, provider choice, and local/container/remote execution backends. | Add an explicit learning loop that proposes reusable procedures, plus persistent memory and backend/model routing. |
| [browser-use](https://github.com/browser-use/browser-use) | A persistent browser execution loop using page observations and browser control, with local or hosted browser sessions and custom models/tools. | Treat the browser as a resumable execution environment with session state and evidence. Jarvis excludes stealth/evasion behavior. |
| [Microsoft OmniParser](https://github.com/microsoft/OmniParser) | Turns screenshots into structured UI regions and control descriptions to help ground visual actions. | Keep screenshot parsing as a fallback for controls absent from accessibility or browser structure. |
| [Model Context Protocol](https://github.com/modelcontextprotocol/modelcontextprotocol/tree/main/docs/specification/2026-07-28) | Standard interfaces for tools and resources exposed by external servers. | Support MCP as an optional connector layer behind Jarvis’s own permission broker. |
| [Agent Skills specification](https://agentskills.io/specification) | Portable skill folders with a `SKILL.md` entry and optional supporting resources. | Keep Jarvis skills portable, versioned, discoverable, and inspectable rather than trapped in proprietary prompts. |
| [Windows Agent Arena](https://github.com/microsoft/WindowsAgentArena) | A reproducible environment and task suite for evaluating multimodal agents across Windows applications. | Measure cross-app desktop success and failure recovery on repeatable tasks. |
| [OSWorld 2](https://github.com/xlang-ai/OSWorld-V2) and [BrowserGym](https://github.com/ServiceNow/BrowserGym) | Long-horizon desktop tasks and web-agent benchmarks with resettable environments and task-specific evaluators. | Combine public benchmark subsets with Jarvis’s own drive, skill, swarm, and interruption/resume regression suite. |

## Research conclusions for Jarvis

The frontier has converged on more than chat plus tools: local computer access, multi-step jobs, files, browser, office/code outputs, memory, skills, subagents, scheduling, and remote steering are already appearing across products. Jarvis should not treat those as optional polish. Its core differentiator should be their integration into one Windows-first operator: a user-granted whole-drive index, reliable control of any visible app, a supervised agent swarm, learned portable skills, durable tasks reachable from phone, and proof that each mission actually finished.

## Agent swarm evidence update

Read-only file workers now return structured provenance for successful `files.read` calls: source path, tool-call ID, and SHA-256 of the exact parsed bytes for supported text, Office, and PDF files. The protected mission trace records the same source list with the worker result. Search hits remain leads; the worker prompt tells specialists to cite actual reads, and the lead agent is instructed to review source paths and reread decisive files. This keeps source content out of duplicate event payloads while making worker claims easier to check.

Each swarm task can select a configured provider profile. Local missions reject online worker routes; online worker routes require an online-approved mission and must use the same endpoint as the lead. The trace records the selected profile and locality, and worker requests continue to share the mission-wide token and request allowance.

Worker conversations, pending read-only tool calls, and terminal results are now stored as compressed, locally protected checkpoints. Retrying the same delegated task resumes from the saved tool boundary and reuses completed worker results without another model request. A provider response that is lost before its checkpoint is written can be requested again, and this does not create an always-running worker service.

Optional worker artifact workspaces now hold bounded UTF-8 drafts in protected mission state; the lead can review them in chunks and export one only to a new granted path with explicit approval. This is a text-deliverable workspace, not an OS worktree or code-execution sandbox.

When the user interrupts a mission, the swarm now cancels queued tasks and signals running workers to stop at the next safe boundary. A pending read-only call stays in the checkpoint for resume; an in-flight provider request can only stop when it returns or reaches its configured timeout. Stop latency should be measured separately from overall mission latency.

## Non-goals for the foundation

- A chat interface that only returns instructions instead of doing the task.
- A brittle pile of one-off app scripts with no common action, permission, or recovery contract.
- A giant plugin marketplace before core tasks are dependable.
- Unbounded autonomy over email, purchases, publishing, or destructive changes.
- Stealth, CAPTCHA bypass, bot-detection evasion, or pretending to be a human.

## Research notes

Product pages change frequently. The competitor notes above capture capabilities described in official product pages and public repository documentation as of the research snapshot; availability can vary by account, platform, and region. This is a direction-setting survey, not a claim that every advertised vendor feature has been independently benchmarked.
