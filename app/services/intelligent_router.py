"""Server-side DCM client for IR. Callers must authenticate and validate UI state."""
from base64 import b64encode
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

APP_ID = 'domain_content_manager'
VERSION = '1.0'
_QUERY = {'type': 'object', 'properties': {'query': {'type': 'string', 'minLength': 1, 'maxLength': 100}},
          'required': ['query'], 'additionalProperties': False}
_EXAMPLES = {
    'item.open': ['פתח את הפריט'], 'item.next': ['הפריט הבא'], 'item.prev': ['הפריט הקודם'],
    'file.next': ['הצג את הבא'], 'file.prev': ['הצג את הקודם'],
    'view.fullscreen': ['הצג במסך מלא'], 'view.exit_fullscreen': ['צא ממסך מלא'],
    'topic.open': [], 'subtopic.open': [], 'content.search': [], 'content.filter': [],
}
CATALOG = {'app_id': APP_ID, 'capabilities_version': VERSION, 'actions': [
    {'id': name, 'examples': examples, 'risk_tags': [],
     'parameters_schema': _QUERY if name in {'topic.open', 'subtopic.open', 'content.search', 'content.filter'} else None}
    for name, examples in _EXAMPLES.items()]}


class RouterUnavailable(RuntimeError):
    pass


class DCMRouterClient:
    """IR provides proposals only; the DCM host owns authentication and execution."""

    def __init__(self, url, token, *, transport=None):
        parsed = urlsplit(url)
        if (parsed.scheme != 'http' or parsed.hostname != '127.0.0.1' or parsed.username or parsed.password
                or parsed.path not in ('', '/') or parsed.query or parsed.fragment):
            raise ValueError('IR URL must be an HTTP loopback origin')
        if not isinstance(token, str) or len(token) < 32 or not token.isascii():
            raise ValueError('a strong application token is required')
        self._http = httpx.Client(base_url=url, headers={'Authorization': 'Bearer ' + token},
                                  timeout=30, trust_env=False, transport=transport)

    def close(self):
        self._http.close()

    def _post(self, path, payload):
        try:
            response = self._http.post(path, json=payload)
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise RouterUnavailable('Intelligent Router is unavailable') from exc

    def register(self):
        result = self._post('/v1/catalog', CATALOG)
        if result != {'app_id': APP_ID, 'capabilities_version': VERSION}:
            raise RouterUnavailable('Invalid router catalog response')

    def intent(self, *, session_id, state_version, allowed_actions, text=None, audio=None):
        allowed = set(allowed_actions)
        if not allowed <= set(_EXAMPLES) or (text is None) == (audio is None):
            raise ValueError('invalid actions or input')
        if audio is not None and (not isinstance(audio, bytes) or not 0 < len(audio) <= 10_000_000):
            raise ValueError('invalid audio')
        self.register()
        request_id = uuid4().hex
        payload = {'request_id': request_id, 'capabilities_version': VERSION, 'session_id': session_id,
                   'state_version': state_version, 'allowed_actions': sorted(allowed)}
        payload.update({'text': text} if text is not None else {'audio_base64': b64encode(audio).decode('ascii')})
        data = self._post('/v1/intent', payload)
        result = data.get('result', {}) if isinstance(data, dict) else {}
        if (not isinstance(data, dict) or not isinstance(result, dict)
                or data.get('session_id') != session_id or result.get('request_id') != request_id
                or result.get('state_version') != state_version or result.get('capabilities_version') != VERSION
                or result.get('status') not in {'action', 'confirmation_required', 'clarification', 'unsupported'}):
            raise RouterUnavailable('Invalid router response')
        action = result.get('action')
        if result['status'] in {'action', 'confirmation_required'}:
            if not isinstance(action, dict) or set(action) != {'id', 'parameters'} or action.get('id') not in allowed:
                raise RouterUnavailable('Invalid router action')
            params = action['parameters']
            if not isinstance(params, dict):
                raise RouterUnavailable('Invalid router parameters')
            if action['id'] in {'topic.open', 'subtopic.open', 'content.search', 'content.filter'}:
                if set(params) != {'query'} or not isinstance(params['query'], str) or not 1 <= len(params['query']) <= 100:
                    raise RouterUnavailable('Invalid router parameters')
            elif params:
                raise RouterUnavailable('Invalid router parameters')
        return data

    def prepare(self, text):
        return self._post('/v1/speech/prepare', {'text': text})

    def answer(self, *, question, context, source_ids, state_version):
        data = self._post('/v1/question', {'question': question, 'context': context,
                          'source_ids': source_ids, 'state_version': state_version})
        if (not isinstance(data, dict) or data.get('state_version') != state_version
                or not isinstance(data.get('sources'), list) or not data['sources']
                or any(not isinstance(source, str) or source not in source_ids for source in data['sources'])):
            raise RouterUnavailable('Invalid answer provenance')
        return data

    def synthesize(self, text):
        try:
            response = self._http.post('/v1/speech/synthesize', json={'text': text})
            response.raise_for_status()
            if response.headers.get('content-type', '').split(';')[0] != 'audio/wav' or not response.content:
                raise ValueError('invalid audio')
            return response.content
        except (httpx.HTTPError, ValueError) as exc:
            raise RouterUnavailable('Speech unavailable') from exc
