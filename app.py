# -*- coding: utf-8 -*-
"""泳池机器人覆盖率分析 v1.0.0 —— Tkinter 桌面界面。

v1.0.0 新增「半自动模式」：主窗口顶部切换模式，半自动模式下用
SemiAutoDialog 人工点选起点 + 分段跟踪，最后由 core.analyze(dets_override=...)
出图；自动模式的行为与 v0.9.3 完全一致。

分析算法在 core.py（接口契约见 INTERFACE.md）。本模块遵守两条硬约束：

1. import 本模块不会创建 Tk 根窗口、不会启动线程；窗口只在 main() 里创建。
2. 分析在后台线程执行，绝不直接操作 Tk 控件；进度 / 结果 / 异常全部经
   queue 交回主线程，由 root.after() 轮询刷新界面。

运行：python app.py
"""

from __future__ import annotations

import base64
import json
import math
import os
import queue
import re
import sys
import threading
import time
import traceback
import tkinter as tk
from tkinter import filedialog
from tkinter import font as tkfont
from tkinter import messagebox, simpledialog, ttk

try:  # 缺少 core.py 时也允许 import 成功，main() 会给出中文提示
    import core
except Exception:  # pragma: no cover - 仅在文件缺失/依赖损坏时触发
    core = None

APP_TITLE = "泳池机器人覆盖率分析 v1.0.0"
MIN_WINDOW_WIDTH = 900
MIN_WINDOW_HEIGHT = 680

# 运行模式（主窗口顶部单选）：自动模式行为与旧版一致，半自动模式走 SemiAutoDialog
MODE_AUTO = "auto"
MODE_SEMI = "semi"
MODE_LABELS = ((MODE_AUTO, "自动模式"), (MODE_SEMI, "半自动模式"))
SEMI_MIN_BOX = 4                     # 半自动：框宽/高下限（原视频像素）
SEMI_MAX_BOX = 800                   # 半自动：框宽/高上限
SEMI_DEFAULT_BOX = 64                # 半自动：默认框边长的兜底值
TRACK_CHUNK = 240                    # 半自动跟踪分批帧数（决定「暂停」的响应粒度）

SHAPE_RECT = "rect"
SHAPE_ELLIPSE = "ellipse"
SHAPE_POLY = "poly"
SHAPE_LABELS = {
    SHAPE_RECT: "矩形",
    SHAPE_ELLIPSE: "圆形（椭圆）",
    SHAPE_POLY: "手绘自定义",
}
POLY_POINTS_MIN = 4                  # 手绘模式标定点数下限
POLY_POINTS_MAX = 50                 # 手绘模式标定点数上限
POLY_POINTS_DEFAULT = 8              # 手绘模式标定点数默认值
SEED_MIN_BOX = 6                     # 手动框选机器人时允许的最小框（原视频像素）
TEMPLATES_DIR_NAME = "PoolCoverageTemplates"
UI_CONFIG_NAME = "ui_config.json"

# 轨迹视频清晰度 -> overlay_width；括号里是相对基准的提速说明
OVERLAY_CHOICES = (
    ("高清 1280（基准）", 1280),
    ("标准 960（约快 20%）", 960),
    ("快速 640（约快 35%）", 640),
    ("极速 480（约快 45%）", 480),
)
OVERLAY_MAP = dict(OVERLAY_CHOICES)

TARGET_LABELS = ("自动", "白色机器人（白壳+深色滤网）", "黑色机器人（黑壳+白边）")
TARGET_MAP = {"自动": "auto",
              "白色机器人（白壳+深色滤网）": "white",
              "黑色机器人（黑壳+白边）": "black"}
TARGET_LABELS = ("自动", "白色机器人（白壳+深色滤网）", "黑色机器人（黑壳+白边）")
TRACKER_LABELS = ("经典（0.5.4 原版）",
                  "经典（0.5.4 防瞬移）",
                  "智能外观跟踪（需框选机器人）",
                  "多轨迹（0.7，备用）")
TRACKER_MAP = {
    TRACKER_LABELS[0]: ("classic", False),
    TRACKER_LABELS[1]: ("classic", True),
    TRACKER_LABELS[2]: ("smart", False),
    TRACKER_LABELS[3]: ("multi", False),
}

MARK_COLORS = ("#ff5252", "#ffd740", "#69f0ae", "#40c4ff")
CURVE_COLORS = ("#1565c0", "#c62828")
VIDEO_TYPES = [
    ("视频文件", "*.mp4 *.avi *.mov *.mkv *.wmv *.flv *.m4v *.mpg *.mpeg"),
    ("所有文件", "*.*"),
]
# 起始时间：允许 HH:MM 或 HH:MM:SS（如 08:44:38）
TIME_PATTERN = re.compile(r"^\d{1,2}:\d{1,2}(:\d{1,2})?$")


# ============================================================ 通用小工具
def app_dir() -> str:
    """程序所在目录（打包后是 exe 所在目录，源码运行时是工程目录）。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def default_reports_root() -> str:
    """默认输出根目录：<程序目录>/PoolCoverageReports。"""
    return os.path.join(app_dir(), "PoolCoverageReports")


def make_out_dir(reports_root: str, video: str) -> str:
    """在输出根目录下创建本次结果的子目录（自动/半自动模式共用）。"""
    os.makedirs(reports_root, exist_ok=True)
    stem = os.path.splitext(os.path.basename(video))[0]
    stem = re.sub(r'[\\/:*?"<>|\s]+', "_", stem).strip("._")[:40] or "video"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    base = os.path.join(reports_root, "%s_%s" % (stamp, stem))
    out_dir = base
    index = 2
    while os.path.isdir(out_dir):
        out_dir = "%s_%d" % (base, index)
        index += 1
    os.makedirs(out_dir, exist_ok=True)
    return out_dir


def format_duration(seconds: float) -> str:
    try:
        seconds = max(0.0, float(seconds))
    except (TypeError, ValueError):
        return "未知"
    total = int(round(seconds))
    return "%d 分 %02d 秒" % (total // 60, total % 60)


def format_clock(mtime) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(mtime)))
    except Exception:
        return "未知时间"


def percent_text(value, digits: int = 1) -> str:
    try:
        return ("%." + str(digits) + "f%%") % (float(value) * 100.0)
    except Exception:
        return "—"


def open_path(path: str) -> None:
    """用系统默认程序打开文件/文件夹；Windows 上即 os.startfile。"""
    if not path:
        raise FileNotFoundError("路径为空")
    path = os.path.abspath(str(path))
    if not os.path.exists(path):
        raise FileNotFoundError("文件不存在：\n%s" % path)
    import subprocess

    def _fallback() -> bool:
        """系统没有关联程序时，按文件类型用 Windows 自带软件打开"""
        if not sys.platform.startswith("win"):
            opener = "open" if sys.platform == "darwin" else "xdg-open"
            try:
                subprocess.Popen([opener, path])
                return True
            except Exception:
                return False
        low = path.lower()
        if os.path.isdir(path):
            try:
                subprocess.Popen(["explorer", path])
                return True
            except Exception:
                return False
        if low.endswith((".json", ".txt", ".csv", ".log", ".md")):
            try:
                subprocess.Popen(["notepad.exe", path])
                return True
            except Exception:
                pass
        if low.endswith((".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp")):
            try:
                subprocess.Popen(["mspaint.exe", path])
                return True
            except Exception:
                pass
        try:  # 最后试一次资源管理器定位到文件
            subprocess.Popen(["explorer", "/select,", path])
            return True
        except Exception:
            return False

    if hasattr(os, "startfile"):
        try:
            os.startfile(path)  # type: ignore[attr-defined]
            return
        except OSError:
            if _fallback():
                return
            raise
    else:
        if _fallback():
            return
        raise OSError("无法打开：%s" % path)


def _rgb_to_photo_slow(rgb) -> "tk.PhotoImage":
    """纯 Tk 的兜底实现：逐行 put 像素（较慢，仅当 PPM 方式不可用时使用）。"""
    height, width = rgb.shape[:2]
    photo = tk.PhotoImage(width=width, height=height)
    chunk = 16
    for top in range(0, height, chunk):
        block = rgb[top:top + chunk]
        lines = []
        for row in block:
            lines.append("{" + " ".join(
                "#%02x%02x%02x" % (int(r), int(g), int(b)) for r, g, b in row) + "}")
        photo.put("\n".join(lines), to=(0, top))
    return photo


def _rgb_to_photo(rgb) -> "tk.PhotoImage":
    """numpy RGB 数组 -> tk.PhotoImage（优先 PPM/base64，速度快）。"""
    height, width = rgb.shape[:2]
    header = ("P6\n%d %d\n255\n" % (width, height)).encode("ascii")
    payload = base64.b64encode(header + rgb.tobytes()).decode("ascii")
    for kwargs in ({"data": payload, "format": "ppm"}, {"data": payload}):
        try:
            return tk.PhotoImage(**kwargs)
        except tk.TclError:
            continue
    return _rgb_to_photo_slow(rgb)


def frame_to_photo(frame, max_w: int, max_h: int):
    """把 core.probe_frame 返回的 BGR 帧缩放到画布内，返回 (photo, 宽, 高, 缩放比)。"""
    import numpy as np

    arr = np.asarray(frame)
    if arr.ndim == 2:
        arr = np.stack((arr, arr, arr), axis=-1)
    if arr.ndim != 3 or arr.shape[0] < 1 or arr.shape[1] < 1:
        raise ValueError("画面数据为空")
    if arr.shape[2] > 3:
        arr = arr[:, :, :3]
    height, width = arr.shape[:2]
    scale = min(max_w / float(width), max_h / float(height), 1.0)
    disp_w = max(1, int(round(width * scale)))
    disp_h = max(1, int(round(height * scale)))
    if disp_w != width or disp_h != height:
        yi = np.clip((np.arange(disp_h) * (height / float(disp_h))).astype(np.int64), 0, height - 1)
        xi = np.clip((np.arange(disp_w) * (width / float(disp_w))).astype(np.int64), 0, width - 1)
        small = arr[yi][:, xi]
    else:
        small = arr
    rgb = np.ascontiguousarray(small[:, :, 2::-1])
    if rgb.dtype != np.uint8:
        rgb = rgb.clip(0, 255).astype(np.uint8)
    return _rgb_to_photo(rgb), disp_w, disp_h, scale


def curve_from_record(record, fallback_coverage=None):
    """从 core.list_history 返回的记录里取覆盖率曲线（不读 summary.json）。

    list_history 新版记录的 "curve" 字段是 [[视频秒, 覆盖率0..1], ...]；
    旧版回退记录（读 summary.json 的兼容路径）也带 curve。缺失时按最终覆盖率画平线。
    """
    if not isinstance(record, dict):
        record = {}
    coverage = fallback_coverage
    if coverage is None:
        try:
            coverage = float(record.get("coverage") or 0.0)
        except (TypeError, ValueError):
            coverage = 0.0
    raw = record.get("curve")
    points = []
    if isinstance(raw, list):
        for item in raw:
            t = c = None
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                t, c = item[0], item[1]
            elif isinstance(item, dict):
                for key in ("t", "time", "time_s", "sec", "second", "seconds"):
                    if key in item:
                        t = item[key]
                        break
                for key in ("coverage", "cov", "c"):
                    if key in item:
                        c = item[key]
                        break
            try:
                t = float(t)
                c = float(c)
            except (TypeError, ValueError):
                continue
            if math.isnan(t) or math.isnan(c):
                continue
            points.append((t, min(1.0, max(0.0, c))))
        points.sort(key=lambda p: p[0])
    if points:
        return points, ""
    return [(0.0, float(coverage or 0.0))], "该记录没有曲线数据，按最终覆盖率画平线"


# ============================================================ 标定窗口
class CalibrationDialog(tk.Toplevel):
    """画面标定窗口：Canvas 显示缩放后的首帧，鼠标点选池底边界。"""

    MAX_CANVAS_W = 1000
    MAX_CANVAS_H = 620

    def __init__(self, master, video_path: str, shape: str, frame, initial=None):
        super().__init__(master)
        self.withdraw()
        self.result = None
        self._video_path = video_path
        self._shape = shape
        self._required = 4 if shape == SHAPE_RECT else 3
        if shape == SHAPE_POLY:
            self._required = None  # 手绘模式点数不固定
        self._points = []  # 原视频像素坐标（矩形/圆形）
        self._frame = frame  # 原图 BGR，边缘吸附时使用
        self._frame_h, self._frame_w = frame.shape[:2]
        self._raw = []        # 手绘原始笔迹（原图坐标）
        self._handles = []    # ≤12 个可拖动控制点（原图坐标）
        self._contour = []    # 当前平滑闭合轮廓（原图坐标）
        self._drag_handle = None
        self._drawing = False
        self._press_xy = None      # 本次按下的画布坐标（判断单击点选 vs 拖动描边）
        self._press_moved = False
        self._poly_mode = None     # None / "click"（依次点选）/ "stroke"（拖动描边）
        self._photo = None
        self._scale = 1.0
        self._busy = False

        screen_w = self.winfo_screenwidth()
        screen_h = self.winfo_screenheight()
        max_w = max(480, min(self.MAX_CANVAS_W, int(screen_w * 0.9)))
        max_h = max(360, min(self.MAX_CANVAS_H, int(screen_h * 0.72)))
        self._photo, disp_w, disp_h, self._scale = frame_to_photo(frame, max_w, max_h)

        self.title("画面标定 —— %s" % SHAPE_LABELS.get(shape, shape))
        self.transient(master)
        self.resizable(False, False)

        outer = ttk.Frame(self, padding=10)
        outer.pack(fill="both", expand=True)

        self.canvas = tk.Canvas(outer, width=disp_w, height=disp_h, bg="#101010",
                                highlightthickness=1, highlightbackground="#666666",
                                cursor="crosshair")
        self.canvas.pack()
        self.canvas.create_image(0, 0, anchor="nw", image=self._photo)
        if self._shape == SHAPE_POLY:
            self.canvas.bind("<Button-1>", self._poly_press)
            self.canvas.bind("<B1-Motion>", self._poly_motion)
            self.canvas.bind("<ButtonRelease-1>", self._poly_release)
        else:
            self.canvas.bind("<Button-1>", self._on_click)

        self.var_hint = tk.StringVar(value="")
        ttk.Label(outer, textvariable=self.var_hint, foreground="#333333").pack(
            fill="x", pady=(8, 6))

        # ---- 手绘模式专用选项（其它池型隐藏）
        self.poly_opts = ttk.Frame(outer)
        ttk.Label(self.poly_opts, text="平滑强度：").grid(row=0, column=0, sticky="w")
        self.var_strength = tk.DoubleVar(value=1.0)
        self.scale_strength = ttk.Scale(self.poly_opts, from_=0.0, to=2.0, length=180,
                                        variable=self.var_strength,
                                        command=self._on_strength_changed)
        self.scale_strength.grid(row=0, column=1, sticky="w")
        self.var_strength_text = tk.StringVar(value="1.00")
        ttk.Label(self.poly_opts, textvariable=self.var_strength_text, width=5).grid(
            row=0, column=2, sticky="w", padx=(6, 18))
        self.var_snap = tk.BooleanVar(value=False)
        self.chk_snap = ttk.Checkbutton(self.poly_opts, text="吸附边缘（可选，默认关）",
                                        variable=self.var_snap,
                                        command=self._on_snap_toggle)
        self.chk_snap.grid(row=0, column=3, sticky="w")
        self.scale_strength.bind("<ButtonRelease-1>", self._on_strength_release)

        # 标定点数：单击依次点选最多 N 个点；拖动描边时也按 N 取控制点/手柄
        ttk.Label(self.poly_opts, text="标定点数：").grid(row=1, column=0, sticky="w",
                                                       pady=(4, 0))
        self.var_poly_n = tk.DoubleVar(value=float(POLY_POINTS_DEFAULT))
        self.scale_poly_n = ttk.Scale(self.poly_opts, from_=POLY_POINTS_MIN,
                                      to=POLY_POINTS_MAX, length=180,
                                      variable=self.var_poly_n,
                                      command=self._on_poly_n_changed)
        self.scale_poly_n.grid(row=1, column=1, sticky="w", pady=(4, 0))
        self.var_poly_n_text = tk.StringVar(value=str(POLY_POINTS_DEFAULT))
        ttk.Label(self.poly_opts, textvariable=self.var_poly_n_text, width=5).grid(
            row=1, column=2, sticky="w", padx=(6, 18), pady=(4, 0))
        ttk.Label(self.poly_opts, text="%d～%d 个（不规则池子可多设几个）"
                                       % (POLY_POINTS_MIN, POLY_POINTS_MAX),
                  style="Hint.TLabel").grid(row=1, column=3, sticky="w", pady=(4, 0))
        self.scale_poly_n.bind("<ButtonRelease-1>", self._on_poly_n_release)
        if self._shape == SHAPE_POLY:
            self.poly_opts.pack(fill="x", pady=(0, 6))

        buttons = ttk.Frame(outer)
        buttons.pack()
        clear_text = "重画" if self._shape == SHAPE_POLY else "清除"
        self.btn_clear = ttk.Button(buttons, text=clear_text, width=10, command=self._clear)
        self.btn_auto = ttk.Button(buttons, text="自动识别", width=12,
                                   command=self._auto_detect)
        self.btn_ok = ttk.Button(buttons, text="确定", width=10, command=self._confirm)
        self.btn_cancel = ttk.Button(buttons, text="取消", width=10, command=self.destroy)
        for i, btn in enumerate((self.btn_clear, self.btn_auto, self.btn_ok, self.btn_cancel)):
            btn.grid(row=0, column=i, padx=6)

        if initial is not None and getattr(initial, "shape", None) == shape:
            pts = [(float(p[0]), float(p[1])) for p in getattr(initial, "points", [])]
            if self._shape == SHAPE_POLY:
                if len(pts) >= 3:
                    self._poly_mode = "stroke"
                    self._handles = self._resample_handles(pts, self._point_count())
                    self._refresh_contour(live=False)
            elif len(pts) == self._required:
                self._points = pts

        self.bind("<Escape>", lambda _e: self.destroy())
        self._redraw()

        self.update_idletasks()
        try:
            px, py = master.winfo_rootx(), master.winfo_rooty()
            pw, ph = master.winfo_width(), master.winfo_height()
            x = max(0, px + (pw - self.winfo_reqwidth()) // 2)
            y = max(0, py + (ph - self.winfo_reqheight()) // 3)
            self.geometry("+%d+%d" % (x, y))
        except tk.TclError:
            pass
        self.deiconify()
        self.grab_set()
        self.focus_set()

    # -------------------------------------------------- 坐标换算
    def _to_original(self, x: float, y: float):
        if self._scale <= 0:
            return float(x), float(y)
        return float(x) / self._scale, float(y) / self._scale

    def _to_display(self, x: float, y: float):
        return float(x) * self._scale, float(y) * self._scale

    # -------------------------------------------------- 交互（矩形 / 圆形）
    def _on_click(self, event):
        if self._busy:
            return
        if len(self._points) >= self._required:
            self._update_hint()
            return
        self._points.append(self._to_original(event.x, event.y))
        self._redraw()

    # -------------------------------------------------- 交互（手绘自定义）
    def _point_count(self) -> int:
        """当前「标定点数」滑杆值（4~50 整数）"""
        try:
            value = int(round(float(self.var_poly_n.get())))
        except (tk.TclError, ValueError):
            value = POLY_POINTS_DEFAULT
        return max(POLY_POINTS_MIN, min(POLY_POINTS_MAX, value))

    def _poly_press(self, event):
        if self._busy:
            return
        # 先判断是否点中手柄：点中则进入拖动手柄
        if self._handles and not self._drawing:
            for index, (hx, hy) in enumerate(self._handles):
                dx, dy = self._to_display(hx, hy)
                if math.hypot(event.x - dx, event.y - dy) <= 9:
                    self._drag_handle = index
                    return
        # 先记录按下位置，松手时再判断是「单击点选」还是「拖动描边」
        self._drag_handle = None
        self._press_xy = (event.x, event.y)
        self._press_moved = False
        self._drawing = True
        self._raw = []
        self._redraw()

    def _poly_motion(self, event):
        if self._busy:
            return
        if self._drag_handle is not None:
            self._handles[self._drag_handle] = self._to_original(event.x, event.y)
            # 拖动手柄后用较轻的平滑强度（0.5）重算，避免轮廓一下变太圆
            self._refresh_contour(live=True, strength=0.5)
            self._redraw()
            return
        if not self._drawing:
            return
        if not self._press_moved:
            px, py = self._press_xy or (event.x, event.y)
            if math.hypot(event.x - px, event.y - py) < 4:
                return
            # 移动超过 4 像素 → 视为拖动描边，重新开始一笔
            self._press_moved = True
            self._poly_mode = "stroke"
            self._handles = []
            self._contour = []
            self._raw = [self._to_original(px, py), self._to_original(event.x, event.y)]
            self._redraw()
            return
        x, y = self._to_original(event.x, event.y)
        if self._raw:
            lx, ly = self._raw[-1]
            min_step = max(1.0, 2.0 / max(self._scale, 1e-6))
            if math.hypot(x - lx, y - ly) < min_step:
                return
        self._raw.append((x, y))
        self._redraw()

    def _poly_release(self, _event):
        if self._busy:
            return
        if self._drag_handle is not None:
            self._drag_handle = None
            self._refresh_contour(live=False, strength=0.5)
            self._redraw()
            return
        if not self._drawing:
            return
        self._drawing = False
        press_xy, self._press_xy = self._press_xy, None
        if not self._press_moved:
            # 没有拖动就是单击点选
            if press_xy is not None:
                self._add_click_point(press_xy)
            return
        if len(self._raw) < 3:
            self._reset_poly()
            self._redraw()
            messagebox.showinfo("笔迹太短",
                                "请按住鼠标左键，沿池底边缘完整描一圈再松手。", parent=self)
            return
        if self._contour_area(self._raw) < self._min_poly_area():
            self._reset_poly()
            self._redraw()
            messagebox.showinfo("轮廓太小", "描出的区域太小，请把池底轮廓描大一些。",
                                parent=self)
            return
        try:
            contour = core.smooth_contour([list(p) for p in self._raw],
                                          float(self.var_strength.get()))
            self._handles = self._resample_handles(contour, self._point_count())
        except Exception:
            self._handles = self._resample_handles(self._raw, self._point_count())
        self._poly_mode = "stroke"
        self._refresh_contour(live=False)
        self._redraw()

    def _add_click_point(self, disp_xy):
        """单击依次点选：追加一个标定点；点满 N 个自动闭合，≥4 个即可确定。"""
        if self._poly_mode == "stroke":
            self._update_hint()
            return
        count = self._point_count()
        self._poly_mode = "click"
        if len(self._handles) >= count:
            self._update_hint()
            return
        self._handles.append(self._to_original(disp_xy[0], disp_xy[1]))
        if len(self._handles) >= POLY_POINTS_MIN:
            self._refresh_contour(live=False)
        self._redraw()

    def _reset_poly(self):
        self._raw = []
        self._handles = []
        self._contour = []
        self._drag_handle = None
        self._drawing = False
        self._press_xy = None
        self._press_moved = False
        self._poly_mode = None

    def _min_poly_area(self) -> float:
        return max(64.0, 1e-4 * float(self._frame_w * self._frame_h))

    @staticmethod
    def _contour_area(points) -> float:
        pts = [(float(p[0]), float(p[1])) for p in points]
        if len(pts) < 3:
            return 0.0
        area = 0.0
        for index in range(len(pts)):
            x1, y1 = pts[index]
            x2, y2 = pts[(index + 1) % len(pts)]
            area += x1 * y2 - x2 * y1
        return abs(area) / 2.0

    @staticmethod
    def _resample_handles(points, count: int = POLY_POINTS_DEFAULT):
        """沿闭合轮廓按弧长等距取最多 count 个控制点（原图坐标）。"""
        pts = [(float(p[0]), float(p[1])) for p in points]
        n = len(pts)
        if n <= count:
            return pts
        segs = []
        total = 0.0
        for index in range(n):
            ax, ay = pts[index]
            bx, by = pts[(index + 1) % n]
            dist = math.hypot(bx - ax, by - ay)
            segs.append(dist)
            total += dist
        if total <= 1e-6:
            return pts[:count]
        cum = [0.0]
        for dist in segs:
            cum.append(cum[-1] + dist)
        handles = []
        seg_index = 0
        for k in range(count):
            target = total * k / count
            while seg_index < n - 1 and cum[seg_index + 1] < target:
                seg_index += 1
            seg_len = segs[seg_index]
            ratio = (target - cum[seg_index]) / seg_len if seg_len > 1e-9 else 0.0
            ax, ay = pts[seg_index]
            bx, by = pts[(seg_index + 1) % n]
            handles.append((ax + (bx - ax) * ratio, ay + (by - ay) * ratio))
        return handles

    def _refresh_contour(self, live: bool = False, strength=None):
        """按当前平滑强度（可选边缘吸附）重新计算绿色轮廓。

        strength 为 None 时用平滑强度滑块的值；拖动手柄时传 0.5 做轻平滑。
        """
        if self._shape != SHAPE_POLY or not self._handles:
            self._contour = []
            return
        if strength is None:
            try:
                strength = float(self.var_strength.get())
            except (tk.TclError, ValueError):
                strength = 1.0
        handles = [[float(p[0]), float(p[1])] for p in self._handles]
        try:
            contour = core.smooth_contour(handles, strength)
        except Exception:
            contour = handles
        if self.var_snap.get() and not live:
            try:
                contour = core.snap_contour(self._frame, contour)
            except Exception:
                pass
        self._contour = [(float(p[0]), float(p[1])) for p in contour]

    def _on_strength_changed(self, _value=None):
        try:
            self.var_strength_text.set("%.2f" % float(self.var_strength.get()))
        except (tk.TclError, ValueError):
            pass
        if self._shape == SHAPE_POLY and self._handles:
            self._refresh_contour(live=True)
            self._redraw()

    def _on_strength_release(self, _event=None):
        if self._shape == SHAPE_POLY and self._handles:
            self._refresh_contour(live=False)
            self._redraw()

    def _on_poly_n_changed(self, _value=None):
        count = self._point_count()
        self.var_poly_n_text.set(str(count))
        if self._shape != SHAPE_POLY:
            return
        if self._poly_mode == "stroke" and self._handles:
            # 拖动描边：按新的标定点数重新取控制点（保持整体轮廓）
            base = self._contour if self._contour else self._handles
            self._handles = self._resample_handles(base, count)
            self._refresh_contour(live=True)
            self._redraw()
        elif self._poly_mode == "click" and self._handles:
            if len(self._handles) > count:
                self._handles = self._handles[:count]
            if len(self._handles) >= POLY_POINTS_MIN:
                self._refresh_contour(live=True)
            else:
                self._contour = []
            self._redraw()
        else:
            self._update_hint()

    def _on_poly_n_release(self, _event=None):
        if self._shape == SHAPE_POLY and self._handles:
            self._refresh_contour(live=False)
            self._redraw()

    def _on_snap_toggle(self):
        if self._shape == SHAPE_POLY and self._handles:
            self._refresh_contour(live=False)
            self._redraw()

    def _clear(self):
        if self._busy:
            return
        if self._shape == SHAPE_POLY:
            self._reset_poly()
        else:
            self._points = []
        self._redraw()

    def _set_busy(self, busy: bool):
        self._busy = busy
        try:
            self.configure(cursor="watch" if busy else "")
        except tk.TclError:
            pass
        state = "disabled" if busy else "normal"
        for btn in (self.btn_clear, self.btn_auto, self.btn_ok, self.btn_cancel):
            btn.configure(state=state)
        try:
            self.scale_strength.configure(state=state)
            self.chk_snap.configure(state=state)
            self.scale_poly_n.configure(state=state)
        except (tk.TclError, AttributeError):
            pass
        if busy:
            self.update_idletasks()

    def _auto_detect(self):
        if self._busy:
            return
        if core is None:
            messagebox.showerror("无法分析", "缺少分析核心 core.py，程序不完整。", parent=self)
            return
        self._set_busy(True)
        try:
            calib = core.auto_calibrate(self._video_path, self._shape)
            points = [(float(p[0]), float(p[1])) for p in getattr(calib, "points", [])]
            if not points:
                raise RuntimeError("没有识别到池面")
        except Exception:
            self._set_busy(False)
            messagebox.showwarning("自动识别失败", "自动识别失败，请手动点选。", parent=self)
            return
        self._set_busy(False)
        if self._shape == SHAPE_POLY:
            self._poly_mode = "stroke"
            self._handles = self._resample_handles(points, self._point_count())
            self._refresh_contour(live=False)
            self._redraw()
            return
        self._points = points[: self._required]
        self._redraw()
        if len(self._points) < self._required:
            messagebox.showwarning(
                "自动识别不完整",
                "自动识别只得到 %d 个点，需要 %d 个，请手动补充。"
                % (len(self._points), self._required), parent=self)

    def _confirm(self):
        if self._busy:
            return
        if self._shape == SHAPE_POLY:
            self._refresh_contour(live=False)
            contour = self._contour
            if len(self._handles) < POLY_POINTS_MIN:
                messagebox.showwarning(
                    "标定未完成",
                    "手绘轮廓至少需要 %d 个点：可依次单击点选，或按住左键拖动描一圈。"
                    % POLY_POINTS_MIN, parent=self)
                return
            if len(contour) < 3:
                messagebox.showwarning(
                    "标定未完成", "轮廓还没闭合，请继续点选或拖动描边。", parent=self)
                return
            if self._contour_area(contour) < self._min_poly_area():
                messagebox.showwarning("轮廓太小", "描出的区域太小，请重新描。", parent=self)
                return
            points = [(int(round(p[0])), int(round(p[1]))) for p in contour]
            try:
                self.result = core.Calibration(shape=self._shape, points=points)
            except Exception as exc:
                messagebox.showerror("标定失败", str(exc), parent=self)
                return
            self.destroy()
            return
        if len(self._points) != self._required:
            messagebox.showwarning(
                "标定未完成",
                "需要点选 %d 个点，当前只有 %d 个。" % (self._required, len(self._points)),
                parent=self)
            return
        points = [(int(round(p[0])), int(round(p[1]))) for p in self._points]
        if self._shape == SHAPE_ELLIPSE:
            cx, cy = points[0]
            for px, py in points[1:]:
                if math.hypot(px - cx, py - cy) < 5:
                    messagebox.showwarning(
                        "标定点过近",
                        "中心点、长轴端点、短轴端点距离太近，请重新点选。", parent=self)
                    return
        try:
            self.result = core.Calibration(shape=self._shape, points=points)
        except Exception as exc:
            messagebox.showerror("标定失败", str(exc), parent=self)
            return
        self.destroy()

    # -------------------------------------------------- 绘制
    def _redraw(self):
        self.canvas.delete("mk")
        if self._shape == SHAPE_POLY:
            self._draw_poly()
        elif self._shape == SHAPE_RECT:
            self._draw_rect_marks()
        else:
            self._draw_ellipse_marks()
        self._update_hint()

    def _draw_poly(self):
        # 原始笔迹：细浅色折线
        if self._raw:
            coords = []
            for x, y in self._raw:
                dx, dy = self._to_display(x, y)
                coords.extend([dx, dy])
            if len(coords) >= 4:
                self.canvas.create_line(coords, fill="#ffab91", width=1, tags="mk")
        # 平滑后的闭合轮廓：绿色粗线
        if len(self._contour) >= 3:
            coords = []
            for x, y in self._contour:
                dx, dy = self._to_display(x, y)
                coords.extend([dx, dy])
            self.canvas.create_polygon(coords, outline="#69f0ae", fill="", width=3,
                                       tags="mk")
        # 点选模式还没闭合时：连线显示已点的标定点
        if self._poly_mode == "click" and len(self._contour) < 3 and len(self._handles) >= 2:
            coords = []
            for hx, hy in self._handles:
                dx, dy = self._to_display(hx, hy)
                coords.extend([dx, dy])
            self.canvas.create_line(coords, fill="#ffd740", width=2, dash=(6, 3),
                                    tags="mk")
        # ≤ N 个可拖动手柄
        if self._handles and not (self._drawing and self._press_moved):
            for hx, hy in self._handles:
                dx, dy = self._to_display(hx, hy)
                r = 5
                self.canvas.create_oval(dx - r, dy - r, dx + r, dy + r, fill="#ffd740",
                                        outline="#ffffff", width=1, tags="mk")

    def _draw_rect_marks(self):
        disp = [self._to_display(p[0], p[1]) for p in self._points]
        if len(disp) >= 2:
            coords = []
            for x, y in disp:
                coords.extend([x, y])
            self.canvas.create_line(coords, fill="#ffd740", width=2, dash=(6, 3), tags="mk")
        if len(disp) == 4:
            coords = []
            for x, y in disp:
                coords.extend([x, y])
            self.canvas.create_polygon(coords, outline="#69f0ae", fill="", width=2,
                                       tags="mk")
        self._draw_points(disp)

    def _draw_ellipse_marks(self):
        disp = [self._to_display(p[0], p[1]) for p in self._points]
        if len(disp) >= 1:
            x, y = disp[0]
            self.canvas.create_line(x - 10, y, x + 10, y, fill="#40c4ff", width=2, tags="mk")
            self.canvas.create_line(x, y - 10, x, y + 10, fill="#40c4ff", width=2, tags="mk")
        if len(disp) >= 2:
            self.canvas.create_line(disp[0][0], disp[0][1], disp[1][0], disp[1][1],
                                    fill="#ffd740", width=2, dash=(6, 3), tags="mk")
        if len(disp) >= 3:
            self.canvas.create_line(disp[0][0], disp[0][1], disp[2][0], disp[2][1],
                                    fill="#ffd740", width=2, dash=(6, 3), tags="mk")
            coords = self._ellipse_polygon(disp[0], disp[1], disp[2])
            if coords:
                self.canvas.create_polygon(coords, outline="#69f0ae", fill="",
                                           width=2, tags="mk")
        self._draw_points(disp)

    @staticmethod
    def _ellipse_polygon(center, p_major, p_minor, steps: int = 96):
        cx, cy = center
        v1x, v1y = p_major[0] - cx, p_major[1] - cy
        v2x, v2y = p_minor[0] - cx, p_minor[1] - cy
        a = math.hypot(v1x, v1y)
        b = math.hypot(v2x, v2y)
        angle = math.atan2(v1y, v1x)
        ca, sa = math.cos(angle), math.sin(angle)
        coords = []
        for i in range(steps):
            t = 2.0 * math.pi * i / steps
            x = a * math.cos(t)
            y = b * math.sin(t)
            coords.extend([cx + x * ca - y * sa, cy + x * sa + y * ca])
        return coords

    def _draw_points(self, disp):
        for index, (x, y) in enumerate(disp):
            color = MARK_COLORS[index % len(MARK_COLORS)]
            r = 6
            self.canvas.create_oval(x - r, y - r, x + r, y + r, fill=color,
                                    outline="#ffffff", width=1, tags="mk")
            self.canvas.create_text(x + 12, y - 12, text=str(index + 1), fill=color,
                                    font=("TkDefaultFont", 10, "bold"), tags="mk")

    def _update_hint(self):
        if self._shape == SHAPE_POLY:
            count = self._point_count()
            if self._drawing and self._press_moved:
                text = "正在描边…已采集 %d 个点（松开左键自动闭合）" % len(self._raw)
            elif self._drawing:
                text = ("手绘模式：单击依次点选标定点，或按住左键拖动描一圈（约 %d 个点）"
                        % count)
            elif self._poly_mode == "click" and self._handles:
                n = len(self._handles)
                if n >= count:
                    text = ("已点满 %d/%d 个点（已自动闭合）：可拖动黄色手柄修正，"
                            "或点“确定”" % (n, count))
                elif n >= POLY_POINTS_MIN:
                    text = ("已点 %d/%d 个点：可继续点满、拖动黄色手柄修正，"
                            "或直接点“确定”" % (n, count))
                else:
                    text = ("已点 %d/%d 个点：至少点 %d 个才能确定；也可按住左键拖动描边"
                            % (n, count, POLY_POINTS_MIN))
            elif self._handles:
                text = ("已闭合（%d 个控制点）：绿色为平滑轮廓，可拖动黄色手柄微调，"
                        "点“确定”" % len(self._handles))
            else:
                text = ("手绘模式：单击依次点选标定点（默认 %d 个，≥%d 个可确定，"
                        "点满自动闭合），或按住左键拖动描一圈"
                        % (count, POLY_POINTS_MIN))
            self.var_hint.set(text)
            return
        n = len(self._points)
        if self._shape == SHAPE_RECT:
            if n == 0:
                text = "请依次点击泳池的 4 个角（顺序任意）——0/4"
            elif n < 4:
                text = "已点 %d/4 个角点，请继续点击（顺序任意）" % n
            else:
                text = "已点 4/4 个角点，可点“确定”保存标定"
        else:
            if n == 0:
                text = "第 1 步：点击池底中心 —— 0/3"
            elif n == 1:
                text = "第 2 步：点击长轴端点（池子较长的方向）—— 1/3"
            elif n == 2:
                text = "第 3 步：点击短轴端点（与长轴垂直的方向）—— 2/3"
            else:
                text = "已点 3/3，可点“确定”保存标定"
        self.var_hint.set(text)


# ============================================================ 框选机器人窗口
class RobotSeedDialog(tk.Toplevel):
    """手动框选机器人：在某一帧上拖一个矩形，返回 {"frame": 帧号, "box": [x,y,w,h]}。"""

    MAX_CANVAS_W = 1000
    MAX_CANVAS_H = 560

    def __init__(self, master, video_path: str, info: dict, initial=None):
        super().__init__(master)
        self.withdraw()
        self.result = None
        self._video_path = video_path
        self._src_w = int(info.get("width") or 0)
        self._src_h = int(info.get("height") or 0)
        self._frames = max(1, int(info.get("frames") or 0))
        self._frame_index = 0
        self._photo = None
        self._scale = 1.0
        self._disp_w = 0
        self._disp_h = 0
        self._box = None            # (x, y, w, h)，原视频坐标
        self._drag_start = None     # 画布坐标
        self._drag_now = None
        self._frame_job = None

        if core is None:
            self.destroy()
            raise RuntimeError("缺少分析核心 core.py")

        width = self._src_w or 1280
        height = self._src_h or 720
        screen_w = self.winfo_screenwidth()
        screen_h = self.winfo_screenheight()
        max_w = max(480, min(self.MAX_CANVAS_W, int(screen_w * 0.9)))
        max_h = max(320, min(self.MAX_CANVAS_H, int(screen_h * 0.68)))
        scale = min(max_w / float(width), max_h / float(height), 1.0)
        self._disp_w = max(1, int(round(width * scale)))
        self._disp_h = max(1, int(round(height * scale)))

        self.title("框选机器人 —— %s" % os.path.basename(video_path))
        self.transient(master)
        self.resizable(False, False)

        outer = ttk.Frame(self, padding=10)
        outer.pack(fill="both", expand=True)

        # 帧选择条
        bar = ttk.Frame(outer)
        bar.pack(fill="x", pady=(0, 6))
        ttk.Label(bar, text="帧：").pack(side="left")
        self.var_frame = tk.DoubleVar(value=0.0)
        self.scale_frame = ttk.Scale(bar, from_=0.0, to=float(max(0, self._frames - 1)),
                                     length=280, variable=self.var_frame,
                                     command=self._on_frame_scale)
        self.scale_frame.pack(side="left", padx=(0, 8))
        self.var_frame_text = tk.StringVar(value="")
        ttk.Label(bar, textvariable=self.var_frame_text, width=16).pack(
            side="left", padx=(0, 8))
        self.btn_prev = ttk.Button(bar, text="上一帧", width=8,
                                   command=lambda: self._step_frame(-1))
        self.btn_prev.pack(side="left", padx=(0, 6))
        self.btn_next = ttk.Button(bar, text="下一帧", width=8,
                                   command=lambda: self._step_frame(1))
        self.btn_next.pack(side="left")

        self.canvas = tk.Canvas(outer, width=self._disp_w, height=self._disp_h,
                                bg="#101010", highlightthickness=1,
                                highlightbackground="#666666", cursor="crosshair")
        self.canvas.pack()
        self.canvas.bind("<Button-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)

        self.var_hint = tk.StringVar(
            value="拖动鼠标框住机器人本体（框住整个机器人，尽量选机器人清晰的一帧）")
        ttk.Label(outer, textvariable=self.var_hint, foreground="#333333").pack(
            fill="x", pady=(8, 6))

        buttons = ttk.Frame(outer)
        buttons.pack()
        self.btn_ok = ttk.Button(buttons, text="确定", width=10, command=self._confirm)
        self.btn_clear_box = ttk.Button(buttons, text="清除框", width=10,
                                        command=self._clear_box)
        self.btn_cancel = ttk.Button(buttons, text="取消", width=10, command=self.destroy)
        for index, btn in enumerate((self.btn_ok, self.btn_clear_box, self.btn_cancel)):
            btn.grid(row=0, column=index, padx=6)

        initial_frame = 0
        if isinstance(initial, dict):
            try:
                initial_frame = int(initial.get("frame", 0))
            except (TypeError, ValueError):
                initial_frame = 0
        initial_frame = max(0, min(initial_frame, self._frames - 1))

        self.bind("<Escape>", lambda _e: self.destroy())
        if not self._load_frame(initial_frame):
            self.destroy()
            raise RuntimeError("无法读取视频画面")
        if isinstance(initial, dict):
            box = initial.get("box")
            if isinstance(box, (list, tuple)) and len(box) >= 4:
                try:
                    self._box = tuple(int(round(float(v))) for v in box[:4])
                except (TypeError, ValueError):
                    self._box = None
        self._redraw_box()

        self.update_idletasks()
        try:
            px, py = master.winfo_rootx(), master.winfo_rooty()
            pw, ph = master.winfo_width(), master.winfo_height()
            x = max(0, px + (pw - self.winfo_reqwidth()) // 2)
            y = max(0, py + (ph - self.winfo_reqheight()) // 3)
            self.geometry("+%d+%d" % (x, y))
        except tk.TclError:
            pass
        self.deiconify()
        self.grab_set()
        self.focus_set()

    # -------------------------------------------------- 坐标换算
    def _to_original(self, x, y):
        if self._scale <= 0:
            return float(x), float(y)
        return float(x) / self._scale, float(y) / self._scale

    def _to_display(self, x, y):
        return float(x) * self._scale, float(y) * self._scale

    # -------------------------------------------------- 帧切换
    def _update_frame_ui(self):
        self.var_frame_text.set("第 %d / %d 帧" % (self._frame_index + 1, self._frames))
        try:
            if abs(float(self.var_frame.get()) - self._frame_index) > 0.01:
                self.var_frame.set(float(self._frame_index))
        except (tk.TclError, ValueError):
            pass

    def _cancel_frame_job(self):
        if self._frame_job is not None:
            try:
                self.after_cancel(self._frame_job)
            except tk.TclError:
                pass
            self._frame_job = None

    def _on_frame_scale(self, _value=None):
        self._cancel_frame_job()
        try:
            index = int(round(float(self.var_frame.get())))
        except (tk.TclError, ValueError):
            index = 0
        index = max(0, min(index, self._frames - 1))
        self.var_frame_text.set("第 %d / %d 帧" % (index + 1, self._frames))
        if index == self._frame_index:
            return
        # 拖动滑杆时轻微防抖，避免每个像素都读一次视频
        self._frame_job = self.after(80, lambda: self._load_frame_if_alive(index))

    def _load_frame_if_alive(self, index: int):
        self._frame_job = None
        try:
            if not self.winfo_exists():
                return
        except tk.TclError:
            return
        self._load_frame(index)

    def _step_frame(self, delta):
        self._cancel_frame_job()
        index = max(0, min(self._frame_index + int(delta), self._frames - 1))
        self.var_frame.set(float(index))
        self._cancel_frame_job()
        self._load_frame(index)

    def _read_frame(self, index):
        try:
            return core.probe_frame(self._video_path, int(index)), ""
        except Exception as exc:
            return None, str(exc)

    def _load_frame(self, index: int) -> bool:
        index = max(0, min(int(index), self._frames - 1))
        frame, error = self._read_frame(index)
        if frame is None:
            self.var_hint.set("读取第 %d 帧失败：%s" % (index + 1, error))
            return False
        try:
            photo, disp_w, disp_h, scale = frame_to_photo(frame, self._disp_w,
                                                          self._disp_h)
        except Exception as exc:
            self.var_hint.set("显示画面失败：%s" % exc)
            return False
        if disp_w != self._disp_w or disp_h != self._disp_h:
            self._disp_w, self._disp_h = disp_w, disp_h
            self.canvas.configure(width=disp_w, height=disp_h)
        self._photo = photo
        self._scale = scale
        self._frame_index = index
        self._box = None
        self._drag_start = None
        self._drag_now = None
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, anchor="nw", image=self._photo)
        self._update_frame_ui()
        self._redraw_box()
        return True

    # -------------------------------------------------- 拖拽画框
    def _on_press(self, event):
        self._drag_start = (event.x, event.y)
        self._drag_now = (event.x, event.y)
        self._box = None
        self._redraw_box()

    def _on_drag(self, event):
        if self._drag_start is None:
            return
        self._drag_now = (event.x, event.y)
        self._redraw_box()

    def _on_release(self, event):
        if self._drag_start is None:
            return
        x0, y0 = self._drag_start
        x1, y1 = event.x, event.y
        self._drag_start = None
        self._drag_now = None
        # 夹到画布范围内，避免拖出画布产生越界坐标
        x0 = max(0.0, min(float(x0), self._disp_w))
        x1 = max(0.0, min(float(x1), self._disp_w))
        y0 = max(0.0, min(float(y0), self._disp_h))
        y1 = max(0.0, min(float(y1), self._disp_h))
        ox0, oy0 = self._to_original(min(x0, x1), min(y0, y1))
        ox1, oy1 = self._to_original(max(x0, x1), max(y0, y1))
        bw = int(round(ox1 - ox0))
        bh = int(round(oy1 - oy0))
        if bw < SEED_MIN_BOX or bh < SEED_MIN_BOX:
            self._box = None
            self._redraw_box()
            messagebox.showinfo(
                "框太小",
                "框选区域太小（至少 %d×%d 像素），请重新拖拽，框住整个机器人。"
                % (SEED_MIN_BOX, SEED_MIN_BOX), parent=self)
            return
        self._box = (int(round(ox0)), int(round(oy0)), bw, bh)
        self._redraw_box()

    def _clear_box(self):
        self._box = None
        self._drag_start = None
        self._drag_now = None
        self._redraw_box()

    def _redraw_box(self):
        self.canvas.delete("box")
        if self._box is not None:
            bx, by, bw, bh = self._box
            x0, y0 = self._to_display(bx, by)
            x1, y1 = self._to_display(bx + bw, by + bh)
            self.canvas.create_rectangle(x0, y0, x1, y1, outline="#ff5252", width=2,
                                         tags="box")
            self.canvas.create_text(x0 + 4, max(10.0, y0 - 10), anchor="w",
                                    text="%d×%d" % (bw, bh), fill="#ff5252",
                                    tags="box")
        elif self._drag_start is not None and self._drag_now is not None:
            x0, y0 = self._drag_start
            x1, y1 = self._drag_now
            self.canvas.create_rectangle(min(x0, x1), min(y0, y1),
                                         max(x0, x1), max(y0, y1),
                                         outline="#ffd740", width=2, dash=(5, 3),
                                         tags="box")

    def _confirm(self):
        if self._box is None:
            messagebox.showwarning("还未框选",
                                   "请先在画面上拖动鼠标，框住机器人本体。", parent=self)
            return
        bx, by, bw, bh = self._box
        if bw < SEED_MIN_BOX or bh < SEED_MIN_BOX:
            messagebox.showwarning(
                "框太小", "框选区域至少 %d×%d 像素，请重新框选。"
                % (SEED_MIN_BOX, SEED_MIN_BOX), parent=self)
            return
        self.result = {"frame": int(self._frame_index),
                       "box": [int(bx), int(by), int(bw), int(bh)]}
        self.destroy()


# ============================================================ 半自动跟踪窗口
class SemiAutoDialog(tk.Toplevel):
    """半自动跟踪（v1.0.0）：人工点选起点，core.SemiAutoTracker 分段跟踪。

    交互：单击机器人 → suggest_box 吸附 → 确认尺寸 → 「开始识别」跟到丢失；
    丢失后再点/拖框 → 「继续识别」；最后「保存并计算」把合并后的逐帧框交给
    core.analyze(dets_override=...) 出覆盖率/覆盖图/热力图/曲线/轨迹。

    线程：track_forward / analyze 都在后台线程里跑，只调用 core；回传结果走
    queue，由 after() 轮询在主线程处理，绝不跨线程碰 Tk 控件。
    """

    MAX_CANVAS_W = 1000
    MAX_CANVAS_H = 560
    MIN_DRAG_PX = 4          # 小于这个位移算单击
    POLL_MS = 80

    def __init__(self, master, video_path: str, calib, *, out_root: str = "",
                 start_time: str = "", speed_factor: float = 1.0,
                 overlay_width: int = 1280, make_video: bool = True,
                 target: str = "dark", sensitivity: float = 0.5,
                 tracker=None):
        super().__init__(master)
        self.withdraw()
        if core is None:
            self.destroy()
            raise RuntimeError("缺少分析核心 core.py")
        self.result = None
        self.video_path = video_path
        self.calib = calib
        self._out_root = out_root or default_reports_root()
        self._start_time = (start_time or "").strip()
        try:
            self._speed = float(speed_factor or 1.0)
        except (TypeError, ValueError):
            self._speed = 1.0
        self._overlay_width = int(overlay_width or 1280)
        self._make_video = bool(make_video)
        self._target = target if target in ("dark", "bright") else "dark"
        self._sensitivity = min(1.0, max(0.0, float(sensitivity or 0.0)))

        self._tracker = tracker
        if self._tracker is None:
            self._tracker = core.SemiAutoTracker(
                video_path, calib, target=self._target,
                sensitivity=self._sensitivity)
        self._n_frames = int(getattr(self._tracker, "n_frames", 0) or 0)
        if self._n_frames <= 0:
            info = core.video_info(video_path)
            self._n_frames = max(1, int(info.get("frames") or 1))
        self._vw = int(getattr(self._tracker, "vw", 0) or 0)
        self._vh = int(getattr(self._tracker, "vh", 0) or 0)

        self._cur = 0
        self._photo = None
        self._scale = 1.0
        self._disp_w = 0
        self._disp_h = 0
        self._box = None              # 待标注/已确认框 [x,y,w,h]，原视频像素（float）
        self._drag_start = None       # 画布坐标
        self._drag_now = None
        self._segments = []           # [{"start": k0, "dets": {帧: det}, "stop": k}]
        self._merged = {}             # 合并后的 {帧: det}，后段覆盖前段
        self._busy = False
        self._pause_flag = threading.Event()
        self._queue = queue.Queue()
        self._poll_active = False
        self._poll_id = None
        self._frame_job = None
        self._out_dir = ""
        self._last_dets = None

        self.title("半自动跟踪 —— %s" % os.path.basename(video_path))
        self.transient(master)
        self.resizable(False, False)

        outer = ttk.Frame(self, padding=10)
        outer.pack(fill="both", expand=True)

        # ---- 帧滑杆（拖动只查看/跳转，不触发跟踪）
        bar = ttk.Frame(outer)
        bar.pack(fill="x", pady=(0, 6))
        self.var_frame_text = tk.StringVar(value="第 1 / %d 帧" % self._n_frames)
        ttk.Label(bar, textvariable=self.var_frame_text, width=18).pack(side="left")
        self.var_frame = tk.DoubleVar(value=0.0)
        self.scale_frame = ttk.Scale(bar, from_=0.0,
                                     to=float(max(0, self._n_frames - 1)),
                                     length=380, variable=self.var_frame,
                                     command=self._on_frame_scale)
        self.scale_frame.pack(side="left", padx=(0, 8))
        self.btn_goto = ttk.Button(bar, text="跳到该帧", width=10,
                                   command=self._goto_frame)
        self.btn_goto.pack(side="left")
        ttk.Label(bar, text="（拖动只查看，不自动跟踪）",
                  style="Hint.TLabel").pack(side="left", padx=(8, 0))

        # ---- 画面
        self.canvas = tk.Canvas(outer, width=960, height=540, bg="#101010",
                                highlightthickness=1, highlightbackground="#666666",
                                cursor="crosshair")
        self.canvas.pack()
        self.canvas.bind("<Button-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)

        self.var_hint = tk.StringVar(value="在机器人上点一下（或拖框）设定起点")
        ttk.Label(outer, textvariable=self.var_hint, foreground="#333333",
                  wraplength=980, justify="left").pack(fill="x", pady=(8, 4))

        # ---- 取框方式 + 尺寸
        ctrl = ttk.Frame(outer)
        ctrl.pack(fill="x", pady=(0, 4))
        self.var_pick = tk.StringVar(value="click")
        ttk.Radiobutton(ctrl, text="单击点选", value="click",
                        variable=self.var_pick).grid(row=0, column=0, padx=(0, 10))
        ttk.Radiobutton(ctrl, text="拖拽框选", value="drag",
                        variable=self.var_pick).grid(row=0, column=1, padx=(0, 18))
        ttk.Label(ctrl, text="尺寸：宽").grid(row=0, column=2, sticky="w")
        self.var_box_w = tk.StringVar(value=str(SEMI_DEFAULT_BOX))
        self.spin_w = ttk.Spinbox(ctrl, from_=SEMI_MIN_BOX, to=SEMI_MAX_BOX,
                                  width=6, textvariable=self.var_box_w)
        self.spin_w.grid(row=0, column=3, padx=(4, 10))
        ttk.Label(ctrl, text="高").grid(row=0, column=4, sticky="w")
        self.var_box_h = tk.StringVar(value=str(SEMI_DEFAULT_BOX))
        self.spin_h = ttk.Spinbox(ctrl, from_=SEMI_MIN_BOX, to=SEMI_MAX_BOX,
                                  width=6, textvariable=self.var_box_h)
        self.spin_h.grid(row=0, column=5, padx=(4, 10))
        self.btn_apply_size = ttk.Button(ctrl, text="应用尺寸", width=10,
                                         command=self._apply_size)
        self.btn_apply_size.grid(row=0, column=6, padx=(0, 10))
        ttk.Label(ctrl, text="像素 %d–%d（点选/拖框后自动填建议尺寸，可手改）"
                            % (SEMI_MIN_BOX, SEMI_MAX_BOX),
                  style="Hint.TLabel").grid(row=0, column=7, sticky="w")

        # ---- 操作按钮
        buttons = ttk.Frame(outer)
        buttons.pack(pady=(4, 4))
        self.btn_track = ttk.Button(buttons, text="开始识别", width=14,
                                    command=self._start_track)
        self.btn_pause = ttk.Button(buttons, text="暂停", width=8,
                                    command=self._pause_track, state="disabled")
        self.btn_undo = ttk.Button(buttons, text="撤销上一段", width=12,
                                   command=self._undo_segment, state="disabled")
        self.btn_save = ttk.Button(buttons, text="保存并计算", width=12,
                                   command=self._save_and_analyze, state="disabled")
        self.btn_open_out = ttk.Button(buttons, text="打开输出目录", width=12,
                                       command=self._open_output_dir,
                                       state="disabled")
        self.btn_close = ttk.Button(buttons, text="关闭", width=8,
                                    command=self._on_close)
        for index, btn in enumerate((self.btn_track, self.btn_pause, self.btn_undo,
                                     self.btn_save, self.btn_open_out, self.btn_close)):
            btn.grid(row=0, column=index, padx=4)

        # ---- 状态
        self.var_status = tk.StringVar(value="已跟踪 0 帧 / 0 段")
        ttk.Label(outer, textvariable=self.var_status, style="Value.TLabel").pack(
            anchor="w", pady=(4, 0))
        self.var_reason = tk.StringVar(value="")
        ttk.Label(outer, textvariable=self.var_reason, foreground="#b26a00").pack(
            anchor="w")

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.bind("<Escape>", lambda _e: self._on_close())

        if not self._load_frame(0, clear_box=True):
            self.destroy()
            raise RuntimeError("无法读取视频画面")

        self.update_idletasks()
        try:
            px, py = master.winfo_rootx(), master.winfo_rooty()
            pw, ph = master.winfo_width(), master.winfo_height()
            x = max(0, px + (pw - self.winfo_reqwidth()) // 2)
            y = max(0, py + (ph - self.winfo_reqheight()) // 3)
            self.geometry("+%d+%d" % (x, y))
        except tk.TclError:
            pass
        self.deiconify()
        try:
            self.grab_set()
        except tk.TclError:
            pass
        self.focus_set()

    # -------------------------------------------------- 提示框（便于测试替换）
    def _info(self, title, message):
        messagebox.showinfo(title, message, parent=self)

    def _warn(self, title, message):
        messagebox.showwarning(title, message, parent=self)

    def _ask_yesno(self, title, message):
        return bool(messagebox.askyesno(title, message, parent=self))

    # -------------------------------------------------- 坐标换算
    def _to_original(self, x, y):
        if self._scale <= 0:
            return float(x), float(y)
        return float(x) / self._scale, float(y) / self._scale

    def _to_display(self, x, y):
        return float(x) * self._scale, float(y) * self._scale

    # -------------------------------------------------- 帧切换
    def _clamp_frame(self, index) -> int:
        try:
            index = int(round(float(index)))
        except (TypeError, ValueError):
            index = 0
        return max(0, min(index, self._n_frames - 1))

    def _update_frame_ui(self):
        self.var_frame_text.set("第 %d / %d 帧" % (self._cur + 1, self._n_frames))
        try:
            if abs(float(self.var_frame.get()) - self._cur) > 0.01:
                self.var_frame.set(float(self._cur))
        except (tk.TclError, ValueError):
            pass

    def _cancel_frame_job(self):
        if self._frame_job is not None:
            try:
                self.after_cancel(self._frame_job)
            except tk.TclError:
                pass
            self._frame_job = None

    def _on_frame_scale(self, _value=None):
        self._cancel_frame_job()
        try:
            index = self._clamp_frame(self.var_frame.get())
        except (tk.TclError, ValueError):
            index = self._cur
        self._frame_job = self.after(80, lambda: self._on_frame_job(index))

    def _on_frame_job(self, index):
        self._frame_job = None
        try:
            if not self.winfo_exists():
                return
        except tk.TclError:
            return
        if index == self._cur and self._box is None:
            self._update_frame_ui()
            return
        self._load_frame(index, clear_box=True)

    def _goto_frame(self):
        if self._busy:
            self._info("正在识别", "识别过程中不能跳帧，请先点「暂停」。")
            return
        try:
            index = self._clamp_frame(self.var_frame.get())
        except (tk.TclError, ValueError):
            index = self._cur
        self._cancel_frame_job()
        self._load_frame(index, clear_box=True)
        self.var_hint.set("已跳到第 %d 帧（未跟踪）。在机器人上点一下或拖框后点「开始识别」。"
                          % (index + 1))

    # -------------------------------------------------- 显示当前帧
    def _load_frame(self, index, clear_box=True) -> bool:
        index = self._clamp_frame(index)
        try:
            frame = self._tracker.frame(index)
        except Exception as exc:
            self.var_hint.set("读取第 %d 帧失败：%s" % (index + 1, exc))
            return False
        try:
            photo, disp_w, disp_h, scale = frame_to_photo(frame, self.MAX_CANVAS_W,
                                                          self.MAX_CANVAS_H)
        except Exception as exc:
            self.var_hint.set("显示画面失败：%s" % exc)
            return False
        if disp_w != self._disp_w or disp_h != self._disp_h:
            self._disp_w, self._disp_h = disp_w, disp_h
            self.canvas.configure(width=disp_w, height=disp_h)
        if not self._vw or not self._vh:
            self._vh, self._vw = frame.shape[:2]
        self._photo = photo
        self._scale = scale
        self._cur = index
        if clear_box:
            self._box = None
        self._drag_start = None
        self._drag_now = None
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, anchor="nw", image=self._photo)
        self._update_frame_ui()
        self._redraw()
        return True

    # -------------------------------------------------- 画布交互
    def _on_press(self, event):
        if self._busy:
            return
        self._drag_start = (float(event.x), float(event.y))
        self._drag_now = self._drag_start
        self._redraw()

    def _on_drag(self, event):
        if self._busy or self._drag_start is None:
            return
        self._drag_now = (float(event.x), float(event.y))
        self._redraw()

    def _on_release(self, event):
        if self._busy or self._drag_start is None:
            return
        sx, sy = self._drag_start
        self._drag_start = None
        self._drag_now = None
        x1 = max(0.0, min(float(event.x), float(self._disp_w)))
        y1 = max(0.0, min(float(event.y), float(self._disp_h)))
        moved = math.hypot(x1 - sx, y1 - sy)
        if moved >= self.MIN_DRAG_PX:
            self._set_box_from_drag(sx, sy, x1, y1)
        elif self.var_pick.get() == "drag":
            self._redraw()
            self.var_hint.set("「拖拽框选」模式：请按住鼠标在机器人上拖出一个框。")
        else:
            self._set_box_from_click(x1, y1)

    def _fit_box(self, box):
        """把框夹进画面并限制宽高到 4–800 像素。"""
        try:
            x, y, w, h = [float(v) for v in box[:4]]
        except (TypeError, ValueError):
            return None
        w = max(float(SEMI_MIN_BOX), min(float(SEMI_MAX_BOX), abs(w)))
        h = max(float(SEMI_MIN_BOX), min(float(SEMI_MAX_BOX), abs(h)))
        max_x = max(0.0, float(self._vw) - w) if self._vw else x
        max_y = max(0.0, float(self._vh) - h) if self._vh else y
        x = max(0.0, min(x, max_x))
        y = max(0.0, min(y, max_y))
        return [round(x, 2), round(y, 2), round(w, 2), round(h, 2)]

    def _fill_size_inputs(self):
        if self._box is None:
            return
        self.var_box_w.set(str(int(round(self._box[2]))))
        self.var_box_h.set(str(int(round(self._box[3]))))

    def _set_box_from_click(self, disp_x, disp_y):
        ox, oy = self._to_original(disp_x, disp_y)
        auto = False
        try:
            res = self._tracker.suggest_box(self._cur, ox, oy)
            box = (res or {}).get("box")
            auto = bool((res or {}).get("auto"))
        except Exception as exc:
            box = None
            self.var_hint.set("自动吸附失败：%s" % exc)
        if not box:
            half = SEMI_DEFAULT_BOX / 2.0
            box = [ox - half, oy - half, SEMI_DEFAULT_BOX, SEMI_DEFAULT_BOX]
            auto = False
        self._box = self._fit_box(box)
        self._fill_size_inputs()
        self._redraw()
        if self._box is None:
            return
        w, h = int(round(self._box[2])), int(round(self._box[3]))
        if auto:
            self.var_hint.set("已吸附到自动检测框（%d×%d）。确认尺寸后点「开始识别」。" % (w, h))
        else:
            self.var_hint.set("附近没有检测到机器人，已用默认尺寸（%d×%d）；"
                              "可改宽高后点「应用尺寸」，或重新拖框。" % (w, h))
        self._update_status()

    def _set_box_from_drag(self, sx, sy, ex, ey):
        x0, y0 = self._to_original(min(sx, ex), min(sy, ey))
        x1, y1 = self._to_original(max(sx, ex), max(sy, ey))
        box = [x0, y0, x1 - x0, y1 - y0]
        if box[2] < SEMI_MIN_BOX or box[3] < SEMI_MIN_BOX:
            self._redraw()
            self._info("框太小", "框选区域至少 %d×%d 像素，请重新拖拽，框住机器人本体。"
                       % (SEMI_MIN_BOX, SEMI_MIN_BOX))
            return
        fitted = self._fit_box(box)
        snapped = None
        try:
            res = self._tracker.detect_near(self._cur, fitted) or {}
            if res.get("auto") and res.get("box"):
                snapped = self._fit_box(res["box"])
        except Exception:
            snapped = None
        self._box = snapped or fitted
        self._fill_size_inputs()
        self._redraw()
        w, h = int(round(self._box[2])), int(round(self._box[3]))
        if snapped:
            self.var_hint.set("已按拖框就近吸附到检测框（%d×%d）。确认尺寸后点「开始识别」。"
                              % (w, h))
        else:
            self.var_hint.set("使用手框（%d×%d，附近没有检测结果）。确认尺寸后点「开始识别」。"
                              % (w, h))
        self._update_status()

    def _apply_size(self):
        if self._busy:
            return
        if self._box is None:
            self._info("还没有框", "请先在画面上点一下机器人，或拖出一个框。")
            return
        try:
            w = int(round(float(self.var_box_w.get())))
            h = int(round(float(self.var_box_h.get())))
        except (tk.TclError, ValueError):
            self._warn("尺寸无效", "宽和高的像素值必须是数字（%d–%d）。"
                       % (SEMI_MIN_BOX, SEMI_MAX_BOX))
            return
        w = max(SEMI_MIN_BOX, min(SEMI_MAX_BOX, w))
        h = max(SEMI_MIN_BOX, min(SEMI_MAX_BOX, h))
        x, y, ow, oh = self._box
        cx, cy = x + ow / 2.0, y + oh / 2.0
        self._box = self._fit_box([cx - w / 2.0, cy - h / 2.0, w, h])
        self._fill_size_inputs()
        self._redraw()
        self.var_hint.set("尺寸已更新为 %d×%d。确认后点「开始识别」。"
                          % (int(round(self._box[2])), int(round(self._box[3]))))

    # -------------------------------------------------- 绘制
    def _redraw(self):
        self.canvas.delete("track")
        try:
            self.canvas.delete("box")
        except tk.TclError:
            return
        # 已确认轨迹：按帧号排序连线，帧号不连续处断开（不跨段硬连）
        coords = []
        prev_k = None
        for k in sorted(self._merged):
            det = self._merged.get(k)
            if not det:
                continue
            x, y = self._to_display(det["cx"], det["cy"])
            if prev_k is not None and k - prev_k > 1 and len(coords) >= 4:
                self.canvas.create_line(*coords, fill="#ff8c00", width=2,
                                        tags="track")
                coords = []
            coords.extend([x, y])
            prev_k = k
        if len(coords) >= 4:
            self.canvas.create_line(*coords, fill="#ff8c00", width=2, tags="track")
        elif len(coords) == 2:
            x, y = coords
            self.canvas.create_oval(x - 2, y - 2, x + 2, y + 2, fill="#ff8c00",
                                    outline="", tags="track")
        # 当前帧的检测框（绿）
        det = self._merged.get(self._cur)
        if det:
            x0, y0 = self._to_display(det["cx"] - det["w"] / 2.0,
                                      det["cy"] - det["h"] / 2.0)
            x1, y1 = self._to_display(det["cx"] + det["w"] / 2.0,
                                      det["cy"] + det["h"] / 2.0)
            self.canvas.create_rectangle(x0, y0, x1, y1, outline="#00c853", width=2,
                                         tags="track")
        # 待标注/已确认框（黄）+ 尺寸文字
        if self._box is not None:
            bx, by, bw, bh = self._box
            x0, y0 = self._to_display(bx, by)
            x1, y1 = self._to_display(bx + bw, by + bh)
            self.canvas.create_rectangle(x0, y0, x1, y1, outline="#ffd740", width=2,
                                         tags="box")
            self.canvas.create_text(x0 + 4, max(10.0, y0 - 10), anchor="w",
                                    text="%d×%d" % (int(round(bw)), int(round(bh))),
                                    fill="#ffd740", tags="box")
        elif self._drag_start is not None and self._drag_now is not None:
            sx, sy = self._drag_start
            ex, ey = self._drag_now
            self.canvas.create_rectangle(min(sx, ex), min(sy, ey),
                                         max(sx, ex), max(sy, ey),
                                         outline="#ffd740", width=2, dash=(5, 3),
                                         tags="box")

    # -------------------------------------------------- 状态
    def _update_status(self):
        segs = len([s for s in self._segments if s.get("dets")])
        self.var_status.set("已跟踪 %d 帧 / %d 段" % (len(self._merged), segs))
        self.btn_undo.configure(state="normal" if (segs and not self._busy)
                                else "disabled")
        self.btn_save.configure(state="normal" if (self._merged and not self._busy)
                                else "disabled")
        if not self._busy:
            self.btn_track.configure(
                text="继续识别" if self._merged else "开始识别")

    def _set_busy(self, busy: bool):
        self._busy = bool(busy)
        state = "disabled" if busy else "normal"
        for widget in (self.btn_track, self.btn_undo, self.btn_save,
                       self.btn_apply_size, self.spin_w, self.spin_h,
                       self.scale_frame, self.btn_goto):
            try:
                widget.configure(state=state)
            except tk.TclError:
                pass
        self.btn_pause.configure(state="normal" if busy else "disabled")
        if busy:
            self.btn_open_out.configure(
                state="normal" if self._out_dir else "disabled")
        self._update_status()

    # -------------------------------------------------- 跟踪线程
    def _start_track(self):
        if self._busy:
            return
        if self._box is None:
            self._info("请先标出机器人",
                       "请先在画面上单击机器人（或拖框），确认尺寸后再点「开始识别」。")
            return
        k0 = self._cur
        box = list(self._box)
        self._pause_flag.clear()
        self._segments.append({"start": k0, "dets": {}, "stop": k0})
        seg_index = len(self._segments) - 1
        self._set_busy(True)
        self.var_hint.set("识别中…（第 %d 帧）" % (k0 + 1))
        self.var_reason.set("")
        thread = threading.Thread(target=self._worker_track,
                                  args=(k0, box, seg_index),
                                  name="SemiAutoTrack", daemon=True)
        thread.start()
        self._start_poll()

    def _worker_track(self, k0, box, seg_index):
        """后台线程：分批调用 track_forward，只碰 core 和 queue。"""
        try:
            dets_all = {}
            cur = int(k0)
            cur_box = [float(v) for v in box]
            reason = "lost"
            total = int(self._n_frames)
            while True:
                dets, stop_k, why = self._tracker.track_forward(
                    cur, cur_box, miss_limit=10, max_frames=TRACK_CHUNK)
                if dets:
                    dets_all.update(dets)
                    last = dets[max(dets)]
                    cur_box = [last["cx"] - last["w"] / 2.0,
                               last["cy"] - last["h"] / 2.0,
                               last["w"], last["h"]]
                cur = int(stop_k)
                if not dets:
                    reason = "lost"
                    break
                if self._pause_flag.is_set():
                    reason = "paused"
                    break
                if why == "lost":
                    reason = "lost"
                    break
                if cur >= total - 1 or cur + 1 >= total:
                    reason = "end"
                    break
            self._queue.put(("track", seg_index, dets_all, cur, reason))
        except BaseException as exc:  # noqa: BLE001 - 线程兜住一切
            self._queue.put(("track_error", seg_index,
                             str(exc) or type(exc).__name__))

    def _pause_track(self):
        if not self._busy:
            self.var_hint.set("当前没有在识别。")
            return
        self._pause_flag.set()
        self.var_hint.set("正在暂停…（本批 %d 帧跑完就停）" % TRACK_CHUNK)

    def _undo_segment(self):
        if self._busy:
            self._info("正在识别", "识别过程中不能撤销，请先点「暂停」。")
            return
        if not self._segments:
            self.var_hint.set("还没有可撤销的跟踪段。")
            return
        seg = self._segments.pop()
        self._merged = {}
        for item in self._segments:
            self._merged.update(item.get("dets") or {})
        start = int(seg.get("start", 0))
        self._load_frame(start, clear_box=True)
        self.var_hint.set("已撤销最后一段（从第 %d 帧开始）。请重新标出机器人后点「开始识别」。"
                          % (start + 1))
        self.var_reason.set("")
        self._update_status()

    # -------------------------------------------------- 保存并计算
    def _dets_override_list(self):
        dets = [None] * self._n_frames
        for k, det in self._merged.items():
            try:
                index = int(k)
            except (TypeError, ValueError):
                continue
            if not (0 <= index < self._n_frames) or not det:
                continue
            w = float(det.get("w") or 0.0)
            h = float(det.get("h") or 0.0)
            area = det.get("area")
            try:
                area = float(area) if area is not None else w * h
            except (TypeError, ValueError):
                area = w * h
            dets[index] = {"cx": float(det.get("cx") or 0.0),
                           "cy": float(det.get("cy") or 0.0),
                           "w": w, "h": h, "area": area}
        return dets

    def _save_and_analyze(self):
        if self._busy:
            self._info("正在识别", "请等本段结束或点「暂停」后再保存。")
            return
        if not self._merged:
            self._info("还没有跟踪结果",
                       "请先标出机器人并点「开始识别」，至少得到一段轨迹后再保存。")
            return
        dets = self._dets_override_list()
        try:
            out_dir = make_out_dir(self._out_root, self.video_path)
        except OSError as exc:
            messagebox.showerror("无法创建输出目录",
                                 "无法创建输出目录：\n%s\n\n%s"
                                 % (self._out_root, exc), parent=self)
            return
        self._out_dir = out_dir
        self._last_dets = dets
        self._set_busy(True)
        self.var_hint.set("正在计算覆盖率…（输出目录：%s）" % out_dir)
        threading.Thread(target=self._worker_analyze, args=(dets, out_dir),
                         name="SemiAutoAnalyze", daemon=True).start()
        self._start_poll()

    def _worker_analyze(self, dets, out_dir):
        """后台线程：只调用 core.analyze，结果走 queue。"""
        try:
            result = core.analyze(
                self.video_path, self.calib, out_dir,
                target="auto",
                sensitivity=self._sensitivity,
                dets_override=dets,
                start_time=(self._start_time or None),
                speed_factor=self._speed,
                overlay_width=self._overlay_width,
                make_video=self._make_video,
                progress=lambda frac, msg: self._queue.put(("progress", frac, msg)),
            )
            self._queue.put(("analyzed", result))
        except BaseException as exc:  # noqa: BLE001
            self._queue.put(("analyze_error", str(exc) or type(exc).__name__,
                             traceback.format_exc()))

    def _open_output_dir(self):
        path = self._out_dir or self._out_root
        if not path:
            return
        try:
            open_path(path)
        except Exception as exc:
            messagebox.showerror("打开失败", "无法打开输出目录：\n%s" % exc,
                                 parent=self)

    # -------------------------------------------------- 轮询
    def _start_poll(self):
        if self._poll_active:
            return
        self._poll_active = True
        try:
            self._poll_id = self.after(self.POLL_MS, self._poll_queue)
        except tk.TclError:
            self._poll_active = False

    def _poll_queue(self):
        self._poll_id = None
        try:
            while True:
                message = self._queue.get_nowait()
                try:
                    self._handle_message(message)
                except tk.TclError:
                    raise
                except Exception:
                    sys.stderr.write(traceback.format_exc() + "\n")
        except queue.Empty:
            pass
        except tk.TclError:
            self._poll_active = False
            return
        if self._poll_active:
            try:
                self._poll_id = self.after(self.POLL_MS, self._poll_queue)
            except tk.TclError:
                self._poll_active = False

    def _handle_message(self, message):
        kind = message[0]
        if kind == "track":
            self._on_track_done(message[1], message[2], message[3], message[4])
        elif kind == "track_error":
            self._on_track_error(message[1], message[2])
        elif kind == "progress":
            try:
                percent = int(round(max(0.0, min(1.0, float(message[1]))) * 100))
            except (TypeError, ValueError):
                percent = 0
            self.var_hint.set("%s（%d%%）" % (message[2], percent))
        elif kind == "analyzed":
            self._on_analyzed(message[1])
        elif kind == "analyze_error":
            self._on_analyze_error(message[1], message[2])

    def _on_track_done(self, seg_index, dets, stop_k, reason):
        dets = dets or {}
        if dets:
            self._merged.update(dets)
            if 0 <= seg_index < len(self._segments):
                seg = self._segments[seg_index]
                seg.setdefault("dets", {}).update(dets)
                seg["stop"] = int(stop_k)
        else:
            if 0 <= seg_index < len(self._segments) and \
                    not (self._segments[seg_index].get("dets")):
                self._segments.pop(seg_index)
        self._set_busy(False)
        self._cur = self._clamp_frame(stop_k)
        self._load_frame(self._cur, clear_box=True)
        if reason == "lost":
            self.var_hint.set("识别不到机器人，请点击/拖框标出它的位置，"
                              "然后点『继续识别』")
            self.var_reason.set("丢失于第 %d 帧（共确认 %d 帧）"
                                % (self._cur + 1, len(self._merged)))
        elif reason == "paused":
            self.var_hint.set("已暂停（第 %d 帧）。点「继续识别」可接着跟。"
                              % (self._cur + 1))
            self.var_reason.set("已暂停，共确认 %d 帧" % len(self._merged))
        else:
            self.var_hint.set("已完成：已跟到视频末尾（第 %d 帧）。可以点「保存并计算」。"
                              % (self._cur + 1))
            self.var_reason.set("已到视频末尾，共确认 %d 帧" % len(self._merged))
        self._redraw()
        self._update_status()

    def _on_track_error(self, seg_index, message):
        if 0 <= seg_index < len(self._segments) and \
                not (self._segments[seg_index].get("dets")):
            self._segments.pop(seg_index)
        self._set_busy(False)
        self.var_reason.set("跟踪失败：%s" % message)
        self.var_hint.set("识别出错，请重新点选机器人后再试。")
        self._update_status()
        messagebox.showerror("识别失败", str(message), parent=self)

    def _on_analyzed(self, result):
        self._set_busy(False)
        self.result = result
        self._analyze_result = result
        self.btn_open_out.configure(state="normal")
        out_dir = str(getattr(result, "out_dir", "") or self._out_dir)
        coverage = float(getattr(result, "coverage", 0.0) or 0.0)
        uncovered = float(getattr(result, "uncovered",
                                  max(0.0, 1.0 - coverage)) or 0.0)
        self.var_hint.set("计算完成。输出目录：%s（可点「打开输出目录」）" % out_dir)
        self.var_reason.set("覆盖率 %s，漏洗 %s"
                            % (percent_text(coverage), percent_text(uncovered)))
        self._info("分析完成",
                   "覆盖率：%s\n漏洗面积：%s\n输出目录：%s"
                   % (percent_text(coverage), percent_text(uncovered), out_dir))

    def _on_analyze_error(self, message, traceback_text=""):
        self._set_busy(False)
        self.var_hint.set("计算失败：%s" % message)
        self.var_reason.set("计算失败：%s" % message)
        if traceback_text:
            try:
                sys.stderr.write(traceback_text + "\n")
            except Exception:
                pass
        messagebox.showerror("计算失败", str(message), parent=self)

    # -------------------------------------------------- 关闭
    def _on_close(self):
        if self._busy:
            if not self._ask_yesno("确认关闭",
                                   "识别/计算仍在进行，关闭窗口会中止显示。确定关闭吗？"):
                return
        elif self._merged:
            if not self._ask_yesno("确认关闭", "确定关闭？未保存的跟踪会丢失。"):
                return
        self._pause_flag.set()
        self._poll_active = False
        if self._poll_id is not None:
            try:
                self.after_cancel(self._poll_id)
            except tk.TclError:
                pass
            self._poll_id = None
        self._cancel_frame_job()
        try:
            self.destroy()
        except tk.TclError:
            pass


# ============================================================ 历史对比窗口
class ImageViewDialog(tk.Toplevel):
    """程序内置的图片查看窗口：不依赖 Windows 的 .png 文件关联。"""

    MAX_W_RATIO = 0.9
    MAX_H_RATIO = 0.82

    def __init__(self, master, path: str, title: str = "图片"):
        super().__init__(master)
        self.withdraw()
        self.title(title)
        self.path = path
        self._photo = None
        self._image = None

        screen_w = self.winfo_screenwidth()
        screen_h = self.winfo_screenheight()
        max_w = max(480, int(screen_w * self.MAX_W_RATIO))
        max_h = max(320, int(screen_h * self.MAX_H_RATIO))

        try:
            self._photo, disp_w, disp_h = load_photo_for_viewer(path, max_w, max_h)
        except Exception as exc:
            self.destroy()
            raise RuntimeError("无法读取图片（%s）：%s" % (os.path.basename(path), exc))

        outer = ttk.Frame(self, padding=10)
        outer.pack(fill="both", expand=True)
        canvas = tk.Canvas(outer, width=disp_w, height=disp_h, bg="#101010",
                           highlightthickness=1, highlightbackground="#666666")
        canvas.pack()
        canvas.create_image(0, 0, anchor="nw", image=self._photo)

        bar = ttk.Frame(outer)
        bar.pack(fill="x", pady=(8, 0))
        ttk.Label(bar, text="%s  ·  %d × %d" % (os.path.basename(path), disp_w, disp_h),
                  style="Hint.TLabel").pack(side="left")
        ttk.Button(bar, text="用系统程序打开", width=16,
                   command=self._open_system).pack(side="right", padx=4)
        ttk.Button(bar, text="打开所在文件夹", width=14,
                   command=self._open_folder).pack(side="right", padx=4)
        ttk.Button(bar, text="关闭", width=8,
                   command=self.destroy).pack(side="right", padx=4)
        self.bind("<Escape>", lambda _e: self.destroy())
        self.deiconify()

    def _open_system(self):
        try:
            open_path(self.path)
        except Exception as exc:
            messagebox.showerror("打开失败", "无法用系统程序打开：\n%s" % exc, parent=self)

    def _open_folder(self):
        try:
            open_path(os.path.dirname(self.path))
        except Exception as exc:
            messagebox.showerror("打开失败", "无法打开文件夹：\n%s" % exc, parent=self)


def load_photo_for_viewer(path: str, max_w: int, max_h: int):
    """读图片并缩放到画布内，返回 (PhotoImage, 宽, 高)"""
    try:
        from PIL import Image, ImageTk  # type: ignore
        im = Image.open(path)
        im = im.convert("RGB") if im.mode not in ("RGB", "L") else im
        w, h = im.size
        scale = min(max_w / float(w), max_h / float(h), 1.0)
        if scale < 1.0:
            im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
        return ImageTk.PhotoImage(im), int(im.size[0]), int(im.size[1])
    except Exception:
        pass
    # 无 Pillow 时的兜底：Tk 8.6 自带 PNG 支持 + 整数降采样
    photo = tk.PhotoImage(file=path)
    w, h = photo.width(), photo.height()
    k = max(1, int(math.ceil(max(w / float(max_w), h / float(max_h)))))
    if k > 1:
        photo = photo.subsample(k, k)
    return photo, photo.width(), photo.height()


class CompareDialog(tk.Toplevel):
    """两条历史记录的覆盖率曲线对比。"""

    def __init__(self, master, records):
        super().__init__(master)
        self.title("历史记录对比 —— 覆盖率曲线")
        self.transient(master)
        self.geometry("940x620")
        self.minsize(780, 500)
        self._records = list(records)[:2]
        self._curves = []
        self._notes = []
        for rec in self._records:
            pts, note = curve_from_record(rec)
            self._curves.append(pts)
            self._notes.append(note)
        self._build()
        self.bind("<Escape>", lambda _e: self.destroy())

    def _build(self):
        outer = ttk.Frame(self, padding=10)
        outer.pack(fill="both", expand=True)

        info = ttk.Frame(outer)
        info.pack(fill="x", pady=(0, 8))
        for idx, rec in enumerate(self._records):
            info.columnconfigure(idx, weight=1)
            frame = ttk.LabelFrame(info, padding=8,
                                   text=" 记录 %s " % ("AB"[idx]))
            frame.grid(row=0, column=idx, sticky="nsew", padx=(0, 6 if idx == 0 else 0))
            frames_total = int(rec.get("frames") or 0)
            detected = int(rec.get("detected") or 0)
            hit = (detected / float(frames_total)) if frames_total else 0.0
            rows = (
                ("视频", os.path.basename(str(rec.get("video") or "（未知）"))),
                ("时间", str(rec.get("created") or format_clock(rec.get("mtime")))),
                ("覆盖率", percent_text(rec.get("coverage") or 0.0)),
                ("漏洗面积", percent_text(rec.get("uncovered") or 0.0)),
                ("平均经过次数", "%.2f 次" % float(rec.get("avg_passes") or 0.0)),
                ("检测命中率", "%s（%d/%d 帧）" % (percent_text(hit), detected, frames_total)),
            )
            for r, (key, value) in enumerate(rows):
                color = CURVE_COLORS[idx] if key == "覆盖率" else "#222222"
                ttk.Label(frame, text=key + "：").grid(row=r, column=0, sticky="w")
                ttk.Label(frame, text=value, foreground=color).grid(
                    row=r, column=1, sticky="w", padx=(4, 0))
            if self._notes[idx]:
                ttk.Label(frame, text="提示：" + self._notes[idx],
                          foreground="#b26a00").grid(
                    row=len(rows), column=0, columnspan=2, sticky="w", pady=(4, 0))

        self.canvas = tk.Canvas(outer, bg="#ffffff", highlightthickness=1,
                                highlightbackground="#bbbbbb")
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda _e: self._draw())
        self._draw()

    def _draw(self):
        canvas = self.canvas
        canvas.delete("all")
        width = max(canvas.winfo_width(), 240)
        height = max(canvas.winfo_height(), 160)
        left, top, right, bottom = 64, 26, 24, 46
        plot_w = max(10, width - left - right)
        plot_h = max(10, height - top - bottom)

        max_t = 1.0
        for pts in self._curves:
            if pts:
                max_t = max(max_t, pts[-1][0])
        max_t = max(max_t, 1.0)

        # 网格 + 纵轴（覆盖率 %）
        for i in range(5):
            y = top + plot_h * i / 4.0
            canvas.create_line(left, y, left + plot_w, y, fill="#e0e0e0")
            canvas.create_text(left - 8, y, anchor="e", text="%d%%" % int(round(100 - 25 * i)),
                               fill="#555555", font=("TkDefaultFont", 9))
        # 横轴（视频秒）
        for i in range(5):
            x = left + plot_w * i / 4.0
            canvas.create_line(x, top, x, top + plot_h, fill="#f0f0f0")
            label = "%.1f" % (max_t * i / 4.0)
            canvas.create_text(x, top + plot_h + 12, text=label, fill="#555555",
                               font=("TkDefaultFont", 9))
        canvas.create_line(left, top, left, top + plot_h, fill="#888888")
        canvas.create_line(left, top + plot_h, left + plot_w, top + plot_h, fill="#888888")
        canvas.create_text(left + plot_w / 2.0, top + plot_h + 32,
                           text="视频时间（秒）", fill="#333333")
        canvas.create_text(left - 8, top - 12, anchor="e", text="覆盖率",
                           fill="#333333", font=("TkDefaultFont", 9, "bold"))

        # 两条曲线
        for idx, pts in enumerate(self._curves):
            if not pts:
                continue
            if len(pts) == 1:
                pts = [(0.0, pts[0][1]), (max_t, pts[0][1])]
            coords = []
            for t, c in pts:
                x = left + plot_w * (min(t, max_t) / max_t)
                y = top + plot_h * (1.0 - c)
                coords.extend([x, y])
            if len(coords) >= 4:
                canvas.create_line(coords, fill=CURVE_COLORS[idx], width=2)
            last_t, last_c = pts[-1]
            if last_t <= max_t:
                x = left + plot_w * (last_t / max_t)
                y = top + plot_h * (1.0 - last_c)
                canvas.create_oval(x - 3, y - 3, x + 3, y + 3,
                                   fill=CURVE_COLORS[idx], outline="")

        # 图例
        legend_x = left + 14
        for idx, rec in enumerate(self._records):
            label = "记录 %s：%s" % (
                "AB"[idx],
                os.path.basename(str(rec.get("video") or "（未知）")))
            canvas.create_line(legend_x, top + 14, legend_x + 24, top + 14,
                               fill=CURVE_COLORS[idx], width=3)
            canvas.create_text(legend_x + 30, top + 14, anchor="w", text=label,
                               fill=CURVE_COLORS[idx], font=("TkDefaultFont", 9))
            legend_x += 30 + max(90, 7 * len(label)) + 24
            if legend_x > width - 160:
                break


# ============================================================ 主窗口
class PoolCoverageApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title(APP_TITLE)
        self.root.minsize(MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT)
        self.root.geometry("%dx%d" % (1080, 860))
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self.config_path = os.path.join(app_dir(), UI_CONFIG_NAME)
        self.reports_root = self._load_output_root()
        self.templates_root = os.path.join(app_dir(), TEMPLATES_DIR_NAME)
        self.video_path = ""
        self._calib = None
        self._result = None
        self._analyzing = False
        self._poll_active = False
        self._poll_id = None
        self._queue = queue.Queue()
        self._cancel_event = threading.Event()
        self._worker = None
        self._history_records = []
        self._history_by_iid = {}
        self._templates = []
        self._last_start_time = ""
        self._last_speed = 1.0
        self._last_overlay_width = OVERLAY_CHOICES[0][1]
        self._last_make_video = True
        self._last_overlay_label = OVERLAY_CHOICES[0][0]
        self._robot_seed = None       # {"frame": n, "box": [x,y,w,h]}，None=自动检测
        self._last_seed = None
        self._auto_only_widgets = []  # [(widget, grid_info)]：半自动模式隐藏的自动专有控件

        self._setup_fonts()
        self._build_ui()
        self._refresh_history()
        self._refresh_templates()
        self._apply_mode_ui()

    # -------------------------------------------------- 外观
    def _setup_fonts(self):
        preferred = ("Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC",
                     "Hiragino Sans GB", "Noto Sans CJK SC", "Source Han Sans SC",
                     "WenQuanYi Micro Hei", "SimHei", "Arial Unicode MS")
        try:
            available = set(tkfont.families(self.root))
        except tk.TclError:
            available = set()
        family = next((name for name in preferred if name in available), "")
        if family:
            for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont",
                         "TkCaptionFont", "TkTooltipFont"):
                try:
                    tkfont.nametofont(name).configure(family=family, size=10)
                except tk.TclError:
                    pass
            style = ttk.Style(self.root)
            style.configure("Value.TLabel", font=(family, 13, "bold"), foreground="#0b57d0")
            style.configure("Hint.TLabel", font=(family, 9), foreground="#666666")
            style.configure("Section.TLabel", font=(family, 10, "bold"))

    # -------------------------------------------------- 界面
    def _build_ui(self):
        main = ttk.Frame(self.root, padding=12)
        main.pack(fill="both", expand=True)
        main.columnconfigure(0, weight=1)

        # ---- 0. 模式选择（自动 / 半自动）
        mode_frame = ttk.Frame(main)
        mode_frame.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        ttk.Label(mode_frame, text="模式：", style="Section.TLabel").pack(side="left")
        self.var_mode = tk.StringVar(value=MODE_AUTO)
        self.rb_mode_widgets = []
        for value, text in MODE_LABELS:
            radio = ttk.Radiobutton(mode_frame, text=text, value=value,
                                    variable=self.var_mode,
                                    command=self._on_mode_changed)
            radio.pack(side="left", padx=(0, 16))
            self.rb_mode_widgets.append(radio)
        ttk.Label(mode_frame,
                  text="自动模式：全自动检测跟踪；半自动模式：人工点选起点、分段跟到丢失（算法 0.5.4）",
                  style="Hint.TLabel").pack(side="left", padx=(8, 0))

        row = 1
        # ---- 1. 视频
        video_box = ttk.LabelFrame(main, text=" 1. 选择视频 ", padding=8)
        video_box.grid(row=row, column=0, sticky="ew", pady=(0, 8))
        video_box.columnconfigure(1, weight=1)
        ttk.Label(video_box, text="视频文件：").grid(row=0, column=0, sticky="w")
        self.var_video = tk.StringVar(value="")
        ttk.Entry(video_box, textvariable=self.var_video, state="readonly").grid(
            row=0, column=1, sticky="ew", padx=8)
        self.btn_browse = ttk.Button(video_box, text="浏览…", width=10,
                                     command=self._choose_video)
        self.btn_browse.grid(row=0, column=2, sticky="e")
        self.var_video_info = tk.StringVar(value="尚未选择视频。支持 mp4 / avi / mov / mkv 等常见格式。")
        ttk.Label(video_box, textvariable=self.var_video_info, style="Hint.TLabel").grid(
            row=1, column=0, columnspan=3, sticky="w", pady=(6, 0))

        # 输出目录：默认 exe 旁边 PoolCoverageReports，可改并记住
        out_frame = ttk.Frame(video_box)
        out_frame.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(6, 0))
        out_frame.columnconfigure(1, weight=1)
        ttk.Label(out_frame, text="输出目录：").grid(row=0, column=0, sticky="w")
        self.var_out_root = tk.StringVar(value=self.reports_root)
        self.ent_out_root = ttk.Entry(out_frame, textvariable=self.var_out_root,
                                      state="readonly")
        self.ent_out_root.grid(row=0, column=1, sticky="ew", padx=(0, 8))
        self.btn_choose_out = ttk.Button(out_frame, text="选择…", width=8,
                                         command=self._choose_output_dir)
        self.btn_choose_out.grid(row=0, column=2, padx=(0, 6))
        self.btn_reset_out = ttk.Button(out_frame, text="恢复默认", width=10,
                                        command=self._reset_output_dir)
        self.btn_reset_out.grid(row=0, column=3)
        row += 1

        # ---- 2. 池型与标定
        pool_box = ttk.LabelFrame(main, text=" 2. 选择池型并标定 ", padding=8)
        pool_box.grid(row=row, column=0, sticky="ew", pady=(0, 8))
        pool_box.columnconfigure(3, weight=1)
        ttk.Label(pool_box, text="池型：").grid(row=0, column=0, sticky="w")
        shape_frame = ttk.Frame(pool_box)
        shape_frame.grid(row=0, column=1, sticky="w", padx=(0, 12))
        self.var_shape = tk.StringVar(value=SHAPE_RECT)
        self.rb_rect = ttk.Radiobutton(shape_frame, text="矩形", value=SHAPE_RECT,
                                       variable=self.var_shape,
                                       command=self._on_shape_changed)
        self.rb_ellipse = ttk.Radiobutton(shape_frame, text="圆形（椭圆）",
                                          value=SHAPE_ELLIPSE,
                                          variable=self.var_shape,
                                          command=self._on_shape_changed)
        self.rb_poly = ttk.Radiobutton(shape_frame, text="手绘自定义", value=SHAPE_POLY,
                                       variable=self.var_shape,
                                       command=self._on_shape_changed)
        self.rb_rect.grid(row=0, column=0, padx=(0, 14))
        self.rb_ellipse.grid(row=0, column=1, padx=(0, 14))
        self.rb_poly.grid(row=0, column=2)
        self.btn_calibrate = ttk.Button(pool_box, text="打开画面标定…", width=16,
                                        command=self._open_calibration)
        self.btn_calibrate.grid(row=0, column=4, sticky="e")
        self.var_calib_status = tk.StringVar(value="未标定")
        self.lbl_calib = ttk.Label(pool_box, textvariable=self.var_calib_status,
                                   foreground="#b26a00")
        self.lbl_calib.grid(row=1, column=0, columnspan=5, sticky="w", pady=(6, 0))
        ttk.Label(pool_box,
                  text="矩形：点 4 个池角；圆形：池中心 → 长轴端点 → 短轴端点；"
                       "手绘：按住拖动描一圈，松手自动闭合。",
                  style="Hint.TLabel").grid(row=2, column=0, columnspan=5, sticky="w")

        # ---- 2b. 机位模板（保存/复用标定，换视频不用重描）
        tpl_frame = ttk.Frame(pool_box)
        tpl_frame.grid(row=3, column=0, columnspan=5, sticky="ew", pady=(6, 0))
        tpl_frame.columnconfigure(1, weight=1)
        ttk.Label(tpl_frame, text="机位模板：").grid(row=0, column=0, sticky="w")
        self.var_template = tk.StringVar(value="")
        self.combo_template = ttk.Combobox(tpl_frame, textvariable=self.var_template,
                                           state="readonly", width=26)
        self.combo_template.grid(row=0, column=1, sticky="w", padx=(0, 8))
        self.btn_tpl_apply = ttk.Button(tpl_frame, text="套用", width=8,
                                        command=self._apply_template)
        self.btn_tpl_apply.grid(row=0, column=2, padx=(0, 6))
        self.btn_tpl_save = ttk.Button(tpl_frame, text="保存为模板", width=12,
                                       command=self._save_template)
        self.btn_tpl_save.grid(row=0, column=3, padx=(0, 6))
        self.btn_tpl_delete = ttk.Button(tpl_frame, text="删除", width=8,
                                         command=self._delete_template)
        self.btn_tpl_delete.grid(row=0, column=4)
        self.var_template_hint = tk.StringVar(value="机位模板：暂无")
        ttk.Label(tpl_frame, textvariable=self.var_template_hint,
                  style="Hint.TLabel").grid(row=0, column=5, sticky="w", padx=(12, 0))
        row += 1

        # ---- 3. 参数
        param_box = ttk.LabelFrame(main, text=" 3. 分析参数 ", padding=8)
        param_box.grid(row=row, column=0, sticky="ew", pady=(0, 8))
        param_box.columnconfigure(5, weight=1)
        ttk.Label(param_box, text="目标类型：").grid(row=0, column=0, sticky="w")
        self.var_target = tk.StringVar(value=TARGET_LABELS[0])
        self.combo_target = ttk.Combobox(param_box, textvariable=self.var_target,
                                         values=TARGET_LABELS, state="readonly", width=24)
        self.combo_target.grid(row=0, column=1, sticky="w", padx=(0, 18))
        ttk.Label(param_box, text="灵敏度：").grid(row=0, column=2, sticky="w")
        self.var_sensitivity = tk.DoubleVar(value=0.5)
        self.scale_sens = ttk.Scale(param_box, from_=0.0, to=1.0, length=200,
                                    variable=self.var_sensitivity,
                                    command=self._on_sensitivity)
        self.scale_sens.grid(row=0, column=3, sticky="w")
        self.var_sens_text = tk.StringVar(value="0.50")
        ttk.Label(param_box, textvariable=self.var_sens_text, width=5).grid(
            row=0, column=4, sticky="w", padx=(6, 12))
        ttk.Label(param_box, text="0 = 保守（少误检）　1 = 灵敏（暗光/小机器人）",
                  style="Hint.TLabel").grid(row=1, column=0, columnspan=6, sticky="w",
                                            pady=(4, 0))

        # ---- 3b. 真实时间参数（用于「覆盖率-真实时间」曲线）
        ttk.Label(param_box, text="起始时间：").grid(row=2, column=0, sticky="w", pady=(6, 0))
        self.var_start_time = tk.StringVar(value="")
        self.ent_start_time = ttk.Entry(param_box, textvariable=self.var_start_time,
                                        width=13)
        self.ent_start_time.grid(row=2, column=1, sticky="w", padx=(0, 18), pady=(6, 0))
        ttk.Label(param_box,
                  text="填监控画面第一帧的时间，如 08:44:38；留空则曲线横轴按相对时间。",
                  style="Hint.TLabel").grid(row=2, column=2, columnspan=4, sticky="w",
                                            pady=(6, 0))
        ttk.Label(param_box, text="加速倍数：").grid(row=3, column=0, sticky="w", pady=(4, 0))
        self.var_speed = tk.StringVar(value="1.0")
        self.ent_speed = ttk.Entry(param_box, textvariable=self.var_speed, width=13)
        self.ent_speed.grid(row=3, column=1, sticky="w", padx=(0, 18), pady=(4, 0))
        ttk.Label(param_box,
                  text="视频是加速的填倍速：2 小时压成 2 分钟填 60；原速填 1.0。",
                  style="Hint.TLabel").grid(row=3, column=2, columnspan=4, sticky="w",
                                            pady=(4, 0))

        # ---- 3c. 提速选项：轨迹视频清晰度 / 不生成视频
        ttk.Label(param_box, text="轨迹视频清晰度：").grid(row=4, column=0, sticky="w",
                                                    pady=(6, 0))
        self.var_overlay = tk.StringVar(value=OVERLAY_CHOICES[0][0])
        self.combo_overlay = ttk.Combobox(
            param_box, textvariable=self.var_overlay,
            values=[choice[0] for choice in OVERLAY_CHOICES],
            state="readonly", width=21)
        self.combo_overlay.grid(row=4, column=1, columnspan=2, sticky="w", padx=(0, 18),
                                pady=(6, 0))
        self.var_skip_video = tk.BooleanVar(value=False)
        self.chk_skip_video = ttk.Checkbutton(
            param_box, text="不生成轨迹视频（约快 40%）",
            variable=self.var_skip_video, command=self._on_skip_video_toggle)
        self.chk_skip_video.grid(row=4, column=3, columnspan=3, sticky="w", pady=(6, 0))
        ttk.Label(param_box,
                  text="清晰度越低、越不出视频，分析越快；覆盖率/覆盖图/热力图/曲线不受影响。",
                  style="Hint.TLabel").grid(row=5, column=0, columnspan=6, sticky="w",
                                            pady=(4, 0))

        # ---- 3d. 手动框选机器人（可选；不框选则自动检测）——半自动模式隐藏
        lbl_seed = ttk.Label(param_box, text="机器人框选：")
        lbl_seed.grid(row=6, column=0, sticky="w", pady=(6, 0))
        self.var_robot_seed = tk.StringVar(value="未框选")
        lbl_seed_text = ttk.Label(param_box, textvariable=self.var_robot_seed,
                                  foreground="#b26a00")
        lbl_seed_text.grid(row=6, column=1, sticky="w", padx=(0, 12), pady=(6, 0))
        self.btn_robot_seed = ttk.Button(param_box, text="框选机器人…", width=12,
                                         command=self._choose_robot_seed)
        self.btn_robot_seed.grid(row=6, column=2, columnspan=2, sticky="w", pady=(6, 0))
        self.btn_robot_seed_clear = ttk.Button(param_box, text="清除框选", width=10,
                                               state="disabled",
                                               command=self._clear_robot_seed)
        self.btn_robot_seed_clear.grid(row=6, column=4, sticky="w", pady=(6, 0))
        lbl_seed_hint = ttk.Label(param_box, text="小目标/反光强时用", style="Hint.TLabel")
        lbl_seed_hint.grid(row=6, column=5, sticky="w", pady=(6, 0))

        lbl_tracker = ttk.Label(param_box, text="检测算法：")
        lbl_tracker.grid(row=7, column=0, sticky="w", pady=(6, 0))
        self.var_tracker = tk.StringVar(value=TRACKER_LABELS[0])
        self.combo_tracker = ttk.Combobox(param_box, textvariable=self.var_tracker,
                                          values=list(TRACKER_LABELS),
                                          state="readonly", width=26)
        self.combo_tracker.grid(row=7, column=1, columnspan=2, sticky="w",
                                padx=(0, 18), pady=(6, 0))
        lbl_tracker_hint = ttk.Label(
            param_box,
            text="原版=0.5.4；防瞬移=加位移限制；智能外观=按框选外观跟踪",
            style="Hint.TLabel")
        lbl_tracker_hint.grid(row=7, column=3, columnspan=3, sticky="w", pady=(6, 0))

        self.var_predict = tk.BooleanVar(value=True)
        self.chk_predict = ttk.Checkbutton(
            param_box, text="缺帧预测补全（按之前速度外推，减少轨迹乱跳）",
            variable=self.var_predict)
        self.chk_predict.grid(row=8, column=0, columnspan=3, sticky="w", pady=(6, 0))
        lbl_predict_hint = ttk.Label(
            param_box,
            text="机器人被水波/反光遮住时用预测位置连线；预测段不计入覆盖率。",
            style="Hint.TLabel")
        lbl_predict_hint.grid(row=8, column=3, columnspan=3, sticky="w", pady=(6, 0))
        # 半自动模式不显示这些自动模式专有控件（只隐藏视图，字段全部保留）
        self._remember_auto_only(lbl_seed, lbl_seed_text, self.btn_robot_seed,
                                 self.btn_robot_seed_clear, lbl_seed_hint,
                                 lbl_tracker, self.combo_tracker, lbl_tracker_hint,
                                 self.chk_predict, lbl_predict_hint)
        row += 1

        # ---- 3e. 半自动跟踪入口（仅半自动模式显示）
        self.semi_box = ttk.LabelFrame(main, text=" 半自动跟踪（人工点选起点 · 分段跟踪） ",
                                       padding=8)
        self.semi_box.grid(row=row, column=0, sticky="ew", pady=(0, 8))
        self.semi_box.columnconfigure(1, weight=1)
        ttk.Label(self.semi_box,
                  text="先选视频并完成池面标定，再用人工点选逐步修正轨迹（算法为经典 0.5.4）。",
                  style="Hint.TLabel").grid(row=0, column=0, sticky="w")
        self.btn_semi = ttk.Button(self.semi_box, text="打开半自动跟踪…", width=18,
                                   command=self._open_semi_dialog)
        self.btn_semi.grid(row=0, column=2, sticky="e")
        row += 1

        # ---- 4. 开始/取消 + 进度
        run_box = ttk.Frame(main)
        run_box.grid(row=row, column=0, sticky="ew", pady=(0, 8))
        run_box.columnconfigure(2, weight=1)
        self.btn_start = ttk.Button(run_box, text="开始分析", width=12,
                                    command=self._start_analysis)
        self.btn_start.grid(row=0, column=0, sticky="w")
        self.btn_cancel = ttk.Button(run_box, text="取消", width=8, state="disabled",
                                     command=self._cancel_analysis)
        self.btn_cancel.grid(row=0, column=1, sticky="w", padx=(8, 12))
        self.progress = ttk.Progressbar(run_box, mode="determinate", maximum=100.0)
        self.progress.grid(row=0, column=2, sticky="ew")
        self.var_status = tk.StringVar(value="就绪：请选择视频并完成标定。")
        ttk.Label(run_box, textvariable=self.var_status).grid(
            row=1, column=0, columnspan=3, sticky="w", pady=(6, 0))
        row += 1

        # ---- 5. 结果
        result_box = ttk.LabelFrame(main, text=" 4. 分析结果 ", padding=8)
        result_box.grid(row=row, column=0, sticky="ew", pady=(0, 8))
        for col in range(4):
            result_box.columnconfigure(col * 2 + 1, weight=1)
        self.var_cov = tk.StringVar(value="—")
        self.var_uncovered = tk.StringVar(value="—")
        self.var_passes = tk.StringVar(value="—")
        self.var_hit = tk.StringVar(value="—")
        metrics = (
            ("覆盖率", self.var_cov),
            ("漏洗面积", self.var_uncovered),
            ("平均经过次数", self.var_passes),
            ("检测命中率", self.var_hit),
        )
        for index, (title, var) in enumerate(metrics):
            ttk.Label(result_box, text=title + "：").grid(
                row=0, column=index * 2, sticky="e")
            ttk.Label(result_box, textvariable=var, style="Value.TLabel").grid(
                row=0, column=index * 2 + 1, sticky="w", padx=(2, 18))

        btn_frame = ttk.Frame(result_box)
        btn_frame.grid(row=1, column=0, columnspan=8, sticky="w", pady=(8, 0))
        self.btn_open_dir = ttk.Button(btn_frame, text="打开输出文件夹", width=14,
                                       state="disabled",
                                       command=lambda: self._open_result("out_dir",
                                                                         "输出文件夹"))
        self.btn_play = ttk.Button(btn_frame, text="播放轨迹视频", width=14,
                                   state="disabled",
                                   command=lambda: self._open_result("overlay_path",
                                                                     "轨迹视频"))
        for index, btn in enumerate((self.btn_open_dir, self.btn_play)):
            btn.grid(row=0, column=index, padx=(0, 8))

        # ---- 结果图片：覆盖图 / 热力图 / 覆盖率曲线 / 完整轨迹图
        img_frame = ttk.Frame(result_box)
        img_frame.grid(row=2, column=0, columnspan=8, sticky="w", pady=(6, 0))
        self.btn_coverage = ttk.Button(img_frame, text="查看覆盖图", width=12,
                                       state="disabled",
                                       command=lambda: self._open_result("coverage_path",
                                                                         "覆盖图"))
        self.btn_heatmap = ttk.Button(img_frame, text="查看热力图", width=12,
                                      state="disabled",
                                      command=lambda: self._open_result("heatmap_path",
                                                                        "热力图"))
        self.btn_curve = ttk.Button(img_frame, text="查看覆盖率曲线", width=15,
                                    state="disabled",
                                    command=lambda: self._open_result("curve_path",
                                                                      "覆盖率曲线"))
        self.btn_trajectory_img = ttk.Button(img_frame, text="查看轨迹图", width=12,
                                             state="disabled",
                                             command=lambda: self._open_result(
                                                 "trajectory_image_path", "轨迹图"))
        for index, btn in enumerate((self.btn_coverage, self.btn_heatmap,
                                     self.btn_curve, self.btn_trajectory_img)):
            btn.grid(row=0, column=index, padx=(0, 8))

        self.var_result_note = tk.StringVar(value="输出目录：%s" % self.reports_root)
        ttk.Label(result_box, textvariable=self.var_result_note, style="Hint.TLabel").grid(
            row=3, column=0, columnspan=8, sticky="w", pady=(6, 0))
        ttk.Label(result_box,
                  text="曲线图横轴：填了起始时间=真实时间，否则=相对时间；"
                       "覆盖图 绿=已清洗 / 白=未清洗；"
                       "热力图 白=未清洗、蓝/黄/红/黑=1/2/3/4 次以上。",
                  style="Hint.TLabel").grid(row=4, column=0, columnspan=8, sticky="w")
        row += 1

        # ---- 6. 历史记录
        history_box = ttk.LabelFrame(main, text=" 5. 历史记录（按住 Ctrl 选两条 → 点“对比”） ",
                                     padding=8)
        main.rowconfigure(row, weight=1)
        history_box.grid(row=row, column=0, sticky="nsew")
        history_box.columnconfigure(0, weight=1)
        history_box.rowconfigure(1, weight=1)
        toolbar = ttk.Frame(history_box)
        toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        toolbar.columnconfigure(0, weight=1)
        self.var_history_hint = tk.StringVar(value="共 0 条历史记录")
        ttk.Label(toolbar, textvariable=self.var_history_hint,
                  style="Hint.TLabel").grid(row=0, column=0, sticky="w")
        self.btn_refresh = ttk.Button(toolbar, text="刷新", width=8,
                                      command=self._refresh_history)
        self.btn_refresh.grid(row=0, column=1, padx=(0, 8))
        self.btn_compare = ttk.Button(toolbar, text="对比", width=8, state="disabled",
                                      command=self._compare_selected)
        self.btn_compare.grid(row=0, column=2)

        columns = ("time", "video", "coverage", "hit")
        self.tree = ttk.Treeview(history_box, columns=columns, show="headings",
                                 selectmode="extended", height=4)
        self.tree.heading("time", text="时间")
        self.tree.heading("video", text="视频")
        self.tree.heading("coverage", text="覆盖率")
        self.tree.heading("hit", text="检测命中率")
        self.tree.column("time", width=140, anchor="center", stretch=False)
        self.tree.column("video", width=520, anchor="w", stretch=True)
        self.tree.column("coverage", width=90, anchor="center", stretch=False)
        self.tree.column("hit", width=150, anchor="center", stretch=False)
        scrollbar = ttk.Scrollbar(history_box, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.grid(row=1, column=0, sticky="nsew")
        scrollbar.grid(row=1, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", self._on_history_selected)
        row += 1

    # -------------------------------------------------- 模式（自动 / 半自动）
    def _mode(self) -> str:
        try:
            value = self.var_mode.get()
        except (tk.TclError, AttributeError):
            value = MODE_AUTO
        return MODE_SEMI if value == MODE_SEMI else MODE_AUTO

    def _remember_auto_only(self, *widgets):
        """记住自动模式专有控件的 grid 布局，半自动模式下整体隐藏。"""
        for widget in widgets:
            info = dict(widget.grid_info())
            info.pop("in", None)
            self._auto_only_widgets.append((widget, info))

    def _set_auto_only_visible(self, visible: bool):
        for widget, info in self._auto_only_widgets:
            try:
                if visible:
                    widget.grid(**info)
                else:
                    widget.grid_remove()
            except tk.TclError:
                pass

    def _apply_mode_ui(self):
        """按当前模式调整主窗口：自动模式完全保持旧版行为。"""
        semi = self._mode() == MODE_SEMI
        self._set_auto_only_visible(not semi)
        try:
            if semi:
                self.semi_box.grid()
            else:
                self.semi_box.grid_remove()
        except tk.TclError:
            pass
        if self._analyzing:
            return
        try:
            if semi:
                self.btn_start.configure(state="disabled")
                self.btn_semi.configure(state="normal")
            else:
                self.btn_start.configure(state="normal")
        except tk.TclError:
            pass

    def _on_mode_changed(self):
        self._apply_mode_ui()
        if self._mode() == MODE_SEMI:
            self._set_status("半自动模式：选好视频并完成标定后，点「打开半自动跟踪…」。")
        else:
            self._set_status("自动模式：选好视频并完成标定后，点「开始分析」。")

    # -------------------------------------------------- 半自动模式
    def _semi_target(self) -> str:
        """目标类型 -> SemiAutoTracker 的 target（dark / bright）。"""
        target = TARGET_MAP.get(self.var_target.get(), "auto")
        if target == "black":
            return "bright"
        return "dark"

    def _open_semi_dialog(self):
        if self._analyzing:
            return
        if core is None:
            messagebox.showerror("无法打开", "缺少分析核心 core.py，程序不完整。")
            return
        video = self.video_path
        if not video:
            messagebox.showinfo("请先选择视频", "请先在“1. 选择视频”里选择一个视频文件。")
            return
        if not os.path.isfile(video):
            messagebox.showerror("视频不存在", "视频文件不存在：\n%s" % video)
            return
        if self._calib is None:
            messagebox.showinfo("请先标定", "请先点击“打开画面标定…”完成池面标定，"
                                          "再打开半自动跟踪。")
            return
        if getattr(self._calib, "shape", None) != self._current_shape():
            messagebox.showinfo("请重新标定", "池型已更改，请重新完成池面标定。")
            return
        start_time, time_ok = self._validated_start_time()
        if not time_ok:
            messagebox.showwarning(
                "起始时间格式不对",
                "起始时间请按 HH:MM:SS 填写（例如 08:44:38）；\n"
                "本次将按相对时间显示曲线横轴。")
        speed_factor, speed_ok = self._validated_speed_factor()
        if not speed_ok:
            messagebox.showwarning(
                "加速倍数不正确",
                "加速倍数必须是大于 0 的数字（例如 1.0 或 60）；\n本次按 1.0 计算。")
        try:
            sensitivity = min(1.0, max(0.0, float(self.var_sensitivity.get())))
        except (tk.TclError, ValueError):
            sensitivity = 0.5
        overlay_width = OVERLAY_MAP.get(self.var_overlay.get(), OVERLAY_CHOICES[0][1])
        make_video = not bool(self.var_skip_video.get())
        try:
            dialog = SemiAutoDialog(
                self.root, video, self._calib,
                out_root=self.reports_root,
                start_time=start_time,
                speed_factor=speed_factor,
                overlay_width=overlay_width,
                make_video=make_video,
                target=self._semi_target(),
                sensitivity=sensitivity,
            )
        except Exception as exc:
            messagebox.showerror("打开半自动跟踪失败",
                                 "无法打开半自动跟踪窗口：\n%s" % exc)
            return
        self.root.wait_window(dialog)
        self._refresh_history()

    # -------------------------------------------------- 输出目录 / UI 配置
    def _load_output_root(self) -> str:
        """读取 ui_config.json 里记住的输出目录；读不到/无效时用默认目录。"""
        default = default_reports_root()
        try:
            with open(self.config_path, "r", encoding="utf-8") as fh:
                config = json.load(fh)
            path = str(config.get("output_dir") or "").strip()
            if path:
                path = os.path.abspath(os.path.expanduser(path))
                if os.path.isdir(path) or os.path.isdir(os.path.dirname(path)):
                    return path
        except Exception:
            pass
        return default

    def _save_output_root(self):
        try:
            with open(self.config_path, "w", encoding="utf-8") as fh:
                json.dump({"output_dir": self.reports_root}, fh, ensure_ascii=False,
                          indent=1)
        except Exception:
            pass  # 配置写不进去不影响使用

    def _set_output_root(self, path: str):
        self.reports_root = os.path.abspath(path)
        self.var_out_root.set(self.reports_root)
        self.var_result_note.set("输出目录：%s" % self.reports_root)
        self._save_output_root()
        self._refresh_history()
        self._set_status("输出目录：%s" % self.reports_root)

    def _choose_output_dir(self):
        if self._analyzing:
            return
        path = filedialog.askdirectory(title="选择输出根目录",
                                       initialdir=self.reports_root)
        if not path:
            return
        path = os.path.abspath(path)
        try:
            os.makedirs(path, exist_ok=True)
        except OSError as exc:
            messagebox.showerror("无法使用该目录",
                                 "无法创建/使用输出目录：\n%s\n\n%s" % (path, exc))
            return
        self._set_output_root(path)

    def _reset_output_dir(self):
        if self._analyzing:
            return
        default = default_reports_root()
        try:
            os.makedirs(default, exist_ok=True)
        except OSError as exc:
            messagebox.showerror("无法恢复默认目录",
                                 "无法创建默认输出目录：\n%s\n\n%s" % (default, exc))
            return
        self._set_output_root(default)

    # -------------------------------------------------- 小回调
    def _on_sensitivity(self, _value=None):
        try:
            self.var_sens_text.set("%.2f" % float(self.var_sensitivity.get()))
        except (tk.TclError, ValueError):
            pass

    def _on_skip_video_toggle(self):
        """勾选「不生成轨迹视频」时，清晰度下拉置灰（分析中保持禁用）。"""
        if self._analyzing:
            return
        if self.var_skip_video.get():
            self.combo_overlay.configure(state="disabled")
        else:
            self.combo_overlay.configure(state="readonly")

    def _set_status(self, text: str):
        self.var_status.set(text)

    def _set_calibrated(self, calib):
        self._calib = calib
        shape = getattr(calib, "shape", "")
        count = len(getattr(calib, "points", []) or [])
        self.var_calib_status.set("已标定（%s，%d 个点）" % (SHAPE_LABELS.get(shape, shape),
                                                         count))
        self.lbl_calib.configure(foreground="#2e7d32")

    def _clear_calibration(self, reason: str = "未标定"):
        self._calib = None
        self.var_calib_status.set(reason)
        self.lbl_calib.configure(foreground="#b26a00")

    # -------------------------------------------------- 选择视频
    def _choose_video(self):
        path = filedialog.askopenfilename(title="选择泳池监控视频",
                                          filetypes=VIDEO_TYPES)
        if not path:
            return
        self.video_path = path
        self.var_video.set(path)
        self._clear_calibration()
        self._reset_robot_seed()
        self._update_video_info(path)
        self._set_status("已选择视频，请完成池面标定。")

    def _update_video_info(self, path: str):
        if core is None:
            self.var_video_info.set("缺少 core.py，无法读取视频信息。")
            return
        try:
            info = core.video_info(path)
            fps = float(info.get("fps") or 0.0)
            frames = int(info.get("frames") or 0)
            width = int(info.get("width") or 0)
            height = int(info.get("height") or 0)
            duration = format_duration(frames / fps) if fps > 0 else "未知"
            self.var_video_info.set("分辨率 %d×%d　·　%.2f fps　·　共 %d 帧　·　时长 %s"
                                    % (width, height, fps, frames, duration))
        except Exception as exc:
            self.var_video_info.set("已选择视频（读取视频信息失败：%s）" % exc)

    # -------------------------------------------------- 池型
    def _on_shape_changed(self):
        shape = self._current_shape()
        if self._calib is not None and getattr(self._calib, "shape", None) != shape:
            self._clear_calibration("未标定（池型已更改，请重新标定）")

    def _current_shape(self) -> str:
        value = self.var_shape.get()
        if value in (SHAPE_RECT, SHAPE_ELLIPSE, SHAPE_POLY):
            return value
        return SHAPE_RECT

    # -------------------------------------------------- 机位模板
    def _template_name(self, record) -> str:
        name = str(record.get("name") or "")
        if not name:
            name = os.path.splitext(os.path.basename(str(record.get("path") or "")))[0]
        return name

    def _refresh_templates(self):
        records = []
        if core is not None and os.path.isdir(self.templates_root):
            try:
                records = list(core.list_templates(self.templates_root))
            except Exception:
                records = []
        self._templates = [r for r in records if isinstance(r, dict) and r.get("path")]
        names = []
        for record in self._templates:
            name = self._template_name(record)
            if name and name not in names:
                names.append(name)
        try:
            self.combo_template.configure(values=names)
        except tk.TclError:
            return
        if self.var_template.get() not in names:
            self.var_template.set(names[0] if names else "")
        if names:
            self.var_template_hint.set("共 %d 个，选一个后点“套用”" % len(names))
        else:
            self.var_template_hint.set("暂无模板：先完成标定，再点“保存为模板”")

    def _find_template(self, name: str):
        for record in self._templates:
            if self._template_name(record) == name:
                return record
        return None

    def _apply_template(self):
        if core is None:
            messagebox.showerror("无法套用", "缺少分析核心 core.py，程序不完整。")
            return
        name = self.var_template.get()
        if not name:
            messagebox.showinfo("暂无模板",
                                "还没有机位模板。请先完成池面标定，再点“保存为模板”。")
            return
        record = self._find_template(name)
        if record is None:
            self._refresh_templates()
            messagebox.showinfo("模板不存在", "找不到模板“%s”。" % name)
            return
        try:
            calib = core.load_template(str(record.get("path")))
        except Exception as exc:
            messagebox.showerror("套用模板失败", "无法读取模板文件：\n%s" % exc)
            return
        shape = getattr(calib, "shape", None)
        points = getattr(calib, "points", []) or []
        if shape not in (SHAPE_RECT, SHAPE_ELLIPSE, SHAPE_POLY) or not points:
            messagebox.showerror("模板无效", "模板内容不完整，请删掉后重新保存。")
            return
        self.var_shape.set(shape)
        self._set_calibrated(calib)
        self._set_status("已套用机位模板：%s（%s）"
                         % (name, SHAPE_LABELS.get(shape, shape)))

    def _save_template(self):
        if self._calib is None:
            messagebox.showinfo("请先标定", "请先完成池面标定，再保存为机位模板。")
            return
        if core is None:
            messagebox.showerror("无法保存", "缺少分析核心 core.py，程序不完整。")
            return
        default_name = ""
        if self.video_path:
            default_name = os.path.splitext(os.path.basename(self.video_path))[0]
        default_name = default_name or time.strftime("机位模板_%Y%m%d-%H%M%S")
        name = simpledialog.askstring(
            "保存机位模板",
            "给这个机位起个名字（以后换视频可直接套用）：",
            initialvalue=default_name, parent=self.root)
        if name is None:
            return
        name = name.strip()
        if not name:
            messagebox.showwarning("名称为空", "请输入模板名称。")
            return
        if self._find_template(name) is not None:
            if not messagebox.askyesno("模板已存在",
                                       "已存在同名模板“%s”，要覆盖吗？" % name):
                return
        try:
            os.makedirs(self.templates_root, exist_ok=True)
            path = core.save_template(self.templates_root, name, self._calib,
                                      source_video=self.video_path or "")
        except Exception as exc:
            messagebox.showerror("保存模板失败", "无法保存模板：\n%s" % exc)
            return
        self._refresh_templates()
        self.var_template.set(name)
        self._set_status("已保存机位模板：%s" % name)
        if path:
            self.var_template_hint.set("已保存：%s" % os.path.basename(str(path)))

    def _delete_template(self):
        name = self.var_template.get()
        if not name:
            messagebox.showinfo("暂无模板", "当前没有可删除的机位模板。")
            return
        record = self._find_template(name)
        if record is None:
            self._refresh_templates()
            return
        if not messagebox.askyesno("删除模板",
                                   "确定删除机位模板“%s”吗？此操作不可恢复。" % name):
            return
        try:
            os.remove(str(record.get("path")))
        except OSError as exc:
            messagebox.showerror("删除模板失败", "无法删除模板文件：\n%s" % exc)
            return
        self._refresh_templates()
        self._set_status("已删除机位模板：%s" % name)

    # -------------------------------------------------- 标定
    def _open_calibration(self):
        if self._analyzing:
            return
        if not self.video_path or not os.path.isfile(self.video_path):
            messagebox.showinfo("请先选择视频", "请先在“1. 选择视频”里选择一个视频文件。")
            return
        if core is None:
            messagebox.showerror("无法标定", "缺少分析核心 core.py，程序不完整。")
            return
        try:
            frame = core.probe_frame(self.video_path)
        except Exception as exc:
            messagebox.showerror("读取画面失败",
                                 "无法读取视频首帧：\n%s" % exc)
            return
        shape = self._current_shape()
        try:
            dialog = CalibrationDialog(self.root, self.video_path, shape, frame,
                                       initial=self._calib)
        except Exception as exc:
            messagebox.showerror("打开标定失败", "无法显示标定画面：\n%s" % exc)
            return
        self.root.wait_window(dialog)
        if dialog.result is not None:
            self._set_calibrated(dialog.result)
            self._set_status("标定完成，可以点击“开始分析”。")

    # -------------------------------------------------- 手动框选机器人
    def _reset_robot_seed(self):
        self._robot_seed = None
        try:
            self.var_robot_seed.set("未框选")
            self.btn_robot_seed_clear.configure(state="disabled")
        except (tk.TclError, AttributeError):
            pass

    def _choose_robot_seed(self):
        if self._analyzing:
            return
        if core is None:
            messagebox.showerror("无法框选", "缺少分析核心 core.py，程序不完整。")
            return
        if not self.video_path or not os.path.isfile(self.video_path):
            messagebox.showinfo("请先选择视频", "请先在“1. 选择视频”里选择一个视频文件。")
            return
        try:
            info = core.video_info(self.video_path)
        except Exception as exc:
            messagebox.showerror("读取视频失败", "无法读取视频信息：\n%s" % exc)
            return
        try:
            dialog = RobotSeedDialog(self.root, self.video_path, info,
                                     initial=self._robot_seed)
        except Exception as exc:
            messagebox.showerror("打开框选失败", "无法打开框选画面：\n%s" % exc)
            return
        self.root.wait_window(dialog)
        if dialog.result is not None:
            self._robot_seed = dict(dialog.result)
            frame_index = int(self._robot_seed.get("frame", 0))
            self.var_robot_seed.set("已框选（第 %d 帧）" % frame_index)
            self.btn_robot_seed_clear.configure(state="normal")
            self._set_status("已框选机器人（第 %d 帧），分析时将按模板跟踪。" % frame_index)

    def _clear_robot_seed(self):
        if self._analyzing:
            return
        if self._robot_seed is None:
            return
        self._reset_robot_seed()
        self._set_status("已清除机器人框选，恢复自动检测。")

    # -------------------------------------------------- 真实时间参数校验
    def _validated_start_time(self):
        """返回 (start_time, ok)。空串表示按相对时间；非法时也给默认空串。"""
        raw = self.var_start_time.get().strip().replace("：", ":")
        if not raw:
            return "", True
        if not TIME_PATTERN.match(raw):
            return "", False
        parts = [int(p) for p in raw.split(":")]
        if parts[0] > 23 or (len(parts) >= 2 and parts[1] > 59) or \
                (len(parts) >= 3 and parts[2] > 59):
            return "", False
        while len(parts) < 3:
            parts.append(0)
        normalized = "%02d:%02d:%02d" % (parts[0], parts[1], parts[2])
        self.var_start_time.set(normalized)
        return normalized, True

    def _validated_speed_factor(self):
        """返回 (speed_factor, ok)，非法时按 1.0。"""
        raw = self.var_speed.get().strip() or "1.0"
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return 1.0, False
        if not (value > 0) or math.isinf(value) or math.isnan(value):
            return 1.0, False
        self.var_speed.set("%g" % value)
        return value, True

    # -------------------------------------------------- 分析
    def _start_analysis(self):
        if self._analyzing:
            return
        if core is None:
            messagebox.showerror("无法分析", "缺少分析核心 core.py，程序不完整。")
            return
        video = self.video_path
        if not video:
            messagebox.showinfo("请先选择视频", "请先选择要分析的视频文件。")
            return
        if not os.path.isfile(video):
            messagebox.showerror("视频不存在", "视频文件不存在：\n%s" % video)
            return
        if self._calib is None:
            messagebox.showinfo("请先标定", "请先点击“打开画面标定…”完成池面标定。")
            return
        if getattr(self._calib, "shape", None) != self._current_shape():
            self._clear_calibration("未标定（池型已更改，请重新标定）")
            messagebox.showinfo("请重新标定", "池型已更改，请重新完成池面标定。")
            return
        if getattr(self._calib, "shape", None) == SHAPE_POLY and \
                len(getattr(self._calib, "points", []) or []) < 3:
            messagebox.showwarning("标定无效", "手绘轮廓至少需要 3 个点，请重新标定。")
            return
        target = TARGET_MAP.get(self.var_target.get(), "auto")
        _tr = TRACKER_MAP.get(self.var_tracker.get(), ("classic", False))
        tracker, anti_jump = _tr[0], bool(_tr[1])
        predict = bool(self.var_predict.get())
        if tracker == "smart" and not self._robot_seed:
            messagebox.showwarning(
                "需要先框选机器人",
                "「智能外观跟踪」需要先用「框选机器人…」选一帧机器人清晰、"
                "框住机器人本体，建立外观模型后再分析。")
            return
        try:
            sensitivity = min(1.0, max(0.0, float(self.var_sensitivity.get())))
        except (tk.TclError, ValueError):
            sensitivity = 0.5
        overlay_width = OVERLAY_MAP.get(self.var_overlay.get(), OVERLAY_CHOICES[0][1])
        make_video = not bool(self.var_skip_video.get())
        seed = None
        if self._robot_seed:
            try:
                seed = {
                    "frame": int(self._robot_seed.get("frame", 0)),
                    "box": [int(round(float(v))) for v in self._robot_seed.get("box", [])],
                }
            except (TypeError, ValueError):
                seed = None
        # 真实时间参数：非法也给提示，但按默认值继续（空起始时间=相对时间，倍速 1.0）
        start_time, time_ok = self._validated_start_time()
        if not time_ok:
            messagebox.showwarning(
                "起始时间格式不对",
                "起始时间请按 HH:MM:SS 填写（例如 08:44:38）；\n"
                "本次将按相对时间显示曲线横轴。")
        speed_factor, speed_ok = self._validated_speed_factor()
        if not speed_ok:
            messagebox.showwarning(
                "加速倍数不正确",
                "加速倍数必须是大于 0 的数字（例如 1.0 或 60）；\n本次按 1.0 分析。")
        try:
            out_dir = self._make_out_dir(video)
        except OSError as exc:
            messagebox.showerror("无法创建输出目录",
                                 "无法创建输出目录：\n%s\n\n%s"
                                 % (self.reports_root, exc))
            return

        # ---- 重置界面状态
        self._result = None
        self._last_start_time = start_time
        self._last_speed = speed_factor
        self._last_overlay_width = overlay_width
        self._last_make_video = make_video
        self._last_overlay_label = self.var_overlay.get()
        self._last_seed = seed
        self.var_cov.set("—")
        self.var_uncovered.set("—")
        self.var_passes.set("—")
        self.var_hit.set("—")
        self.var_result_note.set("输出目录：%s" % out_dir)
        self._update_result_buttons(None)
        self.progress.configure(value=0.0)
        self.var_status.set("准备分析…")
        self._set_analyzing(True)

        self._queue = queue.Queue()
        self._cancel_event.clear()
        self._worker = threading.Thread(
            target=self._worker_run,
            args=(video, self._calib, out_dir, target, sensitivity,
                  start_time, speed_factor, overlay_width, make_video, seed, tracker,
                  predict, anti_jump),
            name="PoolCoverageAnalyze",
            daemon=True,
        )
        self._worker.start()

        self._poll_active = True
        self._schedule_poll()

    def _make_out_dir(self, video: str) -> str:
        return make_out_dir(self.reports_root, video)

    def _worker_run(self, video, calib, out_dir, target, sensitivity,
                    start_time, speed_factor, overlay_width, make_video, seed, tracker,
                    predict, anti_jump):
        """后台线程：只调用 core，不碰任何 Tk 控件，全部结果走 queue。"""
        try:
            result = core.analyze(
                video, calib, out_dir,
                target=target,
                sensitivity=sensitivity,
                progress=lambda frac, msg: self._queue.put(("progress", frac, msg)),
                cancel=self._cancel_event.is_set,
                start_time=(start_time or None),
                speed_factor=speed_factor,
                overlay_width=overlay_width,
                make_video=make_video,
                seed=seed,
                tracker=tracker,
                predict=predict,
                anti_jump=anti_jump,
            )
            self._queue.put(("result", result))
        except BaseException as exc:  # noqa: BLE001 - 线程里必须兜住一切
            cancel_cls = getattr(core, "CancelledError", None)
            if cancel_cls is not None and isinstance(exc, cancel_cls):
                self._queue.put(("cancelled", str(exc)))
            else:
                self._queue.put(("error", str(exc) or type(exc).__name__,
                                 traceback.format_exc()))
        finally:
            self._queue.put(("finished", None))

    def _schedule_poll(self):
        try:
            self._poll_id = self.root.after(120, self._poll_queue)
        except tk.TclError:
            self._poll_active = False

    def _poll_queue(self):
        self._poll_id = None
        try:
            while True:
                message = self._queue.get_nowait()
                try:
                    done = self._handle_message(message)
                except tk.TclError:
                    raise
                except Exception:
                    # 单个回调出错不应卡死界面：记录后继续处理后续消息
                    sys.stderr.write(traceback.format_exc() + "\n")
                    done = False
                if done:
                    return
        except queue.Empty:
            pass
        except tk.TclError:
            self._poll_active = False
            return
        if self._poll_active:
            self._schedule_poll()

    def _handle_message(self, message) -> bool:
        """处理一条来自分析线程的消息；返回 True 表示线程已结束。"""
        kind = message[0]
        if kind == "progress":
            self._on_progress(message[1], message[2])
        elif kind == "result":
            self._on_result(message[1])
        elif kind == "error":
            self._on_error(message[1], message[2])
        elif kind == "cancelled":
            self._on_cancelled()
        elif kind == "finished":
            self._on_finished()
            return True
        return False

    def _on_progress(self, fraction, message):
        try:
            value = max(0.0, min(1.0, float(fraction))) * 100.0
        except (TypeError, ValueError):
            value = 0.0
        self.progress.configure(value=value)
        self._set_status("%s（%d%%）" % (message, int(round(value))))

    def _on_result(self, result):
        self._result = result
        coverage = float(getattr(result, "coverage", 0.0) or 0.0)
        uncovered = float(getattr(result, "uncovered", max(0.0, 1.0 - coverage)) or 0.0)
        frames = int(getattr(result, "frames", 0) or 0)
        detected = int(getattr(result, "detected", 0) or 0)
        hit = (detected / float(frames)) if frames > 0 else 0.0
        self.var_cov.set(percent_text(coverage))
        self.var_uncovered.set(percent_text(uncovered))
        try:
            passes = float(getattr(result, "avg_passes", 0.0) or 0.0)
        except (TypeError, ValueError):
            passes = 0.0
        self.var_passes.set("%.2f 次" % passes)
        self.var_hit.set("%s（%d/%d 帧）" % (percent_text(hit), detected, frames))

        notes = ["输出目录：%s" % str(getattr(result, "out_dir", "") or "")]
        if self._last_start_time:
            notes.append("曲线横轴：真实时间（起始 %s，加速倍数 %g）"
                         % (self._last_start_time, self._last_speed))
        else:
            notes.append("曲线横轴：相对时间（填了起始时间后可选真实时间）")
        if self._last_make_video:
            notes.append("轨迹视频：%s" % self._last_overlay_label)
        else:
            notes.append("轨迹视频：已按设置跳过生成（提速）")
        if self._last_seed:
            notes.append("机器人框选：已使用第 %d 帧的手动框选做模板跟踪"
                         % int(self._last_seed.get("frame", 0)))
        warnings = list(getattr(result, "warnings", []) or [])
        if warnings:
            notes.append("提示：" + "；".join(str(w) for w in warnings))
        self.var_result_note.set("\n".join(notes))
        self._update_result_buttons(result)
        self.progress.configure(value=100.0)
        self._set_status("分析完成：覆盖率 %s，漏洗 %s。"
                         % (percent_text(coverage), percent_text(uncovered)))
        # 记录到输出根目录的内部历史索引（新版不再生成 summary.json）
        recorder = getattr(core, "record_history", None)
        if recorder is not None:
            try:
                recorder(self.reports_root, result)
            except Exception:
                pass
        self._refresh_history()

    def _on_error(self, message, traceback_text=""):
        self._set_status("分析失败：%s" % message)
        if traceback_text:
            try:
                sys.stderr.write(traceback_text + "\n")
            except Exception:
                pass
        messagebox.showerror("分析失败", str(message))

    def _on_cancelled(self):
        self._set_status("已取消分析。")
        self.progress.configure(value=0.0)
        messagebox.showinfo("已取消", "分析已取消。")

    def _on_finished(self):
        self._poll_active = False
        if self._poll_id is not None:
            try:
                self.root.after_cancel(self._poll_id)
            except tk.TclError:
                pass
            self._poll_id = None
        self._set_analyzing(False)

    def _set_analyzing(self, analyzing: bool):
        self._analyzing = analyzing
        state = "disabled" if analyzing else "normal"
        for widget in (self.btn_browse, self.rb_rect, self.rb_ellipse, self.rb_poly,
                       self.btn_calibrate, self.btn_start,
                       self.btn_choose_out, self.btn_reset_out, self.chk_skip_video,
                       self.btn_robot_seed) + tuple(self.rb_mode_widgets):
            widget.configure(state=state)
        if analyzing or self._robot_seed is None:
            self.btn_robot_seed_clear.configure(state="disabled")
        else:
            self.btn_robot_seed_clear.configure(state="normal")
        for widget in (self.btn_tpl_apply, self.btn_tpl_save, self.btn_tpl_delete):
            widget.configure(state=state)
        self.combo_template.configure(state="disabled" if analyzing else "readonly")
        self.combo_target.configure(state="disabled" if analyzing else "readonly")
        self.combo_tracker.configure(state="disabled" if analyzing else "readonly")
        self.chk_predict.configure(state="disabled" if analyzing else "normal")
        if analyzing or self.var_skip_video.get():
            self.combo_overlay.configure(state="disabled")
        else:
            self.combo_overlay.configure(state="readonly")
        self.scale_sens.configure(state="disabled" if analyzing else "normal")
        self.ent_start_time.configure(state=state)
        self.ent_speed.configure(state=state)
        self.btn_cancel.configure(state="normal" if analyzing else "disabled")
        try:
            self.btn_semi.configure(state=state)
        except tk.TclError:
            pass
        self._apply_mode_ui()

    def _cancel_analysis(self):
        if not self._analyzing:
            return
        self._cancel_event.set()
        self.btn_cancel.configure(state="disabled")
        self._set_status("正在取消…（等待当前步骤结束）")

    # -------------------------------------------------- 结果按钮
    def _result_button_specs(self):
        """(按钮, AnalyzeResult 字段名)：字段为空（未生成）时按钮置灰。"""
        return (
            (self.btn_open_dir, "out_dir"),
            (self.btn_play, "overlay_path"),
            (self.btn_coverage, "coverage_path"),
            (self.btn_heatmap, "heatmap_path"),
            (self.btn_curve, "curve_path"),
            (self.btn_trajectory_img, "trajectory_image_path"),
        )

    def _update_result_buttons(self, result=None):
        for btn, attribute in self._result_button_specs():
            if result is None:
                btn.configure(state="disabled")
                continue
            path = str(getattr(result, attribute, "") or "")
            btn.configure(state="normal" if path else "disabled")

    def _open_result(self, attribute: str, label: str):
        if self._result is None:
            return
        path = str(getattr(self._result, attribute, "") or "")
        if not path:
            messagebox.showinfo("暂无文件", "本次结果没有生成%s。" % label)
            return
        if os.path.splitext(path)[1].lower() in (".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp"):
            try:
                ImageViewDialog(self.root, path, title=label)
                return
            except Exception as exc:
                messagebox.showerror("查看失败", "无法查看%s：\n%s" % (label, exc))
                return
        try:
            open_path(path)
        except Exception as exc:
            messagebox.showerror("打开失败", "无法打开%s：\n%s" % (label, exc))

    # -------------------------------------------------- 历史
    def _refresh_history(self):
        records = []
        if os.path.isdir(self.reports_root) and core is not None:
            try:
                records = list(core.list_history(self.reports_root))
            except Exception as exc:
                self.var_history_hint.set("读取历史记录失败：%s" % exc)
                records = []
        self._history_records = [r for r in records if isinstance(r, dict)]
        self._history_by_iid = {}
        try:
            children = self.tree.get_children()
            if children:
                self.tree.delete(*children)
        except tk.TclError:
            return
        for record in self._history_records:
            frames = int(record.get("frames") or 0)
            detected = int(record.get("detected") or 0)
            hit = (detected / float(frames)) if frames else 0.0
            video_name = os.path.basename(str(record.get("video") or "（未知）"))
            try:
                iid = self.tree.insert(
                    "", "end",
                    values=(format_clock(record.get("mtime")), video_name,
                            percent_text(record.get("coverage") or 0.0),
                            "%s（%d/%d）" % (percent_text(hit), detected, frames)))
            except tk.TclError:
                break
            self._history_by_iid[iid] = record
        self.var_history_hint.set("共 %d 条历史记录（按住 Ctrl 点选两条后“对比”）"
                                  % len(self._history_records))
        self.btn_compare.configure(state="disabled")

    def _on_history_selected(self, _event=None):
        selected = self.tree.selection()
        self.btn_compare.configure(state="normal" if len(selected) == 2 else "disabled")

    def _compare_selected(self):
        selected = [iid for iid in self.tree.selection() if iid in self._history_by_iid]
        if len(selected) != 2:
            messagebox.showinfo("请选择两条记录",
                                "请按住 Ctrl 键，在历史记录里点选恰好两条记录再点“对比”。")
            return
        records = [self._history_by_iid[iid] for iid in selected]
        try:
            CompareDialog(self.root, records)
        except Exception as exc:
            messagebox.showerror("对比失败", "无法打开对比窗口：\n%s" % exc)

    # -------------------------------------------------- 关闭
    def _on_close(self):
        if self._analyzing:
            if not messagebox.askyesno("确认退出", "分析仍在进行，退出会中止分析。确定退出吗？"):
                return
            self._cancel_event.set()
        self._poll_active = False
        if self._poll_id is not None:
            try:
                self.root.after_cancel(self._poll_id)
            except tk.TclError:
                pass
            self._poll_id = None
        try:
            self.root.destroy()
        except tk.TclError:
            pass


# ============================================================ 入口
def main() -> int:
    if sys.platform.startswith("win"):
        try:
            import ctypes

            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass

    root = tk.Tk()
    root.withdraw()
    if core is None:
        messagebox.showerror(
            APP_TITLE,
            "缺少分析核心 core.py（或它依赖的库未安装），程序无法启动。\n"
            "请确认 core.py 与本程序在同一目录，并已安装 requirements.txt 中的依赖。")
        try:
            root.destroy()
        except tk.TclError:
            pass
        return 1
    try:
        PoolCoverageApp(root)
    except Exception:
        messagebox.showerror(APP_TITLE, "程序启动失败：\n" + traceback.format_exc())
        try:
            root.destroy()
        except tk.TclError:
            pass
        return 1
    root.deiconify()
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
