#!/usr/bin/env python3
"""
nsfwalbum.com monitor.

Flow (all plain HTTP, no browser):
  feed   : /backend.php?prev_items=0&p=<page>   -> album cards
  album  : /album/<id>                          -> title + one <a href="/photo/<pid>">
  token  : /photo/<pid>                         -> JS: giraffe.annihilate("71|61|...", 6)
  image  : /imageProxy.php?photoId=<pid>&spirit=<token>   -> full-size JPEG

The XOR is applied to every single character of the string (including the "|"
separators and the hex letters), not just the hex byte values - that detail is
what makes the token valid.

Each album is posted as an info message plus every photo, full resolution, with
oversized files sent as documents so nothing is ever re-encoded or dropped.
"""
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from urllib.parse import quote

import requests

from _gh_state import h as hid, load_state, save_state, acquire_lock, release_lock
import _tg
from _tg import tg, send_album

SITE = "https://nsfwalbum.com"
STATE_NAME = "albums.json"
CHAT = os.environ.get("NSFW_CHAT_ID", "") or os.environ.get("TORR_OWNER_ID", "")
API = _tg.API

MAX_ALBUMS = int(os.environ.get("NSFW_MAX_ALBUMS", "2"))
PHOTO_BUDGET = float(os.environ.get("NSFW_PHOTO_BUDGET", "480"))
RUN_BUDGET = float(os.environ.get("NSFW_RUN_BUDGET", "780"))

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
H = {"User-Agent": UA,
     "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
     "Accept-Language": "en-US,en;q=0.9"}

try:
    from html import escape as esc
except ImportError:
    import html as _h
    esc = _h.escape


# ------------------------------------------------------------------ scraping
CARD = re.compile(r'<a href="/album/(\d+)"[^>]*>\s*([^<]*)</a>')


def feed_page(s, page=1):
    """One feed page -> [(album_id, title), ...]."""
    r = s.get(f"{SITE}/backend.php",
              params={"queryString": "", "prev_items": 0, "p": page},
              headers={**H, "X-Requested-With": "XMLHttpRequest",
                       "Referer": f"{SITE}/"},
              timeout=30)
    out, seen = [], set()
    # titles live in <div class="video_name"><a href="/album/N">Title</a>
    for m in re.finditer(r'class="video_name"[^>]*>\s*<a href="/album/(\d+)"[^>]*>(.*?)</a>',
                         r.text, re.S):
        aid, title = m.group(1), re.sub(r"<[^>]+>", "", m.group(2)).strip()
        if aid not in seen:
            seen.add(aid)
            out.append((aid, esc(title)))
    return out


def album_photos(s, album_id):
    """Album page -> (title, [photo_id, ...]) in page order."""
    r = s.get(f"{SITE}/album/{album_id}", headers=H, timeout=40)
    title = ""
    m = re.search(r"<title>(.*?)</title>", r.text, re.S)
    if m:
        title = m.group(1).split(" - ")[0].strip()
    ids, seen = [], set()
    for pid in re.findall(r'href="/photo/(\d+)"', r.text):
        if pid not in seen:
            seen.add(pid)
            ids.append(pid)
    return esc(title), ids


def spirit_for(s, pid):
    """Read the obfuscated token out of the photo page and undo the XOR."""
    r = s.get(f"{SITE}/photo/{pid}", headers=H, timeout=30)
    m = re.search(r'annihilate\("([^"]+)"\s*,\s*(\d+)\)', r.text)
    if not m:
        return None
    key = int(m.group(2))
    return "".join(chr(ord(c) ^ key) for c in m.group(1))


def photo_url(s, pid):
    """Resolve one photo to a full-resolution URL via imageProxy."""
    sp = spirit_for(s, pid)
    if not sp:
        return None
    return f"{SITE}/imageProxy.php?photoId={pid}&spirit={quote(sp, safe='')}"


# ------------------------------------------------------------------ main
def main():
    lock = acquire_lock("nsfw.lock")
    if lock is None:
        print("another run holds the lock, skipping", file=sys.stderr)
        return 0
    try:
        return _run()
    finally:
        release_lock("nsfw.lock")


def _run():
    s = requests.Session()
    s.headers.update(H)

    seen = load_state(STATE_NAME)
    fresh = []
    for page in (1, 2):
        try:
            cards = feed_page(s, page)
        except Exception as e:
            print(f"feed page {page} failed: {e}", file=sys.stderr)
            continue
        for aid, title in cards:
            if hid(aid) not in seen and aid not in {a for a, _ in fresh}:
                fresh.append((aid, title))
        time.sleep(1)

    if not fresh:
        return 0

    batch = fresh[:MAX_ALBUMS]
    if len(fresh) > MAX_ALBUMS:
        print(f"{len(fresh) - MAX_ALBUMS} albums deferred to the next run",
              file=sys.stderr)

    started = time.time()
    now = datetime.now(timezone.utc).date().isoformat()
    sent = 0

    for aid, list_title in batch:
        if time.time() - started > RUN_BUDGET:
            print("run budget hit, remaining albums left for next run", file=sys.stderr)
            break
        try:
            title, pids = album_photos(s, aid)
        except Exception as e:
            print(f"album {aid} failed: {e}", file=sys.stderr)
            continue
        title = title or list_title
        if not pids:
            seen[hid(aid)] = now
            save_state(STATE_NAME, seen)
            continue

        print(f"album {aid}: {len(pids)} photos", file=sys.stderr)

        # Resolve then download with a wall-clock budget, so one dead host
        # cannot eat the whole run.
        urls, t0 = [], time.time()
        for pid in pids:
            if time.time() - t0 > PHOTO_BUDGET * 0.5:
                print(f"  resolve budget hit at {len(urls)}/{len(pids)}", file=sys.stderr)
                break
            u = photo_url(s, pid)
            if u:
                urls.append(u)
        blobs = _tg.prepare_photos(urls, deadline=PHOTO_BUDGET * 0.6)
        if not blobs:
            print(f"album {aid}: no usable photos, marking seen", file=sys.stderr)
            seen[hid(aid)] = now
            save_state(STATE_NAME, seen)
            continue

        page = f"{SITE}/album/{aid}"
        total_mb = sum(len(b) for b in blobs) / 1024 / 1024
        cap = (f'🖼 <b><a href="{page}">{title}</a></b>\n'
               f'{len(blobs)} عکس | {total_mb:.1f} مگابایت')
        if tg("sendMessage", chat_id=CHAT, text=cap, parse_mode="HTML",
              disable_web_page_preview="true"):
            time.sleep(2)
        if send_album(blobs, f'<a href="{page}">{title}</a>'):
            sent += 1
        seen[hid(aid)] = now
        save_state(STATE_NAME, seen)
        time.sleep(2)

    print(f"delivered {sent}/{len(batch)} albums", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
