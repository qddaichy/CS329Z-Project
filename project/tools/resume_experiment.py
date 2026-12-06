"""Restart an interrupted A/B/C experiment from an immutable morning checkpoint."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

from dotenv import dotenv_values
from project.paths import ENV_FILE
from project.checkpointing import (CheckpointError, atomic_json, ensure_game_restore, load_resume,
                                   read_json, restore_agent)

# Experiment settings are inherited, while each retry gets a new output folder.
VALUES = ('goal', 'task_name', 'task_id', 'cut_grass', 'collect_item', 'reach_location',
          'till_tiles', 'sow_seed', 'water_crops', 'fertilize_with', 'money_balance',
          'money_net_gain', 'profit_days', 'pet_animals', 'defeat_monster', 'quantity',
          'min_days', 'port', 'radius', 'max_steps', 'max_seconds', 'history_turns',
          'observation_format', 'settle_seconds', 'provider', 'model', 'strategy',
          'plan_interval', 'max_primitive_actions', 'temperature', 'max_completion_tokens', 'request_timeout')


def inherited_args(run, config):
    profile = Path(run) / 'llm_profile.json'
    if not profile.is_file():
        raise CheckpointError('Archived model profile is missing; import the legacy run explicitly first.')
    result = ['--llm-config', str(profile.resolve())]
    for key in VALUES:
        value = config.get(key)
        if key == 'goal' and config.get('profit_days'):
            value = config.get('requested_goal', value)
            # Older config files saved the generated objective as "goal".
            # Reusing it as user input repeatedly duplicated the full objective.
            while isinstance(value, str) and value.startswith('Maximize final cash balance and net cash gain over '):
                _, separator, tail = value.partition(' Additional task instructions: ')
                value = tail if separator else None
        if value is not None:
            result += ['--' + key.replace('_', '-'), str(value)]
    for key in ('no_pause', 'disable_skill_synthesis', 'show_live_log'):
        if config.get(key):
            result.append('--' + key.replace('_', '-'))
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run', type=Path)
    parser.add_argument('--day', default='latest', help='latest or e.g. 1-spring-02')
    parser.add_argument('--memory', choices=('latest', 'day-start'), default='latest')
    parser.add_argument('--restore-only', action='store_true', help='Load a cloned save and inspect memory without any model call.')
    parser.add_argument('--import-legacy', action='store_true', help='Import a provable original fixture from an older run.')
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('--max-steps', type=int)
    parser.add_argument('--max-seconds', type=float)
    parser.add_argument('--max-primitive-actions', type=int)
    args = parser.parse_args(argv)
    run = args.run.resolve()
    if args.import_legacy and not (run / 'checkpoints/current_day.json').exists():
        from project.checkpointing_legacy import import_legacy
        import_legacy(run)
    plan = load_resume(run, args.day, args.memory)
    config = read_json(run / 'config.json')
    command = inherited_args(run, config)
    for key in ('max_steps', 'max_seconds', 'max_primitive_actions'):
        value = getattr(args, key)
        if value is not None:
            command += ['--' + key.replace('_', '-'), str(value)]
    command += ['--day-checkpoints', '--resume-from', str(run), '--resume-day', args.day,
                '--resume-memory', args.memory]
    if args.output_dir:
        command += ['--output-dir', str(args.output_dir)]
    from project.experiment_runner import build_agent, main as run_experiment, parse_args
    parsed = parse_args(command)
    # Validate memory and skills before loading/replacing the active game session.
    probe = build_agent(parsed, None, config['model'])
    restore_agent(probe, plan['memory'], plan['day']['game_state'], {'source_run': str(run)})
    if args.restore_only:
        work = run.parent / ('restore_check_' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S_%fZ'))
        work.mkdir()
        app = dotenv_values(ENV_FILE).get('STARDEW_APP_PATH')
        save, state = ensure_game_restore(plan, app, parsed.port, work / 'game.log')
        report = {'source_run': str(run), 'checkpoint': Path(plan['day_path']).name,
                  'memory_policy': args.memory, 'cloned_save': str(save),
                  'game_date': plan['day']['date'], 'cash': state['player']['money'],
                  'skills': list(probe.library), 'economic_reviews': len(getattr(probe, 'reviews', [])),
                  'model_calls': 0}
        atomic_json(work / 'restore_check.json', report)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    return run_experiment(command, default_strategy=config['strategy'])


if __name__ == '__main__':
    raise SystemExit(main())
