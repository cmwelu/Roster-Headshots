"""Flask web app: roster URL in, transparent PNG headshots out."""
from __future__ import annotations

import hmac
import logging
import os

from flask import Flask, Response, abort, jsonify, request, send_file, send_from_directory

from . import processor, scraper
from .jobs import JobManager

log = logging.getLogger("headshots")


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def create_app() -> Flask:
    logging.basicConfig(level=os.environ.get("HEADSHOTS_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    data_dir = os.path.abspath(os.environ.get("HEADSHOTS_DATA_DIR", "./data"))
    os.makedirs(data_dir, exist_ok=True)
    os.environ.setdefault("U2NET_HOME", os.path.join(data_dir, "models"))

    app = Flask(__name__, static_folder="static", static_url_path="/static")
    app.config["MAX_CONTENT_LENGTH"] = 45 * 1024 * 1024  # imported pages and photos from the browser
    jobs = JobManager(data_dir)
    default_edge = _int_env("HEADSHOTS_DEFAULT_MAX_EDGE", 800)
    password = os.environ.get("HEADSHOTS_PASSWORD", "")
    username = os.environ.get("HEADSHOTS_USER", "admin")

    @app.before_request
    def _auth():
        if not password or request.path == "/healthz":
            return None
        a = request.authorization
        if a and hmac.compare_digest(a.username or "", username) and hmac.compare_digest(a.password or "", password):
            return None
        return Response("Login required", 401, {"WWW-Authenticate": 'Basic realm="Roster Headshots"'})

    def err(msg: str, code: int = 400):
        return jsonify({"error": msg}), code

    @app.get("/")
    def index():
        return send_from_directory(app.static_folder, "index.html")

    @app.get("/import")
    def import_page():  # opened by the bookmarklet; the page script handles the hand-off
        return send_from_directory(app.static_folder, "index.html")

    @app.post("/api/import")
    def import_roster():
        body = request.get_json(silent=True) or {}
        html, url = body.get("html") or "", (body.get("url") or "").strip()
        if not html or not url:
            return err("The browser didn't send a page.")
        try:
            job = jobs.create_from_import(url, html, include_staff=bool(body.get("include_staff")))
        except scraper.ScrapeError as e:
            return err(str(e), 422)
        except Exception as e:
            log.exception("import failed for %s", url)
            return err(f"Couldn't read that page: {e}", 500)
        return jsonify(job)

    @app.post("/api/jobs/<job_id>/source/<int:idx>")
    def upload_source(job_id, idx):
        data = request.get_data(cache=False)
        if not data:
            return err("Empty upload.")
        try:  # make sure it's really an image (not a "blocked" HTML page)
            from PIL import Image
            import io
            Image.open(io.BytesIO(data)).verify()
        except Exception:
            return err("That file isn't an image.", 422)
        try:
            jobs.save_source(job_id, idx, data)
        except KeyError:
            return err("Not found", 404)
        return {"ok": True}

    @app.get("/api/jobs/<job_id>/source/<int:idx>")
    def get_source(job_id, idx):
        job = jobs.get(job_id)
        if not job or not (0 <= idx < len(job["items"])) or not job["items"][idx].get("source_file"):
            abort(404)
        p = os.path.join(jobs.root, job_id, "sources", os.path.basename(job["items"][idx]["source_file"]))
        if not os.path.isfile(p):
            abort(404)
        from PIL import Image
        try:
            fmt = (Image.open(p).format or "jpeg").lower()
        except Exception:
            abort(404)
        return send_file(p, mimetype=f"image/{fmt}", max_age=0)

    @app.get("/healthz")
    def health():
        return {"ok": True}

    @app.get("/api/config")
    def config():
        return {
            "default_max_edge": default_edge,
            "default_model": processor.DEFAULT_MODEL,
            "models": [{"id": m, "label": label, "downloaded": processor.model_downloaded(m)}
                       for m, label in processor.MODELS],
        }

    @app.get("/api/jobs")
    def list_jobs():
        return jsonify(jobs.list())

    @app.post("/api/scan")
    def scan():
        body = request.get_json(silent=True) or {}
        url = (body.get("url") or "").strip()
        if not url:
            return err("Paste a roster page URL first.")
        try:
            job = jobs.create_from_scan(url, include_staff=bool(body.get("include_staff")))
        except scraper.ScrapeError as e:
            return err(str(e), 422)
        except Exception as e:
            log.exception("scan failed for %s", url)
            return err(f"Couldn't read that page: {e}", 500)
        return jsonify(job)

    @app.get("/api/jobs/<job_id>")
    def get_job(job_id):
        job = jobs.get(job_id)
        return jsonify(job) if job else err("Not found", 404)

    @app.post("/api/jobs/<job_id>/process")
    def process(job_id):
        if not jobs.get(job_id):
            return err("Not found", 404)
        body = request.get_json(silent=True) or {}
        try:
            max_edge = int(body.get("max_edge") or default_edge)
        except (TypeError, ValueError):
            return err("Max size must be a whole number of pixels.")
        if not 50 <= max_edge <= 8000:
            return err("Max size must be between 50 and 8000 pixels.")
        model = body.get("model") or processor.DEFAULT_MODEL
        if model not in processor.MODEL_IDS:
            return err("Unknown background-removal model.")
        settings = {
            "max_edge": max_edge, "model": model,
            "remove_bg": bool(body.get("remove_bg", True)),
            "trim": bool(body.get("trim", False)),
            "alpha_matting": bool(body.get("alpha_matting", False)),
        }
        try:
            return jsonify(jobs.start(job_id, body.get("items") or [], settings))
        except RuntimeError as e:
            return err(str(e), 409)

    @app.post("/api/jobs/<job_id>/cancel")
    def cancel(job_id):
        jobs.cancel(job_id)
        return {"ok": True}

    @app.delete("/api/jobs/<job_id>")
    def delete(job_id):
        jobs.delete(job_id)
        return {"ok": True}

    @app.get("/api/jobs/<job_id>/files/<path:filename>")
    def get_file(job_id, filename):
        p = jobs.output_path(job_id, filename)
        if not p:
            abort(404)
        return send_file(p, mimetype="image/png", as_attachment=request.args.get("dl") == "1",
                         download_name=os.path.basename(p), max_age=0)

    @app.get("/api/jobs/<job_id>/zip")
    def get_zip(job_id):
        p = jobs.zip_path(job_id)
        if not p:
            abort(404)
        return send_file(p, mimetype="application/zip", as_attachment=True,
                         download_name=os.path.basename(p), max_age=0)

    return app
