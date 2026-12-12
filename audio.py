"""
HopGrid – Ton vom Host zum Client.

Format auf der Leitung (MSG_AUDIO): rohes PCM, 48 kHz, Stereo, 16 Bit (little endian),
Blöcke zu je 20 ms. Das sind etwa 1,5 Mbit/s – im LAN unkritisch und ohne Codec-Bibliothek.
Stille wird nicht gesendet.

    HostAudio    nimmt den Systemton auf (macOS 13+: ScreenCaptureKit,
                 Windows: WASAPI-Loopback über soundcard) und ruft send(pcm_bytes) auf.
    Player       spielt empfangene Blöcke auf dem Client ab (sounddevice) mit kleinem Puffer.

Der Client schaltet den Ton per MSG_AUDIO_CTRL {"on": true/false} ein und aus.
"""

import collections
import sys
import threading

import numpy as np

RATE = 48000
CHANNELS = 2
BLOCK_FRAMES = 960                          # 20 ms
BYTES_PER_FRAME = CHANNELS * 2              # int16
MAX_CHUNK = RATE * BYTES_PER_FRAME          # höchstens 1 s pro Nachricht

PREBUFFER = BLOCK_FRAMES * 3 * BYTES_PER_FRAME   # 60 ms sammeln, bevor es losgeht
MAX_BUFFER = BLOCK_FRAMES * 12 * BYTES_PER_FRAME  # mehr als 240 ms Rückstand -> Altes verwerfen


def to_pcm16(samples):
    """float32 (frames, channels) -> interleaved int16-Bytes in Stereo."""
    if samples.ndim == 1:
        samples = samples[:, None]
    if samples.shape[1] == 1:
        samples = np.repeat(samples, 2, axis=1)
    elif samples.shape[1] > 2:
        samples = samples[:, :2]
    return (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2").tobytes()


def is_silent(pcm):
    return not np.frombuffer(pcm, dtype="<i2").any()


# ---------------------------------------------------------------------------
# Host: Systemton aufnehmen
# ---------------------------------------------------------------------------
class HostAudio:
    """Systemton aufnehmen und blockweise an send() geben.

    send(bytes) läuft in einem Aufnahme-Thread. on_problem(text) meldet, wenn der Ton
    nicht aufgenommen werden kann (leerer Text = wieder in Ordnung)."""

    def __init__(self, send, on_problem):
        self._send = send
        self._on_problem = on_problem
        self._lock = threading.Lock()
        self._backend = None

    def set_enabled(self, on):
        with self._lock:
            if on and self._backend is None:
                try:
                    if sys.platform == "darwin":
                        self._backend = _MacCapture(self._deliver, self._on_problem)
                    elif sys.platform == "win32":
                        self._backend = _WindowsCapture(self._deliver, self._on_problem)
                    else:
                        raise RuntimeError("Ton wird auf diesem System nicht unterstützt")
                    self._backend.start()
                except Exception as exc:
                    self._backend = None
                    self._on_problem(f"Ton des Hosts kann nicht aufgenommen werden: {exc}")
            elif not on and self._backend is not None:
                backend, self._backend = self._backend, None
                backend.stop()

    def stop(self):
        self.set_enabled(False)

    def _deliver(self, pcm):
        if pcm and not is_silent(pcm):
            try:
                self._send(pcm)
            except Exception:
                pass  # Verbindung weg: die Sitzung räumt auf


class _WindowsCapture:
    """WASAPI-Loopback des Standard-Ausgabegeräts. Wechselt das Gerät, wird neu geöffnet."""

    def __init__(self, deliver, on_problem):
        self._deliver = deliver
        self._on_problem = on_problem
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        import soundcard  # noqa: F401  – Fehler (fehlt) sofort melden
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _run(self):
        import ctypes
        import soundcard as sc
        try:
            ctypes.windll.ole32.CoInitializeEx(None, 0)  # COM im eigenen Thread
        except Exception:
            pass
        failed = False
        while not self._stop.is_set():
            try:
                speaker = sc.default_speaker()
                mic = sc.get_microphone(id=str(speaker.name), include_loopback=True)
                with mic.recorder(samplerate=RATE, channels=CHANNELS,
                                  blocksize=BLOCK_FRAMES) as rec:
                    if failed:
                        self._on_problem("")
                        failed = False
                    checked = 0
                    while not self._stop.is_set():
                        data = rec.record(numframes=BLOCK_FRAMES)
                        self._deliver(to_pcm16(np.asarray(data, dtype=np.float32)))
                        checked += 1
                        if checked % 100 == 0 and sc.default_speaker().id != speaker.id:
                            break  # Ausgabegerät gewechselt (z. B. Kopfhörer)
            except Exception as exc:
                if not failed:
                    self._on_problem(f"Ton des Hosts gerade nicht verfügbar ({exc}).")
                    failed = True
                self._stop.wait(2.0)


class _MacCapture:
    """Systemton über ScreenCaptureKit (macOS 13+). Braucht dieselbe Freigabe wie die
    Bildschirmaufnahme. Den eigenen Ton von HopGrid nimmt es nicht mit auf."""

    def __init__(self, deliver, on_problem):
        self._deliver = deliver
        self._on_problem = on_problem
        self._stream = None
        self._output = None
        self._delegate = None

    def start(self):
        import CoreMedia
        import objc
        import ScreenCaptureKit as SCK
        from Foundation import NSObject

        if not hasattr(SCK.SCStreamConfiguration, "setCapturesAudio_"):
            raise RuntimeError("Ton braucht macOS 13 oder neuer")

        deliver = self._deliver
        on_problem = self._on_problem
        audio_type = SCK.SCStreamOutputTypeAudio

        class _Output(NSObject, protocols=[objc.protocolNamed("SCStreamOutput")]):
            def stream_didOutputSampleBuffer_ofType_(self, _stream, buf, kind):
                if kind != audio_type:
                    return
                try:
                    deliver(_mac_sample_to_pcm(CoreMedia, buf))
                except Exception:
                    pass

        class _Delegate(NSObject, protocols=[objc.protocolNamed("SCStreamDelegate")]):
            def stream_didStopWithError_(self, _stream, error):
                on_problem(f"Ton des Hosts gestoppt ({error.localizedDescription()}).")

        done = threading.Event()
        box = {}

        def got_content(content, error):
            box["content"], box["error"] = content, error
            done.set()

        SCK.SCShareableContent.getShareableContentWithCompletionHandler_(got_content)
        if not done.wait(5) or box.get("content") is None:
            error = box.get("error")
            raise RuntimeError("keine Freigabe für Bildschirm- & Systemaudioaufnahme"
                               if error is not None else "ScreenCaptureKit antwortet nicht")
        displays = box["content"].displays()
        if not displays:
            raise RuntimeError("kein Bildschirm gefunden")

        flt = SCK.SCContentFilter.alloc().initWithDisplay_excludingWindows_(displays[0], [])
        cfg = SCK.SCStreamConfiguration.alloc().init()
        cfg.setCapturesAudio_(True)
        cfg.setSampleRate_(RATE)
        cfg.setChannelCount_(CHANNELS)
        cfg.setExcludesCurrentProcessAudio_(True)
        # Bild wird hier nicht gebraucht (kommt über mss): so klein und selten wie möglich
        cfg.setWidth_(2)
        cfg.setHeight_(2)
        cfg.setMinimumFrameInterval_(CoreMedia.CMTimeMake(1, 1))

        self._delegate = _Delegate.alloc().init()
        self._output = _Output.alloc().init()
        stream = SCK.SCStream.alloc().initWithFilter_configuration_delegate_(
            flt, cfg, self._delegate)
        ok, error = stream.addStreamOutput_type_sampleHandlerQueue_error_(
            self._output, audio_type, None, None)
        if not ok:
            raise RuntimeError(f"Tonausgabe nicht verfügbar ({error})")

        started = threading.Event()

        def on_started(error):
            box["start_error"] = error
            started.set()

        stream.startCaptureWithCompletionHandler_(on_started)
        if not started.wait(5):
            raise RuntimeError("Tonaufnahme startet nicht")
        if box.get("start_error") is not None:
            raise RuntimeError(str(box["start_error"].localizedDescription()))
        self._stream = stream

    def stop(self):
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.stopCaptureWithCompletionHandler_(None)
            except Exception:
                pass


def _mac_sample_to_pcm(CoreMedia, buf):
    frames = CoreMedia.CMSampleBufferGetNumSamples(buf)
    if frames <= 0:
        return b""
    asbd = CoreMedia.CMAudioFormatDescriptionGetStreamBasicDescription(
        CoreMedia.CMSampleBufferGetFormatDescription(buf))
    flags, channels, bits = asbd[2], asbd[6], asbd[7]
    block = CoreMedia.CMSampleBufferGetDataBuffer(buf)
    length = CoreMedia.CMBlockBufferGetDataLength(block)
    status, data = CoreMedia.CMBlockBufferCopyDataBytes(block, 0, length, None)
    if status != 0 or bits != 32 or not flags & 1:  # erwartet Float32
        return b""
    samples = np.frombuffer(bytes(data), dtype=np.float32)
    if samples.size < frames * channels:
        return b""
    samples = samples[:frames * channels]
    if flags & 32:  # nicht verschachtelt: erst Kanal 1, dann Kanal 2
        samples = samples.reshape(channels, frames).T
    else:
        samples = samples.reshape(frames, channels)
    return to_pcm16(samples)


# ---------------------------------------------------------------------------
# Client: Ton abspielen
# ---------------------------------------------------------------------------
class Player:
    """Spielt empfangene PCM-Blöcke ab. feed() aus dem Empfangs-Thread aufrufen."""

    def __init__(self):
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._playing = False      # False = Puffer füllt sich erst (nach Start oder Aussetzer)
        self._stream = None
        self.error = None

    def start(self):
        if self._stream is not None:
            return True
        try:
            import sounddevice as sd
            self._stream = sd.RawOutputStream(samplerate=RATE, channels=CHANNELS, dtype="int16",
                                              blocksize=BLOCK_FRAMES, latency="low",
                                              callback=self._callback)
            self._stream.start()
            self.error = None
            return True
        except Exception as exc:
            self._stream = None
            self.error = str(exc)
            return False

    def stop(self):
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass
        with self._lock:
            self._buf.clear()
            self._playing = False

    def feed(self, pcm):
        if self._stream is None or len(pcm) % BYTES_PER_FRAME or len(pcm) > MAX_CHUNK:
            return
        with self._lock:
            self._buf += pcm
            if len(self._buf) > MAX_BUFFER:  # Rückstand: Verzögerung nicht anwachsen lassen
                del self._buf[:len(self._buf) - PREBUFFER]

    def _callback(self, outdata, frames, _time, _status):
        need = frames * BYTES_PER_FRAME
        with self._lock:
            if not self._playing and len(self._buf) >= PREBUFFER:
                self._playing = True
            if self._playing and len(self._buf) >= need:
                outdata[:] = bytes(self._buf[:need])
                del self._buf[:need]
                return
            if self._playing and self._buf:  # Rest ausspielen, danach neu puffern
                chunk = bytes(self._buf)
                self._buf.clear()
                outdata[:len(chunk)] = chunk
                outdata[len(chunk):] = b"\x00" * (need - len(chunk))
                self._playing = False
                return
            self._playing = False
        outdata[:] = b"\x00" * need
