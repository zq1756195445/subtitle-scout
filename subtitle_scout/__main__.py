from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


VIDEO_EXTS = {".mkv", ".mp4", ".m4v", ".avi", ".mov"}
SUBTITLE_EXTS = {".ass", ".srt", ".ssa"}


@dataclass(frozen=True)
class Video:
    path: Path
    episode: int | None

    @property
    def expected_subtitle(self) -> Path:
        return self.path.with_suffix(".chs.ass")


@dataclass(frozen=True)
class Subtitle:
    path: Path
    season_episode: int | None
    total_episode: int | None
    language_score: int


@dataclass(frozen=True)
class SubhdCandidate:
    sid: str
    title: str
    languages: tuple[str, ...]
    url: str
    score: int


def load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def http_request(
    url: str,
    *,
    method: str = "GET",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    cookie_jar: Path | None = None,
) -> tuple[int, bytes, str]:
    # urllib is enough here, except SubHD benefits from cookie persistence.
    opener = urllib.request.build_opener()
    req_headers = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "text/html,application/xhtml+xml,application/json,*/*",
    }
    if headers:
        req_headers.update(headers)
    if cookie_jar and cookie_jar.exists():
        cookies = []
        for line in cookie_jar.read_text(encoding="utf-8").splitlines():
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 7:
                cookies.append(f"{parts[-2]}={parts[-1]}")
        if cookies:
            req_headers["Cookie"] = "; ".join(cookies)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with opener.open(req, timeout=30) as res:
            body = res.read()
            content_type = res.headers.get("content-type", "")
            return res.status, body, content_type
    except urllib.error.URLError as exc:
        if "CERTIFICATE_VERIFY_FAILED" not in str(exc):
            raise
        insecure_opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=ssl._create_unverified_context())
        )
        with insecure_opener.open(req, timeout=30) as res:
            body = res.read()
            content_type = res.headers.get("content-type", "")
            return res.status, body, content_type
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), exc.headers.get("content-type", "")


def curl_download(url: str, out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["curl", "-L", "-A", "Mozilla/5.0", url, "-o", str(out)],
        check=True,
    )


def parse_episode(name: str) -> int | None:
    patterns = [
        r"\bS\d{1,2}E(\d{1,3})\b",
        r"\b(?:EP|E)(\d{1,3})\b",
        r"\[(\d{1,3})\]",
        r"\bep\s*(\d{1,3})\b",
    ]
    for pattern in patterns:
        m = re.search(pattern, name, re.IGNORECASE)
        if m:
            return int(m.group(1))
    return None


def scan_videos(media_dir: Path) -> list[Video]:
    videos = []
    for path in sorted(media_dir.iterdir()):
        if path.is_file() and path.suffix.lower() in VIDEO_EXTS and not path.name.startswith("."):
            videos.append(Video(path=path, episode=parse_episode(path.name)))
    return videos


def language_score(path: Path) -> int:
    name = path.name.lower()
    score = 0
    if ".chs" in name or "简" in name or "zh-cn" in name:
        score += 8
    if ".cht" in name or "繁" in name or "zh-tw" in name:
        score += 4
    if "eng" in name or "english" in name or "英" in name:
        score -= 4
    if "jpn" in name or "japanese" in name or "日" in name:
        score -= 1
    return score


def parse_subtitle(path: Path) -> Subtitle:
    name = path.name
    season_episode = None
    total_episode = None

    m = re.search(r"S\d{1,2}E(\d{1,3})", name, re.IGNORECASE)
    if m:
        season_episode = int(m.group(1))
    m = re.search(r"S\d{1,2}\s*[-_. ]+(\d{1,3})", name, re.IGNORECASE)
    if m and season_episode is None:
        season_episode = int(m.group(1))
    m = re.search(r"\[(\d{1,3})\]", name)
    if m:
        total_episode = int(m.group(1))
    m = re.search(r"\((\d{1,3})\)", name)
    if m:
        total_episode = int(m.group(1))
    m = re.search(r"\]\[(\d{1,3})\]\[", name)
    if m and season_episode is None:
        season_episode = int(m.group(1))

    return Subtitle(
        path=path,
        season_episode=season_episode,
        total_episode=total_episode,
        language_score=language_score(path),
    )


def extract_archive(archive: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    if shutil.which("bsdtar") is None:
        raise RuntimeError("bsdtar not found; install libarchive/bsdtar or use macOS built-in bsdtar.")
    subprocess.run(["bsdtar", "-xf", str(archive), "-C", str(target)], check=True)


def iter_subtitles(root: Path) -> Iterable[Subtitle]:
    for path in root.rglob("*"):
        if path.is_file() and path.suffix.lower() in SUBTITLE_EXTS and not path.name.startswith("."):
            yield parse_subtitle(path)


def infer_total_offset(videos: list[Video], subtitles: list[Subtitle]) -> int | None:
    video_eps = sorted(v.episode for v in videos if v.episode is not None)
    total_eps = sorted(s.total_episode for s in subtitles if s.total_episode is not None)
    if not video_eps or not total_eps:
        return None
    # If videos are 1..N and subtitles are 60..87, offset is 59.
    return total_eps[0] - video_eps[0]


def build_match_plan(
    media_dir: Path,
    subtitle_roots: list[Path],
    *,
    total_offset: int | None,
    overwrite: bool,
) -> list[tuple[Video, Subtitle | None, str]]:
    videos = scan_videos(media_dir)
    subtitles: list[Subtitle] = []
    for root in subtitle_roots:
        subtitles.extend(iter_subtitles(root))

    if total_offset is None:
        total_offset = infer_total_offset(videos, subtitles)

    by_season: dict[int, list[Subtitle]] = {}
    by_total: dict[int, list[Subtitle]] = {}
    for sub in subtitles:
        if sub.season_episode is not None:
            by_season.setdefault(sub.season_episode, []).append(sub)
        if sub.total_episode is not None:
            by_total.setdefault(sub.total_episode, []).append(sub)

    plan = []
    for video in videos:
        if video.episode is None:
            plan.append((video, None, "video_episode_unknown"))
            continue
        if video.expected_subtitle.exists() and not overwrite:
            plan.append((video, None, "exists"))
            continue

        candidates = []
        candidates.extend(by_season.get(video.episode, []))
        if total_offset is not None:
            candidates.extend(by_total.get(video.episode + total_offset, []))
        # De-dupe while preserving useful candidates.
        unique = {c.path: c for c in candidates}
        candidates = sorted(unique.values(), key=lambda c: c.language_score, reverse=True)
        if candidates:
            plan.append((video, candidates[0], "ready"))
        else:
            plan.append((video, None, "missing_source"))
    return plan


def apply_plan(plan: list[tuple[Video, Subtitle | None, str]], *, dry_run: bool, overwrite: bool) -> None:
    for video, sub, status in plan:
        if status != "ready" or sub is None:
            continue
        dest = video.expected_subtitle
        if dest.exists() and not overwrite:
            continue
        print(f"COPY {sub.path.name} -> {dest.name}")
        if not dry_run:
            shutil.copy2(sub.path, dest)


def verify(media_dir: Path) -> int:
    videos = scan_videos(media_dir)
    missing = [v for v in videos if not v.expected_subtitle.exists()]
    subtitles = list(media_dir.glob("*.chs.ass"))
    print(f"{media_dir}")
    print(f"videos={len(videos)} chs.ass={len(subtitles)} missing={len(missing)}")
    for video in missing:
        print(f"missing: {video.path.name}")
    return 1 if missing else 0


def subhd_base_url() -> str:
    return os.environ.get("SUBTITLE_SCOUT_SUBHD_BASE_URL", "https://subhd.tv").rstrip("/")


def score_candidate(title: str, languages: tuple[str, ...]) -> int:
    prefer = os.environ.get("SUBTITLE_SCOUT_PREFER_KEYWORDS", "简体,简繁,官方字幕,字幕组,BD,BDRip").split(",")
    reject = os.environ.get("SUBTITLE_SCOUT_REJECT_KEYWORDS", "英法,英文,法语,Trix").split(",")
    score = 0
    hay = title + " " + " ".join(languages)
    for kw in prefer:
        if kw and kw in hay:
            score += 5
    for kw in reject:
        if kw and kw in hay:
            score -= 6
    if "简体" in languages:
        score += 10
    if "繁体" in languages:
        score += 4
    return score


def parse_subhd_candidates(html_text: str) -> list[SubhdCandidate]:
    blocks = re.split(r"<tr|<div class=\"col", html_text)
    candidates: dict[str, SubhdCandidate] = {}
    for m in re.finditer(r'href=[\'"]/a/([^\'"]+)[\'"][^>]*>(.*?)</a>', html_text, re.DOTALL):
        sid = m.group(1)
        title = re.sub(r"<[^>]+>", "", m.group(2))
        title = html.unescape(re.sub(r"\s+", " ", title)).strip()
        start = max(0, m.start() - 800)
        end = min(len(html_text), m.end() + 1200)
        context = html_text[start:end]
        languages = tuple(re.findall(r'<span class="p-1 fw-bold">([^<]+)</span>', context))
        if not title:
            continue
        url = f"{subhd_base_url()}/a/{sid}"
        candidates[sid] = SubhdCandidate(
            sid=sid,
            title=title,
            languages=languages,
            url=url,
            score=score_candidate(title, languages),
        )
    return sorted(candidates.values(), key=lambda c: c.score, reverse=True)


def subhd_search(query: str, *, limit: int) -> list[SubhdCandidate]:
    url = f"{subhd_base_url()}/search/{urllib.parse.quote(query)}"
    status, body, _ = http_request(url)
    if status >= 400:
        raise RuntimeError(f"SubHD search failed: HTTP {status}")
    text = body.decode("utf-8", errors="ignore")
    return parse_subhd_candidates(text)[:limit]


def subhd_download(sid: str, out_dir: Path, *, name: str | None = None) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    cookie = out_dir / ".subhd-cookies.txt"
    # Use curl here because SubHD sets a Cloudflare-adjacent cookie in the down page.
    down_page = out_dir / f".down-{sid}.html"
    subprocess.run(
        [
            "curl",
            "-s",
            "-L",
            "-c",
            str(cookie),
            "-b",
            str(cookie),
            "-A",
            "Mozilla/5.0",
            f"{subhd_base_url()}/down/{sid}",
            "-o",
            str(down_page),
        ],
        check=True,
    )
    api = subprocess.run(
        [
            "curl",
            "-s",
            "-L",
            "-b",
            str(cookie),
            "-c",
            str(cookie),
            "-A",
            "Mozilla/5.0",
            "-H",
            "Content-Type: application/json",
            "-H",
            f"Origin: {subhd_base_url()}",
            "-e",
            f"{subhd_base_url()}/down/{sid}",
            "--data",
            json.dumps({"sid": sid}),
            f"{subhd_base_url()}/api/sub/down",
        ],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    )
    data = json.loads(api.stdout)
    if not data.get("success") or not data.get("url"):
        raise RuntimeError(f"SubHD API refused download for {sid}: {data}")
    real_url = data["url"]
    ext = real_url.rsplit(".", 1)[-1].split("?", 1)[0]
    outfile = out_dir / f"{name or sid}.{ext}"
    curl_download(real_url, outfile)
    return outfile


def call_llm_for_choice(query: str, candidates: list[SubhdCandidate]) -> str | None:
    base = os.environ.get("SUBTITLE_SCOUT_LLM_BASE_URL", "").rstrip("/")
    model = os.environ.get("SUBTITLE_SCOUT_LLM_MODEL", "")
    key = os.environ.get("SUBTITLE_SCOUT_LLM_API_KEY", "")
    if not base or not model:
        return None
    prompt = {
        "query": query,
        "task": "Pick the best Chinese subtitle candidate. Prefer complete season packs, simplified Chinese, BD/WEB matching packs, and avoid English-only packs.",
        "candidates": [
            {"sid": c.sid, "title": c.title, "languages": c.languages, "score": c.score}
            for c in candidates[:10]
        ],
        "return": {"sid": "candidate sid only, or null"},
    }
    body = json.dumps(
        {
            "model": model,
            "messages": [
                {"role": "system", "content": "You select subtitle search candidates. Return strict JSON."},
                {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
            ],
            "response_format": {"type": "json_object"},
        }
    ).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    status, response, _ = http_request(f"{base}/chat/completions", method="POST", data=body, headers=headers)
    if status >= 400:
        print(f"LLM unavailable: HTTP {status}", file=sys.stderr)
        return None
    data = json.loads(response)
    content = data["choices"][0]["message"]["content"]
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError:
        return None
    sid = parsed.get("sid")
    return sid if isinstance(sid, str) else None


def command_apply(args: argparse.Namespace) -> int:
    media_dir = Path(args.media_dir).expanduser().resolve()
    with tempfile.TemporaryDirectory(prefix="subtitle-scout-") as tmp:
        extract_roots = []
        for archive_arg in args.archives:
            archive = Path(archive_arg).expanduser().resolve()
            target = Path(tmp) / archive.stem
            extract_archive(archive, target)
            extract_roots.append(target)
        plan = build_match_plan(
            media_dir,
            extract_roots,
            total_offset=args.total_offset,
            overwrite=args.overwrite,
        )
        print_plan(plan)
        apply_plan(plan, dry_run=args.dry_run, overwrite=args.overwrite)
    return verify(media_dir) if not args.dry_run else 0


def print_plan(plan: list[tuple[Video, Subtitle | None, str]]) -> None:
    for video, sub, status in plan:
        src = sub.path.name if sub else "-"
        print(f"{status:18} {video.path.name} <= {src}")


def command_complete(args: argparse.Namespace) -> int:
    media_dir = Path(args.media_dir).expanduser().resolve()
    work = media_dir / ".subtitle-scout"
    downloads = work / "downloads"
    extracted = work / "extracted"
    downloads.mkdir(parents=True, exist_ok=True)
    extracted.mkdir(parents=True, exist_ok=True)

    candidates = subhd_search(args.query, limit=args.search_limit)
    if not candidates:
        raise RuntimeError("No SubHD candidates found.")
    print("Candidates:")
    for candidate in candidates:
        print(f"{candidate.score:4} {candidate.sid:8} {candidate.title} {'/'.join(candidate.languages)}")

    sid = args.sid
    if not sid:
        sid = call_llm_for_choice(args.query, candidates)
    if not sid:
        sid = candidates[0].sid
    chosen = next((c for c in candidates if c.sid == sid), candidates[0])
    print(f"Chosen: {chosen.sid} {chosen.title}")

    archive = subhd_download(chosen.sid, downloads, name=chosen.sid)
    target = extracted / archive.stem
    if target.exists():
        shutil.rmtree(target)
    extract_archive(archive, target)
    plan = build_match_plan(
        media_dir,
        [target],
        total_offset=args.total_offset,
        overwrite=args.overwrite,
    )
    print_plan(plan)
    apply_plan(plan, dry_run=args.dry_run, overwrite=args.overwrite)
    return verify(media_dir) if not args.dry_run else 0


def main(argv: list[str] | None = None) -> int:
    load_env_file(Path.cwd() / ".env")
    parser = argparse.ArgumentParser(prog="subtitle-scout")
    sub = parser.add_subparsers(dest="command", required=True)

    verify_p = sub.add_parser("verify", help="check one subtitle beside each video")
    verify_p.add_argument("media_dir")

    search_p = sub.add_parser("subhd-search", help="search SubHD candidates")
    search_p.add_argument("query")
    search_p.add_argument("--limit", type=int, default=10)

    download_p = sub.add_parser("subhd-download", help="download one SubHD subtitle package by sid")
    download_p.add_argument("sid")
    download_p.add_argument("--out", default=".subtitle-scout/downloads")
    download_p.add_argument("--name")

    apply_p = sub.add_parser("apply", help="extract archives and copy matched subtitles beside videos")
    apply_p.add_argument("media_dir")
    apply_p.add_argument("archives", nargs="+")
    apply_p.add_argument("--total-offset", type=int)
    apply_p.add_argument("--overwrite", action="store_true")
    apply_p.add_argument("--dry-run", action="store_true")

    complete_p = sub.add_parser("complete", help="search, download, match, copy, and verify")
    complete_p.add_argument("media_dir")
    complete_p.add_argument("--query", required=True)
    complete_p.add_argument("--sid", help="force a SubHD /a/<sid> candidate")
    complete_p.add_argument("--search-limit", type=int, default=10)
    complete_p.add_argument("--total-offset", type=int)
    complete_p.add_argument("--overwrite", action="store_true")
    complete_p.add_argument("--dry-run", action="store_true")

    args = parser.parse_args(argv)
    try:
        if args.command == "verify":
            return verify(Path(args.media_dir).expanduser().resolve())
        if args.command == "subhd-search":
            for candidate in subhd_search(args.query, limit=args.limit):
                print(f"{candidate.score:4} {candidate.sid:8} {candidate.title} {'/'.join(candidate.languages)}")
            return 0
        if args.command == "subhd-download":
            path = subhd_download(args.sid, Path(args.out), name=args.name)
            print(path)
            return 0
        if args.command == "apply":
            return command_apply(args)
        if args.command == "complete":
            return command_complete(args)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
