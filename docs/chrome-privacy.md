# Privacy: Axon in Chrome

Axon in Chrome is a side panel for Axon, an agent that runs on your own computer. The makers of Axon receive nothing from it:
there is no account, no server of ours and no usage tracking.

## What it reads

- **Pages you let it work on**: text, form fields, links, pictures of the visible part, and error messages when you ask about them.
  You choose for each site: ask first, read only, full control or not allowed.
- **Tabs**: title and address of the tabs on sites it may read.
- **What you type** in the panel, and files you add to a message.

Passwords, one-time codes and card numbers on a page are masked before they reach a model.

## Where it goes

- The extension talks only to Axon on the same computer (`127.0.0.1`).
- Axon sends what a task needs to the model provider **you** chose, with your own key. That provider's privacy terms apply. With a
  local model nothing leaves your computer.
- Connectors that you add yourself receive what a task needs from them.
- The microphone button uses Chrome's own speech recognition, which sends what you say to Google. Nothing is recorded until you
  press it.

## What it keeps

Chats, settings, site rules, shortcuts and the activity log are kept in Chrome's storage for this extension and in `~/.axon` on your
computer. API keys and saved details are kept only in `~/.axon`. Removing the extension deletes what Chrome keeps; deleting
`~/.axon` deletes the rest.

## What it never does

It does not sell or share data, show advertising, or use what it reads for anything but the task you gave it.

Questions: open an issue at <https://github.com/gpr-27/axon/issues>.
