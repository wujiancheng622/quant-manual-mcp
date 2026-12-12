import os
from pathlib import Path
import sys

import anyio
from mcp import ClientSession,StdioServerParameters
from mcp.client.stdio import stdio_client

from conftest import CID


def test_stdio_lists_only_the_six_contract_tools(settings):
    async def smoke():
        params = StdioServerParameters(command=sys.executable,
                  args=['-E','-s','-B','-X','utf8','-m','manual_mcp.server'],
                  cwd=str(Path(__file__).resolve().parents[2]),
                  env={**os.environ,'MANUAL_MCP_PROJECT_ROOT':str(settings.project)})
        with anyio.fail_after(20):
            async with stdio_client(params) as streams, ClientSession(*streams) as session:
                await session.initialize()
                tools = {t.name:t.input_schema for t in (await session.list_tools()).tools}
                assert {k:set(v['properties']) for k,v in tools.items()}=={
                    'lookup_candidate':{'query','limit','status_filter'},
                    'request_review':{'candidate_id','question','focus_paths','parent_task_id','target_paths',
                                      'model','reasoning_effort'},
                    'request_sandbox_experiment':{'candidate_id','user_intent','study_brief','experiment_name',
                                                 'parent_task_id','reference_paths','model','reasoning_effort'},
                    'get_task':{'task_id'},'list_tasks':{'query','task_type','status','limit'},
                    'cancel_task':{'task_id','reason'}}
                assert tools['lookup_candidate']['properties']['limit']['default']==10
                assert 'candidate_id' not in tools['request_review']['required']
                assert 'candidate_id' not in tools['request_sandbox_experiment']['required']
                assert 'model' not in tools['request_review']['required']
                assert 'reasoning_effort' not in tools['request_sandbox_experiment']['required']
                result = await session.call_tool('lookup_candidate',{'query':CID})
                assert not result.is_error
                assert result.structured_content['result_tier']=='official_v1'
                assert result.structured_content['candidate_id']==CID
                print('stdio: initialize → tools/list → tools/call; exactly six tools; structuredContent verified')
    anyio.run(smoke)
