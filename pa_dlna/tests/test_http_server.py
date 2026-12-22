"""Http server test cases."""

import re
import asyncio
import logging
import tempfile
import struct
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, mock

# Load the tests in the order they are declared.
from . import load_ordered_tests as load_tests

from . import requires_resources, find_in_logs, search_in_logs
from .streams import (BLKSIZE, run_curl, new_renderer, play_track, Renderer,
                      ControlPoint)
from ..encoders import FFMpegEncoder, L16Encoder, Mp3Encoder, FFMpegAacEncoder
from ..http_server import HTTPServer, StreamProcesses, Track, HTTPRequestHandler
from ..auto_delay import AutoDelay, FramedAudioTimeline

async def start_http_server(allow_from=True):
    renderer = await new_renderer('audio/mp3')

    # Start the http server.
    control_point = renderer.control_point
    http_server = HTTPServer(control_point,
                             renderer.root_device.local_ipaddress,
                             control_point.port)
    if allow_from:
        http_server.allow_from(renderer.root_device.peer_ipaddress)
    asyncio.create_task(http_server.run(), name='http_server')
    await http_server.startup

    # Tests using that function fail randomly on GitLab and Python 3.11 with
    # the curl error:
    #   CURLE_COULDNT_CONNECT (7) Failed to connect() to host or proxy.
    # When the http_server.startup future is done, the Server._start_serving()
    # method of asyncio's base_events module has added the socket to the
    # asyncio loop, but the http server is not yet ready to accept
    # connections. Therefore we wait some loop iterations.
    for i in range(10):
        await asyncio.sleep(0)

    return renderer

@requires_resources('curl')
class Http_Server(IsolatedAsyncioTestCase):
    """Http server test cases."""

    def skip_if_curl_cannot_connect(self, returncode):
        # Curl fails to connect to the http server under the following
        # conditions:
        #   - only when run with coverage.py
        #   - only on Python 3.11
        #   - on GitLab CI/CD
        if returncode == 7:
            self.skipTest('CURLE_COULDNT_CONNECT (7) Failed to connect() to'
                          ' host or proxy')

    async def test_play_mp3(self):
        with self.assertLogs(level=logging.DEBUG) as m_logs:
            transactions = ['ignore', 16 * BLKSIZE]
            curl_task, renderer = await play_track('audio/mp3', transactions,
                                                   logs=m_logs)

            assert not isinstance(renderer.encoder, FFMpegEncoder)
            await renderer.stream_sessions.stop_track()
            await renderer.stream_sessions.processes.close()
            returncode, length = await curl_task

        self.assertEqual(returncode, 0)
        self.assertEqual(length, sum(transactions[1:]))

        # Issue #5:
        # 'The parec command line length keeps increasing at each new track'.
        self.assertEqual(renderer.control_point.parec_cmd,
                         ControlPoint().parec_cmd)

    async def test_play_aiff(self):
        with self.assertLogs(level=logging.DEBUG) as m_logs:
            transactions = ['ignore', 16 * BLKSIZE]
            curl_task, renderer = await play_track('audio/aiff', transactions,
                                                   logs=m_logs)

            assert isinstance(renderer.encoder, FFMpegEncoder)
            await renderer.stream_sessions.stop_track()
            await renderer.stream_sessions.processes.close()
            returncode, length = await curl_task

        self.assertEqual(returncode, 0)
        self.assertEqual(length, sum(transactions[1:]))

    async def test_play_aiff_255(self):
        # Test that an FFMpegEncoder encoder exiting with an exit_status of
        # 255 is reported as 'Terminated'.
        with self.assertLogs(level=logging.DEBUG) as m_logs:
            transactions = ['FFMpegEncoder', 16 * BLKSIZE]
            curl_task, renderer = await play_track('audio/aiff', transactions,
                                                   logs=m_logs)

            assert isinstance(renderer.encoder, FFMpegEncoder)
            await renderer.stream_sessions.processes.encoder_task
            await renderer.stream_sessions.processes.close()
            returncode, length = await curl_task

        self.assertEqual(returncode, 0)
        self.assertEqual(length, sum(transactions[1:]))
        self.assertTrue(find_in_logs(m_logs.output, 'http',
                                'Exit status of encoder process: Terminated'))
        self.assertTrue(find_in_logs(m_logs.output, 'encoder',
                                'encoder stub return_code: 255'))

    async def test_play_l16(self):
        # Test playing track with no encoder.
        with self.assertLogs(level=logging.DEBUG) as m_logs:
            mime_type = 'audio/l16;rate=44100;channels=2'
            transactions = ['ignore', 16 * BLKSIZE]
            curl_task, renderer = await play_track(mime_type, transactions,
                                                   logs=m_logs)

            assert isinstance(renderer.encoder, L16Encoder)
            await renderer.stream_sessions.processes.parec_task
            await renderer.stream_sessions.processes.close()
            returncode, length = await curl_task

        self.assertEqual(returncode, 0)
        self.assertEqual(length, sum(transactions[1:]))

    async def test_parec_capture_latency(self):
        for latency in (0, 50):
            with self.subTest(latency=latency):
                renderer = await new_renderer('audio/l16;rate=44100;channels=2')
                renderer.encoder.parec_latency_msec = latency
                processes = StreamProcesses(renderer.stream_sessions)
                proc = mock.MagicMock()
                proc.wait = mock.AsyncMock(return_value=0)
                proc.stderr.readline = mock.AsyncMock(return_value=b'')
                with mock.patch('asyncio.create_subprocess_exec',
                                new_callable=mock.AsyncMock,
                                return_value=proc) as start:
                    await processes.run_parec(renderer.encoder, ['parec'])
                    await asyncio.sleep(0)

                args = start.await_args.args
                if latency:
                    self.assertIn('--latency-msec=50', args)
                else:
                    self.assertFalse(any(arg.startswith('--latency-msec=')
                                         for arg in args))

    async def test_parec_uses_explicit_capture_source(self):
        renderer = await new_renderer('audio/l16;rate=44100;channels=2')
        renderer.nullsink.capture_source_name = 'sync-source'
        processes = StreamProcesses(renderer.stream_sessions)
        proc = mock.MagicMock()
        proc.wait = mock.AsyncMock(return_value=0)
        proc.stderr.readline = mock.AsyncMock(return_value=b'')
        with mock.patch('asyncio.create_subprocess_exec',
                        new_callable=mock.AsyncMock, return_value=proc) as start:
            await processes.run_parec(renderer.encoder, ['parec'])
            await asyncio.sleep(0)
        self.assertIn('--device=sync-source', start.await_args.args)

    async def test_automatic_delay_runs_only_for_supported_streams(self):
        for enabled, encoder, expected in (
                (True, L16Encoder(), True),
                (True, Mp3Encoder(), True),
                (True, object.__new__(FFMpegAacEncoder), True),
                (False, L16Encoder(), False),
                (True, object(), False)):
            renderer = SimpleNamespace(
                name='receiver', mime_type='audio/L16',
                control_point=SimpleNamespace(),
                nullsink=SimpleNamespace(auto_delay_enabled=enabled),
                upnp_device=SimpleNamespace(UDN='uuid:target'), encoder=encoder)
            session = SimpleNamespace(renderer=renderer)
            writer = SimpleNamespace(write=mock.Mock(), drain=mock.AsyncMock())
            track = Track(session, writer, 'test-track')
            track.task = asyncio.current_task()
            track.shutdown = mock.AsyncMock()

            async def write_track(reader):
                await asyncio.sleep(0)

            track.write_track = write_track
            auto = mock.MagicMock()
            auto.run = mock.AsyncMock()
            auto.fallback = mock.AsyncMock()
            with self.subTest(enabled=enabled, encoder=type(encoder)), \
                    mock.patch('pa_dlna.http_server.AutoDelay',
                               return_value=auto) as create:
                await track.run(None)
            self.assertEqual(auto.run.await_count, int(expected))
            self.assertEqual(auto.fallback.await_count, int(enabled and not expected))

    async def test_unsupported_encoder_restores_previous_automatic_delay(self):
        sink = SimpleNamespace(auto_delay_enabled=True, automatic_delay_msec=1200,
                               automatic_latency_uncertain=False,
                               fallback_delay_msec=2210)
        pulse = SimpleNamespace(set_reported_latency=mock.AsyncMock())
        renderer = SimpleNamespace(
            name='receiver', mime_type='audio/ogg', encoder=object(),
            nullsink=sink, control_point=SimpleNamespace(pulse=pulse))
        writer = SimpleNamespace(write=mock.Mock(), drain=mock.AsyncMock())
        track = Track(SimpleNamespace(renderer=renderer), writer, 'test-track')
        track.task = asyncio.current_task()
        track.shutdown = mock.AsyncMock()
        track.write_track = mock.AsyncMock()
        await track.run(None)
        pulse.set_reported_latency.assert_awaited_once_with(sink, 2210)
        self.assertIsNone(sink.automatic_delay_msec)

    async def test_mp3_track_maps_acknowledged_wire_bytes_to_frame_time(self):
        frame = bytes.fromhex('fffb9000')
        length, duration = FramedAudioTimeline.mp3_frame(frame)
        audio = (frame + bytes(length - len(frame))) * 7
        renderer = SimpleNamespace(encoder=Mp3Encoder())
        sock = mock.Mock()
        info = bytearray(128)
        struct.pack_into('=Q', info, 120, 1 + 113 + 2055)
        sock.getsockopt.return_value = bytes(info)
        writer = SimpleNamespace(write=mock.Mock(), drain=mock.AsyncMock(),
                                 is_closing=mock.Mock(return_value=False),
                                 get_extra_info=mock.Mock(return_value=sock))
        track = Track(SimpleNamespace(renderer=renderer), writer, 'test-track')
        track.audio_timeline = FramedAudioTimeline('mp3')
        reader = asyncio.StreamReader()
        reader.feed_data(audio)
        reader.feed_eof()
        await track.write_track(reader)
        self.assertAlmostEqual(AutoDelay(track, 113, 2048).pcm_seconds(),
                               (2048 // length) * duration)

    async def test_close_session(self):
        with self.assertLogs(level=logging.DEBUG) as m_logs:
            transactions = ['ignore', 16 * BLKSIZE]
            curl_task, renderer = await play_track('audio/mp3', transactions,
                                                   logs=m_logs)

            await renderer.stream_sessions.close_session()
            returncode, length = await curl_task

        self.assertEqual(returncode, 0)
        self.assertEqual(length, sum(transactions[1:]))

    async def test_partial_read(self):
        # Check use of IncompleteReadError in Track.write_track().
        with self.assertLogs(level=logging.DEBUG) as m_logs:
            data_size = 16 * BLKSIZE + 1
            transactions = ['dont_sleep', data_size]
            curl_task, renderer = await play_track('audio/mp3', transactions,
                                                   logs=m_logs)

            await renderer.stream_sessions.processes.encoder_task
            await renderer.stream_sessions.processes.close()
            returncode, length = await curl_task

        self.assertEqual(returncode, 0)
        self.assertEqual(length, sum(transactions[1:]))

    async def test_ConnectionError(self):
        with mock.patch.object(Track, 'write_track') as wtrack,\
                self.assertLogs(level=logging.DEBUG) as m_logs:
            wtrack.side_effect = ConnectionError()
            curl_task, renderer = await play_track('audio/mp3',
                ['ignore', BLKSIZE], wait_for_completion=False, logs=m_logs)
            returncode, length = await curl_task

        self.assertEqual(returncode, 0)
        self.assertEqual(length, 0)
        self.assertTrue(search_in_logs(m_logs.output, 'http',
                        re.compile('HTTP socket is closed: ConnectionError')))

    async def test_Exception(self):
        with mock.patch.object(Track, 'write_track') as wtrack,\
                self.assertLogs(level=logging.INFO) as m_logs:
            wtrack.side_effect = RuntimeError()
            curl_task, renderer = await play_track('audio/mp3',
                ['ignore', BLKSIZE], wait_for_completion=False, logs=m_logs)
            returncode, length = await curl_task

            # Sleep to let the logger in the log_unhandled_exception decorator
            # log the exception before asyncio termination. Otherwise the
            # log message is printed on stderr after the unittest test has
            # terminated. Using asyncSetUp() and asyncTearDown() does not help.
            await asyncio.sleep(0.5)

        self.assertEqual(returncode, 0)
        self.assertEqual(length, 0)
        self.assertTrue(search_in_logs(m_logs.output, 'http',
                                       re.compile(r'RuntimeError\(\)')))

    async def test_disable_with_encoder(self):
        with mock.patch.object(Renderer, 'disable_root_device') as disable,\
                self.assertLogs(level=logging.DEBUG) as m_logs:
            curl_task, renderer = await play_track('audio/mp3', ['OSError'],
                                                   logs=m_logs)
            returncode, length = await curl_task

            await renderer.stream_sessions.processes.encoder_task
            disable.assert_called_once()

        self.assertEqual(returncode, 0)
        self.assertEqual(length, 0)
        self.assertTrue(find_in_logs(m_logs.output, 'http',
                                     'Exit status of encoder process: 1'))

    async def test_disable_with_parec(self):
        with mock.patch.object(Renderer, 'disable_root_device') as disable,\
                self.assertLogs(level=logging.DEBUG) as m_logs:
            mime_type = 'audio/l16;rate=44100;channels=2'
            curl_task, renderer = await play_track(mime_type, ['OSError'],
                                                   logs=m_logs)

            await renderer.stream_sessions.processes.parec_task
            await renderer.stream_sessions.processes.close()
            returncode, length = await curl_task
            disable.assert_called_once()

        self.assertEqual(returncode, 0)
        self.assertEqual(length, 0)
        self.assertTrue(find_in_logs(m_logs.output, 'http',
                                     'Exit status of parec process: 1'))

    async def test_not_allowed(self):
        with self.assertLogs(level=logging.INFO) as m_logs:
            renderer = await start_http_server(allow_from=False)

            # Start curl.
            curl_task = asyncio.create_task(run_curl(renderer.current_uri))
            returncode, length = await asyncio.wait_for(curl_task, timeout=1)

        self.assertNotEqual(returncode, 0)
        self.assertEqual(length, 0)
        self.assertTrue(search_in_logs(m_logs.output, 'http',
                                    re.compile('Discarded.*not allowed')))

    async def test_renderer_not_found(self):
        with self.assertLogs(level=logging.INFO) as m_logs:
            renderer = await start_http_server()

            # Start curl.
            curl_task = asyncio.create_task(run_curl(
                                                renderer.current_uri + 'fff'))
            returncode, length = await asyncio.wait_for(curl_task, timeout=1)

        self.assertEqual(returncode, 0)
        self.assertNotEqual(length, 0)
        self.assertTrue(search_in_logs(m_logs.output, 'util',
                            re.compile('Cannot find a matching renderer')))

    async def test_http_version(self):
        with self.assertLogs(level=logging.INFO) as m_logs:
            renderer = await start_http_server()

            # Start curl.
            curl_task = asyncio.create_task(run_curl(renderer.current_uri,
                                                     http_version='http1.0'))
            returncode, length = await asyncio.wait_for(curl_task, timeout=1)

        self.assertEqual(returncode, 0)
        self.assertNotEqual(length, 0)
        self.assertTrue(search_in_logs(m_logs.output, 'util',
                                    re.compile('HTTP Version Not Supported')))

    async def test_is_playing(self):
        with self.assertLogs(level=logging.INFO) as m_logs:
            renderer = await start_http_server()
            renderer.stream_sessions.is_playing = True

            # Start curl.
            curl_task = asyncio.create_task(run_curl(renderer.current_uri))
            returncode, length = await asyncio.wait_for(curl_task, timeout=1)

        self.skip_if_curl_cannot_connect(returncode)
        self.assertEqual(returncode, 0)
        self.assertNotEqual(length, 0)
        self.assertTrue(search_in_logs(m_logs.output, 'util',
            re.compile('Cannot start DLNATest.* stream .already running')))

    async def test_None_nullsink(self):
        with self.assertLogs(level=logging.INFO) as m_logs:
            renderer = await start_http_server()
            renderer.nullsink = None

            # Start curl.
            curl_task = asyncio.create_task(run_curl(renderer.current_uri))
            returncode, length = await asyncio.wait_for(curl_task, timeout=1)

        self.skip_if_curl_cannot_connect(returncode)
        self.assertEqual(returncode, 0)
        self.assertNotEqual(length, 0)
        self.assertTrue(search_in_logs(m_logs.output, 'util',
                            re.compile('DLNATest.* temporarily disabled')))

    async def test_no_path_in_request(self):
        with mock.patch.object(HTTPRequestHandler, 'handle_one_request'),\
                self.assertLogs(level=logging.DEBUG) as m_logs:
            renderer = await start_http_server()

            # Start curl.
            curl_task = asyncio.create_task(run_curl(renderer.current_uri))
            returncode, length = await asyncio.wait_for(curl_task, timeout=1)

        self.skip_if_curl_cannot_connect(returncode)
        # curl: (52) Empty reply from server.
        # See https://curl.se/libcurl/c/libcurl-errors.html
        self.assertEqual(returncode, 52)
        self.assertEqual(length, 0)

        self.assertTrue(search_in_logs(m_logs.output, 'http',
                                re.compile('Invalid path in HTTP request')))

    async def test_HEAD_method(self):
        with self.assertLogs(level=logging.INFO) as m_logs:
            renderer = await start_http_server()

            # Start curl.
            curl_task = asyncio.create_task(run_curl(renderer.current_uri,
                                                     extra_args=['--head']))
            returncode, length = await asyncio.wait_for(curl_task, timeout=1)

        self.assertEqual(returncode, 0)
        self.assertNotEqual(length, 0)
        self.assertTrue(find_in_logs(m_logs.output, 'util',
                                     'HTTP/1.1 HEAD request from 127.0.0.1'))

    async def test_artwork_proxy(self):
        with tempfile.NamedTemporaryFile(suffix='.png') as f:
            f.write(b'xyz')
            f.flush()
            renderer = await start_http_server()
            renderer.artwork_path = f.name
            renderer.artwork_mime_type = 'image/png'
            url = (f'http://{renderer.root_device.local_ipaddress}'
                   f':{renderer.control_point.port}'
                   f'/artwork/{renderer.upnp_device.UDN}')

            curl_task = asyncio.create_task(run_curl(url))
            returncode, length = await asyncio.wait_for(curl_task, timeout=1)

        self.assertEqual(returncode, 0)
        self.assertEqual(length, 3)

if __name__ == '__main__':
    unittest.main(verbosity=2)
