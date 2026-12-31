"""Align streaming text revisions with the microphone sample timeline."""
import asyncio
from bisect import bisect_left
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import lru_cache
import math
import multiprocessing
from pathlib import Path
import re

RATE = 16000
MODEL = Path(__file__).resolve().parent / ".runtime/models/zh-aishell3-pinyin"
HAN = r"[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U0002FA1F]"
TOKENS = re.compile(HAN + r"|(?:(?!" + HAN + r")[^\W_])+", re.UNICODE)


@lru_cache(maxsize=1)
def alignment_pool():
    return ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"))


class CaptureClock:
    """Each anchor names the first sample of a continuous stretch of captured audio."""
    def __init__(self):
        self.starts = []
        self.anchors = []

    def add(self, sample, server_ms, uncertainty):
        if (isinstance(server_ms, (float, int)) and math.isfinite(server_ms)
                and isinstance(uncertainty, (float, int)) and 0 <= uncertainty < 60000):
            if self.starts and self.starts[-1] == sample:
                self.anchors[-1] = (server_ms, uncertainty)
            else:
                self.starts.append(sample)
                self.anchors.append((server_ms, uncertainty))

    def at_end(self, end_sample):
        # An endpoint at a packet boundary belongs to the packet just completed.
        pos = bisect_left(self.starts, end_sample) - 1
        if pos >= 0:
            anchor, uncertainty = self.anchors[pos]
            return anchor + (end_sample - self.starts[pos]) * 1000 / RATE, uncertainty


@lru_cache(maxsize=1)
def aligner():
    import sherpa_onnx
    config = sherpa_onnx.ForcedAlignerConfig()
    config.model_dir = str(MODEL)
    config.lexicon = str(MODEL / "lexicon.txt")
    config.options.beam = 50
    config.options.retry_beam = 200
    return sherpa_onnx.ForcedAligner(config)


def warm_alignment():
    aligner()


def align(pcm, tokens):
    import numpy as np
    engine = aligner()
    stream = engine.create_stream()
    stream.accept_waveform(RATE, np.frombuffer(pcm, dtype="<i2").astype("float32") / 32768)
    result = engine.compute(stream, "".join(tokens))
    words = [i for tier in result.tiers if tier.name == "words" for i in tier.intervals if i.text]
    if [w.text for w in words] != tokens:
        return []
    return [round(w.end * RATE) for w in words]


@dataclass
class WordFrame:
    turn: int
    step: int
    tokens: list
    state: str | None = None
    returned: float | None = None
    alignment: dict | None = None
    final: bool = False


class SegmentWords:
    def __init__(self, first_sample):
        self.first_sample = first_sample
        self.pcm = bytearray()
        self.tokens = []
        self.ids = []
        self.next_id = 0
        self.rows = []
        self.provisional_pending = False

    def append(self, pcm):
        # A very long unbroken segment can still be transcribed.
        remaining = 35 * RATE * 2 - len(self.pcm)
        if remaining > 0:
            self.pcm.extend(pcm[:remaining])

    def revise(self, text, frame_key):
        tokens = TOKENS.findall(text)
        ids = [None] * len(tokens)
        for a, b, size in SequenceMatcher(None, self.tokens, tokens, autojunk=False).get_matching_blocks():
            ids[b:b + size] = self.ids[a:a + size]
        added = []
        for index, token in enumerate(tokens):
            if ids[index] is None:
                ids[index] = self.next_id
                self.next_id += 1
                added.append((ids[index], token))
        self.tokens, self.ids = tokens, ids
        if frame_key is not None:
            row = WordFrame(*frame_key, added)
            self.rows.append(row)
            return row

    def measure(self, row, seconds, final, queue):
        rows = list(self.rows) if final else ([row] if row else [])
        if not rows or (not final and self.provisional_pending):
            return None
        # Freeze the revision and its processed prefix before handing it to the worker.
        tokens, ids = self.tokens, self.ids
        count = round(seconds * RATE) if isinstance(seconds, (int, float)) and math.isfinite(seconds) else 0
        pcm = None
        if (0 < count <= len(self.pcm) // 2 and tokens and any(r.tokens for r in rows)
                and all(re.fullmatch(HAN, token) for token in tokens)):
            pcm = bytes(self.pcm[:count * 2])

        if not final:
            self.provisional_pending = True

        async def work():
            ends = []
            try:
                if pcm:
                    ends = await asyncio.get_running_loop().run_in_executor(alignment_pool(), align, pcm, tokens)
            except (RuntimeError, ValueError, OSError, ImportError) as exc:
                await queue.put(("alignment_error", str(exc)))
            finally:
                if not final:
                    self.provisional_pending = False
            endpoints = {uid: None for uid in ids}
            endpoints.update((uid, self.first_sample + end) for uid, end in zip(ids, ends)
                             if 0 < end <= count)
            await queue.put(("aligned", rows, endpoints, final))
        return work()


def word_values(row, clock):
    values = []
    for uid, token in row.tokens:
        value = {"text": token}
        if uid not in row.alignment:
            value["reason"] = "revised"
        else:
            end = row.alignment[uid]
            stamp = clock.at_end(end) if end is not None else None
            if end is None:
                value["reason"] = "unaligned"
            elif stamp is None:
                value["reason"] = "no_clock"
            else:
                elapsed = row.returned - stamp[0]
                value["end_sample"] = end
                value["end_mono_ms"] = round(stamp[0], 1)
                value["clock_uncertainty_ms"] = round(stamp[1], 1)
                if elapsed < 0:
                    value["reason"] = "before_end"
                else:
                    value["ms"] = round(elapsed, 1)
        values.append(value)
    return values
