import asyncio
import json
import unittest
from agent.input_stream import InputStream


class Socket:
    def __init__(self, messages):
        self.messages = messages

    async def __aiter__(self):
        for message in self.messages:
            yield json.dumps(message)


class InputStreamTests(unittest.IsolatedAsyncioTestCase):
    async def collect(self, messages, **opts):
        stream = InputStream(Socket(messages), **opts)
        try:
            result = []
            async for raw in stream:
                self.assertLessEqual(len(stream.queue), stream.limit)
                result.append(json.loads(raw))
            return result, stream
        finally:
            await stream.close()

    async def test_large_move_burst_keeps_only_latest_position(self):
        result, _ = await self.collect([dict(type='mouse.move', x=i) for i in range(1000)])
        self.assertEqual(result, [dict(type='mouse.move', x=999)])

    async def test_click_and_key_boundaries_preserve_order(self):
        messages = [dict(type='mouse.move', x=1), dict(type='mouse.move', x=2),
                    dict(type='mouse.down'), dict(type='mouse.move', x=3),
                    dict(type='mouse.up'), dict(type='key.down'), dict(type='key.up')]
        result, _ = await self.collect(messages)
        self.assertEqual(result, messages[1:])

    async def test_scroll_merges_at_latest_position_without_crossing_click(self):
        result, _ = await self.collect([
            dict(type='mouse.scroll', surfaceId=42, dx=1, dy=2, nx=.1),
            dict(type='mouse.scroll', surfaceId=42, dx=3, dy=4, nx=.2),
            dict(type='mouse.click'), dict(type='mouse.scroll', surfaceId=42, dx=1, dy=1)])
        self.assertEqual(len(result), 3)
        self.assertEqual((result[0]['dx'], result[0]['dy'], result[0]['nx']), (4, 6, .2))
        self.assertEqual(result[1]['type'], 'mouse.click')

    async def test_slow_action_discards_old_motion_but_keeps_key_release(self):
        stream = InputStream(Socket([dict(type='mouse.click'), dict(type='mouse.move'),
                                     dict(type='mouse.scroll', dx=0, dy=1), dict(type='key.up')]), max_age=.005)
        result = []
        try:
            async for raw in stream:
                result.append(json.loads(raw)['type'])
                if len(result) == 1:
                    await asyncio.sleep(.02)
            self.assertEqual(result, ['mouse.click', 'key.up'])
            self.assertGreater(stream.max_work, .005)
        finally:
            await stream.close()

    async def test_queue_is_bounded_and_discrete_actions_are_not_lost(self):
        messages = [dict(type='key.up', index=i) for i in range(30)]
        result, stream = await self.collect(messages, limit=3)
        self.assertEqual(result, messages)
        self.assertLessEqual(stream.peak, 3)

    async def test_disconnect_discards_pending_actions(self):
        class Closed(Socket):
            async def __aiter__(self):
                yield json.dumps(dict(type='mouse.click'))
                raise RuntimeError('transport closed')
        stream = InputStream(Closed([]))
        result = []
        try:
            with self.assertRaisesRegex(RuntimeError, 'transport closed'):
                async for raw in stream:
                    result.append(raw)
            self.assertEqual(result, [])
        finally:
            await stream.close()

    async def test_click_supersedes_only_adjacent_motion_on_its_surface(self):
        move = dict(type='mouse.move', surfaceId=7, nx=.1, ny=.2)
        click = dict(type='mouse.click', surfaceId=7, nx=.6, ny=.8)
        other = dict(move, surfaceId=8)
        key = dict(type='key.down')
        result, _ = await self.collect([move, click, other, click, move, key, click])
        self.assertEqual(result, [click, other, click, move, key, click])
