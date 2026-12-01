# sonos-pc-audio

Play everything your Linux PC is playing on a Sonos or IKEA SYMFONISK speaker.

A single-file Python script with no third-party dependencies: just `python3` and PulseAudio's `parec`.

## How it works

1. `parec` captures the monitor of your default audio output (a live copy of everything the PC is playing) as raw PCM.
2. A small built-in HTTP server wraps that PCM in a WAV header and streams it.
3. The script tells the speaker, over UPnP/SOAP, to play that HTTP URL.

## Requirements

- Linux with PulseAudio, or PipeWire with `pipewire-pulse`
- `pactl` and `parec` (package `pulseaudio-utils` on Debian/Ubuntu)
- Python 3.6 or newer
- A Sonos or SYMFONISK speaker on the same network, able to reach your PC on the chosen port (8099 by default)

## Usage

```sh
python3 sonos_pc_audio.py --sonos 192.168.1.50
```

Press Ctrl-C to stop. The speaker is stopped on exit, unless it has since been switched to something else.

You can find the speaker's IP address in the Sonos app under Settings → System → About My System, or in your router's device list.

### Options

| Option | Description |
| --- | --- |
| `--sonos IP` | IP address or hostname of the speaker. The built-in default is `192.168.1.185`, so you will almost certainly need to set this. |
| `--volume N` | Set the speaker volume (0-100) before playing. |
| `--source NAME` | PulseAudio monitor source to capture. Defaults to the monitor of the default sink. |
| `--list-sources` | List the monitor sources you can capture, then exit. |
| `--port N` | Local HTTP port to serve the stream on. Defaults to `8099`. |
| `--bind IP` | Local IP to serve on and advertise to the speaker. Auto-detected by default. |

### Examples

```sh
# Start playing and set the volume to 25
python3 sonos_pc_audio.py --sonos 192.168.1.50 --volume 25

# See which outputs can be captured
python3 sonos_pc_audio.py --list-sources

# Capture a specific output instead of the default one
python3 sonos_pc_audio.py --sonos 192.168.1.50 --source alsa_output.usb-headset.analog-stereo.monitor
```

## Behaviour

- **Pause and stop are respected.** If you pause or stop the speaker, the script leaves it alone. Press play on the speaker or in the Sonos app to resume.
- **Switching source ends the script.** If the speaker is switched to other content, the script exits without stopping it.
- **Long sessions restart automatically.** A WAV stream can only run for about 6.7 hours, so the script starts a fresh one when that limit is reached.
- **Only the speaker can fetch the stream.** The HTTP server listens on the interface facing the speaker and rejects requests from any other IP.
- **Clean shutdown on `SIGTERM`.** `kill` and `systemctl stop` clean up the same way Ctrl-C does, so the script can run as a systemd service.

## Limitations

- **Delay.** The speaker buffers the stream, so audio lags a few seconds behind the PC. It is fine for music and podcasts, but not for video or games.
- **Local audio keeps playing.** The script copies the PC's output rather than redirecting it, so mute or turn down the PC's own speakers if you don't want to hear both.
- **Grouped speakers.** If the speaker is grouped under another one, ungroup it or pass the group coordinator's IP with `--sonos`.
- **Format.** The stream is uncompressed 44.1 kHz 16-bit stereo, about 1.4 Mbit/s on your network.

## Troubleshooting

- **`pactl` or `parec` not found:** install `pulseaudio-utils`.
- **The speaker stays silent or the script reports a UPnP error:** check that a firewall on the PC isn't blocking the port, and that the speaker isn't grouped under another one.
- **Wrong output captured:** run `--list-sources` and pass the right one with `--source`.
- **Wrong network interface advertised:** pass your PC's IP on the speaker's network with `--bind`.
