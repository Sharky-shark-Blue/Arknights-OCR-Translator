from __future__ import annotations

import re
from collections import deque
from PIL import Image


_TEXT_MATCH_RE = re.compile(r'[\s\-\+\*/\\|,，。.!！?？:：;；\"\'`~^_=<>\(\)\[\]\{\}【】（）《》]+')


class TriggerService:
    def __init__(self):
        self.region_triggers: dict[int, dict] = {}

    def clear(self):
        self.region_triggers.clear()

    def get(self, idx: int) -> dict:
        t = self.region_triggers.get(int(idx))
        return t if isinstance(t, dict) else {}

    def set_text(self, idx: int, keyword: str):
        self.region_triggers[int(idx)] = {"type": "text", "keyword": (keyword or "").strip()}

    def set_color(self, idx: int, color: str, tol: int, min_ratio: float):
        self.region_triggers[int(idx)] = {
            "type": "color",
            "color": str(color or "").strip().lower(),
            "tol": int(tol),
            "min_ratio": float(min_ratio),
        }

    def clear_idx(self, idx: int):
        self.region_triggers.pop(int(idx), None)

    def set_scope(self, idx: int, scope: tuple):
        """为已设置的触发器指定检测子区域（屏幕坐标 x1,y1,x2,y2）。"""
        t = self.region_triggers.get(int(idx))
        if isinstance(t, dict):
            x1, y1, x2, y2 = int(scope[0]), int(scope[1]), int(scope[2]), int(scope[3])
            t["scope"] = [x1, y1, x2, y2]

    def clear_scope(self, idx: int):
        """清除触发器的检测子区域，恢复为全区域检测。"""
        t = self.region_triggers.get(int(idx))
        if isinstance(t, dict):
            t.pop("scope", None)

    def reindex_after_region_delete(self, deleted_idx: int):
        self.region_triggers = {
            (k if k < deleted_idx else k - 1): v
            for k, v in self.region_triggers.items()
            if k != deleted_idx
        }

    def normalize_match_text(self, s: str) -> str:
        return _TEXT_MATCH_RE.sub("", (s or "").lower())

    def match_text(self, raw_text: str, trig: dict) -> bool:
        kw = str(trig.get("keyword", "")).strip()
        if not kw:
            return False
        a = self.normalize_match_text(raw_text)
        b = self.normalize_match_text(kw)
        if not a or not b:
            return False
        return b in a

    def match_color(self, crop: Image.Image, trig: dict) -> bool:
        matched, _, _ = self.match_color_score(crop, trig)
        return matched

    def match_color_score(self, crop: Image.Image, trig: dict) -> tuple[bool, float, float]:
        """Return (matched, actual_ratio, required_min_ratio)."""
        color = str(trig.get("color", "")).strip().lower()
        if not re.fullmatch(r"#[0-9a-f]{6}", color):
            return False, 0.0, 0.0
        tol = max(0, min(100, int(trig.get("tol", 26) or 26)))
        min_ratio = float(trig.get("min_ratio", 0.02) or 0.02)
        min_ratio = max(0.0, min(1.0, min_ratio))
        r0 = int(color[1:3], 16)
        g0 = int(color[3:5], 16)
        b0 = int(color[5:7], 16)
        small = crop.convert("RGB")
        if max(small.width, small.height) > 180:
            scale = 180.0 / max(small.width, small.height)
            nw = max(1, int(small.width * scale))
            nh = max(1, int(small.height * scale))
            small = small.resize((nw, nh), Image.BILINEAR)
        px = small.getdata()
        total = max(1, len(px))
        hit = 0
        for r, g, b in px:
            if abs(int(r) - r0) <= tol and abs(int(g) - g0) <= tol and abs(int(b) - b0) <= tol:
                hit += 1
        actual = hit / total
        return actual >= min_ratio, actual, min_ratio

    def auto_detect_color_block(self, crop: Image.Image, lx: int, ly: int) -> tuple[str, int, float]:
        rgb = crop.convert("RGB")
        w, h = rgb.size
        if w <= 0 or h <= 0:
            return "#00ffd0", 20, 0.003

        sx = max(0, min(w - 1, int(lx)))
        sy = max(0, min(h - 1, int(ly)))
        px = rgb.load()

        def sat_val(r: int, g: int, b: int) -> tuple[int, int]:
            cmax = max(r, g, b)
            cmin = min(r, g, b)
            return cmax - cmin, cmax

        # 在点击点附近选“更显眼”的像素，避免细线被缩放/抗锯齿混成暗色。
        best_x, best_y = sx, sy
        br, bg, bb = px[sx, sy]
        best_score = sat_val(int(br), int(bg), int(bb))[0] * 2 + sat_val(int(br), int(bg), int(bb))[1]
        radius = 5
        for yy in range(max(0, sy - radius), min(h, sy + radius + 1)):
            for xx in range(max(0, sx - radius), min(w, sx + radius + 1)):
                r, g, b = px[xx, yy]
                s, v = sat_val(int(r), int(g), int(b))
                score = s * 2 + v
                if score > best_score:
                    best_score = score
                    best_x, best_y = xx, yy
                    br, bg, bb = r, g, b

        sr, sg, sb = int(br), int(bg), int(bb)

        # 在原图做连通块，避免先缩放导致颜色漂移。
        tol_seed = 18
        q = deque([(best_x, best_y)])
        vis = set()
        cnt = 0
        rs = gs = bs = 0
        while q:
            x, y = q.popleft()
            if (x, y) in vis:
                continue
            vis.add((x, y))
            r, g, b = px[x, y]
            if abs(int(r) - sr) > tol_seed or abs(int(g) - sg) > tol_seed or abs(int(b) - sb) > tol_seed:
                continue
            cnt += 1
            rs += int(r)
            gs += int(g)
            bs += int(b)
            if x > 0:
                q.append((x - 1, y))
            if x + 1 < w:
                q.append((x + 1, y))
            if y > 0:
                q.append((x, y - 1))
            if y + 1 < h:
                q.append((x, y + 1))

        if cnt <= 0:
            return "#{:02x}{:02x}{:02x}".format(sr, sg, sb), 20, 0.003

        ar = int(rs / cnt)
        ag = int(gs / cnt)
        ab = int(bs / cnt)
        ratio = cnt / float(max(1, w * h))
        # 小色块（细条、细字）放宽匹配比例，避免误设到 10% 导致永远不触发。
        tol = max(14, min(42, int(16 + (1.0 - min(1.0, ratio * 6.0)) * 18)))
        min_ratio = max(0.001, min(0.04, ratio * 0.35))
        return "#{:02x}{:02x}{:02x}".format(ar, ag, ab), tol, min_ratio

    def load(self, raw_trigs: dict, region_count: int):
        self.region_triggers = {}
        if not isinstance(raw_trigs, dict):
            return
        for k, v in raw_trigs.items():
            try:
                idx = int(k)
            except Exception:
                continue
            if idx < 0 or idx >= region_count or not isinstance(v, dict):
                continue
            ttype = str(v.get("type", "")).strip().lower()
            if ttype == "text":
                kw = str(v.get("keyword", "")).strip()
                if kw:
                    self.set_text(idx, kw)
                    scope_raw = v.get("scope")
                    if isinstance(scope_raw, (list, tuple)) and len(scope_raw) == 4:
                        try:
                            self.set_scope(idx, scope_raw)
                        except Exception:
                            pass
            elif ttype == "color":
                color = str(v.get("color", "")).strip().lower()
                if re.fullmatch(r"#[0-9a-f]{6}", color):
                    self.set_color(
                        idx,
                        color,
                        int(v.get("tol", 26) or 26),
                        float(v.get("min_ratio", 0.02) or 0.02),
                    )
                    scope_raw = v.get("scope")
                    if isinstance(scope_raw, (list, tuple)) and len(scope_raw) == 4:
                        try:
                            self.set_scope(idx, scope_raw)
                        except Exception:
                            pass

    def state(self) -> dict:
        return {str(k): v for k, v in self.region_triggers.items()}
