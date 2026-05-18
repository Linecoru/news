#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import tkinter as tk
from tkinter import ttk, scrolledtext, messagebox
import feedparser
import json
import os
import webbrowser
import threading
import html
import re
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, date

try:
    import anthropic
    ANTHROPIC_AVAILABLE = True
except ImportError:
    ANTHROPIC_AVAILABLE = False

# ── Constants ──────────────────────────────────────────────────────────────────

APP_TITLE   = "AI & CS 주간 보고서"
BASE_DIR    = os.path.dirname(os.path.abspath(__file__))
REPORTS_DIR = os.path.join(BASE_DIR, "reports")
INDEX_FILE  = os.path.join(BASE_DIR, "reports_index.json")

NEWS_SOURCES = [
    {"name": "TechCrunch AI",   "url": "https://techcrunch.com/category/artificial-intelligence/feed/"},
    {"name": "MIT Tech Review", "url": "https://www.technologyreview.com/feed/"},
    {"name": "The Verge AI",    "url": "https://www.theverge.com/ai-artificial-intelligence/rss/index.xml"},
    {"name": "VentureBeat AI",  "url": "https://venturebeat.com/category/ai/feed/"},
    {"name": "Ars Technica",    "url": "https://feeds.arstechnica.com/arstechnica/technology-lab"},
    {"name": "HackerNews",      "url": "https://hnrss.org/newest?q=AI+machine+learning&count=30"},
]

ARXIV_CATEGORIES = ["cs.AI", "cs.LG", "cs.CV", "cs.CL"]

# ── Helpers ────────────────────────────────────────────────────────────────────

def strip_tags(text: str) -> str:
    text = re.sub(r"<[^>]+>", "", text or "")
    return html.unescape(text).strip()

def load_json(path: str, default):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return default

def save_json(path: str, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def get_last_week_range():
    """지난 주 월~일 범위와 주차 ID 반환."""
    today = date.today()
    this_monday = today - timedelta(days=today.weekday())
    last_monday = this_monday - timedelta(weeks=1)
    last_sunday = last_monday + timedelta(days=6)
    iso = last_monday.isocalendar()
    week_id = f"{iso[0]}-W{iso[1]:02d}"
    return last_monday, last_sunday, week_id


def week_label(week_id: str, start: date, end: date) -> str:
    return f"{week_id}  ({start.strftime('%m/%d')}~{end.strftime('%m/%d')})"


# ── Data Fetching (runs in background threads) ─────────────────────────────────

def fetch_news(start: date, end: date) -> list:
    items = []
    for src in NEWS_SOURCES:
        try:
            feed = feedparser.parse(src["url"])
            for entry in feed.entries:
                pub = entry.get("published_parsed")
                if not pub:
                    continue
                pub_date = date(pub.tm_year, pub.tm_mon, pub.tm_mday)
                if not (start <= pub_date <= end):
                    continue
                summary = strip_tags(
                    getattr(entry, "summary", "") or
                    getattr(entry, "description", "")
                )
                items.append({
                    "title":   entry.get("title", "").strip(),
                    "url":     entry.get("link", ""),
                    "summary": summary[:500],
                    "date":    pub_date.isoformat(),
                    "source":  src["name"],
                })
        except Exception:
            pass
    return items


def fetch_papers(start: date, end: date) -> list:
    items = []
    seen_urls = set()
    # Fetch a bit wider (arXiv weekend submissions shift to Monday)
    fetch_start = start - timedelta(days=3)

    for cat in ARXIV_CATEGORIES:
        url = (
            "http://export.arxiv.org/api/query"
            f"?search_query=cat:{cat}"
            "&start=0&max_results=60"
            "&sortBy=submittedDate&sortOrder=descending"
        )
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "WeeklyReporter/1.0"})
            with urllib.request.urlopen(req, timeout=25) as r:
                data = r.read().decode("utf-8")

            ns   = {"a": "http://www.w3.org/2005/Atom"}
            root = ET.fromstring(data)

            for entry in root.findall("a:entry", ns):
                pub_str = (entry.findtext("a:published", "", ns) or "")[:10]
                try:
                    pub_date = date.fromisoformat(pub_str)
                except ValueError:
                    continue
                if not (fetch_start <= pub_date <= end):
                    continue

                title    = (entry.findtext("a:title",   "", ns) or "").strip().replace("\n", " ")
                abstract = (entry.findtext("a:summary", "", ns) or "").strip()

                link = ""
                for lnk in entry.findall("a:link", ns):
                    if lnk.get("type") == "text/html" or lnk.get("rel") == "alternate":
                        link = lnk.get("href", "")
                        break
                if not link:
                    id_el = entry.find("a:id", ns)
                    if id_el is not None:
                        link = id_el.text or ""

                if link in seen_urls:
                    continue
                seen_urls.add(link)

                authors = [
                    (a.findtext("a:name", "", ns) or "")
                    for a in entry.findall("a:author", ns)
                ]

                items.append({
                    "title":    title,
                    "url":      link,
                    "abstract": abstract[:600],
                    "date":     pub_str,
                    "category": cat,
                    "authors":  authors[:5],
                })
        except Exception:
            pass
    return items


def build_claude_prompt(news: list, papers: list, start: date, end: date) -> str:
    period = f"{start.strftime('%Y년 %m월 %d일')} ~ {end.strftime('%Y년 %m월 %d일')}"

    news_block = ""
    for i, n in enumerate(news[:80], 1):
        news_block += f"{i}. [{n['source']} | {n['date']}] {n['title']}\n"
        if n["summary"]:
            news_block += f"   {n['summary'][:250]}\n"
        news_block += f"   {n['url']}\n\n"
    if not news_block:
        news_block = "(수집된 뉴스 없음)\n"

    paper_block = ""
    for i, p in enumerate(papers[:50], 1):
        paper_block += f"{i}. [{p['category']} | {p['date']}] {p['title']}\n"
        authors_str = ", ".join(p["authors"][:3])
        if len(p["authors"]) > 3:
            authors_str += " 외"
        paper_block += f"   저자: {authors_str}\n"
        if p["abstract"]:
            paper_block += f"   {p['abstract'][:300]}\n"
        paper_block += f"   {p['url']}\n\n"
    if not paper_block:
        paper_block = "(수집된 논문 없음)\n"

    return f"""당신은 AI·컴퓨터공학 분야 전문 큐레이터입니다.
아래는 {period} 한 주간의 뉴스 및 arXiv 논문 목록입니다.

[뉴스]
{news_block}
[arXiv 논문]
{paper_block}

위 내용을 분석하여 아래 형식으로 한국어 주간 보고서를 작성해 주세요.

뉴스 선정 기준: 기술적 의미가 크고 신뢰할 수 있는 매체의 기사 3~5개.
논문 선정 기준: 연구 주제의 중요성, 저자·기관의 영향력, abstract의 기여도 기준으로 1편만.

────────────────────────────────────────────────────────
형식:

# AI & CS 주간 보고서
## {period}

---

## 📰 주요 뉴스

### 1. [뉴스 제목]
출처: [출처명]  |  날짜: [YYYY-MM-DD]
[핵심 내용 2~3문장. 왜 중요한지 포함.]
링크: [URL]

### 2. [뉴스 제목]
(동일 형식 반복, 총 3~5개)

---

## 📄 주목 논문

### [논문 제목]
카테고리: [arXiv 카테고리]  |  날짜: [YYYY-MM-DD]
저자: [저자 목록]
링크: [URL]

**선정 이유**
[이 논문을 선택한 이유 1~2문장]

**핵심 내용**
[Abstract 기반 한국어 요약 3~5줄]

**의의**
[AI·CS 분야에서 갖는 의미 1~2문장]

---

*생성일시: {datetime.now().strftime('%Y-%m-%d %H:%M')}*
────────────────────────────────────────────────────────"""


# ── Main Application ───────────────────────────────────────────────────────────

class WeeklyReportApp(tk.Tk):

    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("1100x720")
        self.minsize(820, 540)

        os.makedirs(REPORTS_DIR, exist_ok=True)
        self.index = load_json(INDEX_FILE, {})  # week_id → {label, filepath, created_at}
        self._url_tag_counter = 0

        self._setup_style()
        self._build_ui()
        self._refresh_list()

        if self.index:
            latest = sorted(self.index.keys(), reverse=True)[0]
            self._select_report(latest)

    # ── Style ──────────────────────────────────────────────────────────────────

    def _setup_style(self):
        self.C = {
            "bg":     "#1a1b26",
            "panel":  "#24283b",
            "border": "#3b4261",
            "accent": "#7aa2f7",
            "green":  "#9ece6a",
            "yellow": "#e0af68",
            "cyan":   "#7dcfff",
            "fg":     "#c0caf5",
            "sub":    "#565f89",
            "select": "#364a82",
            "red":    "#f7768e",
        }
        c = self.C
        self.configure(bg=c["bg"])

        s = ttk.Style(self)
        s.theme_use("clam")
        s.configure("TFrame",   background=c["bg"])
        s.configure("TLabel",   background=c["bg"], foreground=c["fg"], font=("Segoe UI", 10))
        s.configure("Vertical.TScrollbar", background=c["panel"], troughcolor=c["bg"],
                    arrowcolor=c["sub"], bordercolor=c["bg"])

    def _btn(self, parent, text, cmd, color=None, **kw):
        c = self.C
        bg = color or c["border"]
        b = tk.Button(parent, text=text, command=cmd,
                      bg=bg, fg=c["fg"], activebackground=bg,
                      activeforeground=c["fg"], relief="flat",
                      font=("Segoe UI", 9), padx=12, pady=5,
                      cursor="hand2", **kw)
        b.bind("<Enter>", lambda e: b.config(bg=self._lighten(bg)))
        b.bind("<Leave>", lambda e: b.config(bg=bg))
        return b

    @staticmethod
    def _lighten(h: str) -> str:
        return "#{:02x}{:02x}{:02x}".format(
            min(int(h[1:3], 16) + 22, 255),
            min(int(h[3:5], 16) + 22, 255),
            min(int(h[5:7], 16) + 22, 255),
        )

    # ── UI Build ───────────────────────────────────────────────────────────────

    def _build_ui(self):
        c = self.C

        # Header
        hdr = tk.Frame(self, bg=c["panel"], pady=10)
        hdr.pack(fill="x")
        tk.Label(hdr, text="  ◈  AI & CS 주간 보고서",
                 bg=c["panel"], fg=c["accent"],
                 font=("Segoe UI", 15, "bold")).pack(side="left")

        key_ok   = bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())
        dot_fg   = c["green"] if key_ok else c["red"]
        dot_text = "● API 연결됨" if key_ok else "● API 키 없음"
        tk.Label(hdr, text=dot_text, bg=c["panel"], fg=dot_fg,
                 font=("Segoe UI", 9)).pack(side="right", padx=(0, 6))
        self._btn(hdr, "API 키 설정 방법", self._show_api_help,
                  color=c["border"]).pack(side="right", padx=(0, 4))

        # Main split pane
        pane = tk.PanedWindow(self, orient="horizontal", bg=c["bg"],
                              sashwidth=5, sashrelief="flat")
        pane.pack(fill="both", expand=True, padx=0, pady=0)

        # ── Left: report list ──
        left = tk.Frame(pane, bg=c["panel"], width=220)
        pane.add(left, width=220)

        tk.Label(left, text="저장된 보고서", bg=c["panel"], fg=c["sub"],
                 font=("Segoe UI", 9, "bold")).pack(anchor="w", padx=12, pady=(12, 4))

        list_frame = tk.Frame(left, bg=c["panel"])
        list_frame.pack(fill="both", expand=True, padx=4)

        sb = ttk.Scrollbar(list_frame, orient="vertical")
        self.report_lb = tk.Listbox(
            list_frame, bg=c["panel"], fg=c["fg"],
            selectbackground=c["select"], selectforeground=c["fg"],
            font=("Segoe UI", 9), relief="flat", borderwidth=0,
            activestyle="none", yscrollcommand=sb.set,
        )
        sb.config(command=self.report_lb.yview)
        sb.pack(side="right", fill="y")
        self.report_lb.pack(fill="both", expand=True)
        self.report_lb.bind("<<ListboxSelect>>", self._on_list_select)

        btn_area = tk.Frame(left, bg=c["panel"], pady=10)
        btn_area.pack(fill="x")
        self.gen_btn = self._btn(
            btn_area, "지난 주 보고서 생성",
            self._start_generation, color=c["accent"],
        )
        self.gen_btn.pack(fill="x", padx=10)

        # ── Right: report viewer ──
        right = tk.Frame(pane, bg=c["bg"])
        pane.add(right)

        self.report_text = scrolledtext.ScrolledText(
            right, bg=c["bg"], fg=c["fg"],
            font=("Segoe UI", 10), relief="flat",
            padx=28, pady=20, wrap="word",
            state="disabled", insertbackground=c["fg"],
            spacing1=2, spacing3=4,
        )
        self._setup_text_tags()
        self.report_text.pack(fill="both", expand=True)

        # Status bar
        self.status_var = tk.StringVar(value="준비")
        sb_frame = tk.Frame(self, bg=c["panel"], pady=3)
        sb_frame.pack(fill="x", side="bottom")
        tk.Label(sb_frame, textvariable=self.status_var,
                 bg=c["panel"], fg=c["sub"],
                 font=("Segoe UI", 9)).pack(side="left", padx=10)

    def _setup_text_tags(self):
        c = self.C
        t = self.report_text
        t.tag_config("h1",   foreground=c["accent"], font=("Segoe UI", 16, "bold"), spacing1=8, spacing3=4)
        t.tag_config("h2",   foreground=c["cyan"],   font=("Segoe UI", 13, "bold"), spacing1=14, spacing3=2)
        t.tag_config("h3",   foreground=c["fg"],     font=("Segoe UI", 11, "bold"), spacing1=10, spacing3=2)
        t.tag_config("bold", foreground=c["yellow"], font=("Segoe UI", 10, "bold"))
        t.tag_config("sep",  foreground=c["border"], font=("Segoe UI", 8))
        t.tag_config("meta", foreground=c["sub"],    font=("Segoe UI", 9))
        t.tag_config("url",  foreground=c["accent"], font=("Segoe UI", 9), underline=True)
        t.tag_config("empty", foreground=c["sub"],   font=("Segoe UI", 11))

    # ── Report List ────────────────────────────────────────────────────────────

    def _refresh_list(self):
        self.report_lb.delete(0, "end")
        self._list_keys = sorted(self.index.keys(), reverse=True)
        for wid in self._list_keys:
            self.report_lb.insert("end", f"  {self.index[wid]['label']}")

    def _on_list_select(self, _event=None):
        sel = self.report_lb.curselection()
        if not sel:
            return
        week_id = self._list_keys[sel[0]]
        self._select_report(week_id)

    def _select_report(self, week_id: str):
        entry = self.index.get(week_id)
        if not entry:
            return
        filepath = entry["filepath"]
        if not os.path.exists(filepath):
            messagebox.showerror("오류", f"보고서 파일을 찾을 수 없습니다:\n{filepath}")
            return
        with open(filepath, "r", encoding="utf-8") as f:
            content = f.read()
        self._render_report(content)
        # Highlight in listbox
        if week_id in self._list_keys:
            idx = self._list_keys.index(week_id)
            self.report_lb.selection_clear(0, "end")
            self.report_lb.selection_set(idx)
            self.report_lb.see(idx)

    # ── Report Rendering ───────────────────────────────────────────────────────

    def _render_report(self, text: str):
        t = self.report_text
        t.config(state="normal")
        t.delete("1.0", "end")

        for line in text.splitlines():
            if line.startswith("# "):
                t.insert("end", line[2:] + "\n", "h1")
            elif line.startswith("## "):
                t.insert("end", line[3:] + "\n", "h2")
            elif line.startswith("### "):
                t.insert("end", line[4:] + "\n", "h3")
            elif re.match(r"^-{3,}$", line):
                t.insert("end", "─" * 72 + "\n", "sep")
            elif line.startswith("*") and line.endswith("*") and len(line) > 2:
                t.insert("end", line[1:-1] + "\n", "meta")
            else:
                self._insert_rich_line(t, line + "\n")

        t.config(state="disabled")
        t.yview_moveto(0)

    def _insert_rich_line(self, t, line: str):
        """Renders **bold** markers and clickable URLs within a line."""
        # Split on **bold** markers first
        segments = re.split(r"\*\*(.*?)\*\*", line)
        for idx, seg in enumerate(segments):
            is_bold = (idx % 2 == 1)
            if is_bold:
                t.insert("end", seg, "bold")
                continue
            # Within normal segments, detect URLs
            last = 0
            for m in re.finditer(r"https?://[^\s\]>\"']+", seg):
                if m.start() > last:
                    t.insert("end", seg[last:m.start()])
                url = m.group()
                tag = f"url_{self._url_tag_counter}"
                self._url_tag_counter += 1
                t.tag_config(tag, foreground=self.C["accent"],
                             font=("Segoe UI", 9), underline=True)
                t.tag_bind(tag, "<Button-1>",
                           lambda e, u=url: webbrowser.open(u))
                t.tag_bind(tag, "<Enter>",
                           lambda e: t.config(cursor="hand2"))
                t.tag_bind(tag, "<Leave>",
                           lambda e: t.config(cursor=""))
                t.insert("end", url, (tag, "url"))
                last = m.end()
            if last < len(seg):
                t.insert("end", seg[last:])

    def _show_empty_state(self):
        t = self.report_text
        t.config(state="normal")
        t.delete("1.0", "end")
        t.insert("end", "\n\n  아직 생성된 보고서가 없습니다.\n\n"
                        "  왼쪽의 '지난 주 보고서 생성' 버튼을 눌러 시작하세요.", "empty")
        t.config(state="disabled")

    # ── Generation ─────────────────────────────────────────────────────────────

    def _start_generation(self):
        if not ANTHROPIC_AVAILABLE:
            messagebox.showerror("오류", "anthropic 패키지가 없습니다.\n터미널: pip install anthropic")
            return

        api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
        if not api_key:
            self._show_api_help()
            return

        last_mon, last_sun, week_id = get_last_week_range()

        if week_id in self.index:
            messagebox.showinfo(
                "이미 생성됨",
                f"{self.index[week_id]['label']} 보고서가 이미 있습니다."
            )
            self._select_report(week_id)
            return

        self.gen_btn.config(state="disabled", text="생성 중…")
        self._set_status(f"{week_id} 보고서 생성 시작…")
        self._render_loading(week_id, last_mon, last_sun)

        threading.Thread(
            target=self._generation_worker,
            args=(last_mon, last_sun, week_id, api_key),
            daemon=True,
        ).start()

    def _render_loading(self, week_id: str, start: date, end: date):
        t = self.report_text
        t.config(state="normal")
        t.delete("1.0", "end")
        t.insert("end", f"\n  {week_id}  ({start.strftime('%m/%d')}~{end.strftime('%m/%d')}) 보고서 생성 중…\n\n", "h2")
        t.insert("end", "  1단계: 뉴스 RSS 수집 중…\n", "meta")
        t.insert("end", "  2단계: arXiv 논문 수집 중…\n", "meta")
        t.insert("end", "  3단계: Claude AI 분석 및 보고서 작성 중…\n", "meta")
        t.config(state="disabled")

    def _generation_worker(self, start: date, end: date, week_id: str, api_key: str):
        try:
            self.after(0, lambda: self._set_status("뉴스 RSS 수집 중…"))
            news = fetch_news(start, end)

            self.after(0, lambda: self._set_status("arXiv 논문 수집 중…"))
            papers = fetch_papers(start, end)

            self.after(0, lambda: self._set_status(
                f"Claude AI 분석 중… (뉴스 {len(news)}건, 논문 {len(papers)}건)"
            ))

            prompt = build_claude_prompt(news, papers, start, end)
            client = anthropic.Anthropic(api_key=api_key)
            message = client.messages.create(
                model="claude-sonnet-4-6",
                max_tokens=3000,
                messages=[{"role": "user", "content": prompt}],
            )
            report_text = message.content[0].text

            # Save to file
            filename = f"report_{week_id}.md"
            filepath = os.path.join(REPORTS_DIR, filename)
            with open(filepath, "w", encoding="utf-8") as f:
                f.write(report_text)

            label = week_label(week_id, start, end)
            self.index[week_id] = {
                "label":      label,
                "filepath":   filepath,
                "created_at": datetime.now().isoformat(),
            }
            save_json(INDEX_FILE, self.index)

            self.after(0, lambda: self._on_generation_done(week_id))

        except Exception as e:
            err = str(e)
            self.after(0, lambda: self._on_generation_error(err))

    def _on_generation_done(self, week_id: str):
        self.gen_btn.config(state="normal", text="지난 주 보고서 생성")
        self._set_status(f"{week_id} 보고서 생성 완료")
        self._refresh_list()
        self._select_report(week_id)

    def _on_generation_error(self, msg: str):
        self.gen_btn.config(state="normal", text="지난 주 보고서 생성")
        self._set_status(f"생성 실패: {msg}")
        messagebox.showerror("오류", f"보고서 생성 실패:\n{msg}")

    # ── API Key Help ───────────────────────────────────────────────────────────

    def _show_api_help(self):
        c = self.C
        win = tk.Toplevel(self)
        win.title("API 키 설정 방법")
        win.geometry("560x390")
        win.configure(bg=c["bg"])
        win.resizable(False, False)
        win.grab_set()

        tk.Label(win, text="Anthropic API 키 설정 방법",
                 bg=c["bg"], fg=c["accent"],
                 font=("Segoe UI", 13, "bold")).pack(pady=(18, 4))
        tk.Label(win,
                 text="API 키는 파일에 저장하지 않고 환경변수로만 사용합니다.\n"
                      "아래 방법 중 하나로 설정 후 앱을 재시작하세요.",
                 bg=c["bg"], fg=c["fg"], font=("Segoe UI", 10),
                 justify="center").pack(pady=(0, 12))

        for label, code in [
            ("방법 1 — PowerShell (현재 세션만)",
             '$env:ANTHROPIC_API_KEY = "sk-ant-..."'),
            ("방법 2 — setx (영구 적용, 터미널 재시작 필요)",
             'setx ANTHROPIC_API_KEY "sk-ant-..."'),
        ]:
            tk.Label(win, text=label, bg=c["bg"], fg=c["sub"],
                     font=("Segoe UI", 9, "bold")).pack(anchor="w", padx=22, pady=(6, 1))
            f = tk.Frame(win, bg=c["panel"], padx=10, pady=6)
            f.pack(fill="x", padx=22)
            tk.Label(f, text=code, bg=c["panel"], fg=c["green"],
                     font=("Courier New", 10)).pack(anchor="w")

        tk.Label(win,
                 text="방법 3 — 시작 메뉴 → '환경 변수' 검색 → 시스템 환경 변수 편집\n"
                      "→ 환경 변수 → 새로 만들기 → 이름: ANTHROPIC_API_KEY",
                 bg=c["bg"], fg=c["sub"], font=("Segoe UI", 9),
                 justify="left").pack(anchor="w", padx=22, pady=(8, 0))

        tk.Label(win, text="API 키 발급: https://console.anthropic.com",
                 bg=c["bg"], fg=c["accent"],
                 font=("Segoe UI", 9)).pack(pady=(10, 0))

        self._btn(win, "닫기", win.destroy).pack(pady=12)

    # ── Util ───────────────────────────────────────────────────────────────────

    def _set_status(self, msg: str):
        self.status_var.set(msg)


# ── Entry point ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    app = WeeklyReportApp()
    if not app.index:
        app._show_empty_state()
    app.mainloop()
