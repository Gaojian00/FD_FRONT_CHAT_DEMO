"""Streaming VAD service built around the bundled ICAR VAD model."""

from .streaming_vad import StreamingVAD, VADConfig

__all__ = ["StreamingVAD", "VADConfig"]
