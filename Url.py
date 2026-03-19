from __future__ import annotations

import argparse
import csv
import datetime as dt
import time
from dataclasses import dataclass
from typing import Iterable, Iterator, Optional, Tuple
from urllib.parse import unquote

import requests

CDX_API = "https://web.archive.org/cdx/search/cdx"
WAYBACK_PREFIX = "https://web.archive.org/web"
WAYBACK_QUERY_PREFIX = "https://web.archive.org/web/*/"


def _fix_missing_slash_scheme(url: str) -> str:
    """
    Fix common Wayback-embedded URL forms:
    - http:/twitter.com/...  -> http://twitter.com/...
    - https:/twitter.com/... -> https://twitter.com/...
    """
    s = url.strip()
    if s.startswith("http:/") and not s.startswith("http://"):
        return "http://" + s[len("http:/") :]
    if s.startswith("https:/") and not s.startswith("https://"):
        return "https://" + s[len("https:/") :]
    return s


@dataclass(frozen=True)
class CdxRecord:
    timestamp: str
    original: str
    mimetype: str
    statuscode: str
    digest: str
    length: str

    @property
    def wayback_url(self) -> str:
        return f"{WAYBACK_PREFIX}/{self.timestamp}/{self.original}"

    @property
    def iso_utc(self) -> str:
        # CDX timestamp format: YYYYMMDDhhmmss (UTC)
        t = dt.datetime.strptime(self.timestamp, "%Y%m%d%H%M%S").replace(tzinfo=dt.timezone.utc)
        return t.isoformat().replace("+00:00", "Z")


def normalize_target_url(value: str) -> str:
    """
    Accept either:
    - target prefix URL: https://twitter.com/PansyOmoto/*
    - Wayback query page: https://web.archive.org/web/*/https://twitter.com/PansyOmoto/*
    - a specific capture: https://web.archive.org/web/20240507054548/https://twitter.com/PansyOmoto/status/...
      (we strip to the embedded original URL, then keep it exact)
    """
    s = value.strip()
    if s.startswith(WAYBACK_QUERY_PREFIX):
        s = unquote(s[len(WAYBACK_QUERY_PREFIX) :])
        return _fix_missing_slash_scheme(s)

    if s.startswith(WAYBACK_PREFIX + "/"):
        # /web/<timestamp-or-*>/<original>
        rest = s[len(WAYBACK_PREFIX) + 1 :]
        slash = rest.find("/")
        if slash != -1:
            embedded = rest[slash + 1 :]
            if embedded.startswith("http://") or embedded.startswith("https://"):
                return unquote(embedded)
            if embedded.startswith("http:/") or embedded.startswith("https:/"):
                return _fix_missing_slash_scheme(unquote(embedded))

    return s


def _cdx_params(
    target: str,
    *,
    limit: int,
    collapse: Optional[str],
    filter_status_200: bool,
    filter_mimetype: Optional[str],
    show_resume_key: bool,
    resume_key: Optional[str],
) -> dict:
    params: dict = {
        "url": target,
        "output": "json",
        # NOTE: resumeKey pagination is reliable only if "urlkey" is included.
        # Ref: https://archive.org/developers/wayback-cdx-server.html
        "fl": "urlkey,timestamp,original,mimetype,statuscode,digest,length",
        "limit": str(limit),
    }

    filters: list[str] = []
    if filter_status_200:
        filters.append("statuscode:200")
    if filter_mimetype:
        filters.append(f"mimetype:{filter_mimetype}")
    if filters:
        params["filter"] = filters

    if collapse:
        params["collapse"] = collapse

    if show_resume_key:
        params["showResumeKey"] = "true"
    if resume_key:
        params["resumeKey"] = resume_key

    return params


def _extract_resume_key(rows: list) -> Tuple[list, Optional[str]]:
    """
    CDX JSON output with showResumeKey=true may append one of:
    - a string resumeKey
    - a dict {"resumeKey": "..."}
    - a list ["resumeKey", "..."]
    Return (rows_without_marker, resume_key).
    """
    if not rows:
        return rows, None

    tail = rows[-1]
    if isinstance(tail, str):
        return rows[:-1], tail
    if isinstance(tail, dict) and "resumeKey" in tail:
        return rows[:-1], str(tail["resumeKey"])
    if isinstance(tail, list) and len(tail) == 2 and str(tail[0]).lower() == "resumekey":
        return rows[:-1], str(tail[1])
    # Some deployments return resumeKey as a single-item list: ["<resumeKey>"]
    if isinstance(tail, list) and len(tail) == 1 and isinstance(tail[0], str):
        return rows[:-1], tail[0]

    return rows, None


def fetch_all_cdx(
    session: requests.Session,
    target: str,
    *,
    limit_per_page: int = 50000,
    collapse: Optional[str] = None,
    filter_status_200: bool = True,
    filter_mimetype: Optional[str] = None,
    timeout_s: int = 60,
    sleep_s: float = 1.0,
    max_retries: int = 5,
) -> Iterator[CdxRecord]:
    """
    Fetch *all* CDX records by using showResumeKey/resumeKey pagination.
    """
    resume_key: Optional[str] = None
    header_seen = False

    while True:
        params = _cdx_params(
            target,
            limit=limit_per_page,
            collapse=collapse,
            filter_status_200=filter_status_200,
            filter_mimetype=filter_mimetype,
            show_resume_key=True,
            resume_key=resume_key,
        )

        last_exc: Optional[BaseException] = None
        for attempt in range(max_retries):
            try:
                resp = session.get(CDX_API, params=params, timeout=timeout_s)
                resp.raise_for_status()
                payload = resp.json()
                break
            except Exception as e:  # noqa: BLE001 - retry for network / transient JSON errors
                last_exc = e
                backoff = min(20.0, sleep_s * (2**attempt))
                time.sleep(backoff)
        else:
            raise RuntimeError(f"CDX 请求失败（重试 {max_retries} 次仍失败）: {last_exc}") from last_exc

        # payload is either:
        # - [header, row1, row2, ..., rowN, resumeKey] when showResumeKey=true and output=json
        # - [header] (no rows) when empty
        if not payload or len(payload) <= 1:
            return

        maybe_header = payload[0]
        rows = payload[1:]

        rows, next_resume_key = _extract_resume_key(rows)

        if not header_seen:
            header_seen = True
            # If API format changes, at least validate "timestamp" & "original" exist.
            if not (isinstance(maybe_header, list) and "timestamp" in maybe_header and "original" in maybe_header):
                raise RuntimeError(f"CDX 返回格式异常，header={maybe_header!r}")

        for row in rows:
            # With urlkey included, typical row length is 7:
            # [urlkey, timestamp, original, mimetype, statuscode, digest, length]
            if not isinstance(row, list) or len(row) < 7:
                continue
            yield CdxRecord(
                timestamp=row[1],
                original=row[2],
                mimetype=row[3],
                statuscode=row[4],
                digest=row[5],
                length=row[6],
            )

        if not next_resume_key:
            return

        resume_key = next_resume_key
        time.sleep(sleep_s)


def write_outputs(
    records: Iterable[CdxRecord],
    *,
    csv_path: str,
    urls_path: str,
) -> int:
    count = 0
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f_csv, open(
        urls_path, "w", encoding="utf-8"
    ) as f_urls:
        writer = csv.writer(f_csv)
        writer.writerow(
            [
                "timestamp",
                "iso_utc",
                "original",
                "wayback_url",
                "mimetype",
                "statuscode",
                "digest",
                "length",
            ]
        )
        for r in records:
            writer.writerow(
                [
                    r.timestamp,
                    r.iso_utc,
                    r.original,
                    r.wayback_url,
                    r.mimetype,
                    r.statuscode,
                    r.digest,
                    r.length,
                ]
            )
            f_urls.write(r.wayback_url + "\n")
            count += 1
    return count


def build_target(username_or_url: str) -> str:
    s = normalize_target_url(username_or_url)
    if s.startswith("http://") or s.startswith("https://"):
        # If the user already provided a wildcard pattern, keep it as-is.
        # Example from Wayback query pages:
        #   http://twitter.com/lpotatocat*
        if "*" in s:
            return s
        if s.endswith("/*"):
            return s
        if s.endswith("/"):
            return s + "*"
        return s + "/*"
    return f"https://twitter.com/{s}/*"


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="从 Wayback CDX 拉取指定 Twitter/X 路径的所有归档记录，并输出原始URL/时间戳/真实Wayback链接。"
    )
    p.add_argument(
        "target",
        nargs="?",
        default="https://web.archive.org/web/*/https://twitter.com/PansyOmoto/*",
        help="用户名（如 PansyOmoto）、完整 URL 前缀（如 https://twitter.com/PansyOmoto/*），或 Wayback 查询页链接（如 https://web.archive.org/web/*/https://twitter.com/PansyOmoto/*）",
    )
    p.add_argument("--csv", default="wayback_all.csv", help="CSV 输出路径")
    p.add_argument("--urls", default="wayback_urls.txt", help="Wayback 链接列表输出路径")
    p.add_argument("--limit", type=int, default=50000, help="每页拉取数量（CDX 分页用）")
    p.add_argument(
        "--collapse",
        default=None,
        help="CDX collapse 规则（例如 urlkey 或 digest）。默认不去重，保留所有版本。",
    )
    p.add_argument(
        "--mimetype",
        default=None,
        help="可选：mimetype 过滤（例如 text/html）。默认不过滤。",
    )
    p.add_argument(
        "--only-status-200",
        action="store_true",
        help="只取 statuscode=200（默认不过滤状态码）。",
    )
    p.add_argument(
        "--no-status-200",
        action="store_true",
        help="兼容旧参数：等价于“不做 statuscode=200 过滤”。（默认已不过滤）",
    )
    p.add_argument("--sleep", type=float, default=1.0, help="分页之间 sleep 秒数，避免过快")
    p.add_argument("--timeout", type=int, default=60, help="单次请求超时秒数")
    return p.parse_args()


def main() -> None:
    args = parse_args()
    target = build_target(args.target)

    with requests.Session() as s:
        s.headers.update(
            {
                "User-Agent": "wayback-cdx-exporter/1.0 (+https://web.archive.org/)",
                "Accept": "application/json",
            }
        )
        records = fetch_all_cdx(
            s,
            target,
            limit_per_page=args.limit,
            collapse=args.collapse,
            filter_status_200=(args.only_status_200 and not args.no_status_200),
            filter_mimetype=args.mimetype,
            timeout_s=args.timeout,
            sleep_s=args.sleep,
        )
        count = write_outputs(records, csv_path=args.csv, urls_path=args.urls)

    if count <= 0:
        print("没有获取到归档记录")
        raise SystemExit(2)

    print(f"目标：{target}")
    print(f"共输出 {count} 条记录：")
    print(f"1. {args.csv}   （完整信息：timestamp / original / wayback_url / ...）")
    print(f"2. {args.urls}  （真实归档链接列表，每行一条）")


if __name__ == "__main__":
    main()