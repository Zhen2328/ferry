"""Image shrinking, decoupled from the HTTP server.

One visual token = 32x32 px on Qwen4 (16x16 patches, 2x2 merged), so an image
costs  ceil(w/32) * ceil(h/32)  tokens. The engine has no image budget knob, so
the only lever is to downscale before the request leaves.

Everything here is a pure function of (bytes, cap, quality); the cache is keyed
on all three so two rules with different caps never share an entry.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import threading
from collections import OrderedDict

from PIL import Image

CACHE_MAX = 128
_cache: OrderedDict[tuple, tuple] = OrderedDict()
_lock = threading.Lock()


def tokens(w: int, h: int) -> int:
    return -(-w // 32) * -(-h // 32)


def fit(img: Image.Image, cap: int) -> Image.Image:
    """Downscale until tokens(w, h) <= cap, keeping the aspect ratio."""
    w, h = img.size
    if tokens(w, h) <= cap:
        return img
    lo, hi = 0.0, 1.0
    for _ in range(20):
        mid = (lo + hi) / 2
        nw, nh = max(32, int(w * mid)), max(32, int(h * mid))
        if tokens(nw, nh) <= cap:
            lo = mid
        else:
            hi = mid
    return img.resize((max(32, int(w * lo)), max(32, int(h * lo))), Image.LANCZOS)


def shrink_bytes(raw: bytes, media_type: str, cap: int, quality: int):
    """(new_raw, media_type, before_tokens, after_tokens) or None if unreadable."""
    key = (hashlib.sha256(raw).digest(), cap, quality)
    with _lock:
        hit = _cache.get(key)
        if hit is not None:
            _cache.move_to_end(key)
            return hit
    try:
        img = Image.open(io.BytesIO(raw)).convert("RGB")
    except Exception:
        return None
    before = tokens(img.width, img.height)
    if before <= cap:
        out = (raw, media_type, before, before)
    else:
        small = fit(img, cap)
        buf = io.BytesIO()
        small.save(buf, "JPEG", quality=quality, optimize=True)
        out = (buf.getvalue(), "image/jpeg", before, tokens(small.width, small.height))
    with _lock:
        _cache[key] = out
        while len(_cache) > CACHE_MAX:
            _cache.popitem(last=False)
    return out


def rewrite_data_url(url, cap: int, quality: int, stats: list) -> str:
    if not isinstance(url, str) or not url.startswith("data:"):
        return url
    head, _, payload = url.partition(",")
    if ";base64" not in head:
        return url
    media = head[5:].split(";")[0] or "image/jpeg"
    try:
        raw = base64.b64decode(payload, validate=False)
    except Exception:
        return url
    res = shrink_bytes(raw, media, cap, quality)
    if res is None:
        return url
    new_raw, media_out, before, after = res
    stats.append((before, after))
    return "data:%s;base64,%s" % (media_out, base64.b64encode(new_raw).decode())


def _walk(content, cap: int, quality: int, stats: list):
    """Rewrite images inside one message's content list (OpenAI or Anthropic shape)."""
    if not isinstance(content, list):
        return
    for part in content:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "image_url":
            iu = part.get("image_url")
            if isinstance(iu, dict):
                iu["url"] = rewrite_data_url(iu.get("url"), cap, quality, stats)
        elif part.get("type") == "image":
            src = part.get("source")
            if isinstance(src, dict) and src.get("type") == "base64" and isinstance(src.get("data"), str):
                data_url = "data:%s;base64,%s" % (src.get("media_type", "image/png"), src["data"])
                new_url = rewrite_data_url(data_url, cap, quality, stats)
                if new_url != data_url:
                    head, _, payload = new_url.partition(",")
                    src["media_type"] = head[5:].split(";")[0]
                    src["data"] = payload


def transform(body: bytes, cap: int, quality: int):
    """Rewrite a request body. Returns (new_body, [(before, after), ...])."""
    stats: list = []
    try:
        doc = json.loads(body)
    except Exception:
        return body, stats
    if not isinstance(doc, dict):
        return body, stats
    msgs = doc.get("messages")
    if isinstance(msgs, list):
        for m in msgs:
            if isinstance(m, dict):
                _walk(m.get("content"), cap, quality, stats)
    if isinstance(doc.get("input"), list):          # /v1/responses style
        _walk(doc["input"], cap, quality, stats)
    if not stats:
        return body, stats
    return json.dumps(doc, ensure_ascii=False).encode("utf-8"), stats


# --------------------------------------------------------------------------- #
# when to touch a body at all                                                  #
# --------------------------------------------------------------------------- #
def path_matches(path: str, patterns) -> bool:
    """Prefix or trailing-* match, plain and cheap (no regex per request)."""
    path = path.split("?", 1)[0]
    for pat in patterns or ():
        if not pat:
            continue
        if pat.endswith("*"):
            if path.startswith(pat[:-1]):
                return True
        elif path == pat or path.startswith(pat.rstrip("/") + "/"):
            return True
    return False


def wants_images(rule, path: str, content_type: str) -> bool:
    """The three-condition gate: mode, path, content type.

    The body itself is only opened when all three pass, so a rule that points at
    an ordinary web service can never have its payload mistaken for a chat
    request.
    """
    img = rule.image
    if not rule.is_http or not img.on or img.mode == "off":
        return False
    if not content_type.lower().startswith("application/json"):
        return False
    if img.mode == "always":
        return True
    return path_matches(path, img.paths)
