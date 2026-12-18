"""Health checks for the services Mycroft depends on, and controls for the two
the web app can start and restart itself.

The dependency chain on emo-server (see docs/server-config.md):

    NVIDIA driver -> Docker engine -> `ollama` container -> Ollama API -> models
    PostgreSQL `ai_lab` database with pgvector

`run_checks()` runs them in that order, so the first failure is usually the
cause of the ones after it. Each probe has a short timeout, because the nav
bar's status dot polls these (through `cached_status`).

Controls (`control()`):

- the `ollama` container, through the Docker Engine API on its unix socket.
  This needs the gunicorn user in the `docker` group.
- docker.service, through `sudo -n systemctl`. This needs a NOPASSWD sudoers
  rule for exactly those commands, shown on the Logs -> Mycroft tab.

Nothing here takes a command, unit or container name from the request: callers
pass a target key and an action, and both are checked against fixed lists.
"""
import logging
import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone as dt_timezone

import httpx
from django.conf import settings
from django.core.cache import cache
from django.db import connections
from django.utils import dateformat, timezone

from ai_lab_chatbot.mycroft.client import _human_size, _processor

logger = logging.getLogger(__name__)

OK, ERROR, UNKNOWN = 'ok', 'error', 'unknown'
STATUS_LABELS = {OK: 'OK', ERROR: 'Problem', UNKNOWN: 'Unknown'}

# Seconds per probe. Short, so a hung service can't stall the nav bar's poll.
PROBE_TIMEOUT = 3
# How long the nav bar's summary is reused before the checks run again.
CACHE_KEY = 'mycroft:health'
CACHE_SECONDS = 30

# Absolute paths, because the sudoers rule has to name the exact command, and
# gunicorn's PATH may hold only the virtualenv.
SUDO = '/usr/bin/sudo'
SYSTEMCTL = '/usr/bin/systemctl'
DOCKER_UNIT = 'docker.service'

# What the Logs -> Mycroft tab may do, per target. Docker is never stopped from
# the web: it would stop every container on the server, and its socket starts
# it again on the next Docker request anyway.
CONTROLS = {
    'docker': ('start', 'restart'),
    'container': ('start', 'stop', 'restart'),
}
ACTION_VERBS = {'start': 'Started', 'stop': 'Stopped', 'restart': 'Restarted'}


@dataclass
class Check:
    """One service's state. `hint` says what to do about a problem, and
    `command` is a shell line for the server, rendered as copyable code.
    `target` and `actions` name the controls to offer right now."""
    key: str
    label: str
    status: str
    detail: str = ''
    hint: str = ''
    command: str = ''
    target: str = ''
    actions: tuple = field(default_factory=tuple)

    @property
    def ok(self):
        return self.status == OK

    @property
    def status_label(self):
        return STATUS_LABELS[self.status]


class ControlError(Exception):
    """A control action failed. The message is safe to show on the page."""


def container_name():
    return getattr(settings, 'MYCROFT_OLLAMA_CONTAINER', 'ollama')


def process_user():
    """The user this process runs as (gunicorn's `User=`), for setup hints."""
    try:
        import pwd
        return pwd.getpwuid(os.geteuid()).pw_name
    except (ImportError, KeyError, AttributeError):
        import getpass
        return getpass.getuser()


def sudoers_rule():
    """The sudoers line that lets the web app start and restart Docker."""
    commands = ', '.join(
        f'{SYSTEMCTL} {action} {DOCKER_UNIT}' for action in CONTROLS['docker']
    )
    return f'{process_user()} ALL=(root) NOPASSWD: {commands}'


def _first_line(text):
    return (text or '').strip().splitlines()[0] if (text or '').strip() else ''


def _binary(name, *fallbacks):
    """`name` on PATH, else the first fallback that exists, else the first."""
    found = shutil.which(name)
    if found:
        return found
    return next((p for p in fallbacks if os.path.exists(p)), fallbacks[0])


def _run(argv, timeout=PROBE_TIMEOUT):
    """Run a fixed command (never a shell). Returns (exit code, stdout+stderr);
    the code is None if the command couldn't run at all."""
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        return None, f'{argv[0]} not found'
    except subprocess.TimeoutExpired:
        return None, f'{os.path.basename(argv[0])} timed out after {timeout}s'
    except OSError as exc:
        return None, str(exc)
    return proc.returncode, '\n'.join(
        part.strip() for part in (proc.stdout, proc.stderr) if part and part.strip()
    )


def _docker(method, path, timeout=PROBE_TIMEOUT, **kwargs):
    """One request to the Docker Engine API over its unix socket."""
    socket = getattr(settings, 'MYCROFT_DOCKER_SOCKET', '/var/run/docker.sock')
    transport = httpx.HTTPTransport(uds=socket)
    with httpx.Client(transport=transport, base_url='http://docker',
                      timeout=timeout) as client:
        return client.request(method, path, **kwargs)


def _docker_message(resp):
    try:
        return resp.json().get('message') or resp.text
    except ValueError:
        return resp.text or f'HTTP {resp.status_code}'


def _is_permission_error(exc):
    while exc is not None:
        if isinstance(exc, PermissionError):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def _docker_time(value):
    """Docker's RFC 3339 timestamp as local 'Dec 18, 09:15', or '' if unset."""
    if not value or value.startswith('0001-'):
        return ''
    try:
        dt = datetime.strptime(value[:19], '%Y-%m-%dT%H:%M:%S')
    except ValueError:
        return value
    local = timezone.localtime(dt.replace(tzinfo=dt_timezone.utc))
    return dateformat.format(local, 'M j, H:i')


def _ollama_get(path):
    url = settings.OLLAMA_HOST.rstrip('/') + path
    resp = httpx.get(url, timeout=PROBE_TIMEOUT)
    resp.raise_for_status()
    return resp.json()


# --- checks -----------------------------------------------------------------

def check_gpu():
    label = 'NVIDIA GPU driver'
    nvidia_smi = _binary('nvidia-smi', '/usr/bin/nvidia-smi')
    code, out = _run([
        nvidia_smi, '--query-gpu=name,driver_version,memory.used,memory.total',
        '--format=csv,noheader,nounits',
    ], timeout=10)
    if code == 0 and out:
        gpus = []
        for line in out.splitlines():
            parts = [p.strip() for p in line.split(',')]
            if len(parts) == 4:
                name, driver, used, total = parts
                gpus.append(f'{name} · driver {driver} · {used} / {total} MiB in use')
            else:
                gpus.append(line.strip())
        return Check('gpu', label, OK, '; '.join(gpus))
    return Check(
        'gpu', label, ERROR, _first_line(out) or 'nvidia-smi failed',
        hint=("The Ollama container is started with the GPU, so it can't run "
              "without the driver. This can't be fixed from here. After a "
              "kernel update it usually means the NVIDIA module wasn't built for "
              "the new kernel. On the server, compare the running kernel with "
              "the ones DKMS built for:"),
        command='uname -r; dkms status',
    )


def check_docker():
    label = 'Docker engine'
    code, out = _run([
        SYSTEMCTL, 'show', DOCKER_UNIT, '--no-pager',
        '--property=LoadState,ActiveState,SubState,ActiveEnterTimestamp',
    ])
    if code != 0:
        return Check('docker', label, UNKNOWN,
                     _first_line(out) or "Couldn't ask systemd about Docker.")
    props = dict(line.split('=', 1) for line in out.splitlines() if '=' in line)
    if props.get('LoadState') == 'not-found':
        return Check('docker', label, ERROR, f'{DOCKER_UNIT} is not installed.')
    active = props.get('ActiveState', 'unknown')
    detail = f"{active} ({props.get('SubState', '?')})"
    if active == 'active' and props.get('ActiveEnterTimestamp'):
        detail += f" since {props['ActiveEnterTimestamp']}"
    if active == 'active':
        return Check('docker', label, OK, detail, target='docker',
                     actions=('restart',))
    if active in ('activating', 'reloading', 'deactivating'):
        return Check('docker', label, UNKNOWN, detail + '. Check again in a moment.')
    return Check(
        'docker', label, ERROR, detail, target='docker', actions=('start',),
        hint="Try Start. If Docker fails again, its journal says why:",
        command='sudo journalctl -u docker -b --no-pager | tail -30',
    )


def check_container(docker_down=False):
    name = container_name()
    label = f'Ollama container ({name})'
    if docker_down:
        return Check('container', label, UNKNOWN,
                     "Docker isn't running, so neither is the container.")
    try:
        resp = _docker('GET', f'/containers/{name}/json')
    except Exception as exc:
        if _is_permission_error(exc):
            return Check(
                'container', label, UNKNOWN,
                "The web app isn't allowed to use Docker's socket.",
                hint=(f"Add {process_user()} to the docker group, then restart "
                      "gunicorn so it picks up the group:"),
                command=(f'sudo usermod -aG docker {process_user()} && '
                         'sudo systemctl restart gunicorn-casa'),
            )
        return Check('container', label, UNKNOWN,
                     f"Couldn't reach Docker's socket: {exc}")
    if resp.status_code == 404:
        return Check(
            'container', label, ERROR, f'No container named {name!r}.',
            hint=("Recreate it. The models live in the bind mount, so they "
                  "aren't lost:"),
            command=(f'docker run -d --name {name} --gpus all --restart '
                     'unless-stopped -v /mnt/server_media2/ollama:/root/.ollama '
                     '-p 11434:11434 ollama/ollama'),
        )
    if resp.status_code != 200:
        return Check('container', label, UNKNOWN,
                     f'Docker answered {resp.status_code}: {_docker_message(resp)}')

    state = resp.json().get('State') or {}
    status = state.get('Status', 'unknown')
    if state.get('Running') and status == 'running':
        started = _docker_time(state.get('StartedAt'))
        return Check('container', label, OK,
                     'running' + (f' since {started}' if started else ''),
                     target='container', actions=('restart', 'stop'))

    detail = status
    if state.get('ExitCode'):
        detail += f" (exit code {state['ExitCode']})"
    finished = _docker_time(state.get('FinishedAt'))
    if finished and status != 'restarting':
        detail += f' at {finished}'
    if state.get('Error'):
        detail += f": {state['Error']}"
    gpu_trouble = any(word in (state.get('Error') or '').lower()
                      for word in ('nvidia', 'gpu', 'nvml'))
    return Check(
        'container', label, ERROR, detail, target='container',
        actions=('restart', 'stop') if status == 'restarting' else ('start',),
        hint=("Docker couldn't give it the GPU. Fix the NVIDIA driver first, "
              "then start it." if gpu_trouble else
              "Try Start. If it stops again, its log says why:"),
        command='' if gpu_trouble else f'docker logs --tail 50 {name}',
    )


def _loaded_models():
    """'llama3.1:8b (5.6GB, 100% GPU)' for each model Ollama has in memory.
    Best-effort: '' if /api/ps fails."""
    try:
        models = _ollama_get('/api/ps').get('models') or []
    except Exception:
        return ''
    if not models:
        return 'no model loaded right now (the next message loads one)'
    parts = []
    for m in models:
        size, vram = m.get('size') or 0, m.get('size_vram') or 0
        parts.append(f"{m.get('name') or m.get('model', '?')} "
                     f'({_human_size(size)}, {_processor(size, vram)})')
    return 'loaded: ' + ', '.join(parts)


def check_ollama_api():
    """The API check, plus the installed model names for the model checks
    (None if the list couldn't be fetched)."""
    host = settings.OLLAMA_HOST
    label = 'Ollama API'
    try:
        version = _ollama_get('/api/version').get('version', '?')
    except Exception as exc:
        return Check(
            'api', label, ERROR, f"No answer from {host}: {exc}",
            hint=("Mycroft can't reply without it. If the container was just "
                  "started, give it a few seconds and check again. To test from "
                  "the server:"),
            command=f'curl -s {host}/api/version',
        ), None
    try:
        installed = [m.get('model') or m.get('name') or ''
                     for m in _ollama_get('/api/tags').get('models') or []]
    except Exception as exc:
        return Check('api', label, ERROR,
                     f"Ollama {version} answers, but listing models failed: {exc}"), None
    detail = f'Ollama {version} at {host}'
    loaded = _loaded_models()
    if loaded:
        detail += f' · {loaded}'
    return Check('api', label, OK, detail), installed


def has_model(installed, wanted):
    """Whether `wanted` is installed. An untagged name means `:latest`, as in
    Ollama itself."""
    wanted = (wanted or '').strip()
    names = {wanted} if ':' in wanted else {wanted, f'{wanted}:latest'}
    return any(name in names for name in installed)


def check_model(key, label, model, installed, missing_hint):
    label = f'{label} ({model})'
    if installed is None:
        return Check(key, label, UNKNOWN, "Unknown until the Ollama API answers.")
    if has_model(installed, model):
        return Check(key, label, OK, 'installed')
    return Check(key, label, ERROR, 'not installed', hint=missing_hint,
                 command=f'docker exec {container_name()} ollama pull {model}')


def _chat_model():
    """The default chat model. MycroftConfig lives in the ai_lab database, so
    fall back to the setting if that's down (the database check reports it)."""
    from ai_lab_chatbot.models import MycroftConfig
    try:
        return MycroftConfig.default_model()
    except Exception:
        return settings.OLLAMA_CHAT_MODEL


def check_database():
    label = 'Mycroft database (ai_lab)'
    try:
        with connections['ai_lab'].cursor() as cursor:
            cursor.execute(
                "SELECT current_setting('server_version'), "
                "(SELECT extversion FROM pg_extension WHERE extname = 'vector')"
            )
            pg_version, vector_version = cursor.fetchone()
            if vector_version:
                # Exercise the extension's library, not just its catalog row:
                # after a PostgreSQL upgrade the row can outlive the library.
                cursor.execute("SELECT '[1,2,3]'::vector")
    except Exception as exc:
        return Check(
            'database', label, ERROR, _first_line(str(exc)) or type(exc).__name__,
            hint=("Mycroft can't load or save conversations. To see whether "
                  "PostgreSQL is up, on the server:"),
            command='pg_lsclusters',
        )
    pg_version = (pg_version or '?').split()[0]
    if not vector_version:
        return Check(
            'database', label, ERROR,
            f'PostgreSQL {pg_version}, but the pgvector extension is missing.',
            hint="Mycroft's memory needs it. The chatbot's migrations create it:",
            command='python manage.py migrate ai_lab_chatbot --database=ai_lab',
        )
    return Check('database', label, OK,
                 f'PostgreSQL {pg_version} · pgvector {vector_version}')


def _guarded(key, label, fn, *args, **kwargs):
    """Run one check; a bug in it shows as Unknown instead of breaking the
    status page, which has to work exactly when things are broken."""
    try:
        return fn(*args, **kwargs)
    except Exception as exc:
        logger.exception("Mycroft health check %s failed", key)
        return Check(key, label, UNKNOWN, f'The check itself failed: {exc}')


def run_checks():
    """Every check, in dependency order."""
    gpu = _guarded('gpu', 'NVIDIA GPU driver', check_gpu)
    docker = _guarded('docker', 'Docker engine', check_docker)
    container = _guarded('container', 'Ollama container', check_container,
                         docker_down=docker.status == ERROR)
    try:
        api, installed = check_ollama_api()
    except Exception as exc:
        logger.exception("Mycroft health check api failed")
        api, installed = Check('api', 'Ollama API', UNKNOWN,
                               f'The check itself failed: {exc}'), None
    return [
        gpu, docker, container, api,
        _guarded('chat_model', 'Chat model', check_model,
                 'chat_model', 'Chat model', _chat_model(), installed,
                 "Mycroft can't reply without it. Pull it on the server:"),
        _guarded('embed_model', 'Embedding model', check_model,
                 'embed_model', 'Embedding model', settings.OLLAMA_EMBED_MODEL,
                 installed,
                 "Mycroft still replies without it, but can't save or recall "
                 "memories. Pull it on the server:"),
        _guarded('database', 'Mycroft database (ai_lab)', check_database),
    ]


def summarize(checks):
    """The nav bar's view: ok unless any check found a problem. 'Unknown'
    doesn't count, since it means a check couldn't look, not that it failed."""
    problems = [c.label for c in checks if c.status == ERROR]
    return {'ok': not problems, 'problems': problems, 'checked_at': timezone.now()}


def remember(checks):
    """Summarize fresh checks and cache the summary for the nav bar."""
    summary = summarize(checks)
    cache.set(CACHE_KEY, summary, CACHE_SECONDS)
    return summary


def cached_status(fresh=False):
    """The summary, from cache unless it's stale or `fresh` is set."""
    summary = None if fresh else cache.get(CACHE_KEY)
    if summary is None:
        summary = remember(run_checks())
    return summary


# --- controls ---------------------------------------------------------------

def is_allowed(target, action):
    return action in CONTROLS.get(target, ())


def _wait_for_ollama(seconds):
    """Poll the API until it answers or `seconds` pass. True if it answered."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            _ollama_get('/api/version')
            return True
        except Exception:
            if time.monotonic() >= deadline:
                return False
            time.sleep(1)


def control(target, action):
    """Start, stop or restart a target. Returns a message for the page; raises
    ControlError with the reason if it failed. Starting waits briefly for the
    Ollama API, so the page that follows shows it up rather than still
    starting. Every step has a timeout, keeping the whole request under nginx's
    60 s proxy timeout."""
    if not is_allowed(target, action):
        raise ValueError(f'{action!r} is not allowed for {target!r}')

    if target == 'docker':
        code, out = _run([SUDO, '-n', SYSTEMCTL, action, DOCKER_UNIT], timeout=40)
        if code != 0:
            reason = _first_line(out) or f'systemctl {action} failed'
            if 'password is required' in out or 'not allowed' in out:
                reason += (" sudo isn't set up for this yet: see “Setting up "
                           "the buttons” below.")
            elif 'no new privileges' in out.lower():
                reason += (" gunicorn's systemd unit blocks sudo "
                           "(NoNewPrivileges); see “Setting up the buttons” below.")
            raise ControlError(reason)
        message = f'{ACTION_VERBS[action]} Docker.'
    else:
        name = container_name()
        params = {'t': 10} if action in ('stop', 'restart') else None
        try:
            resp = _docker('POST', f'/containers/{name}/{action}', timeout=30,
                           params=params)
        except Exception as exc:
            raise ControlError(f"Couldn't reach Docker's socket: {exc}")
        if resp.status_code == 304:
            message = f"The {name} container was already {'stopped' if action == 'stop' else 'running'}."
        elif resp.status_code == 204:
            message = f'{ACTION_VERBS[action]} the {name} container.'
        else:
            raise ControlError(f'Docker refused: {_docker_message(resp)}')

    cache.delete(CACHE_KEY)
    if action in ('start', 'restart'):
        if _wait_for_ollama(15):
            message += ' Ollama is answering.'
        else:
            message += " Ollama isn't answering yet. Check again in a few seconds."
    return message
