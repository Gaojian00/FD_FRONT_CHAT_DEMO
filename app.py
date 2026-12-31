import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from audit import Journal
from delegate import delegate_client
from session import Session
from settings import VAD_PAUSE_MS, MAX_SPEECH_MS, SILENCE_TIMEOUT_MS, MCP_DELAY_MS, DELEGATE_DELAY_MS, VAD_RANGE, TIMEOUT_RANGE
from query_tools import FUNCTIONS
from volc_tts import SPEAKER, RATE
from word_timing import alignment_pool, warm_alignment

ROOT = Path(__file__).resolve().parent
journal = Journal()


@asynccontextmanager
async def lifespan(app):
    journal.start()
    pool = alignment_pool()
    warmup = asyncio.get_running_loop().run_in_executor(pool, warm_alignment)
    try:
        async with delegate_client() as client:
            app.state.delegate_client = client
            yield
    finally:
        await asyncio.gather(warmup, return_exceptions=True)
        pool.shutdown(wait=True, cancel_futures=True)
        alignment_pool.cache_clear()
        journal.stop()


app = FastAPI(docs_url=None, redoc_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


@app.get("/")
async def index():
    return FileResponse(ROOT / "static/index.html", headers={"Cache-Control": "no-cache"})


@app.get("/settings")
async def settings_page():
    return FileResponse(ROOT / "static/settings.html", headers={"Cache-Control": "no-cache"})


@app.get("/api/settings")
async def settings():
    return {"functions": FUNCTIONS, "vad_pause_ms": VAD_PAUSE_MS, "vad_range": VAD_RANGE,
            "timeout_ms": SILENCE_TIMEOUT_MS, "timeout_range": TIMEOUT_RANGE, "max_speech_ms": MAX_SPEECH_MS,
            "input_rate": 16000, "tts_rate": RATE, "speaker": SPEAKER,
            "mcp_delay_ms": MCP_DELAY_MS, "delegate_delay_ms": DELEGATE_DELAY_MS}


@app.get("/health")
async def health():
    return {"ok": True, "front": "V4", "sample_rate": 16000, "mcp_delay_ms": MCP_DELAY_MS}


@app.websocket("/ws")
async def duplex(socket: WebSocket,
                 vad_pause_ms: int = Query(VAD_PAUSE_MS, ge=VAD_RANGE[0], le=VAD_RANGE[1]),
                 timeout_ms: int = Query(SILENCE_TIMEOUT_MS, ge=TIMEOUT_RANGE[0], le=TIMEOUT_RANGE[1])):
    # Requests from the served page and local replay clients are supported.
    origin = socket.headers.get("origin")
    if origin and origin.split("://", 1)[-1] != socket.headers.get("host"):
        await socket.close(code=1008)
        return
    await socket.accept()
    session = Session(socket, journal, app.state.delegate_client, pause_ms=vad_pause_ms, timeout_ms=timeout_ms)
    try:
        await session.run()
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        session.log("session_error", {"message": str(exc) or type(exc).__name__}, level="ERROR")
        try:
            await socket.send_json({"type": "error", "message": str(exc) or type(exc).__name__})
        except (RuntimeError, OSError, WebSocketDisconnect):
            pass
    finally:
        session.log("session_closed", {})
        try:
            await socket.close()
        except (RuntimeError, OSError, WebSocketDisconnect):
            pass
