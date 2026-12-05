# -*- coding: utf-8 -*-
"""泳池机器人覆盖率分析 v1.3.0 —— Tkinter 桌面界面。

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

APP_TITLE = "泳池机器人覆盖率分析 v1.3.0"
MIN_WINDOW_WIDTH = 900
MIN_WINDOW_HEIGHT = 680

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
REFLECT_MIN_AREA_RATIO = 0.0005      # 一块反光区至少占画面 0.05%，避免误触成一堆碎块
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
                  "经典（0.5.4 大目标过滤）",
                  "智能外观跟踪（需框选机器人）",
                  "多轨迹（0.7，备用）")
TRACKER_MAP = {
    TRACKER_LABELS[0]: ("classic", False),
    TRACKER_LABELS[1]: ("classic", True),
    TRACKER_LABELS[2]: ("classic_big", False),
    TRACKER_LABELS[3]: ("smart", False),
    TRACKER_LABELS[4]: ("multi", False),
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


# ============================================================ 反光区标注窗口
class ReflectMarkDialog(tk.Toplevel):
    """反光区排除：在首帧上用鼠标圈出反光/漂浮物区域（可画多块）。

    dialog.result 是原视频坐标的多边形列表 [[[x, y], ...], ...]；
    取消 / ESC 时保持 None（与其它对话框一致，主窗口据此判断是否覆盖旧标注）。
    空列表也是合法结果——表示“确实没有要排除的区域”。
    """

    MAX_CANVAS_W = 1000
    MAX_CANVAS_H = 560
    MIN_AREA_RATIO = REFLECT_MIN_AREA_RATIO
    MIN_POINT_STEP = 2.0     # 描边采样最小间距（画布像素）

    def __init__(self, master, video_path: str, frame=None, initial=None):
        super().__init__(master)
        self.withdraw()
        self.result = None
        self._video_path = video_path
        self._regions = []       # 每块是 [[x, y], ...]，原视频坐标
        self._stroke = []        # 当前笔画（画布坐标）
        self._stroke_id = None
        self._photo = None

        if core is None:
            self.destroy()
            raise RuntimeError("缺少分析核心 core.py")

        if frame is None:
            frame = core.probe_frame(video_path)  # 默认第 0 帧
        try:
            self._frame_h, self._frame_w = int(frame.shape[0]), int(frame.shape[1])
        except Exception:
            self.destroy()
            raise RuntimeError("画面数据为空")

        screen_w = self.winfo_screenwidth()
        screen_h = self.winfo_screenheight()
        max_w = max(480, min(self.MAX_CANVAS_W, int(screen_w * 0.9)))
        max_h = max(320, min(self.MAX_CANVAS_H, int(screen_h * 0.68)))
        self._photo, disp_w, disp_h, self._scale = frame_to_photo(frame, max_w, max_h)
        self._disp_w, self._disp_h = disp_w, disp_h

        self.title("标注反光区 —— %s" % os.path.basename(video_path))
        self.transient(master)
        self.resizable(False, False)

        outer = ttk.Frame(self, padding=10)
        outer.pack(fill="both", expand=True)

        self.canvas = tk.Canvas(outer, width=disp_w, height=disp_h, bg="#101010",
                                highlightthickness=1, highlightbackground="#666666",
                                cursor="crosshair")
        self.canvas.pack()
        self.canvas.create_image(0, 0, anchor="nw", image=self._photo)
        self.canvas.bind("<Button-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)

        self.var_hint = tk.StringVar(
            value="用鼠标圈出反光区域（可画多块）；这些区域不会被当作机器人起点，"
                  "机器人经过时仍可正常跟随。")
        ttk.Label(outer, textvariable=self.var_hint, foreground="#333333",
                  wraplength=disp_w).pack(fill="x", pady=(8, 4))

        self.var_count = tk.StringVar(value="已标注 0 块")
        ttk.Label(outer, textvariable=self.var_count, foreground="#b26a00").pack(
            anchor="w", pady=(0, 6))

        buttons = ttk.Frame(outer)
        buttons.pack()
        self.btn_undo = ttk.Button(buttons, text="撤销上一块", width=12,
                                   state="disabled", command=self._undo_last)
        self.btn_clear = ttk.Button(buttons, text="清空", width=10, state="disabled",
                                    command=self._clear_all)
        self.btn_ok = ttk.Button(buttons, text="确定", width=10, command=self._confirm)
        self.btn_cancel = ttk.Button(buttons, text="取消", width=10, command=self._cancel)
        for index, btn in enumerate((self.btn_undo, self.btn_clear, self.btn_ok,
                                     self.btn_cancel)):
            btn.grid(row=0, column=index, padx=6)

        self.bind("<Escape>", lambda _e: self._cancel())

        if initial:
            for poly in initial:
                try:
                    pts = [[float(p[0]), float(p[1])] for p in poly if len(p) >= 2]
                except (TypeError, ValueError, IndexError):
                    continue
                if len(pts) >= 3:
                    self._regions.append(pts)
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

    def _canvas_point(self, event):
        """鼠标坐标夹到画布内，避免拖出画布产生越界点。"""
        x = max(0.0, min(float(event.x), float(self._disp_w)))
        y = max(0.0, min(float(event.y), float(self._disp_h)))
        return x, y

    # -------------------------------------------------- 涂画
    def _on_press(self, event):
        self._stroke = [self._canvas_point(event)]
        self._stroke_id = None
        self._draw_stroke()

    def _on_drag(self, event):
        if not self._stroke:
            return
        x, y = self._canvas_point(event)
        lx, ly = self._stroke[-1]
        if abs(x - lx) + abs(y - ly) < self.MIN_POINT_STEP:
            return
        self._stroke.append((x, y))
        self._draw_stroke()

    def _on_release(self, event):
        if not self._stroke:
            return
        if event is not None:
            x, y = self._canvas_point(event)
            lx, ly = self._stroke[-1]
            if abs(x - lx) + abs(y - ly) >= self.MIN_POINT_STEP:
                self._stroke.append((x, y))
        stroke = list(self._stroke)
        self._stroke = []
        self._delete_stroke()
        if len(stroke) < 3:
            self.var_hint.set("这条笔画点太少：请按住鼠标沿着反光区边缘拖一圈。")
            self._redraw()
            return
        poly = []
        for x, y in stroke:
            ox, oy = self._to_original(x, y)
            poly.append([round(ox, 1), round(oy, 1)])
        area = self._polygon_area(poly)
        min_area = self.MIN_AREA_RATIO * max(1, self._frame_w * self._frame_h)
        if area < min_area:
            self.var_hint.set("这块太小（不到画面 0.05%%）：请圈得大一点再松手。")
            self._redraw()
            return
        self._regions.append(poly)
        self._redraw()
        self.var_hint.set("已加入第 %d 块反光区；可以继续圈下一块，或点“确定”。"
                          % len(self._regions))

    @staticmethod
    def _polygon_area(points) -> float:
        """鞋带公式求多边形面积（绝对值）。"""
        if not points or len(points) < 3:
            return 0.0
        total = 0.0
        count = len(points)
        for index in range(count):
            x1, y1 = float(points[index][0]), float(points[index][1])
            x2, y2 = float(points[(index + 1) % count][0]), float(points[(index + 1) % count][1])
            total += x1 * y2 - x2 * y1
        return abs(total) * 0.5

    # -------------------------------------------------- 绘制
    def _delete_stroke(self):
        if self._stroke_id is not None:
            try:
                self.canvas.delete(self._stroke_id)
            except tk.TclError:
                pass
            self._stroke_id = None

    def _draw_stroke(self):
        self._delete_stroke()
        if len(self._stroke) >= 2:
            flat = [coord for point in self._stroke for coord in point]
            try:
                self._stroke_id = self.canvas.create_line(
                    *flat, fill="#ff5252", width=2, joinstyle="round", tags="stroke")
            except tk.TclError:
                self._stroke_id = None
        elif len(self._stroke) == 1:
            x, y = self._stroke[0]
            try:
                self._stroke_id = self.canvas.create_oval(
                    x - 2, y - 2, x + 2, y + 2, fill="#ff5252", outline="",
                    tags="stroke")
            except tk.TclError:
                self._stroke_id = None

    def _redraw(self):
        self.canvas.delete("region")
        for index, poly in enumerate(self._regions):
            flat = []
            for px, py in poly:
                dx, dy = self._to_display(px, py)
                flat.extend((dx, dy))
            if len(flat) < 6:
                continue
            try:
                # Tk 画布没有 alpha：用浅红填充 + stipple 做半透明效果
                self.canvas.create_polygon(flat, fill="#ff8a80", stipple="gray25",
                                           outline="#e53935", width=2, tags="region")
                cx = sum(flat[0::2]) / max(1, len(flat) // 2)
                cy = sum(flat[1::2]) / max(1, len(flat) // 2)
                self.canvas.create_text(cx, cy, text=str(index + 1), fill="#b71c1c",
                                        tags="region")
            except tk.TclError:
                try:
                    self.canvas.create_polygon(flat, fill="", outline="#e53935",
                                               width=2, tags="region")
                except tk.TclError:
                    continue
        self._refresh_state()

    def _refresh_state(self):
        count = len(self._regions)
        self.var_count.set("已标注 %d 块" % count)
        undo_state = "normal" if count else "disabled"
        try:
            self.btn_undo.configure(state=undo_state)
            self.btn_clear.configure(state=undo_state)
        except tk.TclError:
            pass

    # -------------------------------------------------- 按钮
    def _undo_last(self):
        if not self._regions:
            return
        self._regions.pop()
        self._redraw()
        self.var_hint.set("已撤销上一块；还剩 %d 块。" % len(self._regions))

    def _clear_all(self):
        if not self._regions:
            return
        self._regions = []
        self._redraw()
        self.var_hint.set("已清空全部反光区标注。")

    def _confirm(self):
        regions = []
        for poly in self._regions:
            if len(poly) >= 3:
                regions.append([[float(x), float(y)] for x, y in poly])
        self.result = regions
        self.destroy()

    def _cancel(self):
        self.result = None
        self.destroy()


# ============================================================ 起始点标注窗口
class StartPointDialog(tk.Toplevel):
    """手动指定起始点：在某一帧上点出机器人位置，返回 {"frame": k, "cx": x, "cy": y}。

    坐标是原视频像素；取消 / ESC 时 result 保持 None。import 本模块不会创建窗口。
    """

    MAX_CANVAS_W = 1000
    MAX_CANVAS_H = 560

    def __init__(self, master, video_path: str, info=None, initial=None):
        super().__init__(master)
        self.withdraw()
        self.result = None
        self._video_path = video_path
        self._photo = None
        self._scale = 1.0
        self._disp_w = 0
        self._disp_h = 0
        self._point = None          # (x, y)，原视频坐标
        self._frame_index = 0
        self._frame_job = None

        if core is None:
            self.destroy()
            raise RuntimeError("缺少分析核心 core.py")

        if not isinstance(info, dict) or not info:
            info = core.video_info(video_path)
        self._src_w = int(info.get("width") or 0)
        self._src_h = int(info.get("height") or 0)
        self._frames = max(1, int(info.get("frames") or 0))

        width = self._src_w or 1280
        height = self._src_h or 720
        screen_w = self.winfo_screenwidth()
        screen_h = self.winfo_screenheight()
        max_w = max(480, min(self.MAX_CANVAS_W, int(screen_w * 0.9)))
        max_h = max(320, min(self.MAX_CANVAS_H, int(screen_h * 0.68)))
        scale = min(max_w / float(width), max_h / float(height), 1.0)
        self._disp_w = max(1, int(round(width * scale)))
        self._disp_h = max(1, int(round(height * scale)))

        self.title("手动指定起始点 —— %s" % os.path.basename(video_path))
        self.transient(master)
        self.resizable(False, False)

        outer = ttk.Frame(self, padding=10)
        outer.pack(fill="both", expand=True)

        # ---- 帧选择条
        bar = ttk.Frame(outer)
        bar.pack(fill="x", pady=(0, 6))
        ttk.Label(bar, text="帧：").pack(side="left")
        self.var_frame = tk.DoubleVar(value=0.0)
        self.scale_frame = ttk.Scale(bar, from_=0.0, to=float(max(0, self._frames - 1)),
                                     length=300, variable=self.var_frame,
                                     command=self._on_frame_scale)
        self.scale_frame.pack(side="left", padx=(0, 8))
        self.var_frame_text = tk.StringVar(value="")
        ttk.Label(bar, textvariable=self.var_frame_text, width=18).pack(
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
        self.canvas.bind("<Button-1>", self._on_click)

        self.var_hint = tk.StringVar(
            value="把机器人位置点出来（这一帧就是跟踪起点）；可用顶部滑杆换到机器人清晰的一帧。")
        ttk.Label(outer, textvariable=self.var_hint, foreground="#333333",
                  wraplength=self._disp_w).pack(fill="x", pady=(8, 6))

        buttons = ttk.Frame(outer)
        buttons.pack()
        self.btn_ok = ttk.Button(buttons, text="确定", width=10, command=self._confirm)
        self.btn_cancel = ttk.Button(buttons, text="取消", width=10, command=self._cancel)
        for index, btn in enumerate((self.btn_ok, self.btn_cancel)):
            btn.grid(row=0, column=index, padx=6)

        self.bind("<Escape>", lambda _e: self._cancel())

        start_frame = 0
        start_point = None
        if isinstance(initial, dict):
            try:
                start_frame = int(initial.get("frame", 0))
            except (TypeError, ValueError):
                start_frame = 0
            try:
                start_point = (float(initial.get("cx")), float(initial.get("cy")))
            except (TypeError, ValueError):
                start_point = None
        start_frame = max(0, min(start_frame, self._frames - 1))
        if not self._load_frame(start_frame):
            self.destroy()
            raise RuntimeError("无法读取视频画面")
        if start_point is not None:
            self._point = start_point
            self._redraw_marker()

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
        # 换帧后坐标不再对应，清掉旧标记，避免把上一帧的点当成这一帧的
        self._point = None
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, anchor="nw", image=self._photo)
        self._update_frame_ui()
        self._redraw_marker()
        return True

    # -------------------------------------------------- 点选
    def _on_click(self, event):
        x = max(0.0, min(float(event.x), float(self._disp_w)))
        y = max(0.0, min(float(event.y), float(self._disp_h)))
        self._point = self._to_original(x, y)
        self._redraw_marker()
        try:
            self.var_hint.set("已标在第 %d 帧（x=%d, y=%d）；点“确定”保存，或在画面别处重点一下。"
                              % (self._frame_index + 1,
                                 int(round(self._point[0])), int(round(self._point[1]))))
        except tk.TclError:
            pass

    def _redraw_marker(self):
        self.canvas.delete("mark")
        if self._point is None:
            return
        x, y = self._to_display(self._point[0], self._point[1])
        try:
            # 十字准线（虚线贯穿画面）+ 圆点，位置一眼可见
            self.canvas.create_line(0, y, self._disp_w, y, fill="#ffdd55",
                                    dash=(6, 4), tags="mark")
            self.canvas.create_line(x, 0, x, self._disp_h, fill="#ffdd55",
                                    dash=(6, 4), tags="mark")
            self.canvas.create_oval(x - 7, y - 7, x + 7, y + 7, outline="#ff5252",
                                    width=2, tags="mark")
            self.canvas.create_line(x - 14, y, x + 14, y, fill="#ff5252", width=2,
                                    tags="mark")
            self.canvas.create_line(x, y - 14, x, y + 14, fill="#ff5252", width=2,
                                    tags="mark")
            self.canvas.create_text(x + 12, max(10.0, y - 12), anchor="w",
                                    text="起点", fill="#ff5252", tags="mark")
        except tk.TclError:
            pass

    # -------------------------------------------------- 按钮
    def _confirm(self):
        if self._point is None:
            messagebox.showwarning(
                "还未标点",
                "请先在画面上点一下机器人所在的位置，再点“确定”。", parent=self)
            return
        self.result = {
            "frame": int(self._frame_index),
            "cx": float(round(self._point[0], 2)),
            "cy": float(round(self._point[1], 2)),
        }
        self.destroy()

    def _cancel(self):
        self.result = None
        self.destroy()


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
        self._reflect_regions = []    # 反光区排除：[[[x,y],...], ...]，原视频坐标
        self._start_point = None      # 手动起始点：{"frame": k, "cx": x, "cy": y}
        self._video_size = (0, 0)     # 当前视频 (宽, 高)，保存模板 / 套用模板时缩放用

        self._setup_fonts()
        self._build_ui()
        self._refresh_history()
        self._refresh_templates()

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
        main.rowconfigure(5, weight=1)

        row = 0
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

        # ---- 3d. 手动框选机器人（可选；不框选则自动检测）
        ttk.Label(param_box, text="机器人框选：").grid(row=6, column=0, sticky="w",
                                                pady=(6, 0))
        self.var_robot_seed = tk.StringVar(value="未框选")
        ttk.Label(param_box, textvariable=self.var_robot_seed,
                  foreground="#b26a00").grid(row=6, column=1, sticky="w",
                                             padx=(0, 12), pady=(6, 0))
        self.btn_robot_seed = ttk.Button(param_box, text="框选机器人…", width=12,
                                         command=self._choose_robot_seed)
        self.btn_robot_seed.grid(row=6, column=2, columnspan=2, sticky="w", pady=(6, 0))
        self.btn_robot_seed_clear = ttk.Button(param_box, text="清除框选", width=10,
                                               state="disabled",
                                               command=self._clear_robot_seed)
        self.btn_robot_seed_clear.grid(row=6, column=4, sticky="w", pady=(6, 0))
        ttk.Label(param_box, text="小目标/反光强时用", style="Hint.TLabel").grid(
            row=6, column=5, sticky="w", pady=(6, 0))

        # ---- 3e. 反光区排除（可选；只影响“起点识别”，不影响已在跟踪的跟随）
        ttk.Label(param_box, text="反光区排除：").grid(row=7, column=0, sticky="w",
                                                pady=(6, 0))
        self.var_reflect_status = tk.StringVar(value="未标注")
        self.lbl_reflect = ttk.Label(param_box, textvariable=self.var_reflect_status,
                                     foreground="#b26a00")
        self.lbl_reflect.grid(row=7, column=1, sticky="w", padx=(0, 12), pady=(6, 0))
        self.btn_reflect_mark = ttk.Button(param_box, text="标注反光区…", width=12,
                                           command=self._open_reflect_dialog)
        self.btn_reflect_mark.grid(row=7, column=2, sticky="w", pady=(6, 0))
        self.btn_reflect_clear = ttk.Button(param_box, text="清除", width=8,
                                            state="disabled",
                                            command=self._clear_reflect_regions)
        self.btn_reflect_clear.grid(row=7, column=3, sticky="w", pady=(6, 0))
        self.var_reflect = tk.BooleanVar(value=False)
        self.chk_reflect = ttk.Checkbutton(
            param_box, text="启用反光区排除（可选）", variable=self.var_reflect)
        self.chk_reflect.grid(row=7, column=4, columnspan=2, sticky="w", pady=(6, 0))

        # ---- 3f. 手动指定起始点（可选；这一帧就是跟踪起点）
        ttk.Label(param_box, text="起始点：").grid(row=8, column=0, sticky="w",
                                              pady=(6, 0))
        self.var_start_point_status = tk.StringVar(value="未指定")
        self.lbl_start_point = ttk.Label(param_box,
                                         textvariable=self.var_start_point_status,
                                         foreground="#b26a00")
        self.lbl_start_point.grid(row=8, column=1, sticky="w", padx=(0, 12), pady=(6, 0))
        self.btn_start_point = ttk.Button(param_box, text="选择起始帧并标点…", width=16,
                                          command=self._choose_start_point)
        self.btn_start_point.grid(row=8, column=2, columnspan=2, sticky="w", pady=(6, 0))
        self.btn_start_point_clear = ttk.Button(param_box, text="清除", width=8,
                                                state="disabled",
                                                command=self._clear_start_point)
        self.btn_start_point_clear.grid(row=8, column=4, sticky="w", pady=(6, 0))
        self.var_manual_start = tk.BooleanVar(value=False)
        self.chk_manual_start = ttk.Checkbutton(
            param_box, text="手动指定起始点（可选）", variable=self.var_manual_start)
        self.chk_manual_start.grid(row=8, column=5, sticky="w", pady=(6, 0))

        ttk.Label(param_box, text="检测算法：").grid(row=9, column=0, sticky="w",
                                                pady=(6, 0))
        self.var_tracker = tk.StringVar(value=TRACKER_LABELS[0])
        self.combo_tracker = ttk.Combobox(param_box, textvariable=self.var_tracker,
                                          values=list(TRACKER_LABELS),
                                          state="readonly", width=26)
        self.combo_tracker.grid(row=9, column=1, columnspan=2, sticky="w",
                                padx=(0, 18), pady=(6, 0))
        ttk.Label(param_box,
                  text="原版=0.5.4；防瞬移=加位移限制；大目标=过滤小目标；智能外观=按框选外观跟踪",
                  style="Hint.TLabel").grid(row=9, column=3, columnspan=3, sticky="w",
                                            pady=(6, 0))

        self.var_predict = tk.BooleanVar(value=True)
        self.chk_predict = ttk.Checkbutton(
            param_box, text="缺帧预测补全（按之前速度外推，减少轨迹乱跳）",
            variable=self.var_predict)
        self.chk_predict.grid(row=10, column=0, columnspan=3, sticky="w", pady=(6, 0))
        ttk.Label(param_box,
                  text="机器人被水波/反光遮住时用预测位置连线；预测段不计入覆盖率。",
                  style="Hint.TLabel").grid(row=10, column=3, columnspan=3, sticky="w",
                                            pady=(6, 0))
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
        self._reset_reflect_regions()
        self._reset_start_point()
        self._update_video_info(path)
        self._set_status("已选择视频，请完成池面标定。")

    def _update_video_info(self, path: str):
        self._video_size = (0, 0)
        if core is None:
            self.var_video_info.set("缺少 core.py，无法读取视频信息。")
            return
        try:
            info = core.video_info(path)
            fps = float(info.get("fps") or 0.0)
            frames = int(info.get("frames") or 0)
            width = int(info.get("width") or 0)
            height = int(info.get("height") or 0)
            self._video_size = (width, height)
            duration = format_duration(frames / fps) if fps > 0 else "未知"
            self.var_video_info.set("分辨率 %d×%d　·　%.2f fps　·　共 %d 帧　·　时长 %s"
                                    % (width, height, fps, frames, duration))
        except Exception as exc:
            self.var_video_info.set("已选择视频（读取视频信息失败：%s）" % exc)

    def _current_video_size(self):
        """当前视频的 (宽, 高)；没有视频或读失败返回 (0, 0)。"""
        try:
            width, height = int(self._video_size[0]), int(self._video_size[1])
        except (TypeError, ValueError, IndexError):
            width = height = 0
        if width > 0 and height > 0:
            return width, height
        if self.video_path and os.path.isfile(self.video_path) and core is not None:
            try:
                info = core.video_info(self.video_path)
                width = int(info.get("width") or 0)
                height = int(info.get("height") or 0)
                if width > 0 and height > 0:
                    self._video_size = (width, height)
                    return width, height
            except Exception:
                pass
        return 0, 0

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
        size = self._current_video_size()
        target_size = size if (size[0] > 0 and size[1] > 0) else None
        try:
            calib = core.load_template(str(record.get("path")), target_size=target_size)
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
        # 模板来源分辨率与当前视频不同时，load_template 已按比例缩放标定点
        template_size = (int(record.get("frame_w") or 0), int(record.get("frame_h") or 0))
        scaled = (template_size[0] > 0 and template_size[1] > 0 and target_size is not None
                  and template_size != target_size)
        note = "，模板已按分辨率比例缩放（%d×%d → %d×%d）" % (
            template_size[0], template_size[1], target_size[0], target_size[1]) if scaled else ""
        self._set_status("已套用机位模板：%s（%s）%s；点“打开画面标定…”可查看/修改模板范围"
                         % (name, SHAPE_LABELS.get(shape, shape), note))
        self.var_template_hint.set("已套用：%s%s" % (
            name, "（按分辨率比例缩放）" if scaled else ""))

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
            width, height = self._current_video_size()
            path = core.save_template(self.templates_root, name, self._calib,
                                      source_video=self.video_path or "",
                                      width=width, height=height)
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

    # -------------------------------------------------- 反光区排除（可选）
    def _reset_reflect_regions(self):
        """换视频 / 手动清除时回到「未标注」，分析不再传 exclude_polygons。"""
        self._reflect_regions = []
        try:
            self.var_reflect_status.set("未标注")
            self.btn_reflect_clear.configure(state="disabled")
        except (tk.TclError, AttributeError):
            pass

    def _open_reflect_dialog(self):
        if self._analyzing:
            return
        if core is None:
            messagebox.showerror("无法标注", "缺少分析核心 core.py，程序不完整。")
            return
        if not self.video_path or not os.path.isfile(self.video_path):
            messagebox.showinfo("请先选择视频",
                                "请先在“1. 选择视频”里选择一个视频文件，"
                                "再标注反光区。")
            return
        try:
            frame = core.probe_frame(self.video_path)
        except Exception as exc:
            messagebox.showerror("读取画面失败", "无法读取视频首帧：\n%s" % exc)
            return
        try:
            dialog = ReflectMarkDialog(self.root, self.video_path, frame=frame,
                                       initial=self._reflect_regions)
        except Exception as exc:
            messagebox.showerror("打开反光区标注失败",
                                 "无法显示标注画面：\n%s" % exc)
            return
        self.root.wait_window(dialog)
        if dialog.result is None:      # 取消：保留原来的标注
            return
        self._reflect_regions = [list(poly) for poly in dialog.result]
        count = len(self._reflect_regions)
        if count:
            self.var_reflect_status.set("已标注 %d 块" % count)
            self.btn_reflect_clear.configure(state="normal")
            self._set_status("已标注 %d 块反光区；勾选“启用反光区排除”后分析时生效。"
                             % count)
        else:
            self.var_reflect_status.set("未标注")
            self.btn_reflect_clear.configure(state="disabled")
            self._set_status("反光区标注为空，分析按原方式识别起点。")

    def _clear_reflect_regions(self):
        if self._analyzing:
            return
        if not self._reflect_regions:
            return
        self._reset_reflect_regions()
        self._set_status("已清除反光区标注，恢复原识别方式。")

    def _analysis_exclude_polygons(self):
        """勾选且已标注时才返回多边形列表，否则返回 None（等于不传）。"""
        try:
            enabled = bool(self.var_reflect.get())
        except (tk.TclError, AttributeError):
            enabled = False
        if not enabled or not self._reflect_regions:
            return None
        polygons = []
        for poly in self._reflect_regions:
            try:
                points = [[float(p[0]), float(p[1])] for p in poly]
            except (TypeError, ValueError, IndexError):
                continue
            if len(points) >= 3:
                polygons.append(points)
        return polygons or None

    # -------------------------------------------------- 手动起始点（可选）
    def _reset_start_point(self):
        """换视频 / 手动清除时回到「未指定」，分析不再传 start_point。"""
        self._start_point = None
        try:
            self.var_start_point_status.set("未指定")
            self.btn_start_point_clear.configure(state="disabled")
        except (tk.TclError, AttributeError):
            pass

    def _choose_start_point(self):
        if self._analyzing:
            return
        if core is None:
            messagebox.showerror("无法标注", "缺少分析核心 core.py，程序不完整。")
            return
        if not self.video_path or not os.path.isfile(self.video_path):
            messagebox.showinfo("请先选择视频",
                                "请先在“1. 选择视频”里选择一个视频文件，"
                                "再标注起始点。")
            return
        try:
            info = core.video_info(self.video_path)
        except Exception as exc:
            messagebox.showerror("读取视频失败", "无法读取视频信息：\n%s" % exc)
            return
        try:
            dialog = StartPointDialog(self.root, self.video_path, info=info,
                                      initial=self._start_point)
        except Exception as exc:
            messagebox.showerror("打开起始点标注失败",
                                 "无法显示标注画面：\n%s" % exc)
            return
        self.root.wait_window(dialog)
        if dialog.result is None:      # 取消：保留原来的起始点
            return
        try:
            self._start_point = {
                "frame": int(dialog.result.get("frame", 0)),
                "cx": float(dialog.result.get("cx", 0.0)),
                "cy": float(dialog.result.get("cy", 0.0)),
            }
        except (TypeError, ValueError, AttributeError):
            messagebox.showerror("起始点无效", "起始点数据不完整，请重新标注。")
            return
        frame_index = self._start_point["frame"]
        self.var_start_point_status.set("已指定：第 %d 帧" % (frame_index + 1))
        self.btn_start_point_clear.configure(state="normal")
        if self.var_manual_start.get():
            self._set_status("已指定起始点（第 %d 帧），分析将从这一帧开始跟踪。" % (frame_index + 1))
        else:
            self._set_status("已指定起始点（第 %d 帧）；勾选“手动指定起始点（可选）”"
                             "后分析时才生效。" % (frame_index + 1))

    def _clear_start_point(self):
        if self._analyzing:
            return
        if self._start_point is None:
            return
        self._reset_start_point()
        self._set_status("已清除手动起始点，恢复自动识别起点。")

    def _analysis_start_point(self):
        """勾选且已指定时才返回 {"frame","cx","cy"}，否则返回 None（等于不传）。"""
        try:
            enabled = bool(self.var_manual_start.get())
        except (tk.TclError, AttributeError):
            enabled = False
        if not enabled or not self._start_point:
            return None
        try:
            frame_index = int(self._start_point.get("frame", 0))
            cx = float(self._start_point.get("cx", 0.0))
            cy = float(self._start_point.get("cy", 0.0))
        except (TypeError, ValueError, AttributeError):
            return None
        if frame_index < 0 or (cx <= 0 and cy <= 0):
            return None
        return {"frame": frame_index, "cx": cx, "cy": cy}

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
        exclude_polygons = self._analysis_exclude_polygons()
        start_point = self._analysis_start_point()
        if self.var_manual_start.get() and start_point is None:
            messagebox.showinfo(
                "请先标出起始点",
                "已勾选「手动指定起始点（可选）」，请先点「选择起始帧并标点…」"
                "在机器人清晰的画面帧上点出机器人位置。")
            return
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
                  predict, anti_jump, exclude_polygons, start_point),
            name="PoolCoverageAnalyze",
            daemon=True,
        )
        self._worker.start()

        self._poll_active = True
        self._schedule_poll()

    def _make_out_dir(self, video: str) -> str:
        os.makedirs(self.reports_root, exist_ok=True)
        stem = os.path.splitext(os.path.basename(video))[0]
        stem = re.sub(r'[\\/:*?"<>|\s]+', "_", stem).strip("._")[:40] or "video"
        stamp = time.strftime("%Y%m%d-%H%M%S")
        base = os.path.join(self.reports_root, "%s_%s" % (stamp, stem))
        out_dir = base
        index = 2
        while os.path.isdir(out_dir):
            out_dir = "%s_%d" % (base, index)
            index += 1
        os.makedirs(out_dir, exist_ok=True)
        return out_dir

    def _worker_run(self, video, calib, out_dir, target, sensitivity,
                    start_time, speed_factor, overlay_width, make_video, seed, tracker,
                    predict, anti_jump, exclude_polygons=None, start_point=None):
        """后台线程：只调用 core，不碰任何 Tk 控件，全部结果走 queue。"""
        try:
            kwargs = dict(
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
            # 反光区排除：仅在勾选且已标注时传，其它情况完全不出现这个参数
            if exclude_polygons:
                kwargs["exclude_polygons"] = exclude_polygons
            # 手动起始点：仅在勾选且已指定时传，其它情况完全不出现这个参数
            if start_point:
                kwargs["start_point"] = start_point
            result = core.analyze(video, calib, out_dir, **kwargs)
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
                       self.btn_robot_seed, self.btn_reflect_mark, self.chk_reflect,
                       self.btn_start_point, self.chk_manual_start):
            widget.configure(state=state)
        if analyzing or self._robot_seed is None:
            self.btn_robot_seed_clear.configure(state="disabled")
        else:
            self.btn_robot_seed_clear.configure(state="normal")
        if analyzing or not self._reflect_regions:
            self.btn_reflect_clear.configure(state="disabled")
        else:
            self.btn_reflect_clear.configure(state="normal")
        if analyzing or self._start_point is None:
            self.btn_start_point_clear.configure(state="disabled")
        else:
            self.btn_start_point_clear.configure(state="normal")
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
