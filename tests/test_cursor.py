import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

from AppKit import NSApplication, NSCursor
from agent.macos import cursor


class CursorTests(unittest.IsolatedAsyncioTestCase):
    def test_standard_shapes_and_unshared_window(self):
        NSApplication.sharedApplication()
        surface = dict(kind="window", id=7)
        with (patch.object(cursor.mouse, "current_position", return_value=(50, 20)),
              patch.object(cursor.mouse, "window_hit_at", return_value=7) as hit,
              patch.object(cursor, "NSCursor", wraps=NSCursor) as api):
            for native, expected in [(NSCursor.arrowCursor(), "arrow"),
                                     (NSCursor.pointingHandCursor(), "pointer"),
                                     (NSCursor.IBeamCursor(), "text"), (None, "arrow")]:
                api.currentSystemCursor.return_value = native
                self.assertEqual(cursor.current_shape(surface), expected)
            hit.return_value = 8
            api.currentSystemCursor.reset_mock()
            self.assertEqual(cursor.current_shape(surface), "arrow")
            api.currentSystemCursor.assert_not_called()

    async def test_single_sampler_deduplicates_and_resets(self):
        socket = AsyncMock()
        reporter = cursor.CursorReporter(socket)
        surface = dict(id=7)
        with patch.object(cursor, "current_shape", return_value="text"):
            reporter.after_input(surface, "a")
            first = reporter.task
            reporter.after_input(surface, "a")
            self.assertIs(first, reporter.task)
            await first
            socket.send.assert_awaited_once()
            self.assertEqual(json.loads(socket.send.await_args.args[0]),
                             dict(type="cursor.shape", surfaceId=7, controlId="a", shape="text"))
            reporter.after_input(surface, "a")
            reporter.reset()
            await asyncio.sleep(0)
            socket.send.assert_awaited_once()
            reporter.after_input(surface, "b")
            await reporter.task
            self.assertEqual(json.loads(socket.send.await_args.args[0])["controlId"], "b")
