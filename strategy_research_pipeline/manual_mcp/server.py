"""Expose exactly six manual tools over the official MCP stdio transport."""
import logging
import sqlite3
from typing import Annotated,Any

from mcp.server import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from .paths import ContractError,Settings
from .tasks import ManualService


def build_server(settings):
    service = ManualService(settings)
    mcp = MCPServer('量化研报流水线｜手动核证',version='2.0.1',
                    instructions='默认只读 WSL 成果库，catalog: 前缀查询原台账。发单返回任务号，随后用 get_task 续查。'
                                 '沙盒结论均是隔离试验结果，不能充当正式 V1。')
    readonly = ToolAnnotations(read_only_hint=True,destructive_hint=False,idempotent_hint=True)
    submit = ToolAnnotations(read_only_hint=False,destructive_hint=False,idempotent_hint=False)
    cancel = ToolAnnotations(read_only_hint=False,destructive_hint=False,idempotent_hint=True)

    def invoke(operation,*args):
        try:
            return operation(*args)
        except ContractError as exc:
            return {'error':{'code':exc.code,'message':str(exc)}}
        except (OSError,ValueError,sqlite3.Error) as exc:
            logging.getLogger(__name__).warning('MCP tool failed: %s',type(exc).__name__)
            return {'error':{'code':'local_state_unavailable','message':'本机工件或任务状态暂不可读'}}

    @mcp.tool(annotations=readonly)
    def lookup_candidate(query:Annotated[str,Field(description='策略、券商、分词关键词、精确候选 ID 或指纹')]='',
                         limit:Annotated[int,Field(description='最多 50 项，默认 10')]=10,
                         status_filter:Annotated[str,Field(description='all / passed / v1_fail / pending / diagnostic')]='all'
                         )->dict[str,Any]:
        """按 SHA、名称或批次编号查成果库。other_runs 列出同篇其他版本，批次成绩单独标示。使用 catalog: 前缀查原台账。"""
        return invoke(service.lookup_candidate,query,limit,status_filter)

    @mcp.tool(annotations=submit)
    def request_review(question:Annotated[str,Field(description='注明要核查的材料或明确行情覆盖源的问题')],
                       candidate_id:Annotated[str|None,Field(description='可选精确候选 ID 或完整 SHA-256')]=None,
                       focus_paths:Annotated[list[str]|None,Field(description='候选目录内的相对文件路径')]=None,
                       parent_task_id:Annotated[str|None,Field(description='要核查产出的已结束人工任务号')]=None,
                       target_paths:Annotated[list[str]|None,Field(description='授权研究根目录内的绝对路径')]=None,
                       model:Annotated[str|None,Field(description='可选 Codex 模型名（如 gpt-6.2-sol / gpt-6.2-astra / gpt-6.1-terra / gpt-6.1-sol / gpt-6-astra / gpt-6-sol / gpt-6-luna / gpt-5.6-luna 等）；留空默认 gpt-6.2-sol')]=None,
                       reasoning_effort:Annotated[str|None,Field(description='可选推理强度：low / medium / high / xhigh / max / ultra；留空默认 high')]=None
                       )->dict[str,Any]:
        """提交只读隔离核证，立即返回稳定任务号。"""
        return invoke(lambda:service.request_review(candidate_id,question,focus_paths,
                                                    parent_task_id=parent_task_id,target_paths=target_paths,
                                                    model=model,reasoning_effort=reasoning_effort))

    @mcp.tool(annotations=submit)
    def request_sandbox_experiment(user_intent:Annotated[str,Field(description='用户原始需求')],
                                   study_brief:Annotated[str,Field(description='完整 Markdown 规格，原样存档')],
                                   candidate_id:Annotated[str|None,Field(description='可选基线候选 ID 或完整 SHA-256')]=None,
                                   experiment_name:Annotated[str|None,Field(description='可选实验名称，支持中文')]=None,
                                   parent_task_id:Annotated[str|None,Field(description='上一轮已结束的沙盒任务')]=None,
                                   reference_paths:Annotated[list[str]|None,Field(description='授权研究根目录内的绝对路径')]=None,
                                   model:Annotated[str|None,Field(description='可选 Codex 模型名（如 gpt-6.2-sol / gpt-6.2-astra / gpt-6.1-terra / gpt-6.1-sol / gpt-6-astra / gpt-6-sol / gpt-6-luna / gpt-5.6-luna 等）；留空默认 gpt-6.2-sol')]=None,
                                   reasoning_effort:Annotated[str|None,Field(description='可选推理强度：low / medium / high / xhigh / max / ultra；留空默认 high')]=None
                                   )->dict[str,Any]:
        """提交新策略实验或基于父任务的迭代。每次独立建目录，输出均为 sandbox。"""
        return invoke(lambda:service.request_sandbox_experiment(candidate_id,user_intent,study_brief,experiment_name,
                                       parent_task_id=parent_task_id,reference_paths=reference_paths,
                                       model=model,reasoning_effort=reasoning_effort))

    @mcp.tool(annotations=readonly)
    def get_task(task_id:Annotated[str,Field(description='之前返回的原任务号')])->dict[str,Any]:
        """查询任务进度、结论和证据路径，不因查询重发任务。"""
        return invoke(service.get_task,task_id)

    @mcp.tool(annotations=readonly)
    def list_tasks(query:Annotated[str,Field(description='搜索策略标题、实验名、意图或候选 ID')]='',
                   task_type:Annotated[str,Field(description='all / review / sandbox_experiment')]='all',
                   status:Annotated[str,Field(description='all / active / queued / running / succeeded / failed / timed_out / cancelled')]='all',
                   limit:Annotated[int,Field(description='返回条数，默认 10')]=10)->dict[str,Any]:
        """按创建时间倒序浏览独立人工任务，不重发任何任务。"""
        return invoke(service.list_tasks,query,task_type,status,limit)

    @mcp.tool(annotations=cancel)
    def cancel_task(task_id:Annotated[str,Field(description='自身受管的人工任务号')],
                    reason:Annotated[str|None,Field(description='可选的取消原因')]=None)->dict[str,Any]:
        """取消受管人工任务并保留日志。已结案任务保持原状态。"""
        return invoke(service.cancel_task,task_id,reason)

    return mcp


def main():
    build_server(Settings.from_env()).run(transport='stdio')


if __name__=='__main__':
    main()
