"""Recovery fault injection: no game, network, credentials or paid model calls."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from project.agents.hybrid import HybridAgent
from project.agents.hybrid_reflection import ReflectionHybridAgent
from project.agents.hybrid_economics import EconomicsHybridAgent
from project.agents.react import GameTools, run_episode
from project.checks.check_hybrid import definition
from project.checks.check_skill_code import definition as code_definition
from project.checks.check_hybrid_variations import observed, plan, economic_review
from project.checks.check_react_baseline import response
from project.checkpointing import (CheckpointError, DayCheckpoints, agent_state, atomic_json,
    evaluator_state, load_resume, open_day, read_json, restore_agent, restore_evaluator,
    restore_game, save_details, sha, with_initial_cash, write_day_bundle, prepare_continuation)
from project.checkpointing_legacy import import_legacy
from project.evaluation.profit_horizon import ProfitHorizonEvaluator
from project.experiment_runner import parse_args
from project.tools.resume_experiment import inherited_args


def native(day=1, cash=500):
    return (f'<SaveGame xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
            f'xmlns:xsd="http://www.w3.org/2001/XMLSchema"><year>1</year><currentSeason>spring</currentSeason>'
            f'<dayOfMonth>{day}</dayOfMonth><player><money>{cash}</money></player>'
            '<uniqueIDForThisGame>12345</uniqueIDForThisGame><typed xsi:type="xsd:int">1</typed></SaveGame>'.encode(),
            f'<Farmer><money>{cash}</money></Farmer>'.encode())


class DayRecoveryChecks(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.agent = HybridAgent(Mock(), 'offline')
        self.evaluator = ProfitHorizonEvaluator(3)
        self.initial = observed()
        self.evaluator.update(self.initial)
        self.agent.record_event({'type': 'initial_observation', 'state': self.initial})

    def bundle(self, run=None):
        return write_day_bundle(run or self.root, self.initial, self.agent, self.evaluator,
                                {}, native(), 'untouched-original')

    def latest(self, run=None, **extra):
        atomic_json((run or self.root) / 'checkpoints/latest.json', {
            'version': 1, 'agent_state': agent_state(self.agent), 'usage': {},
            'cumulative_usage': {'prompt_tokens': 70, 'completion_tokens': 9, 'responses': 2}, **extra})

    def proxy(self):
        directory = self.root / 'native_slot'
        directory.mkdir()
        (directory / directory.name).write_bytes(native()[0])
        (directory / 'SaveGameInfo').write_bytes(native()[1])
        proxy = Mock()
        proxy._post_message.return_value = json.dumps({'version': 1, 'available': True,
            'save_path': str(directory), 'saving': False})
        proxy.observe_state.return_value = json.dumps(self.initial)
        return proxy

    def test_all_variants_preserve_skills_reviews_and_require_fresh_plan(self):
        for kind in (HybridAgent, ReflectionHybridAgent, EconomicsHybridAgent):
            with self.subTest(kind=kind.__name__):
                agent = kind(Mock(), 'offline')
                if kind is EconomicsHybridAgent:
                    agent.set_daily_plan(plan(economics_json=json.dumps(economic_review())), self.initial)
                elif kind is ReflectionHybridAgent:
                    agent.set_daily_plan(plan(daily_reflection='Results: none. Next: inspect prices.'), self.initial)
                agent.define_tool(definition())
                agent.define_code_tool(code_definition('api("turn", {"direction": 1})'))
                agent.library['step_east'].update(verified=True, revision=4, uses=7, trials=3, passes=3)
                agent.record_event({'type': 'initial_observation', 'state': self.initial})
                agent.record_event({'type': 'step', 'action': 'wait', 'result': {'ok': True},
                                    'state': observed(money=900)})
                packet = json.loads(json.dumps(agent_state(agent)))
                restored = kind(Mock(), 'offline')
                restore_agent(restored, packet, self.initial, {'memory_policy': 'latest'})
                self.assertEqual(restored.library, agent.library)
                self.assertEqual(restored.learning_snapshot(), agent.learning_snapshot())
                self.assertEqual(restored.experience.evidence_ids, {'e1'})
                self.assertEqual(restored.requires_daily_plan(self.initial), kind is not HybridAgent)
                restored.record_event({'type': 'initial_observation', 'state': self.initial})
                restored.record_event({'type': 'step', 'action': 'wait', 'result': {'ok': True},
                                       'state': observed(money=510)})
                self.assertEqual(restored.experience.days[-1]['events'][0]['id'], 'e2')
                self.assertEqual(restored.experience.days[-1]['events'][0]['observed_cash_delta'], 10)
                self.assertTrue(restored.experience.days[0]['rolled_back'])
                self.assertEqual(restored.experience.context()['days'][-1]['facts']['net_observed_cash_change'], 10)
                if kind is EconomicsHybridAgent:
                    restored.set_daily_plan(plan(economics_json=json.dumps(economic_review())), self.initial)
                    self.assertFalse(restored.requires_daily_plan(self.initial))

    def test_corrupt_or_incompatible_skill_fails_before_game_load(self):
        self.agent.define_code_tool(code_definition('api("turn", {"direction": 1})'))
        data = agent_state(self.agent)
        data['attributes']['library']['my_skill']['code'] = 'import os'
        with self.assertRaises(ValueError):
            restore_agent(HybridAgent(Mock(), 'offline'), data, self.initial, {})
        with self.assertRaises(CheckpointError):
            restore_agent(EconomicsHybridAgent(Mock(), 'offline'), agent_state(self.agent), self.initial, {})

    def test_resume_unblocks_rejected_economic_review_but_keeps_rejection_history(self):
        agent = EconomicsHybridAgent(Mock(), 'offline')
        for _ in range(agent.review_failure_limit):
            agent.note_rejected_review(self.initial, ValueError('bad review'))
        self.assertTrue(agent.daily_review_blocked)
        restored = EconomicsHybridAgent(Mock(), 'offline')
        restore_agent(restored, agent_state(agent), self.initial, {})
        self.assertFalse(restored.daily_review_blocked)
        self.assertEqual(restored.review_rejections, agent.review_rejections)
        self.assertTrue(restored.requires_daily_plan(self.initial))

    def test_original_horizon_and_settlement_do_not_restart(self):
        self.evaluator.update(observed(2, 650))
        morning = evaluator_state(self.evaluator)
        self.evaluator.update(observed(2, 900))
        restored = ProfitHorizonEvaluator(3)
        restore_evaluator(restored, morning)
        self.assertEqual(restored.update(observed(2, 650))['remaining_game_days'], 2)
        self.assertEqual(len(restored.daily_balances), 2)
        restored.update(observed(3, 800))
        result = restored.update(observed(4, 1000))
        self.assertTrue(result['completed'])
        self.assertEqual(result['net_gain'], 500)
        self.assertEqual(restored.update(observed(4, 1000)), result)
        with self.assertRaises(CheckpointError):
            restore_evaluator(ProfitHorizonEvaluator(4), morning)

    def test_day_bundle_is_immutable_and_ignores_partial_publication(self):
        target = self.bundle()
        (target.parent / '.partial.tmp').mkdir()
        self.assertEqual(open_day(self.root)[0], target)
        with self.assertRaises(CheckpointError):
            self.bundle()
        with self.assertRaises(CheckpointError):
            open_day(self.root, '../../outside')
        (target / 'save.xml').write_bytes(b'truncated')
        with self.assertRaisesRegex(CheckpointError, 'integrity'):
            open_day(self.root)

    def test_wrong_cash_or_date_is_never_published(self):
        for raw in (native(cash=50000), native(day=2)):
            with self.assertRaises(CheckpointError):
                write_day_bundle(self.root, self.initial, self.agent, self.evaluator, {}, raw, 'original')
        self.assertFalse((self.root / 'checkpoints/current_day.json').exists())

    def test_strict_memory_still_counts_failed_attempt_usage(self):
        self.bundle()
        self.agent.define_tool(definition())
        self.latest(inflight={'kind': 'model_request', 'step': 3})
        latest, strict = load_resume(self.root), load_resume(self.root, memory='day-start')
        self.assertIn('step_east', latest['memory']['attributes']['library'])
        self.assertEqual(strict['memory']['attributes']['library'], {})
        self.assertEqual(strict['previous_usage'], latest['previous_usage'])
        self.assertEqual(strict['previous_inflight']['step'], 3)

    def test_atomic_latest_write_survives_interruption(self):
        destination = self.root / 'latest.json'
        atomic_json(destination, {'version': 1, 'value': 'good'})
        with patch.object(Path, 'replace', side_effect=OSError('power loss')):
            with self.assertRaises(OSError):
                atomic_json(destination, {'value': 'partial'})
        self.assertEqual(read_json(destination)['value'], 'good')

    def test_model_outage_leaves_morning_and_inflight_memory(self):
        proxy = self.proxy()
        client = Mock()
        client.chat.completions.create.side_effect = RuntimeError('model unavailable')
        self.agent.client = client
        self.agent.define_tool(definition())
        manager = DayCheckpoints(self.root, self.agent, self.evaluator, proxy)
        result = run_episode(self.agent, GameTools(proxy), 'profit', self.evaluator,
                             max_steps=2, settle_seconds=0, emit=manager.record)
        self.assertEqual(result['stop_reason'], 'error')
        restored = load_resume(self.root)
        self.assertEqual(restored['previous_inflight']['kind'], 'model_request')
        self.assertIn('step_east', restored['memory']['attributes']['library'])
        self.assertEqual(restored['previous_usage']['requests_started'], 1)

    def test_game_dies_after_decision_and_usage_is_not_lost_or_double_counted(self):
        proxy = self.proxy()
        self.agent.client.chat.completions.create.return_value = response(('turn', {'reason': 'inspect', 'direction': 1}))
        proxy.observe_state.side_effect = [json.dumps(self.initial), ConnectionError('game closed')]
        manager = DayCheckpoints(self.root, self.agent, self.evaluator, proxy)
        result = run_episode(self.agent, GameTools(proxy), 'profit', self.evaluator,
                             max_steps=1, settle_seconds=0, emit=manager.record)
        self.assertEqual(result['stop_reason'], 'error')
        restored = load_resume(self.root)
        self.assertEqual(restored['previous_inflight']['kind'], 'action')
        self.assertEqual(restored['previous_usage']['prompt_tokens'], 10)
        manager.record({'type': 'step', 'step': 1, 'usage': {'prompt_tokens': 10, 'completion_tokens': 5}})
        self.assertEqual(manager.usage['responses'], 1)

    def test_restore_loads_a_clone_without_overwriting_original(self):
        target = self.bundle()
        self.latest()
        original = (target / 'save.xml').read_bytes()
        plan_data = load_resume(self.root)
        proxy = Mock()
        def command(message):
            if message.startswith('load_game_record%'):
                return 'true'
            folders = list((self.root / 'saves').iterdir())
            return json.dumps({'available': True, 'save_path': str(folders[0])})
        proxy._post_message.side_effect = command
        proxy.observe_state.return_value = json.dumps(self.initial)
        destination, _ = restore_game(plan_data, proxy, self.root / 'saves', timeout=1)
        self.assertEqual((destination / destination.name).read_bytes(), original)
        self.assertEqual((target / 'save.xml').read_bytes(), original)
        proxy.pause_game.assert_called()
        proxy.exit_menu.assert_not_called()

    def test_direct_api_day_transition_requests_native_morning_persistence_once(self):
        proxy = self.proxy()
        info = json.loads(proxy._post_message.return_value)
        directory = Path(info['save_path'])
        commands = []
        def command(message):
            commands.append(message)
            if message == 'observe_v2%checkpoint_save':
                (directory / directory.name).write_bytes(native(day=2, cash=535)[0])
                return '{"ok": true}'
            return json.dumps(info)
        proxy._post_message.side_effect = command
        self.evaluator.update(observed(2, 535))
        manager = DayCheckpoints(self.root, self.agent, self.evaluator, proxy)
        manager.record({'type': 'initial_observation', 'state': observed(2, 535)})
        self.assertEqual(open_day(self.root)[1]['date'], [1, 'spring', 2])
        self.assertEqual(commands.count('observe_v2%checkpoint_save'), 1)

    def test_second_attempt_carries_original_horizon_and_all_prior_costs(self):
        self.bundle()
        self.latest()
        resume = load_resume(self.root)
        new_agent = HybridAgent(Mock(), 'offline')
        new_evaluator = ProfitHorizonEvaluator(3)
        manager = DayCheckpoints(self.root / 'attempt2', new_agent, new_evaluator, self.proxy(), resume)
        manager.restore_memory(self.initial)
        manager.record({'type': 'initial_observation', 'state': self.initial})
        manager.record({'type': 'thinking', 'step': 1})
        manager.record({'type': 'decision', 'step': 1, 'response_usage': {'prompt_tokens': 10, 'completion_tokens': 5}})
        second = load_resume(self.root / 'attempt2')
        self.assertEqual(second['previous_usage']['prompt_tokens'], 80)
        self.assertEqual(second['day']['evaluator']['initial_balance'], 500)
        self.assertEqual(second['day']['evaluator']['days'], 3)

    def test_upgrade_menu_does_not_block_day_bundle_or_erase_native_pending_levels(self):
        proxy = self.proxy()
        info = json.loads(proxy._post_message.return_value)
        info.update(menu_type='LevelUpMenu', pending_levels=[[0, 1]])
        directory = Path(info['save_path'])
        pending = native(day=2, cash=535)[0].replace(b'</player>',
            b'<newLevels><Point><X>0</X><Y>1</Y></Point></newLevels></player>')
        def command(message):
            if message == 'observe_v2%checkpoint_save':
                (directory / directory.name).write_bytes(pending)
                return '{"ok": true}'
            return json.dumps(info)
        proxy._post_message.side_effect = command
        state = observed(2, 535)
        state['menu'] = {'is_open': True, 'menu_type': 'LevelUpMenu'}
        self.evaluator.update(state)
        manager = DayCheckpoints(self.root, self.agent, self.evaluator, proxy)
        manager.record({'type': 'initial_observation', 'state': state})
        loaded = load_resume(self.root)
        self.assertEqual(loaded['day']['game_state']['menu'], state['menu'])
        self.assertEqual((Path(loaded['day_path']) / 'save.xml').read_bytes(), pending)
        proxy.exit_menu.assert_not_called()
        proxy.choose_option.assert_not_called()

    def test_failed_snapshot_retains_last_response_and_knowledge_without_publishing_bad_day(self):
        proxy = self.proxy()
        manager = DayCheckpoints(self.root, self.agent, self.evaluator, proxy)
        manager.record({'type': 'initial_observation', 'state': self.initial})
        self.agent.define_tool(definition())
        manager.record({'type': 'thinking', 'step': 1})
        with patch.object(manager, 'capture_day', side_effect=CheckpointError('Native morning persistence failed')):
            with self.assertRaises(CheckpointError):
                manager.record({'type': 'step', 'step': 1, 'state': observed(2, 535),
                    'usage': {'prompt_tokens': 90, 'completion_tokens': 5}})
        restored = load_resume(self.root)
        self.assertEqual(restored['day']['date'], [1, 'spring', 1])
        self.assertEqual(restored['previous_usage']['prompt_tokens'], 90)
        self.assertIn('step_east', restored['memory']['attributes']['library'])
        self.assertEqual(read_json(self.root / 'checkpoints/latest.json')['unpublished_day'], '1-spring-02')

    def test_horizon_change_continues_same_evening_without_rolling_back_learning(self):
        proxy = self.proxy()
        manager = DayCheckpoints(self.root, self.agent, self.evaluator, proxy)
        manager.record({'type': 'initial_observation', 'state': self.initial})
        self.agent.define_tool(definition())
        evening = observed(money=750)
        evening['gamestate']['time'] = 2210
        self.agent.record_event({'type': 'step', 'action': 'wait', 'result': {'ok': True}, 'state': evening})
        self.evaluator.update(evening)
        manager.record({'type': 'step', 'step': 1, 'state': evening,
                        'usage': {'prompt_tokens': 100, 'completion_tokens': 5}})
        plan_data = prepare_continuation(load_resume(self.root), horizon=2, current=True)
        resumed = HybridAgent(Mock(), 'offline')
        evaluator = ProfitHorizonEvaluator(2)
        next_manager = DayCheckpoints(self.root / 'retarget', resumed, evaluator, proxy, plan_data)
        next_manager.continue_current(evening)
        self.assertEqual(resumed.library, self.agent.library)
        self.assertFalse(resumed.experience.days[-1].get('rolled_back', False))
        self.assertEqual(evaluator.initial_balance, 500)
        self.assertEqual(evaluator.update(evening)['remaining_game_days'], 2)
        self.assertTrue(evaluator.update(observed(3, 900))['completed'])
        new = load_resume(self.root / 'retarget')
        self.assertEqual(new['day']['evaluator']['days'], 2)
        self.assertEqual(new['day']['game_state']['player']['money'], 500)
        self.assertEqual(read_json(self.root / 'retarget/checkpoints/latest.json')['game_state']['player']['money'], 750)
        self.assertEqual(new['previous_usage']['prompt_tokens'], 100)
        self.assertEqual(load_resume(self.root)['day']['evaluator']['days'], 3)
        proxy._post_message.assert_called_with('observe_v2%save_info')
        self.assertFalse(any(c.args[0].startswith('load_game_record') for c in proxy._post_message.call_args_list))

    def test_same_world_continuation_rejects_a_different_loaded_world(self):
        manager = DayCheckpoints(self.root, self.agent, self.evaluator, self.proxy())
        manager.record({'type': 'initial_observation', 'state': self.initial})
        plan_data = prepare_continuation(load_resume(self.root), 2, current=True)
        continued = DayCheckpoints(self.root / 'reject', HybridAgent(Mock(), 'offline'), ProfitHorizonEvaluator(2), Mock(), plan_data)
        with self.assertRaisesRegex(CheckpointError, 'player state'):
            continued.continue_current(observed(money=900))
        self.assertFalse((self.root / 'reject/checkpoints/current_day.json').exists())

    def test_fourteen_day_deadline_stops_after_spring16_settlement_without_more_actions(self):
        evaluator = ProfitHorizonEvaluator(14)
        evaluator.update(observed(2, 500))
        before, after = observed(15, 8000), observed(16, 10000)
        evaluator.update(before)
        proxy, client = Mock(), Mock()
        proxy.observe_state.side_effect = [json.dumps(before), json.dumps(after)]
        client.chat.completions.create.side_effect = [response(('wait', {'reason': 'Await final settlement', 'duration_ms': 1})),
                                                       AssertionError('No model call allowed on terminal morning')]
        summary = run_episode(HybridAgent(client, 'offline'), GameTools(proxy), '14-day horizon', evaluator,
                              max_steps=5, settle_seconds=0)
        self.assertTrue(summary['success'])
        self.assertEqual(summary['evaluation']['elapsed_game_days'], 14)
        self.assertEqual(summary['evaluation']['current_balance'], 10000)
        self.assertEqual(summary['evaluation']['net_gain'], 9500)
        self.assertEqual(client.chat.completions.create.call_count, 1)

    def test_retry_preserves_profile_model_and_original_days(self):
        atomic_json(self.root / 'llm_profile.json', {'provider': 'openrouter', 'comp_model': 'google/gemini-4-hydrogen'})
        config = {'strategy': 'hybrid_economics', 'profit_days': 3, 'provider': 'openrouter',
                  'model': 'google/gemini-4-hydrogen', 'max_steps': 120}
        args = parse_args(inherited_args(self.root, config) + ['--day-checkpoints'])
        self.assertEqual(args.profit_days, 3)
        self.assertEqual(args.model, config['model'])
        self.assertEqual(args.provider, 'openrouter')
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parse_args(['--strategy', 'hybrid', '--profit-days', '3', '--day-checkpoints', '--no-pause'])

    def test_cash_initialization_preserves_xml_type_namespace(self):
        updated = with_initial_cash(native(cash=50000), 500)
        self.assertEqual(save_details(updated[0])['cash'], 500)
        self.assertIn(b'xmlns:xsd="http://www.w3.org/2001/XMLSchema"', updated[0])
        self.assertIn(b'<money>500</money>', updated[1])

    def legacy(self):
        proxy = self.proxy()
        directory = Path(json.loads(proxy._post_message.return_value)['save_path'])
        (directory / directory.name).write_bytes(native(cash=50000)[0])
        (directory / 'SaveGameInfo').write_bytes(native(cash=50000)[1])
        profile = self.root / 'profile.json'
        atomic_json(profile, {'provider': 'openai', 'comp_model': 'offline', 'api_key': 'MUST-NOT-ARCHIVE'})
        atomic_json(self.root / 'config.json', {'strategy': 'hybrid', 'profit_days': 3,
                    'model': 'offline', 'llm_config': str(profile)})
        atomic_json(self.root / 'fixture.json', {'test_save': str(directory),
            'fixture_sha256_before_load': sha(native(cash=50000)[0]), 'setup_commands': ['set_money%500']})
        initial = {'type': 'initial_observation', 'state': self.initial}
        (self.root / 'trajectory.jsonl').write_text(json.dumps(initial) + '\n', encoding='utf-8')
        self.agent.define_tool(definition())
        atomic_json(self.root / 'tools.json', self.agent.library)
        atomic_json(self.root / 'learning.json', {})
        atomic_json(self.root / 'daily_evidence.json', self.agent.experience.export())
        atomic_json(self.root / 'checkpoint.json', {'state': observed(money=900),
                    'usage': {'prompt_tokens': 100, 'recorded_decisions': 4}})
        return directory

    def test_legacy_import_verifies_original_and_changes_only_backup_cash(self):
        directory = self.legacy()
        original = (directory / directory.name).read_bytes()
        import_legacy(self.root)
        recovered = load_resume(self.root)
        self.assertEqual(recovered['day']['game_state']['player']['money'], 500)
        self.assertIn('step_east', recovered['memory']['attributes']['library'])
        self.assertEqual((directory / directory.name).read_bytes(), original)
        self.assertNotIn('api_key', read_json(self.root / 'llm_profile.json'))
        self.assertEqual(recovered['previous_usage']['prompt_tokens'], 100)

    def test_unprovable_legacy_does_not_publish_partial_checkpoint(self):
        directory = self.legacy()
        (directory / directory.name).write_bytes(native(day=2)[0])
        with self.assertRaises(CheckpointError):
            import_legacy(self.root)
        self.assertFalse((self.root / 'checkpoints').exists())
