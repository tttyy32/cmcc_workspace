"""Cached GitHub Release checks; never replace running programs or user data."""
from __future__ import annotations

from copy import deepcopy
import json
import logging
import math
import os
import re
from threading import Event, RLock, Thread
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from flask import jsonify
from runtime_paths import FROZEN, VERSION
from workspace.accounts.storage import LoginStorageError

REPOSITORY = 'https://github.com/tttyy32/cmcc_workspace'
RELEASES_URL = REPOSITORY + '/releases'
API_URL = 'https://api.github.com/repos/tttyy32/cmcc_workspace/releases/latest'
ANDROID_API_URL = API_URL.removesuffix('/latest') + '?per_page=30'
ANDROID_ASSET = 'LingxiWorkspace-{version}-Android-arm64.apk'
CHECK_INTERVAL = 6 * 3600
MANUAL_INTERVAL = 60


def jclass_apk_updater():
    from java import jclass
    return jclass('cn.pppyl.lingxiworkspace.ApkUpdater').downloadAndInstall


def version_numbers(value):
    match = re.fullmatch(r'v?(\d+)\.(\d+)\.(\d+)(?:\+[a-zA-Z0-9.-]+)?', value)
    return tuple(int(part) for part in match.groups()) if match else None


def _latest_android_release(payload):
    if not isinstance(payload, list):
        raise ValueError('安卓发布列表格式无效')
    candidates = []
    for item in payload:
        if not isinstance(item, dict) or item.get('draft') or item.get('prerelease'):
            continue
        tag = item.get('tag_name')
        version = version_numbers(tag) if isinstance(tag, str) else None
        assets = item.get('assets')
        if version is None or not isinstance(assets, list):
            continue
        name = ANDROID_ASSET.format(version=tag.removeprefix('v').split('+')[0])
        if any(isinstance(asset, dict) and asset.get('name') == name and asset.get('state', 'uploaded') == 'uploaded'
               for asset in assets):
            candidates.append((version, item))
    return max(candidates, key=lambda candidate: candidate[0])[1] if candidates else None


def fetch_release(etag, *, platform=None):
    headers = {'Accept': 'application/vnd.github+json', 'User-Agent': 'LingxiWorkspace/'+VERSION,
               'X-GitHub-Api-Version': '2022-11-28'}
    if etag:
        headers['If-None-Match'] = etag
    try:
        url = ANDROID_API_URL if platform == 'android' else API_URL
        with urlopen(Request(url, headers=headers), timeout=10) as response:
            payload = json.load(response)
            if platform == 'android':
                payload = _latest_android_release(payload)
            return payload, response.headers.get('ETag', '')
    except HTTPError as error:
        if error.code == 304:
            return False, etag
        if error.code == 404:
            return None, ''
        raise


class UpdateChecker:
    def __init__(self, storage=None, *, current_version=VERSION, platform=None, fetcher=None, now=None):
        self.storage, self.current_version = storage, current_version
        self.platform = platform or ('android' if os.environ.get('LINGXI_ANDROID') == '1'
                                    else 'windows' if FROZEN and os.name == 'nt' else 'source')
        self.feed = 'android' if self.platform == 'android' else 'latest'
        self.fetcher = fetcher or (lambda etag: fetch_release(etag, platform=self.platform))
        self.now = now or time.time
        self.lock, self.quit, self.thread, self._check_thread = RLock(), Event(), None, None
        self.checking = False
        self.load_error = ''
        default_data = {'repository': REPOSITORY, 'feed': self.feed, 'release': None, 'etag': '', 'checked_at': 0,
                        'last_attempt_at': 0, 'next_check_at': 0, 'error': ''}
        saved = None
        if storage is not None:
            try:
                loaded = storage.load_update_check()
                if loaded is not None and not isinstance(loaded, dict):
                    raise ValueError('版本检查记录格式无效，已保留原数据库。')
                saved = loaded
            except (LoginStorageError, ValueError) as error:
                self.load_error = str(error)
        self.data = saved or {}
        if self.load_error:
            self.data = {**default_data, 'error': self.load_error}
        elif self.data.get('repository') != REPOSITORY or self.data.get('feed', 'latest') != self.feed:
            self.data = dict(default_data)
            try:
                self._save()
            except LoginStorageError as error:
                self.load_error = str(error)
                self.data['error'] = self.load_error
        else:
            for key, value in default_data.items():
                self.data.setdefault(key, value)

    def _save(self, data=None):
        if self.load_error:
            raise LoginStorageError(self.load_error)
        target = self.data if data is None else data
        if self.storage is not None:
            self.storage.save_update_check(target)
        if data is not None:
            self.data = target

    def status(self):
        with self.lock:
            release = deepcopy(self.data['release'])
            available = bool(release and version_numbers(release['version']) > version_numbers(self.current_version))
            recommended = None
            if release:
                recommended = next((asset for asset in release['assets'] if asset['platform'] == self.platform), None)
                if self.platform == 'source':
                    recommended = {'platform': 'source', 'name': '源代码 ZIP', 'url': release['source_url']}
            return {'current_version': self.current_version, 'platform': self.platform, 'available': available,
                    'checking': self.checking, 'checked_at': self.data['checked_at'],
                    'next_check_at': self.data['next_check_at'], 'error': self.data['error'],
                    'retry_after': max(0, math.ceil(self.data['last_attempt_at'] + MANUAL_INTERVAL - self.now())),
                    'release': release, 'recommended': recommended, 'releases_url': RELEASES_URL}

    def request_check(self, *, force=False):
        with self.lock:
            if self.load_error:
                raise LoginStorageError(self.load_error)
            now = self.now()
            if self.checking or (not force and now < self.data['next_check_at']) or (
                    self.data['last_attempt_at'] and now < self.data['last_attempt_at'] + MANUAL_INTERVAL):
                return self.status()
            updated = {**deepcopy(self.data), 'last_attempt_at': now}
            self._save(updated)
            self.checking = True
            self._check_thread = Thread(target=self._check, daemon=True, name='github-release-check')
            self._check_thread.start()
            return self.status()

    def _check(self):
        patch_data = None
        try:
            with self.lock:
                etag_before = self.data['etag']
                release = deepcopy(self.data['release'])
            payload, etag = self.fetcher(etag_before)
            if payload is None:
                release = None
            elif payload is not False:
                if not isinstance(payload, dict):
                    raise ValueError('发布信息格式无效')
                tag = payload.get('tag_name', '')
                if not isinstance(tag, str) or version_numbers(tag) is None or payload.get('draft') or payload.get('prerelease'):
                    raise ValueError('未取得有效的正式版本')
                raw_assets = payload.get('assets', [])
                if not isinstance(raw_assets, list) or any(not isinstance(item, dict) for item in raw_assets):
                    raise ValueError('发布附件格式无效')
                version = tag.removeprefix('v').split('+')[0]
                root = REPOSITORY + '/releases/download/' + quote(tag, safe='') + '/'
                names = {f'LingxiWorkspace-{version}-Windows-x64.exe': 'windows',
                         f'LingxiWorkspace-{version}-Windows-x64.zip': 'windows-zip',
                         ANDROID_ASSET.format(version=version): 'android'}
                assets = [{'name': item['name'], 'platform': names[item['name']], 'url': root+quote(item['name'], safe=''),
                           'size': item.get('size', 0)} for item in raw_assets if item.get('name') in names]
                release = {'version': version, 'tag': tag, 'title': str(payload.get('name') or tag)[:200],
                           'notes': str(payload.get('body') or '')[:20000], 'published_at': payload.get('published_at'),
                           'url': REPOSITORY+'/releases/tag/'+quote(tag, safe=''), 'assets': assets,
                           'source_url': REPOSITORY+'/archive/refs/tags/'+quote(tag, safe='')+'.zip'}
            now = self.now()
            patch_data = {'release': release, 'etag': etag, 'checked_at': now,
                          'next_check_at': now + CHECK_INTERVAL, 'error': ''}
        except (URLError, TimeoutError, OSError, ValueError) as error:
            delay = 15 * 60
            message = '暂时无法连接 GitHub，请检查网络后重试。'
            if isinstance(error, HTTPError) and error.code in (403, 429):
                message = 'GitHub 检查次数已达限制，稍后自动重试。'
                reset = error.headers.get('X-RateLimit-Reset', '')
                retry = error.headers.get('Retry-After', '')
                if reset.isdigit():
                    delay = max(delay, int(reset)-int(self.now()))
                if retry.isdigit():
                    delay = max(delay, int(retry))
            elif isinstance(error, ValueError):
                message = 'GitHub 发布信息暂时不可用，请稍后重试。'
            patch_data = {'error': message, 'next_check_at': self.now() + delay}
        finally:
            with self.lock:
                self.checking = False
                if patch_data is not None:
                    updated = {**deepcopy(self.data), **patch_data}
                    try:
                        self._save(updated)
                    except LoginStorageError as error:
                        logging.getLogger(__name__).warning('保存版本检查记录失败：%s', error)
            if patch_data is not None and patch_data.get('release'):
                self._auto_install_android()

    def _auto_install_android(self):
        """检测到新版后自动下载 APK 并拉起系统安装界面（每版本只做一次）。"""
        try:
            status = self.status()
            if not status.get('available') or self.platform != 'android':
                return
            version = (status.get('release') or {}).get('version') or ''
            if not version or self.data.get('auto_install_version') == version:
                return
            asset = next((a for a in (status.get('release') or {}).get('assets', []) if a.get('platform') == 'android'), None)
            if not asset or not asset.get('url'):
                return
            from com.chaquo.python import Python
            context = Python.getInstance().getPlatform().getApplication()
            if not jclass_apk_updater()(context, asset['url'], asset['name']):
                return
            self._save({**deepcopy(self.data), 'auto_install_version': version})
        except Exception as error:
            logging.getLogger(__name__).warning('自动下载更新失败：%s', error)

    def start(self):
        with self.lock:
            if self.thread is not None:
                return
            self.thread = Thread(target=self._loop, daemon=True, name='version-updates')
            self.thread.start()

    def _loop(self):
        while not self.quit.is_set():
            try:
                if not self.load_error:
                    self.request_check()
            except LoginStorageError as error:
                logging.getLogger(__name__).warning('定时版本检查写入失败：%s', error)
            self.quit.wait(60)

    def shutdown(self):
        self.quit.set()
        if self.thread is not None:
            self.thread.join(timeout=1)
        check_thread = self._check_thread
        if check_thread is not None and check_thread.is_alive():
            check_thread.join(timeout=1)


def register_updates(app, storage):
    checker = UpdateChecker(storage)
    app.extensions['update_checker'] = checker

    @app.get('/api/updates')
    def updates_status():
        return jsonify(checker.status())

    @app.post('/api/updates/check')
    def updates_check():
        return jsonify(checker.request_check(force=True))

    return checker
