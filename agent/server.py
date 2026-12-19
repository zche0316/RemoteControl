"""Localhost WebSocket server that dispatches mouse commands."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import threading
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from agent.macos import keyboard, mouse
from agent.macos.cursor import CursorReporter
from agent.macos.shared_window import WindowPresentation
from agent.macos.window_picker import select_window
from agent import connection_status
from agent.window_grants import WindowGrants, control_context
from agent.input_stream import InputStream
from agent.protocol import (
    KeyDown,
    KeyReleaseAll,
    KeyUp,
    MouseClick,
    MouseDown,
    MouseMove,
    MouseScroll,
    MouseUp,
    Ping,
    ProtocolError,
    ScreenInfo,
    SurfaceMatch,
    error_response,
    ok_response,
    parse_message,
)

logger = logging.getLogger(__name__)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
_MOVE_HZ = 90.0
_window_grants = WindowGrants()

_PAUSE_MESSAGES = {
    "preparing_window": "Restoring the confirmed window. Control will resume automatically.",
    "window_selection_required": "Select the shared window in RemoteAgent to allow control.",
    "window_selection_pending": "Waiting for local window confirmation.",
    "window_unavailable": "Shared window is unavailable. Restore it to resume control.",
    "window_not_frontmost": "Remote control paused. Bring the shared window to the front to resume.",
    "window_obscured": "Remote control paused. Move the covering window away to resume.",
    "window_focus_unavailable": "Keyboard control paused. Allow Accessibility access for RemoteAgent to resume.",
    "surface_unmatched": "Remote control paused. The shared window could not be identified.",
    "paused_by_sharer": "Remote control paused by the sharer. Select Resume control when ready.",
    "window_in_use": "Another session is controlling a window. Stop that control before resuming here.",
    "checking": "Preparing the shared window for remote control.",
    "window_binding_unavailable": "This window could not be prepared for control. Select the shared window again.",
}


class WindowControlPaused(ProtocolError):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(_PAUSE_MESSAGES[reason])


def _pause_response(reason: str, msg_type: str) -> dict[str, Any]:
    return {**error_response(_PAUSE_MESSAGES[reason], msg_type), "controlAllowed": False, "pauseReason": reason}


class MovePump:
    """Latest-wins cursor target; injects interpolated CGEvent moves off the WS read path."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._target: tuple[float, float] | None = None
        self._current: tuple[float, float] | None = None
        self._held_button: str | None = None
        self._window_id: int | None = None
        self._task: asyncio.Task[None] | None = None
        self._blocked_handler: Callable[[str], Awaitable[None]] | None = None

    def set_target(self, x: float, y: float, window_id: int | None = None) -> None:
        with self._lock:
            self._target = (float(x), float(y))
            self._window_id = window_id

    def set_held_button(self, button: str | None) -> None:
        with self._lock:
            self._held_button = button

    def set_blocked_handler(self, handler: Callable[[str], Awaitable[None]] | None) -> None:
        self._blocked_handler = handler

    def clear_blocked_handler(self, handler: Callable[[str], Awaitable[None]]) -> None:
        if self._blocked_handler is handler:
            self._blocked_handler = None

    def note_position(self, x: float, y: float) -> None:
        with self._lock:
            self._current = (float(x), float(y))
            self._target = None

    def cancel_pending(self) -> None:
        with self._lock:
            self._target = None

    def release_held(self) -> None:
        with self._lock:
            self._target = None
            button = self._held_button
            self._held_button = None
        if button is not None:
            mouse.release_button(button)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="mouse-move-pump")

    async def _run(self) -> None:
        interval = 1.0 / _MOVE_HZ
        while True:
            await asyncio.sleep(interval)
            with self._lock:
                target = self._target
                current = self._current
                held = self._held_button
                window_id = self._window_id
                self._target = None
            if target is None:
                continue
            try:
                if window_id is not None and held is None:
                    # A free cursor can enter the window from anywhere; only
                    # the destination must be safe. Drag steps remain guarded.
                    mouse.move(target[0], target[1], window_id=window_id)
                    self._current = target
                else:
                    self._current = mouse.move_interpolated(
                        target[0], target[1], origin=current,
                        drag_button=held, window_id=window_id,
                    )
            except mouse.WindowHitMismatch:
                self.release_held()
                handler = self._blocked_handler
                if handler is not None:
                    try:
                        await handler("window_obscured")
                    except Exception:
                        logger.exception("failed to publish move pause")
            except Exception:
                logger.exception("move pump failed")


_move_pump = MovePump()


def screen_info_response() -> dict[str, Any]:
    return ok_response("screen.info", windowConfirmation=True, continuousWindowControl=True, windowResume=True, **mouse.main_display_bounds())


def _pause_active_input() -> None:
    _move_pump.release_held()
    keyboard.release_all()


def dispatch(command: Any, window_id: int | None = None,
             match_point: tuple[float, float] = (0.5, 0.5),
             check_keyboard_focus: bool = False) -> dict[str, Any] | None:
    if isinstance(command, Ping):
        return ok_response("ping")

    if isinstance(command, ScreenInfo):
        return screen_info_response()

    if isinstance(command, SurfaceMatch):
        matched = mouse.match_captured_surface(command.surface, command.width, command.height, command.id)
        if not matched:
            reason = "window_unavailable" if command.id is not None else "surface_unmatched"
            return _pause_response(reason, "surface.match")
        reason = (mouse.window_control_state(matched["id"], *match_point)[0]
                  if matched["kind"] == "window" else "ready")
        if reason == "ready" and check_keyboard_focus and matched["kind"] == "window":
            reason = mouse.window_keyboard_focus_state(matched["id"], *match_point)
        return ok_response(
            "surface.match", guardedInput=True,
            controlAllowed=reason == "ready",
            pauseReason=None if reason == "ready" else reason,
            message=None if reason == "ready" else _PAUSE_MESSAGES[reason],
            **matched,
        )

    if isinstance(command, MouseMove):
        _move_pump.set_target(command.x, command.y, window_id)
        return None

    if isinstance(command, MouseDown):
        _move_pump.cancel_pending()
        mouse.down(command.x, command.y, button=command.button, window_id=window_id)
        _move_pump.note_position(command.x, command.y)
        _move_pump.set_held_button(command.button)
        return ok_response("mouse.down")

    if isinstance(command, MouseUp):
        _move_pump.cancel_pending()
        mouse.up(command.x, command.y, button=command.button, window_id=window_id)
        _move_pump.note_position(command.x, command.y)
        _move_pump.set_held_button(None)
        return ok_response("mouse.up")

    if isinstance(command, MouseClick):
        _move_pump.cancel_pending()
        _move_pump.set_held_button(None)
        mouse.click(command.x, command.y, button=command.button,
                    window_id=window_id, clicks=command.clicks)
        _move_pump.note_position(command.x, command.y)
        return ok_response("mouse.click")

    if isinstance(command, MouseScroll):
        _move_pump.cancel_pending()
        mouse.scroll(command.x, command.y, dx=command.dx, dy=command.dy, window_id=window_id)
        _move_pump.note_position(command.x, command.y)
        return ok_response("mouse.scroll")

    if isinstance(command, KeyDown):
        keyboard.down(command.code, list(command.modifiers))
        return ok_response("key.down")

    if isinstance(command, KeyUp):
        keyboard.up(command.code, list(command.modifiers))
        return ok_response("key.up")

    if isinstance(command, KeyReleaseAll):
        keyboard.release_all()
        return ok_response("key.releaseAll")

    raise ProtocolError(f"unhandled command: {type(command).__name__}")


async def handle_client(websocket: ServerConnection) -> None:
    peer = websocket.remote_address
    logger.info("client connected: %s", peer)
    loop = asyncio.get_running_loop()
    connection_status.add(websocket, lambda: loop.call_soon_threadsafe(
        lambda: asyncio.create_task(websocket.close(code=4000, reason="Disconnected from RemoteAgent menu"))))
    _move_pump.start()
    matched_surface: dict[str, Any] | None = None
    last_window_point = (0.5, 0.5)
    check_keyboard_focus = False
    presentation = WindowPresentation(continuous=True)
    foreground_control = False
    bound_surface = None
    context = None
    grant_token = None

    async def publish_move_pause(reason: str) -> None:
        cursor.reset()
        keyboard.release_all()
        if foreground_control and presentation.continuous is True:
            # A hover cannot permanently stop the controller before its click.
            # The move pump already releases unsafe drags; never replay them.
            if reason in {"window_obscured", "window_not_frontmost", "window_unavailable"}:
                await websocket.send(json.dumps(ok_response("mouse.move", dropped=True)))
                return
        if foreground_control:
            await presentation.pause(reason)
        connection_status.update(websocket, state="Paused · " + reason)
        await websocket.send(json.dumps(_pause_response(reason, "mouse.move")))

    _move_pump.set_blocked_handler(publish_move_pause)
    cursor = CursorReporter(websocket)
    control_id = None
    input_stream = InputStream(websocket)
    try:
        await websocket.send(json.dumps(screen_info_response()))
        async for raw in input_stream:
            started = time.monotonic()
            guard_ms = 0.
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                await websocket.send(json.dumps(error_response("invalid JSON")))
                continue

            try:
                msg_type = data.get("type") if isinstance(data, dict) else None
                if msg_type in {"session.identify", "surface.select", "surface.resume", "surface.pause", "surface.activate"}:
                    cursor.reset()
                if msg_type == "session.identify":
                    control_id = data.get("controlId")
                    if not isinstance(control_id, str) or len(control_id) > 256:
                        control_id = None
                    next_context = control_context(data)
                    if context != next_context and grant_token is not None:
                        _window_grants.revoke(grant_token)
                        grant_token = None
                        _pause_active_input()
                        await presentation.close()
                        presentation = WindowPresentation(continuous=True)
                        bound_surface = matched_surface = None
                        foreground_control = False
                    context = next_context
                    connection_status.update(websocket, meeting=data.get("meeting"),
                                             browser=data.get("browser"), tab=data.get("tab"))
                    await websocket.send(json.dumps(ok_response("session.identify")))
                    continue
                if msg_type == "surface.resume":
                    entry = None
                    for _ in range(25):
                        state, entry = _window_grants.claim(data.get("resumeToken"), context, websocket)
                        if state != "busy":
                            break
                        await asyncio.sleep(.2)
                    if entry is None:
                        await websocket.send(json.dumps(_pause_response("window_selection_required", "surface.resume")))
                        continue
                    grant_token = data.get("resumeToken")
                    from agent.macos.shared_window import target_info
                    target = target_info(entry["surface"]["id"], include_hidden=True)
                    if (target is None or int(target.get("kCGWindowOwnerPID") or 0) != entry["pid"]
                            or websocket.state.name != "OPEN"):
                        _window_grants.revoke(grant_token)
                        grant_token = None
                        await websocket.send(json.dumps(_pause_response("window_selection_required", "surface.resume")))
                        continue
                    presentation = entry["presentation"]
                    bound_surface = entry["surface"]
                    foreground_control = True
                    # close() released ownership but retained the exact AX window.
                    # Manual pause survives reconnection without activating anything.
                    if presentation.paused_reason == "paused_by_sharer":
                        reason = await presentation.restore_paused()
                    else:
                        reason = await presentation.activate(bound_surface["id"])
                    current = mouse.match_captured_surface("window", 0, 0, bound_surface["id"])
                    if current is None:
                        await presentation.close()
                        bound_surface = matched_surface = None
                        foreground_control = False
                        _window_grants.revoke(grant_token)
                        grant_token = None
                        await websocket.send(json.dumps(_pause_response("window_selection_required", "surface.resume")))
                        continue
                    matched_surface = current
                    response = ok_response("surface.resume", **current, guardedInput=True,
                        foregroundControl=True, controlAllowed=reason == "ready",
                        pauseReason=None if reason == "ready" else reason, resumeToken=grant_token)
                    logger.info("confirmed window resumed id=%s state=%s", current["id"], reason)
                    await websocket.send(json.dumps(response))
                    continue
                if msg_type == "surface.select":
                    _window_grants.revoke(grant_token)
                    grant_token = None
                    # Only this local dialog may choose a target for the new flow.
                    _pause_active_input()
                    if foreground_control:
                        await presentation.close()
                    presentation = WindowPresentation(continuous=True)
                    foreground_control = False
                    bound_surface = matched_surface = None
                    connection_status.update(websocket, state="Waiting for local window confirmation")
                    await websocket.send(json.dumps(_pause_response("window_selection_pending", "surface.select")))
                    selected_id = await select_window(websocket)
                    if websocket.state.name != "OPEN":
                        break
                    selected = (mouse.match_captured_surface("window", 0, 0, selected_id)
                                if selected_id is not None else None)
                    if selected is None:
                        await websocket.send(json.dumps(_pause_response("window_selection_required", "surface.select")))
                        continue
                    bound_surface = selected
                    foreground_control = True
                    reason = await presentation.activate(selected_id)
                    matched_surface = selected if reason == "ready" else None
                    last_window_point = (0.5, 0.5)
                    check_keyboard_focus = False
                    grant_token = _window_grants.issue(context, websocket, presentation, selected)
                    response = ok_response("surface.select", **selected, resumeToken=grant_token, guardedInput=True,
                        foregroundControl=True, controlAllowed=reason == "ready",
                        pauseReason=None if reason == "ready" else reason)
                    connection_status.update(websocket, window=connection_status.surface_label(selected),
                        state="Connected · ready" if reason == "ready" else "Paused · " + reason)
                    await websocket.send(json.dumps(response))
                    continue
                if msg_type in {"surface.activate", "surface.pause"}:
                    if not foreground_control or not bound_surface or data.get("surfaceId") != bound_surface["id"]:
                        raise ProtocolError("captured window is not bound to this connection")
                    _pause_active_input()
                    reason = (await presentation.activate(bound_surface["id"]) if msg_type == "surface.activate"
                              else await presentation.pause())
                    current = mouse.match_captured_surface("window", 0, 0, bound_surface["id"])
                    response = ok_response(msg_type, **(current or bound_surface), guardedInput=True,
                        foregroundControl=True, controlAllowed=reason == "ready",
                        pauseReason=None if reason == "ready" else reason)
                    if reason == "ready":
                        matched_surface = current or bound_surface
                    connection_status.update(websocket, state="Connected · ready" if reason == "ready" else "Paused · " + reason)
                    await websocket.send(json.dumps(response))
                    continue
                if msg_type in {"mouse.move", "mouse.down", "mouse.up", "mouse.click", "mouse.scroll", "key.down", "key.up"}:
                    parse_message(data)  # Validate before any native focus changes.
                    if not matched_surface or data.get("surfaceId") != matched_surface["id"]:
                        raise ProtocolError("captured surface is not matched")
                    if foreground_control:
                        reason = (await presentation.focus_for_input()
                                  if presentation.continuous is True and msg_type != "mouse.move"
                                  else await presentation.refresh())
                        if reason != "ready":
                            raise WindowControlPaused(reason)
                        # Focus restoration can await a Space/restore animation.
                        # A revoked connection must never deliver the queued input.
                        if presentation.continuous is True and websocket.state.name != "OPEN":
                            break
                    if matched_surface["kind"] == "window":
                        requested_point = last_window_point
                        if msg_type.startswith("mouse."):
                            check_keyboard_focus = False
                            nx, ny = data.get("nx"), data.get("ny")
                            if (isinstance(nx, bool) or isinstance(ny, bool)
                                    or not isinstance(nx, (int, float)) or not isinstance(ny, (int, float))
                                    or not (0 <= nx <= 1 and 0 <= ny <= 1)):
                                raise ProtocolError("missing window-relative position")
                            requested_point = (float(nx), float(ny))
                        # Keep checking the point the controller most recently
                        # requested, even when it is currently covered. The
                        # periodic surface.match must not resume from an older,
                        # safe point while this point is still blocked.
                        last_window_point = requested_point
                        # WindowServer queries can stall under desktop load.
                        # Keep intake responsive while this read-only guard runs.
                        guard_start = time.monotonic()
                        reason, bounds = await asyncio.to_thread(
                            mouse.window_control_state, matched_surface["id"], *requested_point)
                        guard_ms = (time.monotonic() - guard_start) * 1000
                        if guard_ms >= 30:
                            logger.info("slow window guard type=%s guard_ms=%.1f", msg_type, guard_ms)
                        if getattr(getattr(websocket, "state", None), "name", "OPEN") != "OPEN":
                            break
                        if input_stream.current_stale:
                            input_stream.dropped += 1
                            await websocket.send(json.dumps(ok_response(msg_type, dropped=True)))
                            continue
                        if reason != "ready" or bounds is None:
                            if presentation.continuous is True and msg_type == "mouse.move":
                                _pause_active_input()
                                await websocket.send(json.dumps(ok_response("mouse.move", dropped=True)))
                                continue
                            raise WindowControlPaused(reason)
                        if msg_type.startswith("key."):
                            check_keyboard_focus = True
                            reason = mouse.window_keyboard_focus_state(matched_surface["id"], *last_window_point)
                            if reason != "ready":
                                raise WindowControlPaused(reason)
                        if msg_type.startswith("mouse."):
                            data["x"], data["y"] = mouse.window_relative_point(bounds, float(nx), float(ny))
                command = parse_message(data)
                if isinstance(command, SurfaceMatch) and command.surface != "monitor" and bound_surface is None:
                    await websocket.send(json.dumps(_pause_response("window_selection_required", "surface.match")))
                    continue
                if isinstance(command, SurfaceMatch) and foreground_control and bound_surface:
                    if command.surface != "window" or command.id not in (None, bound_surface["id"]):
                        raise ProtocolError("selecting another surface requires a new control connection")
                    # A refresh queued before the initial reply may not have
                    # received the ID yet. Pin it to the already-bound window.
                    command = SurfaceMatch(surface="window", width=command.width,
                                           height=command.height, id=bound_surface["id"])
                if isinstance(command, SurfaceMatch) and (
                    matched_surface is None or command.id != matched_surface["id"]
                ):
                    last_window_point = (0.5, 0.5)
                    check_keyboard_focus = False
                window_id = (matched_surface["id"] if matched_surface and matched_surface["kind"] == "window"
                             and not isinstance(command, SurfaceMatch) else None)
                if isinstance(command, SurfaceMatch):
                    response = await asyncio.to_thread(dispatch, command, window_id=window_id,
                        match_point=last_window_point, check_keyboard_focus=check_keyboard_focus)
                else:
                    dispatch_start = time.monotonic()
                    response = dispatch(command, window_id=window_id, match_point=last_window_point,
                                        check_keyboard_focus=check_keyboard_focus)
                    if isinstance(command, (MouseMove, MouseDown, MouseUp, MouseClick, MouseScroll)):
                        cursor.after_input(matched_surface, control_id)
                    if isinstance(command, MouseClick):
                        logger.info("click timing queue_ms=%.1f pre_dispatch_ms=%.1f guard_ms=%.1f injection_ms=%.1f",
                                    (started - input_stream.current_received) * 1000,
                                    (dispatch_start - started) * 1000, guard_ms,
                                    (time.monotonic() - dispatch_start) * 1000)
                if isinstance(command, SurfaceMatch):
                    if data.get("foregroundControl") is True and command.surface == "window":
                        if response.get("ok") and response.get("kind") == "window":
                            first_binding = bound_surface is None
                            bound_surface = {k: v for k, v in response.items() if k in
                                             {"id", "kind", "x", "y", "width", "height", "owner", "name"}}
                            foreground_control = True
                            if first_binding:
                                reason = (await presentation.pause() if data.get("startPaused") is True
                                          else await presentation.activate(bound_surface["id"]))
                            else:
                                reason = await presentation.refresh()
                            if (presentation.continuous is not True and reason == "ready"
                                    and not response.get("controlAllowed") and not first_binding):
                                reason = await presentation.pause(response.get("pauseReason") or "window_obscured")
                            response.update(foregroundControl=True, controlAllowed=reason == "ready",
                                pauseReason=None if reason == "ready" else reason,
                                message=None if reason == "ready" else _PAUSE_MESSAGES[reason])
                        elif foreground_control:
                            await presentation.pause(response.get("pauseReason") or "window_unavailable")
                            response["foregroundControl"] = True
                    matched_surface = response if response and response.get("ok") else None
                    if not response.get("controlAllowed", False):
                        _pause_active_input()
            except WindowControlPaused as exc:
                _pause_active_input()
                if foreground_control and presentation.continuous is True and exc.reason in {
                    "window_obscured", "window_not_frontmost", "window_unavailable"
                }:
                    # Keep authorization. Periodic refresh can report ready again;
                    # no input is posted to an obscuring window or the desktop.
                    logger.info("confirmed-window input deferred id=%s reason=%s", bound_surface["id"], exc.reason)
                    response = _pause_response("preparing_window", msg_type)
                else:
                    if foreground_control:
                        await presentation.pause(exc.reason)
                    response = _pause_response(exc.reason, msg_type)
            except mouse.WindowHitMismatch:
                _pause_active_input()
                if foreground_control and presentation.continuous is True:
                    response = _pause_response("preparing_window", msg_type)
                else:
                    if foreground_control:
                        await presentation.pause("window_obscured")
                    response = _pause_response("window_obscured", msg_type)
            except ProtocolError as exc:
                _pause_active_input()
                msg_type = data.get("type") if isinstance(data, dict) else None
                response = error_response(str(exc), msg_type if isinstance(msg_type, str) else None)
            except Exception as exc:
                logger.exception("dispatch failed")
                msg_type = data.get("type") if isinstance(data, dict) else None
                response = error_response(
                    f"dispatch failed: {exc}",
                    msg_type if isinstance(msg_type, str) else None,
                )

            if response is not None:
                if response.get("controlAllowed") is False or not response.get("ok"):
                    cursor.reset()
                if msg_type == "surface.match":
                    connection_status.update(websocket,
                        window=connection_status.surface_label(response),
                        state='Connected · ready' if response.get('controlAllowed') else 'Paused · ' + str(response.get('pauseReason') or 'matching shared window'))
                elif response.get('pauseReason'):
                    connection_status.update(websocket, state='Paused · ' + str(response['pauseReason']))
                await websocket.send(json.dumps(response))
    except ConnectionClosed:
        logger.info("client connection closed: %s", peer)
    except asyncio.CancelledError:
        logger.warning("client handler cancelled: %s code=%s", peer, getattr(websocket, "close_code", None))
        raise
    finally:
        cursor.reset()
        await input_stream.close()
        if foreground_control:
            try:
                await presentation.close()
            except Exception:
                logger.exception("could not clear shared-window frame")
        _window_grants.detach(grant_token, websocket, getattr(websocket, "close_code", None))
        connection_status.remove(websocket)
        _move_pump.clear_blocked_handler(publish_move_pause)
        _move_pump.release_held()
        released = keyboard.release_all()
        if released:
            logger.info("released %s held key(s) on disconnect", released)
        logger.info("client disconnected: %s code=%s reason=%s", peer,
                    getattr(websocket, "close_code", None),
                    getattr(websocket, "close_reason", None))


async def run_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> None:
    async with serve(handle_client, host, port) as server:
        sockets = server.sockets or []
        bound = ", ".join(str(s.getsockname()) for s in sockets) or f"{host}:{port}"
        logger.info("agent listening on ws://%s (bind %s)", bound, f"{host}:{port}")
        await asyncio.Future()  # run forever


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Local macOS remote-control agent (WebSocket → CGEvent mouse/keyboard)",
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help="bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="bind port (default: 8765)")
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="enable debug logging",
    )
    return parser


def _configure_logging(verbose: bool) -> None:
    handlers: list[logging.Handler] = []
    log_path = Path.home() / "Library" / "Logs" / "RemoteAgent.log"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_path))
    except OSError:
        pass
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler(sys.stderr))
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers or None,
    )


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    _configure_logging(verbose=args.verbose)
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        logger.warning(
            "binding to %s — expects localhost only",
            args.host,
        )
    listen = f"{args.host}:{args.port}"
    worker = threading.Thread(
        target=lambda: asyncio.run(run_server(host=args.host, port=args.port)),
        name="agent-ws",
        daemon=True,
    )
    try:
        worker.start()
        from agent.macos.floating import run_floating_app

        run_floating_app(listen=listen)
    except KeyboardInterrupt:
        logger.info("shutting down")
    except Exception:
        logger.exception("agent failed to start UI")
        raise


if __name__ == "__main__":
    main()
