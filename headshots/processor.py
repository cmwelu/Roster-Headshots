"""Resize and remove backgrounds from headshots (rembg / ONNX models, CPU)."""
from __future__ import annotations

import io
import os
import re
import threading
from typing import Dict

from PIL import Image, ImageOps

Image.MAX_IMAGE_PIXELS = 120_000_000  # allow big camera originals, still guards decompression bombs

# (id, label) - id is the rembg model name
MODELS = [
    ("birefnet-portrait", "BiRefNet Portrait - best hair edges (slowest)"),
    ("isnet-general-use", "ISNet General - good and quick"),
    ("u2net_human_seg", "U2-Net Human - fastest, rougher edges"),
    ("birefnet-general", "BiRefNet General - for non-portrait shots"),
]
MODEL_IDS = {m[0] for m in MODELS}
DEFAULT_MODEL = os.environ.get("HEADSHOTS_DEFAULT_MODEL", "birefnet-portrait")

_sessions: Dict[str, object] = {}
_lock = threading.Lock()


def models_dir() -> str:
    return os.environ.get("U2NET_HOME") or os.path.expanduser("~/.u2net")


_MODEL_FILES = {  # file names rembg saves models under
    "birefnet-portrait": "birefnet-portrait",
    "birefnet-general": "birefnet-general",
    "isnet-general-use": "isnet-general-use",
    "u2net_human_seg": "u2net_human_seg",
}


def model_downloaded(model: str) -> bool:
    d = models_dir()
    if not os.path.isdir(d):
        return False
    want = _MODEL_FILES.get(model, model).lower()
    return any(f.lower().startswith(want) and f.endswith(".onnx") for f in os.listdir(d))


def get_session(model: str):
    if model not in MODEL_IDS:
        raise ValueError(f"Unknown model {model}")
    with _lock:
        if model not in _sessions:
            from rembg import new_session  # imported lazily: heavy, and downloads models on first use

            _sessions[model] = new_session(model)
        return _sessions[model]


def safe_filename(name: str) -> str:
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", name).strip().strip(".")
    s = re.sub(r"\s+", " ", s)
    return s[:120] or "Unnamed"


def trim_to_subject(img: Image.Image, pad_ratio: float = 0.02) -> Image.Image:
    alpha = img.getchannel("A").point(lambda a: 255 if a > 10 else 0)
    box = alpha.getbbox()
    if not box:
        return img
    pad = int(max(img.size) * pad_ratio)
    l, t, r, b = box
    # keep the bottom edge if the subject touches it (shoulders cut off by the frame)
    return img.crop((max(0, l - pad), max(0, t - pad), min(img.width, r + pad),
                     img.height if b >= img.height - 2 else min(img.height, b + pad)))


def process_image(data: bytes, max_edge: int = 800, remove_bg: bool = True,
                  model: str = DEFAULT_MODEL, trim: bool = False,
                  alpha_matting: bool = False) -> Image.Image:
    img = Image.open(io.BytesIO(data))
    img = ImageOps.exif_transpose(img)
    img = img.convert("RGBA") if img.mode in ("RGBA", "LA", "P") else img.convert("RGB")

    # Shrink first: the models work at ~1024px internally anyway, and this keeps
    # memory and time down. Never enlarges.
    if max_edge and max(img.size) > max_edge:
        img.thumbnail((max_edge, max_edge), Image.LANCZOS)

    if remove_bg:
        from rembg import remove

        out = remove(img.convert("RGB"), session=get_session(model), alpha_matting=alpha_matting,
                     post_process_mask=True)
        if not isinstance(out, Image.Image):
            out = Image.open(io.BytesIO(out))
        img = out.convert("RGBA")
        if trim:
            img = trim_to_subject(img)
    return img


def to_png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()
