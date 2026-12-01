#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把工位打卡插件里的学习记录、感想、周末小变化导出/追加到一份 Word。

设计要点：
- 原话优先：用户在对话框里发的原文（state.json 里 days[key].raws）整段照抄，
  不做任何提炼、不改措辞、不改分段。只有找不到原话的旧日子才退回整理过的短条目。
- 只追加，不重建（mode=append）：已存在的段落一律不动，所以用户在 Word 里
  改过的措辞不会被覆盖；同一天新记的内容插到当天小节末尾。
- mode=rebuild：按数据重新生成整份文件（首次建档、或数据结构变了用）。
- 记录与感想如果正文完全相同，感想那边不重复渲染（用户说「俩都同步记了」）。

用法：
  python docx-export.py --data-dir DIR --out FILE [--year 2026] [--mode append]
数据来源：DIR/state.json、DIR/weekend-changes.json
"""

import argparse
import json
import os
import re
import shutil
import sys
from datetime import datetime

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Pt, RGBColor

WEEKDAYS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
WEEKEND_TYPES = ["家务", "作息", "关系", "心态", "其他"]


def norm(text):
    return re.sub(r"\s+", " ", str(text or "")).strip()


def load_json(path, fallback):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return fallback


def day_blocks(state, year):
    """返回按日期升序的 [(dateKey, raws, entries, thoughts, checkinTs)]。

    有原话（raws）的日子只出原话；原话里通常已经把记录和感想都写全了，
    再叠一份提炼条目会重复，而且用户明确说「不要你自己提炼总结的话」。
    没有原话的旧日子才退回短条目，保证历史不至于空着。
    """
    days = state.get("days") or {}
    out = []
    for key in sorted(days):
        if not str(key).startswith(year):
            continue
        day = days.get(key) or {}
        raws = [r for r in (day.get("raws") or []) if norm(r.get("text"))]
        # 同一段原话重复提交只留一份
        uniq_raws = []
        seen_r = set()
        for r in raws:
            n = norm(r.get("text"))
            if n in seen_r:
                continue
            seen_r.add(n)
            uniq_raws.append(r)

        entries = [e for e in (day.get("entries") or []) if norm(e.get("text"))]
        thoughts = [t for t in (day.get("thoughts") or []) if norm(t.get("text"))]
        # 同一天：感想与记录正文相同的，感想不再重复显示
        seen = {norm(e.get("text")) for e in entries}
        uniq_thoughts = []
        seen_t = set()
        for t in thoughts:
            n = norm(t.get("text"))
            if n in seen or n in seen_t:
                continue
            seen_t.add(n)
            uniq_thoughts.append(t)
        # 记录内部去重
        uniq_entries = []
        seen_e = set()
        for e in entries:
            n = norm(e.get("text"))
            if n in seen_e:
                continue
            seen_e.add(n)
            uniq_entries.append(e)
        if not uniq_raws and not uniq_entries and not uniq_thoughts:
            continue
        out.append((str(key), uniq_raws, uniq_entries, uniq_thoughts, day.get("checkinTs")))
    return out


def weekend_blocks(weekend, year):
    """返回按周日日期升序的 [(wid, raws, per_type, summary, summary_raw)]。

    跟每日一样：有原话（raws[wid]）就只出原话，不再叠一遍提炼条目；
    只有老数据没有原话时才退回按五类分组的短条目，保证周末卡不至于空着。
    """
    items = weekend.get("items") or []
    summaries = weekend.get("summaries") or {}
    summary_raws = weekend.get("summaryRaws") or {}
    raw_map = weekend.get("raws") or {}
    groups = {}
    for it in items:
        wid = str(it.get("weekendId") or "")
        if not wid or not wid.startswith(year):
            continue
        groups.setdefault(wid, []).append(it)
    for wid in list(summaries) + list(raw_map):
        if str(wid).startswith(year):
            groups.setdefault(str(wid), [])
    out = []
    for wid in sorted(groups):
        per_type = {t: [] for t in WEEKEND_TYPES}
        for it in sorted(groups[wid], key=lambda x: x.get("createdAt") or 0):
            t = it.get("type") if it.get("type") in WEEKEND_TYPES else "其他"
            text = norm(it.get("text"))
            if text:
                per_type[t].append(text)
        raws = []
        seen_raw = set()
        for r in raw_map.get(wid) or []:
            txt = str((r or {}).get("text") or "").strip()
            n = norm(txt)
            if not n or n in seen_raw:
                continue
            seen_raw.add(n)
            raws.append(txt)
        out.append((wid, raws, per_type, norm(summaries.get(wid)), norm(summary_raws.get(wid))))
    return out


def parse_key(key):
    return datetime.strptime(key, "%Y-%m-%d")


def day_heading(key, checkin_ts):
    d = parse_key(key)
    tail = ""
    if isinstance(checkin_ts, (int, float)) and checkin_ts:
        try:
            tail = " · 到 " + datetime.fromtimestamp(checkin_ts / 1000).strftime("%H:%M")
        except Exception:
            tail = ""
    return f"{d.month}月{d.day}日 {WEEKDAYS[d.weekday()]}{tail}"


def weekend_heading(wid):
    sun = parse_key(wid)
    sat = datetime.fromordinal(sun.toordinal() - 1)
    return f"周末小变化 · {sat.month:02d}-{sat.day:02d} ~ {sun.month:02d}-{sun.day:02d}"


def month_heading(key):
    d = parse_key(key)
    return f"{d.year}年{d.month}月"


def style_or_none(doc, name):
    try:
        doc.styles[name]
        return name
    except KeyError:
        return None


def add_quote(doc_or_anchor, text, doc, before=None):
    style = style_or_none(doc, "Quote")
    if before is not None:
        p = before.insert_paragraph_before(text)
    else:
        p = doc.add_paragraph(text)
    if style:
        try:
            p.style = style
        except Exception:
            pass
    else:
        p.paragraph_format.left_indent = Pt(18)
        for r in p.runs:
            r.italic = True
    return p


def add_bullet(doc_or_anchor, text, doc, before=None):
    style = style_or_none(doc, "List Bullet")
    if before is not None:
        p = before.insert_paragraph_before(text)
    else:
        p = doc.add_paragraph(text)
    if style:
        try:
            p.style = style
        except Exception:
            pass
    return p


def add_heading(doc_or_anchor, text, level, doc, before=None):
    if before is not None:
        p = before.insert_paragraph_before(text, style=f"Heading {level}")
    else:
        p = doc.add_heading(text, level=level)
    return p


def add_label(doc_or_anchor, text, doc, before=None):
    if before is not None:
        p = before.insert_paragraph_before(text)
    else:
        p = doc.add_paragraph(text)
    for r in p.runs:
        r.bold = True
    return p


def add_month(doc_or_anchor, text, doc, before=None):
    return add_heading(doc_or_anchor, text, 1, doc, before)


def add_raw_para(doc_or_anchor, text, doc, before=None):
    """原话段落：不加项目符号、不改字，只给一点点缩进方便和标题区分。

    换行原样保留（python-docx 会把 \\n 转成软换行），所以用户怎么分段，
    Word 里就怎么分段。
    """
    if before is not None:
        p = before.insert_paragraph_before(text)
    else:
        p = doc.add_paragraph(text)
    p.paragraph_format.left_indent = Pt(12)
    p.paragraph_format.space_after = Pt(4)
    return p


def render_day(doc, key, raws, entries, thoughts, checkin_ts, before=None):
    add_heading(doc, day_heading(key, checkin_ts), 2, doc, before)
    if raws:
        # 有原话就只出原话：用户要的是他自己写的那段，不是提炼后的条目
        for r in raws:
            add_raw_para(doc, str(r.get("text") or "").strip(), doc, before)
        return
    if entries:
        add_label(doc, "学习记录", doc, before)
        for e in entries:
            add_bullet(doc, norm(e.get("text")), doc, before)
    if thoughts:
        add_label(doc, "感想", doc, before)
        for t in thoughts:
            add_quote(doc, norm(t.get("text")), doc, before)


def render_weekend(doc, wid, raws, per_type, summary, summary_raw, ideas, before=None):
    add_heading(doc, weekend_heading(wid), 2, doc, before)
    if raws:
        # 有原话就只出原话：整段照抄，不再按五类拆成提炼条目
        for text in raws:
            add_raw_para(doc, text, doc, before)
        if ideas:
            add_label(doc, "尚在草稿箱（待并入下个周末）", doc, before)
            for idea in ideas:
                add_bullet(doc, f"{idea.get('type') or '其他'}：{norm(idea.get('raw') or idea.get('text'))}", doc, before)
        return
    if summary or summary_raw:
        add_label(doc, "总评", doc, before)
        add_quote(doc, summary_raw or summary, doc, before)
    for t in WEEKEND_TYPES:
        if per_type.get(t):
            add_label(doc, t, doc, before)
            for text in per_type[t]:
                add_bullet(doc, text, doc, before)
    if ideas:
        add_label(doc, "尚在草稿箱（待并入下个周末）", doc, before)
        for idea in ideas:
            add_bullet(doc, f"{idea.get('type') or '其他'}：{norm(idea.get('raw') or idea.get('text'))}", doc, before)


def section_map(doc):
    """返回 [(heading_text, start_idx, level)]，按文档顺序。"""
    out = []
    for i, p in enumerate(doc.paragraphs):
        name = (p.style.name or "") if p.style is not None else ""
        m = re.match(r"Heading (\d)", name)
        if m:
            out.append((p.text.strip(), i, int(m.group(1))))
    return out


def find_anchor(doc, end_idx):
    """end_idx 之后第一个标题的 paragraph，用作插入锚点；没有就 None。"""
    paras = doc.paragraphs
    for i in range(end_idx + 1, len(paras)):
        p = paras[i]
        name = (p.style.name or "") if p.style is not None else ""
        if re.match(r"Heading \d", name):
            return p
    return None


def para_index(doc, anchor):
    """按底层 XML 元素找下标：跨两次 doc.paragraphs 取到的包装对象不是同一个实例。"""
    if anchor is None:
        return len(doc.paragraphs)
    target = anchor._p
    for i, p in enumerate(doc.paragraphs):
        if p._p is target:
            return i
    return len(doc.paragraphs)


def existing_texts(doc, start_idx, end_idx):
    texts = set()
    for i in range(start_idx + 1, end_idx):
        t = norm(doc.paragraphs[i].text)
        if t and t not in ("学习记录", "感想", "总评", "尚在草稿箱（待并入下个周末）"):
            texts.add(t)
    return texts


def has_label(doc, start_idx, end_idx, text):
    for i in range(start_idx + 1, end_idx):
        if doc.paragraphs[i].text.strip() == text:
            return True
    return False


def find_label(doc, start_idx, end_idx, text):
    for i in range(start_idx + 1, end_idx):
        if doc.paragraphs[i].text.strip() == text:
            return doc.paragraphs[i]
    return None


def parse_day_heading(text):
    m = re.match(r"(\d{1,2})月(\d{1,2})日 周", text)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)))


def parse_weekend_heading(text):
    m = re.match(r"周末小变化 · (\d{2})-(\d{2}) ~ (\d{2})-(\d{2})", text)
    if not m:
        return None
    return (int(m.group(3)), int(m.group(4)))  # 以周日 (月, 日) 标识


def ensure_title(doc, year):
    if doc.paragraphs and doc.paragraphs[0].text.strip():
        return doc.paragraphs[0]
    p = doc.add_paragraph()
    run = p.add_run(f"学习记录与感想 {year}")
    run.bold = True
    run.font.size = Pt(20)
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    return p


def rotate_backup(path, keep=5):
    if not os.path.exists(path):
        return
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    shutil.copy2(path, f"{path}.{ts}.bak")
    baks = sorted(
        [f for f in os.listdir(os.path.dirname(path)) if f.startswith(os.path.basename(path) + ".") and f.endswith(".bak")]
    )
    for old in baks[:-keep]:
        try:
            os.remove(os.path.join(os.path.dirname(path), old))
        except Exception:
            pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--year", default=str(datetime.now().year))
    ap.add_argument("--mode", default="append", choices=["append", "rebuild"])
    args = ap.parse_args()

    year = str(args.year)
    state = load_json(os.path.join(args.data_dir, "state.json"), {})
    weekend = load_json(os.path.join(args.data_dir, "weekend-changes.json"), {})

    days = day_blocks(state, year)
    weekends = weekend_blocks(weekend, year)
    ideas = [i for i in (weekend.get("ideas") or []) if norm(i.get("text"))]

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)

    if args.mode == "rebuild" or not os.path.exists(args.out):
        doc = Document()
        ensure_title(doc, year)
        cursor = None  # 当前月
        # 合并时间线：日 和 周末按锚点日期排序
        timeline = []
        for d in days:
            timeline.append((d[0], "day", d))
        for w in weekends:
            timeline.append((w[0], "weekend", w))
        timeline.sort(key=lambda x: x[0])
        for anchor, kind, payload in timeline:
            mk = month_heading(anchor)
            if mk != cursor:
                add_month(doc, mk, doc)
                cursor = mk
            if kind == "day":
                key, raws, entries, thoughts, ts = payload
                render_day(doc, key, raws, entries, thoughts, ts)
            else:
                wid, raws, per_type, summary, summary_raw = payload
                # 草稿箱灵感只在最新那个周末块下面展示
                is_last = wid == weekends[-1][0]
                render_weekend(doc, wid, raws, per_type, summary, summary_raw, ideas if is_last else [])
        try:
            doc.core_properties.title = f"学习记录与感想 {year}"
        except Exception:
            pass
        doc.save(args.out)
        print(f"rebuilt: {args.out}")
        return 0

    # ---- append ----
    doc = Document(args.out)
    rotate_backup(args.out)
    sections = section_map(doc)
    day_index = {}
    weekend_index = {}
    for heading, start, level in sections:
        if level == 2:
            key = parse_day_heading(heading)
            if key:
                day_index.setdefault(key, start)
            wkey = parse_weekend_heading(heading)
            if wkey:
                weekend_index.setdefault(wkey, start)

    changed = False
    # 追加新一天 / 当天新条目
    for key, raws, entries, thoughts, ts in days:
        dt = parse_key(key)
        anchor_key = (dt.month, dt.day)
        if anchor_key in day_index:
            start = day_index[anchor_key]
            anchor = find_anchor(doc, start)
            end = para_index(doc, anchor)
            have = existing_texts(doc, start, end)
            if raws:
                # 原话优先：没贴过就整段追加；整理过的短条目一律不再往这天写
                new_r = [r for r in raws if norm(r.get("text")) not in have]
                if new_r:
                    for r in new_r:
                        add_raw_para(doc, str(r.get("text") or "").strip(), doc, anchor)
                    changed = True
                continue
            new_e = [e for e in entries if norm(e.get("text")) not in have]
            new_t = [t for t in thoughts if norm(t.get("text")) not in have]
            if new_e or new_t:
                # 记录要留在「感想」上面：新条目插在「感想」标签之前，缺标签才补
                present = {doc.paragraphs[i].text.strip() for i in range(start + 1, end)}
                thought_label = find_label(doc, start, end, "感想")
                entry_anchor = thought_label if thought_label is not None else anchor
                if new_e:
                    if "学习记录" not in present:
                        add_label(doc, "学习记录", doc, entry_anchor)
                        present.add("学习记录")
                    for e in new_e:
                        add_bullet(doc, norm(e.get("text")), doc, entry_anchor)
                if new_t:
                    if thought_label is None:
                        add_label(doc, "感想", doc, anchor)
                    for t in new_t:
                        add_quote(doc, norm(t.get("text")), doc, anchor)
                changed = True
        else:
            # 新的一天，按时间顺序追加到文末
            mk = month_heading(key)
            heads = [h for h, _, lvl in sections if lvl == 1 and h == mk]
            if not heads:
                add_month(doc, mk, doc)
            render_day(doc, key, raws, entries, thoughts, ts)
            changed = True

    # 周末块：已存在的补条目，新的追加到末尾
    for wid, raws, per_type, summary, summary_raw in weekends:
        wkey = parse_weekend_heading(weekend_heading(wid))
        if wkey in weekend_index:
            start = weekend_index[wkey]
            anchor = find_anchor(doc, start)
            end = para_index(doc, anchor)
            have = existing_texts(doc, start, end)
            if raws:
                # 原话优先：没贴过就整段追加；提炼条目一律不再往这张卡写
                new_r = [t for t in raws if norm(t) not in have]
                if new_r:
                    for text in new_r:
                        add_raw_para(doc, text, doc, anchor)
                    changed = True
                continue
            added = []
            for t in WEEKEND_TYPES:
                for text in per_type.get(t, []):
                    if text not in have:
                        added.append((t, text))
            plain_summary = summary_raw or summary
            if plain_summary and plain_summary not in have:
                added.insert(0, ("总评", plain_summary))
            if added:
                present = {doc.paragraphs[i].text.strip() for i in range(start + 1, end)}
                items = [(label, text) for label, text in added if label != "总评"]
                summaries = [text for label, text in added if label == "总评"]
                for label, text in items:
                    if label not in present:
                        add_label(doc, label, doc, anchor)
                        present.add(label)
                    add_bullet(doc, text, doc, anchor)
                for text in summaries:
                    before = doc.paragraphs[start + 1] if start + 1 < len(doc.paragraphs) else None
                    add_quote(doc, text, doc, before)
                changed = True
        else:
            is_last = wid == weekends[-1][0]
            render_weekend(doc, wid, raws, per_type, summary, summary_raw, ideas if is_last else [])
            changed = True

    if changed:
        doc.save(args.out)
        print(f"appended: {args.out}")
    else:
        print(f"up-to-date: {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
