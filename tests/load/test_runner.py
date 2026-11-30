import importlib.util
import json
import os
import pathlib
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('load_runner', ROOT / 'scripts/run-data-load-test.py')
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


def sample(**changes):
    value = dict(container_id='id', image_id='image', restart_count=0, host_oom_kill=3, container_oom_kill=0, started_at='start', running=True, health='healthy', backup_active=False, available_mib=500, data_mib=100, swap_used_pct=50, cpu_pct=20)
    value.update(changes)
    return value


class GuardTests(unittest.TestCase):
    def test_normal_host_is_accepted(self):
        guard = runner.Guard()
        self.assertIsNone(guard.sample(sample(), 0))
        self.assertIsNone(guard.tick(5, 0))

    def test_monitor_loss_after_ten_seconds(self):
        guard = runner.Guard()
        guard.sample(sample(), 0)
        self.assertIsNone(guard.tick(10, 0))
        self.assertIn('Monitoramento', guard.tick(10.1, 0))

    def test_probe_errors_do_not_refresh_monitor_coverage(self):
        guard = runner.Guard()
        guard.sample(sample(), 0)
        guard.sample({'probe_error': 'TimeoutError'}, 9)
        self.assertIsNotNone(guard.tick(11, 0))

    def test_oom_restart_and_replacement_stop_immediately(self):
        for key, value in [('host_oom_kill', 4), ('container_oom_kill', 1), ('restart_count', 1), ('container_id', 'new'), ('image_id', 'new'), ('started_at', 'new')]:
            with self.subTest(key=key):
                guard = runner.Guard()
                guard.sample(sample(), 0)
                self.assertIn(key, guard.sample(sample(**{key: value}), 5))

    def test_resource_pressure_never_stops_operational_policy(self):
        guard = runner.Guard()
        for now in range(0, 121, 5):
            self.assertIsNone(guard.sample(sample(available_mib=50, data_mib=1200, swap_used_pct=99, cpu_pct=100), now))
            self.assertIsNone(guard.tick(now, 0))

    def test_detected_import_stops(self):
        self.assertIn('importação', runner.Guard().sample(sample(concurrent_operation=True), 0))

    def test_unhealthy_or_stopped_service_stops(self):
        for changes in [{'health': 'unhealthy'}, {'running': False}]:
            self.assertIsNotNone(runner.Guard().sample(sample(**changes), 0))

    def test_three_readiness_failures_and_reset(self):
        guard = runner.Guard()
        for success in [False, False, True, False, False]:
            self.assertIsNone(guard.ready(success))
        self.assertIsNotNone(guard.ready(False))

    def test_backup_stops_immediately(self):
        self.assertIn('Backup', runner.Guard().sample(sample(backup_active=True), 0))

    def test_http_window_needs_twenty_responses(self):
        guard = runner.Guard()
        guard.sample(sample(), 0)
        for _ in range(19):
            guard.request({'value': 100, 'tags': {'failed': '1'}}, 0)
        self.assertIsNone(guard.tick(0, 0))
        guard.request({'value': 100, 'tags': {'failed': '0'}}, 0)
        self.assertIsNone(guard.tick(0, 0))

    def test_expired_http_failures_are_removed(self):
        guard = runner.Guard()
        guard.sample(sample(), 31)
        for _ in range(20):
            guard.request({'value': 100, 'tags': {'failed': '1'}}, 0)
        self.assertIsNone(guard.tick(31, 0))

    def test_slow_bulk_does_not_trigger_paginated_guard(self):
        for kind, expected in [('bulk', False), ('paginated', True)]:
            guard = runner.Guard()
            guard.sample(sample(), 0)
            for _ in range(20):
                guard.request({'value': 6000, 'tags': {'failed': '0', 'kind': kind}}, 0)
            self.assertIsNone(guard.tick(0, 0))


class GeneratorExitTests(unittest.TestCase):
    def execute_fake(self, code, complete):
        with tempfile.TemporaryDirectory() as folder:
            run = runner.Run.__new__(runner.Run)
            run.folder = pathlib.Path(folder)
            run.id = 'local'
            run.reason = None
            run.lock = threading.Lock()
            run.container = None
            run.generator = None
            if complete:
                (run.folder / 'k6-smoke-summary.json').write_text(json.dumps({'metrics': {'pomi_smoke_completed': {'count': 1}}}))
            process = mock.Mock()
            process.poll.return_value = code
            process.wait.return_value = code
            with mock.patch.object(runner.subprocess, 'Popen', return_value=process):
                success = run.generate('smoke')
            return success, run.reason

    def test_degraded_but_complete_smoke_allows_load(self):
        self.assertEqual(self.execute_fake(99, True), (True, None))

    def test_incomplete_smoke_blocks_load_even_with_normal_exit(self):
        success, reason = self.execute_fake(0, False)
        self.assertFalse(success)
        self.assertIn('incompleto', reason)

    def test_script_abort_blocks_load(self):
        success, reason = self.execute_fake(108, False)
        self.assertFalse(success)
        self.assertIn('108', reason)


class ReportTests(unittest.TestCase):
    def test_completed_degraded_interrupted_and_unexecuted_are_distinct(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            run = runner.Run.__new__(runner.Run)
            run.folder = root / 'artifacts'
            run.folder.mkdir()
            run.id = 'local'
            run.samples = []
            run.readiness = []
            run.metadata = {'scenario_revision': 'test'}
            run.reason = 'Três falhas consecutivas de readiness'
            run.load_started = 1
            run.load_elapsed = 500
            run.max_vus = 5
            run.points = [
                {'mode': 'load', 'value': duration, 'tags': {'plateau': level, 'phase': 'hold', 'kind': 'detail', 'route': '/courses/:id', 'profile': 'consultation', 'failed': '0'}}
                for level, duration in [('1', 100), ('2', 2000), ('5', 100)]
            ]
            run.initial_points = [{'mode': 'load', 'value': 40000, 'tags': {'plateau': '2'}}]
            with mock.patch.object(runner, 'ROOT', root / 'infra'):
                run.report()
            result = json.loads((run.folder / 'result.json').read_text())
            states = {p['vus']: p['state'] for p in result['plateaus']}
            self.assertEqual(states, {1: 'concluído', 2: 'degradado', 5: 'interrompido', 10: 'não executado', 15: 'não executado', 25: 'não executado'})
            self.assertEqual(result['http_accepted_plateaus'], [1])
            self.assertEqual(result['policy'], 'degradation-allowed-v1')


monitor_spec = importlib.util.spec_from_file_location('load_monitor', ROOT / 'scripts/data-load-monitor.py')
monitor = importlib.util.module_from_spec(monitor_spec)
monitor_spec.loader.exec_module(monitor)


class PostgresSamplerTests(unittest.TestCase):
    def test_blocked_database_does_not_block_host_sampling(self):
        entered = threading.Event()
        release = threading.Event()
        def blocked():
            entered.set()
            release.wait(2)
            return {'active_imports': 0}
        sampler = monitor.PostgresSampler(collect=blocked, interval=15)
        try:
            self.assertTrue(entered.wait(1))
            started = time.monotonic()
            self.assertEqual(sampler.latest(), {})
            self.assertLess(time.monotonic()-started, .1)
        finally:
            sampler.stop.set()
            release.set()
            sampler.thread.join(1)

    def test_database_failure_is_reported_without_stopping_host(self):
        def failure():
            raise TimeoutError('database busy')
        sampler = monitor.PostgresSampler(collect=failure, interval=15)
        try:
            deadline = time.monotonic()+1
            result = {}
            while not result and time.monotonic()<deadline:
                result = sampler.latest()
                time.sleep(.005)
            self.assertEqual(result['postgres_error'], 'TimeoutError')
        finally:
            sampler.stop.set()
            sampler.thread.join(1)


class MemoryRatesTests(unittest.TestCase):
    def pressure(self, some, full):
        return f'some avg10=0 total={some}\nfull avg10=0 total={full}'

    def test_initial_sample_has_no_invented_zero_rates(self):
        rates = monitor.MemoryRates()
        result = rates.update(0, {'pswpin': 0, 'pswpout': 0}, self.pressure(0, 0), 4096)
        self.assertIsNone(result['swap_in_mib_s'])
        self.assertIsNone(result['psi_full_pct'])

    def test_swap_rate_uses_actual_page_size_and_elapsed_time(self):
        rates = monitor.MemoryRates()
        rates.update(0, {'pswpin': 0, 'pswpout': 0}, self.pressure(0, 0), 8192)
        result = rates.update(5, {'pswpin': 640, 'pswpout': 320}, self.pressure(500000, 250000), 8192)
        self.assertEqual(result['swap_in_mib_s'], 1)
        self.assertEqual(result['swap_out_mib_s'], .5)
        self.assertEqual(result['psi_some_pct'], 10)
        self.assertEqual(result['psi_full_pct'], 5)

    def test_counter_reset_invalidates_rate(self):
        rates = monitor.MemoryRates()
        rates.update(0, {'pswpin': 100, 'pswpout': 100}, self.pressure(1000, 1000), 4096)
        result = rates.update(5, {'pswpin': 0, 'pswpout': 0}, self.pressure(0, 0), 4096)
        self.assertIsNone(result['swap_in_mib_s'])

    def test_window_evicts_old_samples(self):
        rates = monitor.MemoryRates()
        for now in range(0, 66, 5):
            result = rates.update(now, {'pswpin': now, 'pswpout': now}, self.pressure(now, now), 4096)
        self.assertEqual(result['memory_window_seconds'], 30)


@unittest.skipUnless(os.environ.get('POMI_K6_INTEGRATION') == '1', 'Docker integration opt-in')
class K6Tests(unittest.TestCase):
    def execute_smoke(self, invalid=False):
        paths = []
        statistics = {'active': 0, 'peak': 0, 'events': []}
        lock = threading.Lock()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                with lock:
                    paths.append(self.path)
                    statistics['active'] += 1
                    statistics['peak'] = max(statistics['peak'], statistics['active'])
                    statistics['events'].append(('start', self.path, time.monotonic()))
                time.sleep(0.6 if self.path.startswith('/catalog-program?') else 0.15)
                next_link = '/courses?page=2&pageSize=1000' if self.path == '/courses?page=1&pageSize=1000' else None
                body = json.dumps({'data': [], 'links': {'next': 'https://invalid.example/steal' if invalid else next_link}}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    with lock:
                        statistics['active'] -= 1
                        statistics['events'].append(('end', self.path, time.monotonic()))

            def log_message(self, *_):
                pass

        class Server(ThreadingHTTPServer):
            request_queue_size = 32

        server = Server(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as folder:
                pathlib.Path(folder, 'fixtures.json').write_text(json.dumps({'base_url': f'http://127.0.0.1:{server.server_port}', 'catalog_id': 1, 'study_period_id': 2, 'class_id': 3, 'catalog_program_id': 4, 'courses': [{'id': 5, 'code': 'MC102'}]}))
                process = subprocess.run(['docker', 'run', '--rm', '--network', 'host', '--user', f'{os.getuid()}:{os.getgid()}', '-v', f'{ROOT / "tests/load/data-api.k6.js"}:/test.js:ro', '-v', f'{folder}:/artifacts', '-e', 'MODE=smoke', '-e', 'RUN_ID=local', runner.IMAGE, 'run', '--summary-export=/artifacts/summary.json', '/test.js'], capture_output=True, text=True, timeout=45)
                return process, paths, statistics
        finally:
            server.shutdown()
            server.server_close()

    def test_all_profiles_smoke_against_local_mock(self):
        process, paths, statistics = self.execute_smoke()
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertTrue(any('/catalog-program?' in p for p in paths))
        self.assertTrue(any('/courses?pageSize=all' in p for p in paths))
        self.assertTrue(any('filter[studyPeriod][id]' in p for p in paths))
        self.assertGreaterEqual(statistics['peak'], 4)
        events = statistics['events']
        page_two_start = next(t for event, path, t in events if event == 'start' and path == '/courses?page=2&pageSize=1000')
        programs_end = next(t for event, path, t in events if event == 'end' and path.startswith('/catalog-program?'))
        self.assertLess(page_two_start, programs_end)
        classes_start = next(t for event, path, t in events if event == 'start' and path.startswith('/classes?'))
        self.assertGreater(classes_start, programs_end)
        self.assertEqual(paths.count('/courses?pageSize=all'), 2)
        self.assertEqual(paths.count('/catalog-program?pageSize=all'), 2)

    def test_ramp_configuration_stops_at_twenty_five(self):
        with tempfile.TemporaryDirectory() as folder:
            pathlib.Path(folder, 'fixtures.json').write_text('{}')
            process = subprocess.run(['docker', 'run', '--rm', '--user', f'{os.getuid()}:{os.getgid()}', '-v', f'{ROOT / "tests/load/data-api.k6.js"}:/test.js:ro', '-v', f'{folder}:/artifacts', runner.IMAGE, 'inspect', '/test.js'], capture_output=True, text=True, timeout=30)
            self.assertEqual(process.returncode, 0, process.stderr)
            config = json.loads(process.stdout)
            scenarios = config['scenarios']
            stages = [scenario['stages'] for scenario in scenarios.values()]
            self.assertEqual([sum(s[index]['target'] for s in stages) for index in range(1, 12, 2)], [1, 2, 5, 10, 15, 25])
            self.assertTrue(all(s[-1]['target'] == 0 for s in stages))

    def test_external_pagination_is_rejected(self):
        process, _, _ = self.execute_smoke(invalid=True)
        self.assertNotEqual(process.returncode, 0)
        self.assertIn('Invalid pagination link', process.stdout + process.stderr)


if __name__ == '__main__':
    unittest.main()
