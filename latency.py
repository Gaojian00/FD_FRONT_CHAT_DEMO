"""Per-request timing, kept with the triggering turn even during background NLG."""
import gzip
import math
from pathlib import Path


# Qwen3.5-4B vocab.json, revision 851bf6e806efd8d0a36b00ddf55e13ccb7b8cd0a.
# Each byte-level BPE vocabulary symbol encodes one byte per code point.
TOKEN_BYTES = gzip.decompress((Path(__file__).parent / "front_profile/qwen35_token_bytes.gz").read_bytes())


def prefix_tokens(final, prefix):
    """Match a visible prefix against the actual V4 output IDs, including split UTF-8."""
    ids = final.get("tokens") or []
    text = final.get("nlg") or ""
    if not prefix or not text.startswith(prefix) or final.get("route") != "chat":
        return None
    # V4 chat starts with two control tokens (state, route) and may end in a stop ID.
    if ids[:2] != [248079, 248080]:
        return None
    body = ids[2:-1] if final.get("stop_token_present") else ids[2:]
    target = len(prefix.encode())
    size = 0
    count = None
    for i, token in enumerate(body, 1):
        if not isinstance(token, int) or not 0 <= token < len(TOKEN_BYTES):
            return None
        size += TOKEN_BYTES[token]
        if size == target:
            count = i
    return count if size == len(text.encode()) else None


class TurnTiming:
    def __init__(self, turn, step, trigger, sent, segment):
        self.turn = turn
        self.step = step
        self.trigger = trigger
        self.times = dict(segment, front=sent)
        self.route = None
        self.tool = None
        self.stream = None
        self.status = None
        self.metrics = {}
        self.final = {}
        self.syntheses = {}

    def model(self, event, arrived, *, nlg=False):
        kind = event["type"]
        if kind == "state" and event.get("state"):
            self.times.setdefault("nlg_state" if nlg else "state", arrived)
        elif kind == "route" and event.get("route") and not nlg:
            self.times.setdefault("route", arrived)
        elif kind == "delta" and event.get("speech_eligible") and event.get("delta"):
            self.times.setdefault("text", arrived)
        elif kind == "final" and event.get("committed"):
            if not nlg:
                self.route = event.get("route") if event.get("state") == "complete" else event.get("state")
                self.times["decision"] = arrived
                self.metrics["front_tokens"] = event.get("output_tokens")
                if event.get("call"):
                    self.tool = event["call"]["name"]
            if event.get("route") == "chat" and event.get("nlg"):
                self.final = event
                self.times["nlg_final"] = arrived
                self.metrics["nlg_tokens"] = event.get("output_tokens")

    def start_nlg(self, at):
        self.times["nlg_start"] = at
        self.times.pop("text", None)
        self.times.pop("nlg_final", None)
        self.metrics.pop("nlg_tokens", None)
        self.final = {}

    def audio(self, kind, stream, at, text="", finalized=False):
        if kind == "tts_open":
            self.stream = stream
            self.syntheses[stream] = dict(first_text=text, finalized=finalized, times={}, discarded=False)
            self.status = "synthesizing"
            self.times["tts_open"] = at
            for key in ("tts_submit", "tts_first_packet", "tts_end"):
                self.times.pop(key, None)
        attempt = self.syntheses.get(stream)
        if attempt:
            attempt["times"][kind] = at
            if kind == "tts_discard":
                attempt["discarded"] = True
        if stream == self.stream and kind != "tts_open":
            if kind in ("tts_error", "tts_discard"):
                self.status = kind
            else:
                self.times[kind] = at

    def playback(self, control):
        if control.get("stream") != self.stream or self.stream is None:
            return False
        if control.get("active"):
            self.status = "playing"
            for key in ("browser_pcm", "browser_commit", "play"):
                stamp = control.get(key)
                if isinstance(stamp, (int, float)) and math.isfinite(stamp):
                    self.times[key] = stamp / 1000
            uncertainty = control.get("uncertainty_ms")
            if isinstance(uncertainty, (int, float)) and math.isfinite(uncertainty) and uncertainty >= 0:
                self.metrics["clock_uncertainty"] = round(uncertainty, 1)
        else:
            self.status = "interrupted" if control.get("interrupted") else "finished"
        return True

    def snapshot(self):
        metrics = dict(self.metrics)
        def offsets(times):
            return {key: round((stamp - self.times["front"]) * 1000, 1)
                    for key, stamp in times.items()}
        attempts = []
        for stream, attempt in self.syntheses.items():
            prefix = attempt["first_text"]
            first = prefix_tokens(self.final, prefix)
            if attempt["finalized"]:
                trigger = metrics.get("nlg_tokens")
            else:
                trigger = first + 2 if first is not None else None
            attempts.append(dict(stream=stream, first_chars=len(prefix), first_tokens=first,
                                 trigger_tokens=trigger, finalized=attempt["finalized"],
                                 discarded=attempt["discarded"], marks=offsets(attempt["times"])))
        return dict(turn=self.turn, step=self.step, trigger=self.trigger, route=self.route,
                    tool=self.tool, stream=self.stream, status=self.status,
                    marks=offsets(self.times), syntheses=attempts, **metrics)
