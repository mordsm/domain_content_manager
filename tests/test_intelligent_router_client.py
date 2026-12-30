import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app.services.intelligent_router import DCMRouterClient, RouterUnavailable
from intelligent_router.api import create_app
from intelligent_router.pilot import dcm_match


def test_dcm_router_intent_voice_speech_and_answer():
    class Transcriber:
        def transcribe(self, audio, *, language):
            assert audio == b'audio' and language == 'he'
            return 'הפריט הבא'
    class Speaker:
        def synthesize(self, text, *, language):
            return b'wave'
    class Answerer:
        def answer(self, *, question, context, source_ids):
            return {'text': context, 'source_ids': list(source_ids)}

    api = create_app(app_tokens={'domain_content_manager': 'x' * 32},
                     matchers={'domain_content_manager': dcm_match}, transcriber=Transcriber(),
                     speaker=Speaker(), answerer=Answerer())
    with TestClient(api) as server:
        def forward(request):
            response = server.request(request.method, request.url.path, headers=dict(request.headers), content=request.content)
            return httpx.Response(response.status_code, content=response.content, headers=dict(response.headers))
        client = DCMRouterClient('http://127.0.0.1:8770', 'x' * 32, transport=httpx.MockTransport(forward))
        args = {'session_id': 's', 'state_version': '7', 'allowed_actions': {'topic.open', 'item.next'}}
        topic = client.intent(**args, text='עבור לנושא תזונה')
        assert topic['result']['action'] == {'id': 'topic.open', 'parameters': {'query': 'תזונה'}}
        voice = client.intent(**args, audio=b'audio')
        assert voice['result']['status'] == 'confirmation_required'
        assert voice['result']['action']['id'] == 'item.next'
        assert client.intent(**{**args, 'allowed_actions': {'item.next'}}, text='עבור לנושא תזונה')['result']['status'] == 'unsupported'
        assert client.prepare('שלום')['original'] == 'שלום'
        assert client.synthesize('שלום') == b'wave'
        answer = client.answer(question='מה?', context='מקור', source_ids=['source'], state_version='7')
        assert answer['text'] == 'מקור' and answer['sources'] == ['source']
        client.close()


def test_client_rejects_wrong_state_unavailable_actions_and_remote_url():
    with pytest.raises(ValueError):
        DCMRouterClient('http://example.com', 'x' * 32)
    def fake(request):
        data = json.loads(request.content)
        if request.url.path == '/v1/catalog':
            return httpx.Response(200, json={'app_id': 'domain_content_manager', 'capabilities_version': '1.0'})
        return httpx.Response(200, json={'session_id': data['session_id'], 'result': {
            'request_id': data['request_id'], 'state_version': 'stale', 'capabilities_version': '1.0',
            'status': 'action', 'action': {'id': 'item.next', 'parameters': {}}}})
    client = DCMRouterClient('http://127.0.0.1:8770', 'x' * 32, transport=httpx.MockTransport(fake))
    with pytest.raises(RouterUnavailable):
        client.intent(session_id='s', state_version='1', allowed_actions={'item.next'}, text='הפריט הבא')
    with pytest.raises(ValueError):
        client.intent(session_id='s', state_version='1', allowed_actions={'delete'}, text='מחק')
    client.close()
