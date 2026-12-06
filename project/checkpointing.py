"""Day-start game backups with independent, durable agent memory.

Checkpoints contain JSON and native save files, never pickle, credentials, or a
live client. Resuming clones a save instead of overwriting an existing slot.
"""
import copy
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import time
import uuid
import xml.etree.ElementTree as ET

from project.agents.daily_experience import date_of, snapshot
from project.agents.skill_code import parse_code
from project.evaluation.profit_horizon import ProfitHorizonEvaluator, absolute_day

VERSION = 1
SEASONS = ('spring', 'summer', 'fall', 'winter')
MEMORY_FIELDS = ('library', 'daily_plans', 'reviews', 'general_reflections',
                 'review_rejections', 'review_failures', 'failure_date', 'daily_review_blocked')
PROFILE_FIELDS = {'provider', 'key_var', 'base_url', 'api_style', 'comp_model', 'thinking',
                  'reasoning_effort', 'max_attempts', 'is_azure'}


class CheckpointError(RuntimeError):
    pass


def now():
    return datetime.now(timezone.utc).isoformat()


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex[:12] + '.tmp')
    with temporary.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, allow_nan=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    # Windows readers/virus scanners can briefly hold the destination without
    # FILE_SHARE_DELETE. Keep the old complete file until an atomic swap succeeds.
    try:
        for attempt in range(12):
            try:
                temporary.replace(path)
                break
            except PermissionError:
                if attempt == 11:
                    raise
                time.sleep(min(.2, .025 * 2 ** attempt))
    finally:
        if temporary.exists():
            temporary.unlink(missing_ok=True)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def day_key(date):
    if (not isinstance(date, (list, tuple)) or len(date) != 3 or
            type(date[0]) is not int or date[0] < 1 or date[1] not in SEASONS or
            type(date[2]) is not int or not 1 <= date[2] <= 28):
        raise CheckpointError('Invalid checkpoint date.')
    return f'{date[0]}-{date[1]}-{date[2]:02d}'


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError) as error:
        raise CheckpointError(f'Cannot read complete checkpoint file: {path}') from error


def agent_state(agent):
    if not getattr(agent, 'is_hybrid', False):
        raise CheckpointError('Day recovery currently supports agents A, B and C.')
    return {'version': VERSION, 'strategy': agent.strategy_name,
            'skill_synthesis': agent.skill_synthesis,
            'attributes': {key: copy.deepcopy(getattr(agent, key)) for key in MEMORY_FIELDS if hasattr(agent, key)},
            'experience': {'days': agent.experience.export(),
                           'previous': copy.deepcopy(agent.experience.previous),
                           'evidence_ids': sorted(agent.experience.evidence_ids)}}


def restore_agent(agent, data, fresh, recovery, rollback=True):
    if (data.get('version') != VERSION or data.get('strategy') != agent.strategy_name or
            data.get('skill_synthesis') != agent.skill_synthesis):
        raise CheckpointError('Agent strategy/synthesis settings differ from the checkpoint.')
    attributes = data.get('attributes', {})
    library = attributes.get('library')
    if not isinstance(library, dict) or len(library) > 10:
        raise CheckpointError('Invalid saved skill library.')
    # Revalidate every skill through the same bounded recipe/code parser used by
    # the live agent. Then preserve its revisions, trial results and reuse counts.
    for name, tool in library.items():
        definition = {'name': name, 'description': tool['description'],
                      'parameters_json': json.dumps(tool['parameters']),
                      'postcondition_json': json.dumps(tool['postcondition'])}
        if 'code' in tool:
            parse_code(tool['code'])
            agent.define_code_tool({**definition, 'code': tool['code']})
        else:
            agent.define_tool({**definition, 'steps_json': json.dumps(tool['steps'])})
        if type(tool.get('verified')) is not bool:
            raise CheckpointError('Invalid saved skill verification status.')
    for key, value in attributes.items():
        if key not in MEMORY_FIELDS or not hasattr(agent, key):
            raise CheckpointError(f'Unsupported agent state field: {key}')
        setattr(agent, key, copy.deepcopy(value))
    experience = data.get('experience', {})
    agent.experience.days = copy.deepcopy(experience.get('days', []))
    agent.experience.evidence_ids = set(experience.get('evidence_ids', []))
    reset_day = absolute_day(fresh)
    rolled_back = []
    for day in agent.experience.days:
        day['actions'] = Counter(day.get('actions', {}))
        date = day.get('date')
        if rollback and date and absolute_day({'gamestate': dict(zip(('year', 'season', 'dayofmonth'), date))}) >= reset_day:
            day['rolled_back'] = True
            rolled_back.extend(event['id'] for event in day.get('events', []))
    agent.experience.previous = snapshot(fresh)
    # Keep all learned knowledge, but start fresh bookkeeping and replan against
    # the restored world. A failed review attempt must not permanently block retry.
    agent.recovery_context = {**copy.deepcopy(recovery), 'restored_date': date_of(fresh),
        'rolled_back_evidence_count': len(rolled_back),
        'notice': 'The game returned to this day\'s start. Retained skills and knowledge include past attempts. '
                  'Their observations remain prior experience, but rolled-back actions, items and cash are NOT '
                  'current game state. Recheck prerequisites and revise the plan against the fresh observation.'}
    if not rollback:
        agent.recovery_context['notice'] = 'Continue the same loaded world without reverting any actions, inventory or cash. Replan for the updated experiment deadline shown in progress.'
    agent.resume_plan_required = agent.reflection_mode != 'none'
    agent.daily_plan_required = agent.resume_plan_required
    if hasattr(agent, 'daily_review_blocked'):
        agent.daily_review_blocked = False
        agent.review_failures = 0
        agent.failure_date = None


def evaluator_state(evaluator):
    if not isinstance(evaluator, ProfitHorizonEvaluator):
        raise CheckpointError('Day checkpoints require --profit-days.')
    return copy.deepcopy(evaluator.__dict__)


def restore_evaluator(evaluator, data):
    if not isinstance(evaluator, ProfitHorizonEvaluator) or data.get('days') != evaluator.days:
        raise CheckpointError('The original profit horizon must be preserved when resuming.')
    required = {'days', 'initial_day', 'last_day', 'initial_balance', 'daily_balances', 'final_result'}
    if set(data) != required:
        raise CheckpointError('Invalid saved evaluator state.')
    evaluator.__dict__.update(copy.deepcopy(data))


def save_details(data):
    try:
        root = ET.fromstring(data)
        date = [int(root.findtext('year')), root.findtext('currentSeason'), int(root.findtext('dayOfMonth'))]
        day_key(date)
        return {'date': date, 'cash': int(root.findtext('player/money')),
                'unique_id': root.findtext('uniqueIDForThisGame')}
    except (ET.ParseError, TypeError, ValueError) as error:
        raise CheckpointError('Native game save is incomplete or invalid.') from error


def save_bytes(directory):
    directory = Path(directory).resolve()
    if directory.is_symlink() or not directory.is_dir():
        raise CheckpointError('Expected a native save directory.')
    files = {name: directory / name for name in (directory.name, 'SaveGameInfo')}
    if any(not path.is_file() or path.is_symlink() for path in files.values()):
        raise CheckpointError('Native save or SaveGameInfo is missing.')
    values = {name: path.read_bytes() for name, path in files.items()}
    if any(path.read_bytes() != values[name] for name, path in files.items()):
        raise CheckpointError('Game save changed while copying; retry after saving finishes.')
    ET.fromstring(values['SaveGameInfo'])
    return values[directory.name], values['SaveGameInfo']


def with_initial_cash(native, cash):
    """Persist fixture initialization without losing XML namespaces used in type values."""
    ET.register_namespace('xsi', 'http://www.w3.org/2001/XMLSchema-instance')
    result = []
    for raw, field in zip(native, ('player/money', 'money')):
        root = ET.fromstring(raw)
        node = root.find(field)
        if node is None:
            raise CheckpointError('Native initial cash field is unavailable.')
        node.text = str(cash)
        root.set('xmlns:xsd', 'http://www.w3.org/2001/XMLSchema')
        result.append(ET.tostring(root, encoding='utf-8', xml_declaration=True))
    return tuple(result)


def durable_bytes(path, value):
    with Path(path).open('xb') as stream:
        stream.write(value)
        stream.flush()
        os.fsync(stream.fileno())


def write_day_bundle(output, state, agent, evaluator, usage, native, origin, legacy=False):
    date = date_of(state)
    details = save_details(native[0])
    if details['date'] != date or details['cash'] != state['player']['money']:
        raise CheckpointError('Disk save does not match this day\'s initial date/cash; no checkpoint published.')
    parent = Path(output) / 'checkpoints/days'
    parent.mkdir(parents=True, exist_ok=True)
    target = parent / day_key(date)
    if target.exists():
        raise CheckpointError('Day-start checkpoints are immutable.')
    temporary = parent / ('.' + day_key(date) + '.' + uuid.uuid4().hex[:12] + '.tmp')
    temporary.mkdir()
    durable_bytes(temporary / 'save.xml', native[0])
    durable_bytes(temporary / 'SaveGameInfo', native[1])
    atomic_json(temporary / 'state.json', {'version': VERSION, 'date': date,
        'game_state': state, 'agent_state': agent_state(agent), 'evaluator': evaluator_state(evaluator),
        'usage': usage, 'origin_save': str(origin), 'legacy_import': legacy})
    manifest = {'version': VERSION, 'created_at': now(), 'date': date, 'legacy_import': legacy,
                'files': {name: sha((temporary / name).read_bytes()) for name in ('save.xml', 'SaveGameInfo', 'state.json')}}
    atomic_json(temporary / 'manifest.json', manifest)
    # A directory is published only after the save, agent and evaluator are all durable.
    temporary.rename(target)
    atomic_json(Path(output) / 'checkpoints/current_day.json', {'day': target.name})
    return target


def open_day(run, day='latest'):
    run = Path(run).resolve()
    if day == 'latest':
        day = read_json(run / 'checkpoints/current_day.json')['day']
    days = run / 'checkpoints/days'
    path = (days / day).resolve()
    if path.parent != days.resolve() or path.is_symlink():
        raise CheckpointError('Invalid checkpoint selection.')
    manifest = read_json(path / 'manifest.json')
    if manifest.get('version') != VERSION or set(manifest.get('files', {})) != {'save.xml', 'SaveGameInfo', 'state.json'}:
        raise CheckpointError('Unsupported or incomplete day checkpoint.')
    for name, expected in manifest['files'].items():
        if sha((path / name).read_bytes()) != expected:
            raise CheckpointError(f'Checkpoint integrity check failed: {name}')
    data = read_json(path / 'state.json')
    if data.get('version') != VERSION or day_key(data['date']) != path.name:
        raise CheckpointError('Checkpoint date does not match its manifest.')
    details = save_details((path / 'save.xml').read_bytes())
    if details['date'] != data['date'] or details['cash'] != data['game_state']['player']['money']:
        raise CheckpointError('Checkpoint game files and metadata disagree.')
    return path, data


def load_resume(run, day='latest', memory='latest'):
    if memory not in {'latest', 'day-start'}:
        raise CheckpointError('Unknown memory recovery policy.')
    path, data = open_day(run, day)
    # The knowledge policy never erases costs already incurred by later attempts.
    ledger = read_json(Path(run) / 'checkpoints/latest.json')
    latest = ledger if memory == 'latest' else data
    if latest.get('version') != VERSION:
        raise CheckpointError('Unsupported memory checkpoint.')
    return {'source_run': str(Path(run).resolve()), 'day_path': str(path), 'day': data,
            'memory': latest['agent_state'], 'memory_policy': memory,
            'previous_usage': ledger.get('cumulative_usage', ledger.get('usage', {})),
            'previous_inflight': ledger.get('inflight')}


def prepare_continuation(plan, horizon=None, current=False):
    plan = copy.deepcopy(plan)
    old = plan['day']['evaluator']['days']
    if horizon is not None:
        if type(horizon) is not int or horizon < 1:
            raise CheckpointError('Invalid updated profit horizon.')
        plan['horizon_change'] = {'previous_days': old, 'required_days': horizon}
        plan['day']['evaluator'].update(days=horizon, final_result=None)
    if current:
        if plan['memory_policy'] != 'latest':
            raise CheckpointError('Current-world continuation requires latest memory.')
        packet = read_json(Path(plan['source_run']) / 'checkpoints/latest.json')
        if packet.get('day') != Path(plan['day_path']).name:
            raise CheckpointError('Current-world continuation requires the latest saved day.')
        plan['current_world'] = packet['game_state']
        plan['current_evaluator'] = copy.deepcopy(packet['evaluator'])
        plan['current_evaluator'].update(days=horizon or old, final_result=None)
    return plan


def restore_game(plan, proxy, saves_root=None, timeout=45):
    """Load a newly cloned checkpoint slot; never replace the source save."""
    path = Path(plan['day_path'])
    # Re-check immediately before creating/loading anything in the game.
    open_day(plan['source_run'], path.name)
    saves_root = Path(saves_root or Path(os.environ['APPDATA']) / 'StardewValley/Saves').resolve()
    saves_root.mkdir(parents=True, exist_ok=True)
    identity = save_details((path / 'save.xml').read_bytes())['unique_id']
    if not identity or not identity.isdecimal():
        raise CheckpointError('Native save identity is unavailable; cannot isolate the restored slot.')
    # Vanilla strips punctuation from the name before writing; use an entirely
    # alphanumeric base and reserve the sole underscore for the native ID suffix.
    name = 'CS329ZResume' + uuid.uuid4().hex[:16] + '_' + identity
    destination = (saves_root / name).resolve()
    if destination.parent != saves_root or destination.exists():
        raise CheckpointError('Unsafe recovery save destination.')
    destination.mkdir()
    shutil.copy2(path / 'save.xml', destination / name)
    shutil.copy2(path / 'SaveGameInfo', destination / 'SaveGameInfo')
    proxy.resume_game()
    try:
        # Loading bypasses the upstream readiness wait. exit_menu can hang on an
        # overnight level-up menu and must never acknowledge pending choices.
        reply = proxy._post_message('load_game_record%' + name)
        if str(reply).strip().lower() not in {'true', '1'}:
            raise CheckpointError('The game rejected the recovery save load.')
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                info = json.loads(proxy._post_message('observe_v2%save_info'))
                if info.get('available') and Path(info.get('save_path', '')).resolve() == destination:
                    proxy.pause_game()
                    state = json.loads(proxy.observe_state(8))
                    from project.game.actions import convert_to_case_insensitive_dict
                    state = convert_to_case_insensitive_dict(state)
                    if date_of(state) == plan['day']['date'] and state['player']['money'] == plan['day']['game_state']['player']['money']:
                        return destination, state
            except (ValueError, TypeError, KeyError):
                pass
            time.sleep(.25)
        raise CheckpointError('Recovery load did not reach the expected save, date and cash.')
    finally:
        proxy.pause_game()


def cumulative(previous, current):
    return {key: previous.get(key, 0) + current.get(key, 0)
            for key in ('prompt_tokens', 'completion_tokens', 'responses', 'requests_started')}


def wait_for_game_api(proxy, timeout=60):
    """The TCP listener opens before SMAPI's main thread can execute commands."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            info = json.loads(proxy._post_message('observe_v2%save_info'))
            if isinstance(info, dict) and info.get('version') == VERSION and type(info.get('available')) is bool:
                return info
        except (OSError, ValueError, TypeError):
            pass
        time.sleep(.25)
    raise CheckpointError('SMAPI is listening but the companion API did not become ready.')


def ensure_game_restore(plan, app, port=10783, startup_log=None):
    """Start SMAPI only if absent, then restore into a separate native save slot."""
    import psutil
    from project.game.actions import ActionProxy
    if not app:
        raise CheckpointError('Set STARDEW_APP_PATH to the SMAPI executable.')
    app = Path(app).resolve()
    if not app.is_file():
        raise CheckpointError('Set STARDEW_APP_PATH to the SMAPI executable.')
    game_running = False
    for process in psutil.process_iter(['exe', 'cmdline']):
        if process.pid == os.getpid():
            continue
        try:
            argv = process.info['cmdline'] or []
            module = next((argv[i+1] for i, item in enumerate(argv[:-1]) if item == '-m'), None)
            if module and (module.startswith('project.run_') or module in {
                    'project.tools.run_supervised_experiment', 'project.tools.resume_experiment'}):
                raise CheckpointError('Stop other experiment runners before restoring a day.')
            game_running |= bool(process.info['exe'] and Path(process.info['exe']).resolve() == app)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=1):
            pass
    except OSError:
        if game_running:
            raise CheckpointError('SMAPI is running without its API; inspect it instead of starting a duplicate.')
        log_path = Path(startup_log)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open('w', encoding='utf-8') as log:
            process = subprocess.Popen([str(app), '--port-id', str(port)], cwd=app.parent,
                stdout=log, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise CheckpointError('SMAPI exited during recovery; inspect the startup log.')
            try:
                with socket.create_connection(('127.0.0.1', port), timeout=1):
                    break
            except OSError:
                time.sleep(.25)
        else:
            raise CheckpointError('SMAPI API did not start within 60 seconds.')
    proxy = ActionProxy(port)
    wait_for_game_api(proxy)
    return restore_game(plan, proxy)


class DayCheckpoints:
    def __init__(self, output, agent, evaluator, proxy, resume=None):
        evaluator_state(evaluator)
        agent_state(agent)
        self.output, self.agent, self.evaluator, self.proxy = Path(output), agent, evaluator, proxy
        self.state = None
        self.usage = dict(prompt_tokens=0, completion_tokens=0, responses=0, requests_started=0)
        self.previous_usage = resume.get('previous_usage', {}) if resume else {}
        self.inflight = None
        self.current_day = None
        self.resume = resume
        self.failed = None
        self.recorded_usage_steps = set()

    def continue_current(self, fresh):
        expected = self.resume['current_world']
        if date_of(fresh) != date_of(expected) or fresh['gamestate']['time'] != expected['gamestate']['time']:
            raise CheckpointError('Current loaded date/time differs from the paused handoff.')
        for key in ('money', 'location', 'position', 'inventory', 'skills', 'professions'):
            if json.loads(json.dumps(fresh['player'].get(key))) != expected['player'].get(key):
                raise CheckpointError('Current loaded player state differs from handoff: ' + key)
        restore_evaluator(self.evaluator, self.resume['current_evaluator'])
        recovery = {'source_run': self.resume['source_run'], 'checkpoint': Path(self.resume['day_path']).name,
            'memory_policy': 'latest', 'mode': 'same_world_no_rollback',
            'horizon_change': self.resume.get('horizon_change'), 'continued_at': now()}
        restore_agent(self.agent, self.resume['memory'], fresh, recovery, rollback=False)
        morning = copy.copy(self.agent)
        morning.library = {}
        morning.experience = type(self.agent.experience)()
        saved = self.resume['day']
        restore_agent(morning, saved['agent_state'], saved['game_state'], {}, rollback=False)
        morning_eval = ProfitHorizonEvaluator(self.evaluator.days)
        restore_evaluator(morning_eval, saved['evaluator'])
        path = Path(self.resume['day_path'])
        target = write_day_bundle(self.output, saved['game_state'], morning, morning_eval, {},
            ((path / 'save.xml').read_bytes(), (path / 'SaveGameInfo').read_bytes()), saved['origin_save'])
        self.current_day = target.name
        self.state = copy.deepcopy(fresh)
        self.write_latest()
        atomic_json(self.output / 'recovery.json', recovery)

    def restore_memory(self, fresh):
        if not self.resume:
            return
        expected = self.resume['day']
        if date_of(fresh) != expected['date'] or fresh['player']['money'] != expected['game_state']['player']['money']:
            raise CheckpointError('Loaded world does not match the selected day-start checkpoint.')
        restore_evaluator(self.evaluator, expected['evaluator'])
        recovery = {'source_run': self.resume['source_run'], 'checkpoint': Path(self.resume['day_path']).name,
                    'memory_policy': self.resume['memory_policy'], 'restarted_at': now()}
        restore_agent(self.agent, self.resume['memory'], fresh, recovery)
        atomic_json(self.output / 'recovery.json', {**recovery, 'previous_usage': self.previous_usage,
                    'previous_inflight': self.resume.get('previous_inflight'),
                    'budget_policy': 'Budgets apply to this attempt; cumulative usage includes abandoned attempts.'})

    def capture_day(self, state):
        if state['gamestate'].get('time', 9999) > 610:
            raise CheckpointError('A day-start checkpoint requires the first morning observation (06:00/06:10). Reload the day before starting.')
        last_error = None
        requested_save = False
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                info = json.loads(self.proxy._post_message('observe_v2%save_info'))
                if not info.get('available') or info.get('version') != VERSION:
                    raise CheckpointError('Update/reinstall StateOnlyMod: save_info is unavailable.')
                if info.get('saving'):
                    time.sleep(.25)
                    continue
                if info.get('save_error'):
                    raise CheckpointError('Native morning persistence failed: ' + info['save_error'])
                native = save_bytes(info['save_path'])
                details = save_details(native[0])
                if details['date'] != date_of(state) and not requested_save:
                    # Direct API loading can skip the vanilla overnight save UI.
                    # Persist only a paused morning in our isolated slot, through
                    # the game's own serializer, never through XML world edits.
                    reply = json.loads(self.proxy._post_message('observe_v2%checkpoint_save'))
                    if not reply.get('ok'):
                        raise CheckpointError(reply.get('error', 'Native morning save was rejected.'))
                    requested_save = True
                    time.sleep(.25)
                    continue
                return write_day_bundle(self.output, state, self.agent, self.evaluator, self.usage,
                                        native, info['save_path'])
            except (OSError, ValueError, TypeError, KeyError, ET.ParseError, CheckpointError) as error:
                last_error = error
                if isinstance(error, CheckpointError) and 'Update/reinstall' in str(error):
                    raise
                time.sleep(.25)
        raise CheckpointError(f'Could not safely capture the native morning save: {last_error}')

    def record(self, event):
        if self.failed:
            return
        if event.get('type') == 'thinking':
            self.usage['requests_started'] += 1
            self.inflight = {'kind': 'model_request', 'step': event.get('step')}
        elif event.get('type') == 'decision':
            self.inflight = {'kind': 'action', 'step': event.get('step'), 'action': event.get('action')}
        usage = event.get('response_usage') or event.get('usage')
        if usage and event.get('step') not in self.recorded_usage_steps:
            self.recorded_usage_steps.add(event.get('step'))
            self.usage['responses'] += 1
            for key in ('prompt_tokens', 'completion_tokens'):
                self.usage[key] += usage.get(key, 0)
        if event.get('state'):
            self.state = copy.deepcopy(event['state'])
        if event.get('type') == 'step':
            self.inflight = None
        if self.state is None:
            return
        date = day_key(date_of(self.state))
        if date != self.current_day:
            try:
                target = self.capture_day(self.state)
            except Exception as error:
                self.failed = str(error)
                atomic_json(self.output / 'checkpoint_error.json', {'error': self.failed, 'at': now()})
                # Keep the final learned state and response usage even if this
                # world's native snapshot cannot be published. The immutable
                # current_day pointer still selects the last valid morning.
                self.write_latest(pending_day=date)
                raise
            self.current_day = target.name

        self.write_latest()

    def write_latest(self, pending_day=None):
        packet = {'version': VERSION, 'updated_at': now(), 'day': self.current_day,
                  'agent_state': agent_state(self.agent), 'game_state': self.state,
                  'evaluator': evaluator_state(self.evaluator), 'usage': self.usage,
                  'cumulative_usage': cumulative(self.previous_usage, self.usage), 'inflight': self.inflight}
        if pending_day is not None:
            packet.update(unpublished_day=pending_day, checkpoint_error=self.failed)
        atomic_json(self.output / 'checkpoints/latest.json', packet)

    def finish(self, summary):
        summary['day_checkpoints'] = {'latest_day': self.current_day, 'memory_default': 'latest',
                                      'cumulative_usage': cumulative(self.previous_usage, self.usage),
                                      'checkpoint_error': self.failed}
        if self.resume:
            summary['day_recovery'] = {'source_run': self.resume['source_run'],
                                       'checkpoint': Path(self.resume['day_path']).name,
                                       'memory_policy': self.resume['memory_policy']}
