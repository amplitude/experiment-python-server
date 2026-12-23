import json
import threading
import unittest
from unittest.mock import MagicMock, patch

from src.amplitude_experiment.flag.flag_config_api import FlagConfigStreamApi, FlagConfigStreamError


def response(code: int, body: dict = None):
    mock_response = MagicMock()
    mock_response.status = code
    if body is not None:
        mock_response.read.return_value = json.dumps(body).encode()
    return mock_response


BARE_FLAG = [{
    "key": "flag",
    "variants": {},
    "segments": [
        {
            "conditions": [
                [
                    {
                        "selector": ["context", "user", "cohort_ids"],
                        "op": "set contains any",
                        "values": ["COHORT_ID"],
                    }
                ]
            ],
        }
    ]
}]


class FlagConfigStreamApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.api = FlagConfigStreamApi("deployment_key", "server_url", 2000, 5000, 0)
        self.addCleanup(self.api.stop)
        self.success_count = 0
        self.error_count = 0
    def on_success(self, data):
        self.success_count += (1 if data[0].key == "flag" else 0)
    def on_error(self, data):
        self.error_count += 1

    def test_connect_and_get_data_success(self):
        def connect(on_update, on_error, generation=None):
            on_update(json.dumps(BARE_FLAG))

        with patch.object(self.api.eventsource, 'start', side_effect=connect):
            self.api.start(self.on_success, self.on_error)
            assert self.success_count == 1
            assert self.error_count == 0

    def test_connect_timeout(self):
        self.api.conn_timeout_millis = 10
        with patch.object(self.api.eventsource, 'start'):
            with self.assertRaisesRegex(FlagConfigStreamError, "stream connection timeout error"):
                self.api.start(self.on_success, self.on_error)
            assert self.success_count == 0
            assert self.error_count == 0

    def test_connect_error(self):
        def connect(on_update, on_error, generation=None):
            on_error('HTTP 401 unauthorized')

        with patch.object(self.api.eventsource, 'start', side_effect=connect):
            with self.assertRaisesRegex(FlagConfigStreamError, "HTTP 401 unauthorized"):
                self.api.start(self.on_success, self.on_error)
            assert self.success_count == 0
            assert self.error_count == 0

    def test_connect_success_but_error_later(self):
        def connect(on_update, on_error, generation=None):
            on_update(json.dumps(BARE_FLAG))

        with patch.object(self.api.eventsource, 'start', side_effect=connect) as es:
            self.api.start(self.on_success, self.on_error)
            assert self.success_count == 1
            assert self.error_count == 0
            es.call_args[0][1]('error')
            assert self.success_count == 1
            assert self.error_count == 1

    def test_first_update_succeeds_while_connector_is_still_running(self):
        release_connector = threading.Event()
        connector_waiting = threading.Event()
        connector = []

        def connect(on_update, on_error, generation=None):
            connector.append(threading.current_thread())
            on_update(json.dumps(BARE_FLAG))
            connector_waiting.set()
            release_connector.wait(2)

        with patch.object(self.api.eventsource, 'start', side_effect=connect):
            try:
                self.api.start(self.on_success, self.on_error)
                self.assertTrue(connector_waiting.wait(1))
                self.assertTrue(connector[0].is_alive())
                self.assertEqual(1, self.success_count)
                self.assertEqual(0, self.error_count)
            finally:
                release_connector.set()
                if connector:
                    connector[0].join(2)

    def test_first_update_failure_raises_without_deadlocking(self):
        finished = threading.Event()
        failures = []

        def connect(on_update, on_error, generation=None):
            try:
                on_update(json.dumps(BARE_FLAG))
            except Exception as error:
                on_error(str(error))

        def update(flags):
            raise ValueError('initial storage update failed')

        def start():
            try:
                self.api.start(update, self.on_error)
            except Exception as error:
                failures.append(error)
            finally:
                finished.set()

        with patch.object(self.api.eventsource, 'start', side_effect=connect):
            caller = threading.Thread(target=start, daemon=True)
            caller.start()
            self.assertTrue(finished.wait(1), 'start() deadlocked after the initial update raised')
            caller.join(1)
        self.assertEqual(1, len(failures))
        self.assertIsInstance(failures[0], FlagConfigStreamError)
        self.assertIn('initial storage update failed', str(failures[0]))
        self.assertEqual(0, self.error_count)

    def test_initial_invalid_payload_reports_the_parse_error(self):
        def connect(on_update, on_error, generation=None):
            on_update('invalid json')

        with patch.object(self.api.eventsource, 'start', side_effect=connect):
            with self.assertRaisesRegex(FlagConfigStreamError, 'Expecting value'):
                self.api.start(self.on_success, self.on_error)
        self.assertEqual(0, self.error_count)

    def test_initial_update_processing_is_not_limited_by_the_connection_deadline(self):
        self.api.conn_timeout_millis = 20
        processing = threading.Event()
        release_update = threading.Event()
        finished = threading.Event()
        failures = []

        def connect(on_update, on_error, generation=None):
            on_update(json.dumps(BARE_FLAG))

        def update(flags):
            processing.set()
            release_update.wait(1)

        def start():
            try:
                self.api.start(update, self.on_error)
            except Exception as error:
                failures.append(error)
            finally:
                finished.set()

        with patch.object(self.api.eventsource, 'start', side_effect=connect):
            caller = threading.Thread(target=start, daemon=True)
            caller.start()
            try:
                self.assertTrue(processing.wait(1))
                self.assertFalse(finished.wait(0.05))
            finally:
                release_update.set()
                caller.join(1)
        self.assertTrue(finished.is_set())
        self.assertEqual([], failures)

    def test_late_callbacks_from_a_failed_attempt_are_ignored(self):
        self.api.conn_timeout_millis = 10
        with patch.object(self.api.eventsource, 'start') as connect:
            with self.assertRaises(Exception):
                self.api.start(self.on_success, self.on_error)
            old_update, old_error = connect.call_args[0][:2]

        self.api.conn_timeout_millis = 2000

        def successful_connect(on_update, on_error, generation=None):
            on_update(json.dumps(BARE_FLAG))

        with patch.object(self.api.eventsource, 'start', side_effect=successful_connect):
            self.api.start(self.on_success, self.on_error)
            old_update(json.dumps(BARE_FLAG))
            old_error('late error from the abandoned attempt')
        self.assertEqual(1, self.success_count)
        self.assertEqual(0, self.error_count)


if __name__ == '__main__':
    unittest.main()
