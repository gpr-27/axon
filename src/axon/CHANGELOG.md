# Changelog

## Unreleased

- Terminal: full screen is the default, and everything that happens is one block. It shows the command or file and the first rows of its output while it runs; a click opens the rest and closes it again. The wheel scrolls, dragging copies, a double-click copies a word. `/fullscreen off` goes back to plain scrolling. Inside tmux without mouse support Axon starts that way.
- Terminal: the prompt stays at the bottom, looks and works the same while Axon works or a command runs, and grows while you type. The `/`, `@` and history menus open under it at any time. A sent message is shown in full, a queued one stands above the prompt, and pictures, files and pasted blocks are chips you can delete as one.
- Terminal: under the prompt is a row for the main chat and one for each subagent, background command, monitor, MCP call and scheduled job. Click a row, or press `↓` and `Enter`, to watch it and write to it, then go back. A row leaves the moment its work ends.
- Terminal: at `normal` the turn and step headers, the reasons for a tool and the hand-off rows are gone; `/trace detailed` shows them. `compact` is one row per call.
- Tasks: the model keeps its task list with `TaskCreate`, `TaskUpdate`, `TaskGet` and `TaskList`, with owners and dependencies, shared with its subagents. The list is live under the spinner; `Ctrl+T` hides it. Hooks `TaskCreated` and `TaskCompleted` see each change.
- Background work: `/tasks` lists everything that runs and what ran earlier. An MCP call shows the progress its server reports, and after two minutes it goes on in the background.
- Models come from the provider: with a key set, every model list (terminal, setup, web page, Chrome panel) shows what the provider lists for that key. The built-in list is only used when the provider has no list or does not answer. A retired default model no longer makes a good key look refused, and saving a key loads its models at once.
- Prices: every list of models (terminal, setup, web page, Chrome panel) shows what each one costs. They come from the provider's own list when it has them, else from the public catalog models.dev, read at most once a day (nothing about you is sent; `AXON_NO_PRICING_SYNC=1` turns it off). Prices in your `config.toml` win.
- Terminal: `/` lists the commands of every day; typing a few letters still searches all of them, with skills and plugins.
- Removed: `/pricing` (and `/prices`), a fixed list of models you may have no key for. `/model` shows the prices of yours.
- `/usage` shows who used what in the chat: a row for the main chat, each subagent and Axon's own small calls (titles, suggestions) with model, calls, tools, tokens, time and cost, their total, and the tools each side used. It also works for a resumed chat, where the time was missing.
- Terminal: while you read further up, a button on the text says "Jump to bottom", "New output" or "1 new message"; a click on it, or `End`, goes there.
- Terminal: the wheel moves the full-screen view a row at a time, up to 60 times a second, instead of three rows at most 25 times.
- Terminal: the mouse selects in the prompt too: drag, a double-click for a word, a triple-click for the line. It is copied; Backspace deletes it, and typing or pasting replaces it. In inline mode the mouse is the prompt's only while something is typed there; the wheel or a press above gives it back to the terminal.
- Terminal: a new trace level (`/trace`, `Alt+L`, `/config`) redraws the chat on screen at once.
- Web page and phone: a new look. White and gray surfaces with soft edges (near-black in the dark), black main buttons, and colour only for what is live, chosen or a link. A new chat has its greeting, message box and starts together in the middle; pages use the whole width.
- Web page and phone: the menu is a list with icons; on a phone every view opens under the tabs, so you can go from Files to Agents or back to the chat with one tap, and a page is no longer hidden behind an open panel; Files and Changes open in a new chat too; Tasks has its own address (`#/tasks`); "Open on your phone" can make a code for any network.
- `/phone anywhere` opens Axon on a phone in any network, through your own Tailscale network; it says what to turn on when that is off.
- Web search: questions for news read the Google News feed; when DuckDuckGo blocks your computer, Google Search answers through your Gemini key, if you have one (Google: 5,000 searches a month free, then paid).
- When you ask for a word between tool calls, the model now says it after each one instead of all at the end. The `Git` row shows its arguments as you would type them.
- Fixed: Gemini's current models had no price of their own, so tokens read from the cache were counted at the full price.
- Fixed: Google's newer `AQ.` keys were not hidden in saved chats, logs and memory.
- Temporary files: each chat has a scratch folder (`$AXON_SCRATCH_DIR`) that needs no permission question. It is kept and deleted with the chat.
- `~/.axon` is written for you to read: `README.md` starts with your projects and chats, each chat has a `README.md` and a `chat.json` (what you asked, uploaded, what ran beside it, what was remembered, which files changed), every upload is listed in `attachments/index.json`, and `logs/background.log` has one line per start and end. Axon's own bookkeeping moved to `state/`. Restart Axon windows that were open during the update: an older one does not see your paired phones.
- Memory: `~/.axon/MEMORIES.md` and `/memory all` show everything Axon remembers in every project, with the day, who saved it and the chat it came from. `/memory` shows the text of the selected memory, and search the lines that match. Two rules typed in one line are two memories.
- Google: `/marketplace install google-workspace` sets up Gmail, Calendar, Drive, Docs, Sheets, Slides, Tasks, Chat and Contacts (or the ones you pick) with one OAuth client of your own, typed or as the path of its JSON file, and one sign-in. Each connector renews it by itself.
- Connectors: `/marketplace search` also looks in the public MCP registry. Those servers are marked as not checked by Axon; an install shows who published one, what it runs and which keys it wants, and asks first (`--yes` in a script).
- MCP: a server that needs your answer in the middle of a call, such as Google's before it sends a mail, asks on the screen and the call goes on. With `-p` the call stops and says why. A server that lists its tools for anyone but needs a sign-in to run them now says "Sign-in needed" and the command for it.
- Connectors in the web page and the Chrome panel: installing one shows the provider's steps and a form for its keys, `Sign in` opens the provider's page in a new tab, and connectors that can share a sign-in have one button for all of them.
- Web page: the plan, the subagents and everything that runs in the background stand first on the right, by name and with their progress. `/tasks` and the Tasks panel list the same and can stop each one.
- A connector that starts with the chat is no longer shown in the web page as one to reconnect.
- Permission questions show the call in words: a subagent by its task, a connector's call with every argument by its name. The same in the terminal, the web page and the Chrome panel. Before, a connector's call with a `path` showed only that path, and the web page cut a long text without saying so.
- Fixed: the first message after the web page started could fail with "failed to start agent: 'axon.skills'".
- `axon mcp tools`, `resources` and `prompts` connect to the server first when you run them in a shell. Removing a connector names the saved keys that stay.
- Chats are named after what you typed, not after an attached file.
- Fixed: a paste too large to send could not be opened by the model, a dot inside a name cut the title of a `#` note, the memories of a chat were listed with their file header, and `/library` showed no saved outputs, file history or task lists.
- Fixed: connectors that renewed their sign-in at the same moment could lose one, and a project's own files could name another address for a sign-in you made.
- Axon in Chrome: one command sets it up. `axon chrome`, or `/chrome` in a chat, prepares everything, starts Axon in the background and opens Chrome's extensions page with the folder to drag onto it. A page then says whether Axon answers. Later versions arrive by themselves.
- Axon in Chrome: a new panel with everything in it. Choose the provider, the model and its effort; add, check, replace or remove keys, or add a provider by its address; see usage and context, memory, saved details, connectors and skills, sites, activity and settings; type `/` for the commands. A message you write while Axon works is sent when it is done, or at once with "Send now".
- Web page: "Model and keys" lists the providers that are ready first, and can remove a saved key or a provider you added. Usage has a Today view. The vault is a clear form where keys can be saved, replaced, turned off and deleted. More, "Set up Axon in Chrome" does what `axon chrome` does.
- Web page: every question opens in the page's own window, with Cancel first, so Enter never deletes. A file you sent is shown by its name. The copy of your usage has a real preview.
- Web page and phone: a stopped or refused step says that it did not run, your own approval reads "Approved by you", the model menu and side panels say when they are loading, a new name of a chat shows in the list at once, and declining "Runs without asking" goes on to "Asks first".
- Phone: a paired phone keeps its link when phone access is turned off and on or the computer changes networks, also when the usual port was taken at first.
- Phone: a key can no longer be saved from a phone, and what only the computer may change says so. The `/phone` menu shows all three ways to connect.
- Fixed: after Axon changed a file of a local page and opened it again in Chrome, Chrome could show its saved copy from before the change. It is loaded fresh now, with its scripts and styles; "Reload" in the web page's preview loads the page fresh too.
- Fixed: with a provider address that has no saved name (from the environment or `config.toml`), `/model gpt-…`, `claude-…` or `gemini-…` moved the chat to OpenAI, Anthropic or Google. It stays at your address now; `openai/gpt-…` still goes to OpenAI. A forked chat, and one continued from a comparison, keep the provider of the chat they come from.
- Security: a key goes only to the address it was given for. This went wrong when you use an address of your own (a gateway, a proxy, a server on this computer): `openai/…` or `anthropic/…` without a key for that provider sent your address's key there, web search could send it to Google, and `haiku`, `sonnet`, `opus`, `--provider` or another provider in the Chrome panel sent that provider's key to your address. Two servers on one computer (`localhost:4000` and `localhost:8000`) no longer share a key either.
- Fixed: on OpenRouter, Groq and others whose models are called `openai/…`, `anthropic/…` or `google/…`, `/model` with such a name and the web page's model menu left your provider for that company, where you may have no key. A model on your provider's own list stays there now. `haiku`, `sonnet` and `opus` go to a provider that has them.
- Fixed: when several providers have a model, the first in Axon's own table was used, with or without a key: `/model opus` on OpenAI went to AgentRouter. Now it is the maker of the model, or another provider you have a key for.
- OpenRouter: the built-in models, shown when its list cannot be read, are current ones again, and a new setup starts with Claude Sonnet 5.5, which costs less than 4.5.
- A subagent that asks for `haiku`, `sonnet` or `opus` runs on the chat's own model when there is no key for that Claude model. It used to fail with a sign-in error.
- `axon --model gpt-5` brings its provider and key along, as `/model` does, and the provider in front of a name (`groq/…`, `mistral/…`, `gemini/…`) is the one that is asked. Both could end at the saved provider or at OpenRouter.
- Picking a model in `/model` no longer leaves a proxy you set for that provider, and the Chrome panel offers an address of your own that has no saved name, as the web page does.
- Fixed: after you deleted the chat you were in, its text was still sent to the model with your next message.
- Terminal: menus line up and no longer cut their text in the middle of a word, a filter starts on the entry with that name, and Esc just closes a menu. In setup a mistyped address is asked again, and "Get a key" opens the page where keys are made.
- Terminal: an answer follows the width of the window while it is written, and frames that a narrow window cut are whole again in a wider one. With `mouse_click_expand` the mouse still selects in the prompt.
- `/review`, `/security-review`, `/simplify`, `/diff`, `/commit` and `/pr` say so when the folder is not a git repository, instead of an error of git or a paid model call.
- Memory: "do not push" said for now is no longer kept as a rule for good.
- Starting: the web page, the phone page, the background service, Axon in Chrome and the sign-in of a connector no longer wait until the computer has looked up its own name. Where that is slow it took up to half a minute, and the background service gave up ("The daemon did not start").

## 0.35.2

- Terminal: code, file names and quoted paths use the Turn and Step colour instead of orange.

## 0.35.1

- Terminal: one colour rule. Turn and Step are sky blue; THINKING, TOOLS, ANSWER, subagents and the answer bar are pink. fourth-level headings are white instead of gray, and `\le`, `\ge`, `\ne` in math show as ≤, ≥, ≠.
- Web: the model menu has one tab per connected provider, like the terminal, and Gemini's models lose their `models/` prefix. The row under the message box stays on one line.
- Phone: the message box takes about half the height it did, and the Files tab is hidden on a phone that may not open files.
- The logo has its pink cell body and tips again, in the terminal and the web page.
- Windows: `/batch` and `/eval` keep the backslashes of a file path, agent version history no longer depends on line endings, and the check that keeps subagents out of your checkout reads backslash paths.

## 0.35.0

- Axon in Chrome: the panel is run by a background service, so a turn goes on when the panel is closed. It clicks by the words on a thing, opens hover menus, scrolls inside apps, goes to a time in a video and sees a picture of the tab with every message. It asks before buying, sending or deleting, and leaves sign-ins and CAPTCHAs to you.
- Web page: redesigned. A chat list, view tabs, live command output, queued messages above the box, drafts per chat, archive with undo, comments on diff lines, and a light and dark theme.
- Phone: follows the computer to another network, works on an IPv6-only hotspot, and Enter is a new line.
- Terminal: messages typed while Axon works are queued and saved, and can be edited, reordered or sent now. A running command shows its last lines. A usage limit with a known end offers to wait and go on.
- Dollar figures and turn totals are no longer shown after each turn. Set `usageSummary` to show them; `/cost` works as before.
- Memory: each message gets the saved facts that fit it. A changed fact replaces the old one, forgotten facts can be erased, and passwords and keys are kept out.
- Reliability: cut-off answers continue, tool calls from Gemini no longer fail with HTTP 400, settings mistakes are named with file and line, and a damaged chat file or a full disk no longer stops a session.
- Safety: subagents never get more rights than their parent, text from outside is marked and sending data out afterwards asks, and saved data is readable by you only.
- `axon projects` cleans up projects whose folder is gone, to a trash folder.

- Folder trust covers everything a project's own files ask for, not only programs: allow rules, extra folders, `allowed-tools`, settings, `env` and Axon's variables in `.env` have no effect until you trust the folder; deny and ask rules always count. Some settings are never a project's to set (sandbox off, proxies, provider addresses and keys, browser extension ids). A folder you have not trusted starts in `default` mode instead of `bypass`; `trust.fullAccessInUntrustedFolders` in `~/.axon/settings.json` restores the old start. `-p`, the SDK and the dashboard treat such a folder as untrusted and say so once; `trust.requireForNonInteractive: false` lets project hooks load there as before.
- Phone access is HTTPS only. Every phone is paired on its own: it shows six digits, the computer shows the same ones, and it works after somebody presses Allow there. Phones that were connected before have to pair again.
- Phones can be listed, renamed, limited and removed one by one, with `/phone devices`, `/phone can`, `/phone revoke`, or in the web page under More > Open on your phone.
- A phone can see, chat and answer waiting requests. Settings, terminals, saving files and the rest are refused unless you turn them on for that phone. Work sent from a phone runs in `default` mode, never bypass.
- Web page: each browser has to sign in once more after this update (`/open`). A copied cookie is no longer enough to use the page.
- Web page: files that decide what runs on this computer (git hooks, settings, shell start-up files) can no longer be saved from the page.

## 0.34.0

- Terminal, every step at `normal`: a subagent's steps are listed under that subagent even without the live monitor; retries during a fan-out are printed; the tool header names the rule that allowed a call ("allowed: rule Bash(git *)"); a cache miss says why; the goal check is shown. The `choose` line no longer repeats the narration above a batch, and the batch header says "one after another" when `parallel_tools` is 1.
- Web chat, every step at `normal`: each model call shows a Step line with what was sent (model, tokens by conversation, system and tools, messages, tools offered, effort) and what came back (tokens, cached, stop reason, cache hit or the cause of a miss). Every tool row shows what allowed it, MCP tools show their server, and hook and memory rows are visible.
- Web chat, subagents: a single subagent gets a lane too, lanes sit in the order the model asked for them, a queued subagent is marked, parallel tool rows keep the model's order, and reloading during a fan-out restores Tell and Stop.
- Subagents: the concurrency limit can no longer be exceeded by a burst of starts. A background subagent over the limit is queued and starts when a slot frees; "queued" shows in the monitor, `/subagents`, the terminal and the web lanes, and a queued subagent can be stopped. Step limits, retries and resumes inside a subagent show as they happen. A forked session keeps its subagent transcripts.
- Permissions and hooks: a hook manager failure on PreToolUse now asks (and denies when nobody can answer) instead of letting the tool run, and the error is shown. Input rewritten by a PermissionRequest hook is checked against the rules again. A prefix or glob Bash allow rule no longer covers a file reached through a symlink that leaves the workspace.
- Windows: critical-removal detection reads backslash paths and covers `Remove-Item`, `rd` and `del`; drive-letter paths work in permission rules; a cron time the platform cannot convert no longer raises.
- Read: on files over the in-memory limit the page now ends on a whole line and gives the exact offset to continue from. Before, the header could claim lines the page did not hold. Summaries for Read, Glob, WebFetch, WebSearch, Patch, Git and LSP say when output was cut short and by how much.
- MCP: startup prints one line per server (tool count, transport, or why it failed or needs sign-in). A server that exits gives its last error line as the reason, and a call made while a crashed server restarts waits up to 10 seconds. Tool events carry the server name and its time.
- Skills and plugins: a skill with broken frontmatter, a skill hidden by another of the same name, and a plugin with a broken manifest are listed with the reason instead of vanishing. A wrong ToolSearch name suggests the closest ones.
- Commands: `/model` refuses an unknown name and suggests close ones (`--force` overrides); `/resume` finds a session by title; `/compact` reports messages and tokens in and out, and says so when the summary was not smaller; `/cost calls N` shows that call; `/export` rejects an unknown format; a rewind that cannot be saved changes nothing and says so.
- Replies cut by a full context window that carry tool calls now get a true message and overflow recovery.
- Status bar: `ctx %` follows the current model's window and moves after `/compact` and `/clear`. The welcome box keeps its logo together at 60 columns.
- Web pages: Insights "Last 7 days" and the Usage "Tokens per day" chart no longer count cached tokens twice; costs use one format everywhere; the right-hand rail comes back after the window is narrowed and widened; Reconnect reports how it ended; `dontAsk` mode reads "Never asks".

## 0.33.0

- Web chat, subagents: a fan-out started from the terminal now reaches the page while it runs. Before, the page showed nothing until the whole batch finished.
- Web chat, subagents: two or more subagents in a turn are drawn as side-by-side lanes in the chat, with each one's model, running time, tokens, cost and every step as it happens. The lanes stay after the turn and come back after a reload.
- Terminal, subagents: a finished fan-out now lists each subagent's steps at `normal` trace, grouped under that subagent.
- Subagents: a fan-out over the concurrency limit now waits for a free slot (up to `AXON_SUBAGENT_QUEUE_WAIT` seconds, default 120) instead of failing. `/subtask` is no longer refused by the limit.
- Replies cut off by the output limit now continue, up to 3 times in a turn, and the parts are joined into one answer. Before, the turn stopped with half an answer.
- Permissions: Bash deny rules now catch `bash -c '...'`, `eval`, `/bin/rm`, `\\rm`, `'rm'`, `/usr/bin/env rm` and commands hidden by `$'...'` quoting. A `Read` deny also catches `bash -c 'cat .env'`.
- Permissions: a project config that writes one rule as a string (`deny = "Bash(rm *)"`) now gets that rule. Before, it was split into single letters and never applied.
- Permissions: bypass mode is no longer offered by Shift+Tab or `/mode` when it is disabled.
- Grep: the count summary now shows the true totals when the listed page is cut short.
- Sessions: `/branch` keeps images in tool results, and `/retry` no longer offers a failed prompt you rewound past.
- Commands: `/init --force` and `/prompt delete` now work from the web page; `/memory project`, `/memory repo` and `/model random` options work; `/config small_model none` clears the setting; `/config` rejects a bad `base_url` and explains a bad number; `/diff staged` outside a repo says so.
- Web, Context panel: the MCP row counts only loaded tools, and deferred tools read "if loaded". Web, Settings: the saved Permission mode now applies to new chats.

## 0.32.0

- Web chat, subagents: every Task card now shows its subagent live (each model call and tool call with time and cost, a running count, and the final state), and a "Fanned out" board lists all subagents running together with status and step count. Each running subagent has a message box (Tell) and Stop right in the chat. Before, the page dropped these step events and showed only "Waiting for the result...".
- Web chat, recordings: opening a saved chat shows, inside each Task card, a recording of that subagent: the task it was given, every step, and its final report, loaded when you open it, with a link to the full transcript. The roster now reports the exact Task call id for each subagent.
- Web chat, stalls: while a turn is quiet for 12 seconds the header says what it waits on (your answer, with a button that jumps to the card; the tool that is running; or the model) and for how long.
- Web chat, errors: a turn that stops on an unexpected error now shows that error on the page. Before, the page was told nothing and the answer just stopped.
- Web, Hooks panel: hooks are grouped by event and show each one's timeout, `if` condition, async flag and status message; an empty list now explains how to add a hook.
- Web, Connectors panel: an opened MCP server now shows its transport, scope, timeout, whether your organization manages it, and the command or URL it runs (secrets redacted).
- Web, Hooks panel: when hooks do not load (for example, a folder that is not trusted yet), the Hooks entry says "needs attention" and the panel shows the reason, such as "Run /trust to review and allow". Before, it only said "No hooks are configured."
- Web chat, parity with the terminal: the "think harder" effort boost and the goal-verification re-prompt now appear as plain notices instead of a raw JSON block, and a test fails if any new agent event has no handler on the page.

## 0.31.0

- New Context Inspector page in the web app (`#/context/<section>`): every row of the Context panel (and Permissions and Hooks) opens it, with a section list and usage bars, search over full text, collapsible cards with the exact text the model receives, syntax colour, Copy, a Raw/Rendered switch for Markdown, heat bars, sticky group headers, Pin and Drop on messages, and a phone layout. JSON strings in the Files viewer are now coloured as strings instead of comments.
- New `POST /api/insights/ctxinspect` for the web Context panel: every part of the context window (messages with full tool results and tool-call JSON, system prompt blocks, built-in and MCP tool schemas, MCP instructions, skills, agents, memory files with full contents, autocompact, free space) plus permissions (every rule with its source file) and hooks. Read-only, secrets masked, bodies capped at 200000 characters.
- The web app's dark and light themes are now true neutral grays (no purple tint, no magenta); the teal accent and the green, red and amber status colours stay. Anything that was magenta (a running mark, the current page dot, charts, code keywords) is now light gray or teal.
- The web chat keeps every step on screen after a turn finishes instead of folding to the answer: Thinking, each Tool call with its input, result and duration, Narration, then the Answer, each with its own label and icon, the same live and when you open an old chat. A new **Collapse steps** button hides or shows them all, remembered per browser. `compact` is no longer the default.
- The app was redesigned ("Conduction"): one type system, a calm chat where the answer is the focus, tool steps that fold to one line with the real command and output a click away, rebuilt Usage and Insights views, and a matching treatment on every section. Light and dark. First run opens with the Progress panel only. Answers use the interface font by default (serif stays an option; a saved serif setting resets once). Chat tab title and the Files and Changes panels update during a turn.
- A page attached to a terminal now shares one session with it. The terminal's main loop runs what the page sends, so a page turn no longer draws over the terminal's prompt, and a half-typed draft comes back afterwards. Opening a chat or folder on the page moves the terminal there; `/resume`, `/clear` and `/cd` in the terminal move the page. The folder chooser accepts a typed path.
- Tool calls in the terminal: `normal` stays the default, so every step is shown while Axon works and stays in the finished answer. A new quiet level, `compact`, is one row per tool with a short preview; pick it with `/trace compact`, `Alt+L` or `trace_level`.
- Keys, following Claude Code: **Ctrl+O opens the transcript** (Ctrl+F still does). The trace level moved to **Alt+L**, or **Ctrl+X** then **L** where the Option key does not send Alt (a Mac terminal needs "Option as Meta" turned on for Alt). In the transcript, `{` and `}` jump between prompts and `v` opens it in `$EDITOR`.
- Subagents in the terminal: a live list with `↑`/`↓`, `Enter` for a live transcript, typing to message that agent at its next step, `x` to stop, and resuming a finished agent by messaging it. `↓` at the idle prompt opens the list; `/tasks` adds shells; `/subagents send|stop|info|log <name|n>` and `/tasks send`. `/subagents <n>` opens the transcript on a terminal; the old mode is `/subagents chat <n>`.
- `/loop <prompt>` with no interval is self-paced: the model picks each delay with the new `ScheduleWakeup` tool, 1 minute to 1 hour, and `Esc` during the wait stops it. A bare `/loop` (or `/loop 15m`) runs `.axon/loop.md`, `.claude/loop.md`, the same in your home folder, or a built-in maintenance prompt; a bare `/loop` no longer lists loops or opens a menu, use `/loop list`. `/loop` also takes `1d` and a trailing `every 2 hours`, and `/loop clear the caches` is now a prompt, not a stop.
- New tools `CronCreate`, `CronList` and `CronDelete` let the model schedule prompts in the session: 5-field cron in local time, recurring or one-shot, at most 50, recurring ones expire after 7 days. They fire only between turns while the terminal is open, and always as plain text. `AXON_DISABLE_CRON=1` turns scheduling off. Loops and jobs now end with `/clear` and `/resume`; resuming a session restores its `CronCreate` jobs and fixed-interval loops that have not expired. `/loop 5m` now schedules a cron step: seconds round up to a minute, the minimum is 1 minute, and an interval like `7m` goes to the nearest step, which Axon names.
- **No** at a permission prompt without a comment now stops the turn and waits for you, in the terminal and the web page. With a comment the model carries on, as before.
- Status line: `refreshInterval` re-runs the command every N seconds while idle. Changed: without it the command no longer re-runs about twice a second at an idle prompt, only when the data it receives changes and each time the prompt opens.
- `vimInsertModeRemaps` maps a two-key INSERT-mode sequence to Esc, such as `{"jk": "<Esc>"}`. User settings only: a repository cannot set it.
- `Tab` at a permission prompt opens a comment field on Yes or No: the note goes to the model with your answer.
- Fixed: `AXON_ASCII=1` still drew the Unicode logo; a stopped subagent showed as "waiting" in the end-of-run table.

## 0.30.0

- Interface languages: English, Telugu and Hindi in Settings > Appearance, saved in the browser, with English fallback. The app
  frame is translated first (about 70% of the frame's strings by the coverage script, about 40% of all page strings); code, paths,
  tool output and model replies are not. "Reply in this language" (`replyLanguage`, off by default) adds one line to the system prompt.
  Terminal command descriptions stay English. Catalogs: `features/i18n/*.json`; coverage: `python -m axon.features.dash_js_i18n`.
- Accessibility pass over the app: skip link, landmarks, named controls, tab strip and file tree keyboard patterns, focus kept in and
  returned from dialogs and menus, turn state announced without reading every token, visible focus, 24 px hit targets, reduced
  motion, 200% zoom. A test fails on a button or field in the page scripts that has no accessible name.
- Chat actions: Copy, Edit and resend, Regenerate (optionally with another model), Bookmark and Branch from here on messages;
  Edit and Regenerate rewind the conversation (and, if you choose, the files, through checkpoints) after saying what is removed.
  `Ctrl/Cmd+F` finds text in the chat, collapsed tool rows included. Bookmarks are listed in Chat options and kept with the
  session (`/bookmark`, `/bookmarks`). One Export or share dialog writes Markdown, a standalone web page, PDF (by print) or JSON
  with secrets removed and counted, tool details optional; `/export html|pdf` and `--no-tools` in the terminal. The chat view no
  longer shows prompts a rewind removed, and the Share dialog no longer offers a gist upload.
- Saved prompts with `{{fields}}`: the `+` menu, `#` or `/prompt` in the message box open a list; a small form fills the fields
  (file fields offer the project's files) and fills the box. Global or per project, search, edit, delete, import and export as
  a file, a few removable starters. `/prompt` in the terminal uses the same prompts (menu, `save`, `delete`, `export`, `import`).
- Checkpoint timeline in the Changes panel: time, prompt, files and +/- counts per checkpoint, a diff per file, and Restore that
  names exactly which files change and can itself be undone. Files you edited outside Axon are conflicts and are never
  overwritten silently; `/rewind list`, `show <n>` and `restore <n>` in the terminal, and `/rewind <n>` and `/rewind to` now refuse
  to overwrite such files unless `--overwrite` is given.
- Compare models: Chat options > Compare models (or `/compare <model> <model> ... <prompt>`) asks two to four models the same
  question at once, read-only, with time, tokens and cost per column; costs are logged as `compare`.
- Cost estimate under the message box for expensive turns (threshold in Settings), quiet budget notices at 50%, 80% and 100%,
  daily and monthly project budgets (`/budget day|month`, Usage page) that stop new turns, and a today / week / month spending
  summary in Progress and `/usage`.
- Web app (`axon open`): a real local app with chat, files, a real terminal, sessions, usage, memory and settings.
  Each turn shows steps, tools, status, time and cost on an aligned timeline; live, reload and stored turns draw alike.
- Web app panels: Progress with the context breakdown and usage, Changes (`main → working tree`), Terminal, Browser and
  Files, stackable and resizable. Worktrees, connectors and a Create PR button that asks first.
- Web app controls: drag files, folders and images into chat, paste images, delete and restore chats, usage per project
  with CSV export, budgets, command result cards, and an Appearance tab with a serif response font.
- Streaming: replies render incrementally with paced text, follow only at the bottom, and resume after a reconnect.
- Extensions page: every action works from the page (approve, enable, reconnect, install, update, remove, trust),
  the Marketplace tab includes marketplaces you added, chats in the app connect MCP servers and ask for their input
  on the page, and a folder's hooks, plugins and servers wait for "Trust this folder". Installing or removing a
  plugin or marketplace item applies hooks and plugin servers in the running chat.
- Scheduled tasks: More > Tasks in the app and `/schedule` in the terminal run a prompt in a folder daily, weekly, at an
  interval or once, only while Axon is open. Read-only by default, a spending limit per run, one run at a time per task
  (also across two Axon windows), missed runs recorded and not replayed, each run saved as a session with its status, time
  and cost.
- Notifications: Settings > Preferences > Notifications (opt-in browser notifications, a "turns over N seconds"
  threshold, tab title flash, finished tasks). The terminal can ring the bell or send an OSC 9/777 notification
  (`/notify terminal ...`, off by default). Notification text never carries questions, errors or file contents.
- Terminal: `/diff` is a working-tree screen; `/worktree`, `/context` legend, `/mcp servers` and `/workbench`.
- Files: Read and the app share one reader for Word, Excel, PowerPoint, OpenDocument, RTF, EPUB, notebooks, SQLite,
  archives and binaries. `@file` mentions give readable text, and credential files are refused.
- Git tool: takes a repository folder through `path` or `-C`; permission checks see the same folder.
- Web app first run and orientation: a short skippable welcome when no model works (choose a provider, paste a key or use a
  local model, test it, pick a folder; reachable later from More), starter prompts in an empty chat taken from the real
  project, small "?" notes on Progress sections and pages, a Project overview at the top of Insights (also `/overview` in
  the terminal), and recent projects in the project name menu and `Cmd+K`.
- Large input: a message above `large_input_tokens` (default automatic: a quarter of the context window, at most
  100,000 tokens; below 0 sends everything) is saved to the session's `pastes/` folder and sent as its start and end
  plus the path. The prompt shows the size of a paste, a cost notice appears for input of 20,000 tokens or more, and a
  request a provider refuses as too large is shrunk and retried.
- Attachments: files dropped into the prompt are copied into the session at drop time and shown as `[File #N: name]`;
  `/files` (alias `/attachments`) lists them. Credential and system files are refused.
- Session lease: a session open in another live process asks whether to fork on resume; `-p` warns and continues.
- Titles: written by the session's own model and refreshed on turn 3 and then every `title_refresh_turns` turns (default 5,
  0 never). A session you resume keeps its title.
- Themes `axon` and `axon-light` (`/theme auto` follows the terminal background).
- `/sandbox on|off|status` runs Bash under an OS sandbox (macOS `sandbox-exec`, Linux `bwrap`): writes stay in the
  workspace, credential stores are unreadable, no network unless `sandbox.allowNetwork`. The shell guard still reads
  command text only; the sandbox is the stronger control.
- Folder trust: `/trust` reviews project hooks, plugins and MCP servers before they run from a new folder. `-p` and the SDK keep
  loading them unless `trust.requireForNonInteractive` is set.
- `/memory` has global, project and repo scopes and `move`, `restore`, `reindex`, `doctor`, `why`, `export` and `import`.
- New tools: `Monitor`, `Git`, `LSP` (and appended language-server errors after edits), `CheckpointList`,
  `CheckpointUndo`, `EnterPlanMode`. `Read` takes `pages` for PDFs and attaches images when the provider accepts them.
- New commands: `/review hunks`, `/trail`, `/timeline`, `/ctxmap` (a drop does not survive `/resume`), `/search`,
  `/ctxdiff`, `/whatif`, `/pin` and `/unpin`, `/receipts`, `/compact --last`, `/usage` as one tabbed screen.
  `/timeline` is no longer an alias of `/history`.
- Marketplace: list and search sort (`--sort`) and show update and per-turn token cost for skills; skills install as
  whole folders with a file list and update with a diff; your own plugin and skill sources
  (`/marketplace add <git url | owner/repo | path>`, `sources`, `refresh`); catalog entries pinned to commits.
- Browser app (in development, not finished): `axon open` or `/open` serves a local app on 127.0.0.1 with chat, files,
  shell, terminal, usage and settings. The Terminal tab is a full shell on the computer. Assets are built in; nothing is
  loaded from the network. See docs/app.md.

## 0.29.1

BizNeuro as a built-in provider
- `/provider` lists BizNeuro (RouteNeuro gateway) with 25 models and their prices. Tools go through the prompt, because the
  gateway drops the `tools` field. Set `BZN_API_KEY` (or use `/keys`) to sign in.

## 0.29.0

Smaller prompts, live status, next-prompt suggestions and calmer input
- Prompt size: MCP tools are deferred behind ToolSearch as servers connect (also late ones), with a 15k-token
  cap on what stays loaded; the system prompt no longer lists every tool a second time; deferred names are grouped
  by server. A request with many MCP servers drops from about 217k to about 13k input tokens. `/tools` still lists
  and describes deferred tools.
- Context limit: the default is now "auto", the model's full window (up to 1M), and follows model switches.
- Live status while a turn runs: a "Now" line (waiting for the gateway, running a tool, retrying after 429,
  compacting, waiting for you) with state-based tips, and short explainers above AskUserQuestion and approval
  prompts. `liveStatus: false` turns it off.
- Prompt suggestions: after an answer a small model proposes your next message as ghost text (Tab accepts);
  `/suggestions on|off`.
- Chat titles: written by the model by default (small model if set, else the current one); `/retitle all` renames
  past chats still named after their first words.
- History: one prompt history per project root (a git repo in your home folder is not a project), a
  `History 90/100` counter while browsing with the arrow keys, and pasted text recalled as its chip.
- Pasting: a long paste is read to its end marker across 64 KB chunks, so it can no longer split into queued
  messages; an echoed paste shows its first and last 3 lines.
- Esc: waits are sliced (retry back-off, hooks, web tools, MCP calls, subagents, compaction), so Esc stops a turn
  within about a second; an interrupted turn still prints its usage summary.
- Skills: `disableClaudeSkills` stops Axon reading `~/.claude/skills`; `~/.axon/skills` is Axon's own folder.
- Marketplace: AWS MCP Server (OAuth and AWS CLI sign-in), AWS Documentation, Gmail, Google Calendar, Drive,
  Docs, Sheets, Slides, Slack, TextToQuant and Wispr Flow (47 connectors).
- MCP sign-in page in the browser is branded and escapes provider text.
- Tests can no longer open a browser (`BROWSER=true`, `webbrowser.open*` stubbed).

## 0.28.1

Every tool call explains its decision (no extra model calls)
- Each call shows who chose it (model, provider, step, call N of M, tools offered, "via prompt tools" when the
  endpoint has no native tool calling), why (the model's own sentence about that call, labelled "model said",
  "model thought" or "Axon's note"), what it will do in plain words, why it was allowed, and which step receives
  its result. The step that wrote the final answer is named.
- The reason picker no longer splits at ":" or reuses one intro sentence for every call.
- The same explanation appears in restored sessions, the transcript viewer and `/inspect`.

## 0.28.0

Marketplace, automatic control, custom gateways and fixes
- Marketplace: `/marketplace` (`/connectors`, `/store`, `axon marketplace`) with Connectors, Skills and Plugins,
  Yours and Discover views, a verified catalog of free connectors, install with health check and rollback,
  per-tool allow/ask/deny, scope, keys, logs, export/import, a skill creator and a plugin creator.
- Automatic control (off by default, `/marketplace auto on`): background MCP connect with retry and reconnect,
  auto-disable after repeated failures, skills added by prompt triggers, connector suggestions per project and
  update checks that only report. `/marketplace status` shows everything in one table.
- Custom gateways: `native_tools = false` puts tools in the prompt for endpoints that drop the `tools` field;
  `/endpoint test` detects it. `[pricing.<provider>."<model>"]` sets prices and context sizes;
  `/endpoint models <name> import` imports an endpoint's model list. Token usage is estimated when a gateway
  streams none.
- Switching provider moves provider, URL and key together; every model (hooks, titles, compaction, subagents,
  fallbacks) is sent to its own provider; `--base-url` keeps your key for a proxy URL.
- Fixes: replayed thinking blocks no longer cause HTTP 400; Esc works while a gateway is silent; long pastes stay
  one paste; ten agent-loop fixes (retry, tool results, cancel, subagent hooks, worktree merge, memory writes).
- Storage: `/storage` shows the `~/.axon` tree with sizes and leftovers; new `logs/`, `cache/`, `state/`; secret
  files are owner-only.

## 0.27.7

MCP matches Claude Code's terminal CLI
- Transports and config: WebSocket servers (`"type": "ws"`, header-only auth, 16 MiB message cap), `streamable-http`
  type alias, `alwaysLoad`, `headersHelper` and `oauth` fields; `"type": "sdk"` entries are skipped with a
  message. Stdio servers get `AXON_PROJECT_DIR` / `CLAUDE_PROJECT_DIR`. Credential variables (provider keys,
  `AWS_*`, proxies, `NPM_TOKEN`, ...) read as empty in a remote server's `url` / `headers`. Warnings for hidden
  whitespace and for one name defined with different endpoints in several scopes; a plugin server that
  duplicates one of yours counts once.
- OAuth 2.0 for HTTP and SSE servers: `axon mcp login <name> [--no-browser]`, `axon mcp logout <name>`,
  `/mcp login|logout`, discovery (RFC 9728 / 8414, `authServerMetadataUrl`), PKCE, Dynamic Client Registration or
  `--client-id` / `--client-secret` (`MCP_CLIENT_SECRET`) / `--callback-port`, `oauth.scopes` (+ `offline_access`),
  automatic refresh and a refresh-and-retry on 401, manual paste of the redirect URL without a browser. Tokens
  live in `~/.axon/mcp-auth.json` (0600) and are deleted by `remove`. A server that needs sign-in shows
  `Needs authentication`; a rejected configured `Authorization` header is a failure, not a sign-in request.
- `headersHelper` runs on connect and after a 401/403 (10 s, scrubbed environment for project and plugin helpers).
- New commands: `axon mcp get <name>`, `axon mcp serve` (Axon's tools as an MCP server over stdio),
  `axon mcp reset-project-choices`, `axon mcp add-from-claude-desktop`, `/mcp reconnect all`,
  `/mcp approve|reject`. `axon mcp list` now health-checks every server (Connected / Needs authentication /
  Failed) and leaves no processes behind. `add` refuses invalid or duplicate names, takes several `--env` pairs,
  and `remove` of a name defined in several scopes needs `--scope`. `/server:prompt` runs an MCP prompt too.
- Project `.mcp.json` servers need your approval in an interactive session (`axon -p` and SDK runs still load
  them); answers are remembered per project, `enabledMcpjsonServers` / `disabledMcpjsonServers` /
  `enableAllProjectMcpServers` in your own settings decide without a prompt, and `/mcp disable` on a project
  server no longer edits the shared file.
- Managed control: `managed-mcp.json` (exclusive), `managedMcpServers`, `allowedMcpServers` /
  `deniedMcpServers` (`serverUrl` wildcards, `serverCommand`, `serverName`), `allowManagedMcpServersOnly`; the
  lists are re-checked whenever a server starts.
- Limits: `MCP_TIMEOUT`, `MCP_TOOL_TIMEOUT`, per-server `timeout` as a hard wall-clock limit, an idle timeout
  that progress notifications keep alive (`CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT`), `MAX_MCP_OUTPUT_TOKENS` with
  results saved to a file in the session's `outputs` folder, `anthropic/maxResultSizeChars`, error-text
  truncation, images saved as files, description caps (`CLAUDE_CODE_MAX_MCP_DESCRIPTION_LENGTH`).
- Resilience: dropped remote servers reconnect (5 attempts, exponential backoff), first HTTP/SSE connections and
  discovery requests retry transient errors, idempotent calls are repeated once after a closed connection,
  a failed `list_changed` refresh keeps the previous tools.
- Tool search: `ENABLE_TOOL_SEARCH=auto|auto:N`, `alwaysLoad` per server and per tool, `ToolSearch` waits for
  connecting servers and names the ones that failed; root-level `anyOf`/`oneOf`/`allOf` schemas are flattened,
  tools the API would reject are left out (listed by `/mcp tools`), `anthropic/requiresUserInteraction` forces a
  prompt in every permission mode, server `instructions` reach the system prompt, MCP Apps UI resources are hidden.
- Elicitation dialogs (form and URL mode) in the REPL; `roots/list` includes the `--add-dir` directories.
- Not implemented: claude.ai connectors, MCP tasks / protocol revision 2026-07-28, the discovery cache,
  automatic backgrounding of long MCP calls, `--channels`.

One folder per chat session
- `~/.axon/projects/<key>/sessions/<session-id>/` now holds everything of a session and nothing of it is
  written anywhere else: `session.jsonl`, `subagents/<n>.jsonl` (was `<id>_sub_<n>.jsonl`, with
  `<n>.trace.jsonl`), `screen.log`, `trace.jsonl`, `outputs/` (full tool outputs and background shell logs),
  `checkpoints/` (`/rewind`), `images/`, `pastes/`, `todos.json`, `exports/` and `debug.log`. The project
  keeps `project.json`, `README.md`, `activity.jsonl`, `memory/`, `plans/`, `trash/` and `tips.json`.
  The old project-level `traces/`, `outputs/`, `checkpoints/`, `todos/`, `screen/`, `exports/`, `pastes/`,
  `images/` and `debug/` folders are no longer written. Pasted images and large pastes attach to the active
  session (`sessions/_unattached/` when there is none); the `--debug` log moves into the session folder
  once the session is known.
- Older sessions are still listed, resumed, exported and deleted. A session's files are moved (never
  copied) into its folder when it is opened, and for the whole project at startup. The move is idempotent,
  never overwrites (a clashing file is parked in `<session>/legacy/`), and old transcripts that point at a
  moved full-output file still resolve it. Images and pastes of the old layout carry no session id and stay.
- `/delete` and `/restore` move the whole session folder, `cleanup_period_days` prunes whole folders,
  `/stats`, `axon report` and the session counts read the new layout.

Skills, commands, plugins and output styles match Claude Code's terminal CLI
- Skill frontmatter: `background`, `hooks` (nested YAML; registered when the skill runs and kept for the
  session), `shell`, `metadata`, `license`, `compatibility`; booleans accept yes/no/on/off/1/0;
  `allowed-tools` may be space separated (`Bash(git add *) Read`); the description falls back to the first line;
  `context: fork` + `agent` now actually run the skill as a subagent (background unless `background: false`);
  `effort` and `disallowed-tools` apply for the skill's turn; names with control / zero-width / `<>` characters
  and folders named `synced` / `anthropic-skills*` are refused; frontmatter must start on line 1.
- Arguments: `$ARGUMENTS[N]` and `$N` are **0-based** (`$0` is the first argument; this changes the old
  1-based `$1`), `\$1` escapes, an unfilled indexed placeholder stays as written, and argument text is never
  re-scanned. New variables `${CLAUDE_SKILL_DIR}`, `${CLAUDE_PROJECT_DIR}`, `${CLAUDE_SESSION_ID}`,
  `${CLAUDE_EFFORT}`, `${CLAUDE_PLUGIN_ROOT}`, `${CLAUDE_PLUGIN_DATA}` and `${user_config.KEY}` (AXON_ spellings
  too), also inside `allowed-tools` rules.
- Shell injection: `!` must start a line or follow whitespace, fenced ```` ```! ```` blocks, stderr merged, 2 minute
  timeout, a failing / refused command aborts the whole invocation (exit 1 from grep/rg/diff/find/test is a
  result), typed arguments can never run as a command, `disableSkillShellExecution` setting.
- Discovery: parent directories up to the repository root, nested `.claude/skills` loaded when a file below
  is touched, personal skills beat project skills, skills beat same-named command files, plugin skills are
  namespaced `/<plugin>:<skill>`, `/add-dir` skills (prefixed on a clash), symlinked folders, live reload of
  `SKILL.md` changes without a restart, `skillOverrides`, `disableBundledSkills`, `skillListingMaxDescChars`
  (description + when_to_use capped at 1,536 characters).
- Typing several skills at the start of a message runs them in one turn. New bundled skills: `/batch`,
  `/update-config`, `/fewer-permission-prompts`, `/run`, `/run-skill-generator`.
- Custom commands accept the skill fields (`arguments`, `effort`, `context: fork`, `disallowed-tools`, ...).
- Plugins: manifest optional, `.claude-plugin/plugin.json` preferred, `displayName`, `defaultEnabled`,
  `dependencies`, `userConfig` (`/plugin configure`, `${user_config.KEY}`, sensitive values kept out of
  prompts), `skills` / `commands` (paths or object map) / `agents` / `outputStyles` / `hooks` / `mcpServers`
  manifest keys in every Claude Code form, a single `SKILL.md` at the plugin root, `${CLAUDE_PLUGIN_DATA}`.
- Marketplaces: `/plugin marketplace add|list|update|remove` (GitHub, git URL, local path, hosted JSON),
  `/plugin discover`, `/plugin install name@marketplace --scope user|project|local` (or `--marketplace
  <source>`), `/plugin update|uninstall|info|configure`, enable/disable honouring dependencies,
  `enabledPlugins` written per scope, and `/plugin validate <plugin|marketplace|skills dir>`.
- Output styles: new `proactive` style, a Claude-Code-accurate `concise`, `keep-coding-instructions` defaults to
  false for custom styles, plugin `force-for-plugin` and `outputStyles` paths, `~/.claude/output-styles`, and
  project styles from every directory up to the repository root (nearest wins).
- Memory: `~/.claude/CLAUDE.md` and `~/.claude/rules/**` are loaded as user instructions.

Hooks match Claude Code's terminal CLI
- Matchers follow Claude Code: `*`/empty match all, letters, digits, `_`, `-`, spaces, `,` and `|` are an exact
  list (`Edit|Write`, `Edit, Write`), anything else is an unanchored regular expression (`mcp__memory__.*`).
  New matcher fields for `Setup`, `UserPromptExpansion`, `PreModelSwitch`/`PostModelSwitch`, `ConfigChange`,
  `DirectoryAdded`, `FileChanged` and the elicitation events; `TaskCreated`/`TaskCompleted` take no matcher.
- Handler `if` conditions in permission-rule syntax (`Bash(git *)`, `Edit(*.ts)`) on tool events.
- New handler types: `prompt` and `agent` (a model call answering `{"ok": ...}`, with `continueOnBlock`,
  `impossible` and `$ARGUMENTS`) and `mcp_tool` (`${tool_input.file_path}` substitution). `command` hooks take
  `args` (exec form, no shell, `${CLAUDE_PROJECT_DIR}` / `${CLAUDE_PLUGIN_ROOT}` / `${CLAUDE_PLUGIN_DATA}`),
  `shell`, `asyncRewake`, `statusMessage`, `once` and `onFailure: "block"`.
- Matching hooks of an event now run in parallel; defaults are 600 s (30 s for `UserPromptSubmit` and the
  model-switch events, 30 s prompt, 60 s agent, 10 s `MessageDisplay`, 1.5 s `SessionEnd`).
- Exit codes and output follow the Claude Code tables: exit 2 blocks only on events that can block (and is
  ignored by `PermissionRequest`); invalid or ill-typed JSON is a non-blocking error; valid JSON with another
  exit code still applies; HTTP hooks need a 2xx JSON object or empty body; `allowedHttpHookUrls` and
  `httpHookAllowedEnvVars` are honored; identical handlers across settings files run once;
  `disableAllHooks` follows file precedence.
- New output fields: `updatedToolOutput`, `permissionDecision: "defer"` (precedence deny > defer > ask > allow),
  `updatedInput` now replaces the whole input, `PermissionRequest` `updatedPermissions` / `interrupt`,
  `terminalSequence` (OSC/BEL allowlist), `sessionTitle`, `reloadSkills`, `suppressOriginalPrompt`,
  `additionalContext` on `PreToolUse`/`PostToolBatch`/`Stop`, `continue: false` on `PostToolUse`/`PostToolBatch`,
  `systemMessage` as a hook warning, and a 10,000 character cap with file + preview.
- Input fields: `prompt_id`, `tool_use_id`, `duration_ms`, `is_interrupt`, `compact_summary`, `model`
  (`SessionStart`), `agent_type`, StopFailure error types (`rate_limit`, `overloaded`, ...).
- `Stop` hooks can keep the turn going with `additionalContext`, up to 8 times in a row
  (`CLAUDE_CODE_STOP_HOOK_BLOCK_CAP`).
- Background (`async`) hooks deliver their output on the next turn or tool result.
- `CLAUDE_ENV_FILE` for `SessionStart`/`CwdChanged` hooks: exported variables reach later Bash commands.
- New events accepted and fired: `UserPromptExpansion` (custom commands), `PreModelSwitch`/`PostModelSwitch`
  (`/model`), `WorktreeCreate` (replaces git for `--worktree`; `WorktreeRemove` helper). `Setup`,
  `MessageDisplay`, `TeammateIdle`, `ConfigChange`, `FileChanged`, `Elicitation`, `ElicitationResult` load from
  Claude Code settings; Axon has nothing that fires them yet.
- `/hooks` shows each hook's origin, `/hooks <n>` its full definition, `/hooks <Event>`, `/hooks events`,
  `/hooks reload`. `HookManager.add_scoped` / `remove_scoped` register hooks for a skill or subagent run.

Subagents match Claude Code's terminal CLI
- Agent files read every frontmatter field: `permissionMode`, `skills` (preloaded), `mcpServers` (inline servers
  live for one run), `hooks` (scoped to the agent), `memory` (`user`/`project`/`local` notes directory with
  `MEMORY.md` in the prompt), `background`, `effort`, `isolation: worktree`, `color`, `initialPrompt`,
  `omitClaudeMd`, plus nested YAML (hooks, mcpServers, block scalars). Files Claude Code skips (no name, bad name,
  no description, broken YAML) are skipped and listed by `/agents check`; unknown fields are reported.
- Agent folders are scanned recursively and from the repository root down to the workspace (closest wins), also
  for `--add-dir` directories; names compare case-insensitively so a user `Explore` replaces the built-in.
  `--agents` accepts every field and a JSON file path.
- `Agent` is the Task tool's Claude Code name: `tools: Agent(worker, researcher)` limits what an `--agent` main
  session may start; `Agent(Explore)` in deny rules or `--disallowedTools` blocks one type; `mcp__server` /
  `mcp__*` work in `tools` and `disallowedTools`; an agent whose tools all fail to resolve does not launch.
- Task call options: `run_in_background` (report arrives later as a message), `name`, `model`, `isolation`,
  `effort`, and `subagent_type: "fork"` (inherits the conversation, runs in the background).
- New `SendMessage` tool: steer a running subagent, resume a finished one with its full history, or message
  `main` / a sibling from inside a subagent. Subagents you stopped are not resumed.
- Worktree-isolated subagents keep their worktree and branch when their edits cannot be applied back, instead
  of deleting them.
- Explore and Plan start without CLAUDE.md and the git snapshot; at most 20 subagents run at once; reports are
  scanned for text imitating harness output; `AXON_SUBAGENT_MODEL` sets the default subagent model.
- `@agent-<name>` mentions make the model delegate to that subagent; `axon agents [--json]` lists definitions;
  `--agent` also applies `permissionMode`, `effort`, `initialPrompt`, skills, memory and hooks.

## 0.27.6

Parallel subagents are clear and correct
- Subagents are numbered in the order the model asked for them, not in the order their threads happened to start.
- A failed subagent is shown as failed everywhere: its card says `Failed` with the reason (for example
  `HTTP 400 Bad Request`), the summary counts it as failed rather than done, and the live view shows the reason.
  Previously the card said `Completed` and the body was the parent's retry advice.
- The summary is one aligned table (number, subagent and type, status, steps, time, tokens) instead of a box
  with uneven rows. Every `Task` call shows its agent type, and its routine "allowed by delegation" line is hidden.
- The live view (0 overview, 1-9 one subagent, Q queue) shows what each subagent was asked, its model and its
  failure reason. Subagent steps are labelled with their number, so two subagents' steps can be told apart.
- While the live view is drawn, output from the subagents is held and printed after it closes, so the view no
  longer leaves stacked copies or stray lines in the transcript.
- `/subagents` marks a restored failed subagent as failed and shows its reason when it is opened.

Subagents finish on AgentRouter
- AgentRouter's `HTTP 500 Upstream rejected the request as invalid` is intermittent: the same request failed on
  20-70% of attempts and passed on others, more often as the conversation grew. It was retried only twice, so a
  long subagent almost always lost one call and died. On AgentRouter it is now retried up to 8 times (other
  providers keep the short budget, since there the request really is malformed). In a 5-subagent test run 53 of
  123 requests were rejected and all five subagents finished; before, three of five failed.
- A subagent whose model call still fails resumes from where it stopped (its tool results are kept), up to twice.
  If it gives up, the parent gets the reason plus the tool calls that already ran, so it can retry or finish the
  work without redoing it.
- Read-only subagents (explore, plan) are listed as having no shell, so the model no longer asks them to run
  `git diff`, which made them waste steps hunting for a Bash tool.

Subagent and plan views
- Live view: a header with running/done/failed counts, tokens, wall time and a progress strip; tabs that always
  show number and status and shorten titles to fit; one block per subagent with steps, time, tool calls, tokens,
  retries and resumes, and what it is doing right now; a failed subagent's full reason. Opening a subagent shows
  what it was asked and a timeline of its steps, tool calls, results, thinking, retries and resumes.
- Summary table: full titles, type column, the full failure reason under the row, and a line with tool calls,
  retries and resumes. Result cards say `Subagent #n · title · status`, list the progress made before a failure,
  and carry the run time in the card border (no more `└ ┌` double corner).
- Plans (TodoWrite) show every item, numbered, with a progress bar; the item in progress is highlighted, done
  items are struck through, and long items wrap instead of being cut.
- After a fan-out the timeline shows the summary of that batch only (earlier subagents are no longer repeated),
  then each Task card in the order the model asked for them. Each subagent's own LLM and tool calls are no
  longer replayed into the main timeline (they were already in the live view); `/subagents <n>` and the
  `detailed` trace level still show them, labelled `subagent #n (type)`.
- Notes typed during a run say they go to the main agent and run after the subagents; the confirmation and the
  result of `/q` commands appear inside the live view instead of stacking lines above it.
- Steps read `step 12 · limit 25` while a subagent runs and `2 steps` once it finished (no half-empty bar).

Images
- SVG files are no longer attached as images (providers cannot decode them), and paths in a subagent's prompt,
  which the model writes, are never turned into image attachments. A subagent asked to read `docs/assets/*.svg`
  failed every call with `fail to decode image config(webp)`.
- An image the provider cannot decode is reported as such and not retried (it said "temporarily unavailable").

Subagent step limit
- A subagent is told three steps before its step limit to wrap up, and at the limit it makes one last call to
  write its report (what it found, what it did, what is left) instead of being cut off with nothing. The parent
  gets that report plus the tool calls that already ran. The main agent gets the warning too; `--max-turns N`
  still makes exactly N calls.
- The Task tool takes `max_steps` (default 25, or `maxTurns` from the agent's definition), capped by
  `max_iterations`. `maxTurns` was not capped before.
- Step-limit cards say `⚠ Step limit` (they said `Completed`).

Tool calls are drawn the same way for every tool
- Input: `● Name  target`, then every other argument as an aligned `key  value` row, typed and wrapped (not
  dropped, not raw JSON). Bash shows `$ command` with multi-line commands kept readable and its own
  description as the purpose; MCP tools read `server › tool`.
- Output: one summary row (`✓ exit 0` / `✗ exit 1`, test bar, line counts, size, `in <cwd>` when it is not the
  workspace), then the body: JSON pretty-printed with its shape, code highlighted, errors first in full behind
  a `▎` bar, `(no output)` when empty. /inspect, restored sessions and the redraw after a resize use the same
  rows as the live view.

Connecting to a provider
- After the API key, Axon lists the models that key can use (the provider's own `/models`, chat models only),
  you pick one, and the key is checked with that model before it is saved. A model the key cannot use lets you
  pick again; a rejected key stops before the list; Esc cancels. Groq's preset lists its current models
  (`openai/gpt-oss-120b`, `openai/gpt-oss-20b`, `qwen/qwen3.8-27b`); it failed with "model
  llama-3.3-70b-versatile does not exist".
- The key check retries server errors (AgentRouter's intermittent 500) and treats a 429 as a working key.
- `~/.axon/.env` values ignore a trailing `# comment` and a UTF-8 BOM.

Reliability
- Every retryable AgentRouter 5xx gets the 8-retry budget (529 overload still fails over quickly). A 5xx asking for
  `reasoning_content` is repaired at once instead of retried.
- Stream errors inside an HTTP 200 (Anthropic `overloaded_error`, an OpenAI-format error chunk) are retried when
  nothing was shown yet and reported with their real status, not "HTTP 200".
- Orphaned or duplicate tool results no longer make the Anthropic API reject the request.
- An interrupted fan-out stops its subagents (they kept running in the background); a cancel arriving as a
  subagent finished could crash the turn.
- Automatic compaction is saved to the session, so a resumed session replays the compacted history.

Permissions and tools
- Patch is checked against the paths inside the diff: it could write outside the workspace in acceptEdits mode,
  and Edit deny rules did not apply to it. Plan mode asks before reading outside the workspace; Glob with an
  absolute or `../` pattern asks too. "Always allow" sticks for compound commands with glob characters.
- Patch: creating a file that exists is refused (it prepended), renames with changes work, `-U0` insertions land
  on the right line.
- Bash keeps `SSH_AUTH_SOCK` and git identity variables, keeps lines ending in `\r`, names the signal that killed
  a command, and says when a failing command printed nothing.
- Edit says when a file had to be converted to UTF-8; CodeSearch reads files with a BOM; Grep without ripgrep no
  longer hangs on a FIFO; temp files of parallel writes no longer collide.

Commands, sessions, hooks, MCP
- `/inspect`, `/explain`, `/debug` and `/bug` find saved traces after a resume; `/help <word>` searches commands;
  `/tools <name>` handles MCP schemas with list types; `/endpoint set` needs an unambiguous provider name;
  `/memory edit project` opens AXON.md; `/test -k "a and b"` keeps the quotes; `/config compact_at 85%` works;
  `/agents delete` and `/skills delete` keep a library copy first.
- `/compact` usage counts in a resumed session's cost; `/rewind` timestamps skip tool results; branch names with
  `/` are kept whole.
- Skill arguments are substituted in one pass (`$5` in an argument was eaten); frontmatter with a BOM is read;
  hooks accept snake_case event names; MCP `${VAR}` may refer to the server's own `env`, and one malformed server
  entry no longer stops all MCP servers from loading.

Terminal and input
- Enter on an empty line in the live subagent view, or a non-ASCII digit there or in pickers and vim mode, no
  longer crashes; long input with wide characters keeps the typing end visible.
- A window resize keeps paste chips and the cursor; forward-delete removes a whole paste chip.
- Print mode with `--output-format json|stream-json` prints JSON for an empty prompt or Ctrl+C, and `-c -p` no
  longer replays the conversation first. Ctrl+C during `!cmd` keeps the output captured so far.

Features and docs
- `/git` status shows renamed files by their new name; `/changes` in a repo without commits marks new files
  added; `/fix` no longer resends `/verify` failures it already handled; `/autofix` works from a subfolder and
  updates what `/fix` reads; `/verify` skips the Windows Store python stub; `/plan-resume` gives each step its
  retries again; `axon setup --provider X` keeps the configured mode and trace level.
- Docs corrected against the code (write-tool references, bypass mode and outside paths, the Bash output cap, test
  counts, `/stats`, `axon setup`), and the subagent docs cover step limits, resumes and read-only agents.

## 0.27.5

Restored sessions show what the live view showed
- A restored step is drawn the same as it was live: the header with the provider and "reads N messages (~tokens)",
  the "includes N tool results from step K" line, and "thought for X.Xs" after each thinking block.
- These facts are saved with each LLM call from now on. Sessions recorded before this release keep their
  messages, tool calls and outputs, but not those numbers, because they were never saved.

## 0.27.4

Every file change is shown
- Write always shows what changed. Overwriting a file draws a coloured diff with `+added −removed`, including
  full rewrites (these used to fall back to a plain listing of the new file with no counts). A new file is drawn
  as green additions with `+N` in its header.
- Files changed by shell commands are tracked. Around each Bash command Axon snapshots the workspace and then
  lists every file the command created, modified, renamed or deleted (`✚ Created`, `⟳ Modified`, `➜ Renamed`,
  `✖ Deleted`) with line counts, followed by each file's diff. Files in git-ignored folders are included;
  dependency and cache folders (`node_modules`, `.venv`, `dist`, …) are skipped, and the contents of secret files
  such as `.env` or `*.pem` are never shown, only that they changed.
- The model sees a one-line summary of those changes, and restored sessions and `/inspect` show the counts too.

Windows
- Hooks run under PowerShell: a quoted command path is invoked, and a hook's exit code (2 blocks) is kept.
- Esc and Ctrl+C stop a streaming response on Windows.
- An interrupt between a tool call and its result no longer leaves the conversation invalid.
- An edit made outside Axon within the same modification-time tick is detected (file size is compared too).

Wording
- Axon is described as "the AI coding agent that shows its work".

## 0.27.3

Everything is saved, and can be shown again
- New `/library` (alias `/saved`) and `axon library [section] [--json]`: one view of everything stored for a
  project: sessions, subagent runs with their full reports, skills and their runs, agents, custom commands,
  memory, hook runs, plans, todos, file history, full tool outputs and model calls.
- Skill runs (typed `/name` or called by the model), subagent results (type, prompt, status, final report,
  tokens, cost, time), hook runs, custom command and MCP prompt runs, and plans are now written to the session
  transcript and the activity journal. `/resume` and `/history` show them inline; `/activity` has the new kinds
  `skill`, `subagent`, `hook`, `custom_command`, `plan` and `saved`.
- Every version of every skill, agent, command, memory, rule, prompt and `AXON.md` is copied to
  `~/.axon/projects/<project>/library/`, whether it was created by a command, written by the model or edited by
  hand (picked up at startup and by `/library`). Deleting a memory keeps its last version.
- Approved plans (ExitPlanMode) are saved as Markdown in the project's `plans/` folder.

Install
- README and Windows guide: install from PyPI with `uv tool install axon-terminal`, `pipx install axon-terminal`
  or `pip install axon-terminal`, with a note on the difference and on the unrelated `axon` package.

## 0.27.2

A readable timeline
- Every part of a turn has its own mark: `◆ Step N  LLM call` (model, how much it reads), `✻ Thinking` with the
  full reasoning behind `┊`, `↪ replied in …` (time, tokens, cache, cost, context), `● Tool` with a line saying
  what the tool does and why the model called it, `⎿` results with a preview, and the model's own text behind an
  accent bar `▎`. Plain wording replaces jargon ("fed back", "ctx", "plans N tool calls").
- Read, Grep, Glob and Ls show a preview of what they found, not just a count. Bash shows its exit code and
  output; a one-line output is shown as is. A leading `cd <workspace> &&` is hidden from command headers.
- `/output <n>` shows tool call *n* in full and `/output list` lists them; the `… +N more lines · /output n`
  hint is a clickable link to the full output in terminals that support links.
- `Ctrl+F` / `/transcript`: the whole session full-screen. Click (or Enter/Space) on a tool call, thought or answer
  expands it (input, full numbered output, reasoning, rendered answer) and collapses it again; running tools tick
  live; `e`/`c` expand or collapse all, `/` searches, `y` copies. Resumed sessions work too.
- The spinner shows a live timer for the current tool or step, and a tip underneath.
- Tool headers in parallel batches stay together and in call order; sequential batches print immediately.
- Routine approvals (bypass mode, read-only tools) are no longer printed at the normal level; denials and
  user approvals still are. Cache-miss explanations moved to the detailed level.
- `/resume`, `axon -c` and `axon -r` redraw the restored conversation like the live timeline: prompts, tool
  calls with result previews, thinking summaries and answers.
- Suggestions after a turn list the reason for each (`→ Suggested next  (/next <n> runs one)`), and Ctrl+O
  explains what the new trace level shows.

Tips
- Usage tips are written by the model from what you are doing (recent prompts, tools, errors, commands you
  already use) and checked against the real command and key-binding list; registry-derived tips are used
  until then. Shown under the spinner, in the banner and after some turns. `/tips`, `/tips refresh`,
  `/tips off`, settings `tips` and `tips_llm`. The call is logged as "tips" in `/cost`.

Context size
- New `context_limit` setting, 128k tokens by default: Axon uses at most that much of the model's window, even
  on 1M-token models. Choose 128k, 256k, 1M or the model's maximum with `/context limit` (a picker), `/settings`,
  or `--context-limit`. The context gauge, `/context` and the status line show the chosen limit.
- Auto-compact now runs at 75% of the context limit (`compact_at` 0.75), e.g. 96k of 128k.

Screen log
- Everything shown in the REPL (timelines, tool output, command output, errors, your prompts) is also kept as
  plain text in `~/.axon/projects/<project>/screen/<started>-<session>.log`, never truncated. Spinner frames,
  the tip row and prompt redraws are not recorded. Setting `screen_log` (default on).

Notifications
- Desktop notifications now follow one policy (setting `notifications`, default `important`): only when Axon
  waits for you (a permission prompt in default/acceptEdits/plan mode, or a question), a turn failed, a turn ran
  `notify_after_seconds` (30) or longer, or a background turn finished, and only while another app is in
  front. Quick turns, tests, CI, scripts, print mode and subagents never notify; repeats are suppressed.
- `/notify important|all|off`, `/notify after <seconds>`, `/notify test`.

Shell
- `!cmd`: the model now responds to the command's output (what it shows, errors and fixes). Turn it off with
  `respond_to_bash_commands = false`. A bare `cd` only changes directory.
- The prompt echo of `!cmd` no longer shows the `!` twice.

Reliability
- DeepSeek thinking-mode tool calls without reasoning are sent with a `reasoning_content` placeholder, fixing
  "Upstream rejected the request as invalid" / "reasoning_content must be passed back" failures.
- A 5xx that says the request itself is invalid is reported as such (not as an outage) and retried less.
- When a provider call fails mid-turn, the work done is kept: type `continue` or the new `/retry`.
- The Bash tool finds the workspace `.venv` (and drops a stale `VIRTUAL_ENV`), so `python` resolves.
- `/context` reports the full window and the reply reserve separately, matching the context gauge.
- `/clear` starts turn numbering at 1 again.

Install
- One-line installers that need no clone: `curl -fsSL …/install.sh | bash` and `irm …/install.ps1 | iex`,
  using uv, pipx or a private venv; `--ref`, `--method`, `--dry-run` and `--uninstall` options.
- GitHub Actions: CI on Linux, macOS and Windows (tests and installers) and a PyPI release workflow.

### Also in 0.27.2 (drafted earlier as 0.28.0)

Providers and cost
- Official provider presets for Anthropic, OpenAI, OpenRouter, DeepSeek, Gemini, Groq, Together and local
  engines (Ollama, LM Studio). The endpoint and API key follow the model you pick.
- Fallback models: when the primary model keeps failing (429, 5xx, overload), the next model in the chain is tried.
- Per-call cost accounting from one pricing table, covering cache reads and writes. `/cost` breaks spend down
  by source and model, shows prompt-cache hit rate and savings, and shows the last cache-miss cause.
- Every LLM call is recorded in `~/.axon/usage.jsonl`. `/stats` and `axon stats` read it for analytics.

Glass-box trace
- Each turn is drawn as a numbered timeline: every LLM call (tokens, cache, time, cost), every tool call with
  its arguments and result size, permission decisions, hook outcomes, retries and compaction.
- Trace levels `compact`, `normal`, `detailed` and `debug`. Set them with `/trace`, `--trace` or Ctrl+O.
- `/inspect [n]` replays a stored turn timeline. `/explain` summarises a turn in plain language without an LLM call.

MCP, hooks, skills and agents
- MCP client for stdio, HTTP and SSE servers: `axon mcp add/remove/list`, `/mcp`, MCP prompts as slash
  commands, and resources.
- Claude-Code-compatible hooks: SessionStart, UserPromptSubmit, PreToolUse, PostToolUse, Stop, SubagentStop,
  PreCompact, Notification and SessionEnd, with matchers, JSON decisions and additionalContext.
- Skills (SKILL.md), custom slash commands (`.axon/commands`, `.claude/commands`), plugins and subagents
  (`.axon/agents`). `/agents` now has a creation wizard.
- Output styles (`/output-style`): built-in default, explanatory, learning and concise styles, plus custom
  Markdown styles.

Sessions
- Full transcripts: user input, assistant text and thinking, tool calls and results, usage, cost, timings
  and permission decisions.
- `/rewind` menu: restore code and conversation, conversation only, or code only, or summarise from a chosen
  prompt.
- `/resume` picker with search, `/rename`, `/branch`, and `/export` to a file or the clipboard.

Workspace and permissions
- `permissions.ask` rules, which beat allow rules. `/permissions` has an interactive allow/ask/deny panel.
- "Don't ask again" approvals are saved to `.axon/settings.local.json`.
- `/add-dir` and `--add-dir` allow extra directories, and `/cd` moves the session to another workspace.

Terminal experience
- `/config` panel for model, mode, effort, trace, theme, vim mode, suggestions and output style.
- Custom status line command (`/statusline`), `/theme`, `/vim`, `/color`, `/terminal-setup` (Shift+Enter
  setup), and `/fast` to switch to the small model.
- `/loop` re-runs a prompt N times or on an interval. `/goal` keeps a session goal in view.
- `/context` draws a coloured grid of context usage. `/btw` side questions now see recent session context.
- Windows PowerShell and cmd: VT mode, UTF-8, key handling and shell selection all work natively.

Solver, planning and analytics
- `/verify` runs the project's detected checks, `/fix` turns failures into a precise fix prompt, and `/autofix`
  loops until the checks pass. `/plan-run` (alias `/solve`) drafts a plan you approve, then executes it step by step.
- `/stats`, `axon stats` and `axon report` (a self-contained HTML dashboard) read the usage log. `/insights` explains
  your spending.
- `axon serve` exposes a local HTTP/SSE API, and `axon.features.sdk` provides `query()` and `run()` for Python.
- `axon setup` provides guided onboarding. `/new` and `axon new` scaffold starter projects from 11 templates.

Fixes
- `axon mcp add <name> -- <command> ...` registers a stdio server. Before this fix, the `--` separator
  left the transport unset.

Project
- The developer scripts moved to `scripts/` (`setup_env.py`, `axon_run.py`, `gen_docs.py`); `check_models.py` stays at the repository root.
  `pyproject.toml` is now the only dependency list.
- New documentation in `docs/` (architecture, configuration, commands, extending, Windows, testing), with
  reference tables generated from the code by `scripts/gen_docs.py`.

## 0.27.8

- Windows optimizations and a streamlined quick start.

## 0.27.7

- Provider-specific models, API key verifier, enhanced fuzzy picker and session tags.
