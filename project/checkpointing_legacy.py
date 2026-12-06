"""Opt-in conversion of an older run only when its original fixture is provable."""
import copy
import json
from pathlib import Path
import uuid

from project.checkpointing import (CheckpointError, VERSION, PROFILE_FIELDS, agent_state, atomic_json,
    read_json, restore_agent, save_bytes, sha, with_initial_cash, write_day_bundle)
from project.evaluation.profit_horizon import ProfitHorizonEvaluator


def import_legacy(run):
    run = Path(run).resolve()
    if (run / 'checkpoints').exists():
        raise CheckpointError('Refusing to replace existing checkpoint data.')
    config = read_json(run / 'config.json')
    fixture = read_json(run / 'fixture.json')
    native = save_bytes(fixture['test_save'])
    if sha(native[0]) != fixture.get('fixture_sha256_before_load'):
        raise CheckpointError('Legacy original fixture changed; its day start can no longer be proven.')
    events = []
    lines = (run / 'trajectory.jsonl').read_text(encoding='utf-8').splitlines()
    for index, line in enumerate(lines):
        try:
            events.append(json.loads(line))
        except ValueError:
            if index != len(lines) - 1:
                raise CheckpointError('Legacy trajectory contains a damaged interior record.')
    initial = next((e for e in events if e.get('type') == 'initial_observation'), None)
    if not initial or initial['state']['gamestate']['time'] > 610:
        raise CheckpointError('Legacy run has no recorded morning starting state.')
    if not config.get('profit_days'):
        raise CheckpointError('Legacy import requires a fixed profit-days experiment.')
    # The old fixture loader changed cash in memory after loading. Normalize only
    # this documented administrative setting in the COPY, never the original save.
    expected_cash = initial['state']['player']['money']
    if 'set_money%' + str(expected_cash) not in fixture.get('setup_commands', []):
        raise CheckpointError('Legacy initial cash setting is not documented by the fixture.')
    normalized = with_initial_cash(native, expected_cash)
    from project.experiment_runner import build_agent, parse_args
    args = parse_args(['--strategy', config['strategy'], '--profit-days', str(config['profit_days'])])
    args.disable_skill_synthesis = config.get('disable_skill_synthesis', False)
    agent = build_agent(args, None, config['model'])
    agent.record_event(copy.deepcopy(initial))
    evaluator = ProfitHorizonEvaluator(config['profit_days'])
    evaluator.update(initial['state'])
    zero = dict(prompt_tokens=0, completion_tokens=0, responses=0, requests_started=0)
    agent.library = read_json(run / 'tools.json')
    learning = read_json(run / 'learning.json')
    for key in ('reviews', 'general_reflections', 'review_rejections'):
        if hasattr(agent, key):
            setattr(agent, key, copy.deepcopy(learning.get(key, [])))
    agent.daily_plans = [copy.deepcopy(e['result']['plan']) for e in events
                        if e.get('type') == 'step' and e.get('action') == 'set_daily_plan'
                        and e.get('result', {}).get('ok')]
    agent.experience.days = read_json(run / 'daily_evidence.json')
    agent.experience.evidence_ids = {e['id'] for day in agent.experience.days for e in day['events']}
    checkpoint = read_json(run / 'checkpoint.json')
    reported = checkpoint.get('usage', {})
    usage = {'prompt_tokens': reported.get('prompt_tokens', 0),
             'completion_tokens': reported.get('completion_tokens', 0),
             'responses': reported.get('recorded_decisions', 0),
             'requests_started': reported.get('recorded_decisions', 0)}
    latest_agent = agent_state(agent)
    probe = build_agent(args, None, config['model'])
    restore_agent(probe, latest_agent, initial['state'], {'legacy_validation': True})
    profile = Path(config['llm_config'])
    # Prefer the experiment's frozen source profile over today's edited preset.
    frozen = run / 'source_snapshot/config' / profile.name
    if frozen.is_file():
        profile = frozen
    elif not profile.is_absolute():
        from project.paths import REPO_ROOT
        profile = REPO_ROOT / profile
    profile_data = {k: v for k, v in read_json(profile).items() if k in PROFILE_FIELDS}
    # Validate all inputs before publishing any checkpoint. An interrupted import
    # leaves only an unpublished temporary directory and can safely be retried.
    temporary = run / ('.import-' + uuid.uuid4().hex[:12])
    temporary.mkdir()
    morning_agent = build_agent(args, None, config['model'])
    morning_agent.record_event(copy.deepcopy(initial))
    target = write_day_bundle(temporary, initial['state'], morning_agent, evaluator, zero, normalized,
                              fixture['test_save'], legacy=True)
    atomic_json(temporary / 'checkpoints/latest.json', {'version': VERSION, 'day': target.name,
        'agent_state': latest_agent, 'game_state': checkpoint['state'],
        'usage': usage, 'cumulative_usage': usage, 'legacy_import': True,
        'notice': 'Original fixture hash verified. Only the documented starting-cash initialization was normalized in the backup copy.'})
    if not (run / 'llm_profile.json').exists():
        atomic_json(run / 'llm_profile.json', profile_data)
    atomic_json(temporary / 'checkpoints/legacy_import.json', {'original_fixture_sha256': fixture['fixture_sha256_before_load'],
        'checkpoint': target.name, 'cash_initialization': expected_cash, 'latest_memory_retained': True})
    (temporary / 'checkpoints').rename(run / 'checkpoints')
    temporary.rmdir()
    return run / 'checkpoints/days' / target.name
