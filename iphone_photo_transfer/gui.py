"""轻量现代风格 tkinter GUI。"""

import ctypes
import os
import queue
import re
import threading
import traceback
from tkinter import filedialog, font as tkfont, messagebox, ttk
import tkinter as tk

try:
    import sv_ttk  # type: ignore
except Exception:  # pragma: no cover - 主题是可选的
    sv_ttk = None

from . import APP_NAME, __version__
from .dcim import DcimIndex, DcimScanner
from .device import wait_for_device
from .errors import AlbumNotFoundError, PhotosDbError
from .exiftool import ExifTool
from .icloud import (
    check_icloud_connectivity,
    device_network_hint,
    partition_assets,
    wait_for_icloud_download,
)
from .logging_utils import configure_logging
from .models import (
    EstimateResult,
    SelectionResult,
    TransferOptions,
    TransferSummary,
)
from .photos_db import PhotosDatabase
from .planner import estimate_selection
from .records import RecordStore
from .transfer import AfcFileSource, TransferEngine
from .util import (
    format_bytes,
    format_speed,
    human_duration,
    run_id_now,
    validate_date_range,
    write_json_atomic,
    read_json,
)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(PROJECT_ROOT, "config.json")
CACHE_ROOT = os.path.join(PROJECT_ROOT, ".cache")


class TransferApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("%s v%s" % (APP_NAME, __version__))
        self.geometry("1040x820")
        self.minsize(900, 700)

        self.config_data = read_json(CONFIG_PATH, {}) or {}
        self._last_target = str(self.config_data.get("last_target", ""))
        self._target_chosen_this_run = False
        self._target_requires_reselect = False
        self._pending = None
        self._estimate = None
        self._busy = False
        self._busy_mode = ""
        self._thread = None
        self.cancel_event = threading.Event()
        self.pause_event = threading.Event()

        self.event_queue = queue.Queue()
        self.log_queue = queue.Queue()
        self._albums = []
        self._album_by_display = {}
        self._album_by_title = {}

        self._setup_style()
        self._build_ui()
        configure_logging(gui_queue=self.log_queue)
        self._append_log("程序已启动。请连接 iPhone，解锁并允许访问照片。")
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(150, self._poll_events)
        self.after(500, self._quick_probe_async)

    # ------------------------------------------------------------------
    # 样式与布局
    # ------------------------------------------------------------------
    def _setup_style(self):
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
        if sv_ttk is not None:
            try:
                sv_ttk.set_theme("light")
            except Exception:
                pass
        else:
            try:
                ttk.Style().theme_use("vista")
            except Exception:
                pass

        families = set(tkfont.families())
        family = "Microsoft YaHei UI"
        if family not in families:
            family = "Microsoft YaHei" if "Microsoft YaHei" in families else "Segoe UI"
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
            try:
                tkfont.nametofont(name).configure(family=family, size=10)
            except Exception:
                pass
        self._mono_family = "Consolas" if "Consolas" in families else "Courier New"
        self.option_add("*Font", (family, 10))

    def _build_ui(self):
        self.configure(background=self._bg())
        self.columnconfigure(0, weight=1)
        self.rowconfigure(6, weight=1)

        self._build_header().grid(row=0, column=0, sticky="ew", padx=18, pady=(14, 6))
        self._build_device_card().grid(row=1, column=0, sticky="ew", padx=18, pady=6)
        self._build_source_card().grid(row=2, column=0, sticky="ew", padx=18, pady=6)
        self._build_actions().grid(row=3, column=0, sticky="ew", padx=18, pady=4)
        self._build_estimate_card().grid(row=4, column=0, sticky="ew", padx=18, pady=6)
        self._build_progress_card().grid(row=5, column=0, sticky="ew", padx=18, pady=6)
        self._build_log_card().grid(row=6, column=0, sticky="nsew", padx=18, pady=(6, 14))

    def _bg(self):
        try:
            return ttk.Style().lookup("TFrame", "background") or "#f3f3f3"
        except Exception:
            return "#f3f3f3"

    def _build_header(self):
        frame = ttk.Frame(self)
        frame.columnconfigure(0, weight=1)
        title = ttk.Label(frame, text=APP_NAME, font=("Microsoft YaHei UI", 17, "bold"))
        title.grid(row=0, column=0, sticky="w")
        subtitle = ttk.Label(
            frame,
            text="原始画质导出 · Live Photo 转静态 · 每 50 张分批校验 · 记录时间/地点/大小/来源",
            foreground="#667085",
        )
        subtitle.grid(row=1, column=0, sticky="w", pady=(2, 0))
        self.theme_btn = ttk.Button(frame, text="切换深色/浅色", command=self._toggle_theme)
        self.theme_btn.grid(row=0, column=1, rowspan=2, sticky="e")
        return frame

    def _build_device_card(self):
        card = ttk.LabelFrame(self, text=" 设备与权限 ", padding=12)
        card.columnconfigure(0, weight=1)

        self.device_label_var = tk.StringVar(value="未连接")
        self.device_detail_var = tk.StringVar(value="请用 USB 数据线连接 iPhone，保持解锁。")
        ttk.Label(card, textvariable=self.device_label_var, font=("Microsoft YaHei UI", 11, "bold")).grid(
            row=0, column=0, sticky="w"
        )
        ttk.Label(card, textvariable=self.device_detail_var, foreground="#667085").grid(
            row=1, column=0, sticky="w", pady=(2, 6)
        )

        self.banner = tk.Label(
            card,
            text="等待连接 iPhone",
            anchor="w",
            justify="left",
            padx=10,
            pady=7,
            background="#fef3c7",
            foreground="#92400e",
            wraplength=880,
        )
        self.banner.grid(row=2, column=0, sticky="ew", pady=(0, 8))

        buttons = ttk.Frame(card)
        buttons.grid(row=3, column=0, sticky="w")
        self.probe_btn = ttk.Button(buttons, text="检测设备", command=self._quick_probe_async)
        self.probe_btn.pack(side="left", padx=(0, 8))
        self.refresh_btn = ttk.Button(buttons, text="刷新相册", command=self._refresh_albums_async)
        self.refresh_btn.pack(side="left")
        ttk.Label(
            buttons,
            text="提示：首次连接需在手机上点“信任”，并输入锁屏密码；出现“允许访问照片和视频”请点允许。",
            foreground="#667085",
        ).pack(side="left", padx=12)
        return card

    def _build_source_card(self):
        card = ttk.LabelFrame(self, text=" 导出条件 ", padding=12)
        card.columnconfigure(1, weight=1)
        card.columnconfigure(3, weight=1)

        ttk.Label(card, text="相册名称").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=4)
        self.album_var = tk.StringVar()
        self.album_combo = ttk.Combobox(card, textvariable=self.album_var, state="normal")
        self.album_combo.grid(row=0, column=1, columnspan=3, sticky="ew", pady=4)
        self.album_combo.bind("<<ComboboxSelected>>", lambda _e: self._invalidate_estimate())

        ttk.Label(card, text="开始日期").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=4)
        self.start_var = tk.StringVar()
        self.start_entry = ttk.Entry(card, textvariable=self.start_var, width=16)
        self.start_entry.grid(row=1, column=1, sticky="w", pady=4)
        ttk.Label(card, text="结束日期").grid(row=1, column=2, sticky="e", padx=(18, 8), pady=4)
        self.end_var = tk.StringVar()
        self.end_entry = ttk.Entry(card, textvariable=self.end_var, width=16)
        self.end_entry.grid(row=1, column=3, sticky="w", pady=4)
        ttk.Label(
            card,
            text="格式 YYYY-MM-DD；留空表示不限。按拍摄时间筛选，结束日期包含当天。",
            foreground="#667085",
        ).grid(row=2, column=0, columnspan=4, sticky="w", pady=(0, 4))

        ttk.Label(card, text="目标文件夹").grid(row=3, column=0, sticky="w", padx=(0, 8), pady=4)
        self.target_var = tk.StringVar(value="")
        self.target_entry = ttk.Entry(card, textvariable=self.target_var, state="readonly")
        self.target_entry.grid(row=3, column=1, columnspan=2, sticky="ew", pady=4)
        self.target_btn = ttk.Button(card, text="选择文件夹…", command=self._choose_target)
        self.target_btn.grid(row=3, column=3, sticky="w", padx=(8, 0), pady=4)
        ttk.Label(
            card,
            text="每次新任务都会重新弹窗选择目标文件夹；上次路径只作为选择框的起始位置。",
            foreground="#667085",
        ).grid(row=4, column=0, columnspan=4, sticky="w", pady=(0, 4))

        ttk.Label(card, text="每批数量").grid(row=5, column=0, sticky="w", padx=(0, 8), pady=4)
        self.batch_var = tk.StringVar(value=str(self.config_data.get("batch_size", 50)))
        self.batch_spin = ttk.Spinbox(card, from_=1, to=1000, textvariable=self.batch_var, width=8)
        self.batch_spin.grid(row=5, column=1, sticky="w", pady=4)
        ttk.Label(
            card,
            text="默认 50 张；每批完成后按“文件数 + 总字节”校验。",
            foreground="#667085",
        ).grid(row=5, column=2, columnspan=2, sticky="w", padx=(18, 0), pady=4)

        options = ttk.Frame(card)
        options.grid(row=6, column=0, columnspan=4, sticky="w", pady=(6, 0))
        self.fail_fast_var = tk.BooleanVar(value=True)
        self.fail_fast_chk = ttk.Checkbutton(
            options, text="批次校验失败时暂停", variable=self.fail_fast_var
        )
        self.fail_fast_chk.pack(side="left", padx=(0, 16))
        self.icloud_var = tk.BooleanVar(value=False)
        self.icloud_chk = ttk.Checkbutton(
            options,
            text="在 iCloud 的照片也尝试加载传输",
            variable=self.icloud_var,
        )
        self.icloud_chk.pack(side="left", padx=(0, 16))
        self.sha_var = tk.BooleanVar(value=False)
        self.sha_chk = ttk.Checkbutton(
            options,
            text="计算 SHA-256（阶段二查重用，默认关闭）",
            variable=self.sha_var,
        )
        self.sha_chk.pack(side="left", padx=(0, 16))
        ttk.Label(options, text="失败重试").pack(side="left")
        self.retries_var = tk.StringVar(value="2")
        self.retries_spin = ttk.Spinbox(options, from_=0, to=5, textvariable=self.retries_var, width=4)
        self.retries_spin.pack(side="left", padx=(4, 0))
        ttk.Label(options, text="次").pack(side="left", padx=(2, 0))

        for var in (
            self.album_var,
            self.start_var,
            self.end_var,
            self.target_var,
            self.batch_var,
            self.retries_var,
            self.icloud_var,
        ):
            var.trace_add("write", lambda *_a: self._invalidate_estimate())
        return card

    def _build_actions(self):
        frame = ttk.Frame(self)
        frame.columnconfigure(0, weight=1)
        left = ttk.Frame(frame)
        left.grid(row=0, column=0, sticky="w")
        self.estimate_btn = ttk.Button(left, text="预估空间", command=self._estimate_async)
        self.estimate_btn.pack(side="left", padx=(0, 8))
        self.execute_btn = ttk.Button(
            left, text="确认执行", style="Accent.TButton", command=self._execute
        )
        self.execute_btn.pack(side="left", padx=(0, 8))
        self.execute_btn.state(["disabled"])
        self.pause_btn = ttk.Button(left, text="暂停", command=self._toggle_pause)
        self.pause_btn.pack(side="left", padx=(0, 8))
        self.pause_btn.state(["disabled"])
        self.cancel_btn = ttk.Button(left, text="取消", command=self._cancel)
        self.cancel_btn.pack(side="left", padx=(0, 8))
        self.cancel_btn.state(["disabled"])

        right = ttk.Frame(frame)
        right.grid(row=0, column=1, sticky="e")
        self.open_btn = ttk.Button(right, text="打开目标目录", command=self._open_target)
        self.open_btn.pack(side="left", padx=(0, 8))
        self.records_btn = ttk.Button(right, text="打开记录目录", command=self._open_records)
        self.records_btn.pack(side="left")
        return frame

    def _build_estimate_card(self):
        card = ttk.LabelFrame(self, text=" 空间预估 ", padding=12)
        for column in range(4):
            card.columnconfigure(column, weight=1)

        self.est_photos_var = tk.StringVar(value="—")
        self.est_live_var = tk.StringVar(value="—")
        self.est_video_var = tk.StringVar(value="—")
        self.est_size_var = tk.StringVar(value="—")
        self.est_free_var = tk.StringVar(value="—")
        self.est_batch_var = tk.StringVar(value="—")
        self.est_existing_var = tk.StringVar(value="—")
        self.est_required_var = tk.StringVar(value="—")
        self.est_icloud_var = tk.StringVar(value="—")

        items = [
            ("本地可传", self.est_photos_var, 0, 0),
            ("Live Photo", self.est_live_var, 0, 2),
            ("跳过视频", self.est_video_var, 1, 0),
            ("预计大小", self.est_size_var, 1, 2),
            ("目标盘可用", self.est_free_var, 2, 0),
            ("预计占用", self.est_required_var, 2, 2),
            ("批次数", self.est_batch_var, 3, 0),
            ("已存在可跳过", self.est_existing_var, 3, 2),
            ("仅在 iCloud", self.est_icloud_var, 4, 0),
        ]
        for label, var, row, column in items:
            holder = ttk.Frame(card)
            holder.grid(row=row, column=column, columnspan=2, sticky="ew", pady=2)
            ttk.Label(holder, text=label + "：", foreground="#667085", width=12).pack(side="left")
            ttk.Label(holder, textvariable=var, font=("Microsoft YaHei UI", 10, "bold")).pack(side="left")

        self.est_warn_var = tk.StringVar(value="")
        self.est_warn_label = tk.Label(
            card,
            textvariable=self.est_warn_var,
            anchor="w",
            justify="left",
            wraplength=900,
            foreground="#b45309",
            background=self._bg(),
        )
        self.est_warn_label.grid(row=5, column=0, columnspan=4, sticky="ew", pady=(6, 0))
        return card

    def _build_progress_card(self):
        card = ttk.LabelFrame(self, text=" 传输进度 ", padding=12)
        card.columnconfigure(0, weight=1)

        self.status_var = tk.StringVar(value="就绪")
        self.current_file_var = tk.StringVar(value="")
        self.count_var = tk.StringVar(value="0 / 0")
        self.batch_progress_var = tk.StringVar(value="批次：—")
        self.speed_var = tk.StringVar(value="")
        self.eta_var = tk.StringVar(value="")

        top = ttk.Frame(card)
        top.grid(row=0, column=0, sticky="ew")
        top.columnconfigure(0, weight=1)
        ttk.Label(top, textvariable=self.status_var, font=("Microsoft YaHei UI", 10, "bold")).grid(
            row=0, column=0, sticky="w"
        )
        ttk.Label(top, textvariable=self.count_var, foreground="#667085").grid(
            row=0, column=1, sticky="e"
        )

        self.overall_bar = ttk.Progressbar(card, mode="determinate", maximum=1, value=0)
        self.overall_bar.grid(row=1, column=0, sticky="ew", pady=(6, 4))

        self.batch_bar = ttk.Progressbar(card, mode="determinate", maximum=1, value=0)
        self.batch_bar.grid(row=2, column=0, sticky="ew", pady=(0, 4))

        bottom = ttk.Frame(card)
        bottom.grid(row=3, column=0, sticky="ew")
        bottom.columnconfigure(0, weight=1)
        ttk.Label(bottom, textvariable=self.current_file_var, foreground="#475467").grid(
            row=0, column=0, sticky="w"
        )
        ttk.Label(bottom, textvariable=self.batch_progress_var, foreground="#475467").grid(
            row=0, column=1, sticky="e"
        )
        ttk.Label(bottom, textvariable=self.speed_var, foreground="#667085").grid(
            row=1, column=0, sticky="w", pady=(2, 0)
        )
        ttk.Label(bottom, textvariable=self.eta_var, foreground="#667085").grid(
            row=1, column=1, sticky="e", pady=(2, 0)
        )
        return card

    def _build_log_card(self):
        card = ttk.LabelFrame(self, text=" 运行日志 ", padding=8)
        card.columnconfigure(0, weight=1)
        card.rowconfigure(0, weight=1)
        text_frame = ttk.Frame(card)
        text_frame.grid(row=0, column=0, sticky="nsew")
        text_frame.columnconfigure(0, weight=1)
        text_frame.rowconfigure(0, weight=1)
        self.log_text = tk.Text(
            text_frame,
            height=10,
            wrap="word",
            state="disabled",
            background="#111827",
            foreground="#d1d5db",
            insertbackground="#d1d5db",
            font=(self._mono_family, 9),
            relief="flat",
            padx=8,
            pady=6,
        )
        self.log_text.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(text_frame, orient="vertical", command=self.log_text.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=scrollbar.set)
        return card

    # ------------------------------------------------------------------
    # 设备 / 相册
    # ------------------------------------------------------------------
    def _quick_probe_async(self):
        if self._busy:
            return
        self._start_worker(self._quick_probe_worker, "probe")

    def _quick_probe_worker(self):
        from .device import quick_probe

        result = quick_probe()
        self._post("probe", result)

    def _refresh_albums_async(self):
        if self._busy:
            return
        self._start_worker(self._refresh_albums_worker, "albums")

    def _refresh_albums_worker(self):
        session = None
        db = None
        try:
            from .device import connect

            self._post("device_status", "connecting", "正在连接 iPhone，请保持解锁...")
            session = connect(pair_timeout=180)
            self._post("device_info", session.info)
            self._post("device_status", "connected", "已连接：%s" % session.info.display)
            afc = session.open_afc()
            db = PhotosDatabase.from_afc(
                afc,
                CACHE_ROOT,
                on_status=lambda msg: self._post("log", msg),
                cache_key=session.info.udid,
            )
            albums = db.list_albums()
            self._post("albums", albums)
            self._post("log", "已读取 %d 个相册。" % len(albums))
            self._post("albums_loaded")
        finally:
            if db is not None:
                db.close()
            if session is not None:
                session.close()

    # ------------------------------------------------------------------
    # 目标目录
    # ------------------------------------------------------------------
    def _choose_target(self):
        initial = self.target_var.get().strip() or self._last_target or PROJECT_ROOT
        path = filedialog.askdirectory(
            title="选择本次传输的目标文件夹",
            initialdir=initial if os.path.isdir(initial) else PROJECT_ROOT,
        )
        if not path:
            return
        path = os.path.abspath(path)
        self._last_target = path
        self._target_chosen_this_run = True
        self._target_requires_reselect = False
        self.target_var.set(path)
        self._save_config()
        self._invalidate_estimate()
        self._append_log("目标文件夹：%s" % path)

    def _ensure_target(self) -> bool:
        if (
            self.target_var.get().strip()
            and self._target_chosen_this_run
            and not self._target_requires_reselect
        ):
            return True
        self._choose_target()
        return bool(
            self.target_var.get().strip()
            and self._target_chosen_this_run
            and not self._target_requires_reselect
        )

    def _save_config(self):
        write_json_atomic(
            CONFIG_PATH,
            {
                "last_target": self._last_target,
                "batch_size": self.batch_var.get().strip(),
            },
        )

    # ------------------------------------------------------------------
    # 预估
    # ------------------------------------------------------------------
    def _estimate_async(self):
        if self._busy:
            return
        if not self._ensure_target():
            return
        try:
            start_date, end_date = validate_date_range(
                self.start_var.get().strip(), self.end_var.get().strip()
            )
        except ValueError as exc:
            messagebox.showerror("日期格式错误", str(exc))
            return
        try:
            batch_size = int(self.batch_var.get().strip() or "50")
            if batch_size < 1 or batch_size > 1000:
                raise ValueError
        except ValueError:
            messagebox.showerror("参数错误", "每批数量必须是 1–1000 之间的整数。")
            return
        try:
            retries = int(self.retries_var.get().strip() or "2")
            if retries < 0 or retries > 5:
                raise ValueError
        except ValueError:
            messagebox.showerror("参数错误", "失败重试次数必须是 0–5 之间的整数。")
            return

        album_text = self._normalize_album_input(self.album_var.get())
        start_text = self.start_var.get().strip()
        end_text = self.end_var.get().strip()
        target = self.target_var.get().strip()
        sha256 = bool(self.sha_var.get())
        fail_fast = bool(self.fail_fast_var.get())
        icloud_enabled = bool(self.icloud_var.get())
        self._pending = None
        self.execute_btn.state(["disabled"])
        self._start_worker(
            lambda: self._estimate_worker(
                album_text,
                start_date,
                end_date,
                target,
                batch_size,
                retries,
                start_text,
                end_text,
                sha256,
                fail_fast,
                icloud_enabled,
            ),
            "estimate",
        )

    def _estimate_worker(
        self,
        album_text,
        start_date,
        end_date,
        target,
        batch_size,
        retries,
        start_text,
        end_text,
        sha256,
        fail_fast,
        icloud_enabled,
    ):
        session = None
        db = None
        try:
            session = wait_for_device(
                cancel_event=self.cancel_event,
                on_status=lambda state, message: self._post(
                    "device_status", state, message
                ),
            )
            self._post("device_info", session.info)
            afc = session.open_afc()

            mode = "album"
            db_error = ""
            album_pk = None
            album_name = album_text
            selection = None

            try:
                db = PhotosDatabase.from_afc(
                    afc,
                    CACHE_ROOT,
                    on_status=lambda msg: self._post("log", msg),
                    cache_key=session.info.udid,
                )
                albums = db.list_albums()
                self._post("albums", albums)
                if not album_text:
                    raise AlbumNotFoundError(
                        "请选择相册名称。已读取到的相册：" + _album_names(albums)
                    )
                album = db.find_album(album_text)
                if album is None:
                    raise AlbumNotFoundError(
                        "相册“%s”不存在。可选相册：%s"
                        % (album_text, _album_names(albums))
                    )
                album_pk = album.pk
                album_name = album.title
                selection = db.get_assets(album.pk, start_date, end_date)
            except PhotosDbError as exc:
                db_error = str(exc)
                mode = "date"
                if not album_text:
                    suffix = ""
                    if start_date or end_date:
                        suffix = "_%s_%s" % (
                            start_date.isoformat() if start_date else "开始",
                            end_date.isoformat() if end_date else "结束",
                        )
                    album_name = "按时间导出" + suffix
                self._post(
                    "log",
                    "无法读取相册数据库，已降级为按时间扫描 DCIM：%s" % exc,
                )
                selection = DcimScanner(
                    afc, on_status=lambda msg: self._post("device_status", "scanning", msg)
                ).scan(start_date, end_date)
            finally:
                if db is not None:
                    db.close()
                    db = None

            if mode == "date" and db_error:
                selection.warnings.insert(
                    0,
                    "相册数据库读取失败，当前按时间范围扫描 DCIM；相册名仅作为输出文件夹名。",
                )

            def on_partition(data):
                done = data.get("done", 0)
                total = data.get("total", 0)
                if done == 1 or done % 50 == 0 or done == total:
                    self._post(
                        "device_status",
                        "checking",
                        "正在检查本地/iCloud 状态 %d/%d..." % (done, total),
                    )

            local_assets, cloud_assets = partition_assets(
                afc,
                selection.assets,
                on_progress=on_partition,
                cancel_event=self.cancel_event,
            )
            if self.cancel_event.is_set():
                self._post("cancelled", "已取消预估")
                return

            warnings = list(selection.warnings)
            cloud_bytes = sum(int(asset.db_size or 0) for asset in cloud_assets)
            if cloud_assets:
                warnings.append(
                    "另有 %d 张仅在 iCloud（约 %s）；iCloud 原片需要手机联网并在照片 App 中下载后才能通过数据线传输。"
                    % (len(cloud_assets), format_bytes(cloud_bytes))
                )
                if not icloud_enabled:
                    warnings.append("未勾选“在 iCloud 的照片也尝试加载传输”，本次只传本地照片。")
            local_selection = SelectionResult(
                assets=local_assets,
                skipped_video_count=selection.skipped_video_count,
                live_photo_count=sum(1 for asset in local_assets if asset.is_live),
                total_album_count=len(selection.assets),
                warnings=warnings,
            )
            estimate = estimate_selection(
                local_selection,
                target_root=target,
                album_name=album_name,
                batch_size=batch_size,
                check_existing=True,
            )
            estimate.icloud_count = len(cloud_assets)
            estimate.icloud_bytes = cloud_bytes
            if icloud_enabled and cloud_assets:
                estimate.required_bytes += int(cloud_bytes * 1.05)
                estimate.enough_space = (
                    not estimate.free_bytes
                    or estimate.required_bytes <= estimate.free_bytes
                )

            hint_ok, hint_detail = device_network_hint(session.lockdown)
            payload = {
                "selection": local_selection,
                "local_assets": local_assets,
                "cloud_assets": cloud_assets,
                "estimate": estimate,
                "album_name": album_name,
                "album_pk": album_pk,
                "mode": mode,
                "target": target,
                "batch_size": batch_size,
                "start_text": start_text,
                "end_text": end_text,
                "retries": retries,
                "sha256": sha256,
                "fail_fast": fail_fast,
                "icloud_enabled": icloud_enabled,
                "network_hint": bool(hint_ok),
                "network_detail": hint_detail,
                "db_error": db_error,
            }
            self._post("estimate_done", payload)
        except Exception as exc:
            if self.cancel_event.is_set():
                self._post("cancelled", "已取消预估")
            else:
                self._post("error", str(exc), traceback.format_exc())
        finally:
            if session is not None:
                session.close()

    # ------------------------------------------------------------------
    # 执行
    # ------------------------------------------------------------------
    def _execute(self):
        if self._busy or self._pending is None:
            messagebox.showinfo("提示", "请先点击“预估空间”，确认照片数量和大小。")
            return
        pending = self._pending
        estimate = pending["estimate"]
        cloud_assets = list(pending.get("cloud_assets") or [])
        if estimate.photo_count <= 0 and not cloud_assets:
            messagebox.showinfo("没有照片", "所选相册/时间范围内没有可导出的静态照片。")
            return
        if not estimate.enough_space:
            messagebox.showerror(
                "空间不足",
                "目标磁盘空间不足。\n\n预计需要：%s\n当前可用：%s"
                % (format_bytes(estimate.required_bytes), format_bytes(estimate.free_bytes)),
            )
            return

        date_text = "%s 至 %s" % (
            pending["start_text"] or "不限",
            pending["end_text"] or "不限",
        )
        message = (
            "即将开始导出：\n\n"
            "相册/标签：%s\n"
            "时间范围：%s\n"
            "目标文件夹：%s\n"
            "本地可传：%d 张（Live Photo %d 张，MOV 不传）\n"
            "仅在 iCloud：%d 张（%s）\n"
            "预计大小：%s（含安全余量）\n"
            "分批校验：每 %d 张检查文件数 + 总字节\n\n"
            "确定执行吗？"
            % (
                pending["album_name"],
                date_text,
                pending["target"],
                estimate.photo_count,
                estimate.live_photo_count,
                estimate.icloud_count,
                format_bytes(estimate.icloud_bytes),
                format_bytes(estimate.required_bytes),
                pending["batch_size"],
            )
        )
        if not messagebox.askyesno("确认执行", message, icon="question"):
            return

        wait_icloud = False
        icloud_note = ""
        if cloud_assets:
            if pending.get("icloud_enabled"):
                self.config(cursor="watch")
                try:
                    ok, detail = check_icloud_connectivity(
                        bool(pending.get("network_hint"))
                    )
                finally:
                    self.config(cursor="")
                self._append_log("iCloud 连接检查：" + detail)
                if not ok:
                    if not messagebox.askyesno(
                        "iCloud 连接不可用",
                        "iCloud 连接检查失败：\n%s\n\n"
                        "建议本次只传输本地照片。\n"
                        "仅存在于 iCloud 的 %d 张照片会记录文件名、时间、大小、来源，"
                        "但不会传输。\n\n是否继续只传本地照片？"
                        % (detail, len(cloud_assets)),
                        icon="warning",
                    ):
                        return
                    icloud_note = "iCloud 连接不可用（%s），仅记录未传输" % detail
                else:
                    choice = messagebox.askyesnocancel(
                        "加载 iCloud 照片",
                        "检测到 %d 张仅存在于 iCloud 的照片。\n\n"
                        "请保持 iPhone 联网，并在照片 App 中打开相册“%s”，"
                        "点开这些照片以下载原片。\n\n"
                        "是：等待最多 3 分钟，自动检测并传输已下载的照片\n"
                        "否：本次只传本地照片，iCloud-only 照片仅记录\n"
                        "取消：中止本次任务"
                        % (len(cloud_assets), pending["album_name"]),
                        icon="question",
                    )
                    if choice is None:
                        return
                    if choice:
                        wait_icloud = True
                        icloud_note = "等待 iCloud 下载超时，剩余照片仅记录未传输"
                    else:
                        icloud_note = "用户选择仅传输本地，iCloud-only 照片仅记录"
            else:
                icloud_note = "未启用 iCloud 加载，iCloud-only 照片仅记录"

        pending["wait_icloud"] = wait_icloud
        pending["icloud_note"] = icloud_note
        resume = False
        run_id = run_id_now()
        state = RecordStore.load_state(pending["target"])
        if state and state.get("status") in ("running", "paused", "failed"):
            same_task = (
                state.get("album") == pending["album_name"]
                and (state.get("date_start") or "") == (pending["start_text"] or "")
                and (state.get("date_end") or "") == (pending["end_text"] or "")
            )
            if same_task and messagebox.askyesno(
                "发现未完成任务",
                "检测到同一相册/时间范围的上次任务（%s）。\n是否从已完成批次之后继续？"
                % state.get("run_id", ""),
            ):
                resume = True
                run_id = str(state.get("run_id") or run_id)

        options = TransferOptions(
            target_root=pending["target"],
            batch_size=pending["batch_size"],
            compute_sha256=pending["sha256"],
            retries=pending["retries"],
            fail_fast=pending["fail_fast"],
            album_name=pending["album_name"],
        )
        log_path = os.path.join(pending["target"], "_records", "logs", run_id + ".log")
        try:
            configure_logging(log_path, self.log_queue)
        except Exception:
            pass

        self._pending = pending
        self._start_worker(
            lambda: self._transfer_worker(pending, options, run_id, resume),
            "transfer",
        )

    def _transfer_worker(self, pending, options, run_id, resume):
        session = None
        records = None
        try:
            session = wait_for_device(
                cancel_event=self.cancel_event,
                on_status=lambda state, message: self._post(
                    "device_status", state, message
                ),
            )
            self._post("device_info", session.info)
            afc = session.open_afc()
            cloud_assets = list(pending.get("cloud_assets") or [])
            local_assets = list(pending.get("local_assets") or [])

            if pending.get("wait_icloud") and cloud_assets:
                self._post("icloud_wait_start", len(cloud_assets), 180)
                newly_local, remaining = wait_for_icloud_download(
                    afc,
                    cloud_assets,
                    timeout=180,
                    interval=3,
                    on_progress=lambda data: self._post("icloud_wait_progress", data),
                    cancel_event=self.cancel_event,
                )
                local_assets.extend(newly_local)
                cloud_assets = remaining
                pending["cloud_assets"] = cloud_assets
                pending["selection"] = SelectionResult(
                    assets=local_assets,
                    skipped_video_count=pending["selection"].skipped_video_count,
                    live_photo_count=sum(
                        1 for asset in local_assets if asset.is_live
                    ),
                    total_album_count=pending["selection"].total_album_count,
                    warnings=list(pending["selection"].warnings),
                )
                self._post("icloud_wait_done", len(newly_local), len(remaining))

            records = RecordStore(
                target_root=options.target_root,
                run_id=run_id,
                device_info=session.info,
                album=pending["album_name"],
                date_start=pending["start_text"],
                date_end=pending["end_text"],
                resume=resume,
            )
            if cloud_assets:
                note = pending.get("icloud_note") or "仅 iCloud，未下载到手机"
                records.write_icloud_only(cloud_assets, note)
                self._post(
                    "log",
                    "已记录 %d 张仅 iCloud 的照片（未传输）：%s"
                    % (len(cloud_assets), note),
                )

            dcim_index = DcimIndex(afc) if pending["mode"] == "album" else None
            engine = TransferEngine(
                source=AfcFileSource(afc),
                record_store=records,
                album_name=pending["album_name"],
                options=options,
                selection=pending["selection"],
                cancel_event=self.cancel_event,
                pause_event=self.pause_event,
                exiftool=ExifTool(),
                dcim_index=dcim_index,
                resume=resume,
                date_start_text=pending["start_text"],
                date_end_text=pending["end_text"],
            )
            engine.on_progress = lambda data: self._post("progress", data)
            engine.on_batch = lambda batch: self._post("batch", batch)
            summary = engine.run()
            self._post("transfer_done", summary)
        except Exception as exc:
            if self.cancel_event.is_set():
                self._post("cancelled", "已取消传输")
            else:
                self._post("error", str(exc), traceback.format_exc())
        finally:
            if records is not None:
                records.close()
            if session is not None:
                session.close()

    def _toggle_pause(self):
        if self._busy_mode != "transfer":
            return
        if self.pause_event.is_set():
            self.pause_event.clear()
            self.pause_btn.configure(text="暂停")
            self.status_var.set("继续传输...")
            self._append_log("继续传输。")
        else:
            self.pause_event.set()
            self.pause_btn.configure(text="继续")
            self.status_var.set("已暂停（当前文件完成后暂停）")
            self._append_log("已请求暂停。")

    def _cancel(self):
        if not self._busy:
            return
        if messagebox.askyesno("取消", "确定取消当前操作吗？已完成的文件会保留。", icon="warning"):
            self.cancel_event.set()
            self.status_var.set("正在取消...")
            self._append_log("正在取消，请稍候...")

    # ------------------------------------------------------------------
    # 事件循环
    # ------------------------------------------------------------------
    def _post(self, kind, *payload):
        self.event_queue.put((kind,) + payload)

    def _poll_events(self):
        for _ in range(120):
            try:
                event = self.event_queue.get_nowait()
            except queue.Empty:
                break
            kind = event[0]
            payload = event[1:]
            try:
                self._handle_event(kind, *payload)
            except Exception:
                self._append_log("界面事件处理异常：" + traceback.format_exc())
        for _ in range(80):
            try:
                message = self.log_queue.get_nowait()
            except queue.Empty:
                break
            self._append_log(message)
        self.after(120, self._poll_events)

    def _handle_event(self, kind, *payload):
        if kind == "probe":
            result = payload[0]
            self._handle_probe(result)
            self._set_busy(False)
        elif kind == "albums_loaded":
            self._set_busy(False)
            self._set_banner("相册列表已刷新。请选择相册并设置时间范围。", "success")
        elif kind == "device_status":
            state, message = payload
            self._set_banner_for_state(state, message)
        elif kind == "device_info":
            info = payload[0]
            self.device_label_var.set(info.display)
        elif kind == "albums":
            self._set_albums(payload[0])
        elif kind == "estimate_done":
            self._handle_estimate_done(payload[0])
        elif kind == "progress":
            self._handle_progress(payload[0])
        elif kind == "batch":
            self._handle_batch(payload[0])
        elif kind == "icloud_wait_start":
            total, timeout = payload
            self._set_banner(
                "等待 iCloud 原片下载：请在 iPhone 照片 App 中打开相册并下载，"
                "最多等待 %d 秒（共 %d 张）。" % (int(timeout), int(total)),
                "warning",
            )
            self.status_var.set("等待 iCloud 下载（%d 张）..." % int(total))
            self._append_log("开始等待 iCloud 原片下载，共 %d 张，最多 %d 秒。" % (int(total), int(timeout)))
        elif kind == "icloud_wait_progress":
            data = payload[0]
            self.status_var.set(
                "等待 iCloud 下载：已下载/可读 %d 张，剩余 %d 张，已等待 %d 秒"
                % (
                    int(data.get("local", 0)),
                    int(data.get("remaining", 0)),
                    int(data.get("elapsed", 0)),
                )
            )
        elif kind == "icloud_wait_done":
            newly, remaining = payload
            self._append_log(
                "iCloud 等待结束：新检测到本地 %d 张，仍有 %d 张仅 iCloud。"
                % (int(newly), int(remaining))
            )
            if int(remaining) > 0:
                self._set_banner(
                    "仍有 %d 张仅 iCloud，未下载成功；将只传输本地照片，并记录这些文件名信息。"
                    % int(remaining),
                    "warning",
                )
            else:
                self._set_banner("iCloud 原片已全部检测为本地，继续传输。", "success")
        elif kind == "transfer_done":
            self._handle_transfer_done(payload[0])
        elif kind == "error":
            message = payload[0]
            detail = payload[1] if len(payload) > 1 else ""
            self._pending = None
            self._set_busy(False)
            self._set_banner(message, "error")
            self._append_log("错误：" + message)
            if detail and detail.strip() and "Traceback" in detail:
                self._append_log(detail)
            messagebox.showerror("操作失败", message)
        elif kind == "cancelled":
            self._pending = None
            self._set_busy(False)
            self._set_banner(payload[0], "warning")
            self._append_log(payload[0])
        elif kind == "log":
            self._append_log(payload[0])

    def _handle_probe(self, result):
        if result.get("devices"):
            self.device_label_var.set("已检测到 iPhone（点击刷新相册读取相册列表）")
            self._set_banner("已检测到 iPhone，请保持解锁并点击“刷新相册”。", "success")
        elif not result.get("apple_service_installed"):
            self.device_label_var.set("未安装 Apple Devices")
            self._set_banner(
                "未检测到 Apple Mobile Device Service。请从微软商店安装 Apple Devices，"
                "安装时确认 UAC；完成后重新插入 iPhone。",
                "error",
            )
        elif not result.get("apple_service_running"):
            self.device_label_var.set("Apple Devices 服务未运行")
            self._set_banner(
                "Apple Mobile Device Service 已安装但未运行。请打开 Apple Devices 或重启电脑后再试。",
                "error",
            )
        elif result.get("error"):
            self.device_label_var.set("设备访问异常")
            self._set_banner("设备访问失败：%s" % result["error"], "error")
        else:
            self.device_label_var.set("未连接 iPhone")
            self._set_banner("请用 USB 数据线连接 iPhone，解锁并点“信任”。", "warning")

    def _handle_estimate_done(self, payload):
        if self.cancel_event.is_set():
            self._pending = None
            self._set_busy(False)
            self._set_banner("已取消预估。", "warning")
            return
        self._pending = payload
        estimate = payload["estimate"]
        self._estimate = estimate
        self._fill_estimate(estimate)
        self._set_busy(False)
        cloud_count = int(estimate.icloud_count or 0)
        self._set_banner(
            "预估完成：本地可传 %d 张，仅 iCloud %d 张，预计 %s。确认后开始传输。"
            % (
                estimate.photo_count,
                cloud_count,
                format_bytes(required_display(estimate)),
            ),
            "success" if estimate.enough_space else "error",
        )
        mode_text = "相册模式" if payload["mode"] == "album" else "按时间扫描 DCIM"
        self._append_log(
            "预估完成（%s）：本地 %d 张，仅 iCloud %d 张，预计 %s，%d 批。"
            % (
                mode_text,
                estimate.photo_count,
                cloud_count,
                format_bytes(required_display(estimate)),
                estimate.batch_count,
            )
        )
        can_run = estimate.enough_space and (
            estimate.photo_count > 0 or cloud_count > 0
        )
        self.execute_btn.state(["!disabled"] if can_run else ["disabled"])

    def _fill_estimate(self, estimate: EstimateResult):
        self.est_photos_var.set("%d 张" % estimate.photo_count)
        self.est_live_var.set("%d 张" % estimate.live_photo_count)
        self.est_video_var.set("%d 个" % estimate.skipped_video_count)
        self.est_size_var.set(format_bytes(estimate.total_bytes))
        self.est_free_var.set(format_bytes(estimate.free_bytes))
        self.est_required_var.set(format_bytes(estimate.required_bytes))
        self.est_batch_var.set("%d 批（每批 %d 张）" % (estimate.batch_count, estimate.batch_size))
        self.est_existing_var.set("%d 张" % estimate.existing_count)
        self.est_icloud_var.set(
            "%d 张（%s）"
            % (estimate.icloud_count, format_bytes(estimate.icloud_bytes))
        )
        warnings = list(estimate.warnings)
        if not estimate.enough_space:
            warnings.insert(
                0,
                "空间不足：需要约 %s，目标盘可用 %s。"
                % (format_bytes(estimate.required_bytes), format_bytes(estimate.free_bytes)),
            )
        self.est_warn_var.set("\n".join(warnings))
        self.overall_bar.configure(maximum=max(1, estimate.photo_count), value=0)
        self.batch_bar.configure(maximum=max(1, estimate.batch_size), value=0)

    def _handle_progress(self, data):
        if data.get("phase") == "done":
            summary = data.get("summary")
            if summary is not None:
                self._finish_summary_ui(summary)
            return
        total = data.get("total_count") or 0
        done = data.get("done_count") or 0
        self.overall_bar.configure(maximum=max(1, total), value=done)
        self.count_var.set("%d / %d" % (done, total))
        if data.get("file"):
            self.current_file_var.set("当前文件：" + data["file"])
        if data.get("batch_total"):
            self.batch_progress_var.set(
                "批次 %d/%d · %d/%d"
                % (
                    data.get("batch_index", 0),
                    data.get("batch_total", 0),
                    data.get("batch_done", 0),
                    data.get("batch_planned", 0),
                )
            )
            self.batch_bar.configure(
                maximum=max(1, data.get("batch_planned", 1)),
                value=data.get("batch_done", 0),
            )
        if data.get("phase") == "copying" and data.get("file_bytes_total"):
            self.status_var.set(
                "正在传输：%s（%s / %s）"
                % (
                    data.get("file", ""),
                    format_bytes(data.get("file_bytes_done", 0)),
                    format_bytes(data.get("file_bytes_total", 0)),
                )
            )
        elif data.get("phase") == "file_done":
            self.status_var.set("正在传输...")
        if data.get("speed_bps"):
            self.speed_var.set("速度：" + format_speed(data["speed_bps"]))
        if data.get("eta_seconds"):
            self.eta_var.set("剩余约：" + human_duration(data["eta_seconds"]))
        self._append_progress_if_needed(data)

    def _append_progress_if_needed(self, data):
        # 进度日志由后台 logger 输出，这里只做状态更新，避免刷屏。
        pass

    def _handle_batch(self, batch):
        validation = batch.validation
        if not validation:
            return
        if validation.passed:
            self.status_var.set("第 %s 批校验通过" % batch.batch_id)
            self._append_log(
                "批次 %s 校验通过：文件数 %d，总字节 %d（%s）"
                % (
                    batch.batch_id,
                    validation.actual_count,
                    validation.actual_bytes,
                    format_bytes(validation.actual_bytes),
                )
            )
        else:
            self.status_var.set("第 %s 批校验失败" % batch.batch_id)
            self._append_log(
                "批次 %s 校验失败：计划 %d 个/%s，实际 %d 个/%s；失败文件 %d。"
                % (
                    batch.batch_id,
                    validation.planned_count,
                    format_bytes(validation.planned_bytes),
                    validation.actual_count,
                    format_bytes(validation.actual_bytes),
                    validation.failed_files,
                )
            )

    def _handle_transfer_done(self, summary: TransferSummary):
        cloud_count = len((self._pending or {}).get("cloud_assets") or [])
        self._target_requires_reselect = True
        self._target_chosen_this_run = False
        self._pending = None
        self._set_busy(False)
        self._finish_summary_ui(summary)
        text = (
            "传输完成。\n\n"
            "成功：%d 张\n"
            "已存在跳过：%d 张\n"
            "失败：%d 张（其中源文件缺失 %d 张）\n"
            "仅 iCloud 未传输：%d 张（已记录文件名等信息）\n"
            "批次校验：%d 通过 / %d 失败\n"
            "耗时：%s\n\n"
            "记录与批次报告已写入目标目录的 _records 文件夹。"
            % (
                summary.transferred_count,
                summary.skipped_existing_count,
                summary.failed_count,
                summary.missing_count,
                cloud_count,
                summary.batches_passed,
                summary.batches_failed,
                human_duration(summary.elapsed_seconds),
            )
        )
        if summary.status == "completed":
            messagebox.showinfo("传输完成", text)
        else:
            messagebox.showwarning("传输结束", text)

    def _finish_summary_ui(self, summary):
        self.status_var.set(
            "完成：成功 %d，跳过 %d，失败 %d"
            % (
                summary.transferred_count,
                summary.skipped_existing_count,
                summary.failed_count,
            )
        )
        self.current_file_var.set("")
        self.speed_var.set("")
        self.eta_var.set("")
        self.overall_bar.configure(value=min(summary.planned_count, summary.planned_count))
        if summary.batches_total:
            self.batch_bar.configure(
                maximum=max(1, summary.batches_total),
                value=summary.batches_passed + summary.batches_failed,
            )

    def _normalize_album_input(self, text: str) -> str:
        value = (text or "").strip()
        album = self._album_by_display.get(value)
        if album is not None:
            return album.title
        value = re.sub(r"（[^（）]*张）$", "", value).strip()
        value = re.sub(r"（智能相册）$", "", value).strip()
        return value

    def _set_albums(self, albums):
        self._albums = list(albums)
        values = [album.display_name for album in albums]
        self.album_combo.configure(values=values)
        self._album_by_display = {album.display_name: album for album in albums}
        self._album_by_title = {}
        for album in albums:
            self._album_by_title.setdefault(album.title.strip().casefold(), album)
        if albums:
            self._append_log("相册列表已更新：%d 个。" % len(albums))
        else:
            self._append_log("没有读取到相册（可能相册数据库结构不受支持）。")

    # ------------------------------------------------------------------
    # 状态 / 日志 / 主题
    # ------------------------------------------------------------------
    def _set_busy(self, busy, mode=""):
        self._busy = bool(busy)
        self._busy_mode = mode
        widget_state = "disabled" if busy else "normal"
        readonly = "disabled" if busy else "readonly"
        for widget in (
            self.album_combo,
            self.start_entry,
            self.end_entry,
            self.batch_spin,
            self.retries_spin,
            self.target_btn,
            self.probe_btn,
            self.refresh_btn,
        ):
            try:
                widget.configure(state=widget_state)
            except Exception:
                pass
        try:
            self.target_entry.configure(state=readonly)
        except Exception:
            pass
        for widget in (self.fail_fast_chk, self.icloud_chk, self.sha_chk):
            try:
                widget.state(["disabled"] if busy else ["!disabled"])
            except Exception:
                pass
        for widget in (
            self.estimate_btn,
            self.open_btn,
            self.records_btn,
            self.theme_btn,
        ):
            try:
                widget.state(["disabled"] if busy else ["!disabled"])
            except Exception:
                pass
        if busy:
            self.execute_btn.state(["disabled"])
            self.pause_btn.state(["!disabled"] if mode == "transfer" else ["disabled"])
            self.cancel_btn.state(["!disabled"])
            self.pause_btn.configure(text="暂停")
            self.pause_event.clear()
            if mode == "estimate":
                self.status_var.set("正在预估空间...")
            elif mode == "transfer":
                self.status_var.set("正在准备传输...")
            elif mode == "albums":
                self.status_var.set("正在读取相册...")
            elif mode == "probe":
                self.status_var.set("正在检测设备...")
        else:
            self.pause_btn.state(["disabled"])
            self.cancel_btn.state(["disabled"])
            self.execute_btn.state(
                ["!disabled"] if self._pending and self._pending.get("estimate") else ["disabled"]
            )
            if self.status_var.get().startswith("正在"):
                self.status_var.set("就绪")

    def _set_banner_for_state(self, state, message):
        level = {
            "need_device": "warning",
            "need_trust": "warning",
            "need_unlock": "warning",
            "scanning": "info",
            "connecting": "info",
            "connected": "success",
            "apple_devices_missing": "error",
            "error": "error",
        }.get(state, "info")
        self._set_banner(message, level)
        if state in ("need_trust", "need_unlock"):
            self.device_label_var.set("等待 iPhone 确认权限")
        elif state == "need_device":
            self.device_label_var.set("未连接 iPhone")
        elif state == "apple_devices_missing":
            self.device_label_var.set("未安装 Apple Devices")
        elif state == "scanning":
            self.status_var.set(message)
        if state in ("need_trust", "need_unlock", "need_device", "apple_devices_missing"):
            self._append_log(message)
            try:
                self.bell()
            except Exception:
                pass

    def _set_banner(self, message, level="info"):
        colors = {
            "success": ("#dcfce7", "#166534"),
            "warning": ("#fef3c7", "#92400e"),
            "error": ("#fee2e2", "#991b1b"),
            "info": ("#e0f2fe", "#075985"),
        }
        background, foreground = colors.get(level, colors["info"])
        try:
            self.banner.configure(text=message, background=background, foreground=foreground)
        except Exception:
            pass

    def _invalidate_estimate(self):
        if self._busy:
            return
        self._pending = None
        self.execute_btn.state(["disabled"])
        self.est_photos_var.set("—")
        self.est_live_var.set("—")
        self.est_video_var.set("—")
        self.est_size_var.set("—")
        self.est_free_var.set("—")
        self.est_required_var.set("—")
        self.est_batch_var.set("—")
        self.est_existing_var.set("—")
        self.est_icloud_var.set("—")
        self.est_warn_var.set("")

    def _append_log(self, message):
        if not message:
            return
        try:
            self.log_text.configure(state="normal")
            self.log_text.insert("end", message.rstrip() + "\n")
            lines = int(self.log_text.index("end-1c").split(".")[0])
            if lines > 1200:
                self.log_text.delete("1.0", "200.0")
            self.log_text.see("end")
            self.log_text.configure(state="disabled")
        except Exception:
            pass

    def _toggle_theme(self):
        if sv_ttk is not None:
            try:
                sv_ttk.toggle_theme()
                self.configure(background=self._bg())
                self.est_warn_label.configure(background=self._bg())
            except Exception:
                pass

    def _open_target(self):
        target = self.target_var.get().strip()
        if target and os.path.isdir(target):
            os.startfile(target)
        else:
            messagebox.showinfo("提示", "尚未选择有效的目标文件夹。")

    def _open_records(self):
        target = self.target_var.get().strip()
        records = os.path.join(target, "_records") if target else ""
        if records and os.path.isdir(records):
            os.startfile(records)
        else:
            messagebox.showinfo("提示", "记录目录尚未生成。")

    # ------------------------------------------------------------------
    # 线程
    # ------------------------------------------------------------------
    def _start_worker(self, fn, mode):
        if self._busy:
            return
        self._set_busy(True, mode)
        self.cancel_event = threading.Event()
        self.pause_event = threading.Event()

        def wrapper():
            try:
                fn()
            except Exception as exc:
                if self.cancel_event.is_set():
                    self._post("cancelled", "已取消")
                else:
                    self._post("error", str(exc), traceback.format_exc())

        self._thread = threading.Thread(target=wrapper, daemon=True)
        self._thread.start()

    def _on_close(self):
        if self._busy:
            if not messagebox.askyesno(
                "退出", "当前有任务正在进行，确定退出吗？已完成的文件会保留。", icon="warning"
            ):
                return
            self.cancel_event.set()
        try:
            self._save_config()
        except Exception:
            pass
        self.destroy()


def required_display(estimate: EstimateResult) -> int:
    return int(estimate.required_bytes or 0)


def _album_names(albums) -> str:
    titles = [album.title for album in albums]
    if not titles:
        return "（无）"
    if len(titles) > 12:
        return "、".join(titles[:12]) + " 等"
    return "、".join(titles)


def main():
    app = TransferApp()
    app.mainloop()


if __name__ == "__main__":
    main()
