"""Opt-in acoustic latency measurement using one PipeWire capture clock."""

import array
import json
import math
import random
import subprocess
import sys
import threading
import time
import uuid

from .delays import save_delay
from .device_cli import list_devices

RATE = 48000
BIN_SAMPLES = 480
SYMBOL_BINS = 5
WARMUP_SECONDS = 8
CODE_SECONDS = 12
MAX_DELAY_BINS = 1000
TAIL_SECONDS = MAX_DELAY_BINS // 100 + 1
TONE_CYCLE = RATE // 1000
TONE_WEIGHTS = tuple((math.sin(2 * math.pi * i / TONE_CYCLE),
                      math.cos(2 * math.pi * i / TONE_CYCLE))
                     for i in range(BIN_SAMPLES))


def command(*args):
    return subprocess.run(args, check=True, capture_output=True, text=True,
                          timeout=10).stdout


def code_levels():
    generator = random.Random(61481)
    return [generator.choice((0.0, 1.0))
            for _ in range(CODE_SECONDS * 100 // SYMBOL_BINS)]


def test_audio():
    cycle = [math.sin(2 * math.pi * i / TONE_CYCLE)
             for i in range(TONE_CYCLE)]
    segments = {}
    for level in (0.0, 1.0):
        segment = array.array('h')
        for i in range(SYMBOL_BINS * BIN_SAMPLES):
            value = round(2600 * level * cycle[i % len(cycle)])
            segment.extend((value, value))
        if sys.byteorder != 'little':
            segment.byteswap()
        segments[level] = segment.tobytes()
    silence_frame = b'\0' * 4
    return (silence_frame * (WARMUP_SECONDS * RATE)
            + b''.join(segments[level] for level in code_levels())
            + silence_frame * (TAIL_SECONDS * RATE))


def best_match(template, data, first, last):
    """Find a normalized correlation peak and its strongest distant rival."""
    count = len(template)
    mean = sum(template) / count
    centered = [value - mean for value in template]
    template_power = sum(value * value for value in centered)
    if template_power <= 0:
        raise ValueError('Calibration reference is silent or constant')
    sums = [0.0]
    squares = [0.0]
    for value in data:
        sums.append(sums[-1] + value)
        squares.append(squares[-1] + value * value)
    scores = []
    for start in range(first, min(last, len(data) - count) + 1):
        total = sums[start + count] - sums[start]
        power = squares[start + count] - squares[start] - total * total / count
        if power <= 0:
            score = 0.0
        else:
            product = sum(a * b for a, b in
                          zip(centered, data[start:start + count]))
            score = product / math.sqrt(template_power * power)
        scores.append((score, start))
    if not scores:
        raise ValueError('The recording is too short to measure the delay')
    best = max(scores)
    rival = max((score for score, pos in scores if abs(pos - best[1]) > 15),
                default=-1.0)
    return best[1], best[0], rival


def measure(recording):
    """Return milliseconds, rejecting silence, clipping and uncertain peaks."""
    if len(recording) % 4:
        raise ValueError('Incomplete stereo recording')
    samples = array.array('h')
    samples.frombytes(recording)
    if sys.byteorder != 'little':
        samples.byteswap()
    count = len(samples) // 2
    if not count:
        raise ValueError('No audio was captured')
    clipped = sum(abs(samples[i * 2 + 1]) >= 32000 for i in range(count))
    if clipped > count // 1000:
        raise ValueError('Microphone audio clipped; lower its input level')
    reference = []
    microphone = []
    for start in range(0, count - BIN_SAMPLES + 1, BIN_SAMPLES):
        ref_sin = ref_cos = mic_sin = mic_cos = 0.0
        for i, (sine, cosine) in enumerate(TONE_WEIGHTS):
            ref = samples[(start + i) * 2]
            mic = samples[(start + i) * 2 + 1]
            ref_sin += ref * sine
            ref_cos += ref * cosine
            mic_sin += mic * sine
            mic_cos += mic * cosine
        reference.append(math.hypot(ref_sin, ref_cos) * 2 / BIN_SAMPLES)
        microphone.append(math.hypot(mic_sin, mic_cos) * 2 / BIN_SAMPLES)
    if not microphone or max(microphone) < 15:
        raise ValueError('Microphone audio is silent or too quiet')
    template = [level for level in code_levels() for _ in range(SYMBOL_BINS)]
    onset, confidence, _ = best_match(template, reference, 0,
                                      len(reference) - len(template))
    if confidence < 0.8 or max(reference[onset:onset + len(template)]) < 100:
        raise ValueError('Calibration signal was not captured reliably at the sink')
    peaks = []
    half = len(template) // 2
    for offset, length in ((0, len(template)), (0, half), (half, half)):
        start = onset + offset
        end = start + length
        peak, score, rival = best_match(reference[start:end], microphone,
                                         start, start + MAX_DELAY_BINS)
        if score < 0.55 or score - rival < 0.08:
            raise ValueError('Microphone match is weak or ambiguous'
                             f' (score {score:.2f}, competing peak {rival:.2f});'
                             ' try again in a quiet room')
        peaks.append(peak - start)
    if max(peaks) - min(peaks) > 3:
        raise ValueError('The measured delay was unstable; try again')
    return peaks[0] * 10


def port_map(node_names):
    objects = json.loads(command('pw-dump'))
    nodes = {item['id']: item['info'].get('props', {}).get('node.name')
             for item in objects if item['type'] == 'PipeWire:Interface:Node'
             and item.get('info')}
    ports = {}
    for item in objects:
        if item['type'] != 'PipeWire:Interface:Port':
            continue
        props = item.get('info', {}).get('props', {})
        key = (nodes.get(props.get('node.id')), props.get('port.name'))
        if key[0] not in node_names or key[1] is None:
            continue
        if key in ports:
            raise ValueError(f'Ambiguous PipeWire port: {key}')
        ports[key] = str(item['id'])
    return ports


def record_measurement(sink_name, source_name):
    name = f'pa-dlna-calibration-{uuid.uuid4()}'
    properties = json.dumps({'node.name': name})
    record = subprocess.Popen(
        ['pw-record', '--target=0', '--channels=2', '--channel-map=FL,FR',
         '--rate=48000', '--format=s16', '--raw', '-P', properties, '-'],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    recorded = []
    max_bytes = RATE * 4 * (WARMUP_SECONDS + CODE_SECONDS + TAIL_SECONDS + 15)
    reader = threading.Thread(target=lambda: recorded.append(
        record.stdout.read(max_bytes + 1)), daemon=True)
    reader.start()
    play = None
    try:
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if record.poll() is not None:
                error = record.stderr.read().decode(errors='replace').strip()
                raise RuntimeError('PipeWire recorder exited before becoming ready'
                                   + (f': {error}' if error else ''))
            ports = port_map({sink_name, source_name, name})
            source_key = next(
                ((source_name, port) for port in
                 ('capture_FL', 'capture_MONO', 'output_FL', 'output_MONO')
                 if (source_name, port) in ports), None)
            keys = ((sink_name, 'monitor_FL'), source_key,
                    (name, 'input_FL'), (name, 'input_FR'))
            if source_key is not None and all(key in ports for key in keys):
                break
            time.sleep(0.1)
        else:
            raise RuntimeError('Required PipeWire FL ports were not available')
        command('pw-link', ports[keys[0]], ports[keys[2]])
        command('pw-link', ports[keys[1]], ports[keys[3]])
        play = subprocess.Popen(
            ['pw-play', '--target', sink_name, '--channels=2', '--rate=48000',
             '--format=s16', '--raw', '-'],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        _, error = play.communicate(
            input=test_audio(),
            timeout=WARMUP_SECONDS + CODE_SECONDS + TAIL_SECONDS + 20)
        if play.returncode:
            raise RuntimeError(f'Calibration playback failed: {error.decode(errors="replace").strip()}')
        if record.poll() is not None:
            error = record.stderr.read().decode(errors='replace').strip()
            raise RuntimeError('PipeWire recorder stopped during calibration'
                               + (f': {error}' if error else ''))
    finally:
        if play is not None and play.poll() is None:
            play.terminate()
            try:
                play.wait(timeout=5)
            except subprocess.TimeoutExpired:
                play.kill()
                play.wait()
        if record.poll() is None:
            record.terminate()
            try:
                record.wait(timeout=5)
            except subprocess.TimeoutExpired:
                record.kill()
                record.wait()
        reader.join(timeout=5)
        record.stdout.close()
        record.stderr.close()
    if reader.is_alive() or not recorded:
        raise RuntimeError('Failed to finish the microphone recording')
    if len(recorded[0]) > max_bytes:
        raise RuntimeError('Calibration recording exceeded the time limit')
    return measure(recorded[0])


def calibrate(udn):
    matches = [item for item in list_devices() if item[0] == udn]
    if len(matches) != 1:
        raise ValueError('Device not found or ambiguous; check --list-devices')
    _, description, sink_name = matches[0]
    sinks = json.loads(command('pactl', '-f', 'json', 'list', 'sinks'))
    sink = next((item for item in sinks if item['name'] == sink_name), None)
    if sink is None:
        raise ValueError('The device sink disappeared; check --list-devices')
    if sink['mute']:
        raise ValueError('The device sink is muted')
    inputs = json.loads(command('pactl', '-f', 'json', 'list', 'sink-inputs'))
    if any(item['sink'] == sink['index'] for item in inputs):
        raise ValueError('Stop applications using the device sink before calibration')
    source_name = command('pactl', 'get-default-source').strip()
    sources = json.loads(command('pactl', '-f', 'json', 'list', 'sources'))
    source = next((item for item in sources if item['name'] == source_name), None)
    if (source is None or source_name.endswith('.monitor') or
            source.get('properties', {}).get('device.class') == 'monitor'):
        raise ValueError('Select a microphone as the default audio source')
    if source['mute']:
        raise ValueError('The default microphone is muted; unmute it yourself to calibrate')
    print(f'Device: {description!r} ({udn})')
    print(f'Microphone: {source["description"]!r} ({source_name!r})')
    print('Calibration plays a quiet test signal and records the microphone locally'
          ' in memory for about 30 seconds. It may be loud at high receiver volume.'
          ' Set the receiver to a safe volume,'
          ' keep the room quiet, and stop other playback.')
    if input('Type YES to start recording and playback: ').strip() != 'YES':
        raise ValueError('Calibration cancelled; no recording was made')
    delay = record_measurement(sink_name, source_name)
    print(f'Measured {delay} ms (includes microphone and sound travel latency).')
    if input('Type YES to save this delay: ').strip() != 'YES':
        raise ValueError('Calibration cancelled; the saved delay was not changed')
    save_delay(udn, delay)
    print('Delay saved. Restart pa-dlna to apply it.')
