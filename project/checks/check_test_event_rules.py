"""Event policy reporting and bounded wait-loop recovery, with no game or HTTP."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock
from project.agents.react import GameTools, ReActAgent, compact_observation, run_episode
from project.checks.check_react_baseline import response, state
from project.checkpointing import atomic_json
from project.experiment_runner import parse_args, task_settings
from project.tools.resume_experiment import inherited_args
from project.tools.run_unattended_experiment import WaitProgressGuard
import json


def live(step, clock=940, action='wait', phase='step'):
    return {'step': step, 'phase': phase,
        'decision': {'step': step, 'action': action},
        'game': {'location': 'Temp', 'money': 5585,
            'time': {'year': 1, 'season': 'spring', 'dayofmonth': 13, 'time': clock}}}


class TestEventRulesChecks(unittest.TestCase):
    def test_completed_frozen_waits_trigger_bounded_recovery(self):
        guard = WaitProgressGuard()
        for step in range(1, 12):
            self.assertFalse(guard.update(live(step)))
            self.assertFalse(guard.update(live(step)))
        self.assertTrue(guard.update(live(12)))
        self.assertEqual(guard.count, 12)

    def test_inflight_waits_and_normal_clock_progress_do_not_trigger(self):
        guard = WaitProgressGuard(limit=3)
        for step in range(1, 20):
            self.assertFalse(guard.update(live(step, phase='decision')))
            self.assertFalse(guard.update(live(step, clock=600+step*10)))
        self.assertEqual(guard.count, 1)
        guard.update(live(21, action='observe_menu'))
        self.assertEqual(guard.count, 0)

    def test_polling_next_thinking_phase_counts_prior_wait_only_once(self):
        guard = WaitProgressGuard(limit=2)
        row = live(1)
        row.update(step=2, phase='thinking')
        self.assertFalse(guard.update(row))
        self.assertFalse(guard.update(row))
        row = live(2)
        row.update(step=3, phase='thinking')
        self.assertTrue(guard.update(row))

    def test_test_rules_are_visible_to_model_and_archived_in_summary(self):
        rules = {'active': True, 'festivals': 'disabled_before_entry', 'dates_and_clock': 'unchanged'}
        observation = {**state(), 'test_event_rules': rules}
        self.assertEqual(compact_observation(observation)['test_event_rules'], rules)
        proxy, client = Mock(), Mock()
        proxy.observe_state.return_value = json.dumps(observation)
        client.chat.completions.create.return_value = response(('turn', {'reason': 'Offline policy test', 'direction': 1}))
        result = run_episode(ReActAgent(client, 'offline'), GameTools(proxy), 'test', max_steps=1, settle_seconds=0)
        self.assertEqual(result['test_event_rules'], rules)

    def test_generated_horizon_goal_is_not_repeated_when_resuming(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            atomic_json(root / 'llm_profile.json', {'comp_model': 'offline'})
            objective = task_settings(parse_args(['--profit-days', '15']))[0]
            base = {'strategy': 'hybrid_economics', 'profit_days': 15, 'model': 'offline'}
            for saved_goal in (objective, objective + ' Additional task instructions: ' + objective):
                command = inherited_args(root, {**base, 'goal': saved_goal})
                self.assertNotIn('--goal', command)
                self.assertEqual(task_settings(parse_args(command))[0], objective)
            command = inherited_args(root, {**base, 'goal': objective, 'requested_goal': None})
            self.assertNotIn('--goal', command)
            command = inherited_args(root, {**base, 'goal': objective, 'requested_goal': 'Keep an explicit investment log.'})
            self.assertEqual(command[command.index('--goal')+1], 'Keep an explicit investment log.')
