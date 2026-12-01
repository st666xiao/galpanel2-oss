"""Pure, offline records and conservative title matching."""
from dataclasses import dataclass
from datetime import date, datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Iterable
import difflib
import html as html_module
import json
import re
import unicodedata

from . import names, meta
from .catalog_types import CatalogBrand, CatalogEntry, CatalogRelation, CatalogTag
from .domain import SiteNotFound

SITES = ("dlsite", "vndb", "bangumi", "steam", "f95")
SITE_LABEL = {"dlsite": "DLsite", "vndb": "VNDB", "bangumi": "Bangumi",
              "steam": "Steam", "f95": "F95zone"}
SITE_ORDER = ("vndb", "bangumi", "dlsite", "steam", "f95")
STEAM_COVER = "https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{appid}/library_600x900.jpg"

@dataclass(frozen=True)
class SiteBrand:
    site: str
    site_id: str | None
    name: str
    aliases: tuple[str, ...]

@dataclass(frozen=True)
class SiteTag:
    site: str
    tag_key: str
    text: str
    suggestion: str
    category: str | None

@dataclass(frozen=True)
class Record:
    site: str
    site_id: str
    url: str
    title: str
    translated_title: str | None
    alt_titles: tuple[str, ...]
    brands: tuple[SiteBrand, ...]
    release_date: str | None
    summary: str | None
    cover_url: str | None
    tags: tuple[SiteTag, ...]
    skipped_tags: int
    extra: str
    complete: bool
    payload: str
    cover_fallback: str | None = None

@dataclass(frozen=True)
class Candidate:
    record: Record
    grade: str
    score: float

    @property
    def site(self) -> str:
        return self.record.site

@dataclass(frozen=True)
class Ref:
    site: str
    site_id: str


def _text(value):
    return str(value).strip() or None if value is not None else None


def _date(value):
    s = str(value or "")
    return s if re.fullmatch(r"\d{4}-\d\d-\d\d", s) else None


def _unique(values, excluded=()):
    seen = {meta.name_key(v) for v in excluded if v}
    result = []
    for v in values:
        v = _text(v)
        if v and meta.name_key(v) not in seen:
            seen.add(meta.name_key(v))
            result.append(v)
    return tuple(result)


def parse_dlsite_suggest(data) -> list[Record]:
    return [Record("dlsite", x["workno"], f'https://www.dlsite.com/maniax/work/=/product_id/{x["workno"]}.html',
                   x["work_name"], None, (), (SiteBrand("dlsite", x["maker_id"], x["maker_name"], ()),),
                   None, _text(x.get("intro_s")), None, (), 0, x.get("work_type") or "", False,
                   json.dumps(x, ensure_ascii=False)) for x in data.get("work", [])]


def parse_dlsite_product(data) -> Record:
    if not data:
        raise SiteNotFound("DLsite 上没有这个条目", "dlsite")
    x = data[0]
    cover = (x.get("image_main") or {}).get("url")
    if cover and cover.startswith("//"):
        cover = "https:" + cover
    return Record("dlsite", x["workno"],
                  f'https://www.dlsite.com/{x.get("site_id") or "maniax"}/work/=/product_id/{x["workno"]}.html',
                  x["work_name"], None, (),
                  (SiteBrand("dlsite", x["maker_id"], x["maker_name"], _unique([x.get("maker_name_en")], [x["maker_name"]])),),
                  _date(str(x.get("regist_date") or "")[:10]), _text(x.get("intro_s")), cover,
                  tuple(SiteTag("dlsite", str(g["id"]), g["name"], g["name"], None) for g in x.get("genres", []) or []),
                  0, x.get("work_type_string") or "", True, json.dumps(x, ensure_ascii=False))


def clean_bbcode(text: str) -> str:
    return re.sub(r"\[/?(?:url(?:=[^\]]*)?|b|i|u|s|spoiler|quote|code|raw)\]", "", text or "", flags=re.I).strip()


@lru_cache(maxsize=1)
def _translations():
    try:
        return json.loads((Path(__file__).parent.parent / "resources/vndb-tags-translation.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}


def tag_translation(name: str) -> str:
    return _translations().get(name, name)


def parse_vndb(data) -> list[Record]:
    result = []
    for r in data.get("results", []) or []:
        title = r.get("alttitle") or r["title"]
        titles = r.get("titles") or []
        translated = next((_text(t.get("title")) for lang in ("zh-Hans", "zh-Hant") for t in titles
                           if t.get("lang") == lang and _text(t.get("title"))), None)
        raw_tags = r.get("tags") or []
        tags = [t for t in raw_tags if t.get("spoiler") == 0 and (t.get("rating") or 0) >= 1.5]
        tags.sort(key=lambda t: (-t["rating"], int(t["id"][1:])))
        result.append(Record("vndb", r["id"], f'https://vndb.org/{r["id"]}', title, translated,
                      _unique([r["title"], *(t.get("title") for t in titles)], [title, translated]),
                      tuple(SiteBrand("vndb", d["id"], d["name"],
                            _unique([d.get("original"), *(d.get("aliases") or [])], [d["name"]]))
                            for d in r.get("developers") or []),
                      _date(r.get("released")), _text(clean_bbcode(r.get("description"))),
                      (r.get("image") or {}).get("url"),
                      tuple(SiteTag("vndb", t["id"], t["name"], tag_translation(t["name"]), t.get("category")) for t in tags),
                      len(raw_tags) - len(tags), "", True, json.dumps(r, ensure_ascii=False)))
    return result


def parse_bangumi_subject(x) -> Record:
    info = {i["key"]: i.get("value") for i in x.get("infobox") or []}
    alt = info.get("别名") or []
    if isinstance(alt, str):
        alt = [alt]
    else:
        alt = [a.get("v") for a in alt]
    brand = info.get("开发") or info.get("发行") or ""
    translated = _text(x.get("name_cn"))
    return Record("bangumi", str(x["id"]), f'https://bgm.tv/subject/{x["id"]}', x["name"], translated,
                  _unique(alt, [x["name"], translated]),
                  tuple(SiteBrand("bangumi", None, s.strip(), ()) for s in re.split(r"[、，,/／]", brand) if s.strip()),
                  _date(x.get("date")), _text((x.get("summary") or "").replace("\r\n", "\n")),
                  (x.get("images") or {}).get("large"), (), 0, "", True, json.dumps(x, ensure_ascii=False))


def parse_bangumi_search(data) -> list[Record]:
    return [parse_bangumi_subject(x) for x in data.get("data") or []]


def site_url(site: str, site_id: str) -> str:
    if site == "dlsite":
        return f"https://www.dlsite.com/maniax/work/=/product_id/{site_id}.html"
    if site == "vndb":
        return f"https://vndb.org/{site_id}"
    if site == "bangumi":
        return f"https://bgm.tv/subject/{site_id}"
    if site == "steam":
        return f"https://store.steampowered.com/app/{site_id}/"
    if site == "f95":
        return f"https://f95zone.to/threads/{site_id}/"
    return ""


def _https(url):
    if not isinstance(url, str):
        return None
    url = url.strip()
    if url.startswith("//"):
        return "https:" + url
    return url or None


def _plain_html(value) -> str:
    text = str(value or "")
    text = re.sub(r"(?is)<(script|style)\b.*?>.*?</\1>", " ", text)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(?:p|div|li|h[1-6]|tr|article|section|blockquote)\s*>", "\n", text)
    text = re.sub(r"<[^>]*>", "", text)
    text = html_module.unescape(text).replace("\u200b", "")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()


_MONTHS = {name: i for i, name in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}


def _steam_date(value) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    m = re.fullmatch(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", text)
    if m:
        y, mo, d = map(int, m.groups())
    else:
        m = re.fullmatch(r"([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})", text)
        if m:
            mo = _MONTHS.get(m[1][:3].casefold())
            y, d = int(m[3]), int(m[2])
        else:
            m = re.fullmatch(r"(\d{1,2})\s+([A-Za-z]{3,9})\.?,?\s+(\d{4})", text)
            if not m:
                try:
                    return date.fromisoformat(text[:10]).isoformat()
                except ValueError:
                    return None
            d, mo = int(m[1]), _MONTHS.get(m[2][:3].casefold())
            y = int(m[3])
    try:
        return date(y, mo, d).isoformat() if mo else None
    except ValueError:
        return None


def _brands(site, names_) -> tuple[SiteBrand, ...]:
    return tuple(SiteBrand(site, None, name, ()) for name in _unique(names_))


def parse_steam_appdetails(data, appid) -> Record:
    key = str(appid)
    entry = data.get(key) if isinstance(data, dict) else None
    if entry is None and isinstance(data, dict) and "name" in data:
        entry = {"success": True, "data": data}
    if not isinstance(entry, dict) or not entry.get("success"):
        raise SiteNotFound("Steam 上没有这个条目", "steam")
    info = entry.get("data")
    if not isinstance(info, dict):
        raise SiteNotFound("Steam 上没有这个条目", "steam")
    site_id = str(info.get("steam_appid") or appid)
    summary = _plain_html(info.get("short_description")) or None
    if not summary:
        summary = _plain_html(info.get("about_the_game"))[:1000] or None
    release = info.get("release_date")
    release_date = _steam_date(release.get("date") if isinstance(release, dict) else release)
    developers = [x for x in info.get("developers") or [] if isinstance(x, str) and x.strip()]
    publishers = [x for x in info.get("publishers") or [] if isinstance(x, str) and x.strip()]
    brands = _brands("steam", developers or publishers)
    tags = tuple(SiteTag("steam", str(g.get("id")), str(g.get("description") or ""),
                         str(g.get("description") or ""), None)
                 for g in info.get("genres") or []
                 if isinstance(g, dict) and g.get("id") is not None and str(g.get("description") or "").strip())
    cover = STEAM_COVER.format(appid=site_id)
    fallback = _https(info.get("header_image"))
    return Record("steam", site_id, site_url("steam", site_id), str(info.get("name") or "").strip(),
                  None, (), brands, release_date, summary, cover, tags, 0, "", True,
                  json.dumps(info, ensure_ascii=False), fallback)


def parse_steam_search(data) -> list[Record]:
    result = []
    for item in (data.get("items") if isinstance(data, dict) else None) or []:
        if not isinstance(item, dict) or item.get("id") is None:
            continue
        site_id = str(item["id"])
        result.append(Record("steam", site_id, site_url("steam", site_id),
                             str(item.get("name") or "").strip(), None, (), (), None, None,
                             _https(item.get("tiny_image")), (), 0, "", False,
                             json.dumps(item, ensure_ascii=False)))
    return result


def parse_f95_search(data) -> list[Record]:
    msg = data.get("msg") if isinstance(data, dict) else None
    rows = msg.get("data") if isinstance(msg, dict) else None
    result = []
    for row in rows or []:
        if not isinstance(row, dict) or row.get("thread_id") is None:
            continue
        site_id = str(row["thread_id"])
        creator = row.get("creator")
        if isinstance(creator, dict):
            creator = creator.get("name")
        brands = _brands("f95", [creator]) if isinstance(creator, str) and creator.strip() else ()
        result.append(Record("f95", site_id, site_url("f95", site_id),
                             str(row.get("title") or "").strip(), None, (), brands, None, None,
                             _https(row.get("cover")), (), 0, str(row.get("version") or ""), False,
                             json.dumps(row, ensure_ascii=False)))
    return result


def _f95_og_title(html: str) -> str | None:
    for match in re.finditer(r"<meta\b[^>]*>", html or "", re.I):
        tag = match.group(0)
        if not re.search(r"""\bproperty\s*=\s*["']og:title["']""", tag, re.I):
            continue
        content = re.search(r"""\bcontent\s*=\s*(["'])(.*?)\1""", tag, re.I | re.S)
        if content:
            return html_module.unescape(content.group(2)).strip()
    return None


_F95_TITLE_PREFIXES = (
    "VN", "Ren'Py", "RenPy", "Unity", "RPGM", "RPG Maker", "HTML", "Others", "Other",
    "Completed", "Abandoned", "Onhold", "On hold", "Unreal Engine", "Flash", "QSP",
    "Java", "ADRIFT", "WebGL", "Wolf RPG", "Tyrano", "TyranoBuilder", "RAGS", "Godot",
    "Collection", "SiNVR", "Cheat Mod", "Mod", "Tool", "Tools", "Unchecked",
    "Real Porn", "Turn based",
)
_F95_TITLE_PREFIX = re.compile(
    r"^(?:" + "|".join(re.escape(prefix) for prefix in
                       sorted(_F95_TITLE_PREFIXES, key=len, reverse=True)) + r")\s*-\s*",
    re.I,
)


def _f95_heading(title: str) -> tuple[str, str, str]:
    """Return (title, version, author) from an F95 thread heading."""
    rest = html_module.unescape(title or "").strip()
    while True:
        prefix = _F95_TITLE_PREFIX.match(rest)
        if not prefix:
            break
        rest = rest[prefix.end():].lstrip()
    match = re.fullmatch(r"(.*?)\s*\[([^\]]*)\]\s*\[([^\]]*)\]\s*", rest, re.S)
    if match:
        return match[1].strip(), match[2].strip(), match[3].strip()
    match = re.fullmatch(r"(.*?)\s*\[([^\]]*)\]\s*", rest, re.S)
    if match:
        return match[1].strip(), "", match[2].strip()
    return rest.strip(), "", ""


def parse_f95_thread(html: str, thread_id) -> Record:
    og_title = _f95_og_title(html)
    if not og_title:
        raise SiteNotFound("F95zone 上没有这个帖子", "f95")
    title, version, author = _f95_heading(og_title)
    article = re.search(r'<article\b[^>]*class="[^"]*message-body[^"]*"[^>]*>.*?</article>',
                        html, re.I | re.S)
    if article:
        # Attachments sit in a <section> right after the article, still part of post one.
        following = re.search(r"<article\b", html[article.end():], re.I)
        end = article.end() + following.start() if following else len(html)
        first_post = html[article.start():end]
    else:
        first_post = html
    text = _plain_html(first_post)
    overview = re.search(
        r"Overview\s*:\s*(.*?)(?=\n\s*(?:Thread Updated|Release Date|Developer|Censored|"
        r"Version|OS|Language|Genre|Installation)\b|$)", text, re.I | re.S)
    summary = overview[1].strip()[:1000] or None if overview else None
    release = re.search(r"Release Date\s*:\s*(\d{4}-\d{2}-\d{2})", text, re.I)
    cover = re.search(r"https://attachments\.f95zone\.to/[^\s\"'<>]+", first_post, re.I)
    if not cover:
        # Logged-out first posts hide their attachments; the first visible one is
        # still a real attachment rather than the site-logo og:image.
        cover = re.search(r"https://attachments\.f95zone\.to/[^\s\"'<>]+", html or "", re.I)
    tags, seen = [], set()
    for href, label in re.findall(r"""href\s*=\s*["']/tags/([^"'/]+)/["'][^>]*>(.*?)</a>""",
                                  html or "", re.I | re.S):
        if href in seen:
            continue
        seen.add(href)
        text_label = _plain_html(label)
        if text_label:
            tags.append(SiteTag("f95", href, text_label, text_label, None))
    site_id = str(thread_id)
    payload = {"site": "f95", "site_id": site_id, "url": site_url("f95", site_id),
               "title": title, "version": version, "author": author,
               "release_date": release[1] if release else None, "summary": summary,
               "cover_url": _https(cover.group(0)) if cover else None,
               "tags": [dict(tag_key=t.tag_key, text=t.text) for t in tags]}
    brands = _brands("f95", [author]) if author else ()
    return Record("f95", site_id, site_url("f95", site_id), title, None, (), brands,
                  release[1] if release else None, summary,
                  _https(cover.group(0)) if cover else None, tuple(tags), 0, version, True,
                  json.dumps(payload, ensure_ascii=False))


def _code(text, prefixes):
    m = re.search(r"(?<![A-Za-z0-9])(" + prefixes + r")\d{6,8}(?![0-9])", text, re.I)
    return Ref("dlsite", m[0].upper()) if m else None


def parse_ref(text: str) -> Ref | None:
    text = text.strip()
    code = _code(text, "RJ|VJ|BJ|RE")
    if code:
        return code
    m = re.search(r"vndb\.org/(v\d+)", text, re.I) or re.fullmatch(r"v\d+", text, re.I)
    if m:
        return Ref("vndb", (m[1] if m.lastindex else m[0]).lower())
    m = re.search(r"store\.steampowered\.com/app/(\d+)", text, re.I) or \
        re.fullmatch(r"steam\s*:\s*(\d+)", text, re.I)
    if m:
        return Ref("steam", m[1])
    m = re.search(r"f95zone\.to/threads/(?:[^/?#]+\.)?(\d+)(?:[/?#]|$)", text, re.I) or \
        re.fullmatch(r"f95\s*:\s*(\d+)", text, re.I)
    if m:
        return Ref("f95", m[1])
    m = re.search(r"(?:bgm\.tv|bangumi\.tv|chii\.in)/subject/(\d+)", text, re.I) or re.fullmatch(r"bgm\s*:?\s*(\d+)", text, re.I)
    return Ref("bangumi", m[1]) if m else None


def find_code(text: str) -> Ref | None:
    return _code(text, "RJ|VJ")


def search_text(title: str) -> str:
    s = names.parse(title)[0]
    s = re.sub(r"[\s_\-]*(pc|win|windows|体験版|体验版|trial|demo)$", "", s, flags=re.I).strip()
    return s or title.strip()


def match_key(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold()
                   if not c.isspace() and unicodedata.category(c)[0] not in "PSZ")


def grade(query: str, record: Record) -> tuple[str, float]:
    q = match_key(search_text(query))
    keys = [match_key(s) for s in (record.title, record.translated_title, *record.alt_titles) if s and match_key(s)]
    if not q:
        return "no", 0.0
    if q in keys:
        return "ok", 1.0
    score = max((difflib.SequenceMatcher(None, q, k).ratio() for k in keys), default=0.0)
    if any((q in k or k in q) and min(len(q), len(k)) >= 4 for k in keys):
        score = max(score, 0.9)
    return ("near" if score >= 0.6 else "no"), round(score, 4)


def rank(query: str, records: Iterable[Record]) -> list[Candidate]:
    result = [Candidate(r, *grade(query, r)) for r in records]
    return sorted(result, key=lambda c: ({"ok": 0, "near": 1, "no": 2}[c.grade], -c.score, SITE_ORDER.index(c.record.site)))


_VNDB_REL_KIND = {
    "seq": "sequel",
    "preq": "prequel",
    "side": "side",
    "set": "side",
    "orig": "parent",
    "alt": "similar",
    "char": "similar",
    "ser": "similar",
    "fan": "similar",
}


def _float_or_none(value):
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _int_or_none(value):
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _vndb_entry(r: dict) -> CatalogEntry:
    sid = str(r["id"])
    title = _text(r.get("alttitle")) or _text(r.get("title")) or sid
    titles = r.get("titles") or []
    translated = next(
        (
            _text(t.get("title"))
            for lang in ("zh-Hans", "zh-Hant")
            for t in titles
            if isinstance(t, dict) and t.get("lang") == lang and _text(t.get("title"))
        ),
        None,
    )
    brands = []
    for d in r.get("developers") or []:
        if not isinstance(d, dict):
            continue
        bname = _text(d.get("name"))
        if bname:
            brands.append(CatalogBrand(_text(d.get("id")), bname, meta.name_key(bname)))
    tags = []
    for t in r.get("tags") or []:
        if not isinstance(t, dict) or not t.get("id") or not t.get("name"):
            continue
        rating = _float_or_none(t.get("rating")) or 0.0
        if (t.get("spoiler") or 0) != 0 or rating < 1.5:
            continue
        tags.append(CatalogTag(str(t["id"]), str(t["name"]), round(rating / 3.0, 3)))
    return CatalogEntry(
        site="vndb",
        site_id=sid,
        url=site_url("vndb", sid),
        title=title,
        translated_title=translated,
        release_date=_date(r.get("released")),
        summary=_text(clean_bbcode(r.get("description"))),
        cover_url=_https((r.get("image") or {}).get("url") if isinstance(r.get("image"), dict) else None),
        rating=_float_or_none(r.get("rating")),
        popularity=_int_or_none(r.get("votecount")),
        brands=tuple(brands),
        tags=tuple(tags),
        raw_json=json.dumps(r, ensure_ascii=False),
    )


def parse_vndb_catalog(data) -> list[CatalogEntry]:
    out: list[CatalogEntry] = []
    for r in (data.get("results") if isinstance(data, dict) else None) or []:
        if isinstance(r, dict) and r.get("id"):
            out.append(_vndb_entry(r))
    return out


def parse_vndb_relations(data, src_id: str) -> tuple[list[CatalogEntry], list[CatalogRelation]]:
    results = (data.get("results") if isinstance(data, dict) else None) or []
    if not results or not isinstance(results[0], dict):
        return [], []
    entries: list[CatalogEntry] = []
    relations: list[CatalogRelation] = []
    seen: set[str] = set()
    for rel in results[0].get("relations") or []:
        if not isinstance(rel, dict) or not rel.get("id"):
            continue
        dst_id = str(rel["id"])
        if dst_id == str(src_id) or dst_id in seen:
            continue
        seen.add(dst_id)
        entries.append(_vndb_entry(rel))
        kind = _VNDB_REL_KIND.get(str(rel.get("relation") or ""), "similar")
        weight = 1.0 if rel.get("relation_official", True) else 0.6
        relations.append(CatalogRelation("vndb", str(src_id), "vndb", dst_id, kind, weight))
    return entries, relations


def parse_dlsite_fsr_ids(html_text: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for m in re.finditer(r"(?<![A-Za-z0-9])((?:RJ|VJ|BJ|RE)\d{6,8})(?![0-9])", html_text or "", re.I):
        code = m.group(1).upper()
        if code not in seen:
            seen.add(code)
            out.append(code)
    return out


def _dlsite_entry_from_dict(x: dict, fallback_id: str | None = None) -> CatalogEntry | None:
    workno = (_text(x.get("workno")) or _text(x.get("product_id")) or fallback_id)
    if not workno:
        return None
    workno = workno.upper()
    section = _text(x.get("site_id")) or {"RJ": "maniax", "RE": "maniax", "VJ": "pro", "BJ": "books"}.get(
        workno[:2], "maniax"
    )
    url = f"https://www.dlsite.com/{section}/work/=/product_id/{workno}.html"
    title = _text(x.get("work_name")) or _text(x.get("title")) or workno
    img_main = x.get("image_main")
    cover = _https(
        (img_main.get("url") if isinstance(img_main, dict) else None)
        or x.get("work_image")
        or x.get("image_thumb")
    )
    brands = []
    maker_name = _text(x.get("maker_name"))
    if maker_name:
        brands.append(CatalogBrand(_text(x.get("maker_id")), maker_name, meta.name_key(maker_name)))
    tags = []
    raw_genres = x.get("genres")
    if isinstance(raw_genres, list):
        for g in raw_genres:
            if isinstance(g, dict) and g.get("id") is not None and g.get("name"):
                tags.append(CatalogTag(str(g["id"]), str(g["name"]), 1.0))
    elif isinstance(raw_genres, dict):
        for gid, gname in raw_genres.items():
            if gname:
                tags.append(CatalogTag(str(gid), str(gname), 1.0))
    return CatalogEntry(
        site="dlsite",
        site_id=workno,
        url=url,
        title=title,
        translated_title=None,
        release_date=_date(str(x.get("regist_date") or "")[:10]),
        summary=_text(x.get("intro_s")),
        cover_url=cover,
        rating=_float_or_none(x.get("rate_average_2dp")),
        popularity=_int_or_none(x.get("dl_count")),
        brands=tuple(brands),
        tags=tuple(tags),
        raw_json=json.dumps(x, ensure_ascii=False),
    )


def parse_dlsite_ajax_info(data) -> list[CatalogEntry]:
    entries: list[CatalogEntry] = []
    if isinstance(data, list):
        for x in data:
            if isinstance(x, dict):
                e = _dlsite_entry_from_dict(x)
                if e is not None:
                    entries.append(e)
    elif isinstance(data, dict):
        if "workno" in data:
            e = _dlsite_entry_from_dict(data)
            if e is not None:
                entries.append(e)
        else:
            for key, val in data.items():
                if isinstance(val, dict):
                    e = _dlsite_entry_from_dict(val, key)
                    if e is not None:
                        entries.append(e)
    return entries


def parse_dlsite_recommends(data, src_id: str) -> tuple[list[CatalogEntry], list[CatalogRelation]]:
    src = str(src_id).upper()
    rows = []
    if isinstance(data, list):
        rows = data
    elif isinstance(data, dict):
        for key in ("recommend", "recommends", "data", src, src.lower()):
            if isinstance(data.get(key), list):
                rows = data[key]
                break
        if not rows:
            rows = [v for v in data.values() if isinstance(v, dict)]
    entries: list[CatalogEntry] = []
    relations: list[CatalogRelation] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        e = _dlsite_entry_from_dict(row)
        if e is None or e.site_id == src or e.site_id in seen:
            continue
        seen.add(e.site_id)
        entries.append(e)
        relations.append(CatalogRelation("dlsite", src, "dlsite", e.site_id, "also_bought", 1.0))
    return entries, relations


def parse_f95_catalog(data) -> list[CatalogEntry]:
    msg = data.get("msg") if isinstance(data, dict) else None
    rows = msg.get("data") if isinstance(msg, dict) else None
    out: list[CatalogEntry] = []
    for row in rows or []:
        if not isinstance(row, dict) or row.get("thread_id") is None:
            continue
        sid = str(row["thread_id"])
        title = _text(row.get("title")) or sid
        creator = row.get("creator")
        if isinstance(creator, dict):
            creator = creator.get("name")
        brands = ()
        if isinstance(creator, str) and creator.strip():
            cname = creator.strip()
            brands = (CatalogBrand(None, cname, meta.name_key(cname)),)
        cover = _https(row.get("cover"))
        if not cover and isinstance(row.get("screens"), list):
            cover = next((u for u in (_https(x) for x in row["screens"]) if u), None)
        rel_date = _date(str(row.get("date") or "")[:10])
        if rel_date is None and isinstance(row.get("ts"), (int, float)):
            try:
                rel_date = datetime.fromtimestamp(float(row["ts"]), tz=timezone.utc).date().isoformat()
            except (OSError, OverflowError, ValueError):
                rel_date = None
        tags = []
        for t in row.get("tags") or []:
            if isinstance(t, dict):
                tk = str(t.get("id") or t.get("tag_key") or t.get("name") or "").strip()
                tx = str(t.get("name") or t.get("text") or tk).strip()
                if tk:
                    tags.append(CatalogTag(tk, tx, 1.0))
            elif t is not None and str(t).strip():
                ts = str(t).strip()
                tags.append(CatalogTag(ts, ts, 1.0))
        out.append(
            CatalogEntry(
                site="f95",
                site_id=sid,
                url=site_url("f95", sid),
                title=title,
                translated_title=None,
                release_date=rel_date,
                summary=None,
                cover_url=cover,
                rating=_float_or_none(row.get("rating")),
                popularity=_int_or_none(row.get("likes")),
                brands=brands,
                tags=tuple(tags),
                raw_json=json.dumps(row, ensure_ascii=False),
            )
        )
    return out


_BGM_REL_KIND = {
    "续集": "sequel",
    "前传": "prequel",
    "番外篇": "side",
    "相同世界观": "side",
    "不同演绎": "side",
    "主线故事": "parent",
}


def parse_bgm_relations(data, src_id: str) -> tuple[list[CatalogEntry], list[CatalogRelation]]:
    if not isinstance(data, list):
        return [], []
    src = str(src_id)
    entries: list[CatalogEntry] = []
    relations: list[CatalogRelation] = []
    seen: set[str] = set()
    for row in data:
        if not isinstance(row, dict) or row.get("type") != 4 or row.get("id") is None:
            continue
        dst = str(row["id"])
        if dst == src or dst in seen:
            continue
        seen.add(dst)
        imgs = row.get("images") if isinstance(row.get("images"), dict) else {}
        cover = _https(imgs.get("large") or imgs.get("common") or imgs.get("medium"))
        title = _text(row.get("name")) or _text(row.get("name_cn")) or dst
        entries.append(
            CatalogEntry(
                site="bangumi",
                site_id=dst,
                url=site_url("bangumi", dst),
                title=title,
                translated_title=_text(row.get("name_cn")),
                release_date=_date(row.get("date")),
                summary=None,
                cover_url=cover,
                rating=None,
                popularity=None,
                brands=(),
                tags=(),
                raw_json=json.dumps(row, ensure_ascii=False),
            )
        )
        rel_name = str(row.get("relation") or "").strip()
        kind = _BGM_REL_KIND.get(rel_name, "similar")
        relations.append(CatalogRelation("bangumi", src, "bangumi", dst, kind, 1.0))
    return entries, relations
