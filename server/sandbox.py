"""Creates one throwaway Docker container per job, streams its events, and always destroys it."""
import asyncio
import io
import json
import os
import tarfile
import threading
import time
import uuid
from typing import AsyncIterator

import docker
from docker.errors import DockerException, NotFound

LABEL = "tomd.job"


def _tar(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.uid = info.gid = 1000  # the sandbox's non-root 'agent' user
            info.mode = 0o644
            info.mtime = int(time.time())
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _untar_one(stream) -> bytes:
    buf = io.BytesIO(b"".join(stream))
    with tarfile.open(fileobj=buf) as tar:
        member = next(m for m in tar.getmembers() if m.isfile())
        return tar.extractfile(member).read()


class SandboxManager:
    def __init__(self) -> None:
        self.client = docker.from_env()
        self.image = os.environ.get("SANDBOX_IMAGE", "tomd-sandbox")
        self.timeout = int(os.environ.get("JOB_TIMEOUT_S", "600"))

    def health(self) -> dict:
        try:
            self.client.ping()
            self.client.images.get(self.image)
            return {"docker": True, "image": self.image}
        except DockerException as e:
            return {"docker": False, "error": str(e)}

    def sweep_orphans(self) -> int:
        """Remove sandbox containers left behind by a crashed server."""
        orphans = self.client.containers.list(all=True, filters={"label": LABEL})
        for c in orphans:
            c.remove(force=True)
        return len(orphans)

    async def run(self, mode: str, files: dict[str, bytes]) -> AsyncIterator[dict]:
        job_id = uuid.uuid4().hex[:12]
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()
        container = None
        started = time.monotonic()

        def put(event: dict) -> None:
            loop.call_soon_threadsafe(queue.put_nowait, event)

        try:
            container = await asyncio.to_thread(
                self.client.containers.create,
                self.image,
                command=["--mode", mode],
                name=f"tomd-{job_id}",
                labels={LABEL: job_id},
                environment={
                    "GOOGLE_API_KEY": os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY", ""),
                    "GEMINI_MODEL": os.environ.get("GEMINI_MODEL", "gemini-2.5-flash"),
                },
                mem_limit="1g",
                nano_cpus=1_000_000_000,
                pids_limit=256,
                cap_drop=["ALL"],
                security_opt=["no-new-privileges"],
                user="agent",
            )
            yield {"type": "lifecycle", "stage": "created", "job": job_id, "container": container.short_id}

            await asyncio.to_thread(container.put_archive, "/workspace", _tar(files))
            await asyncio.to_thread(container.start)
            yield {"type": "lifecycle", "stage": "started", "job": job_id}

            def pump_logs() -> None:
                pending = b""
                try:
                    for chunk in container.logs(stream=True, follow=True, stdout=True, stderr=True):
                        pending += chunk
                        while b"\n" in pending:
                            line, pending = pending.split(b"\n", 1)
                            text = line.decode("utf-8", "replace").strip()
                            if not text:
                                continue
                            try:
                                event = json.loads(text)
                                if not isinstance(event, dict):
                                    raise ValueError
                            except ValueError:
                                event = {"type": "log", "text": text}
                            put(event)
                finally:
                    put(None)

            threading.Thread(target=pump_logs, daemon=True).start()

            deadline = started + self.timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    yield {"type": "error", "message": f"sandbox timed out after {self.timeout}s"}
                    return
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=remaining)
                except asyncio.TimeoutError:
                    continue
                if event is None:
                    break
                yield event

            status = await asyncio.to_thread(container.wait, timeout=30)
            code = status.get("StatusCode", -1)
            if code != 0:
                yield {"type": "error", "message": f"sandbox exited with code {code}"}
                return

            stream, _ = await asyncio.to_thread(container.get_archive, "/workspace/output.md")
            markdown = (await asyncio.to_thread(_untar_one, stream)).decode("utf-8")
            yield {"type": "result", "markdown": markdown, "seconds": round(time.monotonic() - started, 1)}
        except DockerException as e:
            yield {"type": "error", "message": f"docker: {e}"}
        finally:
            # Runs on success, error, timeout, and client disconnect (generator closed).
            # Synchronous on purpose: awaiting here can be cancelled on disconnect.
            if container is not None:
                try:
                    container.remove(force=True)
                except NotFound:
                    pass
