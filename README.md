# Jarvis

Jarvis is a local-first computer agent, not a chat UI. This working slice gives it a small Python runtime, saved and schedulable missions, local file listing/search/read/create/copy/move, opt-in web search and bounded fetch with an encrypted mission source ledger, local `SKILL.md` workflows, visible browser handoff, bounded page-text snapshots and form filling, browser and desktop screenshots, Windows UI Automation, an approval-gated command runner, a bounded parallel worker swarm, local-only watched-folder triggers, and one normalized interface for model backends.

The product north star, target architecture, repository gap assessment, phased roadmap, and release gates live in [JARVIS_PRODUCT_ROADMAP.md](JARVIS_PRODUCT_ROADMAP.md). The broader capability inventory and landscape research are in [JARVIS_VISION_AND_FEATURES.md](JARVIS_VISION_AND_FEATURES.md).

## Design targets

- **Fast and light:** Python 3.11+, standard library for the runtime, SQLite for state and search, lazy imports for optional desktop/PDF support, and no always-on service.
- **Bounded work:** provider JSON, extracted text, command output, file sizes, tool rounds, command runtimes, and model context have explicit limits. New configs allow up to 40 model rounds by default (configurable to 64), with up to three additional rounds available for tool-failure recovery. Each mission also has shared token and request ceilings and each provider call has its own timeout. There is not yet a total mission wall-clock deadline. Tool exceptions, nonzero command exits, failed verification, unavailable results, and other explicit failure outcomes trigger a bounded recovery instruction; failed outcomes are not saved as success evidence. If recovery cannot verify progress, Jarvis pauses instead of marking the mission complete. Long missions use a rough tokenizer-independent estimate with reply headroom; older assistant/tool output is compacted for model requests while earlier user follow-ups are kept verbatim. The complete local transcript stays on the device, and Jarvis pauses if protected instructions cannot fit.
- **Recoverable state:** mission progress is checkpointed around tool calls; Ctrl+C pauses the mission, and interrupted actions are marked uncertain instead of replayed. Swarm workers receive a cooperative stop signal and save pending read-only work at safe boundaries. An in-flight provider request may run until its configured timeout before the worker can stop. A local cross-process lock prevents overlapping runs of the same mission and is released by the operating system if Jarvis exits unexpectedly. SQLite data carries a schema version.
- **Local first:** the default profile points at a loopback Ollama endpoint. Local profiles are restricted to loopback URLs. There is no automatic cloud fallback.
- **Private online mode:** online model missions require `--approve-cloud`; web research and saved-memory access each require a separate per-run grant; local-file and desktop tools require their own opt-in flags. Web tools send only the minimized query or requested public HTTPS URL to the configured search endpoint and public page host, never local files or desktop state. Saved memory reaches an online model only with `--share-memory`. Commands remain local-only. Provider credentials come from environment variables, never `config.json`.
- **Bounded model use:** each mission shares one persistent token allowance across the lead agent, parallel workers, and resumes. Calls reserve estimated input plus the per-call output ceiling before contacting a provider; reported usage settles that reservation, and missing usage stays conservatively charged. `jarvis missions show` reports accounted and uncertain reserved tokens. This is a token guard, not a dollar guarantee: provider tokenizers/prices differ, and OpenCode's stateless generation API does not expose a request-level output cap.
- **Broad provider support:** native OpenAI Responses, Anthropic Messages, Gemini function calling, OpenAI Chat Completions compatible services, OpenCode's one-shot local server API, plus installable adapter plugins.
- **Visible authority:** file creation/copy/move, desktop changes, and local command execution stop for approval. A durable SQLite ledger permits one effect record per mission, actor, and tool-call ID, and records the tool, capability class, canonical-argument SHA-256, decision, and effect outcome; raw arguments are not copied into the receipt. Resume marks pending approvals, approved-but-not-started actions, and started-but-unfinished effects separately, and the runner never replays those calls automatically. This prevents duplicate use of one call ID; it cannot guarantee exactly-once behavior at an external service boundary.

Online means the mission prompt and model context are sent to the selected provider. Jarvis cannot make an online model both reason over private prompt text and keep that text from the provider. The separate sharing flags control whether local file or desktop tools are even exposed to that model; model-provider retention and use are subject to that provider's terms and settings.

Desktop screenshots are stored as part of the local mission transcript. On Windows the mission transcript uses DPAPI protection. Screenshots go to an online provider only when the mission has the separate `--share-desktop` grant; local missions keep them on the PC. OpenCode's current text-generation adapter cannot accept image attachments, so visual tasks need a vision-capable provider profile.

## Web research and evidence

`research.search_all` searches explicitly selected `local_files`, `web`, or both in one call. The runtime checks the local-file and web grants independently before searching. Use `local_query` and `web_query` when each source needs different wording; only the selected web query is sent to the configured search endpoint, never `local_query`. The tool does not attach file contents to that request, so keep the web query free of private file text. On online-model missions, file hits reach the model only when `--share-files` is granted. Indexed file excerpts may be stale and must be verified with `files.read`; web snippets are leads and must be fetched before citing.

Choose the search adapter in `config.json`. The default `duckduckgo-html` adapter is keyless and best-effort. For more control, set `search` to `{"adapter":"searxng-json","base_url":"http://127.0.0.1:8888"}` for a local SearXNG instance, or use a public HTTPS instance on port 443. The selected query is sent to that instance; a SearXNG instance can then send it to the search engines enabled by its administrator. Plain HTTP is accepted only for a numeric loopback address, and redirects are not followed. SearXNG must have JSON output enabled; many instances disable that format and will return a clear error. See the official [SearXNG Search API documentation](https://docs.searxng.org/dev/search_api.html). No paid search API key is required by this adapter.

Web access is off by default, including for local-model missions. Grant it for one run with:

```powershell
jarvis run --provider local --model qwen3.5:4b --allow-web "Compare current evidence for these options"
```

For an online model, use both `--approve-cloud` and `--allow-web`: the first sends mission context to the selected model provider; the second allows search queries to reach the configured search endpoint and requested public HTTPS URLs to reach their public hosts. Local-file and desktop access remain separate grants. A resumed mission needs a fresh `--allow-web`, as does each explicit `scheduler run-due --allow-web` dispatch.

The default `DuckDuckGoHTMLBackend` uses DuckDuckGo's [non-JavaScript HTML interface](https://duckduckgo.com/duckduckgo-help-pages/features/non-javascript/) as a best-effort adapter, not a guaranteed search API. The optional `SearXNGJSONBackend` uses its JSON search endpoint; configured public HTTPS endpoints are DNS-pinned to a public IP, while plain HTTP is restricted to numeric loopback. Both adapters send no cookies, cap response size, reject redirects, and return only public HTTPS result URLs. Search results are leads; `research.fetch` retrieves bounded public HTTPS text pages, and `research.read_source` can reopen exact excerpts by mission-scoped source ID. `research.refresh_source` re-fetches a saved public-web source under the current run's `--allow-web` grant. It compares SHA-256 hashes of normalized extracted text; unchanged pages keep the original record, while changed pages create a linked immutable source version. This does not compare raw HTML or prove that any claim remains supported. `research.capture_browser` can save up to 8,000 characters from the currently visible browser accessibility tree to that same encrypted ledger. It makes no network request, skips screenshots, excludes form-field values, and labels captured page text untrusted. Browser sources stay hidden from online model runs unless `--share-desktop` is granted, including when reading the ledger on a later run. On Windows the local store uses DPAPI. Each mission can save up to 100 sources, each with at most 32,000 extracted text characters. Fetching is limited to public hosts on standard HTTPS, text content types, bounded response sizes, and a small redirect count; private network addresses, embedded credentials, non-HTTPS URLs, and token-like URL parameters are rejected. JavaScript-only, login-gated, and non-text sources are not supported by the web fetcher.

`research.validate_citation` checks that a claim's source ID, saved hash, quoted text, and character offsets match the encrypted mission source. `research.assess_claim` can then make one additional, budgeted request to the same configured provider with only up to three exact cited excerpts and no tools or network access. It returns a bounded second-pass model judgment (`supported`, `contradicted`, `mixed`, or `insufficient`); confidence is not calibrated and the assessment is not proof. Providers that explicitly cannot enforce an output-token limit are refused for this assessment. Invalid pointers and browser/file sources without their separate sharing grants are refused before the request. Jarvis does not continuously monitor source age or fan out across multiple separately configured search endpoints. `research.refresh_source` is an explicit point-in-time recheck, not continuous monitoring. Treat citations as reviewable evidence and have Jarvis state when evidence is missing, stale, conflicting, or truncated.

## Approved cross-mission memory

Memory starts empty and is never captured automatically. Add a stable preference or fact directly with `jarvis memory add "Answer style"`; Jarvis asks for its text in a hidden terminal prompt. Use `jarvis memory list`, `search`, `show`, and `replace ID "Title"` to inspect or correct it. `jarvis memory delete ID` asks before deletion; scripts must pass `--yes`. Saved entries are capped at 500, with up to 4,000 characters and eight tags each. Credential-like assignments, common API token forms, private keys, and bearer tokens are rejected.

Memory tools are absent unless enabled for that run. A local mission uses `--use-memory`; an online mission uses `--share-memory` along with `--approve-cloud`. The latter lets selected memory entries enter the online model context. Grants are fresh on every resume and scheduled dispatch. When Jarvis proposes remembering, replacing, or forgetting something through a mission, each change stops for explicit user approval. The current user message takes precedence over saved memory, which may be stale.

`jarvis missions show` includes `memory_retrievals`: saved-memory IDs and revisions that memory tools returned during that mission, with the retrieval tool and event ID. The encrypted access event contains references only; it does not store the search query or memory text. This proves which entries were exposed to the mission, not whether the model relied on them in its reasoning. `missions watch` streams the same bounded references as they are retrieved.

```powershell
jarvis run --use-memory "Plan my week around my usual work preferences"
jarvis run --provider my-cloud-profile --approve-cloud --share-memory "Draft a travel plan using my saved preferences"
```

Memory text uses the same local protection as mission data: Windows DPAPI on Windows; on other platforms the database is restricted to the current user's file permissions but is not encrypted at rest. Search is bounded lexical matching over at most 500 saved entries, not semantic retrieval or automatic learning.

Memory tool arguments are redacted in saved mission transcripts. Retrieval results are omitted, and write tools retain only a bounded status and memory ID so a resumed mission can avoid repeating a completed change. A resumed mission must search or read again under a fresh memory grant. Text the user or Jarvis states in ordinary conversation remains in that mission's history; deleting a memory entry does not erase such conversation history. Delete the relevant mission as well if that transcript should be removed.

## Install

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[desktop,documents]"
jarvis init
jarvis doctor
```

`desktop` adds Windows UI Automation. `documents` adds PDF text extraction. The base runtime has no third-party dependencies. Configuration and mission state live under `%LOCALAPPDATA%\Jarvis` by default. On Windows, saved mission text is protected with DPAPI; the local file search index remains on the device so SQLite can search it.

Config files carry a schema version. Jarvis upgrades older configs atomically while preserving custom settings, and refuses a newer config it cannot safely interpret. The v5-to-v6 migration changes the old default mission horizon from 12 rounds to 40; other configured round limits stay unchanged.

Run the local kernel checks from the repository root with `python -m unittest discover -v`. The current suite uses only the standard library and temporary files; it does not contact model providers or inspect the user's personal files.

Run an explicit real-model smoke mission with `python -m jarvis.local_smoke --model MODEL_NAME` (or `jarvis-local-smoke --model MODEL_NAME` after installing this checkout). It accepts only an HTTP loopback-IP endpoint, creates temporary state, and exposes one inert tool; it does not use the configured Jarvis data folder, personal file roots, or desktop controls. The JSON report includes Ollama's runtime version, end-to-end time, time to the first completed model response, per-request latency, token counts, Ollama-reported load/prompt/generation timings, and a best-effort loaded-model memory snapshot when available. It omits prompt and response text from measurement records. The Ollama allocation snapshot is not a peak measurement. This evaluation contacts the local model server and can take as long as the configured request timeout.

The default `local` profile uses Jarvis's native Ollama adapter. It sends context and output ceilings as Ollama's `num_ctx` and `num_predict` settings. A profile looks like:

```json
"local": {
  "adapter": "ollama",
  "locality": "local",
  "base_url": "http://127.0.0.1:11434",
  "model": "your-installed-model",
  "api_key_env": "",
  "timeout_seconds": 90,
  "context_window_tokens": 8192
}
```

Use `adapter: "openai-chat"` with a `/v1` base URL for Ollama's OpenAI-compatible endpoint or other Chat Completions services. That compatibility endpoint does not expose Ollama's context-size control, so the native `ollama` adapter is preferred for local runs.

`context_window_tokens` is the total context size configured for that model. Jarvis reserves part of it for the model's reply and includes tool definitions in its request estimate. The estimate works across providers without requiring their tokenizer; set a lower value when the model's advertised window is smaller. Older assistant/tool output may be excerpted in provider requests, with truncation labeled. User messages are preserved, and oversized protected instructions pause the mission for you to adjust the profile or shorten the request.

The initialized config also sets `max_tool_rounds` (40, configurable up to 64), `max_mission_model_tokens` (300,000), `max_mission_model_requests` (96), and `max_model_output_tokens` (4,096). Config migration upgrades the old default of 12 rounds to 40; other configured round limits are preserved. If 12 was a deliberate choice, set it again in `config.json`. Ollama, OpenAI, Anthropic, and Gemini adapters send the per-call output ceiling; the native Ollama adapter also sends the configured context size. Input reservations use Jarvis's cross-provider estimate; provider-reported usage replaces the estimate when available. Calls that fail after reservation or return no usage keep their full reservation because Jarvis cannot prove they were free. Raise the limits in `config.json` to continue a paused mission. OpenCode's one-shot endpoint currently offers no documented per-request output limit or token usage, so its configured OpenCode model limits remain the authority for actual generation and billing. Third-party adapters should enforce `ModelRequest.max_output_tokens` and return normalized usage to get the same protection.

For OpenAI Chat Completions compatible profiles, set `options.max_tokens_field` to `max_completion_tokens` if the endpoint uses that newer field; it defaults to `max_tokens` for broad proxy compatibility.

Then run `jarvis doctor` and `jarvis roots drives` to see assigned Windows drives and whether each is fully or partially granted. Drive discovery is read-only; grant a selected full drive explicitly with `jarvis roots add C:\`, then build the local index with `jarvis files index`. Indexing never sends files anywhere. It reports progress while running; `jarvis files status` shows persisted file counts, extracted-text coverage, bytes, and update time by root. If a scan is interrupted, rerun `jarvis files index`: unchanged files reuse their cached extracted text, though Jarvis walks the granted roots again. If a drive is offline or any part of a scan is unreadable, Jarvis keeps that root's last-known search results and reports the incomplete root count; a later complete scan reconciles deleted files. Rebuild parser output with `jarvis files index --force`; clear the extracted local index with `jarvis files clear-index`.

In a mission, `files.list` browses one granted folder at a time. `files.copy` and `files.move` handle individual regular files between granted folders and always require approval. Copies stream through a temporary file, verify the byte count and SHA-256, then publish without replacing an existing destination. Cross-volume moves record the verified copy before removing the source, so an interrupted move remains recoverable. `files.read` returns a SHA-256 of the exact bytes it parsed for supported text, Office, and PDF files. `files.create_docx` creates a new Word document from Markdown using the Python standard library; it supports headings, styled inline text, lists, blockquotes, visible links, and simple tables. It checks required OOXML parts, content types, relationships, and package integrity, verifies the extracted text before writing, then checks that the persisted bytes match the validated package. It requires approval, uses only granted roots, and never overwrites. This checks package structure and text preservation, not visual layout in Microsoft Word or LibreOffice. `files.replace_text` edits only bounded UTF-8 text after the caller supplies that exact hash, requires approval, preserves UTF-8 BOM/newline style, and records a protected copy of the original bytes for recovery. On Windows it uses `ReplaceFileW` so the original ACL and file streams are preserved; replacement refuses ACL merge errors. `files.operations` shows recent operations in the current file grants. `files.undo` requires approval and exact recorded paths; it removes a copy or restores a move/edit only after checking the recorded file identity/content, and it refuses changed files or occupied restore paths. The operation journal is protected with the same local storage mechanism as mission state. Directory trees and general-purpose deletion are not implemented.

## Provider profiles

The starter config includes OpenAI, Anthropic, a `claude` profile, Gemini, Kimi, DeepSeek, OpenRouter, a generic OpenAI-compatible profile, native Ollama, and OpenCode. Configure a model and set its key in the matching environment variable, then run:

```powershell
jarvis run --provider kimi --approve-cloud "Find the latest project notes and summarize open decisions"
```

Claude uses the native Anthropic Messages adapter. The `claude` profile is an alias for `anthropic`; set `ANTHROPIC_API_KEY` in the environment and configure a supported model ID, then run `jarvis run --provider claude --approve-cloud "..."` (or pass `--model MODEL_ID`). Jarvis does not store the key in its config.

Add `--share-files` only when file results may be sent to the model. Add `--share-desktop` only when window titles/control details, screenshots, and action requests may be sent. Local-only runs use the configured default provider:

```powershell
jarvis run "Find my latest meeting notes and make a draft summary"
```

OpenCode is configured as **online by default** because its local server can route to a hosted model. Change its `locality` to `local` only when you have configured OpenCode to use a local model and verified that setup. Its one-shot generation route lets Jarvis own the tools and approvals; Jarvis does not delegate computer access to OpenCode.

Built-in packs cover visible research, file investigation, repository engineering, desktop operation, and careful writing. Install extra `SKILL.md` folders under `%LOCALAPPDATA%\Jarvis\skills` to make workflows available through `skills.list` and `skills.load`. The initialized config also includes `%USERPROFILE%\.codex\skills` when that folder exists. Skill text is treated as untrusted guidance and cannot expand the tools or file roots granted to a mission. Remove saved mission history with `jarvis missions delete MISSION_ID`.

OpenAI-compatible profiles can connect to services such as Ollama, Kimi, DeepSeek, OpenRouter, and other gateways that implement Chat Completions. For another native protocol, install a Python package that exposes the `jarvis.model_adapters` entry point. An adapter receives `ProviderSettings`, implements `complete(ModelRequest)`, and returns the shared `ModelResponse` / `ToolCall` contract. It may also declare the versioned `ProviderCapabilities` contract: protocol name, tool-call mode, image mapping, output-limit mapping, usage normalization, streaming, and request cancellation. These are adapter-level facts; model and endpoint support can still vary. Legacy adapters without a declaration remain usable with unknown capabilities, while Jarvis blocks requests only when an adapter explicitly declares a requested tool or image feature unsupported. Provider responses are checked against the normalized contract before the mission continues. Run `jarvis providers --capabilities` to inspect each configured adapter; this loads adapter code but does not contact model endpoints.

## Current commands

```text
jarvis init [--data-dir PATH]
jarvis doctor
jarvis providers
jarvis providers --capabilities
jarvis roots list | drives | add PATH | remove PATH
jarvis files index [--force]
jarvis files status
jarvis files search QUERY [--limit N]
jarvis files clear-index
jarvis run [--provider NAME] [--model MODEL] [--approve-cloud] [--share-files] [--share-desktop] GOAL
jarvis missions
jarvis missions show MISSION_ID [--events N]
jarvis missions watch MISSION_ID [--once] [--from-event-id N] [--interval-seconds N] [--timeout-seconds N]
jarvis missions evidence MISSION_ID EVENT_ID [--max-chars N]
jarvis missions delete MISSION_ID
jarvis scheduler list
jarvis scheduler run-due [--approve-cloud]
jarvis scheduler watch [--interval-seconds 30]
jarvis scheduler autostart status | install | remove
jarvis scheduler cancel SCHEDULE_ID
jarvis triggers folder add PATH --objective TEXT [--provider NAME] [--interval-seconds N]
jarvis triggers folder list
jarvis triggers folder pause | resume | remove WATCH_ID
jarvis triggers folder run-due [--limit N]
jarvis resume MISSION_ID [INSTRUCTION] [--approve-cloud]
```

A folder trigger requires an existing Jarvis root grant. It saves a baseline and starts when a direct regular file is added, changed, or removed; it does not immediately send existing folder contents to a model. `scheduler watch` processes folder triggers automatically, or use `jarvis triggers folder run-due` for one local dispatch. Every triggered mission gets only the configured local model plus read-only file listing and reading scoped to that folder; no network, cross-mission memory, desktop, command, or write tools are installed. Each automatic review is capped at 6 model rounds, 8 provider requests, 512 output tokens per request, and 120 seconds per request. Remove a trigger to stop future scans; a review already running can finish.

`jarvis missions show` prints the mission goal, provider, status, privacy grants, dependency-aware plan and step statuses, and a bounded recent event trace without printing the saved conversation. Use `jarvis missions evidence MISSION_ID EVENT_ID` to print one validated, bounded result receipt when reviewing why a step succeeded; tool output is untrusted data. Multi-action missions can persist a bounded directed acyclic plan in protected mission events; independent steps can proceed independently, and a step cannot become active until all prerequisites succeed. A step can become succeeded only with one or more event IDs for saved, successful task-tool results; each receipt links to the protected transcript result and its digest, and changed, cross-mission, or non-task evidence is rejected. Reads revalidate saved successes and return a step to pending if its receipt no longer matches. Older success states without receipts also return to pending for re-verification. Plans survive pause/resume and process restarts. Changed steps and their downstream dependents reset to pending when a plan is revised.

`jarvis missions watch` is the live local status surface for a long-running mission. It emits newline-delimited JSON snapshots and durable progress events, including the current plan, status, active capability, waiting/paused reason, worker names, and evidence IDs. It never emits the saved conversation or raw tool arguments. Use `--once` from a script, `--from-event-id` to reconnect after a dropped terminal, and `--timeout-seconds` for a bounded observer. A completed, failed, or paused mission ends the default watch automatically; Ctrl+C only stops observation and does not cancel the mission.

An explicitly requested delayed continuation uses `mission.schedule_resume` to store a timezone-aware job in the SQLite queue; its instruction is protected with mission state on Windows. It can repeat at a fixed interval for up to 365 additional runs. The next run is scheduled only after the current run completes successfully, so missed intervals do not cause catch-up bursts; a paused or failed run stops the series. Run `jarvis scheduler run-due` manually or from Windows Task Scheduler, or keep `jarvis scheduler watch` running to poll every 30 seconds. The watch loop dispatches local-provider continuations and opted-in folder triggers; online continuations remain queued for `run-due --approve-cloud` and fresh interactive confirmation per run. Automatic work gets no web or memory access. Ctrl+C requests shutdown after the active local mission returns; synchronous provider requests cannot be forcibly cancelled. On Windows, `jarvis scheduler autostart install` optionally registers this watcher for the current user's next logon; `status` inspects the task and `remove` deletes it. The task uses normal interactive permissions, does not start immediately when installed, and removing it does not stop a watcher already running in this session. It refuses to replace or remove a task it cannot identify as Jarvis-owned. This is not a calendar rule engine. Claims use leases, and delivery is recorded atomically with the resumed transcript so a crash after delivery will not inject the same instruction twice. Computer-changing actions still require their normal approval.

Parallel workers remain read-only. Their results now include structured source paths and any SHA-256 values returned by successful `files.read` calls; the mission trace stores the same provenance so the lead agent and user can check where a finding came from.

Each swarm task may select a configured provider profile. Local missions cannot route workers to online providers. Online workers require the mission's cloud approval and must use the same endpoint as the lead; local profiles remain available for private subtasks. Provider and locality are recorded in the mission trace, and all worker calls share the same mission usage budget.

Worker conversations and pending read-only tool calls are checkpointed in the mission database. Checkpoint payloads are compressed and protected with the same local data protection used for mission transcripts. If the parent mission retries the same delegated task with the same provider and folder scope, an unfinished worker continues from its last saved tool result, and completed worker results are reused without another model request. File reads are safe to repeat if the process exits between a read and saving its result. A provider call whose response was not checkpointed may be sent again; this is recovery on retry, not a persistent background worker service. Tasks may enable a workspace with up to 16 UTF-8 text artifacts and a 1 MB total limit. Workers can list, read, create, and hash-guarded replace only their own drafts. The lead uses `agents.read_artifact` with the returned worker ID to inspect drafts in bounded chunks. To publish one, it passes reviewed text to `files.create_text`, which creates a new file only after approval.

Ctrl+C signals active swarm workers to stop at safe boundaries. Queued worker tasks are cancelled, an in-flight read-only operation is allowed to finish and checkpoint, and any pending read call remains queued for resume. Synchronous provider requests cannot be forcibly killed; Jarvis waits for the configured request timeout before shutting down those worker threads.

Use `jarvis --config PATH\config.json ...` when running a non-default data folder.

## First-slice boundaries

After a desktop click, key press, or other action whose success depends on app state, use `desktop.wait_for_control` with an exact visible UI Automation name and the expected condition (`visible` or `absent`). It polls for at most 15 seconds, observes only the selected window, and returns a separate `verified` result. Timeout, cancellation, ambiguity, and incomplete UI Automation scans never count as success; the tool does not repeat the preceding action.

This is the execution kernel, not the finished Jarvis promise. Desktop control currently uses Windows UI Automation, with approval-gated window-bounded scrolling and dragging. `desktop.observe_window` returns bounded UI Automation controls and can add a bounded JPEG screenshot when explicitly requested; either observation layer can report failure without discarding the other. Screenshot data is included in a provider request only for vision-capable providers and only when the mission's desktop-sharing policy permits it. Browser windows can also be inspected through UI Automation and one exact visible link can be followed after approval. In browsers and ordinary Windows apps, Jarvis can fill and verify one exact accessible text field, set one checkbox, or select one exact dropdown option after approval. Password fields are blocked and form submission is a separate action. URL credentials, query values, and fragments are redacted. Screenshots and browser state follow the same local/online desktop-sharing gate. Screenshot capture has not yet been verified against an interactive Windows desktop. DOM automation is not wired yet. The file index is incremental by size/timestamp and keyword based, not semantic. File management lists one folder, copies or moves individual regular files, and can replace bounded UTF-8 text files with a hash guard, approval, a protected undo backup, and Windows ACL preservation; recursive directory operations and general-purpose deletion are not implemented. The bounded worker swarm can run up to four workers with two in parallel; each gets reasoning only by default, or explicitly selected read-only file tools scoped to granted folders. File workers follow the mission's separate online file-sharing gate and cannot modify user files, control the desktop/browser, or run commands. Each worker is limited to four model rounds and eight tool calls, and all lead/worker calls share the mission's persistent request and estimated-token allowances. Workers can select among configured provider profiles, with the privacy and endpoint restrictions described above. Their progress is checkpointed locally and can resume when the same delegation is retried; they have durable, per-worker text-artifact workspaces stored inside protected mission state; workers cannot run code or modify user files. The lead can review artifacts in chunks and export one to a new granted path with approval. OS-level worktrees and virtual desktops remain planned. A provider response that was not saved before interruption may be requested again. The token allowance is not a dollar guarantee; OpenCode's stateless generation endpoint lacks a documented request-level output cap and usage report. Local `SKILL.md` loading is supported; skill authoring/learning is not. Bounded fixed-interval repeats and the local-only `scheduler watch` foreground loop are supported. Opt-in direct-folder triggers detect metadata changes for up to 5,000 regular files in one granted folder, coalesce pending changes, and start a local-only read-only review with file listing and reading scoped to that folder; manage them with `jarvis triggers folder add|list|pause|resume|remove|run-due`. Scans skip links and reparse points, stop after 10,000 direct entries, and run only while the watcher is active. Nested-folder changes are not watched, and same-size writes with a restored modification time can be missed. Due-time calendar rules, approved webhooks, service management on other operating systems, MCP connectors, and the dashboard remain planned. `scheduler watch` dispatches local-profile continuations and folder triggers; it grants no web or memory access to automatic work, and online continuations remain pending for fresh interactive approval. Scheduled work can also be dispatched once by command or OS scheduler. Add broader triggers and service integration through isolated adapters around the mission and tool contracts rather than making them hard dependencies of the small runtime.

Indexed local file search accepts filename/content keywords, extensions, and modification-time windows. Time bounds use ISO 8601 timestamps with explicit timezones; directory/root grants and exclusions are applied to every result.

`browser.observe` returns a selected browser window's accessible controls and redacted URL in one bounded snapshot. Set `include_page_text: true` to add up to 8,000 characters from visible UI Automation text, heading, link, and list nodes. The excerpt includes the redacted source URL, observation time, SHA-256 digest, and an untrusted-content label; form values are excluded. `research.capture_browser` stores this same bounded text as an encrypted, mission-scoped source; online runs need the separate desktop-sharing grant to capture or later read it. The browser must expose those nodes through Windows UI Automation, so an empty or truncated excerpt is an explicit limitation, not proof that the whole page was read. Like `desktop.observe_window`, `browser.observe` can attach a screenshot only when explicitly requested, and it reports UI Automation, page-text, and screenshot layers independently. `browser.navigate` loads an HTTP(S) URL in the selected visible browser through its address bar; credentials are rejected, the action is approval-gated, and its result must be followed by an observation to verify page load. `browser.open_in_new_tab` uses the same visible window and preserves its current page. `browser.select_tab` selects one exact visible tab by name using UI Automation, asks for approval, and reports whether selection was verified.

The intended order is: reliability and tests for the kernel; computer observation and browser control; core file operations and useful skills; resumable long-running missions; then OS-isolated worker worktrees and optional remote surfaces. Keep ordinary UI control visible: no stealth, human impersonation, or CAPTCHA bypass.

## Provider/API references

- [OpenAI Responses API](https://developers.openai.com/api/reference/resources/responses/methods/create)
- [Anthropic Messages API](https://platform.claude.com/docs/en/api/messages)
- [Gemini `generateContent` API](https://ai.google.dev/api/generate-content)
- [OpenCode API](https://opencode.ai/docs/api)
- [Kimi API overview](https://www.aelkimi.com/overview-2.html)
- [DeepSeek API quick start](https://api-docs.deepseek.com/quick_start/agent_integrations/)
- [OpenRouter API](https://openrouter.ai/developers)
