"""
OCR 服务 v4 - EasyOCR + 微信OCR 异步队列。

架构:
  主线程 submit() 立即返回（非阻塞）。
  后台 worker 线程共用 EasyOCR 单例（推理调用已序列化）。
  可选微信OCR模式（wechat-ocr），串行调用本地 WeChatOCR 引擎。
  OCR 完成后触发 on_done(key, raw_text, img) 回调（在 worker 线程中调用）。
  相同 hash key 的任务自动去重，不重复投递。
  队列满时丢弃（宁可丢，不阻塞主线程）。
"""
import glob
import os
import queue
import re
import sys
import tempfile
import threading
import time
import unicodedata
from PIL import Image, ImageEnhance, ImageOps, ImageStat

PLACEHOLDER  = '识别中...'
MODE_NORMAL  = 'normal'
MODE_PRECISE = 'precise'
MODE_WECHAT  = 'wechat'

# ── 预处理公共参数 ──────────────────────────────────────────────────────────────────────────────
_MIN_SIDE       = 80
_SCALE_TARGET   = 320    # 普通模式短边最小 320px
_SCALE_TARGET_RT = 256   # 实时模式短边目标（更快）
_P_SCALE_TARGET = 640    # 高精度模式 640px
_CONF_THRESHOLD = 0.35   # EasyOCR 置信度过滤阈值；低于此值的识别结果视为噪声丢弃
_MAX_LONG       = 960    # EasyOCR 输入图最大长边（超出则等比缩小），防止宽文字框放大后过大
_WECHAT_TIMEOUT = 8.0    # 微信 OCR 单张图超时（秒）
_WECHAT_CONNECT_TIMEOUT = 6.0


def _preprocess_easyocr(
    img: Image.Image,
    target_short: int,
    force_invert: bool | None = None,
) -> Image.Image:
    """
    EasyOCR 专用预处理：
    1. 短边放大到 target_short
    2. 灰度化 → 深色背景自动反色（CRAFT 在浅底深字上检测更稳定）
    3. 轻度对比度增强（保留灰度梯度，不做 Otsu 二值化）
       EasyOCR 的 CRAFT 网络需要灰度梯度信息来定位文字区域；
       纯二值化会破坏边缘梯度，降低检测率。
    """
    w, h = img.size
    short = min(w, h)
    long  = max(w, h)
    if short < target_short:
        scale = target_short / max(short, 1)
        scale = min(scale, _MAX_LONG / max(long, 1))  # 同时限制长边不超过 _MAX_LONG
        if scale > 1.0:
            img = img.resize((round(w * scale), round(h * scale)), Image.LANCZOS)
    elif long > _MAX_LONG:
        scale = _MAX_LONG / long  # 大图主动缩小
        img = img.resize((round(w * scale), round(h * scale)), Image.LANCZOS)
    gray = img.convert('L')
    auto_invert = ImageStat.Stat(gray).mean[0] < 127
    do_invert = auto_invert if force_invert is None else bool(force_invert)
    if do_invert:
        gray = ImageOps.invert(gray)
    gray = ImageEnhance.Contrast(gray).enhance(1.5)
    return gray.convert('RGB')

# ── EasyOCR 单例（权重共享，只下载一次）────────────────────────────────
_easyocr_reader     = None
_easyocr_lock       = threading.Lock()
_easyocr_ready      = threading.Event()   # 成功初始化后置位
_easyocr_failed     = threading.Event()   # 初始化失败后置位（可被 clear 后重试）
_easyocr_infer_lock = threading.Lock()    # 序列化推理调用（EasyOCR 非线程安全）


def _get_easyocr(timeout: float = 0):
    """返回全局 EasyOCR Reader 单例。

    timeout=0  → 非阻塞，未就绪返回 None
    timeout>0  → 最多等待该秒数后返回
    内部调用 _init_easyocr() 副作用：首次后内部只读 _easyocr_reader。
    """
    if _easyocr_failed.is_set():
        return None
    return _easyocr_reader if _easyocr_ready.wait(timeout=timeout) else None


def _init_easyocr(status_cb=None):
    """初始化全局 EasyOCR Reader（只运行一次，重入无效）。

    模型目录优先级：
      1. EASYOCR_MODEL_DIR 环境变量（已手动下载模型放这里）
      2. 默认 ~/.EasyOCR/model/（EasyOCR 自动下载）

    手动预放模型文件：
      craft_mlt_25k.pth       (文字检测, ~50MB)
      japanese_g2.pth         (日语识别, ~45MB)
    """
    global _easyocr_reader
    if _easyocr_ready.is_set():
        return
    with _easyocr_lock:
        if _easyocr_ready.is_set():  # double-check
            return
        _easyocr_failed.clear()  # 本次尝试开始，清除旧失败标记
        cb = status_cb or (lambda _: None)
        import easyocr
        model_dir = os.environ.get('EASYOCR_MODEL_DIR') or None
        cb(f'EasyOCR 初始化中（{model_dir or "默认目录"}）…')
        try:
            try:
                _easyocr_reader = easyocr.Reader(
                    ['ja'], gpu=True, verbose=False,
                    model_storage_directory=model_dir,
                    download_enabled=True,
                )
            except Exception:
                _easyocr_reader = easyocr.Reader(
                    ['ja'], gpu=False, verbose=False,
                    model_storage_directory=model_dir,
                    download_enabled=True,
                )
            cb('EasyOCR 就绪 ✔')
            _easyocr_ready.set()  # 仅成功时置位
        except Exception as _e:
            _easyocr_reader = None
            _easyocr_failed.set()  # 失败时置失败标记，不置 ready
            cb(f'EasyOCR 初始化失败：{_e}')


def _clean_ocr_text(text: str) -> str:
    t = unicodedata.normalize('NFKC', text or '')
    t = t.replace('\r', '\n')
    t = re.sub(r'[ \t]+', ' ', t)
    t = re.sub(r'\n{3,}', '\n\n', t).strip()
    if not t:
        return ''

    # 场景1：去掉前缀抖动（如“初始耐久值32 【文火慢炖】：”）
    m_round = re.search(r'第\s*\d+\s*回合开始时', t)
    if m_round and 0 < m_round.start() <= 48:
        t = t[m_round.start():].strip()
    else:
        m_colon = re.search(r'[:：]', t)
        if m_colon and m_colon.start() <= 36:
            left = t[: m_colon.start() + 1]
            right = t[m_colon.end():].strip()
            if right and len(right) >= 14 and re.search(r'(回合|若|如果|当|盟约|战场|攻撃|防御)', right):
                if re.search(r'(初始|耐久|体力|HP|【.+】)', left):
                    t = right

    return t.strip(' |')


def _safe_bbox_rect(bbox):
    try:
        xs = [float(p[0]) for p in bbox]
        ys = [float(p[1]) for p in bbox]
        x1, x2 = min(xs), max(xs)
        y1, y2 = min(ys), max(ys)
        if x2 <= x1 or y2 <= y1:
            return None
        return (x1, y1, x2, y2)
    except Exception:
        return None


def _layout_segments_to_text(segments: list[dict]) -> str:
    if not segments:
        return ''
    items = []
    for s in segments:
        txt = str(s.get('text', '')).strip()
        if not txt:
            continue
        x1, y1, x2, y2 = s['x1'], s['y1'], s['x2'], s['y2']
        h = max(1.0, y2 - y1)
        items.append({'text': txt, 'x1': x1, 'y1': y1, 'x2': x2, 'y2': y2, 'yc': (y1 + y2) * 0.5, 'h': h})
    if not items:
        return ''

    items.sort(key=lambda x: (x['yc'], x['x1']))
    lines = []
    for it in items:
        hit = None
        for line in lines:
            tol = max(8.0, line['h'] * 0.6, it['h'] * 0.6)
            if abs(it['yc'] - line['yc']) <= tol:
                hit = line
                break
        if hit is None:
            lines.append({'yc': it['yc'], 'h': it['h'], 'items': [it]})
        else:
            hit['items'].append(it)
            n = len(hit['items'])
            hit['yc'] = ((hit['yc'] * (n - 1)) + it['yc']) / n
            hit['h'] = max(hit['h'], it['h'])

    lines.sort(key=lambda l: l['yc'])
    line_texts = []
    for line in lines:
        row = sorted(line['items'], key=lambda x: x['x1'])
        pieces = []
        prev = None
        for cur in row:
            if prev is not None:
                gap = cur['x1'] - prev['x2']
                short_pair = len(prev['text']) <= 4 and len(cur['text']) <= 4
                # 场景2：并排短名强制分隔，避免“远山夕能天使”粘连
                if gap >= max(10.0, line['h'] * 1.0):
                    pieces.append('\n' if short_pair else ' ')
                elif gap >= max(4.0, line['h'] * 0.35):
                    pieces.append(' ')
            pieces.append(cur['text'])
            prev = cur
        txt = ''.join(pieces).strip()
        if txt:
            line_texts.append(txt)

    return _clean_ocr_text('\n'.join(line_texts))


def _easyocr_to_text(results, conf_thresh: float = _CONF_THRESHOLD) -> str:
    """
    把 EasyOCR readtext 返回的 [(bbox, text, conf), ...] 按 Y 坐标拼成字符串。
    过滤置信度低于 conf_thresh 的结果（噪声 / 背景识别错误）。
    """
    if not results:
        return ''
    filtered = [r for r in results if r[2] >= conf_thresh]
    if not filtered:
        return ''
    segs = []
    plain = []
    for r in filtered:
        txt = str(r[1]).strip()
        if not txt:
            continue
        rect = _safe_bbox_rect(r[0])
        if rect is None:
            plain.append(txt)
            continue
        x1, y1, x2, y2 = rect
        segs.append({'text': txt, 'x1': x1, 'y1': y1, 'x2': x2, 'y2': y2})
    if segs:
        return _layout_segments_to_text(segs)
    return _clean_ocr_text('\n'.join(plain))


def _latest_file(pattern: str) -> str | None:
    files = [p for p in glob.glob(pattern) if os.path.isfile(p)]
    if not files:
        return None
    return max(files, key=os.path.getmtime)


def _is_valid_wechat_dir(path: str) -> bool:
    if not path or not os.path.isdir(path):
        return False
    has_mojo = (
        os.path.isfile(os.path.join(path, 'mmmojo_64.dll'))
        or os.path.isfile(os.path.join(path, 'mmmojo.dll'))
    )
    if not has_mojo:
        return False
    # 兼容新版微信（Weixin.exe 可能在父目录）
    has_local_host = (
        os.path.isfile(os.path.join(path, 'WeChat.exe'))
        or os.path.isfile(os.path.join(path, 'Weixin.exe'))
    )
    parent = os.path.dirname(path.rstrip('\\/'))
    has_parent_host = (
        os.path.isfile(os.path.join(parent, 'WeChat.exe'))
        or os.path.isfile(os.path.join(parent, 'Weixin.exe'))
    ) if parent else False
    return has_local_host or has_parent_host


def _find_wechat_paths() -> tuple[str | None, str | None]:
    """
    自动探测微信 OCR 所需路径。
    可通过环境变量覆盖：
      WECHAT_OCR_EXE = WeChatOCR.exe 绝对路径
      WECHAT_DIR     = 微信版本目录（含 WeChat.exe）
    """
    exe = os.environ.get('WECHAT_OCR_EXE', '').strip()
    wechat_dir = os.environ.get('WECHAT_DIR', '').strip()

    if exe and not os.path.isfile(exe):
        exe = ''
    if wechat_dir and not _is_valid_wechat_dir(wechat_dir):
        wechat_dir = ''

    if not exe:
        appdata = os.environ.get('APPDATA', '')
        if appdata:
            pattern = os.path.join(
                appdata, 'Tencent', 'WeChat', 'XPlugin', 'Plugins',
                'WeChatOCR', '*', 'extracted', 'WeChatOCR.exe'
            )
            exe = _latest_file(pattern) or ''

    if not wechat_dir:
        roots = [
            os.path.join(os.environ.get('ProgramFiles', ''), 'Tencent', 'WeChat'),
            os.path.join(os.environ.get('ProgramFiles(x86)', ''), 'Tencent', 'WeChat'),
        ]
        candidates: list[str] = []
        for root in roots:
            if not root or not os.path.isdir(root):
                continue
            # 根目录直接有 WeChat.exe
            if _is_valid_wechat_dir(root):
                candidates.append(root)
            # 或版本子目录有 WeChat.exe
            for name in os.listdir(root):
                sub = os.path.join(root, name)
                if _is_valid_wechat_dir(sub):
                    candidates.append(sub)
        if candidates:
            wechat_dir = max(candidates, key=os.path.getmtime)

    return (exe or None), (wechat_dir or None)


def diagnose_wechat_ocr() -> tuple[bool, str]:
    """返回 (是否可用, 诊断信息)。"""
    # 优先 wx-ocr：自带 WeChatOCR.exe + mmmojo，适配微信4.x目录结构更稳定
    try:
        import wx_ocr  # type: ignore
        _ = wx_ocr
        return (True, '微信OCR可用（wx-ocr 后端）')
    except Exception:
        pass

    # 回退 wechat-ocr（依赖本机微信 OCR 文件）
    try:
        import wechat_ocr  # type: ignore
        _ = wechat_ocr
    except Exception:
        return (
            False,
            f'当前解释器缺少 wx_ocr / wechat_ocr：{sys.executable}；请执行 `python -m pip install wx-ocr`'
        )

    exe_path, wechat_dir = _find_wechat_paths()
    if not exe_path:
        wxocr = os.path.join(
            os.environ.get('APPDATA', ''),
            'Tencent', 'xwechat', 'XPlugin', 'plugins', 'WeChatOcr'
        )
        has_wxocr_dll = bool(glob.glob(os.path.join(wxocr, '*', 'extracted', 'wxocr.dll')))
        if has_wxocr_dll:
            return (
                False,
                '检测到 wxocr.dll（微信4.x新结构），但未找到 WeChatOCR.exe；当前 wechat-ocr 包无法直接使用该结构。'
            )
        return (
            False,
            '未找到 WeChatOCR.exe（请先安装并登录微信，或设置 WECHAT_OCR_EXE）'
        )
    if not wechat_dir:
        return (
            False,
            '未找到有效微信版本目录（需包含 mmmojo_64.dll，且同级或上级有 WeChat.exe/Weixin.exe；或设置 WECHAT_DIR）'
        )
    return (True, f'微信OCR可用：{exe_path} | {wechat_dir}')


def _wechat_item_rect(item: dict):
    # 常见多边形字段
    for key in ('box', 'bbox', 'polygon', 'points', 'pos', 'position', 'location'):
        val = item.get(key)
        if isinstance(val, list) and len(val) >= 4:
            rect = _safe_bbox_rect(val[:4])
            if rect is not None:
                return rect
        if isinstance(val, dict):
            x = val.get('x', val.get('left'))
            y = val.get('y', val.get('top'))
            w = val.get('w', val.get('width'))
            h = val.get('h', val.get('height'))
            r = val.get('right')
            b = val.get('bottom')
            try:
                if x is not None and y is not None and w is not None and h is not None:
                    x1 = float(x)
                    y1 = float(y)
                    x2 = x1 + float(w)
                    y2 = y1 + float(h)
                    if x2 > x1 and y2 > y1:
                        return (x1, y1, x2, y2)
                if x is not None and y is not None and r is not None and b is not None:
                    x1 = float(x)
                    y1 = float(y)
                    x2 = float(r)
                    y2 = float(b)
                    if x2 > x1 and y2 > y1:
                        return (x1, y1, x2, y2)
            except Exception:
                pass

    # 常见平铺字段
    try:
        x = item.get('x', item.get('left'))
        y = item.get('y', item.get('top'))
        w = item.get('w', item.get('width'))
        h = item.get('h', item.get('height'))
        if x is not None and y is not None and w is not None and h is not None:
            x1 = float(x)
            y1 = float(y)
            x2 = x1 + float(w)
            y2 = y1 + float(h)
            if x2 > x1 and y2 > y1:
                return (x1, y1, x2, y2)
    except Exception:
        pass
    return None


def _extract_wechat_text(results) -> str:
    """
    从 wechat-ocr 回调结果中提取识别文本。
    兼容常见结构：
      {"ocrResult":[{"text":"..."}, ...]}
      {"result":[{"ocrText":"..."}]}
    """
    if not results:
        return ''

    buckets = []
    if isinstance(results, dict):
        for key in ('ocrResult', 'ocr_result', 'result', 'data', 'items'):
            val = results.get(key)
            if isinstance(val, list):
                buckets.extend(val)
    elif isinstance(results, list):
        buckets = results

    texts = []
    segs = []
    for item in buckets:
        if not isinstance(item, dict):
            continue
        txt = (
            item.get('text')
            or item.get('ocrText')
            or item.get('label')
            or item.get('value')
            or ''
        )
        txt = str(txt).strip()
        if txt:
            texts.append(txt)
            rect = _wechat_item_rect(item)
            if rect is not None:
                x1, y1, x2, y2 = rect
                segs.append({'text': txt, 'x1': x1, 'y1': y1, 'x2': x2, 'y2': y2})

    if segs:
        return _layout_segments_to_text(segs)
    return _clean_ocr_text('\n'.join(texts))


class _WeChatOCRClient:
    """wechat-ocr 同步封装（外部通过全局锁串行调用）。"""

    def __init__(self, status_cb=None):
        self._cb = status_cb or (lambda _: None)
        self._event = threading.Event()
        self._text = ''
        self._active_img = ''
        self._lock = threading.Lock()
        self._started = False

        try:
            from wechat_ocr.ocr_manager import OcrManager  # type: ignore
        except Exception as e:
            raise RuntimeError(
                f'未安装 wechat-ocr: {e}。请先执行: pip install wechat-ocr'
            ) from e

        exe_path, wechat_dir = _find_wechat_paths()
        if not exe_path or not wechat_dir:
            raise RuntimeError(
                '未找到微信 OCR 路径。请设置环境变量 WECHAT_OCR_EXE 和 WECHAT_DIR。'
            )

        self._manager = OcrManager(wechat_dir)
        self._manager.SetExePath(exe_path)
        self._manager.SetUsrLibDir(wechat_dir)
        self._manager.SetOcrResultCallback(self._on_result)
        self._cb(f'微信OCR路径: {exe_path} | 微信目录: {wechat_dir}')

    def _on_result(self, img_path: str, results: dict):
        with self._lock:
            # 串行执行时仅消费当前任务的回调
            if self._active_img and img_path != self._active_img:
                return
            self._text = _extract_wechat_text(results)
            self._event.set()

    def _ensure_started(self):
        if self._started:
            return
        self._manager.StartWeChatOCR()
        self._started = True
        self._cb('微信OCR就绪 ✔')

    def ocr(self, img: Image.Image, timeout: float = _WECHAT_TIMEOUT) -> str:
        self._ensure_started()
        # wechat-ocr 库内部 DoOCRTask 会无限等待连接，这里先做可控超时
        waited = 0.0
        while not self._manager.m_connect_state.value and waited < _WECHAT_CONNECT_TIMEOUT:
            time.sleep(0.1)
            waited += 0.1
        if not self._manager.m_connect_state.value:
            self._cb('微信OCR连接超时，请确认路径和微信版本目录（需包含 mmmojo_64.dll）')
            return ''

        with tempfile.NamedTemporaryFile(suffix='.png', delete=False) as tf:
            img_path = tf.name
        try:
            img.save(img_path, format='PNG')
            with self._lock:
                self._active_img = img_path
                self._text = ''
                self._event.clear()
            self._manager.DoOCRTask(img_path)
            done = self._event.wait(timeout=timeout)
            if not done:
                self._cb('微信OCR超时，返回空结果')
                return ''
            with self._lock:
                return self._text.strip()
        finally:
            with self._lock:
                self._active_img = ''
            try:
                os.remove(img_path)
            except OSError:
                pass


class _WxOCRClient:
    """wx-ocr 同步封装（自带 wco_data，无需本机 WeChatOCR.exe）。"""

    def __init__(self, status_cb=None):
        self._cb = status_cb or (lambda _: None)
        try:
            from wx_ocr import ocr as wxocr_ocr  # type: ignore
        except Exception as e:
            raise RuntimeError(
                f'未安装 wx-ocr: {e}。请先执行: pip install wx-ocr'
            ) from e
        self._ocr = wxocr_ocr
        self._cb('微信OCR后端: wx-ocr ✔')

    def ocr(self, img: Image.Image, timeout: float = _WECHAT_TIMEOUT) -> str:
        with tempfile.NamedTemporaryFile(suffix='.png', delete=False) as tf:
            img_path = tf.name
        try:
            img.save(img_path, format='PNG')
            # wx-ocr API: return_text_only=True + format_text=True => str
            text = self._ocr(img_path, return_text_only=True, format_text=True)
            return str(text).strip()
        finally:
            try:
                os.remove(img_path)
            except OSError:
                pass


_wechat_client = None
_wechat_init_lock = threading.Lock()
_wechat_infer_lock = threading.Lock()


def _get_wechat_client(status_cb=None):
    global _wechat_client
    if _wechat_client is not None:
        return _wechat_client
    with _wechat_init_lock:
        if _wechat_client is None:
            # 优先 wx-ocr（兼容微信4.x），失败后再回退 wechat-ocr
            try:
                _wechat_client = _WxOCRClient(status_cb=status_cb)
            except Exception:
                _wechat_client = _WeChatOCRClient(status_cb=status_cb)
    return _wechat_client


class AsyncOCRService:
    _WORKERS   = 2   # worker 线程数，每个持有独立模型实例
    _MAX_QUEUE = 20  # 队列满时丢弃新任务

    def __init__(self, status_cb=None):
        """
        status_cb(msg: str) — 模型加载状态回调，在后台线程中调用。
        如需更新 UI，调用方应自行用 root.after(0, ...) 调度到主线程。
        """
        self._cb           = status_cb or (lambda msg: None)
        self._pending      = set()
        self._lock         = threading.Lock()
        self._queue: queue.Queue = queue.Queue(maxsize=self._MAX_QUEUE)
        self._ready        = threading.Event()   # 第一个 worker MangaOCR 就绪后置位
        self._easy_warming = False

        # 立即启动 EasyOCR 初始化（所有 worker 共用同一个单例）
        threading.Thread(target=self._preload_easyocr, daemon=True,
                         name='ocr-easy-init').start()
        for i in range(self._WORKERS):
            threading.Thread(target=self._worker, daemon=True,
                             name=f'ocr-worker-{i}').start()

    # ── EasyOCR 预热（启动时自动触发；UI 可在失败后调用重试）────────────────
    def warmup_easyocr(self):
        """允许 UI 重试 EasyOCR 初始化（加载失败后可再次调用）。"""
        if _easyocr_ready.is_set():
            return
        with self._lock:
            if self._easy_warming:
                return
            self._easy_warming = True
        threading.Thread(target=self._preload_easyocr, daemon=True,
                         name='ocr-easy-warm').start()

    def diagnose_wechat(self) -> tuple[bool, str]:
        return diagnose_wechat_ocr()

    def _preload_easyocr(self):
        try:
            _init_easyocr(status_cb=self._cb)
        except Exception as e:
            self._cb(f'EasyOCR 加载失败: {e}')
        finally:
            with self._lock:
                self._easy_warming = False  # 无论成败都清除，允许下次重试

    # ── 提交任务 ──────────────────────────────────────────────────────────────
    def submit(self, key: str, img: Image.Image, on_done,
               mode: str = MODE_NORMAL, fast: bool = False) -> bool:
        """
        非阻塞投递。
        mode: MODE_NORMAL（默认）/ MODE_PRECISE（高精度）/ MODE_WECHAT（微信OCR）。
        on_done(key, raw_text, img) 在 worker 线程中调用。
        返回 False 表示任务被丢弃（重复 key 或队列已满）。
        """
        with self._lock:
            if key in self._pending:
                return False
            try:
                self._queue.put_nowait((key, img.copy(), on_done, mode, bool(fast)))
            except queue.Full:
                return False
            self._pending.add(key)
        return True

    @property
    def has_pending(self) -> bool:
        return bool(self._pending)

    # ── Worker ────────────────────────────────────────────────────────────────
    def _worker(self):
        # EasyOCR 改为按需懒加载：微信模式不依赖 EasyOCR 初始化结果
        reader = None
        import numpy as np
        while True:
            key, img, on_done, mode, fast = self._queue.get()
            try:
                if min(img.width, img.height) < _MIN_SIDE:
                    on_done(key, '', img)
                    continue
                if mode == MODE_WECHAT:
                    with _wechat_infer_lock:
                        client = _get_wechat_client(status_cb=self._cb)
                        text = client.ocr(img)
                else:
                    if reader is False:
                        if _easyocr_ready.is_set():
                            reader = None  # 重试已成功，下次循环重新获取
                        else:
                            on_done(key, '', img)
                            continue
                    if reader is None:
                        reader = _get_easyocr(timeout=300)
                        if reader is None:
                            self._cb('EasyOCR 加载超时，返回空结果')
                            on_done(key, '', img)
                            reader = False  # 不再重试，后续任务快速跳过
                            continue
                        if not self._ready.is_set():
                            self._ready.set()
                            self._cb('EasyOCR 就绪 ✔')
                    target = _P_SCALE_TARGET if mode == MODE_PRECISE else (_SCALE_TARGET_RT if fast else _SCALE_TARGET)
                    # 首轮：自动极性 + 常规阈值
                    processed = _preprocess_easyocr(img, target, force_invert=None)
                    arr = np.array(processed)
                    with _easyocr_infer_lock:
                        results = reader.readtext(arr, detail=1, paragraph=False)
                    text = _easyocr_to_text(results, conf_thresh=_CONF_THRESHOLD)

                    # 兜底1：有结果但置信度偏低，放宽阈值再拼一次
                    if not text and results:
                        text = _easyocr_to_text(results, conf_thresh=0.20)

                    # 兜底2：首轮仍为空时，尝试“反极性 + 更大尺度”
                    # 实时模式下跳过该轮，以换取低延迟；单次/重识别仍保留完整兜底。
                    if (not text) and (not fast):
                        auto_invert = ImageStat.Stat(img.convert('L')).mean[0] < 127
                        fallback_target = max(target, int(target * 1.25))
                        processed2 = _preprocess_easyocr(
                            img, fallback_target, force_invert=(not auto_invert)
                        )
                        arr2 = np.array(processed2)
                        with _easyocr_infer_lock:
                            results2 = reader.readtext(arr2, detail=1, paragraph=False)
                        text = _easyocr_to_text(results2, conf_thresh=0.20)
                on_done(key, text, img)
            except Exception as e:
                self._cb(f'OCR 失败: {e}')
                try:
                    on_done(key, '', img)
                except Exception:
                    pass
            finally:
                with self._lock:
                    self._pending.discard(key)
