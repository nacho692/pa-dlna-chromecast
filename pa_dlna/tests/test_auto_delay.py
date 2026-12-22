"""Tests for the experimental playback-clock delay estimator."""

import asyncio
import math
import struct
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase, mock

from ..auto_delay import (AutoDelay, FramedAudioTimeline, MeasurementError,
                          acknowledged_pcm_seconds, estimate_delay,
                          estimate_provisional, playback_seconds)


class Estimator(TestCase):
    def test_acknowledged_pcm_excludes_http_framing(self):
        header_size = 113
        payload = 2 * 2048 + 100
        wire = 1 + header_size + 2 * 2055 + 5 + 100
        info = bytearray(128)
        struct.pack_into('=Q', info, 120, wire)
        sock = mock.Mock()
        sock.getsockopt.return_value = bytes(info)
        self.assertAlmostEqual(
            acknowledged_pcm_seconds(sock, header_size, 2048, 44100, 2),
            payload / 176400)

    def test_counter_transitions_estimate_offset(self):
        samples = []
        time = 0.0
        for i in range(50):
            samples.append((time, math.floor(time), time + 2.14))
            time += (0.19, 0.23, 0.29, 0.31)[i % 4]
        self.assertAlmostEqual(estimate_delay(samples), 2140, delta=120)

    def test_provisional_estimate_requires_a_steady_single_transition(self):
        self.assertEqual(estimate_provisional((1.0, 0, 2.9),
                                              (1.2, 1, 3.1)), 2000)
        for previous, current in (
                ((1.0, 0, 2.9), (1.2, 0, 3.1)),
                ((1.0, 0, 2.9), (1.2, 2, 3.1)),
                ((1.0, 0, 2.9), (1.2, 1, 2.9)),
                ((1.0, 0, 2.9), (1.8, 1, 3.7))):
            with self.subTest(previous=previous, current=current), \
                    self.assertRaises(MeasurementError):
                estimate_provisional(previous, current)

    def test_rejects_stalled_or_reset_playback(self):
        for samples in (
                [(i, 0, i + 2) for i in range(8)],
                [(i, i if i < 4 else i - 4, i + 2) for i in range(8)],
                [(i, i, 2) for i in range(8)]):
            with self.subTest(samples=samples), self.assertRaises(MeasurementError):
                estimate_delay(samples)

    def test_rejects_unavailable_position(self):
        for value in (None, '', 'NOT_IMPLEMENTED', '0:61:00', '0:00:01.5'):
            with self.subTest(value=value), self.assertRaises(MeasurementError):
                playback_seconds(value)
        self.assertEqual(playback_seconds('1:02:03'), 3723)

    def test_mp3_timeline_handles_tags_vbr_and_partial_frames(self):
        first = bytes.fromhex('fffb9000')
        second = bytes.fromhex('fffbb000')
        length1, duration1 = FramedAudioTimeline.mp3_frame(first)
        length2, duration2 = FramedAudioTimeline.mp3_frame(second)
        tag = b'ID3\x04\x00\x00\x00\x00\x00\x03abc'
        data = (tag + first + bytes(length1 - 4) +
                second + bytes(length2 - 4))
        timeline = FramedAudioTimeline('mp3')
        for offset in range(0, len(data), 13):
            timeline.feed(data[offset:offset + 13])
        self.assertEqual(timeline.seconds_at(len(tag) + length1 - 1), 0)
        self.assertAlmostEqual(timeline.seconds_at(len(tag) + length1), duration1)
        self.assertAlmostEqual(timeline.seconds_at(len(data)), duration1 + duration2)

    def test_aac_timeline_and_invalid_frames(self):
        header = bytes.fromhex('fff15080019ffc')
        length, duration = FramedAudioTimeline.aac_frame(header)
        timeline = FramedAudioTimeline('aac')
        timeline.feed(header + bytes(length - len(header)))
        self.assertAlmostEqual(timeline.seconds_at(length), duration)
        invalid = FramedAudioTimeline('mp3')
        with self.assertLogs('auto-delay', level='WARNING'):
            invalid.feed(b'not an MP3 frame')
        with self.assertRaises(MeasurementError):
            invalid.seconds_at(100)


class AutoDelayTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.pulse = SimpleNamespace(set_reported_latency=mock.AsyncMock())
        self.renderer = SimpleNamespace(
            name='receiver', current_uri='http://receiver/stream',
            control_point=SimpleNamespace(pulse=self.pulse),
            nullsink=SimpleNamespace(automatic_delay_msec=None,
                                     automatic_latency_uncertain=False,
                                     fallback_delay_msec=2210,
                                     auto_delay_failure_seconds=None,
                                     auto_delay_require_full_window=False),
            encoder=SimpleNamespace(rate=44100, channels=2),
            soap_action=mock.AsyncMock())
        track = SimpleNamespace(session=SimpleNamespace(renderer=self.renderer),
                                audio_timeline=None)
        self.auto = AutoDelay(track, 113, 2048)
        self.clock = SimpleNamespace(now=100.0, until=100.0)

    async def run_for(self, seconds):
        self.clock.until = self.clock.now + seconds

        async def sleep(delay):
            self.clock.now += max(delay, 1e-8)
            if self.clock.now >= self.clock.until:
                raise asyncio.CancelledError

        with mock.patch('pa_dlna.auto_delay.time',
                        SimpleNamespace(monotonic=lambda: self.clock.now)), \
                mock.patch('pa_dlna.auto_delay.asyncio.sleep', side_effect=sleep):
            with self.assertRaises(asyncio.CancelledError):
                await self.auto.run()

    def steady_sample(self):
        now = self.clock.now
        return now, math.floor(now), now + 2.14

    async def test_rejects_a_different_stream(self):
        self.auto.pcm_seconds = mock.Mock(return_value=4)
        self.renderer.soap_action.return_value = {
            'TrackURI': 'http://receiver/other', 'RelTime': '0:00:01'}
        with self.assertRaisesRegex(MeasurementError, 'different stream'):
            await self.auto.sample()

    async def test_rolling_window_is_checked_every_second(self):
        self.auto.sample = mock.AsyncMock(side_effect=self.steady_sample)
        assessments = []

        def estimate(samples):
            assessments.append((self.clock.now, samples[-1][0] - samples[0][0]))
            return estimate_delay(samples)

        with mock.patch('pa_dlna.auto_delay.estimate_delay', side_effect=estimate):
            await self.run_for(15.5)
        self.assertGreaterEqual(len(assessments), 5)
        for (_, window), (next_time, _) in zip(assessments, assessments[1:]):
            self.assertGreaterEqual(window, 10)
            self.assertLess(window, 10.4)
        for (previous, _), (current, _) in zip(assessments, assessments[1:]):
            self.assertAlmostEqual(current - previous, 1, delta=0.01)
        self.assertGreater(self.auto.sample.await_count, 45)

    async def test_smoothing_and_50ms_deadband(self):
        sink = self.renderer.nullsink
        sink.automatic_delay_msec = 2000
        await self.auto.update_estimate(2000)
        await self.auto.update_estimate(2160)
        self.pulse.set_reported_latency.assert_not_awaited()
        await self.auto.update_estimate(2160)
        self.pulse.set_reported_latency.assert_awaited_once_with(sink, 2082)
        self.assertEqual(sink.automatic_delay_msec, 2082)

    async def test_deadband_applies_to_the_initial_fallback(self):
        sink = self.renderer.nullsink
        await self.auto.apply(2259, provisional=True)
        self.pulse.set_reported_latency.assert_not_awaited()
        self.assertEqual(sink.automatic_delay_msec, 2210)
        await self.auto.apply(2260)
        self.pulse.set_reported_latency.assert_awaited_once_with(sink, 2260)

    async def test_provisional_update_precedes_full_window(self):
        calls = []
        self.auto.sample = mock.AsyncMock(side_effect=self.steady_sample)
        self.pulse.set_reported_latency.side_effect = (
            lambda sink, delay: calls.append((self.clock.now, delay)))
        await self.run_for(12)
        self.assertTrue(calls)
        self.assertLess(calls[0][0] - 100, 10)

    async def test_previous_estimate_skips_provisional_update(self):
        self.renderer.nullsink.automatic_delay_msec = 1800
        self.auto.sample = mock.AsyncMock(side_effect=self.steady_sample)
        await self.run_for(9.9)
        self.pulse.set_reported_latency.assert_not_awaited()

    async def test_fallback_recovery_requires_full_window(self):
        self.renderer.nullsink.auto_delay_require_full_window = True
        self.auto.sample = mock.AsyncMock(side_effect=self.steady_sample)
        await self.run_for(9.9)
        self.pulse.set_reported_latency.assert_not_awaited()
        await self.run_for(12)
        self.assertFalse(self.renderer.nullsink.auto_delay_require_full_window)

    async def test_transient_failure_recovers_without_using_fallback(self):
        sink = self.renderer.nullsink
        sink.automatic_delay_msec = 2140

        def sample():
            if self.clock.now < 105:
                raise MeasurementError('stalled')
            return self.steady_sample()

        self.auto.sample = mock.AsyncMock(side_effect=sample)
        with self.assertLogs('auto-delay', level='WARNING'):
            await self.run_for(18)
        self.assertIsNone(sink.auto_delay_failure_seconds)
        self.assertNotEqual(sink.automatic_delay_msec, 2210)

    async def test_fallback_after_60_active_seconds_across_streams(self):
        sink = self.renderer.nullsink
        sink.automatic_delay_msec = 1800
        self.auto.sample = mock.AsyncMock(side_effect=MeasurementError('stalled'))
        with self.assertLogs('auto-delay', level='WARNING'):
            await self.run_for(40)
            self.pulse.set_reported_latency.assert_not_awaited()
            self.clock.now += 300
            await self.run_for(19)
            self.pulse.set_reported_latency.assert_not_awaited()
            await self.run_for(2)
        self.pulse.set_reported_latency.assert_awaited_once_with(sink, 2210)
        self.assertIsNone(sink.automatic_delay_msec)
        self.assertTrue(sink.auto_delay_require_full_window)

    async def test_update_failure_is_logged_and_retried_with_backoff(self):
        self.renderer.nullsink.automatic_delay_msec = 1800
        self.auto.sample = mock.AsyncMock(side_effect=self.steady_sample)
        self.pulse.set_reported_latency.side_effect = RuntimeError(
            'current latency is unknown')
        with self.assertLogs('auto-delay', level='ERROR') as logs:
            await self.run_for(19)
        self.assertIn('current latency is unknown', logs.output[0])
        self.assertLessEqual(self.pulse.set_reported_latency.await_count, 2)

    async def test_failed_initial_update_restores_uncertain_fallback(self):
        sink = self.renderer.nullsink
        self.pulse.set_reported_latency.side_effect = [
            RuntimeError('current latency is unknown'), None]
        with self.assertLogs('auto-delay', level='ERROR'):
            self.assertFalse(await self.auto.apply(2400))
        self.assertTrue(sink.automatic_latency_uncertain)
        with self.assertLogs('auto-delay', level='WARNING'):
            self.assertTrue(await self.auto.fallback())
        self.assertEqual(self.pulse.set_reported_latency.await_args.args, (sink, 2210))
        self.assertFalse(sink.automatic_latency_uncertain)

    async def test_persistent_update_failures_restore_fallback(self):
        sink = self.renderer.nullsink
        sink.automatic_delay_msec = 1800
        self.auto.sample = mock.AsyncMock(side_effect=self.steady_sample)

        async def set_delay(_sink, delay):
            if delay != 2210:
                raise RuntimeError('cannot update')

        self.pulse.set_reported_latency.side_effect = set_delay
        with self.assertLogs('auto-delay', level='WARNING'):
            await self.run_for(73)
        self.assertTrue(any(call.args == (sink, 2210)
                            for call in self.pulse.set_reported_latency.await_args_list))
        self.assertTrue(sink.auto_delay_require_full_window)

    async def test_clock_reset_requires_a_fresh_rolling_window(self):
        self.renderer.nullsink.automatic_delay_msec = 2140
        reset_sample = []

        def sample():
            now = self.clock.now
            if now >= 115 and not reset_sample:
                reset_sample.append(now)
            return now, math.floor(now) - (2 if now >= 115 else 0), now + 2.14

        checks = []
        self.auto.sample = mock.AsyncMock(side_effect=sample)

        def estimate(samples):
            checks.append(self.clock.now)
            return estimate_delay(samples)

        with mock.patch('pa_dlna.auto_delay.estimate_delay', side_effect=estimate), \
                self.assertLogs('auto-delay', level='WARNING'):
            await self.run_for(28)
        self.assertTrue(any(t < reset_sample[0] for t in checks))
        self.assertFalse(any(reset_sample[0] <= t < reset_sample[0] + 10
                             for t in checks))
        self.assertTrue(any(t >= reset_sample[0] + 10 for t in checks))
        self.assertIsNone(self.renderer.nullsink.auto_delay_failure_seconds)
