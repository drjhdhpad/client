"""
ChatHub СЕРВЕР — комнаты, роли, кик, ЛС, медиа.
Запуск: python server.py
"""
import json
import socket
import threading
import sys
import uuid
from datetime import datetime

HOST = '0.0.0.0'
PORT = 5000
MAX_FRAME = 30 * 1024 * 1024
MAX_FILE = 50 * 1024 * 1024
HISTORY_LEN = 200

clients = {}
rooms = {}
lock = threading.Lock()


def now_str():
    return datetime.now().strftime("%H:%M:%S")


def log(t):
    print(f"[{now_str()}] {t}", flush=True)


# --------------------------------------------------- protocol
def encode_frame(obj, payload=b""):
    data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    return len(data).to_bytes(4, "big") + data + payload


def recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(min(65536, n - len(buf)))
        if not chunk:
            return None
        buf += chunk
    return bytes(buf)


def read_packet(sock):
    header = recv_exact(sock, 4)
    if header is None:
        return None
    size = int.from_bytes(header, "big")
    if size == 0 or size > MAX_FRAME:
        raise ValueError(f"bad frame size {size}")
    raw = recv_exact(sock, size)
    if raw is None:
        return None
    ev = json.loads(raw.decode("utf-8"))
    if ev.get("type") == "media":
        n = ev.get("size", 0)
        if not isinstance(n, int) or not 0 < n <= MAX_FILE:
            raise ValueError(f"bad payload size {n!r}")
        payload = recv_exact(sock, n)
        if payload is None:
            return None
        ev["_payload"] = payload
    return ev


def send_packet(sock, obj, payload=b""):
    try:
        sock.sendall(encode_frame(obj, payload))
    except Exception:
        pass


# --------------------------------------------------- helpers
def broadcast_room(room_id, obj, payload=b"", exclude=None):
    with lock:
        targets = [c for c, info in clients.items()
                   if info["room"] == room_id and c is not exclude]
    for c in targets:
        send_packet(c, obj, payload)


def push_history(room_id, ev):
    meta = {k: v for k, v in ev.items() if k != "_payload"}
    with lock:
        if room_id in rooms:
            rooms[room_id]["history"].append(meta)
            if len(rooms[room_id]["history"]) > HISTORY_LEN:
                rooms[room_id]["history"].pop(0)


def room_users(room_id):
    with lock:
        return [info["name"] for c, info in clients.items() if info["room"] == room_id]


def room_owner(room_id):
    with lock:
        r = rooms.get(room_id)
        return r["owner_name"] if r else None


def rooms_list():
    with lock:
        return [{
            "id": rid,
            "title": r["title"],
            "owner": r["owner_name"],
            "avatar": r.get("avatar"),
            "count": sum(1 for info in clients.values() if info["room"] == rid),
        } for rid, r in rooms.items()]


def broadcast_rooms_all():
    data = {"type": "rooms", "rooms": rooms_list()}
    with lock:
        targets = list(clients.keys())
    for c in targets:
        send_packet(c, data)


def send_users(room_id):
    broadcast_room(room_id, {
        "type": "users",
        "users": room_users(room_id),
        "owner": room_owner(room_id),
    })


# --------------------------------------------------- handler
def handle(sock, addr):
    log(f"➕ Подключился {addr}")
    name = None
    try:
        ev = read_packet(sock)
        if ev is None or ev.get("type") != "join":
            return

        requested = (ev.get("username") or "").strip() or f"Гость_{addr[1]}"
        requested = " ".join(requested.split())[:32]

        with lock:
            taken = {info["name"] for info in clients.values()}
        final = requested
        i = 2
        renamed = False
        while final in taken:
            final = f"{requested}_{i}"
            renamed = True
            i += 1

        with lock:
            clients[sock] = {"name": final, "room": None, "addr": addr}
        name = final
        log(f"✅ {name} вошёл (онлайн: {len(clients)})")

        send_packet(sock, {
            "type": "welcome",
            "username": name,
            "renamed": renamed,
            "rooms": rooms_list(),
        })
        broadcast_rooms_all()

        while True:
            ev = read_packet(sock)
            if ev is None:
                break
            t = ev.get("type")

            # ---------- СОЗДАТЬ ЧАТ ----------
            if t == "create_room":
                title = (ev.get("title") or "Без названия").strip()[:40]
                avatar = ev.get("avatar")
                rid = uuid.uuid4().hex[:8]
                with lock:
                    rooms[rid] = {"title": title, "owner_name": name,
                                  "avatar": avatar, "history": [], "kicked": set()}
                log(f"🏠 {name} создал '{title}' ({rid})")
                send_packet(sock, {"type": "room_created", "id": rid, "title": title})
                broadcast_rooms_all()

            # ---------- ВОЙТИ В ЧАТ ----------
            elif t == "join_room":
                rid = ev.get("id")
                with lock:
                    if rid not in rooms:
                        send_packet(sock, {"type": "error", "text": "чат не найден"})
                        continue
                    if name in rooms[rid]["kicked"]:
                        send_packet(sock, {"type": "error",
                                           "text": "вы заблокированы в этом чате"})
                        continue
                    old = clients[sock]["room"]
                    clients[sock]["room"] = rid
                    hist = list(rooms[rid]["history"])
                    title = rooms[rid]["title"]
                    owner = rooms[rid]["owner_name"]
                    avatar = rooms[rid].get("avatar")

                if old and old != rid:
                    broadcast_room(old, {"type": "system", "text": f"{name} вышел"})
                    send_users(old)

                log(f"➡  {name} → '{title}' ({rid})")
                send_packet(sock, {
                    "type": "room_joined",
                    "id": rid, "title": title, "owner": owner, "avatar": avatar,
                    "history": hist, "users": room_users(rid),
                })
                broadcast_room(rid, {"type": "system",
                                     "text": f"{name} присоединился"}, exclude=sock)
                send_users(rid)
                broadcast_rooms_all()

            # ---------- ВЫЙТИ ----------
            elif t == "leave_room":
                with lock:
                    old = clients[sock]["room"]
                    clients[sock]["room"] = None
                if old:
                    broadcast_room(old, {"type": "system", "text": f"{name} вышел"})
                    send_users(old)
                send_packet(sock, {"type": "rooms", "rooms": rooms_list()})
                broadcast_rooms_all()

            # ---------- ЛИЧНОЕ СООБЩЕНИЕ ----------
            elif t == "dm":
                target_name = ev.get("to")
                text = (ev.get("text") or "").strip()
                if not target_name or not text:
                    continue
                with lock:
                    target_socks = [c for c, info in clients.items()
                                    if info["name"] == target_name]
                out = {"type": "dm", "from": name, "to": target_name,
                       "text": text, "time": now_str()}
                log(f"✉  {name} → {target_name}: {text}")
                for c in target_socks:
                    send_packet(c, out)
                # отправителю — подтверждение (для отображения у себя)
                send_packet(sock, out)

            # ---------- КИК ----------
            elif t == "kick":
                target = ev.get("username")
                with lock:
                    rid = clients[sock]["room"]
                    if not rid or rid not in rooms:
                        continue
                    if rooms[rid]["owner_name"] != name:
                        send_packet(sock, {"type": "error",
                                           "text": "только владелец может кикать"})
                        continue
                    if target == name:
                        send_packet(sock, {"type": "error",
                                           "text": "нельзя кикнуть себя"})
                        continue
                    rooms[rid]["kicked"].add(target)
                    target_socks = [c for c, info in clients.items()
                                    if info["name"] == target and info["room"] == rid]
                    for c in target_socks:
                        clients[c]["room"] = None

                log(f"🚫 {name} кикнул {target} из {rid}")
                for c in target_socks:
                    send_packet(c, {"type": "kicked", "room": rid,
                                    "text": "Вас исключили из чата"})
                broadcast_room(rid, {"type": "system", "text": f"{target} исключён"})
                send_users(rid)

            # ---------- РАЗБЛОКИРОВАТЬ ----------
            elif t == "unblock":
                target = ev.get("username")
                with lock:
                    rid = clients[sock]["room"]
                    if not rid or rid not in rooms:
                        continue
                    if rooms[rid]["owner_name"] != name:
                        continue
                    rooms[rid]["kicked"].discard(target)
                log(f"✅ {name} разблокировал {target} в {rid}")
                send_packet(sock, {"type": "system", "text": f"{target} разблокирован"})

            # ---------- УДАЛИТЬ ЧАТ ----------
            elif t == "delete_room":
                with lock:
                    rid = clients[sock]["room"]
                    if not rid or rid not in rooms:
                        continue
                    if rooms[rid]["owner_name"] != name:
                        send_packet(sock, {"type": "error",
                                           "text": "только владелец может удалить"})
                        continue
                    kicked_socks = [c for c, info in clients.items() if info["room"] == rid]
                    for c in kicked_socks:
                        clients[c]["room"] = None
                    del rooms[rid]

                log(f"🗑  {name} удалил чат {rid}")
                for c in kicked_socks:
                    send_packet(c, {"type": "room_deleted",
                                    "text": "Чат удалён владельцем"})
                broadcast_rooms_all()

            # ---------- ТЕКСТ ----------
            elif t == "chat":
                with lock:
                    rid = clients[sock]["room"]
                if not rid:
                    continue
                text = (ev.get("text") or "").strip()
                if not text:
                    continue
                out = {"type": "chat", "username": name, "text": text,
                       "room": rid, "time": now_str()}
                log(f"💬 [{rid}] {name}: {text}")
                push_history(rid, out)
                broadcast_room(rid, out, exclude=sock)

            # ---------- МЕДИА ----------
            elif t == "media":
                with lock:
                    rid = clients[sock]["room"]
                if not rid:
                    continue
                payload = ev.pop("_payload", b"")
                filename = ev.get("filename", "file")
                out = {"type": "media", "username": name, "filename": filename,
                       "size": len(payload), "room": rid, "time": now_str()}
                log(f"📎 [{rid}] {name}: {filename} ({len(payload)} байт)")
                push_history(rid, out)
                broadcast_room(rid, out, payload=payload, exclude=sock)

            # ---------- СПИСОК ЧАТОВ ----------
            elif t == "list_rooms":
                send_packet(sock, {"type": "rooms", "rooms": rooms_list()})

            elif t == "ping":
                send_packet(sock, {"type": "pong"})

            else:
                log(f"⚠  {name}: неизвестный type={t!r}")

    except Exception as e:
        log(f"⚠  Ошибка у {addr}: {type(e).__name__}: {e}")
    finally:
        with lock:
            info = clients.pop(sock, None)
        if info and info["room"]:
            broadcast_room(info["room"], {"type": "system",
                                          "text": f"{info['name']} отключился"})
            send_users(info["room"])
        broadcast_rooms_all()
        try:
            sock.close()
        except Exception:
            pass
        if name:
            log(f"❌ {name} отключился (онлайн: {len(clients)})")


def get_local_ips():
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except Exception:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ips.add(s.getsockname()[0])
        s.close()
    except Exception:
        pass
    return sorted(ips)


def check_port_free():
    test = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        test.bind(('0.0.0.0', PORT))
        test.close()
        return True
    except OSError:
        test.close()
        return False


def main():
    print("=" * 55)
    print("ChatHub СЕРВЕР")
    print(f"Порт: {PORT}")

    if not check_port_free():
        print(f"❌ Порт {PORT} занят! Закрой старый сервер.")
        sys.exit(1)

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        srv.bind((HOST, PORT))
    except OSError as e:
        print(f"❌ bind: {e}")
        sys.exit(1)
    srv.listen(10)

    print(f"✅ Слушаем на {HOST}:{PORT}")
    print("IP для клиентов:")
    for ip in get_local_ips():
        print(f"   → {ip}:{PORT}")
    print("Ждём подключений... (Ctrl+C — стоп)")
    print("=" * 55, flush=True)

    try:
        while True:
            c, a = srv.accept()
            threading.Thread(target=handle, args=(c, a), daemon=True).start()
    except KeyboardInterrupt:
        print(f"\n[{now_str()}] 🛑 Остановка...")
    finally:
        with lock:
            for c in list(clients):
                try:
                    c.close()
                except Exception:
                    pass
        srv.close()


if __name__ == "__main__":
    main()