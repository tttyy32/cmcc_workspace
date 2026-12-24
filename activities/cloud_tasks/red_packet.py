"""China Mobile red-envelope party (cpactiv.buy.139.com/cloudphone-market) daily tasks.

Login flow (verified against the working script `移动云盘_code_fixed (2)-1.py`):
  shared APP SSO token (`querySpecToken` targetSourceId=001216, from the cloud activity session)
  -> POST /user/tokenValidate -> partner token -> every task call signs requestId+appId+token.

Everything here is best-effort: each task is isolated so one failure never stops the rest.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
import secrets
import string
import time

from features.checkin.client import CheckinError
from recharge.cmcc import SHANGHAI
from workspace.feature_runtime import feature_running
from workspace.http_transport import RequestException, requests

BASE = 'https://cpactiv.buy.139.com/cloudphone-market'
PAGE = 'https://cpactiv.buy.139.com/#/redEnvelopeParty/home?channelSrc=red-cmccapp'
ORIGIN = 'https://cpactiv.buy.139.com'
APP_ID = '12345681'
SIGN_KEY = 'e10adc3949ba59abbe56e057f20f883e'
CHANNEL_SRC = 'red-cmccapp'
VERSION = 'SYS_CONFIG_Y'
VERSION_SHORT = '1.0'

BROWSE_TASKS = frozenset({'NOVICE_2', 'NOVICE_3', 'MONTHLY_1'})
DIRECT_TASKS = frozenset({'MONTHLY_4', 'MONTHLY_5'})
MANUAL_TASKS = {'NOVICE_1': '需跳转领取定向流量'}
STATUS_TEXT = {0: '未完成', 1: '已完成', 3: '奖品已兑完', 4: '明天再来'}
GROUPS = (
    ('configTaskNoviceList', '新手任务'),
    ('configTaskDailyList', '每日任务'),
    ('configTaskMonthlyList', '每月任务'),
)
KNOWN_ANSWERS = {
    '如何查看并更新移动云手机客户端最新版本？': '进入“我的”-点击“关于云手机”-点击“检查新版本”',
    '移动云手机可领取定向流量，每月赠送的定向流量是（  ）。': '30GB',
    '移动云手机端内订购的专业版分辨率已升级到1080P，该说法是否正确？': '正确',
    '移动云手机支持视频录制，该说法是否正确？': '正确',
    '云手机支持通过手机、平板、电脑等多种终端设备登录使用，该说法是否正确？': '正确',
    '使用中国移动号码登录移动云手机，是否支持手机号一键登录？': '支持',
    '只有中国移动运营商号码能使用移动云手机？': '不正确',
    '移动云手机是否需要充电使用？': '不需要',
    '移动云手机支持截图，该说法是否正确？': '正确',
    '移动云手机AI灵犀助手已接入DeepSeek，是否正确？': '正确',
    '移动云手机内支持画面清晰度切换，该说法是否正确？': '正确',
    '移动云手机支持连接蓝牙使用吗？': '不支持',
    '在云手机内安装游戏应用是否占本地手机存储空间？': '否，不占本地空间',
    '如何更换云机内的桌面主题或壁纸？': '云机内-【设置】-壁纸/个性主题',
    '如何将云手机里的应用添加至本地手机桌面？': '云手机桌面-长按应用-发送图标到本地',
}

_RAND = string.ascii_letters + string.digits


def _status_raw(raw: dict) -> str:
    header = raw.get('header') if isinstance(raw, dict) else None
    return str((header or {}).get('status')) if isinstance(header, dict) else ''


def _data_raw(raw: dict) -> dict:
    body = raw.get('data') if isinstance(raw, dict) else None
    return body if isinstance(body, dict) else {}


def _error_text(raw: dict, default: str = '未知错误') -> str:
    body = _data_raw(raw)
    header = raw.get('header') if isinstance(raw, dict) and isinstance(raw.get('header'), dict) else {}
    return str(body.get('errorMsg') or header.get('errMsg') or header.get('respMsg') or default)


class CloudRedPacketClient:
    """Official red-envelope party client reusing the shared APP SSO ticket."""

    def __init__(
        self,
        sso_token_provider,
        user_agent: str,
        *,
        progress=lambda _msg: None,
        wait_fn=None,
        now=None,
        session_factory=None,
    ):
        self.sso_token_provider = sso_token_provider
        self.user_agent = user_agent
        self.progress = progress
        self.wait_fn = wait_fn or (lambda seconds: time.sleep(seconds))
        self.now = now or (lambda: datetime.now(SHANGHAI))
        self.session_factory = session_factory or (lambda: requests.Session(impersonate='chrome120'))
        self.session = None
        self.token = ''

    # ---------- transport ----------
    def _headers(self, token: str = '') -> dict[str, str]:
        millis = int(time.time() * 1000)
        request_id = self.now().strftime('%Y%m%d%H%M%S') + str(millis) + ''.join(secrets.choice(_RAND) for _ in range(8))
        headers = {'requestId': request_id, 'appId': APP_ID, 'token': token or ''}
        raw = ''.join(str(headers[key]) for key in ('requestId', 'appId', 'token'))
        headers['sign'] = hashlib.md5(f'{raw}{SIGN_KEY}{millis}'.encode('utf-8')).hexdigest()
        headers['timestamp'] = str(millis)
        headers.update(
            {
                'User-Agent': self.user_agent,
                'Accept': 'application/json, text/plain, */*',
                'Content-Type': 'application/json;charset=UTF-8',
                'Origin': ORIGIN,
                'Referer': PAGE,
                'x-origin': PAGE,
                'x-channelSrc': CHANNEL_SRC,
                'x-DeviceInfo': self._device_info(),
            }
        )
        return headers

    def _device_info(self) -> str:
        uuid_value = f"{int(time.time() * 1000)}{''.join(secrets.choice(_RAND) for _ in range(10))}"
        return '|'.join(['wifi', 'h5', '1.0.0', 'v1.0.0', '', self.user_agent, uuid_value, '', '', '390X844', 'zh', '', ''])

    def _post(self, path: str, data: dict | None = None, *, token: str | None = None) -> dict:
        if not feature_running():
            raise CheckinError('云盘任务已停止。', 'STOPPED', 409)
        url = BASE + path
        try:
            response = self.session.post(
                url,
                json=data or {},
                headers=self._headers(self.token if token is None else token),
                timeout=(10, 25),
            )
        except RequestException as error:
            raise CheckinError(f'红包派对接口连接中断（{path}）。', 'UPSTREAM_NETWORK', 502) from error
        if response.status_code != 200:
            raise CheckinError(f'红包派对接口 HTTP {response.status_code}。', 'UPSTREAM_REJECTED', 409)
        try:
            raw = response.json()
        except (ValueError, TypeError) as error:
            raise CheckinError('红包派对返回非 JSON，协议可能已变化。', 'UPSTREAM_FORMAT', 409) from error
        if not isinstance(raw, dict):
            raise CheckinError('红包派对响应格式不正确。', 'UPSTREAM_FORMAT', 409)
        return raw

    # ---------- session ----------
    @contextmanager
    def connect(self):
        session = self.session_factory()
        session.headers.update({'User-Agent': self.user_agent})
        self.session = session
        self.token = ''
        try:
            yield self
        finally:
            self.session = None
            self.token = ''
            try:
                session.cookies.clear()
                session.close()
            except Exception:
                pass

    def login(self) -> str:
        sso = self.sso_token_provider()
        if not isinstance(sso, str) or not sso.strip():
            raise CheckinError('红包派对登录失败：未取得共享登录票据。', 'RED_PACKET_LOGIN', 401)
        raw = self._post(
            '/user/tokenValidate',
            {'version': VERSION_SHORT, 'pintype': 13, 'token': sso, 'deviceId': '', 'loginConfig': ''},
            token='',
        )
        body = _data_raw(raw)
        token = body.get('token')
        if _status_raw(raw) == '200' and isinstance(token, str) and token.strip():
            self.token = token
            return token
        raise CheckinError(f'红包派对登录失败：{_error_text(raw)}', 'RED_PACKET_LOGIN', 401)

    # ---------- endpoints ----------
    def task_list(self) -> dict:
        raw = self._post('/redpacket/configTaskLoginList', {'version': VERSION})
        if _status_raw(raw) != '200':
            raise CheckinError(f'获取红包派对任务失败：{_error_text(raw)}', 'UPSTREAM_REJECTED', 409)
        return _data_raw(raw)

    def account_info(self) -> str:
        raw = self._post('/redpacket/userAccountInfo', {'version': VERSION, 'platformType': 1})
        if _status_raw(raw) != '200':
            return ''
        info = _data_raw(raw).get('info') if isinstance(_data_raw(raw).get('info'), dict) else {}
        try:
            can_amount = float(info.get('canAmount') or 0) / 100
            total_amount = float(info.get('totalAmount') or 0) / 100
        except (TypeError, ValueError):
            return ''
        return f'红包派对余额：可用{can_amount:.2f}元，累计{total_amount:.2f}元'

    def toast_info(self, task_code: str) -> str:
        raw = self._post('/redpacket/userToastInfo', {'version': VERSION, 'configTaskCode': task_code})
        if _status_raw(raw) != '200':
            return ''
        prize = _data_raw(raw).get('lastUserPrize') if isinstance(_data_raw(raw).get('lastUserPrize'), dict) else {}
        amount = prize.get('prizeAmount')
        if not amount:
            return ''
        try:
            return f"红包派对奖励：{prize.get('prizeName') or task_code} +{float(amount) / 100:.2f}元"
        except (TypeError, ValueError):
            return ''

    def user_sign(self) -> bool:
        raw = self._post('/redpacket/userSign', {'version': VERSION, 'platformType': 1})
        return _status_raw(raw) == '200' and _data_raw(raw).get('status') == 1

    def complete_task(self, task: dict) -> dict:
        return self._post('/redpacket/userCompleteTask', {'version': VERSION, 'platformType': 1, 'taskId': task.get('id')})

    def browse(self, task_code: str) -> dict:
        return self._post('/redpacket/userBrowse', {'taskCode': task_code, 'version': VERSION})

    def refresh_task(self, task_code: str) -> dict | None:
        groups = self.task_list()
        for group, _title in GROUPS:
            for task in groups.get(group) or []:
                if isinstance(task, dict) and task.get('taskCode') == task_code:
                    return task
        return None

    def cloud_phones(self) -> list[dict]:
        phones: list[dict] = []
        for status in ('ACTIVE', 'PENDING'):
            raw = self._post('/thirdapi/huawei/thirdQueryUserRelationshipV2', {'pageNumber': 1, 'pageSize': 10, 'status': status})
            body = _data_raw(raw)
            nested = body.get('data') if isinstance(body.get('data'), dict) else body
            phones.extend(nested.get('subscribeDetails') or [])
        return phones

    def hw_token(self) -> str:
        raw = self._post('/user/gethwToken', {'token': self.token})
        body = _data_raw(raw)
        nested = body.get('data') if isinstance(body.get('data'), dict) else {}
        token = body.get('hwToken') or nested.get('hwToken')
        return token if isinstance(token, str) else ''

    def rcs_token(self) -> str:
        raw = self._post('/user/getRcsToken', {'token': self.token, 'targetSourceId': '0'})
        token = _data_raw(raw).get('token')
        return token if isinstance(token, str) else ''

    def app_list(self) -> list[dict]:
        raw = self._post('/redpacket/configAppList', {'platformType': 1})
        if _status_raw(raw) != '200':
            return []
        rows = _data_raw(raw).get('list')
        return rows if isinstance(rows, list) else []

    def install_status(self, hw_token: str, instance_id: str, package_name: str) -> int | None:
        raw = self._post(
            '/app/activity/instanceApkInstallStatus',
            {'hwToken': hw_token, 'apkList': [package_name], 'instanceIdList': [instance_id]},
        )
        body = _data_raw(raw)
        items = body.get('data') if isinstance(body.get('data'), dict) else body
        if isinstance(items, dict):
            items = items.get('list') or []
        if not isinstance(items, list) or not items:
            return None
        instances = (items[0] or {}).get('instanceList') or []
        if not instances:
            return None
        value = instances[0].get('installStatus')
        return value if type(value) is int else None

    def apk_install(self, hw_token: str, instance_id: str, app_id) -> dict | None:
        raw = self._post('/app/activity/apkInstall', {'instanceId': instance_id, 'appId': app_id, 'hwToken': hw_token})
        body = _data_raw(raw)
        result = body.get('data') if isinstance(body.get('data'), dict) else body
        return result if isinstance(result, dict) and result.get('success') else None

    def poll_install(self, hw_token: str, task_id) -> bool:
        for _ in range(60):
            raw = self._post('/app/activity/appInstallTaskStatus', {'taskId': task_id, 'hwToken': hw_token})
            body = _data_raw(raw)
            data = body.get('data') if isinstance(body.get('data'), dict) else body
            status = (data or {}).get('taskStatus') if isinstance(data, dict) else None
            if status == 2:
                return True
            if status == 3:
                return False
            self.wait_fn(1.0)
        return False

    def report_install(self, task: dict, app: dict, existed: int | None = None) -> dict:
        payload = {'taskId': task.get('id'), 'appId': app.get('id'), 'version': VERSION, 'platformType': 1}
        if existed is not None:
            payload['existed'] = existed
        return self._post('/redpacket/userInstallApp', payload)

    def topic(self) -> dict | None:
        raw = self._post('/redpacket/configTopicList', {})
        topics = _data_raw(raw).get('list')
        return topics[0] if isinstance(topics, list) and topics and isinstance(topics[0], dict) else None

    def topic_answer(self, task: dict, topic: dict, answer: str) -> dict:
        return self._post(
            '/redpacket/userTopicAnswer',
            {
                'taskId': int(task.get('id')),
                'topicId': int(topic.get('id')),
                'answer': answer,
                'version': VERSION,
                'platformType': 1,
            },
        )

    # ---------- task handlers ----------
    def _finish(self, task: dict, *, browse: bool = False) -> tuple[str, str]:
        code = str(task.get('taskCode') or '')
        name = str(task.get('taskName') or code)
        raw = self.complete_task(task)
        result = _data_raw(raw)
        if result and result.get('status') not in (None, 1):
            return 'error', f'红包派对任务失败：{name} {_error_text(raw)}'
        if browse:
            self.wait_fn(15.0)
            browse_raw = self.browse(code)
            if _status_raw(browse_raw) != '200':
                return 'error', f'红包派对任务失败：{name} {_error_text(browse_raw, "浏览确认失败")}'
        refreshed = self.refresh_task(code) or {}
        status = refreshed.get('userStatus', task.get('userStatus'))
        if status == 1:
            return 'completed', f'已完成：{name}'
        return 'waiting', f'已登记：{name}（{STATUS_TEXT.get(status, status)}）'

    def _cloud_use(self, task: dict) -> tuple[str, str]:
        name = str(task.get('taskName') or '')
        raw = self.complete_task(task)
        if _data_raw(raw).get('status') not in (None, 1):
            return 'error', f'红包派对任务失败：{name} {_error_text(raw)}'
        if self.cloud_phones():
            self.rcs_token()
        refreshed = self.refresh_task(str(task.get('taskCode') or '')) or {}
        if refreshed.get('userStatus') == 1:
            return 'completed', f'已完成：{name}'
        return 'waiting', f'需手动完成：{name}（需云机内实际使用）'

    def _install_app(self, task: dict) -> tuple[str, str]:
        name = str(task.get('taskName') or '')
        raw = self.complete_task(task)
        if _data_raw(raw).get('status') not in (None, 1):
            return 'error', f'红包派对任务失败：{name} {_error_text(raw)}'
        phones = self.cloud_phones()
        if not phones:
            return 'waiting', f'需手动完成：{name}（无云手机）'
        phone = next(
            (item for item in phones if ((item.get('subsProdInstances') or [{}])[0]).get('lockStatus') != 'Y'),
            phones[0],
        )
        instance_id = phone.get('instanceId')
        if not instance_id or ((phone.get('subsProdInstances') or [{}])[0]).get('lockStatus') == 'Y':
            return 'waiting', f'需手动完成：{name}（云机锁屏）'
        apps = self.app_list()
        if not apps:
            return 'error', f'红包派对任务失败：{name} 应用列表为空'
        hw = self.hw_token()
        if not hw:
            return 'error', f'红包派对任务失败：{name} hwToken获取失败'
        code = str(task.get('taskCode') or '')
        for app in apps:
            if not isinstance(app, dict) or not app.get('packageName'):
                continue
            if self.install_status(hw, instance_id, app['packageName']) == 2:
                self.report_install(task, app, existed=1)
                if (self.refresh_task(code) or {}).get('userStatus') == 1:
                    return 'completed', f'已完成：{name}'
                continue
            result = self.apk_install(hw, instance_id, app.get('packageId'))
            if not result:
                continue
            if self.poll_install(hw, result.get('taskId')):
                self.report_install(task, app)
                if (self.refresh_task(code) or {}).get('userStatus') == 1:
                    return 'completed', f'已完成：{name}'
                return 'waiting', f"已安装应用：{app.get('apkName') or app['packageName']}"
        return 'error', f'红包派对任务失败：{name} 未找到可安装应用'

    def _answer(self, task: dict) -> tuple[str, str]:
        name = str(task.get('taskName') or '')
        raw = self.complete_task(task)
        if _data_raw(raw).get('status') not in (None, 1):
            return 'error', f'红包派对任务失败：{name} {_error_text(raw)}'
        topic = None
        question = ''
        answer_text = ''
        for _ in range(15):
            topic = self.topic()
            if not topic:
                return 'error', f'红包派对任务失败：{name} 题库为空'
            question = str(topic.get('topicContent') or '')
            answer_text = KNOWN_ANSWERS.get(question, '')
            try:
                options = json.loads(topic.get('topicOption') or '[]')
            except (TypeError, ValueError):
                options = []
            if answer_text and isinstance(options, list) and answer_text in options:
                break
            self.wait_fn(0.2)
        else:
            return 'waiting', f'需手动完成：{name}（未知题目: {question}）'
        answer = 'ABCD'[options.index(answer_text)]
        answered = self.topic_answer(task, topic, answer)
        if _status_raw(answered) == '200' and _data_raw(answered).get('status') == 1:
            return 'completed', f'已完成：{name}'
        return 'error', f'红包派对任务失败：{name} {_error_text(answered)}'

    def _use_app(self, task: dict) -> tuple[str, str]:
        """MONTHLY_6「体验任意一款云应用」：先走完成+浏览确认，未确认再补云机侧调用（取 rcsToken）。"""
        name = str(task.get('taskName') or task.get('taskCode') or '')
        state, message = self._finish(task, browse=True)
        if state == 'completed':
            return state, message
        try:
            if self.cloud_phones():
                self.rcs_token()
            refreshed = self.refresh_task(str(task.get('taskCode') or '')) or {}
            if refreshed.get('userStatus') == 1:
                return 'completed', f'已完成：{name}'
        except CheckinError as error:
            return state, f'{message}（云机侧：{error}）'
        return state, message

    def _dispatch(self, task: dict) -> tuple[str, str]:
        code = str(task.get('taskCode') or '')
        name = str(task.get('taskName') or code)
        try:
            status = int(task.get('userStatus') or 0)
        except (TypeError, ValueError):
            status = 0
        if status == 1:
            return 'completed', f'已完成：{name}'
        if status in (3, 4):
            return 'waiting', f'暂不可做：{name}（{STATUS_TEXT.get(status, status)}）'
        try:
            if code in BROWSE_TASKS:
                return self._finish(task, browse=True)
            if code in DIRECT_TASKS:
                return self._finish(task)
            if code == 'DAILY_1':
                return self._cloud_use(task)
            if code == 'MONTHLY_2':
                return self._install_app(task)
            if code == 'MONTHLY_3':
                return self._answer(task)
            if code == 'MONTHLY_6':
                return self._use_app(task)
        except CheckinError as error:
            return 'error', f'红包派对任务失败：{name} {error}'
        reason = MANUAL_TASKS.get(code, f'未知任务 {code}')
        return 'waiting', f'需手动完成：{name}（{reason}）'

    def run(self) -> list[tuple[str, str]]:
        """登录后执行红包派对签到与全部可自动任务，返回 (state, message) 列表。"""
        messages: list[tuple[str, str]] = []
        self.login()
        groups = self.task_list()
        balance = self.account_info()
        if balance:
            messages.append(('completed', balance))
        today = None
        for item in groups.get('configTaskSignList') or []:
            if isinstance(item, dict) and item.get('isToday') == 1:
                today = item
                break
        if today is not None:
            try:
                status = int(today.get('status') or 0)
            except (TypeError, ValueError):
                status = 0
            amount = today.get('signAmount')
            suffix = ''
            if amount:
                try:
                    suffix = f'（{float(amount) / 100:.2f}元）'
                except (TypeError, ValueError):
                    suffix = ''
            if status == 1:
                messages.append(('completed', f'已完成：每日签到{suffix}'))
            elif status == 0:
                try:
                    ok = self.user_sign()
                except CheckinError as error:
                    messages.append(('error', f'红包派对签到失败：{error}'))
                else:
                    messages.append(('completed', f'已完成：每日签到{suffix}') if ok else ('error', '红包派对签到失败：接口未确认'))
                    if ok:
                        reward = self.toast_info('SIGN_1')
                        if reward:
                            messages.append(('completed', reward))
            else:
                messages.append(('waiting', f'暂不可做：每日签到（{STATUS_TEXT.get(status, status)}）'))
        for group, title in GROUPS:
            tasks = groups.get(group) or []
            if not isinstance(tasks, list) or not tasks:
                continue
            for task in tasks:
                if not isinstance(task, dict):
                    continue
                state, message = self._dispatch(task)
                messages.append((state, f'{title}｜{message}' if title not in message else message))
                if state == 'completed' and '已完成：' in message:
                    reward = self.toast_info(str(task.get('taskCode') or ''))
                    if reward:
                        messages.append(('completed', f'{title}｜{reward}'))
        after = self.account_info()
        if after and after != balance:
            messages.append(('completed', after))
        return messages
