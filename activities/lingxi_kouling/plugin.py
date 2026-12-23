"""Lingxi kouling red-packet activity plugin reusing host QWHD and Lingxi sessions."""
from __future__ import annotations

from flask import Blueprint, jsonify, render_template, request

from features.checkin.client import CheckinClient, CheckinError
from features.lingxi.client import exchange_cookie, verify_token

from .client import KoulingClient
from .scheduler import KoulingScheduler, SCOPE, clean_message


class Controller:
    cleanup_storage_keys = (SCOPE,)
    cleanup_storage_prefixes = ()
    cleanup_credential_scopes = ()

    def __init__(self, app, credentials, accounts, storage):
        self.deleted = False
        self.cache = app.extensions.get('credential_cache')
        checkin_source = app.extensions.get('checkin_scheduler')
        token_provider = app.extensions.get('lingxi_token_provider')

        def account_list():
            if accounts is not None:
                return accounts()
            return checkin_source.accounts() if checkin_source is not None else []

        def cred_provider(login_id: str):
            if credentials is not None:
                return credentials(login_id)
            return checkin_source.credentials(login_id) if checkin_source is not None else None

        def client_factory(login_id: str) -> KoulingClient:
            provider = lambda: cred_provider(login_id)
            if checkin_source is not None:
                auth = checkin_source.client_factory(provider)
                cache = auth.credential_cache
            else:
                cache = self.cache
                auth = CheckinClient(provider, credential_cache=cache)
            return KoulingClient(
                provider,
                cache,
                auth=auth,
                load_route=lambda: self.scheduler.data['route_tags'].get(login_id),
                save_route=lambda state: self.scheduler._change(
                    lambda data: data['route_tags'].__setitem__(login_id, state)
                ),
                after_submit=lambda: self.scheduler.submitted(login_id),
            )

        def ensure_lingxi_token(login_id: str) -> str:
            if token_provider is not None:
                return token_provider.ensure(login_id)
            snapshot = cred_provider(login_id)
            if not isinstance(snapshot, dict) or not isinstance(snapshot.get('cookie'), str):
                raise CheckinError('共享 APP 登录不可用，请在账号管理重新登录。', 'APP_LOGIN_REQUIRED', 401)
            token = exchange_cookie(snapshot['cookie'])
            verify_token(token)
            return token

        def invalidate_lingxi_token(login_id: str, bad_token: str) -> None:
            if token_provider is not None:
                token_provider.invalidate(login_id, bad_token)

        self.scheduler = KoulingScheduler(
            account_list,
            client_factory,
            ensure_lingxi_token,
            storage,
            lingxi_token_invalidate=invalidate_lingxi_token,
        )

    def metadata(self) -> dict:
        return self.scheduler.metadata()

    def busy_login(self, login_id: str) -> bool:
        return self.scheduler.busy_login(login_id)

    def forget(self, login_id: str) -> None:
        self.scheduler.forget(login_id)

    def stop(self, wait: bool = True) -> None:
        self.scheduler.shutdown(wait=wait)


def register(app, credentials, accounts, storage):
    controller = Controller(app, credentials, accounts, storage)
    blueprint = Blueprint(
        'lingxi_kouling',
        __name__,
        template_folder='templates',
        static_folder='static',
        static_url_path='/activities/lingxi-kouling/static',
    )

    @blueprint.before_request
    def available():
        if controller.deleted:
            raise CheckinError('该活动已移除。', 'PLATFORM_DELETED', 410)

    @blueprint.errorhandler(CheckinError)
    def error_handler(error):
        return jsonify(error=clean_message(error), code=error.code), error.status

    @blueprint.get('/lingxi-kouling')
    def page():
        return render_template('lingxi_kouling.html')

    @blueprint.get('/api/lingxi-kouling/status')
    def status():
        return jsonify(controller.scheduler.status())

    @blueprint.post('/api/lingxi-kouling/run')
    def run():
        payload = request.get_json(silent=True)
        if (
            not isinstance(payload, dict)
            or payload.get('kind') not in {'refresh', 'prepare', 'claim', 'burst'}
            or (payload.get('id') is not None and not isinstance(payload['id'], str))
            or (payload['kind'] == 'refresh' and not payload.get('id'))
        ):
            raise CheckinError('请选择共享账号与有效操作。', 'INVALID_OPERATION', 400)
        return jsonify(controller.scheduler.queue(payload.get('id'), payload['kind']))

    @blueprint.post('/api/lingxi-kouling/manual')
    def manual():
        payload = request.get_json(silent=True)
        if (not isinstance(payload, dict) or not isinstance(payload.get('id'), str) or not payload.get('id')
                or not isinstance(payload.get('word'), str)):
            raise CheckinError('请选择账号并填写官方口令。', 'INVALID_OPERATION', 400)
        return jsonify(controller.scheduler.queue_manual(payload['id'], payload['word']))

    @blueprint.post('/api/lingxi-kouling/settings')
    def settings():
        return jsonify(controller.scheduler.settings(request.get_json(silent=True)))

    app.register_blueprint(blueprint)
    return controller
