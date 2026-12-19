"""Report standard cursor shapes briefly after guarded pointer input."""
import asyncio
import json
import logging
import time

from AppKit import NSCursor

from agent.macos import mouse
from agent.macos.shared_window import on_main

logger = logging.getLogger(__name__)


def signature(cursor):
    # System cursors are copies. Compare logical dimensions and the active
    # pixel rather than object identity or scale-dependent image encodings.
    return tuple(cursor.image().size()), tuple(cursor.hotSpot())


def current_shape(surface):
    x, y = mouse.current_position()
    if surface["kind"] == "window":
        if mouse.window_hit_at(x, y) != surface["id"]:
            return "arrow"
    elif not (surface["x"] <= x < surface["x"] + surface["width"]
              and surface["y"] <= y < surface["y"] + surface["height"]):
        return "arrow"

    # currentCursor() would report the background agent's own cursor.
    read = getattr(NSCursor, "currentSystemCursor", None)
    cursor = read() if read else None
    if cursor is not None:
        key = signature(cursor)
        if key == signature(NSCursor.pointingHandCursor()):
            return "pointer"
        if key == signature(NSCursor.IBeamCursor()):
            return "text"
    return "arrow"


class CursorReporter:
    def __init__(self, websocket):
        self.websocket = websocket
        self.task = self.last = self.binding = None

    def reset(self):
        if self.task is not None:
            self.task.cancel()
        self.task = self.last = self.binding = None

    def after_input(self, surface, control_id):
        if not control_id:
            return
        binding = (control_id, surface["id"])
        if self.binding != binding:
            self.reset()
            self.binding = binding
        self.surface = surface
        self.until = time.monotonic() + .20
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._report())

    async def _report(self):
        try:
            # Allow the move pump and the target app to process the event.
            # Continuous movement extends one sampler instead of queuing work.
            while time.monotonic() < self.until:
                await asyncio.sleep(.06)
                shape = await on_main(lambda: current_shape(self.surface))
                if shape != self.last:
                    control_id, surface_id = self.binding
                    await self.websocket.send(json.dumps(dict(
                        type="cursor.shape", controlId=control_id, surfaceId=surface_id, shape=shape)))
                    self.last = shape
        except Exception:
            logger.debug("Cursor feedback unavailable", exc_info=True)
