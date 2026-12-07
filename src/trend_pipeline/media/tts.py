"""Swappable text-to-speech with word-level timings.

Default: edge-tts (free) using WordBoundary events. Optional adapters: ElevenLabs
(character alignment -> words) and Sarvam (no timings -> proportional distribution).
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from trend_pipeline.config import Settings
from trend_pipeline.ffmpeg import duration_seconds, run_ffmpeg
from trend_pipeline.http import async_client, with_retry
from trend_pipeline.models import Scene, WordTiming

log = logging.getLogger(__name__)

TICKS_PER_MS = 10_000  # edge-tts offsets are in 100 ns units


class TTSError(RuntimeError):
    pass


@dataclass
class TTSResult:
    audio_path: Path
    words: list[WordTiming]
    duration_ms: int


class TTSProvider(Protocol):
    async def synthesize(self, text: str, out_path: Path) -> TTSResult: ...


def tokenize(text: str) -> list[str]:
    return re.findall(r"\S+", text)


def distribute_proportionally(
    text: str, start_ms: int, end_ms: int
) -> list[WordTiming]:
    """Spread a span's words over [start, end] weighted by character length."""
    tokens = tokenize(text)
    if not tokens:
        return []
    weights = [len(re.sub(r"\W", "", t)) or 1 for t in tokens]
    total = sum(weights)
    span = max(0, end_ms - start_ms)
    out, t = [], float(start_ms)
    for tok, w in zip(tokens, weights, strict=True):
        dur = span * w / total
        out.append(WordTiming(word=tok, start_ms=round(t), end_ms=round(t + dur)))
        t += dur
    return out


def attach_punctuation(words: list[WordTiming], text: str) -> list[WordTiming]:
    """edge-tts word events omit punctuation; re-align them to the source tokens so
    captions show "AI's" / "2,000" exactly as written. Falls back silently on mismatch."""
    tokens = tokenize(text)
    if not tokens:
        return words

    def norm(s: str) -> str:
        return re.sub(r"[^\w]", "", s.lower())

    out, ti = [], 0
    for w in words:
        target = norm(w.word)
        j = ti
        while j < len(tokens) and j < ti + 3 and norm(tokens[j]) != target:
            j += 1
        if j < len(tokens) and norm(tokens[j]) == target:
            out.append(w.model_copy(update={"word": tokens[j]}))
            ti = j + 1
        else:
            out.append(w)
    return out


# ---------------------------------------------------------------------- edge-tts


class EdgeTTS:
    def __init__(self, voice: str, rate: str = "+5%"):
        self.voice, self.rate = voice, rate

    async def synthesize(self, text: str, out_path: Path) -> TTSResult:
        import edge_tts

        words: list[WordTiming] = []
        sentences: list[tuple[int, int, str]] = []
        last_err: Exception | None = None
        for attempt in range(3):
            words.clear()
            sentences.clear()
            try:
                comm = edge_tts.Communicate(
                    text, self.voice, rate=self.rate, boundary="WordBoundary"
                )
                with open(out_path, "wb") as fh:
                    async for chunk in comm.stream():
                        kind = chunk["type"]
                        if kind == "audio":
                            fh.write(chunk["data"])
                        elif kind in ("WordBoundary", "SentenceBoundary"):
                            start = chunk["offset"] // TICKS_PER_MS
                            end = (chunk["offset"] + chunk["duration"]) // TICKS_PER_MS
                            if kind == "WordBoundary":
                                words.append(WordTiming(word=chunk["text"], start_ms=start,
                                                        end_ms=end))
                            else:
                                sentences.append((start, end, chunk["text"]))
                break
            except Exception as exc:  # edge-tts raises various aiohttp/websocket errors
                last_err = exc
                log.warning("edge-tts attempt %d failed: %s", attempt + 1, exc)
                await asyncio.sleep(2 ** (attempt + 1))
        else:
            raise TTSError(f"edge-tts failed after 3 attempts: {last_err}")

        duration_ms = round(duration_seconds(out_path) * 1000)
        if not words:
            log.warning("edge-tts emitted no WordBoundary events; distributing word times "
                        "proportionally across sentence boundaries")
            if sentences:
                for start, end, s_text in sentences:
                    words += distribute_proportionally(s_text, start, end)
            else:
                words = distribute_proportionally(text, 0, duration_ms)
        else:
            words = attach_punctuation(words, text)
        return TTSResult(out_path, words, duration_ms)


# ---------------------------------------------------------------------- ElevenLabs


class ElevenLabsTTS:
    URL = "https://api.elevenlabs.io/v1/text-to-speech/{voice}/with-timestamps"
    DEFAULT_VOICE = "pNInz6obpgDQGcFmaJgB"  # "Adam"

    def __init__(self, api_key: str, voice_id: str | None):
        self.api_key, self.voice_id = api_key, voice_id or self.DEFAULT_VOICE

    @with_retry
    async def _request(self, text: str) -> dict:
        async with async_client(headers={"xi-api-key": self.api_key}) as c:
            resp = await c.post(
                self.URL.format(voice=self.voice_id),
                json={"text": text, "model_id": "eleven_multilingual_v2"},
            )
            resp.raise_for_status()
            return resp.json()

    async def synthesize(self, text: str, out_path: Path) -> TTSResult:
        data = await self._request(text)
        out_path.write_bytes(base64.b64decode(data["audio_base64"]))
        align = data.get("alignment") or {}
        words = alignment_to_words(
            align.get("characters", []),
            align.get("character_start_times_seconds", []),
            align.get("character_end_times_seconds", []),
        )
        duration_ms = round(duration_seconds(out_path) * 1000)
        return TTSResult(out_path, words or distribute_proportionally(text, 0, duration_ms),
                         duration_ms)


def alignment_to_words(chars: list[str], starts: list[float], ends: list[float]) -> list:
    words, buf, w_start, w_end = [], "", 0.0, 0.0
    for ch, s, e in zip(chars, starts, ends, strict=False):
        if ch.isspace():
            if buf:
                words.append(WordTiming(word=buf, start_ms=round(w_start * 1000),
                                        end_ms=round(w_end * 1000)))
                buf = ""
            continue
        if not buf:
            w_start = s
        buf += ch
        w_end = e
    if buf:
        words.append(WordTiming(word=buf, start_ms=round(w_start * 1000),
                                end_ms=round(w_end * 1000)))
    return words


# ---------------------------------------------------------------------- Sarvam


class SarvamTTS:
    URL = "https://api.sarvam.ai/text-to-speech"

    def __init__(self, api_key: str, speaker: str = "anushka", language: str = "en-IN"):
        self.api_key, self.speaker, self.language = api_key, speaker, language

    @with_retry
    async def _request(self, text: str) -> dict:
        async with async_client(headers={"api-subscription-key": self.api_key}) as c:
            resp = await c.post(
                self.URL,
                json={"inputs": [text], "target_language_code": self.language,
                      "speaker": self.speaker},
            )
            resp.raise_for_status()
            return resp.json()

    async def synthesize(self, text: str, out_path: Path) -> TTSResult:
        data = await self._request(text)
        wav = out_path.with_suffix(".wav")
        wav.write_bytes(base64.b64decode(data["audios"][0]))
        run_ffmpeg(["-i", str(wav), "-ar", "48000", str(out_path)])
        duration_ms = round(duration_seconds(out_path) * 1000)
        log.warning("Sarvam returns no word timings; distributing proportionally")
        return TTSResult(out_path, distribute_proportionally(text, 0, duration_ms), duration_ms)


def make_tts(settings: Settings, language: str = "en") -> TTSProvider:
    if settings.tts_provider == "elevenlabs":
        if not settings.elevenlabs_api_key:
            raise TTSError("ELEVENLABS_API_KEY is not set (TTS_PROVIDER=elevenlabs).")
        return ElevenLabsTTS(settings.elevenlabs_api_key.get_secret_value(),
                             settings.elevenlabs_voice_id)
    if settings.tts_provider == "sarvam":
        if not settings.sarvam_api_key:
            raise TTSError("SARVAM_API_KEY is not set (TTS_PROVIDER=sarvam).")
        return SarvamTTS(settings.sarvam_api_key.get_secret_value(),
                         language="hi-IN" if language == "hinglish" else "en-IN")
    if language == "hinglish":
        return EdgeTTS(settings.edge_tts_voice_hinglish)
    return EdgeTTS(settings.edge_tts_voice)


def map_timings(spoken: list[WordTiming], display_text: str, duration_ms: int) -> list[WordTiming]:
    """Carry timings of the spoken words (e.g. Devanagari) over to the display words
    (Roman Hinglish). 1:1 when word counts match, else spread over the spoken span."""
    tokens = tokenize(display_text)
    if len(tokens) == len(spoken):
        return [w.model_copy(update={"word": t}) for w, t in zip(spoken, tokens, strict=True)]
    log.warning("TTS text has %d words but caption text %d; spreading timings",
                len(spoken), len(tokens))
    start = spoken[0].start_ms if spoken else 0
    end = spoken[-1].end_ms if spoken else duration_ms
    return distribute_proportionally(display_text, start, end)


# ---------------------------------------------------------------------- per-scene voiceover


@dataclass
class Voiceover:
    audio_path: Path
    words: list[WordTiming]  # offsets relative to the full voiceover
    scene_durations_ms: list[int]

    @property
    def duration_ms(self) -> int:
        return sum(self.scene_durations_ms)


SCENE_GAP_MS = 250  # breath between scenes


async def synthesize_scenes(
    tts: TTSProvider, scenes: list[Scene], work_dir: Path
) -> Voiceover:
    """Voice each scene separately (exact scene durations), then join into one track."""
    work_dir.mkdir(parents=True, exist_ok=True)
    parts: list[TTSResult] = []
    for scene in scenes:
        spoken = scene.tts_text.strip() or scene.narration
        part = await tts.synthesize(spoken, work_dir / f"vo_{scene.index}.mp3")
        if spoken != scene.narration:
            part.words = map_timings(part.words, scene.narration, part.duration_ms)
        parts.append(part)

    words: list[WordTiming] = []
    durations: list[int] = []
    offset = 0
    for part in parts:
        dur = part.duration_ms + SCENE_GAP_MS
        for w in part.words:
            words.append(WordTiming(word=w.word, start_ms=w.start_ms + offset,
                                    end_ms=min(w.end_ms, part.duration_ms) + offset))
        durations.append(dur)
        offset += dur

    out = work_dir / "voiceover.wav"
    inputs: list[str] = []
    filters = []
    for i, part in enumerate(parts):
        inputs += ["-i", str(part.audio_path)]
        filters.append(
            f"[{i}:a]aresample=48000,aformat=channel_layouts=stereo,"
            f"apad=pad_dur={SCENE_GAP_MS / 1000},atrim=0:{durations[i] / 1000}[a{i}]"
        )
    concat = "".join(f"[a{i}]" for i in range(len(parts)))
    filters.append(f"{concat}concat=n={len(parts)}:v=0:a=1[out]")
    run_ffmpeg([*inputs, "-filter_complex", ";".join(filters), "-map", "[out]",
                "-c:a", "pcm_s16le", str(out)])
    return Voiceover(out, words, durations)
