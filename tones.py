import math
import os
import shutil
import struct
import subprocess
import threading
import time
import wave

SAMPLE_RATE = 16000
TONE_DIR = "/tmp/yt_assistant_tones"


def _synth_note(freq, duration, volume=0.35, attack=0.012, decay=0.08,
                harmonics=((1.0, 1.0), (2.0, 0.25), (3.0, 0.08))):
    """Generate PCM samples for a warm harmonic tone with smooth envelope."""
    n_samples = int(SAMPLE_RATE * duration)
    if n_samples <= 0:
        return []
    attack_s = max(1, int(SAMPLE_RATE * attack))
    decay_s = max(1, int(SAMPLE_RATE * decay))
    peak = 32767.0 * volume
    norm = sum(amp for _, amp in harmonics) or 1.0

    samples = []
    for i in range(n_samples):
        if i < attack_s:
            env = 0.5 * (1.0 - math.cos(math.pi * i / attack_s))
        elif i >= n_samples - decay_s:
            rem = n_samples - i
            env = 0.5 * (1.0 - math.cos(math.pi * rem / decay_s))
        else:
            # Gentle exponential tail for a natural chime feel
            t_mid = (i - attack_s) / max(1, n_samples - attack_s - decay_s)
            env = 1.0 - 0.18 * t_mid

        val = 0.0
        for mult, amp in harmonics:
            val += amp * math.sin(2.0 * math.pi * (freq * mult) * i / SAMPLE_RATE)
        samples.append(max(-32767, min(32767, int(peak * env * (val / norm)))))
    return samples


def _synth_silence(duration):
    return [0] * int(SAMPLE_RATE * duration)


def _write_wav(path, samples):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with wave.open(path, "w") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))


def _build_tones():
    """Return mapping of tone name -> (filepath, sample_list)."""
    # Startup: warm ascending C5 -> E5 -> G5 -> C6 arpeggio
    startup = (
        _synth_note(523.25, 0.11, volume=0.30, attack=0.010, decay=0.05)
        + _synth_note(659.25, 0.11, volume=0.32, attack=0.010, decay=0.05)
        + _synth_note(783.99, 0.12, volume=0.34, attack=0.010, decay=0.05)
        + _synth_note(1046.50, 0.28, volume=0.36, attack=0.010, decay=0.18)
    )

    # Boot / loading loop (~2.0s cycle): soft ambient C4 -> G4 -> E5 pulse while starting up
    boot_harmonics = ((1.0, 1.0), (2.0, 0.10))
    boot = (
        _synth_note(261.63, 0.22, volume=0.15, attack=0.04, decay=0.16, harmonics=boot_harmonics)
        + _synth_silence(0.08)
        + _synth_note(392.00, 0.22, volume=0.15, attack=0.04, decay=0.16, harmonics=boot_harmonics)
        + _synth_silence(0.08)
        + _synth_note(659.25, 0.30, volume=0.16, attack=0.04, decay=0.22, harmonics=boot_harmonics)
        + _synth_silence(1.10)
    )

    # Wake: crisp friendly rising G4 -> C5 two-tone chime
    wake = (
        _synth_note(392.00, 0.09, volume=0.40, attack=0.008, decay=0.03)
        + _synth_silence(0.025)
        + _synth_note(523.25, 0.16, volume=0.44, attack=0.008, decay=0.10)
    )

    # End of listening: soft shorter falling C5 -> G4 chime
    end = (
        _synth_note(523.25, 0.075, volume=0.30, attack=0.008, decay=0.03)
        + _synth_silence(0.020)
        + _synth_note(392.00, 0.12, volume=0.26, attack=0.008, decay=0.08)
    )

    # Wait / thinking loop (~1.1s cycle): gentle muted marimba-like E5/G5 pulse
    marimba_harmonics = ((1.0, 1.0), (2.0, 0.12), (4.0, 0.04))
    wait = (
        _synth_note(659.25, 0.14, volume=0.14, attack=0.012, decay=0.11, harmonics=marimba_harmonics)
        + _synth_silence(0.18)
        + _synth_note(783.99, 0.14, volume=0.13, attack=0.012, decay=0.11, harmonics=marimba_harmonics)
        + _synth_silence(0.64)
    )

    # OK / success: clean short affirmative E5 -> A5 chime
    ok = (
        _synth_note(659.25, 0.08, volume=0.34, attack=0.008, decay=0.03)
        + _synth_silence(0.020)
        + _synth_note(880.00, 0.15, volume=0.36, attack=0.008, decay=0.10)
    )

    # Error: gentle descending D4 -> A3 low-mid double tone (not harsh)
    err = (
        _synth_note(293.66, 0.11, volume=0.32, attack=0.012, decay=0.05, harmonics=((1.0, 1.0), (2.0, 0.18)))
        + _synth_silence(0.045)
        + _synth_note(220.00, 0.20, volume=0.30, attack=0.012, decay=0.13, harmonics=((1.0, 1.0), (2.0, 0.15)))
    )

    # Cancel / timeout: soft single descending fade C5 -> A4 quiet
    cancel = (
        _synth_note(523.25, 0.09, volume=0.22, attack=0.012, decay=0.05)
        + _synth_note(440.00, 0.18, volume=0.16, attack=0.012, decay=0.14)
    )

    # Shutdown: soft descending G5 -> E5 -> C5 cadence
    shutdown = (
        _synth_note(783.99, 0.11, volume=0.28, attack=0.010, decay=0.05)
        + _synth_note(659.25, 0.11, volume=0.25, attack=0.010, decay=0.05)
        + _synth_note(523.25, 0.26, volume=0.22, attack=0.010, decay=0.18)
    )

    tone_data = {
        "boot": boot,
        "startup": startup,
        "wake": wake,
        "end": end,
        "wait": wait,
        "ok": ok,
        "err": err,
        "cancel": cancel,
        "shutdown": shutdown,
    }
    return {name: (os.path.join(TONE_DIR, f"{name}.wav"), samples) for name, samples in tone_data.items()}


TONES = {
    name: os.path.join(TONE_DIR, f"{name}.wav")
    for name in ("boot", "startup", "wake", "end", "wait", "ok", "err", "cancel", "shutdown")
}

_HAS_PW_PLAY = shutil.which("pw-play") is not None


def ensure_tones():
    """Generate any missing tone WAV files."""
    os.makedirs(TONE_DIR, exist_ok=True)
    missing = [name for name, path in TONES.items() if not os.path.exists(path) or os.path.getsize(path) == 0]
    if not missing:
        return
    built = _build_tones()
    for name in missing:
        path, samples = built[name]
        _write_wav(path, samples)


def _play_path_blocking(path):
    """Play a WAV file with aplay, falling back to pw-play if aplay fails."""
    try:
        res = subprocess.run(
            ["aplay", "-q", path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if res.returncode == 0:
            return True
    except OSError:
        pass

    if _HAS_PW_PLAY or shutil.which("pw-play"):
        try:
            res = subprocess.run(
                ["pw-play", path],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            return res.returncode == 0
        except OSError:
            pass
    return False


def play_tone(name, blocking=True):
    """Play a named smart-speaker tone."""
    path = TONES.get(name)
    if not path:
        raise ValueError(f"Unknown tone: {name}")
    if not os.path.exists(path):
        ensure_tones()

    if blocking:
        _play_path_blocking(path)
    else:
        t = threading.Thread(target=_play_path_blocking, args=(path,), daemon=True)
        t.start()
        return t


class LoopTone:
    """Context manager that loops a named tone if work exceeds `delay` seconds."""

    def __init__(self, tone_name, delay=0.0):
        self.tone_name = tone_name
        self.delay = delay
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._proc = None
        self._thread = None
        self._use_pw = False

    def _spawn(self, path):
        cmd = ["pw-play", path] if self._use_pw else ["aplay", "-q", path]
        return subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def _loop(self):
        if self.delay > 0 and self._stop_event.wait(self.delay):
            return
        path = TONES[self.tone_name]
        if not os.path.exists(path):
            ensure_tones()

        while not self._stop_event.is_set():
            try:
                proc = self._spawn(path)
            except OSError:
                if not self._use_pw and shutil.which("pw-play"):
                    self._use_pw = True
                    continue
                return

            with self._lock:
                if self._stop_event.is_set():
                    proc.terminate()
                    break
                self._proc = proc

            rc = proc.wait()
            with self._lock:
                if self._proc is proc:
                    self._proc = None

            if self._stop_event.is_set():
                break

            if rc != 0:
                if not self._use_pw and shutil.which("pw-play"):
                    self._use_pw = True
                    continue
                # Avoid busy-spinning if no audio device is available
                if self._stop_event.wait(0.5):
                    break

    def __enter__(self):
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self._stop_event.set()
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=0.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        return False


class WaitTone(LoopTone):
    """Context manager that plays a soft looping wait tone if work exceeds `delay` seconds."""

    def __init__(self, delay=0.45):
        super().__init__("wait", delay=delay)


class BootTone(LoopTone):
    """Context manager that plays a soft looping boot sound during assistant startup."""

    def __init__(self, delay=0.0):
        super().__init__("boot", delay=delay)
