"""Commands that interact with an existing pa-dlna server."""

import json
import subprocess
import sys

from .delays import clear_delay, save_delay, validate_delay, validate_udn


def list_devices():
    result = subprocess.run(
        ['pactl', '-f', 'json', 'list', 'sinks'], check=True,
        capture_output=True, text=True, timeout=10)
    sinks = json.loads(result.stdout)
    devices = []
    for sink in sinks:
        name = sink['name']
        prefix, separator, identifier = name.rpartition('-uuid:')
        if not separator or not prefix:
            continue
        udn = f'uuid:{identifier}'
        try:
            validate_udn(udn)
        except ValueError:
            continue
        devices.append((udn, sink['description'], name))
    return devices


def run_command(options):
    try:
        if options.get('list_devices'):
            devices = list_devices()
            if not devices:
                print('No matching device sinks found. Is pa-dlna running?')
            for udn, description, _ in devices:
                print(f'{udn}\t{description!r}')
        elif 'set_delay' in options:
            udn, text = options['set_delay']
            validate_udn(udn)
            try:
                delay = int(text)
            except ValueError as exc:
                raise ValueError('Delay must be an integer number of milliseconds') from exc
            validate_delay(delay)
            save_delay(udn, delay)
            print(f'Saved {delay} ms for {udn}. Restart pa-dlna to apply it.')
        elif 'clear_delay' in options:
            udn = validate_udn(options['clear_delay'])
            clear_delay(udn)
            print(f'Cleared the saved delay for {udn}. Restart pa-dlna to apply it.')
        elif 'calibrate' in options:
            from .calibration import calibrate
            udn = validate_udn(options['calibrate'])
            calibrate(udn)
        return 0
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or '').strip()
        print(f'pa-dlna: {exc}' + (f': {detail}' if detail else ''),
              file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError, EOFError,
            subprocess.SubprocessError) as exc:
        print(f'pa-dlna: {exc}', file=sys.stderr)
        return 1
