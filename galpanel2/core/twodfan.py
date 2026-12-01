"""2DFan HTML parsing; only signed file downloads use HTTP here."""
from dataclasses import dataclass, field
from html.parser import HTMLParser
import os
from pathlib import Path
import re
import unicodedata
from urllib.parse import quote, unquote, urlsplit, urljoin
from urllib.request import Request, urlopen

from .saves import SaveError

BASE = 'https://2dfan.com'


@dataclass(frozen=True)
class Subject:
    id: int
    title: str
    brand: str | None
    release: str | None
    save_ids: tuple[int, ...]


@dataclass(frozen=True)
class DownloadItem:
    id: int
    title: str
    kind: str
    size: str
    excerpt: str


@dataclass(frozen=True)
class DownloadDetail:
    title: str
    kind: str
    direct_url: str | None
    description: str


@dataclass(frozen=True)
class GuideItem:
    id: int
    title: str
    kind: str = ""
    author: str = ""
    excerpt: str = ""
    url: str = ""


@dataclass(frozen=True)
class GuideContent:
    id: int
    title: str
    text: str
    page_urls: tuple[str, ...] = ()
    next_page_url: str | None = None


def search_url(keyword: str) -> str:
    return BASE + '/subjects/search?keyword=' + quote(keyword)


def subject_url(subject_id: int) -> str:
    return BASE + f'/subjects/{subject_id}'


def subject_guides_url(subject_id: int) -> str:
    return BASE + f'/subjects/{subject_id}/topics'


def topic_url(topic_id: int) -> str:
    return BASE + f'/topics/{topic_id}'


def subject_saves_url(subject_id: int) -> str:
    return BASE + f'/subjects/{subject_id}/downloads/cg_save'


def download_url(download_id: int) -> str:
    return BASE + f'/downloads/{download_id}'


def is_challenge(html: str) -> bool:
    low = html.casefold()
    return 'just a moment...' in low or 'performing security verification' in low or 'cf-chl-' in low


@dataclass
class _Node:
    tag: str = ''
    attrs: dict = field(default_factory=dict)
    children: list = field(default_factory=list)

    def all(self, cls=None, tag=None):
        for child in self.children:
            if isinstance(child, _Node):
                if (cls is None or cls in child.attrs.get('class', '').split()) and (tag is None or child.tag == tag):
                    yield child
                yield from child.all(cls, tag)

    def text(self):
        parts = []
        for child in self.children:
            if isinstance(child, str):
                parts.append(child)
            else:
                value = child.text()
                parts.append(('\n' if child.tag in ('p', 'div', 'br', 'li') else '') + value)
        return ''.join(parts).strip()

    def first(self, cls=None, tag=None):
        return next(self.all(cls, tag), _Node())


class _Parser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node()
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, dict(attrs))
        self.stack[-1].children.append(node)
        if tag not in {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'}:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def _tree(html):
    parser = _Parser()
    try:
        parser.feed(html)
    except (ValueError, AssertionError):
        pass
    return parser.root


def _id(node, kind):
    match = re.fullmatch(r'/' + kind + r'/(\d+)', node.attrs.get('href', ''))
    return int(match[1]) if match else None


def _topic_id_from_href(href: str) -> int | None:
    if not href:
        return None
    path = urlsplit(href).path
    match = re.fullmatch(r'/topics/(\d+)', path)
    return int(match[1]) if match else None


def _flat(node):
    return ' '.join(node.text().split())


_GUIDE_KEYWORDS = ('攻略', '流程', '分支', '路线', '路線', '全cg', '全结局', '结局', 'walkthrough', 'guide', 'route')
_GUIDE_SKIP_NODES = {'script', 'style', 'noscript', 'svg'}
_SKIP_CLASS_TOKENS = ('comment', 'comments', 'sidebar', 'breadcrumb', 'pagination', 'pager', 'nav', 'navbar', 'footer', 'toc')


def _clean_node_text(node: _Node, *, skip_containers: bool = False) -> str:
    if node.tag in _GUIDE_SKIP_NODES:
        return ''
    if skip_containers:
        classes = set(node.attrs.get('class', '').lower().split())
        ident = node.attrs.get('id', '').lower()
        if classes.intersection(_SKIP_CLASS_TOKENS) or any(tok in ident for tok in ('comment', 'sidebar', 'footer')):
            return ''
    parts: list[str] = []
    for child in node.children:
        if isinstance(child, str):
            parts.append(child)
        else:
            sub = _clean_node_text(child, skip_containers=skip_containers)
            if not sub:
                continue
            if child.tag in ('p', 'div', 'br', 'li', 'tr', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'blockquote', 'pre'):
                prefix = '• ' if child.tag == 'li' else ''
                parts.append('\n' + prefix + sub)
            elif child.tag in ('td', 'th'):
                parts.append(sub + ' | ')
            else:
                parts.append(sub)
    return ''.join(parts)


def _find_by_classes(root: _Node, class_names: tuple[str, ...]) -> _Node | None:
    wanted = set(class_names)
    for node in root.all():
        classes = set(node.attrs.get('class', '').split())
        if classes.intersection(wanted):
            return node
    return None


def _find_by_id(root: _Node, ids: tuple[str, ...]) -> _Node | None:
    wanted = set(ids)
    for node in root.all():
        if node.attrs.get('id') in wanted:
            return node
    return None


def parse_guides(html: str) -> list[GuideItem]:
    """Extract guide/topic links from a 2DFan subject or topics page."""
    root = _tree(html)
    containers: list[_Node] = []
    for cls in ('topic-card', 'topic-item', 'subject-topic-item', 'article-card', 'topic-row'):
        containers.extend(root.all(cls))

    items_by_id: dict[int, tuple[int, GuideItem]] = {}

    def consider(ident: int, title: str, kind: str, author: str, excerpt: str, order: int) -> None:
        title = ' '.join(title.split())
        if not title or title.isdigit() or title in ('评论', '有', '查看', '更多', '编辑', '回复'):
            return
        low = (kind + ' ' + title).casefold()
        score = 2 if ('攻略' in kind or '攻略' in title) else (1 if any(k in low for k in _GUIDE_KEYWORDS) else 0)
        cand = GuideItem(
            id=ident,
            title=title,
            kind=kind,
            author=author,
            excerpt=excerpt,
            url=topic_url(ident),
        )
        prev = items_by_id.get(ident)
        if prev is None or score > prev[0] or (score == prev[0] and len(title) > len(prev[1].title)):
            items_by_id[ident] = (score, cand)

    seq = 0
    for box in containers:
        anchor = None
        for cls in ('topic-card-title', 'topic-title', 'article-title'):
            cand_box = box.first(cls)
            if cand_box.tag:
                a = cand_box.first(tag='a')
                if _topic_id_from_href(a.attrs.get('href', '')) is not None:
                    anchor = a
                    break
        if anchor is None:
            for a in box.all(tag='a'):
                if _topic_id_from_href(a.attrs.get('href', '')) is not None:
                    txt = _flat(a)
                    if txt and not txt.isdigit():
                        anchor = a
                        break
        if anchor is None:
            continue
        ident = _topic_id_from_href(anchor.attrs.get('href', ''))
        if ident is None:
            continue
        kind = _flat(box.first('topic-kind')) or _flat(box.first('topic-card-kind')) or _flat(box.first('badge'))
        author = _flat(box.first('topic-author')) or _flat(box.first('topic-card-author'))
        excerpt = _flat(box.first('topic-excerpt')) or _flat(box.first('topic-card-excerpt'))
        consider(ident, _flat(anchor), kind, author, excerpt, seq)
        seq += 1

    # Fallback: scan topic anchors anywhere in main body (e.g. subject summary / table rows).
    main = _find_by_classes(root, ('nexus-main', 'subject-topics', 'topic-list')) or root.first(tag='main')
    scan_root = main if main.tag else root
    for a in scan_root.all(tag='a'):
        href = a.attrs.get('href', '')
        if '#' in href and 'comments' in href:
            continue
        ident = _topic_id_from_href(href)
        if ident is None:
            continue
        title = _flat(a)
        if title in ('有', '攻略') and ident not in items_by_id:
            # Subject search/summary buttons may say "有" or "攻略" for /topics/<id>.
            title = f'2DFan 主题 {ident}' if title == '有' else f'2DFan 攻略 {ident}'
        consider(ident, title, '攻略' if '攻略' in title else '', '', '', seq)
        seq += 1

    ranked = sorted(items_by_id.values(), key=lambda pair: -pair[0])
    return [item for _, item in ranked]


def parse_topic(html: str, topic_id: int = 0) -> GuideContent:
    """Extract clean walkthrough text and pagination links from a 2DFan topic page."""
    root = _tree(html)
    title = ''
    for cls in ('topic-title', 'article-title', 'nexus-page-title'):
        cand = _flat(root.first(cls))
        if cand:
            title = cand
            break
    if not title:
        title = _flat(root.first(tag='h1'))
    if not title:
        raw_t = _flat(root.first(tag='title'))
        title = re.sub(r'\s*[_|-]\s*2DFan.*$', '', raw_t, flags=re.I).strip()

    body = (
        _find_by_classes(root, ('topic-content', 'topic-body', 'article-content', 'post-content', 'markdown-body', 'nexus-prose'))
        or _find_by_id(root, ('topic-content', 'topic-body', 'article-content'))
        or root.first(tag='article')
    )
    if not body.tag:
        body = root.first(tag='main')
    if not body.tag:
        body = root.first(tag='body')
    if not body.tag:
        body = root

    raw_text = _clean_node_text(body, skip_containers=True)
    lines = [' '.join(line.split()) if not line.startswith('• ') else '• ' + ' '.join(line[2:].split())
             for line in raw_text.splitlines()]
    cleaned_lines: list[str] = []
    blank = 0
    for line in lines:
        if not line:
            blank += 1
            if blank <= 1 and cleaned_lines:
                cleaned_lines.append('')
        else:
            blank = 0
            cleaned_lines.append(line)
    text = '\n'.join(cleaned_lines).strip()

    page_urls: list[str] = []
    next_url: str | None = None
    for a in root.all(tag='a'):
        href = (a.attrs.get('href') or '').strip()
        if not href:
            continue
        full = urljoin(BASE, href)
        parts = urlsplit(full)
        if parts.scheme not in ('http', 'https'):
            continue
        if topic_id and parts.path == f'/topics/{topic_id}' and 'page=' in parts.query:
            if full not in page_urls:
                page_urls.append(full)
        elif not topic_id and re.fullmatch(r'/topics/\d+', parts.path) and 'page=' in parts.query:
            if full not in page_urls:
                page_urls.append(full)
        rel = a.attrs.get('rel', '').lower()
        label = _flat(a)
        if next_url is None and ('next' in rel or label in ('下一页', '下一頁', 'Next', '›', '»')):
            if re.fullmatch(r'/topics/\d+', parts.path):
                next_url = full

    return GuideContent(
        id=topic_id,
        title=title,
        text=text,
        page_urls=tuple(page_urls),
        next_page_url=next_url,
    )


def parse_search(html: str) -> list[Subject]:
    result = []
    for card in _tree(html).all('subject-card'):
        title = card.first('subject-card-title').first(tag='a')
        ident = _id(title, 'subjects')
        if ident is None or not _flat(title):
            continue
        brand, release = None, None
        for item in card.all('subject-card-meta-item'):
            label = item.first('subject-card-meta-label').text()
            value = _flat(item.first('subject-card-meta-value'))
            if '品牌' in label:
                brand = value or None
            elif '发售' in label:
                release = value or None
        saves = tuple(dict.fromkeys(n for a in card.all(tag='a') if _flat(a) == '存档' and (n := _id(a, 'downloads')) is not None))
        result.append(Subject(ident, _flat(title), brand, release, saves))
    return result


def parse_downloads(html: str, only_saves: bool = True) -> list[DownloadItem]:
    result = []
    for card in _tree(html).all('download-card'):
        title = card.first('download-card-title').first(tag='a')
        ident = _id(title, 'downloads')
        kind = _flat(card.first('download-card-kind'))
        if ident is None or not _flat(title) or (only_saves and kind != '存档'):
            continue
        result.append(DownloadItem(ident, _flat(title), kind, _flat(card.first('download-card-size')), _flat(card.first('download-card-excerpt'))))
    return result


def parse_download(html: str) -> DownloadDetail:
    root = _tree(html)
    kind = ''
    for item in root.all('download-info-item'):
        if '分类' in item.first('download-info-label').text():
            kind = _flat(item.first('download-info-value'))
            break
    direct = None
    for node in root.all('download-btn', 'a'):
        href = node.attrs.get('href')
        if '直连下载' in node.text() and href:
            url = urljoin(BASE, href)
            if urlsplit(url).scheme in ('http', 'https'):
                direct = url
                break
    return DownloadDetail(_flat(root.first('download-title')), kind, direct, root.first('download-description-content').text())


def _normalized(title):
    return ''.join(c for c in unicodedata.normalize('NFKC', title).casefold() if not c.isspace() and not unicodedata.category(c).startswith(('P', 'Z')) and c not in '~～')


def pick_subject(subjects: list[Subject], titles: list[str]) -> Subject | None:
    wanted = {_normalized(t) for t in titles if _normalized(t)}
    return next((s for s in subjects if _normalized(s.title) in wanted), None)


def fetch_file(url: str, dest_path: str, *, max_bytes: int = 300 << 20, timeout: int = 60) -> str:
    name = unquote(urlsplit(url).path).rsplit('/', 1)[-1]
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '', name).rstrip(' .')
    if not name or name in ('.', '..'):
        name = 'download.bin'
    if re.match(r'^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)', name, re.I):
        name = '_' + name
    dest = Path(dest_path) / name
    partial = dest.with_name(name + '.partial')
    request = Request(url, headers={
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
        'Referer': BASE + '/',
    })
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        with urlopen(request, timeout=timeout) as response:
            content_type = response.headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
            if content_type.startswith('text/') or content_type in ('application/json', 'application/xhtml+xml'):
                raise SaveError('下载返回了网页或文本数据，可能需要登录或重新获取下载链接')
            length = response.headers.get('Content-Length')
            if length and int(length) > max_bytes:
                raise SaveError('下载文件超过大小上限')
            total = 0
            with partial.open('wb') as f:
                while chunk := response.read(64 << 10):
                    total += len(chunk)
                    if total > max_bytes:
                        raise SaveError('下载文件超过大小上限')
                    f.write(chunk)
        os.replace(partial, dest)
        return str(dest)
    except Exception as error:
        partial.unlink(missing_ok=True)
        if isinstance(error, SaveError):
            raise
        raise SaveError(f'下载失败：{error}') from error
