"""ChatHub КЛИЕНТ. Запуск: python main.py"""
import socket, threading, tkinter as tk
from tkinter import scrolledtext, messagebox, simpledialog, filedialog
import json, os, io, time, subprocess, sys, base64
from PIL import Image, ImageTk

DEFAULT_HOST = '26.26.207.5'
PORT = 5000
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
RECEIVED_DIR = os.path.join(BASE_DIR, "received")
CHATS_FILE = os.path.join(BASE_DIR, "chats.json")
os.makedirs(RECEIVED_DIR, exist_ok=True)

IMAGE_EXT = (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp")
MAX_MEDIA_MB = 50

BG = "#1e1e2e"; BG_INPUT = "#2a2a3c"; FG = "#e0e0e0"
ACCENT = "#7aa2f7"; ACCENT_HOVER = "#5a82d7"
MY_COLOR = "#7aa2f7"; OTHER_COLOR = "#a6e3a1"; DM_COLOR = "#cba6f7"


# ===== protocol =====
def encode_frame(obj, payload=b""):
    data = json.dumps(obj, ensure_ascii=False).encode('utf-8')
    return len(data).to_bytes(4, "big") + data + payload


def recv_exact(s, n):
    buf = bytearray()
    while len(buf) < n:
        c = s.recv(min(65536, n - len(buf)))
        if not c:
            return None
        buf += c
    return bytes(buf)


def send_packet(s, obj, payload=b""):
    s.sendall(encode_frame(obj, payload))


def read_packet(s):
    h = recv_exact(s, 4)
    if h is None:
        return None
    size = int.from_bytes(h, "big")
    raw = recv_exact(s, size)
    if raw is None:
        return None
    ev = json.loads(raw.decode('utf-8'))
    if ev.get("type") == "media":
        n = ev.get("size", 0)
        p = recv_exact(s, n)
        if p is None:
            return None
        ev["_payload"] = p
    return ev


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


# ===== глобальное состояние =====
sock = None
server_name = "Гость"
room_id = None
room_title = ""
room_owner = None
users_list = []
blocked = set()
dm_to = None
img_refs = []


# ================= ЭКРАН ПОДКЛЮЧЕНИЯ =================
def show_connect():
    r = tk.Tk()
    r.title("ChatHub — Подключение")
    r.geometry("420x340")
    r.configure(bg=BG)
    r.resizable(False, False)

    f = tk.Frame(r, bg=BG, padx=20, pady=20)
    f.pack(fill=tk.BOTH, expand=True)
    tk.Label(f, text="🚀 ChatHub", fg=FG, bg=BG,
             font=("Arial", 20, "bold")).pack(pady=(0, 16))
    tk.Label(f, text="IP сервера:", fg="#9399b2", bg=BG,
             font=("Arial", 10), anchor="w").pack(fill=tk.X)

    ip_var = tk.StringVar(value=DEFAULT_HOST)
    ip_e = tk.Entry(f, textvariable=ip_var, bg=BG_INPUT, fg=FG,
                    font=("Consolas", 12), insertbackground=FG,
                    relief=tk.FLAT, bd=0)
    ip_e.pack(fill=tk.X, ipady=8, pady=(2, 12))

    tk.Label(f, text="Ваше имя:", fg="#9399b2", bg=BG,
             font=("Arial", 10), anchor="w").pack(fill=tk.X)
    nm_var = tk.StringVar()
    nm_e = tk.Entry(f, textvariable=nm_var, bg=BG_INPUT, fg=FG,
                    font=("Segoe UI Emoji", 12), insertbackground=FG,
                    relief=tk.FLAT, bd=0)
    nm_e.pack(fill=tk.X, ipady=8, pady=(2, 12))

    st = tk.Label(f, text="", fg="#f38ba8", bg=BG, font=("Arial", 9))
    st.pack(fill=tk.X, pady=(0, 8))

    def go():
        h = ip_var.get().strip()
        n = nm_var.get().strip()
        if not h:
            st.config(text="Введите IP"); return
        if not n:
            st.config(text="Введите имя"); return
        n = " ".join(n.split())[:32]
        st.config(text=f"Подключение к {h}:{PORT}...", fg="#f9e2af")
        r.update()
        try:
            t = socket.socket(); t.settimeout(8); t.connect((h, PORT)); t.close()
        except socket.timeout:
            st.config(text=f"⏱ Тайм-аут {h}:{PORT}", fg="#f38ba8"); return
        except ConnectionRefusedError:
            st.config(text=f"❌ {h}:{PORT} отклонил", fg="#f38ba8"); return
        except OSError as e:
            st.config(text=f"❌ {e}", fg="#f38ba8"); return
        r.destroy()
        run_main(h, n)

    tk.Button(f, text="Подключиться", bg=ACCENT, fg="#1e1e2e",
              font=("Arial", 11, "bold"), relief=tk.FLAT, bd=0,
              padx=16, pady=8, activebackground=ACCENT_HOVER,
              cursor="hand2", command=go).pack(fill=tk.X, pady=(4, 0))
    nm_e.bind("<Return>", lambda e: go())
    nm_e.focus_set()
    r.mainloop()


# ================= ОСНОВНОЕ ОКНО =================
def run_main(host, name):
    global sock, server_name
    server_name = name
    root = tk.Tk()
    root.title(f"ChatHub — {name}")
    root.geometry("820x820")
    root.configure(bg=BG)

    cont = tk.Frame(root, bg=BG)
    cont.pack(fill=tk.BOTH, expand=True)
    menu = tk.Frame(cont, bg=BG)
    chat = tk.Frame(cont, bg=BG)
    info = tk.Frame(cont, bg=BG)

    def show(w):
        for s in (menu, chat, info):
            s.pack_forget()
        {"menu": menu, "chat": chat, "info": info}[w].pack(fill=tk.BOTH, expand=True)

    # ============ МЕНЮ ============
    mh = tk.Frame(menu, bg=BG, padx=12, pady=10)
    mh.pack(fill=tk.X)
    tk.Label(mh, text="💬 Чаты", fg=FG, bg=BG,
             font=("Arial", 16, "bold")).pack(side=tk.LEFT)
    tk.Label(mh, text=f"  {name}  @{host}:{PORT}",
             fg=ACCENT, bg=BG, font=("Arial", 10, "bold")).pack(side=tk.RIGHT)

    mb = tk.Frame(menu, bg=BG, padx=12, pady=6)
    mb.pack(fill=tk.X)
    rooms_data = []

    def create_room():
        win = tk.Toplevel(root)
        win.title("Новый чат")
        win.geometry("400x260")
        win.configure(bg=BG)
        win.grab_set()
        tk.Label(win, text="Название:", bg=BG, fg="#9399b2",
                 font=("Arial", 10)).pack(pady=(16, 2))
        tv = tk.StringVar()
        te = tk.Entry(win, textvariable=tv, bg=BG_INPUT, fg=FG,
                      font=("Arial", 12), insertbackground=FG,
                      relief=tk.FLAT, bd=0)
        te.pack(fill=tk.X, padx=16, ipady=8)
        te.focus_set()

        def ok():
            t = tv.get().strip()
            if not t:
                return
            if sock:
                send_packet(sock, {"type": "create_room", "title": t[:40]})
            win.destroy()

        tk.Button(win, text="Создать", bg=ACCENT, fg="#1e1e2e",
                  font=("Arial", 11, "bold"), relief=tk.FLAT, bd=0,
                  padx=16, pady=8, command=ok).pack(fill=tk.X, padx=16, pady=16)
        te.bind("<Return>", lambda e: ok())

    def join_by_id():
        rid = simpledialog.askstring("Войти по ID", "ID чата:", parent=root)
        if rid and sock:
            send_packet(sock, {"type": "join_room", "id": rid.strip()})

    tk.Button(mb, text="➕ Создать", bg=ACCENT, fg="#1e1e2e",
              font=("Arial", 10, "bold"), relief=tk.FLAT, bd=0,
              padx=12, pady=6, command=create_room).pack(side=tk.LEFT)
    tk.Button(mb, text="🔗 По ID", bg=BG_INPUT, fg=FG,
              font=("Arial", 10), relief=tk.FLAT, bd=0,
              padx=12, pady=6, command=join_by_id).pack(side=tk.LEFT, padx=8)

    list_f = tk.Frame(menu, bg=BG, padx=12, pady=6)
    list_f.pack(fill=tk.BOTH, expand=True)
    cv = tk.Canvas(list_f, bg=BG, highlightthickness=0)
    sb = tk.Scrollbar(list_f, command=cv.yview)
    cv.configure(yscrollcommand=sb.set)
    sb.pack(side=tk.RIGHT, fill=tk.Y)
    cv.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    inner = tk.Frame(cv, bg=BG)
    wid = cv.create_window((0, 0), window=inner, anchor="nw")
    inner.bind("<Configure>", lambda e: cv.configure(scrollregion=cv.bbox("all")))
    cv.bind("<Configure>", lambda e: cv.itemconfigure(wid, width=e.width))

    def refresh_menu():
        for w in inner.winfo_children():
            w.destroy()
        if not rooms_data:
            tk.Label(inner, text="Нет чатов. Создай или войди по ID.",
                     bg=BG, fg="#9399b2",
                     font=("Arial", 10, "italic")).pack(pady=20)
            return
        for r in rooms_data:
            card = tk.Frame(inner, bg=BG_INPUT, cursor="hand2")
            card.pack(fill=tk.X, pady=4, padx=2)
            tk.Label(card, text="🏠", bg=ACCENT, fg="#1e1e2e",
                     font=("Segoe UI Emoji", 20), width=3).pack(side=tk.LEFT,
                                                                padx=8, pady=8)
            info_f = tk.Frame(card, bg=BG_INPUT)
            info_f.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=8)
            tk.Label(info_f, text=r["title"], bg=BG_INPUT, fg=FG,
                     font=("Arial", 11, "bold"), anchor="w").pack(fill=tk.X)
            tk.Label(info_f,
                     text=f"[{r['id']}]  👑{r.get('owner','?')}  🟢{r.get('count',0)}",
                     bg=BG_INPUT, fg="#9399b2",
                     font=("Consolas", 8), anchor="w").pack(fill=tk.X)

            def _e(_ev, rid=r["id"]):
                if sock:
                    send_packet(sock, {"type": "join_room", "id": rid})
            for w in (card, info_f) + tuple(info_f.winfo_children()):
                w.bind("<Double-Button-1>", _e)

    # ============ ЧАТ ============
    ch = tk.Frame(chat, bg=BG, padx=12, pady=8)
    ch.pack(fill=tk.X)

    def leave():
        if sock and room_id:
            send_packet(sock, {"type": "leave_room"})
        show("menu")

    tk.Button(ch, text="← Назад", bg=BG_INPUT, fg=FG, font=("Arial", 10),
              relief=tk.FLAT, bd=0, padx=10, pady=4,
              command=leave).pack(side=tk.LEFT)
    title_lbl = tk.Label(ch, text="", fg=FG, bg=BG,
                         font=("Arial", 12, "bold"))
    title_lbl.pack(side=tk.LEFT, padx=10)
    id_lbl = tk.Label(ch, text="", fg="#9399b2", bg=BG,
                      font=("Consolas", 9))
    id_lbl.pack(side=tk.LEFT)

    info_btn = tk.Button(ch, text="ℹ Инфо", bg=BG_INPUT, fg=FG,
                         font=("Arial", 9), relief=tk.FLAT, bd=0,
                         padx=8, pady=3, cursor="hand2")
    info_btn.pack(side=tk.RIGHT)

    dm_banner = tk.Frame(chat, bg=DM_COLOR)
    dm_lbl = tk.Label(dm_banner, text="", bg=DM_COLOR, fg="#1e1e2e",
                      font=("Arial", 9, "bold"))

    def close_dm():
        global dm_to
        dm_to = None
        dm_banner.pack_forget()

    tk.Button(dm_banner, text="✖", bg=DM_COLOR, fg="#1e1e2e",
              relief=tk.FLAT, bd=0, padx=6,
              command=close_dm).pack(side=tk.RIGHT)
    dm_lbl.pack(side=tk.LEFT, padx=8, pady=3)

    def open_dm(target):
        global dm_to
        dm_to = target
        dm_lbl.config(text=f"💬 ЛС с {target}")
        dm_banner.pack(fill=tk.X, padx=12, pady=(0, 4))
        msg_entry.focus_set()

    lf = tk.Frame(chat, bg=BG, padx=12)
    lf.pack(fill=tk.BOTH, expand=True)
    log = scrolledtext.ScrolledText(lf, bg=BG_INPUT, fg=FG,
                                    font=("Segoe UI Emoji", 11),
                                    wrap=tk.WORD, state=tk.DISABLED,
                                    relief=tk.FLAT, padx=10, pady=10,
                                    insertbackground=FG)
    log.pack(fill=tk.BOTH, expand=True)
    log.tag_config("me", foreground=MY_COLOR, font=("Consolas", 10, "bold"))
    log.tag_config("my", foreground=FG)
    log.tag_config("them", foreground=OTHER_COLOR, font=("Consolas", 10, "bold"))
    log.tag_config("their", foreground=FG)
    log.tag_config("dm", foreground=DM_COLOR, font=("Consolas", 10, "italic"))
    log.tag_config("sys", foreground="#9399b2", font=("Consolas", 9, "italic"))
    log.tag_config("err", foreground="#f38ba8", font=("Consolas", 10, "bold"))
    log.tag_config("file", foreground="#f9e2af", font=("Consolas", 10, "italic"))

    inf = tk.Frame(chat, bg=BG, padx=12, pady=12)
    inf.pack(fill=tk.X)
    msg_entry = tk.Entry(inf, bg=BG_INPUT, fg=FG,
                         font=("Segoe UI Emoji", 11), insertbackground=FG,
                         relief=tk.FLAT, bd=0)
    msg_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=8, padx=(0, 8))

    def send():
        text = msg_entry.get().strip()
        if not text or not room_id:
            return
        if dm_to:
            send_packet(sock, {"type": "dm", "to": dm_to, "text": text})
            log.config(state=tk.NORMAL)
            log.insert(tk.END, f"\n{server_name} → {dm_to}: ", "me")
            log.insert(tk.END, text + "\n", "dm")
            log.see(tk.END)
            log.config(state=tk.DISABLED)
        else:
            send_packet(sock, {"type": "chat", "text": text})
            log.config(state=tk.NORMAL)
            log.insert(tk.END, f"\n{server_name}: ", "me")
            log.insert(tk.END, text + "\n", "my")
            log.see(tk.END)
            log.config(state=tk.DISABLED)
        msg_entry.delete(0, tk.END)

    tk.Button(inf, text="Отправить", bg=ACCENT, fg="#1e1e2e",
              font=("Arial", 10, "bold"), relief=tk.FLAT, bd=0,
              padx=16, pady=6, command=send).pack(side=tk.RIGHT)
    msg_entry.bind("<Return>", lambda e: send())

    # ============ ИНФО ============
    ih = tk.Frame(info, bg=BG, padx=12, pady=10)
    ih.pack(fill=tk.X)
    tk.Button(ih, text="← Назад в чат", bg=BG_INPUT, fg=FG,
              font=("Arial", 10), relief=tk.FLAT, bd=0, padx=10, pady=4,
              command=lambda: show("chat")).pack(side=tk.LEFT)
    tk.Label(ih, text="ℹ Участники", fg=FG, bg=BG,
             font=("Arial", 14, "bold")).pack(side=tk.LEFT, padx=12)
    owner_lbl = tk.Label(ih, text="", fg=ACCENT, bg=BG,
                         font=("Arial", 10, "bold"))
    owner_lbl.pack(side=tk.RIGHT)

    ib = tk.Frame(info, bg=BG, padx=12, pady=6)
    ib.pack(fill=tk.BOTH, expand=True)
    icv = tk.Canvas(ib, bg=BG, highlightthickness=0)
    isb = tk.Scrollbar(ib, command=icv.yview)
    icv.configure(yscrollcommand=isb.set)
    isb.pack(side=tk.RIGHT, fill=tk.Y)
    icv.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    i_inner = tk.Frame(icv, bg=BG)
    i_win = icv.create_window((0, 0), window=i_inner, anchor="nw")
    i_inner.bind("<Configure>",
                 lambda e: icv.configure(scrollregion=icv.bbox("all")))
    icv.bind("<Configure>",
             lambda e: icv.itemconfigure(i_win, width=e.width))

    ib_bot = tk.Frame(info, bg=BG, padx=12, pady=12)
    ib_bot.pack(fill=tk.X, side=tk.BOTTOM)

    def leave_group():
        if not room_id:
            return
        if messagebox.askyesno("Покинуть", "Выйти из группы?"):
            if sock:
                send_packet(sock, {"type": "leave_room"})
            show("menu")

    tk.Button(ib_bot, text="🚪 Покинуть группу", bg="#f38ba8", fg="#1e1e2e",
              font=("Arial", 10, "bold"), relief=tk.FLAT, bd=0,
              padx=16, pady=8, command=leave_group).pack(fill=tk.X)

    def refresh_info():
        for w in i_inner.winfo_children():
            w.destroy()
        owner_lbl.config(text=f"👑 {room_owner or '—'}")
        for u in users_list:
            is_owner = (u == room_owner)
            is_me = (u == server_name)
            color = ACCENT if is_owner else (MY_COLOR if is_me else OTHER_COLOR)
            row = tk.Frame(i_inner, bg=BG_INPUT)
            row.pack(fill=tk.X, pady=3, padx=2)
            icon = tk.Label(row, text="👑" if is_owner else ("😎" if is_me else "👤"),
                            bg=color, fg="#1e1e2e",
                            font=("Segoe UI Emoji", 16), width=3)
            icon.pack(side=tk.LEFT, padx=6, pady=6)
            name_l = tk.Label(row, text=u + (" (вы)" if is_me else ""),
                              bg=BG_INPUT, fg=FG,
                              font=("Arial", 10, "bold"), anchor="w")
            name_l.pack(side=tk.LEFT, fill=tk.X, expand=True)

            if not is_me:
                btn = tk.Button(row, text="💬 Написать в ЛС", bg=DM_COLOR,
                                fg="#1e1e2e", font=("Arial", 9, "bold"),
                                relief=tk.FLAT, bd=0, padx=8, pady=2)

                def _dm(t=u):
                    open_dm(t)
                    show("chat")

                btn.config(command=_dm)

                def _on(_e, b=btn):
                    if not b.winfo_ismapped():
                        b.pack(side=tk.RIGHT, padx=6)

                def _off(_e, b=btn):
                    b.pack_forget()

                for w in (row, icon, name_l):
                    w.bind("<Enter>", _on)
                    w.bind("<Leave>", _off)
            else:
                tk.Label(row, text="(вы)", bg=BG_INPUT, fg="#9399b2",
                         font=("Arial", 9, "italic")).pack(side=tk.RIGHT, padx=6)

    info_btn.config(command=lambda: (refresh_info(), show("info")))

    # ============ ПРИЁМ ============
    def handle(ev):
        global room_id, room_title, room_owner, users_list
        t = ev.get("type")
        if t == "welcome":
            rooms_data[:] = ev.get("rooms", [])
            refresh_menu()
        elif t == "rooms":
            rooms_data[:] = ev.get("rooms", [])
            refresh_menu()
        elif t == "room_created":
            if sock:
                send_packet(sock, {"type": "join_room", "id": ev.get("id")})
        elif t == "room_joined":
            room_id = ev.get("id")
            room_title = ev.get("title", "")
            room_owner = ev.get("owner")
            users_list = ev.get("users", [])
            title_lbl.config(text=room_title)
            id_lbl.config(text=f"[{room_id}]")
            log.config(state=tk.NORMAL)
            log.delete("1.0", tk.END)
            log.config(state=tk.DISABLED)
            for h in ev.get("history", []):
                if h.get("type") == "chat":
                    is_me = h.get("username") == server_name
                    who = "Вы" if is_me else h.get("username", "?")
                    log.config(state=tk.NORMAL)
                    log.insert(tk.END, f"\n{who}: ",
                               "me" if is_me else "them")
                    log.insert(tk.END, h.get("text", "") + "\n",
                               "my" if is_me else "their")
                    log.see(tk.END)
                    log.config(state=tk.DISABLED)
            close_dm()
            show("chat")
        elif t == "users":
            users_list = ev.get("users", [])
            room_owner = ev.get("owner", room_owner)
        elif t == "chat":
            u = ev.get("username")
            if u in blocked:
                return
            is_me = (u == server_name)
            who = "Вы" if is_me else u
            log.config(state=tk.NORMAL)
            log.insert(tk.END, f"\n{who}: ", "me" if is_me else "them")
            log.insert(tk.END, ev.get("text", "") + "\n",
                       "my" if is_me else "their")
            log.see(tk.END)
            log.config(state=tk.DISABLED)
        elif t == "dm":
            frm = ev.get("from")
            if frm == server_name:
                return
            if frm in blocked:
                return
            log.config(state=tk.NORMAL)
            log.insert(tk.END, f"\n✉ {frm} (ЛС): ", "them")
            log.insert(tk.END, ev.get("text", "") + "\n", "dm")
            log.see(tk.END)
            log.config(state=tk.DISABLED)
        elif t == "media":
            u = ev.get("username")
            if u in blocked:
                return
            p = ev.pop("_payload", b"")
            fn = ev.get("filename", "file")
            if os.path.splitext(fn)[1].lower() in IMAGE_EXT:
                try:
                    img = Image.open(io.BytesIO(p))
                    if img.width > 300:
                        img = img.resize((300, int(img.height * 300 / img.width)),
                                         Image.LANCZOS)
                    ph = ImageTk.PhotoImage(img)
                    img_refs.append(ph)
                    is_me = (u == server_name)
                    log.config(state=tk.NORMAL)
                    log.insert(tk.END, f"\n{u}: ", "me" if is_me else "them")
                    log.insert(tk.END, f"[{fn}]\n", "file")
                    log.image_create(tk.END, image=ph, padx=4, pady=4)
                    log.insert(tk.END, "\n")
                    log.see(tk.END)
                    log.config(state=tk.DISABLED)
                except Exception:
                    pass
        elif t == "system":
            log.config(state=tk.NORMAL)
            log.insert(tk.END, ev.get("text", "") + "\n", "sys")
            log.see(tk.END)
            log.config(state=tk.DISABLED)
        elif t == "kicked":
            messagebox.showwarning("Кик", ev.get("text", "Вас исключили"))
            show("menu")
        elif t == "room_deleted":
            messagebox.showinfo("Чат", ev.get("text", "Чат удалён"))
            show("menu")
        elif t == "error":
            log.config(state=tk.NORMAL)
            log.insert(tk.END, f"⚠ {ev.get('text','')}\n", "err")
            log.config(state=tk.DISABLED)

    def recv_loop():
        while True:
            try:
                ev = read_packet(sock)
            except Exception:
                break
            if ev is None:
                break
            root.after(0, handle, ev)

    try:
        sock = socket.socket()
        sock.settimeout(10)
        sock.connect((host, PORT))
        sock.settimeout(None)
        send_packet(sock, {"type": "join", "username": name})
        threading.Thread(target=recv_loop, daemon=True).start()
    except Exception as e:
        messagebox.showerror("Ошибка", f"Не удалось подключиться: {e}")
        return

    show("menu")
    root.mainloop()


if __name__ == "__main__":
    show_connect()