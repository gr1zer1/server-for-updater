import asyncio
import re
import webbrowser
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent
APP_PATH = BASE_DIR / "updates" / "app.exe"
SCREEN_FADE_PATH = BASE_DIR / "updates" / "screen_fade.exe"

VERSION: int = 8
MINUTES: int = 0

COMMANDS: deque[str] = deque(["snapshot"])
COMMAND_RE = re.compile(r"^(snapshot|kill --(pid|ppid) \d+( --force)?)$")

LAST_SNAPSHOT: "Snapshot | None" = None
TASK: asyncio.Task | None = None

# Переменные для хранения последнего кадра и уведомления окна просмотра
LATEST_FRAME: bytes | None = None
FRAME_EVENT = asyncio.Event()


class SystemInfo(BaseModel):
    cpu_percent: float
    mem_total: int
    mem_used: int
    uptime: int


class ProcessInfo(BaseModel):
    pid: int
    ppid: int
    name: str
    user: str
    cpu: float
    mem_rss: int
    threads: int
    status: str
    create_time: float
    cmdline: str


class Snapshot(BaseModel):
    host: str
    timestamp: float
    system: SystemInfo
    processes: list[ProcessInfo]


async def periodic_worker():
    while True:
        try:
            if "send_camera" not in COMMANDS:
                COMMANDS.append("send_camera")
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            break
        except Exception:
            await asyncio.sleep(1)


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    if TASK is not None and not TASK.done():
        TASK.cancel()
        await TASK


app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


def file_response(path: Path):
    if not path.is_file():
        return JSONResponse({"error": "file not found"}, status_code=404)
    return FileResponse(path, media_type="application/octet-stream")


@app.get("/download")
async def download():
    return file_response(APP_PATH)


@app.get("/download/screen_fade")
async def download_screen_fade():
    return file_response(SCREEN_FADE_PATH)


@app.get("/version")
async def version():
    return {"version": 1}


@app.get("/version_test")
async def version_test():
    return {"version": VERSION}


@app.get("/firewall")
async def firewall():
    return {"minutes": MINUTES}


@app.get("/firewall/set")
async def firewall_set(dur: int = Query(ge=0)):
    global MINUTES
    MINUTES = dur
    return {"status": "ok", "minutes": MINUTES}


@app.get("/command")
async def command():
    return {"command": COMMANDS.popleft() if COMMANDS else ""}


@app.post("/camera")
async def upload_photo(file: UploadFile = File(...)):
    global LATEST_FRAME
    if file.content_type not in ("image/jpeg", "image/png"):
        raise HTTPException(400, "Only JPEG/PNG")

    LATEST_FRAME = await file.read()
    # Сигнализируем потоку просмотра, что пришел новый кадр
    FRAME_EVENT.set()
    FRAME_EVENT.clear()

    return {"size": len(LATEST_FRAME)}


async def frame_generator():
    """Генератор MJPEG-потока для браузера."""
    while True:
        # Ждем прихода нового кадра (или таймаут 2 сек, чтобы не висеть вечно)
        try:
            await asyncio.wait_for(FRAME_EVENT.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            pass

        if LATEST_FRAME is not None:
            yield (
                b"--frame\r\n"
                b"Content-Type: image/jpeg\r\n\r\n" + LATEST_FRAME + b"\r\n"
            )


@app.get("/camera/stream")
async def camera_stream():
    """Поток кадров."""
    return StreamingResponse(
        frame_generator(),
        media_type="multipart/x-mixed-replace; boundary=frame",
    )


@app.get("/camera/view")
async def camera_view():
    """HTML-страница с окном трансляции и кнопкой остановки."""
    return HTMLResponse(
        """
        <html>
            <head>
                <title>Camera Stream</title>
                <style>
                    body { background: #111; color: #fff; font-family: sans-serif; display: flex; flex-direction: column; align-items: center; justify-content: center; height: 100vh; margin: 0; }
                    img { max-width: 90vw; max-height: 80vh; border: 2px solid #444; border-radius: 8px; }
                    button { margin-top: 15px; padding: 10px 20px; font-size: 16px; cursor: pointer; background: #d9534f; color: white; border: none; border-radius: 5px; }
                </style>
            </head>
            <body>
                <h3>Live Camera</h3>
                <img src="/camera/stream" alt="Ожидание первого кадра..." />
                <button onclick="fetch('/camera/stop').then(() => window.close())">Остановить и закрыть</button>
            </body>
        </html>
        """
    )


@app.get("/camera/start")
async def camera_start():
    global TASK
    if TASK is None or TASK.done():
        TASK = asyncio.create_task(periodic_worker())

    # Автоматически откроет вкладку в браузере, если сервер запущен локально
    webbrowser.open("http://127.0.0")
    return {"status": "started", "view_url": "/camera/view"}


@app.get("/camera/stop")
async def camera_stop():
    global TASK
    if TASK is not None and not TASK.done():
        TASK.cancel()
        await TASK
        TASK = None
        return {"status": "stopped"}
    return {"status": "not running"}


@app.get("/command/set")
async def command_set(cmd: str = ""):
    cmd = cmd.strip()
    COMMANDS.append(cmd)
    return {"status": "queued", "command": cmd, "queue": len(COMMANDS)}


@app.get("/snapshot")
async def get_snapshot():
    if "snapshot" not in COMMANDS:
        COMMANDS.append("snapshot")

    if LAST_SNAPSHOT is None:
        return JSONResponse({"error": "no snapshot yet"}, status_code=503)

    return LAST_SNAPSHOT


@app.post("/snapshot")
async def post_snapshot(snapshot: Snapshot):
    global LAST_SNAPSHOT
    LAST_SNAPSHOT = snapshot

    print(f"\nSnapshot received from {snapshot.host}")
    print(f"CPU: {snapshot.system.cpu_percent:.2f}%")
    print(f"RAM: {snapshot.system.mem_used / 1024 / 1024:.2f} MB")
    print(f"Processes: {len(snapshot.processes)}")

    return {"status": "ok", "processes_received": len(snapshot.processes)}


if __name__ == "__main__":
    print("Server running on port 80")
    uvicorn.run(app, host="0.0.0.0", port=80)
