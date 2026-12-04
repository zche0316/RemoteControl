# Foreground window control

Screen pixels are captured only by the browser's `getDisplayMedia()` flow.
RemoteAgent does not capture video. Before controlling a window, the webpage
sends `surface.select` and RemoteAgent enters desktop window-selection mode.
Move the pointer over the real shared window to see a green outline and its
application/title, click it, then select **Allow control**. **Choose another**
returns to hover selection; Escape, right-click or **Cancel** exits without
authorizing input. The selection click is consumed by the overlay instead of
being delivered to the underlying application. Overlays cover each display and
join desktop/full-screen Spaces, so the user can switch desktops before clicking.
Only that local confirmation supplies the WindowServer ID; an initial
`surface.match` request, including one with a supplied ID, cannot authorize it.

The browser cannot prove that the selected control target matches the video.
The sharing user must check the highlighted window and its application/title.
Window titles stay local in the picker and are not sent to the meeting database.

Cancel, a 120-second timeout, or a dropped connection dismisses the picker
without enabling input. A replaced capture or deliberate disconnect requires another
confirmation. An abnormal transport disconnect retains the confirmed target in memory
for 60 seconds. Only the same meeting, capture and control session with its private
resume credential can reclaim it; the owning process and exact window are checked
again. Manual pause remains paused. Expired credentials, Agent restart and closed
targets require local confirmation again. Offline input is discarded, never replayed. Refreshes track the confirmed ID across window moves and resizes.
Before binding a confirmed target on another Space, the agent can activate
its owning application and retry the exact ID while Accessibility populates
its windows. If the app still exposes no matching AX window, selection fails
without choosing a different window. Input still requires visible geometry,
focus and hit-test checks. Screen sharing itself continues
if confirmation is cancelled.

The webpage requests `foregroundControl: true` on `surface.match`. The agent
uniquely associates the window with its owning application's Accessibility
window, activates that application, and raises the selected window. The agent
confirms the actual focused window before allowing input. An ambiguous native
window association pauses control instead of raising an arbitrary app window.

Four green, click-through, non-activating panels follow the window's edges.
The three-point inset keeps the border visible at display edges. The final hit
test skips only these explicitly registered, mouse-transparent panel IDs.
The panels never become the key window. Move
and resize updates come from current WindowServer bounds, including displays
with negative coordinates.

Once confirmed, the window stays authorized when it is covered, moved to
another Space, minimized, or loses focus. Periodic refresh and pointer hover
never activate a window. A covered hover is dropped without pausing the
session. Before a click, drag button action, scroll or keyboard event, the
agent restores and activates the same confirmed window and then checks the
actual input destination. Activation retries are limited to that input action.
If the destination is still covered, the event is discarded and authorization
remains intact for the next action; nothing is sent to the covering window or
the desktop. A closed target never transfers authorization to another window.

**Pause control** remains a deliberate latch: refresh and input cannot clear
it. **Resume control** sends `surface.activate`; stopping sharing or
deliberately closing the connection revokes the selection. Accessibility permission is
required for activation and input.

The final per-point WindowServer hit check and the focused-window keyboard
check remain active. A successful Raise request does not guarantee that a
different window cannot appear before a subsequent click.

## Verification

```sh
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python tests/manual_continuous_window_smoke.py
.venv/bin/python tests/manual_shared_window_smoke.py --existing-window
```

The continuous native smoke check creates two disposable Cocoa windows. It
checks repeated cover/restore without Resume, minimize/restore, manual pause,
and target closure. It sends no mouse clicks or keyboard input and restores
the previously active application on exit. This does not replace a two-person
browser session test. The original `manual_shared_window_smoke.py` also retains
the strict legacy-mode checks; `--existing-window` inspects the frontmost real
app without clicking, typing, moving, resizing, minimizing, or closing it.

## Input latency

The WebSocket reader runs independently from input execution. Consecutive mouse
moves keep the latest position; consecutive wheel events for the same target
combine within a 150 ms window. Continuous updates older than 150 ms are dropped,
and matching refreshes coalesce only when identical. Click and key boundaries
are preserved. The intake queue is limited to 128 entries; discrete input uses
backpressure rather than silently losing key/button releases. A failed transport
discards its pending input. Native hit and focus checks remain mandatory.

Every five seconds of processed input, and on disconnect, `input timing` reports
processed, merged and dropped counts, queue depth, peak depth, maximum queue wait
and processing duration. It records no coordinates, keystrokes or credentials.
These timings start at Agent receipt and do not measure browser/WebRTC delay.
