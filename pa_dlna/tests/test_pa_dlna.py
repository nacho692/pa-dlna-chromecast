"""pa_dlna test cases."""

import re
import sys
import asyncio
import signal
import time
import shutil
import logging
import tempfile
from unittest import IsolatedAsyncioTestCase, mock

# Load the tests in the order they are declared.
from . import load_ordered_tests as load_tests

from . import find_in_logs, search_in_logs
from .streams import set_control_point as _set_control_point
from .libpulse import use_libpulse_stubs, LibPulse
from .libpulse import SinkInput as LibPulseSinkInput
from ..init import ControlPointAbortError
from ..encoders import Encoder
from ..upnp.upnp import (UPnPRootDevice, QUEUE_CLOSED, UPnPControlPoint,
                         UPnPSoapFaultError)
from ..upnp.tests import min_python_version
from ..upnp.xml import SoapFault

# Use the patched pulseaudio and pa_dlna modules to avoid importing libpulse
# that is not required for running the test.
with use_libpulse_stubs(['pa_dlna.pulseaudio', 'pa_dlna.pa_dlna']) as modules:
    pulseaudio, pa_dlna = modules

AVControlPoint = pa_dlna.AVControlPoint
Renderer = pa_dlna.Renderer
CastRenderer = pa_dlna.CastRenderer
RenderersList = pa_dlna.RenderersList
CastRenderersList = pa_dlna.CastRenderersList
PROPLIST = { 'application.name': 'Strawberry',
             'media.artist': 'Ziggy Stardust',
             'media.title': 'Amarok',
            }

async def wait_for(awaitable, timeout=2):
    """Work around of the asyncio.wait_for() bug, new in Python 3.9.

    Bug summary: In some cases asyncio.wait_for() does not raise TimeoutError
    although the future has been cancelled after the timeout.
    """

    bug = sys.version_info > (3, 8)
    if bug:
        start = time.monotonic()
    res = await asyncio.wait_for(awaitable, timeout=timeout)
    if bug and time.monotonic() - start >= timeout - 0.1:
        raise asyncio.TimeoutError('*** asyncio.wait_for() BUG:'
                                ' failed to raise TimeoutError')
    return res

def get_control_point(sink_inputs):
    upnp_control_point = UPnPControlPoint(nics=[], msearch_interval=60)
    control_point = AVControlPoint(nics=['lo'], port=8080, clients_uuids=None,
                                   applications=None, systemd=False)
    control_point.upnp_control_point = upnp_control_point

    # LibPulse must be instantiated after the call to the
    # add_sink_inputs() class method.
    LibPulse.add_sink_inputs(sink_inputs)
    control_point.pulse = pulseaudio.Pulse(control_point)
    control_point.pulse.lib_pulse = LibPulse('pa-dlna')
    return upnp_control_point, control_point

def set_control_point(control_point):
    _set_control_point(control_point)
    loop = asyncio.get_running_loop()
    control_point.test_end = loop.create_future()

def set_no_encoder(control_point):
    set_control_point(control_point)
    control_point.config.encoders = {}

class RootDevice(UPnPRootDevice):

    def __init__(self, upnp_control_point, mime_type='audio/mp3',
                                           device_type=True):
        self.mime_type = mime_type
        match = re.match(r'audio/([^;]+)', mime_type)
        name = match.group(1)
        self.modelName = f'RootDevice_{name}'
        self.friendlyName = self.modelName
        self.UDN = pa_dlna.get_udn(name.encode())
        self.udn = self.UDN

        assert device_type in (None, True, False)
        if device_type:
            self.deviceType = f'{pa_dlna.MEDIARENDERER}1'
        elif device_type is False:
            self.deviceType = 'some device type'

        loopback = '127.0.0.1'
        super().__init__(upnp_control_point, self.udn, loopback, loopback,
                         None, 3600)

class Sink:
    pass

class SinkInput:
    def __init__(self, index=0, proplist=None):
        self.index = index
        self.client = 0
        self.proplist = proplist if proplist is not None else PROPLIST.copy()

class PaDlnaTestCase(IsolatedAsyncioTestCase):
    async def run_control_point(self, handle_pulse_event,
                                set_control_point=set_control_point,
                                test_devices=[],
                                has_parec=True):

        _which = shutil.which
        def which(arg):
            if arg == 'parec':
                return True if has_parec else None
            else:
                return _which(arg)

        # When 'test_end' is done, the task running
        # control_point.run_control_point() is cancelled by the Pulse task
        # closing the AVControlPoint instance 'control_point'.
        with mock.patch.object(Renderer,
                               'handle_pulse_event', handle_pulse_event),\
                mock.patch.object(shutil, 'which', which),\
                self.assertLogs(level=logging.DEBUG) as m_logs:

            control_point = AVControlPoint(ip_addresses=[], nics='lo',
                                        port=8080, ttl=2, msearch_interval=60,
                                        msearch_port=0, clients_uuids=None,
                                           applications=None, systemd=False,
                                        test_devices=test_devices)
            set_control_point(control_point)
            LibPulse.add_sink_inputs([])

            try:
                return_code = await wait_for(
                                        control_point.run_control_point())
            except asyncio.TimeoutError:
                logs = ('\n'.join(l for l in m_logs.output if
                                  ':asyncio:' not in l))
                logs = None if not logs else '\n' + logs
                self.fail(f'TimeoutError with logs: {logs}')

        return return_code, m_logs

class DLNAControlPoint(PaDlnaTestCase):
    """The control point test cases."""

    async def test_no_encoder(self):
        async def handle_pulse_event(renderer):
            await asyncio.sleep(0)

        return_code, logs = await self.run_control_point(handle_pulse_event,
                                            test_devices=['audio/mp3'],
                                            set_control_point=set_no_encoder)
        self.assertTrue(isinstance(return_code, RuntimeError))
        self.assertTrue(search_in_logs(logs.output, 'pa-dlna',
                                       re.compile('No encoder is available')))

    async def test_no_parec(self):
        async def handle_pulse_event(renderer):
            await asyncio.sleep(0)

        return_code, logs = await self.run_control_point(handle_pulse_event,
                                                test_devices=['audio/mp3'],
                                                has_parec=False)
        self.assertTrue(isinstance(return_code, RuntimeError))
        self.assertTrue(search_in_logs(logs.output, 'pa-dlna',
                        re.compile("'parec' program cannot be found")))

    @min_python_version((3, 9))
    async def test_cancelled(self):
        async def handle_pulse_event(renderer):
            renderer.control_point.curtask.cancel('foo')
            await asyncio.sleep(0)

        return_code, logs = await self.run_control_point(handle_pulse_event,
                                                test_devices=['audio/mp3'])
        self.assertTrue(return_code == None)
        self.assertTrue(find_in_logs(logs.output, 'pa-dlna',
                                     "Main task got: CancelledError('foo')"))

    @min_python_version((3, 9))
    async def test_exception_renderer_close(self):
        async def handle_pulse_event(renderer):
            renderer.control_point.curtask.cancel('foo')
            await asyncio.sleep(0)

        async def close(self):
            raise OSError('foo')

        with mock.patch.object(Renderer, 'close', close):
            return_code, logs = await self.run_control_point(
                            handle_pulse_event, test_devices=['audio/mp3'])

        self.assertTrue(return_code == None)
        self.assertTrue(find_in_logs(logs.output, 'pa-dlna',
                                     "Main task got: CancelledError('foo')"))
        self.assertTrue(search_in_logs(logs.output, 'pa-dlna',
                    re.compile(r"Got exception closing DLNATest_\S+ - \S+"
                               fr" OSError\('foo'\)")))
        self.assertTrue(search_in_logs(logs.output, 'pa-dlna',
                                       re.compile(r'Close \S+ root device')))

    async def test_abort(self):
        async def handle_pulse_event(renderer):
            await asyncio.sleep(0)  # Avoid infinite loop.

        return_code, logs = await self.run_control_point(handle_pulse_event,
                                test_devices=['audio/mp3', 'audio/mp3'])

        self.assertTrue(type(return_code), ControlPointAbortError)
        self.assertTrue(search_in_logs(logs.output, 'pa-dlna',
                re.compile('Two DLNA devices registered with the same name')))

    @min_python_version((3, 9))
    async def test_SIGINT(self):
        async def handle_pulse_event(renderer):
            signal.raise_signal(signal.SIGINT)
            await asyncio.sleep(0)  # Avoid infinite loop.

        return_code, logs = await self.run_control_point(handle_pulse_event,
                                                test_devices=['audio/mp3'])

        self.assertTrue(return_code == None)
        self.assertTrue(search_in_logs(logs.output, 'pa-dlna',
                                       re.compile('Got SIGINT or SIGTERM')))

class DLNARenderer(PaDlnaTestCase):
    """The renderer test cases using run_control_point()."""

    async def test_register_renderer(self):
        async def handle_pulse_event(renderer):
            renderer.control_point.test_end.set_result(True)
            raise OSError('foo')

        return_code, logs = await self.run_control_point(handle_pulse_event,
                                                test_devices=['audio/mp3'])

        self.assertTrue(return_code is None,
                        msg=f'return_code: {return_code}')
        _logs = '\n'.join(l for l in logs.output if ':ASYNCIO:' not in l)
        self.assertTrue(find_in_logs(logs.output, 'pa-dlna', "OSError('foo')"),
                        msg=_logs)  # Print the logs if the assertion fails.
        self.assertTrue(search_in_logs(logs.output, 'pa-dlna',
                    re.compile("New 'DLNATest_.*' renderer with Mp3Encoder")))

    async def test_unknown_encoder(self):
        async def handle_pulse_event(renderer):
            await asyncio.sleep(0)  # Never reached

        def disable(control_point, root_device, name=None):
            logger = logging.getLogger('foo')
            logger.warning(f'Disable the {name} device permanently')
            control_point.test_end.set_result(True)

        with mock.patch.object(AVControlPoint, 'disable_root_device',
                               disable):
            return_code, logs = await self.run_control_point(
                            handle_pulse_event, test_devices=['audio/foo'])

        self.assertEqual(return_code, None)
        self.assertTrue(search_in_logs(logs.output, 'foo',
                    re.compile('Disable the DLNATest_.* device permanently')))

    async def test_bad_encoder_unload_module(self):
        async def handle_pulse_event(renderer):
            await asyncio.sleep(0)  # Never reached

        def disable(control_point, root_device, name=None):
            # Do not close renderers in AVControlPoint.close().
            control_point.root_devices = {}
            control_point.test_end.set_result(True)

        # Check that the 'module-null-sink' module of a renderer whose encoder
        # is not found, is unloaded.
        with mock.patch.object(AVControlPoint, 'disable_root_device',
                               disable):
            return_code, logs = await self.run_control_point(
                            handle_pulse_event, test_devices=['audio/foo'])

        self.assertEqual(return_code, None)
        self.assertTrue(search_in_logs(logs.output, 'pulse',
                        re.compile('Unload null-sink module DLNATest_foo')))

class PatchGetNotificationTests(IsolatedAsyncioTestCase):
    """Test cases using patch_get_notification()."""

    def setUp(self):
        self.upnp_control_point, self.control_point = get_control_point([])

    async def patch_get_notification(self, notifications=[], alive_count=0):
        async def handle_pulse_event(renderer):
            # Wrapper around Renderer.handle_pulse_event to trigger the
            # 'test_end' future after 'alive_count' calls to this method from
            # new renderers.
            nonlocal handle_pulse_event_called
            handle_pulse_event_called += 1
            if handle_pulse_event_called == alive_count:
                renderer.control_point.test_end.set_result(True)
            await _handle_pulse_event(renderer)

        _handle_pulse_event = Renderer.handle_pulse_event
        handle_pulse_event_called = 0
        set_control_point(self.control_point)

        with mock.patch.object(self.upnp_control_point,
                               'get_notification') as get_notif,\
                mock.patch.object(Renderer, 'soap_action',
                                  pa_dlna.DLNATestDevice.soap_action),\
                mock.patch.object(Renderer, 'handle_pulse_event',
                                  handle_pulse_event),\
                self.assertLogs(level=logging.DEBUG) as m_logs:
            notifications.append(QUEUE_CLOSED)
            get_notif.side_effect = notifications
            await self.control_point.handle_upnp_notifications()
            if alive_count != 0:
                try:
                    await wait_for(self.control_point.test_end)
                except asyncio.TimeoutError:
                    logs = ('\n'.join(l for l in m_logs.output if
                                      ':asyncio:' not in l))
                    logs = None if not logs else '\n' + logs
                    self.fail(f'TimeoutError with logs: {logs}')

        return m_logs

    async def test_alive(self):
        root_device = RootDevice(self.upnp_control_point)
        logs = await self.patch_get_notification([('alive', root_device)],
                                                 alive_count=1)

        self.assertEqual(len(self.control_point.root_devices), 1)
        renderer = list(self.control_point.root_devices.values())[0][0]
        self.assertEqual(renderer.root_device, root_device)
        self.assertTrue(search_in_logs(logs.output, 'pa-dlna',
                re.compile("New 'RootDevice_mp3.*' renderer with Mp3Encoder")))

    async def test_missing_deviceType(self):
        root_device = RootDevice(self.upnp_control_point, device_type=None)
        logs = await self.patch_get_notification([('alive', root_device)],
                                                 alive_count=0)

        self.assertEqual(len(self.control_point.root_devices), 0)
        self.assertTrue(search_in_logs(logs.output, 'pa-dlna',
                re.compile('missing deviceType')))
        self.assertTrue(search_in_logs(logs.output, 'upnp',
                re.compile('Disable the UPnPRootDevice .* permanently')))

    async def test_not_MediaRenderer(self):
        root_device = RootDevice(self.upnp_control_point, device_type=False)
        logs = await self.patch_get_notification([('alive', root_device)],
                                                 alive_count=0)

        self.assertEqual(len(self.control_point.root_devices), 0)
        self.assertTrue(search_in_logs(logs.output, 'pa-dlna',
                re.compile('no MediaRenderer')))
        self.assertTrue(search_in_logs(logs.output, 'upnp',
                re.compile('Disable the UPnPRootDevice .* permanently')))

    async def test_byebye(self):
        root_device = RootDevice(self.upnp_control_point)
        mpeg_root_device = RootDevice(self.upnp_control_point,
                                      mime_type='audio/mpeg')

        # Using two 'byebye' notifications to emulate the behavior of the root
        # device that sends one after having been closed by Renderer.close().
        logs = await self.patch_get_notification([('alive', root_device),
                                                  ('byebye', root_device),
                                                  ('byebye', root_device),
                                                  ('alive', mpeg_root_device)
                                                  ],
                                                 alive_count=2)

        self.assertEqual(len(self.control_point.root_devices), 1)
        self.assertTrue(search_in_logs(logs.output, 'pa-dlna',
                re.compile("Got 'byebye' notification")))
        self.assertTrue(search_in_logs(logs.output, 'pa-dlna',
                re.compile(r"Closing 'RootDevice_mp3 - \S+'")))
        self.assertTrue(search_in_logs(logs.output, 'pulse',
                re.compile('Unload null-sink module RootDevice_mp3')))

    async def test_disabled_root_device(self):
        root_device = RootDevice(self.upnp_control_point)
        mpeg_root_device = RootDevice(self.upnp_control_point,
                                      mime_type='audio/mpeg')

        # Capture the logs (and ignore them) to avoid them being printed on
        # stderr.
        with self.assertLogs(level=logging.DEBUG) as m_logs:
            self.control_point.disable_root_device(root_device)

        logs = await self.patch_get_notification([('alive', root_device),
                                                  ('alive', mpeg_root_device)
                                                  ],
                                                 alive_count=1)

        self.assertEqual(len(self.control_point.root_devices), 1)
        self.assertTrue(search_in_logs(logs.output, 'pa-dlna',
                                re.compile('Ignore disabled UPnPRootDevice')))


class CastNotificationTests(IsolatedAsyncioTestCase):
    class CastRootDevice:
        source = 'chromecast'

        def __init__(self):
            self.modelName = 'Chromecast'
            self.friendlyName = 'Living room'
            self.UDN = 'uuid:cast-device'
            self.udn = self.UDN
            self.peer_ipaddress = '127.0.0.1'
            self.local_ipaddress = '127.0.0.1'
            self.closed = False

        def close(self):
            self.closed = True

        def __str__(self):
            return "CastRootDevice('Living room')"

    class CastProvider:
        def __init__(self, notifications, disabled=False):
            self.notifications = list(notifications)
            self.disabled = disabled

        async def get_notification(self):
            return self.notifications.pop(0)

        def is_disabled(self, root_device):
            return self.disabled

        def disable_root_device(self, root_device, name=None):
            root_device.close()

    def setUp(self):
        self.upnp_control_point, self.control_point = get_control_point([])
        _set_control_point(self.control_point)

    async def test_alive_and_byebye(self):
        root_device = self.CastRootDevice()
        notifications = [('alive', root_device),
                         ('byebye', root_device),
                         pa_dlna.QUEUE_CLOSED]
        self.control_point.cast_provider = self.CastProvider(notifications)

        registered = []

        async def register(control_point, renderer):
            registered.append(renderer)

        with mock.patch.object(AVControlPoint, 'register', register),\
                self.assertLogs(level=logging.DEBUG) as logs:
            await self.control_point.handle_cast_notifications()

        self.assertEqual(len(registered), 1)
        self.assertTrue(isinstance(registered[0], CastRenderer))
        self.assertEqual(len(self.control_point.root_devices), 0)
        self.assertTrue(root_device.closed)
        self.assertTrue(search_in_logs(logs.output, 'pa-dlna',
                re.compile("Got 'alive' notification for CastRootDevice")))

    async def test_ignore_disabled(self):
        root_device = self.CastRootDevice()
        notifications = [('alive', root_device),
                         pa_dlna.QUEUE_CLOSED]
        self.control_point.cast_provider = self.CastProvider(notifications,
                                                             disabled=True)

        with self.assertLogs(level=logging.DEBUG) as logs:
            await self.control_point.handle_cast_notifications()

        self.assertEqual(len(self.control_point.root_devices), 0)
        self.assertTrue(search_in_logs(logs.output, 'pa-dlna',
                                re.compile('Ignore disabled CastRootDevice')))


class CastRendererTests(IsolatedAsyncioTestCase):
    def setUp(self):
        upnp_control_point, control_point = get_control_point([])
        _set_control_point(control_point)
        self.control_point = control_point
        self.root_device = RootDevice(upnp_control_point)
        self.root_device.source = 'chromecast'
        self.renderers_list = CastRenderersList(control_point, self.root_device)

    async def test_select_encoder(self):
        renderer = CastRenderer(self.control_point, self.root_device,
                                self.renderers_list)
        self.assertTrue(await renderer.select_encoder(self.root_device.udn))
        self.assertTrue(renderer._encoder_candidates)
        self.assertTrue(renderer.encoder is not None)
        self.assertTrue(renderer.mime_type is not None)

    async def test_load_media_fallback(self):
        renderer = CastRenderer(self.control_point, self.root_device,
                                self.renderers_list)
        self.assertTrue(await renderer.select_encoder(self.root_device.udn))
        if len(renderer._encoder_candidates) < 2:
            self.skipTest('The test requires at least two encoder candidates')

        renderer.set_current_uri()
        metadata = pa_dlna.MetaData('player', 'artist', 'track')
        with mock.patch.object(renderer, '_load_media_once',
                               new_callable=mock.AsyncMock) as load_once:
            load_once.side_effect = [OSError('boom'), None]
            await renderer._load_media(metadata, 'STOPPED',
                                       'SetAVTransportURI')
            self.assertEqual(load_once.call_count, 2)
            self.assertEqual(renderer._encoder_idx, 1)

    async def test_handle_action_no_second_play(self):
        renderer = CastRenderer(self.control_point, self.root_device,
                                self.renderers_list)
        self.assertTrue(await renderer.select_encoder(self.root_device.udn))
        renderer.encoder.soap_minimum_interval = 0

        metadata = pa_dlna.MetaData('player', 'artist', 'track')
        with mock.patch.object(CastRenderer, 'get_transport_state',
                               new_callable=mock.AsyncMock,
                               return_value='STOPPED'),\
                mock.patch.object(CastRenderer, 'set_avtransporturi',
                                  new_callable=mock.AsyncMock) as set_uri,\
                mock.patch.object(CastRenderer, 'play',
                                  new_callable=mock.AsyncMock) as play:
            await renderer.handle_action(metadata)
            set_uri.assert_awaited_once_with(metadata, 'STOPPED')
            play.assert_not_called()

    async def test_load_media_uses_live_stream_with_music_metadata(self):
        class MediaController:
            def __init__(self):
                self.calls = []

            def play_media(self, *args, **kwargs):
                self.calls.append((args, kwargs))

            def block_until_active(self, timeout):
                return

            def play(self):
                return

        renderer = CastRenderer(self.control_point, self.root_device,
                                self.renderers_list)
        self.assertTrue(await renderer.select_encoder(self.root_device.udn))
        renderer.set_current_uri()
        metadata = pa_dlna.MetaData('player', 'artist', 'track')
        media_controller = MediaController()

        with mock.patch.object(renderer, '_media_controller',
                               new_callable=mock.AsyncMock,
                               return_value=media_controller):
            await renderer._load_media_once(metadata)

        self.assertEqual(len(media_controller.calls), 1)
        _, kwargs = media_controller.calls[0]
        self.assertEqual(kwargs.get('stream_type'), 'LIVE')
        self.assertTrue('metadata' in kwargs)
        self.assertEqual(kwargs['metadata'].get('metadataType'), 3)
        self.assertEqual(kwargs['metadata'].get('title'), 'track')
        self.assertEqual(kwargs['metadata'].get('artist'), 'artist')
        self.assertEqual(kwargs['metadata'].get('albumName'), 'player')

    async def test_load_media_switches_to_default_media_receiver(self):
        class MediaController:
            supporting_app_id = 'CC1AD845'

            def __init__(self):
                self.calls = []

            def play_media(self, *args, **kwargs):
                self.calls.append((args, kwargs))

            def block_until_active(self, timeout):
                return

        class Cast:
            class Status:
                app_id = '233637DE'

            def __init__(self):
                self.status = self.Status()
                self.media_controller = MediaController()
                self.start_calls = []

            def start_app(self, app_id, force_launch=False, timeout=10):
                self.start_calls.append((app_id, force_launch, timeout))

        class CastProvider:
            def __init__(self, cast):
                self.cast = cast

            async def get_chromecast(self, root_device):
                root_device.cast = self.cast
                return self.cast

        renderer = CastRenderer(self.control_point, self.root_device,
                                self.renderers_list)
        self.assertTrue(await renderer.select_encoder(self.root_device.udn))
        renderer.set_current_uri()
        metadata = pa_dlna.MetaData('player', 'artist', 'track')
        cast = Cast()
        self.control_point.cast_provider = CastProvider(cast)

        await renderer._load_media_once(metadata)

        self.assertEqual(len(cast.start_calls), 1)
        app_id, force_launch, _ = cast.start_calls[0]
        self.assertEqual(app_id, 'CC1AD845')
        self.assertTrue(force_launch)
        self.assertEqual(len(cast.media_controller.calls), 1)

    async def test_load_media_force_launches_even_if_app_matches(self):
        class MediaController:
            supporting_app_id = 'CC1AD845'

            def __init__(self):
                self.calls = []

            def play_media(self, *args, **kwargs):
                self.calls.append((args, kwargs))

            def block_until_active(self, timeout):
                return

        class Cast:
            class Status:
                app_id = 'CC1AD845'

            def __init__(self):
                self.status = self.Status()
                self.media_controller = MediaController()
                self.start_calls = []

            def start_app(self, app_id, force_launch=False, timeout=10):
                self.start_calls.append((app_id, force_launch, timeout))

        class CastProvider:
            def __init__(self, cast):
                self.cast = cast

            async def get_chromecast(self, root_device):
                root_device.cast = self.cast
                return self.cast

        renderer = CastRenderer(self.control_point, self.root_device,
                                self.renderers_list)
        self.assertTrue(await renderer.select_encoder(self.root_device.udn))
        renderer.set_current_uri()
        metadata = pa_dlna.MetaData('player', 'artist', 'track')
        cast = Cast()
        self.control_point.cast_provider = CastProvider(cast)

        await renderer._load_media_once(metadata)

        self.assertEqual(len(cast.start_calls), 1)
        app_id, force_launch, _ = cast.start_calls[0]
        self.assertEqual(app_id, 'CC1AD845')
        self.assertTrue(force_launch)
        self.assertEqual(len(cast.media_controller.calls), 1)

    async def test_load_media_omits_thumb_even_when_artwork_is_available(self):
        class MediaController:
            def __init__(self):
                self.calls = []

            def play_media(self, *args, **kwargs):
                self.calls.append((args, kwargs))

            def block_until_active(self, timeout):
                return

        renderer = CastRenderer(self.control_point, self.root_device,
                                self.renderers_list)
        self.assertTrue(await renderer.select_encoder(self.root_device.udn))
        renderer.set_current_uri()
        renderer.current_art_uri = 'http://example.org/cover.jpg'
        metadata = pa_dlna.MetaData('player', 'artist', 'track')
        media_controller = MediaController()

        with mock.patch.object(renderer, '_media_controller',
                               new_callable=mock.AsyncMock,
                               return_value=media_controller):
            await renderer._load_media_once(metadata)

        self.assertEqual(len(media_controller.calls), 1)
        _, kwargs = media_controller.calls[0]
        self.assertTrue('thumb' not in kwargs['metadata'])
        self.assertTrue('images' not in kwargs['metadata'])


class PulseEventContext:
    """The context set before running handle_pulse_event() tests.

    The context is made of 'renderer', 'sink' and 'sink_input'.
    'sink' and 'sink_input' are either both None or both not None.
    """

    def __init__(self,
                 sink=None,
                 prev_sink_input_index = None,
                 sink_input_index=None,
                 sink_input_proplist=None,
                 clients_uuids=None,
                 applications={}):

        assert ((sink is None and sink_input_index is None) or
                (sink is not None and sink_input_index is not None))

        # Build the renderer.
        upnp_control_point = UPnPControlPoint(nics=[], msearch_interval=60)
        control_point = AVControlPoint(clients_uuids=clients_uuids,
                                    applications=applications, systemd=False)
        control_point.pulse = pulseaudio.Pulse(control_point)
        LibPulse.add_sink_inputs([])
        control_point.pulse.lib_pulse = LibPulse('pa-dlna')
        control_point.upnp_control_point = upnp_control_point
        _set_control_point(control_point)

        root_device = RootDevice(upnp_control_point)
        renderers_list = RenderersList(control_point, root_device)

        # Note that self.renderer is not appended to renderers_list as this is
        # not needed.
        self.renderer = Renderer(control_point, root_device, renderers_list)

        # Set the value of Renderer.nullsink.
        prev_sink = Sink()
        nullsink = pulseaudio.NullSink(prev_sink)
        if prev_sink_input_index is not None:
            nullsink.sink_input = SinkInput(prev_sink_input_index)
        self.renderer.nullsink = nullsink

        # Build the sink.
        self.sink = sink

        # Build the sink_input.
        self.sink_input = (SinkInput(sink_input_index, sink_input_proplist) if
                           sink_input_index is not None else None)

class PatchSoapActionTests(IsolatedAsyncioTestCase):
    """Test cases using patch_soap_action()."""

    @staticmethod
    async def select_encoder(ctx):
        if ctx.renderer.encoder is None:
            await ctx.renderer.select_encoder(ctx.renderer.root_device.udn)
        else:
            ctx.renderer.encoder.soap_minimum_interval = 0

    async def patch_soap_action(self, event, ctx, transport_state='STOPPED',
                                track_metadata=True,
                                timeout=0,
                                soap_minimum_interval=None):
        async def soap_action(renderer, serviceId, action, args={}):
            if action == 'GetProtocolInfo':
                return {'Source': None,
                        'Sink': 'http-get:*:audio/mp3:*'
                        }
            elif action == 'GetTransportInfo':
                return {'CurrentTransportState': transport_state}
            else:
                result.append((serviceId, action, args))

        result = []
        with mock.patch.object(Renderer, 'soap_action', soap_action),\
                self.assertLogs(level=logging.DEBUG) as m_logs:
            # Select the encoder: Renderer.sink_input_meta() needs
            # to read the Renderer.encoder.track_metadata attribute.
            await self.select_encoder(ctx)
            renderer = ctx.renderer
            renderer.encoder.track_metadata = track_metadata
            if soap_minimum_interval is not None:
                renderer.encoder.soap_minimum_interval = soap_minimum_interval
                renderer.soap_spacer.next_soap_at = (time.monotonic() +
                                                     soap_minimum_interval)

            renderer.pulse_queue.put_nowait((event, ctx.sink,
                                                 ctx.sink_input))
            await renderer.handle_pulse_event()

            # Sleep to get the last 'Stop' SOAP action.
            if timeout:
                await asyncio.sleep(timeout)

        return result, m_logs

    @staticmethod
    def set_renderer_to_run(sink_input_name):
        # Test that streaming starts when pa-dlna is started while the track
        # is already playing.
        sink_input = LibPulseSinkInput(sink_input_name, [])
        sink_input.proplist = PROPLIST
        upnp_control_point, control_point = get_control_point([sink_input])
        set_control_point(control_point)

        # Ensure that Renderer.run() does not run the loop over calls to
        # handle_pulse_event().
        control_point.test_end.set_result(True)

        root_device = RootDevice(upnp_control_point)
        renderers_list = RenderersList(control_point, root_device)

        # Note that renderer is not appended to renderers_list as this is
        # not needed.
        renderer = Renderer(control_point, root_device, renderers_list)
        renderer.encoder = Encoder()

        return renderer, sink_input

    async def test_remove_event(self):
        index = 999
        ctx = PulseEventContext(prev_sink_input_index=index)
        self.assertEqual(ctx.sink, None)
        self.assertTrue(ctx.renderer.nullsink.sink_input is not None)
        self.assertEqual(ctx.sink_input, None)

        with mock.patch.object(pa_dlna, 'ISSUE_48_TIMER', 0):
            result, logs = await self.patch_soap_action('remove', ctx,
                                                    timeout=0.2,
                                                    transport_state='PLAYING')

        self.assertEqual(len(result), 1)
        self.assertEqual(ctx.renderer.nullsink.sink_input, None)
        self.assertTrue(search_in_logs(logs.output, 'pa-dlna',
            re.compile(f"'remove' pulse event .* index {index}")))
        self.assertTrue(search_in_logs(logs.output, 'pa-dlna',
            re.compile(
                "'Closing-Stop' UPnP action .* device prev state: PLAYING")))

    async def test_ignore_remove_event(self):
        index = 999
        ctx = PulseEventContext(prev_sink_input_index=index)
        self.assertEqual(ctx.sink, None)
        self.assertTrue(ctx.renderer.nullsink.sink_input is not None)
        self.assertEqual(ctx.sink_input, None)

        with mock.patch.object(pa_dlna, 'ISSUE_48_TIMER', 0.01),\
                self.assertLogs(level=logging.DEBUG) as m_logs:
            result, logs = await self.patch_soap_action('remove', ctx,
                                                    transport_state='PLAYING')
            ctx.renderer.nullsink.sink_input.index = 1000
            await asyncio.sleep(0.5)

        logs = logs.output + m_logs.output
        self.assertEqual(len(result), 0)
        self.assertTrue(search_in_logs(logs, 'pa-dlna',
            re.compile(f"'remove' pulse event .* index {index}")))
        self.assertTrue(search_in_logs(logs, 'pa-dlna',
            re.compile(
                "'remove ignored' .* index 1000")))

    async def test_remove_keeps_stream_when_another_input_remains(self):
        ctx = PulseEventContext(prev_sink_input_index=999)
        ctx.renderer.nullsink.sink.index = 123
        other = SinkInput(1)
        other.sink = 123
        other.client = mock.Mock(proplist={})
        ctx.renderer.control_point.pulse.lib_pulse.sink_inputs.append(other)
        with mock.patch.object(pa_dlna, 'ISSUE_48_TIMER', 0):
            result, _ = await self.patch_soap_action(
                'remove', ctx, timeout=0.1, transport_state='PLAYING')
        self.assertIs(ctx.renderer.nullsink.sink_input, other)
        self.assertEqual(result, [])

    async def test_remove_restarts_stopped_receiver_for_remaining_input(self):
        ctx = PulseEventContext(prev_sink_input_index=999)
        ctx.renderer.nullsink.sink.index = 123
        other = SinkInput(1)
        other.sink = 123
        other.client = mock.Mock(proplist={})
        ctx.renderer.control_point.pulse.lib_pulse.sink_inputs.append(other)
        with mock.patch.object(pa_dlna, 'ISSUE_48_TIMER', 0):
            result, _ = await self.patch_soap_action(
                'remove', ctx, timeout=0.1, transport_state='STOPPED',
                soap_minimum_interval=0)
        self.assertIs(ctx.renderer.nullsink.sink_input, other)
        self.assertEqual([action for _, action, _ in result],
                         ['SetAVTransportURI', 'Play'])

    async def test_remove_ignores_notification_only_input(self):
        ctx = PulseEventContext(prev_sink_input_index=999)
        ctx.renderer.nullsink.sink.index = 123
        notification = SinkInput(1, {'media.role': 'event'})
        notification.sink = 123
        ctx.renderer.control_point.pulse.lib_pulse.sink_inputs.append(notification)
        with mock.patch.object(pa_dlna, 'ISSUE_48_TIMER', 0):
            result, _ = await self.patch_soap_action(
                'remove', ctx, timeout=0.1, transport_state='PLAYING')
        self.assertIsNone(ctx.renderer.nullsink.sink_input)
        self.assertEqual([action for _, action, _ in result], ['Stop'])

    async def test_remove_does_not_stop_a_new_input_during_lookup(self):
        ctx = PulseEventContext(prev_sink_input_index=999)
        new_input = SinkInput(2)

        async def lookup(renderer, exclude_index=None):
            renderer.nullsink.sink_input = new_input
            return None

        with mock.patch.object(pa_dlna, 'ISSUE_48_TIMER', 0), \
                mock.patch.object(ctx.renderer.control_point.pulse,
                                  'get_sink_input', side_effect=lookup):
            result, _ = await self.patch_soap_action(
                'remove', ctx, timeout=0.1, transport_state='PLAYING')
        self.assertIs(ctx.renderer.nullsink.sink_input, new_input)
        self.assertEqual(result, [])

    async def test_remove_does_not_restart_old_input_after_state_query(self):
        ctx = PulseEventContext(prev_sink_input_index=999)
        ctx.renderer.nullsink.sink.index = 123
        other = SinkInput(1)
        other.sink = 123
        ctx.renderer.control_point.pulse.lib_pulse.sink_inputs.append(other)
        new_input = SinkInput(2)
        calls = 0

        async def state():
            nonlocal calls
            calls += 1
            if calls == 2:
                ctx.renderer.nullsink.sink_input = new_input
            return 'STOPPED'

        with mock.patch.object(pa_dlna, 'ISSUE_48_TIMER', 0), \
                mock.patch.object(ctx.renderer, 'get_transport_state',
                                  side_effect=state):
            result, _ = await self.patch_soap_action(
                'remove', ctx, timeout=0.1, transport_state='STOPPED',
                soap_minimum_interval=0)
        self.assertIs(ctx.renderer.nullsink.sink_input, new_input)
        self.assertEqual(result, [])

    async def test_remove_clears_stale_input_when_receiver_already_stopped(self):
        ctx = PulseEventContext(prev_sink_input_index=999)
        with mock.patch.object(pa_dlna, 'ISSUE_48_TIMER', 0):
            result, _ = await self.patch_soap_action(
                'remove', ctx, timeout=0.1, transport_state='STOPPED')
        self.assertIsNone(ctx.renderer.nullsink.sink_input)
        self.assertEqual(result, [])

    async def test_exit_metadata(self):
        ctx = PulseEventContext(prev_sink_input_index=0)
        self.assertEqual(ctx.sink, None)
        self.assertTrue(ctx.renderer.nullsink.sink_input is not None)
        self.assertEqual(ctx.sink_input, None)

        with mock.patch.object(pa_dlna, 'ISSUE_48_TIMER', 0):
            await self.patch_soap_action('exit', ctx,
                                                timeout=0.2,
                                                transport_state='PLAYING')
        self.assertTrue(ctx.renderer.exit_metadata is not None)

        ctx.sink = Sink()
        ctx.sink_input = SinkInput(1)
        result, logs = await self.patch_soap_action('change', ctx)

        self.assertEqual(ctx.renderer.exit_metadata, None)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0][1], 'SetAVTransportURI')
        self.assertEqual(result[1][1], 'Play')

    async def test_first_track(self):
        ctx = PulseEventContext(sink=Sink(), sink_input_index=0)
        self.assertEqual(ctx.renderer.nullsink.sink_input, None)

        await self.patch_soap_action('new', ctx)
        result, logs = await self.patch_soap_action('change', ctx)

        self.assertTrue(ctx.renderer.nullsink.sink is ctx.sink)
        self.assertTrue(ctx.renderer.nullsink.sink_input is ctx.sink_input)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0][1], 'SetAVTransportURI')
        self.assertEqual(result[1][1], 'Play')
        self.assertTrue(search_in_logs(logs.output, 'pa-dlna',
                re.compile(r"MetaData\(.*artist='Ziggy Stardust'")))

    async def test_didl_lite_album_art_uri(self):
        with tempfile.NamedTemporaryFile(suffix='.jpg') as f:
            proplist = PROPLIST.copy()
            proplist['mpris:artUrl'] = f'file://{f.name}'
            ctx = PulseEventContext(sink=Sink(), sink_input_index=0,
                                    sink_input_proplist=proplist)

            await self.patch_soap_action('new', ctx)
            result, logs = await self.patch_soap_action('change', ctx)

            didl_lite = result[0][2]['CurrentURIMetaData']
            port = getattr(ctx.renderer.control_point, 'port', 8080)
            expected_url = (f'http://{ctx.renderer.root_device.local_ipaddress}'
                            f':{port}'
                            f'/artwork/{ctx.renderer.upnp_device.UDN}')
            self.assertIn('<upnp:albumArtURI>', didl_lite)
            self.assertIn(expected_url, didl_lite)

    async def test_clients_uuids(self):
        class Client:
            def __init__(self, proplist):
                self.proplist = proplist
        client = Client(PROPLIST)

        # Add a first entry to the 'clients_uuids' file.
        with tempfile.NamedTemporaryFile() as f:

            ctx = PulseEventContext(sink=Sink(), sink_input_index=0,
                                    clients_uuids=f.name)
            control_point = ctx.renderer.control_point
            ctx.sink_input.client = client
            control_point.pulse.lib_pulse.sink_inputs.append(ctx.sink_input)

            await self.patch_soap_action('new', ctx)
            result, logs = await self.patch_soap_action('change', ctx)

            self.assertEqual(result[0][1], 'SetAVTransportURI')
            self.assertTrue(search_in_logs(logs.output, 'pulse',
                    re.compile("Adding new association 'Strawberry' -> uuid")))
            applications = ctx.renderer.control_point.applications
            self.assertTrue('Strawberry' in applications)
            self.assertTrue(applications['Strawberry'].startswith('uuid:'))

    async def test_next_track(self):
        index = 999
        proplist = PROPLIST.copy()
        proplist['media.title'] = 'Sticky Fingers'
        ctx = PulseEventContext(sink=Sink(),
                                prev_sink_input_index=0,
                                sink_input_index=index,
                                sink_input_proplist=proplist)
        self.assertTrue(ctx.renderer.nullsink.sink_input is not None)

        result, logs = await self.patch_soap_action('change', ctx,
                                                    transport_state='PLAYING')

        self.assertTrue(ctx.renderer.nullsink.sink is ctx.sink)
        self.assertTrue(ctx.renderer.nullsink.sink_input is ctx.sink_input)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0][1], 'SetNextAVTransportURI')
        self.assertTrue(search_in_logs(logs.output, 'pa-dlna',
            re.compile(f'change.* event .* sink-input index {index}')))
        self.assertTrue(search_in_logs(logs.output, 'pa-dlna',
                re.compile(r"MetaData\(.* title='Sticky Fingers'\)")))

    async def test_no_title(self):
        # Test that an empty 'title' is replaced by the 'publisher'.
        ctx = PulseEventContext(sink=Sink(), sink_input_index=0)
        self.assertEqual(ctx.renderer.nullsink.sink_input, None)

        await self.patch_soap_action('new', ctx)
        proplist = PROPLIST.copy()
        application_name = 'foo'
        proplist['application.name'] = application_name
        proplist['media.title'] = ''
        ctx.sink_input.proplist = proplist
        result, logs = await self.patch_soap_action('change', ctx)

        self.assertEqual(len(result), 2)
        self.assertEqual(result[0][1], 'SetAVTransportURI')
        self.assertEqual(result[1][1], 'Play')
        self.assertTrue(search_in_logs(logs.output, 'pa-dlna',
                re.compile(fr"MetaData\(.*, title='{application_name}'\)")))

    async def test_media_name_title_fallback(self):
        proplist = PROPLIST.copy()
        proplist['media.title'] = ''
        proplist['media.name'] = 'Wonderwall'
        ctx = PulseEventContext(sink=Sink(), sink_input_index=0,
                                sink_input_proplist=proplist)
        ctx.renderer.encoder = Encoder()

        metadata = ctx.renderer.sink_input_meta(ctx.sink_input)
        self.assertEqual(metadata.title, 'Wonderwall')

    async def test_stream_name_title_fallback(self):
        proplist = {'application.name': 'supersonic'}
        ctx = PulseEventContext(sink=Sink(), sink_input_index=0,
                                sink_input_proplist=proplist)
        ctx.renderer.encoder = Encoder()
        ctx.sink_input.name = 'supersonic : Wonderwall - mpv on'

        metadata = ctx.renderer.sink_input_meta(ctx.sink_input)
        self.assertEqual(metadata.title, 'Wonderwall - mpv on')

    async def test_next_track_media_name(self):
        index = 999
        proplist = PROPLIST.copy()
        del proplist['media.title']
        proplist['media.name'] = 'Sticky Fingers'
        ctx = PulseEventContext(sink=Sink(),
                                prev_sink_input_index=0,
                                sink_input_index=index,
                                sink_input_proplist=proplist)
        self.assertTrue(ctx.renderer.nullsink.sink_input is not None)

        result, logs = await self.patch_soap_action('change', ctx,
                                                    transport_state='PLAYING')

        self.assertTrue(ctx.renderer.nullsink.sink is ctx.sink)
        self.assertTrue(ctx.renderer.nullsink.sink_input is ctx.sink_input)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0][1], 'SetNextAVTransportURI')
        self.assertTrue(search_in_logs(logs.output, 'pa-dlna',
            re.compile(f'change.* event .* sink-input index {index}')))
        self.assertTrue(search_in_logs(logs.output, 'pa-dlna',
                re.compile(r"MetaData\(.* title='Sticky Fingers'\)")))

    async def test_no_track_metadata(self):
        # Ignore change event when:
        #   - not new_session
        #   - renderer.encoder.track_metadata is false
        ctx = PulseEventContext(sink=Sink(),
                                prev_sink_input_index=0,
                                sink_input_index=1)
        self.assertTrue(ctx.renderer.nullsink.sink_input is not None)

        # A dummy 'change' event to select the encoder.
        await self.patch_soap_action('change', ctx, transport_state='PLAYING')


        ctx.renderer.encoder.track_metadata = False
        sink_input_meta = ctx.renderer.sink_input_meta
        proplist = PROPLIST.copy()
        proplist['media.title'] = 'Sticky Fingers'
        ctx.renderer.nullsink.sink_input.proplist = proplist

        # See the comment in the code.
        self.assertTrue(sink_input_meta(ctx.sink_input) ==
                   sink_input_meta(ctx.renderer.nullsink.sink_input))
        result, logs = await self.patch_soap_action('change', ctx,
                                                    transport_state='PLAYING')
        self.assertEqual(len(result), 0)

    async def test_change_same_metadata(self):
        # Ignore change event when:
        #   - not new_session
        #   - no change in metadata
        ctx = PulseEventContext(sink=Sink(),
                                prev_sink_input_index=0,
                                sink_input_index=1)
        self.assertTrue(ctx.renderer.nullsink.sink_input is not None)

        result, logs = await self.patch_soap_action('change', ctx,
                                                    transport_state='PLAYING')

        self.assertEqual(len(result), 0)

    async def test_new_input_with_same_metadata_restarts_stopped_stream(self):
        ctx = PulseEventContext(sink=Sink(), prev_sink_input_index=0,
                                sink_input_index=1)
        result, _ = await self.patch_soap_action('new', ctx,
                                                 transport_state='STOPPED')
        self.assertEqual([action for _, action, _ in result],
                         ['SetAVTransportURI', 'Play'])

    async def test_new_session_max_delay(self):
        # Test that after Renderer.new_pulse_session is set to True, if the
        # second event is missing, the first event event is pushed again by
        # the 'new_session_max_delay' task.
        async def soap_action(renderer, serviceId, action, args={}):
            if action == 'GetProtocolInfo':
                return {'Source': None,
                        'Sink': 'http-get:*:audio/mp3:*'
                        }
            elif action == 'GetTransportInfo':
                return {'CurrentTransportState': 'STOPPED'}
            else:
                result.append((serviceId, action, args))

        ctx = PulseEventContext(sink=Sink(), sink_input_index=0)
        self.assertEqual(ctx.renderer.nullsink.sink_input, None)

        with mock.patch.object(pa_dlna, 'NEW_SESSION_MAX_DELAY', 0) as delay:
            await self.patch_soap_action('new', ctx)
            self.assertTrue(ctx.renderer.new_pulse_session)
            await asyncio.sleep(0)

            # Handle the event pushed by the 'new_session_max_delay' task.
            result = []
            with mock.patch.object(Renderer, 'soap_action', soap_action),\
                    self.assertLogs(level=logging.DEBUG) as logs:
                await ctx.renderer.handle_pulse_event()

        self.assertEqual(len(result), 2)
        self.assertEqual(result[0][1], 'SetAVTransportURI')
        self.assertEqual(result[1][1], 'Play')
        self.assertTrue(search_in_logs(logs.output, 'pa-dlna',
                re.compile(r"MetaData\(.*artist='Ziggy Stardust'")))

    async def test_soap_minimum_interval(self):
        ctx = PulseEventContext(sink=Sink(), sink_input_index=0)

        with mock.patch.object(asyncio, 'sleep') as sleep:
            await self.patch_soap_action('new', ctx)
            result, logs = await self.patch_soap_action('change', ctx,
                                                    soap_minimum_interval=5)
        sleep.assert_called_once()

    async def test_soap_fault_ignored(self):
        ctx = PulseEventContext(sink=Sink(), sink_input_index=0)
        self.assertEqual(ctx.renderer.nullsink.sink_input, None)

        with mock.patch.object(Renderer, 'play') as play:
            play.side_effect = UPnPSoapFaultError(SoapFault('701'))
            await self.patch_soap_action('new', ctx)
            result, logs = await self.patch_soap_action('change', ctx)

        play.assert_called_once()
        self.assertTrue(search_in_logs(logs.output, 'pa-dlna',
            re.compile("Ignoring SOAP error 'Transition not available'")))

    async def test_soap_fault_renderer(self):
        renderer, _ = self.set_renderer_to_run('some renderer')

        with mock.patch.object(Renderer, 'select_encoder') as select_encoder,\
                self.assertLogs(level=logging.DEBUG) as m_logs:
            renderer.upnp_device._closed = True
            select_encoder.return_value = True
            await renderer.pulse_register()
            await renderer.run()

        self.assertTrue(search_in_logs(m_logs.output, 'pa-dlna',
            re.compile(fr"UPnPSoapFaultError.'UPnPRootDevice is closed'")))

    async def test_start_streaming(self):
        sink_input_name = 'Orcas Ibericas'
        renderer, sink_input = self.set_renderer_to_run(sink_input_name)

        with mock.patch.object(Renderer, 'handle_action') as handle_action,\
                mock.patch.object(Renderer,
                                  'select_encoder') as select_encoder,\
                self.assertLogs(level=logging.DEBUG) as m_logs:
            select_encoder.return_value = True
            await renderer.pulse_register()
            await renderer.run()
            handle_action.assert_called_once_with(
                                        renderer.sink_input_meta(sink_input))

        self.assertTrue(search_in_logs(m_logs.output, 'pa-dlna',
                                re.compile(f"Streaming '{sink_input_name}'")))
