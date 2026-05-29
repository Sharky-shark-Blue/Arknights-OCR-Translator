import glob
import json
import os
import queue
import threading
import time
import ctypes
from collections import deque
from typing import Optional

from PIL import Image
from PySide6.QtCore import Qt, QRectF, QTimer, Signal, QPoint, QUrl
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPen, QPixmap, QIcon
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QMenu,
    QInputDialog,
    QPushButton,
    QRadioButton,
    QSlider,
    QSpinBox,
    QTabWidget,
    QListWidget,
    QListWidgetItem,
    QVBoxLayout,
    QWidget,
)
try:
    from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
except Exception:
    QAudioOutput = None
    QMediaPlayer = None

from ..services.ai_service import AITranslateService
from ..services.capture_service import (
    WindowCapture,
    CAP_AUTO_PW,
    CAP_AUTO_MSS,
    CAP_PW_ONLY,
    CAP_MSS_ONLY,
)
from ..services.hash_service import is_changed, l1_hash, l2_hash, make_thumbnail
from ..services.kb_service import KnowledgeBase
from ..services.ocr_service import (
    AsyncOCRService,
    MODE_NORMAL,
    MODE_PRECISE,
    MODE_WECHAT,
    PLACEHOLDER,
)
from .state_store import load_json_dict, atomic_save_json
from .group_service import GroupService
from .trigger_service import TriggerService

_HERE = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(os.path.dirname(_HERE))
_STATE_FILE = os.path.join(_PROJECT_ROOT, "app_state.json")
_SESSION_CAPTURE_FILE = os.path.join(_PROJECT_ROOT, "session_last_capture.png")
_TOY_DIR = os.path.join(_PROJECT_ROOT, "assets", "toy")
_ICON_FILE = os.path.join(_TOY_DIR, "icon.png")
_TOY1_FILE = os.path.join(_TOY_DIR, "toy_1.png")
_TOY2_FILE = os.path.join(_TOY_DIR, "toy_2.png")
_TOY3_FILE = os.path.join(_TOY_DIR, "toy_3.png")
_TOY_SOUND_FILE = os.path.join(_TOY_DIR, "toy_sound.mp3")


def _set_window_capture_excluded(win: QWidget, enabled: bool):
    """Best-effort: include/exclude this top-level window from system capture on Win10 2004+."""
    try:
        import ctypes
        hwnd = int(win.winId())
        WDA_NONE = 0x00000000
        WDA_EXCLUDEFROMCAPTURE = 0x00000011
        ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE if enabled else WDA_NONE)
    except Exception:
        pass


def _set_window_mouse_passthrough(win: QWidget, enabled: bool):
    """Windows 原生鼠标穿透，兜底 Qt 属性在部分驱动/窗口下不生效的问题。"""
    try:
        hwnd = int(win.winId())
        GWL_EXSTYLE = -20
        WS_EX_LAYERED = 0x00080000
        WS_EX_TRANSPARENT = 0x00000020
        SWP_NOMOVE = 0x0002
        SWP_NOSIZE = 0x0001
        SWP_NOZORDER = 0x0004
        SWP_NOACTIVATE = 0x0010
        SWP_FRAMECHANGED = 0x0020
        style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        if enabled:
            style = style | WS_EX_LAYERED | WS_EX_TRANSPARENT
        else:
            style = (style | WS_EX_LAYERED) & ~WS_EX_TRANSPARENT
        ctypes.windll.user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
        ctypes.windll.user32.SetWindowPos(
            hwnd, 0, 0, 0, 0, 0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )
    except Exception:
        pass


class CaptureCanvas(QWidget):
    regionAdded = Signal(tuple)
    contextMenuAt = Signal(int, int, QPoint)
    imageLeftClick = Signal(int, int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setMinimumSize(520, 420)
        self._qimg: Optional[QImage] = None
        self._img_bytes: Optional[bytes] = None
        self._regions = []
        self._region_labels = {}
        self._overlays = []
        self._dragging = False
        self._drag_start = None
        self._drag_end = None
        self._pick_once = False

    def set_image(self, img: Image.Image):
        rgb = img.convert("RGB")
        self._img_bytes = rgb.tobytes("raw", "RGB")
        self._qimg = QImage(self._img_bytes, rgb.width, rgb.height, rgb.width * 3, QImage.Format_RGB888)
        self.update()

    def set_regions(self, regions):
        self._regions = list(regions)
        self.update()

    def set_region_labels(self, labels: dict):
        self._region_labels = dict(labels or {})
        self.update()

    def set_overlays(self, overlays):
        self._overlays = list(overlays)
        self.update()

    def clear_all(self):
        self._regions = []
        self._region_labels = {}
        self._overlays = []
        self.update()

    def enable_pick_once(self, enabled: bool):
        self._pick_once = bool(enabled)

    def _layout_image(self):
        if self._qimg is None:
            return 1.0, 0, 0, 0, 0
        iw = self._qimg.width()
        ih = self._qimg.height()
        vw = max(1, self.width())
        vh = max(1, self.height())
        scale = min(vw / iw, vh / ih, 1.0)
        nw = int(iw * scale)
        nh = int(ih * scale)
        ox = (vw - nw) // 2
        oy = (vh - nh) // 2
        return scale, ox, oy, nw, nh

    def _view_to_img(self, x: int, y: int):
        if self._qimg is None:
            return None
        scale, ox, oy, nw, nh = self._layout_image()
        if not (ox <= x <= ox + nw and oy <= y <= oy + nh):
            return None
        ix = int((x - ox) / max(1e-6, scale))
        iy = int((y - oy) / max(1e-6, scale))
        ix = max(0, min(self._qimg.width() - 1, ix))
        iy = max(0, min(self._qimg.height() - 1, iy))
        return ix, iy

    def _img_to_view(self, x: int, y: int):
        scale, ox, oy, _, _ = self._layout_image()
        return int(x * scale + ox), int(y * scale + oy)

    def mousePressEvent(self, e):
        if self._qimg is None:
            return
        if e.button() == Qt.RightButton:
            p = self._view_to_img(int(e.position().x()), int(e.position().y()))
            if p is not None:
                self.contextMenuAt.emit(p[0], p[1], e.globalPosition().toPoint())
            return
        if e.button() != Qt.LeftButton:
            return
        p = self._view_to_img(int(e.position().x()), int(e.position().y()))
        if p is None:
            return
        if self._pick_once:
            self._pick_once = False
            self.imageLeftClick.emit(p[0], p[1])
            return
        self._dragging = True
        self._drag_start = p
        self._drag_end = p
        self.update()

    def mouseMoveEvent(self, e):
        if not self._dragging or self._qimg is None:
            return
        p = self._view_to_img(int(e.position().x()), int(e.position().y()))
        if p is None:
            return
        self._drag_end = p
        self.update()

    def mouseReleaseEvent(self, _e):
        if not self._dragging:
            return
        self._dragging = False
        if self._drag_start and self._drag_end:
            x1, y1 = self._drag_start
            x2, y2 = self._drag_end
            x1, x2 = min(x1, x2), max(x1, x2)
            y1, y2 = min(y1, y2), max(y1, y2)
            if (x2 - x1) > 8 and (y2 - y1) > 8:
                self.regionAdded.emit((x1, y1, x2, y2))
        self._drag_start = None
        self._drag_end = None
        self.update()

    def paintEvent(self, _e):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#05080f"))

        if self._qimg is None:
            return

        scale, ox, oy, nw, nh = self._layout_image()
        pix = QPixmap.fromImage(self._qimg).scaled(nw, nh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        p.drawPixmap(ox, oy, pix)

        pen_region = QPen(QColor("#d8ccb4"), 2, Qt.DashLine)
        p.setPen(pen_region)
        p.setFont(QFont("Consolas", 10, QFont.Bold))
        for i, (x1, y1, x2, y2) in enumerate(self._regions):
            vx1, vy1 = self._img_to_view(x1, y1)
            vx2, vy2 = self._img_to_view(x2, y2)
            p.drawRect(vx1, vy1, max(1, vx2 - vx1), max(1, vy2 - vy1))
            p.setPen(QColor("#d8ccb4"))
            tag = self._region_labels.get(i, f"#{i + 1}")
            p.drawText(vx1 + 4, vy1 + 14, str(tag))
            p.setPen(pen_region)

        for x1, y1, x2, text in self._overlays:
            if not str(text).strip():
                continue
            vx1, vy1 = self._img_to_view(x1, y1)
            vx2, _ = self._img_to_view(x2, y1)
            w = max(80, vx2 - vx1)
            line_count = max(1, str(text).count('\n') + 1)
            h = max(24, line_count * 16 + 8)
            r = QRectF(vx1, vy1, w, h)
            p.fillRect(r, QColor(19, 26, 38, 220))
            p.setPen(QColor("#445066"))
            p.drawRect(r)
            p.setPen(QColor("#e7eaf0"))
            p.setFont(QFont("Microsoft YaHei UI", 9))
            p.drawText(r.adjusted(4, 2, -4, -2), Qt.TextWordWrap, str(text))

        if self._dragging and self._drag_start and self._drag_end:
            x1, y1 = self._drag_start
            x2, y2 = self._drag_end
            vx1, vy1 = self._img_to_view(min(x1, x2), min(y1, y2))
            vx2, vy2 = self._img_to_view(max(x1, x2), max(y1, y2))
            p.setPen(QPen(QColor("#a3acc4"), 2, Qt.DashLine))
            p.drawRect(vx1, vy1, max(1, vx2 - vx1), max(1, vy2 - vy1))


class SubtitleBubble(QWidget):
    def __init__(self, idx: int, on_delete, on_menu_action=None, on_moved=None):
        super().__init__()
        self.idx = idx
        self._on_delete = on_delete
        self._on_menu_action = on_menu_action
        self._on_moved = on_moved
        self._locked = False
        self._drag = False
        self._drag_pos = QPoint(0, 0)
        self._user_moved = False
        self._capture_exclude_enabled = True

        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.label = QLabel("", self)
        self.label.setStyleSheet(
            "QLabel { background: rgba(16,22,34,210); color: #e7eaf0; "
            "border: 1px solid #445066; border-radius: 6px; padding: 4px; }"
        )
        self.label.setWordWrap(True)
        self.resize(120, 36)

    def set_clickthrough(self, enabled: bool):
        self._locked = enabled
        self.setAttribute(Qt.WA_TransparentForMouseEvents, enabled)
        _set_window_mouse_passthrough(self, enabled)

    def set_text_adaptive(self, text: str, width: int):
        w = max(90, width)
        self.label.setText(str(text))
        self.label.setFixedWidth(w)
        self.label.adjustSize()          # 强制 Qt 根据实际内容重算高度
        hint = self.label.sizeHint()
        h = max(self.label.height(), hint.height())
        self.label.setGeometry(0, 0, w, h)
        self.resize(w, h)

    def set_anchor(self, x: int, y: int, force: bool = False):
        if force or (not self._user_moved):
            self.move(x, y)

    def set_capture_exclude_enabled(self, enabled: bool):
        self._capture_exclude_enabled = bool(enabled)
        _set_window_capture_excluded(self, self._capture_exclude_enabled)

    def mousePressEvent(self, e):
        if e.button() == Qt.RightButton:
            m = QMenu(self)
            act_text = m.addAction("设置文字触发器")
            act_color = m.addAction("设置色块触发器")
            act_clear_trigger = m.addAction("清除触发器")
            m.addSeparator()
            act_reocr = m.addAction("重新识别本框")
            m.addSeparator()
            act_pass = m.addAction("透明（鼠标穿透）")
            act_block = m.addAction("遮挡（可交互）")
            act_reset_pos = m.addAction("重置本框位置")
            act_del = m.addAction("删除")
            chosen = m.exec(e.globalPosition().toPoint())
            if callable(self._on_menu_action):
                if chosen == act_text:
                    self._on_menu_action(self.idx, "trigger_text")
                elif chosen == act_color:
                    self._on_menu_action(self.idx, "trigger_color")
                elif chosen == act_clear_trigger:
                    self._on_menu_action(self.idx, "trigger_clear")
                elif chosen == act_reocr:
                    self._on_menu_action(self.idx, "reocr")
                elif chosen == act_pass:
                    self._on_menu_action(self.idx, "overlay_passthrough")
                elif chosen == act_block:
                    self._on_menu_action(self.idx, "overlay_blocking")
                elif chosen == act_reset_pos:
                    self._on_menu_action(self.idx, "bubble_reset_pos")
            if chosen == act_del and callable(self._on_delete):
                self._on_delete(self.idx)
            return
        if self._locked:
            return
        if e.button() == Qt.LeftButton:
            self._drag = True
            self._drag_pos = e.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, e):
        if self._locked or not self._drag:
            return
        self._user_moved = True
        self.move(e.globalPosition().toPoint() - self._drag_pos)

    def mouseReleaseEvent(self, _e):
        if self._drag and self._user_moved and callable(self._on_moved):
            p = self.frameGeometry().topLeft()
            self._on_moved(self.idx, int(p.x()), int(p.y()))
        self._drag = False

    def showEvent(self, e):
        super().showEvent(e)
        _set_window_mouse_passthrough(self, self._locked)
        _set_window_capture_excluded(self, self._capture_exclude_enabled)


class SubtitleOverlay(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setGeometry(220, 120, 720, 420)
        self._locked = False
        self._drag = False
        self._drag_pos = QPoint(0, 0)
        self._show_border = True
        self._bubbles: dict[int, SubtitleBubble] = {}
        self._delete_cb = None
        self._menu_action_cb = None
        self._layout_mode = "follow"
        self._layout_gap = 12
        self._capture_exclude_enabled = True
        self._custom_pos: dict[int, tuple[int, int]] = {}

    def set_delete_callback(self, cb):
        self._delete_cb = cb

    def set_menu_action_callback(self, cb):
        self._menu_action_cb = cb

    def _on_delete_idx(self, idx: int):
        if callable(self._delete_cb):
            self._delete_cb(idx)

    def _on_menu_action(self, idx: int, action: str):
        if callable(self._menu_action_cb):
            self._menu_action_cb(idx, action)

    def lock(self):
        self._locked = True
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        _set_window_mouse_passthrough(self, True)
        self._show_border = False
        for b in self._bubbles.values():
            b.set_clickthrough(True)
        self.update()

    def unlock(self):
        self._locked = False
        self.setAttribute(Qt.WA_TransparentForMouseEvents, False)
        _set_window_mouse_passthrough(self, False)
        self._show_border = True
        for b in self._bubbles.values():
            b.set_clickthrough(False)
        self.update()

    @property
    def locked(self):
        return self._locked

    def set_layout_mode(self, mode: str):
        mode = (mode or "follow").strip().lower()
        if mode not in ("follow", "horizontal", "vertical"):
            mode = "follow"
        self._layout_mode = mode

    def set_layout_gap(self, gap: int):
        self._layout_gap = max(0, int(gap))

    def set_capture_exclude_enabled(self, enabled: bool):
        self._capture_exclude_enabled = bool(enabled)
        _set_window_capture_excluded(self, self._capture_exclude_enabled)
        for b in self._bubbles.values():
            b.set_capture_exclude_enabled(self._capture_exclude_enabled)

    def state_custom_pos(self) -> dict:
        return {
            str(int(k)): [int(v[0]), int(v[1])]
            for k, v in self._custom_pos.items()
            if isinstance(v, (list, tuple)) and len(v) == 2
        }

    def load_custom_pos(self, raw: dict, region_count: int):
        self._custom_pos = {}
        if not isinstance(raw, dict):
            return
        for k, v in raw.items():
            try:
                idx = int(k)
            except Exception:
                continue
            if idx < 0 or idx >= int(region_count):
                continue
            if not isinstance(v, (list, tuple)) or len(v) != 2:
                continue
            try:
                x = int(v[0])
                y = int(v[1])
            except Exception:
                continue
            self._custom_pos[idx] = (x, y)

    def reset_pos_idx(self, idx: int):
        self._custom_pos.pop(int(idx), None)

    def _on_bubble_moved(self, idx: int, x: int, y: int):
        self._custom_pos[int(idx)] = (int(x), int(y))

    def reindex_after_region_delete(self, deleted_idx: int):
        self._custom_pos = {
            (k if k < deleted_idx else k - 1): v
            for k, v in self._custom_pos.items()
            if k != deleted_idx
        }
        new_bubbles: dict[int, SubtitleBubble] = {}
        for k, b in list(self._bubbles.items()):
            if k == deleted_idx:
                b.close()
                continue
            nk = k if k < deleted_idx else k - 1
            b.idx = int(nk)
            new_bubbles[int(nk)] = b
        self._bubbles = new_bubbles

    def clear(self, preserve_positions: bool = True):
        for b in self._bubbles.values():
            b.close()
        self._bubbles.clear()
        if not preserve_positions:
            self._custom_pos.clear()

    def update_texts(self, items, img_w: int, img_h: int):
        if not items or img_w <= 0 or img_h <= 0:
            # 识别瞬时空结果时仅隐藏，不销毁，避免用户拖拽位置丢失。
            for b in self._bubbles.values():
                b.hide()
            return
        keep = {int(it[0]) for it in items}
        for k in list(self._bubbles.keys()):
            if k not in keep:
                self._bubbles[k].hide()

        ow = max(1, self.width())
        oh = max(1, self.height())
        sx = ow / max(1, img_w)
        sy = oh / max(1, img_h)
        ox = self.x()
        oy = self.y()

        prepared = []
        for ridx, x1, y1, x2, text in items:
            ridx = int(ridx)
            if ridx not in self._bubbles:
                b = SubtitleBubble(ridx, self._on_delete_idx, self._on_menu_action, self._on_bubble_moved)
                b.set_clickthrough(self._locked)
                b.set_capture_exclude_enabled(self._capture_exclude_enabled)
                self._bubbles[ridx] = b
            b = self._bubbles[ridx]
            b.idx = ridx
            w = max(90, int((x2 - x1) * sx))
            b.set_text_adaptive(str(text), w)
            prepared.append((ridx, x1, y1, x2, b))

        if self._layout_mode == "follow":
            for _ridx, x1, y1, _x2, b in prepared:
                pos = self._custom_pos.get(int(_ridx))
                if pos is not None:
                    b.set_anchor(int(pos[0]), int(pos[1]), force=True)
                    b._user_moved = True
                else:
                    bx = ox + int(x1 * sx)
                    by = oy + int(y1 * sy)
                    b.set_anchor(bx, by, force=False)
                b.show()
            return

        gap = self._layout_gap
        margin = 12
        base_x = ox + margin
        base_y = oy + margin
        max_x = ox + ow - margin
        if self._layout_mode == "horizontal":
            x = base_x
            y = base_y
            row_h = 0
            for _ridx, _x1, _y1, _x2, b in sorted(prepared, key=lambda t: t[0]):
                bw = b.width()
                bh = b.height()
                if x > base_x and (x + bw) > max_x:
                    x = base_x
                    y += row_h + gap
                    row_h = 0
                b.set_anchor(x, y, force=True)
                b.show()
                x += bw + gap
                row_h = max(row_h, bh)
            return

        x = base_x
        y = base_y
        for _ridx, _x1, _y1, _x2, b in sorted(prepared, key=lambda t: t[0]):
            b.set_anchor(x, y, force=True)
            b.show()
            y += b.height() + gap

    def hideEvent(self, e):
        for b in self._bubbles.values():
            b.hide()
        super().hideEvent(e)

    def showEvent(self, e):
        for b in self._bubbles.values():
            b.show()
        super().showEvent(e)
        _set_window_mouse_passthrough(self, self._locked)
        _set_window_capture_excluded(self, self._capture_exclude_enabled)

    def paintEvent(self, _e):
        if not self._show_border:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(QPen(QColor("#7b879d"), 2, Qt.DashLine))
        p.drawRect(self.rect().adjusted(2, 2, -2, -2))
        p.setPen(QColor("#a7b1c4"))
        p.setFont(QFont("Microsoft YaHei UI", 10))
        p.drawText(14, 24, "拖动对齐模拟器 | 右键: 删除/触发器（锁定时请在主界面右键区域设置）")

    def mousePressEvent(self, e):
        if e.button() == Qt.RightButton:
            m = QMenu(self)
            act_pass = m.addAction("透明（鼠标穿透）")
            act_block = m.addAction("遮挡（可交互）")
            m.addSeparator()
            act_reset_all = m.addAction("重置全部气泡位置")
            chosen = m.exec(e.globalPosition().toPoint())
            if callable(self._menu_action_cb):
                if chosen == act_pass:
                    self._menu_action_cb(-1, "overlay_passthrough")
                elif chosen == act_block:
                    self._menu_action_cb(-1, "overlay_blocking")
                elif chosen == act_reset_all:
                    self._menu_action_cb(-1, "overlay_reset_pos_all")
            return
        if self._locked:
            return
        if e.button() == Qt.LeftButton:
            self._drag = True
            self._drag_pos = e.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, e):
        if self._locked or not self._drag:
            return
        self.move(e.globalPosition().toPoint() - self._drag_pos)

    def mouseReleaseEvent(self, _e):
        self._drag = False


class AppQt(QMainWindow):
    def __init__(self):
        super().__init__()
        self._state = self._load_state()
        self.setWindowTitle("OCR Atelier Qt")
        self.resize(1320, 860)
        self._apply_icon()

        self.kb = KnowledgeBase()
        self.capture_svc = WindowCapture()
        self.capture_svc.set_capture_mode(str(self._state.get("capture_mode", CAP_AUTO_PW) or CAP_AUTO_PW))
        found = WindowCapture.find_emulator()
        if found:
            self.capture_svc.set_window(found[0])

        self._ocr_mode = MODE_NORMAL
        self._dedupe_level = int(self._state.get("dedupe_level", 90))
        self.kb.set_similarity_level(self._dedupe_level)
        self._wechat_exe = os.environ.get("WECHAT_OCR_EXE", "").strip()
        self._wechat_dir = os.environ.get("WECHAT_DIR", "").strip()
        self._ai_enabled = bool(self._state.get("ai_enabled", False))
        self._toy_img1 = _TOY1_FILE
        self._toy_img2 = _TOY2_FILE
        self._toy_img3 = _TOY3_FILE
        self._toy_sound = _TOY_SOUND_FILE
        self._toy_animating = False
        self._toy_anim_token = 0
        self._toy_timers = []
        self._toy_pixmap_cache = {}
        self._toy_icon_cache = {}

        self._window_map: dict[str, int] = {}   # Fix Bug1: 提前初始化，防止信号提前触发 AttributeError
        self._q = queue.Queue()
        self._ocr_result_q = queue.Queue()
        self._ai_req_q = queue.Queue()
        self._ai_done_q = queue.Queue()
        self._ai_pending = {}
        self._ai_queued_idxs: set = set()  # 入队时去重，防止RT多次入队同一idx
        self._ai_latest_entries = {}
        self._ai_entries_lock = threading.Lock()  # 保护跨线程字典访问
        self._ai_batch_running = False
        self._ai_last_enqueue_at = 0.0

        self._session_epoch = 0
        self._prev_thumbs = {}
        self._display_cache = {}
        self._raw_text_cache = {}
        self._trigger_miss_since = {}
        self._region_last_change_at = {}
        self._region_last_submit_at = {}
        self._region_last_submit_thumb = {}
        self._ocr_stable_delay_s = 0.12
        self._ocr_retry_same_thumb_s = 1.0
        self.running = False
        self._rt_req_id = 0
        self._rt_inflight = False
        self._rt_last_sent_at = 0.0
        self._rt_watchdog_s = 2.5
        self._rt_temp_capture_exclude_active = False
        self._rt_temp_capture_exclude_rid = 0
        self.screenshot_img: Optional[Image.Image] = None
        self.regions = []
        self.group_svc = GroupService()
        self._groups = self.group_svc.groups
        self._next_group_id = self.group_svc.next_group_id
        self._region_group = self.group_svc.region_group
        self._group_panel_refreshing = False
        self.trigger_svc = TriggerService()
        self._region_triggers = self.trigger_svc.region_triggers
        self._pending_color_pick: Optional[dict] = None
        self._pending_scope_set: Optional[dict] = None
        self._last_trigger_skip_reasons: list = []
        self._last_state_snapshot = ""
        self._save_scheduled = False
        self._kb_hot_reload_last_check = 0.0
        self._kb_hot_reload_interval_s = 0.25

        self._ocr_svc = AsyncOCRService(status_cb=self._set_status_threadsafe)
        self._ai_svc = AITranslateService(status_cb=self._set_status_threadsafe)
        self.overlay = SubtitleOverlay()
        self.overlay.set_delete_callback(self._delete_region_by_index)
        self.overlay.set_menu_action_callback(self._on_overlay_bubble_action)
        self.overlay.set_layout_mode(str(self._state.get("overlay_layout", "follow")))
        self.overlay.set_layout_gap(int(self._state.get("overlay_gap", 12) or 12))
        og = self._state.get("overlay_geometry")
        if isinstance(og, dict):
            try:
                self.overlay.setGeometry(
                    int(og.get("x", 220)),
                    int(og.get("y", 120)),
                    int(og.get("w", 720)),
                    int(og.get("h", 420)),
                )
            except Exception:
                pass
        self.overlay.hide()
        auto_pt = bool(self._state.get("overlay_auto_passthrough", True))
        if auto_pt:
            self.overlay.lock()
        elif bool(self._state.get("overlay_locked", False)):
            self.overlay.lock()
        else:
            self.overlay.unlock()
        if bool(self._state.get("overlay_visible", False)):
            self.overlay.show()
        else:
            self.overlay.hide()

        self._toy_player = None
        self._toy_audio = None
        if QMediaPlayer is not None and QAudioOutput is not None:
            self._toy_player = QMediaPlayer(self)
            self._toy_audio = QAudioOutput(self)
            self._toy_audio.setVolume(1.0)
            self._toy_player.setAudioOutput(self._toy_audio)

        self._build_ui()
        self._preload_toy_assets()
        self._update_toy_button()
        self._restore_state_to_ui()
        self._apply_ai_settings()

        self._poll_timer = QTimer(self)
        self._poll_timer.timeout.connect(self._poll)
        self._poll_timer.start(50)

        self._rt_timer = QTimer(self)
        self._rt_timer.setSingleShot(True)
        self._rt_timer.timeout.connect(self._rt_fire)
        self._rt_watchdog_timer = QTimer(self)
        self._rt_watchdog_timer.timeout.connect(self._on_rt_watchdog)
        self._rt_watchdog_timer.start(300)

        self._autosave_timer = QTimer(self)
        self._autosave_timer.timeout.connect(self._autosave_tick)
        self._autosave_timer.start(1500)

    def _apply_icon(self):
        if not os.path.isfile(_ICON_FILE):
            return
        self.setWindowIcon(QIcon(_ICON_FILE))

    def _set_status_threadsafe(self, msg: str):
        QTimer.singleShot(0, lambda m=msg: self.status_label.setText(m))

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(10, 10, 10, 10)

        header = QHBoxLayout()
        ttl = QLabel("OCR Atelier Qt")
        ttl.setObjectName("Title")
        header.addWidget(ttl)
        header.addStretch(1)
        self.kb_label = QLabel(self._kb_text())
        header.addWidget(self.kb_label)
        root.addLayout(header)

        body = QHBoxLayout()
        root.addLayout(body, 1)

        left_wrap = QFrame()
        left_wrap.setObjectName("LeftCard")
        left_wrap.setFixedWidth(330)
        left_layout = QVBoxLayout(left_wrap)
        left_layout.setContentsMargins(8, 8, 8, 8)

        tabs = QTabWidget()
        left_layout.addWidget(tabs)
        tab_core = QWidget()
        tab_wechat = QWidget()
        tab_ai = QWidget()
        tab_group = QWidget()
        tab_misc = QWidget()
        tabs.addTab(tab_core, "识别")
        tabs.addTab(tab_wechat, "微信")
        tabs.addTab(tab_ai, "AI")
        tabs.addTab(tab_group, "分组")
        tabs.addTab(tab_misc, "设置")
        body.addWidget(left_wrap)

        right_wrap = QFrame()
        right_wrap.setObjectName("RightCard")
        right_layout = QVBoxLayout(right_wrap)
        right_layout.setContentsMargins(8, 8, 8, 8)
        right_layout.addWidget(QLabel("捕获预览（拖拽框选）"))
        self.canvas = CaptureCanvas()
        self.canvas.regionAdded.connect(self._on_region_added)
        self.canvas.contextMenuAt.connect(self._on_canvas_context_menu)
        self.canvas.imageLeftClick.connect(self._on_canvas_left_pick)
        right_layout.addWidget(self.canvas, 1)
        body.addWidget(right_wrap, 1)

        self.status_label = QLabel("就绪 | Qt")
        root.addWidget(self.status_label)

        self._build_core_tab(tab_core)
        self._build_wechat_tab(tab_wechat)
        self._build_ai_tab(tab_ai)
        self._build_group_tab(tab_group)
        self._build_misc_tab(tab_misc)

        self.setStyleSheet(
            """
            QMainWindow, QWidget { background: #080b11; color: #e6ebf2; font-family: 'Microsoft YaHei UI'; }
            QLabel#Title { font-size: 30px; font-weight: 700; color: #d8ccb4; }
            QFrame#LeftCard, QFrame#RightCard { background: #0f1521; border: 1px solid #232b3a; border-radius: 10px; }
            QTabWidget::pane { border: 1px solid #232b3a; background: #101726; }
            QTabBar::tab { background: #151c29; color: #7a859a; padding: 8px 14px; border: 1px solid #232b3a; }
            QTabBar::tab:selected { background: #1d2738; color: #d8ccb4; }
            QPushButton { background: #151c29; border: 1px solid #232b3a; border-radius: 8px; padding: 8px 10px; font-weight: 700; }
            QPushButton:hover { background: #263246; }
            QPushButton#ToyBottom { background: transparent; border: none; padding: 0; }
            QPushButton#ToyBottom:hover { background: transparent; border: none; }
            QLineEdit, QComboBox, QSpinBox { background: #121927; border: 1px solid #232b3a; border-radius: 6px; padding: 6px; }
            QSlider::groove:horizontal { background: #1c2738; height: 10px; border-radius: 5px; }
            QSlider::sub-page:horizontal { background: #6d7f9f; border-radius: 5px; }
            QSlider::handle:horizontal { background: #edf2fb; width: 18px; margin: -4px 0; border-radius: 9px; border: 1px solid #6b7891; }
            """
        )

    def _tab_layout(self, tab: QWidget):
        lay = QVBoxLayout(tab)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(8)
        return lay

    def _build_core_tab(self, tab):
        lay = self._tab_layout(tab)
        lay.addWidget(QLabel("捕获窗口"))
        row = QHBoxLayout()
        self.window_combo = QComboBox()
        self.window_combo.currentIndexChanged.connect(self._on_window_select)
        btn_refresh = QPushButton("刷新")
        btn_refresh.clicked.connect(self.refresh_windows)
        row.addWidget(self.window_combo, 1)
        row.addWidget(btn_refresh)
        lay.addLayout(row)

        lay.addWidget(QLabel("截图 & 区域"))
        b_capture = QPushButton("截图")
        b_capture.clicked.connect(self.capture)
        b_clear = QPushButton("清空区域")
        b_clear.clicked.connect(self.clear_regions)
        b_once = QPushButton("单次识别")
        b_once.clicked.connect(self.ocr_once)
        lay.addWidget(b_capture)
        lay.addWidget(b_clear)
        lay.addWidget(b_once)

        lay.addWidget(QLabel("识别模式"))
        self.rb_normal = QRadioButton("普通")
        self.rb_precise = QRadioButton("高精度")
        self.rb_wechat = QRadioButton("微信OCR")
        self.rb_normal.setChecked(True)
        grp = QButtonGroup(self)
        grp.addButton(self.rb_normal)
        grp.addButton(self.rb_precise)
        grp.addButton(self.rb_wechat)
        self.rb_normal.toggled.connect(lambda x: self._set_mode(MODE_NORMAL) if x else None)
        self.rb_precise.toggled.connect(lambda x: self._set_mode(MODE_PRECISE) if x else None)
        self.rb_wechat.toggled.connect(lambda x: self._set_mode(MODE_WECHAT) if x else None)
        lay.addWidget(self.rb_normal)
        lay.addWidget(self.rb_precise)
        lay.addWidget(self.rb_wechat)

        lay.addWidget(QLabel("去重阈值"))
        self.slider_dedupe = QSlider(Qt.Horizontal)
        self.slider_dedupe.setMinimum(80)
        self.slider_dedupe.setMaximum(98)
        self.slider_dedupe.setValue(self._dedupe_level)
        self.slider_dedupe.valueChanged.connect(self._on_dedupe_slider)
        self.lb_dedupe = QLabel("")
        lay.addWidget(self.slider_dedupe)
        lay.addWidget(self.lb_dedupe)
        self._on_dedupe_slider(self._dedupe_level)
        lay.addWidget(QLabel("触发器状态"))
        row_color = QHBoxLayout()
        self.lb_color_chip = QLabel("")
        self.lb_color_chip.setFixedSize(28, 16)
        self.lb_color_chip.setStyleSheet("border: 1px solid #445066; border-radius: 3px; background: #121927;")
        self.lb_color_pick = QLabel("色块: 未选择")
        row_color.addWidget(self.lb_color_chip)
        row_color.addWidget(self.lb_color_pick, 1)
        lay.addLayout(row_color)
        self.lb_text_probe = QLabel("文字: 未检测")
        self.lb_text_probe.setWordWrap(True)
        lay.addWidget(self.lb_text_probe)
        lay.addStretch(1)
        self.btn_toy = QPushButton("")
        self.btn_toy.setObjectName("ToyBottom")
        self.btn_toy.clicked.connect(self._on_toy_click)
        self.btn_toy.setFixedSize(120, 120)
        row_toy = QHBoxLayout()
        row_toy.addStretch(1)
        row_toy.addWidget(self.btn_toy)
        row_toy.addStretch(1)
        lay.addLayout(row_toy)

    def _build_wechat_tab(self, tab):
        lay = self._tab_layout(tab)
        lay.addWidget(QLabel("微信OCR路径"))
        row1 = QHBoxLayout()
        self.edit_wechat_exe = QLineEdit(self._wechat_exe)
        b_exe = QPushButton("选EXE")
        b_exe.clicked.connect(self._pick_wechat_exe)
        row1.addWidget(self.edit_wechat_exe, 1)
        row1.addWidget(b_exe)
        lay.addLayout(row1)

        row2 = QHBoxLayout()
        self.edit_wechat_dir = QLineEdit(self._wechat_dir)
        b_dir = QPushButton("选目录")
        b_dir.clicked.connect(self._pick_wechat_dir)
        row2.addWidget(self.edit_wechat_dir, 1)
        row2.addWidget(b_dir)
        lay.addLayout(row2)

        row3 = QHBoxLayout()
        b_apply = QPushButton("应用路径")
        b_apply.clicked.connect(self._apply_wechat_paths)
        b_clear = QPushButton("清空路径")
        b_clear.clicked.connect(self._clear_wechat_paths)
        row3.addWidget(b_apply)
        row3.addWidget(b_clear)
        lay.addLayout(row3)
        lay.addStretch(1)

    def _build_ai_tab(self, tab):
        lay = self._tab_layout(tab)
        self.chk_ai = QCheckBox("识别后发送AI")
        self.chk_ai.setChecked(self._ai_enabled)
        self.chk_ai.toggled.connect(lambda _: self._apply_ai_settings())  # Bug2 fix: 勾选即生效
        lay.addWidget(self.chk_ai)
        self.edit_ai_base = QLineEdit(self._state.get("ai_base_url", "http://127.0.0.1:8000/v1"))
        self.edit_ai_key = QLineEdit(self._state.get("ai_api_key", ""))
        self.edit_ai_key.setEchoMode(QLineEdit.Password)
        self.edit_ai_model = QLineEdit(self._state.get("ai_model", "gpt-4o-mini"))
        self.edit_ai_prompt = QLineEdit(self._state.get("ai_prompt", "将以下日文 OCR 文本翻译成简体中文，只返回译文，不要解释。"))
        self.spin_ai_timeout = QSpinBox()
        self.spin_ai_timeout.setRange(3, 120)
        self.spin_ai_timeout.setValue(int(self._state.get("ai_timeout", "20") or 20))
        form = QFormLayout()
        form.addRow("Base URL", self.edit_ai_base)
        form.addRow("API Key", self.edit_ai_key)
        form.addRow("Model", self.edit_ai_model)
        form.addRow("Prompt", self.edit_ai_prompt)
        form.addRow("Timeout(s)", self.spin_ai_timeout)
        lay.addLayout(form)
        hint_fmt = QLabel(
            "提示：批量翻译时系统自动附加分组编号及 JSON 格式指令，"
            "key=区域编号、value=译文。"
            "Prompt 只需描述翻译目标语言/风格，无需指定返回格式。"
        )
        hint_fmt.setStyleSheet("color: #6d7f9f; font-size: 11px;")
        hint_fmt.setWordWrap(True)
        lay.addWidget(hint_fmt)

        row = QHBoxLayout()
        b_apply = QPushButton("应用AI")
        b_apply.clicked.connect(self._apply_ai_settings)
        b_test = QPushButton("测试")
        b_test.clicked.connect(self._test_ai_connection)
        row.addWidget(b_apply)
        row.addWidget(b_test)
        lay.addLayout(row)
        lay.addStretch(1)

    def _build_group_tab(self, tab):
        lay = self._tab_layout(tab)
        lay.addWidget(QLabel("分组管理"))
        self.list_groups = QListWidget()
        self.list_groups.itemChanged.connect(self._on_group_item_changed)
        lay.addWidget(self.list_groups, 1)

        row1 = QHBoxLayout()
        b_new = QPushButton("新建")
        b_rename = QPushButton("重命名")
        b_del = QPushButton("删除组")
        b_new.clicked.connect(self._on_group_new)
        b_rename.clicked.connect(self._on_group_rename)
        b_del.clicked.connect(self._on_group_delete)
        row1.addWidget(b_new)
        row1.addWidget(b_rename)
        row1.addWidget(b_del)
        lay.addLayout(row1)

        row2 = QHBoxLayout()
        b_show_all = QPushButton("显示全部")
        b_hide_sel = QPushButton("隐藏当前组")
        b_show_sel = QPushButton("显示当前组")
        b_show_all.clicked.connect(self._on_group_show_all)
        b_hide_sel.clicked.connect(lambda: self._on_group_set_visible_selected(False))
        b_show_sel.clicked.connect(lambda: self._on_group_set_visible_selected(True))
        row2.addWidget(b_show_all)
        row2.addWidget(b_hide_sel)
        row2.addWidget(b_show_sel)
        lay.addLayout(row2)

        row3 = QHBoxLayout()
        b_t1 = QPushButton("组文字触发")
        b_t2 = QPushButton("组色块触发")
        b_t3 = QPushButton("组清除触发")
        b_t1.clicked.connect(lambda: self._on_group_apply_trigger_selected("trigger_text"))
        b_t2.clicked.connect(lambda: self._on_group_apply_trigger_selected("trigger_color"))
        b_t3.clicked.connect(lambda: self._on_group_apply_trigger_selected("trigger_clear"))
        row3.addWidget(b_t1)
        row3.addWidget(b_t2)
        row3.addWidget(b_t3)
        lay.addLayout(row3)
        self._refresh_group_panel()

    def _build_misc_tab(self, tab):
        lay = self._tab_layout(tab)
        lay.addWidget(QLabel("截图模式"))
        row_cap = QHBoxLayout()
        self.cmb_capture_mode = QComboBox()
        self.cmb_capture_mode.addItem("自动（PrintWindow优先）", CAP_AUTO_PW)
        self.cmb_capture_mode.addItem("自动（MSS优先）", CAP_AUTO_MSS)
        self.cmb_capture_mode.addItem("仅 PrintWindow", CAP_PW_ONLY)
        self.cmb_capture_mode.addItem("仅 MSS", CAP_MSS_ONLY)
        want_cap_mode = str(self._state.get("capture_mode", CAP_AUTO_PW) or CAP_AUTO_PW)
        idx_cap_mode = self.cmb_capture_mode.findData(want_cap_mode)
        self.cmb_capture_mode.setCurrentIndex(idx_cap_mode if idx_cap_mode >= 0 else 0)
        self.cmb_capture_mode.currentIndexChanged.connect(self._on_capture_mode_changed)
        row_cap.addWidget(self.cmb_capture_mode, 1)
        lay.addLayout(row_cap)

        lay.addWidget(QLabel("实时模式"))
        row = QHBoxLayout()
        self.spin_interval = QSpinBox()
        self.spin_interval.setRange(0, 30)
        self.spin_interval.setValue(int(self._state.get("interval", "1") or 1))
        row.addWidget(QLabel("间隔(秒)"))
        row.addWidget(self.spin_interval)
        lay.addLayout(row)

        self.btn_rt = QPushButton("开始实时")
        self.btn_rt.clicked.connect(self.toggle_rt)
        lay.addWidget(self.btn_rt)

        lay.addWidget(QLabel("悬浮窗"))
        row_o = QHBoxLayout()
        b_show = QPushButton("显示")
        b_lock = QPushButton("锁定(穿透)")
        b_unlock = QPushButton("解锁")
        b_show.clicked.connect(self.overlay.show)
        b_lock.clicked.connect(lambda: self._set_overlay_passthrough(True, from_context=True))
        b_unlock.clicked.connect(lambda: self._set_overlay_passthrough(False, from_context=True))
        row_o.addWidget(b_show)
        row_o.addWidget(b_lock)
        row_o.addWidget(b_unlock)
        lay.addLayout(row_o)

        self.chk_overlay_auto_pt = QCheckBox("悬浮窗自动穿透（避免挡操作）")
        self.chk_overlay_auto_pt.setChecked(bool(self._state.get("overlay_auto_passthrough", True)))
        self.chk_overlay_auto_pt.toggled.connect(self._on_overlay_auto_passthrough_changed)
        lay.addWidget(self.chk_overlay_auto_pt)

        self.chk_overlay_capture_exclude = QCheckBox("悬浮窗不被截图/录屏捕获（可关闭）")
        self.chk_overlay_capture_exclude.setChecked(bool(self._state.get("overlay_capture_exclude", True)))
        self.chk_overlay_capture_exclude.toggled.connect(self._on_overlay_capture_exclude_changed)
        lay.addWidget(self.chk_overlay_capture_exclude)

        row_ocap = QHBoxLayout()
        b_cap_hide = QPushButton("录屏隐藏")
        b_cap_show = QPushButton("录屏可见")
        b_cap_hide.clicked.connect(lambda: self._set_overlay_capture_excluded(True, from_button=True))
        b_cap_show.clicked.connect(lambda: self._set_overlay_capture_excluded(False, from_button=True))
        row_ocap.addWidget(b_cap_hide)
        row_ocap.addWidget(b_cap_show)
        lay.addLayout(row_ocap)

        self.chk_show_placeholder = QCheckBox("显示“识别中...”占位文本")
        self.chk_show_placeholder.setChecked(bool(self._state.get("show_placeholder", False)))
        self.chk_show_placeholder.toggled.connect(self._on_show_placeholder_changed)
        lay.addWidget(self.chk_show_placeholder)

        self.chk_rt_use_l2 = QCheckBox("实时模式启用L2相似缓存（更快但可能串词）")
        self.chk_rt_use_l2.setChecked(bool(self._state.get("rt_use_l2_cache", False)))
        self.chk_rt_use_l2.toggled.connect(self._on_rt_use_l2_changed)
        lay.addWidget(self.chk_rt_use_l2)

        row_l = QHBoxLayout()
        row_l.addWidget(QLabel("布局"))
        self.cmb_overlay_layout = QComboBox()
        self.cmb_overlay_layout.addItem("跟随区域", "follow")
        self.cmb_overlay_layout.addItem("横向排列", "horizontal")
        self.cmb_overlay_layout.addItem("纵向排列", "vertical")
        want_layout = str(self._state.get("overlay_layout", "follow"))
        idx_layout = self.cmb_overlay_layout.findData(want_layout)
        self.cmb_overlay_layout.setCurrentIndex(idx_layout if idx_layout >= 0 else 0)
        self.cmb_overlay_layout.currentIndexChanged.connect(self._on_overlay_layout_changed)
        row_l.addWidget(self.cmb_overlay_layout, 1)
        lay.addLayout(row_l)

        row_gap = QHBoxLayout()
        row_gap.addWidget(QLabel("组间距"))
        self.spin_overlay_gap = QSpinBox()
        self.spin_overlay_gap.setRange(0, 80)
        self.spin_overlay_gap.setValue(int(self._state.get("overlay_gap", 12) or 12))
        self.spin_overlay_gap.valueChanged.connect(self._on_overlay_gap_changed)
        row_gap.addWidget(self.spin_overlay_gap)
        lay.addLayout(row_gap)

        row_cfg = QHBoxLayout()
        b_export = QPushButton("导出配置")
        b_import = QPushButton("导入配置")
        b_export.clicked.connect(self._export_config)
        b_import.clicked.connect(self._import_config)
        row_cfg.addWidget(b_export)
        row_cfg.addWidget(b_import)
        lay.addLayout(row_cfg)

        b_diag = QPushButton("微信OCR诊断")
        b_diag.clicked.connect(self._diagnose_wechat)
        lay.addWidget(b_diag)
        lay.addStretch(1)

    def _kb_text(self) -> str:
        return f"知识库 {len(self.kb)} 条"

    def _rebuild_display_after_kb_reload(self) -> int:
        updated = 0
        for idx, raw in list(self._raw_text_cache.items()):
            it = self._display_cache.get(int(idx))
            if not (isinstance(it, (list, tuple)) and len(it) == 4):
                continue
            x1, y1, x2, old_disp = it
            new_disp = self.kb.resolve_display_lines(str(raw or ""))
            if str(new_disp) != str(old_disp):
                self._display_cache[int(idx)] = (x1, y1, x2, new_disp)
                updated += 1
        return updated

    def _maybe_hot_reload_kb(self):
        now = time.monotonic()
        if (now - self._kb_hot_reload_last_check) < self._kb_hot_reload_interval_s:
            return
        self._kb_hot_reload_last_check = now
        try:
            changed = self.kb.reload_if_changed()
        except Exception as e:
            self.status_label.setText(f"知识库热更新失败: {e}")
            return
        if not changed:
            return
        refreshed = self._rebuild_display_after_kb_reload()
        self.kb_label.setText(self._kb_text())
        if refreshed > 0:
            self._refresh_display()
        self.status_label.setText(f"知识库已热更新（外部变更）: 刷新 {refreshed} 处")

    def _on_dedupe_slider(self, v: int):
        self._dedupe_level = int(v)
        self.kb.set_similarity_level(self._dedupe_level)
        mark = "（推荐）" if self._dedupe_level == 90 else ""
        self.lb_dedupe.setText(f"{self._dedupe_level}{mark}")

    def _set_color_pick_ui(self, color: Optional[str], tol: Optional[int] = None, min_ratio: Optional[float] = None):
        if not hasattr(self, "lb_color_pick") or not hasattr(self, "lb_color_chip"):
            return
        c = str(color or "").strip().lower()
        if not c:
            self.lb_color_pick.setText("色块: 未选择")
            self.lb_color_chip.setStyleSheet("border: 1px solid #445066; border-radius: 3px; background: #121927;")
            return
        if tol is None or min_ratio is None:
            self.lb_color_pick.setText(f"色块: {c}")
        else:
            self.lb_color_pick.setText(f"色块: {c}  tol={int(tol)}  ratio>={float(min_ratio):.3f}")
        self.lb_color_chip.setStyleSheet(
            f"border: 1px solid #445066; border-radius: 3px; background: {c};"
        )

    def _set_text_probe_ui(self, idx: int, keyword: str, matched: Optional[bool], observed: str = ""):
        if not hasattr(self, "lb_text_probe"):
            return
        kw = str(keyword or "").strip()
        if not kw:
            self.lb_text_probe.setText("文字: 未设置触发词")
            return
        if matched is True:
            state = "命中"
        elif matched is False:
            state = "未命中"
        else:
            state = "检测中"
        obs = str(observed or "").replace("\n", " ").strip()
        if len(obs) > 26:
            obs = obs[:26] + "..."
        seg_obs = f" | OCR: {obs}" if obs else ""
        self.lb_text_probe.setText(
            f"文字 R{int(idx) + 1}: {state} | 关键词: {kw}{seg_obs}"
        )

    def _set_text_probe_ui_threadsafe(self, idx: int, keyword: str, matched: Optional[bool], observed: str = ""):
        QTimer.singleShot(
            0,
            lambda i=int(idx), k=str(keyword or ""), m=matched, o=str(observed or ""):
            self._set_text_probe_ui(i, k, m, o),
        )

    def _refresh_trigger_probe_panels(self):
        color_set = False
        text_set = False
        for idx in sorted(self._region_triggers.keys()):
            trig = self._region_triggers.get(idx)
            if not isinstance(trig, dict):
                continue
            t = str(trig.get("type", "")).strip().lower()
            if (not color_set) and t == "color":
                self._set_color_pick_ui(
                    str(trig.get("color", "")).strip().lower(),
                    int(trig.get("tol", 0) or 0),
                    float(trig.get("min_ratio", 0.0) or 0.0),
                )
                color_set = True
            if (not text_set) and t == "text":
                self._set_text_probe_ui(int(idx), str(trig.get("keyword", "")), None, "")
                text_set = True
            if color_set and text_set:
                break
        if not color_set:
            self._set_color_pick_ui(None)
        if not text_set:
            self._set_text_probe_ui(-1, "", None, "")

    def _on_overlay_auto_passthrough_changed(self, checked: bool):
        self._set_overlay_passthrough(bool(checked), from_context=False)

    def _on_overlay_capture_exclude_changed(self, checked: bool):
        self._set_overlay_capture_excluded(bool(checked), from_button=False)

    def _set_overlay_passthrough(self, enabled: bool, from_context: bool = False):
        self.chk_overlay_auto_pt.blockSignals(True)
        self.chk_overlay_auto_pt.setChecked(bool(enabled))
        self.chk_overlay_auto_pt.blockSignals(False)
        if enabled:
            self.overlay.lock()
        else:
            self.overlay.unlock()
        self._schedule_save()
        if from_context:
            self.status_label.setText("悬浮窗已设为透明（鼠标穿透）" if enabled else "悬浮窗已设为遮挡（可交互）")
        else:
            self.status_label.setText("悬浮窗自动穿透已开启" if enabled else "悬浮窗自动穿透已关闭")

    def _set_overlay_capture_excluded(self, enabled: bool, from_button: bool = False):
        self.chk_overlay_capture_exclude.blockSignals(True)
        self.chk_overlay_capture_exclude.setChecked(bool(enabled))
        self.chk_overlay_capture_exclude.blockSignals(False)
        self.overlay.set_capture_exclude_enabled(bool(enabled))
        self._schedule_save()
        if from_button:
            self.status_label.setText("悬浮窗已设为录屏隐藏（不被捕获）" if enabled else "悬浮窗已设为录屏可见（可被捕获）")
        else:
            self.status_label.setText("悬浮窗录屏隐藏已开启" if enabled else "悬浮窗录屏隐藏已关闭")

    def _on_show_placeholder_changed(self, checked: bool):
        self._schedule_save()
        self.status_label.setText("已显示识别中占位文本" if checked else "已隐藏识别中占位文本")

    def _on_rt_use_l2_changed(self, checked: bool):
        self._schedule_save()
        self.status_label.setText(
            "实时L2相似缓存已开启（可能更快）" if checked else "实时L2相似缓存已关闭（更准确）"
        )

    def _show_placeholder_enabled(self) -> bool:
        if hasattr(self, "chk_show_placeholder"):
            return bool(self.chk_show_placeholder.isChecked())
        return bool(self._state.get("show_placeholder", False))

    def _rt_use_l2_enabled(self) -> bool:
        if hasattr(self, "chk_rt_use_l2"):
            return bool(self.chk_rt_use_l2.isChecked())
        return bool(self._state.get("rt_use_l2_cache", False))

    def _on_overlay_layout_changed(self, _idx: int):
        mode = self.cmb_overlay_layout.currentData()
        self.overlay.set_layout_mode(str(mode or "follow"))
        self._refresh_display()

    def _on_overlay_gap_changed(self, v: int):
        self.overlay.set_layout_gap(int(v))
        self._refresh_display()

    def _on_capture_mode_changed(self, _idx: int):
        mode = str(self.cmb_capture_mode.currentData() or CAP_AUTO_PW)
        self.capture_svc.set_capture_mode(mode)
        self._schedule_save()
        self.status_label.setText("截图模式已切换 | " + self.capture_svc.debug_info())

    def _pick_toy_image(self, which: int):
        _ = which

    def _pick_toy_sound(self):
        pass

    def _set_toy_frame(self, path: str):
        if path and path in self._toy_icon_cache:
            self.btn_toy.setIcon(self._toy_icon_cache[path])
            self.btn_toy.setIconSize(self.btn_toy.size())
            self.btn_toy.setText("")
            return
        if path and os.path.isfile(path):
            pm = self._load_toy_pixmap(path)
            if not pm.isNull():
                scaled = pm.scaled(self.btn_toy.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation)
                icon = QIcon(scaled)
                self._toy_icon_cache[path] = icon
                self.btn_toy.setIcon(icon)
                self.btn_toy.setIconSize(self.btn_toy.size())
                self.btn_toy.setText("")
                return
        self.btn_toy.setIcon(QIcon())
        self.btn_toy.setText("")

    def _load_toy_pixmap(self, path: str) -> QPixmap:
        """把无 alpha 的棋盘底图转成透明（仅处理边缘连通背景）。"""
        try:
            img = Image.open(path).convert("RGBA")
        except Exception:
            return QPixmap(path)

        w, h = img.size
        if w < 8 or h < 8:
            q = QImage(path)
            return QPixmap.fromImage(q) if not q.isNull() else QPixmap(path)

        px = img.load()
        border = []
        for x in range(w):
            border.append(px[x, 0][:3])
            border.append(px[x, h - 1][:3])
        for y in range(h):
            border.append(px[0, y][:3])
            border.append(px[w - 1, y][:3])

        # 统计边缘主色（通常是棋盘两种灰色）
        freq = {}
        for c in border:
            freq[c] = freq.get(c, 0) + 1
        bg_colors = [k for k, _ in sorted(freq.items(), key=lambda kv: kv[1], reverse=True)[:3]]

        def near_bg(rgb):
            r, g, b = rgb
            for br, bg, bb in bg_colors:
                if abs(r - br) <= 10 and abs(g - bg) <= 10 and abs(b - bb) <= 10:
                    return True
            return False

        vis = [[False] * w for _ in range(h)]
        q = deque()
        for x in range(w):
            q.append((x, 0))
            q.append((x, h - 1))
        for y in range(h):
            q.append((0, y))
            q.append((w - 1, y))

        # 只清除“从边界连通的背景”，避免误删角色内部浅色
        while q:
            x, y = q.popleft()
            if x < 0 or y < 0 or x >= w or y >= h or vis[y][x]:
                continue
            vis[y][x] = True
            r, g, b, a = px[x, y]
            if not near_bg((r, g, b)):
                continue
            px[x, y] = (r, g, b, 0)
            q.append((x + 1, y))
            q.append((x - 1, y))
            q.append((x, y + 1))
            q.append((x, y - 1))

        data = img.tobytes("raw", "RGBA")
        qimg = QImage(data, w, h, w * 4, QImage.Format_RGBA8888)
        return QPixmap.fromImage(qimg.copy())

    def _update_toy_button(self):
        self._set_toy_frame(self._toy_img1)

    def _preload_toy_assets(self):
        for path in (self._toy_img1, self._toy_img2, self._toy_img3):
            if not path or not os.path.isfile(path):
                continue
            pm = self._load_toy_pixmap(path)
            if pm.isNull():
                continue
            self._toy_pixmap_cache[path] = pm
            scaled = pm.scaled(self.btn_toy.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation)
            self._toy_icon_cache[path] = QIcon(scaled)
        if self._toy_player is not None and self._toy_audio is not None:
            if self._toy_sound and os.path.isfile(self._toy_sound):
                self._toy_player.setSource(QUrl.fromLocalFile(self._toy_sound))

    def _play_toy_sound(self):
        if not self._toy_sound or not os.path.isfile(self._toy_sound):
            return
        if self._toy_player is None or self._toy_audio is None:
            return
        self._toy_player.stop()
        self._toy_player.setPosition(0)
        self._toy_player.play()

    def _on_toy_click(self):
        self._toy_anim_token += 1
        token = self._toy_anim_token
        self._toy_animating = True
        self._cancel_toy_timers()
        # 打断后立即从图1开始
        self._set_toy_frame(self._toy_img1)
        self._play_toy_sound()

        def schedule(ms: int, fn):
            t = QTimer(self)
            t.setSingleShot(True)
            t.timeout.connect(fn)
            t.start(ms)
            self._toy_timers.append(t)

        def step2():
            if token != self._toy_anim_token:
                return
            self._set_toy_frame(self._toy_img2 or self._toy_img1)

        def step3():
            if token != self._toy_anim_token:
                return
            self._set_toy_frame(self._toy_img3 or self._toy_img2 or self._toy_img1)

        def finish():
            if token != self._toy_anim_token:
                return
            self._set_toy_frame(self._toy_img1)
            self._toy_animating = False
            self._cancel_toy_timers()

        # 1秒内完成三张切换（可打断重启）
        schedule(120, step2)
        schedule(620, step3)
        schedule(1000, finish)

    def _cancel_toy_timers(self):
        for t in self._toy_timers:
            try:
                t.stop()
                t.deleteLater()
            except Exception:
                pass
        self._toy_timers.clear()

    def _set_mode(self, mode: str):
        self._ocr_mode = mode
        if mode == MODE_PRECISE:
            self._ocr_svc.warmup_easyocr()
        elif mode == MODE_WECHAT:
            ok, msg = self._ocr_svc.diagnose_wechat()
            self.status_label.setText(msg)
            if not ok:
                QMessageBox.warning(self, "微信OCR", msg)

    def refresh_windows(self):
        self._window_map = {}
        wins = WindowCapture.list_windows()
        for hwnd, title in wins:
            key = title if title not in self._window_map else f"{title} ({hwnd})"
            self._window_map[key] = hwnd
        self.window_combo.blockSignals(True)
        self.window_combo.clear()
        self.window_combo.addItems(list(self._window_map.keys()))
        self.window_combo.blockSignals(False)
        if self.capture_svc.title and self.capture_svc.title in self._window_map:
            idx = self.window_combo.findText(self.capture_svc.title)
            if idx >= 0:
                self.window_combo.setCurrentIndex(idx)
        elif self.window_combo.count() > 0:
            self.window_combo.setCurrentIndex(0)

    def _on_window_select(self, _idx: int):
        key = self.window_combo.currentText().strip()
        if not key:
            return
        hwnd = self._window_map.get(key)
        if hwnd:
            self.capture_svc.set_window(hwnd)
            self.status_label.setText(self.capture_svc.debug_info())

    def _on_region_added(self, region):
        if self._pending_scope_set is not None:
            ctx = self._pending_scope_set
            self._pending_scope_set = None
            self._set_trigger_scope(ctx["idx"], region)
            return
        self.regions.append(region)
        idx = len(self.regions) - 1
        self.group_svc.ensure_region(idx)
        self._sync_service_refs()
        self.canvas.set_regions(self.regions)
        self._update_region_labels()
        self._refresh_group_panel()
        self._schedule_save()
        self.status_label.setText(f"已标记 {len(self.regions)} 个区域")

    def _group_name(self, gid: int) -> str:
        return self.group_svc.group_name(int(gid))

    def _sync_service_refs(self):
        self._groups = self.group_svc.groups
        self._next_group_id = self.group_svc.next_group_id
        self._region_group = self.group_svc.region_group
        self._region_triggers = self.trigger_svc.region_triggers

    def _region_gid(self, idx: int) -> int:
        return self.group_svc.region_gid(int(idx))

    def _group_visible(self, gid: int) -> bool:
        return self.group_svc.group_visible(int(gid))

    def _set_group_visible(self, gid: int, visible: bool):
        self.group_svc.set_group_visible(int(gid), bool(visible))

    def _current_group_gid(self) -> Optional[int]:
        if not hasattr(self, "list_groups"):
            return None
        item = self.list_groups.currentItem()
        if item is None:
            return None
        v = item.data(Qt.UserRole)
        try:
            return int(v)
        except Exception:
            return None

    def _refresh_group_panel(self):
        if not hasattr(self, "list_groups"):
            return
        self._group_panel_refreshing = True
        cur_gid = self._current_group_gid()
        self.list_groups.clear()
        for gid in sorted(self._groups.keys()):
            cnt = sum(1 for i in range(len(self.regions)) if self._region_gid(i) == gid)
            txt = f"G{gid} {self._group_name(gid)}  ({cnt})"
            it = QListWidgetItem(txt)
            it.setData(Qt.UserRole, gid)
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsSelectable | Qt.ItemIsEnabled)
            it.setCheckState(Qt.Checked if self._group_visible(gid) else Qt.Unchecked)
            self.list_groups.addItem(it)
        if self.list_groups.count() > 0:
            target_row = 0
            if cur_gid is not None:
                for row in range(self.list_groups.count()):
                    if int(self.list_groups.item(row).data(Qt.UserRole)) == int(cur_gid):
                        target_row = row
                        break
            self.list_groups.setCurrentRow(target_row)
        self._group_panel_refreshing = False

    def _on_group_item_changed(self, item: QListWidgetItem):
        if self._group_panel_refreshing:
            return
        if item is None:
            return
        gid = int(item.data(Qt.UserRole))
        self._set_group_visible(gid, item.checkState() == Qt.Checked)
        self._schedule_save()
        self._refresh_display()

    def _on_group_new(self):
        gid = self._create_group()
        if gid is not None:
            self._refresh_group_panel()
            self.status_label.setText(f"已创建分组 G{gid} {self._group_name(gid)}")

    def _on_group_rename(self):
        gid = self._current_group_gid()
        if gid is None:
            return
        if gid == 0:
            QMessageBox.warning(self, "分组", "未分组不可重命名。")
            return
        curr = self._group_name(gid)
        name, ok = QInputDialog.getText(self, "重命名分组", "新名称：", text=curr)
        if not ok:
            return
        name = (name or "").strip()
        if not name:
            return
        self._groups[gid]["name"] = name
        self._refresh_group_panel()
        self._schedule_save()
        self.status_label.setText(f"G{gid} 已重命名为 {name}")

    def _on_group_delete(self):
        gid = self._current_group_gid()
        if gid is None:
            return
        self._delete_group(gid)
        self._refresh_group_panel()

    def _on_group_show_all(self):
        for gid in self._groups.keys():
            self._set_group_visible(gid, True)
        self._refresh_group_panel()
        self._schedule_save()
        self._refresh_display()

    def _on_group_set_visible_selected(self, visible: bool):
        gid = self._current_group_gid()
        if gid is None:
            return
        self._set_group_visible(gid, visible)
        self._refresh_group_panel()
        self._schedule_save()
        self._refresh_display()

    def _on_group_apply_trigger_selected(self, action: str):
        gid = self._current_group_gid()
        if gid is None:
            return
        self._assign_group_trigger(gid, action)

    def _update_region_labels(self):
        labels = {}
        for i in range(len(self.regions)):
            gid = self._region_gid(i)
            trig = self._get_region_trigger(i)
            if trig:
                ttype = trig.get("type", "")
                scope_mark = "⊙" if trig.get("scope") else ""
                if ttype == "text":
                    labels[i] = f"{i + 1}|G{gid}|Tk{scope_mark}"
                elif ttype == "color":
                    labels[i] = f"{i + 1}|G{gid}|Tc{scope_mark}"
                else:
                    labels[i] = f"{i + 1}|G{gid}|T{scope_mark}"
            else:
                labels[i] = f"{i + 1}|G{gid}"
        self.canvas.set_region_labels(labels)

    def _create_group(self) -> Optional[int]:
        name, ok = QInputDialog.getText(self, "新增分组", "分组名称：", text=f"分组{self.group_svc.next_group_id}")
        if not ok:
            return None
        gid = self.group_svc.create_group((name or "").strip())
        self._sync_service_refs()
        self._schedule_save()
        return gid

    def _assign_region_group(self, idx: int, gid: int):
        self.group_svc.set_region_group(int(idx), int(gid), len(self.regions))
        self._sync_service_refs()
        self._update_region_labels()
        self._refresh_group_panel()
        self._schedule_save()
        self.status_label.setText(f"区域 {idx + 1} -> G{gid} {self._group_name(gid)}")

    def _assign_group_trigger(self, gid: int, action: str):
        members = [i for i in range(len(self.regions)) if self._region_gid(i) == gid]
        if not members:
            return
        self._configure_region_trigger(members[0], action)
        trig = self._region_triggers.get(members[0])
        if action == "trigger_clear":
            for i in members:
                self._region_triggers.pop(i, None)
            self._schedule_save()
            self.status_label.setText(f"G{gid} 触发器已清除")
            self._refresh_trigger_probe_panels()
            self._refresh_group_panel()
            return
        if not isinstance(trig, dict):
            return
        for i in members:
            self._region_triggers[i] = dict(trig)
        self._schedule_save()
        self.status_label.setText(f"G{gid} 已应用触发器（{len(members)}个框）")
        self._refresh_trigger_probe_panels()
        self._refresh_group_panel()

    def _delete_group(self, gid: int):
        if int(gid) == 0:
            QMessageBox.warning(self, "分组", "未分组为系统默认分组，不可删除。")
            return
        if gid not in self.group_svc.groups:
            return
        self.group_svc.delete_group(int(gid), len(self.regions))
        self._sync_service_refs()
        self._update_region_labels()
        self._refresh_group_panel()
        self._schedule_save()
        self.status_label.setText(f"G{gid} 已删除，成员已归入未分组")

    def _delete_group_regions(self, gid: int):
        if gid not in self._groups:
            return
        members = [i for i in range(len(self.regions)) if self._region_gid(i) == gid]
        if not members:
            return
        for idx in sorted(members, reverse=True):
            self._delete_region_by_index(idx)
        self._refresh_group_panel()
        self._schedule_save()
        self.status_label.setText(f"G{gid} 已删除 {len(members)} 个区域")

    def _normalize_match_text(self, s: str) -> str:
        return self.trigger_svc.normalize_match_text(s)

    def _get_region_trigger(self, idx: int) -> dict:
        return self.trigger_svc.get(int(idx))

    def _on_overlay_bubble_action(self, idx: int, action: str):
        if action == "overlay_passthrough":
            self._set_overlay_passthrough(True, from_context=True)
            return
        if action == "overlay_blocking":
            self._set_overlay_passthrough(False, from_context=True)
            return
        if action == "overlay_reset_pos_all":
            self.overlay.load_custom_pos({}, len(self.regions))
            self._refresh_display()
            self._schedule_save()
            self.status_label.setText("已重置全部气泡位置")
            return
        if action == "bubble_reset_pos":
            self.overlay.reset_pos_idx(int(idx))
            self._refresh_display()
            self._schedule_save()
            self.status_label.setText(f"已重置区域 {int(idx) + 1} 气泡位置")
            return
        if action == "reocr":
            self._reocr_region(int(idx))
            return
        self._configure_region_trigger(idx, action)

    def _configure_region_trigger(self, idx: int, action: str):
        if idx < 0 or idx >= len(self.regions):
            return
        if action == "trigger_clear":
            self.trigger_svc.clear_idx(int(idx))
            self._sync_service_refs()
            self._schedule_save()
            self._refresh_trigger_probe_panels()
            self.status_label.setText(f"区域 {idx + 1} 触发器已清除")
            return
        if action == "trigger_scope_set":
            trig = self._get_region_trigger(idx)
            if not trig:
                QMessageBox.warning(self, "触发范围", "请先为该区域设置文字或色块触发器后再设置检测范围")
                return
            if self.screenshot_img is None:
                QMessageBox.warning(self, "触发范围", "请先截图后再框选触发检测范围")
                return
            self._pending_scope_set = {"idx": idx}
            self.status_label.setText(
                f"请在截图上拖拽框选区域 {idx + 1} 的触发检测范围（右键或再次截图可取消）"
            )
            return
        if action == "trigger_scope_clear":
            self._clear_trigger_scope(idx)
            return
        if action == "trigger_text":
            curr = self._get_region_trigger(idx)
            default = str(curr.get("keyword", "")) if curr.get("type") == "text" else ""
            text, ok = QInputDialog.getText(self, "文字触发器", "出现该文字时才翻译：", text=default)
            if not ok:
                return
            kw = (text or "").strip()
            if not kw:
                QMessageBox.warning(self, "触发器", "关键词不能为空")
                return
            self.trigger_svc.set_text(int(idx), kw)
            self._sync_service_refs()
            self._schedule_save()
            self._set_text_probe_ui(idx, kw, None, "")
            self.status_label.setText(f"区域 {idx + 1} 已设置文字触发器: {kw}")
            self._offer_trigger_scope(idx)  # Bug3 fix: 询问生效范围
            return
        if action == "trigger_color":
            curr = self._get_region_trigger(idx)
            if self.screenshot_img is not None:
                self._pending_color_pick = {
                    "idx": idx,
                }
                self.canvas.enable_pick_once(True)
                self.status_label.setText(
                    f"请单击目标色块（可在框内或框外），系统将自动识别；框外点击会自动设置外部检测范围"
                )
                return
            QMessageBox.warning(self, "色块触发器", "请先截图后再设置色块触发器。")

    def _on_canvas_left_pick(self, ix: int, iy: int):
        ctx = self._pending_color_pick
        self._pending_color_pick = None
        if not ctx:
            return
        if self.screenshot_img is None:
            self.status_label.setText("取色失败：当前没有截图")
            return
        idx = int(ctx.get("idx", -1))
        if idx < 0 or idx >= len(self.regions):
            self.status_label.setText("取色失败：区域已变化")
            return
        x1, y1, x2, y2 = self.regions[idx]
        if x2 <= x1 or y2 <= y1:
            self.status_label.setText("取色失败：区域无效")
            return
        inside = (x1 <= int(ix) < x2 and y1 <= int(iy) < y2)
        if inside:
            sx1, sy1, sx2, sy2 = x1, y1, x2, y2
            lx = max(0, min(sx2 - sx1 - 1, int(ix) - int(sx1)))
            ly = max(0, min(sy2 - sy1 - 1, int(iy) - int(sy1)))
        else:
            iw, ih = self.screenshot_img.size
            pad = 36
            sx1 = max(0, int(ix) - pad)
            sy1 = max(0, int(iy) - pad)
            sx2 = min(iw, int(ix) + pad)
            sy2 = min(ih, int(iy) + pad)
            if (sx2 - sx1) < 6 or (sy2 - sy1) < 6:
                self.status_label.setText("取色失败：框外取色区域过小")
                return
            lx = max(0, min(sx2 - sx1 - 1, int(ix) - int(sx1)))
            ly = max(0, min(sy2 - sy1 - 1, int(iy) - int(sy1)))
        crop = self.screenshot_img.crop((sx1, sy1, sx2, sy2))
        color, tol, min_ratio = self._auto_detect_color_block(crop, lx, ly)
        self.trigger_svc.set_color(int(idx), color.lower(), int(tol), float(min_ratio))
        if not inside:
            self.trigger_svc.set_scope(int(idx), (sx1, sy1, sx2, sy2))
        self._sync_service_refs()
        self._update_region_labels()
        self._schedule_save()
        self._set_color_pick_ui(color.lower(), int(tol), float(min_ratio))
        if inside:
            self.status_label.setText(
                f"区域 {idx + 1} 色块触发器已自动设置: {color.lower()} tol={int(tol)} ratio>={float(min_ratio):.3f}"
            )
        else:
            self.status_label.setText(
                f"区域 {idx + 1} 色块触发器已设置(框外): {color.lower()} tol={int(tol)} ratio>={float(min_ratio):.3f} "
                f"| 外部范围=({sx1},{sy1})→({sx2},{sy2})"
            )
        self._offer_trigger_scope(idx)  # Bug3 fix: 询问生效范围

    def _offer_trigger_scope(self, idx: int):
        """Bug3: 触发器设置后询问是否同步到整组。"""
        gid = self._region_gid(idx)
        members = [j for j in range(len(self.regions)) if self._region_gid(j) == gid and j != idx]
        if not members:
            return
        reply = QMessageBox.question(
            self,
            "触发器生效范围",
            f"是否将此触发器同步到整组 G{gid} {self._group_name(gid)}（共 {len(members) + 1} 个区域）？\n"
            f"选 Yes = 整组同步，选 No = 仅当前区域",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        trig = self._region_triggers.get(idx)
        if not isinstance(trig, dict):
            return
        for j in members:
            self._region_triggers[j] = dict(trig)
        self._sync_service_refs()
        self._schedule_save()
        self._refresh_trigger_probe_panels()
        self.status_label.setText(
            f"触发器已同步到 G{gid} 整组（共 {len(members) + 1} 个区域）"
        )

    def _set_trigger_scope(self, idx: int, scope_region: tuple):
        """保存触发器的检测子区域（屏幕坐标）。"""
        if idx < 0 or idx >= len(self.regions):
            self.status_label.setText("触发范围设置失败：区域不存在")
            return
        x1, y1, x2, y2 = (int(scope_region[0]), int(scope_region[1]),
                           int(scope_region[2]), int(scope_region[3]))
        if x2 - x1 < 4 or y2 - y1 < 4:
            self.status_label.setText("触发范围太小，请重新框选（最小 4×4 像素）")
            return
        self.trigger_svc.set_scope(idx, (x1, y1, x2, y2))
        self._sync_service_refs()
        self._update_region_labels()
        self._schedule_save()
        self.status_label.setText(
            f"区域 {idx + 1} 触发检测范围已设置: ({x1},{y1})→({x2},{y2})"
        )

    def _clear_trigger_scope(self, idx: int):
        """清除触发器检测子区域，恢复为全区域检测。"""
        if idx < 0 or idx >= len(self.regions):
            return
        self.trigger_svc.clear_scope(idx)
        self._sync_service_refs()
        self._update_region_labels()
        self._schedule_save()
        self.status_label.setText(f"区域 {idx + 1} 触发检测范围已清除（恢复全区域检测）")

    def _auto_detect_color_block(self, crop: Image.Image, lx: int, ly: int) -> tuple[str, int, float]:
        return self.trigger_svc.auto_detect_color_block(crop, lx, ly)

    def _match_color_trigger(self, crop: Image.Image, trig: dict) -> bool:
        return self.trigger_svc.match_color(crop, trig)

    def _match_text_trigger(self, raw_text: str, trig: dict) -> bool:
        return self.trigger_svc.match_text(raw_text, trig)

    def _delete_region_by_index(self, idx: int):
        if idx < 0 or idx >= len(self.regions):
            return
        self.regions.pop(idx)
        # Fix Bug2: 对所有区域索引缓存做统一重新索引，防止删除后索引错乱
        def _reindex(d: dict) -> dict:
            return {
                (k if k < idx else k - 1): v
                for k, v in d.items()
                if k != idx
            }
        self._display_cache       = _reindex(self._display_cache)
        self._trigger_miss_since  = _reindex(self._trigger_miss_since)
        with self._ai_entries_lock:
            self._ai_latest_entries = _reindex(self._ai_latest_entries)
            for k, v in self._ai_latest_entries.items():
                if isinstance(v, dict):
                    v["sid"] = int(k) + 1
        self._prev_thumbs         = _reindex(self._prev_thumbs)
        self._region_last_change_at   = _reindex(self._region_last_change_at)
        self._region_last_submit_at   = _reindex(self._region_last_submit_at)
        self._region_last_submit_thumb = _reindex(self._region_last_submit_thumb)
        self.trigger_svc.reindex_after_region_delete(idx)
        self.group_svc.reindex_after_region_delete(idx)
        self.overlay.reindex_after_region_delete(idx)
        self._sync_service_refs()
        self.canvas.set_regions(self.regions)
        self._update_region_labels()
        self._refresh_group_panel()
        self._refresh_display()
        self._schedule_save()
        self.status_label.setText(f"已删除区域 {idx + 1}")

    def _on_canvas_context_menu(self, ix: int, iy: int, global_pos: QPoint):
        # 右键取消区域范围设置模式
        if self._pending_scope_set is not None:
            self._pending_scope_set = None
            self.status_label.setText("触发范围设置已取消")
        hit = -1
        for i in range(len(self.regions) - 1, -1, -1):
            x1, y1, x2, y2 = self.regions[i]
            if x1 <= ix <= x2 and y1 <= iy <= y2:
                hit = i
                break
        menu = QMenu(self)
        act_del = None
        act_text = None
        act_color = None
        act_clear_trigger = None
        act_scope_set = None
        act_scope_clear = None
        gid = None
        act_grp_text = None
        act_grp_color = None
        act_grp_clear = None
        act_grp_del = None
        act_grp_del_regions = None
        act_reocr = None
        assign_actions = {}
        if hit >= 0:
            gid = self._region_gid(hit)
            sub_assign = menu.addMenu(f"区域 {hit + 1}: 分配到分组")
            for gk in sorted(self._groups.keys()):
                a = sub_assign.addAction(f"G{gk} {self._group_name(gk)}")
                assign_actions[a] = gk
            a_new = sub_assign.addAction("+ 新建分组并分配")
            assign_actions[a_new] = "__new__"
            menu.addSeparator()
            act_text = menu.addAction(f"区域 {hit + 1}: 设置文字触发器")
            act_color = menu.addAction(f"区域 {hit + 1}: 设置色块触发器")
            act_clear_trigger = menu.addAction(f"区域 {hit + 1}: 清除触发器")
            _trig_hit = self._get_region_trigger(hit)
            if _trig_hit:
                act_scope_set = menu.addAction(f"区域 {hit + 1}: 设置触发检测范围↗")
                if _trig_hit.get("scope"):
                    act_scope_clear = menu.addAction(f"区域 {hit + 1}: 清除触发检测范围")
            menu.addSeparator()
            sub_group = menu.addMenu(f"G{gid}: 组操作")
            act_grp_text = sub_group.addAction("整组设置文字触发器")
            act_grp_color = sub_group.addAction("整组设置色块触发器")
            act_grp_clear = sub_group.addAction("整组清除触发器")
            act_grp_del_regions = sub_group.addAction("删除本组所有框")
            if gid != 0:
                act_grp_del = sub_group.addAction("删除此分组（成员回未分组）")
            menu.addSeparator()
            act_reocr = menu.addAction(f"重新识别区域 {hit + 1}")
            act_del = menu.addAction(f"删除区域 {hit + 1}")
        if hit < 0:
            a_create_group = menu.addAction("+ 新建分组")
        act_clear = menu.addAction("清空全部区域")
        chosen = menu.exec(global_pos)
        if hit < 0 and chosen == a_create_group:
            gid_new = self._create_group()
            if gid_new is not None:
                self.status_label.setText(f"已创建分组 G{gid_new} {self._group_name(gid_new)}")
        elif chosen in assign_actions:
            target = assign_actions.get(chosen)
            if target == "__new__":
                gid_new = self._create_group()
                if gid_new is not None:
                    self._assign_region_group(hit, gid_new)
            elif target is not None:
                self._assign_region_group(hit, int(target))
        elif act_text is not None and chosen == act_text:
            self._configure_region_trigger(hit, "trigger_text")
        elif act_color is not None and chosen == act_color:
            self._configure_region_trigger(hit, "trigger_color")
        elif act_clear_trigger is not None and chosen == act_clear_trigger:
            self._configure_region_trigger(hit, "trigger_clear")
        elif act_scope_set is not None and chosen == act_scope_set:
            self._configure_region_trigger(hit, "trigger_scope_set")
        elif act_scope_clear is not None and chosen == act_scope_clear:
            self._configure_region_trigger(hit, "trigger_scope_clear")
        elif act_grp_text is not None and chosen == act_grp_text:
            self._assign_group_trigger(gid, "trigger_text")
        elif act_grp_color is not None and chosen == act_grp_color:
            self._assign_group_trigger(gid, "trigger_color")
        elif act_grp_clear is not None and chosen == act_grp_clear:
            self._assign_group_trigger(gid, "trigger_clear")
        elif act_grp_del_regions is not None and chosen == act_grp_del_regions:
            self._delete_group_regions(gid)
        elif act_grp_del is not None and chosen == act_grp_del:
            self._delete_group(gid)
        elif act_reocr is not None and chosen == act_reocr:
            self._reocr_region(hit)
        elif act_del is not None and chosen == act_del:
            self._delete_region_by_index(hit)
        elif chosen == act_clear:
            self.clear_regions()

    def clear_regions(self):
        self._session_epoch += 1
        self._pending_color_pick = None
        self._pending_scope_set = None
        self.canvas.enable_pick_once(False)
        self.regions.clear()
        self.group_svc.clear_regions()
        self._prev_thumbs.clear()
        self._region_last_change_at.clear()
        self._region_last_submit_at.clear()
        self._region_last_submit_thumb.clear()
        self._display_cache.clear()
        self._raw_text_cache.clear()
        self._trigger_miss_since.clear()
        self.trigger_svc.clear()
        self._sync_service_refs()
        self._ai_pending.clear()
        self._ai_queued_idxs.clear()
        self._ai_latest_entries.clear()
        self._ai_batch_running = False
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
        self.canvas.clear_all()
        self.overlay.clear(preserve_positions=False)
        self._refresh_group_panel()
        self._refresh_trigger_probe_panels()
        self._schedule_save()

    def capture(self):
        self.status_label.setText("截图中...")
        QApplication.processEvents()
        try:
            img = self.capture_svc.capture()
        except Exception as e:
            QMessageBox.critical(self, "截图失败", str(e))
            self.status_label.setText("截图失败")
            return
        self.screenshot_img = img
        self._persist_session_capture()
        # Bug1 fix: 不清空区域/分组/触发器，只重置 OCR 缓存，保留用户标注数据
        self._session_epoch += 1
        self._pending_color_pick = None
        self._pending_scope_set = None
        self.canvas.enable_pick_once(False)
        self._prev_thumbs.clear()
        self._region_last_change_at.clear()
        self._region_last_submit_at.clear()
        self._region_last_submit_thumb.clear()
        self._display_cache.clear()
        self._raw_text_cache.clear()
        self._trigger_miss_since.clear()
        self._ai_pending.clear()
        self._ai_queued_idxs.clear()
        self._ai_latest_entries.clear()
        self._ai_batch_running = False
        for _q in (self._ocr_result_q, self._ai_req_q, self._ai_done_q):
            try:
                while True:
                    _q.get_nowait()
            except queue.Empty:
                pass
        self.canvas.set_image(img)
        self.canvas.set_regions(self.regions)
        self._update_region_labels()
        self.overlay.clear()
        self._schedule_save()
        self.status_label.setText("截图完成 | " + self.capture_svc.debug_info())

    def _refresh_display(self):
        if not self.screenshot_img:
            return
        if hasattr(self, "cmb_overlay_layout"):
            self.overlay.set_layout_mode(str(self.cmb_overlay_layout.currentData() or "follow"))
        if hasattr(self, "spin_overlay_gap"):
            self.overlay.set_layout_gap(int(self.spin_overlay_gap.value()))
        items = []
        overlay_items = []
        for k in sorted(self._display_cache.keys()):
            it = self._display_cache.get(k)
            if not self._group_visible(self._region_gid(int(k))):
                continue
            if it and len(it) == 4 and str(it[3]).strip():
                items.append(it)
                overlay_items.append((k, it[0], it[1], it[2], it[3]))
        self.canvas.set_overlays(items)
        if items and not self.overlay.isVisible():
            self.overlay.show()
        self.overlay.update_texts(overlay_items, self.screenshot_img.width, self.screenshot_img.height)

    def _run_fast_path(self, img: Image.Image, force: bool = False) -> bool:
        if self._ocr_mode == MODE_WECHAT:
            ok, msg = self._ocr_svc.diagnose_wechat()
            if not ok:
                self.status_label.setText(msg)
                return False
        epoch = self._session_epoch
        now = time.monotonic()
        submitted = 0
        skip_reasons: list[str] = []   # 仅 force 模式收集，用于单次识别提示
        has_text_trigger = any(
            str(self._get_region_trigger(i).get("type", "")).strip().lower() == "text"
            for i in range(len(self.regions))
        )
        if not has_text_trigger:
            self._set_text_probe_ui(-1, "", None, "")

        for i, (ox1, oy1, ox2, oy2) in enumerate(self.regions):
            if not self._group_visible(self._region_gid(i)):
                self._display_cache.pop(i, None)
                self._raw_text_cache.pop(int(i), None)
                continue
            crop = img.crop((ox1, oy1, ox2, oy2))
            trig = self._get_region_trigger(i)

            # ── 1. 色块触发器检查（含独立检测范围）──────────────────
            if trig.get("type") == "color":
                _scope = trig.get("scope")
                if _scope and len(_scope) == 4:
                    _check_crop = img.crop((int(_scope[0]), int(_scope[1]), int(_scope[2]), int(_scope[3])))
                else:
                    _check_crop = crop
                _color_matched, _actual, _required = self.trigger_svc.match_color_score(_check_crop, trig)
                if not _color_matched:
                    # 短暂误判时保持上一帧显示，避免实时模式闪烁。
                    first_miss = self._trigger_miss_since.get(i)
                    if first_miss is None:
                        self._trigger_miss_since[i] = now
                        continue
                    if (now - float(first_miss)) < 0.35:
                        continue
                    self._display_cache.pop(i, None)
                    self._raw_text_cache.pop(int(i), None)
                    if force:
                        skip_reasons.append(
                            f"区域{i + 1}: 色块颜色不符合 "
                            f"(需≥{_required * 100:.2f}%，实测{_actual * 100:.2f}%，"
                            f"目标色{trig.get('color', '?')} tol={trig.get('tol', '?')})"
                        )
                    continue
                self._trigger_miss_since.pop(i, None)
            else:
                self._trigger_miss_since.pop(i, None)

            # ── 2. L1/L2 缓存查找（廉价操作，不受稳定延迟限制）────
            #     实时模式下缓存命中即可立即更新显示并推送 AI，
            #     无需等待 stable_delay，解决首次不推 AI 问题。
            # force(单次识别) 强制走 OCR，避免历史哈希误绑定导致的错误复用。
            h1 = l1_hash(crop)
            h2 = l2_hash(crop)
            if not force:
                hit_l1 = self.kb.lookup_l1_with_key(h1)
                if hit_l1 is not None:
                    display, jp_key = hit_l1
                    # 文字触发器：缓存命中时也须验证
                    if trig.get("type") == "text" and not self._match_text_trigger(jp_key, trig):
                        self._set_text_probe_ui(i, str(trig.get("keyword", "")), False, jp_key)
                        self._display_cache.pop(i, None)
                        if force:
                            skip_reasons.append(
                                f"区域{i + 1}: 文字触发未匹配「{trig.get('keyword', '?')}」"
                            )
                        # 仍更新缩略图，以便后续检测内容变化
                        _t = make_thumbnail(crop)
                        if i not in self._prev_thumbs:
                            self._prev_thumbs[i] = _t
                            self._region_last_change_at[i] = now
                        elif is_changed(self._prev_thumbs[i], _t):
                            self._prev_thumbs[i] = _t
                            self._region_last_change_at[i] = now
                        continue
                    if trig.get("type") == "text":
                        self._set_text_probe_ui(i, str(trig.get("keyword", "")), True, jp_key)
                    display = self.kb.resolve_display_lines(jp_key)
                    self._display_cache[i] = (ox1, oy1, ox2, display)
                    self._raw_text_cache[int(i)] = str(jp_key)
                    _untrans_l = [
                        l.strip() for l in jp_key.split('\n')
                        if l.strip()
                        and not self.kb.is_blacklisted(l.strip())
                        and not (self.kb.lookup_text(l.strip()) or '').strip()
                    ]
                    if self._ai_svc.enabled and _untrans_l and int(i) not in self._ai_pending and int(i) not in self._ai_queued_idxs:
                        self._ai_queued_idxs.add(int(i))
                        _ai_raw = '\n'.join(_untrans_l)
                        with self._ai_entries_lock:
                            self._ai_latest_entries[int(i)] = {
                                "raw": _ai_raw, "canonical": _ai_raw,
                                "raw_full": jp_key, "line_canonicals": _untrans_l,
                                "rect": (ox1, oy1, ox2), "epoch": epoch, "sid": int(i) + 1,
                            }
                        self._ai_req_q.put((epoch, i, _ai_raw, _ai_raw, ox1, oy1, ox2))
                    _t = make_thumbnail(crop)
                    if i not in self._prev_thumbs:
                        self._prev_thumbs[i] = _t
                        self._region_last_change_at[i] = now
                    elif is_changed(self._prev_thumbs[i], _t):
                        self._prev_thumbs[i] = _t
                        self._region_last_change_at[i] = now
                    continue

                # 文字触发器不走 L2 感知哈希路径：dhash 会将视觉相似但内容不同的图
                # （如空卡槽 vs 有角色卡槽）误判为命中。
                # 同时，L2 命中不立即回写 L1，避免一次误命中被永久固化。
                hit = None
                if trig.get("type") != "text" and self._rt_use_l2_enabled():
                    hit = self.kb.lookup_l2(h2)
                if hit is not None:
                    display, jp_key = hit
                    if trig.get("type") == "text" and not self._match_text_trigger(jp_key, trig):
                        self._set_text_probe_ui(i, str(trig.get("keyword", "")), False, jp_key)
                        self._display_cache.pop(i, None)
                        if force:
                            skip_reasons.append(
                                f"区域{i + 1}: 文字触发未匹配「{trig.get('keyword', '?')}」"
                            )
                        _t = make_thumbnail(crop)
                        if i not in self._prev_thumbs:
                            self._prev_thumbs[i] = _t
                            self._region_last_change_at[i] = now
                        elif is_changed(self._prev_thumbs[i], _t):
                            self._prev_thumbs[i] = _t
                            self._region_last_change_at[i] = now
                        continue
                    if trig.get("type") == "text":
                        self._set_text_probe_ui(i, str(trig.get("keyword", "")), True, jp_key)
                    display = self.kb.resolve_display_lines(jp_key)
                    self._display_cache[i] = (ox1, oy1, ox2, display)
                    self._raw_text_cache[int(i)] = str(jp_key)
                    _untrans_l = [
                        l.strip() for l in jp_key.split('\n')
                        if l.strip()
                        and not self.kb.is_blacklisted(l.strip())
                        and not (self.kb.lookup_text(l.strip()) or '').strip()
                    ]
                    if self._ai_svc.enabled and _untrans_l and int(i) not in self._ai_pending and int(i) not in self._ai_queued_idxs:
                        self._ai_queued_idxs.add(int(i))
                        _ai_raw = '\n'.join(_untrans_l)
                        with self._ai_entries_lock:
                            self._ai_latest_entries[int(i)] = {
                                "raw": _ai_raw, "canonical": _ai_raw,
                                "raw_full": jp_key, "line_canonicals": _untrans_l,
                                "rect": (ox1, oy1, ox2), "epoch": epoch, "sid": int(i) + 1,
                            }
                        self._ai_req_q.put((epoch, i, _ai_raw, _ai_raw, ox1, oy1, ox2))
                    _t = make_thumbnail(crop)
                    if i not in self._prev_thumbs:
                        self._prev_thumbs[i] = _t
                        self._region_last_change_at[i] = now
                    elif is_changed(self._prev_thumbs[i], _t):
                        self._prev_thumbs[i] = _t
                        self._region_last_change_at[i] = now
                    continue

            # ── 3. 无缓存命中 → 稳定延迟检查 → 提交 OCR ───────────
            thumb = make_thumbnail(crop)
            prev_thumb = self._prev_thumbs.get(i)
            if prev_thumb is None:
                self._prev_thumbs[i] = thumb
                self._region_last_change_at[i] = now
            elif is_changed(prev_thumb, thumb):
                self._prev_thumbs[i] = thumb
                self._region_last_change_at[i] = now
                if not force:
                    # 实时场景：区域内容已变化时，先清掉旧显示，避免“旧文本挂在新卡面”。
                    self._display_cache.pop(i, None)
                    self._raw_text_cache.pop(int(i), None)
                    continue
            last_change = self._region_last_change_at.get(i, now)
            if (not force) and (now - last_change < self._ocr_stable_delay_s):
                continue
            last_submit_thumb = self._region_last_submit_thumb.get(i)
            last_submit_at = self._region_last_submit_at.get(i, 0.0)
            if (not force) and last_submit_thumb == thumb and (now - last_submit_at) < self._ocr_retry_same_thumb_s:
                continue

            if trig.get("type") != "text":
                # 已有稳定识别结果时不回填占位符，避免“识别中”闪烁。
                prev_item = self._display_cache.get(i)
                prev_text = ""
                if isinstance(prev_item, (list, tuple)) and len(prev_item) == 4:
                    prev_text = str(prev_item[3] or "").strip()
                if self._show_placeholder_enabled() and (not prev_text or prev_text == PLACEHOLDER):
                    self._display_cache[i] = (ox1, oy1, ox2, PLACEHOLDER)
            else:
                self._set_text_probe_ui(i, str(trig.get("keyword", "")), None, "")

            def make_cb(idx, a, b, c, key1, key2, e0):
                def on_done(_key, raw_text, _img):
                    if e0 != self._session_epoch:
                        return
                    if not raw_text:
                        cur_trig = self._get_region_trigger(idx)
                        if cur_trig.get("type") == "text":
                            self._set_text_probe_ui_threadsafe(
                                idx, str(cur_trig.get("keyword", "")), False, "<空>"
                            )
                        self._ocr_result_q.put((e0, idx, None))
                        return
                    self._raw_text_cache[int(idx)] = str(raw_text)
                    cur_trig = self._get_region_trigger(idx)
                    if cur_trig.get("type") == "text":
                        _matched = self._match_text_trigger(raw_text, cur_trig)
                        self._set_text_probe_ui_threadsafe(
                            idx, str(cur_trig.get("keyword", "")), _matched, raw_text
                        )
                        if not _matched:
                            self._ocr_result_q.put((e0, idx, None))
                            return
                    display, untrans_raw, untrans_canon = self.kb.add_lines(
                        raw_text, l1_key=key1, l2=key2
                    )
                    ai_raw = '\n'.join(untrans_raw)
                    with self._ai_entries_lock:
                        self._ai_latest_entries[int(idx)] = {
                            "raw": ai_raw,
                            "canonical": '\n'.join(untrans_canon),
                            "raw_full": raw_text,
                            "line_canonicals": untrans_canon,
                            "rect": (a, b, c),
                            "epoch": e0,
                            "sid": int(idx) + 1,
                        }
                    if self._ai_svc.enabled and untrans_raw and int(idx) not in self._ai_pending and int(idx) not in self._ai_queued_idxs:
                        self._ai_queued_idxs.add(int(idx))
                        self._ai_req_q.put((e0, idx, ai_raw, '\n'.join(untrans_canon), a, b, c))
                    self._ocr_result_q.put((e0, idx, (a, b, c, display)))
                return on_done

            queued = self._ocr_svc.submit(
                h1, crop.copy(), make_cb(i, ox1, oy1, ox2, h1, h2, epoch),
                mode=self._ocr_mode, fast=(not force)
            )
            if queued:
                self._region_last_submit_thumb[i] = thumb
                self._region_last_submit_at[i] = now
                submitted += 1

        # 收集结果：force 模式时存储跳过原因供 ocr_once 展示
        self._last_trigger_skip_reasons = skip_reasons
        if submitted == 0 and not self._display_cache and not skip_reasons:
            self.status_label.setText("未提交识别任务（区域未变化或队列繁忙）")
        return True

    def ocr_once(self):
        if not self.screenshot_img:
            QMessageBox.warning(self, "提示", "请先截图")
            return
        if not self.regions:
            QMessageBox.warning(self, "提示", "请先框选区域")
            return
        ok = self._run_fast_path(self.screenshot_img, force=True)
        if not ok:
            return
        skip_reasons = getattr(self, '_last_trigger_skip_reasons', [])
        if skip_reasons:
            self.status_label.setText("触发器跳过: " + " | ".join(skip_reasons))
        else:
            if not self.overlay.isVisible():
                self.overlay.show()
            self._refresh_display()
            self.kb_label.setText(self._kb_text())
            self.status_label.setText(f"识别中（OCR后台运行）— 知识库 {len(self.kb)} 条")

    def _reocr_region(self, idx: int):
        if self.screenshot_img is None:
            self.status_label.setText("请先截图后再重识别")
            return
        if idx < 0 or idx >= len(self.regions):
            self.status_label.setText("重识别失败：区域不存在")
            return
        x1, y1, x2, y2 = self.regions[idx]
        if x2 <= x1 or y2 <= y1:
            self.status_label.setText("重识别失败：区域无效")
            return
        epoch = self._session_epoch
        crop = self.screenshot_img.crop((x1, y1, x2, y2))
        h1 = l1_hash(crop)
        h2 = l2_hash(crop)
        thumb = make_thumbnail(crop)
        now = time.monotonic()
        self._prev_thumbs[idx] = thumb
        self._region_last_change_at[idx] = now
        self._region_last_submit_thumb[idx] = thumb
        self._region_last_submit_at[idx] = now
        trig = self._get_region_trigger(idx)
        if trig.get("type") != "text" and self._show_placeholder_enabled():
            self._display_cache[idx] = (x1, y1, x2, PLACEHOLDER)
            self._refresh_display()

        def on_done(_key, raw_text, _img):
            if epoch != self._session_epoch:
                return
            if not raw_text:
                self._ocr_result_q.put((epoch, idx, None))
                return
            self._raw_text_cache[int(idx)] = str(raw_text)
            cur_trig = self._get_region_trigger(idx)
            if cur_trig.get("type") == "text":
                _matched = self._match_text_trigger(raw_text, cur_trig)
                self._set_text_probe_ui_threadsafe(
                    idx, str(cur_trig.get("keyword", "")), _matched, raw_text
                )
                if not _matched:
                    self._ocr_result_q.put((epoch, idx, None))
                    return
            display, untrans_raw, untrans_canon = self.kb.add_lines(
                raw_text, l1_key=h1, l2=h2
            )
            ai_raw = '\n'.join(untrans_raw)
            with self._ai_entries_lock:
                self._ai_latest_entries[int(idx)] = {
                    "raw": ai_raw,
                    "canonical": '\n'.join(untrans_canon),
                    "raw_full": raw_text,
                    "line_canonicals": untrans_canon,
                    "rect": (x1, y1, x2),
                    "epoch": epoch,
                    "sid": int(idx) + 1,
                }
            if self._ai_svc.enabled and untrans_raw and int(idx) not in self._ai_pending and int(idx) not in self._ai_queued_idxs:
                self._ai_queued_idxs.add(int(idx))
                self._ai_req_q.put((epoch, idx, ai_raw, '\n'.join(untrans_canon), x1, y1, x2))
            self._ocr_result_q.put((epoch, idx, (x1, y1, x2, display)))

        queued = self._ocr_svc.submit(h1, crop.copy(), on_done, mode=self._ocr_mode, fast=False)
        if queued:
            self.status_label.setText(f"区域 {idx + 1} 已加入重识别队列")
        else:
            self.status_label.setText(f"区域 {idx + 1} 重识别提交失败（队列繁忙）")

    def toggle_rt(self):
        if self.running:
            self.running = False
            self._rt_timer.stop()
            self._rt_inflight = False
            self.btn_rt.setText("开始实时")
            self.status_label.setText("实时已停止")
            return
        if not self.regions:
            QMessageBox.warning(self, "提示", "请先截图并框选区域")
            return
        self.running = True
        self._rt_inflight = False
        self.btn_rt.setText("停止实时")
        if not self.overlay.isVisible():
            self.overlay.show()
        self._rt_fire()

    def _request_next_rt(self):
        if not self.running:
            return
        if self._rt_inflight:
            return
        self._rt_timer.stop()
        sec = int(self.spin_interval.value())
        if sec <= 0:
            self._rt_timer.start(80)
        else:
            self._rt_timer.start(max(100, sec * 1000))

    def _rt_fire(self):
        if not self.running:
            return
        if self._rt_inflight:
            return
        self._rt_req_id += 1
        rid = int(self._rt_req_id)
        self._rt_inflight = True
        self._rt_last_sent_at = time.monotonic()
        self._begin_rt_capture_guard(rid)
        def worker():
            try:
                img = self.capture_svc.capture()
                self._q.put(("screenshot", rid, img))
            except Exception as e:
                self._q.put(("err", rid, str(e)))
        threading.Thread(target=worker, daemon=True).start()

    def _begin_rt_capture_guard(self, rid: int):
        """实时截图前临时排除悬浮窗，避免 OCR 回读自身字幕。"""
        try:
            if not self.overlay.isVisible():
                return
            # 用户已开启“录屏隐藏”时无需临时切换
            want_excluded = bool(
                hasattr(self, "chk_overlay_capture_exclude")
                and self.chk_overlay_capture_exclude.isChecked()
            )
            if want_excluded:
                return
            self.overlay.set_capture_exclude_enabled(True)
            self._rt_temp_capture_exclude_active = True
            self._rt_temp_capture_exclude_rid = int(rid)
        except Exception:
            pass

    def _end_rt_capture_guard(self, rid: int):
        """实时截图完成后恢复用户的录屏捕获设置。"""
        if not self._rt_temp_capture_exclude_active:
            return
        if int(rid) != int(self._rt_temp_capture_exclude_rid):
            return
        try:
            want_excluded = bool(
                hasattr(self, "chk_overlay_capture_exclude")
                and self.chk_overlay_capture_exclude.isChecked()
            )
            self.overlay.set_capture_exclude_enabled(want_excluded)
        except Exception:
            pass
        finally:
            self._rt_temp_capture_exclude_active = False
            self._rt_temp_capture_exclude_rid = 0

    def _on_rt_watchdog(self):
        if not self.running or not self._rt_inflight:
            return
        if (time.monotonic() - self._rt_last_sent_at) < self._rt_watchdog_s:
            return
        self._rt_inflight = False
        self._end_rt_capture_guard(int(self._rt_req_id))
        self.status_label.setText("实时采集超时，自动重试中...")
        self._request_next_rt()

    def _drain_ai_requests(self):
        got = False
        try:
            while True:
                epoch, idx, raw_text, canonical, ox1, oy1, ox2 = self._ai_req_q.get_nowait()
                if epoch != self._session_epoch:
                    continue
                with self._ai_entries_lock:
                    _prev = dict(self._ai_latest_entries.get(int(idx), {}))
                _line_canon = _prev.get("line_canonicals")
                if _line_canon:
                    if all(
                        self.kb.is_blacklisted(c) or (self.kb.lookup_text(c) or '').strip()
                        for c in _line_canon
                    ):
                        continue  # 所有行已有译文，跳过
                else:
                    if self.kb.is_blacklisted(canonical) or self.kb.is_blacklisted(raw_text):
                        continue
                    exist = self.kb.lookup_text(canonical) or self.kb.lookup_text(raw_text)
                    if exist and str(exist).strip():   # 有非空译文则跳过
                        continue
                if int(idx) in self._ai_pending:   # 已在等待队列，避免重复累积
                    self._ai_queued_idxs.discard(int(idx))  # 出队时解除入队锁
                    continue
                self._ai_queued_idxs.discard(int(idx))  # 出队时解除入队锁
                self._ai_pending[int(idx)] = True
                with self._ai_entries_lock:
                    self._ai_latest_entries[int(idx)] = {
                        "raw": raw_text,
                        "canonical": canonical,
                        "raw_full": _prev.get("raw_full", ""),
                        "line_canonicals": _prev.get("line_canonicals"),
                        "rect": (ox1, oy1, ox2),
                        "epoch": epoch,
                        "sid": int(idx) + 1,
                    }
                got = True
        except queue.Empty:
            pass
        if got:
            self._ai_last_enqueue_at = time.monotonic()

    def _entry_all_translated(self, v: dict) -> bool:
        """entry 中所有未译行是否已全部完成翻译。"""
        lc = v.get("line_canonicals")
        if lc:
            return all(
                self.kb.is_blacklisted(c) or (self.kb.lookup_text(c) or '').strip()
                for c in lc
            )
        return bool(
            self.kb.is_blacklisted(str(v.get("canonical", "")))
            or self.kb.is_blacklisted(str(v.get("raw", "")))
            or
            (self.kb.lookup_text(str(v.get("canonical", ""))) or "").strip()
            or (self.kb.lookup_text(str(v.get("raw", ""))) or "").strip()
        )

    def _maybe_start_ai_batch(self):
        if not self._ai_svc.enabled or self._ai_batch_running or not self._ai_pending:
            return
        if time.monotonic() - self._ai_last_enqueue_at < 0.25:
            return
        with self._ai_entries_lock:
            _entries_copy = dict(self._ai_latest_entries)
        snapshot = {
            int(idx): v
            for idx, v in _entries_copy.items()
            if isinstance(v, dict)
            and int(v.get("epoch", -1)) == self._session_epoch
            and 0 <= int(idx) < len(self.regions)
            and str(v.get("raw", "")).strip()
            # 跳过 KB 中已有译文的条目，防止循环重发
            and not self._entry_all_translated(v)
        }
        if not snapshot:
            self._ai_pending = {}
            return
        self._ai_pending = {}
        self._ai_batch_running = True
        def worker(batch: dict):
            try:
                rows = sorted(batch.items(), key=lambda kv: int(kv[0]))
                indexed = [(v["sid"], v["raw"]) for _, v in rows]
                labels = {
                    v["sid"]: f"G{self.group_svc.region_gid(int(idx))} {self.group_svc.group_name(self.group_svc.region_gid(int(idx)))}"
                    for idx, v in rows
                }
                results = self._ai_svc.translate_indexed(indexed, labels=labels)
                self._ai_done_q.put(("ok", batch, results))
            except Exception as e:
                self._ai_done_q.put(("err", str(e), batch))
        threading.Thread(target=worker, args=(snapshot,), daemon=True).start()

    def _drain_ai_done(self):
        try:
            while True:
                msg = self._ai_done_q.get_nowait()
                self._ai_batch_running = False
                if msg[0] == "err":
                    self.status_label.setText(f"AI翻译失败: {msg[1]}")
                    continue
                _, batch, results = msg
                updated = 0
                for idx, payload in batch.items():
                    sid = int(payload.get("sid", int(idx) + 1))
                    ai_text = str(results.get(sid, "")).strip()
                    if not ai_text:
                        continue
                    line_canonicals = payload.get("line_canonicals")
                    raw_full = str(payload.get("raw_full", "")).strip()
                    if line_canonicals and raw_full:
                        ai_lines = ai_text.split('\n')
                        for j, canon in enumerate(line_canonicals):
                            lt = ai_lines[j].strip() if j < len(ai_lines) else ''
                            if lt and canon:
                                self.kb.add(canon, lt)
                    else:
                        canonical = str(payload.get("canonical", "")).strip() or str(payload.get("raw", "")).strip()
                        if canonical:
                            self.kb.add(canonical, ai_text)
                    # Fix Bug5: rect 解包加保护，防止键缺失或序列长度异常导致崩溃
                    try:
                        ox1, oy1, ox2 = payload["rect"]
                    except (KeyError, TypeError, ValueError):
                        continue
                    epoch = int(payload.get("epoch", -1))
                    if epoch != self._session_epoch:
                        continue
                    if line_canonicals and raw_full:
                        self._display_cache[int(idx)] = (ox1, oy1, ox2, self.kb.resolve_display_lines(raw_full))
                    else:
                        self._display_cache[int(idx)] = (ox1, oy1, ox2, ai_text)
                    updated += 1
                if updated:
                    self._refresh_display()
                    self.kb_label.setText(self._kb_text())
                    self.status_label.setText(f"AI翻译完成: 更新 {updated} 处")
        except queue.Empty:
            pass

    def _poll(self):
        self._maybe_hot_reload_kb()
        needs_refresh = False
        try:
            while True:
                epoch, idx, item = self._ocr_result_q.get_nowait()
                if epoch != self._session_epoch:
                    continue
                if item is None:
                    self._display_cache.pop(idx, None)
                    self._raw_text_cache.pop(int(idx), None)
                else:
                    self._display_cache[idx] = item
                needs_refresh = True
        except queue.Empty:
            pass
        if needs_refresh:
            self._refresh_display()
            self.kb_label.setText(self._kb_text())

        self._drain_ai_done()        # 先保存已完成的译文到 KB，再做去重判断
        self._drain_ai_requests()
        self._maybe_start_ai_batch()

        msg = None
        try:
            while True:
                msg = self._q.get_nowait()
        except queue.Empty:
            pass
        if msg is not None:
            tag = msg[0]
            if tag == "screenshot":
                if len(msg) == 3:
                    rid, img = int(msg[1]), msg[2]
                else:
                    rid, img = self._rt_req_id, msg[1]
                if rid != self._rt_req_id:
                    # 过期返回，直接丢弃
                    pass
                else:
                    self._rt_inflight = False
                    self._end_rt_capture_guard(rid)
                    self.screenshot_img = img
                    self.canvas.set_image(img)
                    self.canvas.set_regions(self.regions)
                    self._update_region_labels()
                    self._run_fast_path(img)
                    self._refresh_display()
                    self.kb_label.setText(self._kb_text())
                    self.status_label.setText(f"实时更新 — 知识库 {len(self.kb)} 条")
            else:
                if len(msg) == 3:
                    rid, err = int(msg[1]), str(msg[2])
                    if rid == self._rt_req_id:
                        self._rt_inflight = False
                        self._end_rt_capture_guard(rid)
                        self.status_label.setText(f"错误: {err}")
                else:
                    self._rt_inflight = False
                    self._end_rt_capture_guard(int(self._rt_req_id))
                    self.status_label.setText(f"错误: {msg[1]}")
            if self.running:
                self._request_next_rt()

    def _apply_wechat_env(self):
        exe = self.edit_wechat_exe.text().strip()
        wdir = self.edit_wechat_dir.text().strip()
        if exe:
            os.environ["WECHAT_OCR_EXE"] = exe
        else:
            os.environ.pop("WECHAT_OCR_EXE", None)
        if wdir:
            os.environ["WECHAT_DIR"] = wdir
        else:
            os.environ.pop("WECHAT_DIR", None)

    def _pick_wechat_exe(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择 WeChatOCR.exe", "", "Executable (*.exe);;All Files (*.*)")
        if path:
            self.edit_wechat_exe.setText(path)

    def _pick_wechat_dir(self):
        path = QFileDialog.getExistingDirectory(self, "选择微信版本目录")
        if path:
            self.edit_wechat_dir.setText(path)
            self._autofill_wechat_files(path)

    def _clear_wechat_paths(self):
        self.edit_wechat_exe.setText("")
        self.edit_wechat_dir.setText("")
        self._apply_wechat_env()
        self.status_label.setText("微信OCR路径已清空（将使用自动探测）")

    def _autofill_wechat_files(self, selected_dir: str):
        local_patterns = [
            os.path.join(selected_dir, "WeChatOCR.exe"),
            os.path.join(selected_dir, "*", "WeChatOCR.exe"),
            os.path.join(os.path.dirname(selected_dir), "*", "WeChatOCR.exe"),
        ]
        found = None
        for p in local_patterns:
            hits = glob.glob(p)
            if hits:
                found = max(hits, key=os.path.getmtime)
                break
        if not found:
            appdata = os.environ.get("APPDATA", "")
            patterns = [
                os.path.join(appdata, "Tencent", "WeChat", "XPlugin", "Plugins", "WeChatOCR", "*", "extracted", "WeChatOCR.exe"),
                os.path.join(appdata, "Tencent", "xwechat", "XPlugin", "Plugins", "WeChatOcr", "*", "extracted", "WeChatOCR.exe"),
                os.path.join(appdata, "Tencent", "xwechat", "XPlugin", "plugins", "WeChatOcr", "*", "extracted", "WeChatOCR.exe"),
            ]
            all_hits = []
            for p in patterns:
                all_hits.extend(glob.glob(p))
            if all_hits:
                found = max(all_hits, key=os.path.getmtime)
        if found:
            self.edit_wechat_exe.setText(found)
            self.status_label.setText(f"已自动补全 WeChatOCR.exe: {found}")

    def _apply_wechat_paths(self):
        if self.edit_wechat_dir.text().strip() and not self.edit_wechat_exe.text().strip():
            self._autofill_wechat_files(self.edit_wechat_dir.text().strip())
        self._apply_wechat_env()
        ok, msg = self._ocr_svc.diagnose_wechat()
        self.status_label.setText(msg)
        if ok:
            QMessageBox.information(self, "微信OCR路径", "路径已应用并通过检测。")
        else:
            QMessageBox.warning(self, "微信OCR路径", msg)

    def _diagnose_wechat(self):
        self._apply_wechat_env()
        ok, msg = self._ocr_svc.diagnose_wechat()
        self.status_label.setText(msg)
        if ok:
            QMessageBox.information(self, "微信OCR", msg)
        else:
            QMessageBox.warning(self, "微信OCR", msg)

    def _apply_ai_settings(self):
        self._ai_enabled = self.chk_ai.isChecked()
        self._ai_svc.configure(
            enabled=self._ai_enabled,
            base_url=self.edit_ai_base.text().strip(),
            api_key=self.edit_ai_key.text().strip(),
            model=self.edit_ai_model.text().strip(),
            system_prompt=self.edit_ai_prompt.text().strip(),
            timeout=int(self.spin_ai_timeout.value()),
        )
        self.status_label.setText("AI API 已启用（OpenAI兼容）" if self._ai_enabled else "AI API 已关闭")

    def _test_ai_connection(self):
        self._apply_ai_settings()
        ok, msg = self._ai_svc.test_connection()
        self.status_label.setText(msg)
        if ok:
            QMessageBox.information(self, "AI API", msg)
        else:
            QMessageBox.warning(self, "AI API", msg)

    def _load_state(self):
        return load_json_dict(_STATE_FILE)

    def _build_state_data(self) -> dict:
        g = self.geometry()
        og = self.overlay.geometry()
        return {
            "__version__": 3,
            "qt_geometry": {"x": g.x(), "y": g.y(), "w": g.width(), "h": g.height()},
            "overlay_geometry": {"x": og.x(), "y": og.y(), "w": og.width(), "h": og.height()},
            "overlay_visible": bool(self.overlay.isVisible()),
            "overlay_locked": bool(self.overlay.locked),
            "overlay_auto_passthrough": bool(getattr(self, "chk_overlay_auto_pt", None) and self.chk_overlay_auto_pt.isChecked()),
            "overlay_capture_exclude": bool(getattr(self, "chk_overlay_capture_exclude", None) and self.chk_overlay_capture_exclude.isChecked()),
            "overlay_layout": str(self.cmb_overlay_layout.currentData()) if hasattr(self, "cmb_overlay_layout") else "follow",
            "overlay_gap": int(self.spin_overlay_gap.value()) if hasattr(self, "spin_overlay_gap") else 12,
            "overlay_custom_pos": self.overlay.state_custom_pos() if hasattr(self, "overlay") else {},
            "show_placeholder": bool(getattr(self, "chk_show_placeholder", None) and self.chk_show_placeholder.isChecked()),
            "rt_use_l2_cache": bool(getattr(self, "chk_rt_use_l2", None) and self.chk_rt_use_l2.isChecked()),
            "ocr_mode": self._ocr_mode,
            "interval": str(self.spin_interval.value()),
            "dedupe_level": int(self.slider_dedupe.value()),
            "wechat_ocr_exe": self.edit_wechat_exe.text().strip(),
            "wechat_dir": self.edit_wechat_dir.text().strip(),
            "ai_enabled": bool(self.chk_ai.isChecked()),
            "ai_base_url": self.edit_ai_base.text().strip(),
            "ai_api_key": self.edit_ai_key.text().strip(),
            "ai_model": self.edit_ai_model.text().strip(),
            "ai_prompt": self.edit_ai_prompt.text().strip(),
            "ai_timeout": str(self.spin_ai_timeout.value()),
            "capture_mode": str(self.cmb_capture_mode.currentData()) if hasattr(self, "cmb_capture_mode") else CAP_AUTO_PW,
            "window_title": self.window_combo.currentText().strip(),
            "last_capture_file": _SESSION_CAPTURE_FILE if os.path.exists(_SESSION_CAPTURE_FILE) else "",
            "regions": [list(r) for r in self.regions],
            "groups": self.group_svc.state_groups(),
            "region_group": self.group_svc.state_region_group(),
            "region_triggers": self.trigger_svc.state(),
        }

    def _write_state_file(self, path: str, data: dict):
        atomic_save_json(path, data)

    def _schedule_save(self, delay_ms: int = 250):
        if self._save_scheduled:
            return
        self._save_scheduled = True
        QTimer.singleShot(delay_ms, self._flush_scheduled_save)

    def _flush_scheduled_save(self):
        self._save_scheduled = False
        try:
            self._save_state()
        except Exception:
            pass

    def _persist_session_capture(self):
        try:
            if self.screenshot_img is None:
                return
            self.screenshot_img.save(_SESSION_CAPTURE_FILE, format="PNG")
        except Exception:
            pass

    def _restore_session_capture(self, path: Optional[str] = None):
        p = (path or _SESSION_CAPTURE_FILE or "").strip()
        if not p or not os.path.exists(p):
            return
        try:
            with Image.open(p) as im:
                img = im.convert("RGB")
            self.screenshot_img = img
            self.canvas.set_image(img)
        except Exception:
            pass

    def _restore_state_to_ui(self):
        g = self._state.get("qt_geometry")
        if isinstance(g, dict):
            try:
                self.setGeometry(int(g.get("x", 100)), int(g.get("y", 80)), int(g.get("w", 1320)), int(g.get("h", 860)))
            except Exception:
                pass
        mode = self._state.get("ocr_mode")
        if mode in (MODE_NORMAL, MODE_PRECISE, MODE_WECHAT):
            if mode == MODE_NORMAL:
                self.rb_normal.setChecked(True)
            elif mode == MODE_PRECISE:
                self.rb_precise.setChecked(True)
            else:
                self.rb_wechat.setChecked(True)
        try:
            interval = int(self._state.get("interval", "3") or 3)
        except Exception:
            interval = 3
        self.spin_interval.setValue(max(0, min(30, interval)))
        try:
            dedupe = int(self._state.get("dedupe_level", self._dedupe_level) or self._dedupe_level)
        except Exception:
            dedupe = self._dedupe_level
        self.slider_dedupe.setValue(max(70, min(100, dedupe)))
        self._dedupe_level = int(self.slider_dedupe.value())
        self.kb.set_similarity_level(self._dedupe_level)

        self.edit_wechat_exe.setText(str(self._state.get("wechat_ocr_exe", "") or ""))
        self.edit_wechat_dir.setText(str(self._state.get("wechat_dir", "") or ""))

        self.chk_ai.blockSignals(True)
        self.chk_ai.setChecked(bool(self._state.get("ai_enabled", False)))
        self.chk_ai.blockSignals(False)
        self.edit_ai_base.setText(str(self._state.get("ai_base_url", "http://127.0.0.1:8000/v1") or ""))
        self.edit_ai_key.setText(str(self._state.get("ai_api_key", "") or ""))
        self.edit_ai_model.setText(str(self._state.get("ai_model", "gpt-4o-mini") or ""))
        self.edit_ai_prompt.setText(
            str(
                self._state.get(
                    "ai_prompt",
                    "将以下日文 OCR 文本翻译成简体中文，只返回译文，不要解释。",
                )
                or ""
            )
        )
        try:
            ai_timeout = int(self._state.get("ai_timeout", "20") or 20)
        except Exception:
            ai_timeout = 20
        self.spin_ai_timeout.setValue(max(3, min(120, ai_timeout)))

        cap_mode = str(self._state.get("capture_mode", CAP_AUTO_PW) or CAP_AUTO_PW)
        idx_cap = self.cmb_capture_mode.findData(cap_mode)
        self.cmb_capture_mode.blockSignals(True)
        self.cmb_capture_mode.setCurrentIndex(idx_cap if idx_cap >= 0 else 0)
        self.cmb_capture_mode.blockSignals(False)
        self.capture_svc.set_capture_mode(str(self.cmb_capture_mode.currentData() or CAP_AUTO_PW))

        if isinstance(self._state.get("overlay_geometry"), dict):
            og = self._state.get("overlay_geometry")
            try:
                self.overlay.setGeometry(
                    int(og.get("x", self.overlay.x())),
                    int(og.get("y", self.overlay.y())),
                    int(og.get("w", self.overlay.width())),
                    int(og.get("h", self.overlay.height())),
                )
            except Exception:
                pass
        want_layout = str(self._state.get("overlay_layout", "follow") or "follow")
        idx_layout = self.cmb_overlay_layout.findData(want_layout)
        self.cmb_overlay_layout.blockSignals(True)
        self.cmb_overlay_layout.setCurrentIndex(idx_layout if idx_layout >= 0 else 0)
        self.cmb_overlay_layout.blockSignals(False)
        self.overlay.set_layout_mode(str(self.cmb_overlay_layout.currentData() or "follow"))
        try:
            gap = int(self._state.get("overlay_gap", 12) or 12)
        except Exception:
            gap = 12
        self.spin_overlay_gap.blockSignals(True)
        self.spin_overlay_gap.setValue(max(0, min(80, gap)))
        self.spin_overlay_gap.blockSignals(False)
        self.overlay.set_layout_gap(int(self.spin_overlay_gap.value()))

        auto_pt = bool(self._state.get("overlay_auto_passthrough", True))
        self.chk_overlay_auto_pt.blockSignals(True)
        self.chk_overlay_auto_pt.setChecked(auto_pt)
        self.chk_overlay_auto_pt.blockSignals(False)
        cap_ex = bool(self._state.get("overlay_capture_exclude", True))
        self.chk_overlay_capture_exclude.blockSignals(True)
        self.chk_overlay_capture_exclude.setChecked(cap_ex)
        self.chk_overlay_capture_exclude.blockSignals(False)
        self.overlay.set_capture_exclude_enabled(cap_ex)
        show_ph = bool(self._state.get("show_placeholder", False))
        self.chk_show_placeholder.blockSignals(True)
        self.chk_show_placeholder.setChecked(show_ph)
        self.chk_show_placeholder.blockSignals(False)
        rt_l2 = bool(self._state.get("rt_use_l2_cache", False))
        self.chk_rt_use_l2.blockSignals(True)
        self.chk_rt_use_l2.setChecked(rt_l2)
        self.chk_rt_use_l2.blockSignals(False)
        if auto_pt:
            self.overlay.lock()
        elif bool(self._state.get("overlay_locked", False)):
            self.overlay.lock()
        else:
            self.overlay.unlock()
        if bool(self._state.get("overlay_visible", False)):
            self.overlay.show()
        else:
            self.overlay.hide()
        raw_regions = self._state.get("regions", [])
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
        self.regions = restored
        self.overlay.load_custom_pos(self._state.get("overlay_custom_pos", {}), len(self.regions))
        self.group_svc.load(
            self._state.get("groups", {}),
            self._state.get("region_group", {}),
            len(self.regions),
        )
        self.trigger_svc.load(self._state.get("region_triggers", {}), len(self.regions))
        self._sync_service_refs()
        self._refresh_trigger_probe_panels()
        self._restore_session_capture(str(self._state.get("last_capture_file", "")).strip() or _SESSION_CAPTURE_FILE)
        self.canvas.set_regions(self.regions)
        self._update_region_labels()
        self._refresh_group_panel()
        self._apply_wechat_env()
        self._apply_ai_settings()
        self.refresh_windows()
        wanted = str(self._state.get("window_title", "")).strip()
        if wanted:
            idx = self.window_combo.findText(wanted)
            if idx >= 0:
                self.window_combo.setCurrentIndex(idx)

    def _save_state(self):
        data = self._build_state_data()
        self._write_state_file(_STATE_FILE, data)
        try:
            self._last_state_snapshot = json.dumps(data, ensure_ascii=False, sort_keys=True)
        except Exception:
            self._last_state_snapshot = ""

    def _autosave_tick(self):
        try:
            data = self._build_state_data()
            snap = json.dumps(data, ensure_ascii=False, sort_keys=True)
            if snap == self._last_state_snapshot:
                return
            self._write_state_file(_STATE_FILE, data)
            self._last_state_snapshot = snap
        except Exception:
            pass

    def _export_config(self):
        default_name = f"ocr_config_{time.strftime('%Y%m%d_%H%M%S')}.json"
        path, _ = QFileDialog.getSaveFileName(self, "导出配置", default_name, "JSON Files (*.json);;All Files (*.*)")
        if not path:
            return
        try:
            data = self._build_state_data()
            self._write_state_file(path, data)
            self.status_label.setText(f"配置已导出: {path}")
        except Exception as e:
            QMessageBox.warning(self, "导出配置", f"导出失败: {e}")

    def _import_config(self):
        path, _ = QFileDialog.getOpenFileName(self, "导入配置", "", "JSON Files (*.json);;All Files (*.*)")
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("配置文件不是 JSON 对象")
            self._state = data
            self._restore_state_to_ui()
            self._refresh_display()
            self._save_state()
            self.status_label.setText(f"配置已导入: {path}")
        except Exception as e:
            QMessageBox.warning(self, "导入配置", f"导入失败: {e}")

    def closeEvent(self, e):
        self.running = False
        self._rt_timer.stop()
        self._save_state()
        self.overlay.close()
        super().closeEvent(e)


def run_app():
    app = QApplication.instance() or QApplication([])
    win = AppQt()
    win.show()
    return app.exec()
