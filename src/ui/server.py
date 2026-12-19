"""
Interactive Japan Sakura WebUI Server for Laya (FastAPI + WebSocket).

Runs locally on 127.0.0.1 and powers both:
  - Browser WebUI mode: `python scripts/run.py --webui`
  - Native desktop app mode: `python scripts/run.py --app` (via pywebview)
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel

from src.core.agent import LayaAgent
from src.core.proactive import proactive_engine
from src.core.scheduler import scheduler
from src.tools.lab_tools import build_lab_toc_pdf
from src.tools.registry import _TOOLS, ensure_tools_loaded
from src.utils.config import load_config
from src.utils.logger import get_logger, setup_logging

logger = get_logger("ui.webui")

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
UI_FILE = ROOT_DIR / "ui" / "sakura.html"
GENERATED_PDFS: dict[str, Path] = {}


class ChatRequest(BaseModel):
    message: str


class ConfirmRequest(BaseModel):
    approved: bool


class LabExperimentItem(BaseModel):
    exp: str = ""
    date: str = ""
    name: str
    url: str = ""


class LabPdfRequest(BaseModel):
    title: str
    student_name: str = ""
    register_number: str = ""
    declaration: str = "I confirm that the experiments and GitHub links provided are entirely my own work."
    experiments: list[LabExperimentItem]


class TTSRequest(BaseModel):
    text: str


class ModelSelectRequest(BaseModel):
    provider: str | None = None
    ollama_model: str | None = None
    llamacpp_url: str | None = None
    temperature: float | None = None
    top_p: float | None = None
    max_tool_steps: int | None = None


class _WebUIState:
    def __init__(self) -> None:
        self.agent: LayaAgent | None = None
        self.clients: set[WebSocket] = set()
        self.lock = asyncio.Lock()
        self.started_at = time.time()

    def ensure_agent(self) -> LayaAgent:
        if self.agent is None:
            setup_logging(log_dir=ROOT_DIR / "logs", human_readable=True)
            ensure_tools_loaded()
            cfg_path = ROOT_DIR / "config" / "settings.yaml"
            cfg = load_config(cfg_path if cfg_path.exists() else None)
            self.agent = LayaAgent(cfg)
            proactive_engine.start()
        return self.agent

    async def broadcast(self, event: dict[str, Any]) -> None:
        dead: list[WebSocket] = []
        payload = json.dumps(event, default=str)
        for ws in list(self.clients):
            try:
                await ws.send_text(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)


state = _WebUIState()
app = FastAPI(title="Laya Sakura WebUI", docs_url=None, redoc_url=None)


def _list_tools_grouped() -> list[dict[str, Any]]:
    ensure_tools_loaded()
    items = []
    for name in sorted(_TOOLS):
        defn = _TOOLS[name].definition
        items.append({
            "name": defn.name,
            "description": defn.description,
            "category": defn.category,
            "permission": defn.permission.value,
            "enabled": defn.enabled,
        })
    return items


@app.on_event("startup")
async def _on_startup() -> None:
    state.ensure_agent()
    try:
        scheduler.start()
    except Exception:
        pass
    logger.info("Laya Sakura WebUI ready.")


@app.on_event("shutdown")
async def _on_shutdown() -> None:
    try:
        proactive_engine.stop()
    except Exception:
        pass


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    if not UI_FILE.exists():
        raise HTTPException(status_code=404, detail="Sakura UI file not found.")
    return HTMLResponse(UI_FILE.read_text(encoding="utf-8"))


@app.get("/api/status")
async def api_status() -> JSONResponse:
    agent = state.ensure_agent()
    snap = agent.get_status_snapshot()
    snap["uptime_seconds"] = int(time.time() - state.started_at)
    return JSONResponse(snap)


@app.get("/api/tools")
async def api_tools() -> JSONResponse:
    return JSONResponse({"tools": _list_tools_grouped()})


@app.get("/api/models")
async def api_models() -> JSONResponse:
    agent = state.ensure_agent()
    return JSONResponse(agent.system2.get_backends_status())


@app.post("/api/models/probe")
async def api_models_probe() -> JSONResponse:
    agent = state.ensure_agent()
    status = agent.system2.probe_backends()
    await state.broadcast({"type": "status", "data": agent.get_status_snapshot()})
    return JSONResponse(status)


@app.post("/api/models/select")
async def api_models_select(req: ModelSelectRequest) -> JSONResponse:
    agent = state.ensure_agent()
    status = agent.system2.select_backend(
        provider=req.provider,
        ollama_model=req.ollama_model,
        llamacpp_url=req.llamacpp_url,
        temperature=req.temperature,
        top_p=req.top_p,
        max_tool_steps=req.max_tool_steps,
    )
    await state.broadcast({"type": "status", "data": agent.get_status_snapshot()})
    return JSONResponse(status)


@app.post("/api/chat")
async def api_chat(req: ChatRequest) -> JSONResponse:
    text = req.message.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Message cannot be empty.")
    agent = state.ensure_agent()
    events: list[dict[str, Any]] = []

    async def on_event(ev: dict[str, Any]) -> None:
        events.append(ev)
        await state.broadcast(ev)

    async with state.lock:
        reply = await agent.process_request(text, on_event=on_event)

    await state.broadcast({"type": "state", "state": "idle"})
    return JSONResponse({
        "reply": reply,
        "events": events,
        "pending_confirmation": agent._pending_confirmation,
    })


@app.post("/api/confirm")
async def api_confirm(req: ConfirmRequest) -> JSONResponse:
    agent = state.ensure_agent()
    events: list[dict[str, Any]] = []

    async def on_event(ev: dict[str, Any]) -> None:
        events.append(ev)
        await state.broadcast(ev)

    async with state.lock:
        reply = await agent.confirm_pending(req.approved, on_event=on_event)

    await state.broadcast({"type": "state", "state": "idle"})
    return JSONResponse({
        "reply": reply,
        "events": events,
        "pending_confirmation": agent._pending_confirmation,
    })


@app.post("/api/reset")
async def api_reset() -> JSONResponse:
    agent = state.ensure_agent()
    agent.system2.history.clear()
    agent._pending_confirmation = None
    return JSONResponse({"ok": True})


@app.post("/api/lab-pdf")
async def api_lab_pdf(req: LabPdfRequest) -> JSONResponse:
    exps = [e.model_dump() for e in req.experiments if e.name.strip()]
    if not exps:
        raise HTTPException(status_code=400, detail="Add at least one experiment.")
    try:
        pdf_path = build_lab_toc_pdf(
            title=req.title.strip() or "Lab Experiments",
            experiments=exps,
            student_name=req.student_name.strip(),
            register_number=req.register_number.strip(),
            declaration=req.declaration.strip(),
        )
        GENERATED_PDFS[pdf_path.name] = pdf_path
        return JSONResponse({
            "ok": True,
            "filename": pdf_path.name,
            "path": str(pdf_path),
            "download_url": f"/api/download/{pdf_path.name}",
            "experiment_count": len(exps),
        })
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/download/{filename}")
async def api_download(filename: str) -> FileResponse:
    path = GENERATED_PDFS.get(filename)
    if not path or not path.exists():
        raise HTTPException(status_code=404, detail="Generated PDF not found.")
    return FileResponse(path, media_type="application/pdf", filename=path.name)


@app.post("/api/tts")
async def api_tts(req: TTSRequest) -> FileResponse:
    """Synthesize spoken audio using Edge-TTS for optional voice playback in WebUI."""
    text = req.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Empty text.")
    try:
        import edge_tts

        tmp_file = Path(tempfile.gettempdir()) / f"laya_tts_{int(time.time()*1000)}.mp3"
        comm = edge_tts.Communicate(text[:1200], voice="en-US-AriaNeural")
        await comm.save(str(tmp_file))
        return FileResponse(tmp_file, media_type="audio/mpeg", filename="laya_reply.mp3")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"TTS unavailable: {e}")


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket) -> None:
    await ws.accept()
    state.clients.add(ws)
    agent = state.ensure_agent()
    try:
        await ws.send_text(json.dumps({
            "type": "status",
            "data": agent.get_status_snapshot(),
        }, default=str))

        while True:
            raw = await ws.receive_text()
            msg = json.loads(raw)
            kind = msg.get("type")

            if kind == "ping":
                await ws.send_text(json.dumps({
                    "type": "status",
                    "data": agent.get_status_snapshot(),
                }, default=str))

            elif kind == "chat":
                user_text = str(msg.get("message", "")).strip()
                if not user_text:
                    continue
                t0 = time.time()

                async def on_event(ev: dict[str, Any]) -> None:
                    await ws.send_text(json.dumps(ev, default=str))

                async with state.lock:
                    try:
                        reply = await agent.process_request(user_text, on_event=on_event)
                    except Exception as e:
                        reply = f"Something went wrong: {e}"
                        await ws.send_text(json.dumps({"type": "state", "state": "error"}))

                latency_ms = round((time.time() - t0) * 1000)
                await ws.send_text(json.dumps({
                    "type": "reply",
                    "text": reply,
                    "latency_ms": latency_ms,
                    "pending_confirmation": agent._pending_confirmation,
                }, default=str))
                await ws.send_text(json.dumps({"type": "state", "state": "idle"}))
                await ws.send_text(json.dumps({
                    "type": "status",
                    "data": agent.get_status_snapshot(),
                }, default=str))

            elif kind == "confirm":
                approved = bool(msg.get("approved", False))
                t0 = time.time()

                async def on_event(ev: dict[str, Any]) -> None:
                    await ws.send_text(json.dumps(ev, default=str))

                async with state.lock:
                    reply = await agent.confirm_pending(approved, on_event=on_event)

                latency_ms = round((time.time() - t0) * 1000)
                await ws.send_text(json.dumps({
                    "type": "reply",
                    "text": reply,
                    "latency_ms": latency_ms,
                    "pending_confirmation": agent._pending_confirmation,
                }, default=str))
                await ws.send_text(json.dumps({"type": "state", "state": "idle"}))
                await ws.send_text(json.dumps({
                    "type": "status",
                    "data": agent.get_status_snapshot(),
                }, default=str))

    except WebSocketDisconnect:
        state.clients.discard(ws)
    except Exception as e:
        logger.debug(f"WebSocket closed with error: {e}")
        state.clients.discard(ws)


def run_webui(host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True, native_app: bool = False) -> None:
    """Start the Laya Sakura WebUI in either browser or native pywebview desktop window."""
    import uvicorn

    url = f"http://{host}:{port}"
    print(f"\n  🌸 Laya Sakura WebUI starting at {url}\n")

    if native_app:
        try:
            import webview

            def _serve() -> None:
                if os.name == "nt":
                    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
                uvicorn.run(app, host=host, port=port, log_level="warning")

            t = threading.Thread(target=_serve, daemon=True)
            t.start()
            time.sleep(1.2)
            webview.create_window(
                "Laya — 桜 Voice Assistant",
                url,
                width=1280,
                height=820,
                min_size=(900, 620),
                background_color="#14111c",
            )
            webview.start()
            return
        except Exception as e:
            logger.warning(f"Native pywebview window unavailable ({e}); falling back to browser.")

    if open_browser:
        def _open() -> None:
            time.sleep(1.0)
            webbrowser.open(url)
        threading.Thread(target=_open, daemon=True).start()

    uvicorn.run(app, host=host, port=port, log_level="info")
