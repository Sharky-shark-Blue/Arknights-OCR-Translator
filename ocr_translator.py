"""
模拟器日文OCR翻译器 — 实时悬浮字幕
依赖: pip install Pillow pytesseract
需要: Tesseract-OCR + jpn 语言包
"""
import tkinter as tk
from tkinter import ttk, messagebox, simpledialog
import subprocess
import json
import os
import ctypes
import threading
import queue
from PIL import Image, ImageTk
import pytesseract

KB_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kb.json")

# ── Windows 穿透 API ──────────────────────────────────────────────────────────
_GWL_EXSTYLE      = -20
_WS_EX_LAYERED    = 0x00080000
_WS_EX_TRANSPARENT = 0x00000020

def _hwnd(win):
    win.update_idletasks()
    return ctypes.windll.user32.GetAncestor(win.winfo_id(), 2)

def enable_clickthrough(win):
    h = _hwnd(win)
    s = ctypes.windll.user32.GetWindowLongW(h, _GWL_EXSTYLE)
    ctypes.windll.user32.SetWindowLongW(h, _GWL_EXSTYLE, s | _WS_EX_LAYERED | _WS_EX_TRANSPARENT)

def disable_clickthrough(win):
    h = _hwnd(win)
    s = ctypes.windll.user32.GetWindowLongW(h, _GWL_EXSTYLE)
    ctypes.windll.user32.SetWindowLongW(h, _GWL_EXSTYLE, s & ~_WS_EX_TRANSPARENT)


# ── 知识库 ────────────────────────────────────────────────────────────────────
class KnowledgeBase:
    def __init__(self):
        self.data = {}
        self._versioned = False  # 文件是否为版本化 schema
        self._load()

    def _load(self):
        if not os.path.exists(KB_FILE):
            return
        try:
            with open(KB_FILE, 'r', encoding='utf-8') as f:
                raw = json.load(f)
        except Exception:
            return
        if isinstance(raw, dict) and '__version__' in raw:
            self._versioned = True
            for jp, entry in raw.get('entries', {}).items():
                t = entry.get('t', '') if isinstance(entry, dict) else str(entry)
                self.data[jp.strip()] = t
        else:
            self.data = raw

    def save(self):
        if self._versioned:
            # 保留版本化结构，只更新 t 字段，不破坏 h1/h2 等元数据
            try:
                with open(KB_FILE, 'r', encoding='utf-8') as f:
                    existing = json.load(f)
                entries = dict(existing.get('entries', {}))
            except Exception:
                entries = {}
            for jp, zh in self.data.items():
                jp = jp.strip()
                if jp in entries and isinstance(entries[jp], dict):
                    entries[jp]['t'] = zh.strip()
                else:
                    entries[jp] = {'t': zh.strip(), 'h1': [], 'h2': None}
            tmp = KB_FILE + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump({'__version__': 2, 'entries': entries}, f, ensure_ascii=False, indent=2)
            os.replace(tmp, KB_FILE)
        else:
            with open(KB_FILE, 'w', encoding='utf-8') as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)

    def lookup(self, text):
        val = self.data.get(text.strip())
        return val if val else None

    def add(self, japanese, chinese=''):
        self.data[japanese.strip()] = chinese.strip()
        self.save()

    def delete(self, japanese):
        self.data.pop(japanese.strip(), None)
        self.save()


# ── ADB ───────────────────────────────────────────────────────────────────────
class ADBHelper:
    @staticmethod
    def get_devices():
        try:
            r = subprocess.run(['adb', 'devices'], capture_output=True, text=True, timeout=5)
            return [l.split('\t')[0] for l in r.stdout.strip().split('\n')[1:] if '\tdevice' in l]
        except Exception:
            return []

    @staticmethod
    def screenshot(device_id=None):
        import tempfile
        prefix = ['-s', device_id] if device_id else []
        # 先截图保存到设备，再 pull 到本地临时文件
        # 避免 Windows 管道将 \n→\r\n 导致 PNG 损坏
        r1 = subprocess.run(
            ['adb'] + prefix + ['shell', 'screencap', '-p', '/sdcard/_ocr_cap.png'],
            capture_output=True, timeout=15,
        )
        if r1.returncode != 0:
            raise RuntimeError(r1.stderr.decode(errors='ignore') or '截图失败')

        with tempfile.NamedTemporaryFile(suffix='.png', delete=False) as tf:
            tmp = tf.name
        try:
            r2 = subprocess.run(
                ['adb'] + prefix + ['pull', '/sdcard/_ocr_cap.png', tmp],
                capture_output=True, timeout=15,
            )
            if r2.returncode != 0:
                raise RuntimeError(r2.stderr.decode(errors='ignore') or 'pull失败')
            return Image.open(tmp).copy()
        finally:
            os.unlink(tmp)


# ── 透明悬浮字幕窗口 ──────────────────────────────────────────────────────────
_TRANS_KEY = '#010101'   # 此颜色渲染为透明

class OverlayWindow:
    def __init__(self, root):
        self.root   = root
        self.locked = False
        self._labels = []
        self._sx = self._sy = 0
        self._iw = self._ih = 1   # 最近一次截图尺寸，用于比例换算

        self.win = tk.Toplevel(root)
        self.win.title('__overlay__')
        self.win.wm_overrideredirect(True)
        self.win.wm_attributes('-topmost', True)
        self.win.wm_attributes('-transparentcolor', _TRANS_KEY)
        self.win.geometry('480x320+200+200')
        self.win.configure(bg=_TRANS_KEY)

        self.canvas = tk.Canvas(self.win, bg=_TRANS_KEY, highlightthickness=0)
        self.canvas.pack(fill=tk.BOTH, expand=True)

        # 边框 + 提示（未锁定时可见）
        self._border = self.canvas.create_rectangle(
            2, 2, 478, 318, outline='#7c3aed', width=2, dash=(6, 3))
        self._hint = self.canvas.create_text(
            240, 16, text='拖动调整 | 右键菜单 | 对齐模拟器后锁定',
            fill='#a78bfa', font=('Microsoft YaHei', 9))
        self._handle = self.canvas.create_rectangle(
            0, 0, 14, 14, fill='#7c3aed', outline='')

        # 右下角拖拽缩放句柄
        self.canvas.tag_bind(self._handle, '<ButtonPress-1>',   self._rsz_start)
        self.canvas.tag_bind(self._handle, '<B1-Motion>',        self._rsz_drag)
        self.win.bind('<Configure>', lambda e: self._reposition_ui())

        # 拖动窗口
        self.win.bind('<ButtonPress-1>',   self._drag_start)
        self.win.bind('<B1-Motion>',        self._drag_move)

        # 右键菜单
        self._menu = tk.Menu(root, tearoff=0)
        self._menu.add_command(label='🔒 锁定（鼠标穿透）', command=self.lock)
        self._menu.add_command(label='🔓 解锁（调整位置）', command=self.unlock)
        self._menu.add_separator()
        self._menu.add_command(label='隐藏悬浮窗', command=self.win.withdraw)
        self.win.bind('<Button-3>', lambda e: self._menu.tk_popup(e.x_root, e.y_root))

        self._reposition_ui()

    def _reposition_ui(self):
        w = self.win.winfo_width()
        h = self.win.winfo_height()
        self.canvas.coords(self._border, 2, 2, w - 2, h - 2)
        self.canvas.coords(self._hint, w // 2, 16)
        self.canvas.coords(self._handle, w - 15, h - 15, w - 2, h - 2)

    def _drag_start(self, e):
        self._sx, self._sy = e.x_root, e.y_root

    def _drag_move(self, e):
        x = self.win.winfo_x() + e.x_root - self._sx
        y = self.win.winfo_y() + e.y_root - self._sy
        self.win.geometry(f'+{x}+{y}')
        self._sx, self._sy = e.x_root, e.y_root

    def _rsz_start(self, e):
        self._sx, self._sy = e.x_root, e.y_root
        self._rw = self.win.winfo_width()
        self._rh = self.win.winfo_height()

    def _rsz_drag(self, e):
        nw = max(200, self._rw + e.x_root - self._sx)
        nh = max(120, self._rh + e.y_root - self._sy)
        self.win.geometry(f'{nw}x{nh}')

    def lock(self):
        self.locked = True
        for item in (self._border, self._hint, self._handle):
            self.canvas.itemconfigure(item, state='hidden')
        enable_clickthrough(self.win)

    def unlock(self):
        self.locked = False
        for item in (self._border, self._hint, self._handle):
            self.canvas.itemconfigure(item, state='normal')
        disable_clickthrough(self.win)

    def show(self):
        self.win.deiconify()
        self.win.lift()

    def update_texts(self, items, img_w, img_h):
        """
        items: [(ox1, oy1, ox2, text), ...]  — 原图坐标
        悬浮窗按比例定位文字标签
        """
        for lbl in self._labels:
            lbl.destroy()
        self._labels.clear()

        ow = max(1, self.win.winfo_width())
        oh = max(1, self.win.winfo_height())

        for ox1, oy1, ox2, text in items:
            px  = int(ox1 / img_w * ow)
            py  = int(oy1 / img_h * oh)
            pw  = max(60, int((ox2 - ox1) / img_w * ow))
            lbl = tk.Label(
                self.win, text=text,
                bg='#1a0033', fg='#ffd700',
                font=('Microsoft YaHei', 11, 'bold'),
                wraplength=pw, justify=tk.LEFT,
                padx=5, pady=3, relief=tk.FLAT,
            )
            lbl.place(x=px, y=py)
            self._labels.append(lbl)


# ── 主控制台 ──────────────────────────────────────────────────────────────────
class App:
    _BG   = '#0f0f1a'
    _CARD = '#1a1a2e'
    _ACC  = '#00d4ff'
    _PRP  = '#7c3aed'

    def __init__(self, root):
        self.root    = root
        self.root.title('模拟器日文OCR翻译')
        self.root.configure(bg=self._BG)
        self.root.geometry('980x720')

        self.kb      = KnowledgeBase()
        self.overlay = OverlayWindow(root)

        self.screenshot_img = None
        self.tk_image       = None
        self.scale          = 1.0
        self.regions        = []   # [(ox1,oy1,ox2,oy2)]
        self.region_rects   = []   # canvas item ids
        self.canvas_overlays = []  # canvas item ids（翻译条）
        self.drawing        = False
        self.drag_rect      = None
        self.sx = self.sy   = 0

        self.running   = False
        self._q        = queue.Queue()

        self._build_ui()
        self._poll()

    # ── 构建 UI ──────────────────────────────────────────────────────────────
    def _build_ui(self):
        # 顶部标题栏
        hdr = tk.Frame(self.root, bg='#0a0a14', pady=8)
        hdr.pack(fill=tk.X)
        tk.Label(hdr, text='🎮  模拟器日文OCR翻译', bg='#0a0a14',
                 fg=self._ACC, font=('Microsoft YaHei', 13, 'bold')).pack(side=tk.LEFT, padx=14)
        self._kb_lbl = tk.Label(hdr, text=self._kb_text(), bg='#0a0a14',
                                fg='#444', font=('', 9))
        self._kb_lbl.pack(side=tk.RIGHT, padx=14)

        # 主体
        body = tk.Frame(self.root, bg=self._BG)
        body.pack(fill=tk.BOTH, expand=True)

        # ── 左侧面板 ──
        left = tk.Frame(body, bg=self._BG, width=230)
        left.pack(side=tk.LEFT, fill=tk.Y, padx=(8, 4), pady=8)
        left.pack_propagate(False)

        self._section(left, 'ADB 设备')
        row = tk.Frame(left, bg=self._BG); row.pack(fill=tk.X, pady=2)
        self.device_var   = tk.StringVar()
        self.device_combo = ttk.Combobox(row, textvariable=self.device_var, width=15)
        self.device_combo.pack(side=tk.LEFT, padx=2)
        self._btn(row, '刷新', self.refresh_devices).pack(side=tk.LEFT)
        self._btn(left, '手动输入设备ID', self.manual_device, '#252540').pack(fill=tk.X, pady=2)

        self._section(left, '截图 & 区域')
        self._btn(left, '📷  截图', self.capture, '#1b4332').pack(fill=tk.X, pady=2)
        self._btn(left, '🗑  清除区域', self.clear_regions, '#252525').pack(fill=tk.X, pady=2)
        self._btn(left, '🔍  单次识别', self.ocr_once, '#1a3a5c').pack(fill=tk.X, pady=2)

        self._section(left, '实时模式')
        irow = tk.Frame(left, bg=self._BG); irow.pack(fill=tk.X, pady=2)
        tk.Label(irow, text='间隔(秒):', bg=self._BG, fg='#666',
                 font=('', 9)).pack(side=tk.LEFT)
        self.interval_var = tk.StringVar(value='3')
        tk.Entry(irow, textvariable=self.interval_var, width=4,
                 bg='#1e1e30', fg='white', insertbackground='white',
                 relief=tk.FLAT).pack(side=tk.LEFT, padx=4)

        self.rt_btn = self._btn(left, '▶  开始实时', self.toggle_rt, self._PRP)
        self.rt_btn.pack(fill=tk.X, pady=4)

        self._section(left, '悬浮窗')
        self._btn(left, '👁  显示悬浮窗',      self.overlay.show,    '#252540').pack(fill=tk.X, pady=1)
        self._btn(left, '🔒  锁定（鼠标穿透）', self.overlay.lock,    '#252540').pack(fill=tk.X, pady=1)
        self._btn(left, '🔓  解锁（调整位置）', self.overlay.unlock,  '#252540').pack(fill=tk.X, pady=1)

        self._section(left, '知识库')
        self._btn(left, '📖  查看 / 编辑', self.show_kb, '#252540').pack(fill=tk.X, pady=2)

        # ── 右侧画布 ──
        right = tk.Frame(body, bg=self._CARD)
        right.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(4, 8), pady=8)

        tk.Label(right, text='截图预览  (拖拽框选区域)',
                 bg=self._CARD, fg='#334', font=('', 9)).pack(anchor=tk.W, padx=6, pady=(4, 0))

        cf = tk.Frame(right, bg=self._CARD)
        cf.pack(fill=tk.BOTH, expand=True, padx=4, pady=4)
        self.canvas = tk.Canvas(cf, bg='#111', cursor='crosshair', highlightthickness=0)
        sbv = ttk.Scrollbar(cf, orient=tk.VERTICAL,   command=self.canvas.yview)
        sbh = ttk.Scrollbar(cf, orient=tk.HORIZONTAL, command=self.canvas.xview)
        self.canvas.config(yscrollcommand=sbv.set, xscrollcommand=sbh.set)
        sbv.pack(side=tk.RIGHT,  fill=tk.Y)
        sbh.pack(side=tk.BOTTOM, fill=tk.X)
        self.canvas.pack(fill=tk.BOTH, expand=True)
        self.canvas.bind('<ButtonPress-1>',   self._on_press)
        self.canvas.bind('<B1-Motion>',        self._on_drag)
        self.canvas.bind('<ButtonRelease-1>',  self._on_release)

        # 状态栏
        self.status_var = tk.StringVar(value='就绪')
        tk.Label(self.root, textvariable=self.status_var,
                 bg='#0a0a14', fg='#445', anchor=tk.W,
                 font=('', 9), pady=3).pack(fill=tk.X, side=tk.BOTTOM)

        self.refresh_devices()

    def _section(self, parent, title):
        f = tk.Frame(parent, bg=self._BG)
        f.pack(fill=tk.X, pady=(12, 2))
        tk.Label(f, text=title.upper(), bg=self._BG,
                 fg=self._ACC, font=('', 8, 'bold')).pack(side=tk.LEFT)
        tk.Frame(f, bg='#1e2a3a', height=1).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=4)

    def _btn(self, parent, text, cmd, color='#1e1e30'):
        return tk.Button(parent, text=text, command=cmd,
                         bg=color, fg='white', activebackground=color,
                         relief=tk.FLAT, bd=0, padx=8, pady=6,
                         font=('Microsoft YaHei', 9), cursor='hand2')

    def _kb_text(self):
        return f'知识库  {len(self.kb.data)} 条'

    # ── ADB ──────────────────────────────────────────────────────────────────
    def refresh_devices(self):
        devs = ADBHelper.get_devices()
        self.device_combo['values'] = devs
        if devs:
            self.device_var.set(devs[0])
            self.status_var.set(f'检测到 {len(devs)} 个设备: {", ".join(devs)}')
        else:
            self.device_var.set('')
            self.status_var.set('未检测到ADB设备')

    def manual_device(self):
        val = simpledialog.askstring('手动输入设备ID',
                                     '示例: emulator-5554  /  192.168.x.x:5555')
        if val and val.strip():
            self.device_var.set(val.strip())

    def capture(self):
        self.status_var.set('截图中...')
        self.root.update()
        try:
            img = ADBHelper.screenshot(self.device_var.get().strip() or None)
        except Exception as e:
            messagebox.showerror('截图失败', str(e))
            self.status_var.set('截图失败')
            return
        self.screenshot_img = img
        self.clear_regions()
        self._show_image(img)
        self.status_var.set('截图完成 — 拖拽框选区域，完成后点「单次识别」或「开始实时」')

    # ── 画布 ─────────────────────────────────────────────────────────────────
    def _show_image(self, img):
        self.root.update_idletasks()
        cw = self.canvas.winfo_width()  or 700
        ch = self.canvas.winfo_height() or 550
        iw, ih = img.size
        self.scale = min(cw / iw, ch / ih, 1.0)
        nw, nh = int(iw * self.scale), int(ih * self.scale)
        self.tk_image = ImageTk.PhotoImage(img.resize((nw, nh), Image.LANCZOS))
        self.canvas.delete('all')
        self.canvas.create_image(0, 0, anchor=tk.NW, image=self.tk_image)
        self.canvas.config(scrollregion=(0, 0, nw, nh))
        self._redraw_regions()

    def _redraw_regions(self):
        for rid in self.region_rects:
            self.canvas.delete(rid)
        self.region_rects.clear()
        for i, (ox1, oy1, ox2, oy2) in enumerate(self.regions):
            cx1, cy1 = int(ox1 * self.scale), int(oy1 * self.scale)
            cx2, cy2 = int(ox2 * self.scale), int(oy2 * self.scale)
            r = self.canvas.create_rectangle(cx1, cy1, cx2, cy2,
                                             outline=self._ACC, width=2, dash=(4, 3))
            t = self.canvas.create_text(cx1 + 4, cy1 + 4, anchor=tk.NW,
                                        text=str(i + 1), fill=self._ACC,
                                        font=('Arial', 10, 'bold'))
            self.region_rects += [r, t]

    def _on_press(self, event):
        self.drawing = True
        self.sx, self.sy = event.x, event.y
        self.drag_rect = self.canvas.create_rectangle(
            event.x, event.y, event.x, event.y,
            outline='#ff4466', width=2, dash=(4, 3))

    def _on_drag(self, event):
        if self.drawing and self.drag_rect:
            self.canvas.coords(self.drag_rect, self.sx, self.sy, event.x, event.y)

    def _on_release(self, event):
        if not self.drawing:
            return
        self.drawing = False
        x1, y1 = min(self.sx, event.x), min(self.sy, event.y)
        x2, y2 = max(self.sx, event.x), max(self.sy, event.y)
        if abs(x2 - x1) > 8 and abs(y2 - y1) > 8:
            self.regions.append((int(x1 / self.scale), int(y1 / self.scale),
                                  int(x2 / self.scale), int(y2 / self.scale)))
            self.region_rects.append(self.drag_rect)
            self.region_rects.append(self.canvas.create_text(
                x1 + 4, y1 + 4, anchor=tk.NW, text=str(len(self.regions)),
                fill=self._ACC, font=('Arial', 10, 'bold')))
            self.status_var.set(f'已标记 {len(self.regions)} 个区域')
        else:
            self.canvas.delete(self.drag_rect)
        self.drag_rect = None

    def clear_regions(self):
        for rid in self.region_rects + self.canvas_overlays:
            self.canvas.delete(rid)
        self.regions.clear()
        self.region_rects.clear()
        self.canvas_overlays.clear()

    # ── OCR ──────────────────────────────────────────────────────────────────
    def _ocr(self, img):
        w, h = img.size
        if w < 300:
            img = img.resize((w * 2, h * 2), Image.LANCZOS)
        return pytesseract.image_to_string(
            img.convert('L'), lang='jpn', config='--oem 3 --psm 6').strip()

    def _process(self, img):
        """OCR 所有区域，返回 overlay_items 和 canvas_items。
        此方法可在后台线程中调用，不得操作任何 tkinter 控件。
        """
        iw, ih = img.size
        overlay_items = []
        canvas_items  = []
        for ox1, oy1, ox2, oy2 in self.regions:
            try:
                raw = self._ocr(img.crop((ox1, oy1, ox2, oy2)))
            except Exception:
                raw = ''
            if not raw:
                continue
            text = self.kb.lookup(raw)
            if text is None:
                self.kb.add(raw, '')   # 写入 kb.json
                text = raw
            overlay_items.append((ox1, oy1, ox2, text))
            canvas_items.append((ox1, oy1, ox2, text))
        return overlay_items, canvas_items, iw, ih

    def _draw_canvas_results(self, canvas_items):
        for rid in self.canvas_overlays:
            self.canvas.delete(rid)
        self.canvas_overlays.clear()
        for ox1, oy1, ox2, text in canvas_items:
            cx1, cy2 = int(ox1 * self.scale), int(oy1 * self.scale)
            cx2      = int(ox2 * self.scale)
            cpw      = max(6, cx2 - cx1 - 6)
            lines    = max(1, (len(text) * 11) // max(1, cpw) + 1)
            bh       = lines * 18 + 6
            bg  = self.canvas.create_rectangle(cx1, cy2, cx2, cy2 + bh,
                                               fill='#1a0033', outline='#7c3aed')
            txt = self.canvas.create_text(cx1 + 3, cy2 + 3, anchor=tk.NW,
                                          text=text, fill='#ffd700',
                                          font=('Microsoft YaHei', 10),
                                          width=cpw)
            self.canvas_overlays += [bg, txt]

    def ocr_once(self):
        if not self.screenshot_img:
            messagebox.showwarning('提示', '请先截图')
            return
        if not self.regions:
            messagebox.showwarning('提示', '请先框选区域')
            return
        self.status_var.set('识别中...')
        self.root.update()
        ov, cv, iw, ih = self._process(self.screenshot_img)
        self._draw_canvas_results(cv)
        self.overlay.update_texts(ov, iw, ih)
        self._kb_lbl.config(text=self._kb_text())
        self.status_var.set(f'识别完成 — 知识库 {len(self.kb.data)} 条')

    # ── 实时模式 ──────────────────────────────────────────────────────────────
    def toggle_rt(self):
        if self.running:
            self.running = False
            self.rt_btn.config(text='▶  开始实时', bg=self._PRP)
            self.status_var.set('实时已停止')
        else:
            if not self.regions:
                messagebox.showwarning('提示', '请先截图并框选区域')
                return
            self.running = True
            self.rt_btn.config(text='⏹  停止实时', bg='#dc2626')
            self.overlay.show()
            self._rt_fire()

    def _rt_fire(self):
        if not self.running:
            return
        device = self.device_var.get().strip() or None
        def worker():
            try:
                img = ADBHelper.screenshot(device)
                ov, cv, iw, ih = self._process(img)
                self._q.put(('ok', img, ov, cv, iw, ih))
            except Exception as e:
                self._q.put(('err', str(e)))
        threading.Thread(target=worker, daemon=True).start()

    def _poll(self):
        try:
            msg = self._q.get_nowait()
            if msg[0] == 'ok':
                _, img, ov, cv, iw, ih = msg
                self.screenshot_img = img
                self._show_image(img)
                self._draw_canvas_results(cv)
                self.overlay.update_texts(ov, iw, ih)
                self._kb_lbl.config(text=self._kb_text())
                self.status_var.set(f'实时更新 — 知识库 {len(self.kb.data)} 条')
            else:
                self.status_var.set(f'错误: {msg[1]}')
            if self.running:
                try:
                    ms = max(1000, int(self.interval_var.get()) * 1000)
                except ValueError:
                    ms = 3000
                self.root.after(ms, self._rt_fire)
        except queue.Empty:
            pass
        self.root.after(100, self._poll)

    # ── 知识库 ───────────────────────────────────────────────────────────────
    def show_kb(self):
        win = tk.Toplevel(self.root)
        win.title(f'知识库  ({len(self.kb.data)} 条)')
        win.geometry('660x480')
        win.configure(bg=self._BG)

        tree = ttk.Treeview(win, columns=('jp', 'zh'), show='headings')
        tree.heading('jp', text='日文')
        tree.heading('zh', text='中文翻译')
        tree.column('jp', width=300)
        tree.column('zh', width=320)
        sb = ttk.Scrollbar(win, orient=tk.VERTICAL, command=tree.yview)
        tree.config(yscrollcommand=sb.set)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        tree.pack(fill=tk.BOTH, expand=True)

        def refresh():
            tree.delete(*tree.get_children())
            for jp, zh in self.kb.data.items():
                tree.insert('', 'end', values=(jp, zh or '（待翻译）'))
            win.title(f'知识库  ({len(self.kb.data)} 条)')
            self._kb_lbl.config(text=self._kb_text())

        def delete_sel():
            sel = tree.selection()
            if sel and messagebox.askyesno('确认', f'删除此条目？'):
                self.kb.delete(tree.item(sel[0])['values'][0])
                refresh()

        def edit_sel():
            sel = tree.selection()
            if not sel:
                return
            jp, zh = tree.item(sel[0])['values']
            new = simpledialog.askstring('修改中文翻译',
                                         f'日文:\n{jp}', initialvalue=zh)
            if new is not None:
                self.kb.add(jp, new.strip())
                refresh()

        bf = tk.Frame(win, bg=self._BG)
        bf.pack(fill=tk.X, padx=4, pady=4)
        self._btn(bf, '修改翻译', edit_sel,   '#1a3a5c').pack(side=tk.LEFT, padx=2)
        self._btn(bf, '删除条目', delete_sel, '#3a1a1a').pack(side=tk.LEFT, padx=2)
        tk.Label(bf, text='（空值 = 待GPT翻译）',
                 bg=self._BG, fg='#445', font=('', 9)).pack(side=tk.RIGHT, padx=4)
        refresh()


if __name__ == '__main__':
    root = tk.Tk()
    App(root)
    root.mainloop()
