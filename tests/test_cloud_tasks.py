"""Comprehensive unit and host integration tests for activities/cloud_tasks."""
from __future__ import annotations

import base64
from contextlib import contextmanager
from datetime import datetime
from http.cookiejar import Cookie, CookieJar
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib
from zipfile import ZipFile

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7

from activity_packages import read_manifest
from activities.cloud_tasks.activity import CloudActivityClient, classify_task
from activities.cloud_tasks.ai_helper import CloudAiClient
from activities.cloud_tasks.common import (
    ACTIVITY_CREDENTIAL_SCOPE,
    AI_CREDENTIAL_SCOPE,
    FILE_CREDENTIAL_SCOPE,
    LOGIN_DATA_KEY,
    SCOPE,
    compact_json,
    decrypt_cool_payload,
    decrypt_login_data,
    encrypt_cool_payload,
    mcloud_sign,
)
from activities.cloud_tasks.device import FP_SDK_SHA256, generate_device_profile, valid_device_profile
from activities.cloud_tasks.files import CloudFileClient
from activities.cloud_tasks.h5_survey import CloudSurveyClient, QUESTIONNAIRE_ID, QUESTION_IDS, complete_h5_entry
from activities.cloud_tasks.red_packet import CloudRedPacketClient
from activities.cloud_tasks.scheduler import CloudTasksScheduler, _next_exchange_slot
from activities.cloud_tasks.slider import slide_offset
from features.checkin.client import CheckinError
from recharge.cmcc import SHANGHAI
from workspace.accounts.credentials import CredentialCache
from workspace.accounts.storage import DatabaseLoginStorage
from workspace.http_transport import RequestException
from workspace_test_support import create_app


ROOT = Path(__file__).resolve().parents[1]


def _encrypt_login_hex(data: dict) -> str:
    padder = PKCS7(128).padder()
    padded = padder.update(compact_json(data).encode('utf-8')) + padder.finalize()
    enc = Cipher(algorithms.AES(LOGIN_DATA_KEY), modes.ECB()).encryptor()
    return (enc.update(padded) + enc.finalize()).hex()


def _make_jwt(exp: int) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode('ascii').rstrip('=')
    payload = base64.urlsafe_b64encode(json.dumps({'exp': exp}).encode('utf-8')).decode('ascii').rstrip('=')
    return f'{header}.{payload}.sig'


def _make_questionnaire():
    return {
        'qnrId': QUESTIONNAIRE_ID,
        'qnrTitle': '移动云盘满意度调查',
        'questionList': [
            {
                'questionId': QUESTION_IDS[0],
                'questionType': 'S',
                'required': 'Y',
                'effective': '1',
                'questionName': '总体满意度评分',
                'questionNum': 1,
                'intervalMin': 1,
                'intervalMax': 10,
                'questionItemList': [
                    {'minScore': 1, 'maxScore': 6, 'tagEntityList': [], 'tagQuestRelaList': [{'relaQuestionId': QUESTION_IDS[1], 'tagRelaType': 'Y'}]},
                    {'minScore': 7, 'maxScore': 8, 'tagEntityList': [], 'tagQuestRelaList': []},
                    {'minScore': 9, 'maxScore': 10, 'tagEntityList': [], 'tagQuestRelaList': []},
                ],
            },
            {
                'questionId': QUESTION_IDS[1],
                'questionType': 'T',
                'required': 'Y',
                'effective': '1',
                'questionName': '需要改进的方面',
                'questionNum': 2,
                'tagRela': '1',
                'tagList': ['上传速度', '界面体验', '其他'],
                'tagEntityList': [{'tagName': '上传速度'}, {'tagName': '界面体验'}, {'tagName': '其他'}],
            },
            {
                'questionId': QUESTION_IDS[2],
                'questionType': 'A',
                'required': 'N',
                'effective': '1',
                'questionName': '其他意见建议',
                'questionNum': 3,
            },
            {
                'questionId': QUESTION_IDS[3],
                'questionType': 'T',
                'required': 'Y',
                'effective': '1',
                'questionName': '是否接受回访',
                'questionNum': 4,
                'tagList': ['是', '否'],
                'tagEntityList': [{'tagName': '是'}, {'tagName': '否'}],
            },
        ],
    }


class SimpleCookies:
    def __init__(self):
        self.jar = CookieJar()

    def set(self, name: str, value: str, domain: str = 'm.mcloud.139.com'):
        self.jar.set_cookie(
            Cookie(0, name, value, None, False, domain, True, False, '/', True, True, None, True, None, None, {})
        )

    def get(self, name: str, default=None):
        for c in self.jar:
            if c.name == name:
                return c.value
        return default

    def clear(self):
        self.jar.clear()


class FakeResp:
    def __init__(self, status_code=200, *, json_data=None, text='', content=b'', headers=None):
        self.status_code = status_code
        self._json = json_data
        self.text = text if text else (json.dumps(json_data, ensure_ascii=False) if json_data is not None else '')
        self.content = content if content else self.text.encode('utf-8')
        self.headers = headers or {}

    def json(self):
        if isinstance(self._json, Exception):
            raise self._json
        if self._json is not None:
            return self._json
        return json.loads(self.text)


class FakeSession:
    def __init__(self, handler):
        self.handler = handler
        self.headers = {}
        self.cookies = SimpleCookies()
        self.closed = False

    def request(self, method, url, **kwargs):
        return self.handler(self, method.upper(), url, **kwargs)

    def get(self, url, **kwargs):
        return self.request('GET', url, **kwargs)

    def post(self, url, **kwargs):
        return self.request('POST', url, **kwargs)

    def put(self, url, **kwargs):
        return self.request('PUT', url, **kwargs)

    def close(self):
        self.closed = True


class CloudCryptoAndDeviceTests(unittest.TestCase):
    def test_cryptography_cool_aes256_cbc_and_login_aes128_ecb_and_sign(self):
        sample = {'dycpwd': 'ticket-123', 'cpid': 292, 'nested': {'ok': True}}
        cipher = encrypt_cool_payload(sample)
        self.assertEqual(decrypt_cool_payload(cipher), sample)

        account_blob = {'account': '13800138000', 'authToken': 'tok-abc', 'userDomainId': 'dom-1'}
        hex_cipher = _encrypt_login_hex(account_blob)
        self.assertEqual(decrypt_login_data(hex_cipher), account_blob)

        sig = mcloud_sign({'a': 1, 'b': '测试'}, now=datetime(2026, 11, 30, 8, 15, 0, tzinfo=SHANGHAI))
        parts = sig.split(',')
        self.assertEqual(len(parts), 3)
        self.assertEqual(parts[0], '20261130081500')
        self.assertEqual(len(parts[1]), 16)
        self.assertEqual(len(parts[2]), 32)

    def test_embedded_v8_shumei_device_profile_generation_and_host_allowlist(self):
        seen_urls = []

        def mock_bridge(payload):
            seen_urls.append(payload['url'])
            self.assertIn('slw.h5cmpassport.com:9090', payload['url'])
            return {
                'status': 200,
                'headers': {'content-type': 'application/json'},
                'body': json.dumps({
                    'code': 1100,
                    'detail': {'deviceId': 'ShumeiDeviceToken0123456789abcdefghijklmnopqrstuvwxyz'},
                    'requestId': 'req-test',
                }),
                'url': payload['url'],
            }

        profile = generate_device_profile('acc-v8-1', http_bridge=mock_bridge)
        self.assertTrue(valid_device_profile(profile))
        self.assertEqual(profile['deviceId'], 'BShumeiDeviceToken0123456789abcdefghijklmnopqrstuvwxyz')
        self.assertEqual(profile['sdk_sha256'], FP_SDK_SHA256)
        self.assertTrue(any('deviceprofile/v4' in u for u in seen_urls))


class CloudProtocolClientsTests(unittest.TestCase):
    def test_activity_client_reuses_jwt_recovers_once_and_isolates_409_619(self):
        jwt_main = _make_jwt(exp=int(datetime(2099, 1, 1, tzinfo=SHANGHAI).timestamp()))
        jwt_409 = _make_jwt(exp=int(datetime(2099, 1, 1, tzinfo=SHANGHAI).timestamp()))
        login_sources = []
        state_calls = []

        def handler(sess, method, url, **kwargs):
            if url.endswith('/ycloud/api/timestamp'):
                return FakeResp(200, json_data={'code': 0, 'result': '1796000000000'})
            if url.endswith('/ycloud/auth-service/auth/tyrzLogin'):
                src = kwargs['json']['sourceId']
                login_sources.append(src)
                tok = jwt_main if src == '1389' else jwt_409
                sess.cookies.set('jwtToken', tok)
                return FakeResp(200, json_data={'code': 0, 'result': {'token': 'ok-' + src}})
            if url.endswith('/ycloud/signin/page/infoV3'):
                state_calls.append(sess.headers.get('jwtToken'))
                if len(state_calls) == 2:
                    return FakeResp(401, json_data={'code': 401})
                return FakeResp(200, json_data={
                    'code': 0,
                    'result': {
                        'total': 120,
                        'signCount': 5,
                        'monthDays': 5,
                        'cal': [{'d': 30, 's': True, 't': True, 'currentMonth': 1}],
                        'receiveList': [],
                    },
                })
            raise AssertionError(f'unexpected {method} {url}')

        cache = CredentialCache()
        snapshot = {'id': 'acc-1', 'phone': '13800138000', 'cookie': 'JSESSIONID=a'}
        now_fn = lambda: datetime(2026, 11, 30, 9, 0, tzinfo=SHANGHAI)

        with patch('activities.cloud_tasks.activity.request_cloud_ticket', return_value=(snapshot, 'ydrz-ticket')):
            client = CloudActivityClient(
                lambda: snapshot,
                cache,
                now=now_fn,
                session_factory=lambda: FakeSession(handler),
            )
            with client.connect():
                state, signed = client.state()
                self.assertEqual(state['total'], 120)
                self.assertTrue(signed)
                # Task 409 runs in isolated temp session -> MUST NOT overwrite primary cached jwtToken
                client.visit_fixed_entry(409)
                self.assertEqual(client.session.headers['jwtToken'], jwt_main)
                self.assertEqual(cache.peek(ACTIVITY_CREDENTIAL_SCOPE, snapshot)['headers']['jwtToken'], jwt_main)

            # Second connect reuses cached jwt_main without new tyrzLogin; 401 triggers bounded 1 recovery
            with client.connect():
                state2, _ = client.state()
                self.assertEqual(state2['total'], 120)

        self.assertEqual(login_sources, ['1389', '1002', '1389'])

    def test_file_client_upload_share_journal_and_safe_cleanup(self):
        now_fn = lambda: datetime(2026, 11, 30, 9, 0, tzinfo=SHANGHAI)
        snapshot = {'id': 'acc-1', 'phone': '13800138000', 'cookie': 'JSESSIONID=a'}
        trashed = []
        uploaded_bytes = {}
        journals = {}
        outlinks = []
        share_post_count = 0

        def handler(sess, method, url, **kwargs):
            nonlocal share_post_count
            if url.endswith('/user/thirdlogin'):
                inner = _encrypt_login_hex({
                    'account': '13800138000',
                    'token': 'file-tok',
                    'authToken': 'share-tok',
                    'userDomainId': 'dom-1',
                    'routerInfo': [
                        {'modName': 'personal', 'httpsUrl': 'https://personal-kd-njs.yun.139.com/hcy'},
                        {'modName': 'shared', 'httpsUrl': 'https://share-kd-njs.yun.139.com/yun-share'},
                    ],
                })
                return FakeResp(200, text=encrypt_cool_payload({'success': True, 'code': '0000', 'data': inner}))
            if url.endswith('/file/list'):
                items = [
                    {'name': 'cmcc-panel-cloud-task-20261128.txt', 'type': 'file', 'fileId': 'old-day-1', 'size': 42},
                    {'name': 'cmcc-panel-cloud-count-202610', 'type': 'folder', 'fileId': 'old-month-1'},
                    {'name': 'cmcc-panel-cloud-count-202611', 'type': 'folder', 'fileId': 'cur-month-1'},
                    {'name': 'my-personal-doc.pdf', 'type': 'file', 'fileId': 'user-doc-1', 'size': 999},
                ]
                if 'f-today' in uploaded_bytes:
                    items.append({
                        'name': 'cmcc-panel-cloud-task-20261130.txt',
                        'type': 'file',
                        'fileId': 'f-today',
                        'size': len(uploaded_bytes['f-today']),
                    })
                return FakeResp(200, json_data={'success': True, 'code': '0000', 'data': {'items': items}})
            if url.endswith('/file/create'):
                return FakeResp(200, json_data={
                    'success': True,
                    'code': '0000',
                    'data': {
                        'fileId': 'f-today',
                        'uploadId': 'up-1',
                        'rapidUpload': False,
                        'exist': False,
                        'partInfos': [{'partNumber': 1, 'uploadUrl': 'https://cdn.yun.139.com/put/f-today'}],
                    },
                })
            if method == 'PUT' and url == 'https://cdn.yun.139.com/put/f-today':
                uploaded_bytes['f-today'] = kwargs['data']
                return FakeResp(200)
            if url.endswith('/file/complete'):
                return FakeResp(200, json_data={'success': True, 'code': '0000', 'data': {}})
            if url.endswith('/file/get'):
                return FakeResp(200, json_data={
                    'success': True, 'code': '0000',
                    'data': {'fileId': 'f-today', 'size': len(uploaded_bytes['f-today'])},
                })
            if url.endswith('/file/getDownloadUrl'):
                return FakeResp(200, json_data={'success': True, 'code': '0000', 'data': {'url': 'https://cdn.yun.139.com/get/f-today'}})
            if method == 'GET' and url == 'https://cdn.yun.139.com/get/f-today':
                return FakeResp(200, content=uploaded_bytes['f-today'])
            if url.endswith('/getOutLinkList'):
                return FakeResp(200, json_data={
                    'success': True, 'code': '0000',
                    'data': {'getOutLinkLstRes': {'count': len(outlinks), 'outLinks': list(outlinks)}},
                })
            if url.endswith('/IOutLink/getOutLink'):
                share_post_count += 1
                outlinks.append({
                    'linkID': 'lnk-1',
                    'lkName': 'cmcc-panel-cloud-task-20261130.txt',
                    'pubType': 1,
                    'encrypt': 1,
                    'isOutLinkInvalid': 0,
                    'expireTime': '2026-12-01 09:00:00',
                })
                return FakeResp(200, json_data={'success': True, 'code': '0000', 'data': {}})
            if url.endswith('/recyclebin/batchTrash'):
                trashed.extend(kwargs['json']['fileIds'])
                return FakeResp(200, json_data={'success': True, 'code': '0000', 'data': {}})
            raise AssertionError(f'unexpected {method} {url}')

        cache = CredentialCache()
        with patch('activities.cloud_tasks.files.request_cloud_ticket', return_value=(snapshot, 'ydrz-t')):
            fclient = CloudFileClient(
                lambda: snapshot,
                cache,
                now=now_fn,
                load_share_journal=lambda day: journals.get(day),
                create_share_journal=lambda day, entry: False if day in journals else (journals.__setitem__(day, dict(entry)) or True),
                update_share_journal=lambda day, entry: journals.__setitem__(day, dict(entry)),
                session_factory=lambda: FakeSession(handler),
            )
            with fclient.connect():
                up = fclient.upload_check_file()
                self.assertTrue(up['created'])
                sh1 = fclient.share_today_check_file()
                self.assertTrue(sh1['created'])
                # Second call reuses existing verified share without creating another
                sh2 = fclient.share_today_check_file()
                self.assertFalse(sh2['created'])
                self.assertEqual(share_post_count, 1)

                # Safe cleanup MUST only trash expired check files/folders, NEVER today's file, current month, or user docs
                cleaned = fclient.cleanup_expired_check_files()
                self.assertEqual(cleaned['cleaned'], 2)
                self.assertEqual(set(trashed), {'old-day-1', 'old-month-1'})

    def test_ai_client_chat_polling_recovery_and_public_base_join(self):
        snapshot = {'id': 'acc-1', 'phone': '13800138000', 'cookie': 'JSESSIONID=a'}
        journals = {}
        joined = set()
        now_fn = lambda: datetime(2026, 11, 30, 9, 0, tzinfo=SHANGHAI)

        def handler(sess, method, url, **kwargs):
            if url.endswith('/user/thirdlogin'):
                return FakeResp(200, json_data={
                    'success': True, 'code': '0000',
                    'data': _encrypt_login_hex({'account': '13800138000', 'authToken': 'ai-tok', 'userDomainId': 'uid-1'}),
                })
            if url.endswith('/accredit/get'):
                return FakeResp(200, json_data={'success': True, 'code': '0000', 'data': {'authStatus': 1}})
            if url.endswith('/chat/config/get'):
                return FakeResp(200, json_data={
                    'success': True, 'code': '0000',
                    'data': {
                        'networkSearchStatus': False,
                        'modelThinkingStatus': False,
                        'modelList': [{
                            'modelType': 'free-v1',
                            'defaultMode': 1,
                            'paid': False,
                            'maxInputLength': 500,
                            'enableNetworkSearch': False,
                            'enableSetThinking': False,
                        }],
                    },
                })
            if url.endswith('/chat/v2/add'):
                # Partial SSE (not stop) -> triggers pollingUpdate instead of resending chat
                sse = 'data: ' + json.dumps({
                    'success': True, 'code': '0000',
                    'data': {'dialogueId': 'dlg-1', 'sessionId': 'ses-1', 'flowResult': {'resultType': 1, 'outContent': '测试'}},
                }) + '\n\n'
                return FakeResp(200, text=sse, headers={'Content-Type': 'text/event-stream'})
            if url.endswith('/chat/v2/pollingUpdate'):
                return FakeResp(200, json_data={
                    'success': True, 'code': '0000',
                    'data': {
                        'dialogueId': 'dlg-1',
                        'userId': 'uid-1',
                        'sessionId': 'ses-1',
                        'status': 3,
                        'dialogueInputInfo': {'dialogue': '云盘脚本功能验证（2026-11）：请只回复“测试成功”。'},
                        'outputList': [{'resultType': 1, 'errorCode': '0000', 'outContent': '测试成功'}],
                    },
                })
            if url.endswith('/base/list'):
                rows = [{'baseId': b} for b in sorted(joined)]
                return FakeResp(200, json_data={'success': True, 'code': '0000', 'data': {'baseList': rows, 'nextPageCursor': None}})
            if url.endswith('/square/list'):
                return FakeResp(200, json_data={
                    'success': True, 'code': '0000',
                    'data': {'list': [{
                        'baseId': 'kb-free-1', 'name': '公开资料库',
                        'openLevel': 1, 'squareStatus': 1, 'squareAuditStatus': 5,
                        'permissionType': 2, 'sponsorStatus': 0, 'paid': False,
                    }]},
                })
            if url.endswith('/base/share/get'):
                bid = kwargs['json']['baseId']
                return FakeResp(200, json_data={'success': True, 'code': '0000', 'data': {'isJoined': bid in joined}})
            if url.endswith('/base/share/join'):
                joined.add(kwargs['json']['baseId'])
                return FakeResp(200, json_data={'success': True, 'code': '0000', 'data': {}})
            raise AssertionError(f'unexpected {method} {url}')

        cache = CredentialCache()
        with patch('activities.cloud_tasks.ai_helper.request_cloud_ticket', return_value=(snapshot, 'ydrz-t')):
            aiclient = CloudAiClient(
                lambda: snapshot,
                cache,
                now=now_fn,
                load_journal=lambda tid, p: journals.get((tid, p)),
                create_journal=lambda tid, p, e: False if (tid, p) in journals else (journals.__setitem__((tid, p), dict(e)) or True),
                update_journal=lambda tid, p, e: journals.__setitem__((tid, p), dict(e)),
                session_factory=lambda: FakeSession(handler),
            )
            with aiclient.connect():
                chat = aiclient.chat_check({'id': 609, 'limitType': 'MONTH'})
                self.assertTrue(chat['created'])
                self.assertEqual(chat['answer'], '测试成功')
                join = aiclient.join_check({'id': 547, 'limitType': 'MONTH'})
                self.assertTrue(join['created'])
                self.assertTrue(join['server_saved'])

    def test_survey_validation_and_task_620_rate_limit_detection(self):
        qnr = _make_questionnaire()
        # Reject score <= 6 without improvements (never fabricate)
        with self.assertRaises(CheckinError):
            CloudSurveyClient.prepare(qnr, {'score': 5, 'improvements': [], 'follow_up': False})
        # Valid low score with explicit owner improvements
        sub = CloudSurveyClient.prepare(qnr, {'score': 5, 'improvements': ['上传速度', '其他'], 'other': '希望更快', 'follow_up': False})
        self.assertEqual(len(sub['answers']['questionList']), 3)  # Q1, Q2, Q4 (optional Q3 empty)

        # Task 620 detects -800 rate-limit immediately
        def rate_limited_handler(sess, method, url, **kwargs):
            return FakeResp(200, text='{"code": -800, "msg": "请求频繁"}')

        with self.assertRaises(CheckinError) as ctx:
            complete_h5_entry(
                {'id': 620},
                'https://qqt.cmicrwx.cn/sso.action?token=abc123',
                session_factory=lambda: FakeSession(rate_limited_handler),
            )
        self.assertEqual(ctx.exception.code, 'RATE_LIMITED')
        self.assertEqual(ctx.exception.status, 429)


class CloudSchedulerAndHostTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_path = Path(self.temp.name) / 'accounts.sqlite3'
        self.storage = DatabaseLoginStorage(self.db_path)

    def test_scheduler_sign_device_refresh_pending_lockout_and_catchup(self):
        clock = [datetime(2026, 11, 30, 8, 20, tzinfo=SHANGHAI)]
        device_gen_calls = []
        sign_attempts = [0]
        signed_flag = [False]
        beans = [100]

        def gen_device(seed):
            device_gen_calls.append(seed)
            return {
                'deviceId': f'BGenDevice{len(device_gen_calls)}0123456789abcdefghijklmnopqrstuvwxyz',
                'userAgent': 'Mozilla/5.0 Chrome/120.0.0.0',
                'created_at': clock[0].isoformat(),
            }

        class FakeActivity:
            def __init__(self, device):
                self.device_id = device['deviceId'] if device else ''
                self.user_agent = device['userAgent'] if device else ''

            def set_device(self, d):
                self.device_id = d['deviceId']
                self.user_agent = d['userAgent']

            @contextmanager
            def connect(self):
                yield self

            def state(self):
                return {'total': beans[0], 'signCount': 1 if signed_flag[0] else 0, 'monthDays': 1 if signed_flag[0] else 0, 'cal': [], 'receiveList': []}, signed_flag[0]

            def tasks(self):
                return [
                    {'id': 607, 'name': '下月预约', 'state': 'FINISH', 'currstep': 1, 'button': {'app': {'action': 'done'}}},
                    {'id': 522, 'name': '上传100个文件', 'state': 'WAIT', 'currstep': 0, 'button': {'app': {'action': 'upload'}}},
                    {'id': 620, 'name': '访问全球通星动日', 'state': 'WAIT', 'currstep': 0, 'button': {'app': {'action': 'h5'}}},
                ]

            def start_sign(self):
                sign_attempts[0] += 1
                if sign_attempts[0] == 1:
                    raise CheckinError('设备风控校验未通过', 'DEVICE_REJECTED', 409)
                signed_flag[0] = True
                beans[0] += 10
                return {'todaySignIn': False, 'signInPoints': 10}

        cache = CredentialCache(self.storage)
        sched = CloudTasksScheduler(
            lambda: [{'id': 'acc-1', 'name': '测试', 'phone_masked': '138****8000', 'status': 'active'}],
            lambda lid, dev: FakeActivity(dev),
            lambda *a: None,
            lambda *a: None,
            self.storage,
            credential_cache=cache,
            device_generator=gen_device,
            now=lambda: clock[0],
            wait_fn=lambda _s: False,
        )
        self.addCleanup(sched.shutdown)

        # Default settings keep 522 and 620 OFF
        self.assertFalse(sched.data['settings']['enable_task_522'])
        self.assertFalse(sched.data['settings']['enable_task_620'])

        # Run sign -> generates V8 device once, gets DEVICE_REJECTED, refreshes ONCE, succeeds!
        sched._work('acc-1', 'all', automatic=True)
        self.assertTrue(signed_flag[0])
        self.assertEqual(beans[0], 110)
        self.assertEqual(len(device_gen_calls), 2)  # initial + 1 bounded refresh
        self.assertTrue(sched.data['automatic']['acc-1']['complete'])

        # Pending sign blocks duplicate start_sign; read-only refresh clears pending when already signed
        sched._set_pending('acc-1', 'sign', {'before_total': 110})
        sched._refresh('acc-1')
        self.assertNotIn('acc-1', sched.data['pending'])

        # Forget removes cloud state & all 3 cloud credential scopes, preserving unrelated scopes
        self.storage.save_credentials(ACTIVITY_CREDENTIAL_SCOPE, 'acc-1', {'phone': '13800138000'})
        self.storage.save_credentials(FILE_CREDENTIAL_SCOPE, 'acc-1', {'phone': '13800138000'})
        self.storage.save_credentials(AI_CREDENTIAL_SCOPE, 'acc-1', {'phone': '13800138000'})
        self.storage.save_credentials('checkin:cloudtrial', 'acc-1', {'phone': '13800138000'})
        sched.forget('acc-1')
        self.assertIsNone(self.storage.load_credentials(ACTIVITY_CREDENTIAL_SCOPE, 'acc-1'))
        self.assertIsNone(self.storage.load_credentials(FILE_CREDENTIAL_SCOPE, 'acc-1'))
        self.assertIsNone(self.storage.load_credentials(AI_CREDENTIAL_SCOPE, 'acc-1'))
        self.assertIsNotNone(self.storage.load_credentials('checkin:cloudtrial', 'acc-1'))

    def test_host_routes_feature_switch_safe_deletion_and_package_zip(self):
        app = create_app(database_path=self.db_path)
        client = app.test_client()
        manager = app.extensions['platform_manager']
        self.addCleanup(manager.shutdown)

        self.assertIn('cloud-tasks', manager.platforms)
        self.assertEqual(client.get('/cloud-tasks').status_code, 200)
        self.assertEqual(client.get('/api/cloud-tasks/status').status_code, 200)

        # Settings API validates time & task toggles
        self.assertEqual(client.post('/api/cloud-tasks/settings', json={'enabled': True, 'run_time': '99:99:99'}).status_code, 400)
        ok = client.post('/api/cloud-tasks/settings', json={
            'enabled': True,
            'run_time': '08:30:15',
            'enable_task_522': True,
            'enable_task_620': False,
        })
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(client.get('/api/cloud-tasks/status').json['settings'], {
            'enabled': True,
            'run_time': '08:30:15',
            'enable_task_522': True,
            'enable_task_620': False,
            'exchange_prizes': '',
            'exchange_auto': False,
        })
        # 抢兑商品 ID 校验：只接受数字，逗号分隔，最多 10 个
        self.assertEqual(client.post('/api/cloud-tasks/settings', json={
            'enabled': True, 'run_time': '08:30:15', 'exchange_prizes': '261208001,abc',
        }).status_code, 400)
        ok_ex = client.post('/api/cloud-tasks/settings', json={
            'enabled': True, 'run_time': '08:30:15', 'enable_task_522': True, 'enable_task_620': False,
            'exchange_prizes': '261208001，251230014', 'exchange_auto': True,
        })
        self.assertEqual(ok_ex.status_code, 200)
        self.assertEqual(ok_ex.json['settings']['exchange_prizes'], '261208001,251230014')
        self.assertTrue(ok_ex.json['settings']['exchange_auto'])

        # Disabling feature returns 423
        self.assertEqual(client.post('/api/features/cloud-tasks', json={'enabled': False}).status_code, 200)
        self.assertEqual(client.get('/api/cloud-tasks/status').status_code, 423)
        self.assertEqual(client.post('/api/features/cloud-tasks', json={'enabled': True}).status_code, 200)

        # Safe deletion cleans cloud scopes while preserving checkin:cloudtrial & qwhdmark
        unified = app.extensions['unified_logins']
        saved = unified.remember('13800138000', 'JSESSIONID=abc', {'provinceCode': '100'}, token='cached-token')
        manager.storage.save_credentials(ACTIVITY_CREDENTIAL_SCOPE, saved.id, {'phone': saved.phone})
        manager.storage.save_credentials('checkin:cloudtrial', saved.id, {'phone': saved.phone})
        manager.storage.save_credentials('qwhdmark:1021122301', saved.id, {'phone': saved.phone})
        manager.delete('cloud-tasks')
        self.assertIsNone(manager.storage.load_activity_data(SCOPE))
        self.assertIsNone(manager.storage.load_credentials(ACTIVITY_CREDENTIAL_SCOPE, saved.id))
        self.assertIsNotNone(manager.storage.load_credentials('checkin:cloudtrial', saved.id))
        self.assertIsNotNone(manager.storage.load_credentials('qwhdmark:1021122301', saved.id))

        # Activity package ZIP builds cleanly and includes pinned fp.min.js
        folder = ROOT / 'activities' / 'cloud_tasks'
        manifest = read_manifest(folder, packaged=True)
        self.assertEqual(manifest.id, 'cloud-tasks')
        self.assertEqual(manifest.home, '/cloud-tasks')
        out_zip = Path(self.temp.name) / 'cloud-tasks.zip'
        completed = subprocess.run(
            [sys.executable, str(ROOT / 'activity_packages.py'), str(folder), str(out_zip)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        with ZipFile(out_zip) as zf:
            names = set(zf.namelist())
            self.assertTrue(any(n.endswith('assets/fp.min.js') for n in names))


class CloudRedPacketAndTokenPkTests(unittest.TestCase):
    def test_red_packet_login_sign_and_task_dispatch(self):
        import hashlib as _hashlib

        seen_headers = []
        calls = []

        def handler(sess, method, url, **kwargs):
            calls.append(url)
            if url.endswith('/user/tokenValidate'):
                self.assertEqual(kwargs['json']['token'], 'sso-001216')
                self.assertEqual(kwargs['headers']['token'], '')
                return FakeResp(200, json_data={'header': {'status': '200'}, 'data': {'token': 'rp-token'}})
            if url.endswith('/redpacket/configTaskLoginList'):
                seen_headers.append(kwargs['headers'])
                return FakeResp(200, json_data={'header': {'status': '200'}, 'data': {
                    'configTaskSignList': [{'isToday': 1, 'status': 0, 'signAmount': 10}],
                    'configTaskDailyList': [{'id': 11, 'taskCode': 'MONTHLY_4', 'taskName': '分享活动', 'userStatus': 0}],
                    'configTaskMonthlyList': [{'id': 13, 'taskCode': 'MONTHLY_6', 'taskName': '体验任意一款云应用', 'userStatus': 0}],
                    'configTaskNoviceList': [{'id': 12, 'taskCode': 'NOVICE_1', 'taskName': '领定向流量', 'userStatus': 0}],
                }})
            if url.endswith('/redpacket/userSign'):
                return FakeResp(200, json_data={'header': {'status': '200'}, 'data': {'status': 1}})
            if url.endswith('/redpacket/userAccountInfo'):
                return FakeResp(200, json_data={'header': {'status': '200'}, 'data': {'info': {'canAmount': 100, 'totalAmount': 500}}})
            if url.endswith('/redpacket/userCompleteTask'):
                return FakeResp(200, json_data={'header': {'status': '200'}, 'data': {'status': 1}})
            if url.endswith('/redpacket/userBrowse'):
                return FakeResp(200, json_data={'header': {'status': '200'}, 'data': {'status': 1}})
            if url.endswith('/thirdapi/huawei/thirdQueryUserRelationshipV2'):
                return FakeResp(200, json_data={'header': {'status': '200'}, 'data': {'data': {'subscribeDetails': []}}})
            if url.endswith('/redpacket/userToastInfo'):
                return FakeResp(200, json_data={'header': {'status': '200'}, 'data': {
                    'lastUserPrize': {'prizeName': '签到红包', 'prizeAmount': 10}}})
            raise AssertionError(f'unexpected {method} {url}')

        client = CloudRedPacketClient(
            lambda: 'sso-001216',
            'TestUA/1.0',
            wait_fn=lambda _seconds: None,
            session_factory=lambda: FakeSession(handler),
        )
        with client.connect():
            messages = client.run()

        # Sign = md5(requestId + appId + token + SIGN_KEY + timestamp)
        headers = seen_headers[0]
        raw = headers['requestId'] + headers['appId'] + headers['token']
        expected = _hashlib.md5(f"{raw}e10adc3949ba59abbe56e057f20f883e{headers['timestamp']}".encode()).hexdigest()
        self.assertEqual(headers['sign'], expected)
        self.assertEqual(headers['token'], 'rp-token')
        self.assertEqual(headers['x-channelSrc'], 'red-cmccapp')

        joined = ' | '.join(f'{state}:{text}' for state, text in messages)
        self.assertIn('已完成：每日签到（0.10元）', joined)
        self.assertIn('红包派对奖励：签到红包 +0.10元', joined)
        self.assertIn('需手动完成：领定向流量（需跳转领取定向流量）', joined)
        self.assertIn('已登记：体验任意一款云应用（未完成）', joined)
        self.assertIn('红包派对余额：可用1.00元，累计5.00元', joined)

    def test_tokenpk_wait_actions_assist_and_prize_status(self):
        task_state = {'tasks': [
            {'id': 1, 'name': '上传照片存云盘', 'state': 'WAIT', 'button': {'android': {'ext': 'uploadPhoto'}}},
            {'id': 2, 'name': '分享活动给好友', 'state': 'WAIT', 'button': {'android': {'ext': 'inviteFriend'}}},
            {'id': 3, 'name': '开启智能相册', 'state': 'WAIT', 'button': {'android': {'ext': 'backup'}}},
            {'id': 4, 'name': '打开活动页', 'state': 'WAIT', 'button': {'android': {'ext': 'openUrl'}}},
        ]}
        assisted = []
        assist_headers = []

        def handler(sess, method, url, **kwargs):
            if url.endswith('/ycloud/tokenpk/task/list'):
                return FakeResp(200, json_data={'code': 0, 'result': task_state['tasks']})
            if url.endswith('/ycloud/tokenpk/invite/generateInviteCode'):
                return FakeResp(200, json_data={'code': 0, 'result': 'own-code'})
            if url.endswith('/ycloud/tokenpk/task/smartAlbum/open'):
                return FakeResp(200, json_data={'code': 0, 'result': {}})
            if url.endswith('/ycloud/tokenpk/invite/acceptInvite'):
                assisted.append(kwargs.get('data'))
                assist_headers.append(kwargs.get('headers') or {})
                return FakeResp(200, json_data={'code': 0, 'msg': 'ok'})
            if url.endswith('/ycloud/tokenpk/toplist/progress/queryHome'):
                return FakeResp(200, json_data={'code': 0, 'result': {'rewardStages': []}})
            if url.endswith('/ycloud/tokenpk/toplist/progress/autoReceiveLotteryChance'):
                return FakeResp(200, json_data={'code': 0, 'result': {}})
            if url.endswith('/ycloud/tokenpk/toplist/progress/queryRemainChance'):
                return FakeResp(200, json_data={'code': 0, 'result': 0})
            if url.endswith('/ycloud/prizeApi/checkPrize/getUserPrizeLogPageV2'):
                return FakeResp(200, json_data={'code': 0, 'result': {'result': [
                    {'flag': 1, 'prizeName': '移动云盘1万tokens叠加包'},
                ]}})
            raise AssertionError(f'unexpected {method} {url} {kwargs}')

        client = CloudActivityClient(lambda: {}, None)
        client.session = FakeSession(handler)
        summary = client.tokenpk_run({
            'upload_photo': lambda: '已上传任务照片到云盘',
            'share_file': lambda: '已生成任务分享链接',
        })
        self.assertIn('任务动作 4 项', summary)
        self.assertIn('上传照片存云盘：已上传任务照片到云盘', summary)
        self.assertIn('分享活动给好友：已生成活动邀请码', summary)
        self.assertIn('打开活动页：需在 APP 打开指定页面', summary)

        self.assertIn('好友助力成功', client.tokenpk_assist())
        self.assertEqual(assisted, ['code=' + 'eb11f7338ef147c48b39d92ec14e75bd2008'])
        # Session already carries JSON content-type (httpx/Android): must not send two content-type headers
        # (duplicated header made the official gateway answer HTTP 404).
        client.session.headers = {'content-type': 'application/json;charset=UTF-8', 'User-Agent': 'UA'}
        self.assertIn('好友助力成功', client.tokenpk_assist())
        keys = [k.lower() for k in assist_headers[-1]]
        self.assertEqual(keys.count('content-type'), 1)
        self.assertEqual(
            {v for k, v in assist_headers[-1].items() if k.lower() == 'content-type'},
            {'application/x-www-form-urlencoded;charset=UTF-8'},
        )
        prize = client.tokenpk_prizes()
        self.assertIn('待领取 1 项', prize)
        self.assertIn('移动云盘1万tokens叠加包', prize)

    def test_red_packet_block_does_not_clobber_cloud_state(self):
        # 12/24 regression: `for state, message in red_packet.run()` shadowed the cloud state dict,
        # so `_claim_all_rewards` crashed with AttributeError: 'str' object has no attribute 'get'.
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        storage = DatabaseLoginStorage(
            Path(temp.name) / 'state.sqlite3',
            protect=lambda v: b'enc:' + v,
            unprotect=lambda v: v.removeprefix(b'enc:'),
        )
        state = {'cal': [], 'total': 1, 'signCount': 1, 'monthDays': 1, 'receiveList': []}

        class FakeActivity:
            user_agent = 'UA'
            device_id = ''

            def spec_token(self, source_id):
                self.source_id = source_id
                return 'sso-001216'

            def tasks(self):
                return []

            def state(self):
                return dict(state), True

        class FakeRedPacket:
            @contextmanager
            def connect(self):
                yield self

            def run(self):
                return [('completed', '已完成：每日签到'), ('waiting', '需手动完成：X')]

        scheduler = CloudTasksScheduler(
            lambda: [{'id': 'acc-1', 'name': '主号', 'status': 'active'}],
            lambda _login_id, _device: FakeActivity(),
            None,
            None,
            storage,
            red_packet_factory=lambda _login_id, _ua, _sso: FakeRedPacket(),
        )
        self.addCleanup(scheduler.shutdown)
        out_state, out_tasks, failures, completed = scheduler._run_task_suite(
            FakeActivity(), 'acc-1', dict(state), [],
            cfg={'enable_task_522': False, 'enable_task_620': False},
        )
        self.assertIsInstance(out_state, dict)
        self.assertEqual(out_state['total'], 1)
        self.assertEqual(out_tasks, [])
        self.assertEqual(failures, [])
        self.assertEqual(completed, 0)
        self.assertTrue(any('已完成：每日签到' in r['message'] for r in scheduler.data['records']['acc-1']))


def _encode_png(width: int, height: int, rows) -> bytes:
    raw = b''.join(b'\x00' + bytes(v for px in row for v in px) for row in rows)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (len(data).to_bytes(4, 'big') + kind + data
                + (zlib.crc32(kind + data) & 0xffffffff).to_bytes(4, 'big'))

    ihdr = width.to_bytes(4, 'big') + height.to_bytes(4, 'big') + bytes((8, 6, 0, 0, 0))
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', ihdr) + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b'')


def _slide_fixture(offset_x: int = 30, piece_x0: int = 1):
    def color(x, y):
        return ((x * 37 + y * 91) % 256, (x * 53 + y * 17) % 256, (x * 11 + y * 71) % 256)

    piece = []
    for y in range(12):
        row = []
        for x in range(12):
            if piece_x0 <= x < piece_x0 + 10 and 1 <= y <= 10:
                row.append((*color(x - piece_x0, y - 1), 255))
            else:
                row.append((0, 0, 0, 0))
        piece.append(row)
    bg = []
    for y in range(24):
        row = []
        for x in range(80):
            if 1 <= y <= 10 and offset_x <= x < offset_x + 10:
                row.append((*color(x - offset_x, y - 1), 255))
            else:
                row.append((10, 20, 30, 255))
        bg.append(row)
    return (base64.b64encode(_encode_png(12, 12, piece)).decode(),
            base64.b64encode(_encode_png(80, 24, bg)).decode())


class CloudExchangeAndSliderTests(unittest.TestCase):
    def test_classify_marks_click_type_tasks_executable(self):
        row = classify_task(
            {'id': 777, 'name': '浏览云盘活动页', 'state': 'WAIT', 'currstep': 0,
             'stepTypeSet': ['click'], 'button': {}},
            device_ready=True,
        )
        self.assertEqual(row['category'], 'executable')
        excluded = classify_task(
            {'id': 778, 'name': '随便看看', 'state': 'WAIT', 'currstep': 0,
             'stepTypeSet': ['openapp'], 'button': {}},
            device_ready=True,
        )
        self.assertEqual(excluded['category'], 'excluded')

    def test_exchange_products_and_per_account_targets(self):
        class FakeExchangeActivity:
            user_agent = 'UA'
            device_id = ''

            @contextmanager
            def connect(self):
                yield self

            def exchange_list(self):
                return [
                    {'prizeId': 2, 'prizeName': '已抢光券', 'remain': 0, 'groupId': '16'},
                    {'prizeId': 261208001, 'prizeName': '2GB全国流量日包', 'remain': 9, 'groupId': '15'},
                ]

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        storage = DatabaseLoginStorage(
            Path(temp.name) / 'state.sqlite3',
            protect=lambda v: b'enc:' + v,
            unprotect=lambda v: v.removeprefix(b'enc:'),
        )
        accounts = [
            {'id': 'acc-1', 'name': '主号', 'status': 'active'},
            {'id': 'acc-2', 'name': '备号', 'status': 'active'},
        ]
        scheduler = CloudTasksScheduler(
            lambda: accounts,
            lambda _lid, _dev: FakeExchangeActivity(),
            None,
            None,
            storage,
        )
        self.addCleanup(scheduler.shutdown)

        products = scheduler.exchange_products('acc-1')
        self.assertEqual(products['in_stock'], 1)
        self.assertEqual(products['items'][0]['prizeId'], 261208001)  # 有库存的排前面
        self.assertEqual(products['selected'], [])

        saved = scheduler.set_exchange_targets('acc-1', ['261208001'], auto=True)
        self.assertEqual(saved['prizes'], ['261208001'])
        self.assertTrue(scheduler.data['settings']['exchange_auto'])
        self.assertEqual(scheduler._exchange_prizes_for('acc-1'), [261208001])
        self.assertEqual(scheduler._exchange_prizes_for('acc-2'), [])  # 其他账号不受影响
        with self.assertRaises(CheckinError):
            scheduler.set_exchange_targets('acc-1', ['abc'])
        with self.assertRaises(CheckinError):
            scheduler.set_exchange_targets('missing', ['1'])

    def test_slide_offset_matches_synthetic_piece(self):
        puzzle, picture = _slide_fixture(offset_x=30, piece_x0=1)
        self.assertEqual(slide_offset(puzzle, picture), 29)  # bestX(30) - pieceX0(1)
        self.assertIsNone(slide_offset('not-a-png', picture))

    def test_exchange_list_flow_and_prize_exchange_with_slot_wait(self):
        puzzle, picture = _slide_fixture()
        exchanged: list[tuple] = []

        class FakeExchangeClient:
            user_agent = 'UA'
            device_id = 'dev-1'

            @contextmanager
            def connect(self):
                yield self

            def exchange_list(self):
                return [
                    {'prizeId': 261208001, 'prizeName': '2GB全国流量日包', 'remain': 10, 'groupId': '15'},
                    {'prizeId': 261028006, 'prizeName': '2元支付宝话费红包', 'remain': 0, 'groupId': '16'},
                ]

            def exchange_slide(self):
                return {'puzzle': puzzle, 'picture': picture}

            def exchange_prize(self, prize_id, offset):
                exchanged.append((prize_id, offset))
                return {'code': 0, 'result': {'prizeName': '2GB全国流量日包'}}

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        storage = DatabaseLoginStorage(
            Path(temp.name) / 'state.sqlite3',
            protect=lambda v: b'enc:' + v,
            unprotect=lambda v: v.removeprefix(b'enc:'),
        )
        waited: list[float] = []
        clock = datetime(2026, 12, 24, 15, 59, 30, tzinfo=SHANGHAI)
        scheduler = CloudTasksScheduler(
            lambda: [{'id': 'acc-1', 'name': '主号', 'status': 'active'}],
            lambda _lid, _dev: FakeExchangeClient(),
            None,
            None,
            storage,
            now=lambda: clock,
            wait_fn=lambda seconds: (waited.append(seconds), False)[1],
        )
        self.addCleanup(scheduler.shutdown)

        self.assertEqual(_next_exchange_slot(clock), datetime(2026, 12, 24, 16, 0, tzinfo=SHANGHAI))
        self.assertEqual(
            _next_exchange_slot(datetime(2026, 12, 24, 16, 0, 1, tzinfo=SHANGHAI)),
            datetime(2026, 12, 25, 0, 0, tzinfo=SHANGHAI),
        )

        # 未设商品 ID → 只列可抢商品
        scheduler._work_exchange('acc-1')
        messages = [row['message'] for row in scheduler.data['records']['acc-1']]
        self.assertTrue(any('云朵兑换商品共 2 个' in m for m in messages))
        self.assertTrue(any('261208001 2GB全国流量日包/余10' in m for m in messages))
        self.assertTrue(any('云朵抢兑 / 查商品' in m for m in messages))
        self.assertEqual(exchanged, [])

        # 设置商品 ID 后：预热滑块 → 等到 16:00 → 对 261208001 发 exchangeV3，已抢光的跳过
        scheduler.settings({
            'enabled': True, 'run_time': '08:15:00',
            'exchange_prizes': '261208001，261028006', 'exchange_auto': True,
        })
        scheduler._work_exchange('acc-1', automatic=True)
        self.assertEqual([p[0] for p in exchanged], [261208001])
        self.assertIn(exchanged[0][1], (27, 28, 29, 30, 31))
        messages = [row['message'] for row in scheduler.data['records']['acc-1']]
        self.assertTrue(any('云朵抢兑成功：2GB全国流量日包' in m for m in messages))
        self.assertTrue(any('云朵抢兑完成：成功 1 个' in m and '已抢光' in m for m in messages))
        self.assertAlmostEqual(waited[0], 30.0, delta=0.5)


if __name__ == '__main__':
    unittest.main()
