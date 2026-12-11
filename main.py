"""Local push-to-talk dictation MVP.

Hold the hotkey, speak (French or English), release. The audio is transcribed
locally with faster-whisper, optionally cleaned up by a local Ollama model, and
the result is pasted into the currently focused app.
"""

import collections
import ctypes
import importlib.util
import json
import os
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
import unicodedata
import winsound
from difflib import SequenceMatcher
from pathlib import Path

import keyboard
import numpy as np
import pystray
import requests
import sounddevice as sd

# Reused connection to Ollama; trust_env=False skips the per-request Windows
# proxy lookup.
OLLAMA_SESSION = requests.Session()
OLLAMA_SESSION.trust_env = False
from faster_whisper import WhisperModel, decode_audio
from faster_whisper.vad import VadOptions, get_speech_timestamps
from PIL import Image, ImageDraw

import clipboard_win
import fidelity
import local_api
import spark_learning
from history_window import show_history
from discord_mute import DiscordMuter
from spotify_pause import SpotifyPauser
from overlay import Overlay
from private_store import PrivateStore, migrate_plain_log
from review_box import ReviewBox
from vocab import Vocabulary

# When frozen by PyInstaller, config/logs live next to the .exe.
if getattr(sys, "frozen", False):
    APP_DIR = Path(sys.executable).parent
else:
    APP_DIR = Path(__file__).parent
CONFIG_PATH = APP_DIR / "config.json"
# Bundled data files (sounds) live in the PyInstaller bundle when frozen.
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))


def ensure_single_instance():
    """Exits quietly if another instance already holds the named mutex.

    Started with --restart (tray menu « Redémarrer »), it first waits up to
    15 s for the previous instance to finish quitting.
    """
    kernel32 = ctypes.windll.kernel32
    tries = 30 if "--restart" in sys.argv else 1
    for attempt in range(tries):
        handle = kernel32.CreateMutexW(None, False, "DicteeLocale_SingleInstance")
        if kernel32.GetLastError() != 183:  # ERROR_ALREADY_EXISTS
            return
        kernel32.CloseHandle(handle)
        if attempt + 1 < tries:
            time.sleep(0.5)
    print("[info] Already running (check the tray icon). Exiting.")
    sys.exit(0)


def relaunch_command():
    """Command that starts a fresh instance, for the tray's « Redémarrer »."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--restart"]
    return [sys.executable, str(Path(__file__).resolve()), "--restart"]


class TimestampedLog:
    """Prefixes each log line with the time, to spot slow or stuck steps."""

    def __init__(self, stream):
        self.stream = stream
        self.at_line_start = True

    def write(self, text):
        for part in text.splitlines(keepends=True):
            if self.at_line_start and part.strip():
                self.stream.write(time.strftime("%H:%M:%S "))
            self.stream.write(part)
            self.at_line_start = part.endswith("\n")
        return len(text)

    def flush(self):
        self.stream.flush()

    def __getattr__(self, name):
        return getattr(self.stream, name)


def setup_frozen_logging():
    """In a --noconsole exe there is no stdout: send prints to a log file."""
    if getattr(sys, "frozen", False) and sys.stdout is None:
        log = open(APP_DIR / "dictation.log", "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = TimestampedLog(log)
        print(f"--- started {time.strftime('%Y-%m-%d %H:%M:%S')} ---")

DEFAULTS = {
    "hotkey": "ctrl+alt",
    "whisper_model": "large-v3-turbo",
    "whisper_compute_type": "float16",
    "ollama_enabled": True,
    "ollama_model": "qwen2.5:7b",
    "ollama_url": "http://127.0.0.1:11434",
    "paste_delay_ms": 300,
    "sample_rate": 16000,
    "microphone_device": None,
    "dictionary": [],
    "language": "mix",  # "fr", "en", or "mix" (auto between the two)
    "transcript_ttl_seconds": 20,  # resend window for the last transcript
    "hands_free_lock": False,  # pill padlock: tap hotkey to start, tap to send
    "voice_commands": True,  # "Colibri, colle." / "Colibri, envoie." at the end
    "ollama_keep_alive": -1,  # keep the cleanup model loaded (-1 = always)
    "sounds": True,  # ping on "Colibri", click on paste, click + gust on send
    "discord_mute": False,  # pill button: mute Discord itself while recording
    "spotify_pause": False,  # pill button: pause Spotify while recording
    "discord_client_id": "",  # your Discord application (see README)
    "discord_client_secret": "",
    "microphone_name": None,  # preferred over the index, which changes with USB
    "review_mode": False,  # learning phase: review box before pasting
    "review_timeout_seconds": 4,  # an untouched box pastes after this (0 = wait)
    "save_history": True,  # encrypted local history, needed to learn
    "save_audio": False,  # also keep the audio (benchmarks, fine-tuning)
    "history_retention_days": 30,
    "spark_url": None,  # LAN OpenAI-compatible endpoint for learning analysis
    "spark_model": None,  # None = first model the endpoint serves
    "spark_auto": True,  # analyse new corrections once a day when idle
    # Local transcription endpoint for Rémy (127.0.0.1 only, no review box,
    # no history): port number, or None to keep it off.
    "api_port": None,
}

LANGUAGE_LABELS = {"fr": "Français", "en": "English", "mix": "Mix FR + EN"}

MIN_RECORDING_SECONDS = 0.3

# The `keyboard` lib reports sided and LOCALIZED key names (on French Windows
# the right Alt is "alt gr", Shift is "maj", etc.). Collapse them so a hotkey
# like "ctrl+alt" matches any physical variant of those modifiers.
KEY_ALIASES = {
    "left ctrl": "ctrl", "right ctrl": "ctrl",
    "ctrl gauche": "ctrl", "ctrl droite": "ctrl", "ctrl droit": "ctrl",
    "left alt": "alt", "right alt": "alt", "alt gr": "alt",
    "alt gauche": "alt", "alt droite": "alt", "alt droit": "alt",
    "left shift": "shift", "right shift": "shift",
    "maj": "shift", "maj gauche": "shift", "maj droite": "shift",
    "left windows": "windows", "right windows": "windows",
}


def normalize_key(name):
    return KEY_ALIASES.get(name.lower(), name.lower())


VK_CODES = {"ctrl": (0x11,), "alt": (0x12,), "shift": (0x10,),
            "windows": (0x5B, 0x5C)}


def key_physically_down(name):
    """True if the (normalized) key is down right now; unknown keys: True."""
    codes = VK_CODES.get(name)
    if codes is None:
        return True
    return any(ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000
               for vk in codes)

def load_config():
    config = dict(DEFAULTS)
    if CONFIG_PATH.exists():
        try:
            config.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, OSError) as exc:
            print(f"[warn] Could not read config.json ({exc}), using defaults.")
    else:
        print("[warn] config.json not found, using defaults.")
    # "localhost" costs ~2s per request on Windows (IPv6 attempt first);
    # Ollama only listens on IPv4.
    config["ollama_url"] = config["ollama_url"].replace("localhost", "127.0.0.1")
    return config


def save_config(config):
    try:
        CONFIG_PATH.write_text(
            json.dumps(config, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    except OSError as exc:
        print(f"[warn] Could not save config.json: {exc}")


def make_icon_image(color):
    """Draws a small round microphone icon for the system tray."""
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse([4, 4, 60, 60], fill=color)
    d.rounded_rectangle([26, 14, 38, 36], radius=6, fill="white")
    d.line([32, 36, 32, 46], fill="white", width=4)
    d.line([22, 47, 42, 47], fill="white", width=4)
    return img


class HotkeyController:
    """Turns raw key events into start/stop decisions.

    Unlocked: push-to-talk (hold to record, release to send).
    Locked (pill padlock): the release after starting is ignored and recording
    continues hands-free; the next full press+release of the hotkey sends.
    A hotkey hold that also presses another key (e.g. AltGr+0 for "@" on
    AZERTY, since AltGr = Ctrl+Alt) never ends a hands-free recording.
    Stopping happens on release so no modifier is still down during Ctrl+V.
    """

    def __init__(self, hotkey_parts, get_state, is_locked, start, stop,
                 is_down=None):
        self.parts = hotkey_parts
        self.is_down = is_down  # physical key state, to recover lost key-ups
        self.down_since = {}
        self.get_state = get_state
        self.is_locked = is_locked
        self.start = start
        self.stop = stop
        self.pressed = set()
        self.held = False
        self.hands_free = False
        self.stop_pending = False
        self.other_key = False
        self.clean_release = False

    def handle(self, name, is_down):
        name = normalize_key(name)
        now = time.monotonic()
        if is_down:
            self.pressed.add(name)
            self.down_since.setdefault(name, now)
        else:
            self.pressed.discard(name)
            self.down_since.pop(name, None)
        if self.is_down is not None:
            # A key-up can be lost (secure desktop, elevated window, sleep):
            # that key then counts as held forever and the hotkey goes dead.
            stale = {k for k in self.pressed
                     if k != name and now - self.down_since[k] > 1.5
                     and not self.is_down(k)}
            if stale:
                self.pressed -= stale
                for k in stale:
                    del self.down_since[k]
                print(f"[warn] Recovered stuck keys: {sorted(stale)}")
        held = self.parts <= self.pressed
        press, release = held and not self.held, self.held and not held
        self.held = held
        if press:
            self.other_key = False
        elif held and is_down and name not in self.parts:
            self.other_key = True
        # A press + release of the hotkey alone (not AltGr typing a character).
        self.clean_release = release and not self.other_key

        state = self.get_state()
        if state == "idle" and press:
            self.hands_free = self.stop_pending = False
            self.start()
        elif state == "recording":
            if press and self.hands_free:
                self.stop_pending = True
            elif release:
                if self.stop_pending:
                    self.stop_pending = False
                    if not self.other_key:
                        self.stop()
                elif self.hands_free:
                    pass
                elif self.is_locked():
                    self.hands_free = True
                    print("[rec ] Hands-free: press the hotkey again to send.")
                else:
                    self.stop()


class Recorder:
    """Records mic audio to RAM via a sounddevice callback."""

    def __init__(self, sample_rate, device, levels=None):
        self.sample_rate = sample_rate
        self.device = device
        self.levels = levels  # optional deque fed with RMS for the overlay
        self._chunks = []
        self._stream = None

    def _callback(self, indata, frames, time_info, status):
        if status:
            print(f"[warn] Audio status: {status}")
        self._chunks.append(indata.copy())
        if self.levels is not None:
            self.levels.append(float(np.sqrt((indata ** 2).mean())))

    def start(self):
        self._chunks = []
        self._stream = sd.InputStream(
            samplerate=self.sample_rate,
            channels=1,
            dtype="float32",
            device=self.device,
            callback=self._callback,
        )
        try:
            self._stream.start()
        except sd.PortAudioError:
            self._stream.close()
            self._stream = None
            raise

    def switch_device(self, device):
        """Applies a new input device immediately, even mid-recording.

        Audio already captured is kept; the stream is reopened on the new
        device and keeps appending to the same buffer.
        """
        self.device = device
        if self._stream is None:
            return
        self._stream.stop()
        self._stream.close()
        self._stream = None
        try:
            self._stream = sd.InputStream(
                samplerate=self.sample_rate,
                channels=1,
                dtype="float32",
                device=device,
                callback=self._callback,
            )
            self._stream.start()
        except sd.PortAudioError as exc:
            print(f"[error] Could not switch microphone mid-recording: {exc}")

    def snapshot(self, seconds):
        """Last `seconds` of the ongoing recording, without stopping it."""
        need = int(seconds * self.sample_rate)
        tail, total = [], 0
        for chunk in reversed(list(self._chunks)):
            tail.append(chunk)
            total += len(chunk)
            if total >= need:
                break
        if not tail:
            return np.zeros(0, dtype=np.float32)
        return np.concatenate(tail[::-1]).flatten()[-need:]

    def stop(self):
        """Stops the stream and returns the recording as a 1-D float32 array."""
        if self._stream is not None:
            self._stream.stop()
            self._stream.close()
            self._stream = None
        if not self._chunks:
            return np.zeros(0, dtype=np.float32)
        audio = np.concatenate(self._chunks)
        self._chunks = []
        return audio.flatten()


def add_cuda_dll_dirs():
    """Makes pip-installed CUDA DLLs (nvidia-cublas/cudnn-cu12) findable.

    On Windows ctranslate2 needs cuBLAS/cuDNN on the DLL search path; the pip
    packages ship them under site-packages/nvidia/*/bin.
    """
    locations = []
    spec = importlib.util.find_spec("nvidia")
    if spec is not None and spec.submodule_search_locations:
        locations.extend(Path(p) for p in spec.submodule_search_locations)
    if getattr(sys, "frozen", False):  # bundled by PyInstaller
        locations.append(Path(getattr(sys, "_MEIPASS", APP_DIR)) / "nvidia")
        locations.append(APP_DIR / "_internal" / "nvidia")
    for location in locations:
        if not location.is_dir():
            continue
        for bin_dir in location.glob("*/bin"):
            if any(bin_dir.glob("*.dll")):
                os.add_dll_directory(str(bin_dir))
                os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ["PATH"]


def load_whisper(config):
    """Loads the Whisper model, falling back to CPU if the GPU is unusable.

    device="auto" picks CUDA when an NVIDIA GPU is present, but failures
    (missing/incompatible CUDA libs) only surface on the first transcription,
    so we warm up with a short silence to catch that at startup. The CPU
    fallback forces int8: float16 is a GPU compute type.
    """
    add_cuda_dll_dirs()
    attempts = [("auto", config["whisper_compute_type"]), ("cpu", "int8")]
    for device, compute_type in attempts:
        try:
            model = WhisperModel(
                config["whisper_model"],
                device=device,
                compute_type=compute_type,
            )
            warmup = np.zeros(8000, dtype=np.float32)
            segments, _ = model.transcribe(warmup, vad_filter=False)
            list(segments)
            return model
        except Exception as exc:
            if device == "cpu":
                print(f"[error] Could not load Whisper model: {exc}")
                sys.exit(1)
            print(f"[warn] GPU unusable ({exc}), falling back to CPU (int8).")
    return None  # unreachable


# Whisper was trained on YouTube subtitles: on silence or room noise it
# invents these sign-off lines. Long hands-free recordings are full of pauses.
HALLUCINATION_PATTERNS = (
    "merci d'avoir regardé", "merci de m'avoir regardé", "sous-titr",
    "amara.org", "abonnez-vous", "vous abonner", "thanks for watching",
    "thank you for watching", "subscribe to",
)
HALLUCINATION_MAX_WORDS = 12  # longer segments are kept: likely real speech

# Anti-hallucination decoding: cut silences aggressively before decoding,
# don't let one invented line seed the next window, and skip segments
# surrounded by long silence.
WHISPER_OPTIONS = {
    "vad_filter": True,
    "vad_parameters": {"min_silence_duration_ms": 500, "speech_pad_ms": 300},
    "condition_on_previous_text": False,
    "word_timestamps": True,
    "hallucination_silence_threshold": 2.0,
}


# Retry settings when the strict pass drops speech: Whisper skips a whole
# 30 s window it judges "probably silent" with low confidence, which happens
# with distant or mumbled speech (e.g. walking around with a wireless headset).
RELAXED_WHISPER_OPTIONS = {
    "vad_filter": True,
    "condition_on_previous_text": False,
    "no_speech_threshold": None,
}
MIN_WORDS_PER_SPEECH_SECOND = 1.0  # normal speech is ~2.5 words per second


def speech_seconds(audio, sample_rate=16000):
    stamps = get_speech_timestamps(
        audio, VadOptions(min_silence_duration_ms=500), sampling_rate=sample_rate)
    return sum(s["end"] - s["start"] for s in stamps) / sample_rate


def join_segments(segments, hotwords=None):
    hot = set(re.findall(r"[\w'’-]+", hotwords.lower())) if hotwords else set()
    kept = []
    for segment in segments:
        text = segment.text.strip()
        lowered = text.lower().replace("’", "'")
        if (len(text.split()) <= HALLUCINATION_MAX_WORDS
                and any(p in lowered for p in HALLUCINATION_PATTERNS)):
            print("[info] Dropped a hallucinated sign-off segment.")
            continue
        # On silence Whisper may read the hotword list back: drop such echoes.
        seg_words = re.findall(r"[\w'’-]+", lowered)
        if (hot and len(seg_words) >= 3
                and sum(w in hot for w in seg_words) >= 0.8 * len(seg_words)):
            print("[info] Dropped a segment echoing the vocabulary list.")
            continue
        kept.append(text)
    return " ".join(kept).strip()


def transcribe(model, audio, hotwords=None, language="mix"):
    # hotwords bias every 30 s window toward the vocabulary's spellings;
    # initial_prompt only reached the first window of long dictations.
    forced = language if language in ("fr", "en") else None
    segments, info = model.transcribe(
        audio, language=forced, hotwords=hotwords, **WHISPER_OPTIONS
    )
    text = join_segments(segments, hotwords)
    if forced is None and text and info.language not in ("fr", "en"):
        # Mix mode: short clips get misdetected (e.g. Japanese). Constrain the
        # choice to fr/en using the detection probabilities and redo the pass.
        probs = dict(info.all_language_probs or [])
        best = "fr" if probs.get("fr", 0.0) >= probs.get("en", 0.0) else "en"
        print(f"[info] Detected '{info.language}', constraining to '{best}' "
              f"(mix mode).")
        segments, info = model.transcribe(
            audio, language=best, hotwords=hotwords, **WHISPER_OPTIONS
        )
        text = join_segments(segments, hotwords)
    speech = speech_seconds(audio) if len(audio) > 3 * 16000 else 0.0
    if speech >= 2.0 and len(text.split()) < speech * MIN_WORDS_PER_SPEECH_SECOND:
        segments, _ = model.transcribe(
            audio, language=info.language if info.language in ("fr", "en")
            else forced, **RELAXED_WHISPER_OPTIONS)
        retry = join_segments(segments)
        print(f"[warn] Transcript looked incomplete ({len(text.split())} words "
              f"for {speech:.0f}s of speech); relaxed retry gave "
              f"{len(retry.split())} words.")
        if len(retry.split()) > len(text.split()):
            text = retry
    if text:
        print(f"[info] Language: {info.language} "
              f"(p={info.language_probability:.2f})")
    return text, info.language


# Spoken end-of-dictation commands: "... à demain. Colibri, envoie."
# "Colibri" sounds like no common word, so ordinary sentences never trigger;
# only the very last words spoken count, and repeated commands are all removed
# ("colibri envoyé, colibri envoyé"). The lists hold every spelling Whisper
# has produced or plausibly will, accent-free and lower-case; fuzzy matching
# catches the rest.
VOICE_WAKE_WORD = "colibri"
VOICE_WAKE_WORDS = {
    "colibri", "colibris", "colibrie", "colibries", "colibry", "colibrit",
    "colibrix", "collibri", "collibris", "coliberi", "colibre", "colibres",
    "kolibri", "kolibris", "kollibri", "calibri", "callibri", "calibris",
    "colibrı", "colibrì",
}
VOICE_WAKE_SPLITS = {
    ("coli", "bri"), ("colis", "bri"), ("colli", "bri"), ("colie", "bri"),
    ("cali", "bri"), ("kali", "bri"), ("koli", "bri"), ("co", "libri"),
    ("col", "libri"), ("cole", "libri"), ("colle", "libri"),
    ("call", "libri"), ("kol", "libri"), ("ko", "libri"), ("cot", "libri"),
    ("colin", "bri"), ("coli", "brie"), ("coli", "brit"),
}
VOICE_PASTE_WORDS = {
    "colle", "colles", "collent", "coller", "collez", "collee", "collees",
    "col", "cols", "cole", "coles", "colee", "kol", "kole", "kolle", "call",
    "calle", "coal", "cool", "colla", "paste", "pasted", "paste",
}
VOICE_SEND_WORDS = {
    "envoie", "envoies", "envoient", "envoi", "envois", "envoit", "envoix",
    "envoye", "envoyee", "envoyes", "envoyees", "envoyer", "envoyez",
    "anvoi", "anvoie", "anvoye", "envoyons", "send", "sent", "sends",
}
VOICE_SEND_SPLITS = {
    ("en", "voie"), ("en", "voix"), ("en", "vois"), ("en", "voit"),
    ("en", "voi"), ("en", "voye"), ("en", "voyer"), ("en", "voyez"),
    ("an", "voie"), ("an", "voix"), ("en", "vouah"), ("au", "revoir"),
}
VOICE_OBJECT_WORDS = {"ca", "le", "la", "les",  # "colle ça", "envoie-le"
                      "it", "this", "that"}     # "send it", "paste this"
VOICE_TAIL_SECONDS = 4.0
VOICE_SILENCE_SECONDS = 0.6  # silence required after the command (live check)
VOICE_CHECK_INTERVAL = 1.0


def _plain(word):
    decomposed = unicodedata.normalize("NFKD", word.lower())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def _is_wake(word):
    return (word in VOICE_WAKE_WORDS
            or SequenceMatcher(None, word, VOICE_WAKE_WORD).ratio() >= 0.8)


def _verb(word):
    if not word or _is_wake(word):
        return None
    if word in VOICE_PASTE_WORDS:
        return "paste"
    if word in VOICE_SEND_WORDS:
        return "send"
    if word.startswith(("coll", "kol")):
        return "paste"
    if word.startswith(("envo", "anvo")):
        return "send"
    return None


def _wake_start(words, end):
    """Index where a wake word ending at `end` starts, or None."""
    if end >= 1 and (words[end - 1], words[end]) in VOICE_WAKE_SPLITS:
        return end - 1
    if end >= 0 and _is_wake(words[end]):
        return end
    # Unlisted split ("Call Libri"): the first half must itself sound like
    # the start of the wake word, so a real word before it ("ok") is kept.
    if (end >= 1 and SequenceMatcher(None, words[end - 1],
                                     VOICE_WAKE_WORD[:4]).ratio() >= 0.5
            and _is_wake(words[end - 1] + words[end])):
        return end - 1
    return None


def _command_at_end(words):
    """(command, index of its first word) if `words` ends with a command."""
    n = len(words)
    for end in (n, n - 1):
        if end < n and words[n - 1] not in VOICE_OBJECT_WORDS:
            continue
        if end >= 2 and (words[end - 2], words[end - 1]) in VOICE_SEND_SPLITS:
            command, verb_start = "send", end - 2
        elif end >= 1 and _verb(words[end - 1]):
            command, verb_start = _verb(words[end - 1]), end - 1
        else:
            continue
        start = _wake_start(words, verb_start - 1)
        if start is not None:
            return command, start
    last = words[-1] if n else ""
    for size in range(5, 9):  # merged into one token: "colibricol"
        if len(last) > size and _is_wake(last[:size]) and _verb(last[size:]):
            return _verb(last[size:]), n - 1
    return None


def extract_voice_command(text, assume_command=None):
    """Splits trailing voice command(s) off the transcript.

    Returns (text_without_command, "paste" | "send" | None). When the live
    check already heard a command (`assume_command`), the trailing command
    words are removed even if this transcription spelled them oddly.
    """
    tokens = list(re.finditer(r"\w+", text))
    words = [_plain(t.group()) for t in tokens]
    command, cut = None, len(words)
    while cut:
        found = _command_at_end(words[:cut])
        if not found:
            break
        command = command or found[0]  # the last command spoken decides
        cut = found[1]
    if command is None and assume_command:
        command = assume_command
        n = len(words)
        cut = next((i for i in range(n - 1, max(n - 5, -1), -1)
                    if _is_wake(words[i])), max(n - 2, 0))
        print("[warn] Command spelled differently in the final transcript; "
              "trailing words removed.")
    if command is None:
        return text, None
    if cut == 0:
        return "", command
    return text[:tokens[cut].start()].rstrip(" ,;:-\u2013\u2014\n"), command


def detect_live_voice_command(model, tail, language, sample_rate):
    """Looks for a command at the end of the last seconds of a hands-free
    recording, followed by a short silence. Returns "paste", "send" or None.
    """
    segments, _ = model.transcribe(
        tail, language=language if language in ("fr", "en") else "fr",
        beam_size=1, vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 300},
        condition_on_previous_text=False, word_timestamps=True,
    )
    words = [w for segment in segments for w in (segment.words or [])]
    if len(words) < 2:
        return None
    _, command = extract_voice_command("".join(w.word for w in words))
    if command is None:
        return None
    if words[-1].end > len(tail) / sample_rate - VOICE_SILENCE_SECONDS:
        return None  # still talking right after the command words
    return command


def clean_with_ollama(text, config, language=None, terms=()):
    """Faithful cleanup (see fidelity.py). Returns (text, refused edits), or
    None if Ollama failed."""
    url = config["ollama_url"].rstrip("/") + "/api/chat"
    payload = {
        "model": config["ollama_model"],
        "messages": fidelity.build_messages(text, terms, language),
        "stream": False,
        "keep_alive": config.get("ollama_keep_alive", -1),
        "options": {"temperature": 0},
    }
    if config["ollama_model"].startswith("qwen3"):
        payload["think"] = False
    # A slow or stuck Ollama must never freeze dictation: fall back to the
    # raw transcript after a short wait that grows with the text length.
    timeout = 10 + len(text.split()) / 20
    try:
        response = OLLAMA_SESSION.post(url, json=payload, timeout=timeout)
        response.raise_for_status()
        cleaned = response.json()["message"]["content"].strip()
    except (requests.RequestException, KeyError, ValueError) as exc:
        print(f"[warn] Ollama cleanup failed ({exc}), using raw transcript.")
        return None
    # Models sometimes wrap their answer in quotes despite instructions.
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in "\"'":
        cleaned = cleaned[1:-1].strip()
    if not cleaned:
        return None
    return fidelity.constrain(text, cleaned, terms)


def play_sound(config, name):
    if not config.get("sounds", True):
        return
    path = RESOURCE_DIR / "sons" / f"{name}.wav"
    try:
        winsound.PlaySound(str(path), winsound.SND_FILENAME
                           | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
    except RuntimeError as exc:
        print(f"[warn] Could not play sound {name}: {exc}")


def paste_text(text, paste_delay_ms, on_pasted=None):
    """Pastes through the clipboard. The text is kept out of the Win+V
    history and cloud sync, and the previous clipboard comes back in every
    format (images, files...), not just text."""
    try:
        saved = clipboard_win.snapshot()
    except OSError as exc:
        print(f"[warn] Could not save the clipboard ({exc}).")
        saved = None
    clipboard_win.set_private_text(text)
    time.sleep(0.05)
    keyboard.send("ctrl+v")
    if on_pasted:
        on_pasted()
    time.sleep(paste_delay_ms / 1000)
    if saved is not None:
        try:
            clipboard_win.restore(saved)
        except OSError as exc:
            print(f"[warn] Could not restore the clipboard ({exc}).")


def list_input_devices():
    """Returns [(index, name)] of input devices, deduplicated by name.

    Windows exposes each mic through several host APIs (MME, DirectSound,
    WASAPI...); we only keep the host API of the default input to avoid
    listing every mic 3-4 times.
    """
    devices = sd.query_devices()
    try:
        default_input = sd.default.device[0]
        hostapi = devices[default_input]["hostapi"] if default_input >= 0 else None
    except (TypeError, IndexError):
        hostapi = None
    result, seen = [], set()
    for index, device in enumerate(devices):
        if device["max_input_channels"] <= 0:
            continue
        if hostapi is not None and device["hostapi"] != hostapi:
            continue
        name = device["name"].strip()
        if name in seen or "Mappeur de sons" in name or "Sound Mapper" in name:
            continue
        seen.add(name)
        result.append((index, name))
    return result


def refresh_audio_devices():
    """PortAudio reads the device list once; reload it so a mic that
    reconnected (new index, new name) is seen. Only call with no stream open."""
    sd._terminate()
    sd._initialize()


def mic_key(name):
    """Comparable form of a mic name. Windows renames a USB interface each
    time it reconnects ('Input (SSL 2+…' → 'Input (6- SSL 2+…' → 'Input (3-
    SSL 2+…', e.g. when Reaper resets it) and MME cuts names at 31 chars."""
    return re.sub(r"\(\d+- ", "(", name.strip())


def same_mic(a, b):
    a, b = mic_key(a), mic_key(b)
    return a.startswith(b) or b.startswith(a)


def resolve_microphone(config):
    """Device index of the chosen mic, found by name first (indices change
    when USB devices come and go), or None for the system default."""
    name = config.get("microphone_name")
    if name:
        for attempt in range(2):
            for index, device_name in list_input_devices():
                if same_mic(device_name, name):
                    return index
            if attempt == 0:
                refresh_audio_devices()  # the mic may have reconnected
        print(f"[warn] Microphone '{name}' not found, using the default one.")
        return None
    index = config.get("microphone_device")
    if index is None:
        return None
    try:
        sd.query_devices(index, kind="input")
        return index
    except (sd.PortAudioError, ValueError):
        return None


def check_microphone(config):
    """Logs the mic in use. A missing mic (wireless headset still off at
    login) is not fatal: recording retries when the hotkey is pressed."""
    try:
        device = sd.query_devices(resolve_microphone(config), kind="input")
        print(f"[info] Microphone: {device['name']}")
    except (sd.PortAudioError, ValueError) as exc:
        print(f"[warn] No microphone yet ({exc}); will retry when recording.")


def warm_up_ollama(config):
    """Loads the cleanup model in the background so the first dictation is fast.

    At login the app can start before Ollama, so retry for a couple of minutes.
    A /api/generate call without a prompt just loads the model.
    """
    url = config["ollama_url"].rstrip("/") + "/api/generate"
    payload = {"model": config["ollama_model"],
               "keep_alive": config.get("ollama_keep_alive", -1)}
    deadline = time.time() + 120
    while time.time() < deadline:
        try:
            OLLAMA_SESSION.post(url, json=payload, timeout=120).raise_for_status()
            print(f"[info] Ollama model '{config['ollama_model']}' warmed up.")
            return
        except requests.ConnectionError:
            time.sleep(5)
        except requests.RequestException as exc:
            print(f"[warn] Ollama warm-up failed: {exc}")
            return


def check_ollama(config):
    """Warns (without exiting) if Ollama or the model is unavailable."""
    if not config["ollama_enabled"]:
        print("[info] Ollama cleanup disabled, raw transcripts will be pasted.")
        return
    try:
        response = OLLAMA_SESSION.get(
            config["ollama_url"].rstrip("/") + "/api/tags", timeout=3
        )
        response.raise_for_status()
        models = [m["name"] for m in response.json().get("models", [])]
    except (requests.RequestException, ValueError) as exc:
        print(f"[warn] Ollama unreachable ({exc}). Raw transcripts will be pasted.")
        return
    wanted = config["ollama_model"]
    if not any(name == wanted or name.split(":")[0] == wanted for name in models):
        print(f"[warn] Model '{wanted}' not found in Ollama. "
              f"Run: ollama pull {wanted}")
    else:
        print(f"[info] Ollama ready with model '{wanted}'.")


def open_private_store(config):
    """Encrypted history; the old plain-text log is migrated into it once.
    Runs before the log file is opened, so it can be rewritten."""
    if not config.get("save_history", True):
        return None, []
    notes = []
    try:
        store = PrivateStore(retention_days=config.get("history_retention_days", 30))
        moved = migrate_plain_log(APP_DIR / "dictation.log", store)
        if moved:
            notes.append(f"[info] Moved {moved} dictations from the log into "
                         f"the encrypted history.")
        dropped = store.purge_old()
        if dropped:
            notes.append(f"[info] Deleted {dropped} dictations older than "
                         f"{store.retention_days} days.")
        return store, notes
    except OSError as exc:
        return None, [f"[warn] Private history unavailable ({exc})."]


def main():
    ensure_single_instance()  # before touching the log or the history
    config = load_config()
    store, notes = open_private_store(config)
    setup_frozen_logging()
    for note in notes:
        print(note)
    vocabulary = Vocabulary(extra_terms=config.get("dictionary", []))
    check_microphone(config)
    check_ollama(config)
    if config["ollama_enabled"]:
        threading.Thread(target=warm_up_ollama, args=(config,),
                         daemon=True).start()

    print(f"[info] Loading Whisper model '{config['whisper_model']}' "
          f"({config['whisper_compute_type']})...")
    model = load_whisper(config)
    print("[info] Whisper model loaded.")
    if config.get("api_port"):
        try:
            local_api.start(config["api_port"], {
                "vocabulary": vocabulary,
                "transcribe": lambda audio, hotwords, language:
                    transcribe(model, audio, hotwords, language),
                "extract_command": extract_voice_command,
                "clean": lambda text, language, terms:
                    clean_with_ollama(text, config, language, terms)
                    if config["ollama_enabled"] else None,
                "voice_commands": config.get("voice_commands", True),
                "language": lambda: config["language"],
                "decode": lambda f: decode_audio(f, sampling_rate=config["sample_rate"]),
                "model_name": config["whisper_model"],
            })
        except OSError as exc:
            print(f"[warn] Local transcription API not started: {exc}")

    levels = collections.deque(maxlen=64)
    quit_event = threading.Event()
    discord = DiscordMuter(config, save_config)
    spotify = SpotifyPauser()
    if config.get("discord_mute", False):
        discord.warm_up()
    # Last transcript, RAM only, purged after transcript_ttl_seconds so the
    # pill's resend button can paste it again.
    last_transcript = {"text": None, "at": 0.0}
    if os.environ.get("DICTEE_LAST_TRANSCRIPT"):  # test hook
        last_transcript.update(text=os.environ["DICTEE_LAST_TRANSCRIPT"],
                               at=time.time())
    recorder = Recorder(config["sample_rate"], resolve_microphone(config),
                        levels)
    hotkey = config["hotkey"]
    hotkey_parts = {normalize_key(p.strip()) for p in hotkey.split("+")}
    debug_keys = "--debug-keys" in sys.argv
    # idle -> recording -> processing (pill shown) -> [review (box shown)]
    # -> idle;  pasting (hidden) is the resend path.
    state = {"value": "idle"}
    # Each start, cancel and resend opens a new session. Background work only
    # pastes and resets the state if its session is still the current one.
    session = {"id": 0}
    lock = threading.RLock()
    ui = {"root": None, "review": None}
    spark = {"busy": False}

    icons = {
        "idle": make_icon_image("#3B82F6"),        # blue
        "recording": make_icon_image("#EF4444"),   # red
        "processing": make_icon_image("#F59E0B"),  # orange
    }
    icons["pasting"] = icons["review"] = icons["processing"]
    tray = pystray.Icon("dictation", icons["idle"], "Dictée locale")

    def set_state(value):
        state["value"] = value
        tray.icon = icons[value]

    def on_tk(function):
        if ui["root"] is not None:
            ui["root"].after(0, function)

    def set_language(mode):
        def handler(icon, item):
            config["language"] = mode
            save_config(config)
            print(f"[info] Langue: {LANGUAGE_LABELS[mode]}")
        return handler

    def toggle_review(icon, item):
        config["review_mode"] = not config.get("review_mode", False)
        save_config(config)
        print(f"[info] Review box {'on' if config['review_mode'] else 'off'}.")

    def open_history(icon, item):
        if store is not None:
            on_tk(lambda: show_history(ui["root"], store))

    def clear_history(icon, item):
        def ask():
            from tkinter import messagebox
            if messagebox.askyesno(
                    "Dictée locale",
                    "Effacer tout l'historique chiffré (textes et audio) ?\n"
                    "C'est définitif.", parent=ui["root"]):
                store.clear()
                print("[info] Private history cleared by the user.")
        if store is not None:
            on_tk(ask)

    def run_spark(icon=None, item=None):
        if spark["busy"] or store is None or not config.get("spark_url"):
            return
        spark["busy"] = True

        def work():
            try:
                added = spark_learning.analyse(store, vocabulary,
                                               config["spark_url"],
                                               config.get("spark_model"))
                vocabulary.data["spark_last"] = time.time()
                vocabulary.save()
                print(f"[info] Spark analysis: {added} rule proposal(s).")
            except Exception as exc:
                print(f"[warn] Spark analysis failed ({exc}).")
            finally:
                spark["busy"] = False
        threading.Thread(target=work, daemon=True).start()

    def spark_scheduler():
        """Once a day, when idle and there are new corrections to learn from."""
        while not quit_event.wait(1800):
            if not (config.get("spark_auto", True) and config.get("spark_url")):
                continue
            if time.time() - vocabulary.data.get("spark_last", 0) < 20 * 3600:
                continue
            if state["value"] == "idle":
                run_spark()

    def quit_app(icon, item):
        discord.restore()
        discord.disconnect()
        spotify.restore()
        keyboard.unhook_all()
        tray.stop()
        quit_event.set()  # the overlay's tick loop closes the tk mainloop

    def restart_app(icon, item):
        # The new instance waits for this one to release the single-instance
        # mutex (--restart), so it can be started before we quit.
        subprocess.Popen(relaunch_command(), cwd=str(APP_DIR),
                         creationflags=subprocess.DETACHED_PROCESS)
        print("[info] Restarting.")
        quit_app(icon, item)

    tray.menu = pystray.Menu(
        pystray.MenuItem(f"Dictée locale — maintenir {hotkey}", None,
                         enabled=False),
        pystray.Menu.SEPARATOR,
        *(pystray.MenuItem(
            LANGUAGE_LABELS[mode], set_language(mode), radio=True,
            checked=(lambda m: lambda item: config["language"] == m)(mode))
          for mode in ("fr", "en", "mix")),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Relecture avant collage", toggle_review,
                         checked=lambda item: config.get("review_mode", False)),
        pystray.MenuItem("Historique…", open_history,
                         enabled=lambda item: store is not None),
        pystray.MenuItem("Analyser mes corrections (Spark)", run_spark,
                         enabled=lambda item: bool(config.get("spark_url"))),
        pystray.MenuItem("Effacer l'historique…", clear_history,
                         enabled=lambda item: store is not None),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Redémarrer", restart_app),
        pystray.MenuItem("Quitter", quit_app),
    )

    def is_current(my_id):
        return session["id"] == my_id

    def finish(my_id):
        with lock:
            if is_current(my_id):
                set_state("idle")

    def wait_hotkey_release(limit=10.0):
        """No modifier may still be down when Ctrl+V is sent."""
        deadline = time.time() + limit
        while controller.held and time.time() < deadline:
            time.sleep(0.02)
        return not controller.held

    def ask_review(heard, proposed, send):
        """Shows the review box and waits: (text, how) or (None, "cancel")."""
        done, result = threading.Event(), {}

        def on_done(text, how):
            result.update(text=text, how=how)
            done.set()
        on_tk(lambda: ui["review"].show(
            heard, proposed, on_done,
            timeout=config.get("review_timeout_seconds", 4), send=send))
        done.wait()
        return result["text"], result["how"]

    def remember(record, audio):
        """Learns from the user's edits and stores the dictation encrypted."""
        if record.get("edited"):
            learned = vocabulary.learn(record["proposed"], record["final"])
            if learned:
                print(f"[info] Learned {len(learned)} correction(s).")
        if store is not None:
            try:
                store.add(record, audio if config.get("save_audio") else None,
                          config["sample_rate"])
            except OSError as exc:
                print(f"[warn] Could not save to the private history ({exc}).")

    def process(audio, my_id, live_command=None):
        try:
            duration = len(audio) / config["sample_rate"]
            if duration < MIN_RECORDING_SECONDS:
                print("[info] Recording too short, ignoring.")
                return
            print(f"[info] Transcribing {duration:.1f}s of audio...")
            text, language = transcribe(model, audio, vocabulary.hotwords(),
                                        config["language"])
            command = None
            if config.get("voice_commands", True):
                text, command = extract_voice_command(
                    text, assume_command=live_command)
                last_words = re.findall(r"\w+", text)[-3:]
                if not command and any(_is_wake(_plain(w)) for w in last_words):
                    print("[warn] Wake word heard but no command understood.")
                if command:
                    print(f"[info] Voice command: {command}")
            if not is_current(my_id):
                print("[info] Dictation cancelled.")
                return
            if not text and command != "send":
                print("[info] Nothing transcribed, skipping paste.")
                return
            if text:
                heard = text
                print(f"[raw ] {len(heard.split())} words")
                text, fixes = vocabulary.apply_rules(text)
                if fixes:
                    print(f"[info] Vocabulary fixed {fixes} word(s).")
                proposed = text
                if config["ollama_enabled"]:
                    result = clean_with_ollama(text, config, language,
                                               vocabulary.terms())
                    if result:
                        proposed, refused = result
                        print(f"[clean] {len(proposed.split())} words"
                              + (f", {refused} rewrite(s) refused" if refused else ""))
                if not is_current(my_id):
                    print("[info] Dictation cancelled.")
                    return
                final, how = proposed, None
                if config.get("review_mode", False):
                    with lock:
                        if not is_current(my_id):
                            return
                        set_state("review")
                    final, how = ask_review(heard, proposed, command == "send")
                    if final is None or not is_current(my_id):
                        print("[info] Dictation cancelled in review.")
                        return
                    print(f"[info] Review: validated ({how})"
                          + (", edited." if final != proposed else "."))
                wait_hotkey_release()
                # On send, the send sound (click + gust) replaces the click.
                paste_text(final, config["paste_delay_ms"],
                           on_pasted=None if command == "send"
                           else lambda: play_sound(config, "coller"))
                last_transcript.update(text=final, at=time.time())
                print("[info] Pasted.")
                remember({"heard": heard, "proposed": proposed, "final": final,
                          "language": language, "duration": round(duration, 1),
                          "command": command, "validated_by": how,
                          "edited": how is not None and final != proposed,
                          "asr": config["whisper_model"],
                          "cleanup": config["ollama_model"]
                          if config["ollama_enabled"] else None}, audio)
            if command == "send":
                keyboard.send("enter")
                play_sound(config, "envoyer")
                print("[info] Sent (Enter).")
        except Exception as exc:
            print(f"[error] Dictation failed: {type(exc).__name__}: {exc}")
        finally:
            finish(my_id)

    def start_recording():
        with lock:
            if state["value"] != "idle":
                return
            session["id"] += 1
            my_id = session["id"]
            set_state("recording")
            recorder.device = resolve_microphone(config)
            try:
                recorder.start()
            except sd.PortAudioError as exc:
                # The list may be stale (mic reconnected since): reload it,
                # retry the chosen mic, then fall back to the default one.
                print(f"[warn] Microphone failed ({exc}), reloading devices.")
                refresh_audio_devices()
                started = False
                for device in dict.fromkeys((resolve_microphone(config), None)):
                    recorder.device = device
                    try:
                        recorder.start()
                        started = True
                        break
                    except sd.PortAudioError as exc2:
                        exc = exc2
                if not started:
                    print(f"[error] Could not start recording: {exc}")
                    set_state("idle")
                    return
        print("[rec ] Recording... release the hotkey to stop.")
        if config.get("discord_mute", False):
            discord.engage()
        if config.get("spotify_pause", False):
            spotify.engage()
        if config.get("voice_commands", True):
            threading.Thread(target=watch_voice_commands, args=(my_id,),
                             daemon=True).start()

    def stop_recording(live_command=None, my_id=None):
        with lock:
            if state["value"] != "recording":
                return
            if my_id is not None and not is_current(my_id):
                return
            my_id = session["id"]
            set_state("processing")
            audio = recorder.stop()
        discord.release()
        spotify.release()
        threading.Thread(target=process, args=(audio, my_id, live_command),
                         daemon=True).start()

    def cancel():
        with lock:
            if state["value"] not in ("recording", "processing"):
                return
            if state["value"] == "recording":
                recorder.stop()
            session["id"] += 1
            set_state("idle")
        discord.release()
        spotify.release()
        print("[info] Dictation cancelled.")

    def resend():
        with lock:
            if state["value"] != "recording" or not last_transcript["text"]:
                return
            recorder.stop()
            session["id"] += 1
            my_id = session["id"]
            set_state("pasting")
        discord.release()
        spotify.release()
        threading.Thread(target=paste_last, args=(my_id,), daemon=True).start()

    def paste_last(my_id):
        try:
            # Clicked while holding the hotkey: wait for the release so no
            # modifier is still down during Ctrl+V.
            released = wait_hotkey_release()
            text = last_transcript["text"]
            if not released or not text or not is_current(my_id):
                print("[info] Resend skipped.")
                return
            paste_text(text, config["paste_delay_ms"],
                       on_pasted=lambda: play_sound(config, "coller"))
            last_transcript["at"] = time.time()  # resend refreshes the window
            print("[info] Resent last transcript.")
        finally:
            finish(my_id)

    def watch_voice_commands(my_id):
        last_check = 0.0
        while True:
            time.sleep(0.2)
            if state["value"] != "recording" or not is_current(my_id):
                return
            # Push-to-talk reads the command from the final transcript on
            # release; the live check is only for hands-free dictation.
            if not controller.hands_free or controller.held:
                continue
            if time.monotonic() - last_check < VOICE_CHECK_INTERVAL:
                continue
            last_check = time.monotonic()
            tail = recorder.snapshot(VOICE_TAIL_SECONDS)
            if len(tail) < 1.5 * config["sample_rate"]:
                continue
            try:
                command = detect_live_voice_command(
                    model, tail, config["language"], config["sample_rate"])
            except Exception as exc:
                print(f"[warn] Voice command check failed: {exc}")
                return
            if command:
                print(f"[info] Voice command heard: {command}")
                play_sound(config, "colibri")  # instant acknowledgement
                stop_recording(live_command=command, my_id=my_id)
                return

    controller = HotkeyController(
        hotkey_parts,
        get_state=lambda: state["value"],
        is_locked=lambda: config.get("hands_free_lock", False),
        start=start_recording,
        stop=stop_recording,
        is_down=key_physically_down,
    )

    def on_key_event(event):
        if not event.name:
            return
        controller.handle(event.name, event.event_type == keyboard.KEY_DOWN)
        # Pressing and releasing the hotkey validates an open review box. Not
        # on press: AltGr is Ctrl+Alt, and typing "@" or "€" in the box must
        # not paste it.
        if state["value"] == "review" and controller.clean_release and ui["review"]:
            on_tk(ui["review"].validate)
        if debug_keys:
            print(f"[keys] {event.event_type:<4} {event.name!r:<16} "
                  f"held={sorted(controller.pressed)}")

    keyboard.hook(on_key_event)

    # Entrée / Échap answer a shown review box even though keyboard focus is
    # still in the target app: they are blocked there and act on the box.
    # Every other time they pass through untouched.
    enter_codes = set(keyboard.key_to_scan_codes("enter"))
    blocked_downs = set()

    def on_review_key(event):
        try:
            if event.event_type == keyboard.KEY_UP:
                if event.scan_code in blocked_downs:
                    blocked_downs.discard(event.scan_code)
                    return False
                return True
            key = "enter" if event.scan_code in enter_codes else "esc"
            if ui["review"] is not None and ui["review"].intercept(key):
                blocked_downs.add(event.scan_code)
                return False
        except Exception as exc:  # never swallow keys because of a bug
            print(f"[warn] Review key hook: {exc}")
        return True

    for review_key in ("enter", "esc"):
        keyboard.hook_key(review_key, on_review_key, suppress=True)

    def devices_for_panel():
        if recorder._stream is None:  # reloading would cut an open stream
            refresh_audio_devices()
            if config.get("microphone_name"):  # its index may have moved
                config["microphone_device"] = resolve_microphone(config)
        return list_input_devices()

    def on_microphone(index):
        names = dict(list_input_devices())
        config["microphone_name"] = names.get(index) if index is not None else None
        save_config(config)
        recorder.switch_device(index)  # applies immediately, even mid-recording

    # tkinter owns the main thread (overlay); the tray icon runs detached.
    root = tk.Tk()
    root.withdraw()
    ui["root"] = root
    ui["review"] = ReviewBox(root)
    Overlay(root, levels, state, quit_event, config, save_config,
            devices_for_panel, on_microphone, last_transcript,
            actions={"resend": resend, "cancel": cancel})
    tray.run_detached()
    threading.Thread(target=spark_scheduler, daemon=True).start()

    print(f"[info] Ready. Hold '{hotkey}' and speak. "
          f"Quit from the tray icon (or Ctrl+C here).")
    if debug_keys:
        print("[info] Key debug on: every key event will be printed.")
    try:
        root.mainloop()
    except KeyboardInterrupt:
        pass
    quit_event.set()
    tray.stop()
    print("[info] Bye.")


if __name__ == "__main__":
    main()
