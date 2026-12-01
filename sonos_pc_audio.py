#!/usr/bin/env python3
"""
Play general computer audio on a Sonos / IKEA SYMFONISK speaker.

How it works:
  1. `parec` captures the PulseAudio monitor of your default sink
     (a live copy of everything your PC is playing) as raw PCM.
  2. A tiny HTTP server wraps that PCM in a WAV header and streams it.
  3. We tell the Sonos (over UPnP/SOAP) to play that HTTP URL.

No third-party dependencies: just python3 + parec (PulseAudio).

Usage:
  python3 sonos_pc_audio.py                 # auto-detect everything, start playing
  python3 sonos_pc_audio.py --volume 25     # also set speaker volume to 25
  python3 sonos_pc_audio.py --list-sources  # show capturable monitor sources
  Ctrl-C to stop.
"""

import argparse
import http.server
import re
import shutil
import signal
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from xml.sax.saxutils import escape, unescape

# ---- audio format (must match the WAV header we send) -----------------------
RATE = 44100
CHANNELS = 2
BITS = 16
BYTE_RATE = RATE * CHANNELS * BITS // 8
BLOCK_ALIGN = CHANNELS * BITS // 8

# The WAV header can only promise ~4 GiB (~6.7 h). We end the stream ourselves
# at that point (on a whole frame) so the watchdog knows to start a new one.
STREAM_BYTES = 0xFFFFFFFF // BLOCK_ALIGN * BLOCK_ALIGN

# parec dying this soon after starting counts as a failure, not a normal end.
PAREC_MIN_RUNTIME = 10
PAREC_MAX_FAILURES = 3


def wav_header(data_size=0xFFFFFFFF):
    """A WAV header with a huge data size so the stream looks ~endless."""
    riff_size = min(0xFFFFFFFF, data_size + 36)
    return b"".join([
        b"RIFF", struct.pack("<I", riff_size), b"WAVE",
        b"fmt ", struct.pack("<IHHIIHH", 16, 1, CHANNELS, RATE,
                             BYTE_RATE, BLOCK_ALIGN, BITS),
        b"data", struct.pack("<I", data_size),
    ])


# ---- PulseAudio helpers -----------------------------------------------------
def default_monitor():
    sink = subprocess.check_output(["pactl", "get-default-sink"]).decode().strip()
    return sink + ".monitor"


def source_names():
    """Names and indexes of every PulseAudio source (both work with parec -d)."""
    out = subprocess.check_output(["pactl", "list", "short", "sources"]).decode()
    names = set()
    for line in out.splitlines():
        cols = line.split("\t")
        names.update(cols[:2])
    return names


def list_sources():
    out = subprocess.check_output(["pactl", "list", "short", "sources"]).decode()
    print("Monitor sources you can capture (default sink's monitor is used unless\n"
          "you pass --source):\n")
    for line in out.splitlines():
        if "monitor" in line:
            print("  " + line.split("\t")[1])


def local_ip_towards(host):
    """The local IP Sonos should use to reach us (handles multi-NIC hosts)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, 1400))
        return s.getsockname()[0]
    finally:
        s.close()


# ---- HTTP streaming server --------------------------------------------------
class StreamHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"          # no chunked/content-length headaches

    # Shared state, set on the class before serving.
    source = None
    allowed_ip = None                      # only this client may fetch the stream
    restart_wanted = threading.Event()     # a stream ended and should be re-kicked
    parec_failures = 0                     # consecutive early parec exits
    procs = set()                          # running parec processes
    lock = threading.Lock()

    def log_message(self, fmt, *args):
        print(f"[http] {self.address_string()} {fmt % args}")

    def _allowed(self):
        if self.client_address[0] == self.allowed_ip:
            return True
        self.send_error(403, "Only the configured Sonos speaker may connect")
        return False

    def _headers(self):
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("transferMode.dlna.org", "Streaming")
        self.send_header("contentFeatures.dlna.org",
                         "DLNA.ORG_OP=00;DLNA.ORG_CI=0;"
                         "DLNA.ORG_FLAGS=8d500000000000000000000000000000")
        self.end_headers()

    def do_HEAD(self):
        if self._allowed():
            self._headers()

    def do_GET(self):
        if not self._allowed():
            return
        cls = StreamHandler
        self._headers()
        print(f"[http] streaming to {self.address_string()} from {self.source}")
        proc = subprocess.Popen(
            ["parec", "-d", self.source,
             "--format=s16le", f"--rate={RATE}", f"--channels={CHANNELS}",
             "--latency-msec=50", "--client-name=sonos-pc-audio"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        with cls.lock:
            cls.procs.add(proc)
        started = time.monotonic()
        sent = 0
        parec_ended = False
        try:
            self.wfile.write(wav_header())
            while sent < STREAM_BYTES:
                chunk = proc.stdout.read(min(4096, STREAM_BYTES - sent))
                if not chunk:
                    parec_ended = True
                    break
                self.wfile.write(chunk)
                sent += len(chunk)
        except OSError:                    # broken pipe, reset, timeout, ...
            print(f"[http] {self.address_string()} disconnected")
        finally:
            rc, err = reap(proc)
            with cls.lock:
                cls.procs.discard(proc)
                if parec_ended:
                    # parec quit on its own: say why, and ask for a restart.
                    print(f"[parec] exited with code {rc}"
                          + (f": {err}" if err else ""))
                    if time.monotonic() - started < PAREC_MIN_RUNTIME:
                        cls.parec_failures += 1
                    else:
                        cls.parec_failures = 0
                    cls.restart_wanted.set()
                elif sent >= STREAM_BYTES - 60 * BYTE_RATE:
                    # Reached (or the speaker hung up just short of) the WAV
                    # size limit: a normal end, start a fresh stream.
                    cls.restart_wanted.set()
                # Anything else is the speaker hanging up early (probe request,
                # or someone pressed pause/stop): leave it alone.


def reap(proc):
    """Stop a parec process and collect it; returns (exit code, stderr text)."""
    if proc.poll() is None:
        proc.terminate()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    err = b""
    try:
        err = proc.stderr.read()
    except (OSError, ValueError):
        pass
    for pipe in (proc.stdout, proc.stderr):
        try:
            pipe.close()
        except OSError:
            pass
    return proc.returncode, err.decode(errors="replace").strip()


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


# ---- Sonos UPnP / SOAP control ----------------------------------------------
DIDL = (
    '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
    'xmlns:dc="http://purl.org/dc/elements/1.1/" '
    'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
    'xmlns:r="urn:schemas-rinconnetworks-com:metadata-1-0/">'
    '<item id="R:0/0/0" parentID="R:0/0" restricted="true">'
    '<dc:title>PC Audio</dc:title>'
    '<upnp:class>object.item.audioItem.audioBroadcast</upnp:class>'
    '<desc id="cdudn" nameSpace="urn:schemas-rinconnetworks-com:metadata-1-0/">'
    'SA_RINCON65031_</desc>'
    '</item></DIDL-Lite>'
)


class SonosError(Exception):
    """The speaker answered, but refused the request (UPnP fault)."""


def soap(sonos_ip, path, service, action, body):
    url = f"http://{sonos_ip}:1400{path}"
    envelope = (
        '<?xml version="1.0"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
        f'<u:{action} xmlns:u="{service}">{body}</u:{action}>'
        '</s:Body></s:Envelope>'
    ).encode()
    req = urllib.request.Request(url, data=envelope, headers={
        "Content-Type": 'text/xml; charset="utf-8"',
        "SOAPACTION": f'"{service}#{action}"',
    })
    # Play/SetURI can block ~10s while the speaker buffers, so allow generous time.
    try:
        return urllib.request.urlopen(req, timeout=30).read().decode()
    except urllib.error.HTTPError as e:
        fault = e.read().decode(errors="replace")
        m = re.search(r"<errorCode>(\d+)</errorCode>", fault)
        detail = f"UPnP error {m.group(1)}" if m else (fault.strip() or e.reason)
        raise SonosError(f"{action} failed (HTTP {e.code}): {detail}") from None


AVT = "/MediaRenderer/AVTransport/Control", "urn:schemas-upnp-org:service:AVTransport:1"
RC = "/MediaRenderer/RenderingControl/Control", "urn:schemas-upnp-org:service:RenderingControl:1"


def set_volume(ip, vol):
    soap(ip, *RC, "SetVolume",
         f"<InstanceID>0</InstanceID><Channel>Master</Channel>"
         f"<DesiredVolume>{int(vol)}</DesiredVolume>")


def play_url(ip, url):
    meta = escape(DIDL)
    soap(ip, *AVT, "SetAVTransportURI",
         f"<InstanceID>0</InstanceID><CurrentURI>{escape(url)}</CurrentURI>"
         f"<CurrentURIMetaData>{meta}</CurrentURIMetaData>")
    soap(ip, *AVT, "Play", "<InstanceID>0</InstanceID><Speed>1</Speed>")


def transport_state(ip):
    r = soap(ip, *AVT, "GetTransportInfo", "<InstanceID>0</InstanceID>")
    m = re.search(r"<CurrentTransportState>(.*?)</CurrentTransportState>", r)
    return m.group(1) if m else "?"


def current_uri(ip):
    r = soap(ip, *AVT, "GetMediaInfo", "<InstanceID>0</InstanceID>")
    m = re.search(r"<CurrentURI>(.*?)</CurrentURI>", r, re.S)
    return unescape(m.group(1)) if m else ""


def stop(ip):
    try:
        soap(ip, *AVT, "Stop", "<InstanceID>0</InstanceID>")
    except Exception:
        pass


# ---- main -------------------------------------------------------------------
def watch(ip, is_ours):
    """Keep the stream alive until interrupted. Returns False if the speaker
    was switched to something else (so we must not stop it on the way out)."""
    last_state = None
    while True:
        time.sleep(5)
        if StreamHandler.parec_failures >= PAREC_MAX_FAILURES:
            print("[ctl] parec keeps failing (see above); giving up")
            return True
        try:
            if not is_ours(current_uri(ip)):
                print("[ctl] speaker was switched to another source; exiting")
                return False
            state = transport_state(ip)
            if state != last_state:
                print(f"[ctl] speaker state: {state}")
                if state in ("STOPPED", "PAUSED_PLAYBACK") and last_state:
                    print("[ctl] press play on the speaker / in the Sonos app "
                          "to resume")
                last_state = state
            # Only re-kick when a stream ended on our side (WAV size limit or
            # parec died) - never when someone paused/stopped the speaker.
            if state == "STOPPED" and StreamHandler.restart_wanted.is_set():
                print("[ctl] stream ended; restarting")
                StreamHandler.restart_wanted.clear()
                play_url(ip, f"http://{StreamHandler.advertised}/pc.wav")
        except SonosError as e:
            print(f"[ctl] {e}")
        except OSError as e:               # timeouts, unreachable, refused, ...
            print(f"[ctl] speaker unreachable ({e}); retrying")


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--sonos", default="192.168.1.185", help="Sonos speaker IP")
    p.add_argument("--source", help="PulseAudio monitor source (default: default sink's)")
    p.add_argument("--port", type=int, default=8099, help="local HTTP port")
    p.add_argument("--bind", help="local IP to serve on and advertise to Sonos "
                                  "(default: auto)")
    p.add_argument("--volume", type=int, help="set speaker volume (0-100)")
    p.add_argument("--list-sources", action="store_true")
    args = p.parse_args()

    for tool in ("pactl", "parec"):
        if not shutil.which(tool):
            sys.exit(f"error: `{tool}` not found (install pulseaudio-utils)")

    if args.list_sources:
        list_sources()
        return

    try:
        source = args.source or default_monitor()
        if source not in source_names():
            sys.exit(f"error: no PulseAudio source named {source!r} "
                     "(try --list-sources)")
    except subprocess.CalledProcessError as e:
        sys.exit(f"error: could not query PulseAudio ({e})")

    try:
        sonos_ip = socket.gethostbyname(args.sonos)
        bind = args.bind or local_ip_towards(sonos_ip)
    except OSError as e:
        sys.exit(f"error: cannot reach {args.sonos}: {e}")
    advertised = f"{bind}:{args.port}"
    url = f"http://{advertised}/pc.wav"

    def is_ours(uri):
        return advertised in uri

    StreamHandler.source = source
    StreamHandler.allowed_ip = sonos_ip
    StreamHandler.advertised = advertised
    try:
        # Listen only on the interface facing the speaker, not the whole LAN.
        server = ThreadingHTTPServer((bind, args.port), StreamHandler)
    except OSError as e:
        sys.exit(f"error: cannot listen on {advertised}: {e}")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Capturing : {source}")
    print(f"Serving   : {url}")
    print(f"Sonos     : {sonos_ip}")

    # Make `kill` / systemd stop clean up like Ctrl-C does.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    started = False        # did we point the speaker at our stream?
    rc = 0
    try:
        if args.volume is not None:
            set_volume(sonos_ip, args.volume)
            print(f"Volume    : set to {args.volume}")

        started = True
        play_url(sonos_ip, url)
        time.sleep(1.5)
        print(f"Transport : {transport_state(sonos_ip)}")
        print("\nPlaying. Press Ctrl-C to stop.\n")
        started = watch(sonos_ip, is_ours)
    except KeyboardInterrupt:
        pass
    except SonosError as e:
        print(f"error: {e}\n"
              "  If this speaker is grouped under another one, ungroup it or "
              "pass the group coordinator's IP with --sonos.", file=sys.stderr)
        rc = 1
    except OSError as e:
        print(f"error: cannot talk to the speaker at {sonos_ip}: {e}",
              file=sys.stderr)
        rc = 1
    finally:
        print("\nStopping...")
        if started:
            # Don't stop the speaker if it has moved on to something else.
            try:
                ours = is_ours(current_uri(sonos_ip))
            except Exception:
                ours = False
            if ours:
                stop(sonos_ip)
        server.shutdown()
        server.server_close()
        with StreamHandler.lock:
            procs = list(StreamHandler.procs)
        for proc in procs:
            reap(proc)
    sys.exit(rc)


if __name__ == "__main__":
    main()
