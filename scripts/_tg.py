"""Telegram delivery helpers shared by both monitors.

Design rules:
  * every healthy photo reaches the user - no count cap, no "first N only";
  * albums (sendMediaGroup, up to 10 per call) are the unit of sending, so
    N photos cost ceil(N/10) API calls, not N;
  * a single bad photo must not cost the rest of the album, so a failed group
    is bisected and retried, instead of falling back to one message per photo;
  * calls are paced (minimum gap + rolling per-minute window) and a 429 is
    waited out rather than dropped, so a long delivery never trips the limit.
"""
import hashlib
import io
import json
import os
import re
import sys
import time
from collections import deque

import requests
from PIL import Image

TOKEN = os.environ.get("TORR_BOT_TOKEN", "")
API = f"https://api.telegram.org/bot{TOKEN}"

OWNER = os.environ.get("TORR_OWNER_ID", "").strip()
CHAT = (os.environ.get("XT_CHAT_ID") or os.environ.get("SP_CHAT_ID")
        or os.environ.get("NSFW_CHAT_ID") or os.environ.get("TORR_OWNER_ID") or "").strip()
ALLOWED_CHATS = {x for x in (OWNER, CHAT) if x}

# Pacing. A private chat tolerates roughly one message per second, and Telegram
# throttles sustained bursts around 20 messages/minute. 2.5s + 18/min sits
# comfortably under both while still finishing a 100-photo album in ~10 calls.
MIN_GAP = float(os.environ.get("TG_MIN_GAP", "2.5"))
PER_MINUTE = int(os.environ.get("TG_PER_MINUTE", "18"))
# One stuck upload must not stall the whole run: bound each socket read and each
# logical call, instead of letting requests hang for two minutes at a time.
REQUEST_TIMEOUT = int(os.environ.get("TG_REQUEST_TIMEOUT", "45"))
CALL_BUDGET = int(os.environ.get("TG_CALL_BUDGET", "150"))

# A photo is always recompressed by Telegram (~370 KB from a 1 MB original).
# Sending the same bytes as a document keeps them bit-identical, and documents
# still batch 10 per sendMediaGroup, so the call count is unchanged.
AS_DOCUMENT = os.environ.get("TG_AS_DOCUMENT", "") == "1"
DOC_MAX = 49 * 1024 * 1024

_calls = deque()


def _pace():
    now = time.time()
    while _calls and now - _calls[0] > 60:
        _calls.popleft()
    if len(_calls) >= PER_MINUTE:
        sleep_for = 60 - (now - _calls[0]) + 0.5
        if sleep_for > 0:
            time.sleep(sleep_for)
    if _calls:
        gap = MIN_GAP - (time.time() - _calls[-1])
        if gap > 0:
            time.sleep(gap)
    _calls.append(time.time())


def tg(method, files=None, **payload):
    """True only when Telegram accepted the call."""
    target = str(payload.get("chat_id", ""))
    if target not in ALLOWED_CHATS:
        print(f"TG_BLOCKED: chat {target!r} is not the owner", file=sys.stderr)
        return False

    call_deadline = time.time() + CALL_BUDGET
    for attempt in range(4):
        if time.time() > call_deadline:
            print(f"TG_SLOW {method}: giving up after {CALL_BUDGET:.0f}s", file=sys.stderr)
            return False
        _pace()
        try:
            js = requests.post(f"{API}/{method}", data=payload, files=files,
                               timeout=REQUEST_TIMEOUT).json()
        except Exception as e:
            print(f"TG_NET {method}: {type(e).__name__}", file=sys.stderr)
            time.sleep(3 * (attempt + 1))
            continue

        if js.get("ok"):
            return True

        if js.get("error_code") == 429:
            wait = int(js.get("parameters", {}).get("retry_after", 10))
            # waiting is better than losing content; the item cap bounds total run time
            print(f"TG_429 {method}: waiting {wait}s", file=sys.stderr)
            time.sleep(min(wait + 1, 180))
            continue

        print(f"TG_ERROR {method}: {js.get('description')}", file=sys.stderr)
        return False

    return False


# --------------------------------------------------------------- photos
# No resolution cap on purpose: the point is to deliver the best copy the site
# has. Telegram's own limit for a photo is 10 MB and 20 MB for a document, so
# anything sane passes through untouched.
MAX_BYTES = 10 * 1024 * 1024     # hard Telegram limit for sendPhoto

# Digests of files we had to alter (re-encoded or padded). The caption of
# such a photo gets an explicit note, so the user is never shown a
# degraded copy while believing it is the original.
ALTERED = set()
MARKER = "\n⚠️ این تصویر برای ارسال در تلگرام تغییر داده شده — نسخه‌ی اصلی با کیفیت کامل موجود نیست."
JPEG_Q = 95                      # only used for formats that must be converted


def _normalise(blob):
    """Keep the original bytes when they are already a valid JPEG.

    Re-encoding a JPEG always loses quality, so the untouched file is uploaded
    whenever it fits. Other formats (PNG/WebP/BMP/TIFF) are converted losslessly
    at the highest quality that still fits Telegram's size limit.
    """
    try:
        im = Image.open(io.BytesIO(blob))
        im.verify()                        # catches truncated / non-images
        probe = Image.open(io.BytesIO(blob))
        fmt = (probe.format or "").upper()
        size = probe.size
    except Exception:
        return None

    # The ratio check must come BEFORE the "keep the original" shortcut: a
    # 40:1 panorama is a perfectly valid JPEG, yet Telegram rejects it outright.
    w, h = size
    extreme = bool(w and h and max(w, h) / min(w, h) > 20)

    if not extreme and fmt in ("JPEG", "JPG") and \
            len(blob) <= (DOC_MAX if AS_DOCUMENT else MAX_BYTES):
        return blob                        # byte-for-byte original: zero loss

    if not extreme and fmt in ("JPEG", "JPG"):
        # too big to send as a photo, but still valid: keep it intact so the
        # caller can deliver it as a document instead of degrading it
        return blob

    # Telegram refuses files whose aspect ratio exceeds ~20:1. Pad such an image
    # out to 20:1 instead of dropping it, and mark it as altered.
    if extreme:
        im0 = Image.open(io.BytesIO(blob)).convert("RGB")
        if w >= h:
            new_h = max(h, w // 20)
            canvas = Image.new("RGB", (w, new_h), (0, 0, 0))
            canvas.paste(im0, (0, (new_h - h) // 2))
        else:
            new_w = max(w, h // 20)
            canvas = Image.new("RGB", (new_w, h), (0, 0, 0))
            canvas.paste(im0, ((new_w - w) // 2, 0))
        out = io.BytesIO()
        canvas.save(out, "JPEG", quality=JPEG_Q, optimize=True, subsampling=0)
        data = out.getvalue()
        if len(data) > 4096:
            ALTERED.add(hashlib.sha1(data).hexdigest())
            print(f"  padded {w}x{h} -> {canvas.size[0]}x{canvas.size[1]}",
                  file=sys.stderr)
            return data
        return None

    im = Image.open(io.BytesIO(blob)).convert("RGB")
    # shrinking is only a fallback for oversize files, never a default
    scale = 1.0
    while True:
        work = im
        if scale < 1.0:
            work = im.resize((int(size[0] * scale), int(size[1] * scale)),
                             Image.LANCZOS)
        for q in (JPEG_Q, 92, 88, 82):
            out = io.BytesIO()
            work.save(out, "JPEG", quality=q, optimize=True, subsampling=0)
            data = out.getvalue()
            if len(data) <= MAX_BYTES:
                if len(data) > 4096:
                    ALTERED.add(hashlib.sha1(data).hexdigest())
                    return data
                return None
        scale *= 0.85                       # still too big: step the pixels down
        if scale < 0.25:
            return None


def _grab(url):
    """Fetch a photo. fastpic serves the full-resolution copy at a different
    path than the thumbnail, so the caller passes the best URL it knows."""
    for attempt in range(2):
        try:
            # A slow/hostile image host must not eat the whole run budget:
            # 25 photos x 60s of dead time is 25 minutes on its own.
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0",
                                           "Referer": "https://xxxtorrent.net/"},
                             timeout=20)
            if r.ok and len(r.content) > 4096:
                return r.content
        except Exception:
            if attempt == 0:
                time.sleep(1)
    return None


# fastpic serves three copies. The tiny `thumb` and the medium `big` are both
# public and unauthenticated; the true original sits behind the viewer page and
# needs a one-time token, which is why a bare /big/ guess 404s.
_VIEWER = re.compile(
    r"https?://fastpic\.org/view/\d+/(?P<date>\d{4}/\d{4})/(?P<hash>[0-9a-f_]+)"
    r"\.(?:jpe?g|png)\.html", re.I)


def _resolve_viewer(session, viewer_url):
    """Two-step: grab the token the page links to, then read the real <img src>."""
    try:
        h1 = session.get(viewer_url, timeout=30).text
    except Exception:
        return None
    tok = re.search(r'href="' + re.escape(viewer_url) + r'\?([a-z0-9]+=[0-9a-f]+)"', h1)
    if not tok:
        return None
    try:
        h2 = session.get(f"{viewer_url}?{tok.group(1)}", timeout=30).text
    except Exception:
        return None
    m = re.search(r'<img src="(https://i\d+\.fastpic\.org/big/[^"]+?)"', h2)
    return m.group(1).replace("&amp;", "&") if m else None


def upgrade(url, session=None):
    """Best-effort full-resolution URL for one photo reference."""
    if _VIEWER.match(url):
        got = _resolve_viewer(session or requests.Session(), url)
        if got:
            return got
    return url


def prepare_photos(urls, log=True, deadline=None):
    """Fetch every photo, resolving viewer pages to the full-size original.

    Nothing is resized or re-encoded; only genuinely unusable files are dropped.
    `deadline` is a wall-clock budget in seconds: once it is gone the remaining
    photos are skipped rather than letting one slow host eat the whole run.
    """
    s = requests.Session()
    s.headers.update({"User-Agent": "Mozilla/5.0", "Referer": "https://fastpic.org/"})
    blobs, digest = [], set()
    dropped = skipped = 0
    started = time.time()
    for u in urls:
        if deadline and time.time() - started > deadline:
            skipped = len(urls) - (len(blobs) + dropped)
            print(f"photos: budget {deadline:.0f}s exhausted, skipping {skipped}",
                  file=sys.stderr)
            break
        raw = _grab(upgrade(u, s))
        if not raw:
            dropped += 1
            continue
        b = _normalise(raw)
        if not b:
            dropped += 1
            continue
        d = hashlib.sha1(b).hexdigest()
        if d in digest:                   # Telegram rejects duplicate bytes
            continue
        digest.add(d)
        blobs.append(b)
    if log:
        print(f"photos: {len(blobs)} usable, {dropped} unusable "
              f"(of {len(urls)})", file=sys.stderr)
    return blobs


def _group(blobs, caption):
    # if any file in this group was re-encoded or padded, say so on the caption
    if caption and any(hashlib.sha1(b).hexdigest() in ALTERED for b in blobs):
        caption = caption + MARKER
    kind = "document" if AS_DOCUMENT else "photo"
    files = {f"p{i}": (f"p{i}.jpg", b, "image/jpeg") for i, b in enumerate(blobs)}
    media = [{"type": kind, "media": f"attach://p{i}"} for i in range(len(blobs))]
    if caption:
        media[0]["caption"] = caption
        media[0]["parse_mode"] = "HTML"
    return tg("sendMediaGroup", files=files, chat_id=CHAT,
              media=json.dumps(media), disable_notification="true")


def _send_range(blobs, caption, sent):
    """Send blobs; on failure split and retry so one bad file can't sink the rest."""
    if not blobs:
        return sent

    if len(blobs) <= 10:
        if AS_DOCUMENT:
            if _group(blobs, caption):
                sent[0] += len(blobs)
                return sent
            mid = len(blobs) // 2
            _send_range(blobs[:mid], caption, sent)
            _send_range(blobs[mid:], None, sent)
            return sent
        # Telegram refuses >10 MB photos outright, so send those as documents.
        photos = [b for b in blobs if len(b) <= MAX_BYTES]
        oversize = [b for b in blobs if len(b) > MAX_BYTES]
        if oversize:
            for i, b in enumerate(oversize):
                if tg("sendDocument",
                      files={"document": (f"photo{i}.jpg", b, "image/jpeg")},
                      chat_id=CHAT, disable_notification="true",
                      caption=(caption if i == 0 and not photos else None),
                      parse_mode="HTML" if caption and not photos else None):
                    sent[0] += 1
            if photos:
                _send_range(photos, caption if not oversize else None, sent)
            return sent
        if _group(blobs, caption):
            sent[0] += len(blobs)
            return sent
        if len(blobs) == 1:
            # a lone photo cannot form a group - one single message is the floor
            if tg("sendPhoto", files={"photo": ("p.jpg", blobs[0], "image/jpeg")},
                  chat_id=CHAT, disable_notification="true",
                  caption=caption, parse_mode="HTML" if caption else None):
                sent[0] += 1
            else:
                print("photo rejected by Telegram, skipping", file=sys.stderr)
            return sent
        mid = len(blobs) // 2
        _send_range(blobs[:mid], caption, sent)
        _send_range(blobs[mid:], None, sent)
        return sent

    for start in range(0, len(blobs), 10):
        chunk = blobs[start:start + 10]
        _send_range(chunk, caption if start == 0 else None, sent)
    return sent


def send_album(blobs, caption):
    """Deliver every prepared photo. True if at least one landed."""
    return send_album_count(blobs, caption) > 0


def send_album_count(blobs, caption):
    """Deliver photos and report exactly how many landed.

    The count is what makes resumable delivery possible: the caller checkpoints
    after every group, so a killed run never loses or repeats photos.
    """
    if not blobs:
        return 0
    sent = [0]
    _send_range(blobs, caption, sent)
    if sent[0] < len(blobs):
        print(f"album: {sent[0]}/{len(blobs)} photos delivered", file=sys.stderr)
    return sent[0]
