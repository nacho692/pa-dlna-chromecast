"""Pulseaudio test cases."""

import re
import asyncio
import contextlib
import tempfile
import logging
import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, mock

# Load the tests in the order they are declared.
from . import load_ordered_tests as load_tests

from . import find_in_logs, search_in_logs
from .streams import pulseaudio, pa_dlna
from .libpulse import (SinkInput, Event, LibPulseClosedError, LibPulse,
                       LibPulseError, PA_SUBSCRIPTION_MASK_SINK_INPUT,
                       PA_INVALID_INDEX)
from ..pa_dlna import ControlPointAbortError
from ..auto_delay import AVTRANSPORT

class Renderer(pa_dlna.DLNATestDevice):
    def __init__(self, control_point, mime_type, results=None):
        super().__init__(control_point, mime_type)
        self.results = results

    async def run(self):
        while True:
            event_tuple = await self.pulse_queue.get()
            if self.results is not None:
                self.results.append(event_tuple)
            evt, sink, sink_input = event_tuple
            if evt == 'new':
                self.nullsink.sink = sink
                self.nullsink.sink_input = sink_input

class ControlPoint(pa_dlna.AVControlPoint):
    def __init__(self, clients_uuids=None, applications=None):
        self.clients_uuids = clients_uuids
        self.applications = applications
        self.start_event = asyncio.Event()
        self.root_devices = {}

    def abort(self, msg):
        raise ControlPointAbortError(msg)

    async def close(self):
        pass

class Pulseaudio(IsolatedAsyncioTestCase):
    """Pulseaudio test cases."""

    def setUp(self):
        # The Pulse instance to test.
        self.control_point = ControlPoint()
        self.pulse = pulseaudio.Pulse(self.control_point)

    def new_renderer(self, mime_type, results):
        renderer = Renderer(self.control_point, f'audio/{mime_type}',
                            results)
        asyncio.create_task(renderer.run())
        return renderer

    async def test_run_pulse(self):
        with self.assertLogs(level=logging.DEBUG) as m_logs:
            LibPulse.add_sink_inputs([])
            await self.pulse.run()

        self.assertTrue(find_in_logs(m_logs.output, 'pulse', 'Close pulse'))

    async def test_reported_latency_sink_lifecycle(self):
        self.pulse.pipewire = True
        renderer = self.new_renderer('mp3', [])
        renderer.upnp_device.UDN = 'uuid:sync'
        renderer.description = 'sync device'
        self.control_point.config = SimpleNamespace(udns={
            'uuid:sync': SimpleNamespace(reported_latency_msec=2300)})
        expected_name = f'{renderer.getattr("modelName")}-uuid:sync'
        sink = SimpleNamespace(name=expected_name, index=123)
        self.pulse.lib_pulse = SimpleNamespace(
            pa_context_get_sink_info_list=mock.AsyncMock(
                side_effect=[[], [sink]]))
        process = mock.MagicMock()
        process.returncode = None
        process.stderr.readline = mock.AsyncMock(return_value=b'')
        process.wait = mock.AsyncMock(return_value=0)
        process.terminate.side_effect = lambda: setattr(process, 'returncode', 0)
        with mock.patch.object(pulseaudio.shutil, 'which', return_value='tool'), \
                mock.patch.object(pulseaudio.asyncio, 'create_subprocess_exec',
                               new_callable=mock.AsyncMock,
                               return_value=process) as start,\
                mock.patch.object(self.pulse, 'verify_pipewire_sink',
                                  new_callable=mock.AsyncMock,
                                  return_value=True):
            nullsink = await self.pulse.register(renderer)
            self.assertEqual(nullsink.capture_source_name,
                             'pa-dlna-source-uuid:sync')
            capture = json.loads(start.await_args.args[2])
            self.assertEqual(capture['node.param.ProcessLatency']['ns'],
                             2300000000)
            await self.pulse.unregister(nullsink)
        process.terminate.assert_called_once()
        process.wait.assert_awaited()

    async def test_saved_device_delay_overrides_encoder_setting(self):
        self.pulse.pipewire = True
        renderer = self.new_renderer('mp3', [])
        renderer.upnp_device.UDN = 'uuid:sync'
        self.control_point.config = SimpleNamespace(
            udns={'uuid:sync': SimpleNamespace(reported_latency_msec=2300)},
            reported_delays={'uuid:sync': 2500})
        self.pulse.lib_pulse = SimpleNamespace()
        with mock.patch.object(pulseaudio.shutil, 'which', return_value='tool'), \
                mock.patch.object(self.pulse, 'register_pipewire',
                               new_callable=mock.AsyncMock) as register:
            await self.pulse.register(renderer)
        self.assertEqual(register.await_args.args[2], 2500)

        self.control_point.config.udns = {}
        with mock.patch.object(pulseaudio.shutil, 'which', return_value='tool'), \
                mock.patch.object(self.pulse, 'register_pipewire',
                               new_callable=mock.AsyncMock) as register:
            await self.pulse.register(renderer)
        self.assertEqual(register.await_args.args[2], 2500)

    async def test_automatic_delay_starts_with_saved_fallback(self):
        renderer = self.new_renderer('mp3', [])
        renderer.upnp_device.UDN = 'uuid:sync'
        renderer.upnp_device.serviceList = {
            AVTRANSPORT: SimpleNamespace(actionList={'GetPositionInfo': {}})}
        self.pulse.pipewire = True
        self.control_point.config = SimpleNamespace(
            udns={'uuid:sync': SimpleNamespace(reported_latency_msec=2300)},
            reported_delays={'uuid:sync': 2210})
        self.pulse.lib_pulse = SimpleNamespace()
        sink = pulseaudio.NullSink(SimpleNamespace())
        with mock.patch.object(pulseaudio.shutil, 'which', return_value='tool'), \
                mock.patch.object(pulseaudio, 'supports_tcp_info', return_value=True), \
                mock.patch.object(self.pulse, 'register_pipewire',
                                  new_callable=mock.AsyncMock,
                                  return_value=sink) as register:
            result = await self.pulse.register(renderer)
        self.assertEqual(register.await_args.args[2], 2210)
        self.assertTrue(result.auto_delay_enabled)
        self.assertEqual(result.fallback_delay_msec, 2210)

    async def test_unsupported_backend_keeps_device_available(self):
        renderer = self.new_renderer('mp3', [])
        renderer.upnp_device.UDN = 'uuid:sync'
        self.control_point.config = SimpleNamespace(
            udns={}, reported_delays={'uuid:sync': 2210})
        self.pulse.pipewire = False
        self.pulse.lib_pulse = SimpleNamespace(
            pa_context_load_module=mock.AsyncMock(return_value=4))
        sink = SimpleNamespace(name='sink')
        with mock.patch.object(self.pulse, 'get_sink_by_module',
                               new_callable=mock.AsyncMock, return_value=sink), \
                self.assertLogs('pulse', level='WARNING') as logs:
            result = await self.pulse.register(renderer)
        self.assertIs(result.sink, sink)
        self.assertFalse(result.auto_delay_enabled)
        self.assertIn('continuing without reported delay', logs.output[0])

    async def test_auto_delay_defaults_to_supported_devices_but_honors_opt_out(self):
        for selected, disabled, saved, compatible, expected in (
                (None, False, {}, True, True),
                ('uuid:other', False, {}, True, False),
                (None, True, {}, True, False),
                (None, False, {'uuid:sync': 0}, True, False),
                (None, False, {}, False, False)):
            with self.subTest(selected=selected, disabled=disabled,
                              saved=saved, compatible=compatible):
                renderer = self.new_renderer('mp3', [])
                renderer.upnp_device.UDN = 'uuid:sync'
                renderer.upnp_device.serviceList = (
                    {AVTRANSPORT: SimpleNamespace(actionList={'GetPositionInfo': {}})}
                    if compatible else {})
                self.pulse.pipewire = True
                self.control_point.experimental_auto_delay = selected
                self.control_point.no_auto_delay = disabled
                self.control_point.config = SimpleNamespace(udns={}, reported_delays=saved)
                self.pulse.lib_pulse = SimpleNamespace(
                    pa_context_load_module=mock.AsyncMock(return_value=4))
                sink = pulseaudio.NullSink(SimpleNamespace(name='sink'))
                with mock.patch.object(pulseaudio.shutil, 'which', return_value='tool'), \
                        mock.patch.object(pulseaudio, 'supports_tcp_info',
                                          return_value=True), \
                        mock.patch.object(self.pulse, 'register_pipewire',
                                          new_callable=mock.AsyncMock,
                                          return_value=sink) as register, \
                        mock.patch.object(self.pulse, 'get_sink_by_module',
                                          new_callable=mock.AsyncMock,
                                          return_value=sink.sink):
                    result = await self.pulse.register(renderer)
                self.assertEqual(register.await_count, int(expected))
                self.assertEqual(result.auto_delay_enabled, expected)

    async def test_saved_zero_disables_encoder_delay(self):
        renderer = self.new_renderer('mp3', [])
        renderer.upnp_device.UDN = 'uuid:sync'
        self.control_point.config = SimpleNamespace(
            udns={'uuid:sync': SimpleNamespace(reported_latency_msec=2300)},
            reported_delays={'uuid:sync': 0})
        load_module = mock.AsyncMock(return_value=PA_INVALID_INDEX)
        self.pulse.lib_pulse = SimpleNamespace(
            pa_context_load_module=load_module)
        with mock.patch.object(self.pulse, 'register_pipewire',
                               new_callable=mock.AsyncMock) as register, \
                self.assertLogs('pulse', level='ERROR'):
            self.assertIsNone(await self.pulse.register(renderer))
        register.assert_not_awaited()
        load_module.assert_awaited_once()

    async def test_reported_latency_cleanup_on_verification_error(self):
        renderer = self.new_renderer('mp3', [])
        self.pulse.lib_pulse = SimpleNamespace(
            pa_context_get_sink_info_list=mock.AsyncMock(
                side_effect=[[], [SimpleNamespace(name='sync')]]))
        process = mock.MagicMock()
        process.returncode = None
        process.stderr.read = mock.AsyncMock(return_value=b'')
        process.wait = mock.AsyncMock(return_value=0)
        process.terminate.side_effect = lambda: setattr(process, 'returncode', 0)
        with mock.patch.object(pulseaudio.asyncio, 'create_subprocess_exec',
                               new_callable=mock.AsyncMock,
                               return_value=process),\
                mock.patch.object(self.pulse, 'verify_pipewire_sink',
                                  new_callable=mock.AsyncMock,
                                  side_effect=RuntimeError('verification failed')),\
                self.assertRaisesRegex(RuntimeError, 'verification failed'):
            await self.pulse.register_pipewire(renderer, 'sync', 2300)
        process.terminate.assert_called_once()
        process.wait.assert_awaited()

    async def test_pipewire_latency_rounding_during_verification(self):
        source_name = 'pa-dlna-source-uuid:sync'
        for actual, expected in ((2210000000, True), (2209999872, True),
                                 (2209000000, False)):
            nodes = [
                {'type': 'PipeWire:Interface:Node', 'info': {
                    'props': {'object.serial': 42, 'client.id': 9},
                    'params': {'ProcessLatency': [{'ns': actual}]}}},
                {'type': 'PipeWire:Interface:Node', 'info': {
                    'props': {'object.serial': 43, 'client.id': 9,
                              'node.name': source_name}}},
            ]
            dump = mock.MagicMock(returncode=0)
            dump.communicate = mock.AsyncMock(
                return_value=(json.dumps(nodes).encode(), b''))
            sources = mock.MagicMock(returncode=0)
            sources.communicate = mock.AsyncMock(return_value=(
                json.dumps([{'name': source_name, 'index': 43}]).encode(), b''))
            with self.subTest(actual=actual), \
                    mock.patch.object(pulseaudio.asyncio, 'create_subprocess_exec',
                                      new_callable=mock.AsyncMock,
                                      side_effect=[dump, sources]):
                result = await self.pulse.verify_pipewire_sink(
                    SimpleNamespace(index=42), source_name, 2210)
            self.assertEqual(result, expected)

    async def test_pipewire_zero_latency_without_parameter(self):
        source_name = 'pa-dlna-source-uuid:sync'
        nodes = [
            {'type': 'PipeWire:Interface:Node', 'info': {
                'props': {'object.serial': 42, 'client.id': 9},
                'params': {'ProcessLatency': []}}},
            {'type': 'PipeWire:Interface:Node', 'info': {
                'props': {'object.serial': 43, 'client.id': 9,
                          'node.name': source_name}}},
        ]
        dump = mock.MagicMock(returncode=0)
        dump.communicate = mock.AsyncMock(
            return_value=(json.dumps(nodes).encode(), b''))
        sources = mock.MagicMock(returncode=0)
        sources.communicate = mock.AsyncMock(return_value=(
            json.dumps([{'name': source_name, 'index': 43}]).encode(), b''))
        with mock.patch.object(pulseaudio.asyncio, 'create_subprocess_exec',
                               new_callable=mock.AsyncMock,
                               side_effect=[dump, sources]):
            result = await self.pulse.verify_pipewire_sink(
                SimpleNamespace(index=42), source_name, 0)
        self.assertTrue(result)

    async def test_live_latency_update_requires_verified_parameter(self):
        def dump(latency):
            node = {'id': 7, 'type': 'PipeWire:Interface:Node', 'info': {
                'props': {'object.serial': 42},
                'params': {'ProcessLatency': [{'ns': latency}]}}}
            proc = mock.MagicMock(returncode=0)
            proc.communicate = mock.AsyncMock(
                return_value=(json.dumps([node]).encode(), b''))
            return proc

        for actual, succeeds in ((2140000000, True), (0, False)):
            command = mock.MagicMock(returncode=0)
            command.communicate = mock.AsyncMock(return_value=(b'', b''))
            restore = mock.MagicMock(returncode=0)
            restore.communicate = mock.AsyncMock(return_value=(b'', b''))
            nullsink = SimpleNamespace(
                sink=SimpleNamespace(index=42),
                process=SimpleNamespace(returncode=None))
            with self.subTest(actual=actual), \
                    mock.patch.object(pulseaudio.asyncio, 'create_subprocess_exec',
                                      new_callable=mock.AsyncMock,
                                      side_effect=[dump(0), command, dump(actual),
                                                   restore, dump(0)]) as start:
                if succeeds:
                    await self.pulse.set_reported_latency(nullsink, 2140)
                else:
                    with self.assertRaisesRegex(RuntimeError, 'previous latency restored'):
                        await self.pulse.set_reported_latency(nullsink, 2140)
                    self.assertIn('"ns": 0',
                                  start.await_args_list[-2].args[-1])

    async def test_live_latency_update_reports_unverified_restoration(self):
        node = {'id': 7, 'type': 'PipeWire:Interface:Node', 'info': {
            'props': {'object.serial': 42},
            'params': {'ProcessLatency': [{'ns': 0}]}}}
        dump = mock.MagicMock(returncode=0)
        dump.communicate = mock.AsyncMock(
            return_value=(json.dumps([node]).encode(), b''))
        update = mock.MagicMock(returncode=0)
        update.communicate = mock.AsyncMock(return_value=(b'', b''))
        restore = mock.MagicMock(returncode=1)
        restore.communicate = mock.AsyncMock(return_value=(b'', b'failed'))
        nullsink = SimpleNamespace(sink=SimpleNamespace(index=42),
                                   process=SimpleNamespace(returncode=None))
        with mock.patch.object(pulseaudio.asyncio, 'create_subprocess_exec',
                               new_callable=mock.AsyncMock,
                               side_effect=[dump, update, dump, restore]), \
                self.assertRaisesRegex(RuntimeError, 'current latency is unknown'):
            await self.pulse.set_reported_latency(nullsink, 2140)

    async def test_reported_latency_process_failure_disables_device(self):
        renderer = SimpleNamespace(disable_root_device=mock.AsyncMock())
        process = SimpleNamespace(
            stderr=SimpleNamespace(readline=mock.AsyncMock(return_value=b'')),
            wait=mock.AsyncMock(return_value=1))
        nullsink = SimpleNamespace(process=process, closing=False,
                                   sink=SimpleNamespace(name='sync'))
        with self.assertLogs('pulse', level='ERROR'):
            await self.pulse.watch_pipewire(renderer, nullsink)
        renderer.disable_root_device.assert_awaited_once()

    async def test_dispatch_event(self):
        results = []
        renderer = self.new_renderer('mp3', results)
        with self.assertLogs(level=logging.DEBUG) as m_logs:
            sink_input = SinkInput('source', [Event('new')])
            LibPulse.add_sink_inputs([sink_input])

            async with LibPulse('pa-dlna') as self.pulse.lib_pulse:
                renderer.nullsink = await self.pulse.register(renderer)
                await self.pulse.lib_pulse.pa_context_subscribe(
                                            PA_SUBSCRIPTION_MASK_SINK_INPUT)
                iterator = self.pulse.lib_pulse.get_events_iterator()
                async for event in iterator:
                    await self.pulse.dispatch_event(event)
                    await asyncio.sleep(0)

        self.assertTrue(results[0] == ('new', renderer.nullsink.sink,
                                       sink_input))

    async def test_dispatch_event_ignores_mpris_errors(self):
        results = []
        renderer = self.new_renderer('mp3', results)
        sink_input = SinkInput('source', [Event('new')])
        LibPulse.add_sink_inputs([sink_input])

        async with LibPulse('pa-dlna') as self.pulse.lib_pulse:
            renderer.nullsink = await self.pulse.register(renderer)
            with mock.patch.object(self.pulse,
                                   'enrich_sink_input_metadata') as enrich:
                enrich.side_effect = RuntimeError('boom')
                await self.pulse.lib_pulse.pa_context_subscribe(
                                        PA_SUBSCRIPTION_MASK_SINK_INPUT)
                iterator = self.pulse.lib_pulse.get_events_iterator()
                async for event in iterator:
                    await self.pulse.dispatch_event(event)
                    await asyncio.sleep(0)

        self.assertTrue(results[0] == ('new', renderer.nullsink.sink,
                                       sink_input))

    def test_mpris_provider_disabled_without_tools(self):
        with mock.patch.object(pulseaudio.shutil, 'which',
                               return_value=None):
            provider = pulseaudio.MPRISMetadataProvider()
        self.assertFalse(provider.enabled)

    async def test_mpris_provider_fuzzy_title_match(self):
        provider = pulseaudio.MPRISMetadataProvider()
        provider.enabled = True

        async def list_players():
            return ['Supersonic']

        async def players_by_pid_map():
            return {}

        async def metadata_for_player(player):
            return {'title': '¿Qué ves?',
                    'artist': 'Divididos',
                    'album': 'La era de la boludez',
                    'art_url': 'file:///cover.jpg'}

        with mock.patch.object(provider, '_list_players',
                               side_effect=list_players),\
                mock.patch.object(provider, '_players_by_pid_map',
                                  side_effect=players_by_pid_map),\
                mock.patch.object(provider, '_metadata_for_player',
                                  side_effect=metadata_for_player):
            mdata = await provider.metadata(pid=None, app_names=('unknown',),
                                            title_hint='¿Qué ves? - mpv')

        self.assertEqual(mdata['art_url'], 'file:///cover.jpg')

    async def test_clients_uuids(self):
        class Client:
            def __init__(self, proplist):
                self.proplist = proplist

        uuid = object()
        client = Client({'application.name': 'Strawberry'})
        applications = {'Strawberry': uuid}

        control_point = ControlPoint(applications=applications)
        pulse = pulseaudio.Pulse(control_point)
        sink_input = SinkInput('sink-input with a client', [])
        sink_input.client = client
        LibPulse.add_sink_inputs([sink_input])

        async with LibPulse('pa-dlna') as pulse.lib_pulse:
            result = await pulse.find_sink_input(uuid)

        self.assertTrue(result is sink_input)

    def test_write_applications(self):
        with tempfile.NamedTemporaryFile(mode='w+') as f:
            control_point = ControlPoint(clients_uuids=f.name)
            pulse = pulseaudio.Pulse(control_point)
            pulse.applications = {'Strawberry': 'uuid'}
            pulse.write_applications()

            content = f.read()
            self.assertTrue('Strawberry          -> uuid' in content)

    async def test_ignore_prev_sink_input(self):
        results = []
        renderer = self.new_renderer('mp3', results)
        proplist = {'media.role': 'video'}
        with self.assertLogs(level=logging.DEBUG) as m_logs:
            sink_input = SinkInput('source', [Event('new'), Event('change'),
                                        Event('change', proplist=proplist)])
            LibPulse.add_sink_inputs([sink_input])

            async with LibPulse('pa-dlna') as self.pulse.lib_pulse:
                renderer.nullsink = await self.pulse.register(renderer)
                await self.pulse.lib_pulse.pa_context_subscribe(
                                            PA_SUBSCRIPTION_MASK_SINK_INPUT)
                iterator = self.pulse.lib_pulse.get_events_iterator()
                count = 0
                async for event in iterator:
                    await self.pulse.dispatch_event(event)
                    # Do not dispatch the second Event.
                    renderer.previous_idx = 0 if count == 0 else None
                    count += 1
                    await asyncio.sleep(0)

        self.assertTrue(len(results) == 2)
        self.assertTrue(results[0] == ('new', renderer.nullsink.sink,
                                       sink_input))
        self.assertTrue(results[1] == ('change', renderer.nullsink.sink,
                                       sink_input))
        self.assertTrue(sink_input.proplist is proplist)

    async def test_ignore_sound_setting(self):
        results = []
        renderer = self.new_renderer('mp3', results)
        proplist_event = {'media.role': 'event'}
        proplist_video = {'media.role': 'video'}
        with self.assertLogs(level=logging.DEBUG) as m_logs:
            sink_input = SinkInput('source', [Event('new'),
                                    Event('change', proplist=proplist_event),
                                    Event('change', proplist=proplist_video)])
            LibPulse.add_sink_inputs([sink_input])

            async with LibPulse('pa-dlna') as self.pulse.lib_pulse:
                renderer.nullsink = await self.pulse.register(renderer)
                await self.pulse.lib_pulse.pa_context_subscribe(
                                            PA_SUBSCRIPTION_MASK_SINK_INPUT)
                iterator = self.pulse.lib_pulse.get_events_iterator()
                count = 0
                async for event in iterator:
                    await self.pulse.dispatch_event(event)
                    # Do not dispatch the second Event.
                    renderer.previous_idx = 0 if count == 0 else None
                    count += 1
                    await asyncio.sleep(0)

        self.assertTrue(len(results) == 2)
        self.assertTrue(results[0] == ('new', renderer.nullsink.sink,
                                       sink_input))
        self.assertTrue(results[1] == ('change', renderer.nullsink.sink,
                                       sink_input))
        self.assertTrue(sink_input.proplist is proplist_video)

    async def test_connect_raise_once(self):
        with self.assertLogs(level=logging.INFO) as m_logs:
            LibPulse.add_sink_inputs([SinkInput('source', [Event('new')])])
            LibPulse.do_raise_once = True
            await self.pulse.run()

        self.assertTrue(search_in_logs(m_logs.output, 'pulse',
                    re.compile(r'LibPulseStateError()')))
        self.assertTrue(find_in_logs(m_logs.output, 'pulse', 'Close pulse'))

    async def test_disconnected(self):
        with mock.patch.object(self.pulse, 'dispatch_event') as dispatch,\
                self.assertLogs(level=logging.INFO) as m_logs:
            LibPulse.add_sink_inputs([SinkInput('source', [Event('new')])])
            dispatch.side_effect = LibPulseClosedError()
            await self.pulse.run()

        self.assertTrue(search_in_logs(m_logs.output, 'pulse',
            re.compile(r'LibPulseClosedError')))
        self.assertTrue(find_in_logs(m_logs.output, 'pulse', 'Close pulse'))

    async def test_register(self):
        renderer = Renderer(self.control_point, 'audio/mp3')
        with self.assertLogs(level=logging.DEBUG) as m_logs:
            LibPulse.add_sink_inputs([])
            async with LibPulse('pa-dlna') as self.pulse.lib_pulse:
                sink = await self.pulse.register(renderer)
                self.assertTrue(str(self.pulse.lib_pulse.sinks[1]).startswith(
                                                        'DLNATest_mp3-uuid:'))
                await self.pulse.unregister(sink)

        self.assertTrue(search_in_logs(m_logs.output, 'pulse',
                                    re.compile('Load null-sink module'
                                    ' DLNATest_mp3-uuid:.*\n.*description=')))

    async def test_bad_register(self):
        renderer = Renderer(self.control_point, 'audio/mp3')
        with self.assertLogs(level=logging.DEBUG) as m_logs:
            LibPulse.add_sink_inputs([])
            async with LibPulse('pa-dlna') as self.pulse.lib_pulse:
                with mock.patch.object(self.pulse.lib_pulse,
                                       'pa_context_load_module') as load:
                    load.side_effect = [PA_INVALID_INDEX]
                    sink = await self.pulse.register(renderer)
                self.assertTrue(sink is None)

        self.assertTrue(search_in_logs(m_logs.output, 'pulse',
                            re.compile('Failed loading DLNATest_mp3-uuid:')))

    async def test_bad_get_sink_by_module(self):
        renderer = Renderer(self.control_point, 'audio/mp3')
        with self.assertLogs(level=logging.DEBUG) as m_logs:
            LibPulse.add_sink_inputs([])
            async with LibPulse('pa-dlna') as self.pulse.lib_pulse:
                with mock.patch.object(self.pulse.lib_pulse,
                                       'pa_context_load_module') as load:
                    load.side_effect = [999]
                    await self.pulse.register(renderer)

        self.assertTrue(search_in_logs(m_logs.output, 'pulse',
                    re.compile('Failed getting sink of DLNATest_mp3-uuid:')))

    async def test_register_twice(self):
        renderer = Renderer(self.control_point, 'audio/mp3')
        with self.assertLogs(level=logging.DEBUG) as m_logs:
            LibPulse.add_sink_inputs([])
            async with LibPulse('pa-dlna') as self.pulse.lib_pulse:
                with self.assertRaises(ControlPointAbortError) as cm:
                    await self.pulse.register(renderer)
                    await self.pulse.register(renderer)
                self.assertTrue(cm.exception.args[0].startswith(
                            'Two DLNA devices registered with the same name'))

    async def test_remove_event(self):
        results = []
        renderer = self.new_renderer('mp3', results)
        with self.assertLogs(level=logging.DEBUG) as m_logs:
            sink_input = SinkInput('source', [Event('new'), Event('remove')])
            LibPulse.add_sink_inputs([sink_input])

            async with LibPulse('pa-dlna') as self.pulse.lib_pulse:
                renderer.nullsink = await self.pulse.register(renderer)
                await self.pulse.lib_pulse.pa_context_subscribe(
                                            PA_SUBSCRIPTION_MASK_SINK_INPUT)
                iterator = self.pulse.lib_pulse.get_events_iterator()
                async for event in iterator:
                    await self.pulse.dispatch_event(event)
                    await asyncio.sleep(0)

        self.assertTrue(results[0] == ('new', renderer.nullsink.sink,
                                       sink_input))
        self.assertTrue(results[1] == ('remove', None, None))

    async def test_exit_event(self):
        results = []
        mp3_renderer = self.new_renderer('mp3', results)
        mpeg_renderer = self.new_renderer('mpeg', results)
        with self.assertLogs(level=logging.DEBUG) as m_logs:
            sink_input = SinkInput('source', [Event('new'), Event('new')])
            LibPulse.add_sink_inputs([sink_input])

            async with LibPulse('pa-dlna') as self.pulse.lib_pulse:
                mp3_renderer.nullsink = await self.pulse.register(
                                                            mp3_renderer)
                await self.pulse.lib_pulse.pa_context_subscribe(
                                            PA_SUBSCRIPTION_MASK_SINK_INPUT)
                iterator = self.pulse.lib_pulse.get_events_iterator()
                async for event in iterator:
                    await self.pulse.dispatch_event(event)
                    await asyncio.sleep(0)
                    if mpeg_renderer.nullsink is None:
                        mpeg_renderer.nullsink = await self.pulse.register(
                                                                mpeg_renderer)

        self.assertTrue(results[0] == ('new', mp3_renderer.nullsink.sink, sink_input))
        self.assertTrue(results[1] == ('new', mpeg_renderer.nullsink.sink, sink_input))
        self.assertTrue(results[2] == ('exit', None, None))

    def test_not_ignored_when_stream_name_changes(self):
        sink_input = SinkInput('source', [])
        sink_input.proplist = {'media.role': 'music'}
        event = Event('change')
        event.index = sink_input.index

        self.assertFalse(self.pulse.is_ignored_event(sink_input, event))
        sink_input.name = 'source : New Track'
        self.assertFalse(self.pulse.is_ignored_event(sink_input, event))


if __name__ == '__main__':
    unittest.main(verbosity=2)
