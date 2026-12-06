"""OpenRouter Gemini routing, signed history, and accounting without network calls."""
import copy
import json
import unittest
import httpx
from unittest.mock import patch
from project.llm_client import OpenRouterGeminiClient, create_client
from project.checks.check_react_baseline import response


def native():
    data=response(('wait', {'reason':'test','duration_ms':50})).model_dump()
    data['choices'][0]['message']['reasoning_details']=[{
        'type':'reasoning.encrypted','format':'google-gemini-v1','data':'signed-opaque-data','index':0}]
    data['usage'].update(prompt_tokens=75,completion_tokens=62,total_tokens=137)
    return data


class OpenRouterHydrogenChecks(unittest.TestCase):
    def test_parameters_signed_round_trip_and_original_history(self):
        requests=[]
        def reply(request):
            requests.append(json.loads(request.content))
            self.assertEqual(request.headers['authorization'],'Bearer offline')
            return httpx.Response(200,json=native())
        with OpenRouterGeminiClient('offline',base_url='https://example.test',thinking=True,
                                    transport=httpx.MockTransport(reply)) as client:
            messages=[{'role':'user','content':'Test'}]
            first=client.create(model='google/gemini-4-hydrogen',messages=messages,tools=[],max_completion_tokens=4096)
            message=first.choices[0].message.model_dump(exclude_none=True)
            messages.extend([message,{'role':'tool','tool_call_id':message['tool_calls'][0]['id'],'content':'{}'}])
            before=copy.deepcopy(messages)
            second=client.create(model='google/gemini-4-hydrogen',messages=messages,tools=[])
            self.assertEqual(messages,before)
            self.assertEqual(client.usage_incomplete_count,0)
        self.assertEqual(requests[0]['max_tokens'],4096)
        self.assertEqual(requests[0]['reasoning'],{'effort':'low','exclude':False})
        self.assertEqual(requests[0]['provider'],{'require_parameters':True})
        for key in ('parallel_tool_calls','temperature','max_completion_tokens'):
            self.assertNotIn(key,requests[0])
        self.assertEqual(requests[1]['messages'][1]['reasoning_details'],message['reasoning_details'])
        self.assertEqual(second.usage.completion_tokens,62)

    def test_missing_signature_rejected(self):
        data=native();data['choices'][0]['message'].pop('reasoning_details')
        with OpenRouterGeminiClient('offline',base_url='https://example.test',thinking=True,
                                    transport=httpx.MockTransport(lambda r:httpx.Response(200,json=data))) as client:
            with self.assertRaisesRegex(ValueError,'reasoning_details'):
                client.create(model='google/gemini-4-hydrogen',messages=[],tools=[])

    def test_truncated_calls_are_not_executable(self):
        data=native();data['choices'][0]['finish_reason']='length'
        with OpenRouterGeminiClient('offline',base_url='https://example.test',thinking=True,
                                    transport=httpx.MockTransport(lambda r:httpx.Response(200,json=data))) as client:
            result=client.create(model='google/gemini-4-hydrogen',messages=[],tools=[])
        self.assertEqual(result.choices[0].message.tool_calls,[])

    def test_factory_routes_only_explicit_openrouter_gemini_profile(self):
        config={'provider':'openrouter','api_style':'openrouter_gemini','base_url':'https://example.test',
                'thinking':True,'reasoning_effort':'low','max_attempts':3}
        with create_client(config,'offline',30) as client:
            self.assertIsInstance(client,OpenRouterGeminiClient)
            self.assertEqual(client.max_attempts,3)
