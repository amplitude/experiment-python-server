import json
import socket
import threading
import time
from http.client import HTTPResponse, HTTPConnection, HTTPSConnection
from typing import List, Optional, Callable, Mapping, Union, Tuple

import sseclient

from ..connection_pool import HTTPConnectionPool
from ..util.updater import get_duration_with_jitter
from ..evaluation.types import EvaluationFlag
from ..version import __version__

class FlagConfigApi:
    def get_flag_configs(self) -> List[EvaluationFlag]:
        pass


class FlagConfigApiV2(FlagConfigApi):
    def __init__(self, deployment_key: str, server_url: str, flag_config_poller_request_timeout_millis: int):
        self.deployment_key = deployment_key
        self.server_url = server_url
        self.flag_config_poller_request_timeout_millis = flag_config_poller_request_timeout_millis
        self.__setup_connection_pool()

    def get_flag_configs(self) -> List[EvaluationFlag]:
        return self._get_flag_configs()

    def _get_flag_configs(self) -> List[EvaluationFlag]:
        conn = self._connection_pool.acquire()
        headers = {
            'Authorization': f"Api-Key {self.deployment_key}",
            'Content-Type': 'application/json;charset=utf-8',
            'X-Amp-Exp-Library': f"experiment-python-server/{__version__}"
        }
        body = None
        try:
            response = conn.request('GET', '/sdk/v2/flags?v=0', body, headers)
            try:
                response_body = response.read().decode("utf8")
            except Exception:
                conn.close()
                raise
            if response.status != 200:
                raise Exception(
                    f"[Experiment] Get flagConfigs - received error response: ${response.status}: ${response_body}")
            response_json = json.loads(response_body)
            return EvaluationFlag.schema().load(response_json, many=True)
        finally:
            self._connection_pool.release(conn)

    def __setup_connection_pool(self):
        scheme, _, host = self.server_url.split('/', 3)
        timeout = self.flag_config_poller_request_timeout_millis / 1000
        self._connection_pool = HTTPConnectionPool(host, max_size=1, idle_timeout=30,
                                                   read_timeout=timeout, scheme=scheme)


DEFAULT_STREAM_API_KEEP_ALIVE_TIMEOUT_MILLIS = 17000
DEFAULT_STREAM_MAX_CONN_DURATION_MILLIS = 15 * 60 * 1000
DEFAULT_STREAM_MAX_JITTER_MILLIS = 5000


class EventSource:
    def __init__(self, server_url: str, path: str, headers: Mapping[str, str], conn_timeout_millis: int,
                 max_conn_duration_millis: int = DEFAULT_STREAM_MAX_CONN_DURATION_MILLIS,
                 max_jitter_millis: int = DEFAULT_STREAM_MAX_JITTER_MILLIS,
                 keep_alive_timeout_millis: int = DEFAULT_STREAM_API_KEEP_ALIVE_TIMEOUT_MILLIS):
        self.keep_alive_timer: Optional[threading.Timer] = None
        self.server_url = server_url
        self.path = path
        self.headers = headers
        self.conn_timeout_millis = conn_timeout_millis
        self.max_conn_duration_millis = max_conn_duration_millis
        self.max_jitter_millis = max_jitter_millis
        self.keep_alive_timeout_millis = keep_alive_timeout_millis

        self.sse: Optional[sseclient.SSEClient] = None
        self.conn: Optional[HTTPConnection | HTTPSConnection] = None
        self.thread: Optional[threading.Thread] = None
        self._stopped = False
        self._generation = 0
        self._socket: Optional[socket.socket] = None
        self.lock = threading.RLock()

    @property
    def generation(self):
        with self.lock:
            return self._generation

    def start(self, on_update: Callable[[str], None], on_error: Callable[[str], None],
              generation: Optional[int] = None):
        with self.lock:
            if generation is not None and generation != self._generation:
                return
            previous = self._stop_locked()
            self._stopped = False
            generation = self._generation
        self._close(previous)

        try:
            # Never hold the state lock while connecting or waiting for HTTP headers.
            conn, response = self._get_conn(generation)
            if response.status != 200:
                self._fail(generation, on_error,
                           f"[Experiment] Stream flagConfigs - received error response: {response.status}: {response.read().decode('utf-8')}")
                return

            with self.lock:
                current = self._is_current(generation)
                if current:
                    self.conn = conn
                    self._socket = self._socket or conn.sock
                    if self._socket:
                        self._socket.settimeout(get_duration_with_jitter(
                            self.max_conn_duration_millis, self.max_jitter_millis) / 1000)
                    self.sse = sseclient.SSEClient(response, char_enc='utf-8')
                    self.thread = threading.Thread(target=self._run,
                                                   args=[self.sse, generation, on_update, on_error])
                    self.reset_keep_alive_timer(on_error, generation)
                    self.thread.start()
            if not current:
                # This handshake completed after its startup attempt was cancelled.
                self._close((None, conn, conn.sock))
                response.close()
        except Exception as error:
            self._fail(generation, on_error, f"[Experiment] Stream flagConfigs - connection failed: {error}")

    def stop(self):
        with self.lock:
            previous = self._stop_locked()
        self._close(previous)

    def _is_current(self, generation):
        return generation == self._generation and not self._stopped

    def _stop_locked(self):
        self._stopped = True
        self._generation += 1
        previous = self.sse, self.conn, self._socket
        self.sse = self.conn = self._socket = None
        if self.keep_alive_timer:
            self.keep_alive_timer.cancel()
            self.keep_alive_timer = None
        return previous

    @staticmethod
    def _close(previous):
        sse, conn, sock = previous
        # Interrupt an in-flight read before closing its HTTPResponse (which can
        # otherwise wait for the reader's buffered-I/O lock).
        if sock:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        for resource in (conn, sse):
            if resource:
                try:
                    resource.close()
                except OSError:
                    pass

    def reset_keep_alive_timer(self, on_error: Callable[[str], None], generation: int):
        with self.lock:
            if not self._is_current(generation):
                return
            if self.keep_alive_timer:
                self.keep_alive_timer.cancel()
            self.keep_alive_timer = threading.Timer(self.keep_alive_timeout_millis / 1000, self.keep_alive_timed_out,
                                                    args=[on_error, generation])
            self.keep_alive_timer.start()

    def keep_alive_timed_out(self, on_error: Callable[[str], None], generation: int):
        self._fail(generation, on_error, "[Experiment] Stream flagConfigs - Keep alive timed out")

    def _fail(self, generation: int, on_error: Callable[[str], None], message: str):
        with self.lock:
            if not self._is_current(generation):
                return
            previous = self._stop_locked()
        self._close(previous)
        on_error(message)

    def _run(self, sse, generation: int, on_update: Callable[[str], None], on_error: Callable[[str], None]):
        try:
            for event in sse.events():
                with self.lock:
                    if not self._is_current(generation):
                        return
                    self.reset_keep_alive_timer(on_error, generation)
                if event.data == ' ':
                    continue
                on_update(event.data)
        except TimeoutError:
            # Due to connection max time reached, open another one.
            self.start(on_update, on_error, generation)
        except Exception as e:
            self._fail(generation, on_error, "[Experiment] Stream flagConfigs - Unexpected exception: " + str(e))

    def _get_conn(self, generation: int) -> Tuple[Union[HTTPConnection, HTTPSConnection], HTTPResponse]:
        scheme, _, host = self.server_url.split('/', 3)
        connection = HTTPConnection if scheme == 'http:' else HTTPSConnection
        timeout = self.conn_timeout_millis / 1000
        deadline = time.monotonic() + timeout
        conn = connection(host, timeout=timeout)
        try:
            with self.lock:
                if not self._is_current(generation):
                    raise RuntimeError("Stream connection stopped")
                self.conn = conn
            conn.request('GET', self.path, None, self.headers)
            with self.lock:
                if not self._is_current(generation):
                    raise RuntimeError("Stream connection stopped")
                self._socket = conn.sock
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("stream connection timeout error")
            if conn.sock:
                conn.sock.settimeout(remaining)
            response = conn.getresponse()
        except Exception:
            self._close((None, conn, conn.sock))
            raise
        return conn, response


class FlagConfigStreamError(Exception):
    """The initial stream connection or flag update failed."""


class FlagConfigStreamApi:
    def __init__(self,
                 deployment_key: str,
                 server_url: str,
                 conn_timeout_millis: int,
                 max_conn_duration_millis: int = DEFAULT_STREAM_MAX_CONN_DURATION_MILLIS,
                 max_jitter_millis: int = DEFAULT_STREAM_MAX_JITTER_MILLIS):
        self.deployment_key = deployment_key
        self.server_url = server_url
        self.conn_timeout_millis = conn_timeout_millis
        self.max_conn_duration_millis = max_conn_duration_millis
        self.max_jitter_millis = max_jitter_millis

        self.lock = threading.RLock()
        self._cancelled: Optional[threading.Event] = None

        headers = {
            'Authorization': f"Api-Key {self.deployment_key}",
            'Content-Type': 'application/json;charset=utf-8',
            'X-Amp-Exp-Library': f"experiment-python-server/{__version__}"
        }

        self.eventsource = EventSource(self.server_url, "/sdk/stream/v1/flags", headers, conn_timeout_millis,
                                      max_conn_duration_millis, max_jitter_millis)

    def start(self, on_update: Callable[[List[EvaluationFlag]], None], on_error: Callable[[str], None]):
        with self.lock:
            self.stop()
            cancelled = threading.Event()
            self._cancelled = cancelled
            init_received_event = threading.Event()
            init_updated_event = threading.Event()
            init_lock = threading.Lock()
            init_error: Optional[Exception] = None

            def _on_update(data):
                nonlocal init_error
                with init_lock:
                    if cancelled.is_set() or init_error is not None:
                        return
                    initial = not init_received_event.is_set()
                    if initial:
                        init_received_event.set()
                try:
                    response_json = json.loads(data)
                    flags = EvaluationFlag.schema().load(response_json, many=True)
                    on_update(flags)
                except Exception as error:
                    if not initial:
                        raise
                    with init_lock:
                        init_error = error
                finally:
                    if initial:
                        init_updated_event.set()

            def _on_error(data):
                nonlocal init_error
                with init_lock:
                    if cancelled.is_set() or init_error is not None:
                        return
                    if not init_updated_event.is_set():
                        init_error = FlagConfigStreamError(str(data))
                        init_received_event.set()
                        init_updated_event.set()
                        return
                on_error(data)

            generation = self.eventsource.generation

            def connect():
                try:
                    self.eventsource.start(_on_update, _on_error, generation)
                except Exception as error:
                    _on_error(error)

            threading.Thread(target=connect).start()
            if not init_received_event.wait(self.conn_timeout_millis / 1000):
                self.stop()
                raise FlagConfigStreamError("stream connection timeout error")
            # Wait for first update callback to finish before returning.
            init_updated_event.wait()
            if init_error is not None:
                self.stop()
                raise FlagConfigStreamError(f"Initial flag stream failed: {init_error}") from init_error

    def stop(self):
        with self.lock:
            if self._cancelled:
                self._cancelled.set()
            self.eventsource.stop()
