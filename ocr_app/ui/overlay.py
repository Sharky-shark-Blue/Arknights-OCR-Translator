"""
透明悬浮字幕 v3 — 每区域独立气泡 + 主定位框。

架构
────
_Bubble        : 单区域翻译气泡，独立透明 Toplevel，可自由拖拽 / 缩放
OverlayWindow  : 主定位框（对齐模拟器用），管理所有 _Bubble 实例

使用步骤
1. 把带紫色虚线边框的主框拖到模拟器画面上方，使边框与画面吻合
2. 右键菜单 → 锁定，进入鼠标穿透模式
3. 每个识别区域生成独立翻译气泡，可分别拖拽 / 缩放
4. 右键菜单 → 气泡归位，可将所有气泡重置到原始位置
"""
import ctypes
import tkinter as tk

_GWL_EXSTYLE       = -20
_WS_EX_LAYERED     = 0x00080000
_WS_EX_TRANSPARENT = 0x00000020
_TRANS_KEY         = '#010101'   # Windows 渲染为透明

_CLR_TEXT        = '#ffd700'    # 金色正文
_CLR_SHADOW      = '#000000'    # 阴影
_CLR_BOX         = '#000000'    # 半透明底（stipple 模拟）
_CLR_ACCENT      = '#8fa0b9'    # 冷灰蓝边框 / 句柄
_CLR_HINT        = '#a7b1c4'
_CLR_PLACEHOLDER = '#aaaaaa'    # 识别中... 灰色


def _hwnd(win):
    win.update_idletasks()
    return ctypes.windll.user32.GetAncestor(win.winfo_id(), 2)


def _hwnd_set_layered(win):
    """强制添加 WS_EX_LAYERED，overrideredirect 窗口透明必须手动设置。"""
    h = _hwnd(win)
    s = ctypes.windll.user32.GetWindowLongW(h, _GWL_EXSTYLE)
    ctypes.windll.user32.SetWindowLongW(h, _GWL_EXSTYLE, s | _WS_EX_LAYERED)


def enable_clickthrough(win):
    h = _hwnd(win)
    s = ctypes.windll.user32.GetWindowLongW(h, _GWL_EXSTYLE)
    ctypes.windll.user32.SetWindowLongW(h, _GWL_EXSTYLE,
                                        s | _WS_EX_LAYERED | _WS_EX_TRANSPARENT)


def disable_clickthrough(win):
    h = _hwnd(win)
    s = ctypes.windll.user32.GetWindowLongW(h, _GWL_EXSTYLE)
    ctypes.windll.user32.SetWindowLongW(h, _GWL_EXSTYLE,
                                        s & ~_WS_EX_TRANSPARENT)


# ════════════════════════════════════════════════════════════════════════════
#  单区域翻译气泡
# ════════════════════════════════════════════════════════════════════════════
class _Bubble:
    """独立透明气泡：可拖拽、右下角缩放、文字随宽度自适应字号。"""
    _MIN_W = 120
    _MIN_H = 28
    _RSZ   = 14   # 右下角缩放句柄尺寸

    def __init__(self, root: tk.Tk, x: int, y: int, w: int, h: int,
                 on_right_click=None):
        self._text     = ''
        self._sx = self._sy = 0
        self._rw = self._rh = 0
        self._last_w   = 0
        self._last_h   = 0
        self._resizing = False
        self._rcb      = on_right_click

        self.win = tk.Toplevel(root)
        self.win.wm_overrideredirect(True)
        self.win.wm_attributes('-topmost', True)
        self.win.wm_attributes('-alpha', 0.93)
        self.win.configure(bg=_TRANS_KEY)
        self.win.geometry(
            f'{max(w, self._MIN_W)}x{max(h, self._MIN_H)}+{x}+{y}')

        # ── 必须手动加 WS_EX_LAYERED，overrideredirect 下 tkinter 不自动加 ──
        self.win.update_idletasks()
        _hwnd_set_layered(self.win)
        # 现在再设 transparentcolor 才真正生效
        self.win.wm_attributes('-transparentcolor', _TRANS_KEY)

        self.canvas = tk.Canvas(self.win, bg=_TRANS_KEY, highlightthickness=0)
        self.canvas.pack(fill=tk.BOTH, expand=True)

        # 缩放句柄 tag='rsz'
        self._handle = self.canvas.create_rectangle(
            0, 0, self._RSZ, self._RSZ,
            fill=_CLR_ACCENT, outline='', tags='rsz')

        # 句柄 tag 绑定：return 'break' 阻止事件冒泡到 canvas 级绑定
        self.canvas.tag_bind('rsz', '<ButtonPress-1>',
                             lambda e: (self._rsz_start(e), 'break')[-1])
        self.canvas.tag_bind('rsz', '<B1-Motion>',
                             lambda e: (self._rsz_drag(e), 'break')[-1])
        self.canvas.tag_bind('rsz', '<ButtonRelease-1>',
                             lambda e: setattr(self, '_resizing', False) or 'break')

        # canvas 级拖动：如果 _resizing 则忽略
        self.canvas.bind('<ButtonPress-1>',   self._drag_start)
        self.canvas.bind('<B1-Motion>',       self._drag_move)
        self.canvas.bind('<ButtonRelease-1>',
                         lambda e: setattr(self, '_resizing', False))
        self.canvas.bind('<Button-3>',
                         lambda e: self._rcb(e) if self._rcb else None)

        self.win.bind('<Configure>', lambda e: self._on_configure())

    # ── 配置变化（大小 or 位置）──────────────────────────────────────────────
    def _on_configure(self):
        w = self.win.winfo_width()
        h = self.win.winfo_height()
        # 仅尺寸真正改变时才重绘，避免拖动时每帧都重绘
        if w == self._last_w and h == self._last_h:
            return
        self._last_w = w
        self._last_h = h
        self._redraw()

    # ── 文字 ──────────────────────────────────────────────────────────────────
    def set_text(self, text: str) -> None:
        if self._text == text:
            return
        self._text    = text
        self._last_w  = 0   # 强制下次 _on_configure 重绘
        self._last_h  = 0
        self._redraw()

    def _redraw(self) -> None:
        w = self.win.winfo_width()
        h = self.win.winfo_height()
        if w < 2 or h < 2:
            return

        self.canvas.delete('t')
        # 句柄始终在右下角
        self.canvas.coords(self._handle,
                           w - self._RSZ - 1, h - self._RSZ - 1,
                           w - 1, h - 1)
        self.canvas.tag_raise('rsz')

        text = self._text
        if not text:
            return

        clr = _CLR_PLACEHOLDER if text == '识别中...' else _CLR_TEXT

        font_size = max(9, min(26, round(w / 13)))
        font = ('Microsoft YaHei', font_size, 'bold')
        PAD  = max(4, font_size // 3)
        wrap = max(40, w - PAD * 2 - self._RSZ)

        # 1. 绘文字（先画，后测 bbox）
        tid = self.canvas.create_text(
            PAD, PAD, text=text, anchor=tk.NW,
            fill=clr, font=font, width=wrap, tags='t')

        bbox = self.canvas.bbox(tid)
        if not bbox:
            return
        bx1, by1, bx2, by2 = bbox

        # 2. 若文字撑出高度，撑高窗口（只向下扩，不改 x/y）
        need_h = by2 + PAD + self._RSZ + 2
        if need_h > h:
            self._last_h = need_h          # 防止 _on_configure 循环
            self.win.geometry(
                f'{w}x{need_h}+{self.win.winfo_x()}+{self.win.winfo_y()}')
            h = need_h

        # 3. 半透明黑底（stipple gray50：50% 像素为黑，其余为透明键色）
        bgid = self.canvas.create_rectangle(
            bx1 - PAD, by1 - PAD, bx2 + PAD, by2 + PAD,
            fill=_CLR_BOX, stipple='gray50', outline='', tags='t')

        # 4. 阴影（偏移 1px）
        shid = self.canvas.create_text(
            PAD + 1, PAD + 1, text=text, anchor=tk.NW,
            fill=_CLR_SHADOW, font=font, width=wrap, tags='t')

        # 层次：背景 → 阴影 → 正文 → 句柄
        self.canvas.tag_lower(bgid, tid)
        self.canvas.tag_lower(shid, tid)
        self.canvas.tag_raise(tid)
        self.canvas.tag_raise('rsz')

    # ── 拖动 ──────────────────────────────────────────────────────────────────
    def _drag_start(self, e):
        if self._resizing:
            return
        self._sx, self._sy = e.x_root, e.y_root

    def _drag_move(self, e):
        if self._resizing:
            return
        x = self.win.winfo_x() + e.x_root - self._sx
        y = self.win.winfo_y() + e.y_root - self._sy
        self.win.geometry(f'+{x}+{y}')
        self._sx, self._sy = e.x_root, e.y_root

    # ── 缩放 ──────────────────────────────────────────────────────────────────
    def _rsz_start(self, e):
        self._resizing     = True
        self._sx, self._sy = e.x_root, e.y_root
        self._rw = self.win.winfo_width()
        self._rh = self.win.winfo_height()

    def _rsz_drag(self, e):
        nw = max(self._MIN_W, self._rw + e.x_root - self._sx)
        nh = max(self._MIN_H, self._rh + e.y_root - self._sy)
        self._last_w = self._last_h = 0   # 允许 _on_configure 重绘
        self.win.geometry(f'{nw}x{nh}')

    def destroy(self):
        try:
            self.win.destroy()
        except Exception:
            pass

    def set_clickthrough(self, enabled: bool):
        if enabled:
            enable_clickthrough(self.win)
        else:
            disable_clickthrough(self.win)


# ════════════════════════════════════════════════════════════════════════════
#  主定位框 + 气泡管理器
# ════════════════════════════════════════════════════════════════════════════
class OverlayWindow:
    """透明定位框：对齐模拟器画面，管理各区域独立气泡。"""

    def __init__(self, root: tk.Tk):
        self.root   = root
        self.locked = False
        self._bubbles: dict[int, _Bubble] = {}
        self._sx_m = self._sy_m = 0

        # ── 主定位框（仅边框，全透明内部）───────────────────────────────────
        self.win = tk.Toplevel(root)
        self.win.title('__overlay__')
        self.win.wm_overrideredirect(True)
        self.win.wm_attributes('-topmost', True)
        self.win.wm_attributes('-alpha', 0.85)
        self.win.geometry('480x320+200+200')
        self.win.configure(bg=_TRANS_KEY)

        # 主框也需要手动设置 WS_EX_LAYERED
        self.win.update_idletasks()
        _hwnd_set_layered(self.win)
        self.win.wm_attributes('-transparentcolor', _TRANS_KEY)

        self.canvas = tk.Canvas(self.win, bg=_TRANS_KEY, highlightthickness=0)
        self.canvas.pack(fill=tk.BOTH, expand=True)

        self._border = self.canvas.create_rectangle(
            2, 2, 478, 318, outline=_CLR_ACCENT, width=2, dash=(6, 3))
        self._hint = self.canvas.create_text(
            240, 14,
            text='拖动对齐模拟器  |  右下角缩放  |  右键菜单',
            fill=_CLR_HINT, font=('Microsoft YaHei', 9))
        self._handle = self.canvas.create_rectangle(
            0, 0, 14, 14, fill=_CLR_ACCENT, outline='')

        self.canvas.tag_bind(self._handle, '<ButtonPress-1>', self._rsz_start)
        self.canvas.tag_bind(self._handle, '<B1-Motion>',     self._rsz_drag)
        self.canvas.bind('<ButtonPress-1>', self._drag_start)
        self.canvas.bind('<B1-Motion>',     self._drag_move)
        self.win.bind('<Configure>',        lambda e: self._reposition_ui())

        self._menu = tk.Menu(root, tearoff=0)
        self._menu.add_command(label='🔒 锁定（鼠标穿透）', command=self.lock)
        self._menu.add_command(label='🔓 解锁（调整位置）', command=self.unlock)
        self._menu.add_separator()
        self._menu.add_command(label='↺  气泡归位',         command=self.clear)
        self._menu.add_separator()
        self._menu.add_command(label='隐藏悬浮窗',           command=self.win.withdraw)
        self.canvas.bind('<Button-3>',
                         lambda e: self._menu.tk_popup(e.x_root, e.y_root))

        self._reposition_ui()
        # 默认隐藏定位框，避免启动时出现“初始紫框”
        self.win.withdraw()

    # ── 主框布局 ──────────────────────────────────────────────────────────────
    def _reposition_ui(self):
        w = self.win.winfo_width()
        h = self.win.winfo_height()
        if w < 2 or h < 2:
            return
        self.canvas.coords(self._border, 2, 2, w - 2, h - 2)
        self.canvas.coords(self._hint,   w // 2, 14)
        self.canvas.coords(self._handle, w - 15, h - 15, w - 2, h - 2)

    def _drag_start(self, e):
        self._sx_m, self._sy_m = e.x_root, e.y_root

    def _drag_move(self, e):
        x = self.win.winfo_x() + e.x_root - self._sx_m
        y = self.win.winfo_y() + e.y_root - self._sy_m
        self.win.geometry(f'+{x}+{y}')
        self._sx_m, self._sy_m = e.x_root, e.y_root

    def _rsz_start(self, e):
        self._sx_m, self._sy_m = e.x_root, e.y_root
        self._rw = self.win.winfo_width()
        self._rh = self.win.winfo_height()

    def _rsz_drag(self, e):
        nw = max(200, self._rw + e.x_root - self._sx_m)
        nh = max(100, self._rh + e.y_root - self._sy_m)
        self.win.geometry(f'{nw}x{nh}')

    # ── 锁定 / 解锁 ──────────────────────────────────────────────────────────
    def lock(self):
        self.locked = True
        for item in (self._border, self._hint, self._handle):
            self.canvas.itemconfigure(item, state='hidden')
        enable_clickthrough(self.win)
        for b in self._bubbles.values():
            b.set_clickthrough(True)

    def unlock(self):
        self.locked = False
        for item in (self._border, self._hint, self._handle):
            self.canvas.itemconfigure(item, state='normal')
        disable_clickthrough(self.win)
        for b in self._bubbles.values():
            b.set_clickthrough(False)

    # ── 公共接口 ──────────────────────────────────────────────────────────────
    def show(self):
        self.win.deiconify()
        self.win.lift()
        for b in self._bubbles.values():
            b.win.deiconify()
            b.win.lift()

    def clear(self):
        """销毁所有气泡（清除区域 / 气泡归位 时调用）。"""
        for b in self._bubbles.values():
            b.destroy()
        self._bubbles.clear()

    def _bubble_rcb(self, e):
        self._menu.tk_popup(e.x_root, e.y_root)

    def update_texts(self, items: list, img_w: int, img_h: int):
        """
        创建 / 更新 / 销毁气泡。

        items : [(ox1, oy1, ox2, display_text), ...]  — 原图坐标系
        img_w / img_h : 截图尺寸（用于计算初始位置）

        规则
        ─ 新区域索引 → 在主框比例位置创建气泡（仅首次）
        ─ 已有气泡   → 只更新文字，保留用户拖拽后的位置和大小
        ─ 多余气泡   → 销毁
        """
        new_count = len(items)

        # 销毁多余气泡
        for k in list(self._bubbles):
            if k >= new_count:
                self._bubbles[k].destroy()
                del self._bubbles[k]

        if not items:
            return

        mx = self.win.winfo_x()
        my = self.win.winfo_y()
        mw = max(1, self.win.winfo_width())
        mh = max(1, self.win.winfo_height())
        sx = mw / max(1, img_w)
        sy = mh / max(1, img_h)

        for i, (ox1, oy1, ox2, text) in enumerate(items):
            if i not in self._bubbles:
                # 首次：按比例定位到主框对应区域
                bx = mx + round(ox1 * sx)
                by = my + round(oy1 * sy)
                bw = max(_Bubble._MIN_W, round((ox2 - ox1) * sx))
                b  = _Bubble(self.root, bx, by, bw, _Bubble._MIN_H,
                             on_right_click=self._bubble_rcb)
                if self.locked:
                    b.set_clickthrough(True)
                self._bubbles[i] = b

            self._bubbles[i].set_text(text)


# ── Windows 穿透 API ──────────────────────────────────────────────────────────
_GWL_EXSTYLE       = -20
_WS_EX_LAYERED     = 0x00080000
_WS_EX_TRANSPARENT = 0x00000020
_TRANS_KEY         = '#010101'   # 此颜色渲染为透明


