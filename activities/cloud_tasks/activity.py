"""China Mobile Cloud Drive activity protocol client (`m.mcloud.139.com`, scope `cloud:activity`).

Reuses `cloud:activity` CredentialCache scope (`sourceId=1389`, JWT `exp` aware), isolates
fixed-entry tasks 409/619 in temporary sessions so the primary `jwtToken` is never overwritten,
and provides verified sign-in, task execution, and reward claiming.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import hashlib
import re
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import uuid

from features.checkin.client import CheckinError
from recharge.cmcc import SHANGHAI
from workspace.feature_runtime import feature_running
from workspace.http_transport import RequestException, requests

from .common import (
    ACTIVITY_CREDENTIAL_SCOPE,
    CLOUD_ENTRY,
    DEFAULT_USER_AGENT,
    DONE_STAGES,
    request_cloud_ticket,
    today_cn,
    valid_non_negative_int,
)
from .device import valid_device_profile
from .h5_survey import complete_h5_entry, validate_survey_answers

BASE = 'https://m.mcloud.139.com'
TIMESTAMP_PATH = '/ycloud/api/timestamp'
LOGIN_PATH = '/ycloud/auth-service/auth/tyrzLogin'
STATE_PATH = '/ycloud/signin/page/infoV3'
TASKS_PATH = '/ycloud/signin/task/taskListV3'
SPEC_TOKEN_PATH = '/ycloud/api/cloud/userdomain/v2/querySpecToken'
SIGN_PATH = '/ycloud/signin/page/startSignIn'
INITIALIZE_PATH = '/ycloud/signin/page/doTaskPost'
CLICK_PATH = '/ycloud/signin/task/click'
RECEIVE_PATH = '/ycloud/signin/page/receiveV3'
EXPANSION_PATH = '/ycloud/signin/page/receiveTaskExpansion'
SURVEY_CODE_PATH = '/ycloud/signin/page/getCode'
SIGN_SALT = 'sekaMdYYLIZfbCfm'

AUTOMATED_TASK_IDS = frozenset((106, 118, 319, 409, 434, 522, 547, 604, 607, 609, 619, 620))
H5_TASK_IDS = frozenset((604, 620))
CLAIM_ACTIONS = ('receiveTaskAiDou', 'receiveCloud', 'receive')

CLOUD_DEPENDENCY_EXCLUSIONS = {
    105: '需要同号微信公众号绑定，依赖外部微信授权',
    113: '需要独立 PC 客户端登录及客户端上传回传',
    431: '云手机登录依赖该业务独立 SDK 设备指纹，当前未接入',
    548: '需要真实手机相册备份及原生客户端回传',
    550: '需要操作手机云盘 App 的系统通知权限',
    585: '需要原生 AI 相机拍照与任务回传',
}

_READ_ONLY_PATHS = frozenset((TIMESTAMP_PATH, LOGIN_PATH, STATE_PATH, TASKS_PATH, SPEC_TOKEN_PATH, SURVEY_CODE_PATH))
_AUTH_ERROR_CODES = frozenset({-1, 401, 403, 1001, 2001, 40001, 40003})
_DEVICE_REJECT_HINTS = ('设备', 'device', '风控', '风险', '安全校验')


def task_done(task: dict) -> bool:
    return isinstance(task, dict) and task.get('state') in DONE_STAGES


def task_name(task: dict) -> str:
    raw = re.sub(r'<[^>]*>', '', str(task.get('name') or '任务'))
    return ' '.join(raw.replace('[', '（').replace(']', '）').split())[:60]


def button_action(task: dict) -> str | None:
    buttons = task.get('button')
    button = buttons.get('app') if isinstance(buttons, dict) else None
    return button.get('action') if isinstance(button, dict) else None


def reward_key(record: dict) -> tuple:
    cloud_type = record.get('cloudType')
    return (cloud_type, record.get('acceptDate') if cloud_type == 1 else record.get('recordId'))


def classify_task(
    task: dict,
    *,
    device_ready: bool,
    enable_task_522: bool = False,
    enable_task_620: bool = False,
    survey_answers: dict | None = None,
    ai_unavailable: dict[int, str] | None = None,
    task_620_suppressed: bool = False,
) -> dict:
    """Produce a normalized UI/scheduler descriptor for a single official cloud task."""
    tid = task['id']
    name = task_name(task)
    action = button_action(task) or ''
    done = task_done(task)
    row = {
        'id': tid,
        'name': name,
        'state': task.get('state', ''),
        'done': done,
        'action': action,
        'currstep': task.get('currstep', 0),
        'process': task.get('process'),
        'limit_type': str(task.get('limitType') or ''),
        'cloud_num': task.get('cloudNum'),
        'cloud_type': task.get('cloudType'),
        'cloud_id': task.get('cloudId'),
        'category': 'done' if done else 'executable',
        'reason': '',
    }
    if done:
        return row

    if tid in CLOUD_DEPENDENCY_EXCLUSIONS:
        row['category'] = 'excluded'
        row['reason'] = CLOUD_DEPENDENCY_EXCLUSIONS[tid]
        return row

    if re.search(r'邀请|好友助力|实际充值|充值满|消费满|购买会员|开通会员', name) and not re.search(r'浏览|查询|了解', name):
        row['category'] = 'excluded'
        row['reason'] = '需要邀请、实际付费或外部授权'
        return row

    if action in CLAIM_ACTIONS:
        if action == 'receiveTaskAiDou' and task.get('cloudType') in (0, 3) and not device_ready:
            row['category'] = 'needs_device'
            row['reason'] = '领奖需要数美设备档案，执行前将自动通过内嵌 V8 采集'
            return row
        row['category'] = 'claimable'
        row['reason'] = '已完成步骤，待领取 AI 豆奖励'
        return row

    step_types = task.get('stepTypeSet') or ()
    if tid not in AUTOMATED_TASK_IDS and 'click' in step_types and task.get('currstep', 0) == 0:
        row['category'] = 'executable'
        row['reason'] = '点击型任务（stepTypeSet 含 click），将用 key=task 点击完成'
        return row

    if tid not in AUTOMATED_TASK_IDS:
        row['category'] = 'excluded'
        row['reason'] = '当前没有已接通的自动完成接口'
        return row

    if tid == 522 and not enable_task_522:
        row['category'] = 'disabled_by_setting'
        row['reason'] = '月度 100 文件上传默认关闭，可在设置中按需开启'
        return row

    if tid == 620:
        if not enable_task_620:
            row['category'] = 'disabled_by_setting'
            row['reason'] = '访问全球通星动日默认关闭（避免与星动日会话冲突），可在设置中按需开启'
            return row
        if task_620_suppressed:
            row['category'] = 'excluded'
            row['reason'] = '今日已触发星动日频控（-800），已自动抑制'
            return row

    if tid == 118:
        err = validate_survey_answers(survey_answers)
        if err:
            row['category'] = 'needs_survey'
            row['reason'] = err
            return row

    if tid == 607 and (action != 'pop' or 'reservationstep' not in (task.get('stepTypeSet') or ())):
        row['category'] = 'excluded'
        row['reason'] = '当前没有可执行的官方预约步骤'
        return row

    if tid in (547, 609) and ai_unavailable and ai_unavailable.get(tid):
        row['category'] = 'excluded'
        row['reason'] = ai_unavailable[tid]
        return row

    return row


class CloudActivityClient:
    """Official `m.mcloud.139.com` client with `cloud:activity` credential reuse."""

    def __init__(
        self,
        credentials,
        cache,
        *,
        recover=None,
        device: dict | None = None,
        now=None,
        progress=lambda _msg: None,
        session_factory=None,
    ):
        self.credentials = credentials
        self.cache = cache
        self.recover = recover
        self.now = now or (lambda: datetime.now(SHANGHAI))
        self.progress = progress
        self.session_factory = session_factory or (lambda: requests.Session(impersonate='chrome120'))
        self.device_id = ''
        self.user_agent = DEFAULT_USER_AGENT
        if device is not None and valid_device_profile(device):
            self.device_id = device['deviceId']
            self.user_agent = device['userAgent']
        self.session = None
        self.snapshot = None

    def set_device(self, device: dict | None) -> None:
        if device is not None and valid_device_profile(device):
            self.device_id = device['deviceId']
            self.user_agent = device['userAgent']
            if self.session is not None:
                self.session.headers['User-Agent'] = self.user_agent

    def _base_headers(self, referer: str = CLOUD_ENTRY) -> dict[str, str]:
        return {
            'User-Agent': self.user_agent,
            'Accept': 'application/json, text/plain, */*',
            'Content-Type': 'application/json;charset=UTF-8',
            'Origin': BASE,
            'Referer': referer,
            'activityId': 'sign_in_3',
            'appVersion': '0.0.0.0',
        }

    def _signed_headers(self, session) -> dict[str, str]:
        ts = self._raw_request(session, 'GET', TIMESTAMP_PATH, allow_recover=False).get('result')
        if isinstance(ts, bool) or not re.fullmatch(r'\d{10,13}', str(ts)):
            raise CheckinError('云盘时间服务格式不正确。', 'UPSTREAM_FORMAT', 409)
        request_id, nonce = str(uuid.uuid4()), str(uuid.uuid4())
        signature = hashlib.md5((SIGN_SALT + request_id + str(ts) + nonce + SIGN_SALT).encode('utf-8')).hexdigest()
        return {
            **dict(session.headers),
            'x-request-id': request_id,
            'x-timestamp': str(ts),
            'x-nonce': nonce,
            'x-signature': signature,
        }

    def _login_session(self, session, snapshot, source_id: str) -> dict:
        _, ticket = request_cloud_ticket(
            self.credentials,
            recover=self.recover,
            expected_phone=snapshot['phone'],
        )
        signed = self._signed_headers(session)
        result = self._raw_request(
            session,
            'POST',
            LOGIN_PATH,
            {'token': ticket, 'openAccount': 0, 'marketName': 'sign_in_3', 'sourceId': source_id},
            headers=signed,
            allow_recover=False,
        )
        account = result.get('result')
        if not isinstance(account, dict) or not isinstance(account.get('token'), str) or not account['token'].strip():
            raise CheckinError('云盘登录未返回有效账户状态。', 'CLOUD_LOGIN_REQUIRED', 401)
        jwt = session.cookies.get('jwtToken')
        if not isinstance(jwt, str) or not jwt.strip() or any(ch in jwt for ch in '\r\n;'):
            raise CheckinError('云盘登录未下发 JWT Cookie，请刷新共享 APP 登录。', 'CLOUD_LOGIN_REQUIRED', 401)
        session.headers['jwtToken'] = jwt
        return {'source_id': source_id}

    @contextmanager
    def connect(self):
        snapshot = self.credentials()
        if not isinstance(snapshot, dict) or not snapshot.get('phone') or not snapshot.get('cookie'):
            raise CheckinError('共享 APP 登录不可用，请在账号管理重新登录。', 'APP_LOGIN_REQUIRED', 401)
        session = self.session_factory()
        session.cookies.clear()
        session.headers.update(self._base_headers())
        try:
            if self.cache is not None:
                self.cache.connect(
                    ACTIVITY_CREDENTIAL_SCOPE,
                    snapshot,
                    session,
                    lambda: self._login_session(session, snapshot, '1389'),
                    headers=('jwtToken',),
                    expiry_cookies=('jwtToken',),
                )
            else:
                self._login_session(session, snapshot, '1389')
            self.session = session
            self.snapshot = snapshot
            yield self
        finally:
            self.session = None
            self.snapshot = None
            try:
                session.cookies.clear()
                session.close()
            except Exception:
                pass

    def _raw_request(self, session, method: str, path: str, payload=None, *, headers=None, allow_recover: bool = True) -> dict:
        if not feature_running():
            raise CheckinError('云盘任务已停止。', 'STOPPED', 409)
        read_only = path in _READ_ONLY_PATHS
        req_headers = headers if headers is not None else dict(session.headers)
        options = {'headers': req_headers, 'timeout': (10, 25), 'allow_redirects': False}
        if method == 'GET':
            options['params'] = payload or {}
        else:
            options['json'] = payload or {}
        try:
            response = session.request(method, BASE + path, **options)
        except RequestException as error:
            raise CheckinError(
                '连接移动云盘活动服务中断，请核对官方进度。',
                'RESULT_UNCERTAIN' if not read_only else 'UPSTREAM_NETWORK',
                502,
                uncertain=not read_only,
            ) from error

        if response.status_code == 401:
            if read_only and allow_recover and self.cache is not None and hasattr(session, '_credential_binding'):
                if self.cache.recover(session):
                    session.headers.update(self._base_headers())
                    if session.cookies.get('jwtToken') and 'jwtToken' not in session.headers:
                        session.headers['jwtToken'] = session.cookies.get('jwtToken')
                    return self._raw_request(session, method, path, payload, headers=None, allow_recover=False)
            raise CheckinError('云盘活动会话已失效，请重新查询。', 'CLOUD_LOGIN_REQUIRED', 401, uncertain=not read_only)

        if response.status_code != 200:
            raise CheckinError(f'云盘接口 HTTP {response.status_code}，请核对登录状态。', 'UPSTREAM_REJECTED', 409, uncertain=not read_only)

        try:
            result = response.json()
        except (ValueError, TypeError) as error:
            raise CheckinError('云盘返回非 JSON，登录或活动协议可能已变化。', 'UPSTREAM_FORMAT', 409, uncertain=not read_only) from error

        if not isinstance(result, dict):
            raise CheckinError('云盘响应必须为 JSON 对象。', 'UPSTREAM_FORMAT', 409, uncertain=not read_only)

        code = result.get('code')
        if type(code) is not int or code != 0:
            msg = str(result.get('msg') or result.get('message') or '')
            auth_hint = code in _AUTH_ERROR_CODES or any(w in msg for w in ('登录', '失效', '过期', 'token', 'JWT'))
            if read_only and allow_recover and auth_hint and self.cache is not None and hasattr(session, '_credential_binding'):
                if self.cache.recover(session):
                    session.headers.update(self._base_headers())
                    if session.cookies.get('jwtToken') and 'jwtToken' not in session.headers:
                        session.headers['jwtToken'] = session.cookies.get('jwtToken')
                    return self._raw_request(session, method, path, payload, headers=None, allow_recover=False)
            safe = str(code) if type(code) is int and re.fullmatch(r'-?\d{1,8}', str(code)) else '未知'
            if path in (SIGN_PATH, RECEIVE_PATH, INITIALIZE_PATH) and any(h in msg.lower() for h in _DEVICE_REJECT_HINTS):
                raise CheckinError(f'云盘设备校验未通过（code={safe}），需要刷新设备档案。', 'DEVICE_REJECTED', 409)
            if auth_hint:
                raise CheckinError(f'云盘会话需要恢复（code={safe}）。', 'CLOUD_LOGIN_REQUIRED', 401)
            raise CheckinError(f'云盘请求未成功（code={safe}）{("：" + msg[:80]) if msg else ""}，请刷新登录或核对活动资格。', 'UPSTREAM_REJECTED', 409)
        return result

    def _request(self, method: str, path: str, payload=None, *, headers=None) -> dict:
        return self._raw_request(self.session, method, path, payload, headers=headers)

    def _business_call(self, method: str, path: str, payload=None) -> dict:
        """原样返回官方 JSON（不把业务 code!=0 当异常），给抢兑/奖励类接口看 msg 用。"""
        if not feature_running():
            raise CheckinError('云盘任务已停止。', 'STOPPED', 409)
        options = {'headers': dict(self.session.headers), 'timeout': (10, 25), 'allow_redirects': False}
        if method == 'GET':
            options['params'] = payload or {}
        else:
            options['json'] = payload or {}
        try:
            response = self.session.request(method, BASE + path, **options)
        except RequestException as error:
            raise CheckinError(f'云盘接口连接中断（{path}）。', 'UPSTREAM_NETWORK', 502) from error
        if response.status_code != 200:
            raise CheckinError(f'云盘接口 HTTP {response.status_code}。', 'UPSTREAM_REJECTED', 409)
        try:
            result = response.json()
        except (ValueError, TypeError) as error:
            raise CheckinError('云盘返回非 JSON。', 'UPSTREAM_FORMAT', 409) from error
        if not isinstance(result, dict):
            raise CheckinError('云盘响应必须为 JSON 对象。', 'UPSTREAM_FORMAT', 409)
        return result

    # ---- 云朵兑换/抢兑 + 签到附属奖励（接口与字段来自 TomCatXue/MyCookieCenter 的 ydyp.js） ----
    EXCHANGE_LIST_PATH = '/ycloud/signin/page/exchangeList'
    EXCHANGE_PATH = '/ycloud/signin/page/exchangeV3'
    SLIDE_PATH = '/ycloud/auth-service/slide/getSlide'
    EXCHANGE_CLIENT_VERSION = '13.0.0'

    def exchange_list(self) -> list[dict]:
        data = self._business_call('GET', self.EXCHANGE_LIST_PATH, {
            'client': 'app', 'clientVersion': self.EXCHANGE_CLIENT_VERSION,
        })
        if data.get('code') != 0 or not isinstance(data.get('result'), dict):
            raise CheckinError(f'查询云朵兑换商品失败（{data.get("msg") or data.get("code")}）。', 'UPSTREAM_REJECTED', 409)
        items: list[dict] = []
        for group, rows in data['result'].items():
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict) or row.get('prizeId') is None:
                    continue
                try:
                    remain = int(row.get('dailyRemainderCount') or 0)
                except (TypeError, ValueError):
                    remain = 0
                try:
                    cost = int(row.get('pOrder') or 0)
                except (TypeError, ValueError):
                    cost = 0
                try:
                    daily_count = int(row.get('dailyCount') or 0)
                except (TypeError, ValueError):
                    daily_count = 0
                try:
                    min_remain = int(row.get('minRemainderCount') or 0)
                except (TypeError, ValueError):
                    min_remain = remain
                next_status = row.get('nextTimeStatus')
                try:
                    next_status = int(next_status or 0)
                except (TypeError, ValueError):
                    next_status = 0
                next_time = ''
                if next_status == 1 and row.get('hour') is not None:
                    try:
                        next_time = f"{int(row.get('hour') or 0):02d}:{int(row.get('minute') or 0):02d}"
                    except (TypeError, ValueError):
                        next_time = ''
                items.append({
                    'prizeId': row.get('prizeId'),
                    'prizeName': str(row.get('prizeName') or ''),
                    'remain': remain,
                    'groupId': str(group),
                    'cost': cost,
                    'dailyCount': daily_count,
                    'minRemainder': min_remain,
                    'nextTime': next_time,
                    'nextTimeStatus': next_status,
                    'limit': row.get('limit') if type(row.get('limit')) is int else None,
                    'updateTime': str(row.get('updateTime') or ''),
                })
        return items

    def exchange_slide(self) -> dict:
        data = self._business_call('POST', self.SLIDE_PATH, {})
        result = data.get('result') if isinstance(data, dict) else None
        if data.get('code') != 0 or not isinstance(result, dict):
            raise CheckinError(f'获取抢兑滑块失败（{data.get("msg") or data.get("code")}）。', 'UPSTREAM_REJECTED', 409)
        puzzle, picture = result.get('puzzle'), result.get('picture')
        if not isinstance(puzzle, str) or not isinstance(picture, str) or not puzzle or not picture:
            raise CheckinError('抢兑滑块响应缺少图片。', 'UPSTREAM_FORMAT', 409)
        return {'puzzle': puzzle, 'picture': picture}

    def exchange_prize(self, prize_id, offset: int) -> dict:
        payload = {
            'prizeId': int(prize_id),
            'client': 'app',
            'clientVersion': self.EXCHANGE_CLIENT_VERSION,
            'puzzleOffset': int(offset),
            'smsCode': '',
            'deviceId': self.device_id,
        }
        return self._business_call('POST', self.EXCHANGE_PATH, payload)

    def backup_gift(self) -> str:
        """连续备份奖励（backupgift）：state==0 时领取，info 失败回退 caiyun 老域名。"""
        info = None
        for url in (BASE + '/market/backupgift/info', 'https://caiyun.feixin.10086.cn/market/backupgift/info'):
            try:
                response = self.session.get(url, headers=dict(self.session.headers), timeout=(10, 25), allow_redirects=False)
                payload = response.json() if response.status_code == 200 else None
            except (RequestException, ValueError):
                payload = None
            if isinstance(payload, dict) and payload.get('code') == 0:
                info = payload
                break
        if not info:
            return ''
        result = info.get('result') if isinstance(info.get('result'), dict) else {}
        state = result.get('state')
        if state == 0:
            data = self._business_call('GET', '/market/backupgift/receive')
            if data.get('code') == 0:
                return '连续备份奖励：已领取'
            return f'连续备份奖励领取失败：{data.get("msg") or data.get("code")}'
        if state == -1:
            return '连续备份奖励：本月未备份，无奖励'
        return ''

    def revival_reward(self) -> str:
        """复活卡补签奖励（receiveRevivalReward）：有奖励才返回文案。"""
        data = self._business_call('POST', '/ycloud/signin/page/receiveRevivalReward', {})
        if data.get('code') != 0:
            return ''
        result = data.get('result') if isinstance(data.get('result'), dict) else {}
        try:
            reward = int(result.get('rewardClouds') or 0)
        except (TypeError, ValueError):
            return ''
        return f'复活卡：领取 {reward} 云朵' if reward > 0 else ''

    def multiple_clouds(self) -> str:
        """签到翻倍（multiple）：只读查询可领云朵数。"""
        data = self._business_call('GET', '/ycloud/signin/page/multiple')
        if data.get('code') != 0:
            return ''
        result = data.get('result') if isinstance(data.get('result'), dict) else {}
        try:
            count = int(result.get('cloudCount') or 0)
        except (TypeError, ValueError):
            return ''
        return f'签到翻倍：可领 {count} 云朵' if count > 0 else ''


    def state(self) -> tuple[dict, bool]:
        data = self._request('GET', STATE_PATH, {'client': 'app'}).get('result')
        if not isinstance(data, dict) or not isinstance(data.get('cal'), list):
            raise CheckinError('云盘签到日历格式不正确。', 'UPSTREAM_FORMAT', 409)
        valid_non_negative_int(data.get('total'), '云盘专属 AI 豆')
        valid_non_negative_int(data.get('signCount'), '云盘签到统计')
        valid_non_negative_int(data.get('monthDays'), '云盘月签到统计')
        calendar = data['cal']
        for row in calendar:
            if (
                not isinstance(row, dict)
                or type(row.get('d')) is not int or not 1 <= row['d'] <= 31
                or type(row.get('s')) is not bool
                or type(row.get('t')) is not bool
                or type(row.get('currentMonth')) is not int or row['currentMonth'] not in (0, 1)
            ):
                raise CheckinError('云盘签到日历项目格式不正确。', 'UPSTREAM_FORMAT', 409)
        today_rows = [row for row in calendar if row['t']]
        expected_day = int(today_cn(self.now())[-2:])
        if len(today_rows) != 1 or today_rows[0]['currentMonth'] != 1 or today_rows[0]['d'] != expected_day:
            raise CheckinError('云盘签到日历未提供唯一的当日状态。', 'UPSTREAM_FORMAT', 409)
        pending = data.get('receiveList')
        if not isinstance(pending, list) or any(not isinstance(row, dict) for row in pending):
            raise CheckinError('云盘待领收益列表格式不正确。', 'UPSTREAM_FORMAT', 409)
        return data, today_rows[0]['s']

    def tasks(self) -> list[dict]:
        rows = self._request('POST', TASKS_PATH, {'marketname': 'sign_in_3', 'client': 0, 'clientVersion': ''}).get('result')
        if not isinstance(rows, list):
            raise CheckinError('云朵任务列表格式不正确。', 'UPSTREAM_FORMAT', 409)
        ids: list[int] = []
        for task in rows:
            if (
                not isinstance(task, dict)
                or valid_non_negative_int(task.get('id'), '云朵任务 ID') == 0
                or not isinstance(task.get('state'), str)
                or not re.fullmatch(r'[A-Z_]{1,30}', task['state'])
            ):
                raise CheckinError('云朵任务项目格式不正确。', 'UPSTREAM_FORMAT', 409)
            valid_non_negative_int(task.get('currstep'), '云朵任务进度')
            ids.append(task['id'])
        if len(ids) != len(set(ids)):
            raise CheckinError('云朵任务 ID 重复。', 'UPSTREAM_FORMAT', 409)
        return rows

    def start_sign(self) -> dict:
        if not self.device_id:
            raise CheckinError('云盘签到缺少有效数美设备标识，请先采集设备档案。', 'DEVICE_REQUIRED', 409)
        result = self._request('GET', SIGN_PATH, {'client': 'app', 'deviceId': self.device_id}).get('result')
        if not isinstance(result, dict) or type(result.get('todaySignIn')) is not bool:
            raise CheckinError('云盘签到结果格式不正确，请在 App 核对状态，未重复请求。', 'RESULT_UNCERTAIN', 409, uncertain=True)
        valid_non_negative_int(result.get('signInPoints'), '云盘签到 AI 豆')
        return result

    def initialize_tasks(self) -> None:
        if not self.device_id:
            return
        try:
            self._request('POST', INITIALIZE_PATH, {'client': 'app', 'deviceId': self.device_id})
        except CheckinError:
            # Optional acceleration sync; never blocks confirmed business operations.
            pass

    def task_click(self, task_id: int, key: str = 'task'):
        if type(task_id) is not int or task_id <= 0 or key not in ('task', 'task2'):
            raise CheckinError('云盘任务步骤参数不正确。', 'INVALID_OPERATION', 400)
        return self._request('GET', CLICK_PATH, {'key': key, 'id': task_id}).get('result')

    EMAIL_MARKET = 'newsign_139mail'
    EMAIL_BASE = 'https://caiyun.feixin.10086.cn/market/signin/task'

    def email_month_tasks(self) -> int:
        """139 邮箱月度任务（newsign_139mail）：逐项点击 key=task。"""
        headers = {'User-Agent': self.user_agent, 'Accept': '*/*',
                   'Host': 'caiyun.feixin.10086.cn:7071'}
        try:
            response = self.session.get(self.EMAIL_BASE + '/taskList', params={'marketname': self.EMAIL_MARKET},
                                        headers=headers, timeout=(10, 25), allow_redirects=False)
        except RequestException as error:
            raise CheckinError('连接 139 邮箱任务服务中断。', 'UPSTREAM_NETWORK', 502) from error
        if response.status_code != 200:
            raise CheckinError(f'139 邮箱任务列表 HTTP {response.status_code}。', 'UPSTREAM_REJECTED', 409)
        try:
            data = response.json()
        except ValueError as error:
            raise CheckinError('139 邮箱任务列表返回非 JSON。', 'UPSTREAM_FORMAT', 409) from error
        result = data.get('result') if isinstance(data, dict) else None
        if not isinstance(result, dict):
            raise CheckinError('139 邮箱任务列表格式不正确。', 'UPSTREAM_FORMAT', 409)
        clicked = 0
        for task in result.get('month') or []:
            if not isinstance(task, dict):
                continue
            tid = task.get('id')
            if tid in (1004, 1005, 1015, 1020) or str(task.get('state')) == 'FINISH':
                continue
            try:
                self.session.get(self.EMAIL_BASE + '/click', params={'key': 'task', 'id': tid},
                                 headers=headers, timeout=(10, 20), allow_redirects=False)
                clicked += 1
            except RequestException:
                continue
            time.sleep(0.5)
        return clicked

    MAKEWISH_PLATFORM = 'android'
    TOKENPK_MARKET = 'National_TokenPK'
    TOKENPK_PLATFORM = 'android'

    def make_wish(self) -> str:
        """许愿赢好礼：自动许愿、任务点击、分享码与抽奖码查询（2026-12 官方页面）。"""
        base = {'platform': self.MAKEWISH_PLATFORM, 'appVersion': '12.5.6', 'channel': 'app'}
        home = self._request('GET', '/ycloud/makewish/page/home')
        result = home.get('result') if isinstance(home, dict) else None
        if not isinstance(result, dict):
            raise CheckinError('许愿赢好礼主页格式不正确。', 'UPSTREAM_FORMAT', 409)
        try:
            self._request('POST', '/ycloud/makewish/task/auto-advance', dict(base))
        except CheckinError:
            pass
        wished = ''
        if not result.get('wish'):
            try:
                prizes = self._request('GET', '/ycloud/makewish/prize/list').get('result') or []
            except CheckinError:
                prizes = []
            prize = None
            if isinstance(prizes, list) and prizes:
                prize = next((p for p in prizes if isinstance(p, dict) and p.get('makewishPrizeId') == 1), prizes[0])
            if isinstance(prize, dict):
                try:
                    self._request('POST', '/ycloud/makewish/wish', {'makewishPrizeId': prize.get('makewishPrizeId')})
                    wished = str(prize.get('prizeName') or '已许愿')
                except CheckinError:
                    pass
        data = self._request('GET', '/ycloud/makewish/task/list', dict(base))
        tasks = data.get('result') or []
        if isinstance(tasks, dict):
            tasks = tasks.get('tasks') or tasks.get('list') or []
        auto_ids = [t.get('taskId') for t in tasks if isinstance(t, dict) and t.get('autoAdvanceable')]
        if auto_ids:
            try:
                self._request('POST', '/ycloud/makewish/task/auto-advance', dict(base, advancedTasks=auto_ids))
            except CheckinError:
                pass
        clicked = 0
        for task in tasks:
            if not isinstance(task, dict):
                continue
            state = str(task.get('taskState') or task.get('state') or '')
            if state in ('FINISH', 'SUCCESS', 'DONE') or (state and state != 'WAIT'):
                continue
            try:
                self._request('POST', '/ycloud/makewish/task/page/click', dict(base, taskId=task.get('taskId')))
                clicked += 1
            except CheckinError:
                continue
        codes = ''
        try:
            latest = self._request('GET', '/ycloud/makewish/page/home')
            raffle = ((latest.get('result') or {}).get('raffleCodes') or {}) if isinstance(latest, dict) else {}
            codes = str(raffle.get('totalCount') if isinstance(raffle, dict) else '')
        except CheckinError:
            pass
        bits = ['许愿赢好礼']
        if wished:
            bits.append('心愿：' + wished)
        bits.append(f'任务点击 {clicked} 项')
        if codes:
            bits.append(f'抽奖码 {codes} 个')
        return '：'.join(bits[:1]) + '：' + '，'.join(bits[1:])

    def _tokenpk_task_list(self) -> list[dict]:
        data = self._request('GET', '/ycloud/tokenpk/task/list', {
            'marketName': self.TOKENPK_MARKET, 'platform': self.TOKENPK_PLATFORM, 'sortState': 'true',
        })
        result = data.get('result')
        return [t for t in result if isinstance(t, dict)] if isinstance(result, list) else []

    @staticmethod
    def _tokenpk_key(task: dict) -> str:
        buttons = task.get('button')
        if not isinstance(buttons, dict):
            return ''
        for name in ('android', 'ios', 'app', 'other', 'harmony'):
            button = buttons.get(name)
            if isinstance(button, dict) and isinstance(button.get('ext'), str) and button['ext']:
                return button['ext']
        return ''

    @staticmethod
    def _tokenpk_name(task: dict) -> str:
        return re.sub(r'<[^>]+>', '', str(task.get('name') or task.get('description') or task.get('id') or ''))

    TOKENPK_INVITE_CODE = 'eb11f7338ef147c48b39d92ec14e75bd2008'
    TOKENPK_PRIZE_PAGE = 'https://m.mcloud.139.com/portal/cloudItem/index.html?path=getPrize&sourceid=1102'
    _TOKENPK_MANUAL_KEYS = {'openUrl': '需在 APP 打开指定页面', 'xhsLike': '需在 APP 手动点赞', 'loginPc': '需登录 PC 客户端上传文件'}

    def _tokenpk_action(self, task: dict, key: str, actions: dict) -> str:
        """执行一个 WAIT 状态任务的动作，返回给用户看的文案。"""
        name = self._tokenpk_name(task)
        if key in self._TOKENPK_MANUAL_KEYS:
            return f'{name}：{self._TOKENPK_MANUAL_KEYS[key]}'
        hooks = {'uploadPhoto': 'upload_photo', 'shareFile': 'share_file', 'aiAssistant': 'ai_chat', 'aiCamera': 'ai_camera', 'createNote': 'create_note'}
        if key in hooks:
            hook = actions.get(hooks[key])
            if hook is None:
                return f'{name}：缺少对应客户端，已跳过'
            result = hook()
            return f'{name}：{result}' if isinstance(result, str) else f'{name}：已执行任务动作，等待状态更新'
        if key == 'inviteFriend':
            data = self._request('GET', '/ycloud/tokenpk/invite/generateInviteCode')
            result = data.get('result')
            if data.get('code') == 0 and result:
                return f'{name}：已生成活动邀请码'
            return f'{name}：生成活动邀请码失败（{data.get("msg") or "接口未确认"}）'
        if key == 'backup':
            data = self._request('GET', '/ycloud/tokenpk/task/smartAlbum/open')
            if data.get('code') == 0:
                return f'{name}：已打开智能相册备份开关'
            return f'{name}：打开智能相册失败（{data.get("msg") or "接口未确认"}）'
        return f'{name}：暂不支持自动完成（{key or "无动作"}）'

    def tokenpk_assist(self) -> str:
        """好友助力：用本号助力活动邀请码（每月一次，调用方按月份记 journal）。"""
        own = self._request('GET', '/ycloud/tokenpk/invite/generateInviteCode')
        own_code = str(own.get('result') or '')
        if own.get('code') != 0 or not own_code:
            raise CheckinError('无法确认本号邀请码，跳过好友助力。', 'UPSTREAM_REJECTED', 409)
        if own_code == self.TOKENPK_INVITE_CODE:
            return '算力大作战：目标邀请码属于本号，跳过自助力'
        headers = {
            key: value
            for key, value in dict(self.session.headers).items()
            if key.lower() != 'content-type'
        }
        headers['Content-Type'] = 'application/x-www-form-urlencoded;charset=UTF-8'
        try:
            response = self.session.post(
                BASE + '/ycloud/tokenpk/invite/acceptInvite',
                data='code=' + self.TOKENPK_INVITE_CODE,
                headers=headers,
                timeout=(10, 25),
                allow_redirects=False,
            )
        except RequestException as error:
            raise CheckinError('好友助力请求连接中断，请核对活动记录。', 'RESULT_UNCERTAIN', 502, uncertain=True) from error
        if response.status_code != 200:
            if response.status_code == 404:
                raise CheckinError('好友助力未成功：官方接口返回 404（活动邀请码可能已失效）', 'UPSTREAM_REJECTED', 409)
            raise CheckinError(f'好友助力接口 HTTP {response.status_code}。', 'UPSTREAM_REJECTED', 409)
        try:
            payload = response.json()
        except ValueError as error:
            raise CheckinError('好友助力返回非 JSON。', 'UPSTREAM_FORMAT', 409) from error
        if isinstance(payload, dict) and payload.get('code') == 0:
            return '算力大作战：好友助力成功'
        message = payload.get('msg') if isinstance(payload, dict) else '接口未确认'
        raise CheckinError(f'好友助力未成功：{message or "接口未确认"}', 'UPSTREAM_REJECTED', 409)

    def tokenpk_prizes(self) -> str:
        """算力大作战奖品状态：待领取 / 已领取。"""
        data = self._request('GET', '/ycloud/prizeApi/checkPrize/getUserPrizeLogPageV2', {
            'marketName': self.TOKENPK_MARKET, 'currPage': 1, 'pageSize': 1000,
        })
        result = data.get('result') if isinstance(data, dict) else None
        records = result.get('result') if isinstance(result, dict) else None
        if not isinstance(records, list):
            return ''
        pending = [r for r in records if isinstance(r, dict) and r.get('flag') == 1]
        if pending:
            names = '、'.join(str(r.get('prizeName') or '奖品') for r in pending[:5])
            return f'算力大作战奖品待领取 {len(pending)} 项：{names}（APP 领奖：{self.TOKENPK_PRIZE_PAGE}）'
        claimed = [r for r in records if isinstance(r, dict) and r.get('flag') == 2]
        if claimed:
            names = '、'.join(str(r.get('prizeName') or '奖品') for r in claimed[:5])
            return f'算力大作战奖品已领取 {len(claimed)} 项：{names}'
        return ''

    def tokenpk_run(self, actions: dict | None = None) -> str:
        """算力大作战：预约/领奖/任务动作（照片、分享、邀请、备份、AI）/进度奖励/抽奖。"""
        actions = actions if isinstance(actions, dict) else {}
        base = {'marketName': self.TOKENPK_MARKET, 'source': 'app'}
        reserved = claimed = acted = 0
        notes: list[str] = []
        for task in self._tokenpk_task_list():
            if not isinstance(task, dict):
                continue
            state = str(task.get('state') or '')
            if state == 'SUCCESS' and task.get('taskType') != 'RESERVE':
                try:
                    self._request('POST', '/ycloud/tokenpk/task/step/receivePrize', dict(base, taskId=task.get('id')))
                    claimed += 1
                except CheckinError:
                    continue
            elif state == 'WAIT' and task.get('taskType') == 'RESERVE':
                key = self._tokenpk_key(task)
                try:
                    self._request('POST', '/ycloud/tokenpk/task/step/reserve', dict(base, taskId=task.get('id'), key=key))
                    reserved += 1
                except CheckinError:
                    continue
            elif state == 'WAIT':
                key = self._tokenpk_key(task)
                try:
                    message = self._tokenpk_action(task, key, actions)
                    notes.append(message)
                    acted += 1
                except CheckinError as error:
                    notes.append(f'{self._tokenpk_name(task)}：{error}')
                    continue
                try:
                    refreshed = next((t for t in self._tokenpk_task_list() if t.get('id') == task.get('id')), task)
                    if str(refreshed.get('state')) == 'SUCCESS':
                        self._request('POST', '/ycloud/tokenpk/task/step/receivePrize', dict(base, taskId=task.get('id')))
                        claimed += 1
                except CheckinError:
                    pass

        stages = []
        try:
            home = self._request('GET', '/ycloud/tokenpk/toplist/progress/queryHome')
            stages = ((home.get('result') or {}).get('rewardStages') or []) if isinstance(home, dict) else []
        except CheckinError:
            stages = []
        for stage in stages if isinstance(stages, list) else []:
            if isinstance(stage, dict) and stage.get('status') == 1:
                try:
                    self._request('POST', '/ycloud/tokenpk/toplist/progress/receiveReward', {'phaseNo': stage.get('phaseNo')})
                    claimed += 1
                except CheckinError:
                    continue
        for path in ('/ycloud/tokenpk/toplist/progress/autoReceiveLotteryChance',):
            try:
                self._request('POST', path, {})
            except CheckinError:
                pass
        try:
            chance = int(self._request('GET', '/ycloud/tokenpk/toplist/progress/queryRemainChance').get('result') or 0)
        except (CheckinError, TypeError, ValueError):
            chance = 0
        draws = 0
        for _ in range(min(max(chance, 0), 20)):
            try:
                self._request('POST', '/ycloud/tokenpk/toplist/progress/lottery', {})
                draws += 1
            except CheckinError:
                break
        return f'算力大作战：预约 {reserved} 项、领奖 {claimed} 项、任务动作 {acted} 项、抽奖 {draws} 次' + ('｜' + '；'.join(notes[:6]) if notes else '')

    def survey_code(self) -> str:
        code = self._request('GET', SURVEY_CODE_PATH, {'op': 'code'}).get('result')
        if not isinstance(code, str) or not code.strip() or any(ch in code for ch in '\r\n'):
            raise CheckinError('官方问卷未返回有效加密号码，未提交。', 'UPSTREAM_FORMAT', 409)
        return code

    def receive(self, record: dict):
        if not isinstance(record, dict):
            raise CheckinError('云盘奖励记录格式不正确。', 'UPSTREAM_FORMAT', 409)
        cloud_type = record.get('cloudType')
        if type(cloud_type) is not int:
            raise CheckinError('云盘奖励类型格式不正确。', 'UPSTREAM_FORMAT', 409)
        if cloud_type == 1:
            date = record.get('acceptDate')
            if not isinstance(date, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2}:\d{2})?|\d{8}', date):
                raise CheckinError('云盘备份奖励日期格式不正确。', 'UPSTREAM_FORMAT', 409)
            return self._request('GET', EXPANSION_PATH, {'acceptDate': date}).get('result')
        if cloud_type not in (0, 3):
            raise CheckinError('未核验或尚未到期的云盘奖励类型。', 'UPSTREAM_FORMAT', 409)
        if not self.device_id:
            raise CheckinError('云盘领奖缺少数美设备标识。', 'DEVICE_REQUIRED', 409)
        record_id = record.get('recordId')
        if type(record_id) is not int or record_id <= 0:
            raise CheckinError('云盘待领奖励编号格式不正确。', 'UPSTREAM_FORMAT', 409)
        return self._request(
            'POST',
            RECEIVE_PATH,
            {'client': 'app', 'cloudId': record_id, 'cloudType': cloud_type, 'deviceId': self.device_id},
        ).get('result')

    def visit_fixed_entry(self, task_id: int) -> None:
        """Execute task 409 (sourceId=1002) or 619 (sourceId=1097) in an ISOLATED temp Session.

        Never overwrites the primary cached `cloud:activity` (`sourceId=1389`) jwtToken!
        """
        if task_id not in (409, 619):
            raise CheckinError('未核验的云盘入口任务。', 'UPSTREAM_FORMAT', 409)
        source = '1002' if task_id == 409 else '1097'
        parts = urlsplit(CLOUD_ENTRY)
        query = dict(parse_qsl(parts.query))
        query['sourceid'] = source
        referer = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ''))

        temp_session = self.session_factory()
        temp_session.cookies.clear()
        temp_session.headers.update(self._base_headers(referer=referer))
        try:
            self._login_session(temp_session, self.snapshot, source)
            if self.device_id:
                try:
                    self._raw_request(
                        temp_session,
                        'POST',
                        INITIALIZE_PATH,
                        {'client': 'app', 'deviceId': self.device_id},
                        allow_recover=False,
                    )
                except CheckinError:
                    pass
        finally:
            try:
                temp_session.cookies.clear()
                temp_session.close()
            except Exception:
                pass

    def spec_token(self, source_id: str) -> str:
        """向云盘网关换票（querySpecToken），供红包派对等外部活动登录使用。"""
        if not re.fullmatch(r'\d{4,8}', str(source_id)):
            raise CheckinError('未核验的云盘入口来源。', 'UPSTREAM_FORMAT', 409)
        signed = self._signed_headers(self.session)
        token = self._request('GET', SPEC_TOKEN_PATH, {'targetSourceId': source_id}, headers=signed).get('result')
        if not isinstance(token, str) or not token.strip() or any(ch in token for ch in '\r\n;&#'):
            raise CheckinError('云盘换票未获得有效凭据，请刷新共享 APP 登录。', 'UPSTREAM_REJECTED', 409)
        return token

    def official_task_entry(self, task: dict) -> str:
        entries = {604: ('h.139.com', '001005'), 620: ('qqt.cmicrwx.cn', '001191'), 431: ('cloud.139.com', '001216')}
        if not isinstance(task, dict) or task.get('id') not in entries:
            raise CheckinError('未核验的云盘 H5 任务入口。', 'UPSTREAM_FORMAT', 409)
        host, source = entries[task['id']]
        buttons = task.get('button')
        button = buttons.get('app') if isinstance(buttons, dict) else None
        if not isinstance(button, dict):
            raise CheckinError('云盘 H5 任务按钮格式不正确。', 'UPSTREAM_FORMAT', 409)
        url = button.get('link')
        if not isinstance(url, str) or not url or any(ch in url for ch in '\r\n'):
            raise CheckinError('云盘 H5 任务未提供有效官方入口。', 'UPSTREAM_FORMAT', 409)
        try:
            target = urlsplit(url)
            valid = (
                target.scheme == 'https'
                and target.hostname == host
                and target.port in (None, 443)
                and not target.username
                and not target.password
            )
        except ValueError:
            valid = False
        if not valid:
            raise CheckinError('云盘 H5 任务主机与官方配置不匹配。', 'UPSTREAM_FORMAT', 409)
        if '#ssoToken#' not in url:
            return url
        signed = self._signed_headers(self.session)
        token = self._request('GET', SPEC_TOKEN_PATH, {'targetSourceId': source}, headers=signed).get('result')
        if not isinstance(token, str) or not token.strip() or any(ch in token for ch in '\r\n;&#'):
            raise CheckinError('云盘 H5 入口换票未获得有效凭据。', 'UPSTREAM_FORMAT', 409)
        return url.replace('#ssoToken#', token)

    def open_task_page(self, task: dict) -> None:
        url = self.official_task_entry(task)
        complete_h5_entry(task, url, user_agent=self.user_agent, session_factory=self.session_factory)
