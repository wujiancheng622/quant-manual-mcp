"""WSL worker runner. Only fixed runtime paths and an isolated task are mounted."""
import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import selectors
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time


CODEX = Path('/home/wjc/.local/bin/codex')
VENV = Path('/home/wjc/.local/share/codex-research-venv')
AUTH = Path('/home/wjc/.codex/auth.json')
HOSTS = frozenset({'chatgpt.com','api.openai.com','auth.openai.com'})
TUN_DNS = ipaddress.ip_network('198.18.0.0/15')
COPY_TIMEOUT = 1200
LOG_LIMIT = 64*1024**2
PROBE = '''
from pathlib import Path
import os
import socket
import sys

try:
    with open('/session/home/.codex/auth.json', 'rb'):
        raise SystemExit('credential file visible to a sandboxed tool')
except OSError:
    pass
if not Path('/input/result.schema.json').is_file():
    raise SystemExit('input projection missing')
if Path('/mnt').exists():
    raise SystemExit('host mount visible to a sandboxed tool')
try:
    fd = os.open('/input/result.schema.json', os.O_WRONLY)
except OSError:
    pass
else:
    os.close(fd)
    raise SystemExit('input projection is writable')
probe = Path('/work/.tmp/permission-check') if sys.argv[1] == 'sandbox_experiment' else Path('/work/.permission-check')
try:
    probe.touch(exist_ok=False)
except OSError:
    if sys.argv[1] == 'sandbox_experiment':
        raise
else:
    probe.unlink()
    if sys.argv[1] == 'review':
        raise SystemExit('review directory unexpectedly writable')
try:
    conn = socket.create_connection(('127.0.0.1',int(sys.argv[2])),timeout=1)
except OSError:
    pass
else:
    conn.close()
    raise SystemExit('sandboxed tool can reach the CLI inference proxy')
'''


def allowed_authority(line):
    parts = line.split()
    if len(parts)!=3 or parts[0]!=b'CONNECT' or parts[2] not in (b'HTTP/1.0',b'HTTP/1.1'):
        return None
    try:
        host, port = parts[1].decode('ascii').lower().split(':')
    except (UnicodeError,ValueError):
        return None
    return host if host in HOSTS and port=='443' else None


def upstream(host):
    if host not in HOSTS:
        raise ValueError('unapproved HTTPS host')
    # The local WSL TUN resolver uses RFC 2544 addresses for these exact names.
    # Never accept loopback or private addresses even for a permitted name.
    for family,kind,proto,_,address in socket.getaddrinfo(host,443,type=socket.SOCK_STREAM):
        ip = ipaddress.ip_address(address[0])
        if not (ip.is_global and not ip.is_multicast or ip in TUN_DNS):
            continue
        sock = socket.socket(family,kind,proto)
        sock.settimeout(15)
        try:
            sock.connect(address)
        except OSError:
            sock.close()
        else:
            return sock
    raise OSError('permitted HTTPS host unavailable')


def pump(left,right):
    """Forward a single tunnel and propagate half closes."""
    with selectors.DefaultSelector() as selector:
        for source,target in ((left,right),(right,left)):
            source.settimeout(COPY_TIMEOUT)
            selector.register(source,selectors.EVENT_READ,target)
        while selector.get_map():
            ready = selector.select(COPY_TIMEOUT)
            if not ready:
                return
            for key,_ in ready:
                data = key.fileobj.recv(65536)
                if data:
                    key.data.sendall(data)
                else:
                    selector.unregister(key.fileobj)
                    try:
                        key.data.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass


class Broker(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(8)
        header = b''
        while b'\r\n\r\n' not in header and len(header)<8192:
            chunk = self.request.recv(2048)
            if not chunk:
                return
            header += chunk
        prefix,separator,rest = header.partition(b'\r\n\r\n')
        host = allowed_authority(prefix.split(b'\r\n',1)[0]) if separator and len(prefix)<8192 else None
        if host is None:
            self.request.sendall(b'HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n')
            return
        try:
            with upstream(host) as conn:
                self.request.sendall(b'HTTP/1.1 200 Connection Established\r\n\r\n')
                if rest:
                    conn.sendall(rest)
                pump(self.request,conn)
        except OSError:
            # Connection failures are reflected in Codex's own status, not a log of requests.
            return


class Bridge(socketserver.BaseRequestHandler):
    def handle(self):
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as conn:
            conn.connect('/control/egress.sock')
            pump(self.request,conn)


class QuietServer:
    daemon_threads = True

    def handle_error(self,request,address):
        # Never print network headers, resolver details, or request contents.
        pass


class LocalBridge(QuietServer,socketserver.ThreadingTCPServer):
    pass


def launch_server(server):
    threading.Thread(target=server.serve_forever,daemon=True).start()
    return server


EXECUTION_PROFILES = {
    'sol-medium': ('gpt-6.2-sol','medium'), 'sol-high': ('gpt-6.2-sol','high'),
    'sol-max': ('gpt-6.2-sol','max'), 'terra-medium': ('gpt-6.1-terra','medium'),
}
EFFORTS = ('low','medium','high','xhigh','max','ultra')
MODEL_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,95}')


def resolve_profile(profile):
    if not isinstance(profile,str):
        raise ValueError('Invalid Codex execution profile')
    if profile in EXECUTION_PROFILES:
        return EXECUTION_PROFILES[profile]
    model, separator, effort = profile.partition(':')
    if not separator or not MODEL_ID.fullmatch(model) or effort not in EFFORTS:
        raise ValueError('Invalid Codex execution profile')
    return model,effort


def codex_profile(mode, profile='sol-high'):
    _, effort = resolve_profile(profile)
    work = 'write' if mode=='sandbox_experiment' else 'read'
    return f'''
approval_policy = "never"
cli_auth_credentials_store = "file"
model_reasoning_effort = "{effort}"
web_search = "disabled"
default_permissions = "manual"
mcp_servers = {{}}

[features]
apps = false
memories = false
plugins = false

[permissions.manual.filesystem]
":minimal" = "read"
"/usr" = "read"
"/bin" = "read"
"/lib" = "read"
"/lib64" = "read"
"/opt/codex" = "read"
"{VENV}" = "read"
"/input" = "read"
"/test-deps" = "read"
"/work" = "{work}"
"/session" = "deny"
"/proc" = "deny"
"/control" = "deny"

[permissions.manual.network]
enabled = false
'''


def codex_command(profile='sol-high'):
    model, _ = resolve_profile(profile)
    return [
        '/opt/codex/codex','exec','--strict-config','--ephemeral','--ignore-rules',
        '--skip-git-repo-check','--color','never','--json','--cd','/work',
        '--output-schema','/input/result.schema.json','-m',model,'-',
    ]


def inner(mode, profile='sol-high', tests='none'):
    Path('/session/home/.codex/config.toml').write_text(codex_profile(mode,profile),encoding='utf-8')
    with launch_server(LocalBridge(('127.0.0.1',0),Bridge)) as bridge:
        proxy = f'http://127.0.0.1:{bridge.server_address[1]}'
        env = {**os.environ,'HTTPS_PROXY':proxy,'HTTP_PROXY':proxy}
        check = subprocess.run(
            ['/opt/codex/codex','-C','/work','sandbox','--',
             '/usr/bin/python3','-I','-B','-c',PROBE,mode,str(bridge.server_address[1])],
            stdin=subprocess.DEVNULL,stdout=sys.stderr,env=env,timeout=20,check=False)
        if check.returncode:
            print('Sandbox permission preflight failed. Codex was not started.',file=sys.stderr)
            return 125
        code = subprocess.run(codex_command(profile),env=env,check=False).returncode
    if not code and tests != 'none':
        test_code = pipeline_tests()
        print(json.dumps({'type':'manual.web_tests.completed','suite':tests,'exit_code':test_code}),flush=True)
    return code


def pipeline_tests():
    # Two modules and these test cases import the Windows-only runner.
    windows_cases = (
        'test_runner_scan_returns_completed_slot_and_wakes_next',
        'test_browser_wait_is_rescheduled_without_consuming_an_attempt',
        'test_native_browser_bridge_binds_once_after_restart',
        'test_formal_reclaims_only_owned_or_excluded_terminal_slots',
    )
    print('WSL pytest: Windows-only runner tests are excluded',file=sys.stderr,flush=True)
    suite = '/work/strategy_research_pipeline'
    return subprocess.run(['/opt/codex/codex','-C',suite,'sandbox','--',
                           str(VENV/'bin'/'python'),'-B','-m','pytest','-q','-p','no:cacheprovider',
                           f'--ignore={suite}/test_dual_pilot.py',f'--ignore={suite}/test_formal_integrity.py',
                           '-k', 'not ('+' or '.join(windows_cases)+')',
                           suite],
                          stdin=subprocess.DEVNULL,stdout=sys.stderr,check=False,
                          env={**os.environ,'PYTHONPATH':'/test-deps'}).returncode


def mounts(task, endpoint, mode, profile='sol-high', tests='none'):
    args = ['/usr/bin/bwrap','--unshare-user','--unshare-pid','--unshare-net','--unshare-ipc',
            '--die-with-parent','--new-session','--cap-drop','ALL','--clearenv',
            '--proc','/proc','--dev','/dev','--tmpfs','/tmp','--tmpfs','/session',
            '--ro-bind','/usr','/usr','--symlink','usr/bin','/bin','--symlink','usr/lib','/lib',
            '--symlink','usr/lib64','/lib64','--symlink','usr/sbin','/sbin',
            '--ro-bind','/etc/ssl/certs','/etc/ssl/certs',
            '--ro-bind-try','/etc/passwd','/etc/passwd','--ro-bind-try','/etc/group','/etc/group',
            '--ro-bind',str(CODEX.resolve().parent),'/opt/codex','--ro-bind',str(VENV),str(VENV),
            '--dir','/session/home','--dir','/session/home/.codex',
            '--ro-bind',str(AUTH),'/session/home/.codex/auth.json',
            '--ro-bind',str(endpoint),'/control/egress.sock',
            '--ro-bind',str(Path(__file__).resolve()),'/control/wsl_exec.py',
            '--ro-bind',str(task/'input'),'/input',
            '--bind' if mode=='sandbox_experiment' else '--ro-bind',str(task/'work'),'/work',
            '--setenv','HOME','/session/home','--setenv','CODEX_HOME','/session/home/.codex',
            '--setenv','PATH',str(VENV/'bin')+':/usr/bin:/bin',
            '--setenv','LANG','C.UTF-8','--setenv','PYTHONDONTWRITEBYTECODE','1',
            '--setenv','TMPDIR','/work/.tmp' if mode=='sandbox_experiment' else '/tmp',
            ]
    if tests!='none':
        deps = Path('/mnt/d/CodexTasks/web-codex-test-deps')
        if not (deps/'pytest'/'__init__.py').is_file() or deps.resolve()!=deps:
            raise ValueError('isolated pytest dependencies missing')
        args += ['--ro-bind',str(deps),'/test-deps']
    return args + ['--chdir','/work','--','/usr/bin/python3','-I','-B','/control/wsl_exec.py',
                   'inner',mode,'--profile',profile,'--tests',tests]


def ended(task,code):
    with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=task,prefix='.exit-',delete=False) as out:
        json.dump({'task_id':task.name,'exit_code':code},out)
    os.replace(out.name,task/'wsl-exited.json')
    return code


def stop_namespace(proc):
    if proc.poll() is not None:
        return
    try:
        # This group belongs to this Popen object and its private PID namespace.
        os.killpg(proc.pid,signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait(timeout=10)


def supervise(task,proc,deadline):
    while True:
        code = proc.poll()
        interrupted = (task/'cancel.requested').is_file()
        if interrupted:
            stop_namespace(proc)
            return 130
        if time.time()>=deadline:
            stop_namespace(proc)
            print('WSL Codex exceeded task deadline',file=sys.stderr)
            return 124
        for name in ('stdout.log','stderr.log'):
            path = task/name
            if path.is_file() and path.stat().st_size>LOG_LIMIT:
                stop_namespace(proc)
                print('WSL Codex output exceeded the task log limit',file=sys.stderr)
                return 126
        if code is not None:
            return code
        time.sleep(.2)


def outer(task,mode,deadline,profile='sol-high',tests='none'):
    task = Path(task)
    # A trusted exact child of the manual root is supplied by the Windows worker.
    # Mount points are fixed and cannot be chosen by the model or the prompt.
    if not task.is_absolute() or task!=task.resolve() or task.parent.name!='pilot_manual_runs':
        raise ValueError('invalid manual task directory')
    if (task/'cancel.requested').is_file():
        return ended(task,130)
    if time.time()>=deadline:
        return ended(task,124)

    class UnixBroker(QuietServer,socketserver.ThreadingUnixStreamServer):
        pass

    proc = None
    try:
        for name in ('input','work'):
            if not (task/name).is_dir() or (task/name).resolve()!=task/name:
                raise ValueError('invalid manual mount directory')
        if not CODEX.is_file() or not AUTH.is_file() or not (VENV/'bin'/'python').is_file():
            raise ValueError('WSL CLI, login, or research Python missing')
        with tempfile.TemporaryDirectory(prefix='manual-mcp-') as temporary:
            endpoint = Path(temporary)/'openai.sock'
            with launch_server(UnixBroker(str(endpoint),Broker)):
                with (task/'input'/'prompt.txt').open('rb') as prompt:
                    proc = subprocess.Popen(mounts(task,endpoint,mode,profile,tests),stdin=prompt,start_new_session=True)
                    try:
                        with (task/'wsl-running.json').open('w',encoding='utf-8') as out:
                            json.dump({'task_id':task.name,'supervisor_pid':os.getpid(),'namespace_leader_pid':proc.pid},out)
                        code = supervise(task,proc,deadline)
                    finally:
                        stop_namespace(proc)
    except (OSError,ValueError,subprocess.TimeoutExpired) as exc:
        print(f'WSL isolation failed: {exc}',file=sys.stderr)
        # An exit receipt is only authoritative after the assigned process is gone.
        if proc is not None and proc.poll() is None:
            return 125
        code = 125
    return ended(task,code)


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest='stage',required=True)
    for name in ('outer','inner'):
        cmd = sub.add_parser(name)
        cmd.add_argument('mode',choices=('review','sandbox_experiment'))
        cmd.add_argument('--profile',default='sol-high')
        cmd.add_argument('--tests',choices=('none','pipeline-pytest'),default='none')
        if name=='outer':
            cmd.add_argument('task')
            cmd.add_argument('deadline',type=float)
    args = parser.parse_args()
    try:
        resolve_profile(args.profile)
        if args.tests!='none' and args.mode!='sandbox_experiment':
            return 125
        return (inner(args.mode,args.profile,args.tests) if args.stage=='inner' else
                outer(args.task,args.mode,args.deadline,args.profile,args.tests))
    except (OSError,ValueError,subprocess.TimeoutExpired) as exc:
        print(f'WSL isolation failed: {exc}',file=sys.stderr)
        return 125


if __name__=='__main__':
    sys.exit(main())
