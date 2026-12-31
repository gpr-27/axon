# Axon in Chrome

A Manifest V3 side panel that chats with your local Axon agent. The agent can list tabs, read pages (all frames, open shadow roots), fill forms, click, hover, type, scroll, take screenshots and extract tables, through commands the extension's service worker executes in your tabs. It opens menus that need the pointer (hover), double-clicks and right-clicks, and scrolls inside apps. Needs Chrome 123 or another Chromium browser of that version with a side panel (Edge, Brave, Vivaldi).

## Install

Run `axon chrome`, or type `/chrome` in Axon. It

- registers a small launcher with your browser, so the panel can start Axon and connect by itself,
- starts Axon in the background,
- puts this folder at `~/.axon/chrome/Axon in Chrome` and keeps it up to date,
- opens the extensions page (on Linux and Windows it copies the address, because a browser does not open that page for another program) and a window with the folder.

Two steps are left, and a browser lets only a person do them: turn on **Developer mode**, and drag the folder onto the page. The extension then opens a page that says whether Axon answers. A program can add an extension by itself only from the Chrome Web Store; once Axon in Chrome is there, `axon chrome` opens its page and one click is left.

**Updates**: when Axon is updated, the folder is too. The extension looks every 30 minutes and takes the new version over while no tab has a chat; with a chat open, the panel offers **Update now**.

**By hand**: load any copy of this folder with **Load unpacked**. Without the launcher, start `axon browser` yourself. The panel then asks for a code: run `axon browser pair` and type the code into the panel. A code works once, for 5 minutes. A paired panel stays paired when Axon restarts.

`axon browser stop` stays stopped: an open panel does not start Axon again until you press Start Axon or Reconnect, open the panel afresh with the toolbar icon, or run `axon browser`. After a crash or a reboot it still starts by itself.

## Panel

- Header: new chat, earlier chats (stored locally) and a `...` menu: models and providers, usage and context, saved details, memory, connectors and skills, shortcuts, scheduled tasks, record, sites, activity, settings, and **Stop Axon in all tabs**.
- Message box: `+` (a file, a picture of the page, the text you selected, your tools), when Axon asks (before risky steps or before every step), the model, and voice input (only where the browser supports speech recognition).
- **Model**: a click on its name shows the providers that are ready, their models with prices, a search and the effort. **Add** leads to all providers: add, check, replace or remove a key, or add a provider by its address. A key is tried before it is saved, kept only on this computer, and never shown again.
- **Commands**: `/` lists them with your shortcuts and skills, for example `/model`, `/provider`, `/usage`, `/memory`, `/compact`, `/resume`. They run in the panel and are not sent to the model.
- **Write while Axon works**: Enter keeps the message and sends it when the turn ends; **Send now** ends the turn first. After **Stop** the text is back in the box.
- History: search, open a chat to read it or to go on where it ended, delete (asked once more).
- An answer has **Copy**. The last message has **Edit**, which puts it back in the box (arrow up in an empty box does the same). After an error, **Try again** sends it once more. Scroll up to read while Axon works; **Latest** goes back to the end.
- The steps of a turn stay in view. A click on "Worked for ..." folds them, also for later turns.
- **Notifications** (no sound): when Axon waits for your answer, and when a task of 30 seconds or more has ended, while its panel or its window is not in front. A click opens that tab and its chat. The second kind can be switched off in Settings.
- Light or dark follows the setting of the computer, or your choice under Settings, Look.

## Permission levels (per site)

Each site (origin) has its own level, shown under the header. The first time Axon needs a site you have not decided
about, it asks: **Full control**, **Read only**, **Not allowed** or **This time**. The first three are saved; after that
only you change the level, in the selector. **This time** allows that one action and saves nothing.

| Level | Allows |
|---|---|
| Ask first | nothing yet: Axon asks when it needs the site |
| Not allowed | nothing: no reading, no actions, no script in the page |
| Read only | tabs, read, extract, screenshot, wait, scroll, hover, history |
| Read + fill | the above plus fill, upload, type, key, undo, highlight_clear |
| Full control | the above plus click, click_at, drag, navigate |

- **Frames from another site** (an embedded form, a payment box) need the level of that site. Until then Axon does not read them, puts nothing into them and covers them in screenshots.
- **Opening a page** needs at least Read only for the site it opens.
- **New sites** in Settings can be set to Full control. Banks, payment and similar sites still ask.
- A denied call returns `site <origin> is <level>; '<action>' needs <needed>. Ask the user to raise it in the Axon panel.`
- Levels saved by earlier versions stay valid. Before, a site you had not set counted as full control; now Axon asks.

## Safety model

- `chrome://`, `edge://`, extension pages and the Web Store are never touched. Password and card fields are never read or filled (enforced in the content script).
- **When Axon asks** (the shield button in the message box): Auto asks only for risky clicks, uploads, Enter that submits a form, and drafted text marked for review. Manual asks Allow/Deny before every fill, click, type, key, upload, navigate and drag.
- **Sensitive sites** (banks, payments, brokerages, crypto exchanges, tax and health portals, and URLs containing /checkout, /payment, /billing, /wire, /trade) show a "sensitive site" note. Full control is effectively capped to Read + fill there: any click, click_at, drag or navigation always asks, whatever the approval mode.
- **Purchases**: elements whose text looks like place/complete/confirm order or purchase, buy now, pay now, create account, sign up, trade or wire transfer are refused unless you press Allow on a card that says it is a purchase or account creation.
- **Review drafts**: a fill with `review: true` shows an editable draft card; only approved text is filled.
- **One rule for every way to press something**: a click, Space, Enter, the default button of a form, a click by coordinates and a typed line break in a one-line field ask in the same cases. The card names the button. Your approval counts only for that button: if the page puts something else there meanwhile, nothing happens.
- **Axon asks by what a button does, not only by its name**: a button in a form with a password or payment details, a plain "Continue" beside an amount of money, a page that grants access to an account, a link whose address deletes or pays, and a form that goes to another site. The card shows the site and the amount, and your approval ends when either of them changes.
- **What Axon presses must be reachable for you too**: a target that is covered, hidden, disabled or still moving is refused, and the answer names what covers it. The check and the click are one step, so the page cannot put something in between.
- **New tabs** that an action opens belong to the same Axon and are named in the answer. They never get wider rules than the page they came from: its level limits them, and a new site is asked about as usual.
- **Message boxes** (alert, confirm, prompt) that a page opens because of an action are not shown: Axon answers No and tells the model the text. When you click yourself, they open as always. The "leave this page?" box is Chrome's own and stays; if a page stops answering, the model is told so instead of waiting.
- **Downloads** that an action starts wait for your answer on a card with the name and the site. Deny cancels them.
- **Sign-ins and CAPTCHAs are yours**: a read names a password field, a one-time code or a human check, and Axon is told to ask you. It never clicks a CAPTCHA.
- **Answers**: after an action the model gets the few lines that changed on the page, not a new copy. Page text stands between marks with a random word per answer. Passwords, keys and card numbers are masked.
- **Uploads** always show a card with the full path of each file and the site (max 10MB). Only you can add files to the list Axon may upload (`axon browser profile --set file:resume=/path/cv.pdf`).
- **Time limits**: the time in which Axon waits for your answer does not count. A card closes when its command has ended, and an answer that comes too late does nothing. When an action was started and no answer came back, the model is told that the result is unknown and to check the page.
- **Stop** ends this tab's Axon: its turn, its open cards and the action that is running in the page, before its next step. The model is told what had been done. Further commands are refused until you press Resume or send a message. Esc, and Stop in the message box, end the running turn without that pause; with nothing running, Esc only closes what is open. The Stop button in the page's banner does the same for that tab. **Stop Axon in all tabs** is in the `...` menu.
- **Pictures** are taken only of the tab in front. When Axon's tab is not in front, it asks before it shows it, and puts your tab back.
- **Tab list**: the model sees title and address only of tabs on sites it may read.
- **Activity log**: every command (time, action, summary, site, result, duration) is kept (last 200) and can be exported as JSON. Fills have an Undo button. Fill values are not written to the log.
- Page text and console messages are passed to the model as untrusted data; likely prompt-injection text on a page is flagged with a warning chip.

## Protocol

The token is given only by the launcher (native messaging: Chrome lets no other extension or program use it) or for a pairing code, never because of an `Origin` header. Before the panel sends its token, the server has to prove that it knows it (`GET /browser/ping?nonce=`). The token is kept in `~/.axon/state/browser_token` (readable by you only).

Bearer-token JSON endpoints on the server: `GET /browser/health`, `GET /browser/models`, `POST /browser/poll` (long-poll, 204 = nothing; the body names the tabs' panels, the worker and the commands it holds), `POST /browser/progress` (`waiting` for the user, `running`, `acting`; the answer says whether the command is still alive), `POST /browser/result`, `POST /browser/cancel`, `POST /browser/panel_closed`, `POST /browser/chat` (SSE, optional `model` and `effort`). Actions: `tabs`, `navigate`, `read`, `fill`, `click`, `click_at`, `type`, `key`, `scroll`, `hover`, `drag`, `wait`, `extract`, `upload`, `screenshot`, `undo`, `highlight_clear`, `history`. Refs are `eN_mark` in the top frame and `fF.eN_mark` in frame F. The mark is random for every document, so a ref from an earlier page, or from before a reload, is refused as `stale ref`; so is one whose element now shows another name or another row.

## Shortcuts, schedules, recording, replay (v0.4.0)

Files: `features.js`, `gif.js` (load after `sidepanel.js` and `options.js`; need `window.AxonPanel`). All of them are in the `...` and `+` menus.

- **Shortcuts**: type `/` in the message box for a filterable list with the commands and your skills (arrows, Enter, Esc). They are saved in `chrome.storage.local.shortcuts`. Built-ins: fill-form, summarize, extract-tables, find-problems, compare-tabs, explain-page.
- **Scheduled tasks**: once, daily, weekly on chosen days, or every N minutes (15 or more), using `chrome.alarms`. Tasks only run while Chrome is open. A due task shows a notification and a badge; opening the panel starts it after a 3 second countdown with Cancel and Run now (`pendingRun`). It runs in one panel, once.
- **Record a workflow**: captures clicks, typing, selections and submits on the active tab (never passwords), then saves a numbered natural-language shortcut. Typed values are replaced by "<ask me or use my profile>" unless "Keep typed values" is ticked.
- **Replay GIF**: after a turn with 2 or more annotated frames, "Save replay (GIF)" renders up to 40 frames with captions (1.2 s each, 2.5 s on the last).
- **Tab groups**: `AxonPanel.groupTab(tabId)` puts a tab in a grey "Axon" group per window.
- **Keyboard and context menu**: Ctrl+E / Command+E opens Axon (change at `chrome://extensions/shortcuts`); right-click selected text for "Ask Axon about ...", or the page for "Fill this form with Axon". "Selected text of this page" is in the `+` menu.

## Connectors, skills and plugins (v0.8.0)

**⋯ → Connectors and skills** (also in the **+** menu, `/connectors` and `/skills`) opens the same catalog as the terminal's `/marketplace`:
connectors (MCP servers), skills and plugins, each with search, **Add**, **Turn off / on** and **Remove**. A connector
that needs an API key asks for it in a form; the key is saved on this computer only (`~/.axon/.env`, owner-only).
Everything you add is shared with the terminal, the web dashboard and the phone, because it is the same config.
Routes (token required): `GET /browser/library?tab=&q=`, `POST /browser/library/{install,remove,toggle}`.

Skills and research subagents (`Skill`, `Task`) are available in the panel. Subagents inherit the panel's restricted
tool set (no shell, no file tools) and their browser calls go to the tab of the chat that started them.

## Token use (v0.8.0)

A panel chat used to re-send every earlier page read and screenshot on every model call. Now, for panel chats only:

- old `BrowserRead` / `BrowserExtract` / `BrowserDebug` / `WebFetch` results and the automatic page observation of
  earlier turns become one-line stubs; only the two newest page reads of the current turn stay whole;
- only the single newest screenshot picture is re-sent;
- screenshots default to 1024px JPEG (about 10x smaller than the old 1280px PNG; `detail: "high"` for sharp text);
- a read can never exceed 300 field lines or 16,000 characters, whatever the model asks for;
- compaction starts at about 38k tokens (it used to start near 750k).

The stubs never change once written, so the model provider's prompt cache keeps working. A reopened chat resumes its
stored conversation and is pruned the same way.

## One Axon per tab (hardening, v0.8.0)

- A chat that is still working is never closed to make room for another, and cannot be replaced by "new chat" or a
  model change until you press Stop. Opening the same chat in two tabs: the second one is told to wait.
- Each chat keeps its own panel owner and its own "look after acting" mode (no global state shared between tabs).
- With the daemon (`axon daemon start`), a panel chat is a daemon session: closing or reopening the panel does not stop
  its turn, the reopened panel follows it from where it was, and the page or a phone can answer its approvals.
- Page actions run in the extension's service worker, so they work with the panel closed. A question about one (a
  delete, an upload, a new site) waits until you open the panel of that tab; the browser shows a notification. Unanswered,
  it counts as No. Screenshot cards are only kept while the panel is open.
- **A chat owns the tab it was started in and every tab it opened** (`BrowserNavigate new_tab`, or a tab its click opened).
  They share one conversation: opening Axon in any of them shows the same chat, live, and the header lists them. Chrome
  opens a side panel only on a click, so a new tab shows it after a click on the Axon icon or on the tab in that list.
  "New chat" keeps the tabs. Every other tab keeps an Axon of its own.
- Commands without `tab_id` go to the chat's working tab: the one it opened or navigated last, or the tab of the chat that
  is in front when you send a message. `BrowserTabs close=<tab_id>` closes a tab the chat opened, never its first or last
  one; when the page has something unsaved, or Axon cannot see it, you are asked.
- Closing the first tab does not end the chat while it has others (without the daemon, a turn that runs in that tab's panel
  ends). Closing its last tab cancels its running turn and fails what was waiting on it at once; **Stop** cancels the turn on the
  server immediately.
- An Axon may **read** other tabs (compare, summarise) but only **change** its own tab and tabs it opened.
