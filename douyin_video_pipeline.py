from __future__ import annotations

import csv
import math
import re
import tempfile
import subprocess
import threading
import traceback
from dataclasses import dataclass, field
from datetime import datetime
from io import BytesIO
from pathlib import Path
from time import monotonic
from typing import Any, Callable
from urllib.parse import quote
from urllib.request import Request, urlopen

import cv2
import numpy as np
from PIL import Image
from playwright.sync_api import BrowserContext, Page, Playwright, sync_playwright
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

from project_config import (
    build_keyword_session_paths,
    get_config_float,
    get_config_int,
    get_edge_paths,
    get_project_path,
    make_session_timestamp,
)


EDGE_PATHS = get_edge_paths()
MAX_SINGLE_VIDEO_DURATION = get_config_int("DOUYIN_MAX_SINGLE_VIDEO_DURATION")
DEFAULT_SCROLL_ROUNDS = get_config_int("DOUYIN_SCROLL_ROUNDS")
MAX_CANDIDATES_FOR_SIMILARITY = get_config_int("DOUYIN_MAX_CANDIDATES_FOR_SIMILARITY")
MAX_DOWNLOAD_COUNT = get_config_int("DOUYIN_MAX_DOWNLOAD_COUNT")
MAX_DOWNLOADS_PER_AUTHOR = get_config_int("DOUYIN_MAX_DOWNLOADS_PER_AUTHOR")
MIN_CONTENT_SCORE = get_config_float("DOUYIN_MIN_CONTENT_SCORE")
NEGATIVE_CONTENT_FLOOR = get_config_float("DOUYIN_NEGATIVE_CONTENT_FLOOR")
MIN_PROBE_BYTES = get_config_int("DOUYIN_MIN_PROBE_BYTES", 4096)
MIN_VALID_VIDEO_BYTES = get_config_int("DOUYIN_MIN_VALID_VIDEO_BYTES", 10240)
READY_TIMEOUT_MS = get_config_int("DOUYIN_READY_TIMEOUT_MS", 180000)
MAX_CONTENT_OCR_CANDIDATES = get_config_int("DOUYIN_MAX_CONTENT_OCR_CANDIDATES", 12)
_RAPID_OCR_ENGINE: Any = None
_RAPID_OCR_INIT_ERROR: str | None = None
MAX_SPEECH_TEXT_ITEMS = 12
SPEECH_PATH_HINT_FRAGMENTS = (
    "subtitle",
    "caption",
    "speech",
    "transcript",
    "recognition",
    "recognize",
    "asr",
    "voice",
    "srt",
)


@dataclass
class CandidateVideo:
    aweme_id: str
    url: str
    title: str
    author: str
    likes: int
    duration_seconds: int
    thumbnail_url: str
    similarity: float = 0.0
    content_score: float = 0.0
    cover_score: float = 0.0
    visual_score: float = 0.0
    likes_score: float = 0.0
    final_score: float = 0.0
    play_url: str = ""
    play_urls: list[str] = field(default_factory=list)
    keyword_hits: list[str] = field(default_factory=list)
    alias_hits: list[str] = field(default_factory=list)
    context_hits: list[str] = field(default_factory=list)
    negative_hits: list[str] = field(default_factory=list)
    ocr_hits: list[str] = field(default_factory=list)
    ocr_texts: list[str] = field(default_factory=list)
    speech_hits: list[str] = field(default_factory=list)
    speech_texts: list[str] = field(default_factory=list)
    speech_sources: list[str] = field(default_factory=list)
    filter_reason: str = ""
    raw_aweme_json: dict[str, Any] | None = None


@dataclass
class KeywordProfile:
    exact_keywords: list[str]
    alias_keywords: list[str]
    context_keywords: list[str]
    negative_keywords: list[str]


@dataclass
class PipelineLogger:
    ui_sink: Callable[[str], None]
    log_path: Path
    metadata: dict[str, Any] = field(default_factory=dict)

    def __call__(self, text: str) -> None:
        self._write(text, level="INFO", echo=True)

    def debug(self, text: str, *, echo: bool = False) -> None:
        self._write(text, level="DEBUG", echo=echo)

    def error(self, text: str, *, echo: bool = True) -> None:
        self._write(text, level="ERROR", echo=echo)

    def exception(self, title: str, exc: Exception) -> None:
        self.error(f"{title}：{exc}")
        self._write(traceback.format_exc().rstrip(), level="TRACE", echo=False)

    def set_context(self, **kwargs: Any) -> None:
        for key, value in kwargs.items():
            if value is not None:
                self.metadata[key] = value

    def _write(self, text: str, *, level: str, echo: bool) -> None:
        normalized = str(text).rstrip()
        if not normalized:
            return
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self.log_path.open("a", encoding="utf-8") as file:
            for line in normalized.splitlines():
                visible_line = sanitize_runtime_log_line(line)
                file.write(f"[{timestamp}] [{level}] {visible_line}\n")
        if echo:
            self.ui_sink(normalized)


def sanitize_runtime_log_line(text: str) -> str:
    normalized = str(text or "")
    replacements = [
        ("PlaywrightContextManager", "运行组件"),
        ("playwright", "运行组件"),
        ("yt-dlp", "下载组件"),
        ("yt_dlp", "下载组件"),
        ("yt-dlp.exe", "下载组件"),
        ("cookies_count", "登录状态数量"),
        ("cookies", "登录状态"),
        ("cookie", "登录状态"),
        ("profile_dir", "浏览器数据目录"),
        ("profile_key", "浏览器数据标识"),
        ("profile", "浏览器数据"),
        ("Playwright", "运行组件"),
        ("persistent context", "浏览器会话"),
        ("context", "浏览器会话"),
        ("自动化 Edge", "浏览器"),
        ("msedge.exe", "浏览器"),
        ("msedge", "浏览器"),
        ("Edge", "浏览器"),
        ("ProcessSingleton", "浏览器占用"),
        ("TargetClosedError", "浏览器已关闭"),
        ("调试工件", "问题记录"),
        ("pipeline", "运行流程"),
        ("Traceback", "错误详情"),
        ("pip install", "安装依赖"),
        ("CMD", "命令行窗口"),
        ("cmd", "命令行窗口"),
    ]
    for source, target in replacements:
        normalized = normalized.replace(source, target)
    return normalized


@dataclass
class ActiveBrowserSession:
    playwright_manager: Any
    context: BrowserContext
    page: Page
    profile_dir: Path
    playwright: Playwright | None = None
    owner_thread_id: int = 0
    created_at: float = field(default_factory=monotonic)
    last_url: str = ""


@dataclass
class ActiveTaskState:
    keyword: str
    search_query: str
    reference_video_path: str
    run_id: str
    timestamp: str
    output_dir: Path
    log_dir: Path
    artifact_dir: Path
    last_search_url: str
    collected_urls: set[str] = field(default_factory=set)
    downloaded_urls: set[str] = field(default_factory=set)
    last_candidates: list[CandidateVideo] = field(default_factory=list)


_ACTIVE_BROWSER_SESSIONS: dict[str, ActiveBrowserSession] = {}
_ACTIVE_TASK_STATE: ActiveTaskState | None = None


def normalize_profile_key(profile_dir: Path) -> str:
    try:
        return str(profile_dir.resolve())
    except Exception:
        return str(profile_dir.absolute())


def get_current_thread_id() -> int:
    return threading.get_ident()


def is_session_owner_thread(session: ActiveBrowserSession) -> bool:
    return session.owner_thread_id == get_current_thread_id()


def find_edge() -> Path | None:
    for path in EDGE_PATHS:
        if path.exists():
            return path
    return None


def build_douyin_search_url(keyword: str) -> str:
    clean_keyword = normalize_search_query(keyword)
    if not clean_keyword:
        return "https://www.douyin.com/"
    return f"https://www.douyin.com/search/{quote(clean_keyword)}?type=video"


def normalize_search_query(value: str) -> str:
    text = str(value or "")
    text = re.sub(r"https?://\S+", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"复制此链接|打开\s*dou\s*音搜索|打开\s*抖音搜索|直接观看视频", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"[【】\[\]（）(){}<>《》“”\"'`]+", " ", text)
    text = re.sub(r"[,，、/\\|｜;；:：]+", " ", text)
    text = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9\s]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if not re.search(r"[\u4e00-\u9fffA-Za-z0-9]", text):
        return ""
    return text[:100].strip()


def derive_search_query_from_reference_video(reference_video_path: str | Path) -> str:
    path = Path(reference_video_path)
    stem = path.stem
    text = re.sub(r"[_\-【】\[\]()（）{}]+", " ", stem)
    text = re.sub(r"\b\d{8}[_\-]?\d{4,6}\b", " ", text)
    text = re.sub(r"\b(?:19|20)\d{6}\b", " ", text)
    text = re.sub(r"\b\d{10,}\b", " ", text)
    text = re.sub(r"https?://\S+", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\b(douyin|tiktok|video|download|original|copy)\b", " ", text, flags=re.IGNORECASE)
    for word in ("抖音", "下载", "无水印", "参考视频", "参考", "素材", "视频"):
        text = text.replace(word, " ")
    text = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9\s]+", " ", text)
    text = normalize_search_query(text)
    if not re.search(r"[\u4e00-\u9fffA-Za-z]", text):
        return ""
    return text[:80].strip()


def build_search_query(keyword: str | None = None, reference_video_path: str | None = None) -> str:
    raw_keyword = str(keyword or "")
    clean_keyword = normalize_search_query(raw_keyword)
    if clean_keyword:
        return clean_keyword

    clean_reference = str(reference_video_path or "").strip()
    if not clean_reference:
        if raw_keyword.strip():
            raise ValueError("关键词里没有可搜索的文字，请删除多余符号后补充关键词，或选择参考视频。")
        raise ValueError("请先输入关键词，或选择一段参考视频。")

    derived = derive_search_query_from_reference_video(clean_reference)
    if not derived:
        raise ValueError("仅提供参考视频时，需要能从文件名或视频内容中提取搜索词；当前未提取到，请补充关键词。")
    return derived


def open_douyin_in_edge(keyword: str) -> tuple[bool, str]:
    edge_path = find_edge()
    if edge_path is None:
        return False, "未找到 Edge 浏览器，请先确认 Edge 已安装。"

    clean_keyword = keyword.strip()
    url = build_douyin_search_url(clean_keyword)

    try:
        subprocess.Popen(
            [str(edge_path), url],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:
        return False, f"打开 Edge 失败：{exc}"

    if clean_keyword:
        return True, f"已用 Edge 打开抖音，并搜索关键词：{clean_keyword}"
    return True, "已用 Edge 打开抖音首页。"


def navigate_existing_browser_session(keyword: str, log: Callable[[str], None] | None = None) -> tuple[bool, str]:
    profile_dir = get_project_path("DOUYIN_EDGE_PROFILE_DIR", ".edge_profile_auto")
    sink = log or (lambda _text: None)
    session = get_reusable_browser_session(profile_dir, sink)
    if session is None:
        return False, "当前没有正在保留的自动化 Edge 会话。"

    target_url = build_douyin_search_url(keyword)
    try:
        session.page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
        try:
            session.page.bring_to_front()
        except Exception:
            pass
    except Exception as exc:
        return False, f"复用自动化 Edge 会话失败：{exc}"

    if keyword.strip():
        return True, f"已在现有自动化 Edge 窗口中切换到关键词搜索：{keyword.strip()}"
    return True, "已在现有自动化 Edge 窗口中切换到抖音首页。"


def close_browser_session(
    session: ActiveBrowserSession | None,
    log: Callable[[str], None] | None = None,
) -> bool:
    if session is None:
        return False
    if not is_session_owner_thread(session):
        if log is not None:
            write_debug(
                log,
                (
                    "跳过跨线程关闭自动化 Edge 会话："
                    f"owner_thread={session.owner_thread_id} current_thread={get_current_thread_id()}"
                ),
                echo=True,
            )
        return False

    _ACTIVE_BROWSER_SESSIONS.pop(normalize_profile_key(session.profile_dir), None)
    try:
        session.context.close()
    except Exception as exc:
        if log is not None:
            write_debug(log, f"关闭自动化 Edge 会话失败：{exc}", echo=False)
    stop_playwright_for_session(session, log)
    return True


def stop_playwright_for_session(
    session: ActiveBrowserSession,
    log: Callable[[str], None] | None = None,
) -> None:
    if session.playwright is not None:
        try:
            session.playwright.stop()
            return
        except Exception as exc:
            if log is not None:
                write_debug(log, f"停止 Playwright 失败：{exc}", echo=False)
    try:
        exit_method = getattr(session.playwright_manager, "__exit__", None)
        if callable(exit_method):
            exit_method(None, None, None)
            return
    except Exception as exc:
        if log is not None:
            write_debug(log, f"停止 Playwright 管理器失败：{exc}", echo=False)


def keep_browser_session_alive(session: ActiveBrowserSession, log: Callable[[str], None]) -> None:
    if not session.owner_thread_id:
        session.owner_thread_id = get_current_thread_id()
    session.last_url = safe_page_url(session.page) or session.last_url
    key = normalize_profile_key(session.profile_dir)
    _ACTIVE_BROWSER_SESSIONS[key] = session
    log("自动化 Edge 搜索页已在当前程序内保留，后续任务会优先复用。")
    write_debug(
        log,
        (
            "自动化 Edge 会话已登记："
            f"profile_key={key} owner_thread={session.owner_thread_id} url={session.last_url}"
        ),
        echo=False,
    )


def has_active_browser_session(profile_dir: Path | None = None) -> bool:
    if profile_dir is None:
        return bool(_ACTIVE_BROWSER_SESSIONS)
    return normalize_profile_key(profile_dir) in _ACTIVE_BROWSER_SESSIONS


def get_active_task_state() -> ActiveTaskState | None:
    return _ACTIVE_TASK_STATE


def is_same_active_task(
    state: ActiveTaskState | None,
    search_query: str,
    reference_video_path: str | None = None,
) -> bool:
    if state is None:
        return False
    if normalize_search_query(state.search_query).casefold() != normalize_search_query(search_query).casefold():
        return False
    clean_reference = str(reference_video_path or "").strip()
    previous_reference = str(state.reference_video_path or "").strip()
    return clean_reference == previous_reference


def update_active_task_state(
    *,
    keyword: str,
    search_query: str,
    reference_video_path: str,
    log: Callable[[str], None],
    session: ActiveBrowserSession,
    candidates: list[CandidateVideo],
    selected: list[CandidateVideo],
    previous_state: ActiveTaskState | None = None,
) -> ActiveTaskState:
    global _ACTIVE_TASK_STATE

    context = get_log_context(log)
    timestamp = str(context.get("session_timestamp") or make_session_timestamp())
    output_dir = Path(context.get("session_output_dir") or build_keyword_session_paths(search_query, timestamp)["output_dir"])
    log_dir = Path(context.get("session_log_dir") or build_keyword_session_paths(search_query, timestamp)["log_dir"])
    artifact_dir = Path(context.get("session_artifact_dir") or build_keyword_session_paths(search_query, timestamp)["artifact_dir"])

    candidate_map: dict[str, CandidateVideo] = {}
    if previous_state is not None:
        for item in previous_state.last_candidates:
            if item.aweme_id:
                candidate_map[item.aweme_id] = item
    for item in candidates:
        if item.aweme_id:
            candidate_map[item.aweme_id] = item

    collected_urls = set(previous_state.collected_urls if previous_state is not None else set())
    collected_urls.update(item.url for item in candidate_map.values() if item.url)
    downloaded_urls = set(previous_state.downloaded_urls if previous_state is not None else set())
    downloaded_urls.update(item.url for item in selected if item.url)

    state = ActiveTaskState(
        keyword=keyword,
        search_query=search_query,
        reference_video_path=reference_video_path,
        run_id=timestamp,
        timestamp=timestamp,
        output_dir=output_dir,
        log_dir=log_dir,
        artifact_dir=artifact_dir,
        last_search_url=safe_page_url(session.page) or build_douyin_search_url(search_query),
        collected_urls=collected_urls,
        downloaded_urls=downloaded_urls,
        last_candidates=list(candidate_map.values()),
    )
    _ACTIVE_TASK_STATE = state
    write_debug(
        log,
        (
            "已更新当前任务状态："
            f"search_query={search_query} timestamp={timestamp} "
            f"collected={len(collected_urls)} downloaded={len(downloaded_urls)}"
        ),
        echo=False,
    )
    return state


def close_active_browser_sessions(log: Callable[[str], None] | None = None, profile_dir: Path | None = None) -> int:
    global _ACTIVE_TASK_STATE
    if profile_dir is None:
        keys = list(_ACTIVE_BROWSER_SESSIONS.keys())
    else:
        key = normalize_profile_key(profile_dir)
        keys = [key] if key in _ACTIVE_BROWSER_SESSIONS else []

    closed = 0
    for key in keys:
        session = _ACTIVE_BROWSER_SESSIONS.get(key)
        if session is None:
            continue
        if log is not None:
            write_debug(
                log,
                (
                    "准备结束自动化 Edge 会话："
                    f"profile_key={key} owner_thread={session.owner_thread_id} "
                    f"current_thread={get_current_thread_id()}"
                ),
                echo=True,
            )
        if close_browser_session(session, log):
            closed += 1
    if closed > 0:
        _ACTIVE_TASK_STATE = None
    return closed


def force_close_browser_processes_for_profile(profile_dir: Path, log: Callable[[str], None] | None = None) -> int:
    log = log or (lambda _text: None)
    try:
        profile = str(profile_dir.resolve())
    except Exception:
        profile = str(profile_dir)
    escaped_profile = profile.replace("'", "''")
    command = (
        "$profile = '"
        + escaped_profile
        + "'; "
        "$count = 0; "
        "Get-CimInstance Win32_Process -Filter \"Name = 'msedge.exe'\" | "
        "Where-Object { $_.CommandLine -and $_.CommandLine.Contains($profile) } | "
        "ForEach-Object { try { [void]$_.Terminate(); $count++ } catch {} }; "
        "Write-Output $count"
    )
    startupinfo = None
    creationflags = 0
    if hasattr(subprocess, "STARTUPINFO"):
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        creationflags = subprocess.CREATE_NO_WINDOW
    try:
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                command,
            ],
            capture_output=True,
            text=True,
            timeout=6,
            startupinfo=startupinfo,
            creationflags=creationflags,
        )
        output = (result.stdout or "").strip().splitlines()
        closed = int(output[-1].strip()) if output and output[-1].strip().isdigit() else 0
        if closed > 0:
            log(f"已结束 {closed} 个当前程序打开的浏览器进程。")
        return closed
    except Exception as exc:
        write_debug(log, f"强制结束浏览器进程失败：{exc}", echo=False)
        return 0


def discard_browser_session(
    profile_dir: Path,
    reason: str,
    log: Callable[[str], None] | None = None,
    *,
    clear_task_state: bool = False,
) -> None:
    global _ACTIVE_TASK_STATE
    key = normalize_profile_key(profile_dir)
    _ACTIVE_BROWSER_SESSIONS.pop(key, None)
    if clear_task_state:
        _ACTIVE_TASK_STATE = None
    if log is not None:
        log(f"检测到自动化 Edge 会话已失效：{reason}。下次会重新打开搜索页继续。")
        write_debug(log, f"已清理自动化 Edge 会话记录：profile_key={key} reason={reason}", echo=False)


def is_browser_session_alive(session: ActiveBrowserSession, log: Callable[[str], None]) -> bool:
    if not is_session_owner_thread(session):
        raise ValueError(
            "自动化 Edge 会话正在另一个后台线程中，不能跨线程复用。请通过 GUI 的统一浏览器任务队列调用。"
        )
    try:
        if session.page.is_closed():
            write_debug(log, "自动化 Edge 页面已经关闭。", echo=False)
            return False
        session.last_url = safe_page_url(session.page) or session.last_url
        session.context.cookies()
        return True
    except Exception as exc:
        if is_browser_closed_error(exc):
            write_debug(log, f"自动化 Edge 会话已关闭：{exc}", echo=False)
            return False
        raise


def get_reusable_browser_session(profile_dir: Path, log: Callable[[str], None]) -> ActiveBrowserSession | None:
    key = normalize_profile_key(profile_dir)
    session = _ACTIVE_BROWSER_SESSIONS.get(key)
    if session is None:
        write_debug(log, f"没有找到可复用自动化 Edge 会话：profile_key={key}", echo=False)
        return None
    write_debug(
        log,
        (
            "检查可复用自动化 Edge 会话："
            f"profile_key={key} owner_thread={session.owner_thread_id} current_thread={get_current_thread_id()}"
        ),
        echo=False,
    )
    try:
        if not is_browser_session_alive(session, log):
            stop_playwright_for_session(session, log)
            discard_browser_session(profile_dir, "浏览器窗口已被关闭", log)
            return None
        session.page.wait_for_timeout(10)
        log("复用现有自动化 Edge 搜索页窗口。")
        write_debug(log, f"复用自动化 Edge 会话成功：profile_key={key} url={session.last_url}", echo=False)
        return session
    except ValueError:
        raise
    except Exception as exc:
        if is_browser_closed_error(exc):
            stop_playwright_for_session(session, log)
            discard_browser_session(profile_dir, "浏览器窗口已被关闭", log)
            return None
        raise


def format_seconds(seconds: int) -> str:
    minutes, second = divmod(int(seconds), 60)
    return f"{minutes:02d}:{second:02d}"


def extract_reference_frames(video_path: str) -> list[Image.Image]:
    return extract_frames_from_local_video(Path(video_path))


def extract_frames_from_local_video(video_path: Path) -> list[Image.Image]:
    capture = cv2.VideoCapture(video_path)
    if not capture.isOpened():
        raise ValueError("无法读取参考视频，请确认文件路径正确。")

    frame_count = int(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    if frame_count <= 0:
        capture.release()
        raise ValueError("参考视频没有可读取的画面。")

    ratios = [0.25, 0.5, 0.75]
    frames: list[Image.Image] = []
    for ratio in ratios:
        capture.set(cv2.CAP_PROP_POS_FRAMES, int(frame_count * ratio))
        success, frame = capture.read()
        if success and frame is not None:
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            frames.append(Image.fromarray(rgb))
    capture.release()

    if not frames:
        raise ValueError("无法从参考视频中提取有效画面。")
    return frames


def extract_ocr_frames_from_local_video(video_path: Path) -> list[Image.Image]:
    capture = cv2.VideoCapture(video_path)
    if not capture.isOpened():
        raise ValueError("无法读取候选视频用于 OCR。")

    frame_count = int(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    if frame_count <= 0:
        capture.release()
        raise ValueError("候选视频没有可读取的 OCR 帧。")

    ratios = [0.02, 0.08, 0.16, 0.32, 0.50]
    frames: list[Image.Image] = []
    for ratio in ratios:
        frame_index = max(0, min(frame_count - 1, int(frame_count * ratio)))
        capture.set(cv2.CAP_PROP_POS_FRAMES, frame_index)
        success, frame = capture.read()
        if success and frame is not None:
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            frames.append(Image.fromarray(rgb))
    capture.release()

    if not frames:
        raise ValueError("无法从候选视频前段提取有效 OCR 帧。")
    return frames


def compute_difference_hash(image: Image.Image) -> int:
    gray = image.convert("L").resize((9, 8))
    pixels = np.asarray(gray, dtype=np.uint8)
    diff = pixels[:, 1:] > pixels[:, :-1]
    value = 0
    for bit in diff.flatten():
        value = (value << 1) | int(bit)
    return value


def compute_hash_similarity(hash1: int, hash2: int, bit_count: int = 64) -> float:
    distance = (hash1 ^ hash2).bit_count()
    return 1 - distance / bit_count


def compute_color_vector(image: Image.Image) -> np.ndarray:
    resized = image.convert("RGB").resize((24, 24))
    vector = np.asarray(resized, dtype=np.float32).reshape(-1)
    norm = np.linalg.norm(vector)
    if norm == 0:
        return vector
    return vector / norm


def compute_color_similarity(vector1: np.ndarray, vector2: np.ndarray) -> float:
    similarity = float(np.dot(vector1, vector2))
    return max(0.0, min(1.0, similarity))


def compute_image_similarity(reference: Image.Image, candidate: Image.Image) -> float:
    hash_similarity = compute_hash_similarity(
        compute_difference_hash(reference),
        compute_difference_hash(candidate),
    )
    color_similarity = compute_color_similarity(
        compute_color_vector(reference),
        compute_color_vector(candidate),
    )
    return round(hash_similarity * 0.45 + color_similarity * 0.55, 4)


def download_image(url: str) -> Image.Image:
    request = Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/136.0.0.0 Safari/537.36"
            )
        },
    )
    with urlopen(request, timeout=20) as response:
        data = response.read()
    return Image.open(BytesIO(data)).convert("RGB")


def best_similarity(reference_frames: list[Image.Image], thumbnail_url: str) -> float:
    candidate_image = download_image(thumbnail_url)
    return max(compute_image_similarity(frame, candidate_image) for frame in reference_frames)


def compute_video_similarity(reference_frames: list[Image.Image], candidate_frames: list[Image.Image]) -> float:
    if not candidate_frames:
        return 0.0
    scores: list[float] = []
    for candidate_frame in candidate_frames:
        scores.append(max(compute_image_similarity(reference_frame, candidate_frame) for reference_frame in reference_frames))
    return round(sum(scores) / len(scores), 4)


def normalize_likes_scores(candidates: list[CandidateVideo]) -> None:
    if not candidates:
        return
    max_value = max(math.log1p(max(0, item.likes)) for item in candidates)
    for candidate in candidates:
        if max_value <= 0:
            candidate.likes_score = 0.0
        else:
            candidate.likes_score = round(math.log1p(max(0, candidate.likes)) / max_value, 4)


def compute_final_score(candidate: CandidateVideo) -> None:
    text_aux_score = compute_text_aux_score(candidate)
    score = (
        0.58 * candidate.visual_score
        + 0.28 * candidate.content_score
        + 0.08 * candidate.likes_score
        + 0.06 * text_aux_score
    )
    if has_primary_keyword_signal(candidate) and candidate.visual_score >= 0.30:
        score += 0.02
    if candidate.visual_score >= 0.75:
        score += 0.08
    elif candidate.visual_score >= 0.60:
        score += 0.04
    elif candidate.visual_score < 0.25:
        score = min(score, 0.55)
    if candidate.negative_hits and candidate.content_score < NEGATIVE_CONTENT_FLOOR:
        score -= 0.08
    candidate.final_score = round(max(0.0, min(1.0, score)), 4)
    candidate.similarity = candidate.final_score


def compute_keyword_mode_score(candidate: CandidateVideo) -> None:
    text_aux_score = compute_text_aux_score(candidate)
    score = 0.76 * candidate.content_score + 0.18 * candidate.likes_score + 0.04 * text_aux_score
    if has_primary_keyword_signal(candidate):
        score += 0.05
    if candidate.negative_hits:
        score -= 0.05
    candidate.final_score = round(max(0.0, min(1.0, score)), 4)
    candidate.similarity = candidate.final_score


def extract_thumbnail_url(node: dict) -> str:
    candidates = [
        (((node.get("video") or {}).get("cover") or {}).get("url_list") or [None])[0],
        (((node.get("video") or {}).get("origin_cover") or {}).get("url_list") or [None])[0],
        (((node.get("video") or {}).get("dynamic_cover") or {}).get("url_list") or [None])[0],
        (((node.get("music_beat_info") or {}).get("cover") or {}).get("url_list") or [None])[0],
        (((node.get("aweme_control") or {}).get("cover") or {}).get("url_list") or [None])[0],
    ]
    for item in candidates:
        if item:
            return item
    return ""


def to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except Exception:
        return default


def duration_to_seconds(value: Any) -> int:
    try:
        duration = float(value)
    except Exception:
        return 0

    if duration <= 0:
        return 0
    if duration > 1000:
        return int(round(duration / 1000))
    return int(round(duration))


COMMON_NEGATIVE_KEYWORDS = [
    "钢琴",
    "剪辑",
    "教程",
    "卡点",
    "ai",
    "舞蹈",
    "游戏",
    "打谱",
    "音乐生",
    "清华钢琴家",
]
COMMON_QUERY_CONTEXT_TERMS = [
    "现摘现发",
    "新鲜",
    "水果",
    "当季",
    "应季",
    "特产",
    "产地直发",
    "源头",
    "精选",
    "好物",
    "优选",
    "包邮",
    "推荐",
    "爆款",
    "同款",
]

KEYWORD_PROFILE_OVERRIDES: dict[str, dict[str, list[str]]] = {}


def unique_ordered(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        normalized = item.strip()
        if normalized and normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return result


def normalize_text(text: str) -> str:
    return " ".join(str(text or "").lower().split())


def normalize_search_sentence(text: str) -> str:
    cleaned = re.sub(r"https?://\S+", " ", str(text or ""), flags=re.IGNORECASE)
    cleaned = re.sub(r"[【】\[\]（）(){}<>《》“”\"'`]+", " ", cleaned)
    cleaned = re.sub(r"[,，、/\\|｜;；:：]+", " ", cleaned)
    cleaned = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9\s]+", " ", cleaned)
    return normalize_search_query(cleaned)


def remove_context_terms(text: str) -> str:
    result = re.sub(r"\s+", "", str(text or ""))
    for word in COMMON_QUERY_CONTEXT_TERMS:
        result = result.replace(word, " ")
    return normalize_search_query(result)


def is_chinese_compact_text(text: str) -> bool:
    compact = re.sub(r"\s+", "", str(text or ""))
    return bool(compact) and bool(re.fullmatch(r"[\u4e00-\u9fff]+", compact))


def split_query_parts(keyword: str) -> list[str]:
    normalized = normalize_search_sentence(keyword)
    if not normalized:
        return []
    return unique_ordered([part.strip() for part in re.split(r"\s+", normalized) if part.strip()])


def extract_query_terms(keyword: str, *, max_terms: int = 80) -> list[str]:
    terms: list[str] = []
    for part in split_query_parts(keyword):
        terms.append(part)
        if is_chinese_compact_text(part) and len(part) >= 5:
            terms.extend(expand_chinese_phrase_aliases(part, max_terms=max_terms))
        if len(terms) >= max_terms:
            break
    return unique_ordered(terms[:max_terms])


def split_keyword_terms(keyword: str) -> list[str]:
    raw_keyword = str(keyword or "").strip()
    normalized = normalize_search_sentence(raw_keyword)
    terms = extract_query_terms(raw_keyword)
    values: list[str] = []
    if raw_keyword:
        values.append(raw_keyword)
    if normalized and normalized != raw_keyword:
        values.append(normalized)
    values.extend(terms)
    return unique_ordered(values)


def expand_chinese_phrase_aliases(term: str, *, max_terms: int = 80) -> list[str]:
    compact = re.sub(r"\s+", "", str(term or ""))
    if len(compact) < 5 or not re.fullmatch(r"[\u4e00-\u9fff]+", compact):
        return []

    without_context = remove_context_terms(compact)

    aliases: list[str] = []
    for piece in re.split(r"\s+", without_context.strip()):
        if len(piece) >= 2 and normalize_text(piece) not in {normalize_text(item) for item in COMMON_QUERY_CONTEXT_TERMS}:
            aliases.append(piece)

    for size in (6, 5, 4, 3, 2):
        if len(compact) < size:
            continue
        for start in range(0, len(compact) - size + 1):
            phrase = compact[start : start + size]
            if normalize_text(phrase) in {normalize_text(item) for item in COMMON_QUERY_CONTEXT_TERMS}:
                continue
            aliases.append(phrase)
            if len(aliases) >= max_terms:
                return unique_ordered(aliases)
    return unique_ordered(aliases)


def classify_query_terms(terms: list[str]) -> tuple[list[str], list[str], list[str]]:
    context_norms = {normalize_text(item) for item in COMMON_QUERY_CONTEXT_TERMS}
    exact_terms: list[str] = []
    phrase_terms: list[str] = []
    context_terms: list[str] = []

    for term in terms:
        normalized = normalize_text(term)
        compact = term.replace(" ", "")
        if not compact:
            continue
        context_terms.extend(find_hits_in_text(term, COMMON_QUERY_CONTEXT_TERMS))
        if normalized in context_norms:
            continue
        if len(compact) <= 12:
            exact_terms.append(term)
        else:
            stripped = remove_context_terms(compact)
            if stripped and normalize_text(stripped) not in context_norms:
                phrase_terms.append(stripped)
            phrase_terms.extend(expand_chinese_phrase_aliases(compact))

    return unique_ordered(exact_terms), unique_ordered(phrase_terms), unique_ordered(context_terms)


def build_keyword_profile(keyword: str) -> KeywordProfile:
    base_terms = split_query_parts(keyword)
    expanded_terms = extract_query_terms(keyword)
    exact_terms, base_phrase_terms, context_terms = classify_query_terms(base_terms)
    collapsed_terms = unique_ordered(term.replace(" ", "") for term in expanded_terms if term.replace(" ", ""))
    override = KEYWORD_PROFILE_OVERRIDES.get(normalize_text(keyword), {}) or KEYWORD_PROFILE_OVERRIDES.get(keyword.strip(), {})
    context_norms = {normalize_text(item) for item in COMMON_QUERY_CONTEXT_TERMS}
    phrase_terms = unique_ordered(
        [
            term
            for term in base_phrase_terms + expanded_terms
            if normalize_text(term) not in context_norms and term not in exact_terms
        ]
    )
    exact_keywords = [term for term in exact_terms if normalize_text(term) not in context_norms] or [
        term for term in base_terms if normalize_text(term) not in context_norms and len(term.replace(" ", "")) <= 12
    ]
    alias_keywords = unique_ordered(
        [
            term
            for term in phrase_terms + collapsed_terms + override.get("alias_keywords", [])
            if normalize_text(term) not in context_norms
        ]
    )
    context_keywords = unique_ordered(context_terms + override.get("context_keywords", []))
    negative_keywords = unique_ordered(override.get("negative_keywords", COMMON_NEGATIVE_KEYWORDS))
    return KeywordProfile(
        exact_keywords=exact_keywords,
        alias_keywords=alias_keywords,
        context_keywords=context_keywords,
        negative_keywords=negative_keywords,
    )


def extract_hashtags(node: dict[str, Any], title: str) -> list[str]:
    hits: list[str] = []
    for item in node.get("text_extra") or []:
        if isinstance(item, dict):
            value = str(item.get("hashtag_name") or item.get("tag_name") or "").strip()
            if value:
                hits.append(value)
    hits.extend(re.findall(r"#([^\s#]+)", title))
    return unique_ordered(hits)


def extract_candidate_texts(candidate: CandidateVideo) -> dict[str, Any]:
    raw = candidate.raw_aweme_json or {}
    title = candidate.title.strip()
    desc_candidates = [
        raw.get("desc"),
        raw.get("title"),
        raw.get("caption"),
        ((raw.get("share_info") or {}).get("share_desc") if isinstance(raw.get("share_info"), dict) else ""),
        ((raw.get("mix_info") or {}).get("mix_name") if isinstance(raw.get("mix_info"), dict) else ""),
    ]
    desc = " ".join(str(item).strip() for item in desc_candidates if str(item or "").strip())
    author = candidate.author.strip()
    hashtags = extract_hashtags(raw, title)
    ocr_text = " ".join(candidate.ocr_texts).strip()
    speech_text = " ".join(candidate.speech_texts).strip()
    core_combined = " ".join([title, desc, author, " ".join(hashtags)]).strip()
    combined = " ".join([core_combined, ocr_text, speech_text]).strip()
    return {
        "title": title,
        "desc": desc,
        "author": author,
        "hashtags": hashtags,
        "ocr_text": ocr_text,
        "speech_text": speech_text,
        "core_combined": core_combined,
        "combined": combined,
    }


def sanitize_collected_text(value: Any, *, max_length: int = 180) -> str:
    text = re.sub(r"https?://\S+", " ", str(value or ""))
    text = re.sub(r"[\r\n\t]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" -#|")
    if not text:
        return ""
    if not re.search(r"[\u4e00-\u9fffA-Za-z0-9]", text):
        return ""
    if len(text) > max_length:
        text = text[:max_length].rstrip()
    return text


def normalize_author_name(value: str) -> str:
    text = " ".join(str(value or "").replace("\u3000", " ").split()).strip()
    while text.startswith("@"):
        text = text[1:].strip()
    return text.casefold()


def load_author_blacklist_file(path: str | Path) -> tuple[set[str], list[str]]:
    target = Path(path)
    if not target.exists():
        raise ValueError("黑名单文件不存在，请重新选择。")

    last_error: Exception | None = None
    for encoding in ("utf-8", "utf-8-sig", "gbk"):
        try:
            lines = target.read_text(encoding=encoding).splitlines()
            authors: list[str] = []
            normalized_names: set[str] = set()
            for raw_line in lines:
                line = str(raw_line or "").lstrip("\ufeff").strip()
                if not line or line.startswith("#"):
                    continue
                cleaned = line.lstrip("@").strip()
                normalized = normalize_author_name(cleaned)
                if not normalized or normalized in normalized_names:
                    continue
                normalized_names.add(normalized)
                authors.append(cleaned)
            return normalized_names, authors
        except Exception as exc:
            last_error = exc
            continue
    raise ValueError(f"黑名单文件读取失败：{last_error}")


def filter_candidates_by_author_blacklist(
    candidates: list[CandidateVideo],
    author_blacklist: set[str] | None,
    log: Callable[[str], None],
    *,
    stage_label: str,
) -> list[CandidateVideo]:
    if not author_blacklist:
        return candidates

    kept: list[CandidateVideo] = []
    filtered_out: list[CandidateVideo] = []
    matched_authors: list[str] = []
    seen_matches: set[str] = set()

    for candidate in candidates:
        normalized_author = normalize_author_name(candidate.author)
        if normalized_author and normalized_author in author_blacklist:
            candidate.filter_reason = "命中博主黑名单"
            filtered_out.append(candidate)
            display_name = candidate.author.strip() or "未知博主"
            display_key = normalize_author_name(display_name)
            if display_key not in seen_matches:
                seen_matches.add(display_key)
                matched_authors.append(display_name)
            continue
        kept.append(candidate)

    if filtered_out:
        log(
            f"{stage_label}：黑名单过滤掉 {len(filtered_out)} 条候选，"
            f"命中的博主有 {len(matched_authors)} 个。"
        )
        write_debug(log, f"{stage_label}：命中黑名单博主 -> {' | '.join(matched_authors[:30])}")
    else:
        log(f"{stage_label}：没有命中黑名单博主。")
    return kept


def filter_previously_downloaded_candidates(
    candidates: list[CandidateVideo],
    downloaded_urls: set[str],
    log: Callable[[str], None],
) -> list[CandidateVideo]:
    if not downloaded_urls:
        return candidates

    kept = [item for item in candidates if item.url not in downloaded_urls]
    skipped = len(candidates) - len(kept)
    if skipped:
        log(f"继续采集：已跳过上一轮下载过的候选 {skipped} 条，避免重复下载。")
    return kept


def truncate_text(text: str, limit: int = 180) -> str:
    normalized = sanitize_collected_text(text, max_length=max(limit * 2, limit))
    if len(normalized) <= limit:
        return normalized
    return normalized[:limit].rstrip() + "..."


def path_has_speech_hint(path: tuple[str, ...]) -> bool:
    normalized_path = ".".join(part.lower() for part in path if part)
    return any(fragment in normalized_path for fragment in SPEECH_PATH_HINT_FRAGMENTS)


def extract_aweme_speech_texts(raw: dict[str, Any]) -> list[str]:
    if not raw:
        return []

    results: list[str] = []
    seen: set[str] = set()

    def push(value: Any) -> None:
        cleaned = sanitize_collected_text(value)
        normalized = normalize_text(cleaned)
        if len(normalized) < 2 or normalized in seen:
            return
        seen.add(normalized)
        results.append(cleaned)

    def walk(node: Any, path: tuple[str, ...] = (), depth: int = 0) -> None:
        if len(results) >= MAX_SPEECH_TEXT_ITEMS or depth > 7:
            return
        if isinstance(node, dict):
            for key, value in node.items():
                key_text = str(key).strip().lower()
                child_path = path + (key_text,)
                should_walk = depth < 2 or path_has_speech_hint(path) or path_has_speech_hint(child_path)
                if should_walk:
                    walk(value, child_path, depth + 1)
        elif isinstance(node, list):
            for item in node[:12]:
                walk(item, path, depth + 1)
        elif isinstance(node, (str, int, float)) and path_has_speech_hint(path):
            push(node)

    walk(raw)
    return results


def merge_candidate_speech_texts(candidate: CandidateVideo, texts: list[str], source: str) -> bool:
    if not texts:
        return False
    merged = unique_ordered(candidate.speech_texts + texts)[:MAX_SPEECH_TEXT_ITEMS]
    changed = merged != candidate.speech_texts
    candidate.speech_texts = merged
    candidate.speech_sources = unique_ordered(candidate.speech_sources + [source])
    return changed


def hydrate_candidate_speech_texts_from_aweme(
    candidate: CandidateVideo,
    log: Callable[[str], None],
) -> None:
    texts = extract_aweme_speech_texts(candidate.raw_aweme_json or {})
    if not texts:
        return
    changed = merge_candidate_speech_texts(candidate, texts, "aweme字幕元数据")
    if changed:
        write_debug(
            log,
            f"字幕元数据：{candidate.author or '未知博主'} / {' | '.join(candidate.speech_texts[:5])}",
            echo=False,
        )


def find_hits_in_text(text: str, keywords: list[str]) -> list[str]:
    normalized = normalize_text(text)
    hits: list[str] = []
    for keyword in keywords:
        if normalize_text(keyword) and normalize_text(keyword) in normalized:
            hits.append(keyword)
    return unique_ordered(hits)


def find_hits_in_list(values: list[str], keywords: list[str]) -> list[str]:
    combined = " ".join(values)
    return find_hits_in_text(combined, keywords)


def find_fuzzy_hits(text: str, keywords: list[str], excluded: list[str]) -> list[str]:
    normalized = normalize_text(text)
    excluded_set = {normalize_text(item) for item in excluded}
    hits: list[str] = []
    for keyword in keywords:
        norm_keyword = normalize_text(keyword)
        if not norm_keyword or norm_keyword in excluded_set:
            continue
        core_keyword = remove_context_terms(norm_keyword).replace(" ", "")
        if len(core_keyword) < 3:
            continue
        chars = [ch for ch in norm_keyword if ch.strip()]
        if not chars:
            continue
        coverage = sum(1 for ch in set(chars) if ch in normalized) / len(set(chars))
        if coverage >= 0.85:
            hits.append(keyword)
    return unique_ordered(hits)


def has_primary_keyword_signal(candidate: CandidateVideo) -> bool:
    return bool(candidate.keyword_hits or candidate.alias_hits)


def compute_text_aux_score(candidate: CandidateVideo) -> float:
    if not candidate.ocr_hits and not candidate.speech_hits:
        return 0.0
    aux_score = min(1.0, 0.18 * len(candidate.ocr_hits) + 0.22 * len(candidate.speech_hits))
    if not has_primary_keyword_signal(candidate):
        aux_score = min(aux_score, 0.35)
    return round(aux_score, 4)


def join_hits(items: list[str]) -> str:
    return " | ".join(items)


def get_ocr_engine(log: Callable[[str], None] | None = None) -> Any | None:
    global _RAPID_OCR_ENGINE, _RAPID_OCR_INIT_ERROR
    if _RAPID_OCR_ENGINE is not None:
        return _RAPID_OCR_ENGINE
    if _RAPID_OCR_INIT_ERROR is not None:
        return None

    try:
        from rapidocr_onnxruntime import RapidOCR

        _RAPID_OCR_ENGINE = RapidOCR()
        if log is not None:
            write_debug(log, "OCR 引擎初始化成功。", echo=False)
        return _RAPID_OCR_ENGINE
    except Exception as exc:
        _RAPID_OCR_INIT_ERROR = str(exc)
        if log is not None:
            write_debug(log, f"OCR 引擎初始化失败：{exc}", echo=False)
        return None


def extract_ocr_texts_from_result(result: Any) -> list[str]:
    if not result:
        return []
    texts: list[str] = []
    for item in result:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            text_info = item[1]
            if isinstance(text_info, (list, tuple)) and text_info:
                text = str(text_info[0] or "").strip()
                if text:
                    texts.append(text)
    return unique_ordered(texts)


def ocr_image_texts(image: Image.Image, log: Callable[[str], None] | None = None) -> list[str]:
    engine = get_ocr_engine(log)
    if engine is None:
        return []

    base = image.convert("RGB")
    w, h = base.size
    region_variants: list[Image.Image] = [base]

    if h >= 80:
        region_variants.extend(
            [
                base.crop((0, 0, w, max(1, int(h * 0.35)))),
                base.crop((0, int(h * 0.55), w, h)),
                base.crop((0, int(h * 0.25), w, int(h * 0.75))),
            ]
        )

    variants: list[Image.Image] = []
    for region in region_variants:
        enlarged = region.resize((max(1, region.width * 2), max(1, region.height * 2)))
        gray = enlarged.convert("L")
        binary_light = gray.point(lambda value: 255 if value > 160 else 0)
        binary_dark = gray.point(lambda value: 255 if value > 120 else 0)
        variants.extend(
            [
                region.convert("RGB"),
                enlarged.convert("RGB"),
                gray.convert("RGB"),
                binary_light.convert("RGB"),
                binary_dark.convert("RGB"),
            ]
        )

    texts: list[str] = []
    for variant in variants:
        try:
            result, _ = engine(np.array(variant))
            texts.extend(extract_ocr_texts_from_result(result))
        except Exception as exc:
            if log is not None:
                write_debug(log, f"OCR 识别失败：{exc}", echo=False)
    return unique_ordered(texts)


def ocr_frames_texts(
    frames: list[Image.Image],
    log: Callable[[str], None] | None = None,
    *,
    max_frames: int = 2,
) -> list[str]:
    texts: list[str] = []
    for frame in frames[:max_frames]:
        texts.extend(ocr_image_texts(frame, log))
    return unique_ordered(texts)


def subtitle_region_images(image: Image.Image) -> list[Image.Image]:
    base = image.convert("RGB")
    width, height = base.size
    if width < 40 or height < 40:
        return [base]

    crops = [
        base.crop((int(width * 0.04), int(height * 0.60), int(width * 0.96), int(height * 0.90))),
        base.crop((int(width * 0.10), int(height * 0.52), int(width * 0.90), int(height * 0.82))),
    ]
    return [crop for crop in crops if crop.width > 20 and crop.height > 20]


def ocr_subtitle_image_texts(image: Image.Image, log: Callable[[str], None] | None = None) -> list[str]:
    engine = get_ocr_engine(log)
    if engine is None:
        return []

    texts: list[str] = []
    for crop in subtitle_region_images(image):
        enlarged = crop.resize((max(1, crop.width * 2), max(1, crop.height * 2)))
        gray = enlarged.convert("L")
        binary = gray.point(lambda value: 255 if value > 150 else 0)
        for variant in (enlarged.convert("RGB"), binary.convert("RGB")):
            try:
                result, _ = engine(np.array(variant))
                texts.extend(extract_ocr_texts_from_result(result))
            except Exception as exc:
                if log is not None:
                    write_debug(log, f"字幕 OCR 识别失败：{exc}", echo=False)
    return unique_ordered(texts)


def ocr_subtitle_frames_texts(
    frames: list[Image.Image],
    log: Callable[[str], None] | None = None,
    *,
    max_frames: int = 2,
) -> list[str]:
    texts: list[str] = []
    for frame in frames[:max_frames]:
        texts.extend(ocr_subtitle_image_texts(frame, log))
    return unique_ordered(texts)


def enhance_candidates_with_ocr(candidates: list[CandidateVideo], profile: KeywordProfile, log: Callable[[str], None]) -> None:
    if not candidates:
        return

    for candidate in candidates[:MAX_CONTENT_OCR_CANDIDATES]:
        if candidate.ocr_texts or not candidate.thumbnail_url:
            continue
        try:
            thumbnail = download_image(candidate.thumbnail_url)
            candidate.ocr_texts = ocr_image_texts(thumbnail, log)
            if candidate.ocr_texts:
                write_debug(
                    log,
                    f"OCR 文本：{candidate.author or '未知博主'} / {' | '.join(candidate.ocr_texts[:5])}",
                    echo=False,
                )
        except Exception as exc:
            write_debug(log, f"候选缩略图 OCR 失败：{candidate.aweme_id} / {exc}", echo=False)
        score_candidate_content(candidate, profile)


def enhance_candidate_with_video_ocr(
    candidate: CandidateVideo,
    frames: list[Image.Image],
    profile: KeywordProfile,
    log: Callable[[str], None],
) -> None:
    frame_texts = ocr_frames_texts(frames, log, max_frames=2)
    if not frame_texts:
        return
    combined = unique_ordered(candidate.ocr_texts + frame_texts)
    if combined == candidate.ocr_texts:
        return
    candidate.ocr_texts = combined
    write_debug(
        log,
        f"视频帧 OCR 文本：{candidate.author or '未知博主'} / {' | '.join(candidate.ocr_texts[:6])}",
        echo=False,
    )
    score_candidate_content(candidate, profile)


def enhance_candidate_with_video_speech_text(
    candidate: CandidateVideo,
    frames: list[Image.Image],
    profile: KeywordProfile,
    log: Callable[[str], None],
) -> None:
    subtitle_texts = ocr_subtitle_frames_texts(frames, log, max_frames=2)
    if not subtitle_texts:
        return
    changed = merge_candidate_speech_texts(candidate, subtitle_texts, "视频字幕OCR")
    if not changed:
        return
    write_debug(
        log,
        f"字幕层文本：{candidate.author or '未知博主'} / {' | '.join(candidate.speech_texts[:6])}",
        echo=False,
    )
    score_candidate_content(candidate, profile)


def enhance_candidate_with_video_text_layers(
    candidate: CandidateVideo,
    frames: list[Image.Image],
    profile: KeywordProfile,
    log: Callable[[str], None],
) -> None:
    enhance_candidate_with_video_speech_text(candidate, frames, profile, log)
    enhance_candidate_with_video_ocr(candidate, frames, profile, log)


def score_candidate_content(candidate: CandidateVideo, profile: KeywordProfile) -> CandidateVideo:
    texts = extract_candidate_texts(candidate)
    title_desc = " ".join([texts["title"], texts["desc"]]).strip()
    author = texts["author"]
    hashtags = texts["hashtags"]
    ocr_text = texts["ocr_text"]
    speech_text = texts["speech_text"]
    core_combined = texts["core_combined"]
    combined = texts["combined"]

    keyword_hits = find_hits_in_text(title_desc, profile.exact_keywords)
    alias_hits = find_hits_in_text(title_desc, profile.alias_keywords)
    context_hits = find_hits_in_text(title_desc, profile.context_keywords)
    metadata_strong_hits = unique_ordered(
        find_hits_in_text(author, profile.exact_keywords + profile.alias_keywords)
        + find_hits_in_list(hashtags, profile.exact_keywords + profile.alias_keywords)
    )
    metadata_context_hits = find_hits_in_list(hashtags, profile.context_keywords)
    ocr_positive_hits = find_hits_in_text(ocr_text, profile.exact_keywords + profile.alias_keywords + profile.context_keywords)
    speech_keyword_hits = find_hits_in_text(speech_text, profile.exact_keywords)
    speech_alias_hits = find_hits_in_text(speech_text, profile.alias_keywords)
    speech_context_hits = find_hits_in_text(speech_text, profile.context_keywords)
    fuzzy_hits = find_fuzzy_hits(core_combined, profile.exact_keywords + profile.alias_keywords, keyword_hits + alias_hits)
    negative_hits = find_hits_in_text(core_combined, profile.negative_keywords)
    strong_hits = unique_ordered(keyword_hits + alias_hits + metadata_strong_hits + fuzzy_hits)
    has_core_signal = bool(strong_hits)

    score = 0.0
    if keyword_hits:
        score += 0.45
    if alias_hits:
        score += min(0.25, 0.12 * len(alias_hits))
    if context_hits:
        score += min(0.15, 0.05 * len(context_hits))
    if metadata_strong_hits:
        score += min(0.14, 0.07 * len(metadata_strong_hits))
    if metadata_context_hits:
        score += min(0.06, 0.03 * len(metadata_context_hits))
    if fuzzy_hits:
        score += 0.10
    if len(strong_hits) >= 2:
        score += 0.08
    if len(strong_hits) >= 4:
        score += 0.04
    if ocr_positive_hits:
        ocr_bonus = min(0.06, 0.03 * len(ocr_positive_hits))
        score += ocr_bonus if has_core_signal else min(0.03, ocr_bonus)
    if speech_keyword_hits:
        speech_keyword_bonus = min(0.10, 0.05 * len(speech_keyword_hits))
        score += speech_keyword_bonus if has_core_signal else min(0.04, speech_keyword_bonus)
    if speech_alias_hits:
        speech_alias_bonus = min(0.06, 0.03 * len(speech_alias_hits))
        score += speech_alias_bonus if has_core_signal else min(0.03, speech_alias_bonus)
    if speech_context_hits:
        speech_context_bonus = min(0.04, 0.02 * len(speech_context_hits))
        score += speech_context_bonus if has_core_signal else min(0.02, speech_context_bonus)

    score -= min(0.45, 0.15 * len(negative_hits))
    candidate.keyword_hits = keyword_hits
    candidate.alias_hits = unique_ordered(alias_hits + metadata_strong_hits + fuzzy_hits)
    candidate.context_hits = unique_ordered(context_hits + metadata_context_hits)
    candidate.negative_hits = negative_hits
    candidate.ocr_hits = ocr_positive_hits
    candidate.speech_hits = unique_ordered(speech_keyword_hits + speech_alias_hits + speech_context_hits)
    candidate.content_score = round(max(0.0, min(1.0, score)), 4)
    return candidate


def build_candidate_from_aweme(node: dict[str, Any]) -> CandidateVideo | None:
    aweme_id = node.get("aweme_id") or node.get("group_id")
    author = node.get("author") if isinstance(node.get("author"), dict) else {}
    statistics = node.get("statistics") if isinstance(node.get("statistics"), dict) else {}
    video = node.get("video") if isinstance(node.get("video"), dict) else {}
    title = str(node.get("desc") or node.get("title") or "").strip()
    likes = statistics.get("digg_count")
    duration_seconds = duration_to_seconds(video.get("duration") or node.get("duration"))

    if not aweme_id or not title or likes is None or duration_seconds <= 0:
        return None

    aweme_id_str = str(aweme_id)
    return CandidateVideo(
        aweme_id=aweme_id_str,
        url=f"https://www.douyin.com/video/{aweme_id_str}",
        title=title,
        author=str(author.get("nickname") or ""),
        likes=to_int(likes),
        duration_seconds=duration_seconds,
        thumbnail_url=extract_thumbnail_url(node),
        raw_aweme_json=node,
    )


def merge_candidate(collected: dict[str, CandidateVideo], candidate: CandidateVideo) -> None:
    previous = collected.get(candidate.aweme_id)
    if previous is None:
        collected[candidate.aweme_id] = candidate
        return

    if candidate.url:
        previous.url = candidate.url
    if candidate.title and (not previous.title or len(candidate.title) > len(previous.title)):
        previous.title = candidate.title
    if candidate.author and (not previous.author or len(candidate.author) > len(previous.author)):
        previous.author = candidate.author
    if candidate.likes > previous.likes:
        previous.likes = candidate.likes
    if candidate.duration_seconds and (
        not previous.duration_seconds or candidate.duration_seconds < previous.duration_seconds
    ):
        previous.duration_seconds = candidate.duration_seconds
    if candidate.thumbnail_url and not previous.thumbnail_url:
        previous.thumbnail_url = candidate.thumbnail_url
    if candidate.play_url and not previous.play_url:
        previous.play_url = candidate.play_url
    for url in candidate.play_urls:
        if url not in previous.play_urls:
            previous.play_urls.append(url)
    if candidate.raw_aweme_json:
        previous.raw_aweme_json = candidate.raw_aweme_json


def set_candidate_play_urls(candidate: CandidateVideo, urls: list[str]) -> None:
    deduped: list[str] = []
    seen: set[str] = set()
    if candidate.play_url:
        seen.add(candidate.play_url)
        deduped.append(candidate.play_url)
    for url in urls:
        normalized = normalize_play_url(url)
        if normalized and normalized not in seen:
            seen.add(normalized)
            deduped.append(normalized)
    candidate.play_urls = deduped
    if deduped:
        candidate.play_url = deduped[0]


def merge_aweme_into_candidate(candidate: CandidateVideo, node: dict[str, Any]) -> None:
    candidate.raw_aweme_json = node
    updated = build_candidate_from_aweme(node)
    if updated is None:
        return
    merge_candidate({candidate.aweme_id: candidate}, updated)


def get_session_paths(log: Callable[[str], None]) -> dict[str, Any]:
    context = get_log_context(log)
    keyword = str(context.get("keyword") or "未命名关键词")
    session_timestamp = str(context.get("session_timestamp") or "") or None
    session_paths = build_keyword_session_paths(keyword, session_timestamp)
    for key in ("output_dir", "log_dir", "artifact_dir"):
        path = session_paths[key]
        if isinstance(path, Path):
            path.mkdir(parents=True, exist_ok=True)
    return session_paths


def create_pipeline_logger(
    keyword: str,
    ui_sink: Callable[[str], None],
    session_timestamp: str | None = None,
) -> PipelineLogger:
    session_paths = build_keyword_session_paths(keyword, session_timestamp)
    for key in ("output_dir", "log_dir", "artifact_dir"):
        path = session_paths[key]
        if isinstance(path, Path):
            path.mkdir(parents=True, exist_ok=True)
    log_dir = session_paths["log_dir"]
    log_path = Path(log_dir) / "pipeline.log"
    logger = PipelineLogger(
        ui_sink=ui_sink,
        log_path=log_path,
        metadata={
            "keyword": keyword,
            "session_timestamp": session_paths["timestamp"],
            "session_output_dir": str(session_paths["output_dir"]),
            "session_log_dir": str(log_dir),
            "session_artifact_dir": str(session_paths["artifact_dir"]),
        },
    )
    logger.debug(f"调试日志文件：{log_path}", echo=False)
    return logger


def format_duration_limit_label() -> str:
    return format_duration_limit_label_for(MAX_SINGLE_VIDEO_DURATION)


def format_duration_limit_label_for(duration_seconds: int) -> str:
    if duration_seconds % 60 == 0:
        minutes = duration_seconds // 60
        return f"{minutes} 分钟"
    return f"{duration_seconds} 秒"


def write_debug(log: Callable[[str], None], text: str, *, echo: bool = False) -> None:
    debug_method = getattr(log, "debug", None)
    if callable(debug_method):
        debug_method(text, echo=echo)


def update_log_context(log: Callable[[str], None], **kwargs: Any) -> None:
    setter = getattr(log, "set_context", None)
    if callable(setter):
        setter(**kwargs)


def get_log_context(log: Callable[[str], None]) -> dict[str, Any]:
    metadata = getattr(log, "metadata", None)
    if isinstance(metadata, dict):
        return metadata
    return {}


def format_debug_timestamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def safe_page_title(page: Page) -> str:
    try:
        return page.title()
    except Exception:
        return ""


def safe_page_url(page: Page) -> str:
    try:
        return page.url
    except Exception:
        return ""


def safe_page_content(page: Page) -> str:
    try:
        return page.content()
    except Exception:
        return ""


def safe_page_text(page: Page) -> str:
    try:
        return page.locator("body").inner_text(timeout=2000)
    except Exception:
        return ""


def safe_context_cookie_count(context: BrowserContext) -> int:
    try:
        return len(context.cookies())
    except Exception:
        return 0


def is_browser_closed_error(exc: Exception) -> bool:
    message = f"{type(exc).__name__}: {exc}".lower()
    return any(
        signal in message
        for signal in [
            "targetclosederror",
            "target page, context or browser has been closed",
            "page.wait_for_timeout",
            "browser has been closed",
            "context or browser has been closed",
        ]
    )


def save_failure_artifacts(
    page: Page,
    log: Callable[[str], None],
    stage: str,
    state: str,
    detail: str,
    *,
    candidate_count: int = 0,
    cookies_count: int = 0,
    error: Exception | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Path]:
    context = get_log_context(log)
    session_paths = get_session_paths(log)
    artifact_dir = Path(session_paths["artifact_dir"])
    prefix = f"{format_debug_timestamp()}_{sanitize_filename(stage, stage)}"
    screenshot_path = artifact_dir / f"{prefix}.png"
    html_path = artifact_dir / f"{prefix}.html"
    state_path = artifact_dir / f"{prefix}.state.json"
    text_path = artifact_dir / f"{prefix}.text.txt"

    title = safe_page_title(page)
    url = safe_page_url(page)
    html = safe_page_content(page)
    text = safe_page_text(page)

    try:
        page.screenshot(path=str(screenshot_path), full_page=True)
    except Exception as exc:
        write_debug(log, f"保存失败截图失败：{exc}", echo=False)

    html_path.write_text(html, encoding="utf-8")
    text_path.write_text(text, encoding="utf-8")

    payload: dict[str, Any] = {
        "stage": stage,
        "state": state,
        "detail": detail,
        "url": url,
        "title": title,
        "candidate_count": candidate_count,
        "cookies_count": cookies_count,
        "keyword": context.get("keyword"),
        "session_timestamp": context.get("session_timestamp"),
        "reference_video_path": context.get("reference_video_path"),
        "similarity_threshold": context.get("similarity_threshold"),
        "error": str(error) if error else "",
        "saved_at": datetime.now().isoformat(),
    }
    if extra:
        payload["extra"] = extra

    import json

    state_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    log(f"调试工件已保存到：{artifact_dir}")
    write_debug(
        log,
        (
            "已保存调试工件：\n"
            f"截图：{screenshot_path}\n"
            f"HTML：{html_path}\n"
            f"状态：{state_path}\n"
            f"文本：{text_path}"
        ),
        echo=False,
    )
    return {
        "screenshot_path": screenshot_path,
        "html_path": html_path,
        "state_path": state_path,
        "text_path": text_path,
    }


def extract_candidates_from_json(node: Any, collected: dict[str, CandidateVideo]) -> None:
    if isinstance(node, dict):
        candidate = build_candidate_from_aweme(node)
        if candidate is not None:
            merge_candidate(collected, candidate)

        for value in node.values():
            extract_candidates_from_json(value, collected)
        return

    if isinstance(node, list):
        for item in node:
            extract_candidates_from_json(item, collected)


def normalize_play_url(url: Any) -> str:
    if not isinstance(url, str):
        return ""
    normalized = url.strip().replace("\\u0026", "&")
    if not normalized:
        return ""
    if normalized.startswith("//"):
        normalized = "https:" + normalized
    if normalized.startswith("http://") or normalized.startswith("https://"):
        return normalized
    return ""


def append_candidate_url(urls: list[str], seen: set[str], url: Any, *, prefer_play_variant: bool = True) -> None:
    normalized = normalize_play_url(url)
    if not normalized:
        return

    variants: list[str] = []
    if prefer_play_variant and "playwm" in normalized:
        variants.append(normalized.replace("playwm", "play"))
    variants.append(normalized)

    for variant in variants:
        if variant and variant not in seen:
            seen.add(variant)
            urls.append(variant)


def append_urls_from_addr(urls: list[str], seen: set[str], addr: Any, *, prefer_play_variant: bool = True) -> None:
    if isinstance(addr, list):
        for item in addr:
            if isinstance(item, dict):
                append_candidate_url(urls, seen, item.get("src"), prefer_play_variant=prefer_play_variant)
            else:
                append_candidate_url(urls, seen, item, prefer_play_variant=prefer_play_variant)
        return

    if not isinstance(addr, dict):
        return
    append_candidate_url(urls, seen, addr.get("src"), prefer_play_variant=prefer_play_variant)
    for item in addr.get("url_list") or []:
        append_candidate_url(urls, seen, item, prefer_play_variant=prefer_play_variant)


def video_uri_from_aweme(video: dict[str, Any]) -> str:
    candidates = [
        video.get("uri"),
        (video.get("play_addr") or {}).get("uri") if isinstance(video.get("play_addr"), dict) else "",
        (video.get("play_addr_h264") or {}).get("uri") if isinstance(video.get("play_addr_h264"), dict) else "",
        (video.get("download_addr") or {}).get("uri") if isinstance(video.get("download_addr"), dict) else "",
    ]
    for item in candidates:
        if isinstance(item, str) and item and "://" not in item:
            return item
    return ""


def bitrate_height(item: Any) -> int:
    if not isinstance(item, dict):
        return 0
    play_addr = item.get("play_addr") if isinstance(item.get("play_addr"), dict) else {}
    return to_int(item.get("height") or play_addr.get("height"))


def extract_play_urls_from_aweme(node: dict[str, Any] | None) -> list[str]:
    if not isinstance(node, dict):
        return []

    video = node.get("video") if isinstance(node.get("video"), dict) else {}
    if not video:
        return []

    urls: list[str] = []
    seen: set[str] = set()

    bit_rates = video.get("bit_rate")
    if not isinstance(bit_rates, list):
        bit_rates = video.get("bitRateList")
    if isinstance(bit_rates, list):
        for item in sorted(bit_rates, key=bitrate_height, reverse=True):
            if not isinstance(item, dict):
                continue
            append_urls_from_addr(urls, seen, item.get("play_addr"))
            append_urls_from_addr(urls, seen, item.get("playAddr"))

    video_uri = video_uri_from_aweme(video)
    if video_uri:
        append_candidate_url(
            urls,
            seen,
            f"https://aweme.snssdk.com/aweme/v1/play/?video_id={video_uri}&ratio=1080p&line=0",
            prefer_play_variant=False,
        )
        append_candidate_url(
            urls,
            seen,
            f"https://aweme.snssdk.com/aweme/v1/play/?video_id={video_uri}&ratio=720p&line=0",
            prefer_play_variant=False,
        )

    append_urls_from_addr(urls, seen, video.get("play_addr_h264"))
    append_urls_from_addr(urls, seen, video.get("playAddrH264"))
    append_urls_from_addr(urls, seen, video.get("play_addr"))
    append_urls_from_addr(urls, seen, video.get("playAddr"))
    append_urls_from_addr(urls, seen, video.get("download_addr"), prefer_play_variant=False)
    append_urls_from_addr(urls, seen, video.get("downloadAddr"), prefer_play_variant=False)

    return urls


def find_aweme_by_id(node: Any, aweme_id: str) -> dict[str, Any] | None:
    if isinstance(node, dict):
        current_aweme_id = str(node.get("aweme_id") or node.get("group_id") or "")
        if current_aweme_id == aweme_id:
            return node
        for value in node.values():
            matched = find_aweme_by_id(value, aweme_id)
            if matched is not None:
                return matched
        return None

    if isinstance(node, list):
        for item in node:
            matched = find_aweme_by_id(item, aweme_id)
            if matched is not None:
                return matched

    return None


def try_fill_search_input(page: Page, keyword: str) -> bool:
    selectors = [
        'input[type="search"]',
        'input[placeholder*="搜索"]',
        'input[placeholder*="抖音"]',
        "input",
    ]
    for selector in selectors:
        locator = page.locator(selector).first
        try:
            locator.wait_for(timeout=2500, state="visible")
            locator.click()
            locator.fill(keyword)
            locator.press("Enter")
            return True
        except Exception:
            continue
    return False


SESSION_CONTINUE_TEXTS = ["继续", "继续使用", "继续会话", "保持登录", "仍要继续", "继续浏览"]
LOGIN_HINT_PATTERNS = [
    "登录",
    "扫码登录",
    "请先登录",
    "登录后",
    "去登录",
    "登录抖音",
]
VERIFICATION_HINT_PATTERNS = [
    "验证码",
    "安全验证",
    "请完成验证",
    "请完成下列验证后继续",
    "滑块",
    "拖动",
    "向右滑动",
    "拼图",
    "上方拼图",
    "按住左边按钮",
    "captcha",
    "verify",
]
VERIFICATION_SLIDER_PATTERNS = [
    "请完成下列验证后继续",
    "按住左边按钮拖动完成上方拼图",
    "拖动完成上方拼图",
    "上方拼图",
    "拖住滑块",
    "拖动滑块",
    "向右滑动",
    "拼图",
]
SEARCH_EMPTY_PATTERNS = [
    "暂无搜索结果",
    "没有找到相关内容",
    "没有找到相关视频",
    "换个关键词试试",
    "未找到相关内容",
]
SEARCH_BLOCKED_PATTERNS = [
    "访问受限",
    "异常行为",
    "操作过于频繁",
    "稍后再试",
    "网络不给力",
    "验证后继续浏览",
    "当前访问存在异常",
]
SEARCH_RESULT_SELECTORS = [
    'a[href*="/video/"]',
    '[data-e2e*="search"] a[href*="/video/"]',
    '[data-e2e*="video"] a[href*="/video/"]',
]
SEARCH_RESPONSE_PATTERNS = [
    "/aweme/v1/web/search/item/",
    "/aweme/v1/web/general/search/single/",
    "/discover/search/",
    "/search/",
]
VERIFICATION_TITLE_PATTERNS = [
    "验证码中间页",
    "安全验证",
    "验证后继续浏览",
    "captcha",
    "verify",
]
VERIFICATION_IFRAME_PATTERNS = [
    "verifycenter",
    "captcha",
    "verify",
    "slide",
    "secsdk-captcha",
]
VERIFICATION_HTML_PATTERNS = [
    "TTGCaptcha",
    "verifycenter/captcha",
    "验证码中间页",
    "请完成下列验证后继续",
    "按住左边按钮拖动完成上方拼图",
    "上方拼图",
    "拖住滑块",
    "拖动滑块",
]
READY_RECHECK_PROMPT_INTERVAL_SECONDS = get_config_int("DOUYIN_READY_RECHECK_PROMPT_SECONDS", 20)


def attach_native_dialog_handler(page: Page, log: Callable[[str], None]) -> None:
    if getattr(page, "_douyin_dialog_handler_attached", False):
        return

    setattr(page, "_douyin_dialog_handler_attached", True)

    def handle_dialog(dialog) -> None:
        message = dialog.message() or ""
        if any(keyword in message for keyword in SESSION_CONTINUE_TEXTS):
            try:
                dialog.accept()
                log("已接受浏览器原生会话确认弹窗。")
                return
            except Exception:
                pass
        try:
            dialog.dismiss()
            write_debug(log, f"已关闭非预期浏览器原生弹窗：{message[:120]}", echo=False)
        except Exception:
            pass

    page.on("dialog", handle_dialog)


def has_visible_text_hint(page: Page, patterns: list[str]) -> bool:
    return bool(find_visible_text_hint(page, patterns))


def find_visible_text_hint(page: Page, patterns: list[str]) -> str:
    for pattern in patterns:
        locator = page.get_by_text(pattern, exact=False).first
        try:
            if locator.is_visible(timeout=400):
                return pattern
        except Exception:
            continue
    return ""


def find_text_pattern(text: str, patterns: list[str]) -> str:
    lowered = str(text or "").lower()
    for pattern in patterns:
        if pattern.lower() in lowered:
            return pattern
    return ""


def safe_iframe_sources(page: Page, *, visible_only: bool = False) -> list[str]:
    try:
        if visible_only:
            values = page.eval_on_selector_all(
                "iframe",
                """
                els => els
                  .filter(el => {
                    const rect = el.getBoundingClientRect();
                    const style = window.getComputedStyle(el);
                    return (
                      rect.width > 20 &&
                      rect.height > 20 &&
                      style.display !== 'none' &&
                      style.visibility !== 'hidden' &&
                      Number(style.opacity || '1') > 0
                    );
                  })
                  .map(el => el.getAttribute('src') || '')
                  .filter(Boolean)
                """,
            )
            return [str(value).strip() for value in values if str(value).strip()]
        values = page.eval_on_selector_all(
            "iframe",
            "els => els.map(el => el.getAttribute('src') || '').filter(Boolean)",
        )
    except Exception:
        return []
    return [str(value).strip() for value in values if str(value).strip()]


def detect_verification_signal(page: Page, *, include_passive_signals: bool = True) -> str:
    slider_hit = find_visible_text_hint(page, VERIFICATION_SLIDER_PATTERNS)
    if slider_hit:
        return f"检测到拼图滑块验证弹层：{slider_hit}"

    title = safe_page_title(page)
    title_hit = find_text_pattern(title, VERIFICATION_TITLE_PATTERNS + VERIFICATION_HINT_PATTERNS)
    if title_hit:
        if title_hit == "验证码中间页":
            return "检测到验证码中间页：验证组件可能仍在加载或灰屏"
        return f"页面标题命中验证信号：{title_hit}"

    iframe_sources = safe_iframe_sources(page, visible_only=True)
    for src in iframe_sources:
        iframe_hit = find_text_pattern(src, VERIFICATION_IFRAME_PATTERNS)
        if iframe_hit:
            return f"检测到验证 iframe：{src[:160]}"

    visible_hit = find_visible_text_hint(page, VERIFICATION_HINT_PATTERNS)
    if visible_hit:
        return f"检测到验证码或安全验证提示：{visible_hit}"

    if not include_passive_signals:
        return ""

    iframe_sources = safe_iframe_sources(page, visible_only=False)
    for src in iframe_sources:
        iframe_hit = find_text_pattern(src, VERIFICATION_IFRAME_PATTERNS)
        if iframe_hit:
            return f"检测到验证 iframe：{src[:160]}"

    html = safe_page_content(page)
    html_hit = find_text_pattern(html, VERIFICATION_HTML_PATTERNS)
    if html_hit:
        return f"页面结构命中验证信号：{html_hit}"
    return ""


def has_session_continue_prompt(page: Page) -> bool:
    for text in SESSION_CONTINUE_TEXTS:
        locator = page.get_by_role("button", name=text, exact=True).first
        try:
            if locator.is_visible(timeout=400):
                return True
        except Exception:
            continue
    return False


def dismiss_session_continue_prompt(page: Page, log: Callable[[str], None]) -> bool:
    for text in SESSION_CONTINUE_TEXTS:
        locator = page.get_by_role("button", name=text, exact=True).first
        try:
            if locator.is_visible(timeout=400):
                locator.click(timeout=1500)
                log("已处理“继续使用 / 保持登录”会话确认提示。")
                return True
        except Exception:
            continue
    return False


def count_search_result_links(page: Page) -> int:
    try:
        count = page.evaluate(
            """
            selectors => {
              const seen = new Set();
              const links = [];
              for (const selector of selectors) {
                for (const link of document.querySelectorAll(selector)) {
                  if (seen.has(link)) continue;
                  seen.add(link);
                  links.push(link);
                }
              }
              return links.filter(link => {
                const rect = link.getBoundingClientRect();
                const style = window.getComputedStyle(link);
                return (
                  rect.width > 20 &&
                  rect.height > 20 &&
                  style.display !== 'none' &&
                  style.visibility !== 'hidden' &&
                  Number(style.opacity || '1') > 0
                );
              }).length;
            }
            """,
            SEARCH_RESULT_SELECTORS,
        )
        return int(count or 0)
    except Exception:
        for selector in SEARCH_RESULT_SELECTORS:
            try:
                count = page.locator(selector).count()
                if count:
                    return count
            except Exception:
                continue
    return 0


def is_search_response_url(url: str) -> bool:
    lowered = url.lower()
    return any(pattern in lowered for pattern in SEARCH_RESPONSE_PATTERNS)


def scroll_search_results(page: Page, log: Callable[[str], None], distance: int = 1800) -> bool:
    try:
        result = page.evaluate(
            """
            (distance) => {
              const isScrollable = (element) => {
                if (!element) return false;
                const style = window.getComputedStyle(element);
                const overflowY = style.overflowY || '';
                return (
                  (overflowY.includes('auto') || overflowY.includes('scroll') || overflowY.includes('overlay')) &&
                  element.scrollHeight > element.clientHeight + 40
                );
              };

              const resultLink = document.querySelector('a[href*="/video/"]');
              let target = null;

              if (resultLink) {
                let current = resultLink.parentElement;
                while (current) {
                  if (isScrollable(current)) {
                    target = current;
                    break;
                  }
                  current = current.parentElement;
                }
              }

              if (!target) {
                const all = Array.from(document.querySelectorAll('main, section, div'));
                target =
                  all
                    .filter(isScrollable)
                    .sort((a, b) => {
                      const aScore = (a.scrollHeight - a.clientHeight) + a.clientHeight;
                      const bScore = (b.scrollHeight - b.clientHeight) + b.clientHeight;
                      return bScore - aScore;
                    })[0] || null;
              }

              const doc = document.scrollingElement || document.documentElement;
              const beforeDoc = doc ? doc.scrollTop : 0;
              const beforeTarget = target ? target.scrollTop : 0;

              if (target) {
                target.scrollBy({ top: distance, behavior: 'instant' });
              }
              if (doc) {
                doc.scrollBy ? doc.scrollBy({ top: distance, behavior: 'instant' }) : (doc.scrollTop += distance);
              } else {
                window.scrollBy(0, distance);
              }

              const afterDoc = doc ? doc.scrollTop : 0;
              const afterTarget = target ? target.scrollTop : 0;
              return {
                targetTag: target ? target.tagName : '',
                targetClass: target ? (target.className || '').toString().slice(0, 200) : '',
                movedTarget: afterTarget - beforeTarget,
                movedDoc: afterDoc - beforeDoc,
                resultCount: document.querySelectorAll('a[href*="/video/"]').length,
              };
            }
            """,
            distance,
        )
    except Exception as exc:
        write_debug(log, f"滚动执行失败：{exc}", echo=False)
        return False

    moved_target = int(result.get("movedTarget") or 0)
    moved_doc = int(result.get("movedDoc") or 0)
    target_tag = result.get("targetTag") or "NONE"
    if moved_target > 0 or moved_doc > 0:
        write_debug(
            log,
            (
                f"滚动成功：target={target_tag} "
                f"moved_target={moved_target} moved_doc={moved_doc} "
                f"result_count={result.get('resultCount') or 0}"
            ),
            echo=False,
        )
        return True

    write_debug(
        log,
        (
            f"滚动未生效：target={target_tag} "
            f"class={result.get('targetClass') or ''} "
            f"moved_target={moved_target} moved_doc={moved_doc}"
        ),
        echo=False,
    )
    return False


def detect_douyin_search_state(page: Page, candidate_count: int = 0) -> tuple[str, str]:
    if has_session_continue_prompt(page):
        return "session_continue", "检测到会话继续提示"

    verification_detail = detect_verification_signal(page, include_passive_signals=False)
    if verification_detail:
        return "verification_required", verification_detail

    if has_visible_text_hint(page, LOGIN_HINT_PATTERNS):
        return "login_required", "检测到登录提示"

    if has_visible_text_hint(page, SEARCH_BLOCKED_PATTERNS):
        return "search_blocked", "检测到访问受限或频率限制提示"

    if has_visible_text_hint(page, SEARCH_EMPTY_PATTERNS):
        return "search_empty", "搜索页已显示无结果提示"

    result_count = count_search_result_links(page)
    if result_count > 0:
        return "search_ready", f"已检测到搜索结果 {result_count} 条"

    if candidate_count > 0:
        return "search_ready", f"已从接口抓到候选 JSON {candidate_count} 条"

    verification_detail = detect_verification_signal(page, include_passive_signals=True)
    if verification_detail:
        return "verification_required", verification_detail

    if "/search/" in page.url:
        return "search_loading", "仍在搜索页，但暂未检测到视频结果"

    return "unknown", f"当前页面尚未进入可采集状态：{page.url}"


def ensure_douyin_search_ready(
    page: Page,
    log: Callable[[str], None],
    wait_for_user_ready: Callable[[str, str], bool],
    candidate_count_getter: Callable[[], int],
) -> None:
    attach_native_dialog_handler(page, log)
    last_state = ""
    last_prompt_state = ""
    last_prompt_at = 0.0
    started_at = monotonic()

    while (monotonic() - started_at) * 1000 < READY_TIMEOUT_MS:
        if dismiss_session_continue_prompt(page, log):
            page.wait_for_timeout(800)
            continue

        state, detail = detect_douyin_search_state(page, candidate_count_getter())
        if state != last_state:
            write_debug(log, f"页面状态切换：{state} / {detail}", echo=False)
            last_state = state

        if state == "search_ready":
            log("已确认搜索结果页面可用，开始继续采集。")
            return

        if state == "session_continue":
            if dismiss_session_continue_prompt(page, log):
                page.wait_for_timeout(800)
                continue

        if state in {"login_required", "verification_required"}:
            should_prompt = state != last_prompt_state or (monotonic() - last_prompt_at) >= READY_RECHECK_PROMPT_INTERVAL_SECONDS
            if should_prompt:
                if state == "login_required":
                    log("检测到登录提示，请先在 Edge 浏览器里完成登录，确认已经看到搜索结果后再继续。")
                elif "拼图滑块" in detail or "滑块" in detail or "拼图" in detail:
                    log("检测到拼图滑块验证，请在 Edge 浏览器里拖动滑块完成验证，确认已经看到搜索结果后再继续。")
                elif "验证码中间页" in detail:
                    log("检测到验证码中间页。如果页面灰屏或一直加载，请先在 Edge 里按 Ctrl+F5 刷新；出现滑块后完成验证，确认已经看到搜索结果后再继续。")
                else:
                    log("检测到滑块、验证码或安全验证，请先在 Edge 浏览器里完成验证，确认已经看到搜索结果后再继续。")
                if not wait_for_user_ready(state, detail):
                    raise ValueError("你取消了采集流程。")
                last_prompt_state = state
                last_prompt_at = monotonic()
                page.wait_for_timeout(1500)
                continue
            page.wait_for_timeout(2000)
            continue
        last_prompt_state = ""

        if state == "search_blocked":
            raise ValueError("当前抖音页面提示访问受限或操作过于频繁，请稍后再试，或先手动处理页面提示。")

        if state == "search_empty":
            raise ValueError("当前关键词在抖音搜索页没有结果，请换一个更明确的关键词再试。")

        page.wait_for_timeout(2000)

    state, detail = detect_douyin_search_state(page, candidate_count_getter())
    raise ValueError(
        "等待抖音搜索页进入可采集状态超时。\n\n"
        f"当前检测结果：{detail}\n\n"
        "请确认：\n"
        "1. 已在 Edge 里完成登录\n"
        "2. 已处理验证码或滑块验证\n"
        "3. 页面里已经能看到搜索结果视频列表"
    )


def check_collection_interruption(
    page: Page,
    log: Callable[[str], None],
    wait_for_user_ready: Callable[[str, str], bool],
    candidate_count_getter: Callable[[], int],
) -> None:
    if dismiss_session_continue_prompt(page, log):
        page.wait_for_timeout(800)
        return

    state, detail = detect_douyin_search_state(page, candidate_count_getter())
    if state == "session_continue":
        if dismiss_session_continue_prompt(page, log):
            page.wait_for_timeout(800)
        return

    if state not in {"login_required", "verification_required", "search_blocked"}:
        return

    if state == "search_blocked":
        raise ValueError("当前抖音页面提示访问受限或操作过于频繁，请稍后再试，或先手动处理页面提示。")

    if state == "login_required":
        log("续采过程中检测到登录提示，请先在 Edge 浏览器里完成登录，确认已经看到搜索结果后再继续。")
    elif "拼图滑块" in detail or "滑块" in detail or "拼图" in detail:
        log("续采过程中检测到拼图滑块验证，请在 Edge 浏览器里拖动滑块完成验证，确认已经看到搜索结果后再继续。")
    elif "验证码中间页" in detail:
        log("续采过程中检测到验证码中间页。如果页面灰屏或一直加载，请先在 Edge 里按 Ctrl+F5 刷新；出现滑块后完成验证，确认已经看到搜索结果后再继续。")
    else:
        log("续采过程中检测到滑块、验证码或安全验证，请先在 Edge 浏览器里完成验证，确认已经看到搜索结果后再继续。")

    if not wait_for_user_ready(state, detail):
        raise ValueError("你取消了采集流程。")

    page.wait_for_timeout(1500)
    ensure_douyin_search_ready(page, log, wait_for_user_ready, candidate_count_getter)
    log("验证处理完成，继续从当前搜索页接着采集。")


def launch_context(
    playwright: Playwright,
    edge_path: Path,
    profile_dir: Path,
    log: Callable[[str], None] | None = None,
) -> BrowserContext:
    profile_dir.mkdir(parents=True, exist_ok=True)
    if log is not None:
        write_debug(log, f"准备启动新的自动化 Edge persistent context：profile_dir={profile_dir}", echo=False)
    try:
        return playwright.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            executable_path=str(edge_path),
            headless=False,
            viewport={"width": 1440, "height": 980},
            args=["--start-maximized"],
        )
    except Exception as exc:
        message = str(exc)
        profile_busy_signals = [
            "ProcessSingleton",
            "Target page, context or browser has been closed",
            "browser has been closed",
        ]
        if any(signal in message for signal in profile_busy_signals):
            raise ValueError(
                "自动化 Edge 启动失败，可能是项目 Edge 资料目录正在被另一个 Edge 窗口占用。"
                "请关闭刚才用于登录、验证或搜索的 Edge 窗口后再重试。"
            ) from exc
        raise


def prepare_douyin_search_page(
    keyword: str,
    log: Callable[[str], None] | None = None,
    wait_for_user_ready: Callable[[str, str], bool] | None = None,
) -> str:
    ui_log = log or (lambda _text: None)
    wait_callback = wait_for_user_ready or (lambda _state, _detail: True)
    edge_path = find_edge()
    if edge_path is None:
        raise ValueError("未找到 Edge 浏览器，请先确认 Edge 已安装。")

    search_query = normalize_search_query(keyword)
    if not search_query:
        raise ValueError("请先输入关键词，或选择一段参考视频。")

    profile_dir = get_project_path("DOUYIN_EDGE_PROFILE_DIR", ".edge_profile_auto")
    existing_session = get_reusable_browser_session(profile_dir, ui_log)
    created_new_session = existing_session is None
    playwright_manager = None
    context: BrowserContext | None = None
    page: Page | None = None
    session: ActiveBrowserSession | None = None
    session_transferred = False

    try:
        if existing_session is not None:
            session = existing_session
            context = existing_session.context
            page = existing_session.page
            playwright_manager = existing_session.playwright_manager
            ui_log("复用当前自动化 Edge 标签页，准备登录/验证检查。")
        else:
            playwright_manager = sync_playwright()
            playwright = playwright_manager.start()
            context = launch_context(playwright, edge_path, profile_dir, ui_log)
            page = context.pages[0] if context.pages else context.new_page()
            session = ActiveBrowserSession(
                playwright_manager=playwright_manager,
                playwright=playwright,
                context=context,
                page=page,
                profile_dir=profile_dir,
                owner_thread_id=get_current_thread_id(),
            )
            ui_log("已启动自动化 Edge 标签页，准备登录/验证检查。")

        target_search_url = build_douyin_search_url(search_query)
        page.goto(target_search_url, wait_until="domcontentloaded", timeout=30000)
        try:
            page.bring_to_front()
        except Exception:
            pass
        page.wait_for_timeout(1200)

        ui_log("已打开自动化 Edge 搜索页。")
        ui_log("如果抖音出现登录、滑块或验证码，请先在浏览器里处理。")
        ensure_douyin_search_ready(page, ui_log, wait_callback, lambda: 0)
        keep_browser_session_alive(session, ui_log)
        session_transferred = True
        return f"登录和验证状态检查通过，当前搜索页已准备好：{search_query}"
    except Exception as exc:
        browser_closed = is_browser_closed_error(exc)
        if browser_closed:
            discard_browser_session(profile_dir, "浏览器窗口已被关闭", ui_log)
        if page is not None and not browser_closed:
            try:
                state, detail = detect_douyin_search_state(page, 0)
            except Exception:
                state, detail = "unknown", "无法读取当前搜索页状态"
            try:
                save_failure_artifacts(
                    page,
                    ui_log,
                    "prepare_search_page",
                    state,
                    detail,
                    candidate_count=0,
                    cookies_count=safe_context_cookie_count(context) if context is not None else 0,
                    error=exc,
                )
            except Exception:
                pass
            if session is not None:
                keep_browser_session_alive(session, ui_log)
                session_transferred = True
                ui_log("搜索页检查未完成，但自动化 Edge 标签页已保留，方便你继续处理登录或验证。")
        raise
    finally:
        if playwright_manager is not None and not session_transferred and created_new_session:
            try:
                if session is not None:
                    stop_playwright_for_session(session, ui_log)
                else:
                    exit_method = getattr(playwright_manager, "__exit__", None)
                    if callable(exit_method):
                        exit_method(None, None, None)
            except Exception:
                pass


def collect_candidates_from_douyin(
    keyword: str,
    log: Callable[[str], None],
    wait_for_user_ready: Callable[[str, str], bool],
    max_collected_candidates: int | None = None,
    scroll_rounds: int | None = None,
    initial_candidates: list[CandidateVideo] | None = None,
    continue_existing_search: bool = False,
    resume_search_url: str | None = None,
) -> tuple[list[CandidateVideo], list[dict], ActiveBrowserSession]:
    edge_path = find_edge()
    if edge_path is None:
        raise ValueError("未找到 Edge 浏览器，请先确认 Edge 已安装。")

    collected: dict[str, CandidateVideo] = {}
    cookies: list[dict] = []
    profile_dir = get_project_path("DOUYIN_EDGE_PROFILE_DIR", ".edge_profile_auto")
    for candidate in initial_candidates or []:
        if candidate.aweme_id:
            merge_candidate(collected, candidate)
    initial_candidate_count = len(collected)
    effective_scroll_rounds = max(1, int(scroll_rounds or DEFAULT_SCROLL_ROUNDS))
    write_debug(
        log,
        (
            f"候选采集参数：keyword={keyword} profile_dir={profile_dir} "
            f"initial_candidates={initial_candidate_count} continue_existing_search={continue_existing_search} "
            f"scroll_rounds={effective_scroll_rounds} legacy_max_collected_candidates={max_collected_candidates or ''}"
        ),
    )
    if initial_candidate_count:
        log(f"已载入上一轮候选 {initial_candidate_count} 条，本轮会继续追加采集并自动去重。")

    existing_session = get_reusable_browser_session(profile_dir, log)
    if existing_session is not None:
        playwright_manager = existing_session.playwright_manager
        playwright = existing_session.playwright
        session_transferred = True
    else:
        playwright_manager = sync_playwright()
        playwright = playwright_manager.start()
        session_transferred = False
    attempt_range = range(1, 4)

    try:
        for attempt in attempt_range:
            context: BrowserContext | None = None
            page: Page | None = None
            response_handler: Callable[[Any], None] | None = None
            try:
                if existing_session is not None and attempt == 1:
                    context = existing_session.context
                    page = existing_session.page
                else:
                    if playwright is None:
                        playwright_manager = sync_playwright()
                        playwright = playwright_manager.start()
                        session_transferred = False
                    context = launch_context(playwright, edge_path, profile_dir, log)
                    page = context.pages[0] if context.pages else context.new_page()

                def on_response(response) -> None:
                    try:
                        content_type = response.headers.get("content-type", "")
                        if "application/json" not in content_type:
                            return
                        if not is_search_response_url(response.url):
                            return
                        data = response.json()
                        extract_candidates_from_json(data, collected)
                    except Exception:
                        pass

                response_handler = on_response
                page.on("response", response_handler)
                target_search_url = build_douyin_search_url(keyword)
                ready_already_confirmed = False
                if existing_session is not None and continue_existing_search:
                    current_url = safe_page_url(page)
                    state, detail = detect_douyin_search_state(page, len(collected))
                    write_debug(
                        log,
                        f"续采前页面检查：url={current_url} state={state} detail={detail}",
                        echo=False,
                    )
                    if state == "search_ready" or ("/search/" in current_url and collected):
                        ready_already_confirmed = True
                        log("继续采集：保持当前搜索页，不刷新、不重新打开搜索结果页，直接从当前位置接着采集。")
                        try:
                            page.bring_to_front()
                        except Exception:
                            pass
                    elif state in {"login_required", "verification_required", "session_continue"}:
                        log("继续采集：当前页面需要先处理登录或验证，处理完成后会接着当前页面继续。")
                    elif resume_search_url:
                        log("当前自动化 Edge 不在上次搜索页，正在恢复到上一轮搜索结果页。")
                        page.goto(resume_search_url, wait_until="domcontentloaded", timeout=30000)
                    else:
                        log("当前自动化 Edge 不在搜索页，正在重新打开搜索结果页。")
                        page.goto(target_search_url, wait_until="domcontentloaded", timeout=30000)
                else:
                    page.goto(target_search_url, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(2500)

                if ready_already_confirmed:
                    log("当前搜索页已确认可采集，跳过重新打开和完整验证检查，开始续采。")
                else:
                    log("已打开自动化 Edge 搜索页。")
                    log("如果抖音出现登录、滑块或验证码，请先在浏览器里处理。")
                    ensure_douyin_search_ready(page, log, wait_for_user_ready, lambda: len(collected))

                page.wait_for_timeout(2500)
                log(f"开始滚动采集搜索结果，本轮计划滚动 {effective_scroll_rounds} 轮。")
                for round_index in range(1, effective_scroll_rounds + 1):
                    dismiss_session_continue_prompt(page, log)
                    if not scroll_search_results(page, log):
                        page.mouse.wheel(0, 1800)
                    page.wait_for_timeout(1200)
                    check_collection_interruption(page, log, wait_for_user_ready, lambda: len(collected))
                    log(f"滚动采集进度：第 {round_index}/{effective_scroll_rounds} 轮，当前候选约 {len(collected)} 条。")

                links = page.eval_on_selector_all(
                    'a[href*="/video/"]',
                    "els => els.map(e => e.href).filter(Boolean)",
                )
                for href in links:
                    aweme_id = href.rstrip("/").split("/")[-1]
                    merge_candidate(
                        collected,
                        CandidateVideo(
                            aweme_id=aweme_id,
                            url=href,
                            title="",
                            author="",
                            likes=0,
                            duration_seconds=0,
                            thumbnail_url="",
                        ),
                    )

                cookies = context.cookies()
                write_debug(log, f"采集结束时 cookies 数量：{len(cookies)}")
                session = ActiveBrowserSession(
                    playwright_manager=playwright_manager,
                    playwright=playwright if playwright is not None else existing_session.playwright if existing_session is not None else None,
                    context=context,
                    page=page,
                    profile_dir=profile_dir,
                    owner_thread_id=get_current_thread_id(),
                )
                session_transferred = True
                candidates = [
                    item
                    for item in collected.values()
                    if item.url and item.likes and item.duration_seconds and item.thumbnail_url
                ]
                if response_handler is not None:
                    try:
                        page.remove_listener("response", response_handler)
                    except Exception:
                        pass
                    response_handler = None
                new_candidate_count = max(0, len(candidates) - initial_candidate_count)
                log(f"已抓到候选视频 {len(candidates)} 条，本轮新增约 {new_candidate_count} 条。")
                log(f"其中带原始 aweme JSON 的候选有 {sum(1 for item in candidates if item.raw_aweme_json)} 条。")
                write_debug(log, "候选视频 ID：" + ", ".join(item.aweme_id for item in candidates[:20]))
                return candidates, cookies, session
            except Exception as exc:
                if page is not None and response_handler is not None:
                    try:
                        page.remove_listener("response", response_handler)
                    except Exception:
                        pass
                    response_handler = None

                browser_closed = is_browser_closed_error(exc)
                existing_context = existing_session.context if existing_session is not None else None
                if browser_closed and existing_session is not None and context is existing_context:
                    log("检测到自动化 Edge 已被用户关闭，已清理会话记录，下次会重新打开搜索页。")
                    discard_browser_session(profile_dir, "浏览器窗口已被用户关闭", log)
                    stop_playwright_for_session(existing_session, log)
                    existing_session = None
                    context = None
                    page = None
                    playwright_manager = None
                    playwright = None
                    session_transferred = False
                if context is not None and context is not existing_context:
                    if page is not None and not browser_closed:
                        kept_session = ActiveBrowserSession(
                            playwright_manager=playwright_manager,
                            playwright=playwright if playwright is not None else existing_session.playwright if existing_session is not None else None,
                            context=context,
                            page=page,
                            profile_dir=profile_dir,
                            owner_thread_id=get_current_thread_id(),
                        )
                        keep_browser_session_alive(kept_session, log)
                        session_transferred = True
                        log("流程遇到问题，但自动化 Edge 窗口已保留，方便你查看当前页面并继续处理。")
                    else:
                        try:
                            context.close()
                        except Exception:
                            pass

                if browser_closed and attempt < 3:
                    log("检测到浏览器窗口被关闭，正在重新打开搜索页继续。")
                    write_debug(log, f"验证后浏览器关闭，准备第 {attempt + 1} 次重开采集：{exc}", echo=False)
                    continue

                if page is not None:
                    try:
                        state, detail = detect_douyin_search_state(page, len(collected))
                    except Exception:
                        state, detail = "unknown", "浏览器页面已经关闭，无法读取最终页面状态"
                    save_failure_artifacts(
                        page,
                        log,
                        "collect_candidates",
                        state,
                        detail,
                        candidate_count=len(collected),
                        cookies_count=safe_context_cookie_count(context) if context is not None else 0,
                        error=exc,
                    )
                raise
    finally:
        # 成功或可恢复异常会把会话交给 GUI 生命周期管理；只有启动失败且未交接时才回收。
        if playwright_manager is not None and not session_transferred:
            try:
                if playwright is not None:
                    playwright.stop()
                else:
                    exit_method = getattr(playwright_manager, "__exit__", None)
                    if callable(exit_method):
                        exit_method(None, None, None)
            except Exception:
                pass

    raise ValueError("没有抓到可用候选视频，请在抖音页面多停留或多滚动一点再试。")


def rank_candidates_by_similarity(
    candidates: list[CandidateVideo],
    reference_video_path: str,
    similarity_threshold: float,
    profile_dir: Path,
    cookies: list[dict],
    log: Callable[[str], None],
    max_duration_seconds: int | None = None,
    browser_session: ActiveBrowserSession | None = None,
) -> list[CandidateVideo]:
    reference_frames = extract_reference_frames(reference_video_path)
    cookie_header = build_cookie_header(cookies)
    profile = build_keyword_profile(str(get_log_context(log).get("keyword") or ""))
    log("正在拆分关键词并提取可用搜索线索。")
    content_filtered = prepare_candidates_for_content_scoring(
        candidates,
        profile,
        log,
        max_duration_seconds=max_duration_seconds,
        allow_keyword_fallback=True,
    )
    shortlisted = content_filtered[:MAX_CANDIDATES_FOR_SIMILARITY]
    if not shortlisted:
        return []

    matched: list[CandidateVideo] = []
    download_fail_count = 0
    for index, candidate in enumerate(shortlisted, start=1):
        try:
            try:
                candidate.cover_score = best_similarity(reference_frames, candidate.thumbnail_url) if candidate.thumbnail_url else 0.0
            except Exception as exc:
                candidate.cover_score = 0.0
                write_debug(log, f"封面相似度计算失败：{candidate.aweme_id} / {exc}", echo=False)
            with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as temp_file:
                temp_path = Path(temp_file.name)
            try:
                download_candidate_video(
                    candidate,
                    temp_path,
                    cookie_header,
                    profile_dir,
                    log,
                    browser_session=browser_session,
                )
                file_size = temp_path.stat().st_size if temp_path.exists() else 0
                if file_size < 10240:
                    log(f"  警告：候选视频下载后文件仅 {file_size} 字节，可能下载不完整。")
                candidate_frames = extract_frames_from_local_video(temp_path)
                try:
                    ocr_frames = extract_ocr_frames_from_local_video(temp_path)
                    enhance_candidate_with_video_text_layers(candidate, ocr_frames, profile, log)
                except Exception as exc:
                    write_debug(log, f"候选视频字幕/OCR 增强失败：{candidate.aweme_id} / {exc}", echo=False)
                video_similarity = compute_video_similarity(reference_frames, candidate_frames)
                candidate.visual_score = round(video_similarity * 0.75 + candidate.cover_score * 0.25, 4)
            finally:
                try:
                    temp_path.unlink(missing_ok=True)
                except Exception:
                    pass
        except Exception as exc:
            download_fail_count += 1
            log(
                f"  候选视频下载/比对失败 [{index}/{len(shortlisted)}]："
                f"{candidate.author or '未知'} / {candidate.title[:20]} / 错误：{exc}"
            )
            continue
        matched.append(candidate)
        log(
            f"已完成 {index}/{len(shortlisted)} 条候选评分："
            f"{candidate.author or '未知博主'} / 内容分 {candidate.content_score:.2f} / 画面分 {candidate.visual_score:.2f} "
            f"/ 字幕命中 {join_hits(candidate.speech_hits)} / OCR命中 {join_hits(candidate.ocr_hits)} "
            f"/ 时长 {format_seconds(candidate.duration_seconds)}"
        )

    normalize_likes_scores(matched)
    final_matched: list[CandidateVideo] = []
    for candidate in matched:
        compute_final_score(candidate)
        if candidate.final_score >= similarity_threshold:
            candidate.filter_reason = ""
            final_matched.append(candidate)
        else:
            candidate.filter_reason = f"综合分低于阈值 {similarity_threshold:.2f}"

    final_matched.sort(key=lambda item: (-item.final_score, -item.visual_score, -item.content_score, -item.likes))
    if download_fail_count > 0:
        log(f"注意：有 {download_fail_count} 条候选因下载失败被跳过，可能是 cookies 过期或 CDN 拒绝。")
    log(f"参考视频相似度重排完成，保留 {len(final_matched)} 条候选。")
    write_debug(
        log,
        "综合分前十候选：\n"
        + "\n".join(
            (
                f"{item.author or '未知博主'} | final={item.final_score:.2f} "
                f"| content={item.content_score:.2f} | visual={item.visual_score:.2f} "
                f"| likes={item.likes_score:.2f} | speech={join_hits(item.speech_hits)} "
                f"| ocr={join_hits(item.ocr_hits)} | title={item.title[:60]}"
            )
            for item in final_matched[:10]
        ),
    )
    return final_matched


def prepare_candidates_for_content_scoring(
    candidates: list[CandidateVideo],
    profile: KeywordProfile,
    log: Callable[[str], None],
    max_duration_seconds: int | None = None,
    allow_keyword_fallback: bool = False,
) -> list[CandidateVideo]:
    duration_limit = max(1, int(max_duration_seconds or MAX_SINGLE_VIDEO_DURATION))
    duration_filtered: list[CandidateVideo] = []
    duration_excluded = 0
    for item in candidates:
        if 0 < item.duration_seconds <= duration_limit:
            duration_filtered.append(item)
        else:
            duration_excluded += 1
            item.filter_reason = f"时长超过 {duration_limit} 秒"

    for item in duration_filtered:
        hydrate_candidate_speech_texts_from_aweme(item, log)
        score_candidate_content(item, profile)

    duration_filtered.sort(key=lambda item: (-item.content_score, -item.likes))
    enhance_candidates_with_ocr(duration_filtered, profile, log)
    duration_filtered.sort(key=lambda item: (-item.content_score, -item.likes))
    write_debug(
        log,
        "内容分前十候选：\n"
        + "\n".join(
            (
                f"{item.author or '未知博主'} | content={item.content_score:.2f} "
                f"| speech={join_hits(item.speech_hits)} | ocr={join_hits(item.ocr_hits)} "
                f"| title={item.title[:60]}"
            )
            for item in duration_filtered[:10]
        ),
    )

    content_filtered: list[CandidateVideo] = []
    low_content_excluded = 0
    weak_only_excluded = 0
    negative_excluded = 0
    for item in duration_filtered:
        if item.content_score < MIN_CONTENT_SCORE:
            low_content_excluded += 1
            item.filter_reason = f"内容分低于 {MIN_CONTENT_SCORE:.2f}"
            continue
        if not has_primary_keyword_signal(item) and item.content_score < max(MIN_CONTENT_SCORE + 0.05, 0.20):
            weak_only_excluded += 1
            item.filter_reason = "只有弱文本线索，未进入严格内容筛选"
            continue
        if item.negative_hits and item.content_score < NEGATIVE_CONTENT_FLOOR:
            negative_excluded += 1
            item.filter_reason = f"命中明显负向词且内容分低于 {NEGATIVE_CONTENT_FLOOR:.2f}"
            continue
        content_filtered.append(item)

    log(
        f"原始候选共有 {len(candidates)} 条；"
        f"时长过滤（<= {duration_limit} 秒）后保留 {len(duration_filtered)} 条，"
        f"过滤掉 {duration_excluded} 条。"
    )
    if low_content_excluded > 0:
        log(f"内容分低于 {MIN_CONTENT_SCORE:.2f} 的候选过滤掉 {low_content_excluded} 条。")
    if weak_only_excluded > 0:
        log(f"只有弱文本线索的候选过滤掉 {weak_only_excluded} 条。")
    if negative_excluded > 0:
        log(f"命中明显负向词且内容分低于 {NEGATIVE_CONTENT_FLOOR:.2f} 的候选过滤掉 {negative_excluded} 条。")
    log(f"通过内容硬过滤的候选共有 {len(content_filtered)} 条。")
    if not content_filtered and allow_keyword_fallback:
        relaxed_floor = max(0.06, MIN_CONTENT_SCORE * 0.5)
        fallback_candidates = [
            item
            for item in duration_filtered
            if (
                (has_primary_keyword_signal(item) or item.content_score >= relaxed_floor)
                and not (item.negative_hits and item.content_score < NEGATIVE_CONTENT_FLOOR)
            )
        ]
        if fallback_candidates:
            log(
                "严格内容过滤后没有候选，已切换为宽松筛选，"
                f"保留 {len(fallback_candidates)} 条有关键词线索的候选。"
            )
            for item in fallback_candidates:
                item.filter_reason = ""
            return fallback_candidates
    return content_filtered


def rank_candidates_by_keyword(
    candidates: list[CandidateVideo],
    log: Callable[[str], None],
    max_duration_seconds: int | None = None,
) -> list[CandidateVideo]:
    profile = build_keyword_profile(str(get_log_context(log).get("keyword") or ""))
    log("正在拆分关键词并提取可用搜索线索。")
    content_filtered = prepare_candidates_for_content_scoring(
        candidates,
        profile,
        log,
        max_duration_seconds=max_duration_seconds,
        allow_keyword_fallback=True,
    )
    if not content_filtered:
        return []

    normalize_likes_scores(content_filtered)
    for candidate in content_filtered:
        compute_keyword_mode_score(candidate)

    content_filtered.sort(key=lambda item: (-item.final_score, -item.content_score, -item.likes))
    log(f"按关键词完成排序的候选共有 {len(content_filtered)} 条。")
    log(f"筛选排序完成，保留 {len(content_filtered)} 条候选。")
    write_debug(
        log,
        "关键词模式前十候选：\n"
        + "\n".join(
            (
                f"{item.author or '未知博主'} | final={item.final_score:.2f} "
                f"| content={item.content_score:.2f} | likes={item.likes_score:.2f} "
                f"| speech={join_hits(item.speech_hits)} | ocr={join_hits(item.ocr_hits)} "
                f"| title={item.title[:60]}"
            )
            for item in content_filtered[:10]
        ),
    )
    return content_filtered


def select_videos_to_download(
    candidates: list[CandidateVideo],
    *,
    max_duration_seconds: int | None = None,
    max_download_count: int | None = None,
) -> list[CandidateVideo]:
    duration_limit = max(1, int(max_duration_seconds or MAX_SINGLE_VIDEO_DURATION))
    download_limit = max(1, int(max_download_count or MAX_DOWNLOAD_COUNT))
    filtered = [item for item in candidates if 0 < item.duration_seconds <= duration_limit]
    filtered.sort(key=lambda item: (-item.final_score, -item.content_score, -item.likes))
    selected: list[CandidateVideo] = []
    author_counts: dict[str, int] = {}
    for item in filtered:
        author_key = normalize_text(item.author)
        if author_key and author_counts.get(author_key, 0) >= MAX_DOWNLOADS_PER_AUTHOR:
            continue
        if author_key:
            author_counts[author_key] = author_counts.get(author_key, 0) + 1
        selected.append(item)
        if len(selected) >= download_limit:
            break
    if not selected:
        raise ValueError(f"没有找到同时满足排序和 {duration_limit} 秒以内时长要求的视频。")
    return selected


def download_selected_videos(
    keyword: str,
    selected: list[CandidateVideo],
    cookies: list[dict],
    profile_dir: Path,
    log: Callable[[str], None],
    browser_session: ActiveBrowserSession | None = None,
) -> Path:
    log("正在准备下载环境。")

    session_paths = get_session_paths(log)
    output_dir = Path(session_paths["output_dir"])
    output_dir.mkdir(parents=True, exist_ok=True)

    video_dir = output_dir / "视频文件"
    video_dir.mkdir(exist_ok=True)
    cookie_file = output_dir / "douyin_cookies.txt"
    write_netscape_cookies(cookies, cookie_file)
    log(f"登录状态已准备（已记录 {len(cookies)} 条状态信息）。")
    write_debug(log, build_cookie_debug_summary(cookies, cookie_file), echo=False)

    last_error: Exception | None = None

    log("正在尝试优先下载方式。")
    try:
        download_by_direct_play_urls(selected, video_dir, profile_dir, cookies, log, browser_session=browser_session)
        write_download_outputs(output_dir, selected)
        log("优先下载方式成功。")
        return output_dir
    except Exception as exc:
        last_error = exc
        log(f"优先下载方式失败：{summarize_download_error(exc)}")
        write_debug(
            log,
            (
                "优先下载方式失败详情：\n"
                f"错误类型：{type(exc).__name__}\n"
                f"错误内容：{exc}\n"
                f"{traceback.format_exc().rstrip()}"
            ),
            echo=False,
        )

    log("优先下载暂未成功，开始尝试备用下载方式。")
    strategies = build_cookie_strategies(cookie_file, profile_dir, browser_session=browser_session, log=log)
    for strategy_name, strategy_options in strategies:
        log(f"正在尝试备用下载策略：{strategy_name}")
        write_debug(log, describe_download_strategy(strategy_name, strategy_options), echo=False)
        try:
            download_with_strategy(selected, video_dir, strategy_options, log)
            log(f"备用下载策略成功：{strategy_name}")
            write_download_outputs(output_dir, selected)
            return output_dir
        except Exception as exc:
            last_error = exc
            summary = summarize_download_error(exc)
            log(f"备用下载策略失败：{strategy_name} / {summary}")
            write_debug(
                log,
                (
                    f"备用下载策略失败详情：{strategy_name}\n"
                    f"错误类型：{type(exc).__name__}\n"
                    f"错误内容：{exc}\n"
                    f"{traceback.format_exc().rstrip()}"
                ),
                echo=False,
            )

    if last_error is None:
        raise ValueError("下载失败，但没有拿到具体错误。")
    error_text = str(last_error)
    if "Fresh cookies" in error_text or "cookies" in error_text.lower():
        raise ValueError(
            "下载失败：当前登录状态已经失效。\n\n"
            "请尝试以下步骤：\n"
            "1. 打开浏览器，手动登录抖音并能正常播放视频\n"
            "2. 关闭程序，重新启动\n"
            "3. 确保在程序打开的页面中，搜索结果能正常显示"
        ) from last_error
    raise ValueError(
        f"下载失败：{last_error}\n\n"
        "请尝试：\n"
        "1. 确保浏览器已登录抖音\n"
        "2. 检查网络连接是否正常\n"
        "3. 重新打开程序后再试"
    ) from last_error


def build_cookie_strategies(
    cookie_file: Path,
    profile_dir: Path,
    browser_session: ActiveBrowserSession | None = None,
    log: Callable[[str], None] | None = None,
) -> list[tuple[str, dict]]:
    base = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "http_headers": {
            "Referer": "https://www.douyin.com/",
            "Origin": "https://www.douyin.com",
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/136.0.0.0 Safari/537.36"
            ),
        },
        "extractor_args": {"douyin": {"webpage_download_basename": ["web"]}},
        "ignoreerrors": False,
    }
    if log is not None:
        base["logger"] = YtDlpLogBridge(log)
    strategies: list[tuple[str, dict]] = []

    strategies.append(
        (
            "备用下载方式一",
            {
                **base,
                "cookiefile": str(cookie_file),
            },
        )
    )

    if profile_dir.exists() and browser_session is None:
        strategies.append(
            (
                "备用下载方式二",
                {
                    **base,
                    "cookiesfrombrowser": ("edge", str(profile_dir), None, None),
                },
            )
        )
    elif profile_dir.exists() and log is not None:
        log("当前浏览器仍在运行，备用下载将使用已准备好的登录状态。")
        write_debug(log, "已跳过直接读取正在使用的浏览器资料，避免资料占用或解密失败。", echo=False)

    if browser_session is None:
        strategies.append(
            (
                "备用下载方式三",
                {
                    **base,
                    "cookiesfrombrowser": ("edge", None, None, None),
                },
            )
        )
    elif log is not None:
        write_debug(log, "当前自动化浏览器仍在运行，已跳过读取系统 Edge 登录信息。", echo=False)
    return strategies


class YtDlpLogBridge:
    def __init__(self, log: Callable[[str], None]) -> None:
        self.log = log

    def debug(self, message: str) -> None:
        write_debug(self.log, f"yt-dlp debug: {message}", echo=False)

    def warning(self, message: str) -> None:
        write_debug(self.log, f"yt-dlp warning: {message}", echo=False)

    def error(self, message: str) -> None:
        write_debug(self.log, f"yt-dlp error: {message}", echo=False)


def build_cookie_debug_summary(cookies: list[dict], cookie_file: Path) -> str:
    domains: dict[str, int] = {}
    names: list[str] = []
    for cookie in cookies:
        domain = str(cookie.get("domain") or "未知域名")
        domains[domain] = domains.get(domain, 0) + 1
        name = str(cookie.get("name") or "").strip()
        if name:
            names.append(name)
    domain_summary = ", ".join(f"{domain}:{count}" for domain, count in sorted(domains.items())[:12])
    name_summary = ", ".join(unique_ordered(names)[:30])
    return (
        f"登录状态导出摘要：cookie_file={cookie_file} count={len(cookies)}\n"
        f"domains={domain_summary or '无'}\n"
        f"cookie_names={name_summary or '无'}"
    )


def describe_download_strategy(strategy_name: str, strategy_options: dict) -> str:
    if strategy_options.get("cookiefile"):
        cookie_source = f"导出的登录状态文件：{strategy_options.get('cookiefile')}"
    elif strategy_options.get("cookiesfrombrowser"):
        cookie_source = f"浏览器登录状态：{strategy_options.get('cookiesfrombrowser')}"
    else:
        cookie_source = "无登录状态来源"
    return f"下载策略详情：{strategy_name} / {cookie_source}"


def summarize_download_error(error: Exception) -> str:
    text = str(error or "")
    lowered = text.lower()
    if "fresh cookies" in lowered or "not necessarily logged in" in lowered:
        return "下载器认为当前登录状态不足，程序将继续尝试备用下载方式。"
    if "failed to decrypt with dpapi" in lowered or "dpapi" in lowered:
        return "读取本机浏览器登录状态失败，通常是浏览器资料被占用或系统解密权限不一致。"
    if "http error 403" in lowered or "forbidden" in lowered or "http 403" in lowered:
        return "平台拒绝了当前下载请求，可能需要重新完成登录或验证。"
    if "http error 401" in lowered or "unauthorized" in lowered or "http 401" in lowered:
        return "当前登录状态不可用，可能需要重新登录。"
    if "timed out" in lowered or "timeout" in lowered:
        return "下载请求超时，可能是网络或平台响应较慢。"
    if "unsupported url" in lowered or "no suitable extractor" in lowered:
        return "下载器暂不支持当前链接格式，程序将继续尝试备用下载方式。"
    return text[:300] if text else "未知下载错误"


def download_with_strategy(
    selected: list[CandidateVideo],
    video_dir: Path,
    strategy_options: dict,
    log: Callable[[str], None],
) -> None:
    options = {
        **strategy_options,
        "outtmpl": str(video_dir / "%(uploader)s - %(title).80s [%(id)s].%(ext)s"),
    }
    with YoutubeDL(options) as ydl:
        for index, candidate in enumerate(selected, start=1):
            log(f"正在下载第 {index}/{len(selected)} 条：{candidate.author or '未知博主'} / {candidate.title}")
            try:
                ydl.extract_info(candidate.url, download=True)
            except DownloadError as exc:
                write_debug(
                    log,
                    (
                        "yt-dlp 单条下载失败：\n"
                        f"aweme_id={candidate.aweme_id}\n"
                        f"url={candidate.url}\n"
                        f"author={candidate.author}\n"
                        f"title={candidate.title}\n"
                        f"error={exc}"
                    ),
                    echo=False,
                )
                raise DownloadError(f"{candidate.title} 下载失败：{summarize_download_error(exc)}") from exc


def resolve_play_url_for_candidate(
    candidate: CandidateVideo,
    profile_dir: Path,
    log: Callable[[str], None],
    browser_session: ActiveBrowserSession | None = None,
) -> str:
    raw_urls = extract_play_urls_from_aweme(candidate.raw_aweme_json)
    if raw_urls:
        set_candidate_play_urls(candidate, raw_urls)
        write_debug(log, "采集阶段解析到的候选地址：\n" + "\n".join(raw_urls[:10]))
        log(
            f"已从采集到的 aweme JSON 解析播放地址："
            f"{candidate.author or '未知博主'} / 候选地址 {len(raw_urls)} 个"
        )
        return candidate.play_url

    if browser_session is None:
        raise ValueError("需要当前自动化 Edge 会话解析候选详情页，请先打开抖音搜索页后再继续。")
    if not is_browser_session_alive(browser_session, log):
        stop_playwright_for_session(browser_session, log)
        discard_browser_session(profile_dir, "浏览器窗口已被关闭", log)
        raise ValueError("检测到浏览器窗口已被关闭，程序将重新打开搜索页继续。")

    captured_urls: list[str] = []
    captured_seen: set[str] = set()
    matched_aweme: dict[str, Any] | None = None

    page = browser_session.context.new_page()
    attach_native_dialog_handler(page, log)
    response_handler: Callable[[Any], None] | None = None
    try:
        def on_response(response) -> None:
            nonlocal matched_aweme
            try:
                content_type = response.headers.get("content-type", "")
                if "application/json" not in content_type:
                    return
                data = response.json()
                matched = find_aweme_by_id(data, candidate.aweme_id)
                if matched is None:
                    return
                matched_aweme = matched
                for url in extract_play_urls_from_aweme(matched):
                    append_candidate_url(captured_urls, captured_seen, url, prefer_play_variant=False)
            except Exception:
                pass

        response_handler = on_response
        page.on("response", response_handler)
        write_debug(log, f"复用当前自动化 Edge context 打开候选详情页：{candidate.url}", echo=False)
        page.goto(candidate.url, wait_until="domcontentloaded", timeout=30000)
        for _ in range(12):
            dismiss_session_continue_prompt(page, log)
            page.wait_for_timeout(1000)
    except Exception as exc:
        if is_browser_closed_error(exc):
            stop_playwright_for_session(browser_session, log)
            discard_browser_session(profile_dir, "浏览器窗口已被关闭", log)
            raise ValueError("检测到浏览器窗口已被关闭，程序将重新打开搜索页继续。") from exc
        state, detail = detect_douyin_search_state(page)
        save_failure_artifacts(
            page,
            log,
            "resolve_play_url",
            state,
            detail,
            candidate_count=1,
            error=exc,
            extra={"aweme_id": candidate.aweme_id, "candidate_url": candidate.url},
        )
        raise
    finally:
        if response_handler is not None:
            try:
                page.remove_listener("response", response_handler)
            except Exception:
                pass
        try:
            page.close()
        except Exception:
            pass

    if matched_aweme is not None:
        merge_aweme_into_candidate(candidate, matched_aweme)

    if not captured_urls:
        raise ValueError(f"没有解析到播放地址：{candidate.title}")
    set_candidate_play_urls(candidate, captured_urls)
    write_debug(log, "详情页解析到的候选地址：\n" + "\n".join(captured_urls[:10]))
    log(
        f"已从候选详情页解析播放地址："
        f"{candidate.author or '未知博主'} / 候选地址 {len(captured_urls)} 个"
    )
    return candidate.play_url


def sanitize_filename(text: str, fallback: str) -> str:
    normalized = " ".join((text.strip() or fallback).split())
    cleaned = "".join(ch if ch not in '<>:"/\\|?*' and ord(ch) >= 32 else "_" for ch in normalized)
    return cleaned[:80].strip(" .") or fallback


def build_cookie_header(cookies: list[dict]) -> str:
    pairs = []
    for cookie in cookies:
        name = str(cookie.get("name") or "")
        value = str(cookie.get("value") or "")
        if name:
            pairs.append(f"{name}={value}")
    return "; ".join(pairs)


def build_request_headers(cookie_header: str, range_value: str = "bytes=0-") -> dict[str, str]:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/136.0.0.0 Safari/537.36"
        ),
        "Referer": "https://www.douyin.com/",
        "Origin": "https://www.douyin.com",
        "Accept": "*/*",
        "Accept-Encoding": "identity",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Connection": "keep-alive",
    }
    if range_value:
        headers["Range"] = range_value
    if cookie_header:
        headers["Cookie"] = cookie_header
    return headers


def is_probable_video_content_type(content_type: str) -> bool:
    lowered = (content_type or "").lower()
    return any(
        marker in lowered
        for marker in ("video/", "application/octet-stream", "binary/octet-stream", "application/mp4")
    )


def is_video_file_readable(path: Path) -> bool:
    capture = cv2.VideoCapture(path)
    if not capture.isOpened():
        capture.release()
        return False
    frame_count = int(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    success, frame = capture.read()
    capture.release()
    return frame_count > 0 and success and frame is not None


def probe_play_url(url: str, cookie_header: str) -> tuple[bool, str]:
    request = Request(url, headers=build_request_headers(cookie_header, "bytes=0-65535"))
    try:
        with urlopen(request, timeout=30) as response:
            status = int(getattr(response, "status", response.getcode()))
            content_type = str(response.headers.get("Content-Type") or "")
            content_length = to_int(response.headers.get("Content-Length"), 0)
            sample = response.read(16384)

        if status not in (200, 206):
            return False, f"HTTP {status}"
        if not is_probable_video_content_type(content_type):
            return False, f"响应类型不是视频：{content_type or '未知'}"
        if content_length and content_length < MIN_PROBE_BYTES:
            return False, f"响应内容过小：{content_length} 字节"
        if len(sample) < MIN_PROBE_BYTES:
            return False, f"响应采样过小：{len(sample)} 字节"
        return True, f"HTTP {status} / {content_type or '未知类型'}"
    except Exception as exc:
        return False, str(exc)


def ensure_candidate_play_urls(
    candidate: CandidateVideo,
    profile_dir: Path,
    log: Callable[[str], None],
    browser_session: ActiveBrowserSession | None = None,
) -> list[str]:
    if candidate.play_urls:
        return candidate.play_urls

    if candidate.play_url:
        set_candidate_play_urls(candidate, [candidate.play_url])
        return candidate.play_urls

    resolved = resolve_play_url_for_candidate(candidate, profile_dir, log, browser_session=browser_session)
    set_candidate_play_urls(candidate, [resolved, *candidate.play_urls])
    return candidate.play_urls


def select_working_play_url(
    candidate: CandidateVideo,
    cookie_header: str,
    profile_dir: Path,
    log: Callable[[str], None],
    browser_session: ActiveBrowserSession | None = None,
) -> str:
    candidate_urls = ensure_candidate_play_urls(candidate, profile_dir, log, browser_session=browser_session)
    errors: list[str] = []
    for index, url in enumerate(candidate_urls, start=1):
        ok, message = probe_play_url(url, cookie_header)
        if ok:
            remaining = [item for item in candidate_urls if item != url]
            candidate.play_url = url
            candidate.play_urls = [url, *remaining]
            log(
                f"已验证播放地址可用："
                f"{candidate.author or '未知博主'} / 地址 {index}/{len(candidate_urls)} / {message}"
            )
            return url
        errors.append(f"{index}. {message}")
        log(f"  地址探测失败 [{index}/{len(candidate_urls)}]：{message}")

    raise ValueError("没有可用的播放地址。 " + " | ".join(errors[:3]))


def download_candidate_video(
    candidate: CandidateVideo,
    target: Path,
    cookie_header: str,
    profile_dir: Path,
    log: Callable[[str], None],
    *,
    validate_readable: bool = False,
    browser_session: ActiveBrowserSession | None = None,
) -> str:
    candidate_urls = ensure_candidate_play_urls(candidate, profile_dir, log, browser_session=browser_session)
    write_debug(
        log,
        "准备下载的候选地址：\n" + "\n".join(f"{index}. {url}" for index, url in enumerate(candidate_urls, start=1)),
    )
    errors: list[str] = []
    for index, url in enumerate(candidate_urls, start=1):
        ok, message = probe_play_url(url, cookie_header)
        if not ok:
            errors.append(f"{index}. 探测失败：{message}")
            log(f"  地址探测失败 [{index}/{len(candidate_urls)}]：{message}")
            continue
        try:
            if target.exists():
                target.unlink(missing_ok=True)
            direct_download_file(url, target, cookie_header, validate_readable=validate_readable)
            remaining = [item for item in candidate_urls if item != url]
            candidate.play_url = url
            candidate.play_urls = [url, *remaining]
            log(
                f"已使用可用播放地址完成下载："
                f"{candidate.author or '未知博主'} / 地址 {index}/{len(candidate_urls)}"
            )
            return url
        except Exception as exc:
            errors.append(f"{index}. 下载失败：{exc}")
            log(f"  地址下载失败 [{index}/{len(candidate_urls)}]：{exc}")
            try:
                target.unlink(missing_ok=True)
            except Exception:
                pass

    raise ValueError("所有候选播放地址都不可用。 " + " | ".join(errors[:3]))


def direct_download_file(url: str, target: Path, cookie_header: str, *, validate_readable: bool = False) -> None:
    headers = build_request_headers(cookie_header)

    request = Request(url, headers=headers)
    try:
        with urlopen(request, timeout=120) as response, target.open("wb") as file:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                file.write(chunk)
    except Exception as exc:
        file_size = target.stat().st_size if target.exists() else 0
        if file_size < MIN_PROBE_BYTES:
            raise ValueError(
                f"下载失败（文件仅 {file_size} 字节）：{exc}\n"
                f"可能原因：抖音 CDN 拒绝了请求（缺签名或 cookies 过期）。"
            ) from exc
        raise

    file_size = target.stat().st_size if target.exists() else 0
    if file_size < MIN_VALID_VIDEO_BYTES:
        raise ValueError(f"下载后的文件过小，仅 {file_size} 字节。")
    if validate_readable and not is_video_file_readable(target):
        raise ValueError("下载后的文件无法被识别为可读视频。")


def download_by_direct_play_urls(
    selected: list[CandidateVideo],
    video_dir: Path,
    profile_dir: Path,
    cookies: list[dict],
    log: Callable[[str], None],
    browser_session: ActiveBrowserSession | None = None,
) -> None:
    cookie_header = build_cookie_header(cookies)
    success_count = 0
    for index, candidate in enumerate(selected, start=1):
        log(f"正在直连下载第 {index}/{len(selected)} 条：{candidate.author or '未知博主'} / {candidate.title}")
        try:
            filename = f"{sanitize_filename(candidate.author, '未知博主')} - {sanitize_filename(candidate.title, '未命名视频')} [{candidate.aweme_id}].mp4"
            target = video_dir / filename
            download_candidate_video(
                candidate,
                target,
                cookie_header,
                profile_dir,
                log,
                validate_readable=True,
                browser_session=browser_session,
            )
            success_count += 1
        except Exception as exc:
            log(f"  直连下载失败 [{index}/{len(selected)}]：{exc}")
            continue
    if success_count == 0:
        raise ValueError("所有直连下载都失败了，没有成功下载任何视频。")


def write_download_outputs(output_dir: Path, selected: list[CandidateVideo]) -> None:
    with (output_dir / "博主名单.txt").open("w", encoding="utf-8") as file:
        for candidate in selected:
            file.write(f"{candidate.author}\n")

    with (output_dir / "下载明细.csv").open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(
            [
                "博主",
                "标题",
                "点赞数",
                "时长",
                "内容分",
                "画面分",
                "点赞分",
                "综合分",
                "关键词命中",
                "别名命中",
                "场景词命中",
                "字幕/语音命中",
                "OCR命中",
                "字幕/语音来源",
                "字幕/语音文本",
                "负向词命中",
                "过滤原因",
                "链接",
            ]
        )
        for candidate in selected:
            writer.writerow(
                [
                    candidate.author,
                    candidate.title,
                    candidate.likes,
                    format_seconds(candidate.duration_seconds),
                    f"{candidate.content_score:.2f}",
                    f"{candidate.visual_score:.2f}",
                    f"{candidate.likes_score:.2f}",
                    f"{candidate.final_score:.2f}",
                    join_hits(candidate.keyword_hits),
                    join_hits(candidate.alias_hits),
                    join_hits(candidate.context_hits),
                    join_hits(candidate.speech_hits),
                    join_hits(candidate.ocr_hits),
                    join_hits(candidate.speech_sources),
                    truncate_text(" | ".join(candidate.speech_texts), 220),
                    join_hits(candidate.negative_hits),
                    candidate.filter_reason,
                    candidate.url,
                ]
            )


def write_netscape_cookies(cookies: list[dict], path: Path) -> None:
    lines = ["# Netscape HTTP Cookie File", "# This file is generated automatically."]
    seen: set[tuple[str, str]] = set()
    for cookie in cookies:
        domain = str(cookie.get("domain") or "")
        if not domain:
            continue
        # 去掉端口号（如 www.douyin.com:443 → www.douyin.com）
        if ":" in domain:
            domain = domain.rsplit(":", 1)[0]
        # Netscape 格式要求子域名匹配用前导点
        if not domain.startswith("."):
            domain = "." + domain
        name = str(cookie.get("name") or "")
        value = str(cookie.get("value") or "")
        if not name:
            continue
        # 去重
        dedup_key = (domain, name)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        include_subdomains = "TRUE"
        path_value = str(cookie.get("path") or "/")
        if not path_value.startswith("/"):
            path_value = "/" + path_value
        secure = "TRUE" if cookie.get("secure") else "FALSE"
        expires_raw = cookie.get("expires")
        try:
            expires = int(expires_raw or 0)
        except Exception:
            expires = 0
        if expires < 0:
            # Netscape cookie format does not accept negative expiry.
            # Session cookies should be written as 0 so yt-dlp will not skip them.
            expires = 0
        lines.append(
            "\t".join(
                [
                    domain,
                    include_subdomains,
                    path_value,
                    secure,
                    str(expires),
                    name,
                    value,
                ]
            )
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def process_search_and_download(
    keyword: str | None = None,
    reference_video_path: str | None = None,
    similarity_threshold: float = 0.72,
    log: Callable[[str], None] | None = None,
    wait_for_user_ready: Callable[[str, str], bool] | None = None,
    session_timestamp: str | None = None,
    max_collected_candidates: int | None = None,
    scroll_rounds: int | None = None,
    max_duration_seconds: int | None = None,
    max_download_count: int | None = None,
    author_blacklist: set[str] | None = None,
    author_blacklist_path: str | None = None,
    continue_previous: bool = False,
) -> Path:
    ui_log = log or (lambda _text: None)
    wait_callback = wait_for_user_ready or (lambda _state, _detail: True)
    clean_keyword = normalize_search_query(keyword or "")
    clean_reference = str(reference_video_path or "").strip()
    if clean_reference and not Path(clean_reference).exists():
        raise ValueError("参考视频不存在，请重新选择。")

    search_query = build_search_query(clean_keyword, clean_reference)
    search_mode = (
        "keyword_and_reference"
        if clean_keyword and clean_reference
        else "reference_only"
        if clean_reference
        else "keyword_only"
    )

    previous_state = get_active_task_state()
    same_previous = is_same_active_task(previous_state, search_query, clean_reference)
    should_continue = bool(previous_state and same_previous)
    if continue_previous and not should_continue:
        ui_log("没有找到可续采的同一任务，本次将按新任务开始。")

    effective_timestamp = previous_state.timestamp if should_continue and previous_state is not None else session_timestamp
    runtime_log = create_pipeline_logger(search_query, ui_log, session_timestamp=effective_timestamp)
    update_log_context(
        runtime_log,
        keyword=search_query,
        original_keyword=clean_keyword,
        search_query=search_query,
        search_mode=search_mode,
        reference_video_path=clean_reference,
        similarity_threshold=similarity_threshold if clean_reference else None,
        author_blacklist_path=author_blacklist_path,
    )
    write_debug(
        runtime_log,
        (
            f"流程参数：keyword={clean_keyword}\n"
            f"search_query={search_query}\n"
            f"reference_video_path={clean_reference}\n"
            f"search_mode={search_mode}\n"
            f"continue_previous={continue_previous}\n"
            f"same_previous={should_continue}\n"
            f"scroll_rounds={scroll_rounds or DEFAULT_SCROLL_ROUNDS}\n"
            f"max_duration_seconds={max_duration_seconds or MAX_SINGLE_VIDEO_DURATION}\n"
            f"max_download_count={max_download_count or MAX_DOWNLOAD_COUNT}\n"
            f"author_blacklist_size={len(author_blacklist or set())}"
        ),
    )

    if should_continue:
        runtime_log("检测到同一任务的历史状态，本次会复用原浏览器窗口、原时间戳目录，并跳过已下载视频。")
    else:
        runtime_log("开始新任务。")
    if clean_reference and not clean_keyword:
        runtime_log(f"已从参考视频文件名提取搜索词：{search_query}")

    session: ActiveBrowserSession | None = None
    try:
        runtime_log("开始打开抖音并收集候选视频。")
        initial_candidates = previous_state.last_candidates if should_continue and previous_state is not None else None
        downloaded_urls = previous_state.downloaded_urls if should_continue and previous_state is not None else set()
        candidates, cookies, session = collect_candidates_from_douyin(
            search_query,
            runtime_log,
            wait_callback,
            max_collected_candidates=max_collected_candidates,
            scroll_rounds=scroll_rounds,
            initial_candidates=initial_candidates,
            continue_existing_search=should_continue,
            resume_search_url=previous_state.last_search_url if should_continue and previous_state is not None else None,
        )
        profile_dir = session.profile_dir
        if not candidates:
            raise ValueError("没有抓到可用候选视频，请在抖音页面多停留或多滚动一点再试。")
        candidates = filter_candidates_by_author_blacklist(
            candidates,
            author_blacklist,
            runtime_log,
            stage_label="候选排序前",
        )
        update_active_task_state(
            keyword=clean_keyword,
            search_query=search_query,
            reference_video_path=clean_reference,
            log=runtime_log,
            session=session,
            candidates=candidates,
            selected=[],
            previous_state=previous_state if should_continue else None,
        )
        keep_browser_session_alive(session, runtime_log)
        candidates_for_ranking = filter_previously_downloaded_candidates(candidates, set(downloaded_urls), runtime_log)
        if not candidates_for_ranking:
            raise ValueError("本次没有新的可下载候选，请在当前搜索页继续向下滚动后再试。")

        write_debug(runtime_log, f"采集结果：candidates={len(candidates)} cookies={len(cookies)} profile_dir={profile_dir}")

        if clean_reference:
            runtime_log("正在根据参考视频做画面相似度重排。")
            ranked = rank_candidates_by_similarity(
                candidates_for_ranking,
                clean_reference,
                similarity_threshold,
                profile_dir,
                cookies,
                runtime_log,
                max_duration_seconds=max_duration_seconds,
                browser_session=session,
            )
            if not ranked:
                raise ValueError("没有找到与参考视频足够相似的候选。可以补充关键词，或把相似度阈值调低一点。")
            runtime_log("开始按内容、画面相似度和点赞权重挑选最终下载视频。")
        else:
            runtime_log("开始按关键词进行内容相关性排序。")
            ranked = rank_candidates_by_keyword(candidates_for_ranking, runtime_log, max_duration_seconds=max_duration_seconds)
            if not ranked:
                raise ValueError("没有找到内容足够相关的候选。可以换一个更明确的关键词再试。")
            runtime_log("开始按关键词相关性和点赞权重挑选最终下载视频。")

        ranked = filter_candidates_by_author_blacklist(
            ranked,
            author_blacklist,
            runtime_log,
            stage_label="最终下载前",
        )
        ranked = filter_previously_downloaded_candidates(ranked, set(downloaded_urls), runtime_log)
        if not ranked:
            raise ValueError("排序后的候选已经没有新的可下载视频，请继续采集更多候选。")

        selected = select_videos_to_download(
            ranked,
            max_duration_seconds=max_duration_seconds,
            max_download_count=max_download_count,
        )
        duration_limit = max(1, int(max_duration_seconds or MAX_SINGLE_VIDEO_DURATION))
        runtime_log(
            "已选中 "
            f"{len(selected)} 条视频，"
            f"最高综合分 {selected[0].final_score:.2f}，"
            f"全部时长都在 {format_duration_limit_label_for(duration_limit)} 以内。"
        )
        write_debug(runtime_log, "最终选中视频 ID：" + ", ".join(item.aweme_id for item in selected))
        write_debug(
            runtime_log,
            "最终选中候选详情：\n"
            + "\n".join(
                (
                    f"{item.author or '未知博主'} | final={item.final_score:.2f} "
                    f"| content={item.content_score:.2f} | visual={item.visual_score:.2f} "
                    f"| likes={item.likes_score:.2f} | speech={join_hits(item.speech_hits)} "
                    f"| title={item.title[:80]}"
                )
                for item in selected
            ),
        )

        output_dir = download_selected_videos(
            search_query,
            selected,
            cookies,
            profile_dir,
            runtime_log,
            browser_session=session,
        )
        runtime_log(f"下载完成，结果已保存到：{output_dir}")
        update_active_task_state(
            keyword=clean_keyword,
            search_query=search_query,
            reference_video_path=clean_reference,
            log=runtime_log,
            session=session,
            candidates=candidates,
            selected=selected,
            previous_state=previous_state if should_continue else None,
        )
        keep_browser_session_alive(session, runtime_log)
        session = None
        return output_dir
    except Exception as exc:
        runtime_log.exception("下载流程失败", exc)
        raise
    finally:
        if session is not None:
            keep_browser_session_alive(session, runtime_log)


def process_reference_video_and_download(
    keyword: str,
    reference_video_path: str,
    similarity_threshold: float,
    log: Callable[[str], None],
    wait_for_user_ready: Callable[[str, str], bool],
    session_timestamp: str | None = None,
    max_collected_candidates: int | None = None,
    scroll_rounds: int | None = None,
    max_duration_seconds: int | None = None,
    max_download_count: int | None = None,
    author_blacklist: set[str] | None = None,
    author_blacklist_path: str | None = None,
) -> Path:
    return process_search_and_download(
        keyword=keyword,
        reference_video_path=reference_video_path,
        similarity_threshold=similarity_threshold,
        log=log,
        wait_for_user_ready=wait_for_user_ready,
        session_timestamp=session_timestamp,
        max_collected_candidates=max_collected_candidates,
        scroll_rounds=scroll_rounds,
        max_duration_seconds=max_duration_seconds,
        max_download_count=max_download_count,
        author_blacklist=author_blacklist,
        author_blacklist_path=author_blacklist_path,
    )
    if not keyword.strip():
        raise ValueError("请先输入关键词。")
    if not reference_video_path.strip():
        raise ValueError("请先选择参考视频。")
    if not Path(reference_video_path).exists():
        raise ValueError("参考视频不存在，请重新选择。")
    runtime_log = create_pipeline_logger(keyword, log, session_timestamp=session_timestamp)
    update_log_context(
        runtime_log,
        keyword=keyword,
        reference_video_path=reference_video_path,
        similarity_threshold=similarity_threshold,
        author_blacklist_path=author_blacklist_path,
    )
    write_debug(
        runtime_log,
        (
            f"流程参数：keyword={keyword}\n"
            f"reference_video_path={reference_video_path}\n"
            f"similarity_threshold={similarity_threshold}\n"
            f"max_collected_candidates={max_collected_candidates or MAX_COLLECTED_CANDIDATES}\n"
            f"max_duration_seconds={max_duration_seconds or MAX_SINGLE_VIDEO_DURATION}\n"
            f"max_download_count={max_download_count or MAX_DOWNLOAD_COUNT}\n"
            f"author_blacklist_size={len(author_blacklist or set())}"
        ),
    )

    session: ActiveBrowserSession | None = None
    output_dir: Path | None = None
    try:
        runtime_log("开始打开抖音并收集候选视频。")
        candidates, cookies, session = collect_candidates_from_douyin(
            keyword,
            runtime_log,
            wait_for_user_ready,
            max_collected_candidates=max_collected_candidates,
        )
        profile_dir = session.profile_dir
        if not candidates:
            raise ValueError("没有抓到可用候选视频，请在抖音页面多停留或多滚动一点再试。")
        candidates = filter_candidates_by_author_blacklist(
            candidates,
            author_blacklist,
            runtime_log,
            stage_label="候选排序前",
        )
        if not candidates:
            raise ValueError("候选视频在黑名单过滤后已经为空，请调整关键词或黑名单。")

        write_debug(runtime_log, f"采集结果：candidates={len(candidates)} cookies={len(cookies)} profile_dir={profile_dir}")

        runtime_log("正在根据参考视频做画面相似度重排。")
        matched = rank_candidates_by_similarity(
            candidates,
            reference_video_path,
            similarity_threshold,
            profile_dir,
            cookies,
            runtime_log,
            max_duration_seconds=max_duration_seconds,
        )
        if not matched:
            raise ValueError("没有找到与参考视频足够相似的候选。可以换关键词，或把相似度阈值调低一点。")

        runtime_log("开始按点赞排序挑选最终下载视频。")
        matched = filter_candidates_by_author_blacklist(
            matched,
            author_blacklist,
            runtime_log,
            stage_label="最终下载前",
        )
        if not matched:
            raise ValueError("排序后的候选在黑名单过滤后已经为空，请调整关键词或黑名单。")
        selected = select_videos_to_download(
            matched,
            max_duration_seconds=max_duration_seconds,
            max_download_count=max_download_count,
        )
        runtime_log(
            "已选中 "
            f"{len(selected)} 条视频，"
            f"最高综合分 {selected[0].final_score:.2f}，"
            f"全部时长都在 {format_duration_limit_label()} 以内。"
        )
        write_debug(runtime_log, "最终选中视频 ID：" + ", ".join(item.aweme_id for item in selected))
        write_debug(
            runtime_log,
            "最终选中候选详情：\n"
            + "\n".join(
                (
                    f"{item.author or '未知博主'} | final={item.final_score:.2f} "
                    f"| content={item.content_score:.2f} | visual={item.visual_score:.2f} "
                    f"| likes={item.likes_score:.2f} | speech={join_hits(item.speech_hits)} "
                    f"| title={item.title[:80]}"
                )
                for item in selected
            ),
        )

        output_dir = download_selected_videos(keyword, selected, cookies, profile_dir, runtime_log)
        runtime_log(f"下载完成，结果已保存到：{output_dir}")
        if session is not None:
            keep_browser_session_alive(session, runtime_log)
            session = None
        return output_dir
    except Exception as exc:
        runtime_log.exception("下载流程失败", exc)
        raise
    finally:
        if session is not None:
            keep_browser_session_alive(session, runtime_log)


def process_keyword_search_and_download(
    keyword: str,
    log: Callable[[str], None],
    wait_for_user_ready: Callable[[str, str], bool],
    session_timestamp: str | None = None,
    max_collected_candidates: int | None = None,
    scroll_rounds: int | None = None,
    max_duration_seconds: int | None = None,
    max_download_count: int | None = None,
    author_blacklist: set[str] | None = None,
    author_blacklist_path: str | None = None,
) -> Path:
    return process_search_and_download(
        keyword=keyword,
        reference_video_path=None,
        log=log,
        wait_for_user_ready=wait_for_user_ready,
        session_timestamp=session_timestamp,
        max_collected_candidates=max_collected_candidates,
        scroll_rounds=scroll_rounds,
        max_duration_seconds=max_duration_seconds,
        max_download_count=max_download_count,
        author_blacklist=author_blacklist,
        author_blacklist_path=author_blacklist_path,
    )
    if not keyword.strip():
        raise ValueError("请先输入关键词。")

    runtime_log = create_pipeline_logger(keyword, log, session_timestamp=session_timestamp)
    update_log_context(runtime_log, keyword=keyword, search_mode="keyword_only", author_blacklist_path=author_blacklist_path)
    write_debug(
        runtime_log,
        (
            f"流程参数：keyword={keyword}\n"
            "search_mode=keyword_only\n"
            f"max_collected_candidates={max_collected_candidates or MAX_COLLECTED_CANDIDATES}\n"
            f"max_duration_seconds={max_duration_seconds or MAX_SINGLE_VIDEO_DURATION}\n"
            f"max_download_count={max_download_count or MAX_DOWNLOAD_COUNT}\n"
            f"author_blacklist_size={len(author_blacklist or set())}"
        ),
    )

    session: ActiveBrowserSession | None = None
    output_dir: Path | None = None
    try:
        runtime_log("开始打开抖音并收集候选视频。")
        candidates, cookies, session = collect_candidates_from_douyin(
            keyword,
            runtime_log,
            wait_for_user_ready,
            max_collected_candidates=max_collected_candidates,
        )
        profile_dir = session.profile_dir
        if not candidates:
            raise ValueError("没有抓到可用候选视频，请在抖音页面多停留或多滚动一点再试。")
        candidates = filter_candidates_by_author_blacklist(
            candidates,
            author_blacklist,
            runtime_log,
            stage_label="候选排序前",
        )
        if not candidates:
            raise ValueError("候选视频在黑名单过滤后已经为空，请调整关键词或黑名单。")

        write_debug(runtime_log, f"采集结果：candidates={len(candidates)} cookies={len(cookies)} profile_dir={profile_dir}")

        runtime_log("开始按关键词进行内容相关性排序。")
        ranked = rank_candidates_by_keyword(candidates, runtime_log, max_duration_seconds=max_duration_seconds)
        if not ranked:
            raise ValueError("没有找到内容足够相关的候选。可以换一个更明确的关键词再试。")

        runtime_log("开始按关键词排序挑选最终下载视频。")
        ranked = filter_candidates_by_author_blacklist(
            ranked,
            author_blacklist,
            runtime_log,
            stage_label="最终下载前",
        )
        if not ranked:
            raise ValueError("排序后的候选在黑名单过滤后已经为空，请调整关键词或黑名单。")
        selected = select_videos_to_download(
            ranked,
            max_duration_seconds=max_duration_seconds,
            max_download_count=max_download_count,
        )
        runtime_log(
            "已选中 "
            f"{len(selected)} 条视频，"
            f"最高综合分 {selected[0].final_score:.2f}，"
            f"全部时长都在 {format_duration_limit_label()} 以内。"
        )
        write_debug(runtime_log, "最终选中视频 ID：" + ", ".join(item.aweme_id for item in selected))
        write_debug(
            runtime_log,
            "最终选中候选详情：\n"
            + "\n".join(
                (
                    f"{item.author or '未知博主'} | final={item.final_score:.2f} "
                    f"| content={item.content_score:.2f} | likes={item.likes_score:.2f} "
                    f"| speech={join_hits(item.speech_hits)} | title={item.title[:80]}"
                )
                for item in selected
            ),
        )

        output_dir = download_selected_videos(keyword, selected, cookies, profile_dir, runtime_log)
        runtime_log(f"下载完成，结果已保存到：{output_dir}")
        if session is not None:
            keep_browser_session_alive(session, runtime_log)
            session = None
        return output_dir
    except Exception as exc:
        runtime_log.exception("下载流程失败", exc)
        raise
    finally:
        if session is not None:
            keep_browser_session_alive(session, runtime_log)
