"""Job storage (one folder + job.json per roster) and a single background worker.

Background removal is CPU-heavy, so jobs run one at a time on one thread.
Run the web server with a single process (gunicorn -w 1) so there's one queue.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import shutil
import threading
import time
import traceback
import uuid
import zipfile
from typing import Dict, List, Optional

from . import processor, scraper

log = logging.getLogger("headshots.jobs")


class JobManager:
    def __init__(self, data_dir: str):
        self.root = os.path.join(data_dir, "jobs")
        os.makedirs(self.root, exist_ok=True)
        self._jobs: Dict[str, dict] = {}
        self._lock = threading.RLock()
        self._queue: "queue.Queue[str]" = queue.Queue()
        self._cancel: set = set()
        self._load_existing()
        self._worker = threading.Thread(target=self._run, name="headshots-worker", daemon=True)
        self._worker.start()

    # ------------------------------------------------------------------ storage
    def _dir(self, job_id: str) -> str:
        return os.path.join(self.root, job_id)

    def _save(self, job: dict) -> None:
        path = os.path.join(self._dir(job["id"]), "job.json")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(job, f, indent=1)
        os.replace(tmp, path)

    def _load_existing(self) -> None:
        keep_days = float(os.environ.get("HEADSHOTS_KEEP_DAYS", "30"))
        for jid in os.listdir(self.root):
            p = os.path.join(self.root, jid, "job.json")
            if not os.path.isfile(p):
                continue
            try:
                with open(p, encoding="utf-8") as f:
                    job = json.load(f)
            except Exception:
                continue
            if keep_days > 0 and time.time() - job.get("created", 0) > keep_days * 86400:
                shutil.rmtree(self._dir(jid), ignore_errors=True)
                continue
            self._jobs[jid] = job
            if job.get("status") in ("queued", "processing"):  # interrupted by a restart: resume
                job["status"] = "queued"
                self._queue.put(jid)

    # ------------------------------------------------------------------ public
    def list(self) -> List[dict]:
        with self._lock:
            jobs = sorted(self._jobs.values(), key=lambda j: j["created"], reverse=True)
            return [self.summary(j) for j in jobs]

    @staticmethod
    def summary(job: dict) -> dict:
        items = job.get("items", [])
        return {
            "id": job["id"], "title": job["title"], "url": job["url"], "created": job["created"],
            "status": job["status"], "total": sum(1 for i in items if i.get("selected")),
            "done": sum(1 for i in items if i.get("state") == "done"),
        }

    def get(self, job_id: str) -> Optional[dict]:
        with self._lock:
            j = self._jobs.get(job_id)
            return json.loads(json.dumps(j)) if j else None

    def create_from_scan(self, url: str, include_staff: bool) -> dict:
        return self._create(scraper.scrape(url, include_staff=include_staff), imported=False)

    def create_from_import(self, url: str, html: str, include_staff: bool) -> dict:
        """A page sent by the user's own browser (bookmarklet), for sites that block the server."""
        return self._create(scraper.parse_page(url, html, include_staff=include_staff), imported=True)

    def save_source(self, job_id: str, idx: int, data: bytes) -> None:
        """Store a photo the user's browser downloaded, so the server doesn't have to."""
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or not (0 <= idx < len(job["items"])):
                raise KeyError("Not found")
            d = os.path.join(self._dir(job_id), "sources")
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, f"{idx}.img"), "wb") as f:
                f.write(data)
            job["items"][idx]["source_file"] = f"{idx}.img"
            self._save(job)

    def _create(self, result, imported: bool) -> dict:
        jid = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        os.makedirs(os.path.join(self._dir(jid), "output"), exist_ok=True)
        items = []
        for i, p in enumerate(result.players):
            items.append({
                "idx": i, "name": p.name, "number": p.number, "role": p.role,
                "image_url": p.image_url, "bio_url": p.bio_url,
                "selected": bool(p.image_url), "state": "pending" if p.image_url else "no-photo",
                "error": None, "file": None,
            })
        job = {
            "id": jid, "url": result.url, "title": result.title, "created": time.time(),
            "rendered": result.rendered, "imported": imported, "status": "scanned", "settings": {}, "items": items,
            "error": None,
        }
        with self._lock:
            self._jobs[jid] = job
            self._save(job)
        return self.get(jid)

    def start(self, job_id: str, selections: List[dict], settings: dict) -> dict:
        with self._lock:
            job = self._jobs[job_id]
            if job["status"] in ("queued", "processing"):
                raise RuntimeError("This roster is already being processed.")
            by_idx = {s["idx"]: s for s in selections}
            for it in job["items"]:
                s = by_idx.get(it["idx"])
                if s is not None:
                    it["name"] = (s.get("name") or it["name"]).strip() or it["name"]
                    it["selected"] = bool(s.get("selected")) and bool(it["image_url"])
                it["state"] = "pending" if it["selected"] else ("no-photo" if not it["image_url"] else "skipped")
                it["error"], it["file"] = None, None
            # fresh output folder so renamed/deselected players don't linger
            out = os.path.join(self._dir(job_id), "output")
            shutil.rmtree(out, ignore_errors=True)
            os.makedirs(out, exist_ok=True)
            for z in os.listdir(self._dir(job_id)):
                if z.endswith(".zip"):
                    os.remove(os.path.join(self._dir(job_id), z))
            job["settings"] = settings
            job["status"], job["error"] = "queued", None
            self._cancel.discard(job_id)
            self._save(job)
        self._queue.put(job_id)
        return self.get(job_id)

    def cancel(self, job_id: str) -> None:
        self._cancel.add(job_id)

    def delete(self, job_id: str) -> None:
        self._cancel.add(job_id)
        with self._lock:
            self._jobs.pop(job_id, None)
        shutil.rmtree(self._dir(job_id), ignore_errors=True)

    def output_path(self, job_id: str, filename: str) -> Optional[str]:
        safe = os.path.basename(filename)
        p = os.path.join(self._dir(job_id), "output", safe)
        return p if os.path.isfile(p) else None

    def zip_path(self, job_id: str) -> Optional[str]:
        job = self.get(job_id)
        if not job:
            return None
        files = [i["file"] for i in job["items"] if i.get("file")]
        if not files:
            return None
        name = processor.safe_filename(f"{job['title']} Headshots") + ".zip"
        zp = os.path.join(self._dir(job_id), name)
        out = os.path.join(self._dir(job_id), "output")
        newest = max(os.path.getmtime(os.path.join(out, f)) for f in files if os.path.isfile(os.path.join(out, f)))
        if not os.path.isfile(zp) or os.path.getmtime(zp) < newest:
            tmp = zp + ".tmp"
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as z:  # PNGs are already compressed
                for f in files:
                    fp = os.path.join(out, f)
                    if os.path.isfile(fp):
                        z.write(fp, f)
            os.replace(tmp, zp)
        return zp

    # ------------------------------------------------------------------ worker
    def _update_item(self, job_id: str, idx: int, **fields) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return
            job["items"][idx].update(fields)
            self._save(job)

    def _set_status(self, job_id: str, status: str, error: Optional[str] = None) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job:
                job["status"], job["error"] = status, error
                self._save(job)

    def _run(self) -> None:
        while True:
            job_id = self._queue.get()
            try:
                self._process(job_id)
            except Exception as e:  # never let the worker die
                log.exception("job %s failed", job_id)
                self._set_status(job_id, "error", str(e))

    def _process(self, job_id: str) -> None:
        job = self.get(job_id)
        if not job:
            return
        self._set_status(job_id, "processing")
        st = job["settings"]
        out_dir = os.path.join(self._dir(job_id), "output")
        used = set()
        for it in job["items"]:
            if job_id in self._cancel:
                self._set_status(job_id, "cancelled")
                return
            if not it["selected"]:
                continue
            idx = it["idx"]
            base = processor.safe_filename(it["name"])
            fname, n = f"{base}.png", 2
            while fname.lower() in used:
                fname, n = f"{base} ({n}).png", n + 1
            used.add(fname.lower())
            try:
                src = it.get("source_file")
                src_path = os.path.join(self._dir(job_id), "sources", src) if src else None
                if src_path and os.path.isfile(src_path):  # sent by the user's browser
                    with open(src_path, "rb") as f:
                        data = f.read()
                else:
                    self._update_item(job_id, idx, state="downloading")
                    data = scraper.download_image(it["image_url"], referer=job["url"])
                self._update_item(job_id, idx, state="processing")
                img = processor.process_image(
                    data, max_edge=st.get("max_edge", 800), remove_bg=st.get("remove_bg", True),
                    model=st.get("model", processor.DEFAULT_MODEL), trim=st.get("trim", False),
                    alpha_matting=st.get("alpha_matting", False),
                )
                with open(os.path.join(out_dir, fname), "wb") as f:
                    f.write(processor.to_png_bytes(img))
                self._update_item(job_id, idx, state="done", file=fname, size=list(img.size))
            except Exception as e:
                log.warning("item %s/%s failed: %s", job_id, it["name"], e)
                log.debug(traceback.format_exc())
                self._update_item(job_id, idx, state="error", error=_friendly(e))
        job = self.get(job_id)
        failed = sum(1 for i in job["items"] if i["state"] == "error")
        self._set_status(job_id, "done", f"{failed} image(s) failed" if failed else None)


def _friendly(e: Exception) -> str:
    msg = str(e) or e.__class__.__name__
    code = getattr(getattr(e, "response", None), "status_code", None)
    if code == 404:
        return "The photo is missing on the site (HTTP 404)"
    if code in (401, 403, 429):
        return (f"The site refused the photo download (HTTP {code}). "
                "Try the “Send to Roster Headshots” bookmark from your browser.")
    if code:
        return f"The site returned HTTP {code} for the photo"
    if "cannot identify image" in msg:
        return "The file isn't an image the app can read"
    return msg[:200]
