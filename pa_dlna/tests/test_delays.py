"""Tests for persisted per-device delays and device commands."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from unittest import mock

from .. import delays, device_cli
from ..init import padlna_main


class Delays(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        patcher = mock.patch.dict(os.environ, {'XDG_STATE_HOME': self.directory.name})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_persistence_and_failed_atomic_replace(self):
        delays.save_delay('uuid:first', 2300)
        delays.save_delay('uuid:second', 0)
        self.assertEqual(delays.load_delays(),
                         {'uuid:first': 2300, 'uuid:second': 0})
        with mock.patch.object(delays.os, 'replace', side_effect=OSError('disk error')):
            with self.assertRaisesRegex(OSError, 'disk error'):
                delays.save_delay('uuid:first', 2000)
        self.assertEqual(delays.load_delays()['uuid:first'], 2300)
        self.assertEqual(sorted(path.name for path in delays.state_path().parent.iterdir()),
                         ['.reported-delays.lock', 'reported-delays.json'])

    def test_invalid_or_corrupt_state_does_not_get_overwritten(self):
        for value in (-1, True, 2**63):
            with self.subTest(value=value), self.assertRaises(ValueError):
                delays.save_delay('uuid:first', value)
        with self.assertRaises(ValueError):
            delays.save_delay('not-a-udn', 50)
        delays.state_path().parent.mkdir(parents=True)
        delays.state_path().write_text('{"uuid:first": -1}', encoding='utf-8')
        with self.assertRaises(ValueError):
            delays.save_delay('uuid:second', 50)
        self.assertEqual(delays.state_path().read_text(encoding='utf-8'),
                         '{"uuid:first": -1}')

    def test_cli_saves_without_starting_control_point(self):
        clazz = mock.MagicMock()
        clazz.__name__ = 'AVControlPoint'
        with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as result:
            padlna_main(clazz, 'test', argv=['pa-dlna', '--set-delay',
                                            'uuid:first', '2300'])
        self.assertEqual(result.exception.code, 0)
        clazz.assert_not_called()
        self.assertEqual(delays.load_delays(), {'uuid:first': 2300})

    def test_cli_clears_only_the_requested_saved_delay(self):
        delays.save_delay('uuid:first', 0)
        delays.save_delay('uuid:second', 2300)
        clazz = mock.MagicMock()
        clazz.__name__ = 'AVControlPoint'
        with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as result:
            padlna_main(clazz, 'test', argv=['pa-dlna', '--clear-delay',
                                            'uuid:first'])
        self.assertEqual(result.exception.code, 0)
        clazz.assert_not_called()
        self.assertEqual(delays.load_delays(), {'uuid:second': 2300})

    def test_server_loads_saved_device_delays_on_startup(self):
        delays.save_delay('uuid:first', 2300)
        clazz = mock.MagicMock()
        clazz.__name__ = 'AVControlPoint'
        clazz.return_value.run_control_point = mock.AsyncMock(return_value=0)
        with mock.patch('pa_dlna.init.UserConfig') as config, \
                self.assertRaises(SystemExit) as result:
            padlna_main(clazz, 'test', argv=['pa-dlna'])
        self.assertEqual(result.exception.code, 0)
        self.assertEqual(config.return_value.reported_delays, {'uuid:first': 2300})
        self.assertIs(clazz.call_args.kwargs['config'], config.return_value)

    def test_cli_rejects_bad_delay(self):
        with redirect_stderr(io.StringIO()) as error:
            result = device_cli.run_command({'set_delay': ['uuid:first', '-1']})
        self.assertEqual(result, 1)
        self.assertIn('Delay must be', error.getvalue())
        self.assertFalse(delays.state_path().exists())

    def test_calibration_command_does_not_start_control_point(self):
        clazz = mock.MagicMock()
        clazz.__name__ = 'AVControlPoint'
        with mock.patch('pa_dlna.calibration.calibrate') as calibrate, \
                self.assertRaises(SystemExit) as result:
            padlna_main(clazz, 'test', argv=['pa-dlna', '--calibrate', 'uuid:first'])
        self.assertEqual(result.exception.code, 0)
        calibrate.assert_called_once_with('uuid:first')
        clazz.assert_not_called()

    def test_list_filters_and_prints_candidate_udns(self):
        output = json.dumps([
            {'name': 'receiver-uuid:first', 'description': 'Room'},
            {'name': 'alsa_output.0', 'description': 'Built-in'},
            {'name': 'receiver-uuid:bad name', 'description': 'Bad'},
        ])
        completed = mock.Mock(stdout=output)
        with mock.patch.object(device_cli.subprocess, 'run', return_value=completed), \
                redirect_stdout(io.StringIO()) as result:
            status = device_cli.run_command({'list_devices': True})
        self.assertEqual(status, 0)
        self.assertEqual(result.getvalue(), "uuid:first\t'Room'\n")
