#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
build_schedule.py - розклад + заміни ВХПТУ №5 (м. Вінниця) -> JSON для KWGT.

Читає:
  https://vhptu5.vn.ua/rozklad-zanyat/   (основний розклад, таблиці по групах)
  https://vhptu5.vn.ua/zaminy/           (заміни)
Пише в OUT_DIR:
  w1.json ... w7.json   (по одному файлу на день тижня, 1 = Пн ... 7 = Нд)
  current.json          (актуальний день просто зараз з урахуванням часу і замін)
  meta.json

Запуск:
  GROUP=9 OUT_DIR=data python build_schedule.py
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup, NavigableString

URL_SCHEDULE = "https://vhptu5.vn.ua/rozklad-zanyat/"
URL_SUBST = "https://vhptu5.vn.ua/zaminy/"
TZ = ZoneInfo("Europe/Kyiv")

BELLS = {
    1: ("08:30", "09:15"),
    2: ("09:25", "10:10"),
    3: ("10:20", "11:05"),
    4: ("11:15", "12:00"),
    5: ("12:20", "13:05"),
    6: ("13:15", "14:00"),
    7: ("14:10", "14:55"),
    8: ("15:05", "15:50"),
}
DAY_NAMES = {1: "Пн", 2: "Вт", 3: "Ср", 4: "Чт", 5: "Пт", 6: "Сб", 7: "Нд"}
MARK = {"ok": "", "replaced": "🔄", "swap": "🔀", "cancelled": "❌", "added": "➕"}


class ParseError(RuntimeError):
    pass


def norm(s) -> str:
    s = (s or "").replace("\xa0", " ").replace("\u200b", "")
    return re.sub(r"[ \t]+", " ", s).strip()


def norm_teacher(t: str) -> str:
    """Нормалізує ПІБ викладача для порівняння: 'Дремлюга С.О.' -> 'дремлюга с о'."""
    t = norm(t).lower().replace("’", "'").replace("`", "'")
    t = re.sub(r"[.,;:]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def to_min(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def fetch(url: str) -> str:
    last = None
    for attempt in range(3):
        try:
            r = requests.get(
                url,
                timeout=25,
                headers={"User-Agent": "Mozilla/5.0 (Linux; Android 16) AppleWebKit/537.36"},
            )
            r.raise_for_status()
            return r.content.decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"cannot fetch {url}: {last}")


def cell_lines(el) -> list[str]:
    for br in el.find_all("br"):
        br.replace_with("\n")
    for blk in el.find_all(["p", "div", "li", "tr", "h1", "h2", "h3", "h4"]):
        blk.append("\n")
    txt = el.get_text("")
    return [x for x in (norm(line) for line in txt.split("\n")) if x]


GROUP_WORD = r"(?:груп\w*|групп\w*|гр\b\.?)"
RE_NUM_GROUP = re.compile(r"(\d{1,3})\s*[-–]?\s*(?:а|я|ая|ій|ї|й)?\s*" + GROUP_WORD, re.I)
RE_GROUP_NUM = re.compile(GROUP_WORD + r"\s*(?:№|N|#)?\s*(\d{1,3})", re.I)


def group_numbers(text: str) -> set[int]:
    t = norm(text)
    nums = {int(m.group(1)) for m in RE_NUM_GROUP.finditer(t)}
    nums |= {int(m.group(1)) for m in RE_GROUP_NUM.finditer(t)}
    return nums


def parse_group_arg(s: str) -> int:
    m = re.search(r"\d+", s or "")
    if not m:
        raise SystemExit(f"GROUP must contain a number, got {s!r}")
    return int(m.group())


def weekday_from_header(text: str):
    t = norm(text).lower().replace("’", "'")
    if "понед" in t or "понеді" in t:
        return 1
    if "вівтор" in t or "вторн" in t:
        return 2
    if "серед" in t or "среда" in t:
        return 3
    if "четвер" in t:
        return 4
    if "ятн" in t:
        return 5
    if "субот" in t or "субб" in t:
        return 6
    return None


def table_group_numbers(table) -> set[int]:
    for el in table.previous_elements:
        if not isinstance(el, NavigableString):
            continue
        if el.parent is not None and el.parent.name in ("script", "style"):
            continue
        if el.find_parent("table") is not None:
            continue
        s = norm(str(el))
        if not s:
            continue
        nums = group_numbers(s) if len(s) <= 50 else set()
        if nums:
            return nums
    return set()


def table_own_heading(table) -> set[int]:
    cap = table.find("caption")
    if cap and len(norm(cap.get_text(" "))) <= 50:
        n = group_numbers(cap.get_text(" "))
        if n:
            return n
    tr = table.find("tr")
    if tr:
        cells = [norm(c.get_text(" ")) for c in tr.find_all(["td", "th"])]
        cells = [c for c in cells if c]
        if 0 < len(cells) <= 2 and len(cells[0]) <= 50:
            return group_numbers(cells[0])
    return set()


def room_clean(r: str) -> str:
    r = norm(r).replace("\\", "/").strip(" /")
    if not r:
        return ""
    low = r.lower()
    if low in ("с/з", "спортзал", "зал"):
        return "спортзал"
    if low in ("м", "майстерня", "майст"):
        return "майстерня"
    return r


def room_disp(r: str) -> str:
    if not r:
        return ""
    low = r.lower()
    if low in ("спортзал", "майстерня") or low.startswith(("каб", "ауд")):
        return r
    return f"каб. {r}" if r[0].isdigit() else r


def extract_room_from_text(text: str) -> tuple[str, str]:
    t = norm(text)
    if not t:
        return "", ""

    patterns = [
        r"[\s,;(-]*(?:каб\.?|ауд\.?|к\.?)\s*([0-9]{1,4}[а-яіїєa-z/-]*)\)?$",
        r"[\s,;(-]*(спортзал|с/з|майстерня)\)?$",
        r"\s+/\s*([0-9]{1,4}[а-яіїєa-z/-]*)$",
    ]
    for pat in patterns:
        m = re.search(pat, t, flags=re.I)
        if m:
            rm = room_clean(m.group(1))
            cleaned = norm(t[: m.start()]).rstrip(" ,;-(")
            if rm and cleaned:
                return cleaned, rm
    return t, ""


def expand_row_cells(tr, active_rowspans: dict[int, tuple[object, int]]) -> list[tuple[int, object]]:
    raw_cells = tr.find_all(["td", "th"])
    result: list[tuple[int, object]] = []
    raw_idx = 0
    col_idx = 0

    while raw_idx < len(raw_cells) or col_idx in active_rowspans:
        if col_idx in active_rowspans:
            el, rem = active_rowspans[col_idx]
            result.append((col_idx, el))
            if rem - 1 <= 0:
                del active_rowspans[col_idx]
            else:
                active_rowspans[col_idx] = (el, rem - 1)
            col_idx += 1
            continue

        if raw_idx >= len(raw_cells):
            break

        el = raw_cells[raw_idx]
        raw_idx += 1
        colspan = max(1, int(el.get("colspan") or 1))
        rowspan = max(1, int(el.get("rowspan") or 1))

        for k in range(colspan):
            c_i = col_idx + k
            result.append((c_i, el))
            if rowspan > 1:
                active_rowspans[c_i] = (el, rowspan - 1)
        col_idx += colspan

    return result


def parse_table(table) -> dict[int, list[dict]]:
    rows = table.find_all("tr")
    colmap: dict[int, int] = {}
    room_colmap: dict[int, int] = {}
    header_idx = None

    active_hdr_spans: dict[int, tuple[object, int]] = {}
    for i, tr in enumerate(rows):
        expanded = expand_row_cells(tr, active_hdr_spans)
        tmp: dict[int, int] = {}
        for ci, c in expanded:
            d = weekday_from_header(c.get_text(" "))
            if d and d not in tmp:
                tmp[d] = ci
        if len(tmp) >= 2:
            colmap, header_idx = tmp, i
            cell_by_col = dict(expanded)
            for d, ci in colmap.items():
                if ci + 1 in cell_by_col:
                    nxt_txt = norm(cell_by_col[ci + 1].get_text(" ")).lower()
                    if "каб" in nxt_txt or "ауд" in nxt_txt or nxt_txt == "№":
                        room_colmap[d] = ci + 1
            break

    if header_idx is None:
        raise ParseError("weekday header row not found in group table")

    has_room_subcol = bool(room_colmap)
    if not has_room_subcol and header_idx + 1 < len(rows):
        sub_spans: dict[int, tuple[object, int]] = {}
        sub_expanded = dict(expand_row_cells(rows[header_idx + 1], sub_spans))
        if any(
            "каб" in norm(c.get_text(" ")).lower() or "ауд" in norm(c.get_text(" ")).lower()
            for c in sub_expanded.values()
        ):
            has_room_subcol = True
            for d, ci in colmap.items():
                if ci + 1 in sub_expanded:
                    room_colmap[d] = ci + 1

    data_start = header_idx + (2 if (not room_colmap and has_room_subcol) else 1)
    days: dict[int, list[dict]] = {d: [] for d in range(1, 7)}
    active_data_spans: dict[int, tuple[object, int]] = {}

    for tr in rows[data_start:]:
        expanded = expand_row_cells(tr, active_data_spans)
        if not expanded:
            continue
        cell_by_col = dict(expanded)
        first_cell = cell_by_col.get(0)
        if first_cell is None:
            continue
        m = re.search(r"\d+", first_cell.get_text(" "))
        if not m:
            continue
        n = int(m.group())

        for d, ci in colmap.items():
            cell = cell_by_col.get(ci)
            if cell is None:
                continue
            lines = [x for x in cell_lines(cell) if x not in {".", "-", "—", "–"}]
            if not lines:
                continue

            room = ""
            r_ci = room_colmap.get(d, ci + 1 if has_room_subcol else -1)
            r_cell = cell_by_col.get(r_ci) if r_ci >= 0 else None
            if r_cell is not None:
                room = room_clean(r_cell.get_text(" "))
            else:
                m_room = re.search(r"(?:каб\.?|ауд\.?)\s*([0-9А-ЯІЇЄа-яіїє/-]+)$", lines[-1], re.I)
                if m_room and len(lines) >= 2:
                    room = room_clean(m_room.group(1))
                    lines[-1] = norm(
                        re.sub(r"(?:каб\.?|ауд\.?)\s*[0-9А-ЯІЇЄа-яіїє/-]+$", "", lines[-1], flags=re.I)
                    )
                    lines = [x for x in lines if x]

            subject = lines[0]
            teacher = " ".join(lines[1:]) if len(lines) > 1 else ""
            if not room:
                teacher, room = extract_room_from_text(teacher)
            if not room:
                subject, room = extract_room_from_text(subject)

            days[d].append({"n": n, "subject": subject, "teacher": teacher, "room": room})
    return days


def build_teacher_index(schedule: dict, all_days: list[dict[int, list[dict]]]) -> dict[str, dict]:
    index: dict[str, dict] = {}

    def ensure(t_norm: str) -> dict:
        if t_norm not in index:
            index[t_norm] = {
                "subjects": [],
                "rooms": [],
                "by_lesson_n": {},
                "room_by_lesson_n": {},
            }
        return index[t_norm]

    for _, items in schedule["days"].items():
        for it in items:
            tn = norm_teacher(it.get("teacher", ""))
            subj = norm(it.get("subject", ""))
            rm = room_clean(it.get("room", ""))
            if not tn:
                continue
            rec = ensure(tn)
            if subj and subj not in rec["subjects"]:
                rec["subjects"].append(subj)
            if subj:
                rec["by_lesson_n"].setdefault(it["n"], subj)
            if rm and rm not in rec["rooms"]:
                rec["rooms"].append(rm)
            if rm:
                rec["room_by_lesson_n"].setdefault(it["n"], rm)

    for dmap in all_days:
        for _, items in dmap.items():
            for it in items:
                tn = norm_teacher(it.get("teacher", ""))
                subj = norm(it.get("subject", ""))
                rm = room_clean(it.get("room", ""))
                if not tn:
                    continue
                rec = ensure(tn)
                if subj and subj not in rec["subjects"]:
                    rec["subjects"].append(subj)
                if rm and rm not in rec["rooms"]:
                    rec["rooms"].append(rm)

    return index


def resolve_subject_for_teacher(
    teacher_raw: str,
    lesson_n: int,
    current_subject: str,
    current_teacher: str,
    teacher_index: dict[str, dict],
) -> str:
    tn = norm_teacher(teacher_raw)
    cur_tn = norm_teacher(current_teacher)
    rec = teacher_index.get(tn)

    if tn and tn == cur_tn and current_subject and current_subject != "Урок за заміною":
        return current_subject

    if rec and rec["subjects"]:
        if len(rec["subjects"]) == 1:
            return rec["subjects"][0]
        if lesson_n in rec["by_lesson_n"]:
            return rec["by_lesson_n"][lesson_n]
        if current_subject in rec["subjects"]:
            return current_subject
        return rec["subjects"][0]

    if current_subject and current_subject != "Урок за заміною":
        return current_subject

    return "Урок за заміною"


def resolve_room_for_sub(
    explicit_room: str,
    teacher_raw: str,
    lesson_n: int,
    current_room: str,
    teacher_index: dict[str, dict],
) -> tuple[str, bool]:
    if explicit_room:
        return room_clean(explicit_room), False

    tn = norm_teacher(teacher_raw)
    rec = teacher_index.get(tn)
    if rec:
        if lesson_n in rec["room_by_lesson_n"]:
            return rec["room_by_lesson_n"][lesson_n], True
        if rec["rooms"]:
            return rec["rooms"][0], True

    if current_room:
        return room_clean(current_room), True

    return "", False


RE_DATE = re.compile(r"(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?")


def find_date(text: str, today: date):
    m = RE_DATE.search(text or "")
    if not m:
        return None
    d, mo, y = int(m.group(1)), int(m.group(2)), m.group(3)
    if y:
        y = int(y)
        y += 2000 if y < 100 else 0
    else:
        y = today.year
    try:
        dt = date(y, mo, d)
    except ValueError:
        return None
    if not m.group(3) and (dt - today).days < -180:
        dt = date(y + 1, mo, d)
    return dt


def page_title(soup) -> str:
    h1 = soup.find("h1")
    if h1 and norm(h1.get_text(" ")):
        return norm(h1.get_text(" "))
    return norm(soup.title.get_text(" ")) if soup.title else ""


def parse_schedule(html: str, group: int) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    found = []
    target = None
    all_parsed_days: list[dict[int, list[dict]]] = []

    for table in soup.find_all("table"):
        nums = table_own_heading(table) | table_group_numbers(table)
        found.append(sorted(nums))
        try:
            parsed = parse_table(table)
            all_parsed_days.append(parsed)
        except ParseError:
            parsed = None
        if group in nums and target is None and parsed is not None:
            target = parsed

    if target is None:
        raise ParseError(f"group {group} not found; headings seen: {found}")

    group_sched = {"title": page_title(soup), "days": target}
    group_sched["teacher_index"] = build_teacher_index(group_sched, all_parsed_days)
    return group_sched


LESSONS = r"\d{1,2}(?:\s*(?:[,;]|[-–—])\s*\d{1,2})*"
RE_SUB = [
    re.compile(
        r"^\s*(?P<g>\d{1,3})\s*[-–]?\s*(?:а|я|ая)?\s*гр\b\.?\s*[-–—:]?\s*"
        r"(?P<l>" + LESSONS + r")\s*[-–—:]?\s*(?P<t>\S.*)$",
        re.I,
    ),
    re.compile(
        r"^\s*гр\b\.?\s*№?\s*(?P<g>\d{1,3})\s*[-–—:]?\s*"
        r"(?P<l>" + LESSONS + r")\s*[-–—:]?\s*(?P<t>\S.*)$",
        re.I,
    ),
]
RE_CANCEL = re.compile(r"відмін|скасов|не\s+буд|немає|відсутн|зняв|зняті", re.I)
RE_INFO = re.compile(r"дистанц|очно|навчання|під час|тривог|майстерн|укритт", re.I)


def expand_lessons(s: str) -> list[int]:
    out: list[int] = []
    for part in re.split(r"[,;]", s):
        part = part.strip()
        m = re.fullmatch(r"(\d{1,2})\s*[-–—]\s*(\d{1,2})", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            out += list(range(min(a, b), max(a, b) + 1))
        elif part.isdigit():
            out.append(int(part))
    return out


def parse_header(line: str):
    low = line.lower()
    if low.startswith("перестанов"):
        return {"kind": "swap", "absent": "", "reason": ""}
    if "розклад" in low and "груп" in low:
        return {"kind": "sched", "absent": "", "reason": ""}
    no_paren = re.sub(r"\([^)]*\)", "", line)
    if re.search(r"\d", no_paren) or len(line) > 70:
        return None
    reason = " ".join(re.findall(r"\(([^)]*)\)", line)).strip()
    absent = no_paren.strip(" :–-")
    if not absent:
        return None
    return {"kind": "replace", "absent": absent, "reason": reason}


def numbers_in_clause(clause: str) -> set[int]:
    nums: set[int] = set()
    for seg in re.findall(r"№\s*(\d+(?:\s*[/,]\s*\d+)*)", clause):
        nums |= {int(x) for x in re.split(r"[/,\s]+", seg) if x.isdigit()}
    return nums


def parse_substitutions(html: str, group: int, today: date) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    title = page_title(soup)
    root = soup.find("main") or soup.find("article") or soup.body or soup
    root_text = norm(root.get_text(" "))
    sub_date = find_date(title, today) or find_date(root_text[:400], today)

    blocks = [cell_lines(n) for n in soup.find_all(["td", "th"])]
    res = {"date": sub_date, "title": title, "subs": [], "mode": None, "notes": []}

    def run(blocks_list) -> int:
        recognized = 0
        for lines in blocks_list:
            hdr = {"kind": "replace", "absent": "", "reason": ""}
            for line in lines:
                m = None
                for rx in RE_SUB:
                    m = rx.match(line)
                    if m:
                        break
                if m:
                    recognized += 1
                    if int(m.group("g")) == group:
                        raw_tail = norm(m.group("t"))
                        is_cancel = bool(RE_CANCEL.search(raw_tail))
                        teacher_clean, room_found = (
                            (raw_tail, "") if is_cancel else extract_room_from_text(raw_tail)
                        )
                        res["subs"].append(
                            {
                                "lessons": expand_lessons(m.group("l")),
                                "teacher": teacher_clean,
                                "room": room_found,
                                "absent": hdr["absent"],
                                "reason": hdr["reason"],
                                "kind": hdr["kind"],
                                "cancel": is_cancel,
                                "raw": line,
                            }
                        )
                    continue
                if RE_INFO.search(line) or line.lower().startswith("груп"):
                    recognized += 1
                    for clause in re.split(r";", line):
                        if group not in numbers_in_clause(clause):
                            continue
                        low = clause.lower()
                        if "дистанц" in low and "теор" in low:
                            res["mode"] = "remote"
                        elif "очно" in low and "теор" in low:
                            res["mode"] = "onsite"
                        elif "виробнич" in low and "очно" in low:
                            res["notes"].append("виробниче навчання очно")
                        else:
                            res["notes"].append(norm(clause).strip(" .;"))
                    continue
                h = parse_header(line)
                if h:
                    hdr = h
        return recognized

    if run(blocks) == 0:
        run([cell_lines(root)])
    return res


def apply_subst_to_day(d: date, subst: dict | None) -> bool:
    if not subst:
        return False
    if subst.get("date") is not None:
        return subst["date"] == d
    return d.isoweekday() <= 6


def format_room_badge(room: str, approx: bool = False) -> str:
    disp = room_disp(room)
    if not disp:
        return ""
    return f"~{disp}" if approx else disp


def build_day(d: date, schedule: dict, subst: dict | None):
    dow = d.isoweekday()
    lessons = [dict(x) for x in schedule["days"].get(dow, [])] if dow <= 6 else []
    t_index = schedule.get("teacher_index", {})

    for l in lessons:
        l.update(status="ok", old_teacher="", note="", room_approx=False)

    mode, notes = None, []
    if apply_subst_to_day(d, subst):
        mode, notes = subst["mode"], list(subst["notes"])
        by_n = {l["n"]: l for l in lessons}
        for s in subst["subs"]:
            for n in s["lessons"]:
                l = by_n.get(n)
                if s["cancel"]:
                    if l:
                        l["status"], l["note"] = "cancelled", s["teacher"]
                    continue

                prev_teacher = l["teacher"] if l else ""
                prev_subject = l["subject"] if l else ""
                prev_room = l["room"] if l else ""
                new_teacher = s["teacher"]
                new_subject = resolve_subject_for_teacher(
                    teacher_raw=new_teacher,
                    lesson_n=n,
                    current_subject=prev_subject,
                    current_teacher=prev_teacher,
                    teacher_index=t_index,
                )
                new_room, room_approx = resolve_room_for_sub(
                    explicit_room=s.get("room", ""),
                    teacher_raw=new_teacher,
                    lesson_n=n,
                    current_room=prev_room,
                    teacher_index=t_index,
                )

                if l is None:
                    l = {
                        "n": n,
                        "subject": new_subject,
                        "teacher": new_teacher,
                        "room": new_room,
                        "room_approx": room_approx,
                        "status": "added",
                        "old_teacher": "",
                        "note": s["reason"],
                    }
                    lessons.append(l)
                    by_n[n] = l
                else:
                    l["old_teacher"] = prev_teacher
                    l["subject"] = new_subject
                    l["teacher"] = new_teacher
                    l["room"] = new_room
                    l["room_approx"] = room_approx
                    l["status"] = "swap" if s["kind"] == "swap" else "replaced"
                    l["note"] = s["reason"]

    lessons = [l for l in lessons if l["n"] in BELLS]
    lessons.sort(key=lambda x: x["n"])
    for l in lessons:
        l["start"], l["end"] = BELLS[l["n"]]
        l["room_text"] = format_room_badge(l.get("room", ""), bool(l.get("room_approx")))
        l["line"] = line_text(l)
        l["card"] = card_text(l)
    return lessons, mode, notes


def line_text(l: dict) -> str:
    s = (MARK[l["status"]] + " ") if MARK[l["status"]] else ""
    s += f'{l["n"]}  {l["start"]}  {l["subject"]}'
    if l.get("room_text"):
        s += f'  [{l["room_text"]}]'
    if l.get("teacher"):
        if l["status"] in ("replaced", "swap", "added"):
            s += f' → {l["teacher"]}'
        elif l["status"] != "cancelled":
            s += f' · {l["teacher"]}'
    if l["status"] == "cancelled":
        s += " (ВІДМІНЕНО)"
    return s


def card_text(l: dict) -> str:
    loc = f'📍 {l["room_text"]} · ' if l.get("room_text") else ""
    out = [
        f'{l["n"]} урок · {l["subject"]}',
        f'{loc}{l["start"]}–{l["end"]}'.strip(),
    ]
    st = l["status"]
    if st == "ok":
        if l["teacher"]:
            out.append(l["teacher"])
    elif st in ("replaced", "swap", "added"):
        word = "ПЕРЕСТАНОВКА" if st == "swap" else "ЗАМІНА"
        extra = f' (замість {l["old_teacher"]})' if l["old_teacher"] else ""
        out.append(f'{MARK[st]} {word}: {l["teacher"]}{extra}')
    elif st == "cancelled":
        out.append("❌ ВІДМІНЕНО")
    return "\n".join(out)


def lookup_table(lessons: list[dict]) -> str:
    active = [
        (i, to_min(l["start"]), to_min(l["end"]))
        for i, l in enumerate(lessons)
        if l["status"] != "cancelled"
    ]
    vals = []
    for m in range(1440):
        v = 0
        for i, s, e in active:
            if e > m:
                v = i + 11 if s <= m else i + 1
                break
        vals.append(str(v))
    return ",".join(vals)


def day_end_min(lessons: list[dict]) -> int:
    ends = [to_min(l["end"]) for l in lessons if l["status"] != "cancelled"]
    return max(ends) if ends else 0


def find_next_study_day(from_date: date, schedule: dict, subst: dict | None) -> date:
    for offset in range(1, 15):
        cand = from_date + timedelta(days=offset)
        if cand.isoweekday() <= 6:
            ls, _, _ = build_day(cand, schedule, subst)
            if any(x["status"] != "cancelled" for x in ls):
                return cand
    return from_date + timedelta(days=1)


def day_json(d: date, schedule: dict, subst: dict | None, group: int) -> dict:
    lessons, mode, notes = build_day(d, schedule, subst)
    dow = d.isoweekday()
    cnt = lambda st: sum(1 for l in lessons if l["status"] == st)  # noqa: E731
    badge = []
    if mode == "remote":
        badge.append("🏠 дистанційно")
    elif mode == "onsite":
        badge.append("🏫 очно")
    if cnt("replaced") + cnt("added"):
        badge.append(f'🔄 заміни: {cnt("replaced") + cnt("added")}')
    if cnt("swap"):
        badge.append(f'🔀 перестановки: {cnt("swap")}')
    if cnt("cancelled"):
        badge.append(f'❌ відмін: {cnt("cancelled")}')
    nxt = find_next_study_day(d, schedule, subst)
    active_lessons = [l for l in lessons if l["status"] != "cancelled"]
    return {
        "v": 1,
        "group": group,
        "date": d.isoformat(),
        "dn": int(d.strftime("%Y%m%d")),
        "dow": dow,
        "label": f"{DAY_NAMES[dow]} {d:%d.%m}",
        "badge": " · ".join(badge),
        "info": "; ".join(notes),
        "mode": mode or "",
        "has_lessons": bool(active_lessons),
        "first": active_lessons[0]["start"] if active_lessons else "",
        "first_card": active_lessons[0]["card"] if active_lessons else "Уроків немає",
        "end_min": day_end_min(lessons),
        "next_dow": nxt.isoweekday(),
        "next_date": nxt.isoformat(),
        "empty": "Занять немає" if not lessons else "Усі уроки скасовано",
        "list": "\n".join(l["line"] for l in lessons) if lessons else "Занять немає",
        "lookup": lookup_table(lessons),
        "lessons": [
            {k: l[k] for k in ("n", "start", "end", "subject", "teacher", "room",
                               "room_text", "status", "old_teacher", "line", "card")}
            for l in lessons
        ],
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--group", default=os.environ.get("GROUP", "9"))
    ap.add_argument("--out", default=os.environ.get("OUT_DIR", "data"))
    ap.add_argument("--schedule-file")
    ap.add_argument("--subst-file")
    ap.add_argument("--now", help="ISO datetime in Europe/Kyiv, for tests")
    a = ap.parse_args()

    group = parse_group_arg(a.group)
    now = datetime.fromisoformat(a.now).replace(tzinfo=TZ) if a.now else datetime.now(TZ)
    today = now.date()
    minutes = now.hour * 60 + now.minute

    try:
        sched_html = open(a.schedule_file, encoding="utf-8").read() if a.schedule_file else fetch(URL_SCHEDULE)
        schedule = parse_schedule(sched_html, group)
    except (ParseError, RuntimeError) as e:
        print(f"FATAL (schedule): {e}", file=sys.stderr)
        return 2

    subst, subst_ok = None, False
    try:
        subst_html = open(a.subst_file, encoding="utf-8").read() if a.subst_file else fetch(URL_SUBST)
        subst = parse_substitutions(subst_html, group, today)
        subst_ok = True
    except Exception as e:  # noqa: BLE001
        print(f"WARNING (substitutions skipped): {e}", file=sys.stderr)

    t_lessons, _, _ = build_day(today, schedule, subst)
    t_end = day_end_min(t_lessons)
    active_today = today.isoweekday() <= 6 and t_end > 0 and minutes < t_end
    current_day = today if active_today else find_next_study_day(today, schedule, subst)

    os.makedirs(a.out, exist_ok=True)
    files = {}
    monday = today - timedelta(days=today.isoweekday() - 1)
    for dow in range(1, 8):
        d = monday + timedelta(days=dow - 1)
        files[f"w{dow}.json"] = day_json(d, schedule, subst, group)

    cur_obj = day_json(current_day, schedule, subst, group)
    cur_obj["is_tomorrow_or_next"] = current_day != today
    cur_obj["now_min"] = minutes
    files["current.json"] = cur_obj

    files["meta.json"] = {
        "group": group,
        "schedule_title": schedule["title"],
        "subst_title": subst["title"] if subst else "",
        "subst_date": subst["date"].isoformat() if subst and subst["date"] else "",
        "subst_ok": subst_ok,
        "generated": now.isoformat(),
        "current_date": current_day.isoformat(),
    }

    for name, obj in files.items():
        with open(os.path.join(a.out, name), "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))

    print(f"group={group} current_day={current_day} subst_date={files['meta.json']['subst_date']}")
    for dow in range(1, 7):
        w = files[f"w{dow}.json"]
        print(f"  w{dow} {w['date']} {w['label']} lessons={len(w['lessons'])} end_min={w['end_min']} {w['badge']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
