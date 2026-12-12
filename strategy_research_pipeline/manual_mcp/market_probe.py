"""Trusted, bounded coverage probes requested by a read-only review task."""
from datetime import date,datetime,timedelta,timezone
import http.client
import json
import os
from pathlib import Path
import re
import subprocess

from .catalog import matches_digest,object_file
from .paths import ContractError,optional_file


PROVIDERS = (('QMT 8002',re.compile(r'QMT|(?<!\d)8002(?!\d)',re.I)),
             ('Tushare',re.compile(r'Tushare',re.I)),
             ('FtShare',re.compile(r'FtShare',re.I)))
COVERAGE = re.compile(r'覆盖|取数|行情|字段|日线|可用|接口|数据|coverage|quotes|ohlc',re.I)
TICKER = re.compile(r'(?<!\d)\d{6}\.(?:SH|SZ|BJ|CSI)\b',re.I)
DATE = re.compile(r'(?<!\d)(?:19|20)\d{2}(?:-\d{2}-\d{2}|\d{4})(?!\d)')
SHANGHAI = timezone(timedelta(hours=8))


def classify(question):
    selected = [name for name,pattern in PROVIDERS if pattern.search(question)]
    if not selected or not COVERAGE.search(question):
        return None
    if re.search(r'实盘|模拟盘|账户|委托|下单|(?<!\d)800[13](?!\d)',question):
        raise ContractError('forbidden_market_probe','行情探查不读取交易口、账户、委托和持仓')
    symbols = list(dict.fromkeys(value.upper() for value in TICKER.findall(question)))
    mentioned_dates = [value.replace('-','') for value in DATE.findall(question)]
    stamps = list(dict.fromkeys(mentioned_dates))
    if len(stamps)==1 and (len(mentioned_dates)>1 or re.search(r'当日|当天|这一天|单日',question)):
        stamps *= 2
    if len(symbols)!=1 or len(stamps)!=2:
        return {'providers':selected,'operation':'capabilities'}
    try:
        first,last = (date.fromisoformat(value) for value in stamps)
    except ValueError as exc:
        raise ContractError('invalid_probe_window','数据探查需要有效的日期区间') from exc
    if last<first or (last-first).days>10000:
        raise ContractError('invalid_probe_window','探查结束日不可早于起始日，单次跨度最长 10000 天')
    symbol = symbols[0]
    if '指数' in question or symbol.endswith('.CSI'):
        kind = 'index'
    elif '转债' in question:
        kind = 'convertible'
    elif re.search(r'ETF|基金',question,re.I) or symbol.startswith(('15','16','50','51','52','56','58')):
        kind = 'etf'
    else:
        kind = 'stock'
    return dict(providers=selected,operation='daily_coverage',symbol=symbol,
                first=first.isoformat(),last=last.isoformat(),kind=kind)


def fetch_qmt(path):
    """Only a plain HTTP GET to the known local market service, with no redirects."""
    with_connection = http.client.HTTPConnection('127.0.0.1',8002,timeout=12)
    try:
        with_connection.request('GET',path)
        response = with_connection.getresponse()
        if response.status!=200:
            raise OSError(f'QMT 8002 返回 HTTP {response.status}')
        raw = response.read(4*1024**2+1)
        if len(raw)>4*1024**2:
            raise ValueError('QMT 8002 响应超出只读探查上限')
        payload = json.loads(raw)
        if not isinstance(payload,dict):
            raise ValueError('QMT 8002 响应格式无效')
        return payload
    finally:
        with_connection.close()


def rows_report(rows,key):
    if not isinstance(rows,list) or any(not isinstance(row,dict) for row in rows):
        raise ValueError('行情行记录格式无效')
    dates = sorted({item[key] for item in rows if isinstance(item,dict) and isinstance(item.get(key),str)})
    return dict(status='ok' if dates else 'empty',rows=len(rows),distinct_dates=len(dates),
                first_returned=dates[0] if dates else None,last_returned=dates[-1] if dates else None,
                fields=list(rows[0]) if rows and isinstance(rows[0],dict) else [])


def probe_qmt(plan):
    from urllib.parse import urlencode

    health = fetch_qmt('/health')
    if health.get('role')!='market' or health.get('status')!='ok':
        raise ValueError('8002 未核实为只读行情角色')
    if plan['operation']=='capabilities':
        return dict(status='reachable',role='market',coverage='未指定单一证券及起止日，未实际查询数据')
    query = urlencode(dict(stock_code=plan['symbol'],start_time=plan['first'].replace('-',''),
                          end_time=plan['last'].replace('-',''),period='1d',dividend_type='none',
                          fill_data='false',subscribe='false',download='false'))
    rows = fetch_qmt('/api/v1/market_data?'+query)['bars']
    projection = [dict(row,trade_date=datetime.fromtimestamp(row['time']/1000,SHANGHAI).date().isoformat())
                  for row in rows]
    return rows_report(projection,'trade_date')


def discrete_command(command,directory,timeout):
    # These are pinned, trusted read-only providers. Model-generated commands never
    # run here and provider stdout/stderr is not forwarded to the model or to logs.
    process = subprocess.run(command,cwd=directory,stdin=subprocess.DEVNULL,capture_output=True,
                             timeout=timeout,creationflags=subprocess.CREATE_NO_WINDOW)
    if process.returncode:
        return {'status':'unavailable','detail':'读取命令未成功，未证实该窗口覆盖'}
    result = json.loads(process.stdout.decode('utf-8-sig'))
    if not isinstance(result,dict):
        raise ValueError('行情探查命令没有返回结构化对象')
    return result


def probe_tushare(plan,directory,to_wsl):
    if plan['operation']=='capabilities':
        return dict(status='not_checked',coverage='未给出单一证券及起止日，不推断 Tushare 权限或历史覆盖')
    api = {'etf':'fund_daily','index':'index_daily','stock':'daily','convertible':'cb_daily'}[plan['kind']]
    params = dict(ts_code=plan['symbol'],start_date=plan['first'].replace('-',''),end_date=plan['last'].replace('-',''))
    fields = 'ts_code,trade_date,open,high,low,close,vol,amount'
    result = discrete_command([
        'C:/Windows/System32/wsl.exe','-d','Ubuntu-24.04','--cd',to_wsl(directory),'--exec',
        '/bin/bash', '-lc',
        'exec /home/wjc/src/github/tushare-official-client/.venv/bin/python -I -B -m tushare_probe "$@"',
        'tushare-probe', '--api', api,
        '--params',json.dumps(params),'--fields',fields,
        '--receipt','tushare.json','--compact',
    ],directory,40)
    status = result.get('status')
    if status not in ('ok','empty'):
        return {'status':status if status in ('permission_denied','rate_limited') else 'unavailable'}
    receipt = object_file(optional_file(directory,'tushare.json'))
    if (receipt.get('provider')!='Tushare' or receipt.get('request')!=dict(api=api,params=params,fields=fields)
            or receipt.get('receipt')!='tushare.json' or receipt.get('data')!='tushare.parquet'
            or receipt.get('status')!=status or receipt.get('sha256')!=result.get('sha256')
            or not matches_digest(optional_file(directory,'tushare.parquet'),receipt.get('sha256'))):
        raise ValueError('Tushare 回执或数据指纹与本次请求不符')
    return {key:receipt[key] for key in ('status','rows','columns','sha256')}


def probe_ftshare(plan,directory):
    if plan['operation']=='capabilities':
        return dict(status='not_checked',coverage='未给出单一证券及起止日，不推断 FtShare 权限或历史覆盖')
    result = discrete_command([
        'C:/Windows/System32/WindowsPowerShell/v1.0/powershell.exe','-NoLogo','-NoProfile','-NonInteractive',
        '-File','D:/CodexTasks/FtShare/Invoke-FtShare.ps1','daily','--kind',plan['kind'],
        '--symbol',plan['symbol'],'--start',plan['first'].replace('-',''),'--end',plan['last'].replace('-',''),
    ],directory,40)
    return rows_report(result['rows'],'trade_date') if 'rows' in result else {'status':'unavailable'}


def take_coverage(plan,directory,to_wsl,cancelled):
    directory.mkdir(exist_ok=False)
    reports = {}
    for provider in plan['providers']:
        if cancelled():
            break
        try:
            if provider=='QMT 8002':
                reports[provider] = probe_qmt(plan)
            elif provider=='Tushare':
                reports[provider] = probe_tushare(plan,directory,to_wsl)
            elif provider=='FtShare':
                reports[provider] = probe_ftshare(plan,directory)
        except (OSError,ValueError,TypeError,KeyError,subprocess.TimeoutExpired):
            reports[provider] = {'status':'unavailable','detail':'未获得可验证的只读覆盖回执'}
    return dict(request=plan,verified=reports,note='只验证取数或窗口覆盖，不证明历史时点正确、回测可行或正式准入。')
