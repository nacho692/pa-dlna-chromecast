"""Experimental latency estimates from stream frames and a UPnP clock."""

import asyncio
from collections import deque
import logging
import re
import socket
import struct
import sys
import time
import xml.etree.ElementTree as ET

from .upnp import UPnPError
from .upnp.util import log_unhandled_exception

logger = logging.getLogger('auto-delay')

AVTRANSPORT = 'urn:upnp-org:serviceId:AVTransport'
INTERVAL = 1
WINDOW = 10
FAILURE_GRACE = 60
FAILURE_RETRY = 5
MIN_UPDATE_MSEC = 50
SMOOTHING = 0.3
POLL_INTERVALS = (0.19, 0.23, 0.29, 0.31)
TCP_INFO_BYTES_ACKED_OFFSET = 120


class MeasurementError(ValueError):
    pass


def supports_receiver(device):
    services = getattr(device, 'serviceList', {})
    service = services.get(AVTRANSPORT)
    return service is not None and 'GetPositionInfo' in service.actionList


def supports_tcp_info():
    return sys.platform.startswith('linux') and hasattr(socket, 'TCP_INFO')


def playback_seconds(value):
    match = (re.fullmatch(r'(\d+):([0-5]\d):([0-5]\d)', value)
             if isinstance(value, str) else None)
    if not match:
        raise MeasurementError(f'Unsupported playback position: {value!r}')
    hours, minutes, seconds = map(int, match.groups())
    return hours * 3600 + minutes * 60 + seconds


def acknowledged_payload_bytes(sock, header_size, chunk_size):
    # Linux TCP_INFO includes the SYN byte in tcpi_bytes_acked.
    info = sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_INFO,
                           TCP_INFO_BYTES_ACKED_OFFSET + 8)
    if len(info) < TCP_INFO_BYTES_ACKED_OFFSET + 8:
        raise MeasurementError('Kernel TCP_INFO does not provide bytes_acked')
    acknowledged = struct.unpack_from('=Q', info, TCP_INFO_BYTES_ACKED_OFFSET)[0]
    body = acknowledged - 1 - header_size
    if body < 0:
        raise MeasurementError('HTTP response has not yet been acknowledged')
    prefix_size = len(f'{chunk_size:x}\r\n'.encode())
    chunk_wire_size = prefix_size + chunk_size + 2
    chunks, remainder = divmod(body, chunk_wire_size)
    payload = chunks * chunk_size + min(max(remainder - prefix_size, 0),
                                        chunk_size)
    return payload


def acknowledged_pcm_seconds(sock, header_size, chunk_size, rate, channels):
    return (acknowledged_payload_bytes(sock, header_size, chunk_size) /
            (rate * channels * 2))


class FramedAudioTimeline:
    """Map acknowledged compressed bytes to complete audio-frame durations."""

    def __init__(self, codec):
        self.codec = codec
        self.buffer = bytearray()
        self.offset = 0
        self.seconds = 0.0
        self.points = deque([(0, 0.0)])
        self.tag_checked = codec != 'mp3'
        self.skip = 0
        self.error = None

    def feed(self, data):
        if self.error is not None:
            return
        try:
            self._feed(data)
        except MeasurementError as exc:
            self.error = exc
            self.buffer.clear()
            logger.warning('Automatic delay cannot track %s stream: %s',
                           self.codec, exc)

    def _feed(self, data):
        self.buffer.extend(data)
        if not self.tag_checked:
            if len(self.buffer) < 3:
                return
            if self.buffer[:3] == b'ID3':
                if len(self.buffer) < 10:
                    return
                if any(byte & 0x80 for byte in self.buffer[6:10]):
                    raise MeasurementError('Invalid ID3 tag size')
                size = 0
                for byte in self.buffer[6:10]:
                    size = (size << 7) | byte
                self.skip = 10 + size + (10 if self.buffer[5] & 0x10 else 0)
            self.tag_checked = True
        if self.skip:
            count = min(self.skip, len(self.buffer))
            del self.buffer[:count]
            self.offset += count
            self.skip -= count
            if self.skip:
                return
            self.points.append((self.offset, self.seconds))
        while len(self.buffer) >= (4 if self.codec == 'mp3' else 7):
            length, duration = (self.mp3_frame(self.buffer) if self.codec == 'mp3'
                                else self.aac_frame(self.buffer))
            if len(self.buffer) < length:
                return
            del self.buffer[:length]
            self.offset += length
            self.seconds += duration
            self.points.append((self.offset, self.seconds))
            if len(self.points) > 65536:
                raise MeasurementError('Too many unacknowledged audio frames')

    @staticmethod
    def mp3_frame(data):
        b0, b1, b2 = data[:3]
        version = (b1 >> 3) & 3
        bitrate_index = b2 >> 4
        rate_index = (b2 >> 2) & 3
        if (b0 != 0xff or b1 & 0xe0 != 0xe0 or version == 1 or
                (b1 >> 1) & 3 != 1 or bitrate_index in (0, 15) or
                rate_index == 3):
            raise MeasurementError('Unsupported or invalid MP3 frame')
        rates = (44100, 48000, 32000)
        rate = rates[rate_index] // (1 if version == 3 else 2 if version == 2 else 4)
        bitrates = ((0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192,
                     224, 256, 320) if version == 3 else
                    (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112,
                     128, 144, 160))
        length = ((144000 if version == 3 else 72000) *
                  bitrates[bitrate_index] // rate + ((b2 >> 1) & 1))
        return length, (1152 if version == 3 else 576) / rate

    @staticmethod
    def aac_frame(data):
        rates = (96000, 88200, 64000, 48000, 44100, 32000, 24000,
                 22050, 16000, 12000, 11025, 8000, 7350)
        index = (data[2] >> 2) & 15
        length = ((data[3] & 3) << 11) | (data[4] << 3) | (data[5] >> 5)
        header_length = 7 if data[1] & 1 else 9
        if (data[0] != 0xff or data[1] & 0xf6 != 0xf0 or
                data[2] >> 6 != 1 or index >= len(rates) or
                data[6] & 3 or length < header_length):
            raise MeasurementError('Unsupported or invalid AAC ADTS frame')
        return length, 1024 / rates[index]

    def seconds_at(self, acknowledged):
        if self.error is not None:
            raise self.error
        while len(self.points) > 1 and self.points[1][0] <= acknowledged:
            self.points.popleft()
        if acknowledged < self.points[0][0]:
            raise MeasurementError('Acknowledged audio position moved backwards')
        return self.points[0][1]


def estimate_delay(samples):
    """Estimate the offset from observed whole-second counter transitions."""
    if len(samples) < 2:
        raise MeasurementError('Not enough playback position samples')
    elapsed = samples[-1][0] - samples[0][0]
    if elapsed < 5:
        raise MeasurementError('Playback position window is too short')
    pcm_rate = (samples[-1][2] - samples[0][2]) / elapsed
    if not 0.9 <= pcm_rate <= 1.1:
        raise MeasurementError(f'PCM is not advancing steadily ({pcm_rate:.3f}x)')

    intervals = []
    for previous, current in zip(samples, samples[1:]):
        difference = current[1] - previous[1]
        if difference < 0 or difference > 1:
            raise MeasurementError('Receiver playback position jumped or reset')
        if current[2] < previous[2]:
            raise MeasurementError('Acknowledged PCM position moved backwards')
        if difference == 1:
            intervals.append((previous[2] - current[1],
                              current[2] - current[1]))
    if len(intervals) < 3:
        raise MeasurementError('Receiver playback position is not advancing')
    lower = max(interval[0] for interval in intervals)
    upper = min(interval[1] for interval in intervals)
    if lower - upper > 0.05 or upper - lower > 0.4:
        raise MeasurementError('Playback clock and PCM position are inconsistent')
    estimate = (lower + upper) / 2
    if not 0 <= estimate <= 10:
        raise MeasurementError(f'Estimated delay is outside 0-10 seconds: {estimate:.3f}')
    return round(estimate * 1000)


def estimate_provisional(previous, current):
    elapsed = current[0] - previous[0]
    advance = current[2] - previous[2]
    if current[1] - previous[1] != 1:
        raise MeasurementError('No single playback clock transition')
    if not 0.08 <= elapsed <= 0.5 or not 0.75 <= advance / elapsed <= 1.25:
        raise MeasurementError('PCM is not advancing steadily at the transition')
    estimate = (previous[2] + current[2]) / 2 - current[1]
    if not 0 <= estimate <= 10:
        raise MeasurementError(f'Provisional delay is outside 0-10 seconds: {estimate:.3f}')
    return round(estimate * 1000)


class AutoDelay:
    def __init__(self, track, header_size, chunk_size):
        self.track = track
        self.renderer = track.session.renderer
        self.header_size = header_size
        self.chunk_size = chunk_size
        self.smoothed_delay = None
        self.failure_started = None
        self.next_fallback_attempt = 0
        self.next_update_attempt = 0

    def pcm_seconds(self):
        writer = self.track.writer
        sock = writer.get_extra_info('socket') if writer is not None else None
        if sock is None:
            raise MeasurementError('Stream socket is unavailable')
        encoder = self.renderer.encoder
        if self.track.audio_timeline is not None:
            payload = acknowledged_payload_bytes(sock, self.header_size,
                                                 self.chunk_size)
            return self.track.audio_timeline.seconds_at(payload)
        return acknowledged_pcm_seconds(sock, self.header_size, self.chunk_size,
                                         encoder.rate, encoder.channels)

    async def sample(self):
        before = self.pcm_seconds()
        request_start = time.monotonic()
        response = await asyncio.wait_for(
            self.renderer.soap_action(AVTRANSPORT, 'GetPositionInfo',
                                      {'InstanceID': 0}), timeout=2)
        request_end = time.monotonic()
        after = self.pcm_seconds()
        if request_end - request_start > 0.2:
            raise MeasurementError('Receiver position response was too slow')
        if not isinstance(response, dict):
            raise MeasurementError('Receiver position response is invalid')
        if response.get('TrackURI') != self.renderer.current_uri:
            raise MeasurementError('Receiver is playing a different stream')
        position = playback_seconds(response.get('RelTime'))
        return (request_start + request_end) / 2, position, (before + after) / 2

    async def apply(self, delay, provisional=False):
        sink = self.renderer.nullsink
        current = sink.automatic_delay_msec
        if current is None:
            current = sink.fallback_delay_msec
        if not sink.automatic_latency_uncertain and abs(delay - current) < MIN_UPDATE_MSEC:
            sink.automatic_delay_msec = current
            return True
        try:
            await self.renderer.control_point.pulse.set_reported_latency(
                sink, delay)
        except asyncio.CancelledError:
            sink.automatic_latency_uncertain = True
            raise
        except RuntimeError as exc:
            sink.automatic_latency_uncertain = True
            logger.error('%s: automatic delay update failed: %s',
                         self.renderer.name, exc)
            return False
        else:
            sink.automatic_delay_msec = delay
            sink.automatic_latency_uncertain = False
            kind = 'provisional delay' if provisional else 'reported delay'
            logger.info('%s: automatic %s %d ms',
                        self.renderer.name, kind, delay)
            return True

    async def fallback(self):
        sink = self.renderer.nullsink
        if sink.automatic_delay_msec is None and not sink.automatic_latency_uncertain:
            return True
        try:
            await self.renderer.control_point.pulse.set_reported_latency(
                sink, sink.fallback_delay_msec)
        except RuntimeError as exc:
            logger.error('%s: could not restore fallback delay: %s',
                         self.renderer.name, exc)
            return False
        else:
            sink.automatic_delay_msec = None
            sink.automatic_latency_uncertain = False
            logger.warning('%s: restored fallback delay %d ms',
                           self.renderer.name, sink.fallback_delay_msec)
            return True

    def failed(self, reason):
        sink = self.renderer.nullsink
        if self.failure_started is None or sink.auto_delay_failure_seconds is None:
            self.failure_started = time.monotonic()
            if sink.auto_delay_failure_seconds is None:
                sink.auto_delay_failure_seconds = 0
            logger.warning('%s: automatic delay unavailable: %s; '
                           'keeping the current delay for now',
                           self.renderer.name, reason)

    async def update_estimate(self, delay):
        sink = self.renderer.nullsink
        if self.smoothed_delay is None:
            self.smoothed_delay = float(delay)
        else:
            self.smoothed_delay += SMOOTHING * (delay - self.smoothed_delay)
        target = round(self.smoothed_delay)
        current = sink.automatic_delay_msec
        if (current is None or sink.automatic_latency_uncertain or
                abs(target - current) >= MIN_UPDATE_MSEC):
            now = time.monotonic()
            if now < self.next_update_attempt:
                return
            if not await self.apply(target):
                self.failed('cannot update the reported delay')
                self.next_update_attempt = now + FAILURE_RETRY
                return
            self.next_update_attempt = 0
        self.failure_started = None
        sink.auto_delay_failure_seconds = None
        sink.auto_delay_require_full_window = False

    @log_unhandled_exception(logger)
    async def run(self):
        sink = self.renderer.nullsink
        now = time.monotonic()
        if sink.auto_delay_failure_seconds is not None:
            self.failure_started = now
        samples = deque()
        provisional = (sink.automatic_delay_msec is None and
                       not sink.auto_delay_require_full_window)
        next_sample = now
        next_check = now + INTERVAL
        sample_failed = False
        index = 0
        try:
            while True:
                now = time.monotonic()
                if now >= next_sample:
                    try:
                        sample = await self.sample()
                    except (MeasurementError, UPnPError, OSError,
                            asyncio.TimeoutError, ET.ParseError) as exc:
                        self.failed(exc)
                        sample_failed = True
                        poll_interval = INTERVAL
                    else:
                        sample_failed = False
                        poll_interval = POLL_INTERVALS[index % len(POLL_INTERVALS)]
                        index += 1
                        if samples:
                            previous = samples[-1]
                            difference = sample[1] - previous[1]
                            if difference < 0 or difference > 1 or sample[2] < previous[2]:
                                self.failed('playback clock or stream position reset')
                                samples.clear()
                                provisional = False
                            elif provisional and difference == 1:
                                try:
                                    delay = estimate_provisional(previous, sample)
                                except MeasurementError as exc:
                                    logger.info('%s: provisional delay skipped: %s',
                                                self.renderer.name, exc)
                                else:
                                    if await self.apply(delay, provisional=True):
                                        provisional = False
                        samples.append(sample)
                        cutoff = sample[0] - WINDOW
                        while len(samples) > 1 and samples[1][0] <= cutoff:
                            samples.popleft()
                    next_sample = time.monotonic() + poll_interval

                now = time.monotonic()
                if now >= next_check:
                    next_check = max(next_check + INTERVAL, now + INTERVAL)
                    if (not sample_failed and samples and
                            now - samples[-1][0] <= INTERVAL and
                            samples[-1][0] - samples[0][0] >= WINDOW):
                        try:
                            delay = estimate_delay(list(samples))
                        except MeasurementError as exc:
                            self.failed(exc)
                        else:
                            await self.update_estimate(delay)
                    if (self.failure_started is not None and
                            sink.auto_delay_failure_seconds is not None and
                            sink.auto_delay_failure_seconds +
                            now - self.failure_started >= FAILURE_GRACE and
                            now >= self.next_fallback_attempt):
                        self.next_fallback_attempt = now + FAILURE_RETRY
                        sink.auto_delay_require_full_window = True
                        provisional = False
                        if await self.fallback():
                            self.smoothed_delay = None
                await asyncio.sleep(max(0, min(next_sample, next_check) -
                                        time.monotonic()))
        finally:
            if (self.failure_started is not None and
                    sink.auto_delay_failure_seconds is not None):
                sink.auto_delay_failure_seconds += (
                    time.monotonic() - self.failure_started)
