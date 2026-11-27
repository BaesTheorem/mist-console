# MIST Console: movement

Brief started 2026-11-26. No direction is selected at this time.

## What Alex asked for

The Console must look more alive, with blue lines that pulse or move, and it must look impressive.

## The problem

The Console shows the condition of a chat with small marks: a status badge, a spinner row, a rail marker, the crystal clip. The frame of the window does not change when MIST works. A screenshot of a chat with no turn and a screenshot of a chat in a turn look almost the same.

## One rule for all three directions

Each movement shows something that occurred in the chat: you type, you send, MIST thinks, a tool runs, a word of the reply arrives, the turn ends, a second chat works in the background. When no turn runs, the movement is small or it stops. A line that moves with no cause is decoration, and after an hour decoration is noise.

## Limits

- Text contrast. `static/style.css` holds the wallpaper to a peak color of `#112635`. I measured it again for this brief: body text 12.0:1, the dimmest chrome text 4.9:1. Movement behind transcript text must keep these numbers, or it must keep the text clear with a different method.
- WebKit restyle cost. No custom property on `<html>` or `#logs` changes for each frame, and no message gets a new element. The README section "Load speed" gives the measured cost of each.
- Memory. No animated image changes its source. The README section "Memory relief" gives the cause.
- Energy. The Mac is an 8 GB Air. Movement stops when the window is hidden. The work that follows this brief sets a cost limit and measures against it.
- Phone. Each direction has a phone path in the same commit, and a row in the README parity table.
- The "Reduce motion" setting of the system. Each movement has a version that does not move.
- The look of the app: flat, sharp, 1px hairlines, Raleway. The light in this brief is the only light effect in the app, and `DESIGN.md` will record it.

## The three directions

Each mockup is the body of the Console's own `index.html` with its own stylesheets, and the app scripts removed. One script plays one turn in a loop of 16 seconds. The crystal is drawn live from the `mist-anims` code.

| | A. Conduit | B. Field | C. Signal |
| --- | --- | --- | --- |
| Mood | The frame is a live wire, and MIST's attention is the current. | The crystal has a field, and you see it breathe. | An instrument panel. Each line is a reading. |
| Type | Raleway, with Josefin Sans capitals for labels | Raleway, with Poiret One for the brand word | Raleway, with a monospace face for readouts |
| Accent | `#5AB8FF`, the halo of the crystal | `#3D92EC`, the body of the crystal | `#86E0F2`, the middle tone of the crystal |
| Reference | [huly.io](https://huly.io): a beam of blue light hits the app window and lights its edge | [earth.nullschool.net](https://earth.nullschool.net): a physical field drawn as lines that move | [iss-sim.spacex.com](https://iss-sim.spacex.com): thin HUD lines with live numbers |
| Where it is | On borders. Nothing moves behind text. | Behind the transcript | A 44px band at the top of the chat, the gutter, the composer edge, the rail rows |
| Files | `Conduit.html`, `conduit.gif` | `Field.html`, `field.gif` | `Signal.html`, `signal.gif` |

**Conduit.** Light moves along the hairlines that the Console has at this time. Your message goes from the send button, up the rail edge, to the crystal. The frame of the chat holds a charge while MIST thinks. A tool call lights its card. The reply comes down a line in the gutter, and each new word arrives bright and then cools. One slow pulse shows that the Console is on.

**Field.** Lines of force go out of the top tip of the wallpaper crystal and come back to the bottom tip. They are the field lines of an electric dipole, drawn in 3D, and they turn slowly. Light moves along them. The field becomes tighter and faster while MIST thinks. A ring appears for a tool call. Each word sends a pulse out. The chrome does not move.

**Signal.** A trace below the top bar records the turn: a heartbeat when no turn runs, a slow wave for thought, square pulses for a tool, one burst for each word. A readout shows the time of the turn or the tokens for each second. A spine in the gutter connects the messages. The composer edge shows a ripple for each key. The crystal sends a ring when a message arrives.

## Measurements

Cost of each mockup, live in the system WKWebView at 60 frames for each second (`bin/webview-cost`, 16 s, 1120 × 728 at 2x). Each figure is the increase above the same page with no movement layer. The mockups draw each frame in full, also when nothing occurs, so the feature in the app must cost less than this.

| Direction | WebContent CPU | GPU process CPU |
| --- | --- | --- |
| A. Conduit | +3.9% | +4.2% |
| B. Field | +13.1% | +30.2% |
| C. Signal | +4.3% | +10.9% |

The page with no movement layer used 6.9% and 31.7%, because the mockup draws the crystal on canvases in each frame. A first run on an earlier version of the pages gave figures within 1.2 points of these.

Conduit and Signal can draw nothing between turns, so their cost then can be zero. Field moves at all times.

Contrast applies to Field only, because the two other directions put nothing behind text. In the empty part of the chat, 0.2% of the pixels are brighter than `#112635` with no turn, and 1.0% in a tool call. The bright pixels are the points of light that move. The mockup keeps text clear with a dark edge (`text-shadow`) on transcript text. The cost of that edge on a long chat is not measured.

## How I examined the references

I opened each reference on 2026-11-26 in headless Chromium and read the screenshot. Awwwards answers 403 to a page load from a script, so I opened no Awwwards page. Three searches of Awwwards and Dribbble found no nearer example.

Examined and not used:

- vercel.com: the home page has no line beams at this time.
- evervault.com and clerk.com: no lines at the top of the page.
- linear.app, lusion.co and igloo.inc: not loaded after 7 s in the test.
- arwes.dev: no connection.

## Make the mockups again

```bash
cd design/handoff/2026-11-26
python3 src/build.py                                  # Conduit.html, Field.html, Signal.html
../../../bin/page-loop gif Conduit.html conduit.gif   # 320 frames, 20 fps
../../../bin/webview-cost "$PWD/Conduit.html" 16      # cost in the real engine
```

The pages and the GIFs are outputs of these commands, and git ignores them. `conduit.png`, `field.png` and `signal.png` are one frame of each.
