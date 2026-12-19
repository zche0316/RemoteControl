"""Bounded input intake with replaceable motion and ordered discrete actions."""
import asyncio
from collections import deque
import json
import logging
import time

logger = logging.getLogger(__name__)
CONTINUOUS = {'mouse.move', 'mouse.scroll', 'surface.match'}


class InputStream:
    def __init__(self, websocket, limit=128, max_age=.15):
        self.websocket, self.limit, self.max_age = websocket, limit, max_age
        self.queue = deque()
        self.changed = asyncio.Condition()
        self.done, self.error, self.task = False, None, None
        self.merged = self.dropped = self.processed = self.peak = 0
        self.max_wait = self.max_work = 0.
        self.slow_kind = None
        self.report_at = time.monotonic()
        self.current_received = None
        self.current_kind = None

    @property
    def current_stale(self):
        return (self.current_kind in {'mouse.move', 'mouse.scroll'}
                and self.current_received is not None
                and time.monotonic() - self.current_received > self.max_age)

    async def _read(self):
        try:
            async for raw in self.websocket:
                try:
                    data = json.loads(raw)
                except (ValueError, TypeError):
                    data = None
                kind = data.get('type') if isinstance(data, dict) else None
                now = time.monotonic()
                async with self.changed:
                    # Only a different destination makes the previous hover obsolete.
                    # Preserve same-point hover checks and their blocked-input replies.
                    if kind == 'mouse.click' and self.queue and self.queue[-1][2] == 'mouse.move':
                        hover = self.queue[-1][3]
                        if (hover.get('surfaceId') == data.get('surfaceId')
                                and all(k in data and k in hover for k in ('nx', 'ny'))
                                and (hover['nx'], hover['ny']) != (data['nx'], data['ny'])):
                            self.queue.pop()
                            self.dropped += 1
                    if (self.queue and kind in CONTINUOUS and self.queue[-1][2] == kind
                            and self.queue[-1][3].get('surfaceId') == data.get('surfaceId')
                            and (kind != 'surface.match' or self.queue[-1][3] == data)):
                        previous = self.queue[-1][3]
                        # Scroll accumulation is bounded in time and never crosses
                        # a click/key boundary or a different surface.
                        if (kind == 'mouse.scroll' and previous.get('surfaceId') == data.get('surfaceId')
                                and now - self.queue[-1][4] <= self.max_age
                                and all(type(d.get(k)) is int for d in (previous, data) for k in ('dx', 'dy'))):
                            data = dict(data, dx=previous['dx'] + data['dx'], dy=previous['dy'] + data['dy'])
                            raw = json.dumps(data)
                        started = self.queue[-1][4]
                        if kind == 'mouse.scroll' and now - started > self.max_age:
                            started = now
                        self.queue[-1] = (raw, now, kind, data, started)
                        self.merged += 1
                    else:
                        if len(self.queue) >= self.limit and kind in CONTINUOUS:
                            self.dropped += 1
                            continue
                        await self.changed.wait_for(lambda: len(self.queue) < self.limit)
                        self.queue.append((raw, now, kind, data, now))
                        self.peak = max(self.peak, len(self.queue))
                    self.changed.notify_all()
        except Exception as exc:
            self.error = exc
            # A closed transport must not drain previously received input.
            self.queue.clear()
        finally:
            async with self.changed:
                self.done = True
                self.changed.notify_all()

    async def __aiter__(self):
        self.task = asyncio.create_task(self._read(), name='control-input-reader')
        while True:
            async with self.changed:
                await self.changed.wait_for(lambda: self.queue or self.done)
                if not self.queue:
                    if self.error is not None:
                        raise self.error
                    return
                raw, received, kind, _, started = self.queue.popleft()
                self.changed.notify_all()
            now = time.monotonic()
            age = now - received
            self.max_wait = max(self.max_wait, age)
            if kind in {'mouse.move', 'mouse.scroll'} and (age > self.max_age or
                    (kind == 'mouse.scroll' and now - started > self.max_age)):
                self.dropped += 1
                continue
            self.current_received, self.current_kind = received, kind
            yield raw
            self.processed += 1
            duration = time.monotonic() - now
            if duration > self.max_work:
                self.max_work, self.slow_kind = duration, kind
            if time.monotonic() - self.report_at >= 5:
                self.report()

    def report(self):
        logger.info('input timing processed=%s merged=%s dropped=%s queue=%s peak=%s max_wait_ms=%.1f max_work_ms=%.1f slow_type=%s',
                    self.processed, self.merged, self.dropped, len(self.queue), self.peak,
                    self.max_wait * 1000, self.max_work * 1000, self.slow_kind)
        self.report_at = time.monotonic()
        self.processed = self.merged = self.dropped = self.peak = 0
        self.max_wait = self.max_work = 0.
        self.slow_kind = None

    async def close(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self.queue.clear()
        self.report()
