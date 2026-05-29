"""
主控制台 UI — 截图预览、区域框选、OCR 识别、实时轮询。
"""
import json
import glob
import os
import socket
import threading
import queue
import time
import re
import urllib.request
import tkinter as tk
from tkinter import ttk, messagebox, simpledialog, filedialog
from PIL import Image, ImageTk

from ..services.kb_service      import KnowledgeBase
from ..services.capture_service import WindowCapture
from ..services.hash_service    import l1_hash, l2_hash, make_thumbnail, is_changed
from ..services.ocr_service     import (AsyncOCRService, PLACEHOLDER,
                                        MODE_NORMAL, MODE_PRECISE, MODE_WECHAT)
from ..services.ai_service      import AITranslateService
from .overlay                   import OverlayWindow

_HERE = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(os.path.dirname(_HERE))
_STATE_FILE = os.path.join(_PROJECT_ROOT, 'app_state.json')


class App:
    _BG   = '#080b11'
    _CARD = '#0f1521'
    _ACC  = '#d8ccb4'
    _PRP  = '#93a1b7'
    _EDGE = '#232b3a'
    _MUTE = '#7a859a'
    _BTN  = '#151c29'
    _BTN_HI = '#263246'
    _BTN_OK = '#1f332d'
    _BTN_ERR = '#3a242b'
    _TXT  = '#ebeff5'
    _TRACK = '#1a2536'
    _TRACK_ACTIVE = '#334866'
    _ICON_FILE = r'F:\gemini反向\gemini-proxy\extension\icon.png'
    _DEFAULT_GEOMETRY = '980x720'

    def __init__(self, root: tk.Tk):
        self._state = self._load_state()
        self.root = root
        self.root.title('OCR Atelier R3')
        self.root.configure(bg=self._BG)
        init_geo = self._normalize_root_geometry(self._state.get('root_geometry', self._DEFAULT_GEOMETRY))
        self.root.geometry(init_geo)
        # 避免历史状态把窗口直接拉成“伪最大化”
        try:
            self.root.state('normal')
        except Exception:
            pass
        self.root.minsize(980, 680)
        self.root.protocol('WM_DELETE_WINDOW', self._on_close)
        self._last_normal_geometry = init_geo
        self.root.bind('<Configure>', self._on_root_configure, add='+')
        self._setup_style()
        self._apply_app_icon()

        self.kb           = KnowledgeBase()
        self._dedupe_level_var = tk.IntVar(value=90)
        self.kb.set_similarity_level(self._dedupe_level_var.get())
        self.overlay      = OverlayWindow(root)
        try:
            if hasattr(self, '_icon_img'):
                self.overlay.win.iconphoto(False, self._icon_img)
        except Exception:
            pass
        self._wechat_exe_var = tk.StringVar(
            value=os.environ.get('WECHAT_OCR_EXE', '').strip()
        )
        self._wechat_dir_var = tk.StringVar(
            value=os.environ.get('WECHAT_DIR', '').strip()
        )
        self._wechat_exe_var.trace_add('write', self._apply_wechat_env)
        self._wechat_dir_var.trace_add('write', self._apply_wechat_env)
        self._apply_wechat_env()
        # 代理（在 OCR 服务启动前设置，保证模型下载走代理）
        self._proxy_var = tk.StringVar(
            value=os.environ.get('HTTP_PROXY') or os.environ.get('HTTPS_PROXY') or ''
        )
        self._proxy_var.trace_add('write', self._apply_proxy)
        # 如果启动时已有代理，立即应用（trace 不会在 StringVar 初始化时触发）
        if self._proxy_var.get():
            self._apply_proxy()
        self.capture_svc  = WindowCapture()
        # 启动时自动检测 MuMu
        found = WindowCapture.find_emulator()
        if found:
            self.capture_svc.set_window(found[0])

        # 异步 OCR 服务（status_cb 通过 after 调度到主线程）
        self._ocr_svc = AsyncOCRService(
            status_cb=lambda msg: self.root.after(0, lambda m=msg: self.status_var.set(m))
        )
        # AI 翻译服务（OpenAI 兼容 API）
        self._ai_enable_var = tk.BooleanVar(value=False)
        self._ai_base_url_var = tk.StringVar(value='http://127.0.0.1:8000/v1')
        self._ai_api_key_var = tk.StringVar(value='')
        self._ai_model_var = tk.StringVar(value='gpt-4o-mini')
        self._ai_prompt_var = tk.StringVar(value='将以下日文 OCR 文本翻译成简体中文，只返回译文，不要解释。')
        self._ai_timeout_var = tk.StringVar(value='20')
        self._ai_svc = AITranslateService(
            status_cb=lambda msg: self.root.after(0, lambda m=msg: self.status_var.set(m))
        )

        self.screenshot_img: Image.Image = None
        self.tk_image                    = None
        self.scale                       = 1.0
        self.regions: list               = []   # [(ox1,oy1,ox2,oy2)]
        self.region_rects: list          = []   # canvas item ids
        self.canvas_overlays: list       = []   # canvas item ids（翻译条）
        self.drawing                     = False
        self.drag_rect                   = None
        self.sx = self.sy                = 0

        self.running          = False
        self._q               = queue.Queue()
        self._ocr_result_q    = queue.Queue()   # worker→主线程 OCR 结果
        self._ai_req_q        = queue.Queue()   # worker→主线程 AI 待翻译项
        self._ai_done_q       = queue.Queue()   # ai worker→主线程 翻译结果
        self._ai_pending: dict = {}             # canonical -> {'raw':str, 'items':[(idx,ox1,oy1,ox2,epoch)]}
        self._ai_batch_running = False
        self._ai_last_enqueue_at = 0.0
        self._rt_after_id = None
        self._region_last_change_at: dict[int, float] = {}
        self._region_last_submit_at: dict[int, float] = {}
        self._region_last_submit_thumb: dict[int, bytes] = {}
        self._ocr_stable_delay_s = 0.35
        self._ocr_retry_same_thumb_s = 2.0
        self._prev_thumbs:    dict = {}          # 区域索引 → 上帧缩略图字节
        self._display_cache:  dict = {}          # 区域索引 → (ox1,oy1,ox2,text)
        self._session_epoch   = 0                # 清理/重置后递增，用于丢弃旧 OCR 回调
        self._wechat_warned   = False
        self._dedupe_dragging = False
        self._geometry_guard_done = False
        self._geometry_guard_active = False
        self._geometry_guard_until = 0.0
        self._geometry_guard_geom = ''

        self._build_ui()
        self._restore_state_to_ui()
        self._poll()

    def _setup_style(self):
        style = ttk.Style(self.root)
        try:
            style.theme_use('clam')
        except Exception:
            pass
        style.configure(
            'TNotebook',
            background=self._BG,
            borderwidth=0,
            tabmargins=(0, 0, 0, 0),
        )
        style.configure(
            'TNotebook.Tab',
            background=self._BTN,
            foreground=self._MUTE,
            padding=(14, 8),
            font=('Microsoft YaHei UI', 9, 'bold'),
            borderwidth=1,
            relief='flat',
        )
        style.map(
            'TNotebook.Tab',
            background=[('selected', '#1d2738'), ('active', self._BTN_HI)],
            foreground=[('selected', self._ACC), ('active', '#e6eaf2')],
        )
        style.configure(
            'TCombobox',
            fieldbackground='#121927',
            background='#121927',
            foreground='#e9edf5',
            bordercolor=self._EDGE,
            arrowsize=13,
        )
        style.configure(
            'Treeview',
            background=self._CARD,
            fieldbackground=self._CARD,
            foreground='#e8e8e8',
            bordercolor=self._EDGE,
            rowheight=24,
            font=('Microsoft YaHei UI', 9),
        )
        style.configure(
            'Treeview.Heading',
            background=self._BTN,
            foreground=self._ACC,
            bordercolor=self._EDGE,
            relief='flat',
            font=('Microsoft YaHei UI', 9, 'bold'),
        )
        style.configure(
            'Panel.Vertical.TScrollbar',
            background=self._BTN,
            troughcolor=self._CARD,
            bordercolor=self._EDGE,
            arrowcolor=self._MUTE,
            relief='flat',
        )
        style.configure(
            'Panel.Horizontal.TScrollbar',
            background=self._BTN,
            troughcolor=self._CARD,
            bordercolor=self._EDGE,
            arrowcolor=self._MUTE,
            relief='flat',
        )
        style.configure(
            'Frost.Horizontal.TScale',
            background=self._CARD,
            troughcolor=self._TRACK,
            bordercolor=self._EDGE,
            lightcolor=self._TRACK,
            darkcolor=self._TRACK,
            sliderrelief='flat',
        )
        style.map(
            'Frost.Horizontal.TScale',
            troughcolor=[('active', self._TRACK_ACTIVE)],
            background=[('active', self._CARD)],
        )

    def _apply_app_icon(self):
        if not os.path.isfile(self._ICON_FILE):
            return
        try:
            self._icon_img = tk.PhotoImage(file=self._ICON_FILE)
            self.root.iconphoto(False, self._icon_img)
        except Exception:
            pass

    # ── 构建 UI ───────────────────────────────────────────────────────────────
    def _build_ui(self):
        # 顶部标题栏
        hdr = tk.Frame(self.root, bg=self._BG, pady=12, highlightthickness=1,
                       highlightbackground=self._EDGE)
        hdr.pack(fill=tk.X)
        tk.Label(hdr, text='OCR Atelier',
                 bg=self._BG, fg=self._ACC,
                 font=('Times New Roman', 18, 'bold')).pack(side=tk.LEFT, padx=16)
        tk.Label(hdr, text='R3', bg=self._BG, fg='#8b96aa',
                 font=('Consolas', 9, 'bold')).pack(side=tk.LEFT, padx=(0, 8))
        self._kb_lbl = tk.Label(hdr, text=self._kb_text(),
                                bg=self._BG, fg=self._MUTE, font=('Consolas', 9))
        self._kb_lbl.pack(side=tk.RIGHT, padx=14)

        # 主体
        body = tk.Frame(self.root, bg=self._BG)
        body.pack(fill=tk.BOTH, expand=True)

        # ── 左侧面板 ──
        left = tk.Frame(body, bg=self._CARD, width=300, highlightthickness=1,
                        highlightbackground=self._EDGE)
        left.pack(side=tk.LEFT, fill=tk.Y, padx=(8, 4), pady=8)
        left.pack_propagate(False)
        tabs = ttk.Notebook(left)
        tabs.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)
        tab_core = tk.Frame(tabs, bg=self._CARD)
        tab_wechat = tk.Frame(tabs, bg=self._CARD)
        tab_ai = tk.Frame(tabs, bg=self._CARD)
        tab_misc = tk.Frame(tabs, bg=self._CARD)
        tabs.add(tab_core, text='识别')
        tabs.add(tab_wechat, text='微信')
        tabs.add(tab_ai, text='AI')
        tabs.add(tab_misc, text='设置')

        self._section(tab_core, '捕获窗口')
        row = tk.Frame(tab_core, bg=self._CARD)
        row.pack(fill=tk.X, pady=2)
        self.window_var   = tk.StringVar()
        self.window_combo = ttk.Combobox(row, textvariable=self.window_var, width=18,
                                         state='readonly')
        self.window_combo.pack(side=tk.LEFT, padx=2)
        self._btn(row, '刷新', self.refresh_windows).pack(side=tk.LEFT)
        self.window_combo.bind('<<ComboboxSelected>>', self._on_window_select)

        self._section(tab_core, '截图 & 区域')
        self._btn(tab_core, '截图',   self.capture,      self._BTN_OK).pack(fill=tk.X, pady=3)
        self._btn(tab_core, '清空区域', self.clear_regions, self._BTN).pack(fill=tk.X, pady=3)
        self._btn(tab_core, '单次识别', self.ocr_once,     '#20344a').pack(fill=tk.X, pady=3)

        self._section(tab_core, '识别模式')
        self._ocr_mode = tk.StringVar(value=MODE_NORMAL)
        self._ocr_mode.trace_add('write', self._on_mode_change)
        mrow = tk.Frame(tab_core, bg=self._CARD)
        mrow.pack(fill=tk.X, pady=2)
        tk.Radiobutton(mrow, text='普通', variable=self._ocr_mode,
                       value=MODE_NORMAL,
                       bg=self._CARD, fg=self._MUTE, selectcolor=self._BTN,
                       activebackground=self._CARD, activeforeground=self._TXT,
                       font=('Microsoft YaHei', 9)).pack(side=tk.LEFT, padx=4)
        tk.Radiobutton(mrow, text='高精度', variable=self._ocr_mode,
                       value=MODE_PRECISE,
                       bg=self._CARD, fg='#d4dae6', selectcolor=self._BTN,
                       activebackground=self._CARD, activeforeground=self._TXT,
                       font=('Microsoft YaHei', 9, 'bold')).pack(side=tk.LEFT, padx=4)
        tk.Radiobutton(mrow, text='微信OCR', variable=self._ocr_mode,
                       value=MODE_WECHAT,
                       bg=self._CARD, fg='#c8d8de', selectcolor=self._BTN,
                       activebackground=self._CARD, activeforeground=self._TXT,
                       font=('Microsoft YaHei', 9, 'bold')).pack(side=tk.LEFT, padx=4)
        tk.Label(tab_core, text='高精度：EasyOCR 日语专用模型（约 100MB）\n微信OCR：推荐 pip install wx-ocr（兼容微信4.x）',
                 bg=self._CARD, fg=self._MUTE, font=('Microsoft YaHei UI', 8),
                 justify=tk.LEFT).pack(anchor=tk.W, padx=6)

        self._section(tab_core, '去重阈值')
        self._dedupe_lbl = tk.StringVar(value=f'{self._dedupe_level_var.get()}（推荐）')
        drow = tk.Frame(tab_core, bg=self._CARD)
        drow.pack(fill=tk.X, pady=1)
        self._btn(drow, '-', lambda: self._step_dedupe(-1), self._BTN).pack(side=tk.LEFT, padx=(0, 6))
        self._dedupe_track = tk.Canvas(
            drow, height=22, bg=self._CARD, highlightthickness=0, bd=0, cursor='hand2'
        )
        self._dedupe_track.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._dedupe_track.bind('<Button-1>', self._on_dedupe_track_set)
        self._dedupe_track.bind('<B1-Motion>', self._on_dedupe_track_set)
        self._dedupe_track.bind('<Configure>', lambda _e: self._redraw_dedupe_track())
        self._btn(drow, '+', lambda: self._step_dedupe(1), self._BTN).pack(side=tk.LEFT, padx=(6, 8))
        tk.Label(drow, textvariable=self._dedupe_lbl, bg=self._CARD, fg='#9ca8bd',
                 font=('Consolas', 9, 'bold'), width=8, anchor=tk.E).pack(side=tk.LEFT)
        self.root.after(60, self._redraw_dedupe_track)

        self._section(tab_wechat, '微信OCR路径')
        wxr1 = tk.Frame(tab_wechat, bg=self._CARD)
        wxr1.pack(fill=tk.X, pady=1)
        tk.Entry(wxr1, textvariable=self._wechat_exe_var,
                 bg=self._BTN, fg=self._TXT, insertbackground=self._TXT,
                 relief=tk.FLAT, font=('Consolas', 8)).pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._btn(wxr1, '选EXE', self._pick_wechat_exe, self._BTN).pack(side=tk.LEFT, padx=(3, 0))

        wxr2 = tk.Frame(tab_wechat, bg=self._CARD)
        wxr2.pack(fill=tk.X, pady=1)
        tk.Entry(wxr2, textvariable=self._wechat_dir_var,
                 bg=self._BTN, fg=self._TXT, insertbackground=self._TXT,
                 relief=tk.FLAT, font=('Consolas', 8)).pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._btn(wxr2, '选目录', self._pick_wechat_dir, self._BTN).pack(side=tk.LEFT, padx=(3, 0))

        wxr3 = tk.Frame(tab_wechat, bg=self._CARD)
        wxr3.pack(fill=tk.X, pady=1)
        self._btn(wxr3, '应用路径', self._apply_wechat_paths, '#233042').pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 2))
        self._btn(wxr3, '清空路径', self._clear_wechat_paths, self._BTN_ERR).pack(side=tk.LEFT, fill=tk.X, expand=True)
        tk.Label(tab_wechat, text='新版本微信可只填目录，程序会自动探测可用文件。',
                 bg=self._CARD, fg='#596173', font=('Microsoft YaHei', 8)).pack(anchor=tk.W, padx=6)

        self._section(tab_ai, 'AI API')
        a0 = tk.Frame(tab_ai, bg=self._CARD)
        a0.pack(fill=tk.X, pady=1)
        tk.Checkbutton(
            a0, text='识别后发送AI', variable=self._ai_enable_var,
            bg=self._CARD, fg=self._ACC, selectcolor=self._BTN,
            activebackground=self._CARD, activeforeground='white',
            command=self._apply_ai_settings, font=('Microsoft YaHei', 9)
        ).pack(side=tk.LEFT, anchor=tk.W)

        a1 = tk.Frame(tab_ai, bg=self._CARD); a1.pack(fill=tk.X, pady=1)
        tk.Entry(a1, textvariable=self._ai_base_url_var,
                 bg=self._BTN, fg=self._TXT, insertbackground=self._TXT,
                 relief=tk.FLAT, font=('Consolas', 8)).pack(fill=tk.X)
        tk.Label(tab_ai, text='Base URL（OpenAI兼容，如 http://127.0.0.1:8000/v1）',
                 bg=self._CARD, fg='#596173', font=('Microsoft YaHei', 8)).pack(anchor=tk.W, padx=6)

        a2 = tk.Frame(tab_ai, bg=self._CARD); a2.pack(fill=tk.X, pady=1)
        tk.Entry(a2, textvariable=self._ai_api_key_var, show='*',
                 bg=self._BTN, fg=self._TXT, insertbackground=self._TXT,
                 relief=tk.FLAT, font=('Consolas', 8)).pack(fill=tk.X)

        a3 = tk.Frame(tab_ai, bg=self._CARD); a3.pack(fill=tk.X, pady=1)
        tk.Entry(a3, textvariable=self._ai_model_var,
                 bg=self._BTN, fg=self._TXT, insertbackground=self._TXT,
                 relief=tk.FLAT, font=('Consolas', 8)).pack(fill=tk.X)

        a4 = tk.Frame(tab_ai, bg=self._CARD); a4.pack(fill=tk.X, pady=1)
        tk.Entry(a4, textvariable=self._ai_prompt_var,
                 bg=self._BTN, fg=self._TXT, insertbackground=self._TXT,
                 relief=tk.FLAT, font=('Microsoft YaHei', 8)).pack(fill=tk.X)

        a5 = tk.Frame(tab_ai, bg=self._CARD); a5.pack(fill=tk.X, pady=1)
        tk.Label(a5, text='超时(s):', bg=self._CARD, fg='#666', font=('', 9)).pack(side=tk.LEFT)
        tk.Entry(a5, textvariable=self._ai_timeout_var, width=4,
                 bg=self._BTN, fg=self._TXT, insertbackground=self._TXT,
                 relief=tk.FLAT).pack(side=tk.LEFT, padx=4)
        self._btn(a5, '应用AI', self._apply_ai_settings, '#233042').pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(6, 2))
        self._btn(a5, '测试', self._test_ai_connection, self._BTN).pack(side=tk.LEFT, fill=tk.X, expand=True)

        self._section(tab_misc, '下载代理')
        prow = tk.Frame(tab_misc, bg=self._CARD)
        prow.pack(fill=tk.X, pady=2)
        tk.Entry(prow, textvariable=self._proxy_var, width=16,
                 bg=self._BTN, fg=self._TXT, insertbackground=self._TXT,
                 relief=tk.FLAT,
                 font=('Consolas', 8)).pack(side=tk.LEFT, fill=tk.X,
                                           expand=True, padx=(0, 4))
        pbrow = tk.Frame(tab_misc, bg=self._CARD)
        pbrow.pack(fill=tk.X, pady=1)
        self._btn(pbrow, '自动识别', self._autodetect_proxy,
                  self._BTN).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 2))
        self._btn(pbrow, '清除', self._clear_proxy,
                  self._BTN_ERR).pack(side=tk.LEFT, fill=tk.X, expand=True)
        tk.Label(tab_misc, text='如：http://127.0.0.1:7890',
                 bg=self._CARD, fg='#596173', font=('Consolas', 8)).pack(anchor=tk.W, padx=6)

        self._section(tab_misc, '实时模式')
        irow = tk.Frame(tab_misc, bg=self._CARD)
        irow.pack(fill=tk.X, pady=2)
        tk.Label(irow, text='间隔(秒):', bg=self._CARD,
                 fg='#666', font=('', 9)).pack(side=tk.LEFT)
        self.interval_var = tk.StringVar(value='3')
        tk.Entry(irow, textvariable=self.interval_var, width=4,
                 bg=self._BTN, fg=self._TXT, insertbackground=self._TXT,
                 relief=tk.FLAT).pack(side=tk.LEFT, padx=4)
        self.rt_btn = self._btn(tab_misc, '开始实时', self.toggle_rt, self._PRP)
        self.rt_btn.pack(fill=tk.X, pady=4)

        self._section(tab_misc, '悬浮窗')
        self._btn(tab_misc, '显示悬浮窗',      self.overlay.show,   self._BTN).pack(fill=tk.X, pady=1)
        self._btn(tab_misc, '锁定（穿透）', self.overlay.lock,   self._BTN).pack(fill=tk.X, pady=1)
        self._btn(tab_misc, '解锁（调整）', self.overlay.unlock, self._BTN).pack(fill=tk.X, pady=1)

        self._section(tab_misc, '知识库')
        self._btn(tab_misc, '知识库编辑', self.show_kb, self._BTN).pack(fill=tk.X, pady=2)

        # ── 右侧画布 ──
        right = tk.Frame(body, bg=self._CARD, highlightthickness=1,
                         highlightbackground=self._EDGE)
        right.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(4, 8), pady=8)
        tk.Label(right, text='捕获预览（拖拽框选）',
                 bg=self._CARD, fg=self._MUTE, font=('Microsoft YaHei UI', 9)).pack(anchor=tk.W, padx=6, pady=(4, 0))

        cf = tk.Frame(right, bg=self._CARD)
        cf.pack(fill=tk.BOTH, expand=True, padx=4, pady=4)
        self.canvas = tk.Canvas(cf, bg='#05080f', cursor='crosshair', highlightthickness=0)
        sbv = ttk.Scrollbar(cf, orient=tk.VERTICAL,   command=self.canvas.yview, style='Panel.Vertical.TScrollbar')
        sbh = ttk.Scrollbar(cf, orient=tk.HORIZONTAL, command=self.canvas.xview, style='Panel.Horizontal.TScrollbar')
        self.canvas.config(yscrollcommand=sbv.set, xscrollcommand=sbh.set)
        sbv.pack(side=tk.RIGHT,  fill=tk.Y)
        sbh.pack(side=tk.BOTTOM, fill=tk.X)
        self.canvas.pack(fill=tk.BOTH, expand=True)
        self.canvas.bind('<ButtonPress-1>',  self._on_press)
        self.canvas.bind('<B1-Motion>',       self._on_drag)
        self.canvas.bind('<ButtonRelease-1>', self._on_release)

        # 状态栏
        self.status_var = tk.StringVar(value='就绪 | UI R3')
        tk.Label(self.root, textvariable=self.status_var,
                 bg=self._BG, fg=self._MUTE, anchor=tk.W,
                 font=('Consolas', 9), pady=4).pack(fill=tk.X, side=tk.BOTTOM)

        self.refresh_windows()

    def _section(self, parent, title: str):
        bg = str(parent.cget('bg')) if hasattr(parent, 'cget') else self._CARD
        f = tk.Frame(parent, bg=bg)
        f.pack(fill=tk.X, pady=(12, 2))
        tk.Label(f, text=title.upper(), bg=bg,
                 fg=self._ACC, font=('Consolas', 8, 'bold')).pack(side=tk.LEFT)
        tk.Frame(f, bg=self._EDGE, height=1).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=4)

    def _btn(self, parent, text: str, cmd, color=None) -> tk.Button:
        if color is None:
            color = self._BTN
        return tk.Button(parent, text=text, command=cmd,
                         bg=color, fg='#e8ecf3', activebackground=self._BTN_HI,
                         activeforeground='#f4f4f5', relief=tk.FLAT, bd=0,
                         padx=10, pady=8, highlightthickness=1,
                         highlightbackground=self._EDGE, highlightcolor=self._EDGE,
                         font=('Microsoft YaHei UI', 9, 'bold'), cursor='hand2')

    def _kb_text(self) -> str:
        return f'知识库  {len(self.kb)} 条'

    # ── 状态持久化 ────────────────────────────────────────────────────────────
    def _load_state(self) -> dict:
        if not os.path.exists(_STATE_FILE):
            return {}
        try:
            with open(_STATE_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _normalize_root_geometry(self, raw: str) -> str:
        s = str(raw or '').strip()
        if not s:
            return self._DEFAULT_GEOMETRY
        m = re.match(r'^(\d+)x(\d+)([+-]\d+)?([+-]\d+)?$', s)
        if not m:
            return self._DEFAULT_GEOMETRY
        w = int(m.group(1))
        h = int(m.group(2))
        x = m.group(3) or ''
        y = m.group(4) or ''
        sw = max(1024, self.root.winfo_screenwidth())
        sh = max(768, self.root.winfo_screenheight())
        max_w = max(980, sw - 40)
        max_h = max(680, sh - 80)
        w = max(980, min(max_w, w))
        h = max(680, min(max_h, h))
        return f'{w}x{h}{x}{y}'

    def _on_root_configure(self, _event=None):
        try:
            if self._geometry_guard_active:
                cur = self.root.geometry()
                if self._geometry_guard_geom and cur != self._geometry_guard_geom:
                    self.root.after_idle(lambda g=self._geometry_guard_geom: self._restore_root_geometry(g))
                return
            if self.root.state() == 'normal':
                self._last_normal_geometry = self.root.geometry()
        except Exception:
            pass

    def _start_geometry_guard(self, geom: str, duration_ms: int = 1200):
        if not geom:
            return
        self._geometry_guard_geom = geom
        self._geometry_guard_until = time.monotonic() + max(300, duration_ms) / 1000.0
        self._geometry_guard_active = True
        try:
            self.root.state('normal')
        except Exception:
            pass
        try:
            self.root.geometry(geom)
        except Exception:
            pass
        try:
            self.root.resizable(False, False)
        except Exception:
            pass
        self.root.after(30, self._geometry_guard_tick)

    def _geometry_guard_tick(self):
        if not self._geometry_guard_active:
            return
        if time.monotonic() >= self._geometry_guard_until:
            self._geometry_guard_active = False
            try:
                self.root.resizable(True, True)
            except Exception:
                pass
            return
        self._restore_root_geometry(self._geometry_guard_geom)
        self.root.after(60, self._geometry_guard_tick)

    def _save_state(self):
        data = {
            'root_geometry': self._last_normal_geometry,
            'overlay_geometry': self.overlay.win.geometry(),
            'overlay_visible': bool(self.overlay.win.state() != 'withdrawn'),
            'overlay_locked': bool(self.overlay.locked),
            'ocr_mode': self._ocr_mode.get(),
            'interval': self.interval_var.get().strip(),
            'dedupe_level': int(self._dedupe_level_var.get()),
            'proxy': self._proxy_var.get().strip(),
            'wechat_ocr_exe': self._wechat_exe_var.get().strip(),
            'wechat_dir': self._wechat_dir_var.get().strip(),
            'ai_enabled': bool(self._ai_enable_var.get()),
            'ai_base_url': self._ai_base_url_var.get().strip(),
            'ai_api_key': self._ai_api_key_var.get().strip(),
            'ai_model': self._ai_model_var.get().strip(),
            'ai_prompt': self._ai_prompt_var.get().strip(),
            'ai_timeout': self._ai_timeout_var.get().strip(),
            'window_title': self.capture_svc.title or self.window_var.get().strip(),
            'regions': [list(r) for r in self.regions],
        }
        tmp = _STATE_FILE + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, _STATE_FILE)

    def _restore_state_to_ui(self):
        mode = self._state.get('ocr_mode')
        if mode in (MODE_NORMAL, MODE_PRECISE, MODE_WECHAT):
            self._ocr_mode.set(mode)
        interval = str(self._state.get('interval', '')).strip()
        if interval:
            self.interval_var.set(interval)
        dedupe = self._state.get('dedupe_level')
        if isinstance(dedupe, int):
            self._dedupe_level_var.set(max(80, min(98, dedupe)))
        self._on_dedupe_slider()
        proxy = str(self._state.get('proxy', '')).strip()
        if proxy:
            self._proxy_var.set(proxy)
        wx_exe = str(self._state.get('wechat_ocr_exe', '')).strip()
        if wx_exe:
            self._wechat_exe_var.set(wx_exe)
        wx_dir = str(self._state.get('wechat_dir', '')).strip()
        if wx_dir:
            self._wechat_dir_var.set(wx_dir)
        self._apply_wechat_env()
        self._ai_enable_var.set(bool(self._state.get('ai_enabled', False)))
        ai_base = str(self._state.get('ai_base_url', '')).strip()
        if ai_base:
            self._ai_base_url_var.set(ai_base)
        ai_key = str(self._state.get('ai_api_key', '')).strip()
        if ai_key:
            self._ai_api_key_var.set(ai_key)
        ai_model = str(self._state.get('ai_model', '')).strip()
        if ai_model:
            self._ai_model_var.set(ai_model)
        ai_prompt = str(self._state.get('ai_prompt', '')).strip()
        if ai_prompt:
            self._ai_prompt_var.set(ai_prompt)
        ai_timeout = str(self._state.get('ai_timeout', '')).strip()
        if ai_timeout:
            self._ai_timeout_var.set(ai_timeout)
        self._apply_ai_settings()
        # 恢复上次框选区域
        raw_regions = self._state.get('regions', [])
        restored = []
        if isinstance(raw_regions, list):
            for r in raw_regions:
                if not isinstance(r, (list, tuple)) or len(r) != 4:
                    continue
                try:
                    x1, y1, x2, y2 = map(int, r)
                except Exception:
                    continue
                if x2 > x1 and y2 > y1:
                    restored.append((x1, y1, x2, y2))
        if restored:
            self.regions = restored
            self.status_var.set(f'已恢复上次区域: {len(restored)} 个（截图后自动显示）')

        overlay_geo = str(self._state.get('overlay_geometry', '')).strip()
        if overlay_geo:
            try:
                self.overlay.win.geometry(overlay_geo)
            except Exception:
                pass

        # refresh_windows 之后窗口列表已就绪，这里再尝试恢复选择
        wanted = str(self._state.get('window_title', '')).strip()
        if wanted:
            match = next((k for k, v in self._window_map.items() if k == wanted or wanted in k), None)
            if match:
                self.window_var.set(match)
                self._on_window_select()

        if self._state.get('overlay_locked'):
            self.overlay.lock()
        else:
            self.overlay.unlock()
        # 启动默认不显示定位框，避免出现“初始框”
        self.overlay.win.withdraw()

    def _on_close(self):
        try:
            self.running = False
            self._cancel_rt_timer()
            self._save_state()
        finally:
            self.root.destroy()

    # ── 代理设置 ──────────────────────────────────────────────────────────────
    def _apply_proxy(self, *_):
        """将输入框中的代理地址写入环境变量，EasyOCR 下载时自动读取。"""
        url = self._proxy_var.get().strip()
        if url:
            os.environ['HTTP_PROXY']  = url
            os.environ['HTTPS_PROXY'] = url
            sv = getattr(self, 'status_var', None)
            if sv:
                sv.set(f'代理已设置: {url}')
        else:
            os.environ.pop('HTTP_PROXY',  None)
            os.environ.pop('HTTPS_PROXY', None)

    def _autodetect_proxy(self):
        """多路径检测代理：环境变量 → Windows注册表 → 扫描常见本地端口。"""
        # 1. 环境变量
        for key in ('HTTPS_PROXY', 'HTTP_PROXY', 'https_proxy', 'http_proxy'):
            url = os.environ.get(key, '').strip()
            if url:
                self._proxy_var.set(url)
                self.status_var.set(f'检测到环境变量代理: {url}')
                return

        # 2. Windows 注册表（直接读，不依赖 ProxyEnable 开关）
        try:
            import winreg
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r'Software\Microsoft\Windows\CurrentVersion\Internet Settings',
            )
            server, _ = winreg.QueryValueEx(key, 'ProxyServer')
            winreg.CloseKey(key)
            if server:
                # 可能是 "127.0.0.1:7890" 或 "http=..;https=.." 等格式
                parts = {p.split('=')[0]: p.split('=')[-1]
                         for p in server.split(';')} if '=' in server else {}
                addr = parts.get('https') or parts.get('http') or server
                if ':' in addr and not addr.startswith('http'):
                    addr = f'http://{addr}'
                self._proxy_var.set(addr)
                self.status_var.set(f'检测到注册表代理: {addr}')
                return
        except Exception:
            pass

        # 3. urllib 系统代理（IE/Edge 已开启系统代理时）
        proxies = urllib.request.getproxies()
        url = proxies.get('https') or proxies.get('http') or ''
        if url:
            self._proxy_var.set(url)
            self.status_var.set(f'检测到系统代理: {url}')
            return

        # 4. 扫描常见本地代理端口
        common_ports = [7890, 7891, 1080, 1087, 8080, 8118, 10809, 20172, 33210]
        for port in common_ports:
            try:
                with socket.create_connection(('127.0.0.1', port), timeout=0.3):
                    addr = f'http://127.0.0.1:{port}'
                    self._proxy_var.set(addr)
                    self.status_var.set(f'检测到本地代理端口 {port}: {addr}')
                    return
            except OSError:
                continue

        self.status_var.set('未检测到代理，请手动填写（如 http://127.0.0.1:7890）')

    def _clear_proxy(self):
        self._proxy_var.set('')
        self.status_var.set('代理已清除')

    def _on_dedupe_slider(self, *_):
        try:
            val = int(round(float(self._dedupe_level_var.get())))
        except Exception:
            val = 90
        val = max(80, min(98, val))
        if self._dedupe_level_var.get() != val:
            self._dedupe_level_var.set(val)
        self.kb.set_similarity_level(val)
        mark = '（推荐）' if val == 90 else ''
        self._dedupe_lbl.set(f'{val}{mark}')
        self._redraw_dedupe_track()

    def _step_dedupe(self, delta: int):
        cur = int(self._dedupe_level_var.get())
        self._dedupe_level_var.set(max(80, min(98, cur + delta)))
        self._on_dedupe_slider()

    def _on_dedupe_track_set(self, event):
        cv = getattr(self, '_dedupe_track', None)
        if cv is None:
            return
        w = max(60, cv.winfo_width())
        x = max(10, min(w - 10, int(event.x)))
        ratio = (x - 10) / max(1, (w - 20))
        val = int(round(80 + ratio * (98 - 80)))
        self._dedupe_level_var.set(max(80, min(98, val)))
        self._on_dedupe_slider()

    def _redraw_dedupe_track(self):
        cv = getattr(self, '_dedupe_track', None)
        if cv is None:
            return
        w = max(60, cv.winfo_width())
        h = max(18, cv.winfo_height())
        y = h // 2
        x0, x1 = 10, w - 10
        val = int(self._dedupe_level_var.get())
        ratio = (val - 80) / 18.0
        xk = int(x0 + (x1 - x0) * ratio)
        cv.delete('all')
        cv.create_rectangle(x0, y - 5, x1, y + 5, fill='#1c2738', outline='#2a3447', width=1)
        cv.create_rectangle(x0, y - 5, xk, y + 5, fill='#6d7f9f', outline='', width=0)
        cv.create_oval(xk - 8, y - 8, xk + 8, y + 8,
                       fill='#edf2fb', outline='#6b7891', width=1)

    # ── AI API 设置 ───────────────────────────────────────────────────────────
    def _apply_ai_settings(self):
        try:
            timeout = int(self._ai_timeout_var.get().strip() or '20')
        except ValueError:
            timeout = 20
            self._ai_timeout_var.set('20')
        self._ai_svc.configure(
            enabled=self._ai_enable_var.get(),
            base_url=self._ai_base_url_var.get().strip(),
            api_key=self._ai_api_key_var.get().strip(),
            model=self._ai_model_var.get().strip(),
            system_prompt=self._ai_prompt_var.get().strip(),
            timeout=timeout,
        )
        if self._ai_enable_var.get():
            self.status_var.set('AI API 已启用（OpenAI兼容）')
        else:
            self.status_var.set('AI API 已关闭')

    def _test_ai_connection(self):
        self._apply_ai_settings()
        ok, msg = self._ai_svc.test_connection()
        self.status_var.set(msg)
        if ok:
            messagebox.showinfo('AI API 测试', msg)
        else:
            messagebox.showwarning('AI API 测试', msg)

    def _drain_ai_requests(self):
        """把 OCR 回调产出的 AI 待翻译项汇总到批次池。"""
        got = False
        try:
            while True:
                epoch, canonical, raw_text, idx, ox1, oy1, ox2 = self._ai_req_q.get_nowait()
                if epoch != self._session_epoch:
                    continue
                # 已有翻译就不再发 AI
                exist = self.kb.lookup_text(canonical) or self.kb.lookup_text(raw_text)
                if exist:
                    continue
                bucket = self._ai_pending.get(canonical)
                if not bucket:
                    bucket = {'raw': raw_text, 'items': []}
                    self._ai_pending[canonical] = bucket
                bucket['items'].append((idx, ox1, oy1, ox2, epoch))
                got = True
        except queue.Empty:
            pass
        if got:
            self._ai_last_enqueue_at = time.monotonic()

    def _maybe_start_ai_batch(self):
        if not self._ai_svc.enabled:
            return
        if self._ai_batch_running:
            return
        if not self._ai_pending:
            return
        # 小延迟聚合，避免多行被拆成多次 API 请求
        if time.monotonic() - self._ai_last_enqueue_at < 0.25:
            return

        snapshot = dict(self._ai_pending)
        self._ai_pending = {}
        self._ai_batch_running = True

        def worker(batch: dict):
            try:
                texts = [v['raw'] for v in batch.values()]
                results = self._ai_svc.translate_batch(texts)
                self._ai_done_q.put(('ok', batch, results))
            except Exception as e:
                self._ai_done_q.put(('err', str(e), batch))

        threading.Thread(target=worker, args=(snapshot,), daemon=True).start()

    def _drain_ai_done(self):
        """消费 AI 批处理结果并回填 UI + 知识库。"""
        try:
            while True:
                msg = self._ai_done_q.get_nowait()
                self._ai_batch_running = False
                if msg[0] == 'err':
                    _, err, _ = msg
                    self.status_var.set(f'AI翻译失败: {err}')
                    continue
                _, batch, results = msg
                updated = 0
                for canonical, payload in batch.items():
                    raw_text = payload['raw']
                    ai_text = (results.get(raw_text) or '').strip()
                    if not ai_text:
                        continue
                    self.kb.add(canonical, ai_text)
                    for idx, ox1, oy1, ox2, epoch in payload['items']:
                        if epoch != self._session_epoch:
                            continue
                        self._display_cache[idx] = (ox1, oy1, ox2, ai_text)
                        updated += 1
                if updated:
                    self._refresh_display()
                    self._kb_lbl.config(text=self._kb_text())
                    self.status_var.set(f'AI翻译完成: 更新 {updated} 处')
        except queue.Empty:
            pass

    # ── 实时调度（仅按间隔调度，不受 AI 队列阻塞）────────────────────────────
    def _cancel_rt_timer(self):
        if self._rt_after_id is not None:
            try:
                self.root.after_cancel(self._rt_after_id)
            except Exception:
                pass
            self._rt_after_id = None

    def _request_next_rt(self):
        """请求下一轮实时任务。AI 翻译与图像识别解耦，不互相阻塞。"""
        if not self.running:
            return
        if self._rt_after_id is not None:
            return
        try:
            ms = max(100, int(self.interval_var.get()) * 1000)
        except ValueError:
            ms = 1000
        self._rt_after_id = self.root.after(ms, self._on_rt_timer_tick)

    def _on_rt_timer_tick(self):
        self._rt_after_id = None
        if not self.running:
            return
        self._rt_fire()

    # ── 微信 OCR 路径设置 ──────────────────────────────────────────────────────
    def _apply_wechat_env(self, *_):
        exe = self._wechat_exe_var.get().strip()
        wdir = self._wechat_dir_var.get().strip()
        if exe:
            os.environ['WECHAT_OCR_EXE'] = exe
        else:
            os.environ.pop('WECHAT_OCR_EXE', None)
        if wdir:
            os.environ['WECHAT_DIR'] = wdir
        else:
            os.environ.pop('WECHAT_DIR', None)

    def _apply_wechat_paths(self):
        if self._wechat_dir_var.get().strip() and not self._wechat_exe_var.get().strip():
            self._autofill_wechat_files(self._wechat_dir_var.get().strip())
        self._apply_wechat_env()
        ok, msg = self._ocr_svc.diagnose_wechat()
        self.status_var.set(msg)
        if ok:
            messagebox.showinfo('微信OCR路径', '路径已应用并通过检测。')
        else:
            messagebox.showwarning('微信OCR路径', msg)

    def _pick_wechat_exe(self):
        path = filedialog.askopenfilename(
            title='选择 WeChatOCR.exe',
            filetypes=[('WeChat OCR', 'WeChatOCR.exe'), ('Executable', '*.exe'), ('All Files', '*.*')]
        )
        if path:
            self._wechat_exe_var.set(path)

    def _pick_wechat_dir(self):
        path = filedialog.askdirectory(title='选择微信版本目录（含 WeChat.exe / mmmojo_64.dll）')
        if path:
            self._wechat_dir_var.set(path)
            self._autofill_wechat_files(path)

    def _clear_wechat_paths(self):
        self._wechat_exe_var.set('')
        self._wechat_dir_var.set('')
        self.status_var.set('微信OCR路径已清空（将使用自动探测）')

    def _autofill_wechat_files(self, selected_dir: str):
        """根据用户选的微信目录自动补全 WeChatOCR.exe。"""
        # 1) 先在选中目录附近找
        local_patterns = [
            os.path.join(selected_dir, 'WeChatOCR.exe'),
            os.path.join(selected_dir, '*', 'WeChatOCR.exe'),
            os.path.join(os.path.dirname(selected_dir), '*', 'WeChatOCR.exe'),
        ]
        found = None
        for p in local_patterns:
            hits = glob.glob(p)
            if hits:
                found = max(hits, key=os.path.getmtime)
                break
        # 2) 再从常见插件目录找（新版/旧版都扫）
        if not found:
            appdata = os.environ.get('APPDATA', '')
            remote_patterns = [
                os.path.join(appdata, 'Tencent', 'WeChat', 'XPlugin', 'Plugins',
                             'WeChatOCR', '*', 'extracted', 'WeChatOCR.exe'),
                os.path.join(appdata, 'Tencent', 'xwechat', 'XPlugin', 'Plugins',
                             'WeChatOcr', '*', 'extracted', 'WeChatOCR.exe'),
                os.path.join(appdata, 'Tencent', 'xwechat', 'XPlugin', 'plugins',
                             'WeChatOcr', '*', 'extracted', 'WeChatOCR.exe'),
            ]
            all_hits = []
            for p in remote_patterns:
                all_hits.extend(glob.glob(p))
            if all_hits:
                found = max(all_hits, key=os.path.getmtime)
        if found:
            self._wechat_exe_var.set(found)
            self.status_var.set(f'已自动补全 WeChatOCR.exe: {found}')
        else:
            self.status_var.set('未找到 WeChatOCR.exe，当前将优先使用 wx-ocr 后端')

    def _on_mode_change(self, *_):
        """识别模式切换时触发对应预热或提示。"""
        if self._ocr_mode.get() == MODE_PRECISE:
            self._apply_proxy()  # 保证代理在下载前生效
            self._ocr_svc.warmup_easyocr()
        elif self._ocr_mode.get() == MODE_WECHAT:
            self._ensure_wechat_ready(interactive=False)

    def _ensure_wechat_ready(self, interactive: bool = False) -> bool:
        ok, msg = self._ocr_svc.diagnose_wechat()
        self.status_var.set(msg)
        if not ok and interactive:
            self._wechat_warned = True
            messagebox.showwarning('微信OCR不可用', msg)
        return ok

    # ── 窗口捕获 ──────────────────────────────────────────────────────────────
    def refresh_windows(self):
        self._window_map: dict[str, int] = {}
        wins = WindowCapture.list_windows()
        for hwnd, title in wins:
            # 同名窗口追加 hwnd 区分
            key = title if title not in self._window_map else f'{title} ({hwnd})'
            self._window_map[key] = hwnd

        titles = list(self._window_map.keys())
        self.window_combo['values'] = titles

        # 优先选中已有窗口；其次自动选中模拟器
        if self.capture_svc.title and self.capture_svc.title in self._window_map:
            self.window_var.set(self.capture_svc.title)
        else:
            found = WindowCapture.find_emulator()
            if found:
                hwnd, title = found
                key = next((k for k, v in self._window_map.items() if v == hwnd), title)
                self.window_var.set(key)
                self.capture_svc.set_window(hwnd)
                self.status_var.set(f'已自动检测: {title}')
            elif titles:
                self.window_var.set(titles[0])
                self.status_var.set('未找到模拟器窗口，请手动选择')
            else:
                self.status_var.set('未找到任何窗口')

    def _on_window_select(self, _event=None):
        key = self.window_var.get()
        hwnd = self._window_map.get(key)
        if hwnd:
            self.capture_svc.set_window(hwnd)
            self.status_var.set(self.capture_svc.debug_info())

    def capture(self):
        keep_geo = getattr(self, '_last_normal_geometry', self.root.geometry())
        self.status_var.set('截图中...')
        self.root.update_idletasks()
        try:
            img = self.capture_svc.capture()
        except Exception as e:
            messagebox.showerror('截图失败', str(e))
            self.status_var.set('截图失败')
            return
        self.screenshot_img = img
        self.clear_regions()
        self._show_image(img)
        # 防止首次截图触发根窗口尺寸漂移
        self.root.after_idle(lambda g=keep_geo: self._restore_root_geometry(g))
        if not self._geometry_guard_done:
            self._geometry_guard_done = True
            self._start_geometry_guard(keep_geo, duration_ms=1400)
        self.status_var.set('截图完成  |  ' + self.capture_svc.debug_info())

    def _restore_root_geometry(self, geom: str):
        try:
            self.root.state('normal')
        except Exception:
            pass
        try:
            self.root.geometry(geom)
            self._last_normal_geometry = geom
        except Exception:
            pass

    # ── 画布 ──────────────────────────────────────────────────────────────────
    def _show_image(self, img: Image.Image):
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
        if self.scale <= 0:
            return
        for i, (ox1, oy1, ox2, oy2) in enumerate(self.regions):
            cx1 = int(ox1 * self.scale)
            cy1 = int(oy1 * self.scale)
            cx2 = int(ox2 * self.scale)
            cy2 = int(oy2 * self.scale)
            r = self.canvas.create_rectangle(cx1, cy1, cx2, cy2,
                                             outline=self._ACC, width=2, dash=(4, 3))
            t = self.canvas.create_text(cx1 + 4, cy1 + 4, anchor=tk.NW,
                                        text=str(i + 1), fill=self._ACC,
                                        font=('Consolas', 10, 'bold'))
            self.region_rects += [r, t]

    def _on_press(self, event):
        self.drawing = True
        self.sx, self.sy = event.x, event.y
        self.drag_rect = self.canvas.create_rectangle(
            event.x, event.y, event.x, event.y,
            outline='#a3acc4', width=2, dash=(4, 3))

    def _on_drag(self, event):
        if self.drawing and self.drag_rect:
            self.canvas.coords(self.drag_rect, self.sx, self.sy, event.x, event.y)

    def _on_release(self, event):
        if not self.drawing:
            return
        self.drawing = False
        x1 = min(self.sx, event.x)
        y1 = min(self.sy, event.y)
        x2 = max(self.sx, event.x)
        y2 = max(self.sy, event.y)
        if abs(x2 - x1) > 8 and abs(y2 - y1) > 8:
            self.regions.append((int(x1 / self.scale), int(y1 / self.scale),
                                  int(x2 / self.scale), int(y2 / self.scale)))
            self.region_rects.append(self.drag_rect)
            self.region_rects.append(self.canvas.create_text(
                x1 + 4, y1 + 4, anchor=tk.NW, text=str(len(self.regions)),
                fill=self._ACC, font=('Consolas', 10, 'bold')))
            self.status_var.set(f'已标记 {len(self.regions)} 个区域')
        else:
            self.canvas.delete(self.drag_rect)
        self.drag_rect = None

    def clear_regions(self):
        self._session_epoch += 1
        for rid in self.region_rects + self.canvas_overlays:
            self.canvas.delete(rid)
        self.regions.clear()
        self.region_rects.clear()
        self.canvas_overlays.clear()
        self._prev_thumbs.clear()
        self._region_last_change_at.clear()
        self._region_last_submit_at.clear()
        self._region_last_submit_thumb.clear()
        self._display_cache.clear()
        self._ai_pending.clear()
        self._ai_batch_running = False
        self.overlay.clear()
        # 清空待显示 OCR 结果队列，防止“清理后旧结果回灌”
        try:
            while True:
                self._ocr_result_q.get_nowait()
        except queue.Empty:
            pass
        try:
            while True:
                self._ai_req_q.get_nowait()
        except queue.Empty:
            pass
        try:
            while True:
                self._ai_done_q.get_nowait()
        except queue.Empty:
            pass

    # ── 快速识别主路径（主线程，< 1ms）────────────────────────────────────────
    def _run_fast_path(self, img: Image.Image, force: bool = False) -> bool:
        """
        对每个区域执行: 差分 → L1精确哈希 → L2模糊哈希 → 占位+异步OCR。
        主线程调用，不阻塞界面。
        """
        if self._ocr_mode.get() == MODE_WECHAT:
            if not self._ensure_wechat_ready(interactive=False):
                return False

        epoch = self._session_epoch
        submitted = 0
        now = time.monotonic()
        for i, (ox1, oy1, ox2, oy2) in enumerate(self.regions):
            crop = img.crop((ox1, oy1, ox2, oy2))

            # 1. 差分检测：内容未变则沿用缓存，跳过
            thumb = make_thumbnail(crop)
            prev_thumb = self._prev_thumbs.get(i)
            if prev_thumb is None:
                self._prev_thumbs[i] = thumb
                self._region_last_change_at[i] = now
            elif is_changed(prev_thumb, thumb):
                # 内容刚变化：先记时间，等待稳定后再 OCR，避免 123->1234 连续重识别
                self._prev_thumbs[i] = thumb
                self._region_last_change_at[i] = now
                continue

            last_change = self._region_last_change_at.get(i, now)
            if (not force) and (now - last_change < self._ocr_stable_delay_s):
                continue
            last_submit_thumb = self._region_last_submit_thumb.get(i)
            last_submit_at = self._region_last_submit_at.get(i, 0.0)
            if (not force) and last_submit_thumb == thumb and (now - last_submit_at) < self._ocr_retry_same_thumb_s:
                continue

            # 2. L1 精确哈希
            h1  = l1_hash(crop)
            hit = self.kb.lookup_l1(h1)
            if hit is not None:
                self._display_cache[i] = (ox1, oy1, ox2, hit)
                continue

            # 3. L2 模糊哈希
            h2  = l2_hash(crop)
            hit = self.kb.lookup_l2(h2)
            if hit is not None:
                display, jp_key = hit
                self.kb.add_l1_hash(jp_key, h1)   # 升级写入 L1
                self._display_cache[i] = (ox1, oy1, ox2, display)
                continue

            # 4. 全未命中：占位符 + 异步 OCR（主线程到此结束）
            self._display_cache[i] = (ox1, oy1, ox2, PLACEHOLDER)

            def make_cb(idx, ox1_, oy1_, ox2_, key1, key2, epoch_):
                def on_done(key, raw_text, _img):
                    if epoch_ != self._session_epoch:
                        return
                    # OCR 失败或识别为空：清除占位符，避免“识别中...”永久展示
                    if not raw_text:
                        self._ocr_result_q.put((epoch_, idx, None))
                        return
                    # 先精确查表
                    trans = self.kb.lookup_text(raw_text)
                    canonical = raw_text
                    if trans is None:
                        # 新词条：add_entry 内部进行文本编辑距离去重，返回实际使用的 canonical key
                        canonical = self.kb.add_entry(raw_text, '', l1_key=key1, l2=key2)
                        trans = self.kb.lookup_text(canonical)
                        display = trans if trans else canonical
                    elif trans:
                        display = trans
                    else:
                        display = raw_text
                    # 可选：AI 批量翻译（不阻塞 OCR 回调线程）
                    if self._ai_svc.enabled and (trans is None or trans == ''):
                        self._ai_req_q.put(
                            (epoch_, canonical, raw_text, idx, ox1_, oy1_, ox2_)
                        )
                    self._ocr_result_q.put((epoch_, idx, (ox1_, oy1_, ox2_, display)))
                return on_done

            queued = self._ocr_svc.submit(h1, crop.copy(),
                                          make_cb(i, ox1, oy1, ox2, h1, h2, epoch),
                                          mode=self._ocr_mode.get())
            if queued:
                self._region_last_submit_thumb[i] = thumb
                self._region_last_submit_at[i] = now
                submitted += 1
        if submitted == 0 and not self._display_cache:
            self.status_var.set('未提交识别任务（区域未变化或队列繁忙）')
        return True

    def _refresh_display(self) -> None:
        """从 display_cache 重绘画布翻译条和悬浮窗。"""
        if not self.screenshot_img:
            return
        items = [it for it in self._display_cache.values()
                 if it and len(it) == 4 and str(it[3]).strip()]
        self._draw_canvas_results(items)
        iw, ih = self.screenshot_img.size
        self.overlay.update_texts(items, iw, ih)

    def _draw_canvas_results(self, canvas_items: list):
        for rid in self.canvas_overlays:
            self.canvas.delete(rid)
        self.canvas_overlays.clear()

        for ox1, oy1, ox2, text in canvas_items:
            if not str(text).strip():
                continue
            cx1 = int(ox1 * self.scale)
            cy1 = int(oy1 * self.scale)
            cx2 = int(ox2 * self.scale)
            cpw = max(6, cx2 - cx1 - 6)
            lines = max(1, (len(text) * 11) // max(1, cpw) + 1)
            bh    = lines * 18 + 6
            bg  = self.canvas.create_rectangle(cx1, cy1, cx2, cy1 + bh,
                                               fill='#131a26', outline='#445066')
            txt = self.canvas.create_text(cx1 + 3, cy1 + 3, anchor=tk.NW,
                                          text=text, fill='#e7eaf0',
                                          font=('Microsoft YaHei', 10),
                                          width=cpw)
            self.canvas_overlays += [bg, txt]

    # ── 单次识别 ──────────────────────────────────────────────────────────────
    def ocr_once(self):
        if not self.screenshot_img:
            messagebox.showwarning('提示', '请先截图')
            return
        if not self.regions:
            messagebox.showwarning('提示', '请先框选区域')
            return
        if self._ocr_mode.get() == MODE_WECHAT and not self._ensure_wechat_ready(interactive=True):
            return
        ok = self._run_fast_path(self.screenshot_img, force=True)
        if not ok:
            messagebox.showwarning('识别未执行', self.status_var.get())
            return
        self._refresh_display()
        self._kb_lbl.config(text=self._kb_text())
        self.status_var.set(f'识别中（哈希命中即时显示，OCR后台运行）— 知识库 {len(self.kb)} 条')

    # ── 实时模式 ──────────────────────────────────────────────────────────────
    def toggle_rt(self):
        if self.running:
            self.running = False
            self._cancel_rt_timer()
            self.rt_btn.config(text='开始实时', bg=self._PRP)
            self.status_var.set('实时已停止')
        else:
            if not self.regions:
                messagebox.showwarning('提示', '请先截图并框选区域')
                return
            self.running = True
            self._cancel_rt_timer()
            self.rt_btn.config(text='停止实时', bg=self._BTN_ERR)
            self.overlay.show()
            self._rt_fire()

    def _rt_fire(self):
        if not self.running:
            return

        def worker():
            try:
                img = self.capture_svc.capture()   # ~15ms，仅截图
                self._q.put(('screenshot', img))
            except Exception as e:
                self._q.put(('err', str(e)))

        threading.Thread(target=worker, daemon=True).start()

    def _poll(self):
        # 1. 消费异步 OCR 结果（worker→主线程）
        needs_refresh = False
        try:
            while True:
                epoch, idx, item = self._ocr_result_q.get_nowait()
                if epoch != self._session_epoch:
                    continue
                if item is None:
                    self._display_cache.pop(idx, None)
                else:
                    self._display_cache[idx] = item
                needs_refresh = True
        except queue.Empty:
            pass
        if needs_refresh:
            self._refresh_display()
            self._kb_lbl.config(text=self._kb_text())
        # 1.1 汇总并执行 AI 批处理
        self._drain_ai_requests()
        self._maybe_start_ai_batch()
        self._drain_ai_done()

        # 2. 消费截图队列（实时模式）
        msg = None
        try:
            while True:
                msg = self._q.get_nowait()  # 只处理最新一帧，避免积压
        except queue.Empty:
            pass
        if msg is not None:
            if msg[0] == 'screenshot':
                keep_geo = getattr(self, '_last_normal_geometry', self.root.geometry())
                img = msg[1]
                self.screenshot_img = img
                self._show_image(img)
                self.root.after_idle(lambda g=keep_geo: self._restore_root_geometry(g))
                self._run_fast_path(img)   # 差分+哈希，< 1ms
                self._refresh_display()
                self._kb_lbl.config(text=self._kb_text())
                self.status_var.set(f'实时更新 — 知识库 {len(self.kb)} 条')
            elif msg[0] == 'err':
                self.status_var.set(f'错误: {msg[1]}')
            if self.running:
                self._request_next_rt()

        self.root.after(50, self._poll)   # 50ms 轮询，OCR结果最迟延迟 50ms 显示

    # ── 知识库编辑窗口 ────────────────────────────────────────────────────────
    def show_kb(self):
        win = tk.Toplevel(self.root)
        win.title(f'知识库  ({len(self.kb)} 条)')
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
            if sel and messagebox.askyesno('确认', '删除此条目？'):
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
        tk.Label(bf, text='（空值 = 待翻译，识别时显示原文）',
                 bg=self._BG, fg='#445', font=('', 9)).pack(side=tk.RIGHT, padx=4)
        refresh()
