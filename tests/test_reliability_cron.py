"""Managed WordPress cron execution, recovery and dispatcher regressions."""

import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock


ROOT = Path(__file__).resolve().parents[1]
INTEGRATION = ROOT / 'tests/integration'
PHP = os.environ.get('LEANSTACK_TEST_PHP') or shutil.which('php')
WP_CORE = os.environ.get('LEANSTACK_WORDPRESS_CORE')


@unittest.skipUnless(PHP and WP_CORE, 'set LEANSTACK_TEST_PHP and LEANSTACK_WORDPRESS_CORE for WordPress PHP tests')
class CronPHPTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='leanstack-cron-')
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        (self.home / 'htdocs/wp-content').mkdir(parents=True)
        self.journal = self.home / '.leanstack-cron/journal.json'
        self.command = [PHP, '-n', '-d', 'display_errors=0', '-d', 'log_errors=0',
                        str(INTEGRATION / 'phase5_cron_fixture.php'), str(self.home)]

    def invoke(self, *args):
        return subprocess.run([*self.command, *args], capture_output=True, text=True, timeout=8)

    def result(self, *args):
        process = self.invoke(*args)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertEqual(process.stderr, '')
        self.assertNotIn('fixture-private-data', process.stdout)
        return json.loads(process.stdout)

    def seed(self, hook='store_event', schedule='once', payload='fixture-private-data'):
        process = self.invoke('seed', '-20', hook, schedule, payload)
        self.assertEqual(process.returncode, 0, process.stderr or process.stdout)
        return int(process.stdout)

    def count(self):
        path = self.home / 'callbacks'
        return len(path.read_text().splitlines()) if path.exists() else 0

    def review(self, action='review', attempt='', expected=0, mode='success'):
        import cron
        loader = self.home / 'htdocs/wp-load.php'
        loader.write_text(f"""<?php
$argv = ['', dirname(__DIR__), 'load', '{mode}'];
require '{INTEGRATION}/phase5_cron_fixture.php';
""")
        request = cron.Review(action, attempt)
        site = cron.Site(1, 'shop.example', '', '', '')
        with unittest.mock.patch.object(cron, '_tenant_command', side_effect=lambda _site, _root, fd, adapter: (
                [*self.command[:-2], '-r', adapter, '--', str(loader.parent), site.domain, str(fd)],
                loader.parent, os.environ.copy(), {})):
            child = cron.launch_site(site, self.home, time.monotonic(), request)
            child.process.wait(timeout=8)
            result = child.poll(time.monotonic(), False)
        self.assertEqual(child.process.returncode, expected)
        self.assertIsNotNone(request.report, result)
        self.assertNotIn('fixture-private-data', json.dumps(request.report))
        return request.report

    def test_review_after_exit_and_replay_before_effect(self):
        self.seed(schedule='fixture_minute')
        self.assertEqual(self.invoke('run', 'exit').returncode, 0)
        self.assertEqual(self.result('run')['attempted'], 0)
        future = self.result('inventory')
        before = self.journal.read_bytes()
        held = self.review()['pending'][0]
        self.assertEqual(held['state'], 'uncertain')
        self.assertEqual(self.journal.read_bytes(), before)
        with self.journal.with_name('lock').open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.review('acknowledge', held['attempt_id'], 75)['status'], 'busy')
        self.assertEqual(self.journal.read_bytes(), before)
        ack = self.review('acknowledge', held['attempt_id'])
        self.assertEqual((ack['status'], ack['pending'], self.count()), ('ok', [], 1))
        self.assertEqual(ack['history'][0]['ran_via'], 'ls-cron-queue')
        self.assertEqual(self.review('retry', held['attempt_id'], 1)['status'], 'stale')
        self.seed(hook='action_scheduler_run_queue')
        self.result('run', 'throw-before')
        token = self.review()['pending'][0]['attempt_id']
        self.assertEqual(self.review('retry', token)['status'], 'ok')
        self.assertEqual(self.review('retry', token, 1)['status'], 'stale')
        self.assertEqual(self.result('inventory'), future)
        self.assertEqual(self.count(), 2)

    def stop_after_marker(self, mode, marker, signum):
        process = subprocess.Popen([*self.command, 'run', mode], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            until = time.monotonic() + 5
            while not (self.home / marker).exists() and time.monotonic() < until:
                self.assertIsNone(process.poll())
                time.sleep(0.01)
            self.assertTrue((self.home / marker).exists())
            state = self.result('status')
            completion = self.journal.read_bytes()
            self.assertEqual(self.result('run', 'success', 'wp_dashboard')['status'], 'busy')
            self.assertEqual(self.journal.read_bytes(), completion)
            inode = self.journal.with_name('lock').stat().st_ino
            process.send_signal(signum)
            stdout, stderr = process.communicate(timeout=8)
            self.assertEqual((stdout, stderr), (b'', b''))
            self.assertEqual(process.returncode, -signum)
            self.assertEqual(self.result('run')['status'], 'review_required')
            self.assertEqual(self.journal.with_name('lock').stat().st_ino, inode)
            return state
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)

    def test_one_shot_empty_repeat_and_metrics(self):
        due = self.seed()
        report = self.result('run')
        self.assertEqual((report['status'], report['attempted'], report['succeeded']), ('ok', 1, 1))
        self.assertEqual(report['clock']['oldest_due_at'], due)
        self.assertEqual(self.result('inventory'), [])
        self.assertEqual(self.result('run')['attempted'], 0)
        self.assertEqual(self.count(), 1)
        summary = self.result('status')
        self.assertEqual((summary['total_runs'], summary['total_events_processed']), (2, 1))
        self.assertEqual(stat.S_IMODE(self.journal.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.journal.stat().st_mode), 0o600)

    def test_recurrence_and_explicit_retry_keep_one_successor(self):
        original = self.seed(schedule='fixture_minute')
        failure = self.result('run', 'throw')
        self.assertEqual((failure['status'], failure['succeeded'], failure['uncertain']), ('review_required', 0, 1))
        future = self.result('inventory')
        self.assertEqual(len(future), 1)
        self.assertGreater(future[0]['timestamp'], original)
        token = self.result('status')['pending'][0]['attempt_id']
        self.assertEqual(self.result('run')['attempted'], 0)
        self.assertEqual(self.result('retry', 'success', token)['status'], 'ok')
        self.assertEqual(self.result('retry', 'success', token)['status'], 'stale')
        last_run = self.result('status')['history'][0]
        self.assertEqual((last_run['review_action'], last_run['attempt_id']), ('retry', token))
        self.assertEqual(self.result('inventory'), future)
        self.assertEqual(self.count(), 2)

    def test_failed_reschedule_and_lost_unschedule_keep_exact_work(self):
        original = self.seed(schedule='fixture_minute')
        failure = self.result('run', 'reschedule-fail')
        self.assertEqual((failure['attempted'], failure['failed'], self.count()), (1, 1, 0))
        self.assertEqual(len(self.result('inventory')), 1)
        token = self.result('status')['pending'][0]['attempt_id']
        failure = self.result('retry', 'unschedule-fail', token)
        self.assertEqual((failure['status'], failure['failed'], self.count()), ('review_required', 1, 0))
        before = self.result('inventory')
        self.assertEqual([row['timestamp'] for row in before][:1], [original])
        self.assertEqual(len(before), 2)
        current = self.result('status')['pending'][0]['attempt_id']
        self.assertNotEqual(token, current)
        self.assertEqual(self.result('ack', 'success', token)['status'], 'stale')
        self.assertEqual(self.result('ack', 'success', current)['status'], 'ok')
        self.assertEqual(self.result('status')['history'][0]['review_action'], 'acknowledge')
        self.assertEqual(self.result('inventory'), before[1:])
        self.assertEqual(self.count(), 0)

    def test_shutdown_and_fatal_retain_uncertain_outcome(self):
        for mode in ('exit', 'fatal'):
            with self.subTest(mode=mode):
                self.seed()
                stopped = self.invoke('run', mode)
                self.assertEqual(stopped.returncode == 0, mode == 'exit')
                self.assertEqual((stopped.stdout, stopped.stderr), ('', ''))
                self.assertEqual(self.result('run')['attempted'], 0)
                held = self.result('status')['pending'][0]
                self.assertEqual(held['state'], 'uncertain')
                self.assertEqual(self.result('ack', 'success', held['attempt_id'])['status'], 'ok')
        self.assertEqual(self.count(), 2)

    def test_kill_after_unscheduling_does_not_repeat_side_effect(self):
        self.seed(schedule='fixture_minute')
        before = self.stop_after_marker('hold-removal', 'mutated', signal.SIGKILL)
        self.assertEqual(before['pending'][0]['state'], 'prepared')
        self.assertEqual(self.count(), 0)
        future = self.result('inventory')
        self.assertEqual(len(future), 1)
        token = self.result('status')['pending'][0]['attempt_id']
        self.assertEqual(self.result('retry', 'success', token)['status'], 'ok')
        self.assertEqual(self.result('inventory'), future)
        self.assertEqual(self.count(), 1)

    def test_lost_reschedule_acknowledgment_preserves_exact_successor(self):
        original = self.seed(schedule='fixture_minute')
        self.stop_after_marker('hold-reschedule', 'rescheduled', signal.SIGKILL)
        self.assertEqual(self.count(), 0)
        queue = self.result('inventory')
        self.assertEqual(queue[0]['timestamp'], original)
        self.assertEqual(len(queue), 2)
        token = self.result('status')['pending'][0]['attempt_id']
        self.assertEqual(self.result('retry', 'success', token)['status'], 'ok')
        self.assertEqual(self.result('inventory'), queue[1:])
        self.assertEqual(self.count(), 1)

    def test_busy_dashboard_and_term_after_callback_side_effect(self):
        self.seed()
        before = self.stop_after_marker('hold', 'in_callback', signal.SIGTERM)
        self.assertEqual(before['pending'][0]['state'], 'running')
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.result('run')['attempted'], 0)
        self.assertEqual(self.count(), 1)

    def test_unwritable_or_invalid_state_stops_before_claim(self):
        self.seed()
        self.journal.parent.mkdir(mode=0o700)
        self.journal.with_name('lock').symlink_to(self.home / 'missing')
        self.assertEqual(self.result('run')['status'], 'failed')
        self.journal.with_name('lock').unlink()
        self.journal.with_name('.journal-next').mkdir(mode=0o700)
        self.assertEqual(self.result('run')['status'], 'failed')
        self.assertEqual(self.count(), 0)
        self.assertEqual(len(self.result('inventory')), 1)
        self.assertFalse(self.journal.exists())

    def test_failed_post_callback_journal_publication_keeps_prior_evidence(self):
        self.seed()
        self.assertEqual(self.result('run', 'journal-fail')['status'], 'failed')
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.result('status')['pending'][0]['state'], 'running')
        self.journal.with_name('.journal-next').rmdir()
        self.assertEqual(self.result('run')['status'], 'review_required')
        self.assertEqual(self.result('status')['pending'][0]['state'], 'uncertain')
        self.assertEqual(self.count(), 1)

    def test_full_journal_retains_entries_and_stops_before_next_claim(self):
        for index in range(65):
            self.seed(payload=f'private-{index}')
        before = sum(row['count'] for row in self.result('inventory'))
        self.assertEqual(before, 65)
        result = self.result('run', 'throw')
        self.assertEqual((result['status'], result['attempted'], result['uncertain']), ('review_required', 64, 64))
        state = self.result('status')
        self.assertEqual(len(state['pending']), 64)
        self.assertEqual(sum(row['count'] for row in self.result('inventory')), 1)
        self.assertEqual(self.result('run')['attempted'], 0)
        self.assertEqual(self.result('status')['pending'], state['pending'])

    def test_oversized_first_occurrence_stays_queued_and_later_work_runs(self):
        oversized = 'private-oversized-payload' * 3000
        seeded = self.invoke('seed', '-120', 'store_event', 'once', oversized)
        self.assertEqual(seeded.returncode, 0, seeded.stderr)
        blocked_at = int(seeded.stdout)
        self.seed(hook='retry_safe_event')
        report = self.result('run')
        self.assertEqual((report['status'], report['attempted'], report['succeeded']), ('review_required', 1, 1))
        self.assertEqual(self.count(), 1)
        status = self.result('status')
        self.assertEqual(status['pending'], [])
        self.assertEqual(status['blocked_count'], 1)
        self.assertEqual(status['blocked'], [{'hook': 'store_event', 'scheduled_at': blocked_at,
                                            'reason': 'arguments_limit'}])
        self.assertNotIn('private-oversized-payload', self.journal.read_text())
        self.assertEqual(self.result('inventory'), [{'hook': 'store_event', 'timestamp': blocked_at, 'count': 1}])
        self.assertEqual(self.result('run')['attempted'], 0)
        self.assertEqual(self.count(), 1)

    def test_opted_retry_backoff_and_exhaustion_across_processes(self):
        self.seed(hook='retry_safe_event')
        self.assertEqual(self.result('run', 'throw')['uncertain'], 1)
        for delay in (60, 300):
            held = self.result('status')['pending'][0]
            self.assertGreaterEqual(held['next_retry_at'] - int(time.time()), delay - 3)
            self.assertEqual(self.result('run', 'throw')['attempted'], 0)
            state = json.loads(self.journal.read_text())
            state['pending'][held['occurrence_id']]['next_retry_at'] = int(time.time()) - 1
            self.journal.write_text(json.dumps(state))
            self.assertEqual(self.result('run', 'throw')['attempted'], 1)
        held = self.result('status')['pending'][0]
        self.assertEqual(held['attempts'], 3)
        self.assertIsNone(held['next_retry_at'])
        self.assertEqual(self.result('run')['attempted'], 0)
        self.assertEqual(self.count(), 3)

    def test_unsafe_payload_replay_and_legacy_telemetry(self):
        legacy = self.home / 'nginx/.cron_status.json'
        legacy.parent.mkdir()
        legacy.write_text(json.dumps({'total_runs': 3, 'total_events_processed': 7, 'history': [],
                                      'ran_via': 'ls-cron-queue', 'undisclosed': 'fixture-private-data'}))
        self.assertEqual(self.result('status')['total_events_processed'], 7)
        self.assertFalse(self.journal.exists())
        self.seed(hook='object_event')
        started = self.result('run', 'throw-before')
        self.assertEqual(started['uncertain'], 1)
        held = self.result('status')['pending'][0]
        self.assertFalse(held['can_retry'])
        self.assertEqual(self.review('retry', held['attempt_id'], 1)['status'], 'unavailable')
        self.assertEqual(self.result('retry', 'success', held['attempt_id'])['status'], 'review_required')
        self.assertEqual(self.result('ack', 'success', held['attempt_id'])['status'], 'ok')
        self.assertEqual(self.result('status')['total_events_processed'], 7)
        self.assertEqual(self.count(), 0)

    def test_other_site_is_independent_and_history_is_bounded(self):
        second = self.home / 'second'
        (second / 'htdocs/wp-content').mkdir(parents=True)
        commands = [*self.command[:-1], str(second)]
        self.seed()
        process = subprocess.Popen([*self.command, 'run', 'hold'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            until = time.monotonic() + 5
            while not (self.home / 'in_callback').exists() and time.monotonic() < until:
                time.sleep(0.01)
            self.assertTrue((self.home / 'in_callback').exists())
            subprocess.run([*commands, 'seed', '-20'], check=True, capture_output=True, timeout=5)
            independent = subprocess.check_output([*commands, 'run'], text=True, timeout=5)
            self.assertEqual(json.loads(independent)['succeeded'], 1)
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
        for _ in range(21):
            self.result('run')
        report = self.result('status')
        self.assertEqual(len(report['history']), 20)
        self.assertEqual(report['total_runs'], 22)
        self.assertEqual(report['unresolved'], 1)


sys.path.insert(0, str(INTEGRATION))
from phase5_rollout import BootstrapCronRollout, FreshCronRollout, InstalledCronRollout
from phase5_scheduler import CronCommandTests, SchedulerTests
