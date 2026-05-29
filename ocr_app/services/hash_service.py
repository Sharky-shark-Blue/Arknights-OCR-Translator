"""
哈希服务 — 差分检测 + 两级图像哈希 + BK树。

L1: xxHash64 精确哈希    O(1)    ~0.001ms  像素完全一致时命中
L2: dHash + BK树 模糊哈希 O(logN) ~0.1ms   微小渲染差异（抗锯齿/DPI缩放）时命中
差分: 16×4缩略图逐字节比较, ~0.01ms/区域, 过滤静止帧
"""
import numpy as np
import xxhash
from PIL import Image


# ── 差分检测 ──────────────────────────────────────────────────────────────────

def make_thumbnail(img: Image.Image) -> bytes:
    """生成 16×4 灰度缩略图字节（64 字节，一个 cache line）。"""
    return img.resize((16, 4), Image.LANCZOS).convert('L').tobytes()


def is_changed(prev: bytes | None, curr: bytes, threshold: int = 5) -> bool:
    """
    逐字节比较两帧缩略图。返回 True 表示内容有变化。
    threshold: 平均每像素允许的差异（0-255），超过则判定为变化。
    """
    if prev is None:
        return True
    total = sum(abs(a - b) for a, b in zip(prev, curr))
    return (total // len(curr)) >= threshold


# ── L1 精确哈希 ───────────────────────────────────────────────────────────────

def l1_hash(img: Image.Image) -> str:
    """xxHash64 精确像素哈希，返回十六进制字符串。单次 ~0.001ms。"""
    return xxhash.xxh64(img.tobytes()).hexdigest()


# ── L2 感知哈希 ───────────────────────────────────────────────────────────────

def l2_hash(img: Image.Image) -> int:
    """
    差值哈希 (dHash) — 64 位整数。
    9×8 灰度图，每行相邻像素大小比较生成 64 位指纹。
    对微小渲染差异（抗锯齿、DPI 缩放）有容忍度，汉明距离通常 < 8。
    """
    arr = np.array(img.resize((9, 8), Image.LANCZOS).convert('L'), dtype=np.int16)
    bits = (arr[:, :-1] > arr[:, 1:]).flatten()   # shape (64,)
    h = 0
    for b in bits:
        h = (h << 1) | int(b)
    return h


def hamming(a: int, b: int) -> int:
    return bin(a ^ b).count('1')


# ── BK 树 ─────────────────────────────────────────────────────────────────────

class BKTree:
    """
    BK 树，专为汉明距离设计。
    key 为知识库中的日文原文字符串，用于回查翻译。
    复杂度: O(logN) 查询，大幅优于暴力 O(N)。
    """
    __slots__ = ('_root', '_children')

    def __init__(self):
        self._root: tuple | None = None           # (hash_int, key_str)
        self._children: dict[int, 'BKTree'] = {}  # dist → subtree

    def add(self, h: int, key: str) -> None:
        if self._root is None:
            self._root = (h, key)
            return
        root_h, _ = self._root
        d = hamming(h, root_h)
        if d == 0:
            return  # 精确重复，跳过
        if d not in self._children:
            self._children[d] = BKTree()
        self._children[d].add(h, key)

    def query(self, h: int, threshold: int = 8) -> list[tuple[int, str]]:
        """返回 [(hamming_dist, key), ...] 距离 ≤ threshold 的所有节点。"""
        if self._root is None:
            return []
        root_h, key = self._root
        d = hamming(h, root_h)
        results = [(d, key)] if d <= threshold else []
        lo, hi = d - threshold, d + threshold
        for dist, child in self._children.items():
            if lo <= dist <= hi:
                results.extend(child.query(h, threshold))
        return results

    def __bool__(self) -> bool:
        return self._root is not None
