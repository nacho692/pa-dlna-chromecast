"""Persist per-device latency without changing encoder selection."""

import fcntl
import json
import os
import re
import tempfile
from pathlib import Path

MAX_DELAY_MSEC = (2**63 - 1) // 1_000_000
UDN_PATTERN = re.compile(r'uuid:[A-Za-z0-9._:-]+\Z')


def validate_udn(udn):
    if not isinstance(udn, str) or not UDN_PATTERN.fullmatch(udn):
        raise ValueError(f'Invalid device UDN: {udn!r}; expected uuid:...')
    return udn


def validate_delay(value):
    if type(value) is not int or not 0 <= value <= MAX_DELAY_MSEC:
        raise ValueError(f'Delay must be an integer from 0 to {MAX_DELAY_MSEC} ms')
    return value


def state_path():
    base = os.environ.get('XDG_STATE_HOME') or os.path.expanduser('~/.local/state')
    return Path(base) / 'pa-dlna' / 'reported-delays.json'


def load_delays():
    path = state_path()
    try:
        with path.open(encoding='utf-8') as file:
            data = json.load(file)
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f'{path}: expected an object mapping UDNs to delays')
    try:
        for udn, delay in data.items():
            validate_udn(udn)
            validate_delay(delay)
    except ValueError as exc:
        raise ValueError(f'{path}: {exc}') from exc
    return data


def save_delay(udn, delay):
    validate_udn(udn)
    validate_delay(delay)
    _update_delay(udn, delay)


def clear_delay(udn):
    validate_udn(udn)
    _update_delay(udn, None)


def _update_delay(udn, delay):
    path = state_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (path.parent / '.reported-delays.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        delays = load_delays()
        if delay is None:
            delays.pop(udn, None)
        else:
            delays[udn] = delay
        name = None
        try:
            with tempfile.NamedTemporaryFile(
                    mode='w', encoding='utf-8', dir=path.parent,
                    prefix='.reported-delays-', delete=False) as file:
                name = file.name
                json.dump(delays, file, indent=2, sort_keys=True)
                file.write('\n')
                file.flush()
                os.fsync(file.fileno())
            os.replace(name, path)
            name = None
        finally:
            if name is not None:
                os.unlink(name)
