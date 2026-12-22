"""Acoustic calibration signal and safety checks."""

import array
import io
import json
import math
import random
import sys
import unittest
from unittest import mock

from .. import calibration


def simulated_recording(delays=(230,), clipped=False):
    levels = [level for level in calibration.code_levels()
              for _ in range(calibration.SYMBOL_BINS)]
    onset = 100
    size = onset + len(levels) + max(delays) + 100
    reference = [0] * size
    microphone = [0] * size
    for index, value in enumerate(levels):
        reference[onset + index] = int(value * 2000)
        for delay in delays:
            microphone[onset + index + delay] += int(value * 1200)
    samples = array.array('h')
    cycle = [math.sin(2 * math.pi * i / calibration.TONE_CYCLE)
             for i in range(calibration.TONE_CYCLE)]
    segments = {}
    for left, right in zip(reference, microphone):
        if (left, right) not in segments:
            segment = array.array('h')
            for i in range(calibration.BIN_SAMPLES):
                wave = cycle[i % len(cycle)]
                segment.extend((round(left * wave), round(right * wave) + 20))
            segments[left, right] = segment
        samples.extend(segments[left, right])
    if clipped:
        for i in range(3 * calibration.BIN_SAMPLES):
            samples[i * 2 + 1] = 32767
    if sys.byteorder != 'little':
        samples.byteswap()
    return samples.tobytes()


class Calibration(unittest.TestCase):
    def test_weak_signal_with_strong_out_of_band_noise(self):
        samples = array.array('h')
        samples.frombytes(calibration.test_audio())
        if sys.byteorder != 'little':
            samples.byteswap()
        delay = 2300 * calibration.RATE // 1000
        noise = [math.sin(2 * math.pi * i / 160) for i in range(160)]
        generator = random.Random(27)
        noise_levels = [generator.randint(1000, 6000)
                        for _ in range(len(samples) // (2 * calibration.BIN_SAMPLES) + 1)]
        for i in range(len(samples) // 2):
            signal = samples[(i - delay) * 2] // 25 if i >= delay else 0
            samples[i * 2 + 1] = signal + round(
                noise_levels[i // calibration.BIN_SAMPLES] * noise[i % len(noise)])
        if sys.byteorder != 'little':
            samples.byteswap()
        self.assertEqual(calibration.measure(samples.tobytes()), 2300)

    def test_known_delays_with_background_noise(self):
        for delay in (0, 230, 750, 1000):
            with self.subTest(delay=delay):
                self.assertEqual(calibration.measure(
                    simulated_recording(delays=(delay,))), delay * 10)

    def test_rejects_silence_clipping_and_ambiguous_echo(self):
        for recording in (bytes(10000), simulated_recording(clipped=True),
                          simulated_recording(delays=(230, 650))):
            with self.subTest(length=len(recording)), self.assertRaises(ValueError):
                calibration.measure(recording)

    def test_rejects_unrelated_modulated_tone(self):
        samples = array.array('h')
        samples.frombytes(simulated_recording())
        if sys.byteorder != 'little':
            samples.byteswap()
        generator = random.Random(12)
        tone = [math.sin(2 * math.pi * i / calibration.TONE_CYCLE)
                for i in range(calibration.TONE_CYCLE)]
        amplitude = 0
        for i in range(len(samples) // 2):
            if i % (calibration.SYMBOL_BINS * calibration.BIN_SAMPLES) == 0:
                amplitude = generator.choice((0, 1200))
            samples[i * 2 + 1] = round(amplitude * tone[i % len(tone)])
        if sys.byteorder != 'little':
            samples.byteswap()
        with self.assertRaisesRegex(ValueError, 'weak or ambiguous'):
            calibration.measure(samples.tobytes())

    def test_muted_microphone_does_not_record(self):
        sink = {'name': 'receiver-uuid:first', 'index': 42, 'mute': False}
        source = {'name': 'microphone', 'description': 'Mic', 'mute': True}
        replies = [json.dumps([sink]), '[]', 'microphone\n', json.dumps([source])]
        with mock.patch.object(calibration, 'list_devices',
                               return_value=[('uuid:first', 'Room', sink['name'])]), \
                mock.patch.object(calibration, 'command', side_effect=replies), \
                mock.patch.object(calibration, 'record_measurement') as record, \
                self.assertRaisesRegex(ValueError, 'microphone is muted'):
            calibration.calibrate('uuid:first')
        record.assert_not_called()

    def test_declined_result_is_not_saved(self):
        sink = {'name': 'receiver-uuid:first', 'index': 42, 'mute': False}
        source = {'name': 'microphone', 'description': 'Mic', 'mute': False}
        replies = [json.dumps([sink]), '[]', 'microphone\n', json.dumps([source])]
        with mock.patch.object(calibration, 'list_devices',
                               return_value=[('uuid:first', 'Room', sink['name'])]), \
                mock.patch.object(calibration, 'command', side_effect=replies), \
                mock.patch.object(calibration, 'record_measurement', return_value=2300), \
                mock.patch.object(calibration, 'save_delay') as save, \
                mock.patch('builtins.input', side_effect=['YES', 'NO']), \
                self.assertRaisesRegex(ValueError, 'saved delay was not changed'):
            calibration.calibrate('uuid:first')
        save.assert_not_called()

    def test_recorder_is_stopped_when_port_discovery_fails(self):
        recorder = mock.Mock()
        recorder.stdout = io.BytesIO()
        recorder.stderr = io.BytesIO()
        recorder.poll.return_value = None
        with mock.patch.object(calibration.subprocess, 'Popen', return_value=recorder), \
                mock.patch.object(calibration, 'port_map',
                                  side_effect=RuntimeError('discovery failed')), \
                self.assertRaisesRegex(RuntimeError, 'discovery failed'):
            calibration.record_measurement('receiver', 'microphone')
        recorder.terminate.assert_called_once()
        recorder.wait.assert_called_once()
        self.assertTrue(recorder.stdout.closed)
