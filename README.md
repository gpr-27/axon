<div align="center">

<img src="https://raw.githubusercontent.com/gpr-27/axon/main/docs/assets/axon-logo.svg" alt="Axon logo" width="112" height="112">

# Axon

**The AI coding agent that shows its work, right in your terminal.**
See every step: every LLM call, tool, token, cache hit and cent.

[![Python](https://img.shields.io/badge/python-3.10%2B-3776ab.svg)](https://www.python.org/)
[![Platforms](https://img.shields.io/badge/platforms-Windows%20%C2%B7%20macOS%20%C2%B7%20Linux-5ed2c8.svg)](https://github.com/gpr-27/axon/blob/main/docs/windows.md)
[![Version](https://img.shields.io/badge/version-0.35.2-b4a0ff.svg)](https://github.com/gpr-27/axon/blob/main/src/axon/CHANGELOG.md)
[![Docs](https://img.shields.io/badge/docs-reference-86de8c.svg)](https://github.com/gpr-27/axon/blob/main/docs/)
[![CI](https://github.com/gpr-27/axon/actions/workflows/ci.yml/badge.svg)](https://github.com/gpr-27/axon/actions/workflows/ci.yml)

<!-- BEGIN GENERATED: counts -->
155 slash commands · 33 built-in tools · 17 provider presets
<!-- END GENERATED: counts -->

</div>

---

Axon is an agentic coding assistant that reads, searches, edits and runs code in your repository,
much like Claude Code. The difference is that **nothing is hidden**. Each turn is drawn as a
numbered timeline: the model that was called and why, the tokens it consumed, how much of the prompt
came from cache, which tools ran with which arguments, what each one fed back to the model, who
approved it and which hooks fired. `/cost` shows what it all cost, to four decimal places.

Use it in the terminal, in a web page on your computer, from your phone, or in Chrome. See
[Terminal, web, phone and Chrome](#terminal-web-phone-and-chrome).

<p align="center"><img src="https://raw.githubusercontent.com/gpr-27/axon/main/docs/assets/demo.svg" alt="Axon rendering a turn as a step-by-step timeline" width="860"></p>

<details>
<summary>The same turn as plain text (<code>NO_COLOR=1</code>)</summary>

<!-- BEGIN GENERATED: demo -->
```text
> fix the failing test in tests/test_cart.py

┌ Turn 1 · "fix the failing test in tests/test_cart.py"
│ ◆ Step 1 · claude-sonnet-4-5 · 1 message · ~11.8k tokens
│ ▍ ANSWER
│ ▎ I'll look at the test and the code it exercises.
│ 
│ ▣ TOOLS · 2 calls · in parallel · allowed: read-only
│    1 Read  input   tests/test_cart.py
│            run     ✓ 0.01s · 48 lines · 375 B
│            output   1  line 1
│                     2  line 2
│                    … +46 more lines · /output 1
│    2 Grep  input   "def total" in src/
│            run     ✓ 0.04s · 1 match in 1 file
│            output  src/shop/cart.py:31  def total(self) -> Decimal:
│   → 2 results (857 B, ~204 tokens) go to step 2
│ 
│ ◆ Step 2 · claude-sonnet-4-5 · 4 messages · ~12.5k tokens
│ ▣ TOOLS · 1 call · allowed: rule Bash(pytest *)
│   Bash  input   pytest -q tests/test_cart.py
│         run     ✓ 1.80s
│         output  F....
│                 FAILED tests/test_cart.py::test_discount_rounding - assert Decimal('9.99') =…
│                 1 failed, 4 passed in 0.21s
│   → 1 result (128 B, ~34 tokens) goes to step 3
│ 
│ ◆ Step 3 · claude-sonnet-4-5 · 6 messages · ~12.7k tokens
│ ▍ ANSWER
│ ▎ The discount is truncated instead of rounded. Fixing `total()`.
│ 
│ ▣ TOOLS · 1 call · allowed
│   Edit  input   src/shop/cart.py
│         run     ✓ 0.03s
│         output  ✎ Edited src/shop/cart.py · +1 −1
│                     -         return (subtotal * rate).quantize(CENTS, ROUND_DOWN)
│                     +         return (subtotal * rate).quantize(CENTS, ROUND_HALF_UP)
│         note    › hook PostToolUse ran (1 command)
│   → 1 result (39 B, ~10 tokens) goes to step 4
│ 
│ ◆ Step 4 · claude-sonnet-4-5 · 8 messages · ~12.9k tokens
│ ▣ TOOLS · 1 call · allowed: rule Bash(pytest *)
│   Bash  input   pytest -q tests/test_cart.py
│         run     ✓ 1.70s
│         output  .....
│                 5 passed in 0.19s
│   → 1 result (23 B, ~6 tokens) goes to step 5
│ 
│ ◆ Step 5 · claude-sonnet-4-5 · 10 messages · ~13.0k tokens
│ ▍ ANSWER
│ ▎ Fixed. `Cart.total()` now rounds the discount with `ROUND_HALF_UP`, so 9.995
│ ▎ becomes 10.00. All 5 cart tests pass.
│   → final answer written in step 5 by claude-sonnet-4-5
└ ✓ Done in 10.6s
```
<!-- END GENERATED: demo -->

</details>

## Contents

**Start here:** [Terminal, web, phone and Chrome](#terminal-web-phone-and-chrome) · [What you need](#what-you-need) · [Install](#install) · [Set up a model](#set-up-a-model) ·
[Your first task](#your-first-task) · [Cheat sheet](#cheat-sheet) · [Reading a turn](#reading-a-turn) ·
[Update or uninstall](#update-or-uninstall) · [Your data](#your-data) · [FAQ](#faq) · [Troubleshooting](#troubleshooting)

**Reference:** [Highlights](#highlights) · [Providers](#providers) · [Tracing](#tracing) ·
[Commands](#commands) · [Tools](#tools) · [Extending Axon](#extending-axon) · [Memory](#memory) ·
[Settings](#settings) · [Storage](#storage-layout) · [Analytics](#analytics) · [Solver](#solver-verify-fix-plan) ·
[SDK and HTTP API](#sdk-and-http-api) · [Testing](#testing) · [Project structure](#project-structure) · [Docs](#documentation)

## Terminal, web, phone and Chrome

One Axon on your computer, four ways to use it. Set up a model first ([below](#set-up-a-model)).

| | Start it | What you get |
|---|---|---|
| **Terminal** | `axon` | The full agent: every step of every turn, slash commands, subagents, a message queue while it works. |
| **Web page** | `axon open`, or `/open` inside a session | Chat with live steps, files, shell, sessions, usage, memory, extensions and settings. Served on `127.0.0.1` only. Still in development. |
| **Phone** | `/phone` inside a session | The same chats on your phone: send messages, watch the steps, answer permission questions. |
| **Chrome** | `axon browser install`, once | A side panel that works in your tabs: it reads pages, clicks, types and fills forms. |

### Web page

`/open` from a running session shows the same conversation in the page and in the terminal. See [docs/app.md](https://github.com/gpr-27/axon/blob/main/docs/app.md),
including its warning about the Terminal tab.

### Phone

1. Connect the phone to the same Wi-Fi or hotspot as the computer.
2. Type `/phone` in Axon and scan the QR code.
3. The browser warns about the certificate, which your computer made itself. Continue.
4. Check that both screens show the same six digits, then press **Allow** on the computer.

The computer has to stay awake with Axon running. To use it from another network, put Tailscale on both devices and type
`/phone <the computer's Tailscale address>`. This has not been tried on a real phone yet. Never forward the port or expose
it with a public tunnel. [docs/phone.md](https://github.com/gpr-27/axon/blob/main/docs/phone.md) explains what protects it.

### Axon in Chrome

1. Run `axon browser install` once. It lets the panel start Axon by itself.
2. Run `axon browser extension` to see where the extension's folder is.
3. Open `chrome://extensions`, turn on **Developer mode**, press **Load unpacked** and choose that folder.
4. Click the Axon icon and ask, for example "open the second video and go to 37:40".

Axon asks before it uses a site, and before it buys, sends or deletes. It does not read or fill password and card fields,
and sign-ins and CAPTCHAs are left to you. A small model makes more mistakes here. Built for Chrome; Edge, Brave and Arc
have not been tested. [More](https://github.com/gpr-27/axon/blob/main/src/axon/browser_extension/README.md).

After updating Axon, press reload on the extension.

## What you need

| | |
|---|---|
| **A computer** | macOS, Windows 10/11 or Linux (WSL works too) |
| **Python 3.10 or newer** | check with the command below; the installer tells you if it is missing |
| **A model to talk to** | an API key from a provider (AgentRouter, Anthropic, OpenAI, Gemini, DeepSeek, OpenRouter, …) **or** a free local model with [Ollama](https://ollama.com) / [LM Studio](https://lmstudio.ai) |

**Check Python** (open a terminal: *Terminal* on macOS, *PowerShell* on Windows):

```bash
python3 --version      # macOS / Linux
py --version           # Windows (or: python --version)
```

You need `3.10` or higher. If it is missing or older:

| System | Install Python |
|---|---|
| macOS | download from [python.org](https://www.python.org/downloads/macos/), or `brew install python` |
| Windows | download from [python.org](https://www.python.org/downloads/windows/) and **tick "Add python.exe to PATH"** during setup (the "python" that opens the Microsoft Store is only a placeholder) |
| Ubuntu / Debian | `sudo apt install python3 python3-venv` |
| Fedora | `sudo dnf install python3` |

## Install

Axon is on PyPI as [`axon-terminal`](https://pypi.org/project/axon-terminal/). Pick **one** of the
commands below. Each one adds an `axon` command to your terminal.

| Tool | Install | Update | Remove |
|---|---|---|---|
| **uv** (recommended) | `uv tool install axon-terminal` | `uv tool upgrade axon-terminal` | `uv tool uninstall axon-terminal` |
| **pipx** | `pipx install axon-terminal` | `pipx upgrade axon-terminal` | `pipx uninstall axon-terminal` |
| **pip** | `pip install axon-terminal` | `pip install -U axon-terminal` | `pip uninstall axon-terminal` |

On Windows, use `py -m pip install axon-terminal` if `pip` is not found.

> The package is called **`axon-terminal`**, not `axon`. `pip install axon` installs an unrelated
> project from someone else.

Then **open a new terminal** and check it works:

```bash
axon --version
```

**Which one should I use?** They all install the same package from PyPI; the difference is where it goes.

- **uv** and **pipx** give Axon its own private environment and put `axon` on your PATH. Nothing else
  in your Python setup changes, and Axon's dependencies can never clash with your projects'. If `axon` is
  not found afterwards, run `uv tool update-shell` or `pipx ensurepath` once, then open a new terminal.
  Get uv with `pip install uv` (or see [docs.astral.sh/uv](https://docs.astral.sh/uv/)), pipx with
  `pip install pipx`.
- **pip** installs into whichever Python environment is active. That is fine inside a virtual
  environment, but on a system Python it can clash with other packages, and some systems block it
  ("externally managed environment"). Prefer uv or pipx there.

**Install a specific version:**

```bash
uv tool install axon-terminal==0.35.2
pipx install axon-terminal==0.35.2
pip install axon-terminal==0.35.2
```

## Set up a model

Run the guided setup once:

```bash
axon setup
```

It asks **which provider**, **your API key** (typed hidden, checked live before it is saved) and
**which model**, then your default permission mode and trace level. Keys are stored in `~/.axon/.env`
on your machine only.

**Where to get a key:**

| Provider | Get a key at | Good for |
|---|---|---|
| AgentRouter (default) | [agentrouter.org/console](https://agentrouter.org/console) | DeepSeek V4, Claude Opus 5.5, GPT-6 through one key |
| Anthropic | [console.anthropic.com](https://console.anthropic.com/) | Claude models directly |
| OpenAI | [platform.openai.com/api-keys](https://platform.openai.com/api-keys) | GPT models |
| Google Gemini | [aistudio.google.com/apikey](https://aistudio.google.com/apikey) | Gemini (has a free tier) |
| DeepSeek | [platform.deepseek.com](https://platform.deepseek.com/) | DeepSeek directly, low cost |
| OpenRouter | [openrouter.ai/keys](https://openrouter.ai/keys) | hundreds of models through one key |

**No key, no cost, works offline:** install [Ollama](https://ollama.com), run `ollama pull qwen2.5-coder:7b`,
then pick *Ollama (Local)* in `axon setup`.

You can change any of this later from inside Axon: `/model` (switch model), `/provider` (switch
provider), `/keys` (add, replace, test or remove keys), `/endpoint` (use a proxy or custom URL) and
`/settings` (every option in one menu). `axon doctor` checks that everything is set up correctly.

## Your first task

Go to a project folder and start Axon there. It works on the files in that folder:

```bash
cd path/to/your/project
axon
```

Then just type what you want, in plain words, and press Enter:

```text
explain how this project is structured
find why the tests in tests/test_cart.py fail and fix it
add a --verbose flag to the CLI and update the README
```

Axon plans the work, reads and searches your files, runs commands and edits code, and shows every
step as it goes ([what each mark means](#reading-a-turn)). Things to know:

- **Approvals.** The first time you use a folder, Axon asks whether you trust it. In a folder you trust, Axon runs in
  `bypass` mode and does not ask before running tools; anywhere else it starts in `default` mode, which asks
  ([folder trust](https://github.com/gpr-27/axon/blob/main/docs/extending.md#folder-trust)). Press
  **Shift+Tab** to switch to `default` (asks before edits and commands), `acceptEdits` (edits freely, asks
  before commands) or `plan` (read-only: it only plans). Dangerous commands such as `rm -rf /` are blocked
  in every mode.
- **Talk while it works.** Type a message while Axon is busy: it is queued and shown to the model between
  steps. `/btw <question>` asks a quick side question without interrupting. **Esc** stops the current turn.
- **Undo.** Axon snapshots files before changing them: `/rewind` restores code, the conversation, or both.
- **Pick up later.** `axon -c` continues your last session in that folder, `axon -r` lets you choose one.
- **Shell commands.** Start a line with `!` to run it yourself (`!git status`); Axon reads the output and
  explains it.

## Cheat sheet

| You want to… | Type |
|---|---|
| See every command | `/help` (or `?` for keyboard shortcuts) |
| Switch model / provider | `/model` · `/provider` |
| Add or replace an API key | `/keys` |
| Change any setting | `/settings` |
| See what a turn cost | `/cost` · `/stats` (last 7 days; `/stats all` for all time) |
| See how full the context is | `/context` · change its size with `/context limit` (128k default, 256k, 1M) |
| Attach a file to your message | `@path/to/file` (`Ctrl+P` opens a fuzzy finder) |
| Run a shell command | `!command` |
| Save a note Axon should remember | `# note` (this project) · `#~ note` (every project) |
| See a tool's full output | `/output 3`, or **Ctrl+O** for the full transcript (click to expand) |
| Undo changes | `/rewind` |
| Start fresh | `/clear` (the old session stays resumable) |
| Retry after a provider error | `/retry` or type `continue` |
| Copy the last answer | `/copy` |
| Change how much detail is shown | **Alt+L** (or **Ctrl+X** then **L**, which needs no setup on a Mac) cycles compact → normal → detailed → debug |
| Quit | `/exit` or **Ctrl+D** twice |

```bash
axon "explain the auth flow"                         # start with a prompt
axon -p "list TODOs in src/" --output-format json    # one answer, no interactive session (scripts, CI)
axon --mode plan                                     # read-only planning
axon --model deepseek-v4-flash --context-limit 256k  # choose model and context size for this run
axon -w feature-x                                    # work in a separate git worktree
```

## Reading a turn

Turn totals and dollar figures are off by default. To show them after each turn, set `"usageSummary": true` in your settings
or `AXON_USAGE_SUMMARY=1`.

Every turn is drawn as a timeline. Each kind of row has its own mark, so you can always tell what the
model *thought*, what it *did* and what it *said*:

```text
 › fix the failing test

┌ Turn 3 · "fix the failing test"                       deepseek-v4-flash · bypass mode
│ ◆ Step 1  LLM call · deepseek-v4-flash · reads 5 messages (~9.3k tokens)
│   ✻ Thinking
│   ┊ The test fails on rounding. Let me run it first.
│   ✻ thought for 1.2s
│   ↪ replied in 3.8s · 9.1k in · 287 out · $0.0398 · context █░░░░░░░ 1% of 1M
│   ● Bash  pytest -q tests/test_cart.py
│       runs a shell command · why: Let me run it first.
│     ⎿  exit code 1 · 3 lines of output · 1.80s
│        FAILED tests/test_cart.py::test_discount_rounding
│        1 failed, 4 passed in 0.21s
│
│ ◆ Step 2  LLM call · deepseek-v4-flash · reads 8 messages (~10.4k tokens)
│   → includes 1 tool result from step 1 (128 B · ~32 tokens)
│ ▎ The discount is truncated instead of rounded. Fixing it.
│   ↪ replied in 2.5s · 10.4k in (89% cached) · 128 out · $0.0093
└ ✓ Done in 6.4s · 2 LLM calls · 1 tool call · 19.5k in · 415 out · $0.0491
```

| Mark | Meaning |
|---|---|
| `┌ Turn` … `└ ✓ Done` | One prompt and everything it caused, closed by the totals for the turn |
| `◆ Step N  LLM call` | One request to the model: which model, and how much it reads |
| `✻ Thinking`, `┊` | The model's reasoning. `/thinking` switches between the full text and a one-line summary |
| `↪ replied in …` | That call's time, tokens (and how many came from cache), cost and context use |
| `→ runs 3 tools …` | Several tool calls at once: in parallel when all are read-only, otherwise one after another |
| `● Tool  target` | A tool call, followed by what the tool does and why the model called it |
| `⎿` | The tool's result: a summary, a short preview, and `/output n` for everything |
| `→ includes …` | Which tool results the next LLM call receives |
| `▎` | Text written by the model |
| `⚠`, `✗` | Retries, warnings and failures |

While Axon works, the bottom of the screen shows a spinner with a **live timer** for the current tool
or step, the tokens streamed so far, and a tip underneath. `Ctrl+O` (or `/transcript`) opens the whole session
full-screen, where every block can be expanded or collapsed with a click.

## Update or uninstall

Use the same tool you installed with:

| Tool | Update | Uninstall |
|---|---|---|
| uv | `uv tool upgrade axon-terminal` | `uv tool uninstall axon-terminal` |
| pipx | `pipx upgrade axon-terminal` | `pipx uninstall axon-terminal` |
| pip | `pip install -U axon-terminal` | `pip uninstall axon-terminal` |

Uninstalling keeps your settings, keys and sessions in `~/.axon`. Delete that folder too if you want
everything gone.

## Your data

Everything stays on your computer, under `~/.axon` (`%USERPROFILE%\.axon` on Windows), organised per
project. Nothing is deleted automatically.

| What | Where | See it with |
|---|---|---|
| Every conversation, with full tool outputs; each session has its own folder holding all of its files | `~/.axon/projects/<project>/sessions/<session>/` | `/resume`, `/history`, **Ctrl+F** |
| Everything you did (prompts, commands, settings changes, approvals) | `…/<project>/activity.jsonl` | `/activity` |
| Subagent runs, skill runs, hook runs, plans, and every skill / agent / memory you created | `…/<project>/library/` + the transcripts | `/library`, `axon library` |
| A plain-text copy of everything shown on screen | `…/<session>/screen.log` | any text editor |
| File snapshots for undo | `…/<session>/checkpoints/` | `/rewind` |
| What it costs | `~/.axon/usage.jsonl` | `/cost`, `/stats`, `/report` |
| Your keys | `~/.axon/.env` | `/keys` |

`/project` shows the folder for the project you are in. `/delete` moves a session to a trash folder
(`/restore` brings it back). `axon purge` is the only thing that really deletes data, and it asks first.
`~/.axon/README.md` explains the layout in detail.

## FAQ

**Does it cost money?** Axon itself is free. The model provider charges for the tokens each request uses;
Axon shows the cost of every step, every turn (`/cost`) and over time (`/stats`). Local models through
Ollama or LM Studio cost nothing. Use `/budget 2` to stop a session at $2.

**Is my code sent anywhere?** Only to the model provider you chose, and only what the model needs for
your request (the files it reads, command output). Nothing is sent to Axon's authors. With a local model
nothing leaves your machine.

**Which model should I use?** `deepseek-v4-flash` (the default on AgentRouter) is fast and cheap for most
work; switch to a larger model (`/model`) for hard problems. `/model` lists what your provider offers.

**Does it work on Windows?** Yes: PowerShell 7, Windows PowerShell 5.1, Command Prompt, Windows Terminal,
Git Bash and WSL. See [docs/windows.md](https://github.com/gpr-27/axon/blob/main/docs/windows.md).

**Can I use it in scripts or CI?** Yes: `axon -p "…" --output-format json` prints one answer (or
`stream-json` for every event) and exits. There is also a Python SDK and a local HTTP API (below).

**I use Claude Code. Does my setup carry over?** Axon reads `CLAUDE.md`, `.claude/commands`,
`.claude/agents`, `.claude/skills`, `.mcp.json` and the same hook format. Claude Code's own model choice
is not used; Axon's model comes from `/model`.

## Highlights

| | |
|---|---|
| **Readable timeline** | Thinking, LLM calls, tool calls (with what each tool does and why it was called) and the model's answer each have their own mark; live timers while tools run; previews of every result; resumed sessions are redrawn the same way. |
| **Smart shell** | `!cmd` runs a command and the model responds to its output. Type while it works to queue messages; `/btw` asks a side question. |
| **Tips that fit** | Usage tips are written by the model from what you are doing, checked against the real command list, and shown under the spinner and after turns. |
| **Full trace** | Four trace levels, from one line per tool up to the raw request. `/inspect` replays any stored turn, `/explain` summarises one without an LLM call, and `/payload` shows the exact prompt that was sent. |
| **Cost you can audit** | Per-call pricing including cache reads and writes, `/cost` by source and model, cache hit rate and savings, a cache-miss explanation, budget guards, and an HTML usage report. |
| **Any model** | Anthropic, OpenAI, OpenRouter, Gemini, DeepSeek, xAI, Groq, Mistral, Together, Fireworks, Cerebras, Azure, AgentRouter, plus local Ollama and LM Studio. Fallback chains handle 429, 5xx and overload errors. |
| **Claude Code compatible** | Reads `CLAUDE.md`, `.claude/settings.json`, `.claude/commands`, `.claude/agents`, `.claude/skills` and `.mcp.json`, and uses the same hook protocol, so an existing setup works as-is. |
| **Safe by construction** | Allow, ask and deny rules, plan mode, a workspace path jail, hard-blocked catastrophic commands, file checkpoints and `/rewind`. An optional OS sandbox for Bash (`/sandbox`) and folder trust for project hooks, plugins and MCP servers (`/trust`). A project file can never redirect your API key to another host. |
| **Extensible** | MCP (stdio, HTTP, SSE), lifecycle hooks, skills, custom slash commands, subagents, plugins and output styles. |
| **Native on Windows** | Works in PowerShell 7, Windows PowerShell 5.1 and cmd, as well as Git Bash, WSL, macOS and Linux shells. See [docs/windows.md](https://github.com/gpr-27/axon/blob/main/docs/windows.md). |
| **Web, phone and Chrome** | A web page, phone access over HTTPS with per-device pairing, and a Chrome side panel. See [above](#terminal-web-phone-and-chrome). |
| **Scriptable** | Print mode with `text`, `json` and `stream-json` output, a Python SDK, and `axon serve`, a local HTTP/SSE API. |

## Providers

Pick a model with `/model`, or switch provider with `/provider` and `--provider <id>`. The endpoint
and key follow the model you select. Keys are read from the environment, then from `~/.axon/.env`.

<!-- BEGIN GENERATED: providers -->
| Preset id | Provider | Endpoint | API key variable(s) | Default model |
|---|---|---|---|---|
| `agentrouter` | AgentRouter | `https://agentrouter.org` | `AXON_API_KEY`, `AGENTROUTER_API_KEY` | `deepseek-v4-flash` |
| `ollama` | Ollama (Local) | `http://localhost:11434/v1` | none (local) | `qwen2.5-coder:7b` |
| `lmstudio` | LM Studio (Local) | `http://localhost:1234/v1` | none (local) | `qwen/qwen3-coder-30b` |
| `freellmapi` | FreeLLMAPI (free-tier router) | `http://localhost:3001/v1` | `FREELLMAPI_API_KEY`, `FREELLMAPI_KEY` | `auto` |
| `gemini` | Google Gemini | `https://generativelanguage.googleapis.com/v1beta/openai/` | `GEMINI_API_KEY`, `GOOGLE_API_KEY` | `gemini-2.5-flash` |
| `openrouter` | OpenRouter | `https://openrouter.ai/api/v1` | `OPENROUTER_API_KEY` | `anthropic/claude-sonnet-4.5` |
| `openai` | OpenAI | `https://api.openai.com/v1` | `OPENAI_API_KEY` | `gpt-5` |
| `anthropic` | Anthropic | `https://api.anthropic.com` | `ANTHROPIC_API_KEY` | `claude-opus-5-5` |
| `xai` | xAI Grok | `https://api.x.ai/v1` | `XAI_API_KEY` | `grok-4` |
| `groq` | Groq | `https://api.groq.com/openai/v1` | `GROQ_API_KEY` | `openai/gpt-oss-120b` |
| `mistral` | Mistral AI | `https://api.mistral.ai/v1` | `MISTRAL_API_KEY` | `mistral-large-latest` |
| `deepseek` | DeepSeek | `https://api.deepseek.com` | `DEEPSEEK_API_KEY` | `deepseek-chat` |
| `together` | Together AI | `https://api.together.xyz/v1` | `TOGETHER_API_KEY` | `Qwen/Qwen3-Coder-480B-A35B-Instruct-FP8` |
| `fireworks` | Fireworks AI | `https://api.fireworks.ai/inference/v1` | `FIREWORKS_API_KEY` | `accounts/fireworks/models/qwen3-coder-480b-a35b-instruct` |
| `cerebras` | Cerebras | `https://api.cerebras.ai/v1` | `CEREBRAS_API_KEY` | `qwen-3-coder-480b` |
| `bizneuro` | BizNeuro | `https://stg-bizneuro-ai-1084382769362.asia-south1.run.app/v1` | `BZN_API_KEY` | `gpt-oss-120b` |
| `azure` | Azure OpenAI | `https://YOUR-RESOURCE.openai.azure.com` | `AZURE_OPENAI_API_KEY` | `gpt-4o` |
<!-- END GENERATED: providers -->

Any other OpenAI-compatible endpoint works with `--base-url` and `AXON_API_KEY`. Use `/pricing` to
see per-model token prices and `/keys` to check which keys are configured.

## Tracing

Every turn is recorded as a structured trace and rendered live at one of four levels. Set the level
with `--trace`, `/trace`, `Alt+L` / `Ctrl+X L`, or `trace_level` in settings. The default is `normal`: every step is shown, with thinking, each tool call's input and result, and the answer set apart. `compact` is the quiet one-row-per-tool view.

| Level | Shows |
|---|---|
| `compact` | The answer, one tidy row per tool call with a short preview (failures always show their error), and a one-line footer |
| `normal` | The step timeline described in [Reading a turn](#reading-a-turn): every LLM call with its tokens, cache, time, cost and context gauge; the thinking; every tool call with what it does, why, a result preview and its timing; what each step feeds back; permission denials, hooks, retries and compaction |
| `detailed` | Adds full tool input JSON, longer result previews, the exact bytes and tokens sent back to the model, the prompt breakdown, cache-miss causes, the cost split and stop reasons |
| `debug` | Adds the raw request and usage fields of every event |

Related commands:

- `Ctrl+O` (or `Ctrl+F`, `/transcript`) opens the session full-screen; click or press Enter on a block to expand or collapse it, `{` and `}` jump between prompts, `v` opens it in `$EDITOR`, `q` or `Esc` closes it.
- `/output <n>` prints tool call *n* in full (`/output list` shows what is kept); in terminals with
  link support, the `/output n` hint itself is clickable and opens the full output.
- `/inspect [n]` replays the timeline of a stored turn. The default is the last turn.
- `/explain [n]` summarises a turn in plain language, without an LLM call.
- `/payload` shows the exact prompt sent to the model, with token counts per section.
- `/context [--why]` draws a coloured grid of context usage by category.
- `/cost` shows spend by source and model, the cache hit rate and savings, and the last cache-miss cause.
- `/focus` hides everything except prompts, one-line tool summaries and answers.
- `--debug [api,hooks,...]` writes a debug log to `~/.axon/projects/<project>/sessions/<session>/debug.log`.

## Commands

<!-- BEGIN GENERATED: commands-overview -->
155 built-in commands. Run `/help` for the list or `/help <command>` for details; the full reference is in [docs/commands.md](docs/commands.md).

| Group | Commands |
|---|---|
| **Session** | `/activity` `/bookmark` `/bookmarks` `/branch` `/clear` `/delete` `/exit` `/export` `/history` `/library` `/loop` `/overview` `/project` `/rename` `/restore` `/resume` `/retitle` `/retry` `/rewind` `/search` `/sessions` `/star` `/tag` `/workbench` |
| **Context & Cost** | `/autocompact` `/compact` `/context` `/cost` `/ctxdiff` `/ctxmap` `/faq` `/payload` `/pin` `/pricing` `/recap` `/receipts` `/telemetry` `/timeline` `/trail` `/unpin` `/usage` `/whatif` `/window` |
| **Model & Modes** | `/advisor` `/effort` `/endpoint` `/fast` `/goal` `/keys` `/mode` `/model` `/permissions` `/plan` `/provider` `/thinking` `/trace` |
| **Code & Review** | `/btw` `/copy` `/diff` `/find` `/output` `/paste` `/queue` `/review` `/security-review` `/simplify` `/test` `/todos` `/transcript` `/worktree` |
| **Agents, Skills & Tools** | `/agent` `/agents` `/debug` `/explain` `/hooks` `/inspect` `/list-agents` `/main` `/marketplace` `/mcp` `/plugin` `/reload-plugins` `/reload-skills` `/skill-doctor` `/skills` `/stop` `/subagents` `/subtask` `/tasks` `/tell` `/tools` `/trust` |
| **Memory & Project** | `/add-dir` `/cd` `/dream` `/import` `/init` `/learn` `/memory` `/optimize` `/prompt` `/schedule` |
| **System** | `/bug` `/color` `/config` `/doctor` `/env` `/focus` `/fullscreen` `/help` `/keybindings` `/notify` `/output-style` `/release-notes` `/sandbox` `/settings` `/status` `/statusbar` `/statusline` `/storage` `/suggestions` `/terminal-setup` `/theme` `/vault` `/vim` |
| **Code** | `/index` `/map` |
| **Features** | `/batch` `/eval` `/files` |
| **Getting started** | `/menu` `/new` `/next` `/setup` `/tips` |
| **Git** | `/changes` `/commit` `/git` `/pr` |
| **Insight** | `/budget` `/compare` `/insights` `/report` `/stats` |
| **Integrations** | `/browser` `/open` `/phone` `/serve` |
| **Providers** | `/freellm` |
| **Solve** | `/autofix` `/fix` `/plan-resume` `/plan-run` `/plans` `/verify` |
<!-- END GENERATED: commands-overview -->

Subcommands run outside the REPL: `axon setup`, `axon doctor`, `axon mcp …`, `axon keys …`,
`axon endpoint …`, `axon stats`, `axon report`, `axon serve`, `axon map`, `axon new`,
`axon activity`, `axon projects`, `axon library` and `axon purge`. For every flag, see
[docs/commands.md](https://github.com/gpr-27/axon/blob/main/docs/commands.md#command-line).

## Tools

<!-- BEGIN GENERATED: tools -->
| Tool | Default permission | What it does |
|---|---|---|
| `Read` | allow | Read a file. |
| `Write` | ask | Create a new file or completely overwrite an existing one (parent directories are created). |
| `Edit` | ask | Replace an exact string in a file you have Read this session. |
| `MultiEdit` | ask | Apply several exact-string edits to ONE file atomically: edits run in order, each on the result of the previous one, and if any edit fails nothing is written. |
| `NotebookEdit` | ask | Edit a Jupyter notebook (.ipynb) by cell. |
| `Patch` | ask | Apply a unified diff (as produced by `git diff` / `diff -u`) to one or more files atomically. |
| `Glob` | allow | Find files by glob pattern, e.g. "**/*.py", "src/**/*.{ts,tsx}", "*.md" (no slash = top level of `path` only; use **/ to recurse). |
| `Grep` | allow | Search file contents with a regular expression (ripgrep syntax; literal braces/parens need escaping, e.g. "interface\{\}"). |
| `Ls` | allow | List a directory. |
| `CodeSearch` | allow | Structural code navigation (Python AST; regex-based for JS/TS, Go, Rust, Java, C/C++, C#, Ruby, PHP...). |
| `Bash` | ask | Run a shell command and return its combined stdout/stderr and exit code. |
| `BashOutput` | allow | Read new output from a background shell started with Bash(run_in_background=true) since the last read, plus its status. |
| `KillShell` | allow | Stop a background shell (and all of its child processes) by shell_id. |
| `Monitor` | allow | Wait for a background shell (Bash run_in_background) to print output matching `pattern` (regex) or to exit, up to timeout_s (default 60, max 600). |
| `CronCreate` | allow | Schedule a prompt to run later in this session. |
| `CronList` | allow | List this session's scheduled tasks, including /loop jobs: id, schedule, next run and prompt. |
| `CronDelete` | allow | Cancel a scheduled task of this session by its id (see CronList). |
| `ScheduleWakeup` | allow | End one iteration of a self-paced /loop: pick when the next one runs, from 60 to 3600 seconds out, based on what you saw (short while something is about to finish, long when nothing is pending), with a one-line reason the user sees. |
| `Git` | ask | Run git in the workspace. |
| `LSP` | allow | Code intelligence from a language server on PATH (pyright, typescript-language-server, gopls, rust-analyzer, clangd). |
| `CheckpointList` | allow | List the file-edit checkpoints of this session, newest first (1 = most recent turn's edits), with the files each one changed. |
| `CheckpointUndo` | ask | Undo your own file edits: restore the files changed in the newest `steps` checkpoints to their earlier content (files you created are deleted). |
| `TaskCreate`, `TaskUpdate`, `TaskGet`, `TaskList` | allow | The visible task list for multi-step work, with owners and dependencies, shared with subagents. A rule for `TodoWrite` covers them too. |
| `WebFetch` | ask | Fetch a URL (http/https) and return its content as readable text: HTML is converted to markdown-like text (headings, lists, code blocks, links), JSON is pretty-printed, a PDF gives its text. |
| `WebSearch` | ask | Search the web for current information: documentation, error messages, release notes, library versions. |
| `Task` | allow | Delegate a task to a subagent with its own isolated context and returns only its final report (also known as the Agent tool). |
| `SendMessage` | allow | Send a message to other agents in this session. |
| `StopSubagent` | allow | Stop one running (or queued) subagent, by number, id (sub-N) or name. |
| `EnterPlanMode` | allow | Switch to read-only 'plan' mode for a non-trivial or risky task: explore, then present the plan with ExitPlanMode. |
| `ExitPlanMode` | ask | Show the user your complete plan and ask to leave plan mode. |
| `Skill` | allow | Load the full instructions of a skill listed under 'Available Skills' in the system prompt. |
| `AskUserQuestion` | allow | Ask the user 1-4 multiple-choice questions in the terminal when a decision genuinely needs their input (ambiguous requirements, choosing between approaches). |
| `UsageStats` | allow | Report Axon's recorded LLM usage: cost, tokens, prompt-cache reads/writes, hit rate and cache savings, grouped by model, source (main agent vs each subagent / auxiliary call), day, tool or session. |
<!-- END GENERATED: tools -->

MCP tools appear as `mcp__<server>__<tool>`. Use `--tools "Read,Grep"` to restrict the set, and
`--allowedTools` / `--disallowedTools` (or `permissions` rules) to control approval.

## Extending Axon

Every extension point is a plain file. The full formats are in [docs/extending.md](https://github.com/gpr-27/axon/blob/main/docs/extending.md),
and ready-to-copy files are in [examples/](examples/README.md).

| Extension | Where | Example |
|---|---|---|
| **MCP servers** | `~/.axon/mcp.json`, `<project>/.mcp.json`, `<project>/.axon/mcp.json` | [examples/mcp.json](examples/mcp.json) |
| **Hooks** | `hooks` in `settings.json` (user, project, local) or `config.toml` | [examples/settings.json](examples/settings.json), [examples/hooks/](examples/hooks) |
| **Skills** | `~/.axon/skills/<name>/SKILL.md`, `<project>/.axon/skills/…` | [examples/skills/](examples/skills/release-notes/SKILL.md) |
| **Custom commands** | `~/.axon/commands/*.md`, `<project>/.axon/commands/*.md` | [examples/commands/](examples/commands) |
| **Subagents** | `~/.axon/agents/*.md`, `<project>/.axon/agents/*.md` | [examples/agents/](examples/agents) |
| **Output styles** | `~/.axon/output-styles/*.md`, `<project>/.axon/output-styles/*.md` | [examples/output-styles/](examples/output-styles/explanatory.md) |
| **Plugins** | `~/.axon/plugins/<name>/plugin.json` bundling all of the above | [docs/extending.md](https://github.com/gpr-27/axon/blob/main/docs/extending.md#plugins) |

The matching `.claude/` locations are read too.

**MCP** in practice:

```bash
axon mcp add github --env 'GITHUB_TOKEN=${GITHUB_TOKEN}' -- npx -y @modelcontextprotocol/server-github
axon mcp add --transport http docs https://example.com/mcp --header 'Authorization: Bearer ${DOCS_TOKEN}'
axon mcp add --scope project db -- python tools/db_mcp.py   # saved to <project>/.mcp.json
axon mcp list
```

`${VAR}` and `${VAR:-default}` are expanded when the server starts, so the file keeps the reference
and not the secret. Inside a session, `/mcp` manages servers, tools, resources, prompts and logs.
MCP prompts become slash commands (`/server:prompt`). Remote servers support OAuth sign-in
(`axon mcp login <name>`), `headersHelper`, WebSocket (`"type": "ws"`) and allow/deny lists; a project's
`.mcp.json` servers wait for your approval; `axon mcp serve` exposes Axon's own tools as an MCP server.
Details: [docs/extending.md](https://github.com/gpr-27/axon/blob/main/docs/extending.md#mcp-servers).

**Hooks** run at `SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`,
`SubagentStop`, `PreCompact`, `Notification`, `SessionEnd` and the other Claude Code events. A handler
is a command, an HTTP endpoint, an MCP tool, or a model prompt/check; `if` narrows tool events.
Each hook receives the event as JSON. Exit code `2` blocks the action, and JSON output can allow, ask,
deny, rewrite tool input or output, or add context. `/hooks` browses the hooks that are loaded.
See [docs/extending.md](https://github.com/gpr-27/axon/blob/main/docs/extending.md#hooks).

**Subagents.** The model delegates work through the `Task` tool. The built-in agents are
`general-purpose`, `explore`, `plan`, `code-reviewer`, `test-runner` and `analytics`. Use `/agents`
to create your own, `/subagents` to open a subagent's transcript, and `--agent <name>` to run the
whole session as one.

When the model starts several `Task` calls in one step they run in parallel. Each one is numbered
in the order the model asked for it (`#1`, `#2`, …) and they appear in a live list. `↑`/`↓` select,
`Enter` opens a live transcript where whatever you type goes to that agent at its next step, `Esc` goes
back, and `x` stops the selected agent at once, with no confirmation (`Ctrl+X` inside a transcript). A finished or stopped agent resumes
when you message it; its report then returns to the main agent, which costs one more model call. Press `↓` at the idle prompt while agents
run in the background, or use `/subagents` or `/tasks` (which also lists shells). `/subagents send <name|n> <message>` addresses one by name or number.

**Output styles.** Built-in styles are `default`, `explanatory`, `learning` and `concise`, plus any
custom Markdown style you add. Switch with `/output-style`.

**Marketplace.** `/marketplace` (aliases `/connectors`, `/store`) is a browser for connectors (MCP
servers), skills and plugins, with Yours and Discover views, search, and filters for category, free and
installed. It installs a connector into your MCP config, asks for any API key it needs (stored
owner-only in `~/.axon/.env`), connects once to check it and rolls the change back if the server is
unreachable. It also scaffolds new skills and plugins. The same commands work in scripts:

```bash
axon marketplace list --free
axon marketplace search postgres
axon marketplace install context7
axon marketplace create-skill
```

Details and the verification rules for catalog entries: [docs/marketplace.md](https://github.com/gpr-27/axon/blob/main/docs/marketplace.md).

## Memory

Instruction files load broadest first and are concatenated, so a narrower file never overrides a
broader one:

1. **Managed policy**: `/Library/Application Support/Axon/AXON.md` (macOS), `/etc/axon/AXON.md` (Linux), `C:\Program Files\Axon\AXON.md` (Windows)
2. **User**: `~/.axon/AXON.md` and `~/.axon/rules/**/*.md`
3. **Project**: in each directory from the filesystem root down to the workspace, `AXON.md`, `.axon/AXON.md`, `CLAUDE.md`, `.claude/CLAUDE.md`, `.axon/rules/**/*.md`, then `AXON.local.md`. `AGENTS.md` is used when no AXON or CLAUDE file exists.
4. **On demand**: `AXON.md` files in subdirectories, and rules with `paths:` frontmatter, load the first time a tool touches a matching file.
5. **Auto memory**: `~/.axon/projects/<project>/memory/MEMORY.md`
6. **Saved items**: `# note`, `/learn` and `/memory add`

`@path` imports are followed up to 4 levels deep. `/init` writes an `AXON.md` from an analysis of
the repository. `/memory` shows what Axon remembers here, `/memory all` in every project. `~/.axon/MEMORIES.md`
is the same as a page: each memory with its day, who saved it and the chat it came from. `/memory` also has
`add`, `view`, `edit`, `remove`, `move`, `search`, `restore`, `reindex`, `doctor`, `why` (what was loaded this
session, with tokens), `export` and `import`; see [docs/commands.md](https://github.com/gpr-27/axon/blob/main/docs/commands.md).

## Settings

Settings are applied from lowest to highest priority:

1. Built-in defaults
2. `~/.axon/config.toml`, then `<project>/.axon/config.toml`
3. `~/.axon/settings.json`, then `<project>/.claude/settings.json`, `<project>/.axon/settings.json`,
   `<project>/.claude/settings.local.json` and `<project>/.axon/settings.local.json`
4. `--settings <file|json>`
5. `.env` files (`<project>/.env`, `~/.axon/.env`)
6. `AXON_*` environment variables
7. Command-line flags

Permission rules and hooks are merged across all of these layers rather than replaced. What a project's own
files may set depends on [folder trust](https://github.com/gpr-27/axon/blob/main/docs/extending.md#folder-trust): before you trust the folder they can only
restrict, and some settings are always yours alone.

| Key | Default | Purpose |
|---|---|---|
| `model` / `small_model` | `deepseek-v4-flash` / same | Main model, and the cheap model for compaction and side tasks |
| `provider`, `base_url` | `https://agentrouter.org` | Provider preset and endpoint |
| `mode` | `bypass` (`default` in a folder you have not trusted) | `default`, `acceptEdits`, `plan` or `bypass` |
| `effort`, `thinking` | `quantum`, `true` | Reasoning effort tier and extended thinking |
| `trace_level` | `compact` | `compact`, `normal`, `detailed` or `debug` |
| `budget_session_usd`, `budget_turn_usd`, `budget_action` | none, none, `stop` | Live budget guard (`warn`, `stop` or `downgrade`) |
| `fallback_model` | none | Failover chain for 429, 5xx and overload errors |
| `context_limit` | `128000` | How much of the model's context window Axon uses: 128k, 256k or 1M (`0` = the model's maximum). Change it with `/context limit` or `--context-limit 256k` |
| `compact_at` | `0.75` | Auto-compact at this share of the context limit (96k of 128k by default) |
| `permissions.allow / ask / deny` | `[]` | Rules such as `Bash(git *)`, `Edit(src/**)`, `WebFetch(domain:docs.python.org)` |
| `output_style`, `theme`, `vim_mode` | `default`, `auto`, `false` | Appearance |
| `vimInsertModeRemaps` (settings.json) | unset | A two-key INSERT-mode sequence that acts as Esc, such as `{"jk": "<Esc>"}`; user settings only |
| `statusLine.refreshInterval` (settings.json) | unset | Also re-run the status line command every N seconds while idle |
| `respond_to_bash_commands` | `true` | After `!cmd`, the model responds to the command's output |
| `tips`, `tips_llm` | `true`, `true` | Show usage tips; let the model write them (otherwise they come from the command list) |
| `suggestions` | `true` | Suggested next steps (with reasons) after each turn; `/next <n>` runs one |
| `notifications`, `notify_after_seconds` | `important`, `30` | Desktop notifications while you are in another app: `important` = Axon needs your approval or an answer, a turn failed, a long turn (≥ 30 s) or a background turn finished; `all` = after every turn; `off` |

Every key, with its environment variable and `settings.json` spelling, is listed in
[docs/configuration.md](https://github.com/gpr-27/axon/blob/main/docs/configuration.md).

## Storage layout

All state lives under `~/.axon`, or under `AXON_HOME` if you set it. Axon writes inside your
project only when you ask it to, for example with `/init` or a project-scoped memory. Everything a
project produces is kept in that project's own folder; `~/.axon/README.md` (generated) explains
every file, and `/project` (alias `/where`) shows which project you opened and where its data is.

```text
~/.axon/
  README.md                                           start here: settings, chats, background work, keys, memory
  settings.json  config.toml  .env  mcp.json  AXON.md    user-level config & memory
  agents/  commands/  skills/  plugins/  rules/  output-styles/
  MEMORIES.md  memories.json                          everything Axon remembers, for you and for programs
  memory/                                             user-wide memory (all projects)
  history.jsonl                                       prompt history (all projects)
  usage.jsonl                                         every LLM call: tokens + cost
  logs/  cache/                                       logs and scratch data
  logs/background.log                                 one line when background work starts and when it ends
  state/                                              Axon's own bookkeeping: sign-ins, paired phones, trusted folders
  backup/<timestamp>/                                 originals kept by migrations
  projects/index.json                                 every project: path, last opened, size
  projects/<project-key>/
    project.json  README.md                           name, path, git; the newest chats by title
    activity.jsonl                                    append-only journal of everything
    memory/MEMORY.md                                  auto memory for this project
    plans/  tips.json                                 plan-mode files, cached tips
    trash/                                            deleted sessions (/restore)
    sessions/<session-id>/                            ONE folder per chat session, holding all of it:
      README.md  chat.json                            the chat at a glance, for you and for programs
      session.jsonl                                   full transcript
      subagents/<n>.jsonl                             subagent transcripts (<n>.trace.jsonl: traces)
      screen.log                                      plain-text copy of the terminal
      trace.jsonl                                     per-turn traces
      outputs/                                        full tool/shell outputs cut for the model
                                                      (007-bash-pytest-tests.txt), background shell
                                                      logs (shell-bash_2.log)
      scratch/                                        the model's temporary files and helper scripts
      checkpoints/                                    file snapshots for /rewind (+ rewound/)
      images/  pastes/  attachments/                  what you gave the chat; attachments/index.json lists it
      todos.json  exports/  debug.log                 todo list, /export files, --debug log
```

Nothing is deleted automatically: `cleanup_period_days` defaults to `0` (keep forever). Set it to
N > 0 to prune whole session folders older than N days at startup (the journal, memory and trash
are never pruned). `/delete` moves a session's folder to the project's `trash/` and
`/restore <id>` brings it back. Run `axon purge [project|caches|all]` to delete stored data on
purpose.

The activity journal records every prompt, slash command, `!` shell command, `#` note, `/btw`
question and answer, queued message, permission decision, settings change, turn (stop reason and
cost), tool call, error, retry, rewind, resume and delete, with secrets redacted. Read it with
`/activity [N] [--kind k] [--session id] [--since 2h] [--all-projects] [--export file.md|.jsonl]`
or `axon activity` with the same flags; `axon projects` lists every project, and
`/history all` shows a transcript including messages a rewind removed. Transcripts that older
versions kept in `~/.axon/sessions/` are moved into their project once (copied, verified, the
originals kept in `~/.axon/backup/`). Sessions stored in the older flat layout (`sessions/<id>.jsonl`
next to `traces/`, `outputs/<id>/`, `checkpoints/<id>/`, `todos/`, `screen/`, `exports/`, `debug/`)
are still readable and are moved, never copied, into their session folder when the session is opened
and at startup; a file that would collide with a different one is parked in `<session>/legacy/`.
Images and pastes of that old layout carry no session id and stay in `images/` and `pastes/`.

## Analytics

Every LLM call is appended to `~/.axon/usage.jsonl`, recording model, source, tokens, cache use,
latency and cost.

- `/stats [today|7d|30d|all]` and `axon stats` show cost, tokens, cache, models, sources, tools and the most expensive turns.
- `/report` and `axon report [--days N] [--out PATH] [--all-projects] [--open]` write a self-contained HTML dashboard (inline SVG, no scripts).
- `/insights` asks the analytics subagent to explain your spending and suggest savings.
- `/budget [amount|off]` sets a spending limit for the session.
- The `UsageStats` tool lets the model answer questions about usage from the same data.

## Solver: verify, fix, plan

| Command | Does |
|---|---|
| `/verify [checks]` | Detects the project's tests, lint, typecheck and build from `pyproject.toml`, `package.json`, `go.mod`, `Cargo.toml` and similar files, runs them, and lists failures with `file:line` |
| `/fix [command \| error]` | Error Doctor: turns a failing command or pasted traceback into a precise fix prompt for the agent |
| `/autofix [command] [--max N]` | Runs verify, fix and re-verify until the checks pass (3 attempts by default) |
| `/plan-run <task>` (alias `/solve`) | Plan, approve, execute: the model drafts the steps, you review and edit them, then the agent runs each step against a live checklist |
| `/plans`, `/plan-resume [id]` | List saved plans, or continue an unfinished one |

To replace the detected checks, set `verify_commands` in your settings.

## SDK and HTTP API

```python
from axon.features.sdk import AxonOptions, query, run

for event in query("explain src/app.py", AxonOptions(mode="plan")):
    if event["type"] == "text_delta":
        print(event["text"], end="")

result = run("fix the failing test", AxonOptions(mode="acceptEdits", max_turns=20))
print(result.text, result.cost_usd, result.session_id)
```

Each event is a JSON-serialisable dict, such as `llm_call_start`, `tool_use`, `permission`,
`tool_result`, `llm_call_end` (with usage and cost), `cache_status` and finally `result`. Approvals
are non-interactive: anything that would need a human is denied unless you pass `can_use_tool`.

`axon serve` exposes the same events over HTTP:

```bash
axon serve --port 8765 --mode plan   # binds 127.0.0.1 and prints a bearer token
curl -N -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
     -d '{"prompt":"summarise README.md","stream":true}' http://127.0.0.1:8765/v1/query
```

The endpoints are `GET /health`, `GET /v1/sessions`, `GET /v1/usage` and `POST /v1/query` (SSE or
JSON).

The start options are a ceiling. The `options` of a request can ask for the same or less, for example a stricter
`mode`, fewer `max_turns` or more `disallowed_tools`; anything else gets a 400. Your provider key goes only to the
address you configured. All start options are in [the command reference](https://github.com/gpr-27/axon/blob/main/docs/commands.md#axon-serve).

## Troubleshooting

| Problem | Fix |
|---|---|
| `axon: command not found` after installing | Open a new terminal. If it persists, run `uv tool update-shell` (uv) or `pipx ensurepath` (pipx) and open a new terminal; with pip, run `python -m axon` or add Python's scripts folder to your PATH. |
| `python: command not found` inside a session on macOS | macOS ships only `python3`. Axon's Bash tool uses the workspace `.venv` automatically; for your own shell, recreate a moved or broken venv with `python3 -m venv .venv` (or `uv venv`). |
| "externally managed environment" from pip | Your system Python blocks global installs. Use `uv tool install axon-terminal` or `pipx install axon-terminal` instead. |
| A turn failed with an HTTP error from the provider | The work done so far is kept: type `continue` or `/retry`. Persistent errors: try `/model` to switch model, or `axon doctor`. |
| "rejected the request as invalid" | The provider refused the request itself, not an outage. AgentRouter also sends this for valid requests now and then, so Axon retries it up to 8 times there before showing it. `/retry` once; if it repeats, `/compact` or switch model with `/model`. |
| Garbled boxes or symbols | Set `AXON_ASCII=1` for plain ASCII output, or use a UTF-8 terminal font. |
| Too much or too little detail | `Alt+L` or `Ctrl+X L` cycles the trace level; `/trace compact` is the quietest, `/thinking` hides the full reasoning. |
| Tips or suggestions are distracting | `/tips off`, or set `suggestions = false`. |
| Too many (or no) desktop notifications | `/notify` shows when they fire. `/notify off`, `/notify all`, or `/notify after 60` to raise the threshold for finished turns. Notifications only appear while another app is in front. |
| Wrong model or provider in use | The turn header shows the real model and provider (`deepseek-v4-flash via AgentRouter`). Switch with `/model` or `/provider`; `/status` shows the active model and endpoint. |
| Want a different API key | `/keys` → replace (it is checked before saving); `/keys test` checks every key. |
| Scroll wheel or text selection does not work | Mouse capture is off by default. If you turned on `mouse_click_expand`, hold ⌥ (Option) or Shift while dragging, or turn it off in `/settings`. |
| The answer uses only part of a wide window | Set `max_width` to 0 in `/settings` (full width is the default). |

## Testing

```bash
python -m pip install -e ".[dev]"
python -m pytest -q -m "not e2e"          # unit and integration suite
python -m pytest -q -m e2e tests/e2e      # end-to-end: the real CLI against a fake LLM server
```

The end-to-end suite (about 1,200 tests) starts the real `axon` process against a local fake
OpenAI/Anthropic-compatible server and a fake MCP server, so it needs no network access and no API
key. For details, see [docs/testing.md](https://github.com/gpr-27/axon/blob/main/docs/testing.md).

## Project structure

```text
axon/
├── install.sh · install.ps1 · install.bat   installers: one-line remote install or from a clone
├── .github/workflows/                       CI (lint, tests on Linux/macOS/Windows, installers) and PyPI release
├── pyproject.toml                           package metadata and the only dependency list
├── scripts/
│   ├── setup_env.py                         installer core used by install.*
│   ├── axon_run.py                          run from a checkout without installing
│   ├── check_models.py                      live latency/health check across models
│   └── gen_docs.py                          regenerates the reference parts of the docs
├── src/axon/
│   ├── cli.py                               argument parsing, print mode, REPL, subcommands
│   ├── config.py · storage.py · platform.py settings, on-disk layout, OS/terminal layer
│   ├── agent/                               loop, prompt, context, memory, subagents, trace, worktrees
│   ├── providers/                           Anthropic + OpenAI-compatible clients, catalog, pricing, failover
│   ├── tools/                               built-in tools (files, search, shell, web, tasks, …)
│   ├── permissions/                         rules engine, path jail
│   ├── commands/                            slash-command registry and the built-in commands
│   ├── hooks/ · mcp/ · skills/              extension systems
│   ├── session/                             transcripts, checkpoints, cost ledger
│   ├── features/                            analytics, solver, planner, SDK, server, scaffolding, onboarding
│   └── ui/                                  renderer, markdown, input editor, pickers, theme
├── examples/                                ready-to-copy config, hooks, agents, commands, skills
├── docs/                                    architecture, configuration, commands, extending, Windows, testing
└── tests/                                   unit/integration suites and tests/e2e
```

## Documentation

| Document | Covers |
|---|---|
| [docs/architecture.md](https://github.com/gpr-27/axon/blob/main/docs/architecture.md) | Module map and the data flow of a single turn |
| [docs/configuration.md](https://github.com/gpr-27/axon/blob/main/docs/configuration.md) | Every setting, file location and precedence rule |
| [docs/commands.md](https://github.com/gpr-27/axon/blob/main/docs/commands.md) | Every slash command and CLI flag |
| [docs/extending.md](https://github.com/gpr-27/axon/blob/main/docs/extending.md) | Formats for hooks, skills, commands, agents, plugins, MCP and output styles |
| [docs/app.md](https://github.com/gpr-27/axon/blob/main/docs/app.md) | The browser app: how to start it and its security model (in development) |
| [docs/phone.md](https://github.com/gpr-27/axon/blob/main/docs/phone.md) | Phone access: how it works and what it does not protect against |
| [Axon in Chrome](https://github.com/gpr-27/axon/blob/main/src/axon/browser_extension/README.md) | The side panel: setup, site permissions, safety |
| [docs/marketplace.md](https://github.com/gpr-27/axon/blob/main/docs/marketplace.md) | Browsing and installing connectors, skills and plugins; the catalog format |
| [docs/windows.md](https://github.com/gpr-27/axon/blob/main/docs/windows.md) | PowerShell and cmd specifics, shells, troubleshooting |
| [docs/testing.md](https://github.com/gpr-27/axon/blob/main/docs/testing.md) | Running and writing tests |
| [CHANGELOG](https://github.com/gpr-27/axon/blob/main/src/axon/CHANGELOG.md) | Release notes (also shown by `/release-notes`) |

## Contributing

1. Fork the repository and create a branch.
2. Run `python -m pip install -e ".[dev]"`.
3. Make your change, adding tests next to the existing ones in `tests/`.
4. Run `ruff check src scripts tests` and the test suite. Both must pass.
5. If you changed commands, tools, providers or settings, run `python scripts/gen_docs.py` to
   refresh the generated reference sections. `--check` exits non-zero when they are stale.
6. Open a pull request that describes the change and how you verified it.

## License

No license file has been published yet, so all rights are reserved by the author until one is
added. Please open an issue if you would like to use Axon under specific terms.
