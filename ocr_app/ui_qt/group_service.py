from __future__ import annotations


class GroupService:
    def __init__(self):
        self.groups = {0: {"name": "未分组", "protected": True, "visible": True}}
        self.next_group_id = 1
        self.region_group: dict[int, int] = {}

    def reset(self, region_count: int = 0):
        self.groups = {0: {"name": "未分组", "protected": True, "visible": True}}
        self.next_group_id = 1
        self.region_group = {i: 0 for i in range(max(0, int(region_count)))}

    def load(self, raw_groups: dict, raw_region_group: dict, region_count: int):
        self.reset(region_count=region_count)
        if isinstance(raw_groups, dict):
            for k, v in raw_groups.items():
                try:
                    gid = int(k)
                except Exception:
                    continue
                if gid <= 0:
                    continue
                if isinstance(v, dict):
                    name = str(v.get("name", f"分组{gid}")).strip() or f"分组{gid}"
                    visible = bool(v.get("visible", True))
                else:
                    name = str(v).strip() or f"分组{gid}"
                    visible = True
                self.groups[gid] = {"name": name, "protected": False, "visible": visible}
                self.next_group_id = max(self.next_group_id, gid + 1)
        if isinstance(raw_region_group, dict):
            for k, v in raw_region_group.items():
                try:
                    idx = int(k)
                    gid = int(v)
                except Exception:
                    continue
                if 0 <= idx < region_count and gid in self.groups:
                    self.region_group[idx] = gid

    def create_group(self, name: str) -> int:
        gid = self.next_group_id
        self.next_group_id += 1
        self.groups[gid] = {"name": (name or "").strip() or f"分组{gid}", "protected": False, "visible": True}
        return gid

    def group_name(self, gid: int) -> str:
        return str(self.groups.get(int(gid), {}).get("name", f"G{gid}"))

    def region_gid(self, idx: int) -> int:
        try:
            gid = int(self.region_group.get(int(idx), 0))
        except Exception:
            gid = 0
        if gid not in self.groups:
            return 0
        return gid

    def set_region_group(self, idx: int, gid: int, region_count: int):
        if 0 <= idx < region_count and gid in self.groups:
            self.region_group[idx] = gid

    def ensure_region(self, idx: int):
        if idx not in self.region_group:
            self.region_group[idx] = 0

    def group_visible(self, gid: int) -> bool:
        return bool(self.groups.get(int(gid), {}).get("visible", True))

    def set_group_visible(self, gid: int, visible: bool):
        if gid in self.groups:
            self.groups[gid]["visible"] = bool(visible)

    def delete_group(self, gid: int, region_count: int) -> bool:
        gid = int(gid)
        if gid == 0 or gid not in self.groups:
            return False
        for i in range(region_count):
            if self.region_gid(i) == gid:
                self.region_group[i] = 0
        del self.groups[gid]
        return True

    def reindex_after_region_delete(self, deleted_idx: int):
        self.region_group = {
            (k if k < deleted_idx else k - 1): v
            for k, v in self.region_group.items()
            if k != deleted_idx
        }

    def clear_regions(self):
        self.region_group.clear()

    def state_groups(self) -> dict:
        return {
            str(k): {"name": self.group_name(k), "visible": bool(self.group_visible(k))}
            for k in sorted(self.groups.keys())
            if k != 0
        }

    def state_region_group(self) -> dict:
        return {str(k): int(v) for k, v in self.region_group.items()}
