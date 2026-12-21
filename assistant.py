import re
import signal
import time
import numpy as np
import pyaudio
import speech_recognition as sr
from openwakeword.model import Model
from player import MusicPlayer
from tones import BootTone, WaitTone, ensure_tones, play_tone

WAKE_WORD = "alexa"        # Options: alexa, hey_jarvis, hey_mycroft
THRESHOLD = 0.5            # Lower (0.35) = more sensitive, Higher (0.65) = fewer false triggers
SAMPLE_RATE = 16000
CHUNK = 1280               # 80ms frames required by openWakeWord
STT_LANGUAGE = "en-IN"     # Better accuracy for Indian/regional song titles


def record_command(recognizer, mic):
    """Capture a voice command immediately. Returns (audio, timed_out)."""
    with mic as source:
        print("Listening for command...")
        try:
            audio = recognizer.listen(source, timeout=4, phrase_time_limit=7)
            return audio, False
        except sr.WaitTimeoutError:
            print("Timed out waiting for speech.")
            return None, True


def transcribe_command(recognizer, audio):
    """Transcribe captured audio using Google Speech Recognition."""
    if audio is None:
        return None
    try:
        text = recognizer.recognize_google(audio, language=STT_LANGUAGE)
        print(f"Heard: {text}")
        return text.lower().strip()
    except sr.UnknownValueError:
        print("Could not understand audio.")
    except sr.RequestError as e:
        print(f"SpeechRecognition API error: {e}")
    return None


def handle_command(player, text):
    """Route a voice transcript to the player. Returns True if handled."""
    if not text:
        return False

    # 1. Exact / high-priority playback controls (checked BEFORE "play ...")
    if any(p in text for p in ("next song", "next track", "play next", "skip", "next")):
        player.next_track()
        return True

    if any(p in text for p in ("previous", "last song", "go back", "play previous", "back")):
        player.prev_track()
        return True

    if any(p in text for p in ("pause", "hold on", "wait", "freeze")):
        player.pause()
        return True

    if any(p in text for p in ("resume", "unpause", "continue", "keep playing", "start again")):
        player.resume()
        return True

    if any(p in text for p in ("stop", "shut up", "be quiet", "kill music", "turn off music")):
        player.stop()
        return True

    # 2. Mute / Unmute (check "unmute" BEFORE "mute")
    if "unmute" in text or "sound on" in text:
        player.set_mute(False)
        return True

    if "mute" in text or "silence" in text:
        player.set_mute(True)
        return True

    # 3. Volume controls
    if any(p in text for p in ("max volume", "full volume", "volume max", "volume full")):
        player.set_volume(100)
        return True

    if any(p in text for p in ("half volume", "volume half")):
        player.set_volume(50)
        return True

    if any(w in text for w in ("volume", "louder", "quieter", "turn it up", "turn it down", "softer")):
        match = re.search(r"(\d+)", text)
        if match:
            val = int(match.group(1))
            if any(w in text for w in ("+", "plus", "up", "increase", "raise", "higher")):
                player.change_volume(val)
            elif any(w in text for w in ("-", "minus", "down", "decrease", "lower")):
                player.change_volume(-val)
            else:
                player.set_volume(val)
        elif any(w in text for w in ("up", "louder", "increase", "raise", "higher")):
            player.change_volume(15)
        elif any(w in text for w in ("down", "quieter", "softer", "decrease", "lower")):
            player.change_volume(-15)
        return True

    # 4. Playlists & Shuffle (checked BEFORE generic song playback)
    if text in ("shuffle", "shuffle music", "shuffle queue", "shuffle songs", "turn on shuffle"):
        player.shuffle_queue()
        return True

    want_shuffle = "shuffle" in text
    pl_match = (
        re.search(r"(?:play|start|open|put on|shuffle)?\s*(?:my\s+)?playlist\s+(.+)", text)
        or re.search(r"(?:play|start|open|put on|shuffle)\s+(?:my\s+)?(.+?)\s+playlist(?:\s+on\s+shuffle)?$", text)
        or re.search(r"^shuffle\s+(?:my\s+)?(.+)", text)
    )
    if pl_match:
        name = re.sub(r"\b(on shuffle|shuffled|shuffle)\b", "", pl_match.group(1)).strip()
        if name:
            return player.play_playlist(name, shuffle=want_shuffle)

    # 5. Generic song search (explicit prefix, clipped prefix, or bare song name catch-all)
    song_match = re.match(r"^(?:play|put on|listen to|search for|play me|lay|clay|hey)\s+(.+)", text)
    if song_match:
        return player.play_song(song_match.group(1).strip())

    cleaned = text.strip()
    if len(cleaned) >= 2:
        print(f"Treating as song query: '{cleaned}'")
        return player.play_song(cleaned)

    print(f"Unrecognized command: '{text}'")
    return False


def main():
    def _handle_sigterm(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _handle_sigterm)

    ensure_tones()
    with BootTone():
        player = MusicPlayer()
        print(f"Loading wake word model ({WAKE_WORD})...")
        oww = Model(wakeword_models=[WAKE_WORD], inference_framework="onnx")
        pa = pyaudio.PyAudio()

    recognizer = sr.Recognizer()
    recognizer.pause_threshold = 0.75  # Avoid clipping trailing syllables
    mic = sr.Microphone(sample_rate=SAMPLE_RATE)

    # Calibrate ambient noise AFTER boot tone stops so it doesn't inflate threshold
    time.sleep(0.2)
    print("Calibrating microphone...")
    with mic as source:
        recognizer.adjust_for_ambient_noise(source, duration=1.0)
    print(f"Mic calibrated (energy_threshold={int(recognizer.energy_threshold)}).")

    def open_mic():
        return pa.open(
            format=pyaudio.paInt16,
            channels=1,
            rate=SAMPLE_RATE,
            input=True,
            frames_per_buffer=CHUNK,
        )

    stream = open_mic()
    play_tone("startup")
    print(f"Assistant ready! Say '{WAKE_WORD.replace('_', ' ')}' followed by a command.")

    try:
        while True:
            pcm = stream.read(CHUNK, exception_on_overflow=False)
            audio_np = np.frombuffer(pcm, dtype=np.int16)
            scores = oww.predict(audio_np)

            if scores.get(WAKE_WORD, 0) >= THRESHOLD:
                print("\nWake word detected!")
                stream.stop_stream()
                stream.close()

                player.duck()
                play_tone("wake")

                audio, timed_out = record_command(recognizer, mic)
                if timed_out:
                    play_tone("cancel")
                    player.unduck()
                else:
                    play_tone("end")
                    with WaitTone(delay=0.45):
                        cmd = transcribe_command(recognizer, audio)
                        ok = handle_command(player, cmd)
                    player.unduck()
                    play_tone("ok" if ok else "err")

                oww.reset()
                time.sleep(0.25)
                stream = open_mic()
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        if stream.is_active():
            stream.stop_stream()
        stream.close()
        pa.terminate()
        player.shutdown()
        play_tone("shutdown")


if __name__ == "__main__":
    main()
