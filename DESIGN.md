# Design lock: Operations dashboard

Scope: `static/ops.html`, `static/ops.css` and `static/ops.js`, the full-screen view of the launchd jobs and the Discord alerts. The chat UI has its own look (README, "Look: theme, font, text size"). Each later edit of the dashboard obeys this file.

Alex picked the direction on 2026-12-10:

- a control-room layout: one dense table of every job, with a detail pane on the right
- a HUD skin
- a run-history strip in each row
- "needs attention" as the default view

The dashboard has one fixed skin. It does not follow the Console theme picker.

## References

The layout references are working tools:

- [LaunchControl](https://www.soma-zone.com/LaunchControl/) for the job table and the detail pane
- [Uptime Kuma](https://github.com/louislam/uptime-kuma) for the run strips
- [Healthchecks](https://healthchecks.io/) for the attention-first view

The skin is the language of a film head-up display: thin cyan lines on a near-black surface, panels with cut corners, and captions in wide capitals.

## Type

| Role | Family | Weights | Token |
| --- | --- | --- | --- |
| UI text, captions, buttons | Chakra Petch (OFL) | 400, 500, 600, 700 | `--ui` |
| Data: labels, numbers, times, paths, logs | JetBrains Mono (OFL) | 400, 600 | `--mono` |

A caption is uppercase with a letter spacing of .14em, at 10.5 to 12px. The two families are in `static/fonts/`.

## Palette: five tokens

| Token | Value | Use |
| --- | --- | --- |
| `--hud-void` | `#050b12` | page background |
| `--hud-panel` | `#0b1622` | panel and table surface |
| `--hud-line` | `#1c3a4f` | each border, rule and grid line |
| `--hud-arc` | `#4fd8ff` | the one accent: the active view, the selected row, the primary button, the ring |
| `--hud-text` | `#d9f3ff` | text |

The text token has two lower steps: `--hud-dim` `#8fb3c7` for secondary text and `--hud-faint` `#5d7f93` for captions.

Status colors are reserved for state, and a state always shows an icon and a word with the color:

| State | Value |
| --- | --- |
| good | `#0aac23` |
| warning | `#fbb315` |
| serious | `#f18a59` |
| critical | `#dc3c3d` |
| off | `#5d7f93` |

Charts use two data marks, `--data-1` `#22a6cf` and `--data-2` `#e24d8b`. The palette validator of the dataviz skill passed them on `--hud-panel`. A run strip draws a clean run in `--data-1` and a live run in `--hud-arc`. A failed, killed or deferred run gets its status color.

## Space and shape

- Spacing is on an 8px scale: 8, 16, 24, 32, 48 (`--s1` to `--s5`). Dense rows also use 12px (a half step), and 4 to 6px of vertical padding inside a compact table cell.
- One border radius: 0. Each element is square.
- One chamfer: a 12px cut on the top-left and bottom-right corners of a panel (`--chamfer`).

## Effects: no gradients or shadows unless listed here

1. Page background: one radial glow at the top (the accent at 11%) and a 32px grid of lines (the line token at 20%).
2. Accent line under the active view and the header mark: a glow of 10 to 12px.
3. Hero numeral: a text glow of 22px at 40%.
4. Ring arc: a drop shadow of 5px at 65%.
5. Button hover and focus: a glow of 14px at 25%. The quiet and danger buttons have none.
6. Dialog scrim: a full-page shade at 72%.
7. Selected row: an inset 2px accent bar.

## Motion

1. `rise`: each tile enters one time (0.32 s, 8px), on the first load only.
2. `turn`: the tick ring makes one turn in 90 s.
3. `ping`: the live dot pulses one time after each read.
4. The ring arc eases to a new value in 0.8 s.

`prefers-reduced-motion: reduce` stops the entrance, the turn and the ease.

A loop must be an element of its own, so that the compositor moves one cached layer. `bin/webview-cost` measured the page on 2026-12-10 (1440 x 900, 20 s, the load included): 2.0% CPU in the web process and 0.2% in the GPU process, against 1.6% and 0.2% with no turn. The first build drew the ticks as a circle inside the ring, and WebKit then painted the ring again for each frame: 7.2% and 5.4%. Measure before another loop is added.

## Components

Beer CSS 5.0.3 supplies the fields, switches, chips, tabs, buttons, tables and the dialog. The page sets the role variables of Beer CSS from the tokens above. uPlot 1.6.32 draws the time-series charts. Material Symbols (Sharp cut, the Console's subset font) supplies each icon. No emoji is an icon.

## Data rules

- Text from a log, a plist, a banner or Discord is data from outside. It goes into the page with `textContent`, never with `innerHTML`.
- A chart has one y axis, a legend when it has two or more series, and text in the text tokens.
- The phone (under 760px) gets the same view as one column. A table row becomes a card, and the detail pane becomes a full-screen sheet.
- No control is behind a sideways scroll. Under 1400px the Discord view shows its tiles two for each row and its panels one below the other.

## Chat controls

A control that opens a MIST chat about an item uses the `chat` icon. The top bar and the detail pane have an outlined button with a label ("Ask MIST", "Chat"). A row, a finding or an alert has the icon alone, in `--hud-dim`, and the icon takes the accent on hover. These controls add no color, no effect and no motion.
