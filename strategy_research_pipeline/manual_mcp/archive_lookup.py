"""Read the published WSL index without opening the task store or runner databases."""
import hashlib
import json
import re

from .catalog import fold, search_terms
from .paths import ARCHIVE_LINUX, ContractError, reference_path


def read_archive(settings, name, expected=None):
    path = reference_path(settings, ARCHIVE_LINUX + '/' + name)
    if path.stat().st_size > 32 * 1024**2:
        raise ContractError('archive_invalid', '成果索引或成绩文件超过读取上限')
    raw = path.read_bytes()
    if expected and hashlib.sha256(raw).hexdigest() != expected:
        raise ContractError('archive_invalid', '归档成绩文件指纹不符')
    return json.loads(raw)


def describe(settings, row):
    batch = row['scope'] == 'batch'
    raw = {}
    score = {}
    verified = row.get('verified', True)
    paths = {}
    for field, key in [('original','source_document'),('record','record'),('design','protocol'),('result','replay_md')]:
        if row.get(field):
            paths[key] = ARCHIVE_LINUX + '/' + row[field]
    folder = row.get('path')
    if folder:
        if not folder.startswith(('results/' + row['sha'][:16] + '/', 'live/records/' + row['sha'] + '/')):
            raise ContractError('archive_invalid','研报目录和原文 SHA 不一致')
        name = folder + '/metrics.json'
        raw = read_archive(settings, name, row.get('metrics_sha256') or row.get('files', {}).get('metrics.json'))
        if row['source'] == 'historical':
            if raw.get('report_sha256') != row['sha']:
                raise ContractError('archive_invalid','研报原件与成绩不一致')
            kind = 'diagnostic' if row.get('diagnostic') else 'official'
            score = raw.get(kind, {}).get('result', {})
            curve = kind + '-nav.csv'
        else:
            score = raw
            curve = 'nav.csv'
        if row.get('v1') and (score.get('screening_status'),score.get('cagr'),score.get('mdd')) != (
                row['v1'],row['net_cagr'],row['mdd']):
            raise ContractError('archive_invalid','索引和成绩文件不一致')
        paths['design'] = ARCHIVE_LINUX + '/' + folder + '/design.md'
        paths['result'] = ARCHIVE_LINUX + '/' + folder + '/result.md'
        if score:
            paths['metrics'] = ARCHIVE_LINUX + '/' + name
            paths['ledger'] = ARCHIVE_LINUX + '/' + folder + '/' + curve
    grade = row.get('v1')
    tier = 'batch' if batch else 'pending'
    if not batch and grade:
        tier = 'official_v1' if verified else 'unverified'
    elif row.get('diagnostic'):
        tier = 'diagnostic'
    status = 'v1_receipt_unverified' if tier == 'unverified' else row['status']
    return dict(candidate_id=row.get('candidate_id'), sha=row['sha'], title=row['title'],
                variant=row.get('version'), family='', updated=row.get('updated'), source=row['source'],
                result_tier=tier, stage_status=dict(status=status, recorded_status=row['status'],
                   recorded_v1=grade, v1=grade if tier=='official_v1' else None,
                   evidence_status=score.get('evidence_status')),
                metrics=dict(net_cagr=score.get('cagr'), mdd=score.get('mdd'),
                             scoring_mdd=score.get('scoring_mdd'), sharpe=score.get('sharpe',score.get('sharpe_ratio')),
                             date_range=dict(start=score.get('start'),end=score.get('end')),
                             benchmark_revision=score.get('benchmark_revision'),cost_profile=score.get('cost_profile'),
                             run_role=score.get('run_role'),ledger_sha256=(score.get('inputs') or {}).get('ledger_sha256')),
                audit_summary=dict(outcome=raw.get('review_outcome')),
                gaps=dict(detail=score.get('failure_reason')), evidence_paths=paths)


def lookup(settings, query, limit, status_filter):
    if not isinstance(query,str) or len(query)>300:
        raise ContractError('invalid_query','查询最多 300 字符')
    if type(limit) is not int or not 1<=limit<=50:
        raise ContractError('invalid_limit','limit 须在 1 至 50 之间')
    if status_filter not in ('all','passed','v1_fail','pending','diagnostic'):
        raise ContractError('invalid_status_filter','不支持该候选状态')
    data = read_archive(settings,'live/index.json')
    groups = {}
    for item in data['reports']:
        groups[item['sha']] = [item]
    for item in data['runs']:
        if item['scope']=='batch':
            groups.setdefault(item['sha'],[]).append(item)
    q = fold(query.strip())
    terms = search_terms(q)
    if q and not terms:
        return dict(match_status='not_found',candidates=[],data_source='wsl_archive')
    hits = []
    for sha, versions in groups.items():
        primary = versions[0]
        grade = primary.get('v1') if primary['scope']=='formal' else None
        if status_filter in ('passed','v1_fail'):
            if grade != ('PASS' if status_filter=='passed' else 'FAIL') or not primary.get('verified',True):
                continue
        if status_filter=='diagnostic' and not primary.get('diagnostic'):
            continue
        if status_filter=='pending' and (grade or primary.get('diagnostic') or primary['status'] in ('scope_excluded','previous')):
            continue
        exact = any(q and q==fold(item.get('candidate_id') or '') for item in versions)
        if re.fullmatch('[0-9a-f]{6,64}',q):
            if not sha.startswith(q):
                continue
            exact = True
        text = fold(' '.join(str(item.get(key) or '') for item in versions
                             for key in ('title','source','candidate_id','version')))
        count = sum(t in text for t in terms)
        if q and not (count or exact):
            continue
        hits.append((exact,count,sha,versions))
    if not hits:
        return dict(match_status='not_found',candidates=[],data_source='wsl_archive')
    hits.sort(key=lambda hit:(not hit[0],-hit[1],hit[2]))
    if hits[0][0] or hits[0][1]==len(terms):
        hits=[h for h in hits if h[:2]==hits[0][:2]]
    if len(hits)==1:
        versions=hits[0][3]
        primary=versions[0]
        if status_filter=='all':
            primary=next((x for x in versions if q and fold(x.get('candidate_id') or '')==q),primary)
        result=describe(settings,primary)
        result['other_runs']=[describe(settings,x) for x in versions if x is not primary]
        return dict(match_status='exact',data_source='wsl_archive',**result)
    candidates=[]
    for _,_,sha,versions in hits[:limit]:
        x=versions[0]
        grade=x.get('v1') if x['scope']=='formal' and x.get('verified',True) else None
        candidates.append(dict(sha=sha,title=x['title'],candidate_id=x.get('candidate_id'),variant=x.get('version'),
            result_tier='batch' if x['scope']=='batch' else ('official_v1' if grade else 'unverified' if x.get('v1') else 'diagnostic' if x.get('diagnostic') else 'pending'),
            status=x['status'],v1=grade,net_cagr=x.get('net_cagr'),mdd=x.get('mdd'),updated=x.get('updated'),
            batch_count=sum(y['scope']=='batch' for y in versions)))
    return dict(match_status='ambiguous',data_source='wsl_archive',total_matches=len(hits),candidates=candidates)
