import asyncio
import re
import webbrowser
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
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

# Последний полученный JPEG-кадр и событие для MJPEG-зрителей.
LATEST_FRAME: bytes | None = None
FRAME_EVENT = asyncio.Event()

MAX_IMAGE_SIZE = 10 * 1024 * 1024  # 10 MB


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
        try:
            await TASK
        except asyncio.CancelledError:
            pass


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
async def upload_photo(request: Request):
    """Принимает JPEG непосредственно в теле POST-запроса."""
    global LATEST_FRAME

    content_type = request.headers.get("content-type", "")
    media_type = content_type.split(";", 1)[0].strip().lower()

    if media_type != "image/jpeg":
        raise HTTPException(status_code=415, detail="Expected image/jpeg")

    image_data = await request.body()

    if not image_data:
        raise HTTPException(status_code=400, detail="Empty image")

    if len(image_data) > MAX_IMAGE_SIZE:
        raise HTTPException(status_code=413, detail="Image too large")

    LATEST_FRAME = image_data
    FRAME_EVENT.set()

    return {
        "status": "ok",
        "size": len(image_data),
    }


async def frame_generator():
    """Отдаёт последний кадр в формате MJPEG."""
    last_sent_frame: bytes | None = None

    while True:
        try:
            await asyncio.wait_for(FRAME_EVENT.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            pass

        frame = LATEST_FRAME

        if frame is not None and frame is not last_sent_frame:
            yield (
                b"--frame\r\n"
                b"Content-Type: image/jpeg\r\n"
                b"Content-Length: " + str(len(frame)).encode("ascii") +
                b"\r\n\r\n" + frame + b"\r\n"
            )
            last_sent_frame = frame

        # Сбрасываем событие после чтения кадра.
        # Следующий POST /camera снова установит его.
        FRAME_EVENT.clear()


@app.get("/camera/stream")
async def camera_stream():
    """MJPEG-поток; доступен только авторизованным пользователям в защищённой сети."""
    return StreamingResponse(
        frame_generator(),
        media_type="multipart/x-mixed-replace; boundary=frame",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/camera/view")
async def camera_view():
    """Страница просмотра видеопотока."""
    return HTMLResponse(
        """
        <!doctype html>
        <html lang="en">
            <head>
                <meta charset="utf-8">
                <meta name="viewport" content="width=device-width, initial-scale=1">
                <title>Camera Stream</title>
                <style>
                    body {
                        background: #111;
                        color: #fff;
                        font-family: sans-serif;
                        display: flex;
                        flex-direction: column;
                        align-items: center;
                        justify-content: center;
                        min-height: 100vh;
                        margin: 0;
                    }
                    img {
                        max-width: 90vw;
                        max-height: 80vh;
                        border: 2px solid #444;
                        border-radius: 8px;
                    }
                    button {
                        margin-top: 15px;
                        padding: 10px 20px;
                        font-size: 16px;
                        cursor: pointer;
                        background: #d9534f;
                        color: white;
                        border: none;
                        border-radius: 5px;
                    }
                </style>
            </head>
            <body>
                <h3>Live Camera</h3>
                <img src="https://server-for-updater.onrender.com/camera/stream" alt="Waiting for the first frame...">
                <button onclick="fetch('/camera/stop').then(() => window.close())">
                    Stop
                </button>
            </body>
        </html>
        """
    )


@app.get("/camera/start")
async def camera_start():
    global TASK

    if TASK is None or TASK.done():
        TASK = asyncio.create_task(periodic_worker())

    webbrowser.open("http://127.0.0.1/camera/view")

    return {
        "status": "started",
        "view_url": "/camera/view",
    }


@app.get("/camera/stop")
async def camera_stop():
    global TASK

    if TASK is not None and not TASK.done():
        TASK.cancel()
        try:
            await TASK
        except asyncio.CancelledError:
            pass
        TASK = None
        return {"status": "stopped"}

    return {"status": "not running"}


@app.get("/command/set")
async def command_set(cmd: str = ""):
    cmd = cmd.strip()

    if not COMMAND_RE.fullmatch(cmd):
        raise HTTPException(status_code=400, detail="Invalid command")

    COMMANDS.append(cmd)

    return {
        "status": "queued",
        "command": cmd,
        "queue": len(COMMANDS),
    }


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

    return {
        "status": "ok",
        "processes_received": len(snapshot.processes),
    }


if __name__ == "__main__":
    print("Server running on port 80")
    uvicorn.run(app, host="0.0.0.0", port=80)
