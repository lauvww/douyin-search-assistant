from __future__ import annotations

import importlib
import os
import re
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Callable

import tkinter as tk

from project_config import (
    build_keyword_session_paths,
    build_gui_log_path,
    ensure_desktop_shortcut,
    ensure_frozen_runtime_root_ready,
    ensure_runtime_directories,
    get_app_icon_path,
    get_env_file_path,
    get_env_load_error,
    get_config_float,
    get_config_int,
    get_project_path,
    get_runtime_root,
    is_frozen_runtime,
    save_env_overrides,
    set_runtime_root,
)


RUNTIME_IMPORT_CHECKS = [
    ("基础运行组件", "cv2"),
    ("基础运行组件", "numpy"),
    ("文件读取组件", "PIL"),
    ("浏览器组件", "playwright.sync_api"),
    ("内容识别组件", "rapidocr_onnxruntime"),
    ("下载组件", "yt_dlp"),
]


PROGRESS_STAGES = [
    ("environment", "环境检查", 8),
    ("prepare", "准备搜索条件", 16),
    ("open_edge", "打开浏览器", 28),
    ("verification", "等待登录 / 验证", 40),
    ("collect", "采集候选视频", 55),
    ("rank", "筛选和排序", 68),
    ("download", "下载视频", 84),
    ("write_outputs", "写入结果", 94),
    ("complete", "完成", 100),
]
VIDEO_FILE_SUFFIXES = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi"}
APP_TITLE = "抖音搜索与下载助手"
APP_VERSION = "v3.0.0"


def open_folder(path: Path) -> None:
    subprocess.Popen(["explorer", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def count_downloaded_video_files(output_dir: Path) -> int:
    video_dir = output_dir / "视频文件"
    if not video_dir.exists():
        return 0
    count = 0
    for path in video_dir.iterdir():
        try:
            if path.is_file() and path.suffix.lower() in VIDEO_FILE_SUFFIXES and path.stat().st_size > 0:
                count += 1
        except OSError:
            continue
    return count


def parse_auto_close_ms() -> int | None:
    raw_value = os.environ.get("DOUYIN_AUTOCLOSE_MS", "").strip()
    if not raw_value:
        return None
    try:
        value = int(raw_value)
    except ValueError:
        return None
    return value if value > 0 else None


def get_autotest_action() -> str:
    return os.environ.get("DOUYIN_AUTOTEST_ACTION", "").strip().lower()


def get_autotest_keyword() -> str:
    return os.environ.get("DOUYIN_AUTOTEST_KEYWORD", "").strip()


def sanitize_user_visible_text(text: str) -> str:
    normalized = str(text or "")
    replacements = [
        ("PlaywrightContextManager", "运行组件"),
        ("Playwright", "运行组件"),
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
        ("pipeline", "运行流程"),
        ("自动化 Edge", "浏览器"),
        ("msedge.exe", "浏览器"),
        ("msedge", "浏览器"),
        ("Edge", "浏览器"),
        ("ProcessSingleton", "浏览器占用"),
        ("TargetClosedError", "浏览器已关闭"),
        ("persistent context", "浏览器会话"),
        ("context", "浏览器会话"),
        ("Traceback", "错误详情"),
        ("pip install", "安装依赖"),
        ("CMD", "命令行窗口"),
        ("cmd", "命令行窗口"),
        ("DEBUG", "详细信息"),
        ("TRACE", "详细信息"),
    ]
    for source, target in replacements:
        normalized = normalized.replace(source, target)
    return normalized


class DouyinSearchApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(f"{APP_TITLE} {APP_VERSION}")
        icon_path = get_app_icon_path()
        if icon_path is not None:
            try:
                self.root.iconbitmap(str(icon_path))
            except tk.TclError:
                pass
        screen_width = self.root.winfo_screenwidth()
        screen_height = self.root.winfo_screenheight()
        initial_width = min(1360, max(920, screen_width - 80))
        initial_height = min(820, max(640, screen_height - 110))
        min_width = min(980, max(760, screen_width - 140))
        min_height = min(660, max(540, screen_height - 160))
        self.root.geometry(f"{initial_width}x{initial_height}")
        self.root.minsize(min_width, min_height)
        self.root.resizable(True, True)
        self.root.configure(bg="#f7f4ef")

        self.keyword_var = tk.StringVar()
        self.reference_video_var = tk.StringVar()
        configured_similarity = get_config_float("DOUYIN_SIMILARITY_THRESHOLD", 0.72) or 0.72
        self.similarity_var = tk.StringVar(value=f"{configured_similarity:g}")
        self.max_collected_candidates_var = tk.StringVar(value=str(get_config_int("DOUYIN_SCROLL_ROUNDS")))
        self.max_duration_var = tk.StringVar(value=str(get_config_int("DOUYIN_MAX_SINGLE_VIDEO_DURATION")))
        self.max_download_count_var = tk.StringVar(value=str(get_config_int("DOUYIN_MAX_DOWNLOAD_COUNT")))
        self.author_blacklist_path_var = tk.StringVar()
        self.author_blacklist_count_var = tk.StringVar(value="未加载黑名单")
        self.status_title_var = tk.StringVar(value="环境检查")
        self.status_detail_var = tk.StringVar(value="程序启动中，正在准备运行环境。")
        self.problem_var = tk.StringVar(value="当前没有需要处理的问题。")
        self.progress_var = tk.DoubleVar(value=0)
        self.collect_summary_var = tk.StringVar(value="候选采集：未开始")
        self.filter_summary_var = tk.StringVar(value="筛选过滤：未开始")
        self.download_summary_var = tk.StringVar(value="下载进度：未开始")
        self.output_summary_var = tk.StringVar(value="结果目录：未生成")
        self.latest_event_var = tk.StringVar(value="当前步骤：等待开始")
        self.runtime_root_var = tk.StringVar(value=f"保存位置：{get_runtime_root()}")

        self.pipeline_module = None
        self.is_running = False
        self.is_closing = False
        self.startup_ready = False
        self.browser_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="douyin-playwright")
        self.ui_log_path: Path | None = None
        self.current_session_timestamp: str | None = None
        self.last_output_dir: Path | None = None
        self.current_stage_key = "environment"
        self.current_stage_state = "active"
        self.stage_status_vars: dict[str, tk.StringVar] = {}
        self.stage_row_frames: dict[str, tk.Frame] = {}
        self.stage_label_widgets: dict[str, tk.Label] = {}
        self.stage_state_widgets: dict[str, tk.Label] = {}
        self.stage_progress_vars: dict[str, tk.DoubleVar] = {}
        self.stage_progress_widgets: dict[str, ttk.Progressbar] = {}
        self.progress_metric_frames: list[tk.Frame] = []
        self.progress_metric_labels: list[tk.Label] = []
        self.footer_buttons: list[tk.Button] = []
        self.compact_control_items: list[tk.Widget] = []
        self.author_blacklist_names: list[str] = []
        self.author_blacklist_set: set[str] = set()
        self.left_scroll_active = False
        self._responsive_job: str | None = None

        self._build_ui()
        self.refresh_button_states()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(80, self.run_startup_checks)

    def _build_ui(self) -> None:
        try:
            style = ttk.Style()
            style.theme_use("clam")
            style.configure(
                "Douyin.Horizontal.TProgressbar",
                troughcolor="#eadfce",
                background="#2f8f55",
                bordercolor="#eadfce",
                lightcolor="#2f8f55",
                darkcolor="#2f8f55",
            )
            style.configure(
                "Douyin.Error.Horizontal.TProgressbar",
                troughcolor="#eadfce",
                background="#c0392b",
                bordercolor="#eadfce",
                lightcolor="#c0392b",
                darkcolor="#c0392b",
            )
            style.configure(
                "Douyin.Small.Horizontal.TProgressbar",
                troughcolor="#e7ded1",
                background="#2f8f55",
                bordercolor="#e7ded1",
                lightcolor="#2f8f55",
                darkcolor="#2f8f55",
            )
        except Exception:
            pass

        self.root.grid_columnconfigure(0, weight=1)
        self.root.grid_rowconfigure(0, weight=0)
        self.root.grid_rowconfigure(1, weight=1)
        self.root.grid_rowconfigure(2, weight=0)

        top_shell = tk.Frame(self.root, bg="#f7f4ef", padx=24, pady=12)
        top_shell.grid(row=0, column=0, sticky="ew")

        title_row = tk.Frame(top_shell, bg="#f7f4ef")
        title_row.pack(fill="x")
        title_line = tk.Frame(title_row, bg="#f7f4ef")
        title_line.pack(fill="x")
        title = tk.Label(
            title_line,
            text=APP_TITLE,
            font=("Microsoft YaHei UI", 21, "bold"),
            fg="#1f1f1f",
            bg="#f7f4ef",
        )
        title.pack(side="left", anchor="w")
        version_label = tk.Label(
            title_line,
            text=APP_VERSION,
            font=("Microsoft YaHei UI", 10, "bold"),
            fg="#2f6f45",
            bg="#e4f3e8",
            padx=8,
            pady=2,
        )
        version_label.pack(side="left", padx=(10, 0), pady=(6, 0))

        subtitle = tk.Label(
            title_row,
            text="输入关键词、选择参考视频，或两者都提供。程序会打开浏览器，并在需要时提示你完成登录或验证。",
            font=("Microsoft YaHei UI", 11),
            fg="#5a5a5a",
            bg="#f7f4ef",
            pady=4,
            justify="left",
            wraplength=1180,
        )
        subtitle.pack(anchor="w")
        self.subtitle_label = subtitle

        top_progress = self._build_section(top_shell, "流程进度")
        self._build_progress_panel(top_progress)

        self.main_shell = tk.PanedWindow(
            self.root,
            orient=tk.HORIZONTAL,
            bg="#e3dacd",
            sashwidth=6,
            sashrelief="flat",
            bd=0,
            showhandle=False,
        )
        self.main_shell.grid(row=1, column=0, sticky="nsew", padx=24, pady=(0, 0))

        left_outer = tk.Frame(self.main_shell, bg="#f7f4ef", width=800)
        right_outer = tk.Frame(self.main_shell, bg="#f7f4ef", width=460)
        self.left_scroll_outer = left_outer
        self.right_panel_outer = right_outer
        self.main_shell.add(left_outer, minsize=500)
        self.main_shell.add(right_outer, minsize=300)

        wrapper = self._build_scrollable_region(left_outer, prefix="left")
        self.left_scroll_frame = wrapper

        form = self._build_section(wrapper, "搜索与运行配置")

        self._build_labeled_entry(form, "关键词", self.keyword_var)
        self._build_reference_picker(form)
        search_tip = tk.Label(
            form,
            text="关键词和参考视频至少提供一个。两个都提供时筛选更准确。",
            font=("Microsoft YaHei UI", 10),
            fg="#6a6258",
            bg="#fffdf9",
            justify="left",
            wraplength=940,
        )
        search_tip.pack(anchor="w", pady=(4, 0))
        self._build_compact_runtime_controls(form)
        self._build_runtime_root_picker(form)

        right_content = self._build_scrollable_region(right_outer, prefix="right")
        self._build_stage_progress_panel(right_content)
        self.root.bind_all("<MouseWheel>", self._on_global_mousewheel, add="+")
        self._build_footer_actions()
        self.set_stage("environment", "程序启动中，正在准备运行环境。")
        self.refresh_input_widgets()
        self.root.bind("<Configure>", self.schedule_responsive_layout)
        self.root.after(160, self.apply_responsive_layout)

    def _on_global_mousewheel(self, event: tk.Event) -> str | None:
        canvas = None
        if self._is_pointer_over_left_panel(event):
            canvas = getattr(self, "left_canvas", None)
        elif self._is_pointer_over_right_panel(event):
            canvas = getattr(self, "right_canvas", None)
        if canvas is None:
            return None
        try:
            if getattr(event, "delta", 0) == 0:
                return None
            units = -1 if event.delta > 0 else 1
            canvas.yview_scroll(units, "units")
            return "break"
        except tk.TclError:
            return None

    def _is_pointer_over_right_panel(self, event: tk.Event) -> bool:
        try:
            widget = self.root.winfo_containing(event.x_root, event.y_root)
            targets = {
                getattr(self, "right_panel_outer", None),
                getattr(self, "right_canvas", None),
                getattr(self, "right_scroll_inner", None),
            }
            while widget is not None:
                if widget in targets:
                    return True
                widget = widget.master
        except Exception:
            return False
        return False

    def _is_pointer_over_left_panel(self, event: tk.Event) -> bool:
        try:
            widget = self.root.winfo_containing(event.x_root, event.y_root)
            targets = {
                getattr(self, "left_scroll_outer", None),
                getattr(self, "left_canvas", None),
                getattr(self, "left_scroll_inner", None),
            }
            while widget is not None:
                if widget in targets:
                    return True
                widget = widget.master
        except Exception:
            return bool(getattr(self, "left_scroll_active", False))
        return False

    def _build_scrollable_region(self, parent: tk.Frame, prefix: str = "right") -> tk.Frame:
        container = tk.Frame(parent, bg="#f7f4ef")
        container.pack(fill="both", expand=True)

        canvas = tk.Canvas(container, bg="#f7f4ef", highlightthickness=0, bd=0)
        scrollbar = tk.Scrollbar(container, orient="vertical", command=canvas.yview)
        inner = tk.Frame(canvas, bg="#f7f4ef")
        window_id = canvas.create_window((0, 0), window=inner, anchor="nw")

        def update_scroll_region(_event: tk.Event | None = None) -> None:
            canvas.configure(scrollregion=canvas.bbox("all"))

        def sync_inner_width(event: tk.Event) -> None:
            canvas.itemconfigure(window_id, width=event.width)

        inner.bind("<Configure>", update_scroll_region)
        canvas.bind("<Configure>", sync_inner_width)
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        setattr(self, f"{prefix}_canvas", canvas)
        setattr(self, f"{prefix}_scrollbar", scrollbar)
        setattr(self, f"{prefix}_scroll_inner", inner)
        return inner

    def _build_section(self, parent: tk.Frame, title_text: str) -> tk.Frame:
        outer = tk.Frame(parent, bg="#f7f4ef")
        outer.pack(fill="x", pady=(14, 0))

        title = tk.Label(
            outer,
            text=title_text,
            font=("Microsoft YaHei UI", 13, "bold"),
            fg="#1f1f1f",
            bg="#f7f4ef",
        )
        title.pack(anchor="w", pady=(0, 8))

        body = tk.Frame(
            outer,
            bg="#fffdf9",
            padx=18,
            pady=16,
            highlightthickness=1,
            highlightbackground="#e3dacd",
        )
        body.pack(fill="x")
        return body

    def _build_footer_actions(self) -> None:
        footer = tk.Frame(self.root, bg="#efe7db", padx=24, pady=12)
        footer.grid(row=2, column=0, sticky="ew")
        self.footer_frame = footer

        self.open_button = tk.Button(
            footer,
            text="打开抖音并搜索",
            font=("Microsoft YaHei UI", 10, "bold"),
            bg="#111111",
            fg="#ffffff",
            activebackground="#252525",
            activeforeground="#ffffff",
            relief="flat",
            bd=0,
            padx=10,
            pady=10,
            command=self.open_search,
            cursor="hand2",
        )
        self.footer_buttons.append(self.open_button)

        self.download_button = tk.Button(
            footer,
            text="开始搜索并下载",
            font=("Microsoft YaHei UI", 10, "bold"),
            bg="#b54d20",
            fg="#ffffff",
            activebackground="#9f421a",
            activeforeground="#ffffff",
            relief="flat",
            bd=0,
            padx=10,
            pady=10,
            command=self.start_download_workflow,
            cursor="hand2",
        )
        self.footer_buttons.append(self.download_button)

        self.continue_button = tk.Button(
            footer,
            text="继续采集并下载",
            font=("Microsoft YaHei UI", 10, "bold"),
            bg="#2f6f4e",
            fg="#ffffff",
            activebackground="#265b40",
            activeforeground="#ffffff",
            relief="flat",
            bd=0,
            padx=10,
            pady=10,
            command=lambda: self.start_download_workflow(continue_requested=True),
            cursor="hand2",
        )
        self.footer_buttons.append(self.continue_button)

        self.close_browser_button = tk.Button(
            footer,
            text="结束浏览器会话",
            font=("Microsoft YaHei UI", 10),
            bg="#e8dfd1",
            fg="#222222",
            activebackground="#ddd2c2",
            activeforeground="#222222",
            relief="flat",
            bd=0,
            padx=10,
            pady=10,
            command=self.close_active_browser_session,
            cursor="hand2",
        )
        self.footer_buttons.append(self.close_browser_button)

        self.open_result_folder_button = tk.Button(
            footer,
            text="打开结果目录",
            font=("Microsoft YaHei UI", 10),
            bg="#e8dfd1",
            fg="#222222",
            activebackground="#ddd2c2",
            activeforeground="#222222",
            relief="flat",
            bd=0,
            padx=10,
            pady=10,
            command=self.open_result_folder,
            cursor="hand2",
        )
        self.footer_buttons.append(self.open_result_folder_button)

        self.open_log_folder_button = tk.Button(
            footer,
            text="打开运行记录",
            font=("Microsoft YaHei UI", 10),
            bg="#e8dfd1",
            fg="#222222",
            activebackground="#ddd2c2",
            activeforeground="#222222",
            relief="flat",
            bd=0,
            padx=10,
            pady=10,
            command=self.open_log_folder,
            cursor="hand2",
        )
        self.footer_buttons.append(self.open_log_folder_button)

        self.open_output_folder_button = tk.Button(
            footer,
            text="打开输出目录",
            font=("Microsoft YaHei UI", 10),
            bg="#e8dfd1",
            fg="#222222",
            activebackground="#ddd2c2",
            activeforeground="#222222",
            relief="flat",
            bd=0,
            padx=10,
            pady=10,
            command=self.open_output_folder,
            cursor="hand2",
        )
        self.footer_buttons.append(self.open_output_folder_button)
        self.footer_buttons = [
            self.open_button,
            self.download_button,
            self.continue_button,
            self.close_browser_button,
            self.open_output_folder_button,
            self.open_log_folder_button,
            self.open_result_folder_button,
        ]
        self.layout_footer_buttons()

    def schedule_responsive_layout(self, event: tk.Event | None = None) -> None:
        if event is not None and event.widget is not self.root:
            return
        if self._responsive_job is not None:
            try:
                self.root.after_cancel(self._responsive_job)
            except Exception:
                pass
        self._responsive_job = self.root.after(80, self.apply_responsive_layout)

    def apply_responsive_layout(self) -> None:
        self._responsive_job = None
        try:
            root_width = max(1, self.root.winfo_width())
            root_height = max(1, self.root.winfo_height())
        except tk.TclError:
            return

        horizontal_pad = 24 if root_width >= 1040 else 14
        try:
            self.main_shell.grid_configure(padx=horizontal_pad)
            self.footer_frame.configure(padx=horizontal_pad)
        except Exception:
            pass

        wrap_width = max(320, root_width - horizontal_pad * 2 - 80)
        for label in (getattr(self, "subtitle_label", None), getattr(self, "status_detail_label", None)):
            if label is not None:
                label.configure(wraplength=wrap_width)
        latest_label = getattr(self, "latest_event_label", None)
        if latest_label is not None:
            latest_label.configure(wraplength=max(260, min(760, wrap_width - 180)))

        self.layout_footer_buttons(root_width)
        self.layout_progress_metrics()
        self.layout_compact_controls()
        self.adjust_main_panes(root_width, root_height)

    def layout_footer_buttons(self, root_width: int | None = None) -> None:
        if not hasattr(self, "footer_frame"):
            return
        width = root_width or max(1, self.root.winfo_width())
        if width >= 1240:
            columns = 7
        elif width >= 940:
            columns = 4
        else:
            columns = 2

        for button in self.footer_buttons:
            button.grid_forget()
        for column in range(7):
            self.footer_frame.grid_columnconfigure(
                column,
                weight=1 if column < columns else 0,
                uniform="footer_actions" if column < columns else "",
            )
        for index, button in enumerate(self.footer_buttons):
            row = index // columns
            column = index % columns
            padx = (0, 8 if column < columns - 1 else 0)
            pady = (0, 8 if row == 0 and len(self.footer_buttons) > columns else 0)
            button.grid(row=row, column=column, sticky="ew", padx=padx, pady=pady)

    def layout_progress_metrics(self) -> None:
        if not hasattr(self, "metrics_frame"):
            return
        try:
            width = max(1, self.metrics_frame.winfo_width())
        except tk.TclError:
            return
        columns = 2 if width >= 430 else 1
        for column in range(2):
            self.metrics_frame.grid_columnconfigure(column, weight=1 if column < columns else 0)
        for index, frame in enumerate(self.progress_metric_frames):
            frame.grid_forget()
            row = index // columns
            column = index % columns
            frame.grid(
                row=row,
                column=column,
                sticky="ew",
                padx=(0, 8 if columns == 2 and column == 0 else 0),
                pady=(0, 8),
            )
        metric_wrap = max(180, width // columns - 42)
        for label in self.progress_metric_labels:
            label.configure(wraplength=metric_wrap)

    def layout_compact_controls(self) -> None:
        if not hasattr(self, "compact_runtime_row"):
            return
        try:
            width = max(1, self.compact_runtime_row.winfo_width())
        except tk.TclError:
            return
        item_count = max(1, len(self.compact_control_items))
        if width >= 640:
            columns = item_count
        elif width >= 520:
            columns = 3
        else:
            columns = 2

        for column in range(max(7, item_count + 1)):
            self.compact_runtime_row.grid_columnconfigure(column, weight=0)
        for index, widget in enumerate(self.compact_control_items):
            widget.grid_forget()
            row = index // columns
            column = index % columns
            widget.grid(row=row, column=column, sticky="w", padx=(0, 12), pady=(0, 10))

        if hasattr(self, "author_blacklist_summary_label"):
            try:
                self.author_blacklist_summary_label.pack_configure(anchor="w", pady=(6, 0))
            except tk.TclError:
                pass

    def adjust_main_panes(self, root_width: int, root_height: int) -> None:
        if not hasattr(self, "main_shell"):
            return
        try:
            pane_width = self.main_shell.winfo_width()
            if pane_width <= 1:
                self.root.after(80, self.apply_responsive_layout)
                return
            right_min = 300 if root_width < 1040 else 340
            left_min = 460 if root_width < 1040 else 560
            if pane_width < left_min + right_min:
                sash = max(360, pane_width - right_min)
            else:
                ratio = 0.58 if root_width >= 1180 else 0.54
                sash = int(pane_width * ratio)
                sash = max(left_min, min(sash, pane_width - right_min))
            self.main_shell.sash_place(0, sash, 0)

            right_width = max(260, pane_width - sash - 16)
            label_wrap = max(160, right_width - 130)
            for label in self.stage_label_widgets.values():
                label.configure(wraplength=label_wrap)
            if hasattr(self, "stage_hint_label"):
                self.stage_hint_label.configure(wraplength=max(220, right_width - 40))
        except Exception:
            return

    def _build_progress_panel(self, parent: tk.Frame) -> None:
        self.progress_bar = ttk.Progressbar(
            parent,
            orient="horizontal",
            mode="determinate",
            maximum=100,
            variable=self.progress_var,
            style="Douyin.Horizontal.TProgressbar",
        )
        self.progress_bar.pack(fill="x", pady=(0, 8))

        self.status_box = tk.Frame(parent, bg="#eef7f1", padx=12, pady=9)
        self.status_box.pack(fill="x")

        self.status_header = tk.Frame(self.status_box, bg="#eef7f1")
        self.status_header.pack(fill="x")
        self.status_header.grid_columnconfigure(0, weight=0)
        self.status_header.grid_columnconfigure(1, weight=1)
        self.status_title_label = tk.Label(
            self.status_header,
            textvariable=self.status_title_var,
            font=("Microsoft YaHei UI", 12, "bold"),
            fg="#124c2f",
            bg="#eef7f1",
            anchor="w",
        )
        self.status_title_label.grid(row=0, column=0, sticky="nw", padx=(0, 22))

        self.latest_event_label = tk.Label(
            self.status_header,
            textvariable=self.latest_event_var,
            font=("Microsoft YaHei UI", 10),
            fg="#2f6047",
            bg="#eef7f1",
            anchor="w",
            justify="left",
            wraplength=760,
        )
        self.latest_event_label.grid(row=0, column=1, sticky="ew")

        self.status_detail_label = tk.Label(
            self.status_box,
            textvariable=self.status_detail_var,
            font=("Microsoft YaHei UI", 10),
            fg="#2f6047",
            bg="#eef7f1",
            justify="left",
            wraplength=1180,
        )
        self.status_detail_label.pack(anchor="w", pady=(5, 0))

    def _build_stage_list(self, parent: tk.Frame) -> None:
        stage_list = tk.Frame(parent, bg="#fffdf9")
        stage_list.pack(fill="x")
        for index, (key, label_text, _percent) in enumerate(PROGRESS_STAGES, start=1):
            row = tk.Frame(stage_list, bg="#ffffff", padx=12, pady=7, highlightthickness=1, highlightbackground="#eee6da")
            row.pack(fill="x", pady=(0, 5))

            line = tk.Frame(row, bg="#ffffff")
            line.pack(fill="x")

            label = tk.Label(
                line,
                text=f"{index}. {label_text}",
                font=("Microsoft YaHei UI", 10, "bold"),
                fg="#222222",
                bg="#ffffff",
                anchor="w",
                justify="left",
                wraplength=260,
            )
            label.pack(side="left", fill="x", expand=True)

            status_var = tk.StringVar(value="待开始")
            status = tk.Label(
                line,
                textvariable=status_var,
                font=("Microsoft YaHei UI", 10),
                fg="#6a6258",
                bg="#ffffff",
                anchor="e",
                width=12,
            )
            status.pack(side="right")

            self.stage_status_vars[key] = status_var
            self.stage_row_frames[key] = row
            self.stage_label_widgets[key] = label
            self.stage_state_widgets[key] = status

            if key in {"collect", "rank", "download"}:
                progress_var = tk.DoubleVar(value=0)
                bar = ttk.Progressbar(
                    row,
                    orient="horizontal",
                    mode="determinate",
                    maximum=100,
                    variable=progress_var,
                    style="Douyin.Small.Horizontal.TProgressbar",
                )
                bar.pack(fill="x", pady=(7, 0))
                self.stage_progress_vars[key] = progress_var
                self.stage_progress_widgets[key] = bar

    def _build_stage_progress_panel(self, parent: tk.Frame) -> None:
        panel = tk.Frame(parent, bg="#fffdf9", padx=16, pady=14, highlightthickness=1, highlightbackground="#e3dacd")
        panel.pack(fill="both", expand=True)

        header = tk.Frame(panel, bg="#fffdf9")
        header.pack(fill="x", pady=(0, 8))

        title = tk.Label(
            header,
            text="阶段进度",
            font=("Microsoft YaHei UI", 13, "bold"),
            fg="#1f1f1f",
            bg="#fffdf9",
        )
        title.pack(side="left")

        open_log_button = tk.Button(
            header,
            text="打开运行记录",
            font=("Microsoft YaHei UI", 10),
            bg="#e8dfd1",
            fg="#222222",
            activebackground="#ddd2c2",
            activeforeground="#222222",
            relief="flat",
            bd=0,
            padx=12,
            pady=7,
            cursor="hand2",
            command=self.open_log_folder,
        )
        open_log_button.pack(side="right")

        metrics = tk.Frame(panel, bg="#fffdf9")
        metrics.pack(fill="x", pady=(0, 10))
        self.metrics_frame = metrics
        metrics.grid_columnconfigure(0, weight=1)
        metrics.grid_columnconfigure(1, weight=1)
        self._build_progress_metric(metrics, self.collect_summary_var, 0, 0)
        self._build_progress_metric(metrics, self.filter_summary_var, 0, 1)
        self._build_progress_metric(metrics, self.download_summary_var, 1, 0)
        self._build_progress_metric(metrics, self.output_summary_var, 1, 1)

        self._build_stage_list(panel)

        hint = tk.Label(
            panel,
            text="详细记录会自动保存；这里仅显示当前阶段和需要关注的状态。",
            font=("Microsoft YaHei UI", 9),
            fg="#8a7b68",
            bg="#fffdf9",
        )
        hint.pack(anchor="w", pady=(8, 0))
        self.stage_hint_label = hint

    def _build_progress_metric(self, parent: tk.Frame, variable: tk.StringVar, row: int, column: int) -> None:
        frame = tk.Frame(parent, bg="#ffffff", padx=10, pady=8, highlightthickness=1, highlightbackground="#eee6da")
        frame.grid(row=row, column=column, sticky="ew", padx=(0, 8 if column == 0 else 0), pady=(0, 8))
        label = tk.Label(
            frame,
            textvariable=variable,
            font=("Microsoft YaHei UI", 10),
            fg="#3f372e",
            bg="#ffffff",
            anchor="w",
            justify="left",
            wraplength=240,
        )
        label.pack(fill="x")
        self.progress_metric_frames.append(frame)
        self.progress_metric_labels.append(label)

    def _build_problem_panel(self, parent: tk.Frame) -> None:
        self.problem_frame = tk.Frame(parent, bg="#f6f1e8", padx=14, pady=12)
        self.problem_frame.pack(fill="x")

        self.problem_label = tk.Label(
            self.problem_frame,
            textvariable=self.problem_var,
            font=("Microsoft YaHei UI", 10),
            fg="#5f503a",
            bg="#f6f1e8",
            justify="left",
            wraplength=930,
        )
        self.problem_label.pack(anchor="w", fill="x")

    def _create_ui_log_path(self) -> Path | None:
        try:
            suffix = "exe" if is_frozen_runtime() else "source"
            return build_gui_log_path(f"gui_{suffix}")
        except Exception:
            return None

    def _switch_to_keyword_session_log(self, keyword: str) -> str | None:
        try:
            session_paths = build_keyword_session_paths(keyword)
            log_dir = Path(session_paths["log_dir"])
            log_dir.mkdir(parents=True, exist_ok=True)
            self.current_session_timestamp = str(session_paths["timestamp"])
            self.ui_log_path = log_dir / "gui.log"
            return self.current_session_timestamp
        except Exception:
            self.current_session_timestamp = None
            return None

    def _build_labeled_entry(self, parent: tk.Frame, label_text: str, variable: tk.StringVar) -> None:
        bg = str(parent.cget("bg"))
        frame = tk.Frame(parent, bg=bg)
        frame.pack(fill="x", pady=(0, 12))

        label = tk.Label(
            frame,
            text=label_text,
            font=("Microsoft YaHei UI", 11, "bold"),
            fg="#222222",
            bg=bg,
        )
        label.pack(anchor="w", pady=(0, 8))

        entry = tk.Entry(
            frame,
            textvariable=variable,
            font=("Microsoft YaHei UI", 13),
            relief="flat",
            bg="#ffffff",
            fg="#1f1f1f",
            insertbackground="#1f1f1f",
            highlightthickness=1,
            highlightbackground="#d8d1c5",
            highlightcolor="#101010",
            bd=0,
        )
        entry.pack(fill="x", ipady=10)

    def _build_reference_picker(self, parent: tk.Frame) -> None:
        bg = str(parent.cget("bg"))
        frame = tk.Frame(parent, bg=bg)
        frame.pack(fill="x", pady=(0, 12))
        self.reference_frame = frame

        label = tk.Label(
            frame,
            text="参考视频",
            font=("Microsoft YaHei UI", 11, "bold"),
            fg="#222222",
            bg=bg,
        )
        label.pack(anchor="w", pady=(0, 8))

        row = tk.Frame(frame, bg=bg)
        row.pack(fill="x")

        entry = tk.Entry(
            row,
            textvariable=self.reference_video_var,
            font=("Microsoft YaHei UI", 12),
            state="readonly",
            relief="flat",
            bg="#ffffff",
            fg="#1f1f1f",
            readonlybackground="#ffffff",
            insertbackground="#1f1f1f",
            highlightthickness=1,
            highlightbackground="#d8d1c5",
            highlightcolor="#101010",
            bd=0,
        )
        entry.pack(side="left", fill="x", expand=True, ipady=10)
        self.reference_entry = entry

        browse = tk.Button(
            row,
            text="选择视频",
            font=("Microsoft YaHei UI", 10, "bold"),
            bg="#e8dfd1",
            fg="#222222",
            activebackground="#ddd2c2",
            activeforeground="#222222",
            relief="flat",
            bd=0,
            padx=14,
            pady=10,
            cursor="hand2",
            command=self.choose_reference_video,
        )
        browse.pack(side="left", padx=(10, 0))
        self.reference_browse_button = browse

        clear = tk.Button(
            row,
            text="清空",
            font=("Microsoft YaHei UI", 10),
            bg="#f0ebe2",
            fg="#444444",
            activebackground="#e5ddd1",
            activeforeground="#444444",
            relief="flat",
            bd=0,
            padx=14,
            pady=10,
            cursor="hand2",
            command=self.clear_reference_video,
        )
        clear.pack(side="left", padx=(10, 0))
        self.reference_clear_button = clear

    def _build_compact_runtime_controls(self, parent: tk.Frame) -> None:
        bg = str(parent.cget("bg"))
        row = tk.Frame(parent, bg=bg)
        row.pack(fill="x", pady=(14, 0))
        self.compact_runtime_row = row
        self.compact_control_items = []
        for column in range(7):
            row.grid_columnconfigure(column, weight=0)
        row.grid_columnconfigure(6, weight=1)

        self._build_compact_number_input(row, "相似度", self.similarity_var, 0, width=8)
        self._build_compact_number_input(row, "滚动轮数", self.max_collected_candidates_var, 1, width=7)
        self._build_compact_number_input(row, "最大时长", self.max_duration_var, 2, width=7)
        self._build_compact_number_input(row, "下载上限", self.max_download_count_var, 3, width=7)

        blacklist_box = tk.Frame(row, bg=bg)
        blacklist_box.grid(row=0, column=4, sticky="w", padx=(4, 0))
        self.compact_control_items.append(blacklist_box)
        label = tk.Label(
            blacklist_box,
            text="博主黑名单",
            font=("Microsoft YaHei UI", 10),
            fg="#4b4439",
            bg=bg,
        )
        label.pack(anchor="w", pady=(0, 6))

        buttons = tk.Frame(blacklist_box, bg=bg)
        buttons.pack(anchor="w")
        import_button = tk.Button(
            buttons,
            text="上传 txt",
            font=("Microsoft YaHei UI", 10, "bold"),
            bg="#e8dfd1",
            fg="#222222",
            activebackground="#ddd2c2",
            activeforeground="#222222",
            relief="flat",
            bd=0,
            padx=10,
            pady=8,
            cursor="hand2",
            command=self.choose_author_blacklist_file,
        )
        import_button.pack(side="left")

        clear_button = tk.Button(
            buttons,
            text="清空",
            font=("Microsoft YaHei UI", 10),
            bg="#f0ebe2",
            fg="#444444",
            activebackground="#e5ddd1",
            activeforeground="#444444",
            relief="flat",
            bd=0,
            padx=10,
            pady=8,
            cursor="hand2",
            command=self.clear_author_blacklist,
        )
        clear_button.pack(side="left", padx=(8, 0))

        summary = tk.Label(
            blacklist_box,
            textvariable=self.author_blacklist_count_var,
            font=("Microsoft YaHei UI", 10),
            fg="#6a6258",
            bg=bg,
            anchor="w",
        )
        summary.pack(anchor="w", pady=(6, 0))
        self.author_blacklist_summary_label = summary

        save_box = tk.Frame(row, bg=bg)
        save_box.grid(row=0, column=5, sticky="w", padx=(4, 0))
        self.compact_control_items.append(save_box)
        save_label = tk.Label(
            save_box,
            text="配置",
            font=("Microsoft YaHei UI", 10),
            fg="#4b4439",
            bg=bg,
        )
        save_label.pack(anchor="w", pady=(0, 6))
        save_button = tk.Button(
            save_box,
            text="保存配置",
            font=("Microsoft YaHei UI", 10, "bold"),
            bg="#2f8f55",
            fg="#ffffff",
            activebackground="#267646",
            activeforeground="#ffffff",
            relief="flat",
            bd=0,
            padx=12,
            pady=8,
            cursor="hand2",
            command=self.save_runtime_settings_from_ui,
        )
        save_button.pack(anchor="w")
        self.save_runtime_settings_button = save_button

    def _build_compact_number_input(
        self,
        parent: tk.Frame,
        label_text: str,
        variable: tk.StringVar,
        column: int,
        width: int = 8,
    ) -> tk.Entry:
        bg = str(parent.cget("bg"))
        box = tk.Frame(parent, bg=bg)
        box.grid(row=0, column=column, sticky="w", padx=(0, 12))
        self.compact_control_items.append(box)

        label = tk.Label(
            box,
            text=label_text,
            font=("Microsoft YaHei UI", 10),
            fg="#4b4439",
            bg=bg,
        )
        label.pack(anchor="w", pady=(0, 6))

        entry = tk.Entry(
            box,
            textvariable=variable,
            font=("Microsoft YaHei UI", 11),
            width=width,
            relief="flat",
            bg="#ffffff",
            fg="#1f1f1f",
            insertbackground="#1f1f1f",
            highlightthickness=1,
            highlightbackground="#d8d1c5",
            highlightcolor="#101010",
            bd=0,
            justify="center",
        )
        entry.pack(anchor="w", ipady=8)
        if variable is self.similarity_var:
            self.similarity_entry = entry
        return entry

    def _build_runtime_root_picker(self, parent: tk.Frame) -> None:
        bg = str(parent.cget("bg"))
        row = tk.Frame(parent, bg=bg)
        row.pack(fill="x", pady=(10, 0))
        label = tk.Label(
            row,
            textvariable=self.runtime_root_var,
            font=("Microsoft YaHei UI", 10),
            fg="#6a6258",
            bg=bg,
            anchor="w",
        )
        label.pack(side="left", fill="x", expand=True)

        button = tk.Button(
            row,
            text="选择保存位置",
            font=("Microsoft YaHei UI", 10),
            bg="#e8dfd1",
            fg="#222222",
            activebackground="#ddd2c2",
            activeforeground="#222222",
            relief="flat",
            bd=0,
            padx=12,
            pady=8,
            cursor="hand2",
            command=self.choose_runtime_root,
        )
        button.pack(side="right")
        if not is_frozen_runtime():
            button.config(state="disabled")
        self.runtime_root_button = button

    def _build_similarity_input(self, parent: tk.Frame) -> None:
        bg = str(parent.cget("bg"))
        frame = tk.Frame(parent, bg=bg)
        frame.pack(fill="x", pady=(0, 14))
        self.similarity_frame = frame

        label = tk.Label(
            frame,
            text="相似度阈值",
            font=("Microsoft YaHei UI", 11, "bold"),
            fg="#222222",
            bg=bg,
        )
        label.pack(anchor="w", pady=(0, 8))

        row = tk.Frame(frame, bg=bg)
        row.pack(fill="x")

        entry = tk.Entry(
            row,
            textvariable=self.similarity_var,
            font=("Microsoft YaHei UI", 12),
            width=12,
            relief="flat",
            bg="#ffffff",
            fg="#1f1f1f",
            insertbackground="#1f1f1f",
            highlightthickness=1,
            highlightbackground="#d8d1c5",
            highlightcolor="#101010",
            bd=0,
        )
        entry.pack(side="left", ipady=10)
        self.similarity_entry = entry

        tip = tk.Label(
            row,
            text="未选择参考视频时不会使用相似度阈值。",
            font=("Microsoft YaHei UI", 10),
            fg="#8a7b68",
            bg=bg,
        )
        tip.pack(side="left", padx=(12, 0))

    def _build_runtime_settings(self, parent: tk.Frame) -> None:
        bg = str(parent.cget("bg"))
        frame = tk.Frame(parent, bg=bg)
        frame.pack(fill="x", pady=(0, 10))

        row = tk.Frame(frame, bg=bg)
        row.pack(fill="x")

        self._build_small_number_input(row, "滚动轮数", self.max_collected_candidates_var, 0)
        self._build_small_number_input(row, "最大时长(秒)", self.max_duration_var, 1)
        self._build_small_number_input(row, "下载上限", self.max_download_count_var, 2)

    def _build_author_blacklist_picker(self, parent: tk.Frame) -> None:
        bg = str(parent.cget("bg"))
        frame = tk.Frame(parent, bg=bg)
        frame.pack(fill="x", pady=(0, 12))

        row = tk.Frame(frame, bg=bg)
        row.pack(fill="x")

        import_button = tk.Button(
            row,
            text="上传黑名单 txt",
            font=("Microsoft YaHei UI", 10, "bold"),
            bg="#e8dfd1",
            fg="#222222",
            activebackground="#ddd2c2",
            activeforeground="#222222",
            relief="flat",
            bd=0,
            padx=14,
            pady=10,
            cursor="hand2",
            command=self.choose_author_blacklist_file,
        )
        import_button.pack(side="left")

        clear_button = tk.Button(
            row,
            text="清空",
            font=("Microsoft YaHei UI", 10),
            bg="#f0ebe2",
            fg="#444444",
            activebackground="#e5ddd1",
            activeforeground="#444444",
            relief="flat",
            bd=0,
            padx=14,
            pady=10,
            cursor="hand2",
            command=self.clear_author_blacklist,
        )
        clear_button.pack(side="left", padx=(10, 0))

        summary = tk.Label(
            row,
            textvariable=self.author_blacklist_count_var,
            font=("Microsoft YaHei UI", 10),
            fg="#6a6258",
            bg=bg,
        )
        summary.pack(side="left", padx=(12, 0))

    def _build_small_number_input(self, parent: tk.Frame, label_text: str, variable: tk.StringVar, column: int) -> None:
        bg = str(parent.cget("bg"))
        box = tk.Frame(parent, bg=bg)
        box.grid(row=0, column=column, sticky="w", padx=(0, 14))

        label = tk.Label(
            box,
            text=label_text,
            font=("Microsoft YaHei UI", 10),
            fg="#4b4439",
            bg=bg,
        )
        label.pack(anchor="w", pady=(0, 6))

        entry = tk.Entry(
            box,
            textvariable=variable,
            font=("Microsoft YaHei UI", 11),
            width=10,
            relief="flat",
            bg="#ffffff",
            fg="#1f1f1f",
            insertbackground="#1f1f1f",
            highlightthickness=1,
            highlightbackground="#d8d1c5",
            highlightcolor="#101010",
            bd=0,
            justify="center",
        )
        entry.pack(anchor="w", ipady=8)

    def write_session_log(self, text: str) -> None:
        if self.ui_log_path is None:
            return
        try:
            with self.ui_log_path.open("a", encoding="utf-8") as file:
                file.write(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {sanitize_user_visible_text(text).rstrip()}\n")
        except Exception:
            pass

    def get_stage_index(self, stage_key: str) -> int:
        for index, (key, _label, _percent) in enumerate(PROGRESS_STAGES):
            if key == stage_key:
                return index
        return 0

    def set_stage(self, stage_key: str, detail: str | None = None, state: str = "active") -> None:
        stage_map = {key: (label, percent) for key, label, percent in PROGRESS_STAGES}
        if stage_key not in stage_map:
            stage_key = self.current_stage_key if self.current_stage_key in stage_map else "prepare"

        self.current_stage_key = stage_key
        self.current_stage_state = state
        label, percent = stage_map[stage_key]
        self.status_title_var.set(label if state != "error" else "执行失败")
        if detail:
            detail = sanitize_user_visible_text(detail)
            self.status_detail_var.set(detail)
        self.progress_var.set(percent)
        if hasattr(self, "progress_bar"):
            self.progress_bar.configure(
                style="Douyin.Error.Horizontal.TProgressbar" if state == "error" else "Douyin.Horizontal.TProgressbar"
            )
        self.latest_event_var.set(f"当前步骤：{label}")
        self.apply_notice_style(state)
        self.refresh_stage_display()

    def apply_notice_style(self, level: str = "info") -> None:
        colors = {
            "active": ("#eef7f1", "#124c2f", "#2f6047"),
            "info": ("#eef7f1", "#124c2f", "#2f6047"),
            "success": ("#eef7f1", "#124c2f", "#227044"),
            "attention": ("#fff7d6", "#7a5200", "#7a5200"),
            "error": ("#fdecec", "#9f1d1d", "#9f1d1d"),
        }
        bg, title_fg, detail_fg = colors.get(level, colors["info"])
        for widget_name in ("status_box", "status_header", "status_title_label", "status_detail_label", "latest_event_label"):
            widget = getattr(self, widget_name, None)
            if widget is None:
                continue
            try:
                widget.configure(bg=bg)
            except tk.TclError:
                pass
        if hasattr(self, "status_title_label"):
            self.status_title_label.configure(fg=title_fg)
        if hasattr(self, "status_detail_label"):
            self.status_detail_label.configure(fg=detail_fg)
        if hasattr(self, "latest_event_label"):
            self.latest_event_label.configure(fg=detail_fg)

    def refresh_stage_display(self) -> None:
        current_index = self.get_stage_index(self.current_stage_key)
        for index, (key, _label, _percent) in enumerate(PROGRESS_STAGES):
            status_var = self.stage_status_vars.get(key)
            row = self.stage_row_frames.get(key)
            label = self.stage_label_widgets.get(key)
            state_label = self.stage_state_widgets.get(key)
            if not status_var or row is None or label is None or state_label is None:
                continue

            if self.current_stage_state == "error" and key == self.current_stage_key:
                text = "执行失败"
                row_bg = "#fdecec"
                fg = "#9f1d1d"
            elif index < current_index:
                text = "已完成"
                row_bg = "#eef7f1"
                fg = "#227044"
            elif index == current_index:
                if key == "complete":
                    text = "已完成"
                    row_bg = "#eef7f1"
                    fg = "#227044"
                elif self.current_stage_state == "attention":
                    text = "需要你处理"
                    row_bg = "#fff7d6"
                    fg = "#8a5a00"
                else:
                    text = "进行中"
                    row_bg = "#fff3df"
                    fg = "#9f421a"
            else:
                text = "待开始"
                row_bg = "#ffffff"
                fg = "#6a6258"

            status_var.set(text)
            row.configure(bg=row_bg)
            label.configure(bg=row_bg)
            state_label.configure(bg=row_bg, fg=fg)
            for child in row.winfo_children():
                if isinstance(child, ttk.Progressbar):
                    continue
                try:
                    child.configure(bg=row_bg)
                except tk.TclError:
                    pass
                for nested in child.winfo_children():
                    if isinstance(nested, ttk.Progressbar):
                        continue
                    try:
                        nested.configure(bg=row_bg)
                    except tk.TclError:
                        pass

            progress_var = self.stage_progress_vars.get(key)
            if progress_var is not None:
                if index < current_index or key == "complete":
                    progress_var.set(100)
                elif index > current_index:
                    progress_var.set(0)
                elif progress_var.get() <= 0:
                    progress_var.set(8)

    def set_problem(self, text: str, level: str = "info") -> None:
        text = sanitize_user_visible_text(text)
        self.problem_var.set(text)
        normalized = str(text or "").strip()
        if normalized:
            prefix = "问题" if level == "error" else "提示"
            self.latest_event_var.set(f"{prefix}：{normalized}")
            if level in {"attention", "error", "success"}:
                self.status_detail_var.set(normalized)
        self.apply_notice_style(level)
        if hasattr(self, "progress_bar"):
            self.progress_bar.configure(
                style="Douyin.Error.Horizontal.TProgressbar" if level == "error" else "Douyin.Horizontal.TProgressbar"
            )

    def reset_progress_summaries(self) -> None:
        self.collect_summary_var.set("候选采集：等待开始")
        self.filter_summary_var.set("筛选过滤：等待开始")
        self.download_summary_var.set("下载进度：等待开始")
        self.output_summary_var.set("结果目录：未生成")
        self.latest_event_var.set("当前步骤：等待开始")
        for progress_var in self.stage_progress_vars.values():
            progress_var.set(0)

    def update_progress_summaries_from_log(self, text: str) -> None:
        normalized = str(text or "")

        match = re.search(r"开始滚动采集搜索结果，本轮计划滚动\s*(\d+)\s*轮", normalized)
        if match:
            self.collect_summary_var.set(f"候选采集：准备滚动 {match.group(1)} 轮")
            self.stage_progress_vars.get("collect", tk.DoubleVar()).set(5)
            return

        match = re.search(r"滚动采集进度：第\s*(\d+)\s*/\s*(\d+)\s*轮，当前候选约\s*(\d+)\s*条", normalized)
        if match:
            current, total, count = match.groups()
            self.collect_summary_var.set(f"候选采集：滚动 {current}/{total} 轮，当前约 {count} 条")
            progress_var = self.stage_progress_vars.get("collect")
            if progress_var is not None:
                progress_var.set(min(100, max(0, int(current) / max(1, int(total)) * 100)))
            return

        match = re.search(r"已抓到候选视频\s*(\d+)\s*条(?:，本轮新增约\s*(\d+)\s*条)?", normalized)
        if match:
            total = match.group(1)
            added = match.group(2)
            suffix = f"，本轮新增约 {added} 条" if added else ""
            self.collect_summary_var.set(f"候选采集：已采集 {total} 条{suffix}")
            progress_var = self.stage_progress_vars.get("collect")
            if progress_var is not None:
                progress_var.set(100)
            return

        if "开始按关键词进行内容相关性排序" in normalized:
            self.filter_summary_var.set("筛选过滤：正在按内容相关性筛选")
            progress_var = self.stage_progress_vars.get("rank")
            if progress_var is not None:
                progress_var.set(max(progress_var.get(), 15))
            return

        if "开始根据参考视频做相似度筛选" in normalized or "正在根据参考视频做画面相似度重排" in normalized:
            self.filter_summary_var.set("筛选过滤：正在结合参考视频计算相似度")
            progress_var = self.stage_progress_vars.get("rank")
            if progress_var is not None:
                progress_var.set(max(progress_var.get(), 20))
            return

        if "正在拆分关键词" in normalized:
            self.filter_summary_var.set("筛选过滤：正在整理搜索线索")
            progress_var = self.stage_progress_vars.get("rank")
            if progress_var is not None:
                progress_var.set(max(progress_var.get(), 10))
            return

        if "开始按关键词相关性和点赞权重挑选" in normalized or "开始按内容、画面相似度和点赞权重挑选" in normalized:
            self.filter_summary_var.set("筛选过滤：正在挑选最终下载视频")
            progress_var = self.stage_progress_vars.get("rank")
            if progress_var is not None:
                progress_var.set(max(progress_var.get(), 85))
            return

        match = re.search(
            r"原始候选共有\s*(\d+)\s*条；时长过滤（<=\s*(\d+)\s*秒）后保留\s*(\d+)\s*条，过滤掉\s*(\d+)\s*条",
            normalized,
        )
        if match:
            raw_count, duration_limit, kept_count, excluded_count = match.groups()
            self.filter_summary_var.set(
                f"时长过滤：原始 {raw_count} 条，保留 {kept_count} 条，过滤 {excluded_count} 条（上限 {duration_limit} 秒）"
            )
            progress_var = self.stage_progress_vars.get("rank")
            if progress_var is not None:
                progress_var.set(max(progress_var.get(), 55))
            return

        match = re.search(r"通过内容硬过滤的候选共有\s*(\d+)\s*条", normalized)
        if match:
            self.filter_summary_var.set(f"内容过滤：当前保留 {match.group(1)} 条可排序候选")
            progress_var = self.stage_progress_vars.get("rank")
            if progress_var is not None:
                progress_var.set(max(progress_var.get(), 70))
            return

        match = re.search(r"严格内容过滤后没有候选，已切换为宽松筛选，保留\s*(\d+)\s*条", normalized)
        if match:
            self.filter_summary_var.set(f"宽松筛选：保留 {match.group(1)} 条有关键词线索的候选")
            progress_var = self.stage_progress_vars.get("rank")
            if progress_var is not None:
                progress_var.set(max(progress_var.get(), 72))
            return

        match = re.search(r"按关键词完成排序的候选共有\s*(\d+)\s*条", normalized)
        if match:
            self.filter_summary_var.set(f"筛选排序：已完成，保留 {match.group(1)} 条候选")
            progress_var = self.stage_progress_vars.get("rank")
            if progress_var is not None:
                progress_var.set(max(progress_var.get(), 90))
            return

        match = re.search(r"参考视频相似度重排完成，保留\s*(\d+)\s*条候选", normalized)
        if match:
            self.filter_summary_var.set(f"参考视频重排：已完成，保留 {match.group(1)} 条候选")
            progress_var = self.stage_progress_vars.get("rank")
            if progress_var is not None:
                progress_var.set(max(progress_var.get(), 90))
            return

        match = re.search(r"筛选排序完成，保留\s*(\d+)\s*条候选", normalized)
        if match:
            self.filter_summary_var.set(f"筛选排序：已完成，保留 {match.group(1)} 条候选")
            progress_var = self.stage_progress_vars.get("rank")
            if progress_var is not None:
                progress_var.set(max(progress_var.get(), 90))
            return

        match = re.search(r"黑名单过滤掉\s*(\d+)\s*条", normalized)
        if match:
            self.filter_summary_var.set(f"黑名单过滤：已过滤 {match.group(1)} 条命中作者的视频")
            progress_var = self.stage_progress_vars.get("rank")
            if progress_var is not None:
                progress_var.set(max(progress_var.get(), 75))
            return

        match = re.search(r"已完成\s*(\d+)\s*/\s*(\d+)\s*条候选评分", normalized)
        if match:
            done, total = match.groups()
            self.filter_summary_var.set(f"相似度/内容评分：已处理 {done}/{total} 条候选")
            progress_var = self.stage_progress_vars.get("rank")
            if progress_var is not None:
                progress_var.set(min(100, max(0, int(done) / max(1, int(total)) * 100)))
            return

        match = re.search(r"已选中\s*(\d+)\s*条视频", normalized)
        if match:
            self.filter_summary_var.set(f"筛选排序：已选中 {match.group(1)} 条，准备下载")
            progress_var = self.stage_progress_vars.get("rank")
            if progress_var is not None:
                progress_var.set(100)
            return

        match = re.search(r"正在(?:直连)?下载第\s*(\d+)\s*/\s*(\d+)\s*条", normalized)
        if match:
            index, total = match.groups()
            self.download_summary_var.set(f"下载进度：正在下载 {index}/{total} 条")
            progress_var = self.stage_progress_vars.get("download")
            if progress_var is not None:
                progress_var.set(min(100, max(0, int(index) / max(1, int(total)) * 100)))
            return

        if "下载完成" in normalized:
            count_match = re.search(r"成功下载\s*(\d+)\s*个视频", normalized)
            if count_match:
                self.download_summary_var.set(f"下载进度：已完成，本轮成功下载 {count_match.group(1)} 个视频")
            else:
                self.download_summary_var.set("下载进度：已完成")
            for key in ("collect", "rank", "download"):
                progress_var = self.stage_progress_vars.get(key)
                if progress_var is not None:
                    progress_var.set(100)
            path_match = re.search(r"结果已保存到[:：]\s*(.+)$", normalized)
            if path_match:
                self.output_summary_var.set(f"结果目录：{path_match.group(1).strip()}")

    def set_status(self, text: str) -> None:
        text = sanitize_user_visible_text(text)
        self.status_detail_var.set(text)
        normalized = str(text or "")
        if "失败" in normalized or "错误" in normalized:
            self.set_stage(self.current_stage_key, normalized, state="error")
            self.set_problem(normalized, "error")
        elif "登录" in normalized or "验证码" in normalized or "滑块" in normalized:
            self.set_problem(normalized, "attention")

    def append_log(self, text: str) -> None:
        normalized = str(text or "").rstrip()
        if not normalized:
            return
        if threading.current_thread() is not threading.main_thread():
            try:
                self.root.after(0, lambda t=normalized: self.append_log(t))
            except tk.TclError:
                pass
            return
        self.write_session_log(normalized)

    def refresh_button_states(self) -> None:
        can_use = self.startup_ready and not self.is_running
        can_continue = False
        if can_use and self.pipeline_module is not None:
            try:
                can_continue = self.pipeline_module.get_active_task_state() is not None
            except Exception:
                can_continue = self.last_output_dir is not None
        self.open_button.config(state="normal" if can_use else "disabled")
        self.download_button.config(state="normal" if can_use else "disabled")
        self.continue_button.config(state="normal" if can_continue else "disabled")
        self.open_log_folder_button.config(state="normal")
        self.open_output_folder_button.config(state="normal")
        self.open_result_folder_button.config(state="normal" if self.last_output_dir is not None else "disabled")
        self.close_browser_button.config(state="normal")
        if hasattr(self, "runtime_root_button"):
            self.runtime_root_button.config(state="disabled" if self.is_running or not is_frozen_runtime() else "normal")
        if hasattr(self, "save_runtime_settings_button"):
            self.save_runtime_settings_button.config(state="disabled" if self.is_running else "normal")

    def refresh_input_widgets(self) -> None:
        self.reference_entry.config(state="readonly")
        self.reference_browse_button.config(state="normal")
        self.reference_clear_button.config(state="normal")
        self.similarity_entry.config(state="normal")
        self.download_button.config(text="开始搜索并下载")

    def set_running(self, running: bool) -> None:
        self.is_running = running
        self.refresh_button_states()

    def submit_browser_job(self, worker: Callable[[], None]) -> None:
        if self.is_closing:
            return
        try:
            self.browser_executor.submit(worker)
        except RuntimeError as exc:
            message = f"浏览器任务队列不可用：{exc}"
            self.set_stage(self.current_stage_key, message, state="error")
            self.set_problem(message, "error")
            messagebox.showerror("执行失败", message)

    def set_startup_ready(self, ready: bool) -> None:
        self.startup_ready = ready
        self.refresh_button_states()

    def choose_runtime_root(self) -> None:
        if self.is_running:
            messagebox.showinfo("正在运行", "任务运行中暂时不能更改保存位置。")
            return
        selected = filedialog.askdirectory(title="选择保存位置")
        if not selected:
            return
        target = set_runtime_root(Path(selected))
        try:
            ensure_runtime_directories()
            self.ui_log_path = self._create_ui_log_path()
        except Exception:
            messagebox.showerror("设置失败", "保存位置无法使用，请选择其他目录。")
            return
        self.runtime_root_var.set(f"保存位置：{target}")
        self.last_output_dir = None
        self.set_problem("保存位置已更新，后续视频和运行记录会保存到新位置。", "success")
        self.append_log(f"保存位置已更新：{target}")
        self.refresh_button_states()

    def choose_reference_video(self) -> None:
        path = filedialog.askopenfilename(
            title="选择参考视频",
            filetypes=[
                ("视频文件", "*.mp4;*.mov;*.avi;*.mkv;*.webm;*.m4v"),
                ("所有文件", "*.*"),
            ],
        )
        if path:
            self.reference_video_var.set(path)
            self.set_problem("已选择参考视频。可以直接开始，或再补充关键词提高搜索准确性。", "success")
            self.refresh_input_widgets()

    def clear_reference_video(self) -> None:
        self.reference_video_var.set("")
        self.set_problem("已清空参考视频。关键词和参考视频至少提供一个。", "info")

    def choose_author_blacklist_file(self) -> None:
        if not self.require_pipeline_ready():
            return
        path = filedialog.askopenfilename(
            title="选择博主黑名单",
            filetypes=[("文本文件", "*.txt"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            normalized_set, display_names = self.pipeline_module.load_author_blacklist_file(path)
        except Exception as exc:
            message = f"黑名单文件读取失败：{exc}"
            self.set_problem(message, "error")
            messagebox.showerror("导入失败", message)
            return

        self.author_blacklist_path_var.set(path)
        self.author_blacklist_set = set(normalized_set)
        self.author_blacklist_names = list(display_names)
        self.author_blacklist_count_var.set(f"已加载 {len(display_names)} 个博主")
        self.set_problem(f"已加载 {len(display_names)} 个黑名单博主，下载前会自动过滤这些作者的视频。", "success")
        self.append_log(f"已导入博主黑名单：{path}")
        self.append_log(f"黑名单作者数量：{len(display_names)}")

    def clear_author_blacklist(self) -> None:
        self.author_blacklist_path_var.set("")
        self.author_blacklist_set = set()
        self.author_blacklist_names = []
        self.author_blacklist_count_var.set("未加载黑名单")
        self.set_problem("已清空博主黑名单。", "info")
        self.append_log("已清空博主黑名单。")

    def close_active_browser_session(self) -> None:
        if self.pipeline_module is None:
            return
        self.set_problem("正在结束当前浏览器。", "info")

        def close_worker() -> None:
            try:
                profile_dir = get_project_path("DOUYIN_EDGE_PROFILE_DIR", ".edge_profile_auto")
                closed = self.pipeline_module.close_active_browser_sessions(self.append_log, profile_dir=profile_dir)
            except Exception as exc:
                message = f"结束浏览器失败：{sanitize_user_visible_text(str(exc))}"
                self.root.after(0, lambda m=message: self.set_problem(m, "error"))
                self.root.after(0, lambda m=message: messagebox.showerror("关闭失败", m))
                return

            if closed > 0:
                self.root.after(0, lambda: self.set_status("已结束当前浏览器。"))
                self.root.after(0, lambda: self.set_problem("已结束当前浏览器。下次开始会重新打开。", "success"))
                self.root.after(0, lambda: self.append_log("已结束当前浏览器。"))
            else:
                self.root.after(0, lambda: self.set_status("当前没有正在保留的浏览器。"))
                self.root.after(0, lambda: self.set_problem("当前没有正在保留的浏览器。", "info"))
                self.root.after(0, lambda: self.append_log("当前没有正在保留的浏览器。"))

        self.submit_browser_job(close_worker)

    def on_close(self) -> None:
        if self.is_closing:
            return
        self.is_closing = True
        if hasattr(self, "main_canvas"):
            try:
                self.main_canvas.unbind_all("<MouseWheel>")
            except Exception:
                pass
        profile_dir = get_project_path("DOUYIN_EDGE_PROFILE_DIR", ".edge_profile_auto")
        if self.pipeline_module is not None:
            try:
                future = self.browser_executor.submit(
                    lambda: self.pipeline_module.close_active_browser_sessions(self.append_log, profile_dir=profile_dir)
                )
                try:
                    future.result(timeout=5)
                except Exception:
                    pass
            except Exception:
                pass
            try:
                self.pipeline_module.force_close_browser_processes_for_profile(profile_dir, self.append_log)
            except Exception:
                pass
        try:
            self.browser_executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        try:
            self.root.quit()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass
        os._exit(0)

    def open_log_folder(self) -> None:
        try:
            if self.ui_log_path is not None:
                session_dir = self.ui_log_path.parent
                session_dir.mkdir(parents=True, exist_ok=True)
                open_folder(session_dir)
                return
            log_dir = get_project_path("DOUYIN_DEBUG_LOG_DIR", "logs")
            log_dir.mkdir(parents=True, exist_ok=True)
            open_folder(log_dir)
        except Exception as exc:
            messagebox.showerror("打开失败", f"无法打开运行记录：{exc}")

    def open_output_folder(self) -> None:
        try:
            output_dir = get_project_path("DOUYIN_OUTPUT_DIR", "Videos")
            output_dir.mkdir(parents=True, exist_ok=True)
            open_folder(output_dir)
        except Exception as exc:
            messagebox.showerror("打开失败", f"无法打开输出目录：{exc}")

    def open_result_folder(self) -> None:
        if self.last_output_dir is None:
            messagebox.showinfo("暂无结果", "当前还没有本轮下载结果。")
            return
        try:
            self.last_output_dir.mkdir(parents=True, exist_ok=True)
            open_folder(self.last_output_dir)
        except Exception as exc:
            messagebox.showerror("打开失败", f"无法打开结果目录：{exc}")

    def handle_runtime_log(self, text: str) -> None:
        self.append_log(text)
        normalized = str(text)
        self.update_progress_summaries_from_log(normalized)
        if "下载流程失败" in normalized or "执行失败" in normalized:
            self.set_stage(self.current_stage_key, normalized, state="error")
            self.set_problem(normalized, "error")
        elif "开始执行" in normalized:
            self.set_stage("prepare", "正在整理搜索条件和运行配置。")
            self.set_problem("当前没有需要处理的问题。", "info")
        elif "开始打开抖音并收集候选视频" in normalized or "正在打开 Edge" in normalized:
            self.set_stage("open_edge", "正在打开浏览器，并准备进入抖音搜索结果页。")
        elif "如果抖音出现登录、滑块或验证码" in normalized:
            self.set_stage("verification", "请在刚打开的浏览器中完成登录或验证。", state="attention")
            self.set_problem("请在刚打开的浏览器中完成登录或验证。看到搜索结果后，程序会自动继续。", "attention")
        elif "检测到登录提示" in normalized:
            self.set_stage("verification", "请在浏览器里完成登录，程序会自动继续检查。", state="attention")
            self.set_problem("请在刚打开的浏览器中完成登录。看到搜索结果后，程序会自动继续。", "attention")
        elif "检测到拼图滑块验证" in normalized:
            self.set_stage("verification", "请在浏览器里拖动滑块完成验证，程序会自动继续检查。", state="attention")
            self.set_problem("请在浏览器中完成滑块或验证码。看到搜索结果后，程序会自动继续。", "attention")
        elif "检测到验证码中间页" in normalized:
            self.set_stage("verification", "验证码页正在加载；若灰屏，请在浏览器里按 Ctrl+F5 刷新。", state="attention")
            self.set_problem("验证码中间页如果一直灰屏，请先在浏览器里按 Ctrl+F5 刷新，出现滑块后手动完成验证。", "attention")
        elif "检测到验证后 Edge 窗口被关闭" in normalized:
            self.set_stage("open_edge", "验证后浏览器关闭，正在自动重开搜索页继续。")
            self.set_problem("浏览器窗口被关闭，程序会尝试重新打开搜索页继续。", "attention")
        elif "检测到自动化 Edge 已被用户关闭" in normalized or "浏览器窗口已被关闭" in normalized:
            self.set_stage("open_edge", "浏览器窗口已关闭，正在重新打开搜索页继续。", state="attention")
            self.set_problem("检测到浏览器窗口已被关闭，程序会重新打开搜索页继续。", "attention")
        elif "黑名单过滤掉" in normalized or "没有命中黑名单博主" in normalized:
            self.set_stage("rank", normalized)
        elif "检测到滑块、验证码或安全验证" in normalized:
            self.set_stage("verification", "请在浏览器里完成滑块或验证码，程序会自动继续检查。", state="attention")
            self.set_problem("请在刚打开的浏览器中完成滑块或验证码。看到搜索结果后，程序会自动继续。", "attention")
        elif "已确认搜索结果页面可用" in normalized:
            self.set_stage("collect", "搜索结果页已就绪，正在采集候选视频。")
            self.set_problem("当前没有需要处理的问题。", "info")
        elif "已抓到候选视频" in normalized:
            self.set_stage("rank", f"{normalized} 正在进入筛选和排序。")
        elif "原始候选共有" in normalized and "时长过滤" in normalized:
            self.set_stage("rank", normalized)
        elif "通过内容硬过滤的候选共有" in normalized:
            self.set_stage("rank", normalized)
        elif "严格内容过滤后没有候选，已切换为宽松筛选" in normalized:
            self.set_stage("rank", normalized)
        elif "按关键词完成排序的候选共有" in normalized:
            self.set_stage("rank", normalized)
        elif "开始按关键词进行内容相关性排序" in normalized:
            self.set_stage("rank", "正在按内容相关性筛选视频。")
        elif "开始根据参考视频做相似度筛选" in normalized or "正在根据参考视频做画面相似度重排" in normalized:
            self.set_stage("rank", "正在结合参考视频做相似度筛选。")
        elif "正在拆分关键词" in normalized:
            self.set_stage("rank", "正在整理搜索线索。")
        elif "已完成 " in normalized and "条候选评分" in normalized:
            self.set_stage("rank", normalized)
        elif "已选中" in normalized and "条视频" in normalized:
            self.set_stage("download", "筛选完成，正在准备下载。")
        elif "正在直连下载第" in normalized or "正在下载第" in normalized:
            self.set_stage("download", normalized)
        elif "下载完成" in normalized:
            self.set_stage("write_outputs", "下载已完成，正在写入明细和结果文件。")
        elif "调试工件已保存到" in normalized:
            self.set_problem("本次问题记录已保存，可点击“打开运行记录”查看。", "attention")

    def run_startup_checks(self) -> None:
        failures: list[str] = []
        warnings: list[str] = []

        self.set_stage("environment", "正在检查运行环境。")
        self.set_status("正在检查运行环境。")
        try:
            self.prepare_install_location()
        except Exception as exc:
            failures.append(f"保存位置准备失败：{exc}")
        if not failures and self.ui_log_path is None:
            self.ui_log_path = self._create_ui_log_path()
        self.append_log("正在检查运行环境。")
        self.append_log(f"工作目录：{get_runtime_root()}")

        env_path = get_env_file_path()
        env_error = get_env_load_error()
        if env_error:
            failures.append(f"配置读取失败：{env_error}")
        elif env_path.exists():
            self.append_log("配置已读取。")
        else:
            warnings.append("未找到自定义配置，将使用默认配置继续运行。")

        try:
            directories = ensure_runtime_directories()
            self.append_log(f"视频保存目录已准备：{directories['output_dir']}")
            self.append_log(f"运行记录目录已准备：{directories['debug_log_dir']}")
            self.append_log(f"问题记录目录已准备：{directories['artifact_dir']}")
        except Exception as exc:
            failures.append(f"运行目录创建失败：{exc}")

        import_failures: list[str] = []
        for label, module_name in RUNTIME_IMPORT_CHECKS:
            try:
                importlib.import_module(module_name)
            except Exception:
                import_failures.append(label)
        if import_failures:
            missing_labels = "、".join(dict.fromkeys(import_failures))
            failures.append(f"{missing_labels}检查失败，请确认程序文件完整。")
        else:
            self.append_log("必要组件检查通过。")

        if not failures:
            try:
                self.pipeline_module = importlib.import_module("douyin_video_pipeline")
            except Exception as exc:
                failures.append(f"主流程模块加载失败：{exc}")

        if self.pipeline_module is not None:
            try:
                edge_path = self.pipeline_module.find_edge()
            except Exception as exc:
                failures.append(f"浏览器检查失败：{exc}")
            else:
                if edge_path is None:
                    failures.append("未找到可用浏览器，请先安装浏览器后再运行。")
                else:
                    self.append_log("浏览器检查通过。")

        if self.ui_log_path is not None:
            self.append_log("运行记录文件已准备。")

        for item in warnings:
            self.append_log(f"提示：{item}")

        if failures:
            visible_failures = [sanitize_user_visible_text(item) for item in failures]
            for item in visible_failures:
                self.append_log(f"启动自检失败：{item}")
            self.set_stage("environment", "启动自检失败，请先处理提示内容。", state="error")
            self.set_problem("启动自检失败，请根据弹窗内容处理环境问题。", "error")
            self.set_startup_ready(False)
            messagebox.showerror("启动自检失败", "\n\n".join(visible_failures))
            return

        self.append_log("启动自检完成，可以开始使用。")
        self.set_stage("prepare", "环境检查通过。现在可以输入关键词、选择参考视频，或两者都提供后开始下载。")
        self.set_problem("当前没有需要处理的问题。", "success")
        self.set_startup_ready(True)
        self.schedule_autotest_action_if_needed()

    def prepare_install_location(self) -> None:
        if not is_frozen_runtime():
            return
        target_root = ensure_frozen_runtime_root_ready(prompt_user=True)
        if target_root is None:
            raise RuntimeError("未选择可用的保存位置。")
        self.runtime_root_var.set(f"保存位置：{target_root}")
        if ensure_desktop_shortcut() is not None:
            self.append_log("桌面快捷方式已准备。")

    def require_pipeline_ready(self) -> bool:
        if self.pipeline_module is None or not self.startup_ready:
            messagebox.showerror("环境未就绪", "程序启动自检还没有通过，请先处理提示里的问题。")
            return False
        return True

    def read_runtime_settings_from_ui(self, show_errors: bool = True) -> dict[str, float | int] | None:
        try:
            similarity_threshold = float(self.similarity_var.get().strip() or "0.72")
        except ValueError:
            if show_errors:
                self.set_problem("相似度请填写 0 到 1 之间的小数，例如 0.72。", "attention")
                messagebox.showwarning("配置不正确", "相似度请填写 0 到 1 之间的小数，例如 0.72。")
            return None

        try:
            scroll_rounds = int((self.max_collected_candidates_var.get().strip() or "10"))
            max_duration_seconds = int((self.max_duration_var.get().strip() or "45"))
            max_download_count = int((self.max_download_count_var.get().strip() or "15"))
        except ValueError:
            if show_errors:
                self.set_problem("滚动轮数、最大时长、下载上限都必须是整数。", "attention")
                messagebox.showwarning("配置不正确", "滚动轮数、最大时长、下载上限都必须是整数。")
            return None

        if not (0 < similarity_threshold <= 1):
            if show_errors:
                self.set_problem("相似度请填写 0 到 1 之间的小数，例如 0.72。", "attention")
                messagebox.showwarning("配置不正确", "相似度请填写 0 到 1 之间的小数，例如 0.72。")
            return None

        if scroll_rounds <= 0 or max_duration_seconds <= 0 or max_download_count <= 0:
            if show_errors:
                self.set_problem("滚动轮数、最大时长、下载上限都必须大于 0。", "attention")
                messagebox.showwarning("配置不正确", "滚动轮数、最大时长、下载上限都必须大于 0。")
            return None

        return {
            "similarity_threshold": similarity_threshold,
            "scroll_rounds": scroll_rounds,
            "max_duration_seconds": max_duration_seconds,
            "max_download_count": max_download_count,
        }

    def persist_runtime_settings(self, settings: dict[str, float | int], show_message: bool = False) -> bool:
        try:
            save_env_overrides(
                {
                    "DOUYIN_SIMILARITY_THRESHOLD": settings["similarity_threshold"],
                    "DOUYIN_SCROLL_ROUNDS": settings["scroll_rounds"],
                    "DOUYIN_MAX_SINGLE_VIDEO_DURATION": settings["max_duration_seconds"],
                    "DOUYIN_MAX_DOWNLOAD_COUNT": settings["max_download_count"],
                }
            )
        except Exception:
            self.set_problem("配置保存失败，本次仍会继续使用界面里的当前数值。", "attention")
            if show_message:
                messagebox.showwarning("保存失败", "配置保存失败，本次仍会继续使用界面里的当前数值。")
            return False

        self.append_log("运行配置已保存。")
        self.set_problem("配置已保存，下一次开始或继续采集会使用这些数值。", "success")
        if show_message:
            messagebox.showinfo("已保存", "配置已保存，下一次开始或继续采集会使用这些数值。")
        return True

    def save_runtime_settings_from_ui(self) -> None:
        settings = self.read_runtime_settings_from_ui(show_errors=True)
        if settings is None:
            return
        self.persist_runtime_settings(settings, show_message=True)

    def schedule_autotest_action_if_needed(self) -> None:
        action = get_autotest_action()
        if action not in {"open_search", "open_home"}:
            return
        if action == "open_search":
            keyword = get_autotest_keyword() or "水果"
            self.keyword_var.set(keyword)
            self.append_log(f"自动测试：准备打开抖音搜索页，关键词：{keyword}")
            self.root.after(400, self.open_search)
            return
        self.append_log("自动测试：准备打开抖音首页。")
        self.root.after(400, self.open_home)

    def open_search(self) -> None:
        if not self.require_pipeline_ready():
            return
        keyword = self.keyword_var.get().strip()
        reference_video = self.reference_video_var.get().strip()
        if not keyword and not reference_video:
            self.set_stage("prepare", "请先输入关键词，或选择一段参考视频。", state="attention")
            self.set_problem("关键词和参考视频至少提供一个，才能打开对应的抖音搜索页。", "attention")
            messagebox.showwarning("缺少搜索条件", "请先输入关键词，或选择一段参考视频。")
            return
        try:
            search_query = self.pipeline_module.build_search_query(keyword, reference_video)
            if keyword and search_query != keyword:
                self.keyword_var.set(search_query)
                self.append_log(f"已整理搜索词：{search_query}")
        except Exception as exc:
            message = sanitize_user_visible_text(str(exc))
            self.set_stage("prepare", message, state="attention")
            self.set_problem(message, "attention")
            messagebox.showwarning("搜索条件不足", message)
            return

        def worker() -> None:
            try:
                self.root.after(0, lambda: self.set_running(True))
                self.root.after(0, lambda: self.set_stage("open_edge", "正在打开浏览器，并检查登录/验证状态。"))
                self.root.after(0, lambda: self.set_problem("请在打开的浏览器页面里处理登录、滑块或验证码。", "attention"))
                self.root.after(0, lambda: self.append_log("正在打开浏览器并检查登录/验证状态。"))
                message = self.pipeline_module.prepare_douyin_search_page(
                    search_query,
                    log=lambda text: self.root.after(0, lambda t=text: self.handle_runtime_log(t)),
                    wait_for_user_ready=self.ask_user_ready_blocking,
                )
                self.root.after(0, lambda m=message: self.set_stage("collect", m))
                self.root.after(0, lambda: self.set_problem("搜索页已准备好。现在点击“开始搜索并下载”会继续采集。", "success"))
                self.root.after(0, lambda m=message: self.append_log(m))
            except Exception as exc:
                message = sanitize_user_visible_text(str(exc))
                self.root.after(0, lambda m=message: self.set_stage("open_edge", f"打开或检查失败：{m}", state="error"))
                self.root.after(0, lambda m=message: self.set_problem(f"打开或检查失败：{m}", "error"))
                self.root.after(0, lambda m=message: self.append_log(f"打开或检查失败：{m}"))
                self.root.after(0, lambda m=message: messagebox.showerror("打开失败", m))
            finally:
                self.root.after(0, lambda: self.set_running(False))

        self.submit_browser_job(worker)

    def open_home(self) -> None:
        if not self.require_pipeline_ready():
            return
        self.set_status("正在打开浏览器首页。")
        self.append_log("正在打开浏览器首页。")
        success, message = self.pipeline_module.navigate_existing_browser_session("", self.append_log)
        if not success:
            success, message = self.pipeline_module.open_douyin_in_edge("")
        visible_message = sanitize_user_visible_text(message)
        self.set_status(visible_message)
        self.append_log(visible_message)
        if not success:
            messagebox.showerror("打开失败", visible_message)

    def ask_user_ready(self, state: str, detail: str) -> bool:
        if state == "login_required":
            self.append_log("等待用户在浏览器里完成登录。")
            self.set_stage("verification", "请先在浏览器里完成登录，程序会自动继续检查。", state="attention")
            self.set_problem("请在刚打开的浏览器中完成登录。看到搜索结果后，程序会自动继续。", "attention")
        else:
            self.append_log(f"等待用户在浏览器里完成验证。当前检测：{detail}")
            if "验证码中间页" in detail:
                self.set_stage("verification", "验证码页正在加载；若灰屏，请在浏览器里按 Ctrl+F5 刷新，完成后会自动继续。", state="attention")
                self.set_problem("验证码中间页如果一直灰屏，请先在浏览器里按 Ctrl+F5 刷新，出现滑块后手动完成验证。看到搜索结果后程序会自动继续。", "attention")
            elif "拼图滑块" in detail or "滑块" in detail or "拼图" in detail:
                self.set_stage("verification", "请在浏览器里拖动滑块完成验证，程序会自动继续检查。", state="attention")
                self.set_problem("请在浏览器里完成滑块或验证码。看到搜索结果后，程序会自动继续。", "attention")
            else:
                self.set_stage("verification", "请先在浏览器里完成验证，程序会自动继续检查。", state="attention")
                self.set_problem("请在刚打开的浏览器中完成验证。看到搜索结果后，程序会自动继续。", "attention")
        return True

    def ask_user_ready_blocking(self, state: str, detail: str) -> bool:
        done = threading.Event()
        result = {"value": False}

        def prompt() -> None:
            result["value"] = self.ask_user_ready(state, detail)
            done.set()

        self.root.after(0, prompt)
        done.wait(timeout=5)
        return bool(result["value"])

    def start_download_workflow(self, continue_requested: bool = False) -> None:
        if not self.require_pipeline_ready():
            return

        active_state = None
        try:
            active_state = self.pipeline_module.get_active_task_state()
        except Exception:
            active_state = None
        if continue_requested and active_state is None:
            self.set_problem("当前没有可继续的采集任务。请先完成一次搜索下载。", "attention")
            messagebox.showinfo("暂无可继续任务", "当前没有可继续的采集任务。请先完成一次搜索下载。")
            return

        self.reset_progress_summaries()
        if continue_requested and active_state is not None:
            keyword = active_state.keyword or active_state.search_query
            reference_video = active_state.reference_video_path or ""
            self.keyword_var.set(keyword)
            self.reference_video_var.set(reference_video)
            self.set_problem("正在继续上一轮任务，会跳过已下载视频。", "info")
        else:
            keyword = self.keyword_var.get().strip()
            reference_video = self.reference_video_var.get().strip()
        if not keyword and not reference_video:
            self.set_stage("prepare", "请先输入关键词，或选择一段参考视频。", state="attention")
            self.set_problem("关键词和参考视频至少提供一个。两个都提供时筛选更准确。", "attention")
            messagebox.showwarning("缺少搜索条件", "请先输入关键词，或选择一段参考视频。")
            return

        try:
            search_query = self.pipeline_module.build_search_query(keyword, reference_video)
            if keyword and search_query != keyword:
                self.keyword_var.set(search_query)
                self.append_log(f"已整理搜索词：{search_query}")
                keyword = search_query
        except Exception as exc:
            message = sanitize_user_visible_text(str(exc))
            self.set_stage("prepare", message, state="attention")
            self.set_problem(message, "attention")
            messagebox.showwarning("搜索条件不足", message)
            return

        settings = self.read_runtime_settings_from_ui(show_errors=True)
        if settings is None:
            return

        self.persist_runtime_settings(settings, show_message=False)
        similarity_threshold = float(settings["similarity_threshold"])
        scroll_rounds = int(settings["scroll_rounds"])
        max_duration_seconds = int(settings["max_duration_seconds"])
        max_download_count = int(settings["max_download_count"])
        use_reference_video = bool(reference_video)

        def worker() -> None:
            try:
                worker_active_state = self.pipeline_module.get_active_task_state()
                same_task = self.pipeline_module.is_same_active_task(worker_active_state, search_query, reference_video)
                if same_task and worker_active_state is not None:
                    session_timestamp = worker_active_state.timestamp
                    self.current_session_timestamp = worker_active_state.timestamp
                    self.ui_log_path = Path(worker_active_state.log_dir) / "gui.log"
                    self.root.after(0, lambda: self.append_log("检测到同一任务，将继续使用上一轮目录和浏览器窗口。"))
                    self.root.after(0, lambda: self.set_stage("prepare", "检测到同一任务，将继续使用上一轮目录和浏览器窗口。"))
                else:
                    session_timestamp = self._switch_to_keyword_session_log(search_query)
                self.root.after(0, lambda: self.set_running(True))
                if continue_requested:
                    self.root.after(0, lambda: self.set_stage("prepare", "正在继续上一轮采集和下载。"))
                    self.root.after(0, lambda: self.append_log("开始执行继续采集并下载流程。"))
                elif use_reference_video and keyword:
                    self.root.after(0, lambda: self.set_stage("prepare", "正在准备关键词和参考视频联合搜索下载。"))
                    self.root.after(0, lambda: self.append_log("开始执行关键词 + 参考视频联合搜索下载流程。"))
                elif use_reference_video:
                    self.root.after(0, lambda: self.set_stage("prepare", "正在从参考视频提取搜索词并筛选下载。"))
                    self.root.after(0, lambda: self.append_log("开始执行参考视频搜索下载流程。"))
                else:
                    self.root.after(0, lambda: self.set_stage("prepare", "正在准备关键词搜索和下载。"))
                    self.root.after(0, lambda: self.append_log("开始执行关键词搜索和下载流程。"))
                output_dir = self.pipeline_module.process_search_and_download(
                    keyword=keyword,
                    reference_video_path=reference_video,
                    similarity_threshold=similarity_threshold,
                    log=lambda text: self.root.after(0, lambda t=text: self.handle_runtime_log(t)),
                    wait_for_user_ready=self.ask_user_ready_blocking,
                    session_timestamp=session_timestamp,
                    scroll_rounds=scroll_rounds,
                    max_duration_seconds=max_duration_seconds,
                    max_download_count=max_download_count,
                    author_blacklist=self.author_blacklist_set,
                    author_blacklist_path=self.author_blacklist_path_var.get().strip(),
                    continue_previous=bool(continue_requested or same_task),
                )
                result_path = Path(output_dir)
                self.last_output_dir = result_path
                downloaded_count = count_downloaded_video_files(result_path)
                complete_message = f"下载完成，本轮成功下载 {downloaded_count} 个视频。"
                complete_detail = f"{complete_message} 结果已保存到：{result_path}"
                self.root.after(0, lambda m=complete_detail: self.set_stage("complete", m))
                self.root.after(
                    0,
                    lambda c=downloaded_count: self.download_summary_var.set(f"下载进度：已完成，本轮成功下载 {c} 个视频"),
                )
                self.root.after(
                    0,
                    lambda m=complete_message: self.set_problem(
                        f"{m} 你可以点击“继续采集并下载”追加素材，或打开结果目录查看文件。",
                        "success",
                    ),
                )
                self.root.after(0, lambda m=complete_detail: self.append_log(m))
                self.root.after(0, self.refresh_button_states)
                self.root.after(
                    0,
                    lambda m=complete_message, p=result_path: messagebox.showinfo(
                        "完成",
                        f"{m}\n\n结果文件夹：\n{p}",
                    ),
                )
            except Exception as exc:
                message = sanitize_user_visible_text(str(exc))
                artifact_dir = get_project_path("DOUYIN_ARTIFACT_DIR", "artifacts")
                self.root.after(0, lambda m=message: self.set_stage(self.current_stage_key, f"执行失败：{m}", state="error"))
                self.root.after(0, lambda m=message: self.set_problem(f"执行失败：{m}", "error"))
                self.root.after(0, lambda m=message: self.append_log(f"执行失败：{m}"))
                self.root.after(0, lambda: self.append_log(f"如果需要排查，请查看：{artifact_dir}"))
                self.root.after(
                    0,
                    lambda m=message, a=artifact_dir: messagebox.showerror(
                        "执行失败",
                        f"{m}\n\n如需排查，请查看：\n{a}",
                    ),
                )
            finally:
                self.root.after(0, lambda: self.set_running(False))

        self.submit_browser_job(worker)


def main() -> None:
    root = tk.Tk()
    app = DouyinSearchApp(root)
    auto_close_ms = parse_auto_close_ms()
    if auto_close_ms:
        root.after(auto_close_ms, app.on_close)
    root.mainloop()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("运行失败：", exc)
        if len(sys.argv) == 1:
            input("按回车关闭窗口...")
        raise
