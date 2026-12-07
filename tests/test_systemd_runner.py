"""Real local sockets verify readiness, watchdog notifications and shutdown."""
import asyncio
import importlib.util
import io
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import uvicorn

ROOT = Path(__file__).resolve().parent.parent
# uvicorn re-raises the SIGTERM it handled once it has drained, so a clean stop is 0 or -15.
CLEAN_STOPS = (0, -signal.SIGTERM)
spec = importlib.util.spec_from_file_location('systemd_runner', ROOT / 'deploy/systemd_runner.py')
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


class RunnerTests(unittest.IsolatedAsyncioTestCase):
    async def test_ready_watchdog_and_stopping(self):
        with tempfile.TemporaryDirectory() as tmp:
            address = str(Path(tmp) / 'notify')
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as receiver:
                receiver.bind(address)
                receiver.setblocking(False)
                with patch.dict(os.environ, {'NOTIFY_SOCKET': address, 'WATCHDOG_USEC': '300000',
                                             'WATCHDOG_PID': str(os.getpid())}):
                    notifier = runner.SystemdNotifier()
                async def app(scope, receive, send):
                    await send({'type': 'http.response.start', 'status': 200, 'headers': []})
                    await send({'type': 'http.response.body', 'body': b'ok'})
                sock = socket.socket()
                sock.bind(('127.0.0.1', 0))
                port = sock.getsockname()[1]
                server = runner.SystemdServer(uvicorn.Config(app, log_level='error', lifespan='off'), notifier)
                # The notifier reads watchdog environment at server startup.
                with patch.dict(os.environ, {'WATCHDOG_USEC': '300000', 'WATCHDOG_PID': str(os.getpid())}):
                    task = asyncio.create_task(server.serve(sockets=[sock]))
                    loop = asyncio.get_running_loop()
                    try:
                        ready = await asyncio.wait_for(loop.sock_recv(receiver, 1024), 3)
                        self.assertEqual(ready, b'READY=1')
                        self.assertTrue(server.started)
                        reader, writer = await asyncio.open_connection('127.0.0.1', port)
                        writer.write(b'GET / HTTP/1.1\r\nHost: test\r\nConnection: close\r\n\r\n')
                        await writer.drain()
                        self.assertIn(b'200 OK', await reader.read())
                        writer.close()
                        await writer.wait_closed()
                        self.assertEqual(await asyncio.wait_for(loop.sock_recv(receiver, 1024), 2), b'WATCHDOG=1')
                    finally:
                        server.should_exit = True
                        await asyncio.wait_for(task, 3)
                    notifications = []
                    while True:
                        try:
                            notifications.append(receiver.recv(1024))
                        except BlockingIOError:
                            break
                    self.assertIn(b'STOPPING=1', notifications)

    async def test_abstract_socket_and_wrong_pid(self):
        address = '\0claude-rotate-test-' + str(os.getpid())
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as receiver:
            receiver.bind(address)
            receiver.settimeout(1)
            with patch.dict(os.environ, {'NOTIFY_SOCKET': '@' + address[1:], 'WATCHDOG_USEC': '300000',
                                         'WATCHDOG_PID': str(os.getpid() + 1)}):
                notifier = runner.SystemdNotifier()
                self.assertIsNone(notifier.watchdog_interval())
                notifier.notify('READY=1')
            self.assertEqual(receiver.recv(1024), b'READY=1')

    async def test_watchdog_off_without_notify_socket(self):
        environ = {k: v for k, v in os.environ.items() if k != 'NOTIFY_SOCKET'}
        environ['WATCHDOG_USEC'] = '300000'
        with patch.dict(os.environ, environ, clear=True):
            notifier = runner.SystemdNotifier()
            self.assertIsNone(notifier.address)
            self.assertIsNone(notifier.watchdog_interval())
            with patch.object(runner.socket, 'socket') as make_socket:
                self.assertIsNone(notifier.notify('READY=1'))
                make_socket.assert_not_called()

    async def test_watchdog_off_when_usec_zero(self):
        with patch.dict(os.environ, {'NOTIFY_SOCKET': '/run/unused-notify', 'WATCHDOG_USEC': '0'}):
            notifier = runner.SystemdNotifier()
            self.assertIsNone(notifier.watchdog_interval())


# The runner under a fake systemd watchdog, serving an app that blocks its event loop
# for argv[2] seconds on each request.
BLOCKING_APP = r'''
import asyncio, importlib.util, sys, time, types
spec = importlib.util.spec_from_file_location("systemd_runner", sys.argv[1])
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)

def stalled_handler(seconds):
    time.sleep(seconds)

async def app(scope, receive, send):
    if scope["type"] == "lifespan":
        await receive()
        await send({"type": "lifespan.startup.complete"})
        await receive()
        await send({"type": "lifespan.shutdown.complete"})
        return
    stalled_handler(float(sys.argv[2]))
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})

sys.modules["rotator"] = types.SimpleNamespace(BIND="127.0.0.1", PORT=int(sys.argv[3]), app=app)
asyncio.run(runner.run())
'''


class StallDumpTests(unittest.TestCase):
    def run_blocking(self, block_s, watchdog=True, dump_s=1):
        """Starts the runner, sends one request that blocks the loop for block_s, waits,
        stops it and returns (stderr, returncode)."""
        with tempfile.TemporaryDirectory() as tmp:
            address = str(Path(tmp) / 'notify')
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as receiver, socket.socket() as probe:
                receiver.bind(address)
                receiver.settimeout(10)
                probe.bind(('127.0.0.1', 0))
                port = probe.getsockname()[1]
                probe.close()
                env = dict(os.environ, CLAUDE_ROTATE_STATE=str(Path(tmp) / 'state.json'),
                           CLAUDE_ROTATE_STALL_DUMP_S=str(dump_s))
                if watchdog:
                    env.update(NOTIFY_SOCKET=address, WATCHDOG_USEC='30000000')
                    env.pop('WATCHDOG_PID', None)
                else:
                    env.pop('NOTIFY_SOCKET', None)
                proc = subprocess.Popen([sys.executable, '-I', '-c', BLOCKING_APP,
                                         str(ROOT / 'deploy/systemd_runner.py'), str(block_s), str(port)],
                                        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    if watchdog:
                        self.assertEqual(receiver.recv(1024), b'READY=1')
                    client = None
                    for _ in range(200):
                        try:
                            client = socket.create_connection(('127.0.0.1', port), timeout=10)
                            break
                        except ConnectionRefusedError:
                            time.sleep(0.05)
                    self.assertIsNotNone(client, 'the runner never listened')
                    with client:
                        client.sendall(b'GET / HTTP/1.1\r\nHost: test\r\nConnection: close\r\n\r\n')
                        self.assertIn(b'200 OK', client.recv(1024))
                    time.sleep(2)  # an armed but unfired dump would fire by now
                    proc.send_signal(signal.SIGTERM)
                    _, stderr = proc.communicate(timeout=10)
                    return stderr, proc.returncode
                finally:
                    proc.kill()
                    proc.wait()

    def test_a_loop_stall_under_the_watchdog_dumps_every_thread_each_timeout(self):
        stderr, returncode = self.run_blocking(2.6)  # dumps at 0.75-1 s and 1.75-2 s into it
        self.assertIn(returncode, CLEAN_STOPS, stderr)
        self.assertIn('Timeout (0:00:01)!', stderr)
        self.assertIn('most recent call first', stderr)
        dumps = stderr.split('Timeout (')[1:]
        self.assertGreaterEqual(len(dumps), 2, 'a dump each timeout while the stall lasts')
        self.assertTrue(all('stalled_handler' in dump for dump in dumps[:2]),
                        'each dump names the function that blocks the loop')

    def test_a_healthy_loop_and_a_clean_stop_dump_nothing(self):
        stderr, returncode = self.run_blocking(0, dump_s=3)  # a loaded test machine may lag a second
        self.assertIn(returncode, CLEAN_STOPS, stderr)
        self.assertNotIn('Timeout (', stderr)
        self.assertNotIn('most recent call first', stderr)

    def test_no_dump_without_the_systemd_watchdog(self):
        stderr, _ = self.run_blocking(3, watchdog=False)
        self.assertNotIn('Timeout (', stderr)

    def test_the_timeout_setting(self):
        with patch.dict(os.environ):
            os.environ.pop('CLAUDE_ROTATE_STALL_DUMP_S', None)
            self.assertEqual(runner.stall_dump_timeout(45.0), 20.0)
            for value, expected, warned in (('5', 5.0, False), ('1', 1.0, False), ('0.5', 1.0, True),
                                            ('0', None, False), ('off', 20.0, True), ('-1', 20.0, True),
                                            ('45', 45.0, True), ('60', 60.0, True)):
                os.environ['CLAUDE_ROTATE_STALL_DUMP_S'] = value
                with patch('sys.stderr', new=io.StringIO()) as err:
                    self.assertEqual(runner.stall_dump_timeout(45.0), expected, value)
                self.assertEqual(bool(err.getvalue()), warned, (value, err.getvalue()))
            self.assertIn('watchdog', err.getvalue(), 'a dump at or past the watchdog period never shows')
            os.environ['CLAUDE_ROTATE_STALL_DUMP_S'] = '0.05'
            with patch('sys.stderr', new=io.StringIO()) as err:
                self.assertEqual(runner.stall_dump_timeout(45.0), 1.0)
            self.assertIn('at least 1', err.getvalue())

    def test_a_failure_to_arm_the_dump_warns_once_and_keeps_serving(self):
        async def app(scope, receive, send):
            pass

        server = runner.SystemdServer(uvicorn.Config(app, lifespan='off'), runner.SystemdNotifier())
        server.stall_dump = 20.0
        with patch.object(runner.faulthandler, 'dump_traceback_later',
                          side_effect=RuntimeError('sys.stderr is None')) as arm, \
                patch('sys.stderr', new=io.StringIO()) as err:
            for counter in range(1, 4):
                self.assertFalse(asyncio.run(server.on_tick(counter)), 'on_tick does not end the server')
        self.assertEqual(arm.call_count, 1)
        self.assertIsNone(server.stall_dump)
        self.assertEqual(err.getvalue().count('stall dump'), 1, err.getvalue())


if __name__ == '__main__':
    unittest.main()
