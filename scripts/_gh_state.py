"""Shared helpers for GitHub Actions runs.

State lives in the repository itself (state/*.json), written back through the
Contents API so it survives between runs. Only sha256(id) is stored: the public
repo never contains a title, a URL, or a raw id.
"""
import base64, hashlib, json, os, time

try:
    import requests as _rq
except ImportError:                                    # pragma: no cover
    _rq = None

REPO = os.environ.get("GITHUB_REPOSITORY", "")
GH_TOKEN = os.environ.get("GH_PAT", "")
API = "https://api.github.com"
OWNER = os.environ.get("XT_CHAT_ID", "").strip()


def h(id_: str) -> str:
    return hashlib.sha256(str(id_).encode()).hexdigest()[:32]


def _gh_headers():
    return {"Authorization": f"Bearer {GH_TOKEN}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "feed-sync",
            "X-GitHub-Api-Version": "2022-11-28"}


def load_state(path: str) -> dict:
    """Read state/<path> from the repo. Returns {hash: timestamp}."""
    if not (REPO and GH_TOKEN and _rq):
        return {}
    url = f"{API}/repos/{REPO}/contents/state/{path}"
    r = _rq.get(url, headers=_gh_headers(), timeout=30)
    if r.status_code == 404:
        return {}
    if r.status_code != 200:
        raise RuntimeError(f"state read {r.status_code}: {r.text[:200]}")
    blob = json.loads(base64.b64decode(r.json()["content"]))
    return blob.get("seen", {})


def save_state(path: str, seen: dict) -> None:
    """Write state/<path> back, retrying on the (rare) concurrent-write race."""
    if not (REPO and GH_TOKEN and _rq):
        return
    url = f"{API}/repos/{REPO}/contents/state/{path}"
    body = json.dumps({"seen": seen}, separators=(",", ":")).encode()

    sha = None
    head = _rq.get(url, headers=_gh_headers(), timeout=30)
    if head.status_code == 200:
        sha = head.json().get("sha")

    payload = {
        "message": "state update [skip ci]",
        "content": base64.b64encode(body).decode(),
        "branch": os.environ.get("GITHUB_REF_NAME", "main") or "main",
    }
    if sha:
        payload["sha"] = sha

    for attempt in range(4):
        r = _rq.put(url, headers=_gh_headers(), json=payload, timeout=30)
        if r.status_code in (200, 201):
            return
        if r.status_code == 409:                       # someone else wrote first
            head = _rq.get(url, headers=_gh_headers(), timeout=30)
            if head.status_code == 200:
                payload["sha"] = head.json().get("sha")
                payload["content"] = base64.b64encode(body).decode()
            time.sleep(2)
            continue
        raise RuntimeError(f"state write {r.status_code}: {r.text[:200]}")

# ------------------------------------------------------------------ lock
def acquire_lock(name="run.lock", stale_minutes=45):
    """Atomic create-if-absent via the Contents API.

    Two runs firing at once (queue drift, a push plus a schedule tick) would
    otherwise both read an empty state and each deliver the same items.
    """
    if not (REPO and GH_TOKEN and _rq):
        return "local"
    url = f"{API}/repos/{REPO}/contents/state/{name}"
    sha = None
    r = _rq.get(url, headers=_gh_headers(), timeout=30)
    if r.status_code == 200:
        sha = r.json().get("sha")
        try:
            meta = json.loads(base64.b64decode(r.json()["content"]) or b"{}")
        except Exception:
            meta = {}
        age = time.time() - float(meta.get("ts", 0))
        if age < stale_minutes * 60:
            return None                     # someone else is running
        # stale lock: take it over
    body = base64.b64encode(json.dumps({"ts": time.time()}).encode()).decode()
    payload = {"message": "lock [skip ci]", "content": body,
               "branch": os.environ.get("GITHUB_REF_NAME", "main") or "main"}
    if sha:
        payload["sha"] = sha
    w = _rq.put(url, headers=_gh_headers(), json=payload, timeout=30)
    if w.status_code in (200, 201):
        return w.json().get("content", {}).get("sha") or "held"
    return None


def release_lock(name="run.lock"):
    if not (REPO and GH_TOKEN and _rq):
        return
    url = f"{API}/repos/{REPO}/contents/state/{name}"
    r = _rq.get(url, headers=_gh_headers(), timeout=30)
    if r.status_code != 200:
        return
    _rq.delete(url, headers=_gh_headers(),
               json={"message": "unlock [skip ci]",
                     "sha": r.json()["sha"],
                     "branch": os.environ.get("GITHUB_REF_NAME", "main") or "main"},
               timeout=30)
