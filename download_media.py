from __future__ import annotations

import argparse
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator, Optional, Sequence, Set, Tuple
from urllib.parse import unquote, urlparse

import requests


WAYBACK_PREFIX = "https://web.archive.org/web/"

# Media hosts commonly used by Twitter/X
MEDIA_HOSTS = {
    "pbs.twimg.com",
    "video.twimg.com",
}

# Paths to exclude (avatars/banners/default profile images)
AVATAR_PATH_MARKERS = (
    "/profile_images/",
    "/profile_banners/",
    "/sticky/default_profile_images/",
    "/default_profile_images/",
)


@dataclass(frozen=True)
class Capture:
    timestamp: str
    original: str
    capture_url: str


def parse_capture_url(line: str) -> Optional[Capture]:
    s = line.strip()
    if not s:
        return None
    if not s.startswith(WAYBACK_PREFIX):
        return None

    rest = s[len(WAYBACK_PREFIX) :]
    # format: <timestamp>/<original>
    slash = rest.find("/")
    if slash == -1:
        return None
    ts = rest[:slash]
    original = rest[slash + 1 :]
    original = unquote(original)
    if not (len(ts) >= 6 and ts[:6].isdigit()):
        return None
    if original.startswith("http:/") and not original.startswith("http://"):
        original = "http://" + original[len("http:/") :]
    if original.startswith("https:/") and not original.startswith("https://"):
        original = "https://" + original[len("https:/") :]
    if not (original.startswith("http://") or original.startswith("https://")):
        return None
    return Capture(timestamp=ts, original=original, capture_url=s)


def iter_captures(path: Path) -> Iterator[Capture]:
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            cap = parse_capture_url(line)
            if cap:
                yield cap


def is_media_url(url: str) -> bool:
    try:
        u = urlparse(url)
    except Exception:
        return False
    if u.scheme not in {"http", "https"}:
        return False
    if u.netloc not in MEDIA_HOSTS:
        return False
    p = u.path.lower()
    if any(m in p for m in AVATAR_PATH_MARKERS):
        return False
    return True


_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)


def unwrap_wayback_url(url: str) -> Optional[Tuple[str, str]]:
    """
    If url is a Wayback capture URL:
      https://web.archive.org/web/<ts>.../<original>
    return (ts, original). Otherwise None.
    """
    if not url.startswith(WAYBACK_PREFIX):
        return None
    rest = url[len(WAYBACK_PREFIX) :]
    slash = rest.find("/")
    if slash == -1:
        return None
    ts = rest[:slash]
    original = unquote(rest[slash + 1 :])
    if not (len(ts) >= 6 and ts[:6].isdigit()):
        return None
    if original.startswith("http:/") and not original.startswith("http://"):
        original = "http://" + original[len("http:/") :]
    if original.startswith("https:/") and not original.startswith("https://"):
        original = "https://" + original[len("https:/") :]
    if not (original.startswith("http://") or original.startswith("https://")):
        return None
    return ts, original


def extract_media_refs_from_text(text: str, default_timestamp: str) -> Set[Tuple[str, str]]:
    """
    Returns set of (timestamp, original_media_url).
    Media URLs may appear as:
    - direct: https://pbs.twimg.com/media/...
    - wayback-wrapped: https://web.archive.org/web/<ts>/https://pbs.twimg.com/media/...
    """
    refs: Set[Tuple[str, str]] = set()
    for m in _URL_RE.finditer(text):
        u = m.group(0).rstrip(").,;]}")

        unwrapped = unwrap_wayback_url(u)
        if unwrapped:
            ts, orig = unwrapped
            if is_media_url(orig):
                refs.add((ts, orig))
            continue

        if is_media_url(u):
            refs.add((default_timestamp, u))

    return refs


def guess_extension(url: str, content_type: Optional[str]) -> str:
    path = urlparse(url).path
    ext = Path(path).suffix
    if ext and len(ext) <= 6:
        return ext
    if not content_type:
        return ""
    ct = content_type.split(";")[0].strip().lower()
    return {
        "image/jpeg": ".jpg",
        "image/jpg": ".jpg",
        "image/png": ".png",
        "image/gif": ".gif",
        "image/webp": ".webp",
        "video/mp4": ".mp4",
        "video/webm": ".webm",
    }.get(ct, "")


def wayback_raw_url(timestamp: str, original_url: str) -> str:
    # if_ tries to return the archived content directly (no rewrite wrapper)
    return f"{WAYBACK_PREFIX}{timestamp}if_/{original_url}"


def safe_filename(name: str) -> str:
    # Windows-safe
    name = re.sub(r"[\\/:*?\"<>|]+", "_", name)
    name = name.strip().strip(".")
    if not name:
        return "file"
    return name


def download_one(
    session: requests.Session,
    *,
    timestamp: str,
    media_url: str,
    out_dir: Path,
    timeout_s: int,
    retries: int,
    sleep_s: float,
) -> Optional[Path]:
    raw = wayback_raw_url(timestamp, media_url)
    u = urlparse(media_url)
    base = safe_filename(Path(u.path).name or "media")
    # ensure stable name even when query differs
    key = safe_filename(u.path.replace("/", "_").strip("_"))
    dest = out_dir / f"{key}"

    for attempt in range(retries + 1):
        try:
            with session.get(raw, stream=True, timeout=timeout_s, allow_redirects=True) as r:
                if r.status_code >= 400:
                    raise RuntimeError(f"HTTP {r.status_code}")
                ct = r.headers.get("Content-Type")
                ext = guess_extension(media_url, ct)
                final_path = dest.with_suffix(ext or dest.suffix or ".bin")
                final_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = final_path.with_suffix(final_path.suffix + ".part")
                with tmp.open("wb") as f:
                    for chunk in r.iter_content(chunk_size=1024 * 256):
                        if chunk:
                            f.write(chunk)
                tmp.replace(final_path)
                return final_path
        except Exception:
            if attempt >= retries:
                return None
            time.sleep(max(0.2, sleep_s) * (2**attempt))
    return None


def fetch_capture_text(session: requests.Session, capture_url: str, timeout_s: int) -> Optional[str]:
    try:
        r = session.get(capture_url, timeout=timeout_s)
        r.raise_for_status()
        # Some captures are JSON but served as text; just parse as text and regex URLs.
        return r.text
    except Exception:
        return None


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="批量从 Wayback 的 Twitter/X 归档页面提取媒体并下载（跳过头像/横幅）。")
    p.add_argument("--in", dest="in_path", default="wayback_urls.txt", help="输入：Wayback 链接列表 txt")
    p.add_argument("--out", dest="out_dir", default="downloads", help="输出目录")
    p.add_argument("--max", type=int, default=0, help="最多处理前 N 条（0 表示不限制）")
    p.add_argument("--workers", type=int, default=6, help="并发下载线程数")
    p.add_argument("--timeout", type=int, default=60, help="请求超时秒数")
    p.add_argument("--retries", type=int, default=3, help="下载失败重试次数")
    p.add_argument("--sleep", type=float, default=0.5, help="失败重试退避基准 sleep 秒数")
    p.add_argument("--dry-run", action="store_true", help="只解析/打印将要下载的媒体链接，不实际下载")
    p.add_argument("--save-manifest", default="manifest.jsonl", help="保存解析结果（每行一个 JSON）")
    return p.parse_args()


def main() -> None:
    args = parse_args()
    in_path = Path(args.in_path)
    out_dir = Path(args.out_dir)
    max_n = int(args.max)

    if not in_path.exists():
        raise SystemExit(f"输入文件不存在：{in_path}")

    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": "wayback-media-downloader/1.0 (+https://web.archive.org/)",
            "Accept": "*/*",
        }
    )

    seen_media: Set[str] = set()
    tasks: list[Tuple[str, str]] = []

    manifest_path = Path(args.save_manifest) if args.save_manifest else None
    manifest_f = manifest_path.open("w", encoding="utf-8") if manifest_path else None
    try:
        for i, cap in enumerate(iter_captures(in_path), start=1):
            if max_n and i > max_n:
                break
            text = fetch_capture_text(session, cap.capture_url, args.timeout)
            if not text:
                continue
            media_refs = extract_media_refs_from_text(text, cap.timestamp)
            if manifest_f:
                manifest_f.write(
                    json.dumps(
                        {
                            "capture_url": cap.capture_url,
                            "timestamp": cap.timestamp,
                            "original": cap.original,
                            "media_count": len(media_refs),
                            "media_urls": sorted({mu for _, mu in media_refs}),
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
            for ts, mu in media_refs:
                key = f"{ts}|{mu}"
                if key in seen_media:
                    continue
                seen_media.add(key)
                tasks.append((ts, mu))

        if args.dry_run:
            for ts, mu in tasks:
                print(wayback_raw_url(ts, mu))
            print(f"共发现 {len(tasks)} 个媒体文件（已排除头像/横幅）")
            return

        if not tasks:
            print("未发现可下载的媒体链接（已排除头像/横幅）。")
            return

        out_dir.mkdir(parents=True, exist_ok=True)
        ok = 0
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
            futs = [
                ex.submit(
                    download_one,
                    session,
                    timestamp=ts,
                    media_url=mu,
                    out_dir=out_dir,
                    timeout_s=args.timeout,
                    retries=args.retries,
                    sleep_s=args.sleep,
                )
                for ts, mu in tasks
            ]
            for fut in as_completed(futs):
                pth = fut.result()
                if pth:
                    ok += 1
        print(f"下载完成：成功 {ok} / {len(tasks)}（输出目录：{out_dir.resolve()}）")
    finally:
        if manifest_f:
            manifest_f.close()


if __name__ == "__main__":
    main()

