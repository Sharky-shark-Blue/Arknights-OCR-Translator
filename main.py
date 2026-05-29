"""
入口点 — 默认启动 PySide6 界面。
"""
import sys

if __name__ == '__main__':
    try:
        from ocr_app.ui_qt.app_qt import run_app
    except Exception as e:
        print('启动失败：缺少 PySide6 或 Qt 依赖。')
        print('请执行: python -m pip install PySide6')
        print(f'详细错误: {e}')
        sys.exit(1)
    raise SystemExit(run_app())
