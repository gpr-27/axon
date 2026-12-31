# Phone and remote access

How a phone on the same network opens Axon's web page, what protects it, and what does not.
Code: `src/axon/features/dash_phone.py` (listener), `dash_tls.py` (certificate), `dash_devices.py` (devices and pairing),
`dash_phone_rules.py` (what a phone may do), `dash_phone_cmd.py` (`/phone`), `dash_js_phone.py` (pages),
and the sign-in parts of `dashboard.py`. Tests: `tests/test_phone_access.py`, `tests/test_phone_rules.py`, `tests/test_dash_access.py`.

## In short

- Off until you type `/phone`, or choose More > Open on your phone in the web page on the computer.
- HTTPS only, on this computer's address in its own network. There is no HTTP fallback and nobody outside that network gets in.
- Every phone is paired on its own, after somebody presses Allow on the computer, and can be removed on its own.
- A phone starts with three rights: see, chat, and answer waiting requests. Anything else is refused by the server.
- The computer has to be on, awake, and running Axon. The phone is a window to it, not a copy.

## How it works

### Two listeners

The page on the computer is served on `127.0.0.1` over HTTP, as before. `/phone` opens a second socket on the LAN address. Only
private addresses are accepted, both to listen on and as callers (IPv6 is the exception, below). That socket speaks TLS 1.2 or newer. The handshake runs in the thread of its own connection with a
limit of 5 seconds, so a phone that stalls holds up nobody. Plain HTTP sent to the port gets one line, "This address needs https://",
and nothing else.

### Phone hotspots without IPv4

Some hotspots carry IPv6 only. The computer then has no IPv4 address a phone can reach (it shows `192.0.0.2`, a 464XLAT
placeholder), so the socket opens on the interface's IPv6 address, the stable one rather than a temporary one where the system
says which is which, and the link is `https://[<address>]:<port>/pair#<code>`. Such an address may be a public one, so only
callers in the same /64 (and this computer) are accepted; others are closed before TLS. With no usable address of either
kind, `/phone` says so and shows no code. Tried with one iPhone on a hotspot.

### Which address, and what happens when it changes

`/phone` reads the interfaces of this computer (`ifconfig`, or `ip addr` on Linux). The network in use comes first, a network this
computer shares itself (`bridge100`) last. The address of a VPN is not chosen while there is a real network, because the phone cannot reach
it; `/phone` says when a VPN is on and when the macOS firewall is set to block incoming connections (it only reads these settings). Other addresses it could use
are listed, and `/phone <address>` picks one by hand, IPv4 or IPv6.

When the computer moves to another network, Axon listens on the new address, renews the certificate if it does not name it, and shows a new
code in the terminal and the open dialog. Back on the old network it listens on the old address again, and phones paired there go on
without pairing. `/phone help` lists the usual reasons a phone does not open the page.

### On the phone when the connection is lost

The page asks the computer for a sign of life every 5 seconds while it is in sight. Without an answer a bar says "Reconnecting...", and after 20
seconds that the computer is asleep or Axon is closed. It goes on by itself, after the last event it had, so an answer is neither cut nor
shown twice. The same happens when the phone was locked. What was typed and not sent is kept in the page's own storage on that phone, per
chat, until it is sent or deleted. Back closes the open menu, dialog or panel before it leaves the chat.

### The certificate

The key and a self-signed certificate are made on this computer with the system's `openssl`, started by its full path, or with the
`cryptography` package if it happens to be installed. If neither works, phone access stays off and says why.

- One file, `AXON_HOME/state/phone-tls.pem`, readable by you only. The key is never printed, logged or served, and Axon's own tools refuse to read it.
- It names the LAN address and is valid for 397 days, because Apple devices refuse much longer ones.
- It is made again when it has less than 30 days left, when the file could have been read by others, or when the computer
  gets an address it does not name. It keeps the five addresses used last, so going between home and office does not change it each time.

### Pairing

1. The computer shows a QR code: `https://<address>:<port>/pair#<code>`. The code is after the `#`, which browsers do not send:
   it is in no request line, server log or `Referer`. The page removes it from the address bar and history before it does anything else.
2. Opening the link uses nothing up, so previews and reloads are harmless. The page sends the code once, by POST, with a name for
   the phone. The code can also be typed.
3. The phone and the computer now show the same six digits, and the computer shows the name. Nothing works yet.
4. A person presses **Allow** on the computer (in the web page, or in the terminal). Only then does the phone get its credential, once.

A code lives 10 minutes and works once. A new one replaces it. An unanswered phone stops waiting after 3 minutes. Five wrong codes from one address
lock that address out for ten minutes, and twenty wrong codes in total end the code. An unconfirmed, denied, expired or reused code
gets a plain message and no data.

### Credentials

Each phone has its own record in `AXON_HOME/state/phone-devices.json` (readable by you only): id, name, SHA-256 of its secret, rights, when
it was paired and last seen. The secret is only in the phone's cookie (`__Host-`, `Secure`, `HttpOnly`, `SameSite=Strict`) and is compared in constant time.

Every API request also needs a **page key**, which the page keeps in its own storage and sends as `X-Axon-Key` (streams and pictures: `?k=`).
Browsers send a cookie to every port of a host, so any other program that serves a page on `127.0.0.1` receives Axon's cookie. It
does not receive the page key, because storage belongs to one origin, port included. A cookie alone opens the empty page and no data.
This is why every browser has to sign in once more after updating to this version.

### Managing phones

| | Terminal | Web page on the computer |
|---|---|---|
| Pair | `/phone`, then answer the question, or `/phone allow <six digits>` | More > Open on your phone |
| List | `/phone devices` | same dialog |
| Rename | `/phone rename <phone> <new name>` | same dialog |
| Change rights | `/phone can <phone> +files -approve` | same dialog |
| Remove one | `/phone revoke <phone>` | same dialog |
| Remove all | `/phone revoke all` | same dialog |
| Turn off | `/phone stop` (phones stay paired) | same dialog |

Removing a phone closes its open connections within a second, also when another Axon did it, and leaves other phones alone. A phone that was not
used for 7 days has to pair again. **Sign out everywhere** removes every phone and signs out every other browser.

### Rights

| Right | At the start | What it covers |
|---|---|---|
| read | always | Chats, files, changes and usage of the open project. Secrets are masked. |
| chat | yes | Send messages, stop work, a short list of slash commands that show something or act on the chat, `/effort` for the open chat included. |
| approve | yes | Allow once, or deny, a waiting request; answer a question. |
| files | no | Save files, stage, rewind, restore. Saving a protected file is refused, on the computer's page too; rewind and restore put back what was there before. |
| control | no | Everything else a phone can ever do: terminal and shell, settings, providers, connectors, tasks, trust, any command. |

The list in `dash_phone_rules.py` names every route and command with the right it needs. What is not in it is refused, so a new route
is closed to phones until somebody decides, and a test fails to remind them. These never work from a phone, not even with
control: managing phones, sign-out everywhere, provider keys, the vault, the permission mode, permission rules, trust by command and the sandbox.

- **Permission mode.** Work sent from a phone, and an answer it gives to a question, runs in `default` mode. If the chat was in bypass, auto or accept-edits, it is put back to default,
  with its running subagents, and the chat says so. `plan` and `dontAsk` are stricter and stay.
- **Answers.** Without control, a phone can allow one call at a time. It cannot make a standing rule, or allow a write to a protected
  file (hooks, `.git`, Axon and editor settings, shell start-up files): that is answered on the computer. The record says which phone answered.
- **Messages.** A message from a phone cannot start with `!` (shell) or `#` (memory), or pull in a file outside the project.
- **Model.** A phone cannot change the model without control: `/model` also saves the model and its provider as the default of every chat on the
  computer. It would need a form that changes one chat only, and only to a model of the provider that chat already uses.
- **Projects.** Without control, a phone sees the project open on the computer, not chats of others.

## What this protects against

| Attack | What stops it |
|---|---|
| Reading the traffic on the same Wi-Fi | TLS |
| Plain HTTP to the port | No cookie, no data |
| A photographed or forwarded QR code | One use, 10 minutes, and Allow on the computer |
| Guessing the code | About 49 bits, five tries per address, twenty in total |
| A lost phone | Remove it alone; at most 7 idle days |
| A cookie copied from one phone or browser | Needs the page key of the same phone; secrets are per phone |
| A stolen copy of `phone-devices.json` | It holds hashes |
| A stolen phone trying to get more | Rights are checked on the server and changed only on the computer |
| A web page elsewhere calling Axon | `Host` and `Origin` must be exact, cookies are `SameSite=Strict` |
| Many silent connections | Handshake limit, 32 connections per address, 128 for phones, 512 in all |
| Another program on this computer that receives the cookie | The page key |

## What it does not protect against

- **The certificate warning is real.** Nobody vouches for a certificate this computer made, so the phone warns the first time. The browser cannot
  tell it from an attacker's certificate. Someone who only listens is shut out either way.
- **An active attacker who replaces the certificate on first use.** Someone who controls the network at that moment can answer in the computer's place, with
  a certificate of their own, and pass everything on. The six digits then still match, because they are passed on too, and
  Allow lets the attacker in. The digits only show that the phone in your hand is the one that is waiting, and not somebody else's.
- **What the fingerprint check gives.** The computer shows the SHA-256 fingerprint. If the phone's certificate details show the same
  one, nobody is in between. It is the only check that shows this. If you skip it, pair on a network you trust. If a
  phone that was already paired warns again although the address did not change, compare again before going on.
- **Chat plus approve is power.** Whoever holds the phone can ask Axon to run something and allow it. Each step is asked and recorded, but it runs. Take
  away `approve` for a phone that should only watch or talk. Rules you made on the computer ("always allow ...") apply to work from a phone too.
- **Control means this computer.** A phone with control can open a terminal. Whatever is refused to it by name, it can reach from there.
- **Somebody with your account on the computer.** They can read the key, change the records, or press Allow.
- **An unlocked phone.** Axon does not ask for a passcode of its own.

## Limits today

- The phone has to be on the same network, and guest networks often block devices from each other.
- A new network address or port means a new link. A phone's cookie belongs to the old address, so it pairs again. Back at the old address the old pairing works.
- A page added to an iPhone's home screen has storage of its own. It starts signed out: type a new code there. There is a manifest and an icon; there are no
  push messages and no offline mode.
- No test here runs on a real phone. The tests use real TLS connections and a headless browser at phone size.
- On Windows the files get the protection of the profile folder, and phone access needs `openssl` in a known place or `cryptography`.

## Away from home: Tailscale Serve, if you set it up yourself

Axon never exposes itself to the internet, and never sets up a tunnel, a relay or a port forward. Do not forward the port in a router, and do not use
Tailscale Funnel or a public tunnel: they put a program that can run commands on the internet.

A private network such as Tailscale connects your own devices and works from anywhere:

- **Works today:** with Tailscale on both devices and the same account, `/phone anywhere` (in the web page: More > Open on your phone > Any network) listens on the computer's Tailscale address only, and says what to turn on when there is none (built for this, not tried on a real tailnet). Traffic is encrypted and the
  devices are checked by Tailscale, below Axon's own TLS, pairing and rights. The certificate warning stays.
- **Not supported yet:** `tailscale serve` gives a certificate that phones trust, so no warning. It forwards to `127.0.0.1` under another host name,
  which Axon refuses today, on purpose: such requests arrive from the computer itself and must not get the computer's rights. Support would
  need that exact host name turned on by the owner, with the device credential and rights of a phone.
