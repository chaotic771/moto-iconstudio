"""
Moto Pack Studio - small job-queue web service.
Serves the PWA front-end (static/) and runs APK conversions one at a time.

  python server.py            -> http://0.0.0.0:8000
  uvicorn server:app --host 0.0.0.0 --port 8000

Environment:
  MOTO_TOOLS_DIR   folder holding apktool.jar + uber-apk-signer.jar   (default ./tools)
  MOTO_KEYSTORE    PKCS#12 keystore file for signing (default ./signing/ports.p12; debug key if missing)
  MOTO_KEYSTORE_B64  ...or that same keystore as base64, for hosts that only offer env secrets
  MOTO_KS_ALIAS / MOTO_KS_PASS  keystore alias / password              (default liquidglass / liquidglass)
  MOTO_MAX_MB      max upload size in MB                               (default 600)
  MOTO_JOB_TTL_MIN minutes to keep finished jobs                       (default 120)
  MOTO_JOBS_DIR    where job work dirs go                              (default ./jobs)
  PORT             listen port for `python server.py`                  (default 8000)
"""
from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
import uuid
import zipfile
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from converter import ConvError, JAVA, Pipeline, validate_apk

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
JOBS = Path(os.environ.get("MOTO_JOBS_DIR", ROOT / "jobs"))
TOOLS = Path(os.environ.get("MOTO_TOOLS_DIR", ROOT / "tools"))


def _keystore_path() -> Path:
    """Signing key: MOTO_KEYSTORE_B64 (base64 PKCS#12 for cloud hosts) wins, else the MOTO_KEYSTORE file."""
    b64 = os.environ.get("MOTO_KEYSTORE_B64", "").strip()
    if b64:
        import base64
        import tempfile
        p = Path(tempfile.gettempdir()) / "moto-pack-studio-keystore.p12"
        try:
            data = base64.b64decode(b64)
            if not data.startswith(b"\x30"):          # DER SEQUENCE - every PKCS#12 starts with it
                raise ValueError("not a DER/PKCS#12 blob")
            p.write_bytes(data)
            p.chmod(0o600)
            return p
        except Exception as e:  # noqa: BLE001
            print(f"WARNING: ignoring MOTO_KEYSTORE_B64 ({e}) - falling back to MOTO_KEYSTORE / debug key")
    return Path(os.environ.get("MOTO_KEYSTORE", ROOT / "signing" / "ports.p12"))


KEYSTORE = _keystore_path()
KS_ALIAS = os.environ.get("MOTO_KS_ALIAS", "liquidglass")
KS_PASS = os.environ.get("MOTO_KS_PASS", "liquidglass")
MAX_UPLOAD = int(os.environ.get("MOTO_MAX_MB", "600")) * 1024 * 1024
JOB_TTL = int(os.environ.get("MOTO_JOB_TTL_MIN", "120")) * 60
JOBS.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="Moto Pack Studio", docs_url=None, redoc_url=None)


def _tool(name: str) -> Optional[Path]:
    p = TOOLS / name
    return p if p.exists() else None


APKTOOL = _tool("apktool.jar")
SIGNER = _tool("uber-apk-signer.jar")

# ---------------------------------------------------------------------------
# jobs
# ---------------------------------------------------------------------------
jobs: dict[str, "Job"] = {}
jobs_lock = threading.RLock()
queue_: "list[str]" = []
queue_cv = threading.Condition(jobs_lock)
ACTIVE: Optional[str] = None


class Job:
    def __init__(self, jid: str, filename: str, options: dict, size: int):
        self.id = jid
        self.dir = JOBS / jid
        self.dir.mkdir(parents=True, exist_ok=True)
        self.filename = re.sub(r"[^A-Za-z0-9._ ()\[\]-]", "_", filename) or "upload.apk"
        self.options = options
        self.size = size
        self.status = "queued"       # queued | running | done | error
        self.stage = "queued"
        self.progress = 0
        self.log: list[str] = []
        self.summary: dict = {}
        self.error: Optional[str] = None
        self.created = time.time()
        self.finished = None
        self.pipe: Optional[Pipeline] = None
        self.apk = self.dir / "upload.apk"

    # -- persistence ---------------------------------------------------------
    def to_json(self) -> dict:
        return {"id": self.id, "filename": self.filename, "options": self.options, "size": self.size,
                "status": self.status, "stage": self.stage, "progress": self.progress,
                "summary": self.summary, "error": self.error, "created": self.created, "finished": self.finished}

    def save(self) -> None:
        try:
            (self.dir / "job.json").write_text(json.dumps(self.to_json(), indent=1), encoding="utf-8")
        except OSError:
            pass

    @classmethod
    def load(cls, jid: str) -> Optional["Job"]:
        d = JOBS / jid
        if not (d / "job.json").exists():
            return None
        try:
            data = json.loads((d / "job.json").read_text(encoding="utf-8"))
        except Exception:
            return None
        j = cls.__new__(cls)
        j.id, j.dir, j.filename = jid, d, data.get("filename", "upload.apk")
        j.options, j.size = data.get("options", {}), data.get("size", 0)
        j.status, j.stage, j.progress = data.get("status", "error"), data.get("stage", ""), data.get("progress", 0)
        j.log, j.summary, j.error = [], data.get("summary", {}), data.get("error")
        j.created, j.pipe, j.apk = data.get("created", time.time()), None, d / "upload.apk"
        j.finished = data.get("finished")
        if j.status in ("queued", "running"):
            j.status, j.error, j.stage = "error", "server restarted during conversion", "error"
            j.finished = time.time()
        return j

    # -- live view -----------------------------------------------------------
    def view(self, log_lines: int = 60) -> dict:
        v = self.to_json()
        src = self.pipe.lines if self.pipe else self.log
        v["log"] = src[-log_lines:] if log_lines else []
        if self.pipe:
            v["stage"], v["progress"] = self.pipe.stage, self.pipe.progress
        v["has_preview"] = (self.dir / "out" / "preview.png").exists()
        v["active"] = ACTIVE == self.id
        with queue_cv:
            v["queue_position"] = queue_.index(self.id) + 1 if self.id in queue_ else 0
        return v


def _load_existing_jobs() -> None:
    for d in JOBS.iterdir():
        if d.is_dir():
            j = Job.load(d.name)
            if j:
                jobs[j.id] = j


_load_existing_jobs()


def worker() -> None:
    global ACTIVE
    while True:
        with queue_cv:
            while not queue_:
                queue_cv.wait()
            jid = queue_.pop(0)
            ACTIVE = jid
            job = jobs.get(jid)
        if job:
            try:
                job.status = "running"
                pipe = Pipeline(job.dir, job.apk, APKTOOL, SIGNER, KEYSTORE if KEYSTORE.exists() else None,
                                KS_ALIAS, KS_PASS, job.options)
                job.pipe = pipe
                pipe.log(f"converting {job.filename} ({job.size / 1e6:.1f} MB)")
                if APKTOOL is None:
                    raise ConvError("apktool.jar not found - set MOTO_TOOLS_DIR")
                job.summary = pipe.run()
                if pipe.preview_png:
                    (job.dir / "out").mkdir(exist_ok=True)
                    (job.dir / "out" / "preview.png").write_bytes(pipe.preview_png)
                job.log = pipe.lines
                job.stage, job.progress = "done", 100
                job.status = "done"
            except Exception as e:  # noqa: BLE001
                job.status = "error"
                job.error = str(e)[:4000]
                job.stage = "error"
                if job.pipe:
                    job.log = job.pipe.lines
                job.log.append(f"[{time.strftime('%H:%M:%S')}] ERROR: {e}")
            finally:
                job.pipe = None
                job.finished = time.time()
                shutil.rmtree(job.dir / "work", ignore_errors=True)
                try:
                    job.apk.unlink(missing_ok=True)
                except OSError as e:
                    job.log.append(f"Cleanup failed: {e}")
                job.save()
                with queue_cv:
                    ACTIVE = None


def janitor() -> None:
    while True:
        time.sleep(60)
        now = time.time()
        with jobs_lock:
            for jid, job in list(jobs.items()):
                if job.status in ("done", "error") and now - (job.finished or job.created) > JOB_TTL and ACTIVE != jid:
                    shutil.rmtree(job.dir, ignore_errors=True)
                    jobs.pop(jid, None)
            finished = sorted((j for j in jobs.values() if j.status in ("done", "error") and j.id != ACTIVE),
                              key=lambda j: j.finished or j.created)
            while len(finished) > 6:
                old = finished.pop(0)
                shutil.rmtree(old.dir, ignore_errors=True)
                jobs.pop(old.id, None)


threading.Thread(target=worker, daemon=True).start()
threading.Thread(target=janitor, daemon=True).start()


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
def _get_job(jid: str) -> Job:
    if not re.fullmatch(r"[0-9a-f]{12}", jid):
        raise HTTPException(404, "job not found")
    job = jobs.get(jid)
    if job is None:
        cand = Job.load(jid)
        if cand is None:
            raise HTTPException(404, "job not found (it may have been cleaned up)")
        jobs[jid] = cand
        job = cand
    return job


_java_probe_lock = threading.Lock()
_java_probe_time = 0.0
_java_probe_result = False


def _java_available() -> bool:
    # Health is polled by every browser and the host; amortize JVM startup.
    global _java_probe_time, _java_probe_result
    import subprocess
    with _java_probe_lock:
        now = time.monotonic()
        if not _java_probe_time or now - _java_probe_time >= 60:
            try:
                _java_probe_result = subprocess.run([JAVA, "-version"], capture_output=True, timeout=20).returncode == 0
            except (OSError, subprocess.SubprocessError):
                _java_probe_result = False
            _java_probe_time = time.monotonic()
        return _java_probe_result


@app.get("/api/health")
def health():
    java_ok = _java_available()
    with queue_cv:
        qlen = len(queue_)
    return {"ok": APKTOOL is not None and java_ok, "java": java_ok, "apktool": str(APKTOOL) if APKTOOL else None,
            "signer": str(SIGNER) if SIGNER else None, "keystore": KEYSTORE.exists(),
            "busy": ACTIVE is not None, "active": ACTIVE, "queue": qlen, "max_mb": MAX_UPLOAD // (1024 * 1024)}

@app.get("/api/jobs")
def list_jobs():
    with jobs_lock:
        return {"jobs": [j.view(0) for j in sorted(jobs.values(), key=lambda j: j.created, reverse=True)]}


@app.put("/api/convert")
async def convert(request: Request, inset: int = 24, plate: str = "auto", name: Optional[str] = None):
    if APKTOOL is None:
        raise HTTPException(500, "apktool.jar not found on the server (set MOTO_TOOLS_DIR)")
    inset = max(5, min(45, inset))
    plate = (plate or "auto").strip()
    if plate.lower() != "auto":
        if not re.fullmatch(r"#?[0-9a-fA-F]{6}", plate):
            raise HTTPException(400, "plate must be 'auto' or a #RRGGBB colour")
        plate = plate if plate.startswith("#") else "#" + plate
    if ACTIVE is not None and len(queue_) >= 3:
        raise HTTPException(429, "conversion queue is full - try again in a few minutes")
    cl = request.headers.get("content-length")
    if cl:
        if not cl.isdigit():
            raise HTTPException(400, "invalid content-length")
        if int(cl) > MAX_UPLOAD:
            raise HTTPException(413, f"file too large (max {MAX_UPLOAD // (1024*1024)} MB)")
    jid = uuid.uuid4().hex[:12]
    job_dir = JOBS / jid
    job_dir.mkdir(parents=True, exist_ok=True)
    tmp = job_dir / "upload.part"
    total = 0
    try:
        with open(tmp, "wb") as fh:
            async for chunk in request.stream():
                total += len(chunk)
                if total > MAX_UPLOAD:
                    raise HTTPException(413, f"file too large (max {MAX_UPLOAD // (1024*1024)} MB)")
                fh.write(chunk)
    except HTTPException:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise
    except BaseException:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise
    if total == 0:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise HTTPException(400, "empty upload")

    filename = name or request.headers.get("x-filename") or "upload.apk"
    try:
        filename = urllib_unquote(filename)
    except Exception:  # noqa: BLE001
        pass
    if not filename.lower().endswith(".apk"):
        filename += ".apk"
    apk = job_dir / "upload.apk"
    tmp.replace(apk)
    try:
        await run_in_threadpool(validate_apk, apk)
    except ConvError as e:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise HTTPException(400, str(e))
    except BaseException:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise

    job = Job(jid, Path(filename).name, {"inset": inset, "plate": plate}, total)
    job.log.append(f"[{time.strftime('%H:%M:%S')}] uploaded {job.filename} ({total/1e6:.1f} MB)")
    job.save()
    with queue_cv:
        # Recheck under lock: concurrent uploads can finish together.
        if len(queue_) >= 3:
            shutil.rmtree(job_dir, ignore_errors=True)
            raise HTTPException(429, "conversion queue is full - try again in a few minutes")
        jobs[jid] = job
        queue_.append(jid)
        queue_cv.notify()
    return {"job_id": jid, "status_url": f"/api/jobs/{jid}"}


def urllib_unquote(s: str) -> str:
    from urllib.parse import unquote
    return unquote(s)


@app.get("/api/jobs/{jid}")
def job_status(jid: str, log: int = 60):
    job = _get_job(jid)
    v = job.view(max(0, min(log, 400)))
    v["download_url"] = f"/api/jobs/{jid}/download" if job.status == "done" else None
    v["preview_url"] = f"/api/jobs/{jid}/preview?t={int(time.time())}" if v["has_preview"] else None
    return v


@app.get("/api/jobs/{jid}/preview")
def job_preview(jid: str):
    job = _get_job(jid)
    p = job.dir / "out" / "preview.png"
    if not p.exists():
        raise HTTPException(404, "no preview")
    return FileResponse(p, media_type="image/png", headers={"Cache-Control": "no-cache"})


def _output_name(job: Job) -> str:
    base = re.sub(r"\.apk$", "", job.filename, flags=re.I).strip() or "iconpack"
    return f"{base}_Moto_Port.apk"


@app.get("/api/jobs/{jid}/download")
def job_download(jid: str):
    job = _get_job(jid)
    if job.status != "done":
        raise HTTPException(409, f"job is {job.status}")
    out = job.dir / "out"
    cands = sorted(out.glob("*.apk"), key=lambda p: p.stat().st_mtime)
    if not cands:
        raise HTTPException(404, "output APK missing (cleaned up?)")
    return FileResponse(cands[-1], media_type="application/vnd.android.package-archive",
                        filename=_output_name(job))


@app.delete("/api/jobs/{jid}")
def job_delete(jid: str):
    with queue_cv:
        job = jobs.get(jid)
        if job is None:
            raise HTTPException(404, "job not found")
        if ACTIVE == jid:
            raise HTTPException(409, "job is running")
        jobs.pop(jid)
        if jid in queue_:
            queue_.remove(jid)
    shutil.rmtree(job.dir, ignore_errors=True)
    return {"ok": True}


# ---------------------------------------------------------------------------
# front-end
# ---------------------------------------------------------------------------
@app.get("/sw.js")
def service_worker():
    return FileResponse(STATIC / "sw.js", media_type="application/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@app.get("/manifest.webmanifest")
def manifest():
    return FileResponse(STATIC / "manifest.webmanifest", media_type="application/manifest+json",
                        headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@app.exception_handler(HTTPException)
def http_exc(request: Request, exc: HTTPException):
    return JSONResponse(status_code=exc.status_code, content={"error": exc.detail})


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", "8000"))
    print(f"Moto Pack Studio -> http://0.0.0.0:{port}   (apktool: {APKTOOL}, signer: {SIGNER}, keystore: {KEYSTORE.exists()})")
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info")
