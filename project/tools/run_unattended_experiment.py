"""Durable unattended experiment supervisor; retries restart the saved morning.

Every attempt retains raw model I/O, observations and its original logs. Recovery
uses the latest validated checkpoint with all learned memory; no game assistance
or economic decisions are injected. A session-level control.json stops retries.
"""
import argparse
import ctypes
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import psutil
from dotenv import dotenv_values

from project.checkpointing import atomic_json, load_resume, read_json
from project.paths import ENV_FILE, REPO_ROOT
from project.tools.resume_experiment import inherited_args


def now():
    return datetime.now(timezone.utc).isoformat()


def optional_json(path):
    try:
        return read_json(path)
    except (OSError, ValueError, RuntimeError):
        return {}


def retry_policy(summary, returncode, control, recoverable):
    if control.get('stop') or summary.get('stop_reason') == 'interrupted':
        return 'stopped'
    if summary.get('success') is True and summary.get('evaluation', {}).get('completed'):
        return 'completed'
    if not recoverable:
        return 'no_checkpoint'
    checkpoint_error = str((summary.get('day_checkpoints') or {}).get('checkpoint_error') or '').lower()
    if any(item in checkpoint_error for item in ('morning persistence requires', 'checkpoint integrity',
            'disk save does not match', 'update/reinstall stateonlymod', 'requires the first morning')):
        return 'checkpoint_repair_required'
    error = str(summary.get('error', '')).lower()
    if any(item in error for item in ('401 unauthorized', '402 payment', '403 forbidden',
                                      'insufficient credits', 'invalid api key')):
        return 'credentials_or_credit_error'
    return 'retry'


def clean_control(path):
    """Unreadable control data never silently becomes permission to keep spending."""
    return read_json(path) if Path(path).exists() else {}


def display_json(path, value):
    """A dashboard read/write lock must never abort gameplay or recovery."""
    try:
        atomic_json(path, value)
        return True
    except OSError as error:
        print(f'Dashboard update deferred ({Path(path).name}): {error}', file=sys.stderr, flush=True)
        return False


class WaitProgressGuard:
    """Detect completed wait calls that never advance the observed game world."""
    def __init__(self, limit=12):
        self.limit, self.last_step, self.signature, self.count = limit, None, None, 0

    def update(self, live):
        decision = live.get('decision') or {}
        step = decision.get('step')
        if step is None or step == self.last_step:
            return False
        # Only count a completed wait: before its result arrives, the last world
        # observation is still from before execution.
        if live.get('phase') != 'step' and live.get('step', 0) <= step:
            return False
        self.last_step = step
        if decision.get('action') != 'wait':
            self.signature, self.count = None, 0
            return False
        game = live.get('game') or {}
        clock = game.get('time') or {}
        signature = (game.get('location'), game.get('money'),
                     *(clock.get(k) for k in ('year', 'season', 'dayofmonth', 'time')))
        if None in signature:
            return False
        self.count = self.count + 1 if signature == self.signature else 1
        self.signature = signature
        return self.count >= self.limit


def continuation(source, output, remaining, horizon=None, current=False, profile=None):
    config = read_json(Path(source) / 'config.json')
    args = inherited_args(source, config)
    if profile is not None:
        selected = read_json(profile)
        for flag, value in [('--llm-config', str(Path(profile).resolve())),
                            ('--provider', selected['provider']), ('--model', selected['comp_model'])]:
            if flag in args:
                args[args.index(flag) + 1] = value
            else:
                args += [flag, value]
    # The horizon and all settings come from the original run. Wall time is a
    # session-wide ceiling, even though per-attempt action budgets restart.
    command = args + ['--day-checkpoints', '--resume-from', str(source),
                   '--resume-memory', 'latest', '--output-dir', str(output),
                   '--max-seconds', str(max(1, remaining))]
    if horizon is not None and horizon != config['profit_days']:
        command += ['--profit-days', str(horizon), '--resume-horizon', str(horizon)]
    if current:
        command += ['--continue-current']
    return command


def game_processes(app):
    result = []
    for process in psutil.process_iter(['exe', 'create_time']):
        try:
            if process.info['exe'] and Path(process.info['exe']).resolve() == app:
                result.append(process)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    return result


def terminate_child(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--strategy', choices=('hybrid', 'hybrid_reflection', 'hybrid_economics'),
                        default='hybrid_economics', help='Agent A, B, or C respectively.')
    parser.add_argument('--session', type=Path, required=True)
    parser.add_argument('--profile', type=Path, required=True)
    parser.add_argument('--fixture', type=Path, required=True)
    parser.add_argument('--profit-days', type=int, default=15)
    parser.add_argument('--max-hours', type=float, default=24)
    parser.add_argument('--max-restarts', type=int, default=30)
    parser.add_argument('--same-day-restarts', type=int, default=6)
    parser.add_argument('--stall-seconds', type=float, default=600)
    parser.add_argument('--continue-session', action='store_true', help='Continue the existing session without resetting its horizon, history or limits.')
    args = parser.parse_args(argv)
    if min(args.profit_days, args.max_hours, args.same_day_restarts, args.stall_seconds) <= 0 or args.max_restarts < 0:
        parser.error('Limits must be positive; max-restarts may be zero.')
    session = args.session.resolve()
    session.mkdir(parents=True, exist_ok=True)
    if (session / 'session.json').exists() and not args.continue_session:
        raise RuntimeError('Refusing to overwrite an existing unattended session.')
    previous = optional_json(session / 'status.json') if args.continue_session else {}
    if args.continue_session and previous.get('state') == 'completed':
        raise RuntimeError('This experiment has already completed its horizon.')
    prior_elapsed = 0
    horizon_change = optional_json(session / 'horizon_change.json')
    provider_change_path = session / 'provider_change.json'
    provider_change = read_json(provider_change_path) if provider_change_path.exists() else {}
    if args.continue_session:
        manifest = read_json(session / 'session.json')
        for name, key in [('profit_days', 'profit_days'), ('max_hours', 'max_hours'),
                          ('max_restarts', 'max_restarts'), ('same_day_restarts', 'same_day_restart_limit'),
                          ('stall_seconds', 'stall_seconds')]:
            setattr(args, name, manifest[key])
        args.profile, args.fixture = Path(manifest['profile']), Path(manifest['fixture'])
        args.strategy = manifest.get('strategy', 'hybrid_economics')
        if provider_change:
            if provider_change.get('user_authorized') is not True:
                raise RuntimeError('Provider change requires an explicit audited user request.')
            args.profile = Path(provider_change['profile'])
            if read_json(args.profile) != provider_change['target_profile']:
                raise RuntimeError('Audited provider profile changed; refusing to spend.')
        if horizon_change:
            if horizon_change.get('user_authorized') is not True or type(horizon_change.get('required_days')) is not int:
                raise RuntimeError('Invalid audited horizon change.')
            args.profit_days = horizon_change['required_days']
        prior_elapsed = max(0, (datetime.now(timezone.utc) - datetime.fromisoformat(manifest['created_at'])).total_seconds())
        if prior_elapsed >= args.max_hours * 3600:
            raise RuntimeError('The original session wall-time limit has elapsed.')
        atomic_json(session / ('controller_restart_' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') + '.json'),
                    {'previous_status': previous, 'restarted_at': now(), 'new_controller_pid': os.getpid()})
    labels = {'hybrid': 'Agent A', 'hybrid_reflection': 'Agent B', 'hybrid_economics': 'Agent C'}
    if args.strategy not in labels:
        raise ValueError('Unsupported unattended strategy.')
    agent_label = labels[args.strategy]
    profile = read_json(args.profile)
    provider = profile.get('provider', 'openrouter')
    if provider not in {'openai', 'openrouter', 'gemini', 'tinker'}:
        raise ValueError('Unsupported provider in experiment profile.')
    app = Path(dotenv_values(ENV_FILE)['STARDEW_APP_PATH']).resolve()
    # Refuse concurrent paid experiments. Track the exact processes owned by this
    # session; never close an unrelated game that appears later.
    for process in psutil.process_iter(['cmdline']):
        if process.pid == os.getpid():
            continue
        argv_other = process.info['cmdline'] or []
        module = next((argv_other[i+1] for i, a in enumerate(argv_other[:-1]) if a == '-m'), '')
        if module.startswith('project.run_') or module in {
                'project.tools.run_supervised_experiment', 'project.tools.run_unattended_experiment',
                'project.tools.resume_experiment'}:
            raise RuntimeError('Another experiment controller is already running.')
    owned_games = {(p.pid, p.create_time()) for p in game_processes(app)}
    if not args.continue_session:
        manifest = {'version': 1, 'created_at': now(), 'controller_pid': os.getpid(),
        'strategy': args.strategy, 'provider': provider, 'profit_days': args.profit_days,
        'profile': str(args.profile.resolve()), 'fixture': str(args.fixture.resolve()),
        'memory_policy': 'latest', 'max_hours': args.max_hours, 'max_restarts': args.max_restarts,
        'same_day_restart_limit': args.same_day_restarts, 'stall_seconds': args.stall_seconds,
        'stationary_wait_limit': 12,
        'automatic_movement_assistance': False,
        'budget_policy': 'Action budgets restart per attempt; wall time is session-wide; all attempts/costs remain archived.'}
        atomic_json(session / 'session.json', manifest)
    with (session / 'live.log').open('a', encoding='utf-8') as stream:
        stream.write(f'\nStarting unattended {args.profit_days}-day experiment controller.\n')
    display_json(session / 'live_status.json', {'phase': 'starting', 'model': read_json(args.profile)['comp_model'],
                                              'strategy': agent_label, 'goal': f'{args.profit_days} game days'})
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    viewer = None
    if args.continue_session and manifest.get('viewer_pid'):
        try:
            candidate = psutil.Process(manifest['viewer_pid'])
            if 'project.tools.log_viewer' in candidate.cmdline() and str(session / 'live.log') in candidate.cmdline():
                viewer = candidate
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    if viewer is None:
        with (session / 'viewer.log').open('a', encoding='utf-8') as log:
            viewer = subprocess.Popen([sys.executable, '-m', 'project.tools.log_viewer', str(session / 'live.log')],
                cwd=REPO_ROOT, stdout=log, stderr=subprocess.STDOUT, creationflags=flags)
    if not args.continue_session:
        manifest['viewer_pid'] = viewer.pid
        atomic_json(session / 'session.json', manifest)
    if os.name == 'nt':
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001 | 0x00000002)
    started = time.monotonic()
    deadline = started + args.max_hours * 3600 - prior_elapsed
    recovery_source = None
    attempts = previous.get('attempts', [])
    retries_per_day = {}
    if args.continue_session:
        for attempt in attempts:
            source = attempt.get('source')
            if source:
                key = Path(load_resume(source)['day_path']).name
                retries_per_day[key] = retries_per_day.get(key, 0) + 1
        for attempt in reversed(attempts):
            try:
                load_resume(attempt['output'])
                recovery_source = Path(attempt['output'])
                break
            except (OSError, ValueError, RuntimeError, KeyError):
                continue
        if recovery_source is None:
            raise RuntimeError('No validated checkpoint exists for this interrupted session.')
        key = Path(load_resume(recovery_source)['day_path']).name
        retries_per_day[key] = retries_per_day.get(key, 0) + 1
        if retries_per_day[key] > args.same_day_restarts:
            raise RuntimeError('Original same-day recovery limit has already been reached.')
    status = {'state': 'starting', 'controller_pid': os.getpid(), 'viewer_pid': viewer.pid,
              'session': str(session), 'attempts': attempts, 'required_game_days': args.profit_days}
    process = None
    def publish(**values):
        status.update(values, updated_at=now(), elapsed_seconds=round(prior_elapsed + time.monotonic() - started, 1))
        display_json(session / 'status.json', status)
    def event(kind, **values):
        record = {'at': now(), 'type': kind, **values}
        with (session / 'events.jsonl').open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + '\n')
        with (session / 'live.log').open('a', encoding='utf-8') as stream:
            stream.write('\n[SUPERVISOR] ' + json.dumps(record, ensure_ascii=False) + '\n')
    try:
        first_new_attempt = len(attempts)
        if args.continue_session:
            event('controller_resumed', previous_error=previous.get('error'), source=str(recovery_source),
                  original_deadline_preserved=True)
        for index in range(len(attempts), args.max_restarts + 1):
            if clean_control(session / 'control.json').get('stop'):
                publish(state='stopped')
                break
            if time.monotonic() >= deadline:
                publish(state='wall_time_limit')
                break
            output = session / f'attempt{index + 1:03d}'
            if recovery_source:
                current = bool(horizon_change.get('continue_current_once') and index == first_new_attempt
                               and str(recovery_source) == horizon_change.get('source_run'))
                command = continuation(recovery_source, output, deadline - time.monotonic(), args.profit_days, current,
                                       profile=args.profile if provider_change else None)
            else:
                command = ['--strategy', args.strategy, '--provider', provider,
                    '--llm-config', str(args.profile.resolve()), '--profit-days', str(args.profit_days),
                    '--day-checkpoints', '--show-live-log', '--max-steps', '15000',
                    '--max-primitive-actions', '30000', '--max-seconds', str(deadline - time.monotonic()),
                    '--max-completion-tokens', '4096', '--request-timeout', '90', '--output-dir', str(output)]
            env = {**os.environ, 'CS329Z_MANAGED_VIEWER': '1', 'PYTHONUNBUFFERED': '1'}
            row = {'attempt': index + 1, 'output': str(output), 'source': str(recovery_source) if recovery_source else None,
                   'started_at': now(), 'argv': command}
            attempts.append(row)
            event('attempt_started', **row)
            with (session / f'attempt{index + 1:03d}.stdout.log').open('w', encoding='utf-8') as log:
                process = subprocess.Popen([sys.executable, '-u', '-B', '-m',
                    'project.tools.run_supervised_experiment', *command], cwd=REPO_ROOT,
                    stdout=log, stderr=subprocess.STDOUT, env=env, creationflags=flags)
                row['pid'] = process.pid
                publish(state='running', current_run=str(output), child_pid=process.pid)
                last_signature, last_activity = None, time.monotonic()
                offset = 0
                forced = None
                wait_guard = WaitProgressGuard()
                while process.poll() is None:
                    control = clean_control(session / 'control.json')
                    if control.get('stop'):
                        if output.is_dir():
                            atomic_json(output / 'control.json', {'stop': True, 'reason': 'Session stop requested.'})
                        forced = forced or ('stopped', time.monotonic())
                    if time.monotonic() >= deadline:
                        forced = forced or ('wall_time_limit', time.monotonic())
                    paths = [output / 'live.log', output / 'provider_io.jsonl', output / 'checkpoints/latest.json']
                    signature = tuple((p.stat().st_mtime_ns, p.stat().st_size) if p.exists() else None for p in paths)
                    if signature != last_signature:
                        last_signature, last_activity = signature, time.monotonic()
                    if time.monotonic() - last_activity > args.stall_seconds:
                        forced = forced or ('stalled', time.monotonic())
                    if forced and (forced[0] not in {'stopped', 'stagnant_wait_loop'} or time.monotonic() - forced[1] > 15):
                        terminate_child(process)
                        break
                    if (output / 'live.log').exists():
                        with (output / 'live.log').open('r', encoding='utf-8') as source:
                            source.seek(offset)
                            chunk = source.read(262144)
                            offset = source.tell()
                        if chunk:
                            with (session / 'live.log').open('a', encoding='utf-8') as target:
                                target.write(chunk)
                    live = optional_json(output / 'live_status.json')
                    if live:
                        if wait_guard.update(live) and forced is None:
                            atomic_json(output / 'control.json', {'stop': True,
                                'reason': 'Automatic recovery: repeated wait calls without game-clock progress.'})
                            forced = ('stagnant_wait_loop', time.monotonic())
                            event('stagnant_wait_loop', count=wait_guard.count, game=live.get('game'))
                        live['strategy'] = f'{agent_label} | attempt {index + 1}'
                        live['session'] = str(session)
                        display_json(session / 'live_status.json', live)
                    publish(last_activity_seconds_ago=round(time.monotonic() - last_activity, 1),
                            game=live.get('game'), usage=live.get('usage'), stagnant_wait_steps=wait_guard.count)
                    for game in game_processes(app):
                        # A game launched by our active recovery child belongs to
                        # this session; user-launched replacements do not.
                        if game.ppid() == process.pid:
                            owned_games.add((game.pid, game.create_time()))
                    time.sleep(2)
            summary = optional_json(output / 'summary.json')
            row.update(ended_at=now(), returncode=process.returncode, stop_reason=summary.get('stop_reason'),
                       error=summary.get('error'), forced_reason=forced[0] if forced else None)
            if (output / 'config.json').exists() and not (output / 'fixture.json').exists():
                import shutil
                shutil.copy2(args.fixture, output / 'fixture.json')
            # Keep a previous good checkpoint if a new attempt died during load.
            try:
                latest = load_resume(output)
                recovery_source = output
                status['cumulative_usage'] = latest['previous_usage']
            except (OSError, ValueError, RuntimeError, KeyError):
                latest = load_resume(recovery_source) if recovery_source else None
            decision = retry_policy(summary, process.returncode, clean_control(session / 'control.json'), latest is not None)
            if forced and forced[0] in {'stopped', 'wall_time_limit'}:
                decision = forced[0]
            elif forced and forced[0] == 'stagnant_wait_loop' and not clean_control(session / 'control.json').get('stop'):
                decision = 'retry' if latest is not None else 'no_checkpoint'
            event('attempt_ended', **row, decision=decision)
            publish(state=decision, recovery_source=str(recovery_source) if recovery_source else None)
            if decision != 'retry':
                break
            key = Path(latest['day_path']).name
            retries_per_day[key] = retries_per_day.get(key, 0) + 1
            if retries_per_day[key] > args.same_day_restarts:
                publish(state='same_day_retry_limit', stopped_on_day=key)
                break
            if index >= args.max_restarts:
                publish(state='restart_limit')
                break
            # Reset only the exact game instance owned by this experiment if it
            # has become unresponsive. Healthy games are restored in place.
            healthy = False
            try:
                from project.game.actions import ActionProxy
                reply = ActionProxy(10783)._post_message('observe_v2%save_info')
                healthy = isinstance(json.loads(reply), dict)
            except (OSError, ValueError, TypeError):
                pass
            if not healthy:
                for game in game_processes(app):
                    if (game.pid, game.create_time()) in owned_games:
                        event('owned_game_restarted', pid=game.pid)
                        game.terminate()
                        game.wait(timeout=15)
            delay = min(300, 30 * 2 ** min(retries_per_day[key] - 1, 4))
            event('recovery_scheduled', day=key, delay_seconds=delay, source=str(recovery_source))
            publish(state='retry_wait', retry_day=key, retry_delay_seconds=delay)
            until = min(deadline, time.monotonic() + delay)
            while time.monotonic() < until:
                if clean_control(session / 'control.json').get('stop'):
                    break
                time.sleep(2)
        if status['state'] == 'completed':
            atomic_json(session / 'result.json', {'completed_at': now(), 'attempts': attempts,
                'final_run': status['current_run'], 'summary': summary,
                'cumulative_usage': status.get('cumulative_usage')})
        return 0 if status['state'] == 'completed' else 1
    except BaseException as error:
        if process is not None:
            terminate_child(process)
        publish(state='controller_error', error=str(error))
        event('controller_error', error=str(error))
        raise
    finally:
        try:
            from project.game.actions import ActionProxy
            ActionProxy(10783).pause_game()
        except Exception:
            pass
        publish(finished_at=now())
        if os.name == 'nt':
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)


if __name__ == '__main__':
    raise SystemExit(main())
