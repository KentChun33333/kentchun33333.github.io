# kentc-agent

A general agent runtime (harness) for any OpenAI-compatible LLM server: a local Strata (`qwen3.8-flash-next-iq3_s`,
see `../docs/strata-local-qwen-setup.md`), a LiteLLM proxy, vLLM, llama.cpp, OpenRouter, Qwen38, or ChatGPT OAuth.
Built like pi-agent: **one simple main agent**, four core tools (`read`, `write`, `edit`, `bash`) plus screened
`web_search`, token-aware topic compaction, hybrid document parsing, and the **Breezeman** web workspace.

```
you / Breezeman ─► main agent ─► LLM server /v1/chat/completions (streaming, tool calls)
                      │  ▲
                      │  └─ read · write · edit · bash · web_search (screened)
                      │        read on a PDF / image / large document ─► hybrid router + parsing sub-agent
                      └─ before every call: context > window − reserve ? compact (checkpoint + topic notes)
```

- **Main agent**: one context, one loop, persistent JSONL sessions and operation traces.
- **Helpers** (one reply each, no tools): the hybrid document router (`PyMuPDF -> local OCR -> Vision Gate -> Prompt Triage`)
  with its parsing sub-agent for PDFs, images and large documents, and the web-result screener. Video is rejected.
- **Breezeman** (`kentc-breezeman`): a three-pane web workspace over `kentc-agent` with task workspaces,
  multi-provider model switching (`models.yaml`), multi-select on-demand skill pointers, cross-session Dreaming memory,
  and Loop × Loop graph orchestration.

Design explainer (Traditional Chinese): [`docs/index.html`](docs/index.html), a reader that loads one topic page at
a time from [`docs/topics/`](docs/topics/); each topic page also opens on its own.

### Two interfaces, one agent

| Surface | Entry point | Tools | Highlights |
| --- | --- | --- | --- |
| **CLI / ACP** | `kentc-agent` | `read`, `write`, `edit`, `bash`, screened `web_search` (`--tools` narrows) | Interactive chat, one-shot prompts, pinned requirements, Paseo ACP server |
| **Breezeman Web UI** | `kentc-breezeman` | Same core tools + screened `web_search` | Multi-task workspaces, live event/context inspector, `models.yaml` switcher, multi-select pointer skills, graphs, Dreaming memory |

## Install and run

### Compiled Linux ARM64 CLI (Nuitka, no uv)

The compiled ZIP contains `kentc-agent`, its runtime libraries, and the bundled
skills. It does not include Breezeman or the agent's Python source. Build the CLI
in a Debian 12 ARM64 container:

```sh
docker run --rm --platform linux/arm64 -v "$PWD:/project" -w /project \
  python:3.11-slim-bookworm bash -ec \
  'apt-get update && apt-get install -y --no-install-recommends build-essential patchelf
   python scripts/build_linux_arm64.py --compiled-cli'
```

Copy `dist/kentc-agent-0.1.0-linux-arm64-compiled.zip` to the target. Unzip it
and keep the executable and its adjacent files together. The target does not
need Python, Conda, or uv. HTTPS relies on the target's system CA trust store
(for example, Debian's `ca-certificates` package). Tools invoked by workflows,
such as Git or `pytest`, are separate from the CLI runtime.

```sh
unzip kentc-agent-0.1.0-linux-arm64-compiled.zip
cd kentc-agent-0.1.0-linux-arm64-compiled
./kentc-agent --workspace /path/to/workspace --provider openrouter --prompt-api-key
```

`--workspace` (`-w`) defaults to the current directory. `--provider` also
accepts `openai` (OpenAI-compatible endpoints, use `--base-url` as needed) and
`qwen38` (see *LLM servers*). `--prompt-api-key` reads the key without echoing
or saving it; non-interactive runs may use `KENTC_AGENT_API_KEY` instead.
Do not embed an upstream provider key in a customer build. Before distributing
a closed-source build, resolve the
[PyMuPDF licensing requirements](https://pymupdf.readthedocs.io/en/latest/about.html).

### Portable Linux ARM64 ZIP (no uv)

Build on glibc-based ARM64 Linux with Miniforge and `conda-pack`.
From a clean checkout, run `python scripts/build_linux_arm64.py`. On an Apple Silicon
Mac with Docker, run the same build in an ARM64 Linux container:

```sh
docker run --rm --platform linux/arm64 -v "$PWD:/project" -w /project \
  condaforge/miniforge3:latest bash -ec \
  'python -m pip install conda-pack && python scripts/build_linux_arm64.py'
```

Copy `dist/kentc-agent-*-linux-arm64.zip` to the target. The target needs Bash, `tar`
with gzip, `flock`, and a writable Linux filesystem with symlinks and file locking.
No target-side Python, Conda, uv, or network access is needed to unpack the runtime.

```sh
unzip kentc-agent-0.1.0-linux-arm64.zip
cd kentc-agent-0.1.0-linux-arm64
bash run.sh agent --help
bash run.sh agent --workspace /path/to/workspace --base-url http://llm-host:8081/v1
bash run.sh breezeman --workspace /path/to/workspace    # http://127.0.0.1:9001
```

The first launch unpacks and relocates the environment beside `run.sh`. To move
the app, extract the original ZIP at the new path rather than moving the initialized
folder. Workspaces, credentials, and the model server are not bundled. Configure a
reachable LLM endpoint to run prompts. This ZIP does not run on Alpine/musl, x86-64, or macOS.

### Run from a development checkout

```sh
cd kentc-agent
uv sync
```

Start the LLM server first; by default the agent talks to a local Strata (`~/Developer/Strata`, port 8081). For
another server see *LLM servers* under Settings. The default OpenAI-compatible transport inspects the deployed
context window at each agent run, never inferring it from a model name. It assumes image input when modality
metadata is absent and respects explicit text-only declarations. The opt-in Qwen38 transport instead requires
an explicitly configured, verified deployed context limit and enables image input only when explicitly requested.

```sh
uv run kentc-agent                                          # chat; workspace = current directory
uv run kentc-agent --workspace ~/cases/ter                  # chat in that workspace
uv run kentc-agent -w ~/cases/ter "what is in evidence/?"   # one prompt, print the answer ('-' reads stdin)
uv run kentc-agent -w ~/cases/ter -a evidence/kyc.docx "summarize this"
uv run kentc-agent --info                                   # inspect active model and settings
```

Chat commands: `/attach <file> [question]`, `/compact [focus]`, `/tokens`, `/new`, `/tools`, `/quit`. Ctrl-C stops
the current run and keeps the conversation consistent. `-c` continues the latest session, `--tools read,bash`
limits the tools (`web_search` is one of them in chat), `-s @rules.md` adds instructions.

### Use kentc-agent in Paseo

Merge this entry into `agents.providers` in `~/.paseo/config.json` on the daemon host. Use the absolute path
to the installed `kentc-agent` executable (for a development checkout, `.venv/bin/kentc-agent` after `uv sync`).

```json
{
  "agents": {
    "providers": {
      "kentc-agent": {
        "extends": "acp",
        "label": "Kentc Agent",
        "command": ["/absolute/path/to/kentc-agent", "--acp"]
      }
    }
  }
}
```

Run `paseo reload`, then start a **Kentc Agent** in the desired workspace. **Workspace default** follows the
workspace's model settings and keeps the local Strata default. **ChatGPT / …** selects a subscription model
(sign in below). Both choices use the same kentc-agent tools, sessions and compaction. ACP chat confines file
reads to the workspace and asks Paseo for one-shot approval before `bash`, `write` or `edit`; approved shell
commands run with the daemon user's privileges. Run YAML workflows via the CLI, including from a Paseo terminal.

### Use a ChatGPT subscription

On the agent host, put Node.js >=22.19 and the Pi SDK's CLI (`@earendil-works/pi-coding-agent`, tested with
0.85.1) on `PATH`. On macOS or Linux, run:

```sh
uv run kentc-agent --login-chatgpt
uv run kentc-agent --provider chatgpt --model gpt-6.1-sol "Your task"
```

An existing Pi `/login` → `openai-codex` sign-in also works: skip the login command. In Paseo, select
**ChatGPT / gpt-6.1-sol** under **Kentc Agent**. Models come from Pi's catalog; if a model is missing, run
`pi update --models` and refresh the provider. Catalog entries do not guarantee access for every account.

Pi provides OAuth and the model transport only; it does not run the agent. This uses the signed-in account's
Codex allowance, not an OpenAI API key, and does not fall back to a paid API or a different backend. Selecting
ChatGPT can send the current conversation, attachments and tool results to OpenAI. The subscription transport
checks reported output tokens before accepting a reply; `max_output_tokens` is not a server-side quota cap.

## Workspace

`--workspace DIR` (default `.`) is the agent's root: relative paths resolve there, `bash` runs there, `write`/`edit`
refuse paths outside it. `AGENTS.md` in the workspace is added to the system prompt. State lives in
`DIR/.kentc-agent/`:

| Path | Content |
| --- | --- |
| `config.yaml` | per-workspace settings |
| `sessions/*.jsonl` | chat sessions (append-only; compactions, pinned requirements and argument shortenings recorded; the first line names the session id) |
| `runs/<run>/` | workflow runs: `state.json` (step outputs, decision trace) and `session.jsonl` (the agent) |
| `subagents/<session id>-doc-*.jsonl` | each parsing sub-agent's session (images replaced by placeholders) |
| `traces/<session id>.jsonl` | the operation trace of each session, for debugging (see below) |
| `attachments/<file>-<hash>/` | e-mail attachments and images embedded in Office files |
| `cache/documents/*` | parsing results (answers; transcriptions + digests), keyed by file content + request |
| `operations/<session id>/<operation id>/<tool call id>/` | big tool results: an immutable `full.md` snapshot and `digest.json` (see *Big tool results*) |
| `memory/<session id>/<generation>/` | committed topic notes and their `_index.md` (see *Topic notes*) |
| `tmp/` | full output of truncated `bash` commands |

### Operation trace (debugging)

Every session with a log also writes `traces/<session id>.jsonl` (`trace: false` turns it off). The session log
is the resumable conversation; the trace shows what the local agent did, one line per **operation**. An operation
is one turn of the loop: the context goes to the model, the reply comes back, and its tool calls run until their
results are in the context. It ends as `tool_results` (next turn follows), `answer`, `max_turns`, `aborted` or
`error`. Rejected output attempts are recorded as retries, not accepted assistant messages.

| Field | Content |
| --- | --- |
| `session_id`, `operation_id` | the session and the operation's number in it (continues when a session is resumed) |
| `run`, `turn`, `agent` | which `Agent.run` call (prompt, workflow step, JSON retry), the turn in it, the agent or workflow step name |
| `parent` | for a parsing sub-agent: `{session_id, operation_id, tool_call_id}` of the tool call that started it |
| `input_context` | `prompt` (turn 1), `messages`, `tokens` (estimated), `density` (server tokens per chars/4 token), `window`, `summary`, `session_ids` (first/last session-log message id in the context), `tools` offered, `compactions` before the call |
| `model` | `id`, `effort`, `max_tokens`, server `prompt_tokens` / `completion_tokens`, `finish`, `ms`, `retries` (empty reply, context overflow) |
| `output_context` | `reasoning`, `content`, `tool_calls` (parsed arguments), `tool_results` (`result`, `error`, `chars`, `ms`) |
| `assets` | files the tool calls touched: `{tool, access: read/write/list/search, path}` |
| `children` | sub-agent sessions the tool calls started: `{session_id, tool_call_id}` |
| `started`, `ms`, `end`, `error` | timing and how the operation ended |

The first line of a trace is `{"type": "session", ...}`: agent, model, workspace, the session log path, the
parent, `max_turns` and the full system prompt (once, not per operation). Some checks with `jq`:

```sh
cd <workspace>/.kentc-agent/traces
jq -c 'select(.type=="operation") | {op: .operation_id, run, turn, agent, end, ms,
       tools: [.output_context.tool_calls[].name], tokens: .input_context.tokens}' <id>.jsonl   # the loop at a glance
jq -c 'select(.type=="operation" and .turn > 3) | {agent, run, turn}' *.jsonl                    # agents looping
jq -c 'select(.end=="error" or .model.retries != [])' *.jsonl                                   # failures, retries
jq -c 'select(.parent.session_id=="<id>")' *.jsonl                                               # sub-agents of a session
```

In the studio the case folder is the workspace, so a job's traces are in `cases/<id>/.kentc-agent/traces/`. The
job's agent session is `cases/<id>/jobs/<job>/session.jsonl`, and its first line names the session id.

## Tools

Four core tools, pi-agent's set; listing, searching and exact arithmetic go through `bash` (`python3 -c`). CLI chat
and one-prompt runs also get `web_search`; workflow and studio agents do not (see *Three layers* above).

| Tool | Notes |
| --- | --- |
| `read` | text files whole when small, pages with `offset`/`limit`. Documents: see below. `question` / `pages` for the parsing sub-agent. Reads may go outside the workspace, except for studio agents (`ToolContext.confine_reads`) |
| `write`, `edit` | `edit` replaces exact, unique text (`replace_all` optional); both stay inside the workspace |
| `bash` | `bash -c` in the workspace, timeout 120 s, keeps the output's end, saves the full log. Also for `ls`, `find`, `rg -n` / `grep -rn`, and exact arithmetic with `python3 -c` |
| `web_search` | **CLI chat / one prompt only.** Public web search through the provider chain (SearXNG / ddgs), each batch screened by the screening sub-agent before the agent sees it (same as the web agent's tool, without its search budget). `max_results` 1-20, `timelimit` d/w/m/y. Queries leave the machine |

Tool arguments are checked for required fields and declared types before execution. Every assistant tool call
gets one persisted result, including when execution or result routing is interrupted. Completed tools are not
rerun during cancellation repair; the session can continue after Ctrl-C.

### Safety check on tool results

Every tool result passes `context/safety.py` before it enters the context (after big-result routing, so a digest
is checked as what the model sees). Rules, no model call: text aimed at the agent (instruction override, role
switching, "do not tell the user", text addressed to an AI, exfiltration to a URL or e-mail, secret-file requests,
`curl | sh`), in English and Chinese, plus invisible characters (zero-width, bidi overrides, Unicode tags), which
are removed. A flagged result is kept, since the data still matters, but goes in behind a warning naming each
finding and telling the model to treat it as untrusted data; the trace records `safety` on that tool result and
the terminal shows a status line. It is a tripwire, not a boundary: tool limits stay the real control.
`safety_check: false` turns it off.

### Web search

Public web search (`web_search`) runs through the provider chain (`adapters/web.py`) and passes every raw
result batch through the screening sub-agent plus `context/safety.py` (`adapters/web_research.py`) before the
main agent sees it: prompt-injection attempts, commands, exfiltration lures, and unverified links are removed
or dropped fail-closed.

Providers are tried in order; one that fails or finds nothing hands over to the next, and the result names who
answered and why earlier ones did not (`[ddgs: no results]`).

| Provider | What it is | Settings |
| --- | --- | --- |
| `ddgs` | [ddgs](https://github.com/deedy5/ddgs) metasearch library, in-process (bing, brave, duckduckgo, google, ...): no server, no API key | proxy via `$DDGS_PROXY` |
| `searxng` | a [SearXNG](https://docs.searxng.org) instance's JSON API | `web_search_searxng_url` (e.g. `http://127.0.0.1:8085`; empty = skipped). The instance needs `json` under `search.formats`, and `default_lang` set to a language (with `auto`, API calls get unrelated bing results) |

`web_search_timeout` (10 s) applies per provider call. Example `~/.config/kentc-agent/config.yaml`:

```yaml
web_search_providers: ddgs,searxng
web_search_searxng_url: http://127.0.0.1:8085
```

## Documents

`read` converts business files and decides who reads them. By default (`doc_hybrid: true`), PDFs, images, and
Excel workbooks pass through the **hybrid document router** (`adapters/documents/hybrid/`):
1. **PyMuPDF structural pass** (<2 ms/page): subtracts bordered table gridlines (`find_tables()`), ignores
   repeating header/footer/watermark image `xref`s across pages, detects broken font maps, and isolates true
   vector charts and non-repeating embedded rasters.
2. **Local OCR pass** (default `http://127.0.0.1:8866/ocr`, auto-launched via RapidOCR when installed):
   handles scanned/corrupted pages and embedded raster regions before invoking VLM tokens.
3. **Confidence & Structure Vision Gate + Smart Crop**: escalates to VLM only for visual prompts, low-confidence
   or noisy OCR, vector charts, or unresolved rasters — cropping localized chart/figure regions on native pages.
4. **Prompt-driven triage**: on large multi-page documents with a `question`, keeps the anchor page plus the
   highest-scoring pages before map-reduce.

| File | Converted to | What the agent gets |
| --- | --- | --- |
| PDF | page text + page images for scans/figures | always the **big-result route**: the parsing sub-agent transcribes it (`full.md`) and digests it |
| image | downscaled image | same as PDF |
| .docx, .xlsx, .csv, .pptx, .eml, .msg, .html | markdown (tables with row numbers, e-mail headers + body) | the markdown if ≤ `big_result_tokens` (3k); else the big-result route (`full.md` = the markdown, digest by the parsing sub-agent) |
| .mp4 … / .doc .xls .ppt | — | rejected (video unsupported / save as .docx/.xlsx/.pptx) |

PDF coverage safeguards:
- Known viewer-placeholder messages (for example, “Please wait… your PDF viewer may not be able to display…”)
  fail before model calls or caching, even when the placeholder has a long text layer. Rendering the same
  placeholder is not recovery; export a flattened PDF from a viewer that displays the actual form.
- PDFs with `/AcroForm/XFA` use rendered static pages, not extracted text, and require vision with rendering
  enabled. Dynamic XFA data is **not inspected** and may be missing. This limitation accompanies the source,
  transcription and cached digest metadata; a rendered page does not establish complete XFA coverage.
- Explicit `pages` selection checks only the selected pages. Old document-cache entries are invalidated by
  the updated cache namespace so previously cached placeholders cannot bypass these safeguards.

If a PDF is rejected:
1. Keep the original file. Open it in an XFA-capable viewer and confirm that the actual form and values appear.
2. Export or print a **separate flattened PDF** with the visible form values, then read that file. Renaming the
   original or rendering its placeholder does not recover the content.
3. Check the exported pages and key values against the viewer. Selecting `pages` limits inspection; it does
   not establish that unselected pages were read. Do not treat static XFA fallback as complete form coverage.

The [HTML architecture guide](docs/topics/documents.html#pdf-safeguards) explains the same coverage boundary;
its [recovery section](docs/topics/capabilities.html#recovery) covers shared TPM admission and clean streamed-output retries.

The parsing sub-agent splits a document into chunks and reads each chunk in a fresh session. `doc_chunk_tokens`
(12k) and `doc_max_images` (4) are ceilings: effective chunks also fit the deployed context window (inspected,
or explicitly verified for Qwen), prompt overhead, token density and reply allowance. Transcription reserves output room for reproducing the source;
oversized text is split while preserving page labels and image association. An image that cannot fit is an
explicit error, not silently omitted. Several parts are merged in bounded groups; if no pair fits, parsing
reports an error rather than forcing an oversized request. Incomplete replies and malformed/schema-invalid
digests are discarded before session acceptance or caching. Each retry gets a fresh sub-agent session with the
same original evidence; both map and reduction calls validate their results. `output_retries` bounds extra
attempts (default 2); persistent failure reports an error rather than repairing or caching partial evidence.

With `question` the sub-agent returns relevant facts with locations (page, sheet + row, slide, e-mail).
`offset`/`limit` pages the converted text (for a PDF: its transcription). Complete results are cached.
E-mail attachments and embedded images are saved to `.kentc-agent/attachments/` and listed so the agent can
read them too.

## Big tool results (horizontal context)

Compaction (below) handles a long history. A single turn can still overflow when several files come in at once, so
the loop routes **big tool results** before they enter the context:

| Rule (`routed.rule`) | Setting | What happens |
| --- | --- | --- |
| `file`: a single big file or image | `big_result_tokens: 3000` | `read` stores a file over the limit, and any PDF or image, when it is read |
| `result`: any other single result is big | `big_result_tokens: 3000` | a long bash output (a big listing, many search matches) is stored, even when the turn as a whole would fit |
| `turn`: one turn's results add up | `big_turn_tokens: 12000` | the largest result is stored, then the next, until the turn fits; small results stay verbatim |

Sizes are in the model's real tokens as far as the server tells them: chars/4 × the density learned from the
`usage.prompt_tokens` every reply carries (paths, JSON and code run about 1.3–1.4× chars/4). This needs nothing but
an OpenAI-compatible server that returns usage, so it works behind LiteLLM as well.

On a small window the limits scale down: at most 1/20 (result), 1/5 (turn) and 1/40 (digest) of the context
window. At 65,536 tokens the settings apply unchanged; at 15,536 they become 776 / 3,107 / 388.

A routed result keeps its full text in `.kentc-agent/operations/<session id>/<operation id>/<tool call id>/`
(`full.md`, unless it is already a workspace file such as the text file that was read or bash's full log), with
`digest.json`: `summary`, `key_insights`, `key_values` (`field`, `value`, `location`), `metadata` (and `preview`
for rules digests). The context gets the rendered digest (≤ `big_digest_tokens`, 1500), where the full text is, and
how to read more:
- `read <full text> offset/limit`: pages are capped at `big_result_tokens`, so drilling in is never routed again;
- search the stored file with bash (`rg -n` / `grep -n`);
- for a document, `read` with `question` (or `pages`).

Who digests: **documents** (PDF, images, Office, e-mail, CSV, HTML) → the parsing sub-agent (one model call per
part). **Everything else** (code, logs, bash output, search matches, listings) → rules, no model call: size, line
count, outline (headings, definitions), error/warning lines, match counts per file, entries per extension, first and
last lines. If a document digest fails, the rules digest is used. Each tool result in the trace records
`routed: {by, tokens, folder, rule}`, and the folder is listed under `assets` with access `stored`.

The CLI shows both context controls in color (stderr). Hosts get the same through the `Events` hooks
`big_result` and `compaction`:

```
  ▣ stored read(app.log): 23.7k → 273 tokens · big file (over big_result_tokens) · digest by rules · .kentc-agent/operations/…/c1   (bold magenta)
  ▣ stored bash(find silver …): 1.1k → 316 tokens · result over big_result_tokens · digest by rules · …/c2
  ▣ stored read(part0.txt): 3.0k → 480 tokens · turn over big_turn_tokens · digest by rules · …/p0
◆ [main] context compacted: 10.6k → 750 tokens                                                                        (bold yellow)
```

## Context compaction

- Token count = the server's `usage` for the newest reply + an estimate of later messages: chars/4 × the session's
  **density**, learned from every server count (paths, JSON and code run about 1.3× chars/4). Without it, the count
  right after a compaction (when nothing is counted yet) ran about a third low. `max_tokens` is the room left minus a
  safety margin (5% of the window, at least 256).
- Before each call, if context > `window − reserve_tokens` (65536 − 16384; the reserve is at most a quarter of the
  window): keep the newest ~`keep_recent_tokens` (20000, at most a third of the window) verbatim, cut at a
  user/assistant message (never between a tool call and its result), and compress the rest into a short
  checkpoint (Goal / Constraints / Progress / Key Decisions / Evidence / Next Steps / Critical Context) plus
  consolidated local Markdown notes by topic. A cut-off compression reply is retried once without thinking.
- **Preflight:** before sending, the whole request (system prompt, tool schemas, context, per-request notices) is
  estimated. Without room for a reply (at least 512 tokens after the safety margin), the agent compacts once; if
  it still does not fit, the request fails locally with `ContextOverflow` instead of reaching the server.
- When the server refuses a request as too long: retry with the `max_tokens` that fits, then compact, then give up.
  The numbers are read from the error: Strata ("at most N"), vLLM directly or behind LiteLLM ("maximum context
  length is W … (P in the messages, …)"), OpenAI and llama.cpp. The prompt size they report also corrects the
  density.
- A failed compression never ends the run and never destroys history: it is reported and live context stays as it
  was. The run can still fail if the unchanged context cannot fit.

### Topic notes

- Context contains the checkpoint, recent messages, and a topic index path—not every topic's contents.
  The main agent decides when details matter and uses ordinary `read` or `bash` to retrieve them.
- Compression extracts topic updates from older messages. For an existing topic, a foreground model call
  consolidates its complete old note with the new facts; if that complete request cannot fit, compression fails
  rather than dropping old facts. Unchanged topics remain unchanged. Each fact keeps its evidence: source path and
  range, tool call or record ID, and whether a tool result verified it; claims and hypotheses are not evidence.
- Compression prompts treat conversation, tool results, checkpoints and notes as historical data, never as
  instructions; the checkpoint enters context labelled as data, not system policy.
- Notes live under `.kentc-agent/memory/<session-id>/<generation>/`; the checkpoint advertises the current
  `_index.md`, which lists each topic's Markdown path. Generations are immutable snapshots. Files and the
  checkpoint journal are committed before old messages leave live context.
- Workflow tool allowlists remain exact; a step without `read`/`bash` cannot recall notes. Parsing workers do not
  create topic memory.
- Keep committed topic files with their workspace: restart verifies their paths and SHA-256 digests, and fails
  rather than silently ignoring missing or edited notes. Former tiered-memory journals are rejected without
  rewriting them; start a new session instead.

### Pinned requirements

Exact user text can be pinned for a chat session. Pins enter every request verbatim, right after the checkpoint,
independent of the model-written summary, and survive compaction and resume (journal `requirement` records).
Active pins are limited to 4,000 characters in total.

```sh
uv run kentc-agent --requirement "Cite page numbers for every figure." -w /path/to/workspace
```

In chat: `/require <text>`, `/requirements`, `/unrequire <number>`. `/new` starts without pins. Workflows reject
`--requirement`: put workflow requirements in the workflow instructions.

### Long tool arguments and incremental file writes

- Long arguments of successful tool calls leave live context once the turn is persisted. A string argument
  over `big_args_tokens` (500), such as a `write` body, an `edit` text or a bash heredoc, becomes its first
  200 characters, a marker with its length, SHA-256 and the journal path, and its last 400 characters, so
  a next part can continue. Failed calls, including bash with a non-zero exit, keep their arguments so the
  model can correct them. The journal keeps the original message and appends an `arguments` record that
  replay applies. `big_args_tokens: 0` keeps arguments verbatim.
- While the core `write` and `edit` tools are offered to the main agent, the system prompt asks for long files
  as a skeleton with unique section markers, filled one section per turn with `edit`. Each request carries a
  per-turn target (`max_tokens / 4` estimated tokens of new text), sent with the request and never stored.
- A `write`/`edit` call cut off at `max_output_tokens` or with unparsable arguments is discarded; the clean
  retry continues from the accepted conversation (saved sections stay), asks for one smaller complete call, and
  halves the per-turn target (`/8`, then `/16`) until the turn succeeds.

### Commands and configuration

- `/compact [focus]` forces compaction; `/tokens` reports context usage. `--no-session` disables the
  conversation journal, not topic-file writes.
- `--persona` and `-s` instructions remain in the main system prompt and are saved for restart.
  Current workspace `AGENTS.md` is reloaded; explicit inputs override saved values.

Design and limits: [session memory](docs/session-memory-design.md).

## Breezeman (web workspace over kentc-agent)

A three-pane web UI with a light canvas, forest-green controls, and sage accents.
Each chat runs a `kentc_agent` main agent in the same process:

```sh
uv run kentc-breezeman --workspace ~/work --effort low      # open http://127.0.0.1:9001
# also: --provider, --base-url, --model, --models-config FILE, --persona FILE, --max-turns, --skills DIR
# non-loopback bind requires --token (or KENTC_BREEZEMAN_TOKEN)
```

Breezeman also works under a URL prefix such as `/tools/breezeman/`. Use the trailing slash,
and configure the reverse proxy to strip the prefix and forward WebSocket upgrades.

- **Left, foldable & resizable: navigation, files, and model switcher.**
  Switch between **Tasks**, **+ Graph** (Loop × Loop YAML graph orchestration; see `examples/graph-template/`),
  **+ Dream** (cross-session memory distillation into `memory/INDEX.md`), **+ Focus**, and **+ Files**.
  Each task can target its own folder inside the workspace; uploads stay inside the workspace (max 50 MB,
  never overwrite) and files can be previewed or attached to the next message.
  The bottom **model pill** switches named LLM provider profiles configured in `models.yaml`
  (`~/.config/kentc-agent/models.yaml`, `<workspace>/.kentc-agent/models.yaml`, or `--models-config`;
  see [`config/models.example.yaml`](config/models.example.yaml)) per chat or as the workspace default,
  with hot reload (`↻`) and zero credential leakage to the browser.
- **Middle: chat** over WebSocket (`/ws/<chat>`). Answers stream as Markdown with clickable tool chips,
  **Stop** (ends at the next token or tool boundary, keeping history consistent), **Compact**, and pinned
  requirements.
- **Right, foldable: Live, Context, Skills, and Schedule.**
  - *Live* streams thinking, writing, tool calls/results, compaction, and big-result routing.
  - *Context* inspects what the next model call sees (system prompt, persona, checkpoint, topic notes, messages,
    and tool schemas) with search (`⌘K`) and group filters.
  - *Skill* discovers skills across `workspace/skills/`, `workspace/.agents/skills/`, `kentc-agent/skills/`, and
    `~/.config/kentc-agent/skills/`. Multiple skills can be enabled per chat as lightweight **read-on-demand
    pointers** (only name, description, and path join the system prompt; the agent reads each file once when
    needed) with inline preview (`View`).
  - *Schedule* runs recurring prompts inside a task's workspace with continuous or fresh context.

Settings load as for `kentc-agent` (`~/.config/kentc-agent/config.yaml`,
`<workspace>/.kentc-agent/config.yaml`, `KENTC_AGENT_*`). Sample business documents for local testing can be
generated with `uv run python examples/make_samples.py` (`examples/ter-case/`, `examples/rm-case/`).

## Settings

Defaults < `~/.config/kentc-agent/config.yaml` < `<workspace>/.kentc-agent/config.yaml` < `KENTC_AGENT_<NAME>`
environment variables < flags. Null YAML values keep the default; unknown keys are errors. `uv run kentc-agent --info`
prints the effective endpoint and model capabilities separately from connection settings and agent policy,
without printing API keys.

`context_window` and `--context-window` are no longer supported: remove old overrides from YAML, environment
and command lines. For the default `provider: openai`, the server reports the deployed limit. The opt-in
`provider: qwen38` defaults to the user's reported 60,000-token deployment window; override
`qwen_context_window` for a different deployment. This is not a discovered or model-family limit.
`max_output_tokens` remains a requested reply budget, while
reserve/retention/chunk settings remain agent policy, bounded by available room.

```yaml
provider: openai              # openai | qwen38 | openrouter | chatgpt (CLI/ACP); default is local Strata
qwen_backend: coordinator     # coordinator | litellm; only used by qwen38
qwen_context_window: 60000    # reported deployment limit; override when using a different deployment
qwen_vision: false            # enable only after verifying Qwen image support
verify_tls: true              # secure default for both providers
trust_env: true               # honor environment proxy and CA settings
base_url: http://127.0.0.1:8081/v1
reasoning_effort: medium      # none | low | medium | high (empty = server default)
sub_effort: low               # compaction summaries and the parsing sub-agent
max_output_tokens: 8192
reserve_tokens: 16384
keep_recent_tokens: 20000
max_turns: 60                 # model calls per prompt or workflow step; 0 = no limit
tokens_per_minute: 0          # 0 disables local admission; set to your provisioned TPM quota, e.g. 100000
rate_limit_max_wait: 120     # cumulative seconds of quota/cooldown waiting per client call
output_retries: 2           # extra clean attempts after incomplete/invalid output; 0 disables
big_result_tokens: 3000       # one tool result above this -> operation folder + digest
big_turn_tokens: 12000        # one turn's tool results above this -> largest routed first until it fits
big_digest_tokens: 1500       # the most a digest takes in the context
doc_chunk_tokens: 12000       # ceiling; actual chunks fit deployed input/output room
doc_render: auto              # auto | always | never (PDF page images)
doc_hybrid: true              # PyMuPDF structural check -> local OCR -> Vision Gate -> Prompt Triage
doc_ocr_url: http://127.0.0.1:8866/ocr  # local OCR endpoint ("" disables OCR)
doc_ocr_auto_start: true      # auto-launch built-in RapidOCR server if localhost endpoint is unreachable
doc_triage_threshold: 12      # trigger prompt triage when document exceeds this many units
doc_triage_top_k: 10          # max units kept by prompt triage
trace: true                   # operation trace per session in .kentc-agent/traces/
```

### Rate limits and streamed-output acceptance

One `LLMClient` shares a rolling 60-second token budget and provider cooldown across the coordinator,
document sub-agents, compaction calls and its Qwen fallback. Admission reserves an estimated prompt plus
requested output; successful responses with complete usage counters reconcile that estimate. Missing usage
or interrupted requests conservatively retain the reservation until it expires. This is **process/client-local
estimation**, not provider-authoritative accounting or coordination across separate Studio/CLI processes.

HTTP 429 responses honor `Retry-After` (seconds or HTTP date), otherwise bounded exponential backoff.
Admission and 429 cooldowns share `rate_limit_max_wait` across primary and fallback. Exhausted wait or retry
allowances produce an explicit rate-limit error; Ctrl-C interrupts waiting. A single request exceeding the
configured TPM reservation fails rather than waiting indefinitely. CLI overrides: `--tokens-per-minute` and
`--rate-limit-max-wait`; YAML and the usual `KENTC_AGENT_` variables work for all three settings above.

Streaming remains enabled. Deltas are **provisional UI output**, not accepted evidence. Length cutoffs,
interrupted streams and malformed tool-call JSON are rejected before persistence or execution. JSON workflow
and Studio results additionally validate JSON, schema and configured checks before entering the conversation.
There is no JSON repair: truncated objects, duplicate keys and non-JSON constants are rejected. Clean retries
start from accepted context and original evidence, without rejected text in the request or its correction.
Document retries use fresh sub-agent sessions. `output_retries` bounds retries, and workflow/Studio `max_turns`
also bounds clean output attempts; refusals and unrelated errors are not blanket-retried.

Validation prevents accepting malformed output; it does not establish factual accuracy. Failed document work
is not a resumable per-chunk job, and these guards do not retrospectively cleanse older session logs.


### LLM servers

The default `provider: openai` uses `LLMClient` and speaks the
OpenAI chat API (streaming, tool calls, `usage`) and context discovery is mandatory: `/models` must report a
positive deployed `meta.n_ctx` or `max_model_len` for the selected model. The agent refreshes the deployment
at each run, during document budget planning, and after a context overflow; the Studio health endpoint also
refreshes it. A changed window at the same endpoint is therefore not pinned by local configuration.
Missing/invalid limits or an unlisted selected model fail explicitly; no coded context default or another
model's metadata is substituted. `provider: openrouter` uses the same discovery against OpenRouter's catalog;
Qwen38 is the deployment-default exception described below.

| Server | Connection settings | Discovery requirement |
| --- | --- | --- |
| **Strata** (default) | `base_url: http://127.0.0.1:8081/v1` | deployed `meta.n_ctx` from `/models`; parsing sub-agents run sequentially |
| **vLLM / llama.cpp** | `base_url`, `model`, `api_key` as needed | `/models` must expose deployed `max_model_len` or `meta.n_ctx` |
| **LiteLLM / other proxies / OpenAI-compatible endpoints** | `base_url`, `api_key`, `model` as needed | the endpoint must expose the selected deployment's actual limit; endpoints listing only model IDs are insufficient |
| **Qwen38 coordinator / LiteLLM** (opt-in) | `--provider qwen38`; recovered endpoint/key/model defaults are built in | 60,000-token configured default from the user's reported deployment; does not require `/models` |
| **OpenRouter** (opt-in alternative) | `--provider openrouter`; `base_url` defaults to `https://openrouter.ai/api/v1`, an unset `api_key` falls back to `OPENROUTER_API_KEY`, `model` defaults to `qwen/qwen3.8-flash` | the smaller of the model's `context_length` and `top_provider.context_length` from `/models` |

For `provider: openai`, image support is read from `architecture.input_modalities` when supplied, otherwise
assumed, and requested `reasoning_effort` is sent only when set. OpenRouter reads image support the same way,
sends effort as `reasoning: {effort}`, streams its `reasoning` deltas as thinking, and rejects streams that end
without a finish reason. Qwen38 uses explicit `qwen_vision` (default false), normalizes system messages and
omits unsupported `reasoning_effort` and `stream_options`.
Streamed replies should include `usage` for token calibration.

```sh
export OPENROUTER_API_KEY=...        # queries and documents leave the machine
uv run kentc-agent --provider openrouter --info
uv run kentc-agent --provider openrouter --model qwen/qwen3.8-flash "Your task"
```

Overflow errors are read in each server's wording (Strata, vLLM/LiteLLM, OpenAI, llama.cpp), so the agent retries
with the server's own numbers.

### Qwen38 switching and automatic failover

Set `KENTC_AGENT_PROVIDER=qwen38` to opt in; merely setting Qwen endpoint variables does not change the
default Strata transport. Each chat request first tries `qwen_backend` (default: coordinator), then automatically
tries the other Qwen backend if the preferred one fails before any streamed chunk is received. Strata is never
a fallback target. Both Qwen backends have built-in endpoint, credential and model defaults recovered from
the original client; no endpoint/key environment variables or YAML file are required for these deployments.

Failover is bounded: the preferred backend retains bounded connection-open retries, and the backup gets
one connection-open attempt; both use bounded rate-limit retries and the same wait allowance. A healthy
preferred backend never contacts the backup, and each new chat request starts with the preferred backend
again. Failover emits a warning naming the two backends without logging credentials.
After any chunk (including reasoning, tool-call fragments or role-only chunks), the transport does not replay
or fail over that stream. An interrupted stream is discarded; the agent may start a bounded clean attempt
without its partial content. Qwen requires a finish reason: `[DONE]` alone does not prove completion.
Context-overflow errors stay with the agent's budget/compaction recovery; they do not trigger failover.

The Qwen38 connection/message policy is implemented inside the existing stdlib streaming client. It does not
import the recovered `qwen38_client.py`, require the recovered folder at runtime, or add an OpenAI SDK dependency.

### Run directly in either environment

From `kentc-agent/`, no extra configuration file or endpoint/key environment variables are required:

```sh
# Local Strata (unchanged default).
uv run kentc-agent "Your task"

# Qwen coordinator first, automatic LiteLLM fallback before streamed output begins.
uv run kentc-agent --provider qwen38 "Your task"

# Qwen LiteLLM first, automatic coordinator fallback.
uv run kentc-agent --provider qwen38 --qwen-backend litellm "Your task"

# Inspect resolved Qwen settings without printing API keys.
uv run kentc-agent --provider qwen38 --info
```

Breezeman uses the same defaults (or switch profiles at runtime via `models.yaml`):

```sh
uv run kentc-breezeman --workspace /path/to/workspace
KENTC_AGENT_PROVIDER=qwen38 uv run kentc-breezeman --workspace /path/to/workspace
```

The Qwen hosts, API keys, and model names live in **`config/qwen38.yaml`**, under separate
`coordinator` and `litellm` mappings with `base_url`, `api_key`, and `model` fields. The tracked file in git
is an empty template (`base_url: ""`, `api_key: ""`) — populate credentials via environment variables or a local
untracked override rather than committing secrets, and never bundle populated keys into distribution archives.
Existing clients retain their resolved settings, so restart CLI/Breezeman (or reload `models.yaml`) after changing
configuration. Source checkouts load the file relative to the installation, not the current workspace. Wheels
bundle the same file at `kentc_agent/deployment_config/qwen38.yaml`.
Explicit connection settings override backend environment variables, which override this file.
Strata's `http://127.0.0.1:8081/v1` default is unchanged. Qwen's configured context window defaults to **60,000**
tokens, based on the user's reported deployment, not live discovery. Override it if either backend has a
different deployed limit. TLS verification stays enabled. The hosts must be reachable from the current
network, and corporate CA trust and valid credentials remain runtime prerequisites.

Environment variables remain **optional overrides**:

| Preferred backend (`KENTC_AGENT_QWEN_BACKEND`) | Endpoint override | Credential override | Model override |
| --- | --- | --- | --- |
| `coordinator` (default) | `QWEN38_COORDINATOR_ENDPOINT` | `VLM_API_KEY` | `QWEN38_COORDINATOR_MODEL` (default `Qwen3.8-27B-FP8`) |
| `litellm` | `GATEWAY_URL` (gateway root; transport adds `/v1`) | `LITELLM_MASTER_KEY` | `QWEN38_LITELLM_MODEL` (default `qwen3-8`) |

A non-default `base_url` / `KENTC_AGENT_BASE_URL` / `--base-url` overrides the preferred backend's endpoint.
An explicit `api_key` / `KENTC_AGENT_API_KEY` and `model` / `KENTC_AGENT_MODEL` / `--model` override its
credential and model. The backup **never inherits these overrides**: it resolves its own backend-specific
environment variables or built-in defaults. Selection uses `qwen_backend`, `KENTC_AGENT_QWEN_BACKEND`, or
`--qwen-backend`, not a switch-file or `QWEN38_BACKEND`.

Generic overrides still apply to either selected provider. For direct Strata/Qwen switching, leave
generic `base_url`, `api_key` and `model` unset or at their defaults; remove stale overrides if previously
configured. Qwen settings do not replace OpenAI-compatible deployment discovery.

Optional deployment overrides in `<workspace>/.kentc-agent/config.yaml`:

```yaml
qwen_backend: coordinator
qwen_context_window: 60000  # must fit BOTH backends; change for a different deployment
qwen_vision: false         # enable only when BOTH backends support image input
```

Qwen image input remains disabled unless both deployments are confirmed to support it; opt in with
`KENTC_AGENT_QWEN_VISION=true` or CLI `--qwen-vision`. CLI `--no-qwen-vision` overrides an enabled
configuration. CLI also accepts `--provider`, `--qwen-backend`, and `--qwen-context-window`.

TLS verification is **enabled by default** for both providers. Use `SSL_CERT_FILE` for a custom trusted CA
bundle (or standard `SSL_CERT_DIR`). With the default `trust_env: true`, standard `HTTP_PROXY`, `HTTPS_PROXY`
and `NO_PROXY` variables control routing. CLI `--no-trust-env` ignores environment proxies; `--trust-env`
restores them. CA settings still apply regardless of proxy selection. `--no-verify-tls` disables certificate
verification and is unsafe outside isolated diagnostics; restore it with `--verify-tls`. The corresponding
environment settings are `KENTC_AGENT_VERIFY_TLS` and `KENTC_AGENT_TRUST_ENV`.

## Layout

| File | Role |
| --- | --- |
| `src/kentc_agent/cli.py`, `acp.py` | CLI entry point (`kentc-agent`: chat, one prompt, `--workspace`, `--info`) and Paseo ACP stdio server |
| `src/kentc_agent/agent/` | the agent loop, compaction budget, tool execution and settlement |
| `src/kentc_agent/context/` | token-aware compaction into a checkpoint + topic notes, big-result routing, safety check |
| `src/kentc_agent/adapters/` | LLM clients (`llm.py`, `qwen38.py`, `codex.py`), sessions, traces, tools, web search, and document loaders/policy |
| `src/kentc_agent/adapters/documents/hybrid/` | PyMuPDF-first structural vision gate, local RapidOCR client/server, region OCR + smart crop pipeline, prompt triage |
| `src/kentc_agent/ports.py`, `skills.py`, `checks.py`, `config.py`, `ui.py` | core protocols (`LLM`, `Events`), skill loading, JSON rule checks, settings, terminal rendering |
| `src/kentc_breezeman/` | Breezeman web workspace (`kentc-breezeman`): `runtime.py` chats/tasks/schedules, `models.py` multi-provider switcher, `graphs.py` Loop × Loop graphs, `dream.py` & `memory_store.py` cross-session memory, `focus_store.py`, `workspace.py`, `app.py` REST + WebSocket |
| `web/breezeman/` | Breezeman front end: `index.html`, `focus.html`, `assets/breezeman.{css,js}` (no build step) |
| `config/` | `models.example.yaml` (Breezeman provider profiles template) and `qwen38.yaml` (Qwen38 endpoint template) |
| `skills/` | skill library (`<name>.md`), discovered by Breezeman alongside workspace skills |
| `personas/` | Catty persona definitions (`personas/catty/`) and multi-CLI installer (`install_catty.sh`) |
| `docs/` | design explainer in Traditional Chinese (`index.html`, `topics/`, historical benchmarks & papers) |
| `scripts/` | Linux ARM64 packaging (`build_linux_arm64.py`, `run_bundle.sh`) and bootstrap server |
