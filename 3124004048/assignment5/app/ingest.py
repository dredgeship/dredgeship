"""导入与解析：文件 → 页 → 章节 → 原文片段（source_chunk）。

页码约定：
- page_index 必存（0-based，物理页），跳转靠它；
- page_label 存书上印刷页码（能提取就存），显示优先用它。
"""
from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from . import db, parsers
from .parsers import Page

BASE_DIR = Path(__file__).resolve().parent.parent
BOOKS_DIR = BASE_DIR / "data" / "books"

MAX_CHUNK_CHARS = 1800       # 单片段上限，超过则切分
SUPPORTED = {"pdf", "txt", "md", "epub", "docx"}

# 一级：第 1 章 / 第 一 章 / Chapter 1
H1_RE = re.compile(r"^\s*(?:第\s*([0-9一二三四五六七八九十百零〇]{1,3})\s*[章篇]|[Cc]hapter\s+(\d{1,3}))\s*(.{0,30})$")
# 二级：1.1 小节
H2_NUM_RE = re.compile(r"^\s*(\d{1,2})\.(\d{1,2})\s+(.{1,30})$")
# 二级：第 1 节
H2_CN_RE = re.compile(r"^\s*第\s*[0-9一二三四五六七八九十百零〇]{1,3}\s*节\s*(.{0,30})$")

# 习题区标记：出现之后到下一个一级标题之前，不再识别小节
EXERCISE_RE = re.compile(r"^\s*(习题|练习题|思考题|讨论题|复习题|作业|上机实验|编程题|Problems?)\s*[：:．.]?\s*$", re.I)
# 以这些词开头的，是题目而不是标题
QUESTION_START = re.compile(
    r"^\s*(简述|试述|论述|说明|解释|讨论|计算|证明|分析|比较|列举|举出|什么是|什么叫|如何|为什么|请|谈谈|举例|画出|写出|判断|填空|选择)"
)
HEADING_TAIL_PUNCT = "。？！；;?!…、．."

# 卷首/附录这类标题没有"第X章"格式，但确实是独立的一节
FRONT_TITLE_RE = re.compile(
    r"^\s*(版权(信息|声明|页)?|内容简介|扉页|前言|序言[一二三四五]?|序[一二三四五]?|自序|推荐序|译者序|致谢|"
    r"目录|编委会|编委名单|丛书序|出版说明|作者简介|附录[A-Za-z一二三四五六七八九十]?|参考文献|索引|后记)\s*$"
)

CN_NUM = {"零": 0, "〇": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}

# 前置内容 / 附录：默认折叠，避免用户点进"版权信息"开始学习
FRONT_KW = ("版权", "序言", "前言", "编委", "丛书", "致谢", "目录", "扉页", "内容简介",
            "作者简介", "出版说明", "译者", "题记", "序一", "序二", "推荐序", "自序",
            "未识别标题")
APPENDIX_KW = ("附录", "参考文献", "索引", "答案", "后记", "跋", "习题解答")


def _to_int(text: str) -> int | None:
    if text.isdigit():
        return int(text)
    if len(text) == 1:
        return CN_NUM.get(text)
    if "十" in text:
        head, _, tail = text.partition("十")
        tens = CN_NUM.get(head, 1) if head else 1
        ones = CN_NUM.get(tail, 0) if tail else 0
        return tens * 10 + ones
    return None


def _looks_like_heading(text: str) -> bool:
    """区分"小节标题"和"看起来像编号的题目"。

    教材里 1.1、1.2 既可能是小节，也可能是习题编号。三条启发式：
    太长的不是标题、以句号问号结尾的不是标题、以"简述/计算/什么是"开头的不是标题。
    """
    t = text.strip()
    if not t or len(t) > 30:
        return False
    if t[-1] in HEADING_TAIL_PUNCT:
        return False
    bare = re.sub(r"^(\d+(\.\d+)*|第\s*[0-9一二三四五六七八九十百零〇]+\s*[章节篇])\s*", "", t)
    return not QUESTION_START.match(bare)


def chapter_kind(title: str) -> str:
    for k in FRONT_KW:
        if k in title:
            return "front"
    for k in APPENDIX_KW:
        if k in title:
            return "appendix"
    return "body"


def import_book(conn, file_path: str | Path, title: str | None = None) -> str:
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(path)
    suffix = path.suffix.lower().lstrip(".")
    if suffix not in SUPPORTED:
        raise ValueError(f"暂不支持的格式: {suffix}（支持 {' / '.join(sorted(SUPPORTED))}）")

    book_id = db.new_id("book")
    BOOKS_DIR.mkdir(parents=True, exist_ok=True)
    stored = BOOKS_DIR / f"{book_id}.{suffix}"
    shutil.copy2(path, stored)

    parsed = parsers.parse(path, suffix)
    pages = parsed.pages
    full_text, page_starts = _join_pages(pages)

    book_row = {
        "id": book_id,
        "title": title or path.stem,
        "format": suffix,
        "rel_path": str(stored.relative_to(BASE_DIR / "data")),
        "page_count": len(pages),
        "status": "parsing",
    }
    db.insert(conn, "book", **book_row)
    conn.commit()

    try:
        sections = _sections_of(parsed, full_text, page_starts)

        # 先分配真实 id，把 __idx_N 占位解析成父节点 id。
        # 有子节的章本身不挂原文片段——否则同一段话会在章和节里各插一份，抽取时重复计费。
        ids = [db.new_id("ch") for _ in sections]

        def _resolve(placeholder: str | None) -> str | None:
            if not placeholder:
                return None
            try:
                return ids[int(placeholder.rsplit("_", 1)[1])]
            except (IndexError, ValueError):
                return None

        parent_ids = [_resolve(parent) for _, _, _, _, parent in sections]
        has_child = {pid for pid in parent_ids if pid}

        for order_no, (title_, start, end, level, _parent) in enumerate(sections, start=1):
            chapter_id = ids[order_no - 1]
            db.insert(
                conn,
                "chapter",
                id=chapter_id,
                book_id=book_id,
                parent_id=parent_ids[order_no - 1],
                title=title_,
                level=level,
                order_no=order_no,
                page_start=_page_of(start, page_starts),
                page_end=_page_of(max(start, end - 1), page_starts),
            )
            if chapter_id not in has_child:
                _insert_chunks(conn, book_id, chapter_id, full_text[start:end], start, page_starts, pages)
        db.update(conn, "book", book_id, status="parsed")
        conn.commit()
    except Exception:
        db.update(conn, "book", book_id, status="failed")
        conn.commit()
        raise

    return book_id


# ---------------------------------------------------------------- 章节来源

def _sections_of(parsed: parsers.Parsed, full_text: str, page_starts: list[int]):
    """决定章节从哪来。

    epub / docx 自带结构（spine 顺序、Heading 样式），直接用——比用正则猜"第X章"可靠；
    pdf / txt 没有可靠结构，退回正则匹配 + 顺序编号。
    """
    if parsed.page_sections and len(parsed.page_sections) == len(parsed.pages):
        out = []
        for i, title in enumerate(parsed.page_sections):
            start = page_starts[i]
            end = page_starts[i + 1] if i + 1 < len(page_starts) else len(full_text)
            out.append((title or f"第 {i + 1} 节", start, end, 1, None))
        return out
    return _split_chapters(full_text)


def _join_pages(pages: list[Page]) -> tuple[str, list[int]]:
    """拼成全文，返回每页在全文中的起始偏移。"""
    buf: list[str] = []
    starts: list[int] = []
    cursor = 0
    for page in pages:
        starts.append(cursor)
        chunk = page.text + "\n"
        buf.append(chunk)
        cursor += len(chunk)
    return "".join(buf), starts


def _page_of(offset: int, page_starts: list[int]) -> int:
    import bisect

    return max(0, bisect.bisect_right(page_starts, offset) - 1)


# ---------------------------------------------------------------- 章节

def _split_chapters(text: str) -> list[tuple[str, int, int, int, str | None]]:
    """返回 [(title, start, end, level, parent_placeholder)]；识别不到就整本作为一章。

    真实教材里"1.1"既可能是小节，也可能是习题编号，还有一整片"习题区"。
    三条规则分别对付这三种噪声：
    1. 出现"习题/练习/思考题"后，到下一个一级标题之前，不再认小节；
    2. 编号必须和当前章号一致（第 3 章里的 1.1 多半是习题或跨章引用）；
    3. 标题形态判断（见 _looks_like_heading）。
    """
    lines = text.splitlines(keepends=True)
    marks: list[tuple[int, int, str]] = []
    offset = 0
    chapter_no: int | None = None
    in_exercise = False

    for line in lines:
        stripped = line.strip()
        this_offset = offset
        offset += len(line)

        if not (0 < len(stripped) <= 40):
            continue
        if EXERCISE_RE.match(stripped):
            in_exercise = True
            continue

        if FRONT_TITLE_RE.match(stripped):
            in_exercise = False
            marks.append((this_offset, 1, stripped))
            continue

        m1 = H1_RE.match(stripped)
        if m1:
            in_exercise = False
            chapter_no = _to_int(m1.group(1) or m1.group(2) or "")
            marks.append((this_offset, 1, stripped))
            continue

        if in_exercise:
            continue

        m2 = H2_NUM_RE.match(stripped)
        if m2:
            num = int(m2.group(1))
            if chapter_no is None or num == chapter_no:
                if _looks_like_heading(stripped):
                    marks.append((this_offset, 2, stripped))
            continue

        if H2_CN_RE.match(stripped) and _looks_like_heading(stripped):
            marks.append((this_offset, 2, stripped))

    if not marks:
        return [("全文", 0, len(text), 1, None)]

    # 第一个标题之前的内容（封面、版权声明等散落文字）单独成节，避免丢失
    if marks[0][0] > 0 and text[: marks[0][0]].strip():
        marks.insert(0, (0, 1, "卷首内容"))

    # 整本没有一级标题时，把二级提到一级，否则层级树是空的
    if not any(level == 1 for _, level, _ in marks):
        marks = [(off, 1, title) for off, _, title in marks]

    import bisect

    sections: list[tuple[str, int, int, int, str | None]] = []
    level1_index: dict[int, str] = {}

    # 一级：范围延伸到下一个一级标题，让"整章"包含它下面的所有小节
    for i, (off, level, title) in enumerate(marks):
        if level != 1:
            continue
        end = next((o for o, lv, _ in marks[i + 1 :] if lv == 1), len(text))
        sections.append((title, off, end, 1, None))
        level1_index[off] = f"__idx_{len(sections) - 1}"

    level1_offsets = sorted(level1_index)
    for i, (off, level, title) in enumerate(marks):
        if level != 2:
            continue
        end = marks[i + 1][0] if i + 1 < len(marks) else len(text)
        pos = bisect.bisect_right(level1_offsets, off) - 1
        parent = level1_index[level1_offsets[pos]] if pos >= 0 else None
        sections.append((title, off, end, 2, parent))

    sections.sort(key=lambda s: s[1])
    return sections


NUM_HEADING_RE = re.compile(r"^\s*(\d+(?:\.\d+){1,3})[\s、.．]+(\S.{0,40})$")
CN_HEADING_RE = re.compile(
    r"^\s*(第\s*[0-9一二三四五六七八九十百零〇]{1,3}\s*[章节篇]|[一二三四五六七八九十]{1,2}\s*[、.．]|（[一二三四五六七八九十]{1,2}）)\s*(\S.{0,40})?$"
)


def _heading_paths(body: str) -> list[tuple[int, list[str]]]:
    """扫描小标题行，返回 [(offset, 标题路径)]，路径按编号深度用栈维护。

    只做定位用：让每个片段知道自己属于原文哪一小节，便于模型理解结构、
    也便于人工核对"这段原文最后落在哪个知识点里"。
    """
    out: list[tuple[int, list[str]]] = []
    stack: list[tuple[int, str]] = []
    offset = 0
    in_exercise = False
    for line in body.splitlines(keepends=True):
        s = line.strip()

        # 进入习题区后不再识别标题：习题也是 "2.7 …" "2.9 …" 这种编号，
        # 会和小节编号混在一起
        if EXERCISE_RE.match(s):
            in_exercise = True
            stack = [(1, "习题")]
            out.append((offset, ["习题"]))
            offset += len(line)
            continue
        if in_exercise:
            offset += len(line)
            continue

        # 复用小节标题的形态判断：以句号问号结尾、或以"简述/计算"开头的都是题目
        if 0 < len(s) <= 50 and _looks_like_heading(s):
            level = 0
            m = NUM_HEADING_RE.match(s)
            if m:
                level = m.group(1).count(".") + 1      # 1.1 → 2 级，1.1.3.1 → 4 级
            else:
                m2 = CN_HEADING_RE.match(s)
                if m2:
                    level = 1 if "章" in (m2.group(1) or "") or "篇" in (m2.group(1) or "") else 2
            if level:
                while stack and stack[-1][0] >= level:
                    stack.pop()
                stack.append((level, s))
                out.append((offset, [t for _, t in stack]))
        offset += len(line)
    return out


def _insert_chunks(conn, book_id: str, chapter_id: str, body: str, base: int, page_starts: list[int], pages: list[Page]) -> None:
    """按**原文小节边界**切片，而不是按字数硬切。

    epub 转出的文本段落之间通常只有单个换行，没有空行。以前用 "\\n\\n" 切段落，
    整章会被当成一个段落，最后只能按 1800 字硬切——小节结构全丢，模型看到的
    是一块混着好几个小节的文字。这里改成"遇到标题行就开新块"。
    """
    paths = _heading_paths(body)
    heading_offsets = {off for off, _ in paths}

    def path_at(pos: int) -> list[str]:
        cur: list[str] = []
        for off, p in paths:
            if off <= pos:
                cur = p
            else:
                break
        return cur

    blocks: list[tuple[str, int]] = []      # (文本, 起点)
    buf: list[str] = []
    buf_start = 0
    buf_len = 0
    offset = 0

    for line in body.splitlines(keepends=True):
        at_heading = offset in heading_offsets
        if at_heading and buf:
            blocks.append(("".join(buf), buf_start))
            buf, buf_len = [], 0
        if not buf:
            buf_start = offset
        buf.append(line)
        buf_len += len(line)
        if buf_len >= MAX_CHUNK_CHARS:      # 单个小节太长，只能在内部再切
            blocks.append(("".join(buf), buf_start))
            buf, buf_len = [], 0
        offset += len(line)
    if buf:
        blocks.append(("".join(buf), buf_start))

    paragraph_no = 0
    for text, start in blocks:
        content = text.strip()
        if not content:
            continue
        paragraph_no += 1
        abs_start = base + start
        page_index = _page_of(abs_start, page_starts)
        label = pages[page_index].label if page_index < len(pages) else None
        db.insert(
            conn,
            "source_chunk",
            id=db.new_id("c"),
            book_id=book_id,
            chapter_id=chapter_id,
            page_index=page_index,
            page_label=label,
            paragraph_no=paragraph_no,
            heading_path=db.dumps(path_at(start)),
            char_start=abs_start,
            char_end=abs_start + len(content),
            content=content,
        )


def _hard_split(text: str, limit: int) -> list[str]:
    if len(text) <= limit:
        return [text]
    out, buf = [], ""
    for sentence in re.split(r"(?<=[。！？.!?])", text):
        if len(buf) + len(sentence) > limit and buf:
            out.append(buf)
            buf = ""
        buf += sentence
    if buf:
        out.append(buf)
    return out
