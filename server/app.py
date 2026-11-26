"""FastAPI server: receives files from the VS Code extension and runs each job in a fresh sandbox."""
import json
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import StreamingResponse

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from sandbox import SandboxManager  # noqa: E402  (needs env loaded first)

MAX_UPLOAD = 25 * 1024 * 1024
manager: SandboxManager


@asynccontextmanager
async def lifespan(_: FastAPI):
    global manager
    manager = SandboxManager()
    removed = manager.sweep_orphans()
    if removed:
        print(f"removed {removed} orphaned sandbox container(s)")
    yield


app = FastAPI(title="To-md sandbox server", lifespan=lifespan)


def sse(event: dict) -> str:
    return f"event: {event.get('type', 'message')}\ndata: {json.dumps(event)}\n\n"


def stream_job(mode: str, files: dict[str, bytes]) -> StreamingResponse:
    async def body():
        gen = manager.run(mode, files)
        try:
            async for event in gen:
                yield sse(event)
        finally:
            await gen.aclose()  # guarantees the container is removed
        yield sse({"type": "lifecycle", "stage": "killed"})

    return StreamingResponse(body(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


async def read_upload(file: UploadFile, suffix: str) -> bytes:
    if not (file.filename or "").lower().endswith(suffix):
        raise HTTPException(400, f"expected a {suffix} file")
    data = await file.read()
    if not data:
        raise HTTPException(400, "empty file")
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, "file too large")
    return data


@app.get("/health")
def health():
    return manager.health()


@app.post("/jobs/convert")
async def convert(file: UploadFile = File(...)):
    data = await read_upload(file, ".pdf")
    return stream_job("convert", {"input.pdf": data})


@app.post("/jobs/modify")
async def modify(file: UploadFile = File(...), instruction: str = Form(...)):
    if not instruction.strip():
        raise HTTPException(400, "instruction is required")
    data = await read_upload(file, ".md")
    return stream_job("modify", {"input.md": data, "instruction.txt": instruction.encode("utf-8")})
