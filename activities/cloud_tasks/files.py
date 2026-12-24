"""China Mobile Cloud Drive personal file & share client (tasks 106, 522, 434).

Uses cryptography AES-256-CBC / AES-128-ECB, workspace.http_transport, CredentialCache
scope `cloud:file`, and encrypted SQLite write-ahead journal callbacks instead of
project-local marker files.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
from datetime import datetime, timedelta
import hashlib
import json
import re
import time
from urllib.parse import urlsplit

from features.checkin.client import CheckinError
from recharge.cmcc import SHANGHAI
from workspace.feature_runtime import feature_running
from workspace.http_transport import RequestException, requests

from .common import (
    DEFAULT_USER_AGENT,
    FILE_CREDENTIAL_SCOPE,
    decrypt_cool_payload,
    decrypt_login_data,
    encrypt_cool_payload,
    mcloud_sign,
    request_cloud_ticket,
    today_cn,
    valid_identifier,
)

USER_BASE = 'https://user-njs.yun.139.com/user'
FILE_BASE = 'https://personal-kd-njs.yun.139.com/hcy'
WEB_ENTRY = 'https://yun.139.com/w/'
WEB_VERSION = '7.18.1'
SHARE_BASE = 'https://share-kd-njs.yun.139.com/yun-share'
SHARE_LIST = 'https://yun.139.com/orchestration/personalCloud-rebuild/outlink/v1.0/getOutLinkList'

FILE_NAME = 'cmcc-panel-cloud-task-%s.txt'
FILE_TEXT = 'CMCC panel cloud task check.\nDate: %s\n'
MONTH_FOLDER = 'cmcc-panel-cloud-count-%s'
MONTH_FILE_NAME = 'cmcc-panel-cloud-count-%s-%03d.txt'
MONTH_FILE_TEXT = 'CMCC panel cloud upload count check.\nMonth: %s\nFile: %03d\n'
MONTH_FILE_COUNT = 100

_OLD_DAILY_FILE_RE = re.compile(r'^cmcc-panel-cloud-task-(\d{8})\.txt$')
_OLD_MONTH_FOLDER_RE = re.compile(r'^cmcc-panel-cloud-count-(\d{6})$')
_FILE_AUTH_FAILURE_CODES = frozenset({'401', '1000', '1001', '2001', '9999', '0001', '04000000'})


def _transient_share_error(result: dict) -> bool:
    """官方分享接口偶发「服务器内部异常」（1010000500 / 200000500），可安全重读一次。"""
    code = str(result.get('code') or '')
    if code.startswith('10100005'):
        return True
    data = result.get('data')
    nested = data.get('result') if isinstance(data, dict) else None
    result_code = str(nested.get('resultCode') or '') if isinstance(nested, dict) else ''
    return result_code.startswith('2000005')
# 48x48 灰度 JPEG，仅用于算力大作战 uploadPhoto 任务（不是用户文件）
PHOTO_TASK_NAME = 'cmcc-panel-tokenpk-photo-%s.jpg'
PHOTO_TASK_BYTES = base64.b64decode(
    '/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDABQODxIPDRQSEBIXFRQYHjIhHhwcHj0sLiQySUBMS0dARkVQWnNiUFVtVkVGZIhlbXd7gYKBTmCNl4x9lnN+gXz/2wBDARUXFx4aHjshITt8U0ZTfHx8fHx8fHx8fHx8fHx8fHx8fHx8fHx8fHx8fHx8fHx8fHx8fHx8fHx8fHx8fHx8fHz/wAARCAAwADADASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwDRoopOWdUT7zevYep/z6V5x0C0VOlnFjMq+a3fdyPwHQUrWcB+6gjPrH8v8uv40rgV6KGVo5PLkIJxkMBgEf5/p60UwCpbIZeZ++4J+AGf/ZjUVPtn8udlPSXG3/eA5/QD8qALlFFFSBXvh+5V+6OuPxO3+RqCpbx9zJCOxDv9OcfqP0qKmgCkIDDBpaKYDHvpLXaGAlQg4zww+p70JqMlw+yNVi4JJPzH8P8AJqvfIz7NqlsZ6DPpTLKN1lJZGA29xWqjHkv1MHKXtLdC6qhemTnqSck/jS0UVkbn/9k='
)


def _upload_flag(value, field: str) -> bool:
    if value is None:
        return False
    if type(value) in (bool, int) and value in (0, 1):
        return bool(value)
    raise CheckinError(
        f'云盘上传申请状态格式不正确（{field} 类型为 {type(value).__name__}），请在云盘核对，未重复上传。',
        'UPSTREAM_FORMAT',
        409,
    )


def _file_url(value) -> str:
    if not isinstance(value, str) or any(ch in value for ch in '\r\n'):
        raise CheckinError('云盘文件地址格式不正确。', 'UPSTREAM_FORMAT', 409)
    try:
        parts = urlsplit(value)
        host, port = parts.hostname or '', parts.port
    except ValueError as error:
        raise CheckinError('云盘文件地址格式不正确。', 'UPSTREAM_FORMAT', 409) from error
    if (
        parts.scheme != 'https'
        or parts.username
        or parts.password
        or port not in (None, 443)
        or parts.fragment
        or not any(host.endswith('.' + suffix) for suffix in ('139.com', '10086.cn', 'aliyuncs.com', 'cmecloud.cn'))
    ):
        raise CheckinError('云盘文件地址不是已核验的官方 HTTPS 服务。', 'UPSTREAM_FORMAT', 409)
    return value


def _share_expiry(value) -> datetime.date:
    if not isinstance(value, str):
        raise CheckinError('面板云盘分享未返回有效到期时间，未重复分享。', 'UPSTREAM_FORMAT', 409)
    for pattern in ('%Y%m%d%H%M%S', '%Y-%m-%d %H:%M:%S'):
        try:
            return datetime.strptime(value, pattern).date()
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(value).date()
    except ValueError as error:
        raise CheckinError('面板云盘分享到期时间无法核验，未重复分享。', 'UPSTREAM_FORMAT', 409) from error


class CloudFileClient:
    """Official cloud web file & share client reusing `cloud:file` credentials."""

    def __init__(
        self,
        credentials,
        cache,
        *,
        recover=None,
        user_agent: str = DEFAULT_USER_AGENT,
        now=None,
        progress=lambda _msg: None,
        load_share_journal=lambda _day: None,
        create_share_journal=lambda _day, _entry: True,
        update_share_journal=lambda _day, _entry: None,
        should_stop=lambda: False,
        session_factory=None,
    ):
        self.credentials = credentials
        self.cache = cache
        self.recover = recover
        self.user_agent = user_agent or DEFAULT_USER_AGENT
        self.now = now or (lambda: datetime.now(SHANGHAI))
        self.progress = progress
        self.load_share_journal = load_share_journal
        self.create_share_journal = create_share_journal
        self.update_share_journal = update_share_journal
        self.should_stop = should_stop
        self.session_factory = session_factory or (lambda: requests.Session(impersonate='chrome120'))
        self.session = None
        self.transfer_session = None
        self.snapshot = None
        self.account = ''
        self.file_base = FILE_BASE
        self.share_base = SHARE_BASE
        self.user_domain_id = ''
        self._share_authorization = ''

    def _base_headers(self) -> dict[str, str]:
        return {
            'User-Agent': self.user_agent,
            'Accept': 'application/json',
            'Content-Type': 'application/json;charset=UTF-8',
            'Origin': 'https://yun.139.com',
            'Referer': WEB_ENTRY,
            'x-yun-api-version': 'v1',
            'x-yun-module-type': '100',
            'x-yun-app-channel': '10000034',
            'x-yun-op-type': '1',
            'x-yun-client-info': '||9|7.18.1|chrome|120|||windows 10||zh-CN|||dW5kZWZpbmVk||',
        }

    def _authenticate(self, session, snapshot) -> dict:
        _, ticket = request_cloud_ticket(
            self.credentials,
            recover=self.recover,
            expected_phone=snapshot['phone'],
        )
        phone = snapshot['phone']
        body = {
            'random': '',
            'dycpwd': ticket,
            'cpid': 292,
            'clienttype': 670,
            'version': 'mCloud_4.3.0_536',
            'pintype': 13,
            'secinfo': hashlib.sha1(('fetion.com.cn:' + ticket).encode('utf-8')).hexdigest().upper(),
            'loginMode': '0',
            'extInfo': {'ifOpenAccount': '0'},
        }
        login_headers = {
            **self._base_headers(),
            'hcy-cool-flag': '1',
            'mcloud-sign': mcloud_sign(body, now=self.now()),
            'mcloud-client': '10701',
            'mcloud-version': WEB_VERSION,
            'mcloud-channel': '1000101',
            'mcloud-route': '001',
            'x-yun-channel-source': '10000034',
            'x-huawei-channelSrc': '10000034',
            'CMS-DEVICE': 'default',
            'INNER-HCY-ROUTER-HTTPS': '1',
            'x-m4c-caller': 'PC',
            'x-m4c-src': '10002',
            'x-inner-ntwk': '2',
            'X-Deviceinfo': '||9|7.18.1|chrome|120|||windows 10||zh-CN|||',
            'x-yun-svc-type': '1',
            'x-SvcType': '1',
        }
        data = self._raw_request(
            session,
            USER_BASE + '/thirdlogin',
            body,
            '云盘文件统一认证',
            read_only=True,
            encrypted=True,
            headers=login_headers,
            allow_recover=False,
        )
        if isinstance(data, str):
            data = decrypt_login_data(data)
        if not isinstance(data, dict) or data.get('account') != phone:
            raise CheckinError('云盘文件登录返回的号码与当前账号不一致。', 'ACCOUNT_MISMATCH', 409)
        token = data.get('token')
        if not isinstance(token, str) or not token.strip() or any(ch in token for ch in '\r\n'):
            raise CheckinError('云盘文件登录未返回有效会话。', 'CLOUD_LOGIN_REQUIRED', 401)
        auth_header = 'Basic ' + base64.b64encode(('pc:' + phone + ':' + token).encode('utf-8')).decode('ascii')
        session.headers['Authorization'] = auth_header

        share_auth = ''
        auth_token = data.get('authToken')
        if isinstance(auth_token, str) and auth_token.strip() and not any(ch in auth_token for ch in '\r\n'):
            share_auth = 'Basic ' + base64.b64encode(('pc:' + phone + ':' + auth_token).encode('utf-8')).decode('ascii')

        user_domain_id = ''
        if data.get('userDomainId') is not None:
            user_domain_id = valid_identifier(data.get('userDomainId'), '云盘分享用户编号')

        file_base = FILE_BASE
        share_base = SHARE_BASE
        for route in data.get('routerInfo') or []:
            if not isinstance(route, dict):
                continue
            if route.get('modName') == 'personal':
                base = route.get('httpsUrl', '')
                try:
                    parts = urlsplit(base)
                    port = parts.port
                except (TypeError, ValueError) as error:
                    raise CheckinError('云盘个人文件路由格式不正确。', 'UPSTREAM_FORMAT', 409) from error
                if (
                    parts.scheme != 'https'
                    or not re.fullmatch(r'personal-[a-z0-9-]+\.yun\.139\.com', parts.hostname or '')
                    or parts.path != '/hcy'
                    or parts.query
                    or parts.fragment
                    or parts.username
                    or parts.password
                    or port not in (None, 443)
                ):
                    raise CheckinError('云盘个人文件路由格式不正确。', 'UPSTREAM_FORMAT', 409)
                file_base = base.rstrip('/')
                break

        shared_routes = [
            route for route in data.get('routerInfo') or []
            if isinstance(route, dict) and route.get('modName') == 'shared'
        ]
        if shared_routes:
            if len(shared_routes) != 1:
                raise CheckinError('云盘分享路由重复。', 'UPSTREAM_FORMAT', 409)
            base = shared_routes[0].get('httpsUrl', '')
            try:
                parts = urlsplit(base)
                port = parts.port
            except (TypeError, ValueError) as error:
                raise CheckinError('云盘分享路由格式不正确。', 'UPSTREAM_FORMAT', 409) from error
            if (
                parts.scheme != 'https'
                or not re.fullmatch(r'share-[a-z0-9-]+\.yun\.139\.com', parts.hostname or '')
                or parts.path != '/yun-share'
                or parts.query
                or parts.fragment
                or parts.username
                or parts.password
                or port not in (None, 443)
            ):
                raise CheckinError('云盘分享路由格式不正确。', 'UPSTREAM_FORMAT', 409)
            share_base = base.rstrip('/')

        return {
            'file_base': file_base,
            'share_base': share_base,
            'user_domain_id': user_domain_id,
            'share_authorization': share_auth,
        }

    def _apply_meta(self, meta: dict | None) -> None:
        info = meta if isinstance(meta, dict) else {}
        self.file_base = info.get('file_base') or FILE_BASE
        self.share_base = info.get('share_base') or SHARE_BASE
        self.user_domain_id = info.get('user_domain_id') or ''
        self._share_authorization = info.get('share_authorization') or ''

    @contextmanager
    def connect(self):
        snapshot = self.credentials()
        if not isinstance(snapshot, dict) or not snapshot.get('phone') or not snapshot.get('cookie'):
            raise CheckinError('共享 APP 登录不可用，请在账号管理重新登录。', 'APP_LOGIN_REQUIRED', 401)
        session = self.session_factory()
        transfer = self.session_factory()
        session.cookies.clear()
        transfer.cookies.clear()
        session.headers.update(self._base_headers())
        try:
            if self.cache is not None:
                meta = self.cache.connect(
                    FILE_CREDENTIAL_SCOPE,
                    snapshot,
                    session,
                    lambda: self._authenticate(session, snapshot),
                    headers=('Authorization',),
                )
            else:
                meta = self._authenticate(session, snapshot)
            self.session = session
            self.transfer_session = transfer
            self.snapshot = snapshot
            self.account = snapshot['phone']
            self._apply_meta(meta)
            yield self
        finally:
            self.session = None
            self.transfer_session = None
            self.snapshot = None
            self.account = ''
            self.user_domain_id = ''
            self._share_authorization = ''
            for s in (session, transfer):
                try:
                    s.cookies.clear()
                    s.close()
                except Exception:
                    pass

    def _check_running(self) -> None:
        if not feature_running() or self.should_stop():
            raise CheckinError('云盘任务已停止。', 'STOPPED', 409)

    def _raw_request(
        self,
        session,
        url: str,
        payload,
        stage: str,
        *,
        read_only: bool = False,
        encrypted: bool = False,
        headers=None,
        allow_recover: bool = True,
    ):
        self._check_running()
        req_headers = headers if headers is not None else dict(session.headers)
        options = {'headers': req_headers, 'timeout': (10, 25), 'allow_redirects': False}
        if encrypted:
            options['data'] = encrypt_cool_payload(payload)
        else:
            options['json'] = payload
        try:
            response = session.post(url, **options)
        except RequestException as error:
            raise CheckinError(
                f'{stage}连接中断，请核对云盘状态。',
                'RESULT_UNCERTAIN' if not read_only else 'UPSTREAM_NETWORK',
                502,
                uncertain=not read_only,
            ) from error

        if response.status_code == 401:
            if read_only and allow_recover and self.cache is not None and hasattr(session, '_credential_binding'):
                if self.cache.recover(session):
                    self._apply_meta(getattr(session, '_credential_data', None))
                    return self._raw_request(
                        session,
                        url,
                        payload,
                        stage,
                        read_only=read_only,
                        encrypted=encrypted,
                        headers=None if headers is None else {**headers, 'Authorization': session.headers.get('Authorization', '')},
                        allow_recover=False,
                    )
            raise CheckinError(f'{stage}会话已失效，请重新查询。', 'CLOUD_LOGIN_REQUIRED', 401, uncertain=not read_only)

        if response.status_code != 200:
            raise CheckinError(f'{stage} HTTP {response.status_code}。', 'UPSTREAM_REJECTED', 409, uncertain=not read_only)

        try:
            result = decrypt_cool_payload(response.text) if encrypted else response.json()
        except CheckinError:
            raise
        except (ValueError, TypeError) as error:
            raise CheckinError(f'{stage}返回非 JSON。', 'UPSTREAM_FORMAT', 409, uncertain=not read_only) from error

        if not isinstance(result, dict) or result.get('success') is not True or result.get('code') != '0000':
            code = result.get('code') if isinstance(result, dict) else None
            code_str = str(code) if code is not None else ''
            if read_only and allow_recover and code_str in _FILE_AUTH_FAILURE_CODES and self.cache is not None and hasattr(session, '_credential_binding'):
                if self.cache.recover(session):
                    self._apply_meta(getattr(session, '_credential_data', None))
                    return self._raw_request(
                        session,
                        url,
                        payload,
                        stage,
                        read_only=read_only,
                        encrypted=encrypted,
                        headers=headers,
                        allow_recover=False,
                    )
            safe = code_str if re.fullmatch(r'\d{1,12}', code_str) else '未知'
            raise CheckinError(f'{stage}未成功（code={safe}）。', 'UPSTREAM_REJECTED', 409)
        return result.get('data')

    def _request(self, url: str, payload, stage: str, *, read_only: bool = False):
        return self._raw_request(self.session, url, payload, stage, read_only=read_only)

    def _share_request(self, url: str, payload: dict, stage: str, *, read_only: bool, allow_recover: bool = True):
        self._check_running()
        if not self.user_domain_id or not self._share_authorization:
            raise CheckinError('云盘分享缺少真实登录用户编号或会话，未发起分享。', 'CLOUD_LOGIN_REQUIRED', 401)
        if url not in (SHARE_LIST, self.share_base + '/richlifeApp/devapp/IOutLink/getOutLink'):
            raise CheckinError('未核验的云盘分享接口。', 'UPSTREAM_FORMAT', 409)
        headers = {
            **self._base_headers(),
            'Authorization': self._share_authorization,
            'X-Deviceinfo': '||9|7.18.1|chrome|120|||windows 10||zh-CN|||',
            'CMS-DEVICE': 'default',
            'x-yun-channel-source': '10000034',
            'x-huawei-channelSrc': '10000034',
            'x-yun-svc-type': '1',
            'x-SvcType': '1',
            'x-m4c-caller': 'PC',
            'x-m4c-src': '10002',
            'x-inner-ntwk': '2',
            'mcloud-route': '001',
            'mcloud-version': WEB_VERSION,
            'mcloud-channel': '1000101',
            'mcloud-client': '10701',
            'mcloud-sign': mcloud_sign(payload, now=self.now()),
            'INNER-HCY-ROUTER-HTTPS': '1',
        }
        if url == SHARE_LIST:
            headers['caller'] = 'web'
        else:
            headers['x-yun-userDomainId'] = 'enabled'
        try:
            response = self.session.post(url, json=payload, headers=headers, timeout=(10, 25), allow_redirects=False)
        except RequestException as error:
            raise CheckinError(
                f'{stage}连接中断，请核对实际分享记录，未重复分享。',
                'RESULT_UNCERTAIN' if not read_only else 'UPSTREAM_NETWORK',
                502,
                uncertain=not read_only,
            ) from error
        if response.status_code == 401:
            if read_only and allow_recover and self.cache is not None and hasattr(self.session, '_credential_binding'):
                if self.cache.recover(self.session):
                    self._apply_meta(getattr(self.session, '_credential_data', None))
                    return self._share_request(url, payload, stage, read_only=read_only, allow_recover=False)
            raise CheckinError(f'{stage}会话失效，请重新查询。', 'CLOUD_LOGIN_REQUIRED', 401, uncertain=not read_only)
        if response.status_code != 200:
            raise CheckinError(f'{stage} HTTP {response.status_code}，未重复分享。', 'UPSTREAM_REJECTED', 409, uncertain=not read_only)
        try:
            result = response.json()
        except (ValueError, TypeError) as error:
            raise CheckinError(f'{stage}返回非 JSON，未重复分享。', 'UPSTREAM_FORMAT', 409, uncertain=not read_only) from error
        if not isinstance(result, dict):
            raise CheckinError(f'{stage}响应格式不正确，未重复分享。', 'UPSTREAM_FORMAT', 409, uncertain=not read_only)
        legacy = type(result.get('statusCode')) is int and result['statusCode'] == 200 and result.get('mcsCode') in (None, '0')
        nested = result.get('data', {}).get('result') if isinstance(result.get('data'), dict) else None
        modern = result.get('success') is True and (
            result.get('code') == '0000'
            or (result.get('code') == '0' and isinstance(nested, dict) and nested.get('resultCode') in ('0', '0000'))
        )
        if not legacy and not modern:
            try:
                from runtime_paths import DATA_DIR
                (DATA_DIR / 'cloud-share-debug.json').write_text(json.dumps(
                    {'at': datetime.now().isoformat(), 'stage': stage, 'kind': 'old',
                     'status': response.status_code, 'body': json.dumps(result, ensure_ascii=False)[:4000]},
                    ensure_ascii=False), 'utf-8')
            except Exception:
                pass
            if read_only and allow_recover and _transient_share_error(result):
                time.sleep(2.0)
                return self._share_request(url, payload, stage, read_only=read_only, allow_recover=False)
            raise CheckinError(f'{stage}未获官方成功确认，未重复分享。', 'UPSTREAM_REJECTED', 409)

        return result.get('data')

    def share_list(self) -> list[dict]:
        rows: list[dict] = []
        start = 1
        seen: set[str] = set()
        for _ in range(10):
            body = {
                'getOutLinkLstReq': {
                    'needSetAccount': True,
                    'srt': 1,
                    'srtDr': 0,
                    'bNum': start,
                    'eNum': start + 99,
                    'qryType': 1,
                    'commonAccountInfo': {'account': self.account, 'accountType': 1},
                }
            }
            data = self._share_request(SHARE_LIST, body, '查询云盘实际分享记录', read_only=True)
            value = data.get('getOutLinkLstRes') if isinstance(data, dict) else None
            if not isinstance(value, dict) or not isinstance(value.get('outLinks'), list):
                raise CheckinError('云盘分享记录格式不正确，未发起分享。', 'UPSTREAM_FORMAT', 409)
            count = value.get('count')
            if not (type(count) is int or (isinstance(count, str) and re.fullmatch(r'\d{1,4}', count))):
                raise CheckinError('云盘分享记录总数格式不正确，未发起分享。', 'UPSTREAM_FORMAT', 409)
            count = int(count)
            if count < 0 or count > 1000:
                raise CheckinError('云盘分享记录超过核验上限，未发起分享。', 'UPSTREAM_FORMAT', 409)
            page = value['outLinks']
            for row in page:
                if not isinstance(row, dict):
                    raise CheckinError('云盘分享记录项目格式不正确，未发起分享。', 'UPSTREAM_FORMAT', 409)
                identity = valid_identifier(row.get('linkID'), '云盘分享记录编号')
                if identity in seen:
                    raise CheckinError('云盘分享记录重复，未发起分享。', 'UPSTREAM_FORMAT', 409)
                seen.add(identity)
                rows.append(row)
            if len(rows) >= count:
                return rows
            if not page:
                raise CheckinError('云盘分享记录分页未完成，未发起分享。', 'UPSTREAM_FORMAT', 409)
            start += 100
        raise CheckinError('云盘分享记录超过核验上限，未发起分享。', 'UPSTREAM_FORMAT', 409)

    def _today_share(self, rows: list[dict], name: str, day: str) -> dict | None:
        matches = [row for row in rows if row.get('lkName') == name]
        if not matches:
            return None
        if len(matches) != 1:
            raise CheckinError('面板当日分享记录重复，请核对，未创建更多链接。', 'UPSTREAM_FORMAT', 409)
        row = matches[0]
        tomorrow = datetime.strptime(day, '%Y%m%d').date() + timedelta(days=1)
        if (
            row.get('pubType') not in (1, '1')
            or row.get('encrypt') not in (1, '1')
            or row.get('isOutLinkInvalid') not in (0, '0')
            or _share_expiry(row.get('expireTime')) != tomorrow
        ):
            raise CheckinError('面板当日分享的类型、密码保护或一天有效期未确认，未重复分享。', 'UPSTREAM_FORMAT', 409)
        valid_identifier(row.get('linkID'), '面板当日分享编号')
        return row

    MODERN_SHARE_URL = 'https://yun.139.com/orchestration/personalCloud-rebuild/outlink/v1.0/getOutLink'

    def _share_request_modern(self, file_id: str, name: str, stage: str):
        """按官方新版网页(yun.139.com/shareweb)入口创建分享（参考已验证脚本）。"""
        authorization = self.session.headers.get('Authorization', '')
        if not authorization:
            raise CheckinError('云盘分享缺少真实会话，未发起分享。', 'CLOUD_LOGIN_REQUIRED', 401)
        headers = {
            'Authorization': authorization,
            'x-yun-api-version': 'v1',
            'x-yun-app-channel': '10000023',
            'x-yun-client-info': '||9|12.5.4|Chrome|143.0.7499.146|codextestshare||Windows 10||zh-CN|||Q2hyb21l||',
            'x-yun-module-type': '100',
            'x-yun-svc-type': '1',
            'x-SvcType': '1',
            'x-yun-channel-source': '10000023',
            'x-huawei-channelSrc': '10000023',
            'Content-Type': 'application/json;charset=UTF-8',
            'CMS-DEVICE': 'default',
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36',
            'Referer': 'https://yun.139.com/shareweb/',
            'Origin': 'https://yun.139.com',
        }
        payload = {'getOutLinkReq': {
            'subLinkType': 0, 'encrypt': 1,
            'coIDLst': [file_id], 'caIDLst': [],
            'pubType': 1, 'dedicatedName': name,
            'period': 1, 'periodUnit': 1,
            'viewerLst': [],
            'extInfo': {'isWatermark': 0, 'shareChannel': '3001'},
            'commonAccountInfo': {'account': self.account, 'accountType': 1},
        }}
        try:
            response = self.session.post(self.MODERN_SHARE_URL, json=payload, headers=headers,
                                         timeout=(10, 25), allow_redirects=False)
            body_text = response.text[:4000]
        except RequestException as error:
            raise CheckinError(f'{stage}新接口连接中断，未重复分享。', 'RESULT_UNCERTAIN', 502, uncertain=True) from error
        try:
            from runtime_paths import DATA_DIR
            (DATA_DIR / 'cloud-share-debug.json').write_text(json.dumps(
                {'at': datetime.now().isoformat(), 'stage': stage, 'kind': 'modern',
                 'status': response.status_code, 'body': body_text}, ensure_ascii=False), 'utf-8')
        except Exception:
            pass
        if response.status_code != 200:
            raise CheckinError(f'{stage}新接口 HTTP {response.status_code}，未重复分享。', 'UPSTREAM_REJECTED', 409)
        try:
            result = response.json()
        except ValueError as error:
            raise CheckinError(f'{stage}新接口返回非 JSON，未重复分享。', 'UPSTREAM_FORMAT', 409) from error
        outlinks = []
        if isinstance(result, dict):
            data = result.get('data') if isinstance(result.get('data'), dict) else {}
            res = data.get('result') if isinstance(data.get('result'), dict) else (data.get('getOutLinkRes') or {})
            if isinstance(res, dict):
                outlinks = res.get('getOutLinkResSet') or []
        if isinstance(outlinks, list) and outlinks:
            return result.get('data')
        raise CheckinError(f'{stage}新接口未获官方成功确认，未重复分享。', 'UPSTREAM_REJECTED', 409)

    def share_today_check_file(self, *, before_create=None) -> dict:
        day = today_cn(self.now())
        name, content = FILE_NAME % day, (FILE_TEXT % day).encode('utf-8')
        files = [row for row in self._files() if row.get('name') == name]
        if len(files) != 1 or files[0].get('type') != 'file' or files[0].get('size') != len(content):
            raise CheckinError('当日面板生成文件不存在、重名或大小不匹配，未分享用户文件。', 'CHECK_FILE_MISSING', 409)
        file_id = valid_identifier(files[0].get('fileId'), '面板分享文件编号')
        self._download(file_id, content)
        saved = self._today_share(self.share_list(), name, day)
        if saved:
            self.progress('当日面板文件已有经核验的一天有效分享，仅复用。')
            return {
                'created': False,
                'server_saved': True,
                'shared_file_count': 1,
                'size': len(content),
                'day': day,
                'expires_day': _share_expiry(saved['expireTime']).strftime('%Y%m%d'),
            }
        evidence = {
            'day': day,
            'state': 'dispatch_started',
            'file_sha256': hashlib.sha256(content).hexdigest(),
        }
        if not self.create_share_journal(day, evidence):
            raise CheckinError('当天已有分享请求记录，服务端尚未确认；仅核对，未再次生成链接。', 'RESULT_UNCERTAIN', 409, uncertain=True)
        if before_create is not None:
            before_create()
        payload = {
            'getOutLinkReq': {
                'linkType': 0,
                'subLinkType': 0,
                'encrypt': 1,
                'coIDLst': {'item': [file_id]},
                'caIDLst': {'item': []},
                'pubType': 1,
                'dedicatedName': name,
                'period': 1,
                'periodUnit': 1,
                'viewerLst': {},
                'userDomainId': self.user_domain_id,
                'extInfo': {'isWatermark': 0, 'shareChannel': '3001'},
                'passwdAutoFill': False,
                'commonAccountInfo': {'account': self.account, 'accountType': 1},
            }
        }
        failure = None
        try:
            self._share_request(
                self.share_base + '/richlifeApp/devapp/IOutLink/getOutLink',
                payload,
                '生成面板文件一天有效的真实分享链接',
                read_only=False,
            )
        except CheckinError as error:
            failure = error
            self.progress('分享响应未确认，仅读取真实分享记录，未重发创建请求。')
            try:
                self._share_request_modern(file_id, name, '生成面板文件一天有效的真实分享链接')
                failure = None
            except CheckinError as modern_error:
                failure = modern_error
        saved = self._today_share(self.share_list(), name, day)
        if not saved:
            if failure:
                raise failure
            raise CheckinError('真实分享请求后服务端列表未确认保存，未重复生成链接。', 'RESULT_UNCERTAIN', 409, uncertain=True)
        evidence.update(
            state='server_confirmed',
            link_id_sha256=hashlib.sha256(saved['linkID'].encode('utf-8')).hexdigest(),
        )
        self.update_share_journal(day, evidence)
        self.progress('面板专用文件已真实生成密码保护、一天有效的分享。')
        return {
            'created': True,
            'server_saved': True,
            'shared_file_count': 1,
            'size': len(content),
            'day': day,
            'expires_day': _share_expiry(saved['expireTime']).strftime('%Y%m%d'),
        }

    def upload_task_photo(self) -> str:
        """算力大作战 uploadPhoto：上传一张小 jpg 照片存云盘（同日不重复）。"""
        name = PHOTO_TASK_NAME % today_cn(self.now())
        for item in self._files():
            if item.get('name') == name and item.get('type') == 'file':
                return '今日任务照片已存在，未重复上传'
        self._upload_generated_file(name, PHOTO_TASK_BYTES)
        return '已上传任务照片到云盘'

    def share_task_file(self) -> str:
        """算力大作战 shareFile：复用当日面板文件生成一次真实分享（已有就复用）。"""
        day = today_cn(self.now())
        name, content = FILE_NAME % day, (FILE_TEXT % day).encode('utf-8')
        files = [row for row in self._files() if row.get('name') == name and row.get('type') == 'file']
        if not files:
            self._upload_generated_file(name, content)
            files = [row for row in self._files() if row.get('name') == name and row.get('type') == 'file']
        if len(files) != 1:
            raise CheckinError('算力任务分享用的面板文件缺失或重名，未分享用户文件。', 'CHECK_FILE_MISSING', 409)
        file_id = valid_identifier(files[0].get('fileId'), '面板分享文件编号')
        if self._today_share(self.share_list(), name, day):
            return '今日面板文件已有分享，直接复用'
        self._share_request_modern(file_id, name, '算力大作战分享文件')
        return '已生成任务分享链接'

    def _files(self, parent_file_id: str = '/'):
        cursor = None
        seen: set[str] = set()
        for _ in range(10):
            page = {'pageSize': 100}
            if cursor is not None:
                page['pageCursor'] = cursor
            data = self._request(
                self.file_base + '/file/list',
                {'parentFileId': parent_file_id, 'pageInfo': page, 'orderBy': 'created_at', 'orderDirection': 'DESC'},
                '查询面板云盘文件',
                read_only=True,
            )
            if not isinstance(data, dict) or not isinstance(data.get('items'), list):
                raise CheckinError('云盘文件列表格式不正确。', 'UPSTREAM_FORMAT', 409)
            for item in data['items']:
                if not isinstance(item, dict):
                    raise CheckinError('云盘文件项目格式不正确。', 'UPSTREAM_FORMAT', 409)
                yield item
            cursor = data.get('nextPageCursor')
            if not cursor:
                return
            if not isinstance(cursor, str) or cursor in seen:
                raise CheckinError('云盘文件翻页状态异常。', 'UPSTREAM_FORMAT', 409)
            seen.add(cursor)
        raise CheckinError('云盘文件超过查询上限，未重复上传，请先清理历史自检文件。', 'FILE_LIST_LIMIT', 409)

    def _download(self, file_id: str, content: bytes) -> None:
        self._check_running()
        data = self._request(self.file_base + '/file/getDownloadUrl', {'fileId': file_id}, '获取面板云盘文件下载地址', read_only=True)
        if not isinstance(data, dict):
            raise CheckinError('云盘下载地址响应格式不正确。', 'UPSTREAM_FORMAT', 409)
        url = _file_url(data.get('url'))
        try:
            response = self.transfer_session.get(
                url,
                headers={'Accept': 'application/octet-stream', 'User-Agent': self.user_agent},
                timeout=(10, 25),
                allow_redirects=False,
            )
        except RequestException as error:
            raise CheckinError('下载并校验面板云盘文件连接中断。', 'UPSTREAM_NETWORK', 502) from error
        if response.status_code != 200 or response.content != content:
            raise CheckinError('云盘自检文件下载内容与本次上传不一致，请在云盘核对，未重复上传。', 'VERIFY_MISMATCH', 409)

    def upload_check_file(self) -> dict:
        day = today_cn(self.now())
        name = FILE_NAME % day
        content = (FILE_TEXT % day).encode('utf-8')
        for item in self._files():
            if item.get('name') == name and item.get('type') == 'file':
                file_id = valid_identifier(item.get('fileId'), '云盘自检文件编号')
                self._download(file_id, content)
                self.progress('今日面板自检文件已存在并通过下载校验，未重复上传。')
                return {'created': False, 'size': len(content)}
        return self._upload_generated_file(name, content)

    def _upload_generated_file(self, name: str, content: bytes, parent_file_id: str = '/') -> dict:
        self._check_running()
        digest = hashlib.sha256(content).hexdigest()
        body = {
            'parentFileId': parent_file_id,
            'fileRenameMode': 'auto_rename',
            'contentType': 'application/oct-stream',
            'type': 'file',
            'name': name,
            'size': len(content),
            'contentHashAlgorithm': 'SHA256',
            'contentHash': digest,
            'parallelUpload': False,
            'partInfos': [{'parallelHashCtx': {'partOffset': 0}, 'partNumber': 1, 'partSize': len(content)}],
        }
        data = self._request(self.file_base + '/file/create', body, '创建面板专用云盘自检文件', read_only=False)
        if not isinstance(data, dict):
            raise CheckinError('云盘上传申请响应格式不正确，请在云盘核对，未重复上传。', 'UPSTREAM_FORMAT', 409)
        file_id = valid_identifier(data.get('fileId'), '云盘自检文件编号')
        rapid = _upload_flag(data.get('rapidUpload'), 'rapidUpload')
        exists = _upload_flag(data.get('exist'), 'exist')
        if not rapid and not exists:
            parts = data.get('partInfos')
            if not isinstance(parts, list) or len(parts) != 1 or not isinstance(parts[0], dict) or parts[0].get('partNumber') != 1:
                raise CheckinError('云盘自检文件分片格式不正确，请在云盘核对，未重复上传。', 'UPSTREAM_FORMAT', 409)
            url = _file_url(parts[0].get('uploadUrl'))
            upload_id = valid_identifier(data.get('uploadId'), '云盘上传编号')
            try:
                response = self.transfer_session.put(
                    url,
                    data=content,
                    headers={'Content-Type': 'application/octet-stream', 'User-Agent': self.user_agent},
                    timeout=(10, 25),
                    allow_redirects=False,
                )
            except RequestException as error:
                raise CheckinError('上传面板自检文件实际内容连接中断。', 'RESULT_UNCERTAIN', 502, uncertain=True) from error
            if response.status_code not in (200, 201, 204):
                raise CheckinError(f'云盘文件内容上传未成功（HTTP {response.status_code}），未重复上传。', 'UPSTREAM_REJECTED', 409)
            self._request(
                self.file_base + '/file/complete',
                {'fileId': file_id, 'uploadId': upload_id, 'contentHash': digest, 'contentHashAlgorithm': 'SHA256'},
                '提交云盘文件上传完成',
                read_only=False,
            )
        info = self._request(self.file_base + '/file/get', {'fileId': file_id}, '复查云盘自检文件', read_only=True)
        if not isinstance(info, dict) or info.get('fileId') != file_id or info.get('size') != len(content):
            raise CheckinError('云盘自检文件尚未确认保存，请在云盘核对，未重复上传。', 'VERIFY_MISMATCH', 409)
        self._download(file_id, content)
        return {'created': True, 'size': len(content)}

    def _month_folder(self, name: str, *, create: bool = True) -> str:
        matches = [item for item in self._files() if item.get('name') == name]
        if matches:
            if len(matches) != 1 or matches[0].get('type') != 'folder':
                raise CheckinError('面板上传计数目录重名或类型不正确，未操作已有文件。', 'UPSTREAM_FORMAT', 409)
            return valid_identifier(matches[0].get('fileId'), '面板上传计数目录编号')
        if not create:
            raise CheckinError('本月面板核验目录不存在，仅复查，未创建目录或上传文件。', 'CHECK_FILE_MISSING', 409)
        created = self._request(
            self.file_base + '/file/create',
            {'parentFileId': '/', 'name': name, 'description': '', 'type': 'folder', 'fileRenameMode': 'force_rename'},
            '创建面板月度上传校验目录',
            read_only=False,
        )
        if not isinstance(created, dict):
            raise CheckinError('面板上传计数目录响应格式不正确，未重复创建。', 'UPSTREAM_FORMAT', 409)
        folder_id = valid_identifier(created.get('fileId'), '面板上传计数目录编号')
        info = self._request(self.file_base + '/file/get', {'fileId': folder_id}, '复查面板月度上传校验目录', read_only=True)
        if (
            not isinstance(info, dict)
            or info.get('fileId') != folder_id
            or info.get('type') != 'folder'
            or info.get('name', info.get('fileName')) != name
        ):
            raise CheckinError('面板上传计数目录尚未确认保存，未重复创建。', 'VERIFY_MISMATCH', 409)
        return folder_id

    def month_check_file_inventory(self) -> dict:
        month = today_cn(self.now())[:6]
        folder_name = MONTH_FOLDER % month
        folders = [item for item in self._files() if item.get('name') == folder_name]
        if not folders:
            return {'month': month, 'folder_exists': False, 'present_count': 0, 'missing_count': MONTH_FILE_COUNT}
        if len(folders) != 1 or folders[0].get('type') != 'folder':
            raise CheckinError('面板上传计数目录重名或类型不正确，未操作已有文件。', 'UPSTREAM_FORMAT', 409)
        folder_id = valid_identifier(folders[0].get('fileId'), '面板上传计数目录编号')
        expected = {MONTH_FILE_NAME % (month, idx) for idx in range(1, MONTH_FILE_COUNT + 1)}
        present: set[str] = set()
        for row in self._files(folder_id):
            if row.get('name') not in expected:
                continue
            if row['name'] in present or row.get('type') != 'file':
                raise CheckinError('面板上传计数文件重名或类型不正确，未重复上传。', 'UPSTREAM_FORMAT', 409)
            valid_identifier(row.get('fileId'), '面板上传计数文件编号')
            present.add(row['name'])
        return {
            'month': month,
            'folder_exists': True,
            'present_count': len(present),
            'missing_count': MONTH_FILE_COUNT - len(present),
        }

    def upload_month_check_files(self) -> dict:
        return self._month_check_files(create_missing=True)

    def verify_month_check_files(self) -> dict:
        return self._month_check_files(create_missing=False)

    def _month_check_files(self, *, create_missing: bool) -> dict:
        month = today_cn(self.now())[:6]
        folder_name = MONTH_FOLDER % month
        folder_id = self._month_folder(folder_name, create=create_missing)
        existing: dict[str, dict] = {}
        for item in self._files(folder_id):
            name = item.get('name')
            if name in existing:
                raise CheckinError('面板上传计数文件重名，停止上传以避免重复。', 'UPSTREAM_FORMAT', 409)
            existing[name] = item
        created, total_size = 0, 0
        for index in range(1, MONTH_FILE_COUNT + 1):
            self._check_running()
            name = MONTH_FILE_NAME % (month, index)
            content = (MONTH_FILE_TEXT % (month, index)).encode('utf-8')
            previous = existing.get(name)
            if previous:
                if previous.get('type') != 'file':
                    raise CheckinError('面板上传计数文件类型不正确，未覆盖已有内容。', 'UPSTREAM_FORMAT', 409)
                self._download(valid_identifier(previous.get('fileId'), '面板上传计数文件编号'), content)
            else:
                if not create_missing:
                    raise CheckinError(f'本月面板核验文件缺少第{index}个，仅复查，未补传。', 'CHECK_FILE_MISSING', 409)
                result = self._upload_generated_file(name, content, folder_id)
                created += int(result['created'])
            total_size += len(content)
            if index % 10 == 0 or index == MONTH_FILE_COUNT:
                self.progress(f'月度真实文件{"上传及" if create_missing else ""}核验 {index}/{MONTH_FILE_COUNT}。')
        return {
            'created_count': created,
            'verified_count': MONTH_FILE_COUNT,
            'size': total_size,
            'folder': folder_name,
        }

    def cleanup_expired_check_files(self) -> dict:
        """Move strictly expired tool-generated check files/folders to recycle bin.

        Preserves today's 106 file (required by 434 share verification), the current
        month's 522 folder, and EVERY user file/folder.
        """
        day = today_cn(self.now())
        month = day[:6]
        targets: list[str] = []
        target_names: list[str] = []
        for item in self._files('/'):
            name = str(item.get('name') or '')
            item_type = item.get('type')
            m_day = _OLD_DAILY_FILE_RE.fullmatch(name)
            if m_day and item_type == 'file' and m_day.group(1) < day:
                targets.append(valid_identifier(item.get('fileId'), '过期自检文件编号'))
                target_names.append(name)
                continue
            m_month = _OLD_MONTH_FOLDER_RE.fullmatch(name)
            if m_month and item_type == 'folder' and m_month.group(1) < month:
                targets.append(valid_identifier(item.get('fileId'), '过期月度目录编号'))
                target_names.append(name)
        if not targets:
            return {'cleaned': 0, 'names': []}
        self._request(
            self.file_base + '/recyclebin/batchTrash',
            {'fileIds': targets},
            '清理过期云盘自检文件',
            read_only=False,
        )
        return {'cleaned': len(targets), 'names': target_names}
