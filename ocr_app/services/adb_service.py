"""
ADB 服务 — 设备发现与截图。

截图策略（自动降级）:
  1. exec-out + base64  — 单次往返，绕过 Windows \r\n 管道问题（最快）
  2. screencap + pull   — 两次往返，兜底方案
"""
import base64
import io
import os
import subprocess
import tempfile
from PIL import Image


class ADBHelper:

    @staticmethod
    def get_devices() -> list:
        try:
            r = subprocess.run(
                ['adb', 'devices'], capture_output=True, text=True, timeout=5
            )
            return [
                line.split('\t')[0]
                for line in r.stdout.strip().split('\n')[1:]
                if '\tdevice' in line
            ]
        except Exception:
            return []

    @staticmethod
    def screenshot(device_id: str = None) -> Image.Image:
        prefix = ['-s', device_id] if device_id else []

        # ── 方案1: exec-out + base64（单次往返） ──────────────────────────────
        try:
            r = subprocess.run(
                ['adb'] + prefix + ['exec-out', 'screencap -p | base64 -w 0'],
                capture_output=True, timeout=20,
            )
            if r.returncode == 0 and r.stdout:
                raw = base64.b64decode(r.stdout)
                img = Image.open(io.BytesIO(raw))
                img.verify()          # 验证 PNG 完整性
                return Image.open(io.BytesIO(raw))  # verify() 消耗流，重新打开
        except Exception:
            pass  # 降级到方案2

        # ── 方案2: screencap + pull（兜底） ───────────────────────────────────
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
                raise RuntimeError(r2.stderr.decode(errors='ignore') or 'pull 失败')
            return Image.open(tmp).copy()
        finally:
            os.unlink(tmp)
