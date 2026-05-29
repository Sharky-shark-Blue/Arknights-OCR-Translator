"""
知识库服务 v3 - L1精确哈希 + L2感知哈希 + 文本去重。

查找层级:
  L1 lookup_l1(xxhash) -> O(1)
  L2 lookup_l2(dhash)  -> O(logN)
  文本 lookup_text(jp)  -> O(1)

持久化格式:
  kb.json       — 翻译词典（单行条目）
  kb_index.json — 哈希索引（多行全文条目，t 恒为空）
  格式均为: { "__version__": N, "entries": { "日文": { "t": "中文", "h1": [...], "h2": int } } }
"""
import difflib
import json
import os
import re
import threading
import unicodedata

from .hash_service import BKTree

_HERE = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(os.path.dirname(_HERE))
KB_FILE = os.path.join(_PROJECT_ROOT, 'kb.json')
KB_INDEX_FILE = os.path.join(_PROJECT_ROOT, 'kb_index.json')
KB_BLACKLIST_FILE = os.path.join(_PROJECT_ROOT, 'kb_blacklist.json')

# OCR 抖动常见符号统一/移除，提升“同一句”去重率
_PUNCT_RE = re.compile(r'[\s\-\+\*/\\|,，。.!！?？:：;；"\'`~^_=<>\(\)\[\]\{\}【】〔〕（）《》・]+')
_VOLATILE_LINE_RE = re.compile(
    r'(lvup|level|购买|刷新|冻结|关闭|当前资金|残り配置可能数|準備完了|countdown|round|ms|cost|hp|atk|def|adf|blk|skill|特性|素質)',
    re.IGNORECASE,
)# 纯汉字短行检测：用于过滤 OCR 误采集的 UI 计数标签（如"份助力"/"余精密"/"入ケイパ-"的前缀）
# 匹配：行内只含汉字、数字、少量标点，且不含假名（即无日文内容）
_CJK_ONLY_RE = re.compile(r'^[\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff0-9]+$')
_KANA_RE = re.compile(r'[\u3040-\u30ff\uff66-\uff9f]')
_KANA_DASH_CHARS = '-−‐‑‒–—―ｰ'
_KANA_DASH_RE = re.compile(r'[-−‐‑‒–—―ｰ]')
_UI_NOISE_FRAGMENTS = (
    '重新识别本框',
    '重新识别本',
    '透明（鼠标穿透）',
    '透明 (鼠标穿透)',
    '透明(鼠',
    '遮挡（可交互）',
    '遮挡 (可交互)',
    '遮挡(可交',
    '重置本框位置',
    '重置全部气泡位置',
)


def _normalize_semantic_aliases(text: str) -> str:
    s = str(text or '')
    if not s:
        return s
    # 基础术语归一：有効化/効化、全角括号、引用符
    s = s.replace('有効化中の', '効化されている')
    s = s.replace('有効化中', '効化されている')
    s = s.replace('有効化', '効化')
    s = s.replace('【炎】', '〖炎〗')
    s = s.replace('〔', '〖').replace('〕', '〗')
    s = s.replace('・', '和')
    # 设施等级别名统一（管理センター/調度センター/Lv）
    s = re.sub(r'現在の管理センタ[ー\-]?のレベル', '現在の調度センターLv', s)
    s = s.replace('現在の管理センターのレベル', '現在の調度センターLv')
    s = s.replace('現在の調度センターのレベル', '現在の調度センターLv')
    # 日文价格句式归一：購入価格が1になる -> 購入価格は 1
    s = re.sub(r'([^\s]{0,8}価格)が\s*([0-9]+)\s*になる', r'\1は \2', s)
    # 同义时间锚点归一：整備フェーズ 与 休整期
    s = re.sub(r'整備[フフェ][ェエ][ー\-]?ズ開始時', '休整期に入る時', s)
    s = re.sub(r'整備[フフェ][ェエ][ー\-]?ズ終了時', '休整期終了時', s)
    # 句式归一：次ラウンドの整備フェーズ開始時に資金+N -> 次の休整期追加で獲得する N 資金
    s = re.sub(
        r'次ラウンドの(?:整備[フフェ][ェエ][ー\-]?ズ開始時|休整期に入る時)に?資金\s*\+\s*([0-9]+)',
        r'次の休整期追加で獲得する \1 資金',
        s,
    )
    # 句式归一：Xの盟約加算数に「現在の...Lv」の数値を加算する -> 「現在の...Lv」に相当するX加算数
    s = re.sub(
        r'([〖【〔][^〗】〕]{1,12}[〗】〕])の盟約加算数に[「『]?現在の([^」』]{1,24})[」』]?の数値を加算する',
        r'「現在の\2」に相当する\1加算数',
        s,
    )
    s = re.sub(r'このラウンド中に獲得したオペレ[ー\-]?\s*タ[ー\-]?\s*1名につき', '本回合每獲得する过1名のオペレーター', s)
    s = s.replace('最も多い盟約', '現在激活且加算数最多的盟約')
    s = s.replace('自身が整備エリアにいる場合でも発動', '此オペレーター在整备区时也效')
    return s


def _normalize_kana_dashes(text: str) -> str:
    """将日文里常见的连字符/破折号归一为长音符 ー。"""
    if not text:
        return ''
    t = unicodedata.normalize('NFKC', text)
    return _KANA_DASH_RE.sub('ー', t)


def _is_ui_noise_key(text: str) -> bool:
    s = str(text or '')
    if not s:
        return False
    return any(frag in s for frag in _UI_NOISE_FRAGMENTS)


def _has_balanced_pairs(s: str, left: str, right: str) -> bool:
    return s.count(left) == s.count(right)


def _is_probable_fragment(text: str) -> bool:
    s = str(text or '').strip()
    if not s:
        return True
    if _is_ui_noise_key(s):
        return True
    # 典型断行碎片：前半句/后半句残片
    if s.startswith(('算数+', '層数+', 'タ-', 'されていない場合', 'の加算数+', 'の層数+')):
        return True
    if s.endswith(('オペレ-', 'オペレー-', '盟約の加', '盟約の層', '加算数の', '加算数+')):
        return True
    # 括号/标签不平衡常见于 OCR 截断
    if not _has_balanced_pairs(s, '<', '>'):
        return True
    if not _has_balanced_pairs(s, '＜', '＞'):
        return True
    if not _has_balanced_pairs(s, '(', ')'):
        return True
    if not _has_balanced_pairs(s, '（', '）'):
        return True
    if not _has_balanced_pairs(s, '「', '」'):
        return True
    if not _has_balanced_pairs(s, '『', '』'):
        return True
    if not _has_balanced_pairs(s, '〖', '〗'):
        return True
    if not _has_balanced_pairs(s, '【', '】'):
        return True
    if not _has_balanced_pairs(s, '〔', '〕'):
        return True
    return False

def _normalize_text(text: str) -> str:
    """文本归一化：NFKC + 行级去噪 + 去空白标点。"""
    t = unicodedata.normalize('NFKC', text or '').replace('\r', '\n').strip()
    t = _normalize_semantic_aliases(t)
    if not t:
        return ''

    raw_lines = [ln.strip() for ln in t.split('\n')]
    cleaned_lines = []
    has_japanese = bool(re.search(r'[\u3040-\u30ff\uff66-\uff9f]', t))
    for ln in raw_lines:
        if not ln:
            continue
        if _VOLATILE_LINE_RE.search(ln):
            continue
        core = _PUNCT_RE.sub('', ln)
        if not core:
            continue
        if core.isdigit():
            continue
        # 若整体文本含有日文假名，则丢弃纯汉字短行（UI计数/状态标签噪声）
        if has_japanese and len(core) <= 6 and _CJK_ONLY_RE.match(core):
            continue
        cleaned_lines.append(core)

    if not cleaned_lines:
        return _PUNCT_RE.sub('', t)

    has_long = any(len(x) >= 12 for x in cleaned_lines)
    if has_long:
        # 长句场景中，丢弃过短 UI 词/角色名，降低动态元素干扰
        cleaned_lines = [x for x in cleaned_lines if len(x) >= 5 or re.search(r'\d', x)]
        if not cleaned_lines:
            cleaned_lines = [_PUNCT_RE.sub('', t)]
        merged = ''.join(cleaned_lines)
        m = re.search(r'第\d+回合开始时', merged)
        if m and 0 < m.start() <= 40:
            merged = merged[m.start():]
        return merged
    else:
        # 纯短词场景（如并排角色名）：排序后再去重，规避排列顺序抖动
        if len(cleaned_lines) >= 2 and all(len(x) <= 8 for x in cleaned_lines):
            cleaned_lines = sorted(set(cleaned_lines))

    return ''.join(cleaned_lines)


def _sim_ratio(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def _char_bigram_jaccard(a: str, b: str) -> float:
    """字符 2-gram Jaccard，相比编辑距离更能约束“语义接近但不是同句”的误配。"""
    if not a or not b or len(a) < 2 or len(b) < 2:
        return 0.0
    sa = {a[i:i + 2] for i in range(len(a) - 1)}
    sb = {b[i:i + 2] for i in range(len(b) - 1)}
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / max(1, len(sa | sb))


def _char_bigrams(text: str) -> set[str]:
    s = str(text or '')
    if len(s) < 2:
        return set()
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _levenshtein(a: str, b: str) -> int:
    """Levenshtein 编辑距离。"""
    if a == b:
        return 0
    if len(a) < len(b):
        a, b = b, a
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        curr = [i]
        for j, cb in enumerate(b, 1):
            curr.append(min(
                prev[j] + 1,
                curr[j - 1] + 1,
                prev[j - 1] + (ca != cb),
            ))
        prev = curr
    return prev[-1]


def _extract_nums(text: str) -> list[str]:
    return re.findall(r'\d+', unicodedata.normalize('NFKC', str(text or '')))


def _digit_key(text: str) -> str:
    return re.sub(r'\d+', '#', unicodedata.normalize('NFKC', str(text or '')))


def _replace_nums_by_order(text: str, nums: list[str]) -> str:
    if not nums:
        return text
    i = 0
    def repl(_m):
        nonlocal i
        if i >= len(nums):
            return _m.group(0)
        v = nums[i]
        i += 1
        return v
    return re.sub(r'\d+', repl, str(text or ''))


def _extract_covenant_tokens(text: str) -> set[str]:
    s = unicodedata.normalize('NFKC', str(text or ''))
    hits = re.findall(r'[〖【〔]([^〖【〔〗】〕]{1,12})[〗】〕]', s)
    return {h.strip() for h in hits if h and h.strip()}


def _anchor_mismatch(a: str, b: str) -> bool:
    """关键语义锚点不一致时，不进行相似复用。"""
    a = str(a or '')
    b = str(b or '')
    anchors = (
        '所属する盟約',
        '次ラウンド',
        '売却時',
        '獲得時',
        '休整期',
        '戦闘中',
    )
    for token in anchors:
        if token in a and token not in b:
            return True
    return False


class KnowledgeBase:
    def __init__(self):
        self._entries: dict[str, dict] = {}       # jp -> {t, h1: [], h2: int|None}
        self._l1: dict[str, str] = {}             # xxhash hex -> jp
        self._l2: BKTree = BKTree()
        self._norm_index: dict[str, str] = {}     # normalized text -> jp
        self._norm_cache: dict[str, str] = {}     # jp -> normalized text
        self._translated_norm: list[tuple[str, str, str]] = []  # (jp, norm, t)
        self._translated_digit_templates: dict[str, list[tuple[str, str, str, list[str]]]] = {}
        self._short_kana_entries_by_len: dict[int, list[tuple[str, str]]] = {}  # len(norm) -> [(norm, t)]
        self._translated_items: list[dict] = []  # {jp,norm,t,tokens,nums,bigrams,nod}
        self._bigram_postings: dict[str, list[int]] = {}  # bigram -> translated_items indices
        self._blacklist_exact: set[str] = set()
        self._blacklist_norm: set[str] = set()
        self._similarity_level: int = 90          # 80-98，数值越高越严格
        self._lock = threading.Lock()
        self._storage_sig = self._capture_storage_sig()
        self._load_blacklist()
        self._load()
        self._storage_sig = self._capture_storage_sig()

    def _file_sig(self, path: str) -> tuple[bool, int, int]:
        try:
            st = os.stat(path)
            return (True, int(getattr(st, 'st_mtime_ns', int(st.st_mtime * 1e9))), int(st.st_size))
        except Exception:
            return (False, 0, 0)

    def _capture_storage_sig(self) -> tuple[tuple[bool, int, int], tuple[bool, int, int], tuple[bool, int, int]]:
        return (
            self._file_sig(KB_FILE),
            self._file_sig(KB_INDEX_FILE),
            self._file_sig(KB_BLACKLIST_FILE),
        )

    def reload_if_changed(self) -> bool:
        """外部文件变更时热重载 KB/索引/黑名单。返回是否发生重载。"""
        with self._lock:
            cur = self._capture_storage_sig()
            if cur == self._storage_sig:
                return False
            self._entries.clear()
            self._l1.clear()
            self._l2 = BKTree()
            self._norm_index.clear()
            self._norm_cache.clear()
            self._translated_norm.clear()
            self._translated_digit_templates.clear()
            self._short_kana_entries_by_len.clear()
            self._translated_items.clear()
            self._bigram_postings.clear()
            self._load_blacklist()
            self._load()
            self._storage_sig = self._capture_storage_sig()
            return True

    def _load_blacklist(self) -> None:
        self._blacklist_exact.clear()
        self._blacklist_norm.clear()
        if not os.path.exists(KB_BLACKLIST_FILE):
            return
        try:
            with open(KB_BLACKLIST_FILE, 'r', encoding='utf-8') as f:
                raw = json.load(f)
        except Exception:
            return
        keys: list[str] = []
        if isinstance(raw, list):
            keys = [str(x) for x in raw]
        elif isinstance(raw, dict):
            if isinstance(raw.get('entries'), dict):
                keys = [str(k) for k in raw['entries'].keys()]
            elif isinstance(raw.get('blacklist'), list):
                keys = [str(x) for x in raw['blacklist']]
            else:
                keys = [str(k) for k in raw.keys()]
        for k in keys:
            s = (k or '').strip()
            if not s:
                continue
            self._blacklist_exact.add(s)
            n = _normalize_text(s)
            if n:
                self._blacklist_norm.add(n)

    def is_blacklisted(self, text: str) -> bool:
        s = str(text or '').strip()
        if not s:
            return False
        if _is_ui_noise_key(s):
            return True
        # 保护真实技能句：避免误把包含条件标签的正文（如 <獲得時>...）当噪声过滤掉
        if ('<' in s or '＜' in s) and ('>' in s or '＞' in s) and len(s) >= 10:
            return False
        if s in self._blacklist_exact:
            return True
        n = _normalize_text(s)
        return bool(n and n in self._blacklist_norm)

    def _should_skip_key(self, text: str) -> bool:
        return _is_ui_noise_key(text) or self.is_blacklisted(text)

    # ── 持久化 ────────────────────────────────────────────────────────────────
    def _load(self) -> None:
        index_existed = os.path.exists(KB_INDEX_FILE)
        kb_version = self._load_file(KB_FILE)
        self._load_file(KB_INDEX_FILE)
        self._rebuild_indexes()

        if not index_existed and kb_version == 2:
            # v2→v3 一次性迁移：旧代码的 find_similar 会将多行图片的 h1/h2 哈希错误地
            # 存入单行条目，导致 L1 命中时返回错误的 jp_key 并跳过 OCR 提交。
            # 清除单行条目的所有 h1/h2，下次 OCR 自动重新正确绑定。
            changed = False
            for k in list(self._entries.keys()):
                if '\n' not in k and (
                    self._entries[k].get('h1') or
                    self._entries[k].get('h2') is not None
                ):
                    self._entries[k]['h1'] = []
                    self._entries[k]['h2'] = None
                    changed = True
            if changed:
                self._rebuild_indexes()
            self._dedupe_existing_entries()
            self._save()
        else:
            needs_split = (not index_existed
                           and any('\n' in k for k in self._entries))
            deduped = self._dedupe_existing_entries()
            if deduped or needs_split:
                self._save()

    def _load_file(self, path: str) -> int:
        """Load a kb/index file. Returns the file's __version__ (0 if not found)."""
        if not os.path.exists(path):
            return 0
        try:
            with open(path, 'r', encoding='utf-8') as f:
                raw = json.load(f)
        except Exception:
            import shutil, datetime
            _bak = path + datetime.datetime.now().strftime('.bak_%Y%m%d_%H%M%S')
            try:
                shutil.copy2(path, _bak)
            except Exception:
                pass
            return 0
        if '__version__' not in raw:
            for jp, t in raw.items():
                if self._should_skip_key(jp):
                    continue
                if not str(t or '').strip() and _is_probable_fragment(jp):
                    continue
                self._entries[jp.strip()] = {'t': t, 'h1': [], 'h2': None}
            return 1
        else:
            for jp, entry in raw.get('entries', {}).items():
                if self._should_skip_key(jp):
                    continue
                _t = (entry.get('t') or '').strip()
                if (not _t) and _is_probable_fragment(jp):
                    continue
                self._entries[jp.strip()] = {
                    't': _t,
                    'h1': list(entry.get('h1') or []),
                    'h2': entry.get('h2'),
                }
            return int(raw.get('__version__', 2))

    def _save(self) -> None:
        # 主文件：写入全部条目（含单行翻译 + 多行索引），便于只维护 kb.json。
        all_entries = dict(self._entries)
        # 兼容索引文件：仅保留多行全文条目
        index = {k: v for k, v in self._entries.items() if '\n' in k}

        tmp = KB_FILE + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump({'__version__': 3, 'entries': all_entries},
                      f, ensure_ascii=False, indent=2)
        os.replace(tmp, KB_FILE)

        if index or os.path.exists(KB_INDEX_FILE):
            tmp2 = KB_INDEX_FILE + '.tmp'
            with open(tmp2, 'w', encoding='utf-8') as f:
                json.dump({'__version__': 1, 'entries': index},
                          f, ensure_ascii=False, indent=2)
            os.replace(tmp2, KB_INDEX_FILE)
        self._storage_sig = self._capture_storage_sig()

    def _rebuild_indexes(self) -> None:
        self._l1.clear()
        self._l2 = BKTree()
        self._norm_index.clear()
        self._norm_cache.clear()
        self._translated_norm.clear()
        self._translated_digit_templates.clear()
        self._short_kana_entries_by_len.clear()
        self._translated_items.clear()
        self._bigram_postings.clear()
        for jp, entry in self._entries.items():
            for h1 in entry.get('h1', []):
                self._l1[h1] = jp
            h2 = entry.get('h2')
            if h2 is not None:
                self._l2.add(h2, jp)
            norm = _normalize_text(jp)
            self._norm_cache[jp] = norm
            t = (entry.get('t') or '').strip()
            if t and norm:
                self._translated_norm.append((jp, norm, t))
                item_idx = len(self._translated_items)
                item = {
                    'jp': jp,
                    'norm': norm,
                    't': t,
                    'tokens': _extract_covenant_tokens(jp),
                    'nums': _extract_nums(jp),
                    'bigrams': _char_bigrams(norm),
                    'nod': re.sub(r'\d+', '', norm),
                }
                self._translated_items.append(item)
                for bg in item['bigrams']:
                    self._bigram_postings.setdefault(bg, []).append(item_idx)
                nums = _extract_nums(jp)
                if not nums:
                    nums = _extract_nums(t)
                if nums:
                    dk = _digit_key(norm)
                    self._translated_digit_templates.setdefault(dk, []).append((jp, norm, t, nums))
                # 低开销短词索引：仅纯假名短词，供角色名 OCR 抖动兜底
                if (
                    '\n' not in jp
                    and 2 <= len(norm) <= 12
                    and _KANA_RE.search(jp)
                    and not re.search(r'[\u4e00-\u9fff]', norm)
                ):
                    self._short_kana_entries_by_len.setdefault(len(norm), []).append((norm, t))
            # 多行索引条目不加入 norm_index，避免与单行翻译条目产生误匹配
            if '\n' not in jp and norm:
                old = self._norm_index.get(norm)
                if old is None:
                    self._norm_index[norm] = jp
                else:
                    old_t = (self._entries.get(old, {}).get('t') or '').strip()
                    cur_t = (entry.get('t') or '').strip()
                    # 同归一化冲突时，优先“有译文”的条目
                    if (not old_t) and cur_t:
                        self._norm_index[norm] = jp

    def _lookup_similar_translated(self, raw: str) -> str | None:
        """通用兜底：在“已有译文”的条目中做高阈值相似匹配。"""
        base = _normalize_text(raw)
        if not base or len(base) < 10:
            return None
        base_tokens = _extract_covenant_tokens(raw)
        nums_base = re.findall(r'\d+', unicodedata.normalize('NFKC', str(raw or '')))
        base_bigrams = _char_bigrams(base)
        if not base_bigrams:
            return None
        hit_counts: dict[int, int] = {}
        for bg in base_bigrams:
            for idx in self._bigram_postings.get(bg, []):
                hit_counts[idx] = hit_counts.get(idx, 0) + 1
        if not hit_counts:
            return None
        # 只评估重合度最高的一小批候选，避免全库线性扫描拖慢实时模式。
        cand_idxs = [idx for idx, _ in sorted(hit_counts.items(), key=lambda kv: kv[1], reverse=True)[:120]]
        best_t = None
        best_score = 0.0
        for idx in cand_idxs:
            it = self._translated_items[idx]
            jp = it['jp']
            norm = it['norm']
            t = it['t']
            if not norm or not t:
                continue
            if _anchor_mismatch(base, norm):
                continue
            cand_tokens = it['tokens']
            if base_tokens and not base_tokens.issubset(cand_tokens):
                continue
            nums_jp = it['nums']
            # 数字不一致时禁止相似替换，避免 +2 误配到 +12
            if nums_base and nums_jp and nums_base != nums_jp:
                continue
            la, lb = len(base), len(norm)
            short = min(la, lb)
            long_ = max(la, lb)
            if short == 0:
                continue
            if abs(la - lb) > max(12, int(short * 0.65)):
                continue
            # 前后缀/包含关系优先
            if (base in norm or norm in base) and short / max(1, long_) >= 0.72:
                score = 0.995
            else:
                score = _sim_ratio(base, norm)
            if short >= 40:
                thresh = 0.84
            elif short >= 24:
                thresh = 0.88
            else:
                thresh = 0.92
            # OCR 混淆（如 ロ/口、撃/擊、括号符号）会拉低编辑相似度；
            # 在数字一致且 2-gram 重合较高时，允许更宽松阈值。
            if short >= 18 and nums_base and nums_jp and nums_base == nums_jp:
                if _char_bigram_jaccard(base, norm) >= 0.28:
                    thresh = min(thresh, 0.66)
            if score >= thresh and score > best_score:
                best_score = score
                best_t = t
        return best_t

    def _lookup_numeric_template(self, raw: str) -> str | None:
        """数字模板兜底：句式接近但层数/次数不同时，复用译文并替换数字。"""
        base = _normalize_text(raw)
        if not base or len(base) < 10:
            return None
        nums_base = _extract_nums(raw)
        if not nums_base:
            return None
        base_tokens = _extract_covenant_tokens(raw)
        has_stage_anchor = any(x in base for x in ('休整期', '戦闘中', '獲得時', '売却時'))
        has_covenant_anchor = ('盟約' in base) or ('加算数' in base) or ('層数' in base)
        dk = _digit_key(base)
        cands = self._translated_digit_templates.get(dk, [])
        if not cands:
            # 次级兜底：digit-key 未对齐时，做一轮数字屏蔽后的近似匹配
            cands = []
            base_nod = re.sub(r'\d+', '', base)
            base_bigrams = _char_bigrams(base_nod)
            hit_counts: dict[int, int] = {}
            for bg in base_bigrams:
                for idx in self._bigram_postings.get(bg, []):
                    hit_counts[idx] = hit_counts.get(idx, 0) + 1
            cand_idxs = [idx for idx, _ in sorted(hit_counts.items(), key=lambda kv: kv[1], reverse=True)[:120]]
            for idx in cand_idxs:
                it = self._translated_items[idx]
                jp = it['jp']
                norm = it['norm']
                t = it['t']
                if not t or not norm:
                    continue
                if _anchor_mismatch(base, norm):
                    continue
                cand_tokens = it['tokens']
                if base_tokens and not base_tokens.issubset(cand_tokens):
                    continue
                nums_tpl = it['nums'] or _extract_nums(t)
                if len(nums_tpl) != len(nums_base):
                    continue
                nod = it['nod']
                score = _sim_ratio(base_nod, nod)
                min_score = 0.42 if ((base_tokens and has_stage_anchor) or has_covenant_anchor) else 0.64
                if score >= min_score:
                    cands.append((jp, norm, t, nums_tpl))
            if not cands:
                return None
        best_t = None
        best_score = 0.0
        for _jp, norm, t, nums_tpl in cands:
            if _anchor_mismatch(base, norm):
                continue
            cand_tokens = _extract_covenant_tokens(_jp)
            if base_tokens and not base_tokens.issubset(cand_tokens):
                continue
            if not t:
                continue
            score = _sim_ratio(base, norm)
            if score > best_score:
                best_score = score
                best_t = _replace_nums_by_order(t, nums_base) if len(nums_tpl) == len(nums_base) else t
        final_score = 0.42 if ((base_tokens and has_stage_anchor) or has_covenant_anchor) else 0.70
        if best_t and best_score >= final_score:
            return best_t
        return None

    def _is_similar_text(self, a_norm: str, b_norm: str, ratio: float | None = None) -> bool:
        if not a_norm or not b_norm:
            return False
        if a_norm == b_norm:
            return True

        la, lb = len(a_norm), len(b_norm)
        short = min(la, lb)
        long_ = max(la, lb)

        # 长句容错：允许前后缀或少量动态 UI 文字干扰
        if short >= 30 and (a_norm in b_norm or b_norm in a_norm) and short / max(1, long_) >= 0.65:
            return True

        r = ratio if ratio is not None else _sim_ratio(a_norm, b_norm)
        # 用户可调严格度：90 为默认推荐值；越高越不容易合并
        adjust = (self._similarity_level - 90) / 100.0
        # 保守去重：宁可多留几条，不把不同句子合并
        if short >= 80:
            return r >= (0.90 + adjust)
        if short >= 60:
            return r >= (0.88 + adjust)
        if short >= 30:
            return r >= (0.85 + adjust)
        if short >= 16:
            return r >= (0.90 + adjust)
        return r >= min(0.99, 0.95 + adjust)

    def set_similarity_level(self, value: int) -> None:
        """设置去重严格度（80-98）。"""
        try:
            v = int(value)
        except Exception:
            v = 90
        self._similarity_level = max(80, min(98, v))

    @property
    def similarity_level(self) -> int:
        return self._similarity_level

    def _dedupe_existing_entries(self) -> bool:
        if len(self._entries) < 2:
            return False

        merged: dict[str, dict] = {}
        merged_norm: dict[str, str] = {}
        changed = False

        for jp, entry in self._entries.items():
            # 多行哈希索引条目不参与去重合并
            if '\n' in jp:
                merged[jp] = {
                    't': (entry.get('t') or '').strip(),
                    'h1': list(entry.get('h1') or []),
                    'h2': entry.get('h2'),
                }
                continue
            norm = _normalize_text(jp)
            canonical = None

            if norm and norm in merged_norm:
                canonical = merged_norm[norm]
            else:
                best_key, best_ratio = None, 0.0
                nums_norm = _extract_nums(norm)
                for k in merged.keys():
                    kn = _normalize_text(k)
                    if _anchor_mismatch(norm, kn):
                        continue
                    nums_kn = _extract_nums(kn)
                    if nums_norm and nums_kn and nums_norm != nums_kn:
                        continue
                    if abs(len(kn) - len(norm)) > max(8, int(min(len(kn), len(norm)) * 0.60)):
                        continue
                    r = _sim_ratio(norm, kn)
                    if r > best_ratio:
                        best_key, best_ratio = k, r
                if best_key is not None and self._is_similar_text(norm, _normalize_text(best_key), best_ratio):
                    canonical = best_key

            if canonical is None:
                merged[jp] = {
                    't': (entry.get('t') or '').strip(),
                    'h1': list(entry.get('h1') or []),
                    'h2': entry.get('h2'),
                }
                if norm:
                    merged_norm[norm] = jp
                continue

            changed = True
            dst = merged[canonical]
            src_h1 = entry.get('h1') or []
            for h in src_h1:
                if h not in dst['h1']:
                    dst['h1'].append(h)
            if dst.get('h2') is None and entry.get('h2') is not None:
                dst['h2'] = entry.get('h2')
            if not dst.get('t') and (entry.get('t') or '').strip():
                dst['t'] = entry.get('t').strip()

        if changed:
            self._entries = merged
            self._rebuild_indexes()
        return changed

    # ── L1 精确查表 ───────────────────────────────────────────────────────────
    def lookup_l1(self, h1: str) -> str | None:
        jp = self._l1.get(h1)
        return self._resolve(jp) if jp else None

    def lookup_l1_with_key(self, h1: str) -> tuple[str, str] | None:
        """命中返回 (display_text, jp_key)。"""
        jp = self._l1.get(h1)
        if not jp:
            return None
        return self._resolve(jp), jp

    # ── L2 模糊查表 ───────────────────────────────────────────────────────────
    def lookup_l2(self, h2: int, threshold: int = 10) -> tuple | None:
        """命中返回 (display_text, jp_key)，未命中返回 None。"""
        hits = self._l2.query(h2, threshold)
        if not hits:
            return None
        _, best_jp = min(hits, key=lambda x: x[0])
        return self._resolve(best_jp), best_jp

    # ── 文本查表（OCR结果使用）──────────────────────────────────────────────
    def lookup_text(self, jp: str) -> str | None:
        raw = (jp or '').strip()
        if not raw:
            return None
        if self.is_blacklisted(raw):
            return None
        entry = self._entries.get(raw)
        if entry is not None:
            t_exact = (entry.get('t') or '').strip()
            if t_exact:
                return t_exact
            # 精确 key 存在但译文为空时，继续走归一化匹配，避免回退原文
        # 归一化后精确命中
        norm = _normalize_text(raw)
        key = self._norm_index.get(norm)
        if key is not None:
            t_norm = (self._entries[key].get('t', '') or '').strip()
            if t_norm:
                return t_norm
        # OCR 有时将多行内容压成一行（空格代替换行），尝试用换行再归一化
        if ' ' in raw and '\n' not in raw:
            norm2 = _normalize_text(raw.replace(' ', '\n'))
            key2 = self._norm_index.get(norm2)
            if key2 is not None:
                t_norm2 = (self._entries[key2].get('t', '') or '').strip()
                if t_norm2:
                    return t_norm2
        # 日文名容错：OCR 常把 ー 识别成 -, ― 等，做等价归一后再查
        if '\n' not in raw and _KANA_RE.search(raw):
            alt = _normalize_kana_dashes(raw).strip()
            if alt and alt != raw:
                entry_alt = self._entries.get(alt)
                if entry_alt is not None:
                    t_alt = (entry_alt.get('t') or '').strip()
                    if t_alt:
                        return t_alt
                norm_alt = _normalize_text(alt)
                key_alt = self._norm_index.get(norm_alt)
                if key_alt is not None:
                    t_alt_norm = (self._entries[key_alt].get('t', '') or '').strip()
                    if t_alt_norm:
                        return t_alt_norm
            # 极保守短词兜底：仅允许 1 字误差，且唯一最佳，防止误翻/串词
            # 注意：该分支不依赖 alt!=raw，避免常规名字永远走不到此兜底。
            if 2 <= len(norm) <= 12 and not re.search(r'[\u4e00-\u9fff]', norm):
                candidates = []
                for L in (len(norm) - 1, len(norm), len(norm) + 1):
                    candidates.extend(self._short_kana_entries_by_len.get(L, []))
                best_dist = 99
                best_ts: set[str] = set()
                for cnorm, ct in candidates:
                    d = _levenshtein(norm, cnorm)
                    if d < best_dist:
                        best_dist = d
                        best_ts = {str(ct).strip()} if str(ct).strip() else set()
                    elif d == best_dist:
                        _ct = str(ct).strip()
                        if _ct:
                            best_ts.add(_ct)
                # d<=1 直接放行；d==2 仅对短词放行，且并列最佳必须都指向同一译文。
                if len(best_ts) == 1 and (
                    best_dist <= 1 or (best_dist == 2 and len(norm) <= 8)
                ):
                    return next(iter(best_ts))
        # 数字模板兜底：同句式不同数值（如 +1/+2）自动回填
        t_tpl = self._lookup_numeric_template(raw)
        if t_tpl:
            return t_tpl
        # 通用兜底：已翻译条目的高阈值相似匹配（长句时启用，避免实时短词高开销）
        if len(norm) >= 18:
            t_sim = self._lookup_similar_translated(raw)
            if t_sim:
                return t_sim
        return None

    def resolve_display_lines(self, text: str) -> str:
        """按 \\n 切行后每行独立查 KB，有译文取译文，无则保留原文。
        多行全部未命中时兜底查完整文本（兼容旧 KB 全文条目）。
        """
        if not text:
            return text
        lines = text.split('\n')
        non_empty = [l for l in lines if l.strip()]
        if len(non_empty) == 1:
            s = non_empty[0].strip()
            if self.is_blacklisted(s):
                return ''
            # 单行：检查有无 lines_group（不应存在，但安全兄底）
            t = self.lookup_text(s)
            return t if t else s
        parts = []
        any_hit = False
        for line in lines:
            s = line.strip()
            if not s:
                parts.append('')
                continue
            if self.is_blacklisted(s):
                parts.append('')
                continue
            t = self.lookup_text(s)
            if t:
                any_hit = True
                parts.append(t)
            else:
                parts.append(s)
        if not any_hit:
            ft = self.lookup_text(text)
            if ft:
                return ft
            # 跨行句子兜底：把非空行拼成一行后再走查表/模板
            merged = ''.join(x.strip() for x in lines if x.strip())
            if merged and merged != text:
                ft2 = self.lookup_text(merged)
                if ft2:
                    return ft2
        return '\n'.join([x for x in parts if str(x).strip()])

    def find_similar(self, jp: str, max_dist: int = 2) -> 'str | None':
        """
        查找可复用条目：
          1) 归一化后精确命中
          2) 长句基于相似度匹配
          3) 短句保留编辑距离兜底
        仅在单行翻译条目中搜索，不匹配多行哈希索引条目。
        多行输入（key 含 \\n）直接返回 None，交由 add_entry 做精确匹配。
        """
        jp = (jp or '').strip()
        if not jp:
            return None
        # 多行全文 key 不参与相似度匹配：避免 _normalize_text 把其中某行识为哈希索引条目的归一化形式
        if '\n' in jp:
            return None

        norm = _normalize_text(jp)
        hit = self._norm_index.get(norm)
        if hit and '\n' not in hit:
            return hit
        # OCR 单行压缩兴岘1：空格代替换行的入库内容，尝试用换行归一化
        if ' ' in jp and '\n' not in jp:
            norm_alt = _normalize_text(jp.replace(' ', '\n'))
            hit_alt = self._norm_index.get(norm_alt)
            if hit_alt and '\n' not in hit_alt:
                return hit_alt

        best_key, best_ratio = None, 0.0
        nums_norm = _extract_nums(norm)
        for key, key_norm in self._norm_cache.items():
            if '\n' in key:  # 跳过多行索引条目
                continue
            if _anchor_mismatch(norm, key_norm):
                continue
            nums_key = _extract_nums(key_norm)
            if nums_norm and nums_key and nums_norm != nums_key:
                continue
            if abs(len(key_norm) - len(norm)) > max(8, int(min(len(key_norm), len(norm)) * 0.60)):
                continue
            r = _sim_ratio(norm, key_norm)
            if r > best_ratio:
                best_key, best_ratio = key, r

        if best_key and self._is_similar_text(norm, self._norm_cache[best_key], best_ratio):
            return best_key

        # 短句兜底：编辑距离
        if len(norm) <= 20:
            for key, key_norm in self._norm_cache.items():
                if '\n' in key:  # 跳过多行索引条目
                    continue
                if _anchor_mismatch(norm, key_norm):
                    continue
                nums_key = _extract_nums(key_norm)
                if nums_norm and nums_key and nums_norm != nums_key:
                    continue
                if abs(len(key_norm) - len(norm)) > max_dist:
                    continue
                if _levenshtein(key_norm, norm) <= max_dist:
                    return key
        return None

    # ── 写入（线程安全）────────────────────────────────────────────────
    def add_entry(self, jp: str, translation: str = '',
                  l1_key: str = None, l2: int = None) -> str:
        jp = (jp or '').strip()
        if not jp:
            return ''
        if self.is_blacklisted(jp):
            return ''
        with self._lock:
            # 多行全文 key：不走 find_similar，只做精确匹配
            # （find_similar 的 _normalize_text 会把纯汉字行当噪声丢弃，导致全文 key
            # 被误匹配到单行条目，正确的 L1 哈希被绑到错误条目）
            is_multiline = '\n' in jp
            if is_multiline:
                similar = None
            else:
                similar = self.find_similar(jp)
            if similar is not None:
                canonical = similar
            elif jp not in self._entries:
                self._entries[jp] = {'t': translation.strip(), 'h1': [], 'h2': None}
                if l2 is not None:
                    self._entries[jp]['h2'] = l2
                    self._l2.add(l2, jp)
                norm = _normalize_text(jp)
                self._norm_cache[jp] = norm
                # 多行条目不加入 norm_index
                if not is_multiline and norm and norm not in self._norm_index:
                    self._norm_index[norm] = jp
                canonical = jp
            else:
                if translation:
                    self._entries[jp]['t'] = translation.strip()
                canonical = jp

            if l1_key and l1_key not in self._entries[canonical]['h1']:
                self._entries[canonical]['h1'].append(l1_key)
                self._l1[l1_key] = canonical
            self._save()
        return canonical

    def add_lines(self, text: str, l1_key: str = None, l2: int = None) -> tuple:
        """将 OCR 文本按 \\n 拆行，每行独立写入 KB。
        多行时以完整文本作为 KB 键并绑定 L1/L2 哈希（每个唯一图像只写一次 h1，L2 只写一次）。
        单行时直接绑定到行条目本身。
        返回 (display_text, untrans_raw_list, untrans_canonical_list)。
        """
        if not text:
            return text, [], []
        lines = text.split('\n')
        keep_lines = [l.strip() for l in lines if l.strip() and not self.is_blacklisted(l.strip())]
        if not keep_lines:
            return '', [], []
        filtered_text = '\n'.join(keep_lines)
        non_empty_lines = keep_lines
        is_multiline = len(non_empty_lines) > 1

        if is_multiline:
            # 完整文本作为键绑定 L1/L2，确保不同第二行的组合不互相干扰
            self.add_entry(filtered_text, '', l1_key=l1_key, l2=l2)

        display_parts: list[str] = []
        untrans_raw: list[str] = []
        untrans_canon: list[str] = []
        for line in lines:
            s = line.strip()
            if not s:
                display_parts.append('')
                continue
            if self.is_blacklisted(s):
                display_parts.append('')
                continue
            t = self.lookup_text(s)
            if t:
                display_parts.append(t)
                continue
            # 截断碎片不入库，避免污染后续匹配
            if _is_probable_fragment(s):
                display_parts.append(s)
                continue
            # 单行时把 L1/L2 哈希绑到行条目本身；多行时行条目无哈希绑定
            if not is_multiline:
                canonical = self.add_entry(s, '', l1_key=l1_key, l2=l2)
            else:
                canonical = self.add_entry(s, '')
            t2 = self.lookup_text(canonical)
            if t2:
                display_parts.append(t2)
            else:
                display_parts.append(s)
                untrans_raw.append(s)
                untrans_canon.append(canonical)
        shown = '\n'.join([x for x in display_parts if str(x).strip()])
        return shown, untrans_raw, untrans_canon

    def add_l1_hash(self, jp: str, h1: str) -> None:
        jp = jp.strip()
        with self._lock:
            if jp in self._entries and h1 not in self._entries[jp]['h1']:
                self._entries[jp]['h1'].append(h1)
                self._l1[h1] = jp
                self._save()

    def delete(self, japanese: str) -> None:
        japanese = japanese.strip()
        with self._lock:
            if japanese not in self._entries:
                return
            del self._entries[japanese]
            self._rebuild_indexes()
            self._save()

    # ── 向下兼容接口（供 show_kb UI 调用）────────────────────────────────────
    def add(self, japanese: str, chinese: str = '') -> None:
        jp = japanese.strip()
        if not jp or self.is_blacklisted(jp):
            return
        with self._lock:
            if jp not in self._entries:
                self._entries[jp] = {'t': chinese.strip(), 'h1': [], 'h2': None}
            else:
                self._entries[jp]['t'] = chinese.strip()
            norm = _normalize_text(jp)
            self._norm_cache[jp] = norm
            if norm and norm not in self._norm_index:
                self._norm_index[norm] = jp
            self._save()

    @property
    def data(self) -> dict[str, str]:
        return {jp: e.get('t', '') for jp, e in self._entries.items()}

    def __len__(self) -> int:
        return len(self._entries)

    # ── 工具 ──────────────────────────────────────────────────────────────────
    def _resolve(self, jp: str) -> str:
        t = self._entries[jp].get('t', '')
        return t if t else jp
