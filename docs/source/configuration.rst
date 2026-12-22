.. _configuration:

Configuration
=============

The configuration is defined by the :ref:`default_config` [#]_ overriden by the
:ref:`user_configuration` file if it exists. It is used in the following two
stages of the ``pa-dlna`` process:

    - The selection of the encoder and audio mime-type.
    - The forwarding of an audio stream.

Encoder selection
-----------------

``pa-dlna`` fetches the DLNA device supported mime-types using the
``GetProtocolInfo`` UPnP command [#]_ and selects the first encoder/mime-type in
the configured ``selection`` option that matches an item of the list returned by
``GetProtocolInfo``.

If not already existing, an HTTP server is then started that answers requests on
the local IP address where the DLNA device has been discovered.

.. _`streaming`:

Streaming
---------

When PulseAudio (actually libpulse) notifies ``pa-dlna`` of the existence of a
new stream from a source to the DLNA sink, it sends a ``SetAVTransportURI`` or
``SetNextAVTransportURI`` [#]_ UPnP SOAP [#]_ action to the device. This command
holds:

    - The stream metadata.
    - The selected mime-type.
    - The URL to be used by the device to fetch the stream by initiating an HTTP
      GET for this URL.

Upon responding to the HTTP GET request ``pa-dlna`` forks the ``parec`` process
and the selected encoder process [#]_ using the configured options. The output
of the ``parec`` process is piped to the encoder process, the output of the
encoder process is written to the HTTP socket.

It is possible to test an encoder configuration without using a DLNA
device with the help of the ffplay program from the ffmpeg suite and a tool that
retrieves HTTP files such as curl or wget. Here is an example with the
``L16Encoder``:

    - Set the L16Encoder at the highest priority in the pa-dlna.conf file.
    - Run pa-dlna with the ``test-devices`` command line option [#]_::

        $ pa-dlna --test-devices audio/L16\;rate=44100\;channels=2
    - Start a music player application and play some track.
    - Associate this source with the ``DLNATest_L16 - 0ab65`` DLNA sink in
      pavucontrol.
    - Fetch the stream with curl as a file named ``output`` using the URL
      printed by the logs [#]_::

        $ curl http://127.0.0.1:8080/audio-content/uuid:e7fa8886-6d97-a009-b6b6-6b1171b0ab65 -o output

    - Play the ``output`` file with the command::

        $ ffplay -f s16be -ac 2 -ar 44100 output

Encoders configuration
----------------------

The encoders configuration is defined by the :ref:`default_config` that may be
overriden by the user's ``pa-dlna.conf`` file.

The ``pa-dlna.conf`` file also allows the specification of the encoder and its
options for a given DLNA device with a section named [EncoderName.UDN]. In this
case the selection of the encoder using the ``selection`` option is by-passed
and EncoderName is the selected encoder. UDN is the udn [#]_ of the device as
printed by the logs or by the ``upnp-cmd`` command line tool.

The default configuration is structured as an `INI file`_, more precisely as
text that may be parsed by the `configparser`_ Python module. The user's
configuration file is also an INI file and obeys the same rules as the default
configuration:

    * A section is either [DEFAULT], [EncoderName] or [EncoderName.UDN]. The
      options defined in the [DEFAULT] section apply to all the other sections
      and are overriden when also defined in the [EncoderName] or
      [EncoderName.UDN] sections. There is an exception with the ``selection``
      option that is only meaningful in a [DEFAULT] section and ignored in all
      the other sections.
    * The ``selection`` option is an ordered comma separated list of
      encoders. This list is used to select the first encoder matching one of
      the mime-types supported by a discovered DLNA device when there is no
      specific [EncoderName.UDN] configuration for the given device.
    * The options defined in the user's ``pa-dlna.conf`` file override the
      options of the default configuration.
    * Section names and options are case sensitive.
    * Boolean values are resticted to ``yes`` or ``no``.

.. _user_configuration:

User configuration
------------------

The full path name of the  user's ``pa-dlna.conf`` file is determined by
``pa-dlna`` as follows:

    * If the ``XDG_CONFIG_HOME`` environment variable is set, the path name is
      ``$XDG_CONFIG_HOME/pa-dlna/pa-dlna.conf``.
    * Otherwise the path name is ``$HOME/.config/pa-dlna/pa-dlna.conf``.

When ``pa-dlna.conf`` is not found, the program uses the default configuration.
Otherwise it uses the default configuration with its options overriden by the
user's configuration and with the added [EncoderName.UDN] sections.

Here is an example of a ``pa-dlna.conf`` file::

    [DEFAULT]
    selection =
        Mp3Encoder,
        FFMpegMp3Encoder,
        FFMpegFlacEncoder,

    [FFMpegFlacEncoder]
    track_metadata = no

    [FFMpegMp3Encoder]
    bitrate = 320

    [FFMpegMp3Encoder.uuid:9ab0c000-f668-11de-9976-00a0de98381a]

In this example:

    * The DLNA device whose udn is ``uuid:9ab0c000-f668-11de-9976-00a0de98381a``
      uses the FFMpegMp3Encoder with the default bitrate.
    * The other devices may use the three encoders of the selection, the
      preferred one being the Mp3Encoder with the default bitrate.
    * The FFMpegMp3Encoder is only used if the Mp3Encoder (the lame encoder) is
      not available and in that case it runs with a bitrate of 320 Kbps.
    * The FFMpegFlacEncoder is used when a DLNA device does not support the
      'audio/mp3' and 'audio/mpeg' mime types and in that case its
      track_metadata option is not set.
    * If a DLNA device does not support the mp3 or the flac mime types, then it
      cannot be used even though the device would support one of the other mime
      types defined in the overriden default configuration.

One can verify what is the actual configuration used by ``pa-dlna`` by running
the program with the ``--dump-internal`` command line option. A Python
dictionary is printed with keys being ``EncoderName`` or ``UDN`` and the values
a dictionary of their options. The ``EncoderName`` keys are ordered according to
the ``selection`` option.

PulseAudio options
------------------

Options used by the ``parec`` and encoder programs (see how those programs are
used in the :ref:`streaming` section):

  *sample_format*
    The default value is ``s16le``.

    The encoders supporting the ``audio/L16`` mime types (i.e. uncompressed
    audio data as defined by `RFC 2586`_) have this option set to ``s16be`` as
    specified by the RFC and it cannot be modified by the user.

    See the Pulseaudio supported `sample formats`_.

  *rate*
    The Pulseaudio sample rate (default: 44100).

  *channels*
    The number of audio channels (default: 2).

  *parec_latency_msec*
    Request this capture latency in milliseconds from ``parec``. The default,
    ``0``, leaves the audio server's default unchanged. A lower value such as
    ``50`` may reduce latency, but can cause interruptions on some systems.
    This does not control buffering by the DLNA device.

  *reported_latency_msec*
    Experimental, PipeWire-only video synchronization. Set this in an
    ``[EncoderName.UDN]`` section to report the measured downstream delay to
    audio applications, for example::

        [L16Encoder.uuid:example]
        reported_latency_msec = 2300

    The default is ``0``, which retains the normal sink. Positive values
    require ``pw-loopback``, ``pw-dump`` and ``pactl`` and create a virtual
    sink and capture source for that device. Applications must honor reported
    latency for video synchronization. Receiver buffering may change with
    device settings, codec or network conditions. This is not supported on
    standalone PulseAudio. Restart pa-dlna to apply changes.

    The device commands below provide an alternative to this encoder-specific
    setting. A saved device delay takes precedence over
    ``reported_latency_msec``, including when the saved delay is ``0``.

Automatic delay
---------------

Automatic measurement is enabled by default for compatible devices. It needs
Linux TCP_INFO, PipeWire with ``pw-loopback``, ``pw-dump``, ``pw-cli`` and
``pactl``, and a UPnP ``GetPositionInfo`` service returning a usable
whole-second position and matching track URI. L16 PCM, MP3 (including VBR),
and AAC-LC ADTS streams are supported. Other codecs and unsupported devices
use the saved device delay, or the encoder-specific delay if none is saved.
The configured encoder selection is not changed.

The fallback delay is applied at startup; without a saved or configured delay
it is 0 ms. An early provisional estimate may be applied, then refined over
ten seconds. A rolling ten-second window is reassessed approximately every
second during playback. Later estimates use exponential smoothing (30% new
estimate), and reported latency changes only when the rounded smoothed value
differs from the currently applied value by at least 50 ms. The first full
estimate is not smoothed against an earlier estimate. A playback-clock reset
requires a fresh window.

A transient failure keeps the previous estimate; if no valid measurement or
update is available for 60 seconds of active playback, the fallback is restored
and checks continue. Failure time is retained across streams but does not
include idle time, and is cleared by a successful measurement. Failed receiver
queries are retried about once per second; failed latency updates are retried
at most every five seconds. The saved calibration is never modified.
If the audio system cannot report the fallback delay, streaming continues with
the normal sink and a warning.

Use ``--no-auto-delay`` to disable automatic measurement. A saved delay of
``0`` also disables automatic measurement for that device. To remove a saved
delay (including zero) and re-enable automatic measurement for that device::

    pa-dlna --clear-delay uuid:example

Restart pa-dlna for the change to take effect. An encoder-specific delay, if
configured, then becomes the fallback. The legacy
``--experimental-auto-delay uuid:example`` option limits measurement to that
device; unlike the earlier trial it now uses the saved fallback.

The estimate assumes that the receiver clock corresponds to the PCM stream.
It does not directly measure sound at the speakers or all local buffering,
and may be inaccurate. Live latency updates depend on the application honoring
PipeWire latency changes. This option is experimental and may cause worse
audio/video synchronization than acoustic calibration.

Device delay commands
---------------------

With the server running, list candidate device sinks and their full UDNs::

    pa-dlna --list-devices

The list is based on sink names and can include unrelated sinks with matching
names. Device sinks must have been discovered and remain available. To save a
delay manually, including for a currently offline device::

    pa-dlna --set-delay uuid:example 2300

An integer value of ``0`` disables the reported delay and automatic measurement
for that device. The
saved values are stored separately from encoder configuration, in
``$XDG_STATE_HOME/pa-dlna/reported-delays.json`` or, when ``XDG_STATE_HOME``
is unset, ``~/.local/state/pa-dlna/reported-delays.json``. They do not select
an encoder. Restart pa-dlna for changes to take effect; the commands do not
restart it or change the live audio graph.

On PipeWire, a microphone can be used to estimate the delay::

    pa-dlna --calibrate uuid:example

This requires ``pactl``, ``pw-record``, ``pw-play``, ``pw-link`` and
``pw-dump``. Select an unmuted default microphone, stop applications using
the target sink, place the microphone near the listening position, and use a
quiet room. The command asks before playing a test signal and recording the
microphone, then asks again before saving. Recording is local, held in memory
only, and the command does not unmute the microphone. The signal is generated
at a low digital level, but can still be loud if the receiver volume is high;
set the receiver to a safe volume first.

Calibration measures delays up to 10 seconds with 10 ms resolution and
includes microphone/input latency and sound travel time. Its coded tone and
frequency-specific matching help distinguish the signal from background noise.
It rejects weak,
clipped, unstable or ambiguous measurements rather than replacing an existing
setting. It is an estimate, not a guarantee of synchronization, and may need
to be repeated after changing the encoder, receiver settings or network.

Common options
--------------

  *args*
    The ``args`` option is the encoder program's command line. When the ``args``
    option is None, the encoder command line is built from the Pulseaudio
    options and the encoder's specific options.

    As all the other options (except ``sample_format`` in some cases, see above)
    it may be overriden by the user.

  *track_metadata*
    * When ``yes``, each track is streamed in its own HTTP session allowing the
      DLNA device to get each track meta data as described in the :ref:`meta
      data` section.

      This is the default.
    * When ``no``, there is only one HTTP session for all the tracks. Set this
      option to ``no`` when the logs show ERROR entries upon tracks changes.

  *soap_minimum_interval*
    UPnP SOAP actions that start/stop a stream are spread out at
    ``soap_minimum_interval`` seconds to avoid the problem described at `issue
    #16`_. This applies only to the SOAP actions that initiate or stop a stream:
    SetAVTransportURI, SetNextAVTransportURI and Stop.

    The default is 5 seconds.

Encoder specific options
------------------------

Encoder specific options (for example ``bitrate``) are listed in
:ref:`default_config` with their default value. They are used to build the
encoder command line when ``args`` is None.

.. _INI file: https://en.wikipedia.org/wiki/INI_file
.. _configparser:
        https://docs.python.org/3/library/configparser.html#supported-ini-file-structure
.. _RFC 2586:
    https://datatracker.ietf.org/doc/html/rfc2586
.. _sample formats:
    https://www.freedesktop.org/wiki/Software/PulseAudio/Documentation/User/SupportedAudioFormats/
.. _issue #16: https://gitlab.com/xdegaye/pa-dlna/-/issues/16

.. rubric:: Footnotes

.. [#] The default configuration is printed by the command: ```$ pa-dlna
       --dump-default```
.. [#] The ``GetProtocolInfo`` command in the ``ConnectionManager`` service menu
       of the ``upnp-cmd`` command line tool prints this same list.
.. [#] The ``SetNextAVTransportURI`` is used when the ``track_metadata`` option
       is set.
.. [#] Simple Object Access Protocol. A remote-procedure call mechanism based on
       XML that sends commands and receives values over HTTP.
.. [#] Except when the audio/L16 mime type is selected.
.. [#] Note that the ``;`` character must be escaped on the command line or the
       value of the ``--test-devices`` option must be quoted.
.. [#] DLNATest device sink names and URLs are built using the sha1 of the audio
       mime type and therefore are consistent across ``pa-dlna`` sessions.
.. [#] UDN: Unique Device Name. Universally-unique identifier of an UPnP device.
