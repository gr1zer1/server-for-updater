
import asyncio
import re
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent
APP_PATH = BASE_DIR / "updates" / "app.exe"
SCREEN_FADE_PATH = BASE_DIR / "updates" / "screen_fade.exe"

VERSION: int = 8
MINUTES: int = 0

COMMANDS: deque[str] = deque(["snapshot"])
COMMAND_RE = re.compile(r"^(snapshot|kill --(pid|ppid) \d+( --force)?)$")

LAST_SNAPSHOT: "Snapshot | None" = None

# Последняя полученная фотография
LATEST_FRAME: bytes | None = None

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


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield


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
        return JSONResponse(
            {"error": "file not found"},
            status_code=404
        )

    return FileResponse(
        path,
        media_type="application/octet-stream"
    )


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

    return {
        "status": "ok",
        "minutes": MINUTES
    }


@app.get("/command")
async def command():
    return {
        "command": COMMANDS.popleft() if COMMANDS else ""
    }


# ==========================================
# CAMERA
# ==========================================

@app.post("/camera")
async def upload_photo(request: Request):
    """
    Принимает JPEG-фотографию от Rust-клиента.
    Сохраняет последнюю фотографию в оперативной памяти.
    """

    global LATEST_FRAME

    content_type = request.headers.get("content-type", "")
    media_type = content_type.split(";", 1)[0].strip().lower()

    if media_type != "image/jpeg":
        raise HTTPException(
            status_code=415,
            detail="Expected image/jpeg"
        )

    image_data = await request.body()

    if not image_data:
        raise HTTPException(
            status_code=400,
            detail="Empty image"
        )

    if len(image_data) > MAX_IMAGE_SIZE:
        raise HTTPException(
            status_code=413,
            detail="Image too large"
        )

    LATEST_FRAME = image_data

    return {
        "status": "ok",
        "size": len(image_data)
    }


@app.get("/camera/get")
async def get_photo():
    """
    Возвращает последнюю полученную фотографию.
    Response Content-Type: image/jpeg
    """

    if LATEST_FRAME is None:
        raise HTTPException(
            status_code=404,
            detail="No photo available"
        )

    return Response(
        content=LATEST_FRAME,
        media_type="image/jpeg",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": "inline; filename=camera.jpg"
        }
    )

@app.get("camera/make")
async def make_photo():
    COMMANDS.append("send_camera")


# ==========================================
# COMMANDS
# ==========================================

@app.get("/command/set")
async def command_set(cmd: str = ""):
    cmd = cmd.strip()

    if not COMMAND_RE.fullmatch(cmd):
        raise HTTPException(
            status_code=400,
            detail="Invalid command"
        )

    COMMANDS.append(cmd)

    return {
        "status": "queued",
        "command": cmd,
        "queue": len(COMMANDS)
    }


# ==========================================
# SNAPSHOT
# ==========================================

@app.get("/snapshot")
async def get_snapshot():

    if "snapshot" not in COMMANDS:
        COMMANDS.append("snapshot")

    if LAST_SNAPSHOT is None:
        return JSONResponse(
            {"error": "no snapshot yet"},
            status_code=503
        )

    return LAST_SNAPSHOT


@app.post("/snapshot")
async def post_snapshot(snapshot: Snapshot):
    global LAST_SNAPSHOT

    LAST_SNAPSHOT = snapshot

    print(f"\nSnapshot received from {snapshot.host}")
    print(f"CPU: {snapshot.system.cpu_percent:.2f}%")
    print(
        f"RAM: "
        f"{snapshot.system.mem_used / 1024 / 1024:.2f} MB"
    )
    print(f"Processes: {len(snapshot.processes)}")

    return {
        "status": "ok",
        "processes_received": len(snapshot.processes)
    }


# ==========================================
# MAIN
# ==========================================

if __name__ == "__main__":
    print("Server running on port 80")

    uvicorn.run(
        app,
        host="0.0.0.0",
        port=80
    )
