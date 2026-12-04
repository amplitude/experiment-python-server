import json
import threading
import time
import unittest
from unittest.mock import Mock, patch

from src.amplitude_experiment.evaluation.types import EvaluationFlag
from src.amplitude_experiment.local.client import LocalEvaluationClient
from src.amplitude_experiment.local.config import LocalEvaluationConfig


class StreamStartupTest(unittest.TestCase):
    def setUp(self):
        self.client = LocalEvaluationClient('test-key', LocalEvaluationConfig(
            stream_updates=True, stream_flag_conn_timeout=30,
            flag_config_polling_interval_millis=100, logger=Mock()))
        self.runner = self.client.deployment_runner
        self.wrapper = self.runner.flag_updater
        self.wrapper.retry_delay_millis = 50
        self.wrapper.max_jitter_millis = 0
        self.stream_api = self.wrapper.main_updater.flag_config_stream_api
        self.poller = self.wrapper.fallback_updater.main_updater

    def tearDown(self):
        self.client.stop()
        self.runner.flag_config_api._connection_pool.close()

    def patch_method(self, target, name, **kwargs):
        patcher = patch.object(target, name, **kwargs)
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    @staticmethod
    def flags(revision):
        return [EvaluationFlag('flag', {}, [], metadata={'revision': revision})]

    def revision(self):
        flag = self.client.flag_config_storage.get_flag_config('flag')
        return flag.metadata['revision'] if flag else None

    def wait_for(self, condition):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.01)
        self.fail('Timed out waiting for flag update or stream recovery')

    def test_timeout_keeps_polling_and_retries_until_stream_recovers(self):
        stream_available = threading.Event()

        def connect(on_update, on_error, generation=None):
            if stream_available.is_set():
                on_update(json.dumps([{
                    'key': 'flag', 'variants': {}, 'segments': [],
                    'metadata': {'revision': 'stream'},
                }]))

        stream_start = self.patch_method(self.stream_api.eventsource, 'start', side_effect=connect)
        fetch = self.patch_method(self.runner.flag_config_api, 'get_flag_configs',
                                  return_value=self.flags('initial'))
        self.client.start()
        self.assertEqual('initial', self.revision())
        self.assertTrue(self.poller.flag_poller.is_running)
        self.assertFalse(self.wrapper.main_retry_stopper.is_set())

        fetch.return_value = self.flags('polled')
        self.wait_for(lambda: self.revision() == 'polled')
        self.wait_for(lambda: stream_start.call_count >= 2)
        self.assertTrue(self.poller.flag_poller.is_running)

        stream_available.set()
        self.wait_for(lambda: self.revision() == 'stream' and
                      not self.poller.flag_poller.is_running and
                      self.wrapper.main_retry_stopper.is_set())

    def test_both_startup_paths_fail_raises_without_background_retries(self):
        stream_start = self.patch_method(self.stream_api.eventsource, 'start')
        fetch = self.patch_method(self.runner.flag_config_api, 'get_flag_configs',
                                  side_effect=RuntimeError('flag API unavailable'))
        with patch.object(self.wrapper, 'start_main_retry') as retry, \
                patch.object(self.wrapper, 'start_fallback_retry') as fallback_retry:
            with self.assertRaisesRegex(RuntimeError, 'flag API unavailable'):
                self.client.start()
            retry.assert_not_called()
            fallback_retry.assert_not_called()
        stream_start.assert_called_once()
        fetch.assert_called_once()
        self.assertFalse(self.poller.flag_poller.is_running)
        self.assertEqual({}, self.client.flag_config_storage.get_flag_configs())

    def test_initial_stream_error_starts_fallback_only_once(self):
        connected = threading.Event()

        def connect(on_update, on_error, generation=None):
            on_error('HTTP 503')
            connected.set()

        self.patch_method(self.stream_api.eventsource, 'start', side_effect=connect)
        self.patch_method(self.runner.flag_config_api, 'get_flag_configs',
                          return_value=self.flags('polled'))
        with patch.object(self.wrapper.fallback_updater, 'start',
                          wraps=self.wrapper.fallback_updater.start) as fallback_start:
            self.client.start()
            self.assertTrue(connected.wait(2))
            fallback_start.assert_called_once()
        self.assertEqual('polled', self.revision())
        self.assertTrue(self.poller.flag_poller.is_running)
        self.assertFalse(self.wrapper.main_retry_stopper.is_set())
        self.client.logger.warning.assert_called()
        self.assertTrue(any('HTTP 503' in str(call) for call in self.client.logger.warning.call_args_list))

    def test_polling_outage_waits_before_retrying_and_recovers(self):
        retry_attempted = threading.Event()

        def connect(on_update, on_error, generation=None):
            on_error('HTTP 503')

        self.patch_method(self.stream_api.eventsource, 'start', side_effect=connect)
        fetch = self.patch_method(self.runner.flag_config_api, 'get_flag_configs',
                                  return_value=self.flags('initial'))
        self.client.start()

        def fail():
            retry_attempted.set()
            raise RuntimeError('flag API unavailable')

        fetch.side_effect = fail
        # Trigger the periodic polling failure without waiting for its timer.
        self.poller.flag_poller.function()
        retry_attempted.clear()
        self.assertFalse(retry_attempted.wait(0.03), 'polling retried without its configured delay')
        self.assertTrue(retry_attempted.wait(1))
        fetch.side_effect = None
        fetch.return_value = self.flags('recovered')
        self.wait_for(lambda: self.revision() == 'recovered')


if __name__ == '__main__':
    unittest.main()
