"""China Mobile Cloud Drive tasks activity plugin (zero-browser V8 Shumei + pure Python)."""
from __future__ import annotations

from flask import Blueprint, jsonify, render_template, request

from features.checkin.client import CheckinError

from .activity import CloudActivityClient
from .ai_helper import CloudAiClient
from .common import CREDENTIAL_SCOPES, SCOPE, clean_message
from .files import CloudFileClient
from .red_packet import CloudRedPacketClient
from .scheduler import CloudTasksScheduler


class Controller:
    cleanup_storage_keys = (SCOPE,)
    cleanup_storage_prefixes = ()
    cleanup_credential_scopes = CREDENTIAL_SCOPES

    def __init__(self, app, credentials, accounts, storage):
        self.deleted = False
        self.cache = app.extensions.get('credential_cache')
        self.recover = app.extensions.get('app_identity_recover')
        checkin_source = app.extensions.get('checkin_scheduler')

        def account_list():
            if accounts is not None:
                return accounts()
            return checkin_source.accounts() if checkin_source is not None else []

        def cred_provider(login_id: str):
            if credentials is not None:
                return credentials(login_id)
            return checkin_source.credentials(login_id) if checkin_source is not None else None

        def activity_factory(login_id: str, device: dict | None) -> CloudActivityClient:
            return CloudActivityClient(
                lambda: cred_provider(login_id),
                self.cache,
                recover=self.recover,
                device=device,
            )

        def file_factory(
            login_id: str,
            user_agent: str,
            progress,
            load_share,
            create_share,
            update_share,
            should_stop,
        ) -> CloudFileClient:
            return CloudFileClient(
                lambda: cred_provider(login_id),
                self.cache,
                recover=self.recover,
                user_agent=user_agent,
                progress=progress,
                load_share_journal=load_share,
                create_share_journal=create_share,
                update_share_journal=update_share,
                should_stop=should_stop,
            )

        def ai_factory(login_id: str, progress, load_j, create_j, update_j) -> CloudAiClient:
            return CloudAiClient(
                lambda: cred_provider(login_id),
                self.cache,
                recover=self.recover,
                progress=progress,
                load_journal=load_j,
                create_journal=create_j,
                update_journal=update_j,
            )

        def red_packet_factory(login_id: str, user_agent: str, sso_token_provider):
            return CloudRedPacketClient(
                sso_token_provider,
                user_agent,
                progress=lambda msg: controller_record(login_id, msg),
            )

        def controller_record(login_id: str, msg: str) -> None:
            self.scheduler._record(login_id, 'running', msg)

        self.scheduler = CloudTasksScheduler(
            account_list,
            activity_factory,
            file_factory,
            ai_factory,
            storage,
            credential_cache=self.cache,
            red_packet_factory=red_packet_factory,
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
        'cloud_tasks',
        __name__,
        template_folder='templates',
        static_folder='static',
        static_url_path='/activities/cloud-tasks/static',
    )

    @blueprint.before_request
    def available():
        if controller.deleted:
            raise CheckinError('该活动已移除。', 'PLATFORM_DELETED', 410)

    @blueprint.errorhandler(CheckinError)
    def error_handler(error):
        return jsonify(error=clean_message(error), code=error.code), error.status

    @blueprint.get('/cloud-tasks')
    def page():
        return render_template('cloud_tasks.html')

    @blueprint.get('/api/cloud-tasks/status')
    def status():
        return jsonify(controller.scheduler.status())

    @blueprint.post('/api/cloud-tasks/run')
    def run():
        payload = request.get_json(silent=True)
        allowed = {'refresh', 'device', 'sign', 'tasks', 'all', 'task_522', 'cleanup', 'reset_share', 'exchange'}
        if (
            not isinstance(payload, dict)
            or payload.get('kind') not in allowed
            or (payload.get('id') is not None and not isinstance(payload['id'], str))
            or (payload['kind'] in {'refresh', 'device', 'task_522', 'cleanup', 'reset_share'} and not payload.get('id'))
        ):
            raise CheckinError('请选择共享账号与有效操作。', 'INVALID_OPERATION', 400)
        return jsonify(controller.scheduler.queue(payload.get('id'), payload['kind']))

    @blueprint.get('/api/cloud-tasks/exchange-products')
    def exchange_products():
        login_id = request.args.get('id') or ''
        if not login_id:
            raise CheckinError('请选择共享账号后再查看云朵兑换商品。', 'INVALID_OPERATION', 400)
        return jsonify(controller.scheduler.exchange_products(login_id))

    @blueprint.post('/api/cloud-tasks/exchange-targets')
    def exchange_targets():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or not isinstance(payload.get('id'), str) or not payload['id']:
            raise CheckinError('请选择共享账号后再保存抢兑商品。', 'INVALID_OPERATION', 400)
        prizes = payload.get('prizes')
        if prizes is None:
            prizes = []
        if isinstance(prizes, str):
            prizes = [p.strip() for p in prizes.replace('，', ',').split(',') if p.strip()]
        return jsonify(controller.scheduler.set_exchange_targets(
            payload['id'], prizes, payload['auto'] if type(payload.get('auto')) is bool else None
        ))

    @blueprint.post('/api/cloud-tasks/settings')
    def settings():
        return jsonify(controller.scheduler.settings(request.get_json(silent=True)))

    @blueprint.get('/api/cloud-tasks/survey')
    def survey_questions():
        return jsonify(controller.scheduler.fetch_survey_questions())

    @blueprint.post('/api/cloud-tasks/survey')
    def survey_submit():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or not isinstance(payload.get('id'), str) or not payload['id']:
            raise CheckinError('请选择共享账号后再提交问卷。', 'INVALID_SURVEY', 400)
        answers = payload.get('answers')
        if not isinstance(answers, dict):
            raise CheckinError('请填写完整的问卷答案后再提交。', 'INVALID_SURVEY', 400)
        return jsonify(controller.scheduler.submit_survey(payload['id'], answers))

    app.register_blueprint(blueprint)
    return controller
