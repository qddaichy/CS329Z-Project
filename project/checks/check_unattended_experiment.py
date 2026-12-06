"""Unattended recovery policies and an injected two-attempt watchdog run."""
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from project.checkpointing import CheckpointError, atomic_json, read_json, wait_for_game_api
from project.tools.run_unattended_experiment import continuation, display_json, main, retry_policy


class UnattendedChecks(unittest.TestCase):
    def test_recovery_waits_for_real_api_after_listener_opens(self):
        proxy = Mock()
        proxy._post_message.side_effect = [None, 'not ready', '{"version": 1, "available": false}']
        with patch('project.checkpointing.time.sleep'):
            info = wait_for_game_api(proxy, timeout=2)
        self.assertFalse(info['available'])
        self.assertEqual(proxy._post_message.call_count, 3)
        self.assertTrue(all(call.args == ('observe_v2%save_info',) for call in proxy._post_message.call_args_list))

    def test_unready_api_times_out_before_loading_or_spending(self):
        proxy = Mock()
        proxy._post_message.return_value = None
        with patch('project.checkpointing.time.monotonic', side_effect=[0, 0, 2]), \
                patch('project.checkpointing.time.sleep'), self.assertRaises(CheckpointError):
            wait_for_game_api(proxy, timeout=1)
        proxy._post_message.assert_called_once_with('observe_v2%save_info')

    def test_atomic_checkpoint_retries_transient_windows_reader_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'latest.json'
            atomic_json(path, {'old': True})
            replace = Path.replace
            calls = []
            def locked(source, destination):
                calls.append(str(source))
                if len(calls) < 4:
                    raise PermissionError('WinError 5: viewer reader lock')
                return replace(source, destination)
            with patch.object(Path, 'replace', locked), patch('project.checkpointing.time.sleep'):
                atomic_json(path, {'new': True})
            self.assertEqual(len(calls), 4)
            self.assertEqual(read_json(path), {'new': True})
            self.assertEqual(list(Path(directory).glob('*.tmp')), [])

    def test_permanent_dashboard_lock_preserves_old_file_without_aborting_controller(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'live_status.json'
            atomic_json(path, {'old': True})
            with patch.object(Path, 'replace', side_effect=PermissionError('locked')), \
                    patch('project.checkpointing.time.sleep'), patch('sys.stderr'):
                self.assertFalse(display_json(path, {'new': True}))
            self.assertEqual(read_json(path), {'old': True})
            self.assertEqual(list(Path(directory).glob('*.tmp')), [])

    def test_manual_stop_and_completion_never_retry(self):
        self.assertEqual(retry_policy({}, 1, {'stop': True}, True), 'stopped')
        self.assertEqual(retry_policy({'stop_reason': 'interrupted'}, 1, {}, True), 'stopped')
        self.assertEqual(retry_policy({'success': True, 'evaluation': {'completed': True}}, 0, {}, True), 'completed')
        self.assertEqual(retry_policy({'error': 'model outage'}, 1, {}, False), 'no_checkpoint')

    def test_transient_model_game_and_navigation_errors_retry_with_checkpoint(self):
        for reason in ('error', 'navigation_stalled', 'daily_review_failed', 'max_steps'):
            with self.subTest(reason=reason):
                self.assertEqual(retry_policy({'stop_reason': reason}, 1, {}, True), 'retry')
        self.assertEqual(retry_policy({'error': '401 Unauthorized'}, 1, {}, True), 'credentials_or_credit_error')
        self.assertEqual(retry_policy({'error': '402 Payment Required'}, 1, {}, True), 'credentials_or_credit_error')

    def test_deterministic_morning_checkpoint_rejection_does_not_repeat_paid_days(self):
        summary = {'stop_reason': 'error', 'day_checkpoints': {'checkpoint_error':
            'Could not safely capture the native morning save: Morning persistence requires a paused isolated slot.'}}
        self.assertEqual(retry_policy(summary, 1, {}, True), 'checkpoint_repair_required')

    def test_recovery_inherits_fifteen_day_target_model_and_latest_memory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            atomic_json(root / 'llm_profile.json', {'comp_model': 'google/gemini-4-hydrogen'})
            atomic_json(root / 'config.json', {'strategy': 'hybrid_economics', 'profit_days': 15,
                'model': 'google/gemini-4-hydrogen', 'provider': 'openrouter', 'max_seconds': 86400,
                'show_live_log': True})
            argv = continuation(root, root / 'next', 900)
            self.assertEqual(argv[argv.index('--profit-days') + 1], '15')
            self.assertEqual(argv[argv.index('--resume-memory') + 1], 'latest')
            self.assertEqual(argv[-1], '900')
            self.assertIn('--show-live-log', argv)

    def test_controller_restart_keeps_previous_attempt_and_original_time_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session, source = root / 'session', root / 'session/attempt001'
            profile, fixture = root / 'profile.json', root / 'fixture.json'
            created = datetime.now(timezone.utc).isoformat()
            atomic_json(profile, {'comp_model': 'offline'})
            atomic_json(fixture, {})
            atomic_json(source / 'config.json', {'strategy': 'hybrid_economics', 'profit_days': 15, 'model': 'offline'})
            atomic_json(source / 'llm_profile.json', {'comp_model': 'offline'})
            atomic_json(session / 'session.json', {'created_at': created, 'profit_days': 15,
                'max_hours': 24, 'max_restarts': 30, 'same_day_restart_limit': 6, 'stall_seconds': 600,
                'profile': str(profile), 'fixture': str(fixture)})
            atomic_json(session / 'status.json', {'state': 'controller_error', 'error': 'reader lock',
                'attempts': [{'attempt': 1, 'output': str(source), 'source': None}]})
            calls = []
            def popen(argv, **kwargs):
                calls.append(argv)
                child = Mock(pid=600 + len(calls), returncode=0)
                child.poll.return_value = 0
                if 'project.tools.run_supervised_experiment' in argv:
                    output = Path(argv[argv.index('--output-dir') + 1])
                    atomic_json(output / 'summary.json', {'success': True, 'evaluation': {'completed': True}})
                return child
            def checkpoint(output):
                return {'day_path': str(root / '1-spring-02'), 'previous_usage': {'prompt_tokens': 1234}}
            with patch('project.tools.run_unattended_experiment.psutil.process_iter', return_value=[]), \
                    patch('project.tools.run_unattended_experiment.game_processes', return_value=[]), \
                    patch('project.tools.run_unattended_experiment.subprocess.Popen', side_effect=popen), \
                    patch('project.tools.run_unattended_experiment.load_resume', side_effect=checkpoint), \
                    patch('project.tools.run_unattended_experiment.dotenv_values', return_value={'STARDEW_APP_PATH': str(root / 'game.exe')}), \
                    patch('project.game.actions.ActionProxy'):
                self.assertEqual(main(['--session', str(session), '--profile', str(profile),
                    '--fixture', str(fixture), '--continue-session']), 0)
            self.assertEqual(read_json(session / 'session.json')['created_at'], created)
            result = read_json(session / 'result.json')
            self.assertEqual(len(result['attempts']), 2)
            self.assertEqual(result['attempts'][1]['source'], str(source))
            self.assertEqual(result['cumulative_usage']['prompt_tokens'], 1234)
            self.assertTrue(list(session.glob('controller_restart_*.json')))

    def test_watchdog_recovers_despite_dashboard_locks_and_publishes_completion_without_http(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profile, fixture = root / 'profile.json', root / 'fixture.json'
            atomic_json(profile, {'comp_model': 'google/gemini-4-hydrogen'})
            atomic_json(fixture, {'fixture': 'test'})
            calls = []
            def popen(argv, **kwargs):
                child = Mock(pid=400 + len(calls))
                child.poll.return_value = 0
                child.returncode = 0
                calls.append(argv)
                if 'project.tools.run_supervised_experiment' in argv:
                    output = Path(argv[argv.index('--output-dir') + 1])
                    output.mkdir()
                    atomic_json(output / 'config.json', {'strategy': 'hybrid_economics', 'profit_days': 15,
                        'model': 'google/gemini-4-hydrogen', 'provider': 'openrouter', 'show_live_log': True})
                    atomic_json(output / 'llm_profile.json', {'comp_model': 'google/gemini-4-hydrogen'})
                    atomic_json(output / 'live_status.json', {'phase': 'thinking', 'game': {'money': 500}})
                    child.poll.side_effect = [None, 0]
                    completed = output.name == 'attempt002'
                    atomic_json(output / 'summary.json', {'success': completed,
                        'stop_reason': 'success' if completed else 'error', 'evaluation': {'completed': completed}})
                return child
            def checkpoint(output):
                return {'day_path': str(root / '1-spring-02'), 'previous_usage': {'prompt_tokens': 100}}
            ticks = iter(range(0, 100000, 1000))
            def writer(path, value):
                if Path(path).name == 'live_status.json':
                    raise PermissionError('Windows viewer lock')
                return atomic_json(path, value)
            with patch('project.tools.run_unattended_experiment.psutil.process_iter', return_value=[]), \
                    patch('project.tools.run_unattended_experiment.game_processes', return_value=[]), \
                    patch('project.tools.run_unattended_experiment.subprocess.Popen', side_effect=popen), \
                    patch('project.tools.run_unattended_experiment.load_resume', side_effect=checkpoint), \
                    patch('project.tools.run_unattended_experiment.atomic_json', side_effect=writer), \
                    patch('project.tools.run_unattended_experiment.dotenv_values', return_value={'STARDEW_APP_PATH': str(root / 'game.exe')}), \
                    patch('project.tools.run_unattended_experiment.time.monotonic', side_effect=lambda: next(ticks)), \
                    patch('project.tools.run_unattended_experiment.time.sleep'), \
                    patch('project.game.actions.ActionProxy'), patch('sys.stderr'):
                code = main(['--session', str(root / 'session'), '--profile', str(profile),
                             '--fixture', str(fixture), '--max-hours', '1000'])
            self.assertEqual(code, 0)
            self.assertEqual(read_json(root / 'session/status.json')['state'], 'completed')
            self.assertEqual(len(read_json(root / 'session/result.json')['attempts']), 2)
            self.assertIn('--resume-from', calls[-1])
            self.assertEqual(calls[-1][calls[-1].index('--profit-days') + 1], '15')
