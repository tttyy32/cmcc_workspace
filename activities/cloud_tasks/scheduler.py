"""Account-isolated China Mobile Cloud Drive tasks scheduler and orchestration."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta
import random
import re
import time
from threading import Event, RLock, Thread

from features.checkin.client import CheckinError
from recharge.cmcc import SHANGHAI
from workspace.accounts.storage import LoginStorageError
from workspace.feature_runtime import bind_regular_executor, feature_running, shutdown_regular_executor
from workspace.http_transport import RequestException

from .activity import (
    AUTOMATED_TASK_IDS,
    CLAIM_ACTIONS,
    CLOUD_DEPENDENCY_EXCLUSIONS,
    H5_TASK_IDS,
    button_action,
    classify_task,
    reward_key,
    task_done,
    task_name,
)
from .common import CREDENTIAL_SCOPES, SCOPE, CloudTaskUnavailable, clean_message, today_cn, valid_non_negative_int
from .device import generate_device_profile, valid_device_profile
from .slider import slide_offset
from .h5_survey import CloudSurveyClient, validate_survey_answers

SETTINGS = {
    'enabled': True,
    'run_time': '08:15:00',
    'enable_task_522': False,
    'enable_task_620': False,
    'exchange_prizes': '',
    'exchange_auto': False,
}
EXCHANGE_SLOT_HOURS = (0, 10, 16)
EXCHANGE_PREHEAT_SECONDS = 180
LOGIN_RETRY_CODES = frozenset({'APP_LOGIN_REQUIRED', 'CLOUD_LOGIN_REQUIRED'})
_HHMMSS_RE = re.compile(r'^(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?$')


def _detail(error):
    if isinstance(error, CheckinError):
        return str(error)
    return f'{type(error).__name__}: {error}'


def _normalize_settings(raw: dict | None) -> dict:
    merged = dict(SETTINGS)
    if not isinstance(raw, dict):
        return merged
    if isinstance(raw.get('enabled'), bool):
        merged['enabled'] = raw['enabled']
    run_time = raw.get('run_time')
    if isinstance(run_time, str) and _HHMMSS_RE.fullmatch(run_time):
        merged['run_time'] = run_time if len(run_time) == 8 else run_time + ':00'
    if isinstance(raw.get('enable_task_522'), bool):
        merged['enable_task_522'] = raw['enable_task_522']
    if isinstance(raw.get('enable_task_620'), bool):
        merged['enable_task_620'] = raw['enable_task_620']
    prizes = raw.get('exchange_prizes')
    if isinstance(prizes, str):
        parts = [p.strip() for p in prizes.replace('，', ',').replace(' ', ',').split(',') if p.strip().isdigit()]
        merged['exchange_prizes'] = ','.join(parts[:10])
    if isinstance(raw.get('exchange_auto'), bool):
        merged['exchange_auto'] = raw['exchange_auto']
    return merged


def _next_exchange_slot(now: datetime) -> datetime:
    """下一个云朵抢兑整点：10:00 / 16:00 / 次日 00:00（与 ydyp.js 的 slots [0,10,16] 一致）。"""
    base = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for hour in (10, 16, 24):
        slot = base + timedelta(hours=hour)
        if slot >= now:
            return slot
    return base + timedelta(days=1)


def _parse_hms(now: datetime, value: str) -> datetime:
    parts = [int(p) for p in value.split(':')]
    if len(parts) == 2:
        parts.append(0)
    return now.replace(hour=parts[0], minute=parts[1], second=parts[2], microsecond=0)


class CloudTasksScheduler:
    """Multi-account cloud tasks scheduler with persistent V8 device profiles and SQLite journals."""

    def __init__(
        self,
        accounts,
        activity_factory,
        file_factory,
        ai_factory,
        storage,
        *,
        credential_cache=None,
        device_generator=None,
        survey_factory=None,
        red_packet_factory=None,
        now=None,
        wait_fn=None,
        executor=None,
        read_executor=None,
    ):
        self.accounts = accounts
        self.activity_factory = activity_factory
        self.file_factory = file_factory
        self.ai_factory = ai_factory
        self.storage = storage
        self.credential_cache = credential_cache
        self.device_generator = device_generator or generate_device_profile
        self.survey_factory = survey_factory or (lambda: CloudSurveyClient())
        self.red_packet_factory = red_packet_factory
        self.now = now or (lambda: datetime.now(SHANGHAI))
        self.lock = RLock()
        self.quit = Event()
        self.wait_fn = wait_fn or (lambda seconds: self.quit.wait(seconds))
        self.running: set[str] = set()
        self.reading: set[str] = set()
        self.read_again: set[str] = set()
        self.submitting: set[str] = set()
        self.cancelled: set[str] = set()
        self.thread: Thread | None = None
        self.executor, self._owns_executor = bind_regular_executor(
            executor, max_workers=2, thread_name_prefix=SCOPE,
        )
        self.read_executor, self._owns_read_executor = bind_regular_executor(
            read_executor if read_executor is not None else executor,
            max_workers=4,
            thread_name_prefix=SCOPE + '-read',
        )
        self.load_error = ''
        self.warning = ''
        self.data = {
            'settings': dict(SETTINGS),
            'devices': {},
            'observations': {},
            'records': {},
            'pending': {},
            'journals': {},
            'automatic': {},
            'task_620_suppressed': {},
            'exchange_targets': {},        }
        if storage is not None:
            try:
                saved = storage.load_activity_data(SCOPE)
                if saved is not None:
                    if not isinstance(saved, dict):
                        raise ValueError('移动云盘任务记录格式无效，已保留原数据。')
                    for key, default in (
                        ('settings', dict(SETTINGS)),
                        ('devices', {}),
                        ('observations', {}),
                        ('records', {}),
                        ('pending', {}),
                        ('journals', {}),
                        ('automatic', {}),
                        ('task_620_suppressed', {}),
                        ('exchange_targets', {}),
                    ):
                        saved.setdefault(key, default)
                    if any(not isinstance(saved.get(k), dict) for k in self.data):
                        raise ValueError('移动云盘任务记录格式无效，已保留原数据。')
                    saved['settings'] = _normalize_settings(saved.get('settings'))
                    self.data = saved
            except (LoginStorageError, ValueError) as error:
                self.load_error = self.warning = str(error)

    def _change(self, edit) -> None:
        with self.lock:
            if self.load_error:
                raise LoginStorageError(self.load_error)
            updated = deepcopy(self.data)
            edit(updated)
            if self.storage is not None:
                self.storage.save_activity_data(SCOPE, updated)
            self.data = updated

    def metadata(self) -> dict:
        return {
            'title': '移动云盘任务',
            'active': True,
            'ended': False,
            'server_time': self.now().isoformat(),
        }

    def status(self) -> dict:
        today = self.now().date().isoformat()
        with self.lock:
            data = deepcopy(self.data)
            cfg = _normalize_settings(data.get('settings'))
            rows = []
            for account in self.accounts():
                lid = account['id']
                device = data['devices'].get(lid)
                device_ready = valid_device_profile(device)
                obs = data['observations'].get(lid)
                pending_map = data['pending'].get(lid) or {}
                suppressed_620 = data['task_620_suppressed'].get(lid) == today
                # Re-classify stored raw tasks against current settings/device state
                if obs and isinstance(obs.get('raw_tasks'), list):
                    classified = [
                        classify_task(
                            t,
                            device_ready=device_ready,
                            enable_task_522=cfg['enable_task_522'],
                            enable_task_620=cfg['enable_task_620'],
                            survey_answers=None,
                            task_620_suppressed=suppressed_620,
                        )
                        for t in obs['raw_tasks']
                    ]
                    obs = {**obs, 'tasks': classified}
                    obs.pop('raw_tasks', None)
                rows.append({
                    **account,
                    'observation': obs,
                    'device_ready': device_ready,
                    'device_summary': {
                        'created_at': device.get('created_at', '') if device_ready else '',
                        'prefix': device['deviceId'][:8] + '…' if device_ready else '',
                    } if device_ready else None,
                    'records': data['records'].get(lid, []),
                    'pending': bool(pending_map),
                    'pending_keys': sorted(pending_map.keys()),
                    'task_620_suppressed': suppressed_620,
                    'running': lid in self.running,
                    'refreshing': lid in self.reading,
                })
        return {
            'accounts': rows,
            'settings': cfg,
            'campaign': self.metadata(),
            'warning': self.warning,
            'server_time': self.now().isoformat(),
        }

    def settings(self, payload) -> dict:
        if not isinstance(payload, dict) or type(payload.get('enabled')) is not bool:
            raise CheckinError('请填写是否开启每日自动任务。', 'INVALID_SETTINGS', 400)
        run_time = payload.get('run_time', SETTINGS['run_time'])
        if not isinstance(run_time, str) or not _HHMMSS_RE.fullmatch(run_time):
            raise CheckinError('请填写正确的每日开始时间（北京时间 HH:MM:SS）。', 'INVALID_SETTINGS', 400)
        if len(run_time) == 5:
            run_time = run_time + ':00'
        enable_522 = payload.get('enable_task_522', SETTINGS['enable_task_522'])
        enable_620 = payload.get('enable_task_620', SETTINGS['enable_task_620'])
        if type(enable_522) is not bool or type(enable_620) is not bool:
            raise CheckinError('子任务开关必须为布尔值。', 'INVALID_SETTINGS', 400)
        raw_prizes = payload.get('exchange_prizes', SETTINGS['exchange_prizes'])
        if isinstance(raw_prizes, list):
            raw_prizes = ','.join(str(x) for x in raw_prizes)
        if not isinstance(raw_prizes, str):
            raise CheckinError('抢兑商品 ID 必须是逗号分隔的数字。', 'INVALID_SETTINGS', 400)
        parts = [p.strip() for p in raw_prizes.replace('，', ',').replace(' ', ',').split(',') if p.strip()]
        if any(not p.isdigit() or len(p) > 12 for p in parts) or len(parts) > 10:
            raise CheckinError('抢兑商品 ID 须为最多 10 个数字，英文逗号分隔（留空仅查询商品列表）。', 'INVALID_SETTINGS', 400)
        exchange_prizes = ','.join(parts)
        exchange_auto = payload.get('exchange_auto', SETTINGS['exchange_auto'])
        if type(exchange_auto) is not bool:
            raise CheckinError('抢兑自动预热开关必须为布尔值。', 'INVALID_SETTINGS', 400)
        updated = {
            'enabled': payload['enabled'],
            'run_time': run_time,
            'enable_task_522': enable_522,
            'enable_task_620': enable_620,
            'exchange_prizes': exchange_prizes,
            'exchange_auto': exchange_auto,
        }
        self._change(lambda data: data.update(settings=updated))
        return {'message': '设置已保存，覆盖全部有效共享账号。', 'settings': updated}

    def _record(self, login_id: str, state: str, message: str, **extra) -> None:
        if login_id in self.cancelled:
            return
        row = {'at': self.now().isoformat(), 'state': state, 'message': clean_message(message), **extra}

        def edit(data):
            data['records'][login_id] = [row, *data['records'].get(login_id, [])][:80]

        self._change(edit)

    # --- Encrypted SQLite journals (replaces project-local data/cloud-share & data/cloud-ai) ---

    def load_journal(self, login_id: str, key: str) -> dict | None:
        with self.lock:
            entry = (self.data['journals'].get(login_id) or {}).get(key)
            return deepcopy(entry) if isinstance(entry, dict) else None

    def create_journal(self, login_id: str, key: str, entry: dict) -> bool:
        created = False

        def edit(data):
            nonlocal created
            bucket = data['journals'].setdefault(login_id, {})
            if key in bucket:
                created = False
                return
            bucket[key] = deepcopy(entry)
            created = True

        self._change(edit)
        return created

    def update_journal(self, login_id: str, key: str, entry: dict) -> None:
        def edit(data):
            bucket = data['journals'].setdefault(login_id, {})
            bucket[key] = deepcopy(entry)

        self._change(edit)

    # --- Write-ahead pending intents ---

    def _set_pending(self, login_id: str, action_key: str, detail: dict) -> None:
        if self.quit.is_set() or login_id in self.cancelled or not feature_running():
            raise CheckinError('任务已停止，未继续提交。', 'STOPPED', 409)
        entry = {'date': self.now().date().isoformat(), 'at': self.now().isoformat(), **detail}

        def edit(data):
            data['pending'].setdefault(login_id, {})[action_key] = entry

        self._change(edit)
        with self.lock:
            self.submitting.add(login_id)

    def _clear_pending(self, login_id: str, action_key: str) -> None:
        def edit(data):
            bucket = data['pending'].get(login_id)
            if isinstance(bucket, dict):
                bucket.pop(action_key, None)
                if not bucket:
                    data['pending'].pop(login_id, None)

        self._change(edit)

    def _has_pending(self, login_id: str, action_key: str) -> bool:
        today = self.now().date().isoformat()
        with self.lock:
            entry = (self.data['pending'].get(login_id) or {}).get(action_key)
            return isinstance(entry, dict) and entry.get('date') == today

    # --- Persistent V8 Shumei device profile ---

    def get_device(self, login_id: str) -> dict | None:
        with self.lock:
            profile = self.data['devices'].get(login_id)
            return deepcopy(profile) if valid_device_profile(profile) else None

    def ensure_device(self, login_id: str, *, force_refresh: bool = False) -> dict:
        if not force_refresh:
            existing = self.get_device(login_id)
            if existing is not None:
                return existing
        if not feature_running() or self.quit.is_set() or login_id in self.cancelled:
            raise CheckinError('活动已停止。', 'STOPPED', 409)
        seed = f'{login_id}:refresh:{self.now().isoformat()}' if force_refresh else login_id
        profile = self.device_generator(seed)
        if not valid_device_profile(profile):
            raise CheckinError('采集的云盘设备档案格式无效。', 'DEVICE_CAPTURE_INVALID', 502)
        self._change(lambda data: data['devices'].__setitem__(login_id, deepcopy(profile)))
        return profile

    def _store_observation(self, login_id: str, state: dict, today_signed: bool, raw_tasks: list[dict], stamp: str) -> None:
        if login_id in self.cancelled:
            return
        today = self.now().date().isoformat()
        pending_rewards = [
            {
                'recordId': row.get('recordId'),
                'cloudType': row.get('cloudType'),
                'cloudNum': row.get('cloudNum'),
                'acceptDate': row.get('acceptDate'),
                'taskId': row.get('taskId'),
            }
            for row in (state.get('receiveList') or [])
        ]
        observation = {
            'request_started': stamp,
            'queried_at': self.now().isoformat(),
            'total': state['total'],
            'sign_count': state['signCount'],
            'month_days': state['monthDays'],
            'today_signed': today_signed,
            'pending_rewards': pending_rewards,
            'raw_tasks': deepcopy(raw_tasks),
        }

        def edit(data):
            prev = data['observations'].get(login_id) or {}
            if stamp >= prev.get('request_started', ''):
                data['observations'][login_id] = observation
            # Reconcile pending intents against fresh official status
            bucket = data['pending'].get(login_id)
            if not isinstance(bucket, dict):
                return
            for key in list(bucket.keys()):
                if bucket[key].get('date') != today:
                    bucket.pop(key, None)
                    continue
                if key == 'sign' and today_signed:
                    bucket.pop(key, None)
                elif key.startswith('task:'):
                    try:
                        tid = int(key.split(':', 1)[1])
                    except ValueError:
                        continue
                    row = next((t for t in raw_tasks if t['id'] == tid), None)
                    if row and (task_done(row) or button_action(row) in CLAIM_ACTIONS):
                        bucket.pop(key, None)
                elif key.startswith('claim:'):
                    rec_key = bucket[key].get('reward_key')
                    still_pending = any(list(reward_key(r)) == rec_key for r in (state.get('receiveList') or []))
                    if not still_pending:
                        bucket.pop(key, None)
            if not bucket:
                data['pending'].pop(login_id, None)

        self._change(edit)

    def fetch_survey_questions(self) -> dict:
        if not feature_running():
            raise CheckinError('活动已停止。', 'STOPPED', 409)
        with self.survey_factory() as survey:
            return survey.public_schema(survey.questions())

    def submit_survey(self, login_id: str, answers: dict) -> dict:
        if self.quit.is_set() or not feature_running():
            raise CheckinError('活动已停止。', 'STOPPED', 409)
        known = self.accounts()
        account = next((a for a in known if a['id'] == login_id), None)
        if account is None or account['status'] != 'active':
            raise CheckinError('请选择有效的已登录共享账号。', 'ACCOUNT_MISSING', 404)
        err = validate_survey_answers(answers)
        if err:
            raise CheckinError(err, 'INVALID_SURVEY', 400)
        with self.lock:
            if login_id in self.running:
                raise CheckinError('该账号当前有云盘任务正在执行，请稍后再提交问卷。', 'BUSY', 409)
            self.running.add(login_id)
            self.cancelled.discard(login_id)
        self.executor.submit(self._run_survey, login_id, deepcopy(answers))
        return {'queued': 1, 'message': '已安排提交您填写的云盘调查问卷，并核对官方任务确认状态。'}

    def queue(self, login_id: str | None = None, kind: str = 'refresh', *, automatic: bool = False) -> dict:
        if self.quit.is_set() or not feature_running():
            raise CheckinError('活动已停止。', 'STOPPED', 409)
        if kind not in ('refresh', 'device', 'sign', 'tasks', 'all', 'task_522', 'cleanup', 'reset_share', 'exchange'):
            raise CheckinError('不支持的操作类型。', 'INVALID_OPERATION', 400)
        known = self.accounts()
        if login_id is not None and not any(a['id'] == login_id for a in known):
            raise CheckinError('请选择有效共享账号。', 'ACCOUNT_MISSING', 404)
        count = 0
        for account in known:
            key = account['id']
            if account['status'] != 'active' or (login_id is not None and key != login_id):
                continue
            with self.lock:
                if kind == 'refresh':
                    if key in self.reading:
                        self.read_again.add(key)
                        continue
                    self.reading.add(key)
                else:
                    if key in self.running:
                        continue
                    self.running.add(key)
                    self.cancelled.discard(key)
            if kind == 'refresh':
                self.read_executor.submit(self._refresh, key)
            elif kind == 'exchange':
                self.executor.submit(self._work_exchange, key, automatic)
            else:
                self.executor.submit(self._work, key, kind, automatic)
            count += 1
        messages = {
            'refresh': '已安排查询云盘 AI 豆、签到日历与任务进度。',
            'device': '已安排通过内嵌 V8 采集并保存云盘数美设备档案。',
            'sign': '已安排执行云盘每日签到并核对 AI 豆到账。',
            'tasks': '已安排执行已启用的云盘任务并领取待领 AI 豆。',
            'all': '已安排执行云盘每日签到、任务与领奖。',
            'task_522': '已安排后台执行月度 100 文件核验/上传任务。',
            'cleanup': '已安排清理早于当日/当月的历史自检文件。',
            'reset_share': '已清除今日分享尝试记录，请重新执行任务 434。',
            'exchange': '已安排云朵抢兑（先预热滑块与库存；未设商品 ID 时只列商品清单）。',
        }
        return {'queued': count, 'message': messages[kind]}

    def _refresh(self, login_id: str) -> None:
        try:
            stamp = self.now().isoformat()
            device = self.get_device(login_id)
            with self.activity_factory(login_id, device).connect() as client:
                state, signed = client.state()
                raw_tasks = client.tasks()
                self._store_observation(login_id, state, signed, raw_tasks, stamp)
        except (CheckinError, RequestException, KeyError, TypeError, ValueError) as error:
            if not isinstance(error, CheckinError):
                error = CheckinError('官方云盘数据未完整返回，请刷新核对。', 'UPSTREAM_FORMAT')
            self._record(login_id, 'error', str(error), code=error.code)
        finally:
            with self.lock:
                self.reading.discard(login_id)
                again = login_id in self.read_again
                self.read_again.discard(login_id)
            if again and not self.quit.is_set():
                self.queue(login_id, 'refresh')

    def _run_survey(self, login_id: str, answers: dict) -> None:
        try:
            if self._has_pending(login_id, 'task:118'):
                raise CheckinError('上次调查问卷提交结果待核实，未重复提交，请先刷新核对官方进度。', 'RESULT_UNCERTAIN', 409, uncertain=True)
            device = self.get_device(login_id)
            with self.activity_factory(login_id, device).connect() as client:
                state, signed = client.state()
                raw_tasks = client.tasks()
                self._store_observation(login_id, state, signed, raw_tasks, self.now().isoformat())
                task = next((t for t in raw_tasks if t['id'] == 118), None)
                if task is None:
                    raise CheckinError('当前云盘未下发调查问卷任务（118）。', 'TASK_UNAVAILABLE', 409)
                if task_done(task):
                    self._record(login_id, 'completed', '调查问卷任务（118）本周期已完成，未重复提交。')
                    return
                if button_action(task) not in CLAIM_ACTIONS:
                    with self.survey_factory() as survey:
                        questionnaire = survey.questions()
                        submission = survey.prepare(questionnaire, answers)
                        enc_code = client.survey_code()
                        self._set_pending(login_id, 'task:118', {'label': '调查问卷'})
                        uncertainty = None
                        try:
                            if task['currstep'] == 0:
                                client.task_click(118)
                            survey.submit(submission, enc_code)
                        except CheckinError as error:
                            if not error.uncertain:
                                self._clear_pending(login_id, 'task:118')
                                raise
                            uncertainty = error
                        finally:
                            with self.lock:
                                self.submitting.discard(login_id)
                        raw_tasks = self._await_task(client, 118, attempts=6)
                        state, signed = client.state()
                        self._store_observation(login_id, state, signed, raw_tasks, self.now().isoformat())
                        current = next((t for t in raw_tasks if t['id'] == 118), None)
                        if not current or (not task_done(current) and button_action(current) not in CLAIM_ACTIONS):
                            if uncertainty:
                                raise uncertainty
                            raise CheckinError('调查问卷已提交，但服务端尚未确认任务 118，请稍后刷新核对，未重复提交。', 'RESULT_UNCERTAIN', 409, uncertain=True)
                        self._clear_pending(login_id, 'task:118')
                # Claim reward if now claimable
                self._claim_all_rewards(client, login_id, state, raw_tasks)
                state, signed = client.state()
                raw_tasks = client.tasks()
                self._store_observation(login_id, state, signed, raw_tasks, self.now().isoformat())
                self._record(login_id, 'completed', f'调查问卷（118）已提交并经官方核对完成；当前 AI 豆余额 {state["total"]}。')
        except (CheckinError, RequestException, KeyError, TypeError, ValueError) as error:
            if not isinstance(error, CheckinError):
                error = CheckinError('云盘问卷执行异常，请刷新核对。', 'UPSTREAM_FORMAT')
            self._record(login_id, 'uncertain' if error.uncertain else 'error', str(error), code=error.code)
        finally:
            with self.lock:
                self.running.discard(login_id)
                self.submitting.discard(login_id)

    def _await_task(self, client, task_id: int, attempts: int = 8) -> list[dict]:
        tasks: list[dict] = []
        for idx in range(attempts):
            if self.quit.is_set() or not feature_running():
                break
            tasks = client.tasks()
            current = next((t for t in tasks if t['id'] == task_id), None)
            if current and (task_done(current) or button_action(current) in CLAIM_ACTIONS):
                return tasks
            if idx + 1 == attempts:
                break
            if self.wait_fn(2.5):
                break
        return tasks

    def _register_task(self, client, task: dict) -> None:
        if task.get('currstep', 0) != 0:
            return
        try:
            client.task_click(task['id'])
        except CheckinError as error:
            if not error.uncertain:
                raise
            current = next((row for row in client.tasks() if row['id'] == task['id']), None)
            if not current or (current['currstep'] == 0 and not task_done(current) and button_action(current) not in CLAIM_ACTIONS):
                raise

    def _do_sign(self, client, login_id: str, state: dict, signed: bool) -> tuple[dict, bool, int]:
        if signed:
            self._clear_pending(login_id, 'sign')
            return state, True, 0
        if self._has_pending(login_id, 'sign'):
            raise CheckinError('今日已有待核实的云盘签到记录，未重复签到，请稍后刷新核对。', 'RESULT_UNCERTAIN', 409, uncertain=True)
        device = self.ensure_device(login_id)
        client.set_device(device)
        before_total = state['total']
        self._set_pending(login_id, 'sign', {'before_total': before_total})
        result = None
        uncertainty = None
        try:
            try:
                result = client.start_sign()
            except CheckinError as error:
                if error.code == 'DEVICE_REJECTED':
                    # Bounded single refresh of Shumei device profile on explicit server device rejection
                    self._record(login_id, 'running', '服务端要求刷新设备档案，正在通过内嵌 V8 重新采集一次…')
                    fresh = self.ensure_device(login_id, force_refresh=True)
                    client.set_device(fresh)
                    result = client.start_sign()
                elif error.uncertain:
                    uncertainty = error
                else:
                    self._clear_pending(login_id, 'sign')
                    raise
        finally:
            with self.lock:
                self.submitting.discard(login_id)

        after_state, after_signed = client.state()
        if not after_signed:
            if uncertainty is not None:
                raise uncertainty
            self._clear_pending(login_id, 'sign')
            raise CheckinError('云盘签到后未确认今日已签，请在 App 核对状态，未重复请求。', 'VERIFY_MISMATCH', 409)
        self._clear_pending(login_id, 'sign')
        gain = max(0, after_state['total'] - before_total)
        if result is not None and not result.get('todaySignIn') and result.get('signInPoints'):
            expected = valid_non_negative_int(result['signInPoints'], '云盘签到 AI 豆')
            if gain < expected:
                raise CheckinError('云盘签到 AI 豆尚未确认到账，请在 App 核对，未重复请求。', 'VERIFY_MISMATCH', 409)
            gain = expected
        return after_state, True, gain

    def _claim_all_rewards(self, client, login_id: str, state: dict, raw_tasks: list[dict]) -> tuple[dict, list[dict], int, list[str]]:
        failures: list[str] = []
        total_gain = 0
        # 1. Click-claimable tasks (`receiveCloud` / `receive`)
        for task in list(raw_tasks):
            current = next((t for t in raw_tasks if t['id'] == task['id']), None)
            if not current or button_action(current) not in ('receiveCloud', 'receive'):
                continue
            key = f'task_claim:{current["id"]}'
            if self._has_pending(login_id, key):
                failures.append(f'任务 {current["id"]} 领奖待核实')
                continue
            before = state['total']
            self._set_pending(login_id, key, {'task_id': current['id']})
            uncertainty = None
            res = None
            try:
                res = client.task_click(current['id'])
            except CheckinError as error:
                if error.uncertain:
                    uncertainty = error
                else:
                    self._clear_pending(login_id, key)
                    failures.append(f'任务 {current["id"]} 领奖：{error}')
                    continue
            finally:
                with self.lock:
                    self.submitting.discard(login_id)
            after_state, _ = client.state()
            raw_tasks = client.tasks()
            updated = next((t for t in raw_tasks if t['id'] == current['id']), None)
            gain = max(0, after_state['total'] - before)
            if updated and task_done(updated):
                self._clear_pending(login_id, key)
                state = after_state
                total_gain += gain
            else:
                if uncertainty is None:
                    self._clear_pending(login_id, key)
                failures.append(f'任务 {current["id"]} 领奖未确认')

        # 2. receiveList + receiveTaskAiDou rewards (`receiveTaskExpansion` / `receiveV3`)
        candidates: dict[tuple, tuple[dict, int | None]] = {}
        for rec in state.get('receiveList') or []:
            if rec.get('cloudType') in (0, 1, 3):
                candidates[reward_key(rec)] = (dict(rec), rec.get('taskId'))
        for task in raw_tasks:
            if button_action(task) == 'receiveTaskAiDou':
                rec = {
                    'recordId': task.get('cloudId'),
                    'cloudType': task.get('cloudType'),
                    'cloudNum': task.get('cloudNum'),
                }
                rk = reward_key(rec)
                prev_rec = candidates.get(rk, ({}, None))[0]
                merged = {**prev_rec, **{k: v for k, v in rec.items() if v is not None}}
                candidates[rk] = (merged, task['id'])

        for rk, (rec, tid) in candidates.items():
            cloud_type = rec.get('cloudType')
            if cloud_type not in (0, 1, 3):
                continue
            if cloud_type in (0, 3) and not client.device_id:
                try:
                    client.set_device(self.ensure_device(login_id))
                except CheckinError as error:
                    failures.append(f'领奖采集设备档案失败：{error}')
                    continue
            claim_key = f'claim:{rk[0]}:{rk[1]}'
            if self._has_pending(login_id, claim_key):
                failures.append(f'奖励 {rk[1]} 待核实')
                continue
            before = state['total']
            self._set_pending(login_id, claim_key, {'reward_key': list(rk)})
            uncertainty = None
            try:
                try:
                    client.receive(rec)
                except CheckinError as error:
                    if error.code == 'DEVICE_REJECTED' and cloud_type in (0, 3):
                        client.set_device(self.ensure_device(login_id, force_refresh=True))
                        client.receive(rec)
                    elif error.uncertain:
                        uncertainty = error
                    else:
                        self._clear_pending(login_id, claim_key)
                        failures.append(f'待领奖励：{error}')
                        continue
            finally:
                with self.lock:
                    self.submitting.discard(login_id)
            after_state, _ = client.state()
            still_pending = any(reward_key(r) == rk for r in (after_state.get('receiveList') or []))
            gain = max(0, after_state['total'] - before)
            if not still_pending:
                self._clear_pending(login_id, claim_key)
                state = after_state
                total_gain += gain
                if tid is not None:
                    raw_tasks = client.tasks()
            else:
                if uncertainty is None:
                    self._clear_pending(login_id, claim_key)
                failures.append(f'待领奖励 {rk[1]} 领取后未确认移出')

        return state, raw_tasks, total_gain, failures

    def _run_task_suite(self, client, login_id: str, state: dict, raw_tasks: list[dict], *, cfg: dict, only_522: bool = False) -> tuple[dict, list[dict], list[str], int]:
        failures: list[str] = []
        completed_now = 0
        today = self.now().date().isoformat()

        def make_file_client():
            return self.file_factory(
                login_id,
                client.user_agent,
                lambda msg: self._record(login_id, 'running', msg),
                lambda day: self.load_journal(login_id, f'share:{day}'),
                lambda day, entry: self.create_journal(login_id, f'share:{day}', entry),
                lambda day, entry: self.update_journal(login_id, f'share:{day}', entry),
                lambda: self.quit.is_set() or login_id in self.cancelled,
            )

        def make_ai_client():
            return self.ai_factory(
                login_id,
                lambda msg: self._record(login_id, 'running', msg),
                lambda tid, period: self.load_journal(login_id, f'ai:{tid}:{period}'),
                lambda tid, period, entry: self.create_journal(login_id, f'ai:{tid}:{period}', entry),
                lambda tid, period, entry: self.update_journal(login_id, f'ai:{tid}:{period}', entry),
            )

        # Task 522 (monthly 100-file upload)
        if only_522 or cfg['enable_task_522']:
            t522 = next((t for t in raw_tasks if t['id'] == 522 and not task_done(t) and button_action(t) not in CLAIM_ACTIONS), None)
            if t522:
                try:
                    self._record(login_id, 'running', '开始检查/上传月度 100 个云盘校验文件（任务 522）…')
                    with make_file_client().connect() as fclient:
                        inv = fclient.month_check_file_inventory()
                        if inv['missing_count'] > 0:
                            self._register_task(client, t522)
                            res = fclient.upload_month_check_files()
                        else:
                            res = fclient.verify_month_check_files()
                    if res['created_count'] and client.device_id:
                        client.initialize_tasks()
                    raw_tasks = self._await_task(client, 522)
                    state, _ = client.state()
                    cur = next((t for t in raw_tasks if t['id'] == 522), None)
                    if cur and (task_done(cur) or button_action(cur) in CLAIM_ACTIONS):
                        completed_now += 1
                    else:
                        failures.append('任务 522（月度 100 文件）：文件已核验，服务端暂未确认')
                except CheckinError as error:
                    failures.append(f'任务 522：{error}')
            if only_522:
                return state, raw_tasks, failures, completed_now

        # Task 106 (daily check file upload)
        t106 = next((t for t in raw_tasks if t['id'] == 106 and not task_done(t) and button_action(t) not in CLAIM_ACTIONS), None)
        if t106:
            try:
                self._register_task(client, t106)
                with make_file_client().connect() as fclient:
                    fclient.upload_check_file()
                if client.device_id:
                    client.initialize_tasks()
                raw_tasks = self._await_task(client, 106)
                state, _ = client.state()
                cur = next((t for t in raw_tasks if t['id'] == 106), None)
                if cur and (task_done(cur) or button_action(cur) in CLAIM_ACTIONS):
                    completed_now += 1
                else:
                    failures.append('任务 106（每日上传）：文件已核验，服务端暂未确认')
            except CheckinError as error:
                failures.append(f'任务 106：{error}')

        # Task 434 (monthly 7-day share)
        t434 = next((t for t in raw_tasks if t['id'] == 434 and not task_done(t) and button_action(t) not in CLAIM_ACTIONS), None)
        if t434:
            try:
                with make_file_client().connect() as fclient:
                    share_res = fclient.share_today_check_file(before_create=lambda: self._register_task(client, t434))
                raw_tasks = self._await_task(client, 434, attempts=3) if share_res['created'] else client.tasks()
                state, _ = client.state()
                cur = next((t for t in raw_tasks if t['id'] == 434), None)
                if cur and (task_done(cur) or button_action(cur) in CLAIM_ACTIONS):
                    completed_now += 1
                elif share_res['created']:
                    self._record(login_id, 'completed', '任务 434：今日文件分享已核验保存（月任务需累计 7 天）。')
            except CheckinError as error:
                failures.append(f'任务 434：{error}')

        # Tasks 609 (AI chat) & 547 (public knowledge base join)
        ai_candidates = [
            (tid, label)
            for tid, label in ((609, 'AI 助手对话'), (547, '加入公开知识库'))
            if any(t['id'] == tid and not task_done(t) and button_action(t) not in CLAIM_ACTIONS for t in raw_tasks)
        ]
        if ai_candidates:
            try:
                with make_ai_client().connect() as aiclient:
                    for tid, label in ai_candidates:
                        task = next((t for t in raw_tasks if t['id'] == tid and not task_done(t) and button_action(t) not in CLAIM_ACTIONS), None)
                        if not task:
                            continue
                        try:
                            if tid == 609:
                                res = aiclient.chat_check(task, before_send=lambda t=task: self._register_task(client, t))
                            else:
                                res = aiclient.join_check(task, before_join=lambda t=task: self._register_task(client, t))
                            raw_tasks = self._await_task(client, tid, attempts=6) if res['created'] else client.tasks()
                            state, _ = client.state()
                            cur = next((t for t in raw_tasks if t['id'] == tid), None)
                            if cur and (task_done(cur) or button_action(cur) in CLAIM_ACTIONS):
                                completed_now += 1
                            else:
                                failures.append(f'任务 {tid}（{label}）：业务已核验，服务端暂未确认')
                        except CloudTaskUnavailable as error:
                            self._record(login_id, 'skipped', f'任务 {tid}（{label}）：{error}')
                        except CheckinError as error:
                            failures.append(f'任务 {tid}（{label}）：{error}')
            except CheckinError as error:
                failures.append(f'云盘 AI 助手登录：{error}')

        # Tasks 409 & 619 (isolated fixed-entry login)
        for tid in (409, 619):
            fixed = next((t for t in raw_tasks if t['id'] == tid and not task_done(t) and button_action(t) not in CLAIM_ACTIONS), None)
            if not fixed:
                continue
            try:
                self._register_task(client, fixed)
                client.visit_fixed_entry(tid)
                raw_tasks = client.tasks()
                state, _ = client.state()
                cur = next((t for t in raw_tasks if t['id'] == tid), None)
                if cur and cur['currstep'] == 1 and not task_done(cur) and button_action(cur) not in CLAIM_ACTIONS:
                    client.task_click(tid, 'task2')
                    raw_tasks = client.tasks()
                    state, _ = client.state()
                cur = next((t for t in raw_tasks if t['id'] == tid), None)
                if not cur or (not task_done(cur) and button_action(cur) not in CLAIM_ACTIONS):
                    raw_tasks = self._await_task(client, tid)
                    state, _ = client.state()
                    cur = next((t for t in raw_tasks if t['id'] == tid), None)
                if cur and (task_done(cur) or button_action(cur) in CLAIM_ACTIONS):
                    completed_now += 1
                else:
                    failures.append(f'入口任务 {tid}：已访问入口，服务端暂未确认')
            except CheckinError as error:
                failures.append(f'入口任务 {tid}：{error}')

        # Task 607 (next-month reservation)
        t607 = next((t for t in raw_tasks if t['id'] == 607 and not task_done(t) and button_action(t) == 'pop'), None)
        if t607 and 'reservationstep' in (t607.get('stepTypeSet') or ()):
            if not self._has_pending(login_id, 'task:607'):
                self._set_pending(login_id, 'task:607', {'label': '下月预约'})
                uncertainty = None
                try:
                    client.task_click(607)
                except CheckinError as error:
                    if error.uncertain:
                        uncertainty = error
                    else:
                        self._clear_pending(login_id, 'task:607')
                        failures.append(f'任务 607（下月预约）：{error}')
                        t607 = None
                finally:
                    with self.lock:
                        self.submitting.discard(login_id)
                if t607 is not None:
                    raw_tasks = client.tasks()
                    state, _ = client.state()
                    cur = next((t for t in raw_tasks if t['id'] == 607), None)
                    if cur and task_done(cur):
                        self._clear_pending(login_id, 'task:607')
                        completed_now += 1
                    else:
                        if uncertainty is None:
                            self._clear_pending(login_id, 'task:607')
                        failures.append('任务 607（下月预约）：服务端暂未确认')

        # Task 319 (小云互动礼 · 戳一戳，可点多次)
        t319 = next((t for t in raw_tasks if t['id'] == 319 and not task_done(t)), None)
        if t319:
            clicked = 0
            try:
                for _ in range(15):
                    try:
                        client.task_click(319)
                    except CheckinError:
                        break
                    clicked += 1
                    time.sleep(0.2)
                raw_tasks = client.tasks()
                state, _ = client.state()
                cur = next((t for t in raw_tasks if t['id'] == 319), None)
                if cur and (task_done(cur) or button_action(cur) in CLAIM_ACTIONS):
                    completed_now += 1
                self._record(login_id, 'completed', f'任务 319（小云互动礼）：已戳一戳 {clicked} 次。')
            except Exception as error:
                failures.append(f'任务 319（小云互动礼）：{_detail(error)}')

        # 139 邮箱月度任务（newsign_139mail）
        email_clicked = 0
        if hasattr(client, 'email_month_tasks'):
            try:
                email_clicked = client.email_month_tasks()
                if email_clicked:
                    self._record(login_id, 'completed', f'139 邮箱月度任务：已点击 {email_clicked} 项。')
            except Exception as error:
                failures.append(f'139 邮箱月度任务：{_detail(error)}')

        # 签到附属奖励：连续备份奖励 / 复活卡 / 签到翻倍（来自 ydyp.js）
        for method_name, label in (
            ('backup_gift', '连续备份奖励'),
            ('revival_reward', '复活卡'),
            ('multiple_clouds', '签到翻倍'),
        ):
            if not hasattr(client, method_name):
                continue
            try:
                message = getattr(client, method_name)()
                if message:
                    self._record(login_id, 'completed', message)
            except Exception as error:
                failures.append(f'{label}：{_detail(error)}')

        # 许愿赢好礼（国家活动页 ycloud/makewish）
        if hasattr(client, 'make_wish'):
            try:
                self._record(login_id, 'completed', client.make_wish())
            except Exception as error:
                failures.append(f'许愿赢好礼：{_detail(error)}')

        # 算力大作战（含任务动作：上传照片 / 分享 / 邀请 / 备份 / AI 对话 / 抽奖）
        if hasattr(client, 'tokenpk_run'):
            def upload_photo():
                with make_file_client().connect() as fclient:
                    return fclient.upload_task_photo()

            def share_file():
                with make_file_client().connect() as fclient:
                    return fclient.share_task_file()

            def ai_chat():
                with make_ai_client().connect() as aiclient:
                    return aiclient.quick_chat()

            try:
                self._record(
                    login_id,
                    'completed',
                    client.tokenpk_run({'upload_photo': upload_photo, 'share_file': share_file, 'ai_chat': ai_chat}),
                )
            except Exception as error:
                failures.append(f'算力大作战：{_detail(error)}')
            if hasattr(client, 'tokenpk_prizes'):
                try:
                    prize_status = client.tokenpk_prizes()
                    if prize_status:
                        self._record(login_id, 'completed', prize_status)
                except Exception as error:
                    failures.append(f'算力大作战奖品：{_detail(error)}')

        # 算力大作战好友助力（每月一次，成功才记 journal）
        if hasattr(client, 'tokenpk_assist'):
            month = today.replace('-', '')[:6]
            assist_key = f'tokenpk-assist:{month}'
            if self.load_journal(login_id, assist_key) is None:
                try:
                    message = client.tokenpk_assist()
                    self.create_journal(login_id, assist_key, {'month': month, 'state': 'done'})
                    self._record(login_id, 'completed', message)
                except Exception as error:
                    failures.append(f'算力大作战助力：{_detail(error)}')

        # 红包派对（cpactiv.buy.139.com，登录用云盘换票 sourceId=001216）
        if self.red_packet_factory is not None and hasattr(client, 'spec_token'):
            try:
                with self.red_packet_factory(
                    login_id, client.user_agent, lambda: client.spec_token('001216')
                ).connect() as red_packet:
                    for red_state, red_message in red_packet.run():
                        self._record(login_id, red_state, red_message)
            except Exception as error:
                failures.append(f'红包派对：{_detail(error)}')

        # Tasks 604 (cloud library) & 620 (StarDay H5, only if enabled & not suppressed today)
        for tid in sorted(H5_TASK_IDS):
            if tid == 620 and (not cfg['enable_task_620'] or self.data['task_620_suppressed'].get(login_id) == today):
                continue
            h5_task = next((t for t in raw_tasks if t['id'] == tid and not task_done(t) and button_action(t) not in CLAIM_ACTIONS), None)
            if not h5_task:
                continue
            try:
                self._register_task(client, h5_task)
                client.open_task_page(h5_task)
                raw_tasks = self._await_task(client, tid)
                state, _ = client.state()
                cur = next((t for t in raw_tasks if t['id'] == tid), None)
                if cur and (task_done(cur) or button_action(cur) in CLAIM_ACTIONS):
                    completed_now += 1
                else:
                    failures.append(f'H5 任务 {tid}：官方入口已响应，服务端暂未确认')
            except CheckinError as error:
                if tid == 620 and (error.status == 429 or error.code == 'RATE_LIMITED'):
                    self._change(lambda data: data['task_620_suppressed'].__setitem__(login_id, today))
                failures.append(f'H5 任务 {tid}：{error}')

        # 通用点击型任务（stepTypeSet 含 click 且 currstep=0）：用 key=task 点击，和旧脚本一致
        clicked_ids: list[int] = []
        for task in raw_tasks:
            tid = task.get('id')
            if tid in AUTOMATED_TASK_IDS or tid in CLOUD_DEPENDENCY_EXCLUSIONS:
                continue
            if task_done(task) or button_action(task) in CLAIM_ACTIONS:
                continue
            if 'click' not in (task.get('stepTypeSet') or ()) or task.get('currstep', 0) != 0:
                continue
            name = task_name(task)
            if re.search(r'邀请|好友助力|实际充值|充值满|消费满|购买会员|开通会员', name) and not re.search(r'浏览|查询|了解', name):
                continue
            try:
                self._register_task(client, task)
                clicked_ids.append(tid)
            except CheckinError as error:
                failures.append(f'点击任务 {tid}（{name}）：{error}')
        if clicked_ids:
            if client.device_id:
                client.initialize_tasks()
            raw_tasks = self._await_clicked(client, clicked_ids)
            state, _ = client.state()
            confirmed = sum(
                1 for t in raw_tasks
                if t['id'] in clicked_ids and (task_done(t) or button_action(t) in CLAIM_ACTIONS)
            )
            completed_now += confirmed
            self._record(
                login_id, 'completed',
                f'点击型任务：共点击 {len(clicked_ids)} 项，服务端确认 {confirmed} 项。',
            )

        undone = [t for t in raw_tasks if not task_done(t) and button_action(t) not in CLAIM_ACTIONS]
        if undone:
            names = '、'.join(f"{t['id']} {task_name(t)[:16]}" for t in undone[:12])
            more = ' …' if len(undone) > 12 else ''
            self._record(login_id, 'completed', f'未完成任务 {len(undone)} 项：{names}{more}')

        return state, raw_tasks, failures, completed_now

    def _await_clicked(self, client, ids: list[int], attempts: int = 3) -> list[dict]:
        tasks: list[dict] = []
        for idx in range(attempts):
            tasks = client.tasks()
            pending = [
                t for t in tasks
                if t['id'] in ids and not task_done(t) and button_action(t) not in CLAIM_ACTIONS
            ]
            if not pending or idx + 1 == attempts:
                break
            if self.wait_fn(1.5):
                break
        return tasks

    def _exchange_prizes_for(self, login_id: str, cfg: dict | None = None) -> list[int]:
        overrides = self.data.get('exchange_targets', {}).get(login_id)
        raw = overrides if overrides else (cfg or _normalize_settings(self.data.get('settings'))).get('exchange_prizes', '')
        if isinstance(raw, list):
            return [int(p) for p in raw if str(p).isdigit()]
        return [int(p) for p in str(raw or '').split(',') if str(p).strip().isdigit()]

    def set_exchange_targets(self, login_id: str, prizes, auto: bool | None = None) -> dict:
        """按账号保存抢兑商品 ID（最多 10 个，空列表 = 只查商品清单）；auto 同时改全局自动预热开关。"""
        if not isinstance(prizes, list) or len(prizes) > 10 or any(not str(p).strip().isdigit() for p in prizes):
            raise CheckinError('请选择最多 10 个商品后再保存。', 'INVALID_OPERATION', 400)
        if not any(a['id'] == login_id for a in self.accounts()):
            raise CheckinError('请选择有效共享账号。', 'ACCOUNT_MISSING', 404)
        cleaned = [str(int(p)) for p in prizes]

        def edit(data):
            data['exchange_targets'][login_id] = cleaned
            if isinstance(auto, bool):
                data['settings']['exchange_auto'] = auto

        self._change(edit)
        return {'message': '已保存该账号的抢兑商品：' + ('、'.join(cleaned) or '（空，仅查清单）'), 'prizes': cleaned}

    def exchange_products(self, login_id: str) -> dict:
        """拉官方云朵兑换商品清单（给页面选择用）。"""
        if self.load_error:
            raise CheckinError(self.load_error, 'STORAGE_ERROR', 500)
        if not any(a['id'] == login_id for a in self.accounts()):
            raise CheckinError('请选择有效共享账号。', 'ACCOUNT_MISSING', 404)
        device = self.get_device(login_id)
        with self.activity_factory(login_id, device).connect() as client:
            items = client.exchange_list()
        items.sort(key=lambda it: (-it['remain'], str(it['prizeId'])))
        return {
            'items': items,
            'in_stock': sum(1 for it in items if it['remain'] > 0),
            'selected': self._exchange_prizes_for(login_id),
        }

    def _exchange_one(self, client, login_id: str, item: dict, warmed_offset: int | None) -> bool:
        label = item['prizeName'] or str(item['prizeId'])
        offset = warmed_offset
        for attempt in range(1, 5):
            if offset is None:
                try:
                    slide = client.exchange_slide()
                    offset = slide_offset(slide['puzzle'], slide['picture'])
                except CheckinError as error:
                    self._record(login_id, 'warning', f'抢兑 {label}：获取滑块失败（{error}）')
                    offset = None
                if offset is None:
                    self.wait_fn(0.9)
                    continue
            use = max(0, offset + random.randint(-2, 2))
            data = client.exchange_prize(item['prizeId'], use)
            if data.get('code') == 0:
                prize = (data.get('result') or {}).get('prizeName') if isinstance(data.get('result'), dict) else ''
                self._record(login_id, 'completed', f'云朵抢兑成功：{prize or label}')
                return True
            msg = str(data.get('msg') or data.get('message') or '接口未确认')
            self._record(login_id, 'warning', f'抢兑 {label} 失败（第 {attempt}/4 次，offset={use}）：{msg}')
            if not re.search(r'验证|滑块|puzzle', msg, re.I):
                return False
            offset = None
            self.wait_fn(0.9)
        self._record(login_id, 'error', f'抢兑 {label} 放弃：连续 4 次未通过')
        return False

    def _work_exchange(self, login_id: str, automatic: bool = False) -> None:
        """云朵商品抢兑（接口与流程来自 ydyp.js）：查库存 → 预热滑块 → 等到整点 → exchangeV3。"""
        cfg = _normalize_settings(self.data.get('settings'))
        prize_ids = self._exchange_prizes_for(login_id, cfg)
        try:
            device = self.get_device(login_id)
            with self.activity_factory(login_id, device).connect() as client:
                items = client.exchange_list()
                in_stock = [it for it in items if it['remain'] > 0]
                if not prize_ids:
                    def describe(it):
                        bits = [f"{it['prizeName']}"]
                        if it.get('cost'):
                            bits.append(f"{it['cost']}豆")
                        bits.append(f"余{it['remain']}")
                        if it.get('nextTime'):
                            bits.append(f"{it['nextTime']}开抢")
                        return f"{it['prizeId']} " + '/'.join(bits)

                    listing = '、'.join(describe(it) for it in in_stock[:10])
                    self._record(
                        login_id,
                        'completed',
                        f"云朵兑换商品共 {len(items)} 个，有库存 {len(in_stock)} 个：{listing or '无'}"
                        "（在「云朵抢兑 / 查商品」里勾选即可）。",
                    )
                    return

                target_ids = set(prize_ids)
                targets = [it for it in items if int(it['prizeId']) in target_ids]
                missing = target_ids - {int(it['prizeId']) for it in targets}
                if missing:
                    self._record(login_id, 'warning', f"抢兑商品不在当前列表：{','.join(str(m) for m in sorted(missing))}")
                if not targets:
                    return

                warmed_offset = None
                try:
                    slide = client.exchange_slide()
                    warmed_offset = slide_offset(slide['puzzle'], slide['picture'])
                    if warmed_offset is not None:
                        self._record(login_id, 'running', f'抢兑预热：滑块已识别 offset={warmed_offset}。')
                    else:
                        self._record(login_id, 'running', '抢兑预热：滑块识别失败，整点后重试。')
                except CheckinError as error:
                    self._record(login_id, 'running', f'抢兑预热：获取滑块失败（{error}），整点后重试。')

                slot = _next_exchange_slot(self.now())
                wait_seconds = (slot - self.now()).total_seconds()
                if 0 < wait_seconds <= EXCHANGE_PREHEAT_SECONDS:
                    self.wait_fn(wait_seconds)

                exchanged = 0
                skipped: list[str] = []
                for item in targets:
                    if item['remain'] <= 0:
                        skipped.append(f"{item['prizeName']}(已抢光)")
                        continue
                    if self._exchange_one(client, login_id, item, warmed_offset):
                        exchanged += 1
                    self.wait_fn(random.uniform(2.0, 4.0))
                summary = f'云朵抢兑完成：成功 {exchanged} 个'
                if skipped:
                    summary += '，跳过 ' + '、'.join(skipped)
                self._record(login_id, 'completed' if exchanged else 'warning', summary)
        except Exception as error:
            self._record(login_id, 'error', f'云朵抢兑异常：{_detail(error)}', code='UNEXPECTED')
        finally:
            with self.lock:
                self.running.discard(login_id)
                self.submitting.discard(login_id)

    def _work(self, login_id: str, kind: str, automatic: bool) -> None:
        today = self.now().date().isoformat()
        cfg = _normalize_settings(self.data.get('settings'))
        try:
            if automatic:
                # 错开多账号同时开跑的时间，降低批量请求特征
                self.wait_fn(random.uniform(2.0, 6.0))
            if kind == 'reset_share':
                day = today.replace('-', '')
                def drop_journal(data):
                    bucket = data['journals'].setdefault(login_id, {})
                    bucket.pop(f'share:{day}', None)
                self._change(drop_journal)
                self._record(login_id, 'completed', f'已清除 {day} 的分享尝试记录，可再次执行任务 434。')
                return

            if kind == 'device':
                self._record(login_id, 'running', '正在通过内嵌 V8 运行数美 SDK 采集云盘设备档案…')
                profile = self.ensure_device(login_id, force_refresh=True)
                self._record(login_id, 'completed', f'云盘数美设备档案已采集并加密保存（{profile["deviceId"][:8]}…）。')
                return

            if kind == 'cleanup':
                device = self.get_device(login_id)
                ua = device['userAgent'] if device else ''
                with self.file_factory(
                    login_id,
                    ua,
                    lambda msg: self._record(login_id, 'running', msg),
                    lambda day: self.load_journal(login_id, f'share:{day}'),
                    lambda day, entry: self.create_journal(login_id, f'share:{day}', entry),
                    lambda day, entry: self.update_journal(login_id, f'share:{day}', entry),
                    lambda: self.quit.is_set() or login_id in self.cancelled,
                ).connect() as fclient:
                    res = fclient.cleanup_expired_check_files()
                if res['cleaned']:
                    self._record(login_id, 'completed', f'已将 {res["cleaned"]} 个过期自检文件/目录移入回收站（未触碰当日/当月及任何用户文件）。')
                else:
                    self._record(login_id, 'completed', '检查完成：当前没有需要清理的过期自检文件。')
                return

            device = self.get_device(login_id)
            with self.activity_factory(login_id, device).connect() as client:
                stamp = self.now().isoformat()
                state, signed = client.state()
                raw_tasks = client.tasks()
                self._store_observation(login_id, state, signed, raw_tasks, stamp)

                sign_gain = 0
                task_failures: list[str] = []
                claim_failures: list[str] = []
                claim_gain = 0
                completed_now = 0

                if kind in ('sign', 'all'):
                    if not signed:
                        state, signed, sign_gain = self._do_sign(client, login_id, state, signed)
                        raw_tasks = client.tasks()
                        self._store_observation(login_id, state, signed, raw_tasks, self.now().isoformat())
                    elif kind == 'sign':
                        self._record(login_id, 'completed', f'今日已完成云盘签到（累计 {state["signCount"]} 天），当前 AI 豆余额 {state["total"]}。')
                        return

                if kind in ('tasks', 'all', 'task_522'):
                    state, raw_tasks, task_failures, completed_now = self._run_task_suite(
                        client,
                        login_id,
                        state,
                        raw_tasks,
                        cfg=cfg,
                        only_522=(kind == 'task_522'),
                    )
                    state, raw_tasks, claim_gain, claim_failures = self._claim_all_rewards(client, login_id, state, raw_tasks)
                    state, signed = client.state()
                    raw_tasks = client.tasks()
                    self._store_observation(login_id, state, signed, raw_tasks, self.now().isoformat())

                all_failures = task_failures + claim_failures
                total_gain = sign_gain + claim_gain
                summary = f'云盘任务完成：签到{"已签" if signed else "未签"}，本次推进 {completed_now} 项，AI 豆 +{total_gain}，余额 {state["total"]}。'
                if all_failures:
                    summary += f' 部分未完成（{"；".join(all_failures[:3])}）。'
                self._record(login_id, 'completed' if not all_failures else 'warning', summary)

                # 风控拦截（官方 msg 带「风控」）：今天不再 15 分钟循环重试，并刷新一次设备档案供下次使用
                risk_blocked = any('风控' in str(item) for item in all_failures)
                if risk_blocked:
                    try:
                        self.ensure_device(login_id, force_refresh=True)
                        self._record(login_id, 'running', '官方风控拦截：已刷新数美设备档案供下次使用，今天不再自动重试。')
                    except Exception as error:
                        self._record(login_id, 'running', f'官方风控拦截：刷新设备档案失败（{_detail(error)}），今天不再自动重试。')

                if automatic:
                    # Complete for today once signed and no recoverable failure remains, risk-blocked, or retries exhausted
                    prev = self.data['automatic'].get(login_id, {})
                    failures_count = prev.get('failures', 0) + (1 if all_failures else 0) if prev.get('date') == today else (1 if all_failures else 0)
                    done_today = (signed and not all_failures) or failures_count >= 3 or risk_blocked
                    self._change(
                        lambda data: data['automatic'].__setitem__(
                            login_id,
                            {
                                'date': today,
                                'complete': done_today,
                                'failures': failures_count,
                                'code': 'PARTIAL' if all_failures else 'OK',
                                'retry_at': (self.now() + timedelta(minutes=15)).isoformat(),
                            },
                        )
                    )
        except (CheckinError, RequestException, KeyError, TypeError, ValueError) as error:
            if not isinstance(error, CheckinError):
                error = CheckinError('官方云盘数据未完整返回，请刷新核对。', 'UPSTREAM_FORMAT')
            self._record(login_id, 'uncertain' if error.uncertain else 'error', str(error), code=error.code)
            if automatic:
                prev = self.data['automatic'].get(login_id, {})
                failures = prev.get('failures', 0) + 1 if prev.get('date') == today else 1
                daily_stop = (
                    error.status in {401, 403, 429}
                    or error.code in {'ACCOUNT_MISMATCH', 'RATE_LIMITED'}
                    or any(text in str(error) for text in ('不符合', '不满足', '无资格', '频繁', '限流'))
                    or failures >= 3
                )
                self._change(
                    lambda data: data['automatic'].__setitem__(
                        login_id,
                        {
                            'date': today,
                            'complete': daily_stop,
                            'failures': failures,
                            'code': error.code,
                            'retry_at': (self.now() + timedelta(minutes=10)).isoformat(),
                        },
                    )
                )
        except Exception as error:
            self._record(login_id, 'error', '云盘任务执行异常：' + _detail(error), code='UNEXPECTED')
        finally:
            with self.lock:
                self.running.discard(login_id)
                self.submitting.discard(login_id)

    def tick(self) -> None:
        if self.quit.is_set() or self.load_error or not feature_running():
            return
        now = self.now()
        cfg = _normalize_settings(self.data.get('settings'))
        if not cfg.get('enabled'):
            return
        start_at = _parse_hms(now, cfg['run_time'])
        if now < start_at:
            return
        today = now.date().isoformat()
        for account in self.accounts():
            if account['status'] != 'active':
                continue
            lid = account['id']
            auto_state = self.data['automatic'].get(lid, {})
            if auto_state.get('date') == today:
                if auto_state.get('complete'):
                    continue
                retry_at = auto_state.get('retry_at')
                if retry_at and now < datetime.fromisoformat(retry_at):
                    continue
            self.queue(lid, 'all', automatic=True)

        # 云朵抢兑预热：整点（0/10/16）前 3 分钟内自动查库存 + 识别滑块，整点一发
        if cfg.get('exchange_auto'):
            slot = _next_exchange_slot(now)
            if 0 <= (slot - now).total_seconds() <= EXCHANGE_PREHEAT_SECONDS:
                key = f'exchange-preheat:{slot:%Y%m%d%H}'
                for account in self.accounts():
                    if account['status'] != 'active':
                        continue
                    lid = account['id']
                    if not self._exchange_prizes_for(lid, cfg):
                        continue
                    if not self.create_journal(lid, key, {'slot': slot.isoformat()}):
                        continue
                    self.queue(lid, 'exchange', automatic=True)

    def login_restored(self, login_id: str) -> None:
        with self.lock:
            if login_id in self.reading:
                self.read_again.add(login_id)

        def edit(data):
            old = data['automatic'].get(login_id)
            if old and old.get('code') in LOGIN_RETRY_CODES:
                data['automatic'].pop(login_id, None)

        self._change(edit)
        self.tick()

    def busy_login(self, login_id: str) -> bool:
        with self.lock:
            return login_id in self.submitting

    def forget(self, login_id: str) -> None:
        with self.lock:
            self.cancelled.add(login_id)

        def edit(data):
            for field in ('devices', 'observations', 'records', 'pending', 'journals', 'automatic', 'task_620_suppressed', 'exchange_targets'):
                data[field].pop(login_id, None)

        self._change(edit)
        if self.credential_cache is not None:
            for scope in CREDENTIAL_SCOPES:
                self.credential_cache.forget(login_id, scope=scope)

    def start(self) -> None:
        if self.thread is not None:
            return

        def loop():
            while not self.quit.is_set():
                try:
                    self.tick()
                except Exception as error:
                    self.warning = str(error)
                self.quit.wait(5)

        self.thread = Thread(target=loop, name=SCOPE + '-timer', daemon=True)
        self.thread.start()

    def shutdown(self, wait: bool = True) -> None:
        self.quit.set()
        if self.thread is not None and wait:
            self.thread.join(2)
        shutdown_regular_executor(self.executor, owns_executor=self._owns_executor, wait=wait, cancel_futures=True)
        shutdown_regular_executor(self.read_executor, owns_executor=self._owns_read_executor, wait=wait, cancel_futures=True)
