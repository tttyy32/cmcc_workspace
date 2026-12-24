"""Isolated HTTP clients for cloud survey (118) and official H5 tasks (604, 620).

All requests run in ephemeral, isolated sessions that never share the cloud JWT or
StarDay cookies. Task 620 explicitly detects `-800` / rate-limit responses so it stops
immediately without colliding with StarDay.
"""
from __future__ import annotations

import copy
import re
from urllib.parse import parse_qs, quote, urljoin, urlsplit

from features.checkin.client import CheckinError
from workspace.feature_runtime import feature_running
from workspace.http_transport import RequestException, requests

from .common import DEFAULT_USER_AGENT, compact_json

SURVEY_BASE = 'https://eva.customer.10086.cn'
QUESTIONNAIRE_ID = '2021102215352902101051001'
QUESTION_IDS = (
    '2021102215280514501055001',
    '2021102215310724201055001',
    '2021102215322152001055001',
    '2021102215335990501055001',
)
SURVEY_ENTRY = SURVEY_BASE + '/dysurvey/QnrTomatoOrange.html?questionnaireId=' + QUESTIONNAIRE_ID + '&sertype=93&channelid=1109'
SURVEY_QUERY = '/dysurveynamicQnr/queryCssQnrById'
SURVEY_SUBMIT = '/dysurveyH5Response/dynamicQuestion'

H5_HOSTS = {604: 'h.139.com', 620: 'qqt.cmicrwx.cn', 431: 'cloud.139.com'}


def _checked_text(value, label: str) -> str:
    if not isinstance(value, str) or any(ord(ch) < 32 and ch not in '\n\t' for ch in value):
        raise CheckinError(f'{label}格式不正确。', 'INVALID_SURVEY', 400)
    weight = sum(1 if 1 <= ord(ch) <= 126 or 65376 <= ord(ch) <= 65439 else 2 for ch in value)
    if weight > 500:
        raise CheckinError(f'{label}超过官方 500 字符限制。', 'INVALID_SURVEY', 400)
    return value


def validate_questionnaire(value: dict) -> dict:
    rows = value.get('questionList') if isinstance(value, dict) else None
    if (
        not isinstance(value, dict)
        or value.get('qnrId') != QUESTIONNAIRE_ID
        or not isinstance(rows, list)
        or len(rows) != 4
        or any(not isinstance(row, dict) for row in rows)
        or [row.get('questionId') for row in rows] != list(QUESTION_IDS)
        or [row.get('questionType') for row in rows] != ['S', 'T', 'A', 'T']
        or [rows[i].get('required') for i in (0, 1, 3)] != ['Y', 'Y', 'Y']
        or rows[2].get('required') not in ('N', 'Y')
        or any(
            row.get('effective') != '1'
            or not isinstance(row.get('questionName'), str)
            or not row['questionName'].strip()
            or type(row.get('questionNum')) is not int
            or row['questionNum'] != idx
            for idx, row in enumerate(rows, 1)
        )
        or type(rows[0].get('intervalMin')) is not int or rows[0]['intervalMin'] != 1
        or type(rows[0].get('intervalMax')) is not int or rows[0]['intervalMax'] != 10
        or rows[3].get('tagList') != ['是', '否']
    ):
        raise CheckinError('云盘问卷题目或选项已变化，请重新核对真实答案，未提交。', 'SURVEY_CHANGED', 409)

    bands = rows[0].get('questionItemList')
    if (
        not isinstance(bands, list)
        or len(bands) != 3
        or any(not isinstance(band, dict) for band in bands)
        or [(band.get('minScore'), band.get('maxScore')) for band in bands] != [(1, 6), (7, 8), (9, 10)]
        or any(band.get('tagEntityList') != [] for band in bands)
        or bands[1].get('tagQuestRelaList') != []
        or bands[2].get('tagQuestRelaList') != []
        or not isinstance(bands[0].get('tagQuestRelaList'), list)
        or len(bands[0]['tagQuestRelaList']) != 1
        or not isinstance(bands[0]['tagQuestRelaList'][0], dict)
        or bands[0]['tagQuestRelaList'][0].get('relaQuestionId') != QUESTION_IDS[1]
        or bands[0]['tagQuestRelaList'][0].get('tagRelaType') != 'Y'
        or rows[1].get('tagRela') != '1'
    ):
        raise CheckinError('云盘问卷评分联动已变化，请重新核对真实答案，未提交。', 'SURVEY_CHANGED', 409)

    for row in (rows[1], rows[3]):
        tags, labels = row.get('tagEntityList'), row.get('tagList')
        if (
            not isinstance(tags, list)
            or not isinstance(labels, list)
            or any(not isinstance(tag, dict) for tag in tags)
            or [tag.get('tagName') for tag in tags] != labels
        ):
            raise CheckinError('云盘问卷选项已变化，请重新核对真实答案，未提交。', 'SURVEY_CHANGED', 409)
    return value


def _form_state(questionnaire: dict, score: int, improvements: list[str], other: str, suggestion: str, follow_up: bool) -> dict:
    result = copy.deepcopy(questionnaire)
    rows = []
    for index, row in enumerate(result['questionList']):
        if index == 1 and score > 6:
            continue
        row.update(
            requiredCopy=row['required'],
            intervalList=[],
            questionMsg='',
            qsItemList='',
            score='',
            indexReplace=-1,
            LabelList=[],
            st_flag=False,
            suggestion='',
            checkbox=False,
            required_flag=False,
        )
        tags = row.get('tagEntityList') or []
        items = row.get('questionItemList') or []
        if tags and not items:
            selected = improvements if index == 1 else ['是' if follow_up else '否']
            for position, tag in enumerate(tags):
                tag['questionItemId'] = str(position)
                tag['flag'] = tag.get('tagName') in selected
                if tag['flag'] and tag.get('tagName') == '其他':
                    tag['suggestion'] = other
            row['LabelList'] = [{
                'questionTitle': row['questionName'],
                'questionId': row['questionId'],
                'questionItemId': '',
                'text': '',
                'flag': False,
                'msg': '',
                'qsItemList': tags,
                'textHint': row.get('textHint', ''),
                'exclusionRules': '',
                'tagCnt': row.get('tagCnt'),
            }]
            row['required_flag'] = bool(selected)
        if items and not tags:
            for grade in range(row['intervalMin'], row['intervalMax'] + 1):
                source = next((item for item in items if item['minScore'] <= grade <= item['maxScore']), {})
                interval = {
                    'questionTitle': row['questionName'],
                    'questionId': row['questionId'],
                    'questionItemId': grade,
                    'text': grade,
                    'flag': grade <= score,
                    'msg': source.get('scoreHint', ''),
                    'qsItemList': source.get('tagEntityList', ''),
                    'tagQuestRelaList': source.get('tagQuestRelaList', []),
                }
                row['intervalList'].append(interval)
                if grade == score:
                    row.update(
                        questionMsg=interval['msg'],
                        qsItemList=interval['qsItemList'],
                        score=score,
                        indexReplace=grade - row['intervalMin'],
                        required_flag=True,
                        st_flag=grade != row['intervalMin'],
                    )
        if index == 2:
            row.update(suggestion=suggestion, required_flag=bool(suggestion.strip()))
        rows.append(row)
    result.update(questionList=rows, dictCode=False, messageFlag=False, image='', suggestion='')
    return result


def validate_survey_answers(answers) -> str | None:
    """Return an exclusion/error reason if answers are missing or incomplete; None when structurally valid."""
    if (
        not isinstance(answers, dict)
        or type(answers.get('score')) is not int
        or not 1 <= answers['score'] <= 10
        or type(answers.get('follow_up')) is not bool
        or (answers['score'] <= 6 and not answers.get('improvements'))
    ):
        return '需要本人填写完整的真实问卷答案后才可提交'
    improvements = answers.get('improvements', [])
    if (
        not isinstance(improvements, list)
        or any(not isinstance(item, str) for item in improvements)
        or len(improvements) != len(set(improvements))
        or (answers['score'] > 6 and improvements)
        or any(not isinstance(answers.get(field, ''), str) or len(answers.get(field, '')) > 500 for field in ('other', 'suggestion'))
        or ('其他' in improvements and not answers.get('other', '').strip())
        or (answers.get('other') and '其他' not in improvements)
    ):
        return '问卷答案尚不完整，请核对后提交'
    return None


class CloudSurveyClient:
    """Isolated HTTP client for the official China Mobile Cloud survey (task 118)."""

    def __init__(self, *, session_factory=None):
        self.session = (session_factory or (lambda: requests.Session(impersonate='chrome120')))()
        self.session.cookies.clear()
        self.headers = {
            'User-Agent': DEFAULT_USER_AGENT,
            'Accept': 'application/json, text/javascript, */*; q=0.01',
            'Accept-Language': 'zh-CN,zh;q=0.9',
            'Connection': 'keep-alive',
            'Referer': SURVEY_ENTRY,
            'Origin': SURVEY_BASE,
            'X-Requested-With': 'XMLHttpRequest',
        }

    def __enter__(self):
        return self

    def __exit__(self, *args):
        try:
            self.session.cookies.clear()
            self.session.close()
        except Exception:
            pass

    def _post(self, path: str, payload: dict, *, read_only: bool):
        if not feature_running():
            raise CheckinError('云盘任务已停止。', 'STOPPED', 409)
        try:
            response = self.session.post(
                SURVEY_BASE + path,
                data=payload,
                headers=self.headers,
                timeout=(10, 20),
                allow_redirects=False,
            )
        except RequestException as error:
            raise CheckinError(
                '云盘问卷服务连接中断，未重复提交。',
                'RESULT_UNCERTAIN' if not read_only else 'UPSTREAM_NETWORK',
                502,
                uncertain=not read_only,
            ) from error
        if response.status_code != 200:
            raise CheckinError(f'云盘问卷 HTTP {response.status_code}，未重复提交。', 'UPSTREAM_REJECTED', 409, uncertain=not read_only)
        return response

    def questions(self) -> dict:
        response = self._post(SURVEY_QUERY, {'questionnaireId': QUESTIONNAIRE_ID}, read_only=True)
        try:
            result = response.json()
        except (ValueError, TypeError) as error:
            raise CheckinError('云盘问卷返回非 JSON，未提交。', 'UPSTREAM_FORMAT', 409) from error
        if (
            not isinstance(result, dict)
            or type(result.get('status')) is not int
            or result['status'] != 0
            or result.get('success') is not True
            or not isinstance(result.get('data'), dict)
        ):
            raise CheckinError('云盘问卷题目查询未确认，未提交。', 'UPSTREAM_FORMAT', 409)
        return validate_questionnaire(result['data'])

    @staticmethod
    def public_schema(questionnaire: dict) -> dict:
        validate_questionnaire(questionnaire)
        rows = questionnaire['questionList']
        return {
            'qnrId': questionnaire['qnrId'],
            'title': str(questionnaire.get('qnrTitle') or '移动云盘满意度调查问卷'),
            'questions': [
                {
                    'index': i + 1,
                    'id': row['questionId'],
                    'type': row['questionType'],
                    'name': row['questionName'],
                    'required': row['required'] == 'Y',
                    'tags': list(row.get('tagList') or []),
                }
                for i, row in enumerate(rows)
            ],
        }

    @staticmethod
    def prepare(questionnaire: dict, answers: dict) -> dict:
        validate_questionnaire(questionnaire)
        if not isinstance(answers, dict):
            raise CheckinError('调查问卷需要本人提供真实评分和是否接受回访的答案。', 'INVALID_SURVEY', 400)
        score, follow_up = answers.get('score'), answers.get('follow_up')
        if type(score) is not int or not 1 <= score <= 10 or type(follow_up) is not bool:
            raise CheckinError('调查问卷必须明确提供 1–10 分评分及是否接受回访，未代填。', 'INVALID_SURVEY', 400)
        improvements = answers.get('improvements', [])
        if (
            not isinstance(improvements, list)
            or any(not isinstance(item, str) for item in improvements)
            or len(improvements) != len(set(improvements))
        ):
            raise CheckinError('问卷改进选项格式不正确。', 'INVALID_SURVEY', 400)
        rows = copy.deepcopy(questionnaire['questionList'])
        allowed = rows[1].get('tagList') or []
        if any(item not in allowed for item in improvements):
            raise CheckinError('问卷改进选项与官方题目不匹配。', 'INVALID_SURVEY', 400)
        if score <= 6 and not improvements:
            raise CheckinError('评分 1–6 分时，需本人真实选择需要改进的方面，未代填。', 'INVALID_SURVEY', 400)
        if score > 6 and improvements:
            raise CheckinError('当前评分不显示改进题，未提交隐藏题答案。', 'INVALID_SURVEY', 400)
        other = _checked_text(answers.get('other', ''), '其他改进意见')
        if '其他' in improvements and not other.strip():
            raise CheckinError('选择其他改进项时，需本人明确填写意见。', 'INVALID_SURVEY', 400)
        if other and '其他' not in improvements:
            raise CheckinError('其他改进意见缺少对应的官方选项。', 'INVALID_SURVEY', 400)
        suggestion = _checked_text(answers.get('suggestion', ''), '问卷建议')
        if rows[2]['required'] == 'Y' and not suggestion.strip():
            raise CheckinError('当前问卷意见为必填项，请本人明确填写后再提交。', 'INVALID_SURVEY', 400)

        question_list = []
        for index, row in enumerate(rows):
            labels, selected_score, selected_text = [], '', ''
            if index == 0:
                selected_score = score
            elif index == 1:
                if score > 6:
                    continue
                labels = [{'surveyLable': item, 'surLaSuggestion': other if item == '其他' else ''} for item in improvements]
            elif index == 2:
                if not suggestion.strip():
                    continue
                selected_text = suggestion
            else:
                labels = [{'surveyLable': '是' if follow_up else '否', 'surLaSuggestion': ''}]
            question_list.append({
                'score': selected_score,
                'questionId': row['questionId'],
                'questionTitle': row['questionName'],
                'answerOrder': row['questionNum'],
                'surveyObjType': row.get('surveyObjType') or '',
                'suggestion': selected_text,
                'surveyLables': labels,
            })
        return {
            'answers': {'qnrSuggestion': '', 'questionList': question_list},
            'questionnaire': _form_state(questionnaire, score, improvements, other, suggestion, follow_up),
        }

    def submit(self, submission: dict, encrypted_phone: str) -> None:
        if not isinstance(encrypted_phone, str) or not encrypted_phone.strip():
            raise CheckinError('云盘问卷缺少官方加密号码，未提交。', 'UPSTREAM_FORMAT', 409)
        payload = {
            'questionList': compact_json(submission['answers']),
            'token': '',
            'serNum': encrypted_phone,
            'channelId': '1109',
            'serType': '93',
            'prvo': '',
            'qnrId': QUESTIONNAIRE_ID,
            'h5PageUrlWeb': '',
            'servalue': '',
            'evaluateResult': compact_json(submission['questionnaire']),
            'detailsUrl': '/dysurvey/detailsofTomatoOrange.html?taskSheetId=',
            'mobileNumber': '',
            'SurveyReqID': '',
            'client': '',
            'timestamp': '',
        }
        response = self._post(SURVEY_SUBMIT, payload, read_only=False)
        if response.text.strip() not in ('1', '2'):
            raise CheckinError('云盘问卷未返回成功或已提交结果，未重复提交。', 'UPSTREAM_REJECTED', 409)


def _checked_url(url: str, host: str):
    if not isinstance(url, str) or not url or any(ch in url for ch in '\r\n'):
        raise CheckinError('云盘 H5 API 未取得有效官方入口。', 'UPSTREAM_FORMAT', 409)
    try:
        parsed = urlsplit(url)
        valid = (
            parsed.scheme == 'https'
            and parsed.hostname == host
            and parsed.port in (None, 443)
            and not parsed.username
            and not parsed.password
        )
    except ValueError:
        valid = False
    if not valid:
        raise CheckinError('云盘 H5 API 入口或重定向主机不匹配。', 'UPSTREAM_FORMAT', 409)
    return parsed


def _entry_query(parsed) -> dict[str, list[str]]:
    query = parse_qs(parsed.query.replace('+', '%2B'), keep_blank_values=True)
    if '?' in parsed.fragment:
        fragment = parse_qs(parsed.fragment.split('?', 1)[1].replace('+', '%2B'), keep_blank_values=True)
        for key, values in fragment.items():
            query.setdefault(key, values)
    return query


def _extract_token(parsed) -> str:
    tokens = _entry_query(parsed).get('token', [])
    if len(tokens) != 1 or not isinstance(tokens[0], str) or not tokens[0].strip() or tokens[0] == '#ssoToken#' or any(ch in tokens[0] for ch in '\r\n'):
        raise CheckinError('云盘 H5 API 缺少当前入口的统一认证票据。', 'UPSTREAM_FORMAT', 409)
    return tokens[0]


def complete_h5_entry(task: dict, url: str, *, user_agent: str = DEFAULT_USER_AGENT, session_factory=None) -> bool:
    """Execute official H5 task authentication (604/620) in a strictly isolated temp Session."""
    if not feature_running():
        raise CheckinError('云盘任务已停止。', 'STOPPED', 409)
    task_id = task.get('id') if isinstance(task, dict) else None
    if type(task_id) is not int or task_id not in H5_HOSTS:
        raise CheckinError('未核验的云盘 H5 API 任务。', 'UPSTREAM_FORMAT', 409)
    if task_id == 431:
        raise CheckinError('云手机 API 需要该业务独立 SDK 真实设备档案，当前无法通过 API 完成。', 'TASK_UNAVAILABLE', 409)

    parsed = _checked_url(url, H5_HOSTS[task_id])
    session = (session_factory or (lambda: requests.Session(impersonate='chrome120')))()
    session.cookies.clear()
    headers = {
        'User-Agent': user_agent or DEFAULT_USER_AGENT,
        'Accept': 'application/json, text/plain, */*',
        'Origin': 'https://' + parsed.hostname,
        'Referer': 'https://' + parsed.netloc + (parsed.path or '/'),
    }
    try:
        if task_id == 604:
            token = _extract_token(parsed)
            req_headers = {**headers, 'Content-Type': 'application/json'}
            channel = _entry_query(parsed).get('channel', [])
            if len(channel) > 1 or (channel and any(ch in channel[0] for ch in '\r\n')):
                raise CheckinError('云阅读入口渠道格式不正确。', 'UPSTREAM_FORMAT', 409)
            if channel:
                req_headers['Channel-Id'] = channel[0]
            dest = 'https://h.139.com/ccopapi/auth/loginByToken/' + quote(token, safe='')
            try:
                response = session.post(dest, headers=req_headers, timeout=(10, 20), allow_redirects=False)
            except RequestException as error:
                raise CheckinError('云阅读统一认证 API 连接中断。', 'UPSTREAM_NETWORK', 502) from error
            if response.status_code != 200:
                raise CheckinError(f'云阅读统一认证 API 未成功（HTTP {response.status_code}）。', 'UPSTREAM_REJECTED', 409)
            try:
                result = response.json()
            except (ValueError, TypeError) as error:
                raise CheckinError('云阅读统一认证 API 未返回 JSON。', 'UPSTREAM_FORMAT', 409) from error
            data = result.get('data') if isinstance(result, dict) else None
            if (
                not isinstance(result, dict)
                or isinstance(result.get('code'), bool)
                or str(result.get('code')) != '200'
                or not isinstance(data, dict)
                or not isinstance(data.get('authToken'), str)
                or not data['authToken'].strip()
                or any(ch in data['authToken'] for ch in '\r\n')
            ):
                raise CheckinError('云阅读统一认证 API 未确认业务会话。', 'UPSTREAM_REJECTED', 409)
            return True

        # Task 620: qqt.cmicrwx.cn/sso.action — isolated session, detect -800 / rate-limit immediately
        if parsed.path != '/sso.action':
            raise CheckinError('全球通星动日入口未匹配官方 SSO API。', 'UPSTREAM_FORMAT', 409)
        _extract_token(parsed)
        current, response = url, None
        for _ in range(5):
            _checked_url(current, parsed.hostname)
            try:
                response = session.get(current, headers=headers, timeout=(10, 20), allow_redirects=False)
            except RequestException as error:
                raise CheckinError('全球通星动日 SSO 连接中断。', 'UPSTREAM_NETWORK', 502) from error
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get('Location') or response.headers.get('location')
                if not isinstance(location, str) or not location:
                    raise CheckinError('全球通星动日 SSO 重定向缺少目标。', 'UPSTREAM_FORMAT', 409)
                current = urljoin(current, location)
                _checked_url(current, parsed.hostname)
                continue
            break
        else:
            raise CheckinError('全球通星动日 SSO 重定向次数超出范围。', 'UPSTREAM_FORMAT', 409)

        text = getattr(response, 'text', '') or ''
        if response.status_code == 429 or '-800' in text or '请求频繁' in text:
            raise CheckinError('全球通星动日入口触发请求频繁（-800），已停止并当日抑制任务 620。', 'RATE_LIMITED', 429)
        if response.status_code != 200:
            raise CheckinError(f'全球通星动日 SSO 未成功（HTTP {response.status_code}）。', 'UPSTREAM_REJECTED', 409)
        if (
            not text.strip()
            or not re.search(r'<!doctype\s+html|<html\b|全球通|星动日', text, re.I)
            or re.search(r'认证失败|鉴权失败|登录失败|令牌(?:无效|过期)|token\s*(?:invalid|expired)', text, re.I)
        ):
            raise CheckinError('全球通星动日 SSO 未返回有效官方页面。', 'UPSTREAM_REJECTED', 409)
        return True
    finally:
        try:
            session.cookies.clear()
            session.close()
        except Exception:
            pass
