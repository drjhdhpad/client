"""ChatHub — клиент v2.2 (три панели, ЛС, истории)
Запуск:      python main.py
Зависимости: pip install pillow   (без неё картинки придут как файлы)

Истории работают с новым server.py (со старым сервером всё остальное работает как раньше).
"""
import io
import json
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from datetime import datetime
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog
from tkinter import font as tkfont

try:
    from PIL import Image, ImageTk
    HAS_PIL = True
except ImportError:
    HAS_PIL = False
try:
    from PIL import ImageGrab
except Exception:
    ImageGrab = None

APP = "ChatHub"
DEFAULT_HOST = "127.0.0.1"
PORT = 5000
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
RECEIVED_DIR = os.path.join(BASE_DIR, "received")
CONFIG_PATH = os.path.join(BASE_DIR, "chathub_config.json")
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp")
MAX_MEDIA_MB = 50
MAX_PACKET = 64 * 1024 * 1024        # защита от битого заголовка
GROUP_WINDOW = 120                   # сек: подряд идущие сообщения склеиваются
MAX_MSG_LEN = 4000
PAYLOAD_TYPES = ("media", "story", "story_post")   # пакеты с бинарным хвостом
STORY_TTL = 24 * 3600
STORY_MAX_MB = 10
# Ctrl+C/V/X/A/Z на русской раскладке: Tk не узнаёт эти клавиши, ловим по коду клавиши
CTRL_KEYCODES = ({86: "<<Paste>>", 67: "<<Copy>>", 88: "<<Cut>>", 65: "<<SelectAll>>", 90: "<<Undo>>"}
                 if sys.platform.startswith("win") else
                 {55: "<<Paste>>", 54: "<<Copy>>", 53: "<<Cut>>", 38: "<<SelectAll>>", 52: "<<Undo>>"})
URL_RE = re.compile(r"https?://[^\s<>\"']+")

C = {
    "bg": "#1e1e2e", "panel": "#181825", "card": "#2a2a3c", "hover": "#363650",
    "input": "#2a2a3c", "fg": "#e0e0e0", "muted": "#9399b2",
    "accent": "#7aa2f7", "accent_h": "#5a82d7",
    "me": "#7aa2f7", "them": "#a6e3a1", "dm": "#cba6f7", "dm_h": "#b48ee6",
    "warn": "#f9e2af", "err": "#f38ba8", "err_h": "#e0708f", "ok": "#a6e3a1",
    "link": "#89dceb", "mention": "#45475a",
}
AVATAR_COLORS = ["#7aa2f7", "#a6e3a1", "#f9e2af", "#fab387",
                 "#f5c2e7", "#94e2d5", "#cba6f7", "#f38ba8"]
EMOJIS = ("😀 😂 🤣 😊 😍 😘 😎 🤔 😅 😭 😡 🥳 👍 👎 👏 🙏 "
          "💪 🔥 ❤️ 💔 ✨ 🎉 💯 ✅ ❌ 👀 🤝 😴 🤯 🍕 ☕ 🚀").split()


# ====================== протокол (как в v1) ======================
def encode_frame(obj, payload=b""):
    data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    return len(data).to_bytes(4, "big") + data + payload


def recv_exact(s, n):
    buf = bytearray()
    while len(buf) < n:
        c = s.recv(min(65536, n - len(buf)))
        if not c:
            return None
        buf += c
    return bytes(buf)


def read_packet(s):
    h = recv_exact(s, 4)
    if h is None:
        return None
    size = int.from_bytes(h, "big")
    if size > MAX_PACKET:
        raise ValueError("слишком большой пакет")
    raw = recv_exact(s, size)
    if raw is None:
        return None
    ev = json.loads(raw.decode("utf-8"))
    if ev.get("type") in PAYLOAD_TYPES:
        n = int(ev.get("size", 0))
        if n < 0 or n > MAX_PACKET:
            raise ValueError("неверный размер вложения")
        p = recv_exact(s, n) if n else b""
        if p is None:
            return None
        ev["_payload"] = p
    return ev


class Net:
    """Сокет + отдельные потоки чтения и записи. GUI никогда не блокируется."""

    def __init__(self, q):
        self.q = q
        self.sock = None
        self.outq = None
        self.alive = False

    def connect(self, host, port):
        self.close()
        s = socket.create_connection((host, port), timeout=8)
        s.settimeout(None)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        except OSError:
            pass
        self.sock, self.alive = s, True

    def start(self, name):
        self.outq = queue.Queue()
        threading.Thread(target=self._writer, args=(self.sock, self.outq), daemon=True).start()
        threading.Thread(target=self._reader, args=(self.sock,), daemon=True).start()
        self.send({"type": "join", "username": name})

    def send(self, obj, payload=b""):
        if not self.alive or self.outq is None:
            return False
        self.outq.put(encode_frame(obj, payload))
        return True

    def _writer(self, s, q):
        while True:
            data = q.get()
            if data is None:
                return
            try:
                s.sendall(data)
            except OSError:
                return

    def _reader(self, s):
        try:
            while True:
                ev = read_packet(s)
                if ev is None:
                    break
                self.q.put(("ev", ev))
        except Exception:
            pass
        if s is self.sock:
            self.alive = False
            self.q.put(("disconnected", None))

    def close(self):
        s, self.sock, self.alive = self.sock, None, False
        if self.outq is not None:
            self.outq.put(None)
            self.outq = None
        if s:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            s.close()


# ====================== утилиты ======================
def open_path(p):
    try:
        if sys.platform.startswith("win"):
            os.startfile(p)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", p])
        else:
            subprocess.Popen(["xdg-open", p])
    except Exception as e:
        messagebox.showerror("Открыть", str(e))


def human_size(n):
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if n < 1024 or unit == "ГБ":
            return f"{n:.0f} {unit}" if unit == "Б" else f"{n:.1f} {unit}"
        n /= 1024


def safe_filename(fn):
    base = os.path.basename(str(fn or "")).strip() or "file"
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", base)[:120]


def unique_path(folder, fn):
    os.makedirs(folder, exist_ok=True)
    name, ext = os.path.splitext(fn)
    path, i = os.path.join(folder, fn), 1
    while os.path.exists(path):
        path = os.path.join(folder, f"{name} ({i}){ext}")
        i += 1
    return path


def fmt_ts(v=None):
    try:
        if isinstance(v, (int, float)):
            return datetime.fromtimestamp(v / 1000 if v > 1e12 else v).strftime("%H:%M")
        if isinstance(v, str) and v:
            return datetime.fromisoformat(v).strftime("%H:%M")
    except (ValueError, OSError, OverflowError):
        return str(v)[:16]
    return datetime.now().strftime("%H:%M")


def time_ago(t):
    try:
        d = max(0, time.time() - float(t))
    except (TypeError, ValueError):
        return ""
    if d < 60:
        return "только что"
    if d < 3600:
        return f"{int(d // 60)} мин назад"
    return f"{int(d // 3600)} ч назад"


def parse_host(raw):
    if raw.count(":") == 1:
        h, p = raw.rsplit(":", 1)
        try:
            p = int(p)
        except ValueError:
            return h, None
        return h.strip(), p if 0 < p < 65536 else None
    return raw, PORT


def color_for(s):
    return AVATAR_COLORS[sum(map(ord, str(s))) % len(AVATAR_COLORS)]


def initial(s):
    s = str(s).strip()
    return s[0].upper() if s else "?"


def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


# ====================== виджеты ======================
class FlatButton(tk.Label):
    """Кнопка на Label: одинаково выглядит на Windows/macOS/Linux, с hover."""

    def __init__(self, parent, text, command, font, bg=None, fg=None,
                 hover=None, padx=12, pady=6, **kw):
        bg = bg or C["card"]
        super().__init__(parent, text=text, bg=bg, fg=fg or C["fg"], font=font,
                         padx=padx, pady=pady, cursor="hand2", **kw)
        self._bg, self._hover, self._cmd = bg, hover or C["hover"], command
        self.bind("<Enter>", lambda e: self.config(bg=self._hover))
        self.bind("<Leave>", lambda e: self.config(bg=self._bg))
        self.bind("<ButtonRelease-1>", self._click)

    def _click(self, e):
        if 0 <= e.x <= self.winfo_width() and 0 <= e.y <= self.winfo_height() and self._cmd:
            self._cmd()


class ScrollFrame(tk.Frame):
    def __init__(self, parent, bg):
        super().__init__(parent, bg=bg)
        self.cv = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0)
        sb = tk.Scrollbar(self, command=self.cv.yview)
        self.cv.configure(yscrollcommand=sb.set)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        self.cv.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.inner = tk.Frame(self.cv, bg=bg)
        win = self.cv.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>",
                        lambda e: self.cv.configure(scrollregion=self.cv.bbox("all")))
        self.cv.bind("<Configure>", lambda e: self.cv.itemconfigure(win, width=e.width))

    def clear(self, reset=False):
        for w in self.inner.winfo_children():
            w.destroy()
        if reset:
            self.cv.yview_moveto(0)


class MessageInput(tk.Frame):
    """Многострочный ввод: Enter — отправить, Shift+Enter — новая строка."""

    def __init__(self, parent, app, on_send, placeholder="Сообщение…", max_lines=6):
        super().__init__(parent, bg=C["input"])
        self.t = tk.Text(self, height=1, wrap=tk.WORD, bg=C["input"], fg=C["fg"],
                         insertbackground=C["fg"], font=app.F["text"], relief=tk.FLAT,
                         bd=0, padx=10, pady=8, highlightthickness=0, undo=True)
        self.t.pack(fill=tk.BOTH, expand=True)
        self.on_send, self.max_lines, self.placeholder = on_send, max_lines, placeholder
        self._ph = False
        self.t.bind("<Return>", self._enter)
        self.t.bind("<KP_Enter>", self._enter)
        self.t.bind("<Shift-Return>", lambda e: None)
        self.t.bind("<KeyRelease>", lambda e: self._resize())
        self.t.bind("<FocusIn>", self._ph_off)
        self.t.bind("<FocusOut>", self._ph_on)
        self.t.bind("<Button-3>", self._ctx)
        if sys.platform == "darwin":
            self.t.bind("<Button-2>", self._ctx)
        self._ph_on()

    def _ctx(self, e):
        self.t.focus_set()
        self._ph_off()
        m = tk.Menu(self, tearoff=0, bg=C["card"], fg=C["fg"],
                    activebackground=C["accent"], activeforeground=C["bg"], bd=0)
        for label, ev in (("Вырезать", "<<Cut>>"), ("Копировать", "<<Copy>>"),
                          ("Вставить", "<<Paste>>")):
            m.add_command(label=label, command=lambda v=ev: (self.t.event_generate(v),
                                                               self.after(10, self._resize)))
        m.add_separator()
        m.add_command(label="Выделить всё", command=lambda: self.t.tag_add("sel", "1.0", "end-1c"))
        m.tk_popup(e.x_root, e.y_root)

    def _ph_on(self, _=None):
        if not self.t.get("1.0", "end-1c"):
            self._ph = True
            self.t.insert("1.0", self.placeholder)
            self.t.config(fg=C["muted"])

    def _ph_off(self, _=None):
        if self._ph:
            self._ph = False
            self.t.delete("1.0", tk.END)
            self.t.config(fg=C["fg"])

    def set_placeholder(self, text):
        self.placeholder = text
        if self._ph:
            self.t.delete("1.0", tk.END)
            self.t.insert("1.0", text)

    def get(self):
        return "" if self._ph else self.t.get("1.0", "end-1c")

    def clear(self):
        self._ph_off()
        self.t.delete("1.0", tk.END)
        self._resize()

    def insert(self, s):
        self._ph_off()
        self.t.insert(tk.INSERT, s)
        self.t.focus_set()
        self._resize()

    def focus(self):
        self.t.focus_set()

    def _enter(self, _):
        self.on_send()
        return "break"

    def _resize(self):
        try:
            n = self.t.count("1.0", "end", "displaylines")
        except tk.TclError:
            n = None
        if isinstance(n, tuple):
            n = n[0]
        n = max(1, min(self.max_lines, n or 1))
        if int(self.t.cget("height")) != n:
            self.t.config(height=n)


class ChatLog(tk.Frame):
    """Лента: группировка, время, ссылки, упоминания, картинки, файлы,
    умная автопрокрутка (не дёргает, если вы читаете историю)."""

    def __init__(self, parent, app):
        super().__init__(parent, bg=C["input"])
        F = app.F
        t = self.text = tk.Text(self, bg=C["input"], fg=C["fg"], font=F["text"],
                                wrap=tk.WORD, state=tk.DISABLED, relief=tk.FLAT, bd=0,
                                padx=14, pady=10, highlightthickness=0, cursor="arrow",
                                spacing1=1, spacing3=1, selectbackground=C["hover"])
        sb = tk.Scrollbar(self, command=t.yview)
        t.configure(yscrollcommand=sb.set)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        t.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        t.tag_config("name_me", foreground=C["me"], font=F["bold"])
        t.tag_config("name_them", foreground=C["them"], font=F["bold"])
        t.tag_config("time", foreground=C["muted"], font=F["small"])
        t.tag_config("body", foreground=C["fg"])
        t.tag_config("mention", background=C["mention"])
        t.tag_config("sys", foreground=C["muted"], font=F["small_i"], justify="center")
        t.tag_config("err", foreground=C["err"], font=F["bold"], justify="center")
        t.tag_config("file", foreground=C["warn"], underline=True)
        t.tag_config("link", foreground=C["link"], underline=True)
        for tg in ("link", "file"):
            t.tag_bind(tg, "<Enter>", lambda e: t.config(cursor="hand2"))
            t.tag_bind(tg, "<Leave>", lambda e: t.config(cursor="arrow"))
        t.bind("<Button-3>", self._ctx)
        if sys.platform == "darwin":
            t.bind("<Button-2>", self._ctx)
        self._last, self._n, self.images = (None, 0), 0, []

    def _uniq(self, p):
        self._n += 1
        return f"{p}{self._n}"

    def _begin(self):
        stick = self.text.yview()[1] >= 0.999
        self.text.config(state=tk.NORMAL)
        return stick

    def _end(self, stick):
        self.text.config(state=tk.DISABLED)
        if stick:
            self.text.see(tk.END)

    def _sep(self):
        if self.text.index("end-1c") != "1.0":
            self.text.insert(tk.END, "\n")

    def _header(self, who, mine, ts):
        now = time.time()
        if self._last[0] == (who, mine) and now - self._last[1] < GROUP_WINDOW:
            self._last = (self._last[0], now)
            return
        self._last = ((who, mine), now)
        self._sep()
        self.text.insert(tk.END, who, "name_me" if mine else "name_them")
        self.text.insert(tk.END, f"  {ts or fmt_ts()}\n", "time")

    def _rich(self, s, extra=()):
        t, pos = self.text, 0
        for m in URL_RE.finditer(s):
            if m.start() > pos:
                t.insert(tk.END, s[pos:m.start()], ("body",) + extra)
            url, tag = m.group(0), self._uniq("u")
            t.insert(tk.END, url, ("body", "link", tag) + extra)
            t.tag_bind(tag, "<Button-1>", lambda e, u=url: webbrowser.open(u))
            pos = m.end()
        t.insert(tk.END, s[pos:], ("body",) + extra)

    def _clickable(self, start, tag, path):
        self.text.tag_add(tag, start, "end-1c")
        if path:
            self.text.tag_bind(tag, "<Button-1>", lambda e, p=path: open_path(p))

    def message(self, who, text, mine=False, ts=None, mention=False):
        stick = self._begin() or mine
        self._header(who, mine, ts)
        self._rich(text, ("mention",) if mention else ())
        self.text.insert(tk.END, "\n")
        self._end(stick)

    def system(self, text, kind="sys"):
        stick = self._begin()
        self._last = (None, 0)
        self._sep()
        self.text.insert(tk.END, text + "\n", kind)
        self._end(stick)

    def image(self, who, mine, photo, fn, path, ts=None):
        stick = self._begin() or mine
        self._header(who, mine, ts)
        tag = self._uniq("f")
        start = self.text.index("end-1c")
        self.text.insert(tk.END, f"🖼 {fn}", ("file",))
        self.text.insert(tk.END, "\n")
        self.text.image_create(tk.END, image=photo, padx=2, pady=4)
        self._clickable(start, tag, path)
        self.text.insert(tk.END, "\n")
        self.images.append(photo)
        self._end(stick)

    def file(self, who, mine, fn, size, path, ts=None):
        stick = self._begin() or mine
        self._header(who, mine, ts)
        tag = self._uniq("f")
        start = self.text.index("end-1c")
        self.text.insert(tk.END, f"📄 {fn}", ("file",))
        self._clickable(start, tag, path)
        self.text.insert(tk.END, f"  {human_size(size)}\n", "time")
        self._end(stick)

    def clear(self):
        self.text.config(state=tk.NORMAL)
        self.text.delete("1.0", tk.END)
        self.text.config(state=tk.DISABLED)
        self.images.clear()
        self._last = (None, 0)

    def _ctx(self, e):
        m = tk.Menu(self, tearoff=0, bg=C["card"], fg=C["fg"],
                    activebackground=C["accent"], activeforeground=C["bg"], bd=0)
        m.add_command(label="Копировать", command=lambda: self.text.event_generate("<<Copy>>"))
        m.add_command(label="Выделить всё", command=lambda: self.text.tag_add("sel", "1.0", "end"))
        m.add_separator()
        m.add_command(label="Открыть папку загрузок", command=lambda: open_path(RECEIVED_DIR))
        m.tk_popup(e.x_root, e.y_root)


class StoryViewer:
    """Просмотр историй как в Telegram: полоски прогресса, тап слева/справа,
    удержание — пауза, ←/→, пробел, Esc."""
    W, H, DUR, TICK = 420, 740, 5000, 40

    def __init__(self, app, groups, gi):
        self.app, self.groups, self.gi = app, groups, gi
        self.si = self._first_unseen(gi)
        self.elapsed, self.hold, self.user_pause, self.loading = 0, False, False, False
        self.photos, self.bar, self._press = {}, None, 0
        w = self.win = tk.Toplevel(app.root)
        w.title("Истории")
        w.configure(bg="#000")
        w.resizable(False, False)
        w.geometry(f"{self.W}x{self.H}")
        self.cv = tk.Canvas(w, width=self.W, height=self.H, bg="#000", highlightthickness=0)
        self.cv.pack()
        self.cv.bind("<ButtonPress-1>", self._down)
        self.cv.bind("<ButtonRelease-1>", self._up)
        w.bind("<Escape>", lambda e: self.close())
        w.bind("<Left>", lambda e: self.prev())
        w.bind("<Right>", lambda e: self.next())
        w.bind("<space>", lambda e: self._toggle_pause())
        w.protocol("WM_DELETE_WINDOW", self.close)
        w.focus_force()
        self.show()
        w.after(self.TICK, self._tick)

    def _first_unseen(self, gi):
        lst = self.groups[gi][1]
        return next((i for i, s in enumerate(lst) if s["id"] not in self.app.story_seen), 0)

    @property
    def cur(self):
        if not 0 <= self.gi < len(self.groups):
            return None
        lst = self.groups[self.gi][1]
        return lst[self.si] if 0 <= self.si < len(lst) else None

    @property
    def paused(self):
        return self.hold or self.user_pause

    def alive(self):
        try:
            return bool(self.win.winfo_exists())
        except tk.TclError:
            return False

    def show(self):
        s = self.cur
        if s is None:
            return self.close()
        if s["id"] not in self.app.stories:
            return self.next()
        self.elapsed = 0
        self.app.mark_seen(s)
        self.loading = bool(s.get("size")) and s["id"] not in self.app.story_data
        if self.loading:
            self.app.net.send({"type": "story_get", "id": s["id"]})
        self.draw()

    def draw(self):
        cv, s, W, H, F = self.cv, self.cur, self.W, self.H, self.app.F
        if s is None:
            return
        cv.delete("all")
        mine = s.get("username") == self.app.name
        data = self.app.story_data.get(s["id"])
        caption = s.get("caption", "")
        has_img = False
        if self.loading:
            cv.create_text(W / 2, H / 2, text="Загрузка…", fill="#fff", font=F["h"])
        elif data:
            ph = self.photos.get(s["id"])
            if ph is None and HAS_PIL:
                try:
                    img = Image.open(io.BytesIO(data)).convert("RGB")
                    img.thumbnail((W, H))
                    ph = self.photos[s["id"]] = ImageTk.PhotoImage(img)
                except Exception:
                    ph = None
            if ph is not None:
                cv.create_image(W / 2, H / 2, image=ph)
                has_img = True
            else:
                cv.create_text(W / 2, H / 2, text="Не удалось открыть изображение",
                               fill="#fff", font=F["ui"])
        if not has_img and not self.loading and not data:
            cv.create_rectangle(0, 0, W, H, fill=color_for(s["id"]), outline="")
            cv.create_text(W / 2, H / 2, text=caption or "…", fill=C["bg"], width=W - 60,
                           font=(F["h"][0], 20, "bold"), justify="center")
        if has_img and caption:
            bottom = H - 64 if mine else H - 24
            t = cv.create_text(W / 2, bottom, anchor="s", text=caption, fill="#fff",
                               width=W - 40, font=F["text"], justify="center")
            x0, y0, x1, y1 = cv.bbox(t)
            r = cv.create_rectangle(0, y0 - 10, W, y1 + 10, fill="#000", outline="")
            cv.tag_lower(r, t)
        # шапка
        cv.create_rectangle(0, 0, W, 66, fill="#000", outline="")
        lst = self.groups[self.gi][1]
        n, gap = len(lst), 4
        seg = (W - 16 - gap * (n - 1)) / n
        self.bar = None
        for i in range(n):
            x0 = 8 + i * (seg + gap)
            cv.create_rectangle(x0, 8, x0 + seg, 11, fill="#555", outline="")
            if i < self.si:
                cv.create_rectangle(x0, 8, x0 + seg, 11, fill="#fff", outline="")
            elif i == self.si:
                self.bar, self.bar_x0, self.seg = cv.create_rectangle(
                    x0, 8, x0, 11, fill="#fff", outline=""), x0, seg
        user = s.get("username", "?")
        cv.create_oval(14, 24, 46, 56, fill=color_for(user), outline="")
        cv.create_text(30, 40, text=initial(user), fill=C["bg"], font=F["bold"])
        cv.create_text(56, 32, anchor="w", text="Вы" if mine else user, fill="#fff", font=F["bold"])
        cv.create_text(56, 50, anchor="w", text=time_ago(s.get("time")), fill="#aaa", font=F["small"])
        cv.create_text(W - 24, 40, text="✕", fill="#fff", font=F["h"])
        if self.paused:
            cv.create_text(W - 56, 40, text="⏸", fill="#fff", font=F["h"])
        if mine:
            cv.create_rectangle(0, H - 48, W, H, fill="#111", outline="")
            cv.create_text(20, H - 24, anchor="w", fill="#fff", font=F["bold"],
                           text=f"👁 {len(s.get('views', []))} просмотров")
            cv.create_text(W - 20, H - 24, anchor="e", fill=C["err"], font=F["bold"], text="🗑 Удалить")
        self._update_bar()

    def _update_bar(self):
        if self.bar is not None:
            self.cv.coords(self.bar, self.bar_x0, 8,
                           self.bar_x0 + self.seg * min(1, self.elapsed / self.DUR), 11)

    def _tick(self):
        if not self.alive():
            return
        if not self.paused and not self.loading and self.cur is not None:
            self.elapsed += self.TICK
            if self.elapsed >= self.DUR:
                self.next()
            else:
                self._update_bar()
        self.win.after(self.TICK, self._tick)

    def _down(self, _):
        self._press, self.hold = time.time(), True

    def _up(self, e):
        self.hold = False
        if time.time() - self._press < 0.25:
            self._tap(e.x, e.y)
        elif self.alive():
            self.draw()

    def _toggle_pause(self):
        self.user_pause = not self.user_pause
        self.draw()

    def _tap(self, x, y):
        s = self.cur
        if s is None:
            return
        if y < 66 and x > self.W - 48:
            return self.close()
        if s.get("username") == self.app.name and y > self.H - 48:
            self.user_pause = True
            if x < self.W / 2:
                v = s.get("views", [])
                messagebox.showinfo("Просмотры", "\n".join(v) if v else "Пока никто не смотрел",
                                    parent=self.win)
            elif messagebox.askyesno("Удалить", "Удалить эту историю?", parent=self.win):
                self.app.net.send({"type": "story_delete", "id": s["id"]})
            self.user_pause = False
            return self.draw() if self.alive() else None
        if x < self.W / 3:
            self.prev()
        else:
            self.next()

    def next(self):
        self.si += 1
        if self.si >= len(self.groups[self.gi][1]):
            self.gi += 1
            if self.gi >= len(self.groups):
                return self.close()
            self.si = self._first_unseen(self.gi)
        self.show()

    def prev(self):
        self.si -= 1
        if self.si < 0:
            if self.gi > 0:
                self.gi -= 1
                self.si = len(self.groups[self.gi][1]) - 1
            else:
                self.si = 0
        self.show()

    def on_data(self, sid):
        s = self.cur
        if s is not None and s["id"] == sid:
            self.loading = False
            self.elapsed = 0
            self.draw()

    def on_removed(self, sid):
        s = self.cur
        if s is not None and s["id"] == sid:
            self.next()

    def on_views(self, sid):
        s = self.cur
        if s is not None and s["id"] == sid:
            self.draw()

    def close(self):
        if self.app.viewer is self:
            self.app.viewer = None
        if self.alive():
            self.win.destroy()
        self.app.render_stories()


class StoryComposer:
    """Создание истории: фото (файл или буфер обмена) + подпись, или просто текст."""
    PW, PH = 240, 420

    def __init__(self, app):
        self.app, self.data, self.photo = app, None, None
        F = app.F
        w = self.win = tk.Toplevel(app.root)
        w.title("Новая история")
        w.configure(bg=C["bg"], padx=16, pady=16)
        w.resizable(False, False)
        w.transient(app.root)
        self.cv = tk.Canvas(w, width=self.PW, height=self.PH, bg="#000", highlightthickness=0)
        self.cv.pack(side=tk.LEFT)
        col = tk.Frame(w, bg=C["bg"], padx=16)
        col.pack(side=tk.LEFT, fill=tk.Y)
        tk.Label(col, text="Новая история", bg=C["bg"], fg=C["fg"], font=F["h2"],
                 anchor="w").pack(fill=tk.X, pady=(0, 10))
        app.btn(col, "🖼 Выбрать фото", self.pick).pack(fill=tk.X, pady=2)
        app.btn(col, "📋 Фото из буфера", self.paste).pack(fill=tk.X, pady=2)
        app.btn(col, "✕ Без фото", self.clear_img).pack(fill=tk.X, pady=2)
        tk.Label(col, text="Подпись", bg=C["bg"], fg=C["muted"], font=F["small"],
                 anchor="w").pack(fill=tk.X, pady=(12, 2))
        self.cap = tk.Text(col, height=5, width=26, wrap=tk.WORD, bg=C["input"], fg=C["fg"],
                           insertbackground=C["fg"], font=F["ui"], relief=tk.FLAT, bd=0,
                           padx=8, pady=6, highlightthickness=1,
                           highlightbackground=C["card"], highlightcolor=C["accent"])
        self.cap.pack(fill=tk.X)
        self.cap.bind("<KeyRelease>", lambda e: self.redraw())
        self.cap.bind("<<Paste>>", lambda e: w.after(10, self.redraw), add="+")
        tk.Label(col, text="Исчезнет через 24 часа.\nБез фото получится текстовая история.",
                 bg=C["bg"], fg=C["muted"], font=F["small"], justify="left",
                 anchor="w").pack(fill=tk.X, pady=8)
        app.btn(col, "Опубликовать", self.publish, "accent", pady=9).pack(side=tk.BOTTOM, fill=tk.X)
        w.bind("<Escape>", lambda e: w.destroy())
        self.cap.focus_set()
        self.redraw()

    def _caption(self):
        return self.cap.get("1.0", "end-1c").strip()[:200]

    def _set_image(self, img):
        img = img.convert("RGB")
        img.thumbnail((1080, 1920))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=85)
        self.data = buf.getvalue()
        prev = img.copy()
        prev.thumbnail((self.PW, self.PH))
        self.photo = ImageTk.PhotoImage(prev)
        self.redraw()

    def pick(self):
        path = filedialog.askopenfilename(parent=self.win, title="Фото для истории",
                                          filetypes=[("Изображения", "*.png *.jpg *.jpeg *.gif *.bmp *.webp")])
        if not path:
            return
        try:
            if HAS_PIL:
                self._set_image(Image.open(path))
            else:
                with open(path, "rb") as fh:
                    self.data = fh.read()
                self.redraw()
        except Exception as e:
            messagebox.showerror("Фото", f"Не удалось открыть: {e}", parent=self.win)

    def paste(self):
        clip = None
        if ImageGrab is not None and HAS_PIL:
            try:
                clip = ImageGrab.grabclipboard()
            except Exception:
                clip = None
        try:
            if HAS_PIL and isinstance(clip, Image.Image):
                return self._set_image(clip)
            if HAS_PIL and isinstance(clip, list) and clip and os.path.isfile(clip[0]):
                return self._set_image(Image.open(clip[0]))
        except Exception:
            pass
        messagebox.showinfo("Буфер обмена", "В буфере обмена нет картинки", parent=self.win)

    def clear_img(self):
        self.data = self.photo = None
        self.redraw()

    def redraw(self):
        cv, W, H = self.cv, self.PW, self.PH
        cv.delete("all")
        cap = self._caption()
        if self.photo is not None:
            cv.create_image(W / 2, H / 2, image=self.photo)
            if cap:
                t = cv.create_text(W / 2, H - 12, anchor="s", text=cap, fill="#fff",
                                   width=W - 20, font=self.app.F["small"], justify="center")
                x0, y0, x1, y1 = cv.bbox(t)
                cv.tag_lower(cv.create_rectangle(0, y0 - 6, W, y1 + 6, fill="#000", outline=""), t)
        elif self.data:
            cv.create_text(W / 2, H / 2, text="Фото выбрано", fill="#fff", font=self.app.F["ui"])
        else:
            cv.create_rectangle(0, 0, W, H, fill=C["accent"], outline="")
            cv.create_text(W / 2, H / 2, text=cap or "Напишите текст\nили выберите фото",
                           fill=C["bg"], width=W - 30, justify="center", font=self.app.F["h"])

    def publish(self):
        cap = self._caption()
        if not self.data and not cap:
            return messagebox.showinfo("История", "Добавьте фото или текст", parent=self.win)
        if self.data and len(self.data) > STORY_MAX_MB * 1024 * 1024:
            return messagebox.showerror("История", f"Фото больше {STORY_MAX_MB} МБ", parent=self.win)
        self.app.post_story(self.data or b"", cap, "story.jpg" if self.data else "")
        self.win.destroy()


def trunc(s, n):
    s = str(s)
    return s if len(s) <= n else s[:n - 1] + "…"


# ====================== приложение ======================
class App:
    def __init__(self):
        self.cfg = load_config()
        self.root = tk.Tk()
        self.root.title(APP)
        self.root.configure(bg=C["bg"])
        self.root.minsize(900, 560)
        geo = self.cfg.get("geometry") or ""
        m = re.match(r"(\d+)x(\d+)", geo)
        try:
            self.root.geometry(geo if m and int(m.group(1)) >= 900 else "1200x780")
        except tk.TclError:
            self.root.geometry("1200x780")
        self._init_fonts()

        self.q = queue.Queue()
        self.net = Net(self.q)
        self.host, self.port, self.name = "", PORT, ""
        self.welcomed = self.manual_close = self._connecting = False
        self.rooms, self.users = [], []
        self.room_id, self.room_title, self.room_owner = None, "", None
        self.blocked = set(self.cfg.get("blocked", []))
        self.pending_chat, self.pending_media = [], []
        self.active = None              # None | ("room", None) | ("dm", peer)
        self.dm_hist, self.dm_logs, self.dm_unread, self.dm_order = {}, {}, {}, []
        self.room_unread = 0
        self.drafts = {}
        self.right_visible = True
        self.stories, self.story_data = {}, {}
        self.story_seen = set(self.cfg.get("story_seen", []))
        self.stories_supported = False
        self.viewer = None
        self._pending_story = None
        self.unread, self.rc_attempt = 0, 0
        self._rc_job = self._toast = self._emoji_win = None

        self.banner = tk.Label(self.root, bg=C["err"], fg=C["bg"], font=self.F["bold"], pady=6)
        self.container = tk.Frame(self.root, bg=C["bg"])
        self.container.pack(fill=tk.BOTH, expand=True)
        self.screens = {}
        self.build_connect()
        self.build_main()

        for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.root.bind_all(seq, self._on_wheel, add="+")
        self.root.bind("<FocusIn>", self._on_focus_in, add="+")
        self.root.bind_all("<Control-KeyPress>", self._ctrl_key, add="+")
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.show("connect")
        self.root.after(30, self._poll)
        self.root.after(60000, self._expire_stories)

    def _ctrl_key(self, e):
        """Буфер обмена на любой раскладке (Ctrl+V на русской и т.д.)."""
        if e.keysym.lower() in ("v", "c", "x", "z"):
            return None                     # латиница — Tk справится сам
        w = e.widget
        if not isinstance(w, (tk.Text, tk.Entry)):
            return None
        ev = CTRL_KEYCODES.get(e.keycode)
        if e.keysym.lower() == "a":
            ev = "<<SelectAll>>"
        if not ev:
            return None
        if ev == "<<SelectAll>>":
            if isinstance(w, tk.Text):
                w.tag_add("sel", "1.0", "end-1c")
            else:
                w.select_range(0, tk.END)
        else:
            w.event_generate(ev)
        if w is self.inp.t:
            self.root.after(10, self.inp._resize)
        return "break"

    # ---------- оформление ----------
    def _init_fonts(self):
        fams = set(tkfont.families(self.root))

        def pick(cands, fb):
            return next((c for c in cands if c in fams), fb)

        ui = pick(["Segoe UI", "SF Pro Text", "Helvetica Neue", "Inter",
                   "Noto Sans", "Ubuntu", "DejaVu Sans"], "Arial")
        emoji = pick(["Segoe UI Emoji", "Apple Color Emoji", "Noto Color Emoji"], ui)
        text = "Segoe UI Emoji" if sys.platform.startswith("win") and emoji == "Segoe UI Emoji" else ui
        self.F = {
            "text": (text, 11), "ui": (ui, 10), "bold": (ui, 10, "bold"),
            "small": (ui, 9), "small_b": (ui, 8, "bold"), "small_i": (ui, 9, "italic"),
            "h": (ui, 12, "bold"), "h2": (ui, 14, "bold"),
            "title": (ui, 18, "bold"), "big": (emoji, 34), "emoji": (emoji, 14),
        }

    def avatar(self, parent, name, bg=None, small=False):
        return tk.Label(parent, text=initial(name), bg=bg or color_for(name), fg=C["bg"],
                        font=self.F["bold"] if small else self.F["h"],
                        width=3 if small else 3, pady=2 if small else 4)

    def btn(self, parent, text, cmd, kind="normal", **kw):
        styles = {"normal": (C["card"], C["fg"], C["hover"]),
                  "ghost": (kw.pop("base", C["panel"]), C["fg"], C["card"]),
                  "accent": (C["accent"], C["bg"], C["accent_h"]),
                  "dm": (C["dm"], C["bg"], C["dm_h"]),
                  "danger": (C["err"], C["bg"], C["err_h"])}
        bg, fg, hv = styles[kind]
        font = kw.pop("font", self.F["bold"] if kind in ("accent", "dm", "danger") else self.F["ui"])
        return FlatButton(parent, text, cmd, font, bg=bg, fg=fg, hover=hv, **kw)

    def entry(self, parent, var, font=None):
        return tk.Entry(parent, textvariable=var, bg=C["input"], fg=C["fg"],
                        font=font or self.F["text"], insertbackground=C["fg"],
                        relief=tk.FLAT, bd=0, highlightthickness=1,
                        highlightbackground=C["card"], highlightcolor=C["accent"])

    def show(self, name):
        for s in self.screens.values():
            s.pack_forget()
        self.screens[name].pack(fill=tk.BOTH, expand=True)

    def toast(self, text, kind="info", ms=3500):
        bg, fg = {"info": (C["card"], C["fg"]), "ok": (C["ok"], C["bg"]),
                  "err": (C["err"], C["bg"])}[kind]
        if self._toast is not None and self._toast.winfo_exists():
            self._toast.destroy()
        lbl = self._toast = tk.Label(self.root, text=text, bg=bg, fg=fg,
                                     font=self.F["bold"], padx=16, pady=8)
        lbl.place(relx=0.5, rely=1.0, y=-86, anchor="s")
        self.root.after(ms, lambda: lbl.winfo_exists() and lbl.destroy())

    def copy(self, s):
        if not s:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(str(s))
        self.toast(f"Скопировано: {s}", "ok")

    def _update_title(self):
        base = f"{APP} — {self.name}" if self.name else APP
        self.root.title(f"({self.unread}) {base}" if self.unread else base)

    def _on_focus_in(self, _):
        if self.unread:
            self.unread = 0
            self._update_title()

    def window_active(self):
        try:
            return self.root.focus_get() is not None
        except KeyError:
            return True

    def notify(self):
        if self.window_active():
            return
        self.unread += 1
        self._update_title()
        if self.cfg.get("sound", True):
            self.root.bell()

    def _on_wheel(self, e):
        try:
            w = self.root.winfo_containing(e.x_root, e.y_root)
        except (KeyError, tk.TclError):
            return
        if e.num == 4:
            step = -3
        elif e.num == 5:
            step = 3
        elif sys.platform == "darwin":
            step = -e.delta
        else:
            step = -3 if e.delta > 0 else 3
        if w is getattr(self, "story_cv", None):
            if self.story_cv.xview() != (0.0, 1.0):
                self.story_cv.xview_scroll(step, "units")
            return
        while w is not None and not isinstance(w, ScrollFrame):
            if isinstance(w, tk.Text):
                return
            w = w.master
        if w is None or w.cv.yview() == (0.0, 1.0):
            return
        w.cv.yview_scroll(step, "units")

    def emoji_picker(self, anchor, target):
        if self._emoji_win is not None and self._emoji_win.winfo_exists():
            self._emoji_win.destroy()
            self._emoji_win = None
            return
        win = self._emoji_win = tk.Toplevel(self.root)
        win.overrideredirect(True)
        win.configure(bg=C["card"], padx=6, pady=6)

        def pick(s):
            target.insert(s)
            win.destroy()

        for i, em in enumerate(EMOJIS):
            b = tk.Label(win, text=em, font=self.F["emoji"], bg=C["card"],
                         cursor="hand2", padx=4, pady=2)
            b.grid(row=i // 8, column=i % 8)
            b.bind("<Button-1>", lambda e, s=em: pick(s))
            b.bind("<Enter>", lambda e, w=b: w.config(bg=C["hover"]))
            b.bind("<Leave>", lambda e, w=b: w.config(bg=C["card"]))
        win.update_idletasks()
        x = anchor.winfo_rootx()
        y = anchor.winfo_rooty() - win.winfo_reqheight() - 6
        win.geometry(f"+{x}+{max(0, y)}")
        win.bind("<Escape>", lambda e: win.destroy())
        win.bind("<FocusOut>", lambda e: win.destroy())
        win.focus_force()

    def _make_card(self, card, widgets, cmd, base):
        hover = C["card"] if base == C["panel"] else base

        def on(_=None):
            for w in widgets:
                w.config(bg=hover)

        def off(_=None):
            try:
                x, y = card.winfo_pointerxy()
                w = card.winfo_containing(x, y)
                while w is not None:
                    if w is card:
                        return
                    w = w.master
            except (KeyError, tk.TclError):
                pass
            for w in widgets:
                w.config(bg=base)

        for w in widgets:
            w.bind("<Enter>", on)
            w.bind("<Button-1>", lambda e: cmd())
        card.bind("<Leave>", off)

    def _popup(self, e, items):
        m = tk.Menu(self.root, tearoff=0, bg=C["card"], fg=C["fg"],
                    activebackground=C["accent"], activeforeground=C["bg"], bd=0)
        for label, cmd in items:
            m.add_command(label=label, command=cmd)
        m.tk_popup(e.x_root, e.y_root)

    # ---------- экран подключения ----------
    def build_connect(self):
        F = self.F
        f = self.screens["connect"] = tk.Frame(self.container, bg=C["bg"])
        box = tk.Frame(f, bg=C["panel"], padx=32, pady=28)
        box.place(relx=0.5, rely=0.5, anchor="center")
        tk.Label(box, text="💬", bg=C["panel"], font=F["big"]).pack()
        tk.Label(box, text=APP, bg=C["panel"], fg=C["fg"], font=F["title"]).pack()
        tk.Label(box, text="Подключитесь к серверу, чтобы начать общение",
                 bg=C["panel"], fg=C["muted"], font=F["ui"]).pack(pady=(2, 18))

        self.v_host = tk.StringVar(value=self.cfg.get("host", DEFAULT_HOST))
        self.v_name = tk.StringVar(value=self.cfg.get("name", ""))
        entries = []
        for label, var in (("Сервер (IP или IP:порт)", self.v_host), ("Ваше имя", self.v_name)):
            tk.Label(box, text=label, bg=C["panel"], fg=C["muted"],
                     font=F["small"], anchor="w").pack(fill=tk.X)
            e = self.entry(box, var)
            e.config(width=30)
            e.pack(fill=tk.X, ipady=8, pady=(3, 12))
            e.bind("<Return>", lambda ev: self.do_connect())
            entries.append(e)

        self.c_status = tk.Label(box, text="", bg=C["panel"], fg=C["err"],
                                 font=F["small"], wraplength=300, justify="center")
        self.c_status.pack(fill=tk.X, pady=(0, 8))
        self.c_btn = self.btn(box, "Подключиться", self.do_connect, "accent", pady=9)
        self.c_btn.pack(fill=tk.X)
        (entries[1] if not self.v_name.get() else entries[0]).focus_set()

    def set_status(self, text, color=None):
        self.c_status.config(text=text, fg=color or C["err"])

    def do_connect(self):
        if self._connecting:
            return
        raw = self.v_host.get().strip()
        name = " ".join(self.v_name.get().split())[:32]
        if not raw:
            return self.set_status("Введите адрес сервера")
        if not name:
            return self.set_status("Введите имя")
        host, port = parse_host(raw)
        if port is None:
            return self.set_status("Неверный порт: укажите число от 1 до 65535")
        self.host, self.port, self.name = host, port, name
        self.welcomed, self.manual_close, self._connecting = False, False, True
        self.c_btn.config(text="Подключение…")
        self.set_status(f"Подключение к {host}:{port}…", C["warn"])
        threading.Thread(target=self._connect_worker, args=("connect",), daemon=True).start()

    def _connect_worker(self, mode):
        try:
            self.net.connect(self.host, self.port)
            self.net.start(self.name)
            self.q.put((mode + "_ok", None))
        except socket.timeout:
            self.q.put((mode + "_fail", "⏱ Сервер не отвечает. Проверьте адрес и брандмауэр."))
        except ConnectionRefusedError:
            self.q.put((mode + "_fail", "❌ Подключение отклонено. Сервер запущен?"))
        except socket.gaierror:
            self.q.put((mode + "_fail", "❌ Неизвестный адрес сервера"))
        except OSError as e:
            self.q.put((mode + "_fail", f"❌ {e}"))

    # ---------- главный экран: три панели ----------
    def build_main(self):
        f = self.screens["main"] = tk.Frame(self.container, bg=C["bg"])
        self.left = tk.Frame(f, bg=C["panel"], width=280)
        self.left.pack(side=tk.LEFT, fill=tk.Y)
        self.left.pack_propagate(False)
        tk.Frame(f, bg=C["card"], width=1).pack(side=tk.LEFT, fill=tk.Y)

        self.right_wrap = tk.Frame(f, bg=C["panel"])
        self.right_wrap.pack(side=tk.RIGHT, fill=tk.Y)
        tk.Frame(self.right_wrap, bg=C["card"], width=1).pack(side=tk.LEFT, fill=tk.Y)
        self.right = tk.Frame(self.right_wrap, bg=C["panel"], width=250)
        self.right.pack(side=tk.LEFT, fill=tk.Y)
        self.right.pack_propagate(False)

        self.center = tk.Frame(f, bg=C["bg"])
        self.center.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self.build_left()
        self.build_center()
        self.build_right()

    # ----- левая панель: группы + ЛС -----
    def build_left(self):
        F, L = self.F, self.left
        head = tk.Frame(L, bg=C["panel"], padx=12, pady=12)
        head.pack(fill=tk.X)
        tk.Label(head, text="Чаты", bg=C["panel"], fg=C["fg"], font=F["h2"]).pack(side=tk.LEFT)
        self.btn(head, "🔗", self.join_by_id, "ghost", padx=8, pady=3).pack(side=tk.RIGHT)
        self.btn(head, "➕", self.create_room, "ghost", padx=8, pady=3).pack(side=tk.RIGHT, padx=4)

        self.story_cv = tk.Canvas(L, bg=C["panel"], height=86, highlightthickness=0, bd=0,
                                  xscrollincrement=20)
        self.story_cv.pack(fill=tk.X, padx=4, pady=(0, 6))

        self.v_search = tk.StringVar()
        self.v_search.trace_add("write", lambda *a: self.render_left(reset=True))
        se = self.entry(L, self.v_search, F["ui"])
        se.pack(fill=tk.X, padx=12, pady=(0, 8), ipady=6)

        bot = tk.Frame(L, bg=C["panel"], padx=10, pady=10)
        bot.pack(side=tk.BOTTOM, fill=tk.X)
        tk.Frame(L, bg=C["card"], height=1).pack(side=tk.BOTTOM, fill=tk.X)
        self.me_avatar = self.avatar(bot, "?", small=True)
        self.me_avatar.pack(side=tk.LEFT)
        col = tk.Frame(bot, bg=C["panel"])
        col.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=8)
        self.me_name = tk.Label(col, text="", bg=C["panel"], fg=C["fg"], font=F["bold"], anchor="w")
        self.me_name.pack(fill=tk.X)
        self.me_host = tk.Label(col, text="", bg=C["panel"], fg=C["muted"], font=F["small"], anchor="w")
        self.me_host.pack(fill=tk.X)
        self.btn(bot, "⏏", self.logout, "ghost", padx=6, pady=3).pack(side=tk.RIGHT)
        self.sound_btn = self.btn(bot, "", self.toggle_sound, "ghost", padx=6, pady=3)
        self.sound_btn.pack(side=tk.RIGHT)
        self._sound_label()

        self.left_sf = ScrollFrame(L, C["panel"])
        self.left_sf.pack(fill=tk.BOTH, expand=True)

    def _section(self, parent, text):
        tk.Label(parent, text=text, bg=C["panel"], fg=C["muted"], font=self.F["small_b"],
                 anchor="w", padx=14).pack(fill=tk.X, pady=(10, 4))

    def _side_card(self, parent, name, title, sub, active, badge, cmd, menu, av_bg=None):
        base = C["hover"] if active else C["panel"]
        card = tk.Frame(parent, bg=base, cursor="hand2")
        card.pack(fill=tk.X, pady=1)
        tk.Frame(card, bg=C["accent"] if active else base, width=3).pack(side=tk.LEFT, fill=tk.Y)
        av = self.avatar(card, name, av_bg, small=True)
        av.pack(side=tk.LEFT, padx=(8, 10), pady=7)
        col = tk.Frame(card, bg=base)
        col.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        t = tk.Label(col, text=trunc(title, 22), bg=base, fg=C["fg"], font=self.F["bold"], anchor="w")
        t.pack(fill=tk.X, pady=(6, 0))
        s = tk.Label(col, text=trunc(sub, 30), bg=base, fg=C["muted"], font=self.F["small"], anchor="w")
        s.pack(fill=tk.X, pady=(0, 6))
        widgets = [card, col, t, s]
        if badge:
            b = tk.Label(card, text=str(badge) if badge < 100 else "99+", bg=C["accent"],
                         fg=C["bg"], font=self.F["small_b"], padx=6)
            b.pack(side=tk.RIGHT, padx=10)
            b.bind("<Button-1>", lambda e: cmd())
        self._make_card(card, widgets, cmd, base)
        for w in widgets + [av]:
            w.bind("<Button-3>", lambda e: self._popup(e, menu))
            if sys.platform == "darwin":
                w.bind("<Button-2>", lambda e: self._popup(e, menu))

    def render_left(self, reset=False):
        sf = self.left_sf
        sf.clear(reset)
        q = self.v_search.get().strip().lower()
        rooms = [r for r in self.rooms
                 if not q or q in str(r.get("title", "")).lower() or q in str(r.get("id", "")).lower()]
        rooms.sort(key=lambda r: (r.get("id") != self.room_id, -int(r.get("count", 0) or 0)))
        self._section(sf.inner, "Группы")
        if not rooms:
            msg = "Ничего не найдено" if q else (
                "Групп пока нет — нажмите ➕" if self.welcomed else "Загрузка…")
            tk.Label(sf.inner, text=msg, bg=C["panel"], fg=C["muted"], font=self.F["small_i"],
                     anchor="w", padx=14).pack(fill=tk.X, pady=4)
        for r in rooms:
            rid, title = r.get("id"), r.get("title", "Без названия")
            here = rid == self.room_id
            sub = f"🟢 {r.get('count', 0)} онлайн   ID {rid}"
            menu = [("Открыть", lambda r=rid: self.join(r)), ("Скопировать ID", lambda r=rid: self.copy(r))]
            if here:
                menu.append(("Выйти из группы", self.leave_group))
                if self.room_owner == self.name:
                    menu.append(("🗑 Удалить группу", self.delete_room))
            self._side_card(sf.inner, title, title, sub,
                            here and self.active == ("room", None),
                            self.room_unread if here else 0, lambda r=rid: self.join(r), menu)

        peers = [p for p in self.dm_order if not q or q in p.lower()]
        if peers:
            self._section(sf.inner, "Личные сообщения")
        for p in peers:
            hist = self.dm_hist.get(p, [])
            last = hist[-1] if hist else None
            sub = (("Вы: " if last[2] else "") + last[1].replace("\n", " ")) if last else "Нет сообщений"
            menu = [("Написать", lambda p=p: self.open_dm(p)),
                    ("Закрыть диалог", lambda p=p: self.close_dm(p)),
                    ("Разблокировать" if p in self.blocked else "Заблокировать",
                     lambda p=p: self.toggle_block(p))]
            self._side_card(sf.inner, p, p, sub, self.active == ("dm", p),
                            self.dm_unread.get(p, 0), lambda p=p: self.open_dm(p), menu)

    def _sound_label(self):
        self.sound_btn.config(text="🔔" if self.cfg.get("sound", True) else "🔕")

    def toggle_sound(self):
        self.cfg["sound"] = not self.cfg.get("sound", True)
        save_config(self.cfg)
        self._sound_label()
        self.toast("Звук уведомлений " + ("включён" if self.cfg["sound"] else "выключен"))

    # ----- центр: переписка -----
    def build_center(self):
        F, Cn = self.F, self.center
        head = tk.Frame(Cn, bg=C["bg"], padx=14, pady=10)
        head.pack(fill=tk.X)
        self.c_avatar = self.avatar(head, "#", C["accent"])
        self.c_avatar.pack(side=tk.LEFT)
        col = tk.Frame(head, bg=C["bg"])
        col.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=10)
        self.c_title = tk.Label(col, text="", bg=C["bg"], fg=C["fg"], font=F["h"], anchor="w")
        self.c_title.pack(fill=tk.X)
        self.c_sub = tk.Label(col, text="", bg=C["bg"], fg=C["muted"], font=F["small"], anchor="w")
        self.c_sub.pack(fill=tk.X)
        self.c_actions = tk.Frame(head, bg=C["bg"])
        self.c_actions.pack(side=tk.RIGHT)
        tk.Frame(Cn, bg=C["card"], height=1).pack(fill=tk.X)

        self.bar = tk.Frame(Cn, bg=C["bg"])
        self.bar.pack(side=tk.BOTTOM, fill=tk.X, padx=12, pady=(0, 12))
        self.btn(self.bar, "➤", self.send_message, "accent", font=F["h"]).pack(side=tk.RIGHT, fill=tk.Y)
        self.attach_btn = self.btn(self.bar, "📎", self.attach, font=F["emoji"], padx=8)
        self.attach_btn.pack(side=tk.LEFT, fill=tk.Y)
        eb = self.btn(self.bar, "😊", None, font=F["emoji"], padx=8)
        eb._cmd = lambda: self.emoji_picker(eb, self.inp)
        eb.pack(side=tk.LEFT, fill=tk.Y, padx=(4, 0))
        self.inp = MessageInput(self.bar, self, self.send_message)
        self.inp.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=6)
        self.inp.t.bind("<<Paste>>", self.on_paste)

        self.c_body = tk.Frame(Cn, bg=C["bg"])
        self.c_body.pack(fill=tk.BOTH, expand=True, padx=12, pady=10)
        self.empty = tk.Label(self.c_body, bg=C["bg"], fg=C["muted"], font=F["ui"], justify="center",
                              text="Выберите группу слева или создайте новую ➕\n\n"
                                   "Чтобы написать человеку лично, нажмите на него\nв списке участников справа.")
        self.room_log = ChatLog(self.c_body, self)

    def _key(self):
        return self.active[1] if self.active and self.active[0] == "dm" else "#room"

    def set_view(self, kind, peer=None):
        if self.active is not None:
            self.drafts[self._key()] = self.inp.get()
        self.active = (kind, peer) if kind else None
        for w in self.c_body.winfo_children():
            w.pack_forget()
        for w in self.c_actions.winfo_children():
            w.destroy()
        rbtn = self.btn(self.c_actions, "👥", self.toggle_right, padx=8)

        if self.active is None:
            self.c_avatar.config(text="💬", bg=C["accent"])
            self.c_title.config(text=APP)
            self.c_sub.config(text="")
            self.bar.pack_forget()
            self.empty.pack(expand=True)
        else:
            if not self.bar.winfo_ismapped():
                self.bar.pack(side=tk.BOTTOM, fill=tk.X, padx=12, pady=(0, 12), before=self.c_body)
            if kind == "room":
                self.room_unread = 0
                self.c_avatar.config(text=initial(self.room_title), bg=color_for(self.room_title))
                self.c_title.config(text=self.room_title)
                self.btn(self.c_actions, "📋 ID", lambda: self.copy(self.room_id)).pack(side=tk.LEFT, padx=(0, 6))
                self.btn(self.c_actions, "🚪 Выйти", self.leave_group).pack(side=tk.LEFT, padx=(0, 6))
                self.room_log.pack(fill=tk.BOTH, expand=True)
                self.inp.set_placeholder(f"Сообщение в «{trunc(self.room_title, 30)}»…  "
                                         "(Shift+Enter — новая строка)")
            else:
                self.dm_unread.pop(peer, None)
                self.c_avatar.config(text=initial(peer), bg=color_for(peer))
                self.c_title.config(text=peer)
                self.btn(self.c_actions, "✕ Закрыть", lambda: self.close_dm(peer)).pack(side=tk.LEFT, padx=(0, 6))
                self.dm_log(peer).pack(fill=tk.BOTH, expand=True)
                self.inp.set_placeholder(f"Личное сообщение для {peer}…")
            self._update_sub()
            self.inp.clear()
            draft = self.drafts.pop(self._key(), "")
            if draft:
                self.inp.insert(draft)
            self.inp.focus()
        self.attach_btn.config(fg=C["fg"] if kind == "room" else C["muted"])
        rbtn.pack(side=tk.LEFT)
        self.render_left()

    def _update_sub(self):
        if not self.active:
            return
        if self.active[0] == "room":
            self.c_sub.config(text=f"ID {self.room_id}   ·   {len(self.users)} онлайн")
        else:
            p = self.active[1]
            state = "заблокирован" if p in self.blocked else (
                "в этой группе" if p in self.users else "личные сообщения")
            self.c_sub.config(text=f"💬 {state}")

    def dm_log(self, peer):
        log = self.dm_logs.get(peer)
        if log is None:
            log = self.dm_logs[peer] = ChatLog(self.c_body, self)
            for rec in self.dm_hist.get(peer, []):
                log.message(*rec)
        return log

    def toggle_right(self):
        if self.right_visible:
            self.right_wrap.pack_forget()
        else:
            self.right_wrap.pack(side=tk.RIGHT, fill=tk.Y, before=self.center)
        self.right_visible = not self.right_visible

    # ----- правая панель: участники -----
    def build_right(self):
        F, R = self.F, self.right
        head = tk.Frame(R, bg=C["panel"], padx=12, pady=12)
        head.pack(fill=tk.X)
        self.r_title = tk.Label(head, text="Участники", bg=C["panel"], fg=C["fg"], font=F["h2"], anchor="w")
        self.r_title.pack(fill=tk.X)
        tk.Label(head, text="Нажмите на человека, чтобы написать в ЛС", bg=C["panel"],
                 fg=C["muted"], font=F["small"], anchor="w", wraplength=220,
                 justify="left").pack(fill=tk.X, pady=(2, 0))
        self.right_sf = ScrollFrame(R, C["panel"])
        self.right_sf.pack(fill=tk.BOTH, expand=True)

    def render_right(self):
        sf = self.right_sf
        sf.clear()
        if not self.room_id:
            self.r_title.config(text="Участники")
            tk.Label(sf.inner, text="Войдите в группу, чтобы увидеть, кто в ней.",
                     bg=C["panel"], fg=C["muted"], font=self.F["small_i"], wraplength=210,
                     justify="left", anchor="w", padx=14).pack(fill=tk.X, pady=8)
            return
        self.r_title.config(text=f"Участники · {len(self.users)}")
        users = sorted(self.users, key=lambda u: (u != self.room_owner, u != self.name, u.lower()))
        for u in users:
            is_owner, is_me, is_bl = u == self.room_owner, u == self.name, u in self.blocked
            tags = [t for t, on in (("👑 создатель", is_owner), ("это вы", is_me),
                                    ("🚫 заблокирован", is_bl)) if on]
            row = tk.Frame(sf.inner, bg=C["panel"], cursor="" if is_me else "hand2")
            row.pack(fill=tk.X, pady=1)
            av = self.avatar(row, u, small=True)
            av.pack(side=tk.LEFT, padx=(12, 10), pady=6)
            col = tk.Frame(row, bg=C["panel"])
            col.pack(side=tk.LEFT, fill=tk.X, expand=True)
            n = tk.Label(col, text=trunc(u, 20), bg=C["panel"], fg=C["fg"], font=self.F["bold"], anchor="w")
            n.pack(fill=tk.X)
            widgets = [row, col, n]
            if tags:
                tl = tk.Label(col, text="  ".join(tags), bg=C["panel"], fg=C["muted"],
                              font=self.F["small"], anchor="w")
                tl.pack(fill=tk.X)
                widgets.append(tl)
            if is_me:
                continue
            self.btn(row, "💬", lambda u=u: self.open_dm(u), "dm", padx=7, pady=2).pack(side=tk.RIGHT, padx=10)
            self._make_card(row, widgets, lambda u=u: self.open_dm(u), C["panel"])
            menu = [("💬 Написать в ЛС", lambda u=u: self.open_dm(u)),
                    ("Разблокировать" if is_bl else "Заблокировать", lambda u=u: self.toggle_block(u)),
                    ("Скопировать имя", lambda u=u: self.copy(u))]
            if self.room_owner == self.name:
                menu.append(("⛔ Исключить из группы", lambda u=u: self.kick(u)))
            for w in widgets + [av]:
                w.bind("<Button-3>", lambda e, m=menu: self._popup(e, m))

    # ---------- действия ----------
    def create_room(self):
        title = simpledialog.askstring("Новая группа", "Название группы:", parent=self.root)
        if title and title.strip():
            if not self.net.send({"type": "create_room", "title": title.strip()[:40]}):
                self.toast("Нет соединения", "err")

    def join_by_id(self):
        rid = simpledialog.askstring("Войти по ID", "ID группы:", parent=self.root)
        if rid and rid.strip():
            self.join(rid.strip())

    def join(self, rid):
        if rid == self.room_id:
            return self.set_view("room")
        if not self.net.alive:
            return self.toast("Нет соединения", "err")
        if self.room_id:
            self._leave_current()
        self.net.send({"type": "join_room", "id": rid})

    def _leave_current(self):
        self.net.send({"type": "leave_room"})
        self.room_id, self.users, self.room_unread = None, [], 0
        self.room_log.clear()
        self.drafts.pop("#room", None)
        if self.active == ("room", None):
            self.set_view(None)
        self.render_right()
        self.render_left()

    def leave_group(self):
        if self.room_id and messagebox.askyesno("Выйти из группы",
                                                f"Выйти из «{self.room_title}»?", parent=self.root):
            self._leave_current()

    def kick(self, u):
        if messagebox.askyesno("Исключить", f"Исключить {u} из группы?", parent=self.root):
            self.net.send({"type": "kick", "username": u})

    def delete_room(self):
        if messagebox.askyesno("Удалить группу", f"Удалить «{self.room_title}» для всех?",
                               parent=self.root):
            self.net.send({"type": "delete_room"})

    def open_dm(self, peer):
        if not peer or peer == self.name:
            return
        if peer not in self.dm_order:
            self.dm_order.insert(0, peer)
        self.set_view("dm", peer)

    def close_dm(self, peer):
        if peer in self.dm_order:
            self.dm_order.remove(peer)
        self.dm_unread.pop(peer, None)
        log = self.dm_logs.pop(peer, None)
        if log is not None:
            log.destroy()
        if self.active == ("dm", peer):
            self.set_view("room" if self.room_id else None)
        else:
            self.render_left()

    def _bump_dm(self, peer):
        if peer in self.dm_order:
            self.dm_order.remove(peer)
        self.dm_order.insert(0, peer)

    def toggle_block(self, u):
        if u in self.blocked:
            self.blocked.discard(u)
            self.toast(f"{u} разблокирован")
        else:
            self.blocked.add(u)
            self.toast(f"{u} заблокирован: его сообщения скрыты")
        self.cfg["blocked"] = sorted(self.blocked)
        save_config(self.cfg)
        self.render_right()
        self._update_sub()

    def send_message(self):
        if not self.active:
            return
        text = self.inp.get().strip()
        if not text:
            return
        if len(text) > MAX_MSG_LEN:
            return self.toast(f"Слишком длинно (макс. {MAX_MSG_LEN} символов)", "err")
        if self.active[0] == "room":
            if not self.room_id:
                return
            if not self.net.send({"type": "chat", "text": text}):
                return self.toast("Нет соединения — сообщение не отправлено", "err")
            self.pending_chat = (self.pending_chat + [text])[-50:]
            self.room_log.message("Вы", text, mine=True)
        else:
            peer = self.active[1]
            if not self.net.send({"type": "dm", "to": peer, "text": text}):
                return self.toast("Нет соединения — сообщение не отправлено", "err")
            rec = ("Вы", text, True, fmt_ts())
            self.dm_hist.setdefault(peer, []).append(rec)
            self.dm_log(peer).message(*rec)
            self._bump_dm(peer)
            self.render_left()
        self.inp.clear()

    def _media_allowed(self):
        if self.active and self.active[0] == "room" and self.room_id:
            return True
        self.toast("Файлы можно отправлять только в группу", "err")
        return False

    def attach(self):
        if not self._media_allowed():
            return
        path = filedialog.askopenfilename(parent=self.root, title="Отправить файл")
        if path:
            self.send_file(path=path)

    def on_paste(self, _):
        self.root.after(10, self.inp._resize)
        if ImageGrab is None or not HAS_PIL:
            return None
        try:
            clip = ImageGrab.grabclipboard()
        except Exception:
            return None
        if isinstance(clip, Image.Image):
            if self._media_allowed() and messagebox.askyesno(
                    "Вставка", "Отправить картинку из буфера обмена?", parent=self.root):
                buf = io.BytesIO()
                clip.save(buf, "PNG")
                self.send_file(data=buf.getvalue(),
                               filename=f"screenshot_{datetime.now():%Y%m%d_%H%M%S}.png")
            return "break"
        if isinstance(clip, list) and clip and os.path.isfile(clip[0]):
            if self._media_allowed() and messagebox.askyesno(
                    "Вставка", f"Отправить файл {os.path.basename(clip[0])}?", parent=self.root):
                self.send_file(path=clip[0])
            return "break"
        return None

    def send_file(self, path=None, data=None, filename=None):
        if not self.room_id:
            return
        filename = filename or os.path.basename(path)
        try:
            size = len(data) if data is not None else os.path.getsize(path)
        except OSError as e:
            return self.toast(f"Не удалось прочитать файл: {e}", "err")
        if size > MAX_MEDIA_MB * 1024 * 1024:
            return self.toast(f"Файл больше {MAX_MEDIA_MB} МБ", "err")
        if not self.net.alive:
            return self.toast("Нет соединения", "err")
        self.toast(f"Отправка {filename} ({human_size(size)})…")

        def work():
            try:
                d = data
                if d is None:
                    with open(path, "rb") as fh:
                        d = fh.read()
                ok = self.net.send({"type": "media", "filename": filename, "size": len(d)}, d)
                self.q.put(("media_sent", (ok, filename, d, path)))
            except OSError as e:
                self.q.put(("media_sent", (False, filename, str(e), None)))
        threading.Thread(target=work, daemon=True).start()

    def show_media(self, who, mine, fn, data, path=None, ts=None):
        if path is None:
            try:
                path = unique_path(RECEIVED_DIR, fn)
                with open(path, "wb") as fh:
                    fh.write(data)
            except OSError:
                path = None
        if HAS_PIL and os.path.splitext(fn)[1].lower() in IMAGE_EXT:
            try:
                img = Image.open(io.BytesIO(data))
                img.thumbnail((360, 280))
                if img.mode not in ("RGB", "RGBA"):
                    img = img.convert("RGBA")
                self.room_log.image(who, mine, ImageTk.PhotoImage(img), fn, path, ts)
                return
            except Exception:
                pass
        self.room_log.file(who, mine, fn, len(data), path, ts)

    def _room_activity(self, notify=True):
        if self.active != ("room", None):
            self.room_unread += 1
            self.render_left()
        if notify:
            self.notify()

    # ---------- соединение ----------
    def _poll(self):
        try:
            while True:
                kind, data = self.q.get_nowait()
                try:
                    self._dispatch(kind, data)
                except Exception:
                    traceback.print_exc()
        except queue.Empty:
            pass
        self.root.after(30, self._poll)

    def _dispatch(self, kind, data):
        if kind == "ev":
            self.handle(data)
        elif kind == "connect_ok":
            self._connecting = False
            self.c_btn.config(text="Подключиться")
            if not self.net.alive:
                return
            self.cfg.update(host=self.v_host.get().strip(), name=self.name)
            save_config(self.cfg)
            self.set_status("")
            self.me_avatar.config(text=initial(self.name), bg=color_for(self.name))
            self.me_name.config(text=trunc(self.name, 20))
            self.me_host.config(text=f"{self.host}:{self.port}")
            self._update_title()
            self.set_view(None)
            self.render_right()
            self.show("main")
        elif kind == "connect_fail":
            self._connecting = False
            self.c_btn.config(text="Подключиться")
            self.set_status(data)
        elif kind == "disconnected":
            self.on_disconnected()
        elif kind == "reconnect_ok":
            self.rc_attempt = 0
            self.banner.pack_forget()
            self.toast("Соединение восстановлено", "ok")
            if self.room_id:
                self.net.send({"type": "join_room", "id": self.room_id})
        elif kind == "reconnect_fail":
            self.rc_attempt += 1
            self._schedule_reconnect()
        elif kind == "media_sent":
            ok, fn, d, path = data
            if not ok:
                return self.toast(f"Не удалось отправить {fn}" +
                                  (f": {d}" if isinstance(d, str) else ""), "err")
            self.pending_media = (self.pending_media + [len(d)])[-20:]
            self.show_media("Вы", True, fn, d, path=path)

    def on_disconnected(self):
        if self.manual_close:
            return
        if not self.welcomed:
            self.net.close()
            self._connecting = False
            self.c_btn.config(text="Подключиться")
            if not self.c_status.cget("text") or self.c_status.cget("fg") != C["err"]:
                self.set_status("Сервер закрыл соединение. Возможно, это имя уже занято.")
            self.show("connect")
            return
        self.room_log.system("⚠ Соединение потеряно", "err")
        self.rc_attempt = 0
        self._schedule_reconnect()

    def _schedule_reconnect(self):
        delay = min(15, 2 ** self.rc_attempt)
        self.banner.config(text=f"⚠ Нет соединения с сервером. Повтор через {delay} с…")
        self.banner.pack(fill=tk.X, before=self.container)
        self._rc_job = self.root.after(delay * 1000, self._try_reconnect)

    def _try_reconnect(self):
        self._rc_job = None
        if self.manual_close:
            return
        self.banner.config(text="⟳ Переподключение…")
        threading.Thread(target=self._connect_worker, args=("reconnect",), daemon=True).start()

    def logout(self):
        if not messagebox.askyesno("Выход", "Отключиться от сервера?", parent=self.root):
            return
        self.manual_close = True
        if self._rc_job:
            self.root.after_cancel(self._rc_job)
            self._rc_job = None
        self.net.close()
        self.banner.pack_forget()
        for log in self.dm_logs.values():
            log.destroy()
        self.dm_logs.clear()
        self.dm_hist.clear()
        self.dm_unread.clear()
        self.dm_order.clear()
        self.drafts.clear()
        self.rooms, self.users, self.room_id, self.room_unread = [], [], None, 0
        self.room_log.clear()
        if self.viewer and self.viewer.alive():
            self.viewer.close()
        self.stories.clear()
        self.story_data.clear()
        self.active = None
        self.name, self.unread = "", 0
        self._update_title()
        self.set_status("")
        self.show("connect")

    def on_close(self):
        try:
            self.cfg["geometry"] = self.root.geometry()
            self.cfg["blocked"] = sorted(self.blocked)
            self.cfg["story_seen"] = sorted(self.story_seen)[-500:]
            save_config(self.cfg)
        finally:
            self.manual_close = True
            self.net.close()
            self.root.destroy()

    # ---------- события сервера ----------
    def handle(self, ev):
        t = ev.get("type")
        if t != "error":
            self.welcomed = True
        ts = fmt_ts(ev.get("time") or ev.get("ts"))

        if t in ("welcome", "rooms"):
            self.rooms = list(ev.get("rooms", []))
            if t == "welcome":
                self.stories_supported = "stories" in ev
                self.stories = {s["id"]: s for s in ev.get("stories", []) if s.get("id")}
                self.render_stories()
            self.render_left()

        elif t == "story_new":
            st = ev.get("story") or {}
            if not st.get("id"):
                return
            self.stories[st["id"]] = st
            mine = st.get("username") == self.name
            if mine and self._pending_story is not None:
                self.story_data[st["id"]] = self._pending_story
                self._pending_story = None
                self.toast("История опубликована", "ok")
            elif not mine and st.get("username") not in self.blocked:
                self.toast(f"📸 {st.get('username')} выложил(а) историю")
            self.render_stories()

        elif t == "story":
            sid = ev.get("id")
            self.story_data[sid] = ev.pop("_payload", b"")
            if self.viewer and self.viewer.alive():
                self.viewer.on_data(sid)

        elif t == "story_removed":
            sid = ev.get("id")
            self.stories.pop(sid, None)
            self.story_data.pop(sid, None)
            if self.viewer and self.viewer.alive():
                self.viewer.on_removed(sid)
            self.render_stories()

        elif t == "story_views":
            st = self.stories.get(ev.get("id"))
            if st is not None:
                st["views"] = list(ev.get("viewers", []))
                if self.viewer and self.viewer.alive():
                    self.viewer.on_views(st["id"])

        elif t == "room_created":
            self.toast("Группа создана", "ok")
            self.join(ev.get("id"))

        elif t == "room_joined":
            self.room_id = ev.get("id")
            self.room_title = ev.get("title", "")
            self.room_owner = ev.get("owner")
            self.users = list(ev.get("users", []))
            self.pending_chat, self.pending_media = [], []
            self.room_log.clear()
            for h in ev.get("history", []):
                if h.get("type") == "chat" and h.get("username") not in self.blocked:
                    mine = h.get("username") == self.name
                    self.room_log.message("Вы" if mine else h.get("username", "?"), h.get("text", ""),
                                          mine, fmt_ts(h.get("time") or h.get("ts")))
                elif h.get("type") == "system":
                    self.room_log.system(h.get("text", ""))
            self.room_log.system(f"Вы вошли в «{self.room_title}»")
            self.set_view("room")
            self.render_right()

        elif t == "users":
            self.users = list(ev.get("users", []))
            self.room_owner = ev.get("owner", self.room_owner)
            self._update_sub()
            self.render_right()

        elif t == "chat":
            u, text = ev.get("username", "?"), ev.get("text", "")
            if u in self.blocked or not self.room_id:
                return
            mine = u == self.name
            if mine and text in self.pending_chat:
                self.pending_chat.remove(text)
                return
            mention = (not mine and bool(self.name) and re.search(
                r"@" + re.escape(self.name) + r"(?!\w)", text, re.I) is not None)
            self.room_log.message("Вы" if mine else u, text, mine, ts, mention)
            if not mine:
                self._room_activity()

        elif t == "dm":
            frm = ev.get("from")
            if not frm or frm == self.name or frm in self.blocked:
                return
            rec = (frm, ev.get("text", ""), False, ts)
            self.dm_hist.setdefault(frm, []).append(rec)
            if frm in self.dm_logs:
                self.dm_logs[frm].message(*rec)
            self._bump_dm(frm)
            if self.active != ("dm", frm):
                self.dm_unread[frm] = self.dm_unread.get(frm, 0) + 1
                self.toast(f"💬 Новое сообщение от {frm}")
            self.render_left()
            self.notify()

        elif t == "media":
            u = ev.get("username", "?")
            payload = ev.pop("_payload", b"")
            if u in self.blocked or not self.room_id:
                return
            mine = u == self.name
            if mine and len(payload) in self.pending_media:
                self.pending_media.remove(len(payload))
                return
            self.show_media("Вы" if mine else u, mine,
                            safe_filename(ev.get("filename")), payload, ts=ts)
            if not mine:
                self._room_activity()

        elif t == "system":
            if self.room_id:
                self.room_log.system(ev.get("text", ""))

        elif t in ("kicked", "room_deleted"):
            self.room_id, self.users = None, []
            self.room_log.clear()
            if self.active == ("room", None):
                self.set_view(None)
            self.render_right()
            self.render_left()
            default = "Вас исключили из группы" if t == "kicked" else "Группа удалена"
            messagebox.showwarning("Группа", ev.get("text", default), parent=self.root)

        elif t == "error":
            text = ev.get("text", "Ошибка")
            if not self.welcomed:
                self.set_status(f"⚠ {text}")
                self.show("connect")
            elif self.active == ("room", None):
                self.room_log.system(f"⚠ {text}", "err")
            else:
                self.toast(f"⚠ {text}", "err", 5000)

    # ---------- истории ----------
    def story_groups(self):
        by = {}
        for st in self.stories.values():
            if st.get("username") not in self.blocked:
                by.setdefault(st.get("username"), []).append(st)
        for lst in by.values():
            lst.sort(key=lambda x: x.get("time", 0))
        mine = by.pop(self.name, [])
        others = sorted(by.items(), key=lambda kv: (
            all(x["id"] in self.story_seen for x in kv[1]), -kv[1][-1].get("time", 0)))
        return ([(self.name, mine)] if mine else []) + others

    def render_stories(self):
        cv = self.story_cv
        cv.delete("all")
        groups = self.story_groups()
        mine = next((g for g in groups if g[0] == self.name), None)
        items = ([] if mine else [(self.name, [])]) + groups
        x = 6
        for i, (user, lst) in enumerate(items):
            is_me = user == self.name
            seen = all(s["id"] in self.story_seen for s in lst)
            cx, cy, tag = x + 30, 34, f"g{i}"
            if lst:
                cv.create_oval(cx - 28, cy - 28, cx + 28, cy + 28, width=3, tags=tag,
                               outline=C["muted"] if seen or is_me else C["accent"])
            cv.create_oval(cx - 23, cy - 23, cx + 23, cy + 23, fill=color_for(user),
                           outline="", tags=tag)
            cv.create_text(cx, cy, text=initial(user), fill=C["bg"], font=self.F["h"], tags=tag)
            cv.create_text(cx, 76, text="Вы" if is_me else trunc(user, 9),
                           fill=C["fg"] if (lst and not seen) or is_me else C["muted"],
                           font=self.F["small"], tags=tag)
            if is_me:
                cv.create_oval(cx + 10, cy + 10, cx + 28, cy + 28, fill=C["accent"],
                               outline=C["panel"], width=2, tags=("plus",))
                cv.create_text(cx + 19, cy + 19, text="+", fill=C["bg"],
                               font=self.F["bold"], tags=("plus",))
                cv.tag_bind(tag, "<Button-1>", lambda e, has=bool(lst):
                            self.open_stories(self.name) if has else self.new_story())
            else:
                cv.tag_bind(tag, "<Button-1>", lambda e, u=user: self.open_stories(u))
            for tg in (tag, "plus"):
                cv.tag_bind(tg, "<Enter>", lambda e: cv.config(cursor="hand2"))
                cv.tag_bind(tg, "<Leave>", lambda e: cv.config(cursor=""))
            x += 66
        cv.tag_bind("plus", "<Button-1>", lambda e: self.new_story())
        cv.tag_raise("plus")
        cv.configure(scrollregion=(0, 0, x, 86))

    def open_stories(self, user):
        groups = [(u, list(lst)) for u, lst in self.story_groups()]
        gi = next((i for i, g in enumerate(groups) if g[0] == user), None)
        if gi is None:
            return
        if self.viewer and self.viewer.alive():
            self.viewer.close()
        self.viewer = StoryViewer(self, groups, gi)

    def mark_seen(self, st):
        if st["id"] in self.story_seen:
            return
        self.story_seen.add(st["id"])
        if st.get("username") != self.name:
            self.net.send({"type": "story_view", "id": st["id"]})

    def new_story(self):
        if not self.stories_supported:
            return self.toast("Сервер не поддерживает истории — запустите новый server.py", "err", 5000)
        StoryComposer(self)

    def post_story(self, data, caption, filename):
        if not self.net.send({"type": "story_post", "caption": caption, "filename": filename,
                              "size": len(data)}, data):
            return self.toast("Нет соединения", "err")
        self._pending_story = data
        self.toast("Публикую историю…")

    def _expire_stories(self):
        now = time.time()
        for sid in [k for k, v in self.stories.items() if now - v.get("time", now) > STORY_TTL]:
            self.stories.pop(sid, None)
            self.story_data.pop(sid, None)
        self.render_stories()
        self.root.after(60000, self._expire_stories)

    def run(self):
        if not HAS_PIL:
            self.root.after(500, lambda: self.toast(
                "Pillow не установлен — картинки придут файлами (pip install pillow)", "err", 6000))
        self.root.mainloop()


if __name__ == "__main__":
    os.makedirs(RECEIVED_DIR, exist_ok=True)
    App().run()