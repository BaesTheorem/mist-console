# MIST for iPhone

A native shell (SwiftUI + WKWebView) around the MIST Console web UI served by
the Mac. Nothing runs on the phone: it pairs with the Console once, finds the
Mac (home network, tunnel, or a configured address), logs in, and shows the
same page every chat lives on. All chats are mirrored because they are the
same chats: the phone renders the Mac's `data/`, live, over the same event
stream the desktop window uses. The Mac has to be awake with the Console
running.

## What lives where

- **Server side** is in the repo root: `remote.py` (pairing token, cookie
  auth, LAN/tunnel addresses, discovery publish) and the `/remote/*` routes
  plus the `before_request` guard in `app.py`. The server binds every
  interface; the guard refuses any non-local request unless remote access is
  on and the caller holds the token. See the "iPhone app" section of the main
  README for the security model.
- **Web UI** adapts itself under 760px (`static/style.css`, the "phone"
  blocks) and when the app's user agent (`MISTShell/…`) is present. The
  layout follows `design/handoff/2026-10-04/`:
  - The top bar is menu, the chat's title, and New Chat. One line below the
    title shows the model and the state. Context use is in the
    chat-details sheet.
  - Tap the title for the chat-details sheet: model, permissions, thinking,
    usage bars, share, diff, rename, pin, delete.
  - Messages have no icon row. A long-press opens their actions as a sheet
    (copy, select text, retry, fork, rate, save).
  - The chat rail is a drawer (the menu, or a swipe in from the left edge).
    New Chat is at its top. A long-press on a row opens pin, archive,
    rename and delete. Its footer holds saved messages, the offline copy
    and settings.
  - The composer is `+` (attach), the field, and one button: voice while the
    field is empty, send when it has text. The return key inserts a newline.
    A photo from the library rides along as an image attachment. A video
    (or any other file) uploads to the Mac (`POST /upload`, saved under the
    harness `tmp/uploads/`) and its Mac path goes into the field.
- **This directory** is the shell: `MIST/Sources` (Swift), `MIST/Resources`
  (icon, colors), `project.yml` (XcodeGen), `scripts/`.

```
Sources/MISTApp.swift          entry; scene phase -> reconnect; mist:// URLs
Sources/Model/Pairing.swift     mist://pair?d=<base64url json> parser
Sources/Model/ServerStore.swift the paired Mac: urls + name (UserDefaults), token (Keychain)
Sources/Model/Probe.swift       ping / login / config / discovery requests
Sources/Model/ConsoleLink.swift connection state machine (probe -> login -> load)
Sources/Model/ArtifactSaver.swift a page "save" -> download with the token -> share sheet
Sources/Views/ConsoleWebView    the page; logs in with a form POST so the cookie lands in WK's jar
Sources/Views/ConsoleScreen     web view + status overlay (finding / unreachable / not paired)
Sources/Views/PairView          first run: scan the QR, paste the link, or type url + token
Sources/Views/QRScannerView     AVFoundation QR reader
Sources/Views/SettingsView      the shell's own settings: addresses, re-pair, forget
Sources/QuickActions.swift      the icon's long-press "New chat" item -> mist://new
Sources/Model/ConsoleLink.swift also routes mist://mail?threadId=… (Inbox's "Send to MIST"): a chat about that Gmail thread
MISTWidget/Sources/MISTWidget   WidgetKit extension: the two launcher widgets
```

## Saving a file to the phone

The page's save buttons (an image's corner button, the lightbox, the artifacts
drawer) copy the file into the Mac's Downloads folder. In the shell that is the
wrong device, so `app.js` posts `{type:"save", url, name}` to the `mist`
message handler instead (`shellSave`), and `ArtifactSaver.swift` downloads the
file with the pairing token as a bearer and opens the share sheet: Save Image,
Save to Files, AirDrop, or any app that takes the type.

## Parity with the Mac

A Console feature must work here the day it ships. The table under "Parity
with the Mac" in the main README records each feature's phone path, and a
change to the Console updates that table in the same commit.

## Animated widget (Home Screen and CarPlay Dashboard)

**MIST (animated)** is a Home Screen small widget in which the crystal idles
and does a fidget every few minutes (happy, curious, thinking). CarPlay shows
any `systemSmall` widget from iOS 26 on without a CarPlay entitlement, so the
widget goes on the car's Dashboard too (Settings, General, CarPlay, your car).

A widget is a series of snapshots, so the motion uses WidgetKit's private
clock-hand rotation through [ClockHandKit](https://github.com/giljihun/ClockHandKit)
(MIT, pinned in `project.yml`). Each frame is behind a large arc mask that
turns with the clock, so one frame at a time is in view. The mask method comes
from [KeyringWidget](https://github.com/giljihun/KeyringWidget) (MIT). The
frames are 32 per clip from `mist-anims/dist/webp/classic`, in
`MISTWidget/Resources/Frames`. If Apple stops the private effect, the widget
shows a still crystal.

## Widgets (Lock Screen and Home Screen)

`MISTWidget/` is a WidgetKit extension embedded in the app: two launchers,
**MIST** (opens the Console) and **MIST: new chat** (opens straight into a
fresh chat, via `mist://new`), in the Lock Screen circular, rectangular and
inline forms plus a Home Screen small. The app icon's long-press menu has a
**New chat** item too (`QuickActions.swift`, `UIApplicationShortcutItems` in
`project.yml`). Add them the usual way: long-press the
Lock Screen, Customize, tap the widget area, find MIST. Nothing runs on the
phone, so there is nothing live to show; the widgets carry no shared state on
purpose (an App Group would add an entitlement to the signing story for a
subtitle nobody needs). If MIST does not appear in the gallery right after an
install, open the app once and look again.

## Offline copy of every chat

`ChatCache` keeps every chat on the phone as text (`GET /sessions/<id>/transcript`,
built by `transcript.py`: the user's text, MIST's text, one line per tool
call; no thinking, no tool output). It syncs after every successful connect:
the registry is compared with the index, chats with newer activity are fetched
newest first two at a time, closed chats are dropped. When the Mac is out of
reach the status card offers **read cached chats**, a read-only list with
title search and a transcript view; the same reader and a sync/clear control
live in the app's settings under "offline copy". Storage is Application
Support/chats (index.json plus one JSON per chat).

## Pairing

On the Mac: MIST settings, **phone**, switch on **remote access**. The section
shows a QR code and the addresses the Mac answers on. In the app: **scan the
pairing code**. The code carries the address list, the pairing token, and the
discovery URL. Rotating the token on the Mac invalidates every phone.

## Finding the Mac

Two rounds, on every launch, every return to the foreground, every network
change the phone sees (`NWPathMonitor`), and whenever the page reports its
event stream down for more than a few seconds:

1. Race every address the phone remembers (`GET /remote/ping`, in parallel)
   and take the first *by list order* that answered. If none did and the
   pairing carried a discovery URL, read that document (the Mac publishes its
   whole current address list there, through the share Worker's KV, whenever
   it changes) and race what it says.
2. Ask that Mac for its current list (`/remote/config`, LAN first) and race
   it again. A better address that answers replaces the first find.

Round two is what makes the **hotspot** case direct. Tethered to the phone,
the Mac takes a fresh `172.20.10.x` address that nothing the phone remembers
would reach; the tunnel (if on) still answers, so round one lands there, then
round two learns the tether address and moves to it. Traffic then stays on
the tether link instead of going out through Cloudflare and back through the
phone's own cellular twice. With the tunnel off, the discovery document
carries the tether address instead (the Mac republishes within ~15 s of
joining a network).

While the Mac is out of reach the app looks again every 15 s.

Away from home there are two lanes, chosen on the Mac:

- **Cloudflare quick tunnel** (`keep a Cloudflare tunnel up`): the Console
  keeps a `cloudflared` quick tunnel running and publishes its
  `*.trycloudflare.com` URL. Free, no account, https. Its origin is a
  loopback-only listener (`ORIGIN_PORT`, the Console's port plus 1000) that
  the guard treats as never local, so the tunnel is untouched by a VPN's LAN
  rules (Mullvad's "local network sharing: block" included) and survives the
  Mac hopping networks with the same URL. The URL only changes when the
  cloudflared process restarts, which is what the discovery lookup is for.
- **Your own address**: a Tailscale MagicDNS name or anything that resolves to
  the Mac. Sturdier, needs Tailscale (or similar) on both devices.

## Build and install

```sh
cd ios
cp Config/Signing.xcconfig.example Config/Signing.xcconfig   # set DEVELOPMENT_TEAM
scripts/build.sh            # unsigned compile check
scripts/build.sh --device   # signed Release build
scripts/install.sh          # build + install + launch on the paired iPhone (Wi-Fi works)
```

Requirements: Xcode with the iOS platform, `brew install xcodegen`, an Apple
developer team (a paid team signs for a year; a free one for seven days).
Install needs the phone paired to this Mac in Xcode once, unlocked, and on
the same network. The app is registered in the harness `ios-sideload`
config, so `ios-sideload/refresh.py` can re-sign it with the others.

## Gotchas

- **Plain http on the LAN** needs `NSAllowsLocalNetworking`; a Tailscale or
  other user-entered http address is not "local" to ATS, so the plist also
  sets `NSAllowsArbitraryLoads`. The only server the app talks to is the one
  it was paired with.
- **The cookie has to be set by a navigation**, not by URLSession: WKWebView
  keeps its own jar. The shell loads a form `POST /remote/login` in the web
  view; the 303 lands on `/` with the cookie set, and the event stream carries
  it from then on. The JSON login the shell does first is only a token check.
- **`.local` resolution and any LAN request** trigger iOS's local-network
  permission prompt on first use; until it is answered the probe fails and
  the next attempt succeeds.
- **The keyboard**: iOS shrinks the visual viewport and leaves the layout
  viewport alone, so the page tracks `visualViewport.height` into `--vvh`
  (app.js) and sizes the body from it. Do not "fix" this in Swift by
  resizing the web view; the page already handles it.
- **Text size is a CSS zoom on the root**, and a px length inside it renders
  zoomed. Anything sized from a measured viewport value (`--vvh`) has to be
  divided by that zoom first, or a 125% Console gets a body 25% taller than
  the screen and the top bar scrolls off. The body is pinned
  (`position: fixed`) on phones so nothing can scroll the document anyway.
- **The web view never scrolls as a document** (`bounces = false`); the
  transcript is its own scroller. If something starts rubber-banding, a
  layout change let the document grow past the viewport.
- **A VPN with LAN blocking on either device** (Mullvad's default on the Mac)
  kills the direct path; the app falls through to the tunnel, which works
  through the VPN. `mullvad lan set allow` on the Mac restores the direct
  path while it is up.
