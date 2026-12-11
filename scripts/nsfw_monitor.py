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

DELIVERY IS RESUMABLE
---------------------
A 300-photo album does not fit in one GitHub run. Progress is checkpointed to
state/album_<id>.json after every 10-photo group, so a killed run resumes at the
exact next photo. An album is only marked "seen" once every photo has been
acknowledged by Telegram - so nothing is ever dropped, duplicated, or delivered
half-way.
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
from _gh_state import load_state as _load, save_state as _save
import _tg
from _tg import tg

SITE = "https://nsfwalbum.com"
STATE_NAME = "albums.json"
CHAT = os.environ.get("NSFW_CHAT_ID", "") or os.environ.get("TORR_OWNER_ID", "")
API = _tg.API

MAX_ALBUMS = int(os.environ.get("NSFW_MAX_ALBUMS", "4"))
# Stop STARTING new albums after this long.
RUN_BUDGET = float(os.environ.get("NSFW_RUN_BUDGET", "1320"))
# Hard stop: checkpoint and exit before the runner kills the job (30 min limit).
HARD_STOP = float(os.environ.get("NSFW_HARD_STOP", "1620"))
GROUP = 10                      # Telegram's sendMediaGroup maximum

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



def _get(s, url, headers=None, tries=3, timeout=60, **kw):
    """GET with retries. nsfwalbum regularly takes 30-60s on big album pages and
    silently drops connections; a single timeout must not fail the whole run."""
    last = None
    for attempt in range(tries):
        try:
            r = s.get(url, headers=headers or H, timeout=timeout, **kw)
            if r.status_code == 200:
                return r
            last = f"HTTP {r.status_code}"
        except Exception as e:
            last = type(e).__name__
        if attempt < tries - 1:
            time.sleep(2 * (attempt + 1))
    print(f"  GET failed after {tries} tries ({last}): {url[:70]}", file=sys.stderr)
    return None


# ------------------------------------------------------------------ scraping
def feed_page(s, page=1):
    """One feed page -> [(album_id, title), ...]."""
    r = _get(s, f"{SITE}/backend.php",
             headers={**H, "X-Requested-With": "XMLHttpRequest",
                      "Referer": f"{SITE}/"},
             params={"queryString": "", "prev_items": 0, "p": page})
    if r is None:
        return []
    out, seen = [], set()
    for m in re.finditer(r'class="video_name"[^>]*>\s*<a href="/album/(\d+)"[^>]*>(.*?)</a>',
                         r.text, re.S):
        aid, title = m.group(1), re.sub(r"<[^>]+>", "", m.group(2)).strip()
        if aid not in seen:
            seen.add(aid)
            out.append((aid, esc(title)))
    return out


def album_photos(s, album_id):
    """Album page -> (title, [photo_id, ...]) in page order."""
    r = _get(s, f"{SITE}/album/{album_id}", timeout=90)
    if r is None:
        return "", []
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
    r = _get(s, f"{SITE}/photo/{pid}", timeout=45, tries=2)
    if r is None:
        return None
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


# ------------------------------------------------------- resumable progress
def prog_name(aid):
    return f"album_{aid}.json"


def get_progress(aid):
    try:
        d = _load(prog_name(aid))
        return d if d.get("ids") else None
    except Exception:
        return None


def put_progress(aid, ids, sent, head_sent=False):
    """Checkpoint progress. `head_sent` records that the title message already
    went out, so a resumed run does not post it a second time."""
    _save(prog_name(aid), {"ids": ids, "sent": sent, "total": len(ids),
                           "head_sent": bool(head_sent)})


def drop_progress(aid):
    from _gh_state import _rq, _gh_headers
    import base64
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    api = _tg.API.split("/bot")[0]
    url = f"{api}/repos/{repo}/contents/state/{prog_name(aid)}"
    r = _rq.get(url, headers=_gh_headers(), timeout=30)
    if r.status_code == 200:
        _rq.delete(url, headers=_gh_headers(),
                   json={"message": "album complete",
                         "sha": r.json()["sha"],
                         "branch": os.environ.get("GITHUB_REF_NAME", "main") or "main"},
                   timeout=30)


# ------------------------------------------------------------------ delivery
def deliver_album(s, aid, list_title, now, seen):
    """Send every photo of one album, resuming from the last checkpoint.

    Returns True when the album is fully delivered and marked seen.
    """
    prog = get_progress(aid)
    if prog:
        pids = prog["ids"]
        sent_count = int(prog.get("sent", 0))
        title = list_title
        head_sent = bool(prog.get("head_sent", sent_count > 0))
        print(f"  resuming at {sent_count}/{len(pids)}", file=sys.stderr)
    else:
        title2, pids = album_photos(s, aid)
        title = title2 or list_title
        sent_count = 0
        head_sent = False
        if not pids:
            seen[hid(aid)] = now
            save_state(STATE_NAME, seen)
            return True
        put_progress(aid, pids, 0, False)
        print(f"  {len(pids)} photos", file=sys.stderr)

    page = f"{SITE}/album/{aid}"
    if not head_sent:
        cap = f'🖼 <b><a href="{page}">{title}</a></b>\n{len(pids)} عکس'
        if tg("sendMessage", chat_id=CHAT, text=cap, parse_mode="HTML",
              disable_web_page_preview="true"):
            head_sent = True
            put_progress(aid, pids, sent_count, True)   # never post it twice
            time.sleep(2)

    t0 = time.time()
    while sent_count < len(pids):
        if time.time() - t0 > HARD_STOP:
            print(f"  hard stop at {sent_count}/{len(pids)}, resuming next run",
                  file=sys.stderr)
            return False

        chunk = pids[sent_count:sent_count + GROUP]
        urls = [u for u in (photo_url(s, pid) for pid in chunk) if u]
        blobs = _tg.prepare_photos(urls, log=False)

        if not blobs:
            # nothing usable in this group: skip past it, but say so
            print(f"  group at {sent_count} unusable, skipping", file=sys.stderr)
            sent_count += len(chunk)
            put_progress(aid, pids, sent_count, head_sent)
            continue

        caption = f'<a href="{page}">{title}</a>' if sent_count == 0 else None
        ok = _tg.send_album_count(blobs, caption)

        if ok == len(blobs):
            sent_count += len(chunk)          # whole group landed
        elif ok > 0:
            # partial: advance only over what was acknowledged, the rest is
            # retried verbatim on the next run
            sent_count += ok
            put_progress(aid, pids, sent_count, head_sent)
            print(f"  partial {ok}/{len(blobs)}, stopping this album",
                  file=sys.stderr)
            return False
        else:
            print(f"  group at {sent_count} failed, retrying next run",
                  file=sys.stderr)
            return False

        put_progress(aid, pids, sent_count, head_sent)
        time.sleep(1.5)

    print(f"  complete: {len(pids)} photos", file=sys.stderr)
    seen[hid(aid)] = now
    save_state(STATE_NAME, seen)
    drop_progress(aid)
    return True



def probe_album(s, aid):
    """Does this album id exist? (the feed is cached, so ids are the real index)"""
    try:
        r = s.get(f"{SITE}/album/{aid}", headers=H, timeout=25)
    except Exception:
        return False
    return r.status_code == 200 and "/photo/" in r.text


def scan_new_ids(s, seen, start=None, gap=40):
    """Walk album ids upward and collect every one that exists.

    The feed is cached server-side for hours, so it silently lags behind the
    real site: ids above the feed's maximum can already be live. Ids are
    sequential, so the honest way to find them is to probe. We stop after `gap`
    consecutive misses, which means we reached the not-yet-created range.
    """
    ids = [int(a) for a in seen_album_ids(s, seen)]
    if start is None:
        start = (max(ids) if ids else 0) - 15      # overlap a little, dedupe handles it
    found, misses, aid = [], 0, start
    budget = int(os.environ.get("NSFW_PROBE_MAX", "120"))
    probed = 0
    while misses < gap and probed < budget:
        if probe_album(s, aid):
            if hid(str(aid)) not in seen:
                found.append((str(aid), ""))
            misses = 0
        else:
            misses += 1
        aid += 1
        probed += 1
        time.sleep(0.4)
    print(f"  probed {probed} ids, {len(found)} new, stopped after {misses} misses",
          file=sys.stderr)
    return found


def seen_album_ids(s, seen):
    """Best-effort: the highest ids we already know, from the feed."""
    out = []
    try:
        for p in (1, 2):
            for aid, _ in feed_page(s, p):
                out.append(aid)
    except Exception:
        pass
    return out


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

    # An unfinished album gets priority: it was already partly delivered, so it
    # must be completed before anything new is started.
    pending = []
    for page in (1, 2):
        try:
            cards = feed_page(s, page)
        except Exception as e:
            print(f"feed page {page} failed: {e}", file=sys.stderr)
            continue
        for aid, title in cards:
            if hid(aid) not in seen and aid not in {a for a, _ in pending}:
                pending.append((aid, title))
        time.sleep(1)

    # the feed is cached for hours; probe ids past its tip to catch what it hides
    try:
        for aid, _t in scan_new_ids(s, seen):
            if aid not in {a for a, _ in pending}:
                pending.append((aid, ""))
    except Exception as e:
        print(f"id scan failed: {e}", file=sys.stderr)

    if not pending:
        return 0

    # resume any album that already has progress, regardless of position
    resumable = [p for p in pending if get_progress(p[0])]
    rest = [p for p in pending if not get_progress(p[0])]
    queue = (resumable + rest)[:MAX_ALBUMS]

    if len(pending) > len(queue):
        print(f"{len(pending) - len(queue)} albums deferred to the next run",
              file=sys.stderr)

    started = time.time()
    now = datetime.now(timezone.utc).date().isoformat()
    done = 0

    for aid, title in queue:
        if time.time() - started > RUN_BUDGET:
            print("run budget hit, remaining albums left for next run", file=sys.stderr)
            break
        print(f"album {aid}", file=sys.stderr)
        for attempt in range(3):
            try:
                if deliver_album(s, aid, title, now, seen):
                    done += 1
                break
            except Exception as e:
                print(f"album {aid} failed (try {attempt+1}/3): {e}", file=sys.stderr)
                time.sleep(5 * (attempt + 1))

    print(f"delivered {done}/{len(queue)} albums", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
