"""ChatHub СЕРВЕР v2: группы, ЛС, файлы, истории (24 ч).
Запуск: python server.py
"""
import collections
import json
import os
import secrets
import socket
import threading
import time

HOST, PORT = "0.0.0.0", 5000
MAX_MEDIA = 50 * 1024 * 1024
MAX_STORY = 10 * 1024 * 1024
MAX_HEADER = 1024 * 1024
STORY_TTL = 24 * 3600
HISTORY = 200
PAYLOAD_TYPES = ("media", "story", "story_post")

L = threading.RLock()
clients = {}     # name -> Client
rooms = {}       # id -> {"title", "owner", "members": set, "history": deque}
stories = {}     # id -> {"id", "username", "caption", "filename", "size", "time", "views": set, "data"}


# ===== протокол =====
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
    if size > MAX_HEADER:
        raise ValueError("header too big")
    raw = recv_exact(s, size)
    if raw is None:
        return None
    ev = json.loads(raw.decode("utf-8"))
    if ev.get("type") in PAYLOAD_TYPES:
        n = int(ev.get("size", 0))
        if n < 0 or n > MAX_MEDIA:
            raise ValueError("payload too big")
        p = recv_exact(s, n) if n else b""
        if p is None:
            return None
        ev["_payload"] = p
    return ev


class Client:
    def __init__(self, sock, addr):
        self.sock, self.addr = sock, addr
        self.name, self.room = None, None
        self.lock = threading.Lock()

    def send(self, obj, payload=b""):
        try:
            with self.lock:
                self.sock.sendall(encode_frame(obj, payload))
            return True
        except OSError:
            return False

    def error(self, text):
        self.send({"type": "error", "text": text})


def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


# ===== помощники =====
def room_summary():
    return [{"id": rid, "title": r["title"], "owner": r["owner"], "count": len(r["members"])}
            for rid, r in rooms.items()]


def broadcast_all(obj):
    for c in list(clients.values()):
        c.send(obj)


def broadcast_rooms():
    broadcast_all({"type": "rooms", "rooms": room_summary()})


def broadcast_room(rid, obj, payload=b""):
    r = rooms.get(rid)
    if not r:
        return
    for name in list(r["members"]):
        c = clients.get(name)
        if c:
            c.send(obj, payload)


def send_users(rid):
    r = rooms.get(rid)
    if r:
        broadcast_room(rid, {"type": "users", "users": sorted(r["members"]), "owner": r["owner"]})


def system(rid, text):
    broadcast_room(rid, {"type": "system", "text": text, "time": time.time()})


def leave_current(c, announce=True):
    rid, c.room = c.room, None
    r = rooms.get(rid)
    if not r:
        return
    r["members"].discard(c.name)
    if announce:
        send_users(rid)
        system(rid, f"{c.name} вышел(а)")


def story_meta(s, viewer):
    m = {k: s[k] for k in ("id", "username", "caption", "filename", "size", "time")}
    if viewer == s["username"]:
        m["views"] = sorted(s["views"])
    return m


def live_stories():
    now = time.time()
    return [s for s in stories.values() if now - s["time"] < STORY_TTL]


def safe_name(fn):
    base = os.path.basename(str(fn or "")).strip() or "file"
    return "".join(ch if ch not in '<>:"/\\|?*' and ord(ch) >= 32 else "_" for ch in base)[:120]


# ===== обработка команд =====
def dispatch(c, ev):
    t = ev.get("type")

    if t == "create_room":
        title = " ".join(str(ev.get("title", "")).split())[:40]
        if not title:
            return c.error("Пустое название")
        rid = secrets.token_hex(3)
        while rid in rooms:
            rid = secrets.token_hex(3)
        rooms[rid] = {"title": title, "owner": c.name, "members": set(),
                      "history": collections.deque(maxlen=HISTORY)}
        log(f"{c.name} создал «{title}» [{rid}]")
        c.send({"type": "room_created", "id": rid})
        broadcast_rooms()

    elif t == "join_room":
        rid = str(ev.get("id", "")).strip()
        r = rooms.get(rid)
        if not r:
            return c.error("Группа не найдена")
        if c.room != rid:
            leave_current(c)
            c.room = rid
            r["members"].add(c.name)
        c.send({"type": "room_joined", "id": rid, "title": r["title"], "owner": r["owner"],
                "users": sorted(r["members"]), "history": list(r["history"])})
        send_users(rid)
        system(rid, f"{c.name} вошёл(ла)")
        broadcast_rooms()

    elif t == "leave_room":
        leave_current(c)
        broadcast_rooms()

    elif t == "chat":
        text = str(ev.get("text", ""))[:4000]
        if not c.room:
            return c.error("Вы не в группе")
        if not text.strip():
            return
        msg = {"type": "chat", "username": c.name, "text": text, "time": time.time()}
        rooms[c.room]["history"].append(msg)
        broadcast_room(c.room, msg)

    elif t == "dm":
        to = str(ev.get("to", ""))
        text = str(ev.get("text", ""))[:4000]
        target = clients.get(to)
        if not target:
            return c.error(f"{to} сейчас не в сети")
        if text.strip():
            target.send({"type": "dm", "from": c.name, "to": to, "text": text, "time": time.time()})

    elif t == "media":
        if not c.room:
            return c.error("Вы не в группе")
        p = ev.get("_payload", b"")
        broadcast_room(c.room, {"type": "media", "username": c.name,
                                "filename": safe_name(ev.get("filename")),
                                "size": len(p), "time": time.time()}, p)

    elif t == "kick":
        r = rooms.get(c.room)
        u = str(ev.get("username", ""))
        if not r or r["owner"] != c.name:
            return c.error("Исключать может только создатель группы")
        target = clients.get(u)
        if not target or target.room != c.room or u == c.name:
            return c.error("Пользователь не найден в группе")
        rid = c.room
        leave_current(target, announce=False)
        target.send({"type": "kicked", "text": f"Вас исключили из «{r['title']}»"})
        send_users(rid)
        system(rid, f"{u} исключён(а)")
        broadcast_rooms()

    elif t == "delete_room":
        r = rooms.get(c.room)
        if not r or r["owner"] != c.name:
            return c.error("Удалить группу может только её создатель")
        rid = c.room
        for name in list(r["members"]):
            m = clients.get(name)
            if m:
                m.room = None
                m.send({"type": "room_deleted", "text": f"Группа «{r['title']}» удалена"})
        del rooms[rid]
        broadcast_rooms()

    elif t == "story_post":
        p = ev.get("_payload", b"")
        if len(p) > MAX_STORY:
            return c.error("История слишком большая (макс. 10 МБ)")
        caption = str(ev.get("caption", ""))[:200]
        if not p and not caption.strip():
            return c.error("Пустая история")
        sid = secrets.token_hex(6)
        s = stories[sid] = {"id": sid, "username": c.name, "caption": caption,
                            "filename": safe_name(ev.get("filename")) if p else "",
                            "size": len(p), "time": time.time(), "views": set(), "data": p}
        log(f"{c.name} выложил историю [{sid}]")
        for m in list(clients.values()):
            m.send({"type": "story_new", "story": story_meta(s, m.name)})

    elif t == "story_get":
        s = stories.get(ev.get("id"))
        if not s:
            return c.send({"type": "story_removed", "id": ev.get("id")})
        c.send({"type": "story", "id": s["id"], "size": len(s["data"])}, s["data"])

    elif t == "story_view":
        s = stories.get(ev.get("id"))
        if s and c.name != s["username"] and c.name not in s["views"]:
            s["views"].add(c.name)
            author = clients.get(s["username"])
            if author:
                author.send({"type": "story_views", "id": s["id"], "viewers": sorted(s["views"])})

    elif t == "story_delete":
        s = stories.get(ev.get("id"))
        if s and s["username"] == c.name:
            del stories[s["id"]]
            broadcast_all({"type": "story_removed", "id": s["id"]})

    else:
        c.error(f"Неизвестная команда: {t}")


def handle_client(sock, addr):
    c = Client(sock, addr)
    try:
        ev = read_packet(sock)
        if not ev or ev.get("type") != "join":
            return
        name = " ".join(str(ev.get("username", "")).split())[:32]
        with L:
            if not name:
                return c.error("Пустое имя")
            if name in clients:
                return c.error(f"Имя «{name}» уже занято")
            c.name = name
            clients[name] = c
            c.send({"type": "welcome", "rooms": room_summary(),
                    "stories": [story_meta(s, name) for s in live_stories()]})
        log(f"+ {name} ({addr[0]})")
        while True:
            ev = read_packet(sock)
            if ev is None:
                break
            with L:
                dispatch(c, ev)
    except (OSError, ValueError, UnicodeDecodeError):
        pass
    finally:
        with L:
            if c.name and clients.get(c.name) is c:
                leave_current(c)
                del clients[c.name]
                broadcast_rooms()
                log(f"- {c.name}")
        try:
            sock.close()
        except OSError:
            pass


def expire_loop():
    while True:
        time.sleep(60)
        with L:
            now = time.time()
            for sid in [k for k, s in stories.items() if now - s["time"] >= STORY_TTL]:
                del stories[sid]
                broadcast_all({"type": "story_removed", "id": sid})


def main():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((HOST, PORT))
    srv.listen(50)
    threading.Thread(target=expire_loop, daemon=True).start()
    log(f"ChatHub сервер слушает {HOST}:{PORT}")
    try:
        while True:
            sock, addr = srv.accept()
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            threading.Thread(target=handle_client, args=(sock, addr), daemon=True).start()
    except KeyboardInterrupt:
        log("Остановлен")
    finally:
        srv.close()


if __name__ == "__main__":
    main()