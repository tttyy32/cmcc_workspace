"""Official China Mobile Cloud AI-helper H5 client (tasks 609 and 547).

Reuses `cloud:ai` CredentialCache scope (`Basic mobile:...`), decrypts login data with
cryptography AES-128-ECB, and persists write-ahead journals in encrypted SQLite via
caller-supplied callbacks rather than project-local files.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
from datetime import datetime
import json
import re
import uuid

from features.checkin.client import CheckinError
from recharge.cmcc import SHANGHAI
from workspace.feature_runtime import feature_running
from workspace.http_transport import RequestException, requests

from .common import (
    AI_CREDENTIAL_SCOPE,
    CloudTaskUnavailable,
    DEFAULT_USER_AGENT,
    decrypt_login_data,
    request_cloud_ticket,
    today_cn,
    valid_identifier,
    valid_secret,
)

USER_LOGIN = 'https://user-njs.yun.139.com/user/thirdlogin'
BASE = 'https://ai.yun.139.com/api/outer'
ENTRY = 'https://yun.139.com/ai-helper/'
H5_VERSION = '2.3.5'
SOURCE_CHANNEL = '10104'
DEVICE_INFO = '||36|2.3.5|chrome|120|||windows 10||zh-CN|||'

CONFIG = '/assistant/chat/config/get'
ACCREDIT = '/assistant/accredit/get'
PROTOCOL = '/assistant/accredit/protocol/get'
POLL = '/assistant/chat/v2/pollingUpdate'
HISTORY = '/assistant/chat/v2/list'
CONTENT = '/assistant/chat/v2/contentList'
KNOWLEDGE_PREFIX = '/assistant/knowledge/personal/v2'
SQUARE = KNOWLEDGE_PREFIX + '/square/list'
JOIN_STATUS = KNOWLEDGE_PREFIX + '/base/share/get'
BASE_LIST = KNOWLEDGE_PREFIX + '/base/list'
JOIN = KNOWLEDGE_PREFIX + '/base/share/join'
CHAT = '/assistant/chat/v2/add'
READ_PATHS = frozenset((CONFIG, ACCREDIT, PROTOCOL, POLL, HISTORY, CONTENT, SQUARE, JOIN_STATUS, BASE_LIST))
CHECK_PROMPT = '云盘脚本功能验证（%s）：请只回复“测试成功”。'
_AI_AUTH_FAILURE_CODES = frozenset({'401', '1000', '1001', '2001', '9999'})


def task_period(task: dict, *, now: datetime | None = None) -> str:
    if not isinstance(task, dict) or type(task.get('id')) is not int or task['id'] not in (609, 547):
        raise CheckinError('未核验的云盘 AI 任务。', 'UPSTREAM_FORMAT', 409)
    day = today_cn(now)
    limit = task.get('limitType')
    if limit == 'MONTH':
        return day[:6]
    if limit == 'DAY':
        return day
    if limit == 'EVER':
        return 'ever'
    raise CheckinError('云盘 AI 任务周期尚未核验，未执行。', 'UPSTREAM_FORMAT', 409)


def _input_time(now: datetime) -> str:
    current = now.astimezone(SHANGHAI)
    return current.strftime('%Y-%m-%dT%H:%M:%S.') + '%02d' % (current.microsecond // 10000) + '+08:00'


class CloudAiClient:
    """Official AI-helper client with `cloud:ai` credential reuse and SQLite journals."""

    def __init__(
        self,
        credentials,
        cache,
        *,
        recover=None,
        now=None,
        progress=lambda _msg: None,
        load_journal=lambda _task_id, _period: None,
        create_journal=lambda _task_id, _period, _entry: True,
        update_journal=lambda _task_id, _period, _entry: None,
        session_factory=None,
    ):
        self.credentials = credentials
        self.cache = cache
        self.recover = recover
        self.now = now or (lambda: datetime.now(SHANGHAI))
        self.progress = progress
        self.load_journal = load_journal
        self.create_journal = create_journal
        self.update_journal = update_journal
        self.session_factory = session_factory or (lambda: requests.Session(impersonate='chrome120'))
        self.session = None
        self.account = ''
        self.user_id = ''

    @staticmethod
    def _base_headers() -> dict[str, str]:
        return {
            'User-Agent': DEFAULT_USER_AGENT,
            'Accept': 'application/json',
            'Content-Type': 'application/json;charset=UTF-8',
            'Origin': 'https://yun.139.com',
            'Referer': ENTRY,
            'x-yun-api-version': 'v1',
            'x-yun-app-channel': '101',
            'x-yun-client-info': DEVICE_INFO,
            'x-DeviceInfo': DEVICE_INFO,
        }

    def _authenticate(self, session, snapshot) -> dict:
        _, ticket = request_cloud_ticket(
            self.credentials,
            recover=self.recover,
            expected_phone=snapshot['phone'],
        )
        phone = snapshot['phone']
        body = {
            'cpid': '255',
            'puzzleCodePivotal': 'CREATPUZZLE03F9A',
            'userZonePivotal': 'qPqDw263XgFgL3u8',
            'clienttype': '937',
            'coolFlagPivotal': 'h7DLzCTAjn+altjy2a9E9FSt7AC6pmx1',
            'coolFlagTerminalType': '3',
            'dycpwd': ticket,
            'loginStyle': 'passTmpTicker',
            'extInfo': {'ifOpenAccount': 0},
            'pintype': '13',
            'clientCode': '10805',
        }
        headers = {
            'Accept': 'application/json',
            'Content-Type': 'application/json;charset=UTF-8',
            'Origin': 'https://yun.139.com',
            'Referer': ENTRY,
            'x-MM-Source': '001',
            'x-NetType': '',
            'x-huawei-channelSrc': '10000023',
            'x-DeviceInfo': DEVICE_INFO,
            'x-yun-tid': str(uuid.uuid4()),
        }
        result = self._raw_send(
            session,
            USER_LOGIN,
            body,
            '登录官方云盘 AI 助手 H5',
            read_only=True,
            headers=headers,
            allow_recover=False,
        )
        if not isinstance(result, str):
            raise CheckinError('云盘 AI 助手登录响应不是官方加密账户信息。', 'UPSTREAM_FORMAT', 409)
        account = decrypt_login_data(result)
        if account.get('account') != phone:
            raise CheckinError('云盘 AI 助手登录返回账号与当前号码不一致。', 'ACCOUNT_MISMATCH', 409)
        token = valid_secret(account.get('authToken'), '云盘 AI 助手会话')
        user_id = valid_identifier(account.get('userDomainId'), '云盘 AI 助手用户编号')
        session.headers['Authorization'] = 'Basic ' + base64.b64encode(('mobile:' + phone + ':' + token).encode('utf-8')).decode('ascii')
        return {'user_id': user_id}

    @contextmanager
    def connect(self):
        snapshot = self.credentials()
        if not isinstance(snapshot, dict) or not snapshot.get('phone') or not snapshot.get('cookie'):
            raise CheckinError('共享 APP 登录不可用，请在账号管理重新登录。', 'APP_LOGIN_REQUIRED', 401)
        if not re.fullmatch(r'1\d{10}', str(snapshot['phone'])):
            raise CheckinError('云盘 AI 助手账号格式不正确。', 'UPSTREAM_FORMAT', 409)
        session = self.session_factory()
        session.cookies.clear()
        session.headers.update(self._base_headers())
        try:
            if self.cache is not None:
                meta = self.cache.connect(
                    AI_CREDENTIAL_SCOPE,
                    snapshot,
                    session,
                    lambda: self._authenticate(session, snapshot),
                    headers=('Authorization',),
                )
            else:
                meta = self._authenticate(session, snapshot)
            self.session = session
            self.account = snapshot['phone']
            self.user_id = (meta or {}).get('user_id') or ''
            yield self
        finally:
            self.session = None
            self.account = ''
            self.user_id = ''
            try:
                session.cookies.clear()
                session.close()
            except Exception:
                pass

    def _raw_send(self, session, url: str, payload: dict, stage: str, *, read_only: bool, headers: dict, allow_recover: bool = True):
        if not feature_running():
            raise CheckinError('云盘任务已停止。', 'STOPPED', 409)
        try:
            response = session.post(url, json=payload, headers=headers, timeout=(10, 25), allow_redirects=False)
        except RequestException as error:
            raise CheckinError(
                f'{stage}连接中断，请核对官方进度。',
                'RESULT_UNCERTAIN' if not read_only else 'UPSTREAM_NETWORK',
                502,
                uncertain=not read_only,
            ) from error
        if response.status_code == 401:
            if read_only and allow_recover and self.cache is not None and hasattr(session, '_credential_binding'):
                if self.cache.recover(session):
                    self.user_id = (getattr(session, '_credential_data', None) or {}).get('user_id') or self.user_id
                    rebuilt = {**headers, 'Authorization': session.headers.get('Authorization', ''), 'x-yun-tid': str(uuid.uuid4())}
                    if 'userId' in payload and self.user_id:
                        payload = {**payload, 'userId': self.user_id}
                    return self._raw_send(session, url, payload, stage, read_only=read_only, headers=rebuilt, allow_recover=False)
            raise CheckinError(f'{stage}会话失效，请重新查询。', 'CLOUD_LOGIN_REQUIRED', 401, uncertain=not read_only)
        if response.status_code != 200:
            raise CheckinError(f'{stage} HTTP {response.status_code}。', 'UPSTREAM_REJECTED', 409, uncertain=not read_only)
        try:
            result = response.json()
        except (ValueError, TypeError) as error:
            raise CheckinError(f'{stage}返回非 JSON。', 'UPSTREAM_FORMAT', 409, uncertain=not read_only) from error
        if not isinstance(result, dict) or result.get('success') is not True or result.get('code') != '0000':
            code = result.get('code') if isinstance(result, dict) else None
            code_str = str(code) if code is not None else ''
            if read_only and allow_recover and code_str in _AI_AUTH_FAILURE_CODES and self.cache is not None and hasattr(session, '_credential_binding'):
                if self.cache.recover(session):
                    self.user_id = (getattr(session, '_credential_data', None) or {}).get('user_id') or self.user_id
                    rebuilt = {**headers, 'Authorization': session.headers.get('Authorization', ''), 'x-yun-tid': str(uuid.uuid4())}
                    if 'userId' in payload and self.user_id:
                        payload = {**payload, 'userId': self.user_id}
                    return self._raw_send(session, url, payload, stage, read_only=read_only, headers=rebuilt, allow_recover=False)
            safe = code_str if re.fullmatch(r'[A-Za-z0-9_-]{1,24}', code_str) else '未知'
            raise CheckinError(f'{stage}未获官方成功确认（code={safe}）。', 'UPSTREAM_REJECTED', 409)
        return result.get('data')

    def _request(self, path: str, payload: dict, *, read_only: bool = True):
        if not ((read_only is True and path in READ_PATHS) or (read_only is False and path == JOIN)):
            raise CheckinError('未核验的云盘 AI 助手接口，未发送请求。', 'UPSTREAM_FORMAT', 409)
        if path == JOIN and (
            not isinstance(payload, dict)
            or set(payload) != {'sourceChannel', 'userId', 'baseId'}
            or payload.get('sourceChannel') != SOURCE_CHANNEL
            or payload.get('userId') != self.user_id
        ):
            raise CheckinError('云盘知识库加入请求与官方页面不一致，未发送。', 'UPSTREAM_FORMAT', 409)
        headers = {**dict(self.session.headers), 'x-yun-tid': str(uuid.uuid4())}
        if path == CONFIG:
            headers.update({'x-yun-api-version': 'v2', 'x-yun-app-channel': SOURCE_CHANNEL})
        return self._raw_send(
            self.session,
            BASE + path,
            payload,
            '加入真实公开云盘知识库' if path == JOIN else '查询官方云盘 AI 助手状态',
            read_only=read_only,
            headers=headers,
        )

    def _identity(self, extra: dict | None = None) -> dict:
        value = {'sourceChannel': SOURCE_CHANNEL, 'userId': self.user_id}
        if extra:
            if any(k in extra for k in ('sourceChannel', 'userId')):
                raise CheckinError('云盘 AI 助手请求不能覆盖当前账号或真实来源。', 'UPSTREAM_FORMAT', 409)
            value.update(extra)
        return value

    def config(self) -> dict:
        result = self._request(CONFIG, self._identity())
        if not isinstance(result, dict) or not isinstance(result.get('modelList'), list):
            raise CheckinError('云盘 AI 助手模型配置格式不正确。', 'UPSTREAM_FORMAT', 409)
        return result

    def accredit(self) -> dict:
        result = self._request(ACCREDIT, {'sourceBusiness': 1})
        if not isinstance(result, dict) or type(result.get('authStatus')) is not int or result['authStatus'] not in (0, 1):
            raise CheckinError('云盘 AI 助手授权状态格式不正确。', 'UPSTREAM_FORMAT', 409)
        return result

    def square(self) -> dict:
        result = self._request(SQUARE, self._identity())
        if not isinstance(result, dict) or not isinstance(result.get('list'), list):
            raise CheckinError('云盘知识库广场列表格式不正确。', 'UPSTREAM_FORMAT', 409)
        return result

    def join_status(self, base_id: str) -> dict:
        result = self._request(JOIN_STATUS, self._identity({'baseId': valid_identifier(base_id, '知识库编号')}))
        if not isinstance(result, dict) or type(result.get('isJoined')) is not bool:
            raise CheckinError('云盘知识库加入状态格式不正确。', 'UPSTREAM_FORMAT', 409)
        return result

    def joined_bases(self) -> list[dict]:
        values: list[dict] = []
        cursor = None
        seen: set[str] = set()
        for _ in range(10):
            result = self._request(
                BASE_LIST,
                self._identity({'baseType': 2, 'pageInfo': {'pageCursor': cursor, 'pageSize': 30, 'needTotalCount': 1}}),
            )
            if not isinstance(result, dict) or 'baseList' not in result:
                raise CheckinError('云盘已加入知识库列表格式不正确。', 'UPSTREAM_FORMAT', 409)
            rows = result['baseList']
            if rows is None:
                if (
                    'nextPageCursor' not in result
                    or result['nextPageCursor'] is not None
                    or 'totalCount' not in result
                    or result['totalCount'] is not None
                ):
                    raise CheckinError('云盘空知识库列表与官方空状态不一致。', 'UPSTREAM_FORMAT', 409)
                rows = []
            if not isinstance(rows, list):
                raise CheckinError('云盘已加入知识库列表格式不正确。', 'UPSTREAM_FORMAT', 409)
            for row in rows:
                if not isinstance(row, dict):
                    raise CheckinError('云盘已加入知识库记录格式不正确。', 'UPSTREAM_FORMAT', 409)
                base_id = valid_identifier(row.get('baseId'), '已加入知识库编号')
                if any(item.get('baseId') == base_id for item in values):
                    raise CheckinError('云盘已加入知识库记录重复。', 'UPSTREAM_FORMAT', 409)
                values.append(row)
            cursor = result.get('nextPageCursor')
            if not cursor:
                return values
            if not isinstance(cursor, str) or cursor in seen:
                raise CheckinError('云盘已加入知识库翻页状态不正确。', 'UPSTREAM_FORMAT', 409)
            seen.add(cursor)
        raise CheckinError('云盘已加入知识库超过核验页数，未执行新加入。', 'UPSTREAM_FORMAT', 409)

    @staticmethod
    def _free_model(config: dict) -> dict:
        rows = config.get('modelList')
        if not isinstance(rows, list) or not rows or any(not isinstance(row, dict) for row in rows):
            raise CheckinError('云盘 AI 助手未返回可核验的模型。', 'UPSTREAM_FORMAT', 409)
        if any(type(row.get('defaultMode')) is not int or row['defaultMode'] not in (0, 1) for row in rows):
            raise CheckinError('云盘 AI 助手默认模型状态格式不正确。', 'UPSTREAM_FORMAT', 409)
        defaults = [row for row in rows if row['defaultMode'] == 1]
        if len(defaults) > 1:
            raise CheckinError('云盘 AI 助手默认模型重复，未发送对话。', 'UPSTREAM_FORMAT', 409)
        model = defaults[0] if defaults else rows[0]
        if type(model.get('paid')) is not bool:
            raise CheckinError('云盘 AI 助手当前默认模型未确认免费，未发送对话。', 'UPSTREAM_FORMAT', 409)
        valid_identifier(model.get('modelType'), '云盘 AI 模型编号')
        if type(model.get('maxInputLength')) is not int or model['maxInputLength'] <= 0:
            raise CheckinError('云盘 AI 助手模型输入限制格式不正确。', 'UPSTREAM_FORMAT', 409)
        for field in ('enableNetworkSearch', 'enableSetThinking'):
            if type(model.get(field)) is not bool:
                raise CheckinError('云盘 AI 助手模型能力格式不正确。', 'UPSTREAM_FORMAT', 409)
        for field in ('networkSearchStatus', 'modelThinkingStatus'):
            if type(config.get(field)) is not bool:
                raise CheckinError('云盘 AI 助手模型开关格式不正确。', 'UPSTREAM_FORMAT', 409)
        if model['paid']:
            raise CloudTaskUnavailable('云盘 AI 助手当前默认模型需要付费。')
        return model

    def task_availability(self, task: dict) -> str | None:
        period = task_period(task, now=self.now())
        if self.load_journal(task['id'], period) is not None:
            return None
        if self.accredit()['authStatus'] != 1:
            return '云盘 AI 助手需要本人完成真实授权，当前未授权'
        if task['id'] == 609:
            try:
                self._free_model(self.config())
            except CloudTaskUnavailable as error:
                return str(error)
        elif self._available_public_base() is None:
            return '当前没有可免费直接加入的新公开知识库'
        return None

    def _chat_body(self, prompt: str, config: dict) -> tuple[dict, dict]:
        model = self._free_model(config)
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > min(model['maxInputLength'], 600):
            raise CheckinError('云盘 AI 助手测试问题超出实际模型限制。', 'UPSTREAM_FORMAT', 409)
        dialogue = {
            'dialogue': prompt,
            'prompt': '',
            'inputTime': _input_time(self.now()),
            'enableForceLlm': False,
            'enableForceNetworkSearch': model['enableNetworkSearch'] and config['networkSearchStatus'],
            'enableModelThinking': model['enableSetThinking'] and config['modelThinkingStatus'],
            'enableAllNetworkSearch': False,
            'enableKnowledgeAndNetworkSearch': False,
            'enableRegenerate': False,
            'versionInfo': {'h5Version': H5_VERSION},
            'extInfo': '{}',
            'sortInfo': {},
            'attachment': {},
            'toolSetting': {'imageToolSetting': {'enableLlmDescribe': True}},
        }
        return (
            self._identity({
                'sessionId': '',
                'applicationType': 'chat',
                'applicationId': '',
                'dialogueInput': dialogue,
            }),
            model,
        )

    def _chat_request(self, body: dict, on_data=None) -> dict:
        if not feature_running():
            raise CheckinError('云盘任务已停止。', 'STOPPED', 409)
        headers = {
            **dict(self.session.headers),
            'Accept': 'text/event-stream',
            'x-yun-app-channel': SOURCE_CHANNEL,
            'x-yun-tid': str(uuid.uuid4()),
        }
        try:
            response = self.session.post(BASE + CHAT, json=body, headers=headers, timeout=(10, 45), allow_redirects=False)
        except RequestException as error:
            raise CheckinError('云盘 AI 问答连接中断，未重复提问。', 'RESULT_UNCERTAIN', 502, uncertain=True) from error
        if response.status_code != 200:
            raise CheckinError(f'云盘 AI 问答 HTTP {response.status_code}，未重复提问。', 'UPSTREAM_REJECTED', 409, uncertain=True)
        content_type = response.headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
        if content_type != 'text/event-stream':
            raise CheckinError('云盘 AI 问答未返回官方事件流，未重复提问。', 'UPSTREAM_FORMAT', 409, uncertain=True)
        return self._parse_sse(response.text, on_data)

    @staticmethod
    def _parse_sse(raw: str, on_data=None) -> dict:
        if not isinstance(raw, str) or len(raw) > 512000:
            raise CheckinError('云盘 AI 回答事件流大小或格式不正确。', 'UPSTREAM_FORMAT', 409)
        answer: list[str] = []
        completed = False
        dialogue_id = ''
        session_id = ''
        model_type = ''
        for block in re.split(r'\r?\n\r?\n', raw.lstrip('\ufeff')):
            pieces = [line[5:].lstrip(' ') for line in block.splitlines() if line.startswith('data:')]
            if not pieces:
                continue
            payload = '\n'.join(pieces)
            if payload == '[DONE]':
                continue
            try:
                event = json.loads(payload)
            except ValueError as error:
                raise CheckinError('云盘 AI 回答事件格式不正确，未重复提问。', 'UPSTREAM_FORMAT', 409) from error
            if not isinstance(event, dict) or event.get('success') is not True or event.get('code') != '0000':
                code = event.get('code') if isinstance(event, dict) else None
                safe = code if isinstance(code, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,24}', code) else '未知'
                raise CheckinError(f'云盘 AI 回答未成功（code={safe}），未重复提问。', 'UPSTREAM_REJECTED', 409)
            data = event.get('data')
            if not isinstance(data, dict):
                raise CheckinError('云盘 AI 回答内容格式不正确，未重复提问。', 'UPSTREAM_FORMAT', 409)
            for key, previous in (('dialogueId', dialogue_id), ('sessionId', session_id)):
                if data.get(key):
                    value = valid_identifier(data[key], '云盘 AI 实际对话编号')
                    if previous and previous != value:
                        raise CheckinError('云盘 AI 回答跨越不同对话，未确认。', 'UPSTREAM_FORMAT', 409)
                    if key == 'dialogueId':
                        dialogue_id = value
                    else:
                        session_id = value
            if on_data is not None:
                on_data(data)
            flow = data.get('flowResult') or {}
            if not isinstance(flow, dict):
                raise CheckinError('云盘 AI 回答流程格式不正确。', 'UPSTREAM_FORMAT', 409)
            if (
                data.get('finishReason') == 'error'
                or flow.get('finishReason') == 'error'
                or flow.get('errorCode') not in (None, '', '0000')
            ):
                raise CheckinError('云盘 AI 服务端报告回答失败，未重复提问。', 'UPSTREAM_REJECTED', 409)
            if type(flow.get('resultType')) is int and flow['resultType'] in (1, 5):
                text = flow.get('outContent')
                if text is not None and not isinstance(text, str):
                    raise CheckinError('云盘 AI 回答文本格式不正确。', 'UPSTREAM_FORMAT', 409)
                if text:
                    answer.append(text)
                if flow.get('modelType'):
                    model_type = valid_identifier(flow['modelType'], '云盘 AI 实际回答模型')
            completed = completed or data.get('finishReason') == 'stop' or flow.get('finishReason') == 'stop'
        return {
            'answer': ''.join(answer),
            'completed': completed,
            'dialogue_id': dialogue_id,
            'session_id': session_id,
            'model_type': model_type,
        }

    def _poll_reply(self, dialogue_id: str, expected_prompt: str | None = None) -> dict:
        dialogue_id = valid_identifier(dialogue_id, '云盘 AI 实际对话编号')
        result = self._request(POLL, {'userId': self.user_id, 'dialogueId': dialogue_id})
        if not isinstance(result, dict) or result.get('dialogueId') != dialogue_id or result.get('userId') != self.user_id:
            raise CheckinError('云盘 AI 对话复查身份未确认，未重复提问。', 'VERIFY_MISMATCH', 409)
        if expected_prompt:
            original = result.get('dialogueInputInfo')
            if not isinstance(original, dict) or original.get('dialogue') != expected_prompt:
                raise CheckinError('云盘 AI 对话复查问题与本次真实请求不一致，未重复提问。', 'VERIFY_MISMATCH', 409)
        outputs = result.get('outputList') or []
        if not isinstance(outputs, list) or any(not isinstance(row, dict) for row in outputs):
            raise CheckinError('云盘 AI 对话复查回答格式不正确。', 'UPSTREAM_FORMAT', 409)
        text_outputs = [row for row in outputs if type(row.get('resultType')) is int and row['resultType'] in (1, 5)]
        if any(row.get('errorCode') != '0000' or not isinstance(row.get('outContent'), str) for row in text_outputs):
            raise CheckinError('云盘 AI 对话复查报告回答失败，未重复提问。', 'UPSTREAM_REJECTED', 409)
        text = ''.join(row['outContent'] for row in text_outputs)
        if type(result.get('status')) is not int or result['status'] != 3 or not text.strip():
            raise CheckinError('云盘 AI 回答尚未由服务端复查确认，未重复提问。', 'RESULT_UNCERTAIN', 409, uncertain=True)
        return {
            'answer': text,
            'completed': True,
            'dialogue_id': dialogue_id,
            'session_id': valid_identifier(result.get('sessionId'), '云盘 AI 实际会话编号'),
            'model_type': result.get('modelType') or '',
        }

    def chat_check(self, task: dict, *, before_send=None) -> dict:
        if not isinstance(task, dict) or task.get('id') != 609:
            raise CheckinError('未核验的云盘 AI 问答任务。', 'UPSTREAM_FORMAT', 409)
        period = task_period(task, now=self.now())
        existing = self.load_journal(609, period)
        if self.accredit()['authStatus'] != 1:
            if existing is not None:
                raise CheckinError('云盘 AI 助手尚未真实授权，未发送测试问题。', 'UPSTREAM_REJECTED', 409)
            raise CloudTaskUnavailable('云盘 AI 助手尚未真实授权，未发送测试问题。')
        if existing is not None:
            journal = dict(existing)
            if not journal.get('dialogue_id'):
                raise CheckinError('本周期已有云盘 AI 问答请求记录但回答未确认，未重复提问。', 'RESULT_UNCERTAIN', 409, uncertain=True)
            reply = self._poll_reply(journal['dialogue_id'], journal.get('prompt'))
            created = False
        else:
            config = self.config()
            label = period[:4] + '-' + period[4:] if re.fullmatch(r'\d{6,8}', period) else period
            prompt = CHECK_PROMPT % label
            body, model = self._chat_body(prompt, config)
            journal = {
                'task_id': 609,
                'period': period,
                'state': 'dispatch_started',
                'prompt': prompt,
                'input_time': body['dialogueInput']['inputTime'],
                'model_type': model['modelType'],
                'free_model': True,
            }
            if not self.create_journal(609, period, journal):
                raise CheckinError('本周期云盘 AI 问答已有请求记录，未并发重复执行。', 'RESULT_UNCERTAIN', 409, uncertain=True)
            if before_send is not None:
                before_send()

            def save_ids(data):
                changed = False
                for key, target in (('dialogueId', 'dialogue_id'), ('sessionId', 'session_id')):
                    if data.get(key) and journal.get(target) != data[key]:
                        journal[target] = valid_identifier(data[key], '云盘 AI 实际对话编号')
                        changed = True
                if changed:
                    self.update_journal(609, period, journal)

            try:
                reply = self._chat_request(body, save_ids)
            except CheckinError as error:
                if not error.uncertain or not journal.get('dialogue_id'):
                    raise
                self.progress('AI 回答连接中断，仅查询实际对话，未重复提问。')
                reply = self._poll_reply(journal['dialogue_id'], journal.get('prompt'))
            if not reply['completed'] and reply['dialogue_id']:
                self.progress('AI 事件流尚未完成，仅查询实际对话，未重复提问。')
                reply = self._poll_reply(reply['dialogue_id'], journal.get('prompt'))
            created = True

        if not reply['completed'] or not reply['answer'].strip() or not reply['dialogue_id'] or not reply['session_id']:
            raise CheckinError('云盘 AI 助手未确认实际完整回答，未重复提问。', 'RESULT_UNCERTAIN', 409, uncertain=True)
        journal.update(
            state='server_confirmed',
            answer=reply['answer'],
            dialogue_id=reply['dialogue_id'],
            session_id=reply['session_id'],
            response_model=reply['model_type'],
        )
        self.update_journal(609, period, journal)
        return {
            'created': created,
            'answered': True,
            'free_model': journal.get('free_model') is True,
            'answer': reply['answer'],
            'period': period,
        }

    def quick_chat(self, prompt: str = '你好') -> str:
        """算力大作战 aiAssistant 任务：发一条普通对话（不写任务 609 的周期 journal）。"""
        config = self.config()
        body, _model = self._chat_body(prompt, config)
        reply = self._chat_request(body)
        if not reply.get('completed') and reply.get('dialogue_id'):
            reply = self._poll_reply(reply['dialogue_id'])
        if not reply.get('completed'):
            raise CheckinError('云盘 AI 对话未确认完成，未重复提问。', 'RESULT_UNCERTAIN', 409, uncertain=True)
        return '已与云盘 AI 助手完成一次对话'

    @staticmethod
    def _public_base(row: dict) -> bool:
        if not isinstance(row, dict):
            return False
        return (
            type(row.get('openLevel')) is int and row['openLevel'] == 1
            and type(row.get('squareStatus')) is int and row['squareStatus'] == 1
            and type(row.get('squareAuditStatus')) is int and row['squareAuditStatus'] == 5
            and type(row.get('permissionType')) is int and row['permissionType'] in (2, 3)
            and (row.get('sponsorStatus') is None or (type(row.get('sponsorStatus')) is int and row['sponsorStatus'] == 0))
            and row.get('paid', False) is False
            and isinstance(row.get('name'), str) and bool(row['name'].strip())
        )

    def _available_public_base(self) -> dict | None:
        joined_ids = {row['baseId'] for row in self.joined_bases()}
        for row in self.square()['list']:
            if not isinstance(row, dict):
                raise CheckinError('云盘知识库广场项目格式不正确。', 'UPSTREAM_FORMAT', 409)
            base_id = valid_identifier(row.get('baseId'), '公开知识库编号')
            if not isinstance(row.get('name'), str) or not row['name'].strip():
                raise CheckinError('云盘知识库名称格式不正确。', 'UPSTREAM_FORMAT', 409)
            for field in ('openLevel', 'squareStatus', 'squareAuditStatus', 'permissionType'):
                if type(row.get(field)) is not int:
                    raise CheckinError('云盘知识库公开资格字段格式不正确。', 'UPSTREAM_FORMAT', 409)
            if (row.get('sponsorStatus') is not None and type(row['sponsorStatus']) is not int) or type(row.get('paid', False)) is not bool:
                raise CheckinError('云盘知识库付费或审核资格格式不正确。', 'UPSTREAM_FORMAT', 409)
            if not self._public_base(row) or base_id in joined_ids:
                continue
            status = self.join_status(base_id)
            if status['isJoined']:
                continue
            if status.get('auditStatus') is not None and type(status['auditStatus']) is not int:
                raise CheckinError('云盘知识库加入审核状态格式不正确。', 'UPSTREAM_FORMAT', 409)
            if status.get('auditStatus') == 0:
                continue
            return row
        return None

    def join_check(self, task: dict, *, before_join=None) -> dict:
        if not isinstance(task, dict) or task.get('id') != 547:
            raise CheckinError('未核验的云盘知识库加入任务。', 'UPSTREAM_FORMAT', 409)
        period = task_period(task, now=self.now())
        existing = self.load_journal(547, period)
        if self.accredit()['authStatus'] != 1:
            if existing is not None:
                raise CheckinError('云盘 AI 助手尚未真实授权，未加入知识库。', 'UPSTREAM_REJECTED', 409)
            raise CloudTaskUnavailable('云盘 AI 助手尚未真实授权，未加入知识库。')
        if existing is not None:
            journal = dict(existing)
            base_id = valid_identifier(journal.get('base_id'), '本周期知识库编号')
            if self.join_status(base_id)['isJoined'] is not True:
                raise CheckinError('本周期已有知识库加入请求但服务端尚未确认，未重复加入。', 'RESULT_UNCERTAIN', 409, uncertain=True)
            created = False
        else:
            candidate = self._available_public_base()
            if candidate is None:
                raise CloudTaskUnavailable('本次官方广场未找到可免费直接加入的新公开知识库。')
            base_id = candidate['baseId']
            journal = {
                'task_id': 547,
                'period': period,
                'state': 'dispatch_started',
                'base_id': base_id,
                'base_name': candidate['name'],
                'public_base': True,
                'free_join': True,
            }
            if not self.create_journal(547, period, journal):
                raise CheckinError('本周期云盘知识库加入已有请求记录，未并发重复执行。', 'RESULT_UNCERTAIN', 409, uncertain=True)
            if before_join is not None:
                before_join()
            failure = None
            try:
                self._request(JOIN, self._identity({'baseId': base_id}), read_only=False)
            except CheckinError as error:
                failure = error
                self.progress('知识库加入响应未确认，仅查询实际加入状态，未重复提交。')
            if self.join_status(base_id)['isJoined'] is not True:
                if failure:
                    raise failure
                raise CheckinError('真实知识库加入请求尚未获服务端状态确认，未重复提交。', 'RESULT_UNCERTAIN', 409, uncertain=True)
            created = True

        saved = [row for row in self.joined_bases() if row.get('baseId') == base_id]
        if len(saved) != 1:
            raise CheckinError('实际知识库加入状态存在，但已加入列表未确认保存，未重复提交。', 'VERIFY_MISMATCH', 409)
        journal['state'] = 'server_confirmed'
        self.update_journal(547, period, journal)
        return {
            'created': created,
            'joined': True,
            'server_saved': True,
            'free_join': journal.get('free_join') is True,
            'period': period,
        }
