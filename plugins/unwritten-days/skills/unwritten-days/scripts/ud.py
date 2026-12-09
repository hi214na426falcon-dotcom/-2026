#!/usr/bin/env python3
"""Unwritten Days — photo library and Instagram publisher.

Stdlib + Pillow. Library lives in $UD_HOME, else <git root>/library on the data
branch (main). On any other branch the data branch is checked out as a git
worktree at <git root>/.ud-data. Run `ud.py -h` for commands. Output is JSON
unless noted.

The library is never committed by accident: library/ is gitignored and only
`ud.py save` force-adds it, after confirming the repository is private.
GitHub Actions writes only library/events/*.json; every load merges them.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import json
import os
import re
import platform
import queue as queue_mod
import secrets
import shlex
import socket
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

VIEWS = ("HER", "MY", "OUR")
CATEGORIES = {
    "past": "彼女との過去の思い出",
    "okinawa": "彼女に見せたい沖縄の景色",
    "future": "二人で行きたい場所・やりたいこと",
    "daily": "自分の日常・近況",
}
PERMISSIONS = ("pending", "granted", "denied", "not_required")
PUBLISHABLE_PERMISSIONS = ("granted", "not_required")

DEFAULT_CONFIG = {
    "timezone": "Asia/Tokyo",
    "caption_template": "PAGE {page} — {title}\n\n{body}\n\n{view_line}{music_line}\n{hashtags}",
    "show_view_label": True,
    "music_in_caption": True,
    "hashtags": ["#unwrittendays"],
    "category_targets": {"past": 40, "okinawa": 30, "future": 20, "daily": 10},
    "image_host": "auto",
    "imgbb_expiration_seconds": 3600,
    "upload_command": "",
    "fit_mode": "auto",
    "pad_color": "#ffffff",
    "max_width": 1440,
    "ig_graph_host": "auto",
    "ig_api_version": "v27.0",
    "ig_user_id": "",
    "cadence_days": 3,
    "post_time": "20:00",
    "min_gap_hours": 48,
    "workflow_file": "unwritten-days.yml",
}
DATA_BRANCH = os.environ.get("UD_DATA_BRANCH", "main")


# ---------------------------------------------------------------- utilities

def die(msg: str, code: int = 1) -> None:
    print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False, indent=2))
    sys.exit(code)


def out(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def git_root(start: Path) -> Path | None:
    try:
        r = subprocess.run(["git", "-C", str(start), "rev-parse", "--show-toplevel"],
                           capture_output=True, text=True, check=True)
        return Path(r.stdout.strip())
    except Exception:
        return None


def git(args: list, cwd: Path, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=check)


def home() -> Path:
    env = os.environ.get("UD_HOME")
    if env:
        return Path(env).expanduser().resolve()
    root = git_root(Path.cwd())
    if not root:
        return Path.cwd() / "library"
    cur = git(["rev-parse", "--abbrev-ref", "HEAD"], root).stdout.strip()
    if cur in (DATA_BRANCH, "ud-data"):
        return root / "library"
    wt = root / ".ud-data"
    if not (wt / ".git").exists():
        f = git(["fetch", "origin", DATA_BRANCH], root)
        if f.returncode != 0:
            die(f"origin/{DATA_BRANCH} を取得できません: {f.stderr.strip()[:300]}")
        w = git(["worktree", "add", "-f", "-B", "ud-data", str(wt), f"origin/{DATA_BRANCH}"], root)
        if w.returncode != 0:
            die(f"データ用 worktree を作れません: {w.stderr.strip()[:300]}")
    return wt / "library"


def parse_ts(s: str | None) -> dt.datetime | None:
    if not s:
        return None
    s = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", s.strip().replace("Z", "+00:00"))
    d = dt.datetime.fromisoformat(s)
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def load_config(h: Path) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    p = h / "config.json"
    if p.exists():
        cfg.update(json.loads(p.read_text(encoding="utf-8")))
    return cfg


def tz(cfg) -> ZoneInfo:
    return ZoneInfo(cfg.get("timezone") or "Asia/Tokyo")


def now(cfg) -> dt.datetime:
    return dt.datetime.now(tz(cfg)).replace(microsecond=0)


def parse_when(s: str, cfg) -> dt.datetime:
    """ISO date/datetime; naive values are read in the configured timezone."""
    s = s.strip()
    if s.lower() == "now":
        return now(cfg)
    try:
        d = dt.datetime.fromisoformat(s)
    except ValueError:
        die(f"日時の形式が不正です: {s}（例: 2026-12-08T20:30）")
    if d.tzinfo is None:
        d = d.replace(tzinfo=tz(cfg))
    return d


class DB:
    def __init__(self, h: Path):
        self.h = h
        self.path = h / "db.json"
        if self.path.exists():
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        else:
            self.data = {"version": 1, "photos": [], "posts": []}
        self.apply_events()

    def apply_events(self) -> None:
        """Merge records written by GitHub Actions (publish results, imports)."""
        d = self.h / "events"
        if not d.is_dir():
            return
        for f in sorted(d.glob("*.json")):
            ev = json.loads(f.read_text(encoding="utf-8"))
            if ev.get("type") == "published":
                po = next((p for p in self.posts if p["id"] == ev["post_id"]), None)
                if po is None or po.get("status") == "published":
                    continue
                po.update({k: ev.get(k) for k in ("page", "caption", "ig_media_id", "permalink", "published_at")})
                po["status"] = "published"
                po.pop("last_error", None)
                for ph in self.photos:
                    if ph["id"] in po["photo_ids"]:
                        ph["publish_status"] = "published"
                        ph["pages"] = sorted(set(ph["pages"]) | {ev["page"]})
            elif ev.get("type") == "imported":
                if any(p.get("ig_media_id") == ev["ig_media_id"] for p in self.posts):
                    continue
                cap = ev.get("caption") or ""
                pm = re.search(r"PAGE\s*0*(\d+)", cap, re.I)
                self.posts.append({"id": f"IG-{ev['ig_media_id']}", "status": "published", "photo_ids": [],
                                   "view": None, "category": None, "title": "", "body": cap, "caption": cap,
                                   "page": int(pm.group(1)) if pm else None, "ig_media_id": ev["ig_media_id"],
                                   "permalink": ev.get("permalink"), "published_at": ev.get("timestamp"),
                                   "media_type": ev.get("media_type"), "imported": True})
        imported = sorted([p for p in self.posts if p.get("imported")], key=lambda p: p.get("published_at") or "")
        if imported and not any(p.get("page") for p in imported):
            for i, p in enumerate(imported, 1):
                p["page"] = i

    def write_event(self, name: str, ev: dict) -> None:
        d = self.h / "events"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{name}.json").write_text(json.dumps(ev, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def save(self) -> None:
        self.h.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.path)

    @property
    def photos(self) -> list:
        return self.data["photos"]

    @property
    def posts(self) -> list:
        return self.data["posts"]

    def photo(self, pid: str) -> dict:
        for p in self.photos:
            if p["id"] == pid:
                return p
        die(f"写真が見つかりません: {pid}")

    def post(self, pid: str) -> dict:
        for p in self.posts:
            if p["id"] == pid:
                return p
        die(f"投稿が見つかりません: {pid}")

    def next_id(self, prefix: str, items: list) -> str:
        n = 0
        for it in items:
            m = re.match(rf"{prefix}-(\d+)$", it["id"])
            if m:
                n = max(n, int(m.group(1)))
        return f"{prefix}-{n + 1:04d}"

    def next_page(self) -> int:
        published = [p for p in self.posts if p["status"] == "published"]
        top = max([p.get("page") or 0 for p in published] + [len(published)])
        return top + 1

    def last_published_at(self) -> dt.datetime | None:
        ts = [parse_ts(p.get("published_at")) for p in self.posts if p["status"] == "published"]
        ts = [t for t in ts if t]
        return max(ts) if ts else None


# ---------------------------------------------------------------- images

def pil():
    try:
        from PIL import Image, ImageOps  # noqa: F401
    except ImportError:
        die("Pillow が必要です: pip install pillow")
    try:
        import pillow_heif  # type: ignore
        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    from PIL import Image, ImageOps
    return Image, ImageOps


def read_exif(path: Path) -> dict:
    Image, _ = pil()
    info = {"taken_at": None, "has_gps": False, "camera": None}
    try:
        with Image.open(path) as im:
            ex = im.getexif()
            sub = ex.get_ifd(0x8769)
            raw = sub.get(36867) or sub.get(36868) or ex.get(306)
            if raw:
                try:
                    info["taken_at"] = dt.datetime.strptime(str(raw).strip("\x00"), "%Y:%m:%d %H:%M:%S").isoformat()
                except ValueError:
                    info["taken_at"] = str(raw)
            gps = ex.get_ifd(0x8825)
            info["has_gps"] = bool(gps and any(k in gps for k in (2, 4)))
            model = ex.get(272)
            if model:
                info["camera"] = str(model).strip("\x00")
    except Exception as e:  # unreadable EXIF is not fatal
        info["exif_error"] = str(e)
    return info


def make_public_copy(src: Path, dst: Path, cfg: dict, fit_mode: str | None = None) -> dict:
    """EXIF-free sRGB JPEG within Instagram's 4:5..1.91:1 feed ratio."""
    Image, ImageOps = pil()
    mode = fit_mode or cfg.get("fit_mode", "auto")
    with Image.open(src) as im:
        icc = im.info.get("icc_profile")
        im = ImageOps.exif_transpose(im)
        if im.mode != "RGB":
            bg = Image.new("RGB", im.size, cfg.get("pad_color", "#ffffff"))
            if im.mode in ("RGBA", "LA") or "transparency" in im.info:
                im = im.convert("RGBA")
                bg.paste(im, mask=im.split()[-1])
                im = bg
            else:
                im = im.convert("RGB")
        w, h = im.size
        r = w / h
        lo, hi = 0.8, 1.91
        applied = "none"
        if r < lo or r > hi:
            target = lo if r < lo else hi
            if r < lo:
                crop_box = (0, round((h - w / target) / 2), w, round((h + w / target) / 2))
                loss = 1 - (w / target) / h
                pad_size = (round(h * target), h)
            else:
                crop_box = (round((w - h * target) / 2), 0, round((w + h * target) / 2), h)
                loss = 1 - (h * target) / w
                pad_size = (w, round(w / target))
            use_crop = mode == "crop" or (mode == "auto" and loss <= 0.12)
            if use_crop:
                im = im.crop(crop_box)
                applied = f"crop({loss:.0%})"
            else:
                canvas = Image.new("RGB", pad_size, cfg.get("pad_color", "#ffffff"))
                canvas.paste(im, ((pad_size[0] - w) // 2, (pad_size[1] - h) // 2))
                im = canvas
                applied = "pad"
        maxw = int(cfg.get("max_width", 1440))
        if im.width > maxw:
            im = im.resize((maxw, round(im.height * maxw / im.width)), Image.LANCZOS)
        dst.parent.mkdir(parents=True, exist_ok=True)
        kw = {"quality": 90, "optimize": True}
        if icc:
            kw["icc_profile"] = icc
        im.save(dst, "JPEG", **kw)  # no exif= → metadata (incl. GPS) dropped
        return {"fit": applied, "public_size": [im.width, im.height], "orig_size": [w, h]}


# ---------------------------------------------------------------- captions

def render_caption(post: dict, page: int | None, cfg: dict) -> str:
    view = post.get("view")
    view_line = f"— {view} VIEW\n" if cfg.get("show_view_label", True) and view in VIEWS else ""
    music = post.get("music") or ""
    music_line = f"♪ {music}\n" if music and cfg.get("music_in_caption", True) else ""
    tags = list(cfg.get("hashtags") or []) + list(post.get("hashtags") or [])
    seen, uniq = set(), []
    for t in tags:
        t = t if t.startswith("#") else f"#{t}"
        if t.lower() not in seen:
            seen.add(t.lower())
            uniq.append(t)
    text = cfg["caption_template"].format(
        page=f"{page:03d}" if page else "???",
        title=post.get("title", ""),
        body=post.get("body", "").strip(),
        view=view or "",
        view_line=view_line,
        music=music,
        music_line=music_line,
        hashtags=" ".join(uniq),
        category=CATEGORIES.get(post.get("category"), ""),
    )
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) > 2200:
        die(f"キャプションが2200文字を超えています（{len(text)}文字）")
    if len(uniq) > 30:
        die("ハッシュタグは30個までです")
    return text


# ---------------------------------------------------------------- guards

def publish_blockers(db: DB, post: dict) -> list[str]:
    issues = []
    for pid in post["photo_ids"]:
        ph = db.photo(pid)
        if ph["permission"] not in PUBLISHABLE_PERMISSIONS:
            who = "彼女" if ph["source"] == "HER" else "写っている人"
            issues.append(f"{pid}: 公開許可が {ph['permission']}（{who}の許可が必要）")
        if ph["source"] not in VIEWS:
            issues.append(f"{pid}: 写真の出所（HER/MY/OUR）が未確定")
        if not (db.h / ph["public_file"]).exists():
            issues.append(f"{pid}: 公開用画像がありません（update-photo --refit で再生成）")
    if post.get("category") not in CATEGORIES:
        issues.append("カテゴリが未設定")
    if not post.get("title") or not post.get("body"):
        issues.append("タイトルまたは本文が空")
    return issues


# ---------------------------------------------------------------- instagram

def graph_host(cfg: dict) -> str:
    """auto: Unified Login system-user tokens (EAA…) → graph.facebook.com,
    Instagram Login user tokens (IG…) → graph.instagram.com."""
    host = cfg.get("ig_graph_host") or "auto"
    if host == "auto":
        host = "graph.facebook.com" if os.environ.get("IG_ACCESS_TOKEN", "").startswith("EAA") \
            else "graph.instagram.com"
    return host


class IG:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.host = graph_host(cfg)
        self.base = f"https://{self.host}/{cfg.get('ig_api_version') or 'v27.0'}"
        self._user = os.environ.get("IG_USER_ID") or cfg.get("ig_user_id") or None
        # The token travels only in the Authorization header. In a Claude cloud
        # session saved as a network secret, the proxy injects the real value.
        self.token = os.environ.get("IG_ACCESS_TOKEN") or "injected-by-proxy"

    @property
    def user(self) -> str:
        """Instagram account ID for /{id}/media. On graph.facebook.com `/me` is the
        system user, so the account comes from /me/assigned_instagram_accounts."""
        if self._user:
            return self._user
        if self.host != "graph.facebook.com":
            self._user = "me"
            return self._user
        accts = self.call("GET", "me/assigned_instagram_accounts", {"fields": "id,username"}).get("data", [])
        if not accts:
            raise RuntimeError("このトークンに Instagram アカウントが紐付いていません（Unified Login のテスター承認とトークン生成をやり直す）")
        if len(accts) > 1:
            names = ", ".join(f"{a.get('username')}={a['id']}" for a in accts)
            raise RuntimeError(f"Instagram アカウントが複数あります。Variables に IG_USER_ID を設定してください: {names}")
        self._user = accts[0]["id"]
        return self._user

    def whoami(self) -> dict:
        info = self.call("GET", self.user, {"fields": "id,username"})
        return {"host": self.host, "ig_user_id": info.get("id"), "username": info.get("username")}

    def call(self, method: str, path: str, params: dict | None = None, body: dict | None = None) -> dict:
        url = path if path.startswith("http") else f"{self.base}/{path.lstrip('/')}"
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.token}")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")
            try:
                err = json.loads(detail).get("error", {})
                msg = f"{err.get('message')} (code {err.get('code')}, subcode {err.get('error_subcode')})"
                if err.get("code") == 190:
                    msg += " → アクセストークンが無効/期限切れ。README の「Instagram API の準備」を参照"
            except Exception:
                msg = detail[:500]
            raise RuntimeError(f"Instagram API {e.code}: {msg}") from None

    def wait_ready(self, container_id: str, timeout: int = 120) -> None:
        t0 = time.time()
        while True:
            st = self.call("GET", container_id, {"fields": "status_code,status"})
            code = st.get("status_code")
            if code in ("FINISHED", "PUBLISHED"):
                return
            if code in ("ERROR", "EXPIRED"):
                raise RuntimeError(f"メディアコンテナが {code}: {st.get('status')}")
            if time.time() - t0 > timeout:
                raise RuntimeError("メディアコンテナの準備がタイムアウトしました")
            time.sleep(3)

    def publish(self, image_urls: list[str], caption: str) -> dict:
        if len(image_urls) == 1:
            c = self.call("POST", f"{self.user}/media", body={"image_url": image_urls[0], "caption": caption})
            cid = c["id"]
        else:
            children = []
            for u in image_urls:
                c = self.call("POST", f"{self.user}/media", body={"image_url": u, "is_carousel_item": True})
                self.wait_ready(c["id"])
                children.append(c["id"])
            c = self.call("POST", f"{self.user}/media",
                          body={"media_type": "CAROUSEL", "children": ",".join(children), "caption": caption})
            cid = c["id"]
        self.wait_ready(cid)
        m = self.call("POST", f"{self.user}/media_publish", body={"creation_id": cid})
        info = self.call("GET", m["id"], {"fields": "id,permalink,timestamp"})
        return info


UA = "unwritten-days/1.0 (+https://github.com)"


def multipart(fields: dict, files: dict) -> tuple[bytes, str]:
    boundary = "----ud" + hashlib.sha1(os.urandom(16)).hexdigest()
    out_ = bytearray()
    for k, v in fields.items():
        out_ += f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    for k, path in files.items():
        out_ += (f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{path.name}"\r\n'
                 f"Content-Type: image/jpeg\r\n\r\n").encode() + path.read_bytes() + b"\r\n"
    out_ += f"--{boundary}--\r\n".encode()
    return bytes(out_), f"multipart/form-data; boundary={boundary}"


def http_post(url: str, data: bytes, ctype: str, timeout: int = 120) -> bytes:
    req = urllib.request.Request(url, data=data, headers={"Content-Type": ctype, "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def verify_image_url(url: str) -> None:
    """Instagram fetches the URL itself: it must serve the image directly."""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Range": "bytes=0-1023"})
    with urllib.request.urlopen(req, timeout=60) as r:
        ctype = r.headers.get("Content-Type", "")
        head = r.read(4)
    if not (ctype.startswith("image/") or head[:3] == b"\xff\xd8\xff"):
        raise RuntimeError(f"画像として取得できません（{ctype}）")


def up_imgbb(path: Path, cfg: dict) -> str:
    key = os.environ.get("IMGBB_API_KEY")
    if not key:
        raise RuntimeError("IMGBB_API_KEY なし")
    q = {"key": key}
    exp = int(cfg.get("imgbb_expiration_seconds") or 0)
    if exp:
        q["expiration"] = max(60, min(exp, 15552000))
    data = urllib.parse.urlencode({"image": base64.b64encode(path.read_bytes()).decode()}).encode()
    res = json.loads(http_post("https://api.imgbb.com/1/upload?" + urllib.parse.urlencode(q), data,
                               "application/x-www-form-urlencoded"))
    if not res.get("success"):
        raise RuntimeError(f"失敗: {str(res)[:200]}")
    return res["data"].get("url") or res["data"]["image"]["url"]


UPLOADERS = {"imgbb": up_imgbb}


def cloudflared_bin() -> str:
    found = os.environ.get("UD_CLOUDFLARED") or shutil.which("cloudflared")
    if found:
        return found
    arch = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine().lower())
    if sys.platform != "linux" or not arch:
        raise RuntimeError("cloudflared が見つかりません（https://github.com/cloudflare/cloudflared を入れてください）")
    dst = Path.home() / ".cache" / "unwritten-days" / f"cloudflared-{arch}"
    if not dst.exists():
        dst.parent.mkdir(parents=True, exist_ok=True)
        url = f"https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-{arch}"
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=120) as r:
            dst.write_bytes(r.read())
        dst.chmod(0o755)
    return str(dst)


class Tunnel:
    """Serve images at an unguessable https URL (Cloudflare quick tunnel, no account) only while publishing."""

    def __init__(self, files: list[Path]):
        self.files, self.procs, self.dir = files, [], None

    def __enter__(self) -> list[str]:
        self.dir = Path(tempfile.mkdtemp(prefix="ud-tunnel-"))
        (self.dir / "index.html").write_text("")  # no directory listing
        token = secrets.token_urlsafe(24)
        (self.dir / token).mkdir()
        (self.dir / token / "index.html").write_text("")
        names = []
        for i, f in enumerate(self.files):
            name = f"{i}-{secrets.token_hex(4)}.jpg"
            shutil.copy(f, self.dir / token / name)
            names.append(f"{token}/{name}")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        self.procs.append(subprocess.Popen(
            [sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1", "--directory", str(self.dir)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        cf = subprocess.Popen([cloudflared_bin(), "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        self.procs.append(cf)
        lines: queue_mod.Queue = queue_mod.Queue()
        threading.Thread(target=lambda: [lines.put(ln) for ln in cf.stderr], daemon=True).start()
        base, deadline = None, time.time() + 60
        while not base and time.time() < deadline:
            try:
                m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", lines.get(timeout=1))
                base = m.group(0) if m else None
            except queue_mod.Empty:
                if cf.poll() is not None:
                    break
        if not base:
            self.__exit__()
            raise RuntimeError("Cloudflare トンネルを開けませんでした")
        urls = [f"{base}/{n}" for n in names]
        err, deadline = None, time.time() + 90
        while time.time() < deadline:  # wait for DNS / edge to come up
            try:
                verify_image_url(urls[0])
                return urls
            except Exception as e:
                err = e
                time.sleep(3)
        self.__exit__()
        raise RuntimeError(f"トンネル経由で画像を取得できません: {err}")

    def __exit__(self, *exc) -> None:
        for pr in self.procs:
            if pr.poll() is None:
                pr.terminate()
                try:
                    pr.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pr.kill()
        self.procs = []
        if self.dir:
            shutil.rmtree(self.dir, ignore_errors=True)


def use_tunnel(cfg: dict) -> bool:
    host = cfg.get("image_host", "auto")
    return host == "tunnel" or (host == "auto" and not (cfg.get("upload_command") or "").strip()
                                and not os.environ.get("IMGBB_API_KEY"))


def upload_image(path: Path, cfg: dict) -> str:
    cmd = (cfg.get("upload_command") or "").strip()
    if cmd:
        r = subprocess.run(cmd.replace("{file}", shlex.quote(str(path))), shell=True,
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"upload_command が失敗: {r.stderr.strip()[:300]}")
        lines = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
        if not lines or not lines[-1].startswith("https://"):
            raise RuntimeError("upload_command の最終行に https:// のURLがありません")
        return lines[-1]
    host = cfg.get("image_host", "auto")
    if host == "auto":
        order = ["imgbb"]
    elif host in UPLOADERS:
        order = [host]
    else:
        raise RuntimeError(f"未対応の image_host: {host}（--image-url で公開URLを渡すこともできます）")
    errors = []
    for name in order:
        try:
            url = UPLOADERS[name](path, cfg)
            verify_image_url(url)
            return url
        except Exception as e:
            errors.append(f"{name}: {e}")
    raise RuntimeError("画像の一時アップロードに失敗: " + " / ".join(errors))


def cmd_selftest(a, h, cfg):
    """Check which temporary image hosts work from here (uses a synthetic image)."""
    Image, _ = pil()
    probe = Path(os.environ.get("RUNNER_TEMP") or "/tmp") / "ud-selftest.jpg"
    Image.new("RGB", (1080, 1350), (120, 160, 200)).save(probe, "JPEG", quality=80)
    results = {}
    for name, fn in UPLOADERS.items():
        try:
            url = fn(probe, cfg)
            verify_image_url(url)
            results[name] = "ok"
        except Exception as e:
            results[name] = f"NG: {str(e)[:150]}"
    try:
        t0 = time.time()
        with Tunnel([probe]) as urls:
            verify_image_url(urls[0])
        results["tunnel"] = f"ok ({time.time() - t0:.0f}s)"
    except Exception as e:
        results["tunnel"] = f"NG: {str(e)[:150]}"
    try:
        w = IG(cfg).whoami()
        results["instagram"] = f"ok (@{w['username']} via {w['host']})"
    except Exception as e:
        results["instagram"] = f"NG: {str(e)[:200]}"
    out({"ok": any(v == "ok" for k, v in results.items() if k != "instagram"), "results": results})


# ---------------------------------------------------------------- commands

def cmd_init(a, h, cfg):
    (h / "photos" / "originals").mkdir(parents=True, exist_ok=True)
    (h / "photos" / "public").mkdir(parents=True, exist_ok=True)
    cp = h / "config.json"
    if not cp.exists():
        cp.write_text(json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    db = DB(h)
    if not db.path.exists():
        db.save()
    out({"ok": True, "home": str(h), "config": str(cp)})


def cmd_ingest(a, h, cfg):
    src = Path(a.path).expanduser()
    if not src.exists():
        die(f"ファイルがありません: {src}")
    db = DB(h)
    digest = hashlib.sha256(src.read_bytes()).hexdigest()
    for p in db.photos:
        if p.get("sha256") == digest:
            out({"ok": True, "duplicate": True, "photo": p, "image": str(h / p["original_file"])})
            return
    source = a.source.upper()
    pid = db.next_id("IMG", db.photos)
    ext = src.suffix.lower() or ".jpg"
    orig_rel = f"photos/originals/{pid}{ext}"
    pub_rel = f"photos/public/{pid}.jpg"
    (h / "photos" / "originals").mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, h / orig_rel)
    ex = read_exif(h / orig_rel)
    fit = make_public_copy(h / orig_rel, h / pub_rel, cfg)
    people = a.people
    if source == "HER" or people == "yes":
        permission = "pending"
    elif source in ("MY", "OUR"):
        permission = "not_required"
    else:
        permission = "pending"
    photo = {
        "id": pid,
        "source": source,
        "taken_at": (parse_when(a.taken, cfg).isoformat() if a.taken else ex.get("taken_at")),
        "note": a.note or "",
        "received_at": (parse_when(a.received, cfg) if a.received else now(cfg)).isoformat(),
        "description": a.description or "",
        "episode": a.episode or "",
        "category": a.category or "",
        "tags": [t.strip() for t in (a.tags or "").split(",") if t.strip()],
        "people": people,
        "has_gps": ex.get("has_gps", False),
        "camera": ex.get("camera"),
        "permission": permission,
        "publish_status": "private",
        "pages": [],
        "post_ids": [],
        "original_file": orig_rel,
        "public_file": pub_rel,
        "sha256": digest,
        **fit,
    }
    db.photos.append(photo)
    db.save()
    warnings = []
    if photo["has_gps"]:
        warnings.append("元画像にGPS位置情報あり（公開用画像からは除去済み）")
    if fit["fit"] != "none":
        warnings.append(f"Instagramの比率に合わせて {fit['fit']} を適用（--refit pad|crop で変更可）")
    if permission == "pending":
        warnings.append("公開許可が pending: 許可を得るまで投稿できません")
    out({"ok": True, "photo": photo, "image": str(h / orig_rel), "public_image": str(h / pub_rel),
         "warnings": warnings})


def cmd_update_photo(a, h, cfg):
    db = DB(h)
    ph = db.photo(a.id)
    if a.source:
        ph["source"] = a.source.upper()
        if ph["source"] == "HER" and ph["permission"] == "not_required":
            ph["permission"] = "pending"
    for field in ("description", "episode", "category", "people", "permission", "note"):
        v = getattr(a, field)
        if v is not None:
            ph[field] = v
    if a.taken:
        ph["taken_at"] = parse_when(a.taken, cfg).isoformat()
    if a.people == "yes" and ph["permission"] == "not_required" and a.permission is None:
        ph["permission"] = "pending"
    if a.tags is not None:
        ph["tags"] = [t.strip() for t in a.tags.split(",") if t.strip()]
    if a.add_page:
        ph["pages"] = sorted(set(ph["pages"]) | {a.add_page})
    if a.refit:
        ph.update(make_public_copy(h / ph["original_file"], h / ph["public_file"], cfg, a.refit))
    if a.permission == "denied":
        ph["publish_status"] = "private"
    db.save()
    out({"ok": True, "photo": ph})


def photo_matches(ph: dict, posts: list, q: str) -> bool:
    hay = " ".join([ph["id"], ph.get("description", ""), ph.get("episode", ""), " ".join(ph.get("tags", []))]
                   + [f"{p.get('title', '')} {p.get('body', '')}" for p in posts if ph["id"] in p.get("photo_ids", [])])
    return all(term.lower() in hay.lower() for term in q.split())


def cmd_search(a, h, cfg):
    db = DB(h)
    res = []
    for ph in db.photos:
        if a.source and ph["source"] != a.source.upper():
            continue
        if a.permission and ph["permission"] != a.permission:
            continue
        if a.status and ph["publish_status"] != a.status:
            continue
        if a.category and ph.get("category") != a.category:
            continue
        if a.query and not photo_matches(ph, db.posts, a.query):
            continue
        res.append({k: ph.get(k) for k in ("id", "source", "taken_at", "received_at", "description", "category",
                                            "permission", "publish_status", "pages", "episode", "tags")}
                   | {"image": str(h / ph["original_file"])})
    out({"ok": True, "count": len(res), "photos": res})


def cmd_show(a, h, cfg):
    db = DB(h)
    if a.id.startswith("IMG-"):
        ph = db.photo(a.id)
        out({"ok": True, "photo": ph, "image": str(h / ph["original_file"])})
    else:
        po = db.post(a.id)
        out({"ok": True, "post": po, "caption_preview": render_caption(po, po.get("page") or db.next_page(), cfg)})


def queue(db: DB) -> list:
    q = [p for p in db.posts if p["status"] in ("approved", "scheduled")]
    far = dt.datetime.max.replace(tzinfo=dt.timezone.utc)
    return sorted(q, key=lambda p: (parse_ts(p.get("scheduled_at")) or far, p["id"]))


def slot_after(anchor: dt.datetime | None, cfg: dict) -> dt.datetime:
    """Next cadence slot after `anchor` (or the soonest slot if None), never < now+1h."""
    z, t = tz(cfg), now(cfg)
    hh, mm = (int(x) for x in str(cfg.get("post_time", "20:00")).split(":"))
    day = (anchor.astimezone(z) + dt.timedelta(days=int(cfg.get("cadence_days", 3)))).date() if anchor else t.date()
    cand = dt.datetime.combine(day, dt.time(hh, mm), z)
    if cand < t + dt.timedelta(hours=1):
        cand = dt.datetime.combine(t.date(), dt.time(hh, mm), z)
        if cand < t + dt.timedelta(hours=1):
            cand += dt.timedelta(days=1)
    return cand


def next_free_slot(db: DB, cfg: dict, exclude: str | None = None) -> dt.datetime:
    times = [parse_ts(p.get("scheduled_at")) for p in queue(db) if p["id"] != exclude and p.get("scheduled_at")]
    lp = db.last_published_at()
    anchors = [x for x in times + [lp] if x]
    return slot_after(max(anchors) if anchors else None, cfg)


def fmt(d: dt.datetime | str | None, cfg: dict) -> str:
    d = parse_ts(d) if isinstance(d, str) else d
    if not d:
        return "（未定）"
    d = d.astimezone(tz(cfg))
    return f"{d:%m/%d}({'月火水木金土日'[d.weekday()]}) {d:%H:%M}"


def cmd_status(a, h, cfg):
    db = DB(h)
    published = sorted([p for p in db.posts if p["status"] == "published"],
                       key=lambda p: (p.get("page") or 0, p.get("published_at") or ""))
    counted = [p for p in db.posts if p["status"] in ("published", "approved", "scheduled")
               and p.get("category") in CATEGORIES]
    total = len(counted) or 1
    targets = cfg.get("category_targets", DEFAULT_CONFIG["category_targets"])
    lines = [f"Unwritten Days — {h}", f"次のPAGE: {db.next_page():03d}", "",
             "■ カテゴリ比率（公開済み＋予約、目標との差）"]
    gaps = {}
    for k, label in CATEGORIES.items():
        n = sum(1 for p in counted if p["category"] == k)
        pct = 100 * n / total
        gaps[k] = targets.get(k, 0) - pct
        lines.append(f"  {k:8} {label}: {n}件 {pct:4.0f}% / 目標 {targets.get(k, 0)}% ({gaps[k]:+.0f})")
    unknown = sum(1 for p in published if p.get("category") not in CATEGORIES)
    if unknown:
        lines.append(f"  ※カテゴリ未分類の公開済み投稿: {unknown}件（update-post で分類すると比率が正確になる）")
    if counted:
        lines.append(f"  → 不足気味: {max(gaps, key=gaps.get)}")
    lines += ["", "■ 直近のPAGE（物語の流れ）"]
    for p in published[-a.recent:]:
        first = (p.get("body") or p.get("caption") or "").strip().splitlines()[:1]
        lines.append(f"  PAGE {p.get('page') or 0:03d} [{p.get('view') or '?'}/{p.get('category') or '?'}] "
                     f"{p.get('title') or ''} — {first[0][:40] if first else ''}")
    lp = db.last_published_at()
    lines += ["", f"■ 投稿スケジュール（{cfg.get('cadence_days', 3)}日ごと {cfg.get('post_time')}）"
                  f"  最終投稿: {fmt(lp, cfg) if lp else 'なし'}"]
    q = queue(db)
    for i, p in enumerate(q):
        flag = "" if not publish_blockers(db, p) else "  ⚠ " + " / ".join(publish_blockers(db, p))
        lines.append(f"  {fmt(p.get('scheduled_at'), cfg)}  PAGE {db.next_page() + i:03d}  {p['id']} "
                     f"[{p['view']}/{p['category']}] {p['title']}{' 📌' if p.get('pinned') else ''}{flag}")
    lines.append(f"  {fmt(next_free_slot(db, cfg), cfg)}  ← 次の空き枠")
    drafts = [p for p in db.posts if p["status"] == "draft"]
    lines += ["", f"■ 下書き: {len(drafts)}件"] + [f"  {p['id']} [{p['view']}/{p['category']}] {p['title']}"
                                                  for p in drafts]
    pend = [ph for ph in db.photos if ph["permission"] == "pending"]
    lines += ["", f"■ 公開許可待ちの写真: {len(pend)}件"] + [
        f"  {ph['id']} [{ph['source']}] {ph.get('description', '')[:40]}" for ph in pend]
    unused = [ph for ph in db.photos if not ph["post_ids"] and ph["permission"] != "denied"]
    lines += ["", f"■ まだ使っていない写真: {len(unused)}件"] + [
        f"  {ph['id']} [{ph['source']}] {ph.get('description', '')[:40]}" for ph in unused[:10]]
    print("\n".join(lines))


def cmd_draft(a, h, cfg):
    db = DB(h)
    ids = [i.strip() for i in a.photo_ids.split(",") if i.strip()]
    photos = [db.photo(i) for i in ids]
    view = (a.view or photos[0]["source"]).upper()
    if view not in VIEWS:
        die("view（HER/MY/OUR）を指定してください")
    post = {
        "id": db.next_id("POST", db.posts),
        "status": "draft",
        "photo_ids": ids,
        "view": view,
        "category": a.category,
        "title": a.title,
        "body": a.body,
        "music": a.music or "",
        "music_reason": a.music_reason or "",
        "hashtags": [t.strip() for t in (a.hashtags or "").split(",") if t.strip()],
        "timing_note": a.timing_note or "",
        "scheduled_at": parse_when(a.schedule, cfg).isoformat() if a.schedule else None,
        "related_pages": [int(x) for x in (a.related_pages or "").split(",") if x.strip()],
        "note": a.note or "",
        "page": None,
        "created_at": now(cfg).isoformat(),
    }
    db.posts.append(post)
    for ph in photos:
        ph["post_ids"] = sorted(set(ph["post_ids"]) | {post["id"]})
        if ph["publish_status"] == "private":
            ph["publish_status"] = "draft"
        if a.category and not ph.get("category"):
            ph["category"] = a.category
    db.save()
    slot = parse_ts(post["scheduled_at"]) or next_free_slot(db, cfg)
    out({"ok": True, "post": post, "predicted_page": db.next_page() + len(queue(db)),
         "proposed_slot": slot.isoformat(), "proposed_slot_label": fmt(slot, cfg),
         "caption_preview": render_caption(post, db.next_page() + len(queue(db)), cfg),
         "blockers": publish_blockers(db, post)})


def cmd_update_post(a, h, cfg):
    db = DB(h)
    po = db.post(a.id)
    for field in ("title", "body", "music", "music_reason", "timing_note", "note", "category"):
        v = getattr(a, field)
        if v is not None:
            po[field] = v
    if a.view:
        po["view"] = a.view.upper()
    if a.hashtags is not None:
        po["hashtags"] = [t.strip() for t in a.hashtags.split(",") if t.strip()]
    if a.schedule is not None:
        po["scheduled_at"] = None if a.schedule in ("", "none") else parse_when(a.schedule, cfg).isoformat()
        po["pinned"] = bool(po["scheduled_at"])
        if po["status"] in ("approved", "scheduled") and not po["scheduled_at"]:
            po["scheduled_at"], po["pinned"] = next_free_slot(db, cfg, exclude=po["id"]).isoformat(), False
    if a.discard:
        po["status"] = "discarded"
        for ph in db.photos:
            if po["id"] in ph["post_ids"]:
                ph["post_ids"].remove(po["id"])
                if not ph["post_ids"] and ph["publish_status"] == "draft":
                    ph["publish_status"] = "private"
    db.save()
    out({"ok": True, "post": po, "caption_preview": render_caption(po, po.get("page") or db.next_page(), cfg)})


def cmd_approve(a, h, cfg):
    db = DB(h)
    po = db.post(a.id)
    if po["status"] not in ("draft", "approved", "scheduled", "failed"):
        die(f"{po['id']} は {po['status']} のため承認できません")
    blockers = publish_blockers(db, po)
    if blockers:
        die("承認できません: " + " / ".join(blockers))
    if a.schedule:
        po["scheduled_at"], po["pinned"] = parse_when(a.schedule, cfg).isoformat(), True
    elif po.get("scheduled_at"):
        po["pinned"] = True
    else:
        po["scheduled_at"], po["pinned"] = next_free_slot(db, cfg, exclude=po["id"]).isoformat(), False
    po["status"] = "scheduled"
    po["approved_at"] = now(cfg).isoformat()
    for pid in po["photo_ids"]:
        db.photo(pid)["publish_status"] = "scheduled"
    db.save()
    q = queue(db)
    page = db.next_page() + [x["id"] for x in q].index(po["id"])
    out({"ok": True, "post": po, "slot_label": fmt(po["scheduled_at"], cfg), "predicted_page": page})


def do_publish(db: DB, h: Path, cfg: dict, po: dict, image_urls: list[str] | None, dry: bool) -> dict:
    blockers = publish_blockers(db, po)
    if blockers:
        raise RuntimeError("投稿できません: " + " / ".join(blockers))
    if po["status"] not in ("approved", "scheduled"):
        raise RuntimeError(f"{po['id']} は未承認です（status={po['status']}）。approve してから publish")
    page = db.next_page()
    caption = render_caption(po, page, cfg)
    files = [h / db.photo(pid)["public_file"] for pid in po["photo_ids"]]
    if dry:
        return {"dry_run": True, "page": page, "caption": caption, "files": [str(f) for f in files]}
    if image_urls:
        info = IG(cfg).publish(image_urls, caption)
    elif use_tunnel(cfg):
        with Tunnel(files) as urls:
            info = IG(cfg).publish(urls, caption)
    else:
        info = IG(cfg).publish([upload_image(f, cfg) for f in files], caption)
    ev = {"type": "published", "post_id": po["id"], "page": page, "caption": caption,
          "ig_media_id": info.get("id"), "permalink": info.get("permalink"),
          "published_at": info.get("timestamp") or now(cfg).isoformat()}
    db.write_event(f"published-{po['id']}", ev)
    db.apply_events()
    db.save()
    return {"page": page, "permalink": po["permalink"], "ig_media_id": po["ig_media_id"]}


def cmd_publish(a, h, cfg):
    db = DB(h)
    po = db.post(a.id)
    urls = [u.strip() for u in a.image_url.split(",")] if a.image_url else None
    try:
        res = do_publish(db, h, cfg, po, urls, a.dry_run)
    except Exception as e:
        if not a.dry_run:
            po["status"], po["last_error"] = "failed", str(e)
            db.save()
        die(str(e))
    out({"ok": True, **res})


def cmd_publish_due(a, h, cfg):
    db = DB(h)
    t = now(cfg)
    due = [p for p in queue(db) if p["status"] == "scheduled" and p.get("scheduled_at")
           and parse_ts(p["scheduled_at"]) <= t]
    lp = db.last_published_at()
    gap = dt.timedelta(hours=float(cfg.get("min_gap_hours", 48)))
    if due and not due[0].get("pinned") and lp and t - lp < gap:
        out({"ok": True, "now": t.isoformat(), "published": [], "waiting": due[0]["id"],
             "reason": f"前回の投稿から {cfg.get('min_gap_hours')} 時間経っていないため待機"})
        return
    results = []
    for po in due[:1]:
        try:
            results.append({"id": po["id"], "ok": True, **do_publish(db, h, cfg, po, None, a.dry_run)})
        except Exception as e:
            if not a.dry_run:
                po["status"], po["last_error"] = "failed", str(e)
                db.save()
            results.append({"id": po["id"], "ok": False, "error": str(e)})
    out({"ok": all(r["ok"] for r in results), "now": t.isoformat(), "published": results})
    if not all(r["ok"] for r in results):
        sys.exit(1)


def cmd_sync(a, h, cfg):
    """Import existing Instagram posts as history (status=published)."""
    db = DB(h)
    ig = IG(cfg)
    known = {p.get("ig_media_id") for p in db.posts}
    url, added = f"{ig.user}/media", []
    params = {"fields": "id,caption,media_type,permalink,timestamp", "limit": 50}
    while url:
        res = ig.call("GET", url, params)
        params = None
        for m in res.get("data", []):
            if m["id"] in known:
                continue
            db.write_event(f"imported-{m['id']}", {"type": "imported", "ig_media_id": m["id"],
                                                   "caption": m.get("caption"), "permalink": m.get("permalink"),
                                                   "timestamp": m.get("timestamp"),
                                                   "media_type": m.get("media_type")})
            added.append(f"IG-{m['id']}")
        url = res.get("paging", {}).get("next")
    db.apply_events()
    db.save()
    out({"ok": True, "imported": len(added), "ids": added, "next_page": db.next_page()})

def cmd_reorder(a, h, cfg):
    """Give the listed scheduled posts their slots in the order given."""
    db = DB(h)
    posts = [db.post(i) for i in a.ids]
    if any(p["status"] != "scheduled" for p in posts):
        die("並べ替えできるのは予約済み（scheduled）の投稿だけです")
    slots = sorted([(parse_ts(p["scheduled_at"]), p.get("pinned", False)) for p in posts], key=lambda x: x[0])
    for p, (t, pin) in zip(posts, slots):
        p["scheduled_at"], p["pinned"] = t.isoformat(), pin
    db.save()
    out({"ok": True, "order": [{"id": p["id"], "slot": fmt(p["scheduled_at"], cfg), "title": p["title"]}
                               for p in queue(db)]})


def cmd_reflow(a, h, cfg):
    """Re-pack unpinned scheduled posts into consecutive cadence slots."""
    db = DB(h)
    anchor = db.last_published_at()
    for p in queue(db):
        if p.get("pinned") and p.get("scheduled_at"):
            anchor = parse_ts(p["scheduled_at"])
            continue
        p["scheduled_at"] = slot_after(anchor, cfg).isoformat()
        p["status"], anchor = "scheduled", parse_ts(p["scheduled_at"])
    db.save()
    out({"ok": True, "order": [{"id": p["id"], "slot": fmt(p["scheduled_at"], cfg), "title": p["title"]}
                               for p in queue(db)]})


def cmd_slot_check(a, h, cfg):
    """Is the next cadence slot covered by a publishable post? (for reminders)"""
    db = DB(h)
    t = now(cfg)
    q = [p for p in queue(db) if p.get("scheduled_at")]
    lp = db.last_published_at()
    expected = slot_after(lp, cfg)
    res = {"now": t.isoformat(), "expected_slot": expected.isoformat(), "queued": len(q), "warn": False}
    if q:
        nxt = q[0]
        blockers = publish_blockers(db, nxt)
        res["next_post"] = {"id": nxt["id"], "slot": nxt["scheduled_at"], "title": nxt["title"]}
        hours = (parse_ts(nxt["scheduled_at"]) - t).total_seconds() / 3600
        if blockers and hours <= a.within_hours:
            res.update(warn=True, message=f"{fmt(nxt['scheduled_at'], cfg)} の投稿 {nxt['id']}「{nxt['title']}」"
                                          f"を投稿できません: {' / '.join(blockers)}")
        else:
            res["message"] = f"次の投稿: {fmt(nxt['scheduled_at'], cfg)} {nxt['id']}「{nxt['title']}」"
    else:
        hours = (expected - t).total_seconds() / 3600
        res["hours_left"] = round(hours, 1)
        if hours <= a.within_hours:
            res.update(warn=True, message=f"次の投稿枠 {fmt(expected, cfg)} に入る投稿がまだありません。"
                                          f"写真を送るか、下書きにOKを出してください。")
        else:
            res["message"] = f"次の投稿枠 {fmt(expected, cfg)}（まだ {hours:.0f} 時間あります）"
    out(res)


def data_git_root(h: Path) -> Path:
    root = git_root(h if h.exists() else h.parent)
    if not root:
        die(f"{h} は git リポジトリの中にありません")
    return root


def repo_slug(root: Path) -> str | None:
    if os.environ.get("GITHUB_REPOSITORY"):
        return os.environ["GITHUB_REPOSITORY"]
    url = git(["remote", "get-url", "origin"], root).stdout.strip()
    m = re.search(r"[:/]([^/:]+)/([^/]+?)(?:\.git)?/?$", url)
    return f"{m.group(1)}/{m.group(2)}" if m else None


def repo_visibility(root: Path) -> str:
    slug = repo_slug(root)
    if not slug or not shutil.which("gh"):
        return "unknown"
    r = subprocess.run(["gh", "api", f"repos/{slug}", "--jq", ".private"], capture_output=True, text=True)
    if r.returncode != 0:
        return "unknown"
    return "private" if r.stdout.strip() == "true" else "public"


def cmd_pull(a, h, cfg):
    root = data_git_root(h)
    f = git(["fetch", "origin", DATA_BRANCH], root)
    if f.returncode != 0:
        die(f"fetch 失敗: {f.stderr.strip()[:300]}")
    r = git(["rebase", "--autostash", f"origin/{DATA_BRANCH}"], root)
    if r.returncode != 0:
        git(["rebase", "--abort"], root)
        die(f"最新の取り込みに失敗: {r.stderr.strip()[:300]}")
    db = DB(h)
    db.save()
    out({"ok": True, "home": str(h), "head": git(["log", "-1", "--format=%h %s"], root).stdout.strip(),
         "next_page": db.next_page()})


def cmd_save(a, h, cfg):
    root = data_git_root(h)
    vis = repo_visibility(root)
    if vis == "public":
        die("リポジトリが公開(public)のため保存を中止しました。GitHub の Settings → General → "
            "Danger Zone → Change repository visibility → Private にしてから再実行してください。")
    if vis == "unknown" and os.environ.get("UD_ASSUME_PRIVATE") != "1":
        die("リポジトリが非公開か確認できないため保存を中止しました（gh が使えない環境なら、"
            "非公開を確認のうえ UD_ASSUME_PRIVATE=1 を付けて実行）。")
    rel = os.path.relpath(h, root)
    git(["add", "-f", "-A", "--", rel], root, check=True)
    if git(["diff", "--cached", "--quiet"], root).returncode == 0:
        out({"ok": True, "saved": False, "message": "変更なし"})
        return
    c = git(["commit", "-m", a.message or "Unwritten Days: ライブラリ更新"], root)
    if c.returncode != 0:
        die(f"commit 失敗: {c.stderr.strip()[:300]}")
    for i in range(4):
        git(["fetch", "origin", DATA_BRANCH], root)
        r = git(["rebase", f"origin/{DATA_BRANCH}"], root)
        if r.returncode != 0:
            git(["rebase", "--abort"], root)
            die(f"リモートの変更と衝突しました: {r.stderr.strip()[:300]}")
        p = git(["push", "origin", f"HEAD:{DATA_BRANCH}"], root)
        if p.returncode == 0:
            out({"ok": True, "saved": True, "branch": DATA_BRANCH,
                 "head": git(["log", "-1", "--format=%h %s"], root).stdout.strip()})
            return
        time.sleep(2 ** (i + 1))
    die(f"push に失敗しました: {p.stderr.strip()[:300]}")


def cmd_dispatch(a, h, cfg):
    """Run the GitHub Actions workflow now (publishes with the token stored in GitHub Secrets)."""
    root = data_git_root(h)
    slug = repo_slug(root)
    if not slug or not shutil.which("gh"):
        die("gh が使えないため Actions を起動できません")
    wf = cfg.get("workflow_file", "unwritten-days.yml")
    r = subprocess.run(["gh", "api", "-X", "POST", f"repos/{slug}/actions/workflows/{wf}/dispatches",
                        "-f", f"ref={DATA_BRANCH}", "-f", f"inputs[command]={a.command}"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        die(f"Actions の起動に失敗: {(r.stderr or r.stdout).strip()[:300]}")
    out({"ok": True, "dispatched": a.command, "runs": f"https://github.com/{slug}/actions/workflows/{wf}"})


def cmd_refresh_token(a, h, cfg):
    """Extend an Instagram-Login long-lived token (60 days). Never prints the token."""
    tok = os.environ.get("IG_ACCESS_TOKEN")
    if not tok:
        die("IG_ACCESS_TOKEN がありません")
    if graph_host(cfg) != "graph.instagram.com":
        out({"ok": True, "skipped": "Unified Login（graph.facebook.com）のトークンは対象外。期限は設定次第（無期限なら更新不要）"})
        return
    url = ("https://graph.instagram.com/refresh_access_token?"
           + urllib.parse.urlencode({"grant_type": "ig_refresh_token", "access_token": tok}))
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            res = json.loads(r.read())
    except urllib.error.HTTPError as e:
        die(f"トークン延長に失敗: HTTP {e.code} {e.read().decode(errors='replace')[:300]}")
    new = res.get("access_token") or ""
    if os.environ.get("GITHUB_ACTIONS") and new:
        print(f"::add-mask::{new}")
    days = round(int(res.get("expires_in", 0)) / 86400, 1)
    updated = False
    if new and new != tok:
        pat, slug = os.environ.get("UD_SECRETS_PAT"), os.environ.get("GITHUB_REPOSITORY")
        if not (pat and slug and shutil.which("gh")):
            die(f"新しいトークンが発行されましたが保存できません（有効 {days} 日）。"
                "Secrets に UD_SECRETS_PAT を設定するか、IG_ACCESS_TOKEN を手動で更新してください。")
        r = subprocess.run(["gh", "secret", "set", "IG_ACCESS_TOKEN", "--repo", slug], input=new, text=True,
                           capture_output=True, env={**os.environ, "GH_TOKEN": pat})
        if r.returncode != 0:
            die(f"Secrets の更新に失敗: {r.stderr.strip()[:300]}")
        updated = True
    out({"ok": True, "expires_in_days": days, "secret_updated": updated})


def cmd_doctor(a, h, cfg):
    checks = {"home": str(h), "home_exists": h.exists()}
    try:
        import PIL
        checks["pillow"] = PIL.__version__
    except ImportError:
        checks["pillow"] = "MISSING → pip install pillow"
    checks["IG_ACCESS_TOKEN"] = "env" if os.environ.get("IG_ACCESS_TOKEN") else \
        "未設定（クラウドではネットワークシークレットとして proxy が注入する想定）"
    checks["ig_host"] = graph_host(cfg)
    checks["ig_user"] = os.environ.get("IG_USER_ID") or cfg.get("ig_user_id") or "自動検出"
    checks["uploader"] = "upload_command" if cfg.get("upload_command") else cfg.get("image_host")
    checks["IMGBB_API_KEY"] = "set" if os.environ.get("IMGBB_API_KEY") else "なし（Cloudflare 一時トンネルを使う）"
    root = git_root(h if h.exists() else h.parent)
    if root:
        r = subprocess.run(["git", "-C", str(root), "check-ignore", "-q", str(h / "db.json")])
        checks["git_repo"] = str(root)
        checks["library_gitignored"] = r.returncode == 0
        checks["repo_visibility"] = repo_visibility(root)
        checks["save_allowed"] = checks["repo_visibility"] == "private" or os.environ.get("UD_ASSUME_PRIVATE") == "1"
    if a.ping:
        try:
            checks["instagram"] = IG(cfg).whoami()
        except Exception as e:
            checks["instagram"] = f"ERROR: {e}"
    out(checks)


# ---------------------------------------------------------------- cli

def main() -> None:
    ap = argparse.ArgumentParser(prog="ud.py", description="Unwritten Days photo library & Instagram publisher")
    sp = ap.add_subparsers(dest="cmd", required=True)

    sp.add_parser("init", help="ライブラリと config.json を作る")

    p = sp.add_parser("ingest", help="写真を取り込む（EXIF確認・GPS除去済み公開用JPEGを作成）")
    p.add_argument("path")
    p.add_argument("--source", required=True, choices=[*VIEWS, "UNKNOWN", "her", "my", "our", "unknown"])
    p.add_argument("--received", help="受信日時（既定: 今）")
    p.add_argument("--description")
    p.add_argument("--episode")
    p.add_argument("--category", choices=list(CATEGORIES))
    p.add_argument("--tags", help="カンマ区切り")
    p.add_argument("--people", choices=["yes", "no", "unknown"], default="unknown")
    p.add_argument("--taken", help="撮影日時（EXIFが無い/違うとき。本人の言葉から）")
    p.add_argument("--note", help="本人が写真に添えた言葉（そのまま）")

    p = sp.add_parser("update-photo", help="写真のメタデータ・許可・比率を更新")
    p.add_argument("id")
    p.add_argument("--source", choices=[*VIEWS, "her", "my", "our"])
    p.add_argument("--description")
    p.add_argument("--episode")
    p.add_argument("--category", choices=list(CATEGORIES))
    p.add_argument("--tags")
    p.add_argument("--people", choices=["yes", "no", "unknown"])
    p.add_argument("--permission", choices=PERMISSIONS)
    p.add_argument("--note")
    p.add_argument("--taken")
    p.add_argument("--add-page", type=int)
    p.add_argument("--refit", choices=["auto", "crop", "pad"])

    p = sp.add_parser("search", help="写真を検索")
    p.add_argument("query", nargs="?")
    p.add_argument("--source", choices=[*VIEWS, "her", "my", "our"])
    p.add_argument("--permission", choices=PERMISSIONS)
    p.add_argument("--status", choices=["private", "draft", "scheduled", "published"])
    p.add_argument("--category", choices=list(CATEGORIES))

    p = sp.add_parser("show", help="写真(IMG-)または投稿(POST-)を表示")
    p.add_argument("id")

    p = sp.add_parser("status", help="比率・直近PAGE・キュー・許可待ちを表示（テキスト）")
    p.add_argument("--recent", type=int, default=6)

    p = sp.add_parser("draft", help="投稿の下書きを作る")
    p.add_argument("photo_ids", help="IMG-0001 または IMG-0001,IMG-0002（カルーセル）")
    p.add_argument("--title", required=True)
    p.add_argument("--body", required=True)
    p.add_argument("--category", required=True, choices=list(CATEGORIES))
    p.add_argument("--view", choices=[*VIEWS, "her", "my", "our"])
    p.add_argument("--music")
    p.add_argument("--music-reason")
    p.add_argument("--hashtags")
    p.add_argument("--timing-note")
    p.add_argument("--schedule", help="予約日時 ISO（例 2026-12-08T20:30）")
    p.add_argument("--related-pages", help="関連PAGE番号 カンマ区切り")
    p.add_argument("--note")

    p = sp.add_parser("update-post", help="下書きを修正")
    p.add_argument("id")
    for f in ("title", "body", "music", "music-reason", "timing-note", "note", "hashtags", "schedule"):
        p.add_argument(f"--{f}")
    p.add_argument("--category", choices=list(CATEGORIES))
    p.add_argument("--view", choices=[*VIEWS, "her", "my", "our"])
    p.add_argument("--discard", action="store_true")

    p = sp.add_parser("approve", help="本人OK後に承認（予約日時があれば scheduled）")
    p.add_argument("id")
    p.add_argument("--schedule")

    p = sp.add_parser("publish", help="承認済み投稿を今すぐInstagramに投稿")
    p.add_argument("id")
    p.add_argument("--image-url", help="公開済みの画像URL（カンマ区切り）。指定時はアップロードしない")
    p.add_argument("--dry-run", action="store_true")

    p = sp.add_parser("publish-due", help="予約時刻を過ぎた投稿をまとめて投稿（cron用）")
    p.add_argument("--dry-run", action="store_true")

    sp.add_parser("sync", help="既存のInstagram投稿を履歴として取り込む")

    p = sp.add_parser("reorder", help="予約済み投稿の枠を指定順に入れ替える")
    p.add_argument("ids", nargs="+")
    sp.add_parser("reflow", help="固定(📌)以外の予約を3日ごとの枠に詰め直す")
    p = sp.add_parser("slot-check", help="次の投稿枠が埋まっているか（リマインド用）")
    p.add_argument("--within-hours", type=float, default=36)

    sp.add_parser("pull", help="main の最新ライブラリ（Actionsの投稿記録を含む）を取り込む")
    p = sp.add_parser("save", help="ライブラリを main にコミット・push（非公開リポジトリのみ）")
    p.add_argument("-m", "--message")
    p = sp.add_parser("dispatch", help="GitHub Actions を今すぐ実行")
    p.add_argument("command", nargs="?", default="publish-due",
                   choices=["publish-due", "sync", "doctor", "refresh-token", "selftest"])
    sp.add_parser("refresh-token", help="Instagramトークンを延長（Actions用）")
    sp.add_parser("selftest", help="画像の一時置き場とInstagram接続を確認")

    p = sp.add_parser("doctor", help="設定チェック")
    p.add_argument("--ping", action="store_true", help="Instagram APIに接続確認")

    a = ap.parse_args()
    h = home()
    cfg = load_config(h)
    if a.cmd not in ("init", "doctor", "pull", "save", "dispatch", "refresh-token", "selftest") \
            and not (h / "db.json").exists():
        h.mkdir(parents=True, exist_ok=True)
        DB(h).save()
    globals()["cmd_" + a.cmd.replace("-", "_")](a, h, cfg)


if __name__ == "__main__":
    main()
