"""Opt-in real CGEvent latency benchmark; operates only disposable fixture windows.

Run with the repository virtualenv. Saves JSON measurements under /tmp by default.
This measures local WS -> Agent -> Cocoa delivery, excluding browser video/WebRTC.
Sender, Agent and receiver use separate processes. Baseline and optimized variants
share the current queue/guards; only native polling and border updates differ.
The baseline polling implementation is pinned to commit 88db9d3. This is not a
full historical-checkout comparison. Real pointer events go only to the fixture.
"""
import objc
import ast
import argparse
import asyncio
from collections import defaultdict
import json
import logging
from pathlib import Path
import statistics
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import Mock, AsyncMock, patch
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from AppKit import (NSApplication, NSApplicationActivationPolicyAccessory, NSView,
                    NSWindow, NSBackingStoreBuffered, NSWindowStyleMaskTitled,
                    NSWorkspace, NSApplicationActivateIgnoringOtherApps)
from ApplicationServices import AXUIElementCreateApplication, AXUIElementPerformAction, kAXFocusedWindowAttribute, kAXRaiseAction
from Foundation import NSDate, NSRunLoop
from Quartz import CGEventGetLocation, CGEventGetType
from agent.macos import shared_window as native


class LatencyView(NSView):
    def acceptsFirstResponder(self):
        return True

    @objc.python_method
    def record(self, kind, event):
        point = CGEventGetLocation(event.CGEvent())
        print(json.dumps(dict(kind=kind, x=round(point.x), y=round(point.y),
                              received=time.monotonic())), flush=True)

    def mouseDown_(self, event):
        self.record('down', event)

    def mouseUp_(self, event):
        self.record('up', event)

    def mouseMoved_(self, event):
        self.record('move', event)

    def mouseDragged_(self, event):
        self.record('drag', event)

    def scrollWheel_(self, event):
        self.record('scroll', event)


class FrameUpdateTests(unittest.TestCase):
    def test_unchanged_visible_frame_does_not_reorder_but_resize_and_hide_refresh(self):
        frame = native.GreenFrame()
        owner = object()
        frame.owner = owner
        frame.panels = [Mock() for _ in range(4)]
        for panel in frame.panels:
            panel.isVisible.return_value = True
        bounds = dict(X=10,Y=20,Width=400,Height=300)
        with patch.object(native.mouse, 'main_display_bounds', return_value={'height':900}):
            frame.show(owner,bounds)
            for panel in frame.panels: panel.reset_mock()
            frame.show(owner,bounds)
            for panel in frame.panels: panel.orderFrontRegardless.assert_not_called()
            frame.show(owner,dict(bounds,X=-100,Width=500))
            for panel in frame.panels: panel.orderFrontRegardless.assert_called_once()
            frame.hide(owner)
            for panel in frame.panels: panel.reset_mock()
            frame.show(owner,dict(bounds,X=-100,Width=500))
            for panel in frame.panels: panel.orderFrontRegardless.assert_called_once()

    def test_polling_avoids_ax_focus_ipc_and_rejects_reused_window_id(self):
        presentation = native.WindowPresentation(continuous=True)
        presentation.window_id, presentation.pid = 42, 100
        presentation.window, presentation.app = object(), object()
        presentation.paused_reason = None
        presentation.timer = object()
        target = {'kCGWindowOwnerPID':100,'kCGWindowBounds':dict(X=0,Y=0,Width=500,Height=400)}
        with (patch.object(native,'frame') as frame,
              patch.object(native,'target_info',return_value=target),
              patch.object(native,'AXIsProcessTrusted',return_value=True),
              patch.object(native,'NSWorkspace') as workspace,
              patch.object(native.mouse,'window_hit_at',return_value=42),
              patch.object(native,'attribute') as ax_query):
            frame.owner = presentation
            workspace.sharedWorkspace.return_value.frontmostApplication.return_value.processIdentifier.return_value = 100
            self.assertEqual(presentation._refresh_continuous(),'ready')
            ax_query.assert_not_called()
            frame.show.assert_called_once()
            target['kCGWindowOwnerPID'] = 999
            self.assertEqual(presentation._refresh_continuous(),'window_unavailable')
            presentation.paused_reason = 'paused_by_sharer'
            self.assertEqual(presentation._refresh_continuous(),'paused_by_sharer')


class RefreshQueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_slow_confirmation_does_not_expire_control_refresh(self):
        from agent.input_stream import InputStream
        class Socket:
            async def __aiter__(self):
                for kind in ('surface.select','surface.match','mouse.move','key.up'):
                    yield json.dumps(dict(type=kind))
        stream = InputStream(Socket(),max_age=.001)
        received = []
        try:
            async for raw in stream:
                received.append(json.loads(raw)['type'])
                if len(received)==1: await asyncio.sleep(.01)
            self.assertEqual(received,['surface.select','surface.match','key.up'])
        finally:
            await stream.close()

    async def test_input_can_expire_during_a_slow_guard_without_expiring_button_release(self):
        from agent.input_stream import InputStream
        class Socket:
            async def __aiter__(self):
                for kind in ('mouse.move','mouse.up'):
                    yield json.dumps(dict(type=kind))
        stream = InputStream(Socket(),max_age=.005)
        observed = []
        try:
            async for raw in stream:
                await asyncio.sleep(.01)
                observed.append((json.loads(raw)['type'],stream.current_stale))
            self.assertEqual(observed,[('mouse.move',True),('mouse.up',False)])
        finally:
            await stream.close()

    async def test_disconnect_during_native_guard_cannot_inject_a_click(self):
        from agent import server
        class Socket:
            remote_address = ('127.0.0.1',1)
            state = SimpleNamespace(name='OPEN')
            async def send(self,raw): pass
            async def __aiter__(self):
                for data in [dict(type='surface.select'),dict(type='mouse.click',surfaceId=42,nx=.5,ny=.5,x=100,y=100)]:
                    yield json.dumps(data)
        socket = Socket()
        selected = dict(id=42,kind='window',x=0,y=0,width=400,height=300)
        presentation = Mock(continuous=True,activate=AsyncMock(return_value='ready'),
                            focus_for_input=AsyncMock(return_value='ready'),close=AsyncMock())
        def guard(*args):
            socket.state = SimpleNamespace(name='CLOSED')
            return 'ready',dict(X=0,Y=0,Width=400,Height=300)
        with (patch.object(server,'select_window',AsyncMock(return_value=42)),
              patch.object(server,'WindowPresentation',return_value=presentation),
              patch.object(server._move_pump,'start'),
              patch.object(server.keyboard,'release_all'),
              patch.object(server.mouse,'match_captured_surface',return_value=selected),
              patch.object(server.mouse,'window_control_state',side_effect=guard),
              patch.object(server.mouse,'click') as click):
            await server.handle_client(socket)
        click.assert_not_called()

    async def test_new_scroll_replaces_an_expired_batch_without_losing_fresh_input(self):
        from agent.input_stream import InputStream
        class Socket:
            async def __aiter__(self):
                yield json.dumps(dict(type='surface.select'))
                yield json.dumps(dict(type='mouse.scroll',surfaceId=42,dx=0,dy=1))
                await asyncio.sleep(.06)
                yield json.dumps(dict(type='mouse.scroll',surfaceId=42,dx=0,dy=2))
        stream = InputStream(Socket(),max_age=.05)
        result = []
        try:
            async for raw in stream:
                data = json.loads(raw)
                result.append(data)
                if data['type']=='surface.select': await asyncio.sleep(.07)
            self.assertEqual([d.get('dy') for d in result],[None,2])
        finally:
            await stream.close()


def fixture():
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        ((100, 150), (680, 420)), NSWindowStyleMaskTitled, NSBackingStoreBuffered, False)
    window.setTitle_('Squidly disposable input latency fixture')
    window.setReleasedWhenClosed_(False)
    window.setContentView_(LatencyView.alloc().initWithFrame_(((0, 0), (680, 420))))
    window.setAcceptsMouseMovedEvents_(True)
    window.makeKeyAndOrderFront_(None)
    print(json.dumps(dict(window=int(window.windowNumber()))), flush=True)
    app.run()


def percentile(values, fraction):
    return round(sorted(values)[min(len(values)-1, int((len(values)-1)*fraction))], 2) if values else None


async def produce(port, window_id):
    from websockets.asyncio.client import connect
    cases = []
    async with connect(f'ws://127.0.0.1:{port}') as ws:
        await ws.recv()
        await ws.send(json.dumps(dict(type='surface.select')))
        while True:
            response = json.loads(await ws.recv())
            if response.get('type')=='surface.select' and response.get('ok'): break
        assert response.get('controlAllowed'), response
        replies = asyncio.Queue()
        async def drain():
            async for raw in ws:
                await replies.put(json.loads(raw))
        receiver = asyncio.create_task(drain())
        try:
            for mode,rate,seconds in [('move',60,2),('move',120,2),('scroll',60,2),('click',10,2),('mixed',60,3),('drag',60,2)]:
                await asyncio.sleep(.25)
                sent = []
                start = time.monotonic()
                total = int(rate*seconds)
                for i in range(total):
                    await asyncio.sleep(max(0,start+i/rate-time.monotonic()))
                    nx = .2+.6*i/max(1,total-1)
                    kind = ('click' if i%12==0 else 'move') if mode=='mixed' else mode
                    if mode=='drag': kind = 'down' if i==0 else 'up' if i==total-1 else 'move'
                    x,y = response['x']+nx*response['width'],response['y']+.5*response['height']
                    command = dict(type='mouse.'+kind,surfaceId=window_id,nx=nx,ny=.5,x=x,y=y)
                    if kind=='scroll': command.update(dx=0,dy=1)
                    sent.append(dict(kind=kind,x=round(x),sent=time.monotonic()))
                    await ws.send(json.dumps(command))
                stop = time.monotonic()
                # A FIFO ping acknowledges completion of every earlier command.
                # Wait for it before counting delivery instead of truncating
                # slow clicks at an arbitrary observation deadline.
                await ws.send(json.dumps(dict(type='ping')))
                while True:
                    reply = await asyncio.wait_for(replies.get(),timeout=8)
                    if reply.get('type')=='ping': break
                await asyncio.sleep(.25)
                cases.append(dict(mode=mode,rate=rate,start=start,stop=stop,end=time.monotonic(),sent=sent))
        finally:
            await ws.close()
            await receiver
    print(json.dumps(cases),flush=True)


async def benchmark(window_id, events, output, profile_only=False):
    from websockets.asyncio.server import serve
    from agent import server
    original_select = server.select_window
    optimized_refresh = native.WindowPresentation._refresh_continuous
    original_show = native.frame.show
    original_main = native.on_main
    original_post = server.mouse._post
    # A stable historical baseline, independent of the current checkout's HEAD.
    source = subprocess.check_output(['git','show','88db9d3:agent/macos/shared_window.py'],
                                     cwd=Path(__file__).resolve().parents[1],text=True)
    cls = next(n for n in ast.parse(source).body if isinstance(n,ast.ClassDef) and n.name=='WindowPresentation')
    method = next(n for n in cls.body if isinstance(n,ast.FunctionDef) and n.name=='_refresh_continuous')
    namespace = dict(vars(native))
    exec(compile(ast.Module(body=[method],type_ignores=[]),'<baseline-refresh>','exec'),namespace)
    baseline_refresh = namespace['_refresh_continuous']
    profile = []
    injections = []
    cache_enabled = True
    async def measured_main(callback):
        start = time.monotonic()
        def run():
            entered = time.monotonic()
            profile.append(('main_queue',entered,(entered-start)*1000))
            value = callback()
            profile.append(('main_work',entered,(time.monotonic()-entered)*1000))
            return value
        return await original_main(run)
    def show(owner,bounds):
        if not cache_enabled: native.frame._shown = None
        original_show(owner,bounds)
    def post(event):
        kind = {1:'down',2:'up',5:'move',6:'drag',22:'scroll'}.get(CGEventGetType(event))
        point = CGEventGetLocation(event)
        if kind: injections.append(dict(kind=kind,x=round(point.x),posted=time.monotonic()))
        original_post(event)
    async def select_fixture(_socket): return window_id
    server.select_window, native.on_main = select_fixture, measured_main
    native.frame.show, server.mouse._post = show, post
    results = []
    try:
        async with serve(server.handle_client,'127.0.0.1',0) as listener:
            port = listener.sockets[0].getsockname()[1]
            for cache_enabled in ((True,) if profile_only else (False,True,True,False)):
                native.WindowPresentation._refresh_continuous = optimized_refresh if cache_enabled else baseline_refresh
                process = await asyncio.create_subprocess_exec(sys.executable,__file__,'--producer',str(port),str(window_id),stdout=asyncio.subprocess.PIPE)
                raw,_ = await process.communicate()
                if process.returncode: raise RuntimeError(f'producer exited {process.returncode}')
                cases = json.loads(raw)
                for case in cases:
                    remaining = list(case['sent'])
                    samples, delivery, work = defaultdict(list),defaultdict(list),defaultdict(list)
                    matching_events = []
                    available_posts = list(injections)
                    for event in list(events):
                        if not case['start']<=event['received']<=case['end']: continue
                        expected = {'down':('click','down'),'up':('up',),'move':('move',),'drag':('move',),'scroll':('scroll',)}.get(event['kind'],())
                        candidates = [v for v in remaining if v['kind'] in expected and abs(v['x']-event['x'])<=1 and v['sent']<=event['received']]
                        if not candidates: continue
                        match = min(candidates,key=lambda v:abs(v['x']-event['x']))
                        remaining.remove(match)
                        samples[event['kind']].append((event['received']-match['sent'])*1000)
                        matching_events.append(event)
                        posts = [v for v in available_posts if v['kind']==event['kind'] and abs(v['x']-event['x'])<=1 and match['sent']<=v['posted']<=event['received']]
                        if posts:
                            injected = min(posts,key=lambda v:abs(v['x']-event['x']))
                            available_posts.remove(injected)
                            delivery['send_to_post'].append((injected['posted']-match['sent'])*1000)
                            delivery['post_to_window'].append((event['received']-injected['posted'])*1000)
                    for name,at,duration in profile:
                        if case['start']<=at<=case['end']: work[name].append(duration)
                    def stats(groups):
                        return {k:dict(count=len(v),p50=percentile(v,.5),p95=percentile(v,.95),max=round(max(v),2)) for k,v in groups.items() if v}
                    summary = dict(optimized=cache_enabled,independent_process=True,mode=case['mode'],rate=case['rate'],sent=len(case['sent']),
                        received=len(matching_events),latency=stats(samples),delivery=stats(delivery),profile=stats(work),
                        tail_ms=round(max((max(0,e['received']-case['stop'])*1000 for e in matching_events),default=0),2),
                        discrete_delivery_ok=len(samples['down'])==sum(v['kind'] in ('click','down') for v in case['sent']) and len(samples['up'])==sum(v['kind']=='up' for v in case['sent']))
                    results.append(summary)
                    print(json.dumps(summary),flush=True)
                Path(output).write_text(json.dumps(results,indent=2))
                if not all(v['discrete_delivery_ok'] for v in results):
                    raise AssertionError('fixture did not receive all discrete press/release inputs')
        Path(output).write_text(json.dumps(results,indent=2))
    finally:
        server.select_window, native.on_main = original_select,original_main
        native.frame.show, server.mouse._post = original_show,original_post
        native.WindowPresentation._refresh_continuous = optimized_refresh


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--fixture',action='store_true')
    parser.add_argument('--producer',nargs=2,type=int)
    parser.add_argument('--profile-only',action='store_true')
    parser.add_argument('--output',default='/tmp/squidly-input-latency.json')
    args = parser.parse_args()
    if args.producer:
        asyncio.run(produce(*args.producer))
        return
    if args.fixture:
        fixture()
        return
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    previous = NSWorkspace.sharedWorkspace().frontmostApplication()
    ax = AXUIElementCreateApplication(previous.processIdentifier()) if previous else None
    previous_window = native.attribute(ax,kAXFocusedWindowAttribute) if ax else None
    child = subprocess.Popen([sys.executable,__file__,'--fixture'],stdout=subprocess.PIPE,text=True)
    events = []
    done = threading.Event()
    failure = []
    try:
        window_id = json.loads(child.stdout.readline())['window']
        def read_events():
            for line in child.stdout:
                try: events.append(json.loads(line))
                except ValueError: pass
        threading.Thread(target=read_events,daemon=True).start()
        def run():
            try: asyncio.run(benchmark(window_id,events,args.output,args.profile_only))
            except BaseException as exc: failure.append(exc)
            finally: done.set()
        thread = threading.Thread(target=run,daemon=True)
        thread.start()
        deadline = time.monotonic()+180
        while not done.is_set() and time.monotonic()<deadline:
            NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(.005))
        if not done.is_set(): raise TimeoutError('latency benchmark exceeded 180 seconds')
        if failure: raise failure[0]
    finally:
        child.terminate()
        child.wait(timeout=5)
        if previous:
            previous.activateWithOptions_(NSApplicationActivateIgnoringOtherApps)
            if previous_window is not None: AXUIElementPerformAction(previous_window,kAXRaiseAction)
    print('Results:',args.output)


if __name__ == '__main__':
    logging.basicConfig(level=logging.WARNING)
    main()
