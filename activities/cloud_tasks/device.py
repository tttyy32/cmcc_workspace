"""In-process embedded V8 runner for the pinned Shumei fp.min.js device SDK.

Strictly zero browser automation / zero Chrome CDP: runs the SHA-256 pinned
fp.min.js inside py_mini_racer (V8) reusing wheel_runtime.js with a host-allowlisted
Python HTTP bridge restricted solely to https://slw.h5cmpassport.com:9090/*.
"""
from __future__ import annotations

import asyncio
import base64
from datetime import datetime
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import secrets
from threading import Lock, Semaphore
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from features.checkin.client import CheckinError
from recharge.cmcc import SHANGHAI
from workspace.http_transport import RequestException, requests

from .common import CLOUD_ENTRY, DEFAULT_USER_AGENT

try:
    from py_mini_racer import MiniRacer
except ImportError:  # pragma: no cover - optional only on non-V8 platforms
    MiniRacer = None

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
FP_SDK_PATH = HERE / 'assets' / 'fp.min.js'
FP_SDK_SHA256 = '6153344d73309834afdb6a3ec925b1e6d0cc4ec136e572274ec11ea7fbefca46'
WHEEL_RUNTIME_PATH = REPO_ROOT / 'recharge' / 'member_benefits_runtime' / 'wheel_runtime.js'

SHUMEI_ORGANIZATION = 'FXlyfmWg2AzwbrxDKSv5'
SHUMEI_APP_ID = 'default'
SHUMEI_API_HOST = 'slw.h5cmpassport.com:9090'
SHUMEI_ALLOWED_HOST = 'slw.h5cmpassport.com'
SHUMEI_ALLOWED_PORT = 9090
SHUMEI_PUBLIC_KEY = (
    'MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQC8KHAcHbkCn5rxGgGJE+07tY+pt86D/oZ7sA51'
    'FaEBv2jgno2TI9zHJVYKJynmiKpixgwUcv93EfWIrU/p/UCs5Vu+odS3I4UBp3R7IZ1A0W01Fkum'
    'AHYW2PQpMm8ueQKPLUq/idkpG/9b2JDv/qU+Ks36nbUPwlW4CjdfrV+V9QIDAQAB'
)

_CONTEXT_LOCK = Lock()
_CONTEXT_READY = False
_V8_SEMAPHORE = Semaphore(2)

HttpBridge = Callable[[dict[str, Any]], dict[str, Any] | Awaitable[dict[str, Any]]]

_SHUMEI_HARNESS = r'''
globalThis.__run_cloud_shumei = async function(sdkSource, cfg) {
  const records = [];
  const ua = cfg.userAgent;
  const pageUrl = cfg.pageUrl;
  const origDoc = globalThis.document;

  class ShumeiXHR {
    constructor() {
      this.readyState = 0;
      this.status = 0;
      this.statusText = '';
      this.responseText = '';
      this.response = '';
      this.responseType = '';
      this.reqHeaders = {};
      this.resHeaders = {};
      this.withCredentials = false;
      this.timeout = 0;
      this.onreadystatechange = null;
      this.onload = null;
      this.onerror = null;
      this.ontimeout = null;
    }
    open(method, url) {
      this.method = String(method || 'GET').toUpperCase();
      this.url = String(url || '');
      this.readyState = 1;
      if (this.onreadystatechange) this.onreadystatechange();
    }
    setRequestHeader(k, v) { this.reqHeaders[String(k)] = String(v); }
    getResponseHeader(k) { return this.resHeaders[String(k).toLowerCase()] || null; }
    getAllResponseHeaders() {
      return Object.entries(this.resHeaders).map(([k, v]) => k + ': ' + v).join('\r\n');
    }
    abort() {}
    send(body) {
      records.push({ kind: 'xhr', method: this.method, url: this.url });
      const headers = Object.assign(
        { 'User-Agent': ua, 'Referer': pageUrl, 'Origin': 'https://m.mcloud.139.com' },
        this.reqHeaders
      );
      globalThis.fetch(this.url, { method: this.method, headers, body: body == null ? undefined : body })
        .then(async res => {
          this.status = res.status;
          this.statusText = res.statusText || '';
          this.responseText = await res.text();
          this.response = this.responseText;
          this.readyState = 4;
          if (this.onreadystatechange) this.onreadystatechange();
          if (this.onload) this.onload();
        })
        .catch(err => {
          this.readyState = 4;
          this.status = 0;
          if (this.onreadystatechange) this.onreadystatechange();
          if (this.onerror) this.onerror(err);
        });
    }
  }

  globalThis.XMLHttpRequest = ShumeiXHR;
  globalThis.window = globalThis;
  globalThis.self = globalThis;
  globalThis.top = globalThis;
  globalThis.parent = globalThis;
  globalThis.location = new URL(pageUrl);
  if (origDoc) {
    const hookContainer = el => {
      if (!el) return;
      const origAppend = el.appendChild ? el.appendChild.bind(el) : null;
      const handle = child => {
        if (child && String(child.tagName || '').toUpperCase() === 'SCRIPT' && child.src) {
          const src = String(child.src);
          records.push({ kind: 'script', url: src });
          globalThis.fetch(src, { method: 'GET', headers: { 'User-Agent': ua, 'Referer': pageUrl } })
            .then(async res => {
              const text = await res.text();
              if (res.status >= 200 && res.status < 300) {
                try { (0, eval)(text); child.onload && child.onload(); }
                catch (e) { child.onerror && child.onerror(e); }
              } else {
                child.onerror && child.onerror(new Error('HTTP ' + res.status));
              }
            })
            .catch(e => { child.onerror && child.onerror(e); });
        }
        return origAppend ? origAppend(child) : child;
      };
      el.appendChild = handle;
      el.insertBefore = (child) => handle(child);
    };
    hookContainer(origDoc.head);
    hookContainer(origDoc.body);
    hookContainer(origDoc.documentElement);
  }

  globalThis._smReadyFuncs = [];
  globalThis.SMSdk = {
    onBoxDataReady: () => {},
    ready: (fn) => { if (typeof fn === 'function') globalThis._smReadyFuncs.push(fn); }
  };
  globalThis._smConf = {
    organization: cfg.organization,
    appId: cfg.appId,
    publicKey: cfg.publicKey,
    apiHost: cfg.apiHost,
    protocol: 'https',
  };

  (0, eval)(sdkSource + '\n//# sourceURL=https://m.mcloud.139.com/portal/mobilecloud/js/fp.min.js\n');

  const deviceId = await new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      try {
        const cur = globalThis.SMSdk && typeof globalThis.SMSdk.getDeviceId === 'function'
          ? String(globalThis.SMSdk.getDeviceId() || '')
          : '';
        reject(new Error('SDK timeout (cur=' + cur.slice(0, 12) + ')'));
      } catch (e) {
        reject(new Error('SDK timeout'));
      }
    }, cfg.timeoutMs || 15000);
    if (!globalThis.SMSdk || typeof globalThis.SMSdk.ready !== 'function') {
      clearTimeout(timer);
      reject(new Error('SMSdk.ready unavailable'));
      return;
    }
    globalThis.SMSdk.ready(() => {
      clearTimeout(timer);
      try {
        resolve(String(globalThis.SMSdk.getDeviceId() || ''));
      } catch (e) {
        reject(e);
      }
    });
  });
  return JSON.stringify({ deviceId, userAgent: ua, records });
};
'''


def valid_device_profile(profile) -> bool:
    if not isinstance(profile, dict):
        return False
    device_id = profile.get('deviceId')
    user_agent = profile.get('userAgent')
    return (
        isinstance(device_id, str)
        and device_id.startswith('B')
        and len(device_id) >= 32
        and isinstance(user_agent, str)
        and bool(user_agent.strip())
        and not any(ch in (device_id + user_agent) for ch in '\r\n')
    )


@lru_cache(maxsize=1)
def _pinned_fp_source() -> str:
    try:
        raw = FP_SDK_PATH.read_bytes()
    except OSError as error:
        raise CheckinError('缺少固定云盘数美 SDK 资源文件。', 'DEVICE_SDK_MISSING', 500) from error
    digest = hashlib.sha256(raw).hexdigest()
    if digest != FP_SDK_SHA256:
        raise CheckinError('云盘数美 SDK 校验和不匹配，已拒绝加载。', 'DEVICE_SDK_INVALID', 500)
    return raw.decode('utf-8')


@lru_cache(maxsize=1)
def _wheel_runtime_source() -> str:
    try:
        return WHEEL_RUNTIME_PATH.read_text(encoding='utf-8')
    except OSError as error:
        raise CheckinError('缺少内嵌 V8 运行时辅助脚本。', 'DEVICE_RUNTIME_MISSING', 500) from error


def _create_v8_context():
    global _CONTEXT_READY
    if MiniRacer is None:
        raise CheckinError('当前环境缺少 py_mini_racer，无法采集云盘设备档案。', 'DEVICE_RUNTIME_UNAVAILABLE', 500)
    with _CONTEXT_LOCK:
        if not _CONTEXT_READY:
            ctx = MiniRacer()
            ctx.eval('0')
            _CONTEXT_READY = True
            return ctx
    return MiniRacer()


def _account_seed(seed_key: str) -> tuple[int, str, str]:
    """Derive deterministic per-account browser profile parameters so accounts do not collide."""
    digest = hashlib.sha256(('cloud-tasks-shumei:' + (seed_key or 'default')).encode('utf-8')).digest()
    seed_int = int.from_bytes(digest[:4], 'big') or 1
    chrome_major = 118 + (digest[4] % 10)
    chrome_build = 5900 + (int.from_bytes(digest[5:7], 'big') % 600)
    chrome_patch = 10 + (digest[7] % 180)
    ua = (
        f'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
        f'AppleWebKit/537.36 (KHTML, like Gecko) '
        f'Chrome/{chrome_major}.0.{chrome_build}.{chrome_patch} Safari/537.36'
    )
    # Deterministic per-account minimal PNG-like canvas data URL marker
    canvas_tag = base64.b64encode(digest[8:24]).decode('ascii')
    return seed_int, ua, f'data:image/png;base64,{canvas_tag}'


def _default_shumei_http(payload: dict[str, Any], timeout_s: float) -> dict[str, Any]:
    url = str(payload.get('url') or '')
    method = str(payload.get('method') or 'GET').upper()
    parsed = urlsplit(url)
    if (
        parsed.scheme != 'https'
        or parsed.hostname != SHUMEI_ALLOWED_HOST
        or parsed.port != SHUMEI_ALLOWED_PORT
        or parsed.username
        or parsed.password
        or method not in ('GET', 'POST')
    ):
        raise ValueError('数美 HTTP 桥拒绝了非白名单地址')
    with requests.Session(impersonate='chrome120') as session:
        resp = session.request(
            method,
            url,
            headers=payload.get('headers') or {},
            data=payload.get('body'),
            timeout=(8, max(8.0, timeout_s)),
            allow_redirects=False,
        )
        return {
            'status': resp.status_code,
            'headers': dict(resp.headers),
            'body': resp.text,
            'url': url,
        }


async def _generate_async(
    seed_key: str,
    *,
    timeout_ms: int = 15000,
    http_bridge: HttpBridge | None = None,
) -> dict[str, Any]:
    ctx = _create_v8_context()
    ctx.set_hard_memory_limit(256 * 1024 * 1024)
    wheel_rt = _wheel_runtime_source()
    fp_src = _pinned_fp_source()
    seed_int, ua, canvas_url = _account_seed(seed_key)

    async def bridge(payload_json: Any) -> str:
        try:
            payload = json.loads(str(payload_json))
            if http_bridge is not None:
                result = http_bridge(payload)
                if asyncio.iscoroutine(result):
                    result = await result
            else:
                result = await asyncio.to_thread(_default_shumei_http, payload, timeout_ms / 1000.0)
        except (ValueError, RequestException, OSError) as exc:
            result = {'error': str(exc)}
        return json.dumps(result, ensure_ascii=False, separators=(',', ':'))

    wheel_cfg = {
        'argv': [],
        'env': {
            'COC_USER_AGENT': ua,
            'COC_PAGE_URL': CLOUD_ENTRY,
            'COC_NAVIGATOR_PLATFORM': 'Win32',
            'COC_WHEEL_MIN_LIFETIME_MS': '0',
            'COC_COOKIE': '',
        },
        'host_platform': 'win32',
        'hardware_concurrency': os.cpu_count() or 8,
        'random_seed': seed_int,
        'random_pool': base64.b64encode(secrets.token_bytes(65536)).decode('ascii'),
        'canvas_data_url': canvas_url,
        'dfp_cache': '',
        'edge_context': None,
        'trace_env': False,
    }
    try:
        ctx.eval('globalThis.__PY_CONFIG = ' + json.dumps(wheel_cfg, ensure_ascii=False, separators=(',', ':')) + ';')
        async with ctx.wrap_py_function(bridge) as js_bridge:
            ctx.eval('(fn) => { globalThis.__py_http_json = fn; }')(js_bridge)
            ctx.eval(wheel_rt + '\n//# sourceURL=cloud-shumei-env.js\n')
            ctx.eval(_SHUMEI_HARNESS + '\n//# sourceURL=cloud-shumei-harness.js\n')
            ctx.eval('globalThis.__CLOUD_FP_SRC = ' + json.dumps(fp_src, ensure_ascii=False) + ';')
            run_cfg = {
                'userAgent': ua,
                'pageUrl': CLOUD_ENTRY,
                'organization': SHUMEI_ORGANIZATION,
                'appId': SHUMEI_APP_ID,
                'publicKey': SHUMEI_PUBLIC_KEY,
                'apiHost': SHUMEI_API_HOST,
                'timeoutMs': timeout_ms,
            }
            expr = (
                '__run_cloud_shumei(__CLOUD_FP_SRC, '
                + json.dumps(run_cfg, ensure_ascii=False, separators=(',', ':'))
                + ')'
            )
            raw = await asyncio.wait_for(ctx.eval(expr), timeout=max(18.0, timeout_ms / 1000.0 + 5.0))
        return json.loads(str(raw))
    finally:
        ctx.close()


def _android_http_adapter(http_bridge: HttpBridge | None, timeout_ms: int):
    """Android(Chaquopy) 侧给 Java V8 用的同步 HTTP 桥。"""
    def request(payload_json):
        try:
            payload = json.loads(str(payload_json))
            if http_bridge is not None:
                result = http_bridge(payload)
                if asyncio.iscoroutine(result):
                    result = asyncio.run(result)
            else:
                result = _default_shumei_http(payload, timeout_ms / 1000.0)
        except (ValueError, RequestException, OSError) as exc:
            result = {'error': str(exc)}
        return json.dumps(result, ensure_ascii=False, separators=(',', ':'))
    return request


def manual_device_profile() -> dict[str, Any] | None:
    """备用设备指纹：环境变量或数据目录里的覆盖文件（V8 采集不可用时的回退）。"""
    from runtime_paths import DATA_DIR
    token = str(os.environ.get('LINGXI_CLOUD_DEVICE_ID') or '').strip()
    ua = str(os.environ.get('LINGXI_CLOUD_USER_AGENT') or '').strip()
    if not token:
        path = Path(DATA_DIR) / 'cloud-device-override.json'
        try:
            data = json.loads(path.read_text('utf-8'))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict):
            token = str(data.get('deviceId') or '').strip()
            ua = ua or str(data.get('userAgent') or '').strip()
    if not token:
        return None
    profile = {
        'deviceId': token,
        'userAgent': ua or DEFAULT_USER_AGENT,
        'created_at': datetime.now(SHANGHAI).isoformat(),
        'sdk_sha256': 'manual-override',
    }
    return profile if valid_device_profile(profile) else None


def _generate_android(seed_key: str, *, timeout_ms: int = 15000, http_bridge: HttpBridge | None = None) -> dict[str, Any]:
    """Android：用 APK 内嵌的 javet V8（MemberBenefitsV8.runShumei）跑同一份数美 SDK。"""
    from java import jclass
    wheel_rt = _wheel_runtime_source()
    fp_src = _pinned_fp_source()
    seed_int, ua, canvas_url = _account_seed(seed_key)
    wheel_cfg = {
        'argv': [],
        'env': {
            'COC_USER_AGENT': ua,
            'COC_PAGE_URL': CLOUD_ENTRY,
            'COC_NAVIGATOR_PLATFORM': 'Win32',
            'COC_WHEEL_MIN_LIFETIME_MS': '0',
            'COC_COOKIE': '',
        },
        'host_platform': 'win32',
        'hardware_concurrency': os.cpu_count() or 8,
        'random_seed': seed_int,
        'random_pool': base64.b64encode(secrets.token_bytes(65536)).decode('ascii'),
        'canvas_data_url': canvas_url,
        'dfp_cache': '',
        'edge_context': None,
        'trace_env': False,
    }
    run_cfg = {
        'userAgent': ua,
        'pageUrl': CLOUD_ENTRY,
        'organization': SHUMEI_ORGANIZATION,
        'appId': SHUMEI_APP_ID,
        'publicKey': SHUMEI_PUBLIC_KEY,
        'apiHost': SHUMEI_API_HOST,
        'timeoutMs': timeout_ms,
    }
    raw = jclass('cn.pppyl.lingxiworkspace.MemberBenefitsV8').runShumei(
        json.dumps(wheel_cfg, ensure_ascii=False, separators=(',', ':')),
        wheel_rt,
        _SHUMEI_HARNESS,
        fp_src,
        json.dumps(run_cfg, ensure_ascii=False, separators=(',', ':')),
        _android_http_adapter(http_bridge, timeout_ms),
        int(max(18000, timeout_ms + 5000)),
    )
    return json.loads(str(raw))


def generate_device_profile(
    seed_key: str,
    *,
    timeout_ms: int = 15000,
    http_bridge: HttpBridge | None = None,
) -> dict[str, Any]:
    """Generate a genuine B-prefix Shumei device profile inside embedded V8 (no browser)."""
    with _V8_SEMAPHORE:
        try:
            if os.environ.get('LINGXI_ANDROID') == '1' and MiniRacer is None:
                result = _generate_android(seed_key, timeout_ms=timeout_ms, http_bridge=http_bridge)
            else:
                result = asyncio.run(_generate_async(seed_key, timeout_ms=timeout_ms, http_bridge=http_bridge))
        except CheckinError:
            fallback = manual_device_profile()
            if fallback is not None:
                return fallback
            raise
        except Exception as error:
            fallback = manual_device_profile()
            if fallback is not None:
                return fallback
            raise CheckinError(f'内嵌 V8 采集云盘设备档案失败：{error}', 'DEVICE_CAPTURE_FAILED', 502) from error
    profile = {
        'deviceId': str(result.get('deviceId') or ''),
        'userAgent': str(result.get('userAgent') or DEFAULT_USER_AGENT),
        'created_at': datetime.now(SHANGHAI).isoformat(),
        'sdk_sha256': FP_SDK_SHA256,
    }
    if not valid_device_profile(profile):
        fallback = manual_device_profile()
        if fallback is not None:
            return fallback
        raise CheckinError(
            '数美 SDK 未返回有效的 B 开头设备标识，请稍后重试。',
            'DEVICE_CAPTURE_INVALID',
            502,
        )
    return profile
