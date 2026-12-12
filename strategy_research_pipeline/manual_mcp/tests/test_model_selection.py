import json
import pytest

from manual_mcp.paths import ContractError
from manual_mcp.tasks import ManualService
from manual_mcp.worker import command_for
from conftest import CID


def test_custom_model_and_all_effort_levels(settings, tmp_path):
    svc = ManualService(settings, launcher=lambda *_args: 999999)
    res = svc.request_sandbox_experiment(
        candidate_id=CID,
        user_intent='测试自定义模型与推理强度',
        study_brief='# 规格\n验证自定义模型透传',
        experiment_name='自定义模型测试',
        model='gpt-6.2-astra',
        reasoning_effort='ultra',
    )
    assert res['codex_model'] == 'gpt-6.2-astra'
    assert res['codex_effort'] == 'ultra'
    req = json.loads((settings.task_dir(res['task_id']) / 'request.json').read_text(encoding='utf-8'))
    assert req['codex_profile'] == 'gpt-6.2-astra:ultra'
    argv = command_for(settings.task_dir(res['task_id']), 'sandbox_experiment', 12345.0, req['codex_profile'])
    assert argv[-2:] == ['--profile', 'gpt-6.2-astra:ultra']

    task = svc.get_task(res['task_id'])
    assert task['codex_model'] == 'gpt-6.2-astra'
    assert task['codex_effort'] == 'ultra'


def test_model_only_and_effort_only_defaults(settings):
    svc = ManualService(settings, launcher=lambda *_args: 999999)
    r1 = svc.request_review(candidate_id=CID, question='核查区间净值', model='gpt-6.1-terra')
    assert r1['codex_model'] == 'gpt-6.1-terra'
    assert r1['codex_effort'] == 'high'

    r2 = svc.request_review(candidate_id=CID, question='核查区间净值', reasoning_effort='xhigh')
    assert r2['codex_model'] == 'gpt-6.2-sol'
    assert r2['codex_effort'] == 'xhigh'

    r3 = svc.request_review(candidate_id=CID, question='核查区间净值', model='sol-max')
    assert r3['codex_model'] == 'gpt-6.2-sol'
    assert r3['codex_effort'] == 'max'


def test_invalid_model_or_effort_rejected(settings):
    svc = ManualService(settings, launcher=lambda *_args: 999999)
    with pytest.raises(ContractError) as exc1:
        svc.request_review(candidate_id=CID, question='核查区间净值', reasoning_effort='supermax')
    assert exc1.value.code == 'invalid_codex_model'

    with pytest.raises(ContractError) as exc2:
        svc.request_review(candidate_id=CID, question='核查区间净值', model='gpt-6.2-sol;rm -rf /')
    assert exc2.value.code == 'invalid_codex_model'
