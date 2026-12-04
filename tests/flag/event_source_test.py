import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch

from src.amplitude_experiment.flag.flag_config_api import EventSource, FlagConfigStreamApi


class EventSourceTest(unittest.TestCase):
    def setUp(self):
        self.source = EventSource('http://localhost', '/flags', {}, 100, 5000, 0)
        self.addCleanup(self.source.stop)

    def test_connection_errors_are_delivered_to_on_error(self):
        on_error = Mock()
        with patch.object(self.source, '_get_conn', side_effect=ConnectionRefusedError('connection refused')):
            self.source.start(Mock(), on_error)
        on_error.assert_called_once()
        self.assertIn('connection refused', on_error.call_args[0][0])

    def test_http_errors_preserve_status_and_response_body(self):
        for status in (401, 503):
            with self.subTest(status=status):
                on_error = Mock()
                reply = Mock(status=status)
                reply.read.return_value = b'test error detail'
                with patch.object(self.source, '_get_conn', return_value=(Mock(), reply)):
                    self.source.start(Mock(), on_error)
                on_error.assert_called_once()
                self.assertIn(str(status), on_error.call_args[0][0])
                self.assertIn('test error detail', on_error.call_args[0][0])

    def test_stop_and_old_cleanup_do_not_block_or_close_a_new_connection(self):
        connecting = threading.Event()
        release_old = threading.Event()
        stopped = threading.Event()
        old_conn, new_conn = Mock(), Mock()
        old_reply, new_reply = Mock(status=200), Mock(status=200)
        on_error = Mock()

        def connect(generation=None):
            if not connecting.is_set():
                connecting.set()
                release_old.wait(2)
                return old_conn, old_reply
            return new_conn, new_reply

        with patch.object(self.source, '_get_conn', side_effect=connect) as get_conn, \
                patch('src.amplitude_experiment.flag.flag_config_api.sseclient.SSEClient') as sse:
            sse.return_value.events.return_value = iter([])
            old_thread = threading.Thread(target=lambda: self.source.start(Mock(), on_error), daemon=True)
            old_thread.start()
            stopper = None
            try:
                self.assertTrue(connecting.wait(1))
                old_generation = self.source.generation
                stopper = threading.Thread(target=lambda: (self.source.stop(), stopped.set()), daemon=True)
                stopper.start()
                self.assertTrue(stopped.wait(1), 'stop() waited for the blocked handshake')
                self.source.start(Mock(), on_error)
                release_old.set()
                old_thread.join(1)
                self.assertFalse(old_thread.is_alive())
                self.source.keep_alive_timed_out(on_error, old_generation)
                self.source.start(Mock(), on_error, old_generation)
                self.assertEqual(2, get_conn.call_count)
                self.assertIs(new_conn, self.source.conn)
                new_conn.close.assert_not_called()
                new_reply.close.assert_not_called()
                old_conn.close.assert_called()
                on_error.assert_not_called()
            finally:
                release_old.set()
                old_thread.join(2)
                if stopper:
                    stopper.join(2)

    def test_reconnect_failure_is_delivered_to_on_error(self):
        failed = threading.Event()
        on_error = Mock(side_effect=lambda message: failed.set())
        conn, reply = Mock(), Mock(status=200)
        reader = Mock()
        reader.events.side_effect = TimeoutError('rotate the connection')
        with patch.object(self.source, '_get_conn', side_effect=[(conn, reply), ConnectionRefusedError('reconnect failed')]), \
                patch('src.amplitude_experiment.flag.flag_config_api.sseclient.SSEClient', return_value=reader):
            self.source.start(Mock(), on_error)
            self.assertTrue(failed.wait(1), 'reconnection failure was lost in the reader thread')
        on_error.assert_called_once()
        self.assertIn('reconnect failed', on_error.call_args[0][0])

    def test_socket_uses_the_startup_timeout_for_the_http_handshake(self):
        with patch('src.amplitude_experiment.flag.flag_config_api.HTTPConnection') as connection, \
                patch('src.amplitude_experiment.flag.flag_config_api.sseclient.SSEClient') as sse:
            connection.return_value.getresponse.return_value.status = 200
            sse.return_value.events.return_value = iter([])
            self.source.start(Mock(), Mock())
        self.assertEqual(0.1, connection.call_args.kwargs['timeout'])
        self.assertEqual(5.0, connection.return_value.sock.settimeout.call_args[0][0])


class StalledHandshakeTest(unittest.TestCase):
    def test_retry_recovers_before_old_handshake_is_released(self):
        release_old = threading.Event()
        old_finished = threading.Event()
        send_next = threading.Event()
        close_server = threading.Event()
        received_next = threading.Event()
        request_lock = threading.Lock()
        requests = []
        updates = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def do_GET(self):
                with request_lock:
                    requests.append(self.path)
                    first = len(requests) == 1
                try:
                    if first:
                        release_old.wait(3)
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/event-stream')
                    self.end_headers()
                    self.send_flags('old' if first else 'recovered')
                    if first:
                        old_finished.set()
                    if not first:
                        send_next.wait(3)
                        self.send_flags('next')
                    close_server.wait(3)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    if first:
                        old_finished.set()
                    self.close_connection = True

            def send_flags(self, revision):
                body = json.dumps([{'key': 'flag', 'variants': {}, 'segments': [],
                                    'metadata': {'revision': revision}}])
                self.wfile.write(('data: ' + body + '\n\n').encode())
                self.wfile.flush()

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server.daemon_threads = True
        serving = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
        serving.start()
        api = FlagConfigStreamApi('key', 'http://127.0.0.1:' + str(server.server_address[1]), 100)
        on_error = Mock()

        def update(flags):
            revision = flags[0].metadata['revision']
            updates.append(revision)
            if revision == 'next':
                received_next.set()

        try:
            with self.assertRaises(Exception):
                api.start(update, on_error)
            self.assertFalse(release_old.is_set())
            api.start(update, on_error)
            self.assertEqual(['recovered'], updates)
            release_old.set()
            self.assertTrue(old_finished.wait(1))
            send_next.set()
            self.assertTrue(received_next.wait(1), 'old cleanup stopped the recovered stream')
            self.assertEqual(['recovered', 'next'], updates)
            on_error.assert_not_called()
        finally:
            release_old.set()
            send_next.set()
            close_server.set()
            api.stop()
            server.shutdown()
            server.server_close()
            serving.join(1)


if __name__ == '__main__':
    unittest.main()
