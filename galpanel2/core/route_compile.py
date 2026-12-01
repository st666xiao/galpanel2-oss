"""Walkthrough HTML/text cleaning, URL fetch, AI prompt compilation & repair."""
from __future__ import annotations

from dataclasses import replace
import codecs
from html.parser import HTMLParser
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

from galpanel2.identify import ai
from . import routes, sites, twodfan
from .domain import SiteError

DEFAULT_MAX_CHARS = 14000
MAX_FETCH_BYTES = 2 * 1024 * 1024

NO_TOOLS = "不要调用任何工具，不要联网，只输出一个 JSON 对象（不要 Markdown 代码块）。"

_PRIMARY_MARKER_RE = re.compile(
    r"(save|セーブ|存档|存檔|end|结局|結局|ルート|◆|★|☆|【|■|●)",
    re.IGNORECASE,
)
_SECONDARY_MARKER_RE = re.compile(
    r"(route|branch|分支|分歧|选项|選項|选择|選擇|解锁|解鎖|条件|條件|周目|→)",
    re.IGNORECASE,
)


class _WalkthroughHtmlParser(HTMLParser):
    _BLOCK_TAGS = {
        "p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
        "blockquote", "pre", "section", "article", "hr",
    }
    _HARD_SKIP = {"script", "style", "noscript", "svg", "nav", "footer", "aside", "form", "header"}
    _SKIP_CLASS_TOKENS = (
        "comment", "comments", "sidebar", "breadcrumb", "pagination",
        "pager", "nav", "navbar", "footer", "header", "toc", "share", "ad",
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._skip_depth = 0
        self._skip_stack: list[bool] = []
        self._in_title = False
        self.title_parts: list[str] = []
        self._in_pre = False
        self._list_depth = 0

    def _should_skip(self, tag: str, attr_map: dict[str, str]) -> bool:
        if tag in self._HARD_SKIP:
            return True
        classes = set((attr_map.get("class") or "").lower().split())
        if classes.intersection(self._SKIP_CLASS_TOKENS):
            return True
        ident = (attr_map.get("id") or "").lower()
        if any(tok in ident for tok in ("comment", "sidebar", "footer", "navbar")):
            return True
        return False

    def handle_starttag(self, tag: str, attrs) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        is_void = tag in {
            "area", "base", "br", "col", "embed", "hr", "img", "input",
            "link", "meta", "param", "source", "track", "wbr",
        }
        if tag == "title" and self._skip_depth == 0:
            self._in_title = True

        skip_here = self._skip_depth > 0 or self._should_skip(tag, attr_map)
        if not is_void:
            self._skip_stack.append(skip_here)
            if skip_here:
                self._skip_depth += 1
        if skip_here:
            return

        if tag in ("ul", "ol"):
            self._list_depth += 1
        elif tag == "pre":
            self._in_pre = True
        if tag in self._BLOCK_TAGS:
            self._chunks.append("\n")
        if tag == "li":
            indent = "  " * max(0, self._list_depth - 1)
            self._chunks.append(f"{indent}• ")
        elif tag in ("h1", "h2", "h3", "h4"):
            self._chunks.append("## ")

    def handle_startendtag(self, tag: str, attrs) -> None:
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        if self._skip_stack:
            was_skip = self._skip_stack.pop()
            if was_skip and self._skip_depth > 0:
                self._skip_depth -= 1
                return
        if self._skip_depth > 0:
            return
        if tag in ("ul", "ol") and self._list_depth > 0:
            self._list_depth -= 1
        elif tag == "pre":
            self._in_pre = False
        elif tag in ("td", "th"):
            self._chunks.append(" | ")
        if tag in self._BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
        if self._skip_depth > 0:
            return
        if self._in_pre:
            self._chunks.append(data)
        else:
            self._chunks.append(data)

    def extracted_text(self) -> str:
        raw = "".join(self._chunks)
        lines: list[str] = []
        for line in raw.splitlines():
            stripped = line.rstrip()
            if not stripped:
                lines.append("")
                continue
            lead_len = len(stripped) - len(stripped.lstrip(" \t"))
            lead = "  " if lead_len >= 2 else ""
            body = " ".join(stripped.lstrip(" \t").split())
            lines.append(lead + body)
        out: list[str] = []
        blanks = 0
        for line in lines:
            if not line:
                blanks += 1
                if blanks <= 1 and out:
                    out.append("")
            else:
                blanks = 0
                out.append(line)
        return "\n".join(out).strip()


def extract_html_title(html: str) -> str:
    """Extract the HTML document title or first H1."""
    parser = _WalkthroughHtmlParser()
    try:
        parser.feed(html)
    except (ValueError, AssertionError):
        pass
    title = " ".join("".join(parser.title_parts).split()).strip()
    if title:
        return title
    match = re.search(r"<h1[^>]*>(.*?)</h1>", html, re.IGNORECASE | re.DOTALL)
    if match:
        return re.sub(r"<[^>]+>", "", match.group(1)).strip()
    return ""


def clean_walkthrough_html(html: str) -> str:
    """Strip scripts/chrome from HTML and preserve walkthrough structure as text."""
    if not isinstance(html, str) or not html.strip():
        return ""
    parser = _WalkthroughHtmlParser()
    try:
        parser.feed(html)
        parser.close()
    except (ValueError, AssertionError):
        pass
    return parser.extracted_text()


def clean_walkthrough_text(raw: str, *, max_chars: int = DEFAULT_MAX_CHARS) -> tuple[str, bool]:
    """Normalize walkthrough text and trim over-budget text around key branch markers."""
    if not isinstance(raw, str):
        return "", False
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
    lines: list[str] = []
    blanks = 0
    for line in normalized.splitlines():
        s = line.rstrip()
        if not s:
            blanks += 1
            if blanks <= 1 and lines:
                lines.append("")
        else:
            blanks = 0
            lines.append(s)
    text = "\n".join(lines).strip()
    if len(text) <= max_chars:
        return text, False

    head_budget = int(max_chars * 0.55)
    head_lines: list[str] = []
    used = 0
    idx = 0
    while idx < len(lines):
        cand = lines[idx]
        add = len(cand) + (1 if head_lines else 0)
        if used + add > head_budget and head_lines:
            break
        head_lines.append(cand)
        used += add
        idx += 1

    # Prioritize Tier-1 structural anchors (SAVE/END/markers) before Tier-2 keywords.
    tail = lines[idx:]
    primary_indices = {i for i, line in enumerate(tail) if line and _PRIMARY_MARKER_RE.search(line)}
    chosen: list[tuple[int, str]] = []
    marker_budget = max_chars - used - 24
    seen_idx: set[int] = set()
    for i, line in enumerate(tail):
        if i in primary_indices:
            add = len(line) + (1 if chosen else 0)
            if add <= marker_budget:
                chosen.append((i, line))
                seen_idx.add(i)
                marker_budget -= add
    for i, line in enumerate(tail):
        if i in seen_idx or not line:
            continue
        if _SECONDARY_MARKER_RE.search(line) or ((i - 1) in primary_indices):
            add = len(line) + (1 if chosen else 0)
            if add <= marker_budget:
                chosen.append((i, line))
                seen_idx.add(i)
                marker_budget -= add
    chosen.sort(key=lambda pair: pair[0])
    marker_lines = [line for _, line in chosen]

    combined = "\n".join(head_lines)
    if marker_lines:
        combined += "\n\n...（以下提取关键分支段落）...\n" + "\n".join(marker_lines)
    if len(combined) > max_chars:
        combined = combined[:max_chars].rstrip()
    return combined, True


_CHARSET_ALIASES = {
    "shift_jis": "cp932",
    "shift-jis": "cp932",
    "sjis": "cp932",
    "x-sjis": "cp932",
    "shiftjis": "cp932",
    "ms_kanji": "cp932",
    "windows-31j": "cp932",
    "cp932": "cp932",
    "gb2312": "gb18030",
    "gb-2312": "gb18030",
    "gb_2312": "gb18030",
    "gb_2312-80": "gb18030",
    "gbk": "gb18030",
    "x-gbk": "gb18030",
    "gb18030": "gb18030",
    "euc-jp": "euc_jp",
    "euc_jp": "euc_jp",
    "eucjp": "euc_jp",
    "x-euc-jp": "euc_jp",
}


def _normalize_charset(name: str | None) -> str | None:
    if not name:
        return None
    cleaned = name.strip().strip("\"'").split(";")[0].strip().lower()
    if not cleaned:
        return None
    mapped = _CHARSET_ALIASES.get(cleaned, cleaned)
    try:
        codecs.lookup(mapped)
        return mapped
    except LookupError:
        return None


def _meta_charset(raw: bytes) -> str | None:
    head = raw[:4096].decode("ascii", errors="ignore")
    for m in re.finditer(r"<meta\b([^>]*)>", head, re.IGNORECASE):
        attrs = m.group(1)
        is_ct = re.search(r"\bhttp-equiv\s*=\s*[\"']?content-type\b", attrs, re.IGNORECASE)
        cm = re.search(r"(?:^|[\s;\"'])charset\s*=\s*[\"']?\s*([A-Za-z0-9._-]+)", attrs, re.IGNORECASE)
        if cm and (is_ct or not re.search(r"\bcontent\s*=", attrs, re.IGNORECASE)):
            enc = _normalize_charset(cm.group(1))
            if enc is not None:
                return enc
    return None


def decode_walkthrough(raw: bytes, content_type: str | None = None) -> str:
    """Decode walkthrough HTML/text bytes using BOM, HTTP/meta charset, and JP/ZH heuristics."""
    if not raw:
        return ""

    # 1. BOM detection
    if raw.startswith(codecs.BOM_UTF8):
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            pass
    elif raw.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        try:
            return raw.decode("utf-32")
        except UnicodeDecodeError:
            pass
    elif raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        try:
            return raw.decode("utf-16")
        except UnicodeDecodeError:
            pass

    # 2. Content-Type charset header
    if content_type:
        ct_m = re.search(r"charset\s*=\s*[\"']?\s*([A-Za-z0-9._-]+)", content_type, re.IGNORECASE)
        if ct_m:
            enc = _normalize_charset(ct_m.group(1))
            if enc is not None:
                try:
                    return raw.decode(enc)
                except UnicodeDecodeError:
                    pass

    # 3. HTML <meta charset=...> / <meta http-equiv="Content-Type" ...> in first 4096 bytes
    meta_enc = _meta_charset(raw)
    if meta_enc is not None:
        try:
            return raw.decode(meta_enc)
        except UnicodeDecodeError:
            pass

    # 4. Strict UTF-8
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass

    # 5. Strict cp932 / euc_jp / gb18030 with kana ratio heuristic
    candidates: list[tuple[str, str]] = []
    for enc in ("cp932", "euc_jp", "gb18030"):
        try:
            candidates.append((enc, raw.decode(enc)))
        except UnicodeDecodeError:
            continue
    if candidates:
        best_jp_text: str | None = None
        best_jp_ratio = -1.0
        for enc, text in candidates:
            if enc not in ("cp932", "euc_jp"):
                continue
            kana = sum(1 for ch in text if "\u3040" <= ch <= "\u30ff")
            cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
            denom = kana + cjk
            ratio = (kana / denom) if denom > 0 else 0.0
            if ratio >= 0.05 and ratio > best_jp_ratio:
                best_jp_ratio = ratio
                best_jp_text = text
        if best_jp_text is not None:
            return best_jp_text
        for enc, text in candidates:
            if enc == "gb18030":
                return text
        return candidates[0][1]

    # 6. Lossy UTF-8 fallback
    return raw.decode("utf-8", errors="replace")


def fetch_walkthrough_url(
    url: str,
    *,
    client: sites.SiteClient | None = None,
    max_bytes: int = MAX_FETCH_BYTES,
) -> tuple[str, str]:
    """Fetch a walkthrough URL explicitly requested by the user and return ``(title, text)``."""
    cleaned_url = (url or "").strip()
    parts = urlsplit(cleaned_url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise routes.RouteError("网址必须以 http:// 或 https:// 开头")

    active_client = client if client is not None else sites.SiteClient(sites.default_transport())
    try:
        raw_body, headers = active_client._request("GET", cleaned_url, raw=True)
    except SiteError as exc:
        raise routes.RouteError(f"抓取网页失败：{exc}") from exc

    if len(raw_body) > max_bytes:
        raise routes.RouteError("网页正文超过 2 MiB 上限，请手动复制关键攻略段落")

    content_type = None
    for k, v in (headers or {}).items():
        if str(k).lower() == "content-type":
            content_type = str(v)
            break
    body = decode_walkthrough(raw_body, content_type)

    if twodfan.is_challenge(body):
        raise routes.RouteError("该网页需要浏览器人机验证，请复制攻略原文粘贴后编译")

    lower = body.lstrip()[:600].casefold()
    looks_html = any(tag in lower for tag in ("<!doctype", "<html", "<body", "<article", "<div", "<p>"))
    if looks_html:
        title = extract_html_title(body) or parts.netloc
        text = clean_walkthrough_html(body)
    else:
        title = parts.path.rsplit("/", 1)[-1] or parts.netloc
        text, _ = clean_walkthrough_text(body)

    if not text.strip():
        raise routes.RouteError("网页里没有提取到可用攻略文本，请尝试手动粘贴")
    return title, text


def _env_ai_config() -> ai.AiConfig | None:
    try:
        return ai.load_config(None)
    except ai.AiError:
        return None


def load_ai_config(settings_dir: Path | str | None = None) -> ai.AiConfig | None:
    """Load `<settings_dir>/ai_config.json`, else the environment; None when AI is not configured."""
    base = Path(settings_dir) if settings_dir is not None else sites.settings_dir()
    cfg_path = base / "ai_config.json"
    if not cfg_path.is_file():
        return _env_ai_config()
    try:
        return ai.load_config(str(cfg_path))
    except (ai.AiError, OSError, ValueError, TypeError):
        return _env_ai_config()


def ai_config_warning(settings_dir: Path | str | None = None) -> str | None:
    """Return a human-readable warning when `ai_config.json` is broken, else None."""
    base = Path(settings_dir) if settings_dir is not None else sites.settings_dir()
    cfg_path = base / "ai_config.json"
    if not cfg_path.exists():
        return None
    if not cfg_path.is_file():
        return "ai_config.json 不是普通文件，已忽略"
    try:
        ai.load_config(str(cfg_path))
    except (ai.AiError, OSError, ValueError, TypeError) as exc:
        return f"ai_config.json 配置无效（{exc}），已忽略"
    return None


def format_ai_summary(config: ai.AiConfig | None) -> str:
    """Human-readable non-secret summary of the configured AI backend."""
    if config is None:
        return "未配置"
    if config.backend == "openai":
        return f"{config.model}（超时 {config.timeout}s）"
    cmd = " ".join(config.argv)
    if "--to" in config.argv:
        idx = config.argv.index("--to")
        if idx + 1 < len(config.argv):
            return f"{config.argv[0]} → {config.argv[idx + 1]}（超时 {config.timeout}s）"
    return f"{cmd[:60]}（超时 {config.timeout}s）"


def build_compile_prompt(
    work_title: str,
    walkthrough_text: str,
    *,
    aliases: tuple[str, ...] = (),
) -> str:
    """Construct the AI prompt that compiles walkthrough text into a strict DAG JSON."""
    alias_line = f"别名：{' / '.join(a for a in aliases if a)}\n" if aliases else ""
    return f"""你是 galgame 攻略结构化编译助手。请把下面这部作品的攻略原文编译为严格的无环有向图（DAG）JSON。
{NO_TOOLS}

作品标题：{work_title}
{alias_line}
输出 JSON Schema（schema_version 固定为 1）：
{{
  "schema_version": 1,
  "recommended_order": ["route_a", "route_b", "route_true"],
  "recommended_order_note": "推荐攻略顺序与解锁说明（没有则空字符串）",
  "routes": [
    {{
      "id": "仅限字母数字下划线连字符",
      "name": "路线名（如 共通线 / 某某线）",
      "spoiler_name": "剧透遮罩名或 null（如 隐藏路线）",
      "color_token": "beni | kin | wakaba | yamabuki | status_want | sakura | sub | ai",
      "is_spoiler": false,
      "unlock_hint": "解锁前提说明"
    }}
  ],
  "nodes": [
    {{
      "id": "唯一节点ID（仅限 [A-Za-z0-9_-]）",
      "kind": "start | chapter | choice | save | route | ending",
      "title": "节点简短标题",
      "route_id": "所属路线ID",
      "ending_type": "true | good | normal | bad | harem | other | null（仅 ending 非空）",
      "save_slot": "SAVE 01 等存档点名称，非存档点填 null",
      "note": "详细选择或提示说明",
      "spoiler": false,
      "spoiler_title": "剧透时显示的模糊标题或 null",
      "order_hint": 1
    }}
  ],
  "edges": [
    {{
      "id": "e1",
      "source": "起点 node.id",
      "target": "终点 node.id",
      "label": "选项文字或跳转简述",
      "condition": "解锁条件或前置说明",
      "kind": "choice | auto | load_save | unlock",
      "spoiler": false
    }}
  ],
  "warnings": ["原文模糊或有缺漏时的提示"]
}}

严格规则：
1. 只依据下方攻略原文编译，严禁凭记忆编造原文未出现的角色名、选项或结局；信息不全时写入 warnings。
2. 必须是严格的无环有向图（DAG）：
   - 遇到「SAVE 1 / 存档1 / 读档走另一条线」时，把存档点建为独立节点（kind="save"），再从该存档节点正向连出多条边（kind="load_save" 或 "choice"）指向各自后续分支；
   - 绝对禁止从结局或后续节点连回之前的存档点或共通线，禁止自环！
3. 剧透标注：真结局（True End）、隐藏线、反转剧透或锁线关键条件，尽量设 spoiler=true 或 route.is_spoiler=true，并提供中性 spoiler_title（如 "隐藏结局"）。
4. 节点数量不超过 120 个，保证结构清晰可读；id 只能用英文字母、数字、下划线、连字符。

攻略原文：
{walkthrough_text}
"""


def build_repair_prompt(
    work_title: str,
    bad_json: dict | str,
    errors: list[str] | tuple[str, ...],
) -> str:
    """Build a targeted single-shot repair prompt when validation rejects the first draft."""
    if isinstance(bad_json, dict):
        draft = json.dumps(bad_json, ensure_ascii=False, separators=(",", ":"))
    else:
        draft = str(bad_json)
    if len(draft) > 10000:
        draft = draft[:10000]
    err_lines = "\n".join(f"- {e}" for e in errors)
    return f"""你是 galgame 路线图 JSON 修复助手。你刚才为《{work_title}》生成的路线图 JSON 未通过严格校验。
{NO_TOOLS}

请逐条修复以下校验错误，并输出修复后的完整 JSON 对象：
{err_lines}

特别注意：
- 若存在有向环，请把「回到存档点」的回边删除或改为从该 save 节点正向指出的 load_save 边。
- 保证所有 id 只包含 [A-Za-z0-9_-]，且每条 edge 的 source/target 都存在于 nodes 中且 source != target。

原 JSON 草稿：
{draft}
"""


def compile_walkthrough(
    work_title: str,
    raw_text: str,
    *,
    config: ai.AiConfig | None = None,
    ask_fn=None,
    aliases: tuple[str, ...] = (),
    log_path: str | None = None,
) -> tuple[routes.RouteGraph, list[str]]:
    """Compile walkthrough text into a validated RouteGraph with single-pass repair."""
    cleaned, truncated = clean_walkthrough_text(raw_text)
    if len("".join(cleaned.split())) < 10:
        raise routes.RouteError("攻略原文太短，无法编译路线图")

    cfg = config if config is not None else load_ai_config()
    if cfg is None and ask_fn is None:
        raise routes.RouteError("未配置 AI，请设置环境变量或 ai_config.json，也可以用本地规则编译")
    caller = ask_fn if ask_fn is not None else ai.ask

    prompt = build_compile_prompt(work_title, cleaned, aliases=aliases)
    try:
        draft = caller(cfg, prompt, log_path=log_path)
    except ai.AiError as exc:
        raise routes.RouteError(f"AI 编译失败：{exc}") from exc

    notes: list[str] = []
    try:
        graph = routes.validate_route_graph(draft)
    except routes.RouteValidationError as first_err:
        notes.append("初稿触发结构校验，已自动执行一次定向修复")
        repair = build_repair_prompt(work_title, draft, first_err.errors)
        try:
            fixed = caller(cfg, repair, log_path=log_path)
        except ai.AiError as exc:
            raise routes.RouteError(f"AI 修复失败：{exc}") from exc
        graph = routes.validate_route_graph(fixed)

    if truncated:
        msg = f"攻略原文超过 {DEFAULT_MAX_CHARS} 字，已保留前段与关键分支/存档段落进行编译"
        notes.append(msg)
        if msg not in graph.warnings:
            graph = replace(graph, warnings=graph.warnings + (msg,))

    return graph, notes


_ARROW_SPLIT_RE = re.compile(r"\s*(?:→|->|⇒|＞|>)\s*")
_HASH_HEADING_RE = re.compile(r"^#{1,3}(?!#)\s*(.+?)\s*$")
_BRACKET_HEADING_RE = re.compile(r"^【(.+?)】\s*$")
_MARK_HEADING_RE = re.compile(r"^[■◆]\s*(.+?)\s*$")
_SUFFIX_HEADING_RE = re.compile(r"^(.+?(?:ルート|路线|Route))\s*$", re.IGNORECASE)
_BULLET_RE = re.compile(r"^(?:[・•\-\*○●]|\d+[.、)）])\s*(.+?)\s*$")
_ENDING_LINE_RE = re.compile(
    r"(?:(?:^|[^A-Za-z])end(?:\d|[^A-Za-z]|$)|エンド|结局|結局)",
    re.IGNORECASE,
)


def _local_ending_type(title: str) -> str:
    low = title.casefold()
    for etype, keys in (
        ("true", ("true", "トゥルー", "真")),
        ("good", ("good", "グッド", "好")),
        ("bad", ("bad", "バッド", "坏", "壞")),
        ("normal", ("normal", "ノーマル", "普通")),
        ("harem", ("harem", "ハーレム", "后宫", "後宮")),
    ):
        if any(k in low for k in keys):
            return etype
    return "other"


def _parse_local_arrow_line(line: str) -> list[str] | None:
    if not any(sep in line for sep in ("→", "->", "⇒", "＞", ">")):
        return None
    parts = [p.strip() for p in _ARROW_SPLIT_RE.split(line)]
    if len(parts) >= 2 and all(parts):
        return parts
    return None


def _parse_local_heading(line: str) -> str | None:
    m = _BRACKET_HEADING_RE.match(line)
    if m:
        return m.group(1).strip() or None
    m = _MARK_HEADING_RE.match(line)
    if m:
        return m.group(1).strip().rstrip("■◆").strip() or None
    m = _HASH_HEADING_RE.match(line)
    if m:
        return m.group(1).strip() or None
    if not _BULLET_RE.match(line) and _parse_local_arrow_line(line) is None:
        m = _SUFFIX_HEADING_RE.match(line)
        if m:
            return m.group(1).strip() or None
    return None


def compile_walkthrough_local(work_title: str, raw_text: str) -> tuple[routes.RouteGraph, list[str]]:
    """Compile walkthrough text locally using deterministic Format A (arrows) and Format B (blocks)."""
    normalized = (raw_text or "").replace("\r\n", "\n").replace("\r", "\n")

    # Each entry: (heading_or_None, list_of_choices, ending_title)
    parsed_routes: list[tuple[str | None, list[str], str]] = []
    current_heading: str | None = None
    current_choices: list[str] = []
    current_ending: str | None = None
    in_block = False
    blank_run = 0

    def _flush_block() -> None:
        nonlocal current_heading, current_choices, current_ending, in_block
        if in_block and current_heading and (current_choices or current_ending):
            parsed_routes.append((current_heading, list(current_choices), current_ending or current_heading))
        current_heading = None
        current_choices = []
        current_ending = None
        in_block = False

    for raw_line in normalized.splitlines():
        line = raw_line.strip()
        if not line:
            blank_run += 1
            if in_block and blank_run >= 2:
                _flush_block()
            continue
        blank_run = 0

        heading = _parse_local_heading(line)
        if heading is not None:
            _flush_block()
            current_heading = heading
            current_choices = []
            current_ending = None
            in_block = True
            continue

        if in_block:
            bm = _BULLET_RE.match(line)
            if bm is None:
                arrow = _parse_local_arrow_line(line)
                if arrow is not None:
                    _flush_block()
                    parsed_routes.append((None, arrow[:-1], arrow[-1]))
                    continue
            body = bm.group(1).strip() if bm else line
            if _ENDING_LINE_RE.search(body):
                current_ending = body
                continue
            if bm is not None:
                if body:
                    current_choices.append(body)
                continue
            continue

        arrow = _parse_local_arrow_line(line)
        if arrow is not None:
            parsed_routes.append((None, arrow[:-1], arrow[-1]))

    _flush_block()

    if not parsed_routes:
        raise routes.RouteError(
            "没认出攻略格式。可以改用 AI 编译，或者按「选项 → 选项 → 结局」一行一条整理"
        )

    route_defs: list[routes.RouteDef] = []
    route_ids_for_entry: list[str | None] = []
    for heading, _choices, _ending in parsed_routes:
        if heading is not None:
            rid = f"r{len(route_defs) + 1}"
            color = routes.COLOR_TOKENS[(len(route_defs)) % len(routes.COLOR_TOKENS)]
            route_defs.append(routes.RouteDef(id=rid, name=heading, color_token=color))
            route_ids_for_entry.append(rid)
        else:
            route_ids_for_entry.append(None)

    start_title = (work_title or "").strip() or "开始"
    node_order: list[str] = ["start"]
    node_meta: dict[str, tuple[str, str, str | None]] = {
        "start": ("start", start_title, None),
    }  # nid -> (kind, title, ending_type)
    node_owners: dict[str, set[str | None]] = {"start": set()}
    trie: dict[tuple[str, str], str] = {}
    endings_by_title: dict[str, str] = {}
    choice_seq = 0
    ending_seq = 0

    edge_tuples: list[tuple[str, str, str, str]] = []  # (source, target, kind, label)
    seen_choice_edges: set[tuple[str, str, str]] = set()
    seen_auto_edges: set[tuple[str, str]] = set()

    for (_, choices, ending_title), rid in zip(parsed_routes, route_ids_for_entry):
        cur = "start"
        for choice_text in choices:
            key = (cur, choice_text)
            cid = trie.get(key)
            if cid is None:
                choice_seq += 1
                cid = f"c{choice_seq}"
                trie[key] = cid
                node_order.append(cid)
                node_meta[cid] = ("choice", choice_text, None)
                node_owners[cid] = set()
            node_owners[cid].add(rid)
            ekey = (cur, cid, choice_text)
            if ekey not in seen_choice_edges:
                seen_choice_edges.add(ekey)
                edge_tuples.append((cur, cid, "choice", choice_text))
            cur = cid

        eid = endings_by_title.get(ending_title)
        if eid is None:
            ending_seq += 1
            eid = f"e{ending_seq}"
            endings_by_title[ending_title] = eid
            node_order.append(eid)
            node_meta[eid] = ("ending", ending_title, _local_ending_type(ending_title))
            node_owners[eid] = set()
        node_owners[eid].add(rid)
        if (cur, eid) not in seen_auto_edges:
            seen_auto_edges.add((cur, eid))
            edge_tuples.append((cur, eid, "auto", ""))

    if len(node_order) > routes.MAX_NODES:
        raise routes.RouteError(f"攻略节点数（{len(node_order)}）超过上限 {routes.MAX_NODES}")
    if len(edge_tuples) > routes.MAX_EDGES:
        raise routes.RouteError(f"攻略连线数（{len(edge_tuples)}）超过上限 {routes.MAX_EDGES}")

    nodes: list[routes.RouteNode] = []
    for nid in node_order:
        kind, title, ending_type = node_meta[nid]
        owners = node_owners[nid]
        assigned_rid: str | None = None
        if len(owners) == 1:
            sole = next(iter(owners))
            if sole is not None:
                assigned_rid = sole
        nodes.append(
            routes.RouteNode(
                id=nid,
                kind=kind,
                title=title,
                route_id=assigned_rid,
                ending_type=ending_type,
            )
        )

    edges = tuple(
        routes.RouteEdge(id=f"ed{i}", source=src, target=dst, label=lbl, kind=kind)
        for i, (src, dst, kind, lbl) in enumerate(edge_tuples, 1)
    )
    notes = [f"本地规则编译：识别 {len(parsed_routes)} 条路线（{len(nodes)} 个节点）"]
    graph = routes.RouteGraph(
        schema_version=routes.ROUTE_SCHEMA_VERSION,
        recommended_order=tuple(r.id for r in route_defs),
        recommended_order_note="",
        routes=tuple(route_defs),
        nodes=tuple(nodes),
        edges=edges,
        warnings=(),
    )
    return routes.validate_route_graph(graph), notes

