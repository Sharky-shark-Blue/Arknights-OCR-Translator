"""
窗口捕获服务 — 直接截取 PC 窗口（MuMu / 其他模拟器），无需 ADB。

mss 直接读显存映射，速度 ~30ms vs ADB ~1.5s。
"""
import mss
import win32gui
try:
    import win32ui
except Exception:
    win32ui = None
from PIL import Image
import ctypes

# 自动检测的模拟器窗口关键词（不区分大小写）
_EMULATOR_KEYWORDS = ['mumu', 'mumuplayer', 'ldplayer', 'bluestacks', 'noxplayer', '夜神', 'nox']

# 跳过这些纯内部/后台窗口（如 MuMuNxDevice），不做主窗口候选
_SKIP_SUFFIXES = ['nxdevice', 'nxbackend', 'nxservice']

# 各模拟器的渲染子窗口类名 → 优先截取，可跳过工具栏
_RENDER_CLASSES = {
    'nemuwin',            # MuMu Player（网易）
    'rendernativewindow', # LDPlayer
    'ldjoyrenderview',    # LDPlayer 旧版
    'bs window',          # BlueStacks
    'bstk user main',     # BlueStacks 5
}

CAP_AUTO_PW = 'auto_pw'
CAP_AUTO_MSS = 'auto_mss'
CAP_PW_ONLY = 'pw_only'
CAP_MSS_ONLY = 'mss_only'
_CAPTURE_MODES = {CAP_AUTO_PW, CAP_AUTO_MSS, CAP_PW_ONLY, CAP_MSS_ONLY}


def _find_render_child(hwnd: int) -> 'int | None':
    """返回模拟器内最大渲染子窗口的 hwnd；找不到返回 None。"""
    best, best_area = None, 0

    def _cb(child, _):
        nonlocal best, best_area
        try:
            cname = win32gui.GetClassName(child).lower()
            r     = win32gui.GetClientRect(child)
            area  = r[2] * r[3]
            if cname in _RENDER_CLASSES and area > best_area:
                best, best_area = child, area
        except Exception:
            pass

    try:
        win32gui.EnumChildWindows(hwnd, _cb, None)
    except Exception:
        pass

    return best


class WindowCapture:
    """捕获指定 PC 窗口的屏幕内容。"""

    def __init__(self):
        self.hwnd:         int = 0
        self.title:        str = ''
        self._render_hwnd: int = 0   # 实际截图目标（可能是渲染子窗口）
        self._backend:     str = 'mss'
        self._capture_mode: str = CAP_AUTO_PW

    def set_capture_mode(self, mode: str) -> str:
        m = str(mode or '').strip().lower()
        if m not in _CAPTURE_MODES:
            m = CAP_AUTO_PW
        self._capture_mode = m
        return self._capture_mode

    @property
    def capture_mode(self) -> str:
        return self._capture_mode

    # ── 窗口发现 ──────────────────────────────────────────────────────────────
    @staticmethod
    def list_windows() -> list[tuple[int, str]]:
        """返回所有可见顶层窗口 [(hwnd, title), ...]，按标题排序。"""
        result = []

        def _cb(hwnd, _):
            if win32gui.IsWindowVisible(hwnd):
                t = win32gui.GetWindowText(hwnd)
                if t:
                    result.append((hwnd, t))

        win32gui.EnumWindows(_cb, None)
        return sorted(result, key=lambda x: x[1])

    @staticmethod
    def find_emulator() -> 'tuple[int, str] | None':
        """自动寻找模拟器主窗口，返回 (hwnd, title) 或 None。
        跳过纯后台设备窗口（如 MuMuNxDevice）。
        """
        for hwnd, title in WindowCapture.list_windows():
            tl = title.lower()
            if any(skip in tl for skip in _SKIP_SUFFIXES):
                continue
            if any(kw in tl for kw in _EMULATOR_KEYWORDS):
                return hwnd, title
        return None

    def set_window(self, hwnd: int) -> None:
        self.hwnd  = hwnd
        self.title = win32gui.GetWindowText(hwnd)
        # 自动找渲染子窗口（如 nemuwin），避免截到工具栏
        child = _find_render_child(hwnd)
        self._render_hwnd = child if child else hwnd

    # ── 截图 ──────────────────────────────────────────────────────────────────
    def _capture_with_printwindow(self, target: int, w: int, h: int) -> Image.Image | None:
        if win32ui is None:
            return None
        if w <= 0 or h <= 0:
            return None
        hwnd_dc = None
        mfc_dc = None
        save_dc = None
        bitmap = None
        try:
            hwnd_dc = win32gui.GetDC(target)
            if not hwnd_dc:
                return None
            mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
            save_dc = mfc_dc.CreateCompatibleDC()
            bitmap = win32ui.CreateBitmap()
            bitmap.CreateCompatibleBitmap(mfc_dc, w, h)
            save_dc.SelectObject(bitmap)
            # 先尝试仅客户端+完整内容；失败再降级。
            PW_CLIENTONLY = 0x00000001
            PW_RENDERFULLCONTENT = 0x00000002
            ok = ctypes.windll.user32.PrintWindow(
                int(target),
                int(save_dc.GetSafeHdc()),
                PW_CLIENTONLY | PW_RENDERFULLCONTENT,
            )
            if ok != 1:
                ok = ctypes.windll.user32.PrintWindow(
                    int(target),
                    int(save_dc.GetSafeHdc()),
                    PW_CLIENTONLY,
                )
            if ok != 1:
                return None
            bmp_info = bitmap.GetInfo()
            bmp_bits = bitmap.GetBitmapBits(True)
            img = Image.frombuffer(
                'RGB',
                (bmp_info['bmWidth'], bmp_info['bmHeight']),
                bmp_bits,
                'raw',
                'BGRX',
                0,
                1,
            )
            return img.copy()
        except Exception:
            return None
        finally:
            try:
                if bitmap is not None:
                    win32gui.DeleteObject(bitmap.GetHandle())
            except Exception:
                pass
            try:
                if save_dc is not None:
                    save_dc.DeleteDC()
            except Exception:
                pass
            try:
                if mfc_dc is not None:
                    mfc_dc.DeleteDC()
            except Exception:
                pass
            try:
                if hwnd_dc:
                    win32gui.ReleaseDC(target, hwnd_dc)
            except Exception:
                pass

    def _capture_with_mss(self, left: int, top: int, w: int, h: int) -> Image.Image | None:
        try:
            with mss.mss() as sct:
                monitor = {'top': top, 'left': left, 'width': w, 'height': h}
                shot = sct.grab(monitor)
                # mss 返回 BGRA，转为 RGB
                return Image.frombytes('RGB', shot.size, shot.bgra, 'raw', 'BGRX')
        except Exception:
            return None

    def capture(self) -> Image.Image:
        if not self.hwnd:
            raise RuntimeError('未选择窗口，请在左侧面板选择模拟器窗口')

        # 优先截渲染子窗口（跳过工具栏）
        target = self._render_hwnd or self.hwnd

        # 每次截图时重新获取位置，支持窗口移动
        left, top = win32gui.ClientToScreen(target, (0, 0))
        cr         = win32gui.GetClientRect(target)
        w, h       = cr[2], cr[3]

        if w <= 0 or h <= 0:
            raise RuntimeError(f'窗口 "{self.title}" 已最小化或不可见，请先还原窗口')

        def _pw():
            img_pw = self._capture_with_printwindow(target, w, h)
            if img_pw is not None:
                self._backend = 'printwindow'
            return img_pw

        def _ms():
            img_ms = self._capture_with_mss(left, top, w, h)
            if img_ms is not None:
                self._backend = 'mss'
            return img_ms

        mode = self._capture_mode
        if mode == CAP_PW_ONLY:
            img = _pw()
            if img is not None:
                return img
            raise RuntimeError('PrintWindow 截图失败，请切换为 MSS 或自动模式重试')
        if mode == CAP_MSS_ONLY:
            img = _ms()
            if img is not None:
                return img
            raise RuntimeError('MSS 截图失败，请确认窗口可见或切换为 PrintWindow 模式')
        if mode == CAP_AUTO_MSS:
            img = _ms()
            if img is not None:
                return img
            img = _pw()
            if img is not None:
                return img
            raise RuntimeError('截图失败：MSS 与 PrintWindow 均不可用')

        # 默认：PrintWindow 优先，再回退 MSS
        img = _pw()
        if img is not None:
            return img
        img = _ms()
        if img is not None:
            return img
        raise RuntimeError('截图失败：PrintWindow 与 MSS 均不可用')

    def debug_info(self) -> str:
        """返回当前截图目标的坐标信息，方便排查位置问题。"""
        if not self.hwnd:
            return '未选择窗口'
        target    = self._render_hwnd or self.hwnd
        tname     = win32gui.GetClassName(target)
        left, top = win32gui.ClientToScreen(target, (0, 0))
        cr        = win32gui.GetClientRect(target)
        w, h      = cr[2], cr[3]
        src = '(渲染子窗口)' if self._render_hwnd and self._render_hwnd != self.hwnd else '(主窗口)'
        return (f'主窗口: {self.title}  |  '
                f'截图目标 {src} class={tname}  |  '
                f'位置=({left},{top})  大小={w}×{h}  |  模式={self._capture_mode}  后端={self._backend}')
