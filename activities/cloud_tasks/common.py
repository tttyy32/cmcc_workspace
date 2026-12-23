"""Shared constants, cryptography helpers, and YDRZ ticket exchange for China Mobile Cloud Drive tasks."""
from __future__ import annotations

from datetime import datetime
import base64
import hashlib
import json
import re
import secrets
from urllib.parse import quote

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7

from features.checkin.client import CheckinError
from recharge.cmcc import SHANGHAI
from workspace.accounts.login import AppLoginError, AppLoginSession
from workspace.accounts.tokens import APP_AUTH_FAILURE_CODES, fetch_big_net_token
from workspace.http_transport import RequestException

SCOPE = 'cloud-tasks'
ACTIVITY_CREDENTIAL_SCOPE = 'cloud:activity'
FILE_CREDENTIAL_SCOPE = 'cloud:file'
AI_CREDENTIAL_SCOPE = 'cloud:ai'
CREDENTIAL_SCOPES = (
    ACTIVITY_CREDENTIAL_SCOPE,
    FILE_CREDENTIAL_SCOPE,
    AI_CREDENTIAL_SCOPE,
)

CLOUD_ENTRY = (
    'https://m.mcloud.139.com/portal/mobilecloud/index.html'
    '?path=newsignin&sourceid=1389&enableShare=1&targetSourceId=001005'
)
CLOUD_SOURCE_ID = '001005'
DEFAULT_USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
)

COOL_KEY = b'UqEZkrjCKfa02pP6jntzFmkzOz86zHUC'
LOGIN_DATA_KEY = b'qPqDw263XgFgL3u8'

DONE_STAGES = frozenset({'FINISH', 'FINISHED', 'COMPLETE', 'COMPLETED', 'DONE', 'RECEIVED'})


class CloudTaskUnavailable(CheckinError):
    """Verified lack of eligibility before any new business request."""

    def __init__(self, message: str, code: str = 'TASK_UNAVAILABLE', status: int = 409):
        super().__init__(message, code, status)


def today_cn(now: datetime | None = None) -> str:
    current = now if now is not None else datetime.now(SHANGHAI)
    return current.astimezone(SHANGHAI).strftime('%Y%m%d')


def clean_message(value) -> str:
    return re.sub(r'1[3-9]\d{9}', lambda m: m[0][:3] + '****' + m[0][-4:], str(value))[:500]


def compact_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def encrypt_cool_payload(value) -> str:
    """AES-256-CBC + PKCS7 with random 16-byte IV prefix, matching cloud web thirdlogin."""
    iv = secrets.token_bytes(16)
    padder = PKCS7(128).padder()
    padded = padder.update(compact_json(value).encode('utf-8')) + padder.finalize()
    encryptor = Cipher(algorithms.AES(COOL_KEY), modes.CBC(iv)).encryptor()
    raw = encryptor.update(padded) + encryptor.finalize()
    return base64.b64encode(iv + raw).decode('ascii')


def decrypt_cool_payload(value: str):
    """Decrypt AES-256-CBC response from cloud web thirdlogin."""
    try:
        raw = base64.b64decode(value, validate=True)
        if len(raw) <= 16 or (len(raw) - 16) % 16 != 0:
            raise ValueError('invalid ciphertext length')
        decryptor = Cipher(algorithms.AES(COOL_KEY), modes.CBC(raw[:16])).decryptor()
        padded = decryptor.update(raw[16:]) + decryptor.finalize()
        unpadder = PKCS7(128).unpadder()
        plain = unpadder.update(padded) + unpadder.finalize()
        return json.loads(plain.decode('utf-8'))
    except Exception as error:
        raise CheckinError('云盘文件登录响应无法解密，请核对客户端协议。', 'UPSTREAM_FORMAT', 409) from error


def decrypt_login_data(hex_text: str) -> dict:
    """Decrypt AES-128-ECB hex account payload returned by user-njs.yun.139.com/user/thirdlogin."""
    try:
        ciphertext = bytes.fromhex(hex_text)
        if not ciphertext or len(ciphertext) % 16 != 0:
            raise ValueError('invalid hex ciphertext')
        decryptor = Cipher(algorithms.AES(LOGIN_DATA_KEY), modes.ECB()).decryptor()
        padded = decryptor.update(ciphertext) + decryptor.finalize()
        unpadder = PKCS7(128).unpadder()
        plain = unpadder.update(padded) + unpadder.finalize()
        result = json.loads(plain.decode('utf-8'))
    except Exception as error:
        raise CheckinError('云盘账户信息无法解密，请核对客户端协议。', 'UPSTREAM_FORMAT', 409) from error
    if not isinstance(result, dict):
        raise CheckinError('云盘账户信息格式不正确。', 'UPSTREAM_FORMAT', 409)
    return result


def mcloud_sign(body, *, now: datetime | None = None) -> str:
    """Compute cloud web getNewSign (sorted encodeURIComponent + MD5)."""
    current = (now if now is not None else datetime.now(SHANGHAI)).astimezone(SHANGHAI)
    timestamp = current.strftime('%Y%m%d%H%M%S')
    alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789'
    nonce = ''.join(secrets.choice(alphabet) for _ in range(16))
    encoded = ''.join(sorted(quote(compact_json(body), safe="~!*'()-._")))
    digest = hashlib.md5(base64.b64encode(encoded.encode('utf-8'))).hexdigest()
    key = hashlib.md5((timestamp + ':' + nonce).encode('utf-8')).hexdigest()
    return timestamp + ',' + nonce + ',' + hashlib.md5((digest + key).encode('utf-8')).hexdigest().upper()


def valid_identifier(value, label: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,200}', value):
        raise CheckinError(f'{label}格式不正确。', 'UPSTREAM_FORMAT', 409)
    return value


def valid_secret(value, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or any(ch in value for ch in '\r\n'):
        raise CheckinError(f'{label}格式不正确。', 'UPSTREAM_FORMAT', 409)
    return value


def valid_non_negative_int(value, label: str) -> int:
    if type(value) is not int or value < 0:
        raise CheckinError(f'{label}格式不正确。', 'UPSTREAM_FORMAT', 409)
    return value


def request_cloud_ticket(
    credentials,
    *,
    recover=None,
    expected_phone: str | None = None,
    url: str = CLOUD_ENTRY,
    source_id: str = CLOUD_SOURCE_ID,
) -> tuple[dict, str]:
    """Fetch a one-time YDRZ ticket (source 001005) using the shared APP session.

    Per AGENTS.md: one-time tickets are never cached; bounded single APP identity
    recovery is attempted only when APP returns an explicit auth failure code.
    """
    recovered = False
    while True:
        snapshot = credentials() if callable(credentials) else credentials
        if not isinstance(snapshot, dict) or not snapshot.get('phone') or not snapshot.get('cookie'):
            raise CheckinError('共享 APP 登录不可用，请在账号管理重新登录。', 'APP_LOGIN_REQUIRED', 401)
        if expected_phone and snapshot['phone'] != expected_phone:
            raise CheckinError('账号已变更，请重新查询。', 'ACCOUNT_MISMATCH', 409)
        try:
            flow = AppLoginSession.from_credentials(snapshot)
            code, token, _ = fetch_big_net_token(flow, source_id=source_id, url=url, phone=snapshot['phone'])
        except AppLoginError as error:
            raise CheckinError('云盘统一认证换票失败，请刷新 APP 登录。', 'CLOUD_LOGIN_REQUIRED', 401) from error
        except RequestException as error:
            raise CheckinError('连接统一认证换票服务失败，请稍后重试。', 'UPSTREAM_NETWORK', 502) from error
        if code in APP_AUTH_FAILURE_CODES and recover is not None and not recovered:
            recovered = True
            if recover(snapshot):
                continue
        if code != '000000' or not isinstance(token, str) or not token.strip() or any(ch in token for ch in '\r\n;'):
            status = 401 if code in APP_AUTH_FAILURE_CODES else 502
            err_code = 'APP_LOGIN_REQUIRED' if code in APP_AUTH_FAILURE_CODES else 'CLOUD_LOGIN_REQUIRED'
            raise CheckinError(f'云盘换票未返回有效票据（code={code}），请刷新共享 APP 登录。', err_code, status)
        return snapshot, token.strip()
