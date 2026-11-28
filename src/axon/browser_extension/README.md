# Axon in Chrome

A Manifest V3 side panel that chats with your local Axon agent. The agent can list tabs, read pages (all frames, open shadow roots), fill forms, click, type, scroll, take screenshots and extract tables, through commands the panel executes in your tabs. Works in Chromium-based browsers (Chrome, Edge, Brave, Arc).

## Install

1. Open `chrome://extensions` (or your browser's equivalent) and turn on **Developer mode**.
2. Click **Load unpacked** and choose this `browser_extension` directory. After updating, press reload on the extension.
3. Run `axon browser` in a terminal. It prints a URL and a token.
4. Click the Axon toolbar icon (pin it from the Extensions menu), open the `...` menu, choose **Settings**, paste URL and token, **Save**, **Test connection**.

## Panel

- Header: history (past chats, stored locally), new chat, and a `...` menu (Settings, Site permissions, Activity log, Export log).
- Composer: `+` (attach a file or a screenshot note), the fast-forward button (auto-approve vs manual approve), a model and effort picker (shown only if the server offers `/browser/models`), and voice input (shown only if the browser supports speech recognition; the side panel may not be granted microphone access).
- Reopening a chat from history shows the old messages, but the next message starts a fresh server session without that earlier context.

## Permission levels (per site)

Set per origin from the selector under the header. Default is **Not allowed**.

| Level | Allows |
|---|---|
| Read only | tabs, read, extract, screenshot, wait, scroll, hover, history |
| Read + fill | the above plus fill, upload, type, key, undo, highlight_clear |
| Full control | the above plus click, click_at, drag, navigate |

A denied call returns `site <origin> is <level>; '<action>' needs <needed>. Ask the user to raise it in the Axon panel.` Sites enabled with the old on/off toggle are migrated to Full control.

## Safety model

- `chrome://`, `edge://`, extension pages and the Web Store are never touched. Password and card fields are never read or filled (enforced in the content script).
- **Approval mode** (setting, also the fast-forward button): Auto asks only for risky clicks, uploads, Enter that submits a form, and drafted text marked for review. Manual asks Allow/Deny before every fill, click, type, key, upload, navigate and drag.
- **Sensitive sites** (banks, payments, brokerages, crypto exchanges, tax and health portals, and URLs containing /checkout, /payment, /billing, /wire, /trade) show a "sensitive site" note. Full control is effectively capped to Read + fill there: any click, click_at, drag or navigation always asks, whatever the approval mode.
- **Purchases**: elements whose text looks like place/complete/confirm order or purchase, buy now, pay now, create account, sign up, trade or wire transfer are refused unless you press Allow on a card that says it is a purchase or account creation.
- **Review drafts**: a fill with `review: true` shows an editable draft card; only approved text is filled.
- **Uploads** always show a card listing the file names and the site (max 10MB).
- **Stop Axon** (or Esc) aborts the chat, rejects pending and queued commands with `stopped by user` and pauses; further commands get `paused by user: press Resume in the Axon panel` until you press Resume. The in-page "Axon is acting" banner also has a Stop button.
- **Activity log**: every command (time, action, summary, site, result, duration) is kept (last 200) and can be exported as JSON. Fills have an Undo button. Fill values are not written to the log.
- Page text is passed to the model as untrusted data; likely prompt-injection text on a page is flagged with a warning chip.

## Protocol

Bearer-token JSON endpoints on the server: `GET /browser/health`, `GET /browser/models`, `POST /browser/poll` (long-poll, 204 = nothing), `POST /browser/result`, `POST /browser/chat` (SSE, optional `model` and `effort`). Actions: `tabs`, `navigate`, `read`, `fill`, `click`, `click_at`, `type`, `key`, `scroll`, `hover`, `drag`, `wait`, `extract`, `upload`, `screenshot`, `undo`, `highlight_clear`, `history`. Refs are `eN` in the top frame and `fF.eN` in frame F.

## Shortcuts, schedules, recording, replay (v0.4.0)

Files: `features.js`, `features.css`, `gif.js` (load after `sidepanel.js`; needs `window.AxonPanel`).

- **Shortcuts**: type `/` in the message box for a filterable list (arrows, Enter, Esc). Manage them from the lightning button next to the composer tools; they are saved in `chrome.storage.local.shortcuts`. Built-ins: fill-form, summarize, extract-tables, find-problems, compare-tabs, explain-page.
- **Scheduled tasks** (calendar button): once, daily, weekly on chosen days, or every N minutes (15 or more), using `chrome.alarms`. Tasks only run while Chrome is open. A due task shows a notification and a badge; opening the panel starts it after a 3 second countdown with Cancel and Run now (`pendingRun`).
- **Record a workflow** (red dot button): captures clicks, typing, selections and submits on the active tab (never passwords), then saves a numbered natural-language shortcut. Typed values are replaced by "<ask me or use my profile>" unless "Keep typed values" is ticked.
- **Replay GIF**: after a turn with 2 or more annotated frames, "Save replay (GIF)" renders up to 40 frames with captions (1.2 s each, 2.5 s on the last).
- **Tab groups**: `AxonPanel.groupTab(tabId)` puts a tab in a grey "Axon" group per window.
- **Keyboard and context menu**: Ctrl+E / Command+E opens Axon (change at `chrome://extensions/shortcuts`); right-click selected text for "Ask Axon about ...", or the page for "Fill this form with Axon". "Use selected text from the page" is in the `+` menu.
