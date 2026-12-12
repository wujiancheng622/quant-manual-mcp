"""Optional real WSL smoke. Creates a new synthetic project and closes/reopens MCP."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import time

import anyio
from mcp import ClientSession,StdioServerParameters
from mcp.client.stdio import stdio_client

from .conftest import CID,make_settings


def protected_hashes(config):
    paths = [config.catalog/'strategies.sqlite3',config.runtime/'queue.sqlite3',
             config.catalog/'research_materials'/'inbox'/'untouched.pdf']
    paths.extend(p for p in config.jobs.rglob('*') if p.is_file())
    return {str(path):hashlib.sha256(path.read_bytes()).hexdigest() for path in sorted(paths)}


async def smoke(config,extended):
    before = protected_hashes(config)
    params = StdioServerParameters(command=sys.executable,
              args=['-E','-s','-B','-X','utf8','-m','manual_mcp.server'],
              cwd=str(Path(__file__).resolve().parents[2]),env={
                  **os.environ,'MANUAL_MCP_PROJECT_ROOT':str(config.project),'MANUAL_MCP_TIMEOUT_SECONDS':'180'})
    async with stdio_client(params) as streams, ClientSession(*streams) as client:
        await client.initialize()
        start = time.monotonic()
        first = await client.call_tool('request_review',dict(
            candidate_id=CID,question='仅根据 input/baseline/ledger.csv 核对 100、125、100 的峰谷回撤，提供读到的证据。',
            focus_paths=['ledger.csv']))
        second = await client.call_tool('request_sandbox_experiment',dict(
            user_intent='从零在隔离区验证数学计算和脚本输出',
            study_brief='只使用虚构的三个净值点 100、125、100。用 Python 标准库在 /work 创建并实际执行 '
            'experiment.py，计算 20% 最大回撤并写 experiment-result.json，再把两个文件列入 produced_files。'
            '不得访问网络、其他数据或生产路径。给出一项回撤对比，基线值可空。',experiment_name='live-test'))
        assert not first.is_error and not second.is_error,(first,second)
        tasks = [first.structured_content,second.structured_content]
        assert all(t.get('status') in ('queued','running') for t in tasks),tasks
        assert time.monotonic()-start<10,tasks
        for task in tasks:
            print('queued:',task['task_type'],task['task_id'],flush=True)
    print('reopen stdio; lookup by original task IDs',flush=True)
    completed = {}
    with anyio.fail_after(220):
        async with stdio_client(params) as streams, ClientSession(*streams) as client:
            await client.initialize()
            while len(completed)<len(tasks):
                for submitted in tasks:
                    identity = submitted['task_id']
                    if identity in completed:
                        continue
                    answer = await client.call_tool('get_task',{'task_id':identity})
                    item = answer.structured_content
                    if item['status'] in ('succeeded','failed','timed_out'):
                        completed[identity] = item
                        print(item['task_type'],item['status'],'exit',item['exit_code'],flush=True)
                if len(completed)<len(tasks):
                    await anyio.sleep(2)
    output = list(completed.values())
    report = config.project/'verified-live-tasks.json'
    report.write_text(json.dumps(output,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    assert protected_hashes(config)==before,'unexpected change to fake production data'
    assert all(x['status']=='succeeded' for x in output),output
    experiment = next(x for x in output if x['task_type']=='sandbox_experiment')
    assert experiment['result_tier']=='sandbox'
    assert any(Path(p).name=='experiment-result.json' for p in experiment['evidence_paths'])
    if extended:
        await extra_smoke(config,params,experiment)
        assert protected_hashes(config)==before,'unexpected change after cancel/iteration'
    print('verified: six-tool stdio, reattachment, real evidence read, real experiment, unchanged baseline',flush=True)
    print(report)


async def extra_smoke(config,params,experiment):
    async with stdio_client(params) as streams, ClientSession(*streams) as client:
        await client.initialize()

        async def call(name,**args):
            result = await client.call_tool(name,args)
            assert not result.is_error,result
            return result.structured_content

        child = await call('request_review',parent_task_id=experiment['task_id'],
                           question='只从父任务的 experiment-result.json 核对它报告的最大回撤，引用 parent 路径。')
        probe = await call('request_review',question='只读核对 8002、Tushare、FtShare 的 ETF 510300.SH 日线覆盖，'
                           '2026-11-23 至 2026-11-27。引用 probe.json 并区分可用和未核实。')
        cancel = await call('request_sandbox_experiment',user_intent='验证后台中止与日志留存',
                            study_brief='此次只测试取消。请立即执行一条 Python 命令，先用 pathlib 在 /work 写入 '
                                        'cancel-ready.txt，再在同一进程 time.sleep(90)。须实际运行命令，标记证明子命令已经开始。'
                                        '不要访问网络，不涉及真实策略或数据。',
                            experiment_name='cancel-live')
        parent_work = Path(experiment['raw_report_path']).parent
        before_parent = {str(p):p.read_bytes() for p in parent_work.rglob('*') if p.is_file()}
        cancel_root = Path(cancel['sandbox_dir'])
        ready = cancel_root/'work'/'cancel-ready.txt'
        with anyio.fail_after(90):
            while not ready.is_file():
                status = await call('get_task',task_id=cancel['task_id'])
                assert status['status'] in ('queued','running'),status
                await anyio.sleep(.5)
        assert (cancel_root/'wsl-running.json').is_file()
        stopped = await call('cancel_task',task_id=cancel['task_id'],reason='停止本次合成验证')
        assert stopped['status']=='cancelled',stopped
        with anyio.fail_after(25):
            while stopped['cancel_cleanup']!='confirmed':
                await anyio.sleep(.3)
                stopped = await call('get_task',task_id=cancel['task_id'])
        assert (Path(cancel['sandbox_dir'])/'wsl-exited.json').is_file()
        repeated = await call('cancel_task',task_id=cancel['task_id'],reason='幂等校验')
        assert repeated['cancel_reason']=='停止本次合成验证'
        listing = await call('list_tasks',query='cancel live',status='cancelled')
        assert [row['task_id'] for row in listing['tasks']]==[cancel['task_id']]
        print('cancelled: private WSL namespace exit confirmed; task listed by keyword',flush=True)
        done = [stopped]
        with anyio.fail_after(220):
            for ticket in (child,probe):
                while True:
                    result = await call('get_task',task_id=ticket['task_id'])
                    if result['status'] in ('succeeded','failed','timed_out','cancelled'):
                        break
                    await anyio.sleep(2)
                done.append(result)
        report = config.project/'verified-extended-tasks.json'
        report.write_text(json.dumps(done,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
        assert all(item['status']=='succeeded' for item in done[1:]),done
        assert done[1]['parent_task_id']==experiment['task_id']
        probe_path = next(Path(path) for path in done[2]['evidence_paths'] if Path(path).name=='probe.json')
        coverage = json.loads(probe_path.read_text(encoding='utf-8'))['verified']
        assert set(coverage)=={'QMT 8002','Tushare','FtShare'}
        assert all(result['status']=='ok' and result['rows']==5 for result in coverage.values()),coverage
        assert before_parent=={str(p):p.read_bytes() for p in parent_work.rglob('*') if p.is_file()}
        print('verified: parent snapshot unchanged, unbound data coverage, cancellation cleanup',flush=True)
        print(report,flush=True)


if __name__=='__main__':
    cli = argparse.ArgumentParser()
    cli.add_argument('--root',type=Path,required=True,help='must be a new, unused Windows directory')
    cli.add_argument('--extended',action='store_true',help='also test parent references, read-only probes and live cancellation')
    args = cli.parse_args()
    args.root.mkdir(parents=False,exist_ok=False)
    anyio.run(smoke,make_settings(args.root/'synthetic-project'),args.extended)
