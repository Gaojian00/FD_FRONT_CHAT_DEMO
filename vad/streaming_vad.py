"""Incremental audio input adapter for ``test_vad_tool``.

The original utility invokes the ICAR VAD executable once for a completed WAV
file.  The executable itself reads the WAV data until EOF, so a named pipe lets
us keep one model instance alive while PCM chunks are written to it.  This
module owns that process and exposes its notifications as an async event
stream.

The model expects 16 kHz, mono, signed little-endian PCM16.  ``pause_ms`` is
passed to the model as its ``pausetime`` argument; the default is 300 ms.
"""

from __future__ import annotations

import asyncio
import errno
import fcntl
import os
import re
import shutil
import struct
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator, BinaryIO, Optional


_NOTIFY_RE = re.compile(
    r"notify\s+status:(?P<status>-?\d+)\s+offset:(?P<offset>\d+)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class VADConfig:
    """Audio and model settings for one streaming VAD session."""

    sample_rate: int = 16_000
    channels: int = 1
    sample_width: int = 2
    pause_ms: int = 300
    wav_offset: int = 44
    is_reset: int = 0
    max_speech_ms: int = 0
    amplitude_value: int = 0

    def validate(self) -> None:
        if self.sample_rate != 16_000:
            raise ValueError("ICAR VAD requires sample_rate=16000")
        if self.channels != 1:
            raise ValueError("ICAR VAD requires mono audio (channels=1)")
        if self.sample_width != 2:
            raise ValueError("ICAR VAD requires PCM16 (sample_width=2)")
        if not 1 <= self.pause_ms <= 60_000:
            raise ValueError("pause_ms must be between 1 and 60000")
        if self.wav_offset < 0:
            raise ValueError("wav_offset must be non-negative")
        if self.max_speech_ms < 0 or self.amplitude_value < 0:
            raise ValueError("max_speech_ms and amplitude_value must be non-negative")


def _wav_header(config: VADConfig) -> bytes:
    """Return a streamable 44-byte PCM WAV header.

    A pipe cannot seek back to update the RIFF/data lengths.  The VAD binary
    only consumes the first header and then reads PCM until EOF, so the maximum
    uint32 data size is used for the streaming header.
    """

    data_size = 0xFFFF_FFFF
    byte_rate = config.sample_rate * config.channels * config.sample_width
    block_align = config.channels * config.sample_width
    return b"".join(
        (
            b"RIFF",
            struct.pack("<I", 0xFFFF_FFFF),
            b"WAVEfmt ",
            struct.pack("<I", 16),
            struct.pack("<H", 1),
            struct.pack("<H", config.channels),
            struct.pack("<I", config.sample_rate),
            struct.pack("<I", byte_rate),
            struct.pack("<H", block_align),
            struct.pack("<H", config.sample_width * 8),
            b"data",
            struct.pack("<I", data_size),
        )
    )


def parse_vad_notification(line: str) -> Optional[tuple[int, int]]:
    """Parse one ICAR output line into ``(status, byte_offset)``.

    Other diagnostic lines are intentionally ignored.  The old offline script
    used whitespace positions, which breaks as soon as the vendor tool adds a
    field; parsing the named fields is stable across its current output forms.
    """

    match = _NOTIFY_RE.search(line)
    if match is None:
        return None
    return int(match.group("status")), int(match.group("offset"))


class StreamingVAD:
    """Run one vendor VAD process and feed it PCM chunks incrementally.

    ``feed`` can be called with arbitrary chunk sizes.  Events are available
    through ``events`` concurrently, so a WebSocket handler can forward
    ``vad_end`` as soon as the 300 ms pause is observed while it continues to
    accept later audio.
    """

    def __init__(
        self,
        model_path: str | os.PathLike[str] | None = None,
        *,
        config: VADConfig | None = None,
        executable_path: str | os.PathLike[str] | None = None,
        open_timeout_s: float = 5.0,
    ) -> None:
        default_dir = Path(__file__).resolve().parent
        self.model_path = Path(model_path or default_dir / "vad_aicar_v0.16.bin").resolve()
        self.executable_path = Path(
            executable_path or default_dir / "test_vad_tool"
        ).resolve()
        self.config = config or VADConfig()
        self.config.validate()
        if open_timeout_s <= 0:
            raise ValueError("open_timeout_s must be positive")
        self.open_timeout_s = open_timeout_s

        self._process: asyncio.subprocess.Process | None = None
        self._writer: BinaryIO | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._events: asyncio.Queue[dict | None] = asyncio.Queue()
        self._tmpdir: tempfile.TemporaryDirectory[str] | None = None
        self._fifo_path: Path | None = None
        self._started = False
        self._closed = False
        self._pcm_bytes = 0
        self._segment_id = 0
        self._speech_active = False
        self._saw_vad_end = False
        self._stderr_lines: list[str] = []
        self._last_notification_monotonic: float | None = None

    @property
    def pcm_bytes_received(self) -> int:
        return self._pcm_bytes

    @property
    def speech_active(self) -> bool:
        return self._speech_active

    @property
    def vad_end_emitted(self) -> bool:
        return self._saw_vad_end

    @property
    def process(self) -> asyncio.subprocess.Process | None:
        return self._process

    def _command(self) -> list[str]:
        if not self.model_path.is_file():
            raise FileNotFoundError(f"VAD model not found: {self.model_path}")
        if not self.executable_path.is_file():
            raise FileNotFoundError(f"VAD executable not found: {self.executable_path}")

        args = [
            str(self.model_path),
            "{fifo}",
            str(self.config.wav_offset),
            str(self.config.pause_ms),
            str(self.config.is_reset),
            str(self.config.max_speech_ms),
            str(self.config.amplitude_value),
        ]
        if os.access(self.executable_path, os.X_OK):
            command = [str(self.executable_path), *args]
        else:
            # The checked-in vendor executable is often copied with mode 0644.
            # Do not chmod a shared model artifact; invoke its ELF interpreter
            # instead.
            interpreter = os.environ.get("VAD_ELF_INTERPRETER")
            if interpreter is None:
                interpreter = shutil.which("ld-linux-x86-64.so.2") or "/lib64/ld-linux-x86-64.so.2"
            if not os.path.exists(interpreter):
                raise RuntimeError(
                    f"VAD executable is not executable and ELF interpreter was not found: {interpreter}"
                )
            command = [interpreter, str(self.executable_path), *args]

        # The vendor program uses stdio buffering.  Its notifications must be
        # visible while the FIFO is still open, otherwise a normal pipe would
        # hold every vad_end until the client disconnects.  ``stdbuf`` is part
        # of coreutils on the target Linux images; retain a direct fallback for
        # minimal images where it is unavailable.
        stdbuf = shutil.which("stdbuf")
        if stdbuf:
            return [stdbuf, "-oL", "-eL", *command]
        return command

    async def start(self) -> None:
        if self._started:
            raise RuntimeError("VAD session has already started")
        if self._closed:
            raise RuntimeError("VAD session is closed")
        self.config.validate()

        self._tmpdir = tempfile.TemporaryDirectory(prefix="icar-vad-")
        self._fifo_path = Path(self._tmpdir.name) / "audio.wav"
        os.mkfifo(self._fifo_path, 0o600)
        command = [
            part.replace("{fifo}", str(self._fifo_path)) for part in self._command()
        ]
        try:
            self._process = await asyncio.create_subprocess_exec(
                *command,
                cwd=self._tmpdir.name,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            fd = await self._open_fifo_writer()
            # The non-blocking flag is only needed while waiting for the child
            # to open the FIFO.  Clear it before accepting audio so a fast
            # producer cannot get a short write and silently lose samples when
            # the kernel pipe buffer fills.
            flags = fcntl.fcntl(fd, fcntl.F_GETFL)
            fcntl.fcntl(fd, fcntl.F_SETFL, flags & ~os.O_NONBLOCK)
            self._writer = os.fdopen(fd, "wb", buffering=0)
            await asyncio.to_thread(self._write_all, _wav_header(self.config))
        except Exception:
            await self.close()
            raise

        self._started = True
        self._reader_task = asyncio.create_task(self._read_stdout())
        self._stderr_task = asyncio.create_task(self._read_stderr())

    async def _open_fifo_writer(self) -> int:
        assert self._fifo_path is not None
        deadline = time.monotonic() + self.open_timeout_s
        while True:
            try:
                return os.open(self._fifo_path, os.O_WRONLY | os.O_NONBLOCK)
            except OSError as exc:
                if exc.errno != errno.ENXIO:
                    raise
                if time.monotonic() >= deadline:
                    process = self._process
                    if process is not None and process.returncode is None:
                        process.terminate()
                        await process.wait()
                    raise TimeoutError("VAD process did not open its audio stream")
                await asyncio.sleep(0.01)

    def _write_all(self, data: bytes) -> None:
        if self._writer is None:
            raise RuntimeError("VAD audio pipe is not available")
        view = memoryview(data)
        while view:
            written = self._writer.write(view)
            if written is None or written <= 0:
                raise BrokenPipeError("VAD audio pipe closed")
            view = view[written:]

    async def _read_stdout(self) -> None:
        assert self._process is not None and self._process.stdout is not None
        try:
            while True:
                raw = await self._process.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                notification = parse_vad_notification(line)
                if notification is None:
                    continue
                status, offset = notification
                self._last_notification_monotonic = time.monotonic()
                if status == 1:
                    # The vendor tool can report several speech regions on one
                    # stream.  A new status=1 re-arms end detection.
                    if self._saw_vad_end and not self._speech_active:
                        self._segment_id += 1
                    self._speech_active = True
                    await self._events.put(
                        self._event("vad_start", offset, status=status)
                    )
                elif status == 0 and self._speech_active:
                    self._speech_active = False
                    self._saw_vad_end = True
                    event = self._event("vad_end", offset, status=status)
                    event["reason"] = "pause"
                    await self._events.put(event)
        finally:
            # A process exit without a parsed notification is surfaced after
            # ``finish`` through the stream_end event; it is not mistaken for
            # a 300 ms pause.
            if self._process.returncode is None:
                await self._process.wait()

    async def _read_stderr(self) -> None:
        assert self._process is not None and self._process.stderr is not None
        while True:
            raw = await self._process.stderr.readline()
            if not raw:
                return
            if len(self._stderr_lines) < 100:
                self._stderr_lines.append(raw.decode("utf-8", errors="replace").rstrip())

    def _event(self, event_type: str, offset_bytes: int, *, status: int) -> dict:
        bytes_per_second = self.config.sample_rate * self.config.channels * self.config.sample_width
        return {
            "type": event_type,
            "segment_id": self._segment_id,
            "status": status,
            "offset_bytes": offset_bytes,
            "offset_samples": offset_bytes // self.config.sample_width,
            "offset_ms": round(offset_bytes * 1000 / bytes_per_second, 3),
            "pause_ms": self.config.pause_ms,
            # This is the amount of audio already sent when the notification
            # was parsed.  It is useful for measuring the 300 ms detection lag.
            "detected_at_bytes": self._pcm_bytes,
            "detected_at_ms": round(self._pcm_bytes * 1000 / bytes_per_second, 3),
        }

    async def feed(self, pcm: bytes | bytearray | memoryview) -> None:
        if not self._started:
            raise RuntimeError("VAD session has not started")
        if self._closed:
            raise RuntimeError("VAD session is closed")
        data = bytes(pcm)
        frame_bytes = self.config.channels * self.config.sample_width
        if not data:
            return
        if len(data) % frame_bytes:
            raise ValueError(
                f"PCM chunk has {len(data)} bytes; expected a multiple of {frame_bytes}"
            )
        if self._writer is None:
            raise RuntimeError("VAD audio pipe is not available")
        try:
            await asyncio.to_thread(self._write_all, data)
        except (BrokenPipeError, OSError) as exc:
            raise RuntimeError("VAD process stopped while receiving audio") from exc
        self._pcm_bytes += len(data)

    async def events(self) -> AsyncIterator[dict]:
        """Yield model events until the session is closed."""

        while True:
            event = await self._events.get()
            if event is None:
                return
            yield event

    async def finish(self) -> None:
        """Close the input side and wait for the VAD process to drain."""

        if self._closed:
            return
        if not self._started:
            self._closed = True
            if self._tmpdir is not None:
                self._tmpdir.cleanup()
                self._tmpdir = None
            await self._events.put(None)
            return
        # ``test_vad_tool`` feeds an internal worker asynchronously.  A client
        # may upload a fixture faster than real time and immediately send
        # ``stop``; give that worker one pause window to consume the final
        # silence before EOF is sent down the FIFO.  In real-time operation the
        # window has already elapsed and this adds no delay after vad_end.
        if not self._saw_vad_end:
            await asyncio.sleep(self.config.pause_ms / 1000)
        if self._writer is not None:
            await asyncio.to_thread(self._writer.close)
            self._writer = None
        if self._reader_task is not None:
            await self._reader_task
        if self._stderr_task is not None:
            await self._stderr_task
        if self._process is not None and self._process.returncode is None:
            await self._process.wait()
        self._closed = True
        if self._tmpdir is not None:
            self._tmpdir.cleanup()
            self._tmpdir = None
        await self._events.put(None)

    async def close(self) -> None:
        """Release the FIFO and process, including on client disconnect."""

        if self._closed:
            return
        if self._writer is not None:
            try:
                await asyncio.to_thread(self._writer.close)
            except Exception:
                pass
            self._writer = None
        if self._process is not None and self._process.returncode is None:
            self._process.terminate()
            try:
                await asyncio.wait_for(self._process.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                self._process.kill()
                await self._process.wait()
        for task in (self._reader_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
        for task in (self._reader_task, self._stderr_task):
            if task is not None:
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        self._closed = True
        if self._tmpdir is not None:
            self._tmpdir.cleanup()
            self._tmpdir = None
        # Unblock an event forwarding task during disconnect cleanup.
        await self._events.put(None)


__all__ = ["StreamingVAD", "VADConfig", "parse_vad_notification"]
