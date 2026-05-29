"""
OpenAI 兼容 API 文本翻译服务。

支持可配置:
  - base_url (OpenAI 兼容网关地址)
  - api_key
  - model
  - system_prompt
  - timeout
"""
import json
import threading
import urllib.error
import urllib.request
import re


class AITranslateService:
    def __init__(self, status_cb=None):
        self._cb = status_cb or (lambda _: None)
        self._lock = threading.Lock()
        self._enabled = False
        self._base_url = ''
        self._api_key = ''
        self._model = ''
        self._system_prompt = '将以下日文 OCR 文本翻译成简体中文，只返回译文，不要解释。'
        self._timeout = 20
        self._cache: dict[str, str] = {}

    def configure(self, *, enabled: bool, base_url: str, api_key: str,
                  model: str, system_prompt: str, timeout: int) -> None:
        with self._lock:
            self._enabled = bool(enabled)
            self._base_url = (base_url or '').strip()
            self._api_key = (api_key or '').strip()
            self._model = (model or '').strip()
            if system_prompt and system_prompt.strip():
                self._system_prompt = system_prompt.strip()
            self._timeout = max(3, min(120, int(timeout)))

    @property
    def enabled(self) -> bool:
        return self._enabled

    def _build_endpoint(self) -> str:
        base = self._base_url.rstrip('/')
        if not base:
            return ''
        if base.endswith('/chat/completions'):
            return base
        if base.endswith('/v1'):
            return base + '/chat/completions'
        if '/v1/' in base:
            return base.rstrip('/') + '/chat/completions'
        return base + '/v1/chat/completions'

    @staticmethod
    def _extract_content(resp: dict) -> str:
        # OpenAI Chat Completions 常见格式
        choices = resp.get('choices')
        if isinstance(choices, list) and choices:
            first = choices[0]
            if isinstance(first, dict):
                msg = first.get('message')
                if isinstance(msg, dict):
                    content = msg.get('content')
                    if isinstance(content, str):
                        return content.strip()
                    if isinstance(content, list):
                        txt = ''.join(
                            str(p.get('text', '')) for p in content
                            if isinstance(p, dict)
                        ).strip()
                        if txt:
                            return txt
                text = first.get('text')
                if isinstance(text, str):
                    return text.strip()
        # 部分兼容实现会直接给 output_text
        out = resp.get('output_text')
        if isinstance(out, str):
            return out.strip()
        return ''

    @staticmethod
    def _extract_json_object_text(s: str) -> str:
        """从模型输出中尽量提取最外层 JSON 对象文本。"""
        text = (s or "").strip()
        if not text:
            return ""
        # 先尝试原文
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return text
        except Exception:
            pass
        # 再尝试截取第一个平衡花括号对象
        start = text.find("{")
        if start < 0:
            return ""
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    cand = text[start:i + 1]
                    try:
                        obj = json.loads(cand)
                        if isinstance(obj, dict):
                            return cand
                    except Exception:
                        return ""
        return ""

    @staticmethod
    def _sanitize_ocr_text_for_ai(text: str) -> str:
        """移除明显的提示注入/界面菜单噪声，保留待翻译主体。"""
        raw = (text or "").replace("\r", "\n")
        if not raw.strip():
            return ""
        bad_fragments = (
            "系统指令", "用户消息", "输出必须是 json", "只返回 json", "json 对象",
            "不要新增", "不要删除", "改写 key", "response_format", "chat/completions",
            "设置文字触", "设置色块触", "清除触发器", "重新识别", "删除",
            "i ho info", "i 0ni on", "ioni on", "info ]",
        )
        keep = []
        for line in raw.split("\n"):
            s = " ".join(line.strip().split())
            if not s:
                continue
            sl = s.lower()
            if any(f in sl for f in bad_fragments):
                continue
            # 去掉纯 UI 噪声符号行
            if re.fullmatch(r"[\[\]【】<>@#\-\+\*\./\\|:：;；,，0-9\s]+", s):
                continue
            keep.append(s)
        if not keep:
            return ""
        merged = " ".join(keep)
        merged = re.sub(r"\s+", " ", merged).strip()
        return merged

    def test_connection(self) -> tuple[bool, str]:
        if not self._enabled:
            return False, 'AI API 未启用'
        if not self._base_url:
            return False, '请填写 API Base URL'
        if not self._model:
            return False, '请填写模型名'
        if not self._api_key:
            return False, '请填写 API Key'
        try:
            _ = self.translate('テスト')
            return True, 'AI API 连接成功'
        except Exception as e:
            return False, f'AI API 连接失败: {e}'

    def translate(self, text: str) -> str:
        raw = (text or '').strip()
        if not raw:
            return ''
        if not self._enabled:
            return ''
        endpoint = self._build_endpoint()
        if not endpoint:
            raise RuntimeError('AI API Base URL 为空')
        if not self._model:
            raise RuntimeError('AI 模型名为空')
        if not self._api_key:
            raise RuntimeError('AI API Key 为空')

        with self._lock:
            cached = self._cache.get(raw)
            if cached:
                return cached

        payload = {
            'model': self._model,
            'messages': [
                {'role': 'system', 'content': self._system_prompt},
                {'role': 'user', 'content': raw},
            ],
            'temperature': 0.2,
        }
        data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        headers = {
            'Content-Type': 'application/json',
            'Authorization': f'Bearer {self._api_key}',
        }
        req = urllib.request.Request(endpoint, data=data, headers=headers, method='POST')
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                body = resp.read().decode('utf-8', errors='ignore')
        except urllib.error.HTTPError as e:
            body = e.read().decode('utf-8', errors='ignore')
            raise RuntimeError(f'HTTP {e.code}: {body[:200]}') from e
        except Exception as e:
            raise RuntimeError(str(e)) from e

        try:
            parsed = json.loads(body)
        except Exception as e:
            raise RuntimeError(f'响应不是 JSON: {body[:200]}') from e

        translated = self._extract_content(parsed)
        if not translated:
            raise RuntimeError('响应缺少可用文本内容')

        with self._lock:
            self._cache[raw] = translated
        return translated

    def translate_batch(self, texts: list[str]) -> dict[str, str]:
        """批量翻译，返回 {原文: 译文}。"""
        if not self._enabled:
            return {}
        uniq = []
        seen = set()
        for t in texts:
            s = (t or '').strip()
            if not s or s in seen:
                continue
            seen.add(s)
            uniq.append(s)
        if not uniq:
            return {}

        out: dict[str, str] = {}
        uncached = []
        with self._lock:
            for s in uniq:
                c = self._cache.get(s)
                if c:
                    out[s] = c
                else:
                    uncached.append(s)
        if not uncached:
            return out

        endpoint = self._build_endpoint()
        if not endpoint:
            raise RuntimeError('AI API Base URL 为空')
        if not self._model:
            raise RuntimeError('AI 模型名为空')
        if not self._api_key:
            raise RuntimeError('AI API Key 为空')

        # 一次请求打包发送，要求返回 JSON 映射
        lines = [f'{i+1}. {txt}' for i, txt in enumerate(uncached)]
        user_prompt = (
            "请将下面每一行日文翻译成简体中文，输出严格 JSON 对象。"
            "key 必须是序号字符串（如 \"1\"），value 是译文。\n\n"
            + "\n".join(lines)
        )
        payload = {
            'model': self._model,
            'messages': [
                {'role': 'system', 'content': self._system_prompt + ' 输出必须是 JSON。'},
                {'role': 'user', 'content': user_prompt},
            ],
            'temperature': 0.2,
            'response_format': {'type': 'json_object'},
        }
        data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        headers = {
            'Content-Type': 'application/json',
            'Authorization': f'Bearer {self._api_key}',
        }
        req = urllib.request.Request(endpoint, data=data, headers=headers, method='POST')
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                body = resp.read().decode('utf-8', errors='ignore')
        except urllib.error.HTTPError as e:
            body = e.read().decode('utf-8', errors='ignore')
            raise RuntimeError(f'HTTP {e.code}: {body[:200]}') from e
        except Exception as e:
            raise RuntimeError(str(e)) from e

        parsed = json.loads(body)
        content = self._extract_content(parsed)
        if not content:
            raise RuntimeError('响应缺少可用文本内容')
        try:
            mapping = json.loads(content)
        except Exception as e:
            raise RuntimeError(f'AI 返回不是 JSON: {content[:120]}') from e
        if not isinstance(mapping, dict):
            raise RuntimeError('AI 返回 JSON 不是对象')

        with self._lock:
            for i, src in enumerate(uncached, 1):
                dst = str(mapping.get(str(i), '')).strip()
                if dst:
                    self._cache[src] = dst
                    out[src] = dst
        return out

    def translate_indexed(self, items: list[tuple[int, str]], labels=None) -> dict[int, str]:
        """按编号批量翻译，返回 {编号: 译文}。编号需为正整数。"""
        if not self._enabled:
            return {}
        norm_items: list[tuple[int, str]] = []
        seen = set()
        for sid, text in items:
            try:
                sid_int = int(sid)
            except Exception:
                continue
            s = self._sanitize_ocr_text_for_ai(text)
            if sid_int <= 0 or not s or sid_int in seen:
                continue
            seen.add(sid_int)
            norm_items.append((sid_int, s))
        if not norm_items:
            return {}

        # Fix Bug3: 先查缓存，已有译文的 SID 直接填入，减少不必要的 API 请求
        out: dict[int, str] = {}
        uncached: list[tuple[int, str]] = []
        with self._lock:
            for sid_int, s in norm_items:
                cached = self._cache.get(s)
                if cached:
                    out[sid_int] = cached
                else:
                    uncached.append((sid_int, s))
        if not uncached:
            return out
        norm_items = uncached

        endpoint = self._build_endpoint()
        if not endpoint:
            raise RuntimeError('AI API Base URL 为空')
        if not self._model:
            raise RuntimeError('AI 模型名为空')
        if not self._api_key:
            raise RuntimeError('AI API Key 为空')

        lines = []
        for sid, txt in norm_items:
            grp = (labels or {}).get(sid, "")
            if grp:
                lines.append(f'[{sid}]({grp}) {txt}')
            else:
                lines.append(f'[{sid}] {txt}')
        user_prompt = (
            "请把以下日文逐条翻译成简体中文。\n"
            "必须只返回 JSON 对象，key 为方括号里的编号字符串，value 是纯文本译文。\n"
            "不要新增、删除、改写 key。圆括号内是分组说明，不参与翻译。\n\n"
            + "\n".join(lines)
        )
        payload = {
            'model': self._model,
            'messages': [
                {'role': 'system', 'content': self._system_prompt + ' 输出必须是 JSON。'},
                {'role': 'user', 'content': user_prompt},
            ],
            'temperature': 0.2,
            'response_format': {'type': 'json_object'},
        }
        data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        headers = {
            'Content-Type': 'application/json',
            'Authorization': f'Bearer {self._api_key}',
        }
        req = urllib.request.Request(endpoint, data=data, headers=headers, method='POST')
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                body = resp.read().decode('utf-8', errors='ignore')
        except urllib.error.HTTPError as e:
            body = e.read().decode('utf-8', errors='ignore')
            raise RuntimeError(f'HTTP {e.code}: {body[:200]}') from e
        except Exception as e:
            raise RuntimeError(str(e)) from e

        parsed = json.loads(body)
        content = self._extract_content(parsed)
        if not content:
            raise RuntimeError('响应缺少可用文本内容')
        try:
            json_text = self._extract_json_object_text(content)
            if not json_text:
                raise RuntimeError(f'AI 返回不是 JSON: {content[:120]}')
            mapping = json.loads(json_text)
        except Exception as e:
            raise RuntimeError(f'AI 返回不是 JSON: {content[:120]}') from e
        if not isinstance(mapping, dict):
            raise RuntimeError('AI 返回 JSON 不是对象')

        with self._lock:
            for sid, src in norm_items:
                dst = str(mapping.get(str(sid), '')).strip()
                if not dst:
                    continue
                out[sid] = dst
                self._cache[src] = dst
        return out
