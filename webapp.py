#!/usr/bin/env python3
"""Страница по кнопке «Сайт»: поиски и карточки объявлений."""

from __future__ import annotations

import json
import os
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import monitor

ROOT = Path(__file__).resolve().parent
PAGE = (ROOT / "web" / "index.html").read_bytes()
PORT = int(os.environ.get("WEBAPP_PORT", "8787"))


def token() -> str:
    monitor.load_env(monitor.ENV_PATH)
    current = os.environ.get("SITE_TOKEN", "").strip()
    if current:
        return current
    current = secrets.token_urlsafe(18)
    monitor.save_env_value("SITE_TOKEN", current)
    os.environ["SITE_TOKEN"] = current
    return current


def allowed(query: str) -> bool:
    got = parse_qs(query).get("k", [""])[0]
    return bool(got) and got == token()


def listings(conn) -> list[dict]:
    rows = conn.execute(
        """
        SELECT title, price_text, price, url, image, location, watch, description
        FROM seen
        WHERE url IS NOT NULL AND url != ''
        ORDER BY first_seen DESC
        LIMIT 40
        """
    ).fetchall()
    cards = []
    for title, price_text, price, url, image, location, watch, description in rows:
        cards.append(
            {
                "title": title or "Объявление",
                "price": price_text or (f"{price} ₽" if price else ""),
                "url": url,
                "image": image or "",
                "place": location or watch or "",
                "description": description or "",
            }
        )
    return cards


def state(reply: str = "") -> dict:
    interval, watches = monitor.load_watches(monitor.WATCHES_PATH)
    conn = monitor.connect()
    paused = monitor.meta_get(conn, "paused") == "1"
    quiet = monitor.meta_get(conn, "quiet") == "1"
    ads = listings(conn)
    status = monitor.status_text(conn, watches, paused).replace("Принял\n", "")
    conn.close()
    return {
        "ok": True,
        "reply": reply,
        "paused": paused,
        "quiet": quiet,
        "interval": interval,
        "status": status,
        "ads": ads,
        "watches": [{"name": watch.name, "price": monitor.price_line(watch)} for watch in watches],
    }


class App(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        return

    def send_json(self, payload: dict, status: int = 200) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path in {"/", "/index.html"}:
            if not allowed(parsed.query):
                self.send_response(401)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write("Открой сайт кнопкой в боте.".encode())
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(PAGE)))
            self.end_headers()
            self.wfile.write(PAGE)
            return
        if parsed.path == "/api/state":
            if not allowed(parsed.query):
                self.send_json({"error": "Не принял"}, 401)
                return
            self.send_json(state())
            return
        self.send_json({"error": "Не найдено"}, 404)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if not allowed(parsed.query):
            self.send_json({"error": "Не принял"}, 401)
            return
        length = int(self.headers.get("Content-Length", "0") or 0)
        try:
            body = json.loads(self.rfile.read(length).decode()) if length else {}
        except json.JSONDecodeError:
            body = {}
        conn = monitor.connect()
        try:
            reply = act(parsed.path, body, conn)
        finally:
            conn.close()
        if reply is None:
            self.send_json({"error": "Не принял"}, 400)
            return
        self.send_json(state(reply))


def act(path: str, body: dict, conn) -> str | None:
    interval, watches = monitor.load_watches(monitor.WATCHES_PATH)
    if path == "/api/add":
        found, reply = monitor.understand_many(str(body.get("text") or ""))
        if not found:
            return None
        for watch in found:
            if not any(item.url == watch.url for item in watches):
                watches.append(watch)
        monitor.save_watches(monitor.WATCHES_PATH, interval, watches)
        monitor.meta_set(conn, "force_check", "1")
        return reply
    if path == "/api/delete":
        index = body.get("index")
        if not isinstance(index, int) or index < 0 or index >= len(watches):
            return None
        removed = watches.pop(index)
        monitor.save_watches(monitor.WATCHES_PATH, interval, watches)
        return f"Удалил: {removed.name}"
    if path == "/api/pause":
        paused = monitor.meta_get(conn, "paused") != "1"
        monitor.meta_set(conn, "paused", "1" if paused else "0")
        return "Пауза" if paused else "Принял"
    if path == "/api/quiet":
        quiet = monitor.meta_get(conn, "quiet") != "1"
        monitor.meta_set(conn, "quiet", "1" if quiet else "0")
        return "Принял"
    if path == "/api/check":
        monitor.meta_set(conn, "force_check", "1")
        return "Принял"
    if path == "/api/cookie":
        cookie = str(body.get("cookie") or "").strip()
        if len(cookie) < 20 or "\n" in cookie:
            return None
        monitor.meta_set(conn, "avito_cookie", cookie)
        monitor.save_env_value("AVITO_COOKIE", cookie)
        monitor.meta_set(conn, "force_check", "1")
        return "Принял"
    return None


def main() -> None:
    server = ThreadingHTTPServer(("0.0.0.0", PORT), App)
    print(f"site http://0.0.0.0:{PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
