#!/usr/bin/env python3
"""asr_debug.py - terminal diagnostic for asr.py. Owner: ASR Engineers.

Everything is printed to stdout, tracebacks included, so you can copy the whole
screen and send it. It imports the real asr.py that sits next to this file, not
a copy.

    python3 asr_debug.py --mic
    python3 asr_debug.py --mic --rate 44100 --seconds 5
    python3 asr_debug.py sample.wav
    python3 asr_debug.py sample.wav --rate 44100

It runs the model several times on purpose. Give it a minute.
"""
import argparse
import os
import re
import subprocess
import sys
import tempfile
import time
import traceback
import wave

import numpy as np

LINE = "=" * 72
_FALLBACK_BAD_CHARS = re.compile(
    r"[^\u0600-\u06FF\u0750-\u077F\u08A0-\u08FFa-zA-Z0-9\s.,!?'\"،؟\-]"
)


def say(*args):
    print(*args, flush=True)


def hr(title):
    say("")
    say(LINE)
    say(title)
    say(LINE)


def attempt(label, fn, *args, **kwargs):
    """Run fn, print its traceback to stdout if it raises. Returns (ok, value)."""
    try:
        return True, fn(*args, **kwargs)
    except BaseException:
        say(f"\n!! {label} failed:")
        traceback.print_exc(file=sys.stdout)
        return False, None


def _clean_text(asr_mod, text):
    if not text:
        return ""
    if hasattr(asr_mod, "_clean") and callable(asr_mod._clean):
        return asr_mod._clean(text)
    bad = getattr(asr_mod, "_BAD_CHARS", _FALLBACK_BAD_CHARS)
    cleaned = bad.sub("", text).strip()
    return cleaned if cleaned else text.strip()


def _script_check(asr_mod, text, lang):
    if hasattr(asr_mod, "_script_ok") and callable(asr_mod._script_ok):
        return asr_mod._script_ok(text, lang)
    if not text:
        return False
    if lang == "ar":
        return bool(re.search(r"[\u0600-\u06FF]", text))
    if lang == "en":
        return bool(re.search(r"[a-zA-Z]", text))
    return True


def _resample_audio(asr_mod, audio, src_rate, dst_rate):
    if src_rate == dst_rate:
        return np.ascontiguousarray(audio, dtype=np.float32)
    if hasattr(asr_mod, "_resample") and callable(asr_mod._resample):
        try:
            return asr_mod._resample(audio, src_rate, dst_rate)
        except TypeError:
            return asr_mod._resample(audio, src_rate)
    try:
        from scipy.signal import resample_poly
        from math import gcd
        g = gcd(int(src_rate), int(dst_rate))
        return np.ascontiguousarray(
            resample_poly(audio, int(dst_rate) // g, int(src_rate) // g),
            dtype=np.float32,
        )
    except Exception:
        duration = audio.size / float(src_rate)
        target_len = max(1, int(round(duration * dst_rate)))
        old_x = np.linspace(0.0, duration, num=audio.size, endpoint=False)
        new_x = np.linspace(0.0, duration, num=target_len, endpoint=False)
        return np.interp(new_x, old_x, audio).astype(np.float32)


# --------------------------------------------------------------------------- audio

def load_wav(path):
    with wave.open(path, "rb") as w:
        channels = w.getnchannels()
        width = w.getsampwidth()
        rate = w.getframerate()
        frames = w.getnframes()
        raw = w.readframes(frames)
    if width == 1:
        data = (np.frombuffer(raw, np.uint8).astype(np.float32) - 128.0) / 128.0
    elif width == 2:
        data = np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0
    elif width == 3:
        b = np.frombuffer(raw, np.uint8).reshape(-1, 3).astype(np.int32)
        v = b[:, 0] | (b[:, 1] << 8) | (b[:, 2] << 16)
        v = np.where(v >= (1 << 23), v - (1 << 24), v)
        data = v.astype(np.float32) / float(1 << 23)
    elif width == 4:
        data = np.frombuffer(raw, np.int32).astype(np.float32) / 2147483648.0
    else:
        raise ValueError(f"unsupported sample width {width} bytes")
    if channels > 1:
        data = data.reshape(-1, channels).mean(axis=1)
    return (np.ascontiguousarray(data, dtype=np.float32), rate,
            f"{channels} ch, {width * 8} bit, {rate} Hz, {frames} frames")


def record(seconds, rate):
    try:
        import sounddevice as sd
    except ImportError:
        sd = None
    if sd is not None:
        info = sd.query_devices(kind="input")
        rate = rate or int(info["default_samplerate"])
        say(f"device      : {info['name']}  (device default {int(info['default_samplerate'])} Hz)")
        rec = sd.rec(int(seconds * rate), samplerate=rate, channels=1, dtype="float32")
        sd.wait()
        return rec.reshape(-1).astype(np.float32), rate, "sounddevice"

    try:
        import pyaudio
    except ImportError:
        pyaudio = None
    if pyaudio is not None:
        pa = pyaudio.PyAudio()
        info = pa.get_default_input_device_info()
        rate = rate or int(info["defaultSampleRate"])
        say(f"device      : {info['name']}  (device default {rate} Hz)")
        stream = pa.open(format=pyaudio.paInt16, channels=1, rate=rate,
                         input=True, frames_per_buffer=1024)
        chunk = int(1024)
        frames = [stream.read(chunk, exception_on_overflow=False)
                  for _ in range(max(1, int(seconds * rate / chunk)))]
        stream.stop_stream()
        stream.close()
        pa.terminate()
        data = np.frombuffer(b"".join(frames), np.int16).astype(np.float32) / 32768.0
        return data, rate, "pyaudio"

    rate = rate or 16000
    say(f"device      : arecord at {rate} Hz")
    path = os.path.join(tempfile.mkdtemp(), "capture.wav")
    subprocess.run(["arecord", "-q", "-f", "S16_LE", "-r", str(rate), "-c", "1",
                    "-d", str(max(1, int(seconds))), path], check=True)
    data, real_rate, _ = load_wav(path)
    return data, real_rate, "arecord"


# --------------------------------------------------------------------------- main

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("wav", nargs="?", help="a .wav file to test")
    parser.add_argument("--mic", action="store_true", help="record from the microphone")
    parser.add_argument("--seconds", type=float, default=5.0)
    parser.add_argument("--rate", type=int, default=None,
                        help="sample rate the audio was really recorded at")
    parser.add_argument("--lang", default=None, help="force a language, e.g. ar")
    args = parser.parse_args()

    hr("1. environment")
    say(f"python       : {sys.version.split()[0]}  ({sys.executable})")
    say(f"numpy        : {np.__version__}")
    say(f"working dir  : {os.getcwd()}")
    for name in (
        "ECHOOS_WHISPER", "ECHOOS_THREADS", "ECHOOS_LANG", "ECHOOS_DEBUG",
        "ECHOOS_ASR_DENOISE", "ECHOOS_ASR_BANDPASS", "ECHOOS_TARGET_RMS", "ECHOOS_MAX_GAIN",
    ):
        say(f"{name:18}: {os.environ.get(name, '<unset>')}")

    here = os.path.dirname(os.path.abspath(__file__))
    say(f"script dir   : {here}")
    sys.path.insert(0, here)

    hr("2. import asr")
    ok, asr = attempt("import asr", __import__, "asr")
    if not ok:
        say("\nSTOP: asr.py did not import. The traceback above is the problem.")
        return 1
    say(f"asr module   : {asr.__file__}")
    say(f"model size   : {getattr(asr, 'whisper_model_size', '<unknown>')}")
    say(f"low_conf     : {getattr(asr, 'LOW_CONF', '<unknown>')}")

    hr("3. audio")
    if args.wav:
        ok, loaded = attempt(f"read {args.wav}", load_wav, args.wav)
        if not ok:
            say("STOP: could not read that file. If it is not a plain PCM .wav, convert it:")
            say("  ffmpeg -i input.m4a -ar 16000 -ac 1 -c:a pcm_s16le out.wav")
            return 1
        audio, rate, info = loaded
        say(f"source       : {args.wav}")
        say(f"header       : {info}")
    elif args.mic:
        ok, loaded = attempt("record from the microphone", record, args.seconds, args.rate)
        if not ok:
            say("STOP: could not record. Install one of: python3-sounddevice, python3-pyaudio, alsa-utils (arecord).")
            return 1
        audio, rate, how = loaded
        say(f"source       : microphone ({how})")
    else:
        say("STOP: pass a .wav file or --mic")
        return 1

    peak = float(np.max(np.abs(audio))) if audio.size else 0.0
    rms = float(np.sqrt(np.mean(np.square(audio)))) if audio.size else 0.0
    target_sr = getattr(asr, "SAMPLE_RATE", 16000)
    say(f"declared rate: {rate} Hz   <- what we assume the samples were recorded at")
    say(f"samples      : {audio.size}")
    say(f"duration     : {audio.size / rate:.2f} s at the declared rate")
    say(f"dtype        : {audio.dtype}")
    say(f"peak         : {peak:.4f}")
    say(f"rms          : {rms:.5f}")
    say(f"asr.SAMPLE_RATE is {target_sr} Hz (what the model expects)")
    if peak < 0.005:
        say("!! the audio is basically silent. The mic is not capturing anything.")
    if rate != target_sr:
        say(f"!! this audio is {rate} Hz but the model expects {target_sr} Hz.")
        say(f"   Feeding it unchanged makes speech play {rate / target_sr:.2f}x too "
            f"{'fast' if rate > target_sr else 'slow'}.")

    hr("4. load the model")
    t0 = time.time()
    ok, model = attempt("asr.get_model()", asr.get_model)
    if not ok:
        say("STOP: the model did not load. The traceback above is the problem.")
        return 1
    say(f"loaded in    : {time.time() - t0:.1f} s   (first load only; later calls reuse it)")

    hr("5. what the model hears")
    variants = [("A: unchanged, assumed 16 kHz (what the pipeline does today)", audio)]
    if rate != target_sr:
        ok, fixed = attempt(f"resample {rate} -> {target_sr}", _resample_audio, asr, audio, rate, target_sr)
        if ok:
            variants.append((f"B: resampled from {rate} Hz to {target_sr} Hz", fixed))

    decodes = {}
    for title, samples in variants:
        say("")
        say(f"--- {title}")
        ok, conditioned = attempt("asr._condition_audio", asr._condition_audio, samples)
        if not ok:
            continue
        cond_peak = float(np.max(np.abs(conditioned))) if conditioned.size else 0.0
        cond_rms = float(np.sqrt(np.mean(np.square(conditioned)))) if conditioned.size else 0.0
        say(f"    conditioned: samples={conditioned.size}  peak={cond_peak:.4f}  rms={cond_rms:.5f}")
        ok, probs = attempt("asr._detect", asr._detect, model, conditioned)
        if not ok:
            continue
        say(f"    probabilities: ar={probs.get('ar', 0):.3f}  en={probs.get('en', 0):.3f}")
        for lang in ("ar", "en"):
            ok, got = attempt(f"asr._decode({lang})", asr._decode, model, conditioned, lang)
            if not ok:
                continue
            raw, score = got
            cleaned = _clean_text(asr, raw)
            script_ok = _script_check(asr, raw, lang)
            decodes[(title, lang)] = (raw, score, cleaned)
            say(f"    decode {lang}: score={score:.2f}  raw={raw!r}")
            say(f"              cleaned={cleaned!r}  script_matches_{lang}={script_ok}")

    hr("6. what transcribe() returns")
    results = {}
    t0 = time.time()
    ok, out = attempt("asr.transcribe(audio)", asr.transcribe, audio, args.lang)
    took = time.time() - t0
    results["pipeline"] = out
    say(f"as the pipeline calls it : {out!r}   ({took:.1f} s)")
    if rate != target_sr:
        t0 = time.time()
        try:
            ok, out2 = attempt(
                f"asr.transcribe(resampled, sample_rate={rate})",
                asr.transcribe,
                _resample_audio(asr, audio, rate, target_sr),
                args.lang,
            )
        except Exception:
            ok, out2 = False, None
        took = time.time() - t0
        results["fixed"] = out2
        say(f"after resampling {rate}->{target_sr} : {out2!r}   ({took:.1f} s)")

    hr("7. what this means")
    pipeline_out = results.get("pipeline") or ""
    fixed_out = results.get("fixed")
    any_decode_text = any(cleaned for _, _, cleaned in decodes.values())

    if peak < 0.005:
        say("The mic captured silence. Nothing downstream can fix that: check the input")
        say("device, the mute key, and that the right microphone is selected.")
    elif fixed_out is not None and _clean_text(asr, fixed_out) and not _clean_text(asr, pipeline_out):
        say("The sample rate is the bug. The audio is really " + str(rate) + " Hz and the model")
        say("expects " + str(target_sr) + ". Fix it at the recorder or resample before calling transcribe().")
    elif fixed_out is not None and _clean_text(asr, fixed_out) and _clean_text(asr, pipeline_out) != _clean_text(asr, fixed_out):
        say("Same audio, two different results depending on sample rate. Trust the")
        say(f"resampled result ({rate}->{target_sr}): the recorder is not producing {target_sr} Hz audio.")
    elif _clean_text(asr, pipeline_out):
        say("asr.py produced text here. " + repr(pipeline_out))
        say("So the module is fine on this audio. If your program still prints nothing,")
        say("it is not printing what transcribe() returns. Add exactly this where you")
        say("call it, and nothing else:")
        say("    print(asr.transcribe(audio), flush=True)")
        say("If it was reading the process's stdout, that is now empty on purpose: the")
        say("module only returns the text, it does not print it.")
    elif any_decode_text:
        say("A decode produced text but transcribe() returned ''. That is a real bug in")
        say("asr.py and the section 5 output above shows which step lost or filtered it.")
    else:
        say("The model heard no speech at all: every decode came back empty. That points")
        say("at the audio, not at asr.py: too quiet, wrong device, or the wrong sample")
        say("rate turning speech into noise.")

    say("")
    say(LINE)
    say("Copy everything from line 1 to here and send it back.")
    say(LINE)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        say("\ninterrupted")
        sys.exit(130)