#!/usr/bin/env python3
"""Личный монитор поиска Авито с уведомлениями в Telegram.

Смотрит публичную выдачу по ссылке, которую ты сам открываешь в браузере.
Не решает капчу, не меняет IP и не вытаскивает телефоны продавцов.
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENV_PATH = ROOT / ".env"
WATCHES_PATH = ROOT / "watches.json"
STATE_PATH = ROOT / "state.db"
MSK = timezone(timedelta(hours=3))
MIN_INTERVAL = 15
UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)
ALLOWED_HOSTS = {"avito.ru", "www.avito.ru", "m.avito.ru"}
CITIES: list[tuple[str, str, str]] = [
    ("санкт петербург", "sankt-peterburg", "Санкт-Петербург"),
    ("нижний новгород", "nizhniy_novgorod", "Нижний Новгород"),
    ("ростов на дону", "rostov-na-donu", "Ростов-на-Дону"),
    ("набережные челны", "naberezhnye_chelny", "Набережные Челны"),
    ("петербург", "sankt-peterburg", "Санкт-Петербург"),
    ("питер", "sankt-peterburg", "Санкт-Петербург"),
    ("спб", "sankt-peterburg", "Санкт-Петербург"),
    ("москва", "moskva", "Москва"),
    ("мск", "moskva", "Москва"),
    ("казань", "kazan", "Казань"),
    ("новосибирск", "novosibirsk", "Новосибирск"),
    ("екатеринбург", "ekaterinburg", "Екатеринбург"),
    ("иркутск", "irkutsk", "Иркутск"),
    ("ангарск", "angarsk", "Ангарск"),
    ("братск", "bratsk", "Братск"),
    ("шелехов", "shelekhov", "Шелехов"),
    ("челябинск", "chelyabinsk", "Челябинск"),
    ("красноярск", "krasnoyarsk", "Красноярск"),
    ("краснодар", "krasnodar", "Краснодар"),
    ("воронеж", "voronezh", "Воронеж"),
    ("волгоград", "volgograd", "Волгоград"),
    ("самара", "samara", "Самара"),
    ("омск", "omsk", "Омск"),
    ("уфа", "ufa", "Уфа"),
    ("пермь", "perm", "Пермь"),
    ("тюмень", "tyumen", "Тюмень"),
    ("сочи", "sochi", "Сочи"),
    ("россия", "rossiya", "Россия"),
]
FILLER = {
    "а", "и", "но", "или", "если", "не", "верно", "неверно", "ввел", "ввела", "скажи",
    "что", "как", "ввести", "пожалуйста", "бот", "ищи", "найти", "хочу", "мне", "нужен",
    "нужна", "нужно", "руб", "рублей", "это", "так", "напиши", "принял", "понял", "город",
    "товар", "цена", "для", "меня", "очень", "быстро", "увед", "уведомление", "запятыми",
    "запятые", "лишние", "слова", "пример", "строка", "только", "одной", "строкой",
}
BLOCK_MARKERS = (
    "доступ ограничен",
    "проблема с ip",
    "подтвердите, что вы не робот",
    "captcha",
    "hcaptcha",
    "qrator",
)
EMPTY_MARKERS = ("ничего не найдено", "ничего не нашлось", "нет объявлений")
ADD_EXAMPLE = (
    "Напиши так. Лишнее убери.\n\n"
    "Город: Иркутск\n"
    "Товар: сноуборд\n"
    "Цена: до 15000\n"
    "Длина: до 150 см\n"
    "В этом же объявлении: ботинки 42, крепления"
)
PAGE_OPENS = 4

log = logging.getLogger("avito-notify")


@dataclass
class Listing:
    id: str
    title: str
    url: str
    price: int | None
    price_text: str
    location: str
    image: str | None
    published: datetime | None
    seller_id: str = ""
    description: str = ""


@dataclass
class Watch:
    name: str
    url: str
    max_price: int | None
    include: list[str]
    exclude: list[str]
    min_price: int | None = None
    max_age: str = ""
    max_length: int | None = None
    min_length: int | None = None
    same: list[str] = field(default_factory=list)


@dataclass
class FetchResult:
    items: list[Listing]
    status: int
    blocked: bool
    empty: bool
    parse_error: bool


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def save_env_value(key: str, value: str) -> None:
    lines = ENV_PATH.read_text(encoding="utf-8").splitlines() if ENV_PATH.exists() else []
    replaced = False
    out = []
    for line in lines:
        if line.startswith(f"{key}=") or line.startswith(f"{key} ="):
            out.append(f"{key}={value}")
            replaced = True
        else:
            out.append(line)
    if not replaced:
        if out and out[-1].strip():
            out.append("")
        out.append(f"{key}={value}")
    ENV_PATH.write_text("\n".join(out) + "\n", encoding="utf-8")


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(STATE_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS seen (
            watch TEXT NOT NULL,
            item_id TEXT NOT NULL,
            title TEXT,
            price INTEGER,
            first_seen INTEGER NOT NULL,
            url TEXT,
            image TEXT,
            location TEXT,
            price_text TEXT,
            PRIMARY KEY (watch, item_id)
        )
        """
    )
    for column, kind in (("url", "TEXT"), ("image", "TEXT"), ("location", "TEXT"), ("price_text", "TEXT"), ("description", "TEXT")):
        try:
            conn.execute(f"ALTER TABLE seen ADD COLUMN {column} {kind}")
        except sqlite3.OperationalError:
            pass
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS held (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            body TEXT NOT NULL,
            url TEXT,
            image TEXT,
            created INTEGER NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def meta_get(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else default


def meta_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    conn.commit()


def load_watches(path: Path) -> tuple[int, list[Watch]]:
    if not path.exists():
        return MIN_INTERVAL, []
    data = json.loads(path.read_text(encoding="utf-8"))
    interval = int(data.get("interval_seconds", MIN_INTERVAL))
    if interval < MIN_INTERVAL:
        log.warning("Интервал %s с слишком мал, ставлю %s с", interval, MIN_INTERVAL)
        interval = MIN_INTERVAL
    watches = []
    for raw in data.get("watches", []):
        url = str(raw.get("url", "")).strip()
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        if host not in ALLOWED_HOSTS:
            log.warning("Пропускаю ссылку не на avito.ru: %s", url)
            continue
        max_price = raw.get("max_price")
        watches.append(
            Watch(
                name=str(raw.get("name") or "Авито").strip(),
                url=with_newest_sort(url),
                max_price=int(max_price) if max_price not in (None, "") else None,
                include=[str(x).casefold() for x in raw.get("include") or [] if str(x).strip()],
                exclude=[str(x).casefold() for x in raw.get("exclude") or [] if str(x).strip()],
                min_price=int(raw["min_price"]) if raw.get("min_price") not in (None, "") else None,
                max_age=str(raw.get("max_age") or ""),
                max_length=int(raw["max_length"]) if raw.get("max_length") not in (None, "") else None,
                min_length=int(raw["min_length"]) if raw.get("min_length") not in (None, "") else None,
                same=[str(item).strip() for item in raw.get("same") or [] if str(item).strip()],
            )
        )
    return interval, watches


def save_watches(path: Path, interval: int, watches: list[Watch]) -> None:
    data = {
        "interval_seconds": interval,
        "watches": [
            {
                "name": watch.name,
                "url": watch.url,
                "max_price": watch.max_price,
                "include": watch.include,
                "exclude": watch.exclude,
                "min_price": watch.min_price,
                "max_age": watch.max_age,
                "max_length": watch.max_length,
                "min_length": watch.min_length,
                "same": watch.same,
            }
            for watch in watches
        ],
    }
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def with_newest_sort(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    if not any(key == "s" for key, _ in query):
        query.append(("s", "104"))
    query = [(key, value) for key, value in query if key != "p"]
    return urllib.parse.urlunsplit(
        (parts.scheme or "https", parts.netloc, parts.path, urllib.parse.urlencode(query), "")
    )


def fold(text: str) -> str:
    text = text.casefold().replace("ё", "е")
    text = re.sub(r"(\d)\s*[-–—]\s*(\d)", r"\1-\2", text)
    text = re.sub(r"(?<!\d)-(?!\d)", " ", text)
    text = re.sub(r"[^\w\s-]+", " ", text, flags=re.U)
    text = re.sub(r"(?<!\d)-|-(?!\d)", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def stem(word: str) -> str:
    for ending in ("ами", "ями", "ого", "ему", "ом", "ем", "ах", "ях", "ий", "ый", "ой", "ам", "ям", "у", "ю", "е", "и", "ы", "а", "я", "о", "ь"):
        if len(word) > len(ending) + 3 and word.endswith(ending):
            return word[: -len(ending)]
    return word


def avito_url_from(text: str) -> str | None:
    match = re.search(r"https?://(?:www\.|m\.)?avito\.ru/\S+", text, flags=re.I)
    if not match:
        return None
    return match.group(0).rstrip(").,]>\"'")


def find_city(text: str) -> tuple[str, str, str] | None:
    for alias, slug, title in sorted(CITIES, key=lambda item: len(item[0]), reverse=True):
        key = fold(alias)
        match = re.search(rf"(?:^| )({re.escape(key)})(?: |$)", text)
        if not match:
            continue
        rest = re.sub(r"\s+", " ", (text[: match.start(1)] + " " + text[match.end(1) :])).strip()
        return slug, title, rest
    stems = {stem(fold(alias)): (slug, title) for alias, slug, title in CITIES}
    words = text.split()
    for index, word in enumerate(words):
        known = stems.get(stem(word))
        if known and len(word) >= 4:
            rest = " ".join(words[:index] + words[index + 1 :])
            return known[0], known[1], rest
    return None


def take_price(text: str) -> tuple[int | None, str]:
    match = re.search(r"(?:^| )до (\d[\d ]{2,9})(?: |$)", text)
    if match:
        value = int(re.sub(r"\s+", "", match.group(1)))
        rest = re.sub(r"\s+", " ", (text[: match.start()] + " " + text[match.end() :])).strip()
        return value, rest
    match = re.search(r"(?:^| )(\d{4,9})(?: |$)", text)
    if match:
        value = int(match.group(1))
        rest = re.sub(r"\s+", " ", (text[: match.start(1)] + " " + text[match.end(1) :])).strip()
        return value, rest
    return None, text


def query_param(url: str, key: str) -> str:
    parts = urllib.parse.urlsplit(url)
    for name, value in urllib.parse.parse_qsl(parts.query, keep_blank_values=True):
        if name == key:
            return value
    return ""


def set_param(url: str, key: str, value: str | None) -> str:
    parts = urllib.parse.urlsplit(url)
    query = [(name, item) for name, item in urllib.parse.parse_qsl(parts.query, keep_blank_values=True) if name != key]
    if value is not None:
        query.append((key, value))
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(query), ""))


def needs_page(watch: Watch) -> bool:
    return bool(watch.same or watch.max_length or watch.min_length)


def price_line(watch: Watch) -> str:
    if watch.min_price and watch.max_price:
        return f"от {watch.min_price} до {watch.max_price}"
    if watch.min_price:
        return f"от {watch.min_price}"
    if watch.max_price:
        return f"до {watch.max_price}"
    return "любая"


def accepted_text(watch: Watch) -> str:
    parts = urllib.parse.urlsplit(watch.url)
    slug = parts.path.strip("/").split("/")[0]
    city = next((title for _alias, city_slug, title in CITIES if city_slug == slug), slug or "Авито")
    query = query_param(watch.url, "q") or watch.name
    lines = ["Принял", f"Город: {city}", f"Товар: {query}", f"Цена: {price_line(watch)}"]
    if watch.min_length and watch.max_length and watch.min_length != watch.max_length:
        lines.append(f"Длина: {watch.min_length}-{watch.max_length} см")
    elif watch.min_length and watch.max_length:
        lines.append(f"Длина: {watch.max_length} см")
    elif watch.max_length:
        lines.append(f"Длина: до {watch.max_length} см")
    elif watch.min_length:
        lines.append(f"Длина: от {watch.min_length} см")
    if watch.same:
        lines.append("В этом же объявлении: " + ", ".join(watch.same))
    if query_param(watch.url, "user") == "1":
        lines.append("только частник")
    if query_param(watch.url, "d") == "1":
        lines.append("с доставкой")
    custom = [word for word in watch.exclude if word not in {"чехол", "стекло", "запчаст"}]
    if watch.include:
        lines.append("Только: " + " ".join(watch.include))
    if custom:
        lines.append("Кроме: " + " ".join(custom))
    if watch.max_age == "hour":
        lines.append("Свежие: за час")
    elif watch.max_age == "today":
        lines.append("Свежие: за сегодня")
    if needs_page(watch):
        lines.append("Открою объявление и проверю описание.")
    return "\n".join(lines)


def find_cities(text: str) -> tuple[list[tuple[str, str]], str]:
    found: list[tuple[str, str]] = []
    rest = text
    while True:
        hit = find_city(rest)
        if not hit:
            break
        slug, title, rest = hit
        if (slug, title) not in found:
            found.append((slug, title))
    return found, rest


MEASURE_WORD = re.compile(
    r"^(?:см|сантиметр|мм|миллиметр|метр|м|кг|грамм|размер|дюйм)"
)
MONEY_RE = re.compile(
    r"(?:^| )(?:цена )?(до|от) (\d[\d ]{0,8})(?: ?(тысяч\w*|тыс\.?|к))?(?= |$)"
)


def take_money(text: str) -> tuple[int | None, int | None, str]:
    cap = floor = None
    cuts: list[tuple[int, int]] = []
    for match in MONEY_RE.finditer(text):
        after = text[match.end() :].strip()
        follow = after.split(" ", 1)[0] if after else ""
        unit = match.group(3)
        if not unit and follow and MEASURE_WORD.match(follow):
            continue
        value = int(re.sub(r"\s+", "", match.group(2)))
        if unit:
            value *= 1000
        if value < 100:
            continue
        kind = match.group(1)
        if kind == "до" and cap is None:
            cap = value
            cuts.append(match.span())
        elif kind == "от" and floor is None:
            floor = value
            cuts.append(match.span())
    rest = text
    for start, end in sorted(cuts, reverse=True):
        rest = rest[:start] + " " + rest[end:]
    return cap, floor, re.sub(r"\s+", " ", rest).strip()


def cut_span(text: str, start: int, end: int) -> str:
    return re.sub(r"\s+", " ", text[:start] + " " + text[end:]).strip()


def take_length_bounds(text: str) -> tuple[int | None, int | None, str]:
    match = re.search(r"(\d{2,3})\s*-\s*(\d{2,3})\s*(?:см|сантиметр\w*)", text)
    if not match:
        match = re.search(r"(?<!\d)(\d{2,3})\s*-\s*(\d{2,3})(?!\d)", text)
    if match:
        left, right = int(match.group(1)), int(match.group(2))
        if 70 <= left <= 220 and 70 <= right <= 220:
            return min(left, right), max(left, right), cut_span(text, *match.span())
    match = re.search(r"до (\d{2,3}) (?:см|сантиметр\w*)", text)
    if match:
        value = int(match.group(1))
        if 70 <= value <= 220:
            return None, value, cut_span(text, *match.span())
    match = re.search(r"от (\d{2,3}) (?:см|сантиметр\w*)", text)
    if match:
        value = int(match.group(1))
        if 70 <= value <= 220:
            return value, None, cut_span(text, *match.span())
    match = re.search(r"(?<![\d-])(\d{2,3}) (?:см|сантиметр\w*)", text)
    if match:
        value = int(match.group(1))
        if 70 <= value <= 220:
            return value, value, cut_span(text, *match.span())
    return None, None, text


def product_parts(text: str) -> list[str]:
    text = re.sub(r"^(?:и )+", "", text.strip())
    parts = [part.strip(" .") for part in re.split(r" и ", text)]
    parts = [part for part in parts if re.search(r"[a-zа-я]{3,}", part)]
    return parts or ([text] if text else [])


def stated_lengths_cm(text: str) -> list[int]:
    blob = fold(text)
    found: list[int] = []
    for match in re.finditer(r"(\d{2,3})\s*(?:см\b|сантиметр)", blob):
        value = int(match.group(1))
        if 70 <= value <= 220:
            found.append(value)
    for match in re.finditer(r"длин[аы]\w*\s*(\d{2,3})\b", blob):
        value = int(match.group(1))
        if 70 <= value <= 220:
            found.append(value)
    return found


def split_filters(text: str) -> tuple[str, list[str], list[str]]:
    parts = re.split(r"\b(только|кроме)\b", text)
    include: list[str] = []
    exclude: list[str] = []
    query_bits = [parts[0]]
    index = 1
    while index < len(parts):
        kind = parts[index]
        payload = parts[index + 1] if index + 1 < len(parts) else ""
        words = [word for word in payload.split() if word not in FILLER and word not in {"до", "от"}]
        if kind == "только":
            include.extend(words)
        else:
            exclude.extend(words)
        index += 2
    query = " ".join(word for word in " ".join(query_bits).split() if word not in FILLER and word not in {"до", "от"})
    return query, include, exclude


def prepare_query(part: str, snowboard: bool) -> tuple[str, int | None, int | None, list[str], list[str]]:
    min_length, max_length, part = take_length_bounds(part)
    part = re.sub(r"\bразмер\w*\b", " ", part)
    query, include, exclude = split_filters(part)
    if snowboard and query in {"крепление", "крепления", "крепы"} or (
        snowboard and query.startswith("крепление ")
    ):
        query = "крепления сноуборд" if query in {"крепление", "крепления", "крепы"} else "крепления " + query.split(" ", 1)[1]
        if "сноуборд" not in query:
            query = f"{query} сноуборд"
    elif snowboard and "ботинк" in query and "сноуборд" not in query:
        query = f"{query} сноуборд"
    elif query == "крепление":
        query = "крепления"
    if not any(word in query for word in ("чехол", "стекло", "запчаст")):
        exclude = ["чехол", "стекло", "запчаст", *exclude]
    return query, min_length, max_length, include, exclude


def dedupe(items: list[str]) -> list[str]:
    found: list[str] = []
    for item in items:
        if item and item not in found:
            found.append(item)
    return found


def is_companion_part(part: str) -> bool:
    return bool(re.search(r"ботин|обув|\bботы\b|крепл|\bкрепы\b|\bкрепа\b|\bкрепление", part))


def is_one_listing(text: str) -> bool:
    if any(mark in text for mark in ("комплект", "вместе", "в этом же")):
        return True
    if re.search(r"\bс \w{3,}", text):
        return True
    parts = product_parts(text)
    companions = [part for part in parts if is_companion_part(part)]
    return len(parts) >= 2 and len(companions) >= 1 and len(parts) - len(companions) <= 1


def show_word(word: str) -> str:
    for ending in ("ами", "ями"):
        if word.endswith(ending) and len(word) > len(ending) + 3:
            return word[: -len(ending)] + "и"
    for ending in ("ом", "ем"):
        if word.endswith(ending) and len(word) > len(ending) + 2:
            stem = word[: -len(ending)]
            if len(stem) >= 2 and stem[-1] not in "аеиоуыэюя" and stem[-2] not in "аеиоуыэюя":
                return stem[:-1] + "о" + stem[-1]
            return stem
    return word


def clean_need(part: str) -> str:
    folded = fold(part)
    folded = re.sub(r"\b(с|и|в|комплекте|размер\w*|это|до|от)\b", " ", folded)
    folded = re.sub(r"\s+", " ", folded).strip()
    if not folded or not re.search(r"[a-zа-я]{3,}", folded):
        return ""
    if re.search(r"ботин|обув|\bботы\b", folded):
        label = "ботинки"
    elif re.search(r"креп", folded):
        label = "крепления"
    else:
        words = [
            show_word(word)
            for word in folded.split()
            if not re.fullmatch(r"\d{2}", word) and not re.fullmatch(r"(?:xs|xl|s|m|l|s/m|m/l|l/xl)", word)
        ]
        label = " ".join(words)
    extra = ""
    span = re.search(r"(\d{2})\s*-\s*(\d{2})", folded)
    if span and 20 <= int(span.group(1)) <= 55 and 20 <= int(span.group(2)) <= 55:
        extra = f"{span.group(1)}-{span.group(2)}"
    else:
        number = re.search(r"\b(\d{2})\b", folded)
        if number and 20 <= int(number.group(1)) <= 55:
            extra = number.group(1)
        else:
            letter = re.search(r"\b(xs|xl|s/m|m/l|l/xl|s|m|l)\b", folded)
            if letter:
                extra = letter.group(1).upper()
    return f"{label} {extra}".strip()


def finish_same(text: str, query: str, same: list[str]) -> list[str]:
    same = dedupe(same)
    if "сноуборд" not in query and "сноуборд" not in text:
        return same
    if "комплект" not in text and "вместе" not in text:
        return same
    labels = " ".join(same)
    if not re.search(r"ботин|обув", labels):
        same.insert(0, "ботинки")
    if "креп" not in labels:
        same.append("крепления")
    return dedupe(same)


def default_exclude(query: str, same: list[str], exclude: list[str]) -> list[str]:
    blob = query + " " + " ".join(same)
    if any(word in blob for word in ("чехол", "стекло", "запчаст")):
        return exclude
    return ["чехол", "стекло", "запчаст", *exclude]


def parse_one(text: str) -> tuple[str, int | None, int | None, list[str], list[str], list[str]]:
    original = text
    min_length, max_length, text = take_length_bounds(text)
    text = re.sub(r"\b(в комплекте|комплект\w*|вместе)\b", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    main: list[str] = []
    same: list[str] = []
    for chunk in re.split(r"\bи\b|\bс\b", text):
        chunk = chunk.strip()
        if not chunk:
            continue
        if is_companion_part(chunk) or main:
            if not main and not is_companion_part(chunk):
                main.append(chunk)
                continue
            if not main:
                same.append(clean_need(chunk))
                continue
            if is_companion_part(chunk) or same or re.search(r"\bс\b", original):
                need = clean_need(chunk)
                if need and need not in {"сноуборд"}:
                    same.append(need)
                continue
        main.append(chunk)
    query, include, exclude = split_filters(" ".join(main))
    query = " ".join(
        word
        for word in query.split()
        if word not in {"до", "от", "см", "сантиметр", "сантиметра", "сантиметров", "сантиметры"}
    )
    same = finish_same(original, query, same)
    return query, min_length, max_length, include, default_exclude(query, same, exclude), same


def build_watch(
    slug: str,
    title: str,
    query: str,
    cap: int | None,
    floor: int | None,
    include: list[str],
    exclude: list[str],
    min_length: int | None,
    max_length: int | None,
    same: list[str],
) -> Watch:
    params = {"q": query, "s": "104"}
    if cap:
        params["pmax"] = str(cap)
    if floor:
        params["pmin"] = str(floor)
    link = with_newest_sort(f"https://www.avito.ru/{slug}?{urllib.parse.urlencode(params)}")
    name = f"{title} · {query}"
    if max_length and min_length and min_length != max_length:
        name += f" {min_length}-{max_length}"
    elif max_length:
        name += f" до {max_length}"
    if same:
        name += " · " + ", ".join(same)
    return Watch(name[:90], link, cap, include, exclude, floor, "", max_length, min_length, same)


def watches_from(
    cities: list[tuple[str, str]],
    query: str,
    cap: int | None,
    floor: int | None,
    include: list[str],
    exclude: list[str],
    min_length: int | None = None,
    max_length: int | None = None,
    same: list[str] | None = None,
) -> list[Watch]:
    return [
        build_watch(slug, title, query, cap, floor, include, exclude, min_length, max_length, list(same or []))
        for slug, title in cities
    ]


def accepted_many(watches: list[Watch]) -> str:
    if len(watches) == 1:
        return accepted_text(watches[0])
    lines = [f"Принял\nЦена: {price_line(watches[0])}", "Ищу отдельно:"]
    for index, watch in enumerate(watches, 1):
        query = query_param(watch.url, "q") or watch.name
        extra = f", не длиннее {watch.max_length} см" if watch.max_length else ""
        lines.append(f"{index}. {query}{extra}")
    return "\n".join(lines)


def understand_form(text: str) -> tuple[list[Watch], str] | None:
    if not re.search(r"(?im)^\s*(город|товар)\s*:", text):
        return None
    fields: dict[str, str] = {}
    raw_same = ""
    for line in text.splitlines():
        if ":" not in line:
            continue
        label, value = line.split(":", 1)
        key = fold(label)
        if key.startswith("в этом же"):
            raw_same = value
            continue
        fields[key] = value.strip()
    city_raw = fields.get("город", "")
    product_raw = fields.get("товар", "")
    if not city_raw or not product_raw:
        return [], "Не принял"
    cities, _rest = find_cities(fold(city_raw))
    if not cities:
        return [], "Не принял"
    cap, floor, _money_rest = take_money(fold(fields.get("цена", "")))
    min_length, max_length, _length_rest = take_length_bounds(fold(fields.get("длина", "")))
    same = dedupe(clean_need(bit) for bit in re.split(r"[,;]|\bи\b", raw_same))
    query, include, exclude = split_filters(fold(product_raw))
    if len(query) < 2:
        return [], "Не принял"
    exclude = default_exclude(query, same, exclude)
    watches = watches_from(cities, query, cap, floor, include, exclude, min_length, max_length, same)
    return watches, accepted_many(watches)


def understand_many(text: str) -> tuple[list[Watch], str]:
    formed = understand_form(text)
    if formed is not None:
        return formed
    url = avito_url_from(text)
    if url:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        if host not in ALLOWED_HOSTS:
            return [], "Не принял"
        watch = Watch(watch_name(url), with_newest_sort(url), price_cap_from(text), [], [])
        return [watch], accepted_text(watch)
    folded = fold(text)
    if not folded:
        return [], "Не принял"
    cities, rest = find_cities(folded)
    if not cities:
        return [], "Не принял"
    cap, floor, rest = take_money(rest)
    if is_one_listing(rest):
        query, min_length, max_length, include, exclude, same = parse_one(rest)
        if len(query) < 2:
            return [], "Не принял"
        watches = watches_from(cities, query, cap, floor, include, exclude, min_length, max_length, same)
        return watches, accepted_many(watches)
    snowboard = "сноуборд" in rest
    parts = product_parts(rest)
    specs = []
    for part in parts:
        query, min_length, max_length, include, exclude = prepare_query(part, snowboard)
        if len(query) < 2:
            continue
        specs.append((query, min_length, max_length, include, exclude))
    if not specs:
        return [], "Не принял"
    watches = []
    for slug, title in cities:
        for query, min_length, max_length, include, exclude in specs:
            watches.append(
                build_watch(slug, title, query, cap, floor, include, exclude, min_length, max_length, [])
            )
    return watches, accepted_many(watches)


def understand(text: str) -> tuple[Watch | None, str]:
    watches, reply = understand_many(text)
    return (watches[0] if watches else None), reply


def looks_like_cookie(text: str) -> bool:
    compact = text.strip()
    return len(compact) >= 80 and "=" in compact and ";" in compact and compact.count(" ") < 5


def watch_name(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qs(parts.query)
    if query.get("q"):
        return query["q"][0][:60]
    slug = urllib.parse.unquote(parts.path.strip("/").split("/")[-1])
    return slug.replace("-", " ").replace("_", " ")[:60] or "Авито"


def price_cap_from(text: str) -> int | None:
    cap, _floor, _rest = take_money(fold(text))
    return cap


def without_price_query(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    query = [
        (key, value)
        for key, value in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if key not in {"pmin", "pmax", "p"}
    ]
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(query), ""))


def page_url(url: str, page: int) -> str:
    if page <= 1:
        return url
    parts = urllib.parse.urlsplit(url)
    query = [(key, value) for key, value in urllib.parse.parse_qsl(parts.query, keep_blank_values=True) if key != "p"]
    query.append(("p", str(page)))
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(query), ""))


def fetch(url: str, cookie: str) -> tuple[int, str]:
    headers = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
        "Cache-Control": "no-cache",
        "Referer": "https://www.avito.ru/",
    }
    if cookie:
        headers["Cookie"] = cookie
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", "replace")
        return error.code, body


def blocked_text(status: int, body: str) -> bool:
    if status in {401, 403, 429, 439, 451}:
        return True
    sample = body[:4000].casefold()
    return any(marker in sample for marker in BLOCK_MARKERS)


def parse_price_text(text: str) -> int | None:
    digits = re.sub(r"[^\d]", "", text)
    if not digits:
        return None
    value = int(digits)
    return value if value < 10_000_000_000 else None


def format_price(value: int | None, text: str = "") -> str:
    if text:
        return text
    if value is None:
        return "цена не указана"
    return f"{value:,}".replace(",", " ") + " ₽"


def published_from(raw: object) -> datetime | None:
    if not isinstance(raw, (int, float)):
        return None
    stamp = float(raw)
    if stamp > 10_000_000_000:
        stamp /= 1000
    if stamp < 1_000_000_000:
        return None
    try:
        return datetime.fromtimestamp(stamp, MSK)
    except (OverflowError, OSError, ValueError):
        return None


def image_from(obj: dict) -> str | None:
    images = obj.get("images") or obj.get("gallery") or []
    if isinstance(images, dict):
        images = [images]
    if isinstance(images, list):
        for image in images:
            if isinstance(image, str) and image.startswith("http"):
                return image
            if isinstance(image, dict):
                best = None
                best_area = -1
                for key, value in image.items():
                    if not isinstance(value, str) or not value.startswith("http"):
                        continue
                    match = re.fullmatch(r"(\d+)x(\d+)", str(key))
                    area = int(match.group(1)) * int(match.group(2)) if match else 0
                    if area >= best_area:
                        best, best_area = value, area
                if best:
                    return best
    for key in ("imageUrl", "image"):
        value = obj.get(key)
        if isinstance(value, str) and value.startswith("http"):
            return value
    return None


def location_from(obj: dict) -> str:
    geo = obj.get("geo")
    if isinstance(geo, dict):
        address = geo.get("formattedAddress") or geo.get("address")
        if isinstance(address, str) and address.strip():
            return address.strip()
    location = obj.get("location")
    if isinstance(location, dict) and isinstance(location.get("name"), str):
        return location["name"].strip()
    if isinstance(location, str):
        return location.strip()
    address = obj.get("address")
    return address.strip() if isinstance(address, str) else ""


def clean_text(value: str) -> str:
    text = re.sub(r"<[^>]+>", " ", value)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def description_from(obj: dict) -> str:
    for key in ("description", "descriptionHtml", "humanDescription"):
        value = obj.get(key)
        if isinstance(value, str) and len(clean_text(value)) > 2:
            return clean_text(value)[:4000]
    return ""


PARAM_TITLES = ("длин", "размер", "комплект", "ботин", "креп", "рост", "ширин")


def param_lines(node: object) -> list[str]:
    lines: list[str] = []

    def walk(value: object) -> None:
        if isinstance(value, dict):
            title = value.get("title") or value.get("name")
            raw = value.get("description") if isinstance(value.get("description"), str) else value.get("value")
            if isinstance(title, str) and isinstance(raw, str) and len(raw) < 160:
                if any(mark in title.casefold() for mark in PARAM_TITLES):
                    lines.append(f"{clean_text(title)}: {clean_text(raw)}")
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(node)
    return lines


def html_description(body: str) -> str:
    patterns = (
        r'itemprop="description"[^>]*>(.*?)</',
        r'data-marker="item-view/item-description"[^>]*>(.*?)</div>',
        r'data-marker="item-description"[^>]*>(.*?)</div>',
    )
    for pattern in patterns:
        match = re.search(pattern, body, flags=re.I | re.S)
        if not match:
            continue
        text = clean_text(match.group(1))
        if len(text) > 15:
            return text[:4000]
    return ""


def listing_text(body: str) -> str:
    chunks: list[str] = []
    for blob in json_blobs(body):
        found: list[str] = []

        def walk(node: object) -> None:
            if isinstance(node, dict):
                text = description_from(node)
                if len(text) > 15:
                    found.append(text)
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)

        walk(blob)
        chunks.extend(found)
        chunks.extend(param_lines(blob))
    html_text = html_description(body)
    if html_text:
        chunks.append(html_text)
    unique: list[str] = []
    for chunk in chunks:
        if chunk and chunk not in unique:
            unique.append(chunk)
    return "\n".join(unique)[:4000]


def seller_from(obj: dict) -> str:
    for key in ("sellerId", "userId"):
        value = obj.get(key)
        if value:
            return str(value)
    user = obj.get("user") or obj.get("seller") or {}
    if isinstance(user, dict) and user.get("id"):
        return str(user["id"])
    return ""


def listing_from(obj: dict) -> Listing | None:
    title = obj.get("title")
    item_id = obj.get("id")
    if not isinstance(title, str) or len(title.strip()) < 3 or item_id is None:
        return None
    sid = str(item_id)
    if not sid.isdigit() or len(sid) < 8:
        return None
    url = obj.get("urlPath") or obj.get("url") or ""
    if not isinstance(url, str) or sid not in url:
        return None
    if url.startswith("//"):
        url = "https:" + url
    elif url.startswith("/"):
        url = "https://www.avito.ru" + url
    elif not url.startswith("http"):
        return None

    price = None
    price_text = ""
    detailed = obj.get("priceDetailed")
    if isinstance(detailed, dict):
        if isinstance(detailed.get("value"), (int, float)):
            price = int(detailed["value"])
        price_text = str(detailed.get("fullString") or detailed.get("string") or "")
    raw_price = obj.get("price")
    if price is None and isinstance(raw_price, (int, float)):
        price = int(raw_price)
    if price is None and isinstance(raw_price, dict) and isinstance(raw_price.get("value"), (int, float)):
        price = int(raw_price["value"])
        price_text = price_text or str(raw_price.get("formatted") or "")
    if price is None and price_text:
        price = parse_price_text(price_text)

    published = published_from(
        obj.get("sortTimeStamp") or obj.get("sortTime") or obj.get("publishedAt") or obj.get("time")
    )
    return Listing(
        id=sid,
        title=re.sub(r"\s+", " ", html.unescape(title)).strip(),
        url=url.split("?")[0],
        price=price,
        price_text=format_price(price, price_text.strip()),
        location=location_from(obj),
        image=image_from(obj),
        published=published,
        seller_id=seller_from(obj),
        description=description_from(obj),
    )


def walk_listings(node: object, found: list[Listing]) -> None:
    if isinstance(node, dict):
        item = listing_from(node)
        if item:
            found.append(item)
        for value in node.values():
            walk_listings(value, found)
    elif isinstance(node, list):
        for value in node:
            walk_listings(value, found)


def json_blobs(body: str) -> list[object]:
    blobs: list[object] = []
    patterns = (
        r'<script[^>]*type=["\']mime/invalid["\'][^>]*>(.*?)</script>',
        r'<script[^>]*data-mfe-state=["\']true["\'][^>]*>(.*?)</script>',
    )
    seen = set()
    for pattern in patterns:
        for match in re.finditer(pattern, body, flags=re.I | re.S):
            raw = html.unescape(match.group(1)).strip()
            if not raw or raw in seen:
                continue
            seen.add(raw)
            try:
                blobs.append(json.loads(raw))
            except json.JSONDecodeError:
                continue
    hydration = re.search(r"__staticRouterHydrationData\s*=\s*JSON\.parse\((.+?)\)\s*;", body, flags=re.S)
    if hydration:
        try:
            inner = json.loads(hydration.group(1))
            blobs.append(json.loads(inner) if isinstance(inner, str) else inner)
        except (json.JSONDecodeError, TypeError):
            pass
    stripped = body.lstrip()
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            blobs.append(json.loads(stripped))
        except json.JSONDecodeError:
            pass
    return blobs


def parse_dom(body: str) -> list[Listing]:
    items: list[Listing] = []
    for match in re.finditer(r'data-item-id="(\d{8,})"', body):
        chunk = body[match.start() : match.start() + 5000]
        title_match = re.search(
            r'data-marker="item-title"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
            chunk,
            flags=re.S,
        )
        if not title_match:
            continue
        href, title_html = title_match.group(1), title_match.group(2)
        title = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", title_html))).strip()
        price_match = re.search(r'data-marker="item-price[^"]*"[^>]*>(.*?)</', chunk, flags=re.S)
        price_text = ""
        if price_match:
            price_text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", price_match.group(1)))).strip()
        location_match = re.search(r'data-marker="item-address"[^>]*>(.*?)</', chunk, flags=re.S)
        location = ""
        if location_match:
            location = re.sub(
                r"\s+",
                " ",
                html.unescape(re.sub(r"<[^>]+>", "", location_match.group(1))),
            ).strip()
        if href.startswith("/"):
            href = "https://www.avito.ru" + href
        price = parse_price_text(price_text)
        items.append(
            Listing(
                id=match.group(1),
                title=title,
                url=href.split("?")[0],
                price=price,
                price_text=format_price(price, price_text),
                location=location,
                image=None,
                published=None,
            )
        )
    return items


def parse_listings(status: int, body: str) -> FetchResult:
    if blocked_text(status, body):
        return FetchResult([], status, True, False, False)
    found: list[Listing] = []
    for blob in json_blobs(body):
        walk_listings(blob, found)
    if not found:
        found = parse_dom(body)
    unique: dict[str, Listing] = {}
    for item in found:
        current = unique.get(item.id)
        if current is None or (current.price is None and item.price is not None):
            unique[item.id] = item
    items = list(unique.values())
    if items:
        return FetchResult(items, status, False, False, False)
    sample = body.casefold()
    if status == 200 and any(marker in sample for marker in EMPTY_MARKERS):
        return FetchResult([], status, False, True, False)
    return FetchResult([], status, False, False, True)


def price_in_range(watch: Watch, price: int | None) -> bool:
    if price is None:
        return True
    if watch.max_price is not None and price > watch.max_price:
        return False
    if watch.min_price is not None and price < watch.min_price:
        return False
    return True


def passes_text(watch: Watch, item: Listing, banned: set[str] | None = None) -> bool:
    title = item.title.casefold()
    if banned and item.seller_id and item.seller_id in banned:
        return False
    if watch.max_age and item.published is not None:
        age = (datetime.now(MSK) - item.published).total_seconds()
        limit = 3600 if watch.max_age == "hour" else 86400
        if age > limit:
            return False
    if any(word in title for word in watch.exclude):
        return False
    lengths = stated_lengths_cm(f"{item.title} {item.description}")
    if lengths and watch.max_length and any(length > watch.max_length for length in lengths):
        return False
    if lengths and watch.min_length and any(length < watch.min_length for length in lengths):
        return False
    for word in watch.include:
        if word.isdigit():
            if not re.search(rf"(?<!\d){re.escape(word)}(?!\d)", title):
                return False
        elif word not in title:
            return False
    return True


def keys_for(need: str) -> list[str]:
    folded = fold(need)
    if re.search(r"ботин|обув|\bботы\b", folded):
        return ["ботин", "обув", "боты"]
    if "креп" in folded:
        return ["крепл", "крепы", "крепа", "креплен"]
    keys: list[str] = []
    for word in folded.split():
        if word.isdigit() or word in FILLER or word in {"размер", "см", "до", "от"}:
            continue
        if re.fullmatch(r"(?:xs|xl|s|m|l|s/m|m/l|l/xl)", word):
            continue
        keys.append(word)
        stemmed = stem(word)
        if stemmed != word and len(stemmed) >= 3:
            keys.append(stemmed)
    return keys


def negated_at(text: str, start: int, end: int) -> bool:
    before = text[max(0, start - 28) : start]
    after = text[end : end + 28]
    if re.search(r"(без|нет|отдельно|не входит|не вход|не в комплекте)\s*$", before):
        return True
    if re.search(r"^\s*(нет|отдельно|не входит|не вход|не в комплекте)", after):
        return True
    if re.search(r"\bне\b(?:\s+\w+){0,2}\s*$", before):
        return True
    return False


def positive(text: str, keys: list[str]) -> bool:
    folded = fold(text)
    for key in keys:
        start = 0
        while True:
            index = folded.find(key, start)
            if index < 0:
                break
            if not negated_at(folded, index, index + len(key)):
                return True
            start = index + len(key)
    return False


def size_bounds(need: str) -> tuple[int | None, int | None]:
    folded = fold(need)
    span = re.search(r"(\d{2})\s*-\s*(\d{2})", folded)
    if span:
        left, right = int(span.group(1)), int(span.group(2))
        if 20 <= left <= 55 and 20 <= right <= 55:
            return min(left, right), max(left, right)
    number = re.search(r"\b(\d{2})\b", folded)
    if number and 20 <= int(number.group(1)) <= 55:
        value = int(number.group(1))
        return value, value
    return None, None


def letter_of(need: str) -> str:
    if size_bounds(need) != (None, None):
        return ""
    match = re.search(r"\b(xs|xl|s/m|m/l|l/xl|s|m|l)\b", fold(need))
    return match.group(1) if match else ""


def size_fits(text: str, low: int, high: int) -> bool:
    scrubbed = re.sub(r"\d{2,3}\s*(?:см|сантиметр\w*)", " ", fold(text))
    scrubbed = re.sub(r"\d{4,}", " ", scrubbed)
    for left, right in re.findall(r"(\d{2})\s*-\s*(\d{2})", scrubbed):
        start, end = int(left), int(right)
        if start > end:
            start, end = end, start
        if start <= high and end >= low:
            return True
    return any(low <= int(number) <= high for number in re.findall(r"(?<!\d)(\d{2})(?!\d)", scrubbed))


def letter_fits(text: str, letter: str) -> bool:
    tokens = set(re.findall(r"\b(?:xs|xl|xxl|s/m|m/l|l/xl|s|m|l)\b", fold(text)))
    wanted = letter.casefold()
    if wanted in tokens:
        return True
    return any(wanted in token.split("/") for token in tokens)


def need_ok(text: str, need: str) -> bool:
    keys = keys_for(need)
    if not keys or not positive(text, keys):
        return False
    low, high = size_bounds(need)
    if low is not None and high is not None and not size_fits(text, low, high):
        return False
    letter = letter_of(need)
    if letter and not letter_fits(text, letter):
        return False
    return True


def board_length(text: str) -> int | None:
    lengths = stated_lengths_cm(text)
    return max(lengths) if lengths else None


def length_ok(watch: Watch, item: Listing) -> bool:
    if watch.max_length is None and watch.min_length is None:
        return True
    length = board_length(f"{item.title}\n{item.description}")
    if length is None:
        return False
    if watch.max_length is not None and length > watch.max_length:
        return False
    if watch.min_length is not None and length < watch.min_length:
        return False
    return True


def detail_ok(watch: Watch, item: Listing) -> bool:
    blob = f"{item.title}\n{item.description}"
    return length_ok(watch, item) and all(need_ok(blob, need) for need in watch.same)


def wanted(watch: Watch, item: Listing, banned: set[str] | None = None) -> bool:
    return passes_text(watch, item, banned) and price_in_range(watch, item.price)


def classify_alert(watch: Watch, item: Listing, seen: bool, previous: int | None) -> str:
    """new — только появилось в диапазоне; range — цена вошла в диапазон; drop — подешевело; quiet — молчать."""
    in_range = price_in_range(watch, item.price)
    if not seen:
        return "new" if in_range else "quiet"
    if in_range and previous is not None and not price_in_range(watch, previous):
        return "range"
    if (
        in_range
        and previous is not None
        and item.price is not None
        and item.price < previous
        and previous - item.price >= max(100, previous // 100)
    ):
        return "drop"
    return "quiet"


def current_cookie(conn: sqlite3.Connection) -> str:
    saved = meta_get(conn, "avito_cookie", "").strip()
    if saved:
        return saved
    return os.environ.get("AVITO_COOKIE", "").strip()


def banned_sellers(conn: sqlite3.Connection) -> set[str]:
    try:
        return set(json.loads(meta_get(conn, "banned_sellers", "[]")))
    except json.JSONDecodeError:
        return set()


def quiet_now(conn: sqlite3.Connection) -> bool:
    if meta_get(conn, "quiet") != "1":
        return False
    hour = datetime.now(MSK).hour
    return hour >= 23 or hour < 8


def ban_seller(conn: sqlite3.Connection, seller_id: str) -> None:
    current = banned_sellers(conn)
    current.add(seller_id)
    meta_set(conn, "banned_sellers", json.dumps(sorted(current), ensure_ascii=False))


def ago(moment: datetime | None) -> str:
    if moment is None:
        return ""
    seconds = int((datetime.now(MSK) - moment).total_seconds())
    if seconds < 0:
        seconds = 0
    if seconds < 60:
        return f"{seconds} сек назад"
    if seconds < 3600:
        return f"{seconds // 60} мин назад"
    if seconds < 86400:
        return f"{seconds // 3600} ч назад"
    return moment.strftime("%d.%m %H:%M")


class Telegram:
    def __init__(self, token: str, chat_id: str):
        self.token = token
        self.chat_id = chat_id
        self.offset = 0
        self.paused = False
        self.quiet = False
        self.pending = ""

    def call(self, method: str, **params: object) -> dict:
        payload = {key: value for key, value in params.items() if value is not None}
        data = urllib.parse.urlencode(payload).encode()
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{self.token}/{method}",
            data=data,
            method="POST",
        )
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(request, timeout=20) as response:
                    body = json.loads(response.read().decode())
                break
            except urllib.error.HTTPError as error:
                detail = error.read().decode("utf-8", "replace")
                raise RuntimeError(f"Telegram {method} → {error.code}: {detail[:300]}") from error
            except (urllib.error.URLError, TimeoutError) as error:
                last_error = error
                time.sleep(2)
        else:
            raise RuntimeError(f"Telegram {method}: {last_error}") from last_error
        if not body.get("ok"):
            raise RuntimeError(f"Telegram {method}: {body}")
        return body

    def buttons(self, url: str | None = None, extra: list | None = None) -> str:
        rows: list[list[dict[str, str]]] = []
        if url:
            rows.append([{"text": "Открыть на Авито", "url": url}])
        if extra:
            rows.extend(extra)
        rows.append([{"text": "Добавить поиск", "callback_data": "add"}])
        rows.append([{"text": "Мои поиски", "callback_data": "list"}])
        rows.append([{"text": "Проверить сейчас", "callback_data": "check"}])
        site = os.environ.get("SITE_URL", "").strip()
        if site:
            rows.append([{"text": "Сайт", "url": site}])
        return json.dumps({"inline_keyboard": rows}, ensure_ascii=False)

    def send(
        self,
        text: str,
        url: str | None = None,
        image: str | None = None,
        extra: list | None = None,
        menu: bool = True,
    ) -> None:
        markup = self.buttons(url, extra) if menu else json.dumps({"inline_keyboard": extra or []}, ensure_ascii=False)
        self.call(
            "sendMessage",
            chat_id=self.chat_id,
            text=text[:4000],
            parse_mode="HTML",
            disable_web_page_preview="true",
            reply_markup=markup,
        )
        if not image:
            return
        try:
            self.call(
                "sendPhoto",
                chat_id=self.chat_id,
                photo=image,
                caption=text[:1000],
                parse_mode="HTML",
            )
        except (RuntimeError, urllib.error.URLError, TimeoutError) as error:
            log.info("Фото не ушло, текст уже отправлен: %s", error)

    def show_list(self, watches: list[Watch]) -> None:
        if not watches:
            self.send("Поисков пока нет. Нажми «Добавить поиск» и напиши товар.")
            return
        lines = []
        extra = []
        for index, watch in enumerate(watches):
            flags = []
            if query_param(watch.url, "user") == "1":
                flags.append("частник")
            if query_param(watch.url, "d") == "1":
                flags.append("доставка")
            if watch.max_age == "hour":
                flags.append("за час")
            elif watch.max_age == "today":
                flags.append("за сегодня")
            flag = f", {', '.join(flags)}" if flags else ""
            lines.append(f"{index + 1}. {esc(watch.name)}\n   {esc(price_line(watch))}{esc(flag)}")
            extra.append([{"text": f"Настроить {index + 1}", "callback_data": f"cfg:{index}"}])
        pause = "Снова включить" if self.paused else "Пауза"
        quiet = "Тишина: вкл" if self.quiet else "Тишина 23–8"
        extra.append(
            [
                {"text": pause, "callback_data": "resume" if self.paused else "pause"},
                {"text": quiet, "callback_data": "quiet"},
            ]
        )
        extra.append(
            [
                {"text": "Как дела", "callback_data": "status"},
                {"text": "Авито молчит", "callback_data": "cookie"},
            ]
        )
        self.send("Мои поиски:\n" + "\n".join(lines), extra=extra)

    def show_settings(self, watch: Watch, index: int) -> None:
        age_label = {"hour": "час", "today": "сегодня"}.get(watch.max_age, "все")
        extra = [
            [
                {"text": "Частник", "callback_data": f"priv:{index}"},
                {"text": "Доставка", "callback_data": f"ship:{index}"},
            ],
            [
                {"text": f"Свежие: {age_label}", "callback_data": f"age:{index}"},
                {"text": "Цена от", "callback_data": f"min:{index}"},
            ],
            [{"text": "Изменить цену", "callback_data": f"price:{index}"}],
            [{"text": "Удалить", "callback_data": f"del:{index}"}],
            [{"text": "Назад", "callback_data": "list"}],
        ]
        self.send(accepted_text(watch), extra=extra, menu=False)

    def poll(self, conn: sqlite3.Connection, watches: list[Watch], interval: int) -> str | None:
        """Читает сообщения и нажатия кнопок."""
        body = self.call(
            "getUpdates",
            offset=self.offset,
            timeout=0,
            allowed_updates=json.dumps(["message", "callback_query"]),
        )
        action = None
        for update in body.get("result", []):
            self.offset = int(update["update_id"]) + 1
            if update.get("callback_query"):
                pressed = self.on_button(update["callback_query"], conn, watches, interval)
                if pressed:
                    action = pressed
                continue
            message = update.get("message") or {}
            text = (message.get("text") or "").strip()
            chat = message.get("chat") or {}
            chat_id = str(chat.get("id") or "")
            if not chat_id or not text:
                continue
            if chat_id != self.chat_id:
                self.chat_id = chat_id
                os.environ["TELEGRAM_CHAT_ID"] = chat_id
                save_env_value("TELEGRAM_CHAT_ID", chat_id)
                meta_set(conn, "chat_id", chat_id)
            command = text.split()[0].split("@")[0] if text.startswith("/") else ""
            if command == "/start":
                self.send(ADD_EXAMPLE)
                continue
            if command == "/status":
                action = "status"
                continue
            if command == "/pause":
                action = "pause"
                continue
            if command == "/resume":
                action = "resume"
                continue
            if command in {"/list", "/watches"}:
                self.show_list(watches)
                continue
            if self.pending == "cookie" or looks_like_cookie(text):
                save_env_value("AVITO_COOKIE", text.strip())
                os.environ["AVITO_COOKIE"] = text.strip()
                self.pending = ""
                self.send("Принял\nCookie сохранён. Проверяю Авито твоей сессией.")
                action = "added"
                continue
            if self.pending.startswith("price:") or self.pending.startswith("min:"):
                if self.apply_price(text, watches, interval):
                    action = "added"
                continue
            added = self.add_watch(text, watches, interval)
            if added:
                action = "added"
        meta_set(conn, "tg_offset", str(self.offset))
        return action

    def on_button(self, query: dict, conn: sqlite3.Connection, watches: list[Watch], interval: int) -> str | None:
        data = str(query.get("data") or "")
        chat = (query.get("message") or {}).get("chat") or {}
        chat_id = str(chat.get("id") or "")
        if chat_id:
            self.chat_id = chat_id
        self.call("answerCallbackQuery", callback_query_id=query.get("id"))
        if data == "check":
            self.send("Проверяю сейчас.")
            return "check"
        if data == "status":
            return "status"
        if data == "add":
            self.pending = ""
            self.send(ADD_EXAMPLE)
            return None
        if data == "cookie":
            self.pending = "cookie"
            self.send(
                "Открой поиск в Chrome, где объявления видны.\n"
                "F12 → Сеть → обнови страницу → документ avito.ru → заголовок cookie.\n"
                "Пришли сюда только значение cookie, одним сообщением.",
                menu=False,
            )
            return None
        if data == "quiet":
            self.quiet = not self.quiet
            meta_set(conn, "quiet", "1" if self.quiet else "0")
            self.send("Принял\nТишина 23–8 включена." if self.quiet else "Принял\nТишина выключена.")
            return "resume" if not self.quiet else None
        if data.startswith("cfg:"):
            index = self.watch_index(data, watches)
            if index is None:
                self.send("Не принял")
                return None
            self.show_settings(watches[index], index)
            return None
        if data == "list" or data == "cancel":
            self.pending = ""
            self.show_list(watches)
            return None
        if data == "pause":
            self.paused = True
            meta_set(conn, "paused", "1")
            self.send("Пауза")
            return "pause"
        if data == "resume":
            self.paused = False
            meta_set(conn, "paused", "0")
            self.send("Принял")
            return "resume"
        if data.startswith("del:"):
            index = self.watch_index(data, watches)
            if index is None:
                self.send("Не принял")
                return None
            self.send(
                f"Удалить «{esc(watches[index].name)}»?",
                extra=[
                    [{"text": "Да, удалить", "callback_data": f"yesdel:{index}"}],
                    [{"text": "Отмена", "callback_data": "cancel"}],
                ],
                menu=False,
            )
            return None
        if data.startswith("yesdel:"):
            index = self.watch_index(data, watches)
            if index is None:
                self.send("Не принял")
                return None
            removed = watches.pop(index)
            save_watches(WATCHES_PATH, interval, watches)
            self.send(f"Удалил: {esc(removed.name)}")
            return None
        if data.startswith("priv:") or data.startswith("ship:"):
            index = self.watch_index(data, watches)
            if index is None:
                self.send("Не принял")
                return None
            key = "user" if data.startswith("priv:") else "d"
            current = query_param(watches[index].url, key)
            watches[index].url = set_param(watches[index].url, key, None if current == "1" else "1")
            save_watches(WATCHES_PATH, interval, watches)
            self.show_settings(watches[index], index)
            return "added"
        if data.startswith("price:") or data.startswith("min:"):
            index = self.watch_index(data, watches)
            if index is None:
                self.send("Не принял")
                return None
            self.pending = data
            prompt = "новую максимальную цену" if data.startswith("price:") else "минимальную цену"
            self.send(f"Напиши {prompt} числом, например 45000. Чтобы убрать — пришли 0.", menu=False)
            return None
        if data.startswith("age:"):
            index = self.watch_index(data, watches)
            if index is None:
                self.send("Не принял")
                return None
            order = ["", "hour", "today"]
            current = watches[index].max_age if watches[index].max_age in order else ""
            watches[index].max_age = order[(order.index(current) + 1) % len(order)]
            save_watches(WATCHES_PATH, interval, watches)
            self.show_settings(watches[index], index)
            return None
        if data.startswith("ban:"):
            seller_id = data.split(":", 1)[1]
            if not seller_id:
                self.send("Не принял")
                return None
            ban_seller(conn, seller_id)
            self.send("Принял\nЭтого продавца больше не пришлю.")
            return None
        self.send("Не принял")
        return None

    def watch_index(self, data: str, watches: list[Watch]) -> int | None:
        try:
            index = int(data.split(":", 1)[1])
        except (IndexError, ValueError):
            return None
        if index < 0 or index >= len(watches):
            return None
        return index

    def apply_price(self, text: str, watches: list[Watch], interval: int) -> bool:
        kind = self.pending
        index = self.watch_index(kind, watches)
        self.pending = ""
        if index is None:
            self.send("Не принял")
            return False
        digits = re.sub(r"[^\d]", "", text)
        if not digits:
            self.send("Не принял")
            return False
        price = int(digits)
        watch = watches[index]
        if kind.startswith("min:"):
            watch.min_price = None if price == 0 else price
            watch.url = set_param(watch.url, "pmin", None if price == 0 else str(price))
        else:
            watch.max_price = None if price == 0 else price
            watch.url = set_param(watch.url, "pmax", None if price == 0 else str(price))
        save_watches(WATCHES_PATH, interval, watches)
        self.show_settings(watch, index)
        return True

    def add_watch(self, text: str, watches: list[Watch], interval: int) -> bool:
        found, reply = understand_many(text)
        if not found:
            self.send("Не принял")
            return False
        added = False
        for watch in found:
            if any(same_search(item, watch) for item in watches):
                continue
            watches.append(watch)
            added = True
        save_watches(WATCHES_PATH, interval, watches)
        self.send(reply)
        return added


def esc(value: str) -> str:
    return html.escape(value, quote=False)


def proof(watch: Watch, item: Listing) -> str:
    if not needs_page(watch):
        return ""
    text = item.description.strip()
    if not text:
        return ""
    for part in re.split(r"(?<=[.!?])\s+|\n", text):
        if stated_lengths_cm(part) or any(need_ok(part, need) for need in watch.same):
            snippet = re.sub(r"\s+", " ", part).strip()
            if len(snippet) > 160:
                snippet = snippet[:160] + "…"
            return snippet
    snippet = re.sub(r"\s+", " ", text).strip()
    if len(snippet) > 160:
        snippet = snippet[:160] + "…"
    return snippet


def message_for(watch: Watch, item: Listing, kind: str, old_price: int | None = None) -> str:
    if kind == "range" and old_price is not None and item.price is not None:
        head = f"💰 Цена вошла в диапазон · {esc(watch.name)}"
        price_line = f"было {format_price(old_price)} → стало {esc(item.price_text)}"
    elif kind == "drop" and old_price is not None and item.price is not None:
        head = f"📉 Цена снизилась · {esc(watch.name)}"
        price_line = f"было {format_price(old_price)} → стало {esc(item.price_text)}"
    else:
        head = f"🆕 Новое · {esc(watch.name)}"
        price_line = esc(item.price_text)
    lines = [head, "", f"<b>{esc(item.title)}</b>", price_line]
    if item.location:
        lines.append(esc(item.location))
    when = ago(item.published)
    if when:
        lines.append(esc(when))
    quote = proof(watch, item)
    if quote:
        lines.append("")
        lines.append("В описании: " + esc(quote))
    lines.append("")
    lines.append(esc(item.url))
    return "\n".join(lines)


def known_price(conn: sqlite3.Connection, watch: str, item_id: str) -> int | None:
    row = conn.execute(
        "SELECT price FROM seen WHERE watch = ? AND item_id = ?",
        (watch, item_id),
    ).fetchone()
    if row is None:
        return None
    return row[0]


def with_description(item: Listing, text: str) -> Listing:
    return Listing(
        item.id,
        item.title,
        item.url,
        item.price,
        item.price_text,
        item.location,
        item.image,
        item.published,
        item.seller_id,
        text[:4000],
    )


def enrich_description(item: Listing, cookie: str) -> Listing:
    if len(item.description) > 80:
        return item
    status, body = fetch(item.url, cookie)
    if blocked_text(status, body):
        return item
    text = listing_text(body) or item.description
    if len(text) <= len(item.description):
        return item
    return with_description(item, text)


def read_listing(item: Listing, cookie: str) -> tuple[Listing, str]:
    status, body = fetch(item.url, cookie)
    if blocked_text(status, body) or status in {401, 403, 429, 439, 451}:
        return item, "block"
    text = listing_text(body)
    if len(text) < 15:
        return item, "missing"
    return with_description(item, text), "ok"


def remember(conn: sqlite3.Connection, watch: str, item: Listing) -> None:
    conn.execute(
        """
        INSERT INTO seen(watch, item_id, title, price, first_seen, url, image, location, price_text, description)
        VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(watch, item_id) DO UPDATE SET
            title = excluded.title,
            price = COALESCE(excluded.price, seen.price),
            url = COALESCE(excluded.url, seen.url),
            image = COALESCE(excluded.image, seen.image),
            location = COALESCE(excluded.location, seen.location),
            price_text = COALESCE(excluded.price_text, seen.price_text),
            description = COALESCE(excluded.description, seen.description)
        """,
        (
            watch,
            item.id,
            item.title,
            item.price,
            int(time.time()),
            item.url,
            item.image,
            item.location,
            item.price_text,
            item.description,
        ),
    )


def redirect_target(body: str) -> str:
    for blob in json_blobs(body):
        data = (blob.get("loaderData") or {}).get("data") if isinstance(blob, dict) else None
        if not isinstance(data, dict) or not data.get("redirected"):
            continue
        url = data.get("url")
        if not isinstance(url, str) or not url:
            continue
        if url.startswith("/"):
            return "https://www.avito.ru" + url
        if url.startswith("http"):
            return url
    return ""


def catalog_fetch(url: str, cookie: str) -> tuple[int, str]:
    status, body = fetch(url, cookie)
    if blocked_text(status, body):
        return status, body
    parsed = parse_listings(status, body)
    if parsed.items or parsed.empty:
        return status, body
    target = redirect_target(body)
    if not target or target == url:
        return status, body
    return fetch(target, cookie)


def collect(watch: Watch, cookie: str) -> FetchResult:
    merged: dict[str, Listing] = {}
    last = FetchResult([], 0, False, False, True)
    urls = [watch.url]
    wide = without_price_query(watch.url)
    if wide != watch.url and (watch.min_price or watch.max_price):
        urls.append(wide)
    for index, url in enumerate(urls):
        if index:
            time.sleep(1.2)
        status, body = catalog_fetch(page_url(url, 1), cookie)
        last = parse_listings(status, body)
        if last.blocked or last.parse_error:
            if not merged:
                return last
            break
        for item in last.items:
            current = merged.get(item.id)
            if current is None or (current.price is None and item.price is not None):
                merged[item.id] = item
    return FetchResult(list(merged.values()), last.status, False, not merged and last.empty, False)


def deliver(conn: sqlite3.Connection, telegram: Telegram, item: Listing, text: str, url: str, image: str | None) -> None:
    extra = None
    if item.seller_id and re.fullmatch(r"[A-Za-z0-9_-]{1,40}", item.seller_id):
        extra = [[{"text": "Больше не от этого", "callback_data": f"ban:{item.seller_id}"}]]
    if quiet_now(conn):
        conn.execute(
            "INSERT INTO held(body, url, image, created) VALUES(?, ?, ?, ?)",
            (text, url, image or "", int(time.time())),
        )
        return
    telegram.send(text, url, image, extra=extra)


def status_text(conn: sqlite3.Connection, watches: list[Watch], paused: bool) -> str:
    last_ok = meta_get(conn, "last_ok", "")
    if last_ok.isdigit():
        when = datetime.fromtimestamp(int(last_ok), MSK).strftime("%d.%m %H:%M")
        ok_line = f"Последний удачный запрос: {when}"
    else:
        ok_line = "Удачных запросов ещё не было"
    start = datetime.now(MSK).replace(hour=0, minute=0, second=0, microsecond=0)
    count = conn.execute("SELECT COUNT(*) FROM seen WHERE first_seen >= ?", (int(start.timestamp()),)).fetchone()[0]
    names = "\n".join(f"{index}. {esc(watch.name)}" for index, watch in enumerate(watches, 1)) or "поисков нет"
    state = "Пауза" if paused else "Слежу"
    return f"Принял\n{ok_line}\nНовых за сегодня: {count}\n{state}\n{names}"


def flush_held(conn: sqlite3.Connection, telegram: Telegram) -> None:
    if quiet_now(conn) or not telegram.chat_id:
        return
    rows = conn.execute("SELECT body FROM held ORDER BY id").fetchall()
    if not rows:
        return
    lines = [f"{index}. {row[0]}" for index, row in enumerate(rows, 1)]
    telegram.send("Пока была тишина:\n\n" + "\n\n".join(lines)[:3500])
    conn.execute("DELETE FROM held")
    conn.commit()


def already_seen(conn: sqlite3.Connection, watch: str, item_id: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM seen WHERE watch = ? AND item_id = ?",
            (watch, item_id),
        ).fetchone()
        is not None
    )


def same_search(left: Watch, right: Watch) -> bool:
    return (
        left.url == right.url
        and left.max_price == right.max_price
        and left.min_price == right.min_price
        and left.max_length == right.max_length
        and left.min_length == right.min_length
        and left.same == right.same
        and left.include == right.include
        and left.exclude == right.exclude
    )


def handle_watch(
    conn: sqlite3.Connection,
    telegram: Telegram | None,
    watch: Watch,
    cookie: str,
    notify: bool,
) -> str:
    result = collect(watch, cookie)
    if result.blocked:
        return f"{watch.name}: Авито не отдал выдачу (код {result.status})"
    if result.parse_error:
        return f"{watch.name}: выдача пришла, но карточки не разобрал"
    seeded = meta_get(conn, f"seeded:{watch.name}") == "1"
    fresh = drops = entered = sent = opens = waiting = 0
    banned = banned_sellers(conn)
    blocked_page = False
    matched = [item for item in result.items if passes_text(watch, item, banned)]

    if not seeded and not needs_page(watch):
        in_range = [item for item in matched if price_in_range(watch, item.price)]
        newest = sorted(in_range, key=lambda item: item.published or datetime.min.replace(tzinfo=MSK), reverse=True)
        shown = []
        for item in newest[:3]:
            if len(item.description) < 80:
                item = enrich_description(item, cookie)
            shown.append(item)
            if notify and telegram and telegram.chat_id:
                deliver(conn, telegram, item, message_for(watch, item, "new"), item.url, item.image)
                sent += 1
        by_id = {card.id: card for card in shown}
        for item in matched:
            remember(conn, watch.name, by_id.get(item.id, item))
        meta_set(conn, f"seeded:{watch.name}", "1")
        conn.commit()
        return f"{watch.name}: в выдаче {len(matched)}, сразу прислал {sent}"

    if not seeded:
        meta_set(conn, f"seeded:{watch.name}", "1")

    pending: list[tuple[Listing, str, int | None]] = []
    for item in matched:
        previous = known_price(conn, watch.name, item.id)
        seen = already_seen(conn, watch.name, item.id)
        kind = classify_alert(watch, item, seen, previous)
        if kind == "quiet":
            if seen or not needs_page(watch) or not price_in_range(watch, item.price):
                remember(conn, watch.name, item)
            continue
        pending.append((item, kind, previous))
    pending.sort(key=lambda row: row[0].published or datetime.min.replace(tzinfo=MSK), reverse=True)

    for item, kind, previous in pending:
        if needs_page(watch):
            if opens >= PAGE_OPENS or blocked_page:
                waiting += 1
                continue
            item, state = read_listing(item, cookie)
            opens += 1
            time.sleep(1.2)
            if state == "block":
                blocked_page = True
                waiting += 1
                continue
            if state == "missing" or not detail_ok(watch, item):
                remember(conn, watch.name, item)
                continue
        elif opens < 2 and len(item.description) < 80:
            item = enrich_description(item, cookie)
            opens += 1
        if kind == "new":
            fresh += 1
        elif kind == "range":
            entered += 1
        elif kind == "drop":
            drops += 1
        if notify and telegram and telegram.chat_id:
            deliver(conn, telegram, item, message_for(watch, item, kind, previous), item.url, item.image)
            sent += 1
        remember(conn, watch.name, item)
    conn.commit()
    if needs_page(watch):
        return (
            f"{watch.name}: в выдаче {len(matched)}, открыл {opens}, "
            f"подошло {sent}, ещё {waiting}"
        )
    return f"{watch.name}: в выдаче {len(result.items)}, новых {fresh}, в диапазоне {entered}, подешевело {drops}"


def self_test() -> None:
    sample = """
    <script type="mime/invalid" data-mfe-state="true">
    {"loaderData":{"data":{"catalog":{"items":[
      {"id":1234567890,"title":"iPhone 13 128 ГБ","urlPath":"/moskva/telefony/iphone_13_128_gb_1234567890",
       "description":"Состояние отличное, полный комплект.","priceDetailed":{"value":25000,"string":"25 000 ₽"},"location":{"name":"Москва"},
       "images":[{"636x476":"https://example.com/a.jpg"}],"sortTimeStamp":1700000000},
      {"id":99,"title":"Баннер","urlPath":"/promo"}
    ]}}}}
    </script>
    """
    result = parse_listings(200, sample)
    assert not result.blocked and not result.parse_error, result
    assert len(result.items) == 1, result.items
    item = result.items[0]
    assert item.id == "1234567890"
    assert item.price == 25000
    assert item.url.endswith("1234567890")
    assert item.image == "https://example.com/a.jpg"
    assert item.location == "Москва"
    assert "полный комплект" in item.description
    watch = Watch("тест", "https://www.avito.ru/moskva", 30000, ["iphone"], ["чехол"])
    assert wanted(watch, item)
    assert not wanted(watch, Listing("1234567891", "чехол iPhone", "https://www.avito.ru/x_1234567891", 100, "100 ₽", "", None, None))
    blocked = parse_listings(439, "Доступ ограничен")
    assert blocked.blocked
    watch, reply = understand("Иркутск, iphone 15 pro max, до 50000  как ввести")
    assert watch is not None and reply.startswith("Принял"), reply
    assert watch.max_price == 50000
    assert "irkutsk" in watch.url
    assert understand("привет")[0] is None
    assert "Город: Иркутск" in reply and "Цена: до 50000" in reply
    many, many_reply = understand_many("Иркутск и Ангарск iphone 15 pro max до 50000 от 20000 только 256 кроме восстановленный")
    assert len(many) == 2, many_reply
    assert many[0].min_price == 20000 and many[0].max_price == 50000
    assert "256" in many[0].include and "восстановленный" in many[0].exclude
    budget = Watch("бюджет", "https://www.avito.ru/moskva", 60000, [], [], 20000)
    pricey = Listing("1", "iPhone 15", "https://www.avito.ru/x_1", 70000, "70 000 ₽", "", None, None)
    cheap = Listing("1", "iPhone 15", "https://www.avito.ru/x_1", 45000, "45 000 ₽", "", None, None)
    assert classify_alert(budget, pricey, False, None) == "quiet"
    assert classify_alert(budget, cheap, False, None) == "new"
    assert classify_alert(budget, cheap, True, 70000) == "range"
    assert classify_alert(budget, cheap, True, 10000) == "range"
    assert classify_alert(budget, cheap, True, 50000) == "drop"
    assert classify_alert(budget, cheap, True, 44000) == "quiet"
    assert "angarsk" in many[1].url
    gear, gear_reply = understand_many(
        "Иркутск Сноуборд до 150 сантиметров и крепление и ботинки 41 размера цена до 12 тысяч рублей"
    )
    assert len(gear) == 1, gear_reply
    assert gear[0].max_price == 12000, gear_reply
    assert gear[0].max_length == 150, gear[0]
    assert query_param(gear[0].url, "q") == "сноуборд"
    assert "pmax=12000" in gear[0].url
    assert "ботинки 41" in gear[0].same, gear[0].same
    assert "крепления" in gear[0].same, gear[0].same
    assert "Город: Иркутск" in gear_reply
    assert "Длина: до 150 см" in gear_reply
    assert "В этом же объявлении:" in gear_reply
    kit, kit_reply = understand_many("Иркутск сноуборд до 150 см в комплекте до 15000")
    assert len(kit) == 1, kit_reply
    assert kit[0].same == ["ботинки", "крепления"], kit[0].same
    assert kit[0].max_length == 150 and kit[0].max_price == 15000
    sized, sized_reply = understand_many("Иркутск сноуборд до 150 см в комплекте с ботинками 42 и креплениями M до 15000")
    assert len(sized) == 1, sized_reply
    assert "ботинки 42" in sized[0].same, sized[0].same
    assert any(item.lower().startswith("крепления") and "M" in item for item in sized[0].same), sized[0].same
    form, form_reply = understand_many(ADD_EXAMPLE)
    assert len(form) == 1, form_reply
    assert form[0].same == ["ботинки 42", "крепления"], form[0].same
    assert "Город: Иркутск" in form_reply and "ботинки 42, крепления" in form_reply
    split, split_reply = understand_many("Иркутск iphone и наушники до 8000")
    assert len(split) == 2, split_reply
    bike, bike_reply = understand_many("Москва велосипед с шлемом и насосом до 20000")
    assert len(bike) == 1, bike_reply
    assert bike[0].same == ["шлем", "насос"], bike[0].same
    board = Watch("сноуборд", "https://www.avito.ru/irkutsk", 12000, [], [], None, "", 150, None, ["ботинки 42", "крепления"])
    good = Listing(
        "1",
        "Сноуборд 145 см",
        "https://www.avito.ru/x",
        9000,
        "9 000",
        "",
        None,
        None,
        "",
        "Продам комплект. Длина 145 см. Ботинки 42 размер, крепления в комплекте.",
    )
    assert detail_ok(board, good), good.description
    bare = Listing("2", "Сноуборд 145 см", "https://www.avito.ru/x", 9000, "9 000", "", None, None, "", "Доска 145 см, без креплений. Ботинки отдельно.")
    assert not detail_ok(board, bare)
    wrong_size = Listing("3", "Сноуборд", "https://www.avito.ru/x", 9000, "9 000", "", None, None, "", "145 см, ботинки 43, крепления есть.")
    assert not detail_ok(board, wrong_size)
    ranged = Listing("4", "Сноуборд", "https://www.avito.ru/x", 9000, "9 000", "", None, None, "", "Длина 148 см. Ботинки 40-44, крепления M.")
    assert detail_ok(board, ranged)
    too_long = Listing("5", "Сноуборд 162 см", "https://www.avito.ru/x", 9000, "9 000", "", None, None, "", "162 см, ботинки 42, крепления есть.")
    assert not detail_ok(board, too_long)
    no_length = Listing("6", "Сноуборд детский", "https://www.avito.ru/x", 8000, "8 000", "", None, None, "", "Ботинки 42 и крепления, длина не написана.")
    assert passes_text(board, no_length)
    assert not detail_ok(board, no_length)
    assert passes_text(board, Listing("7", "Сноуборд 145 см", "https://www.avito.ru/x", 9000, "9 000", "", None, None))
    assert not passes_text(board, Listing("8", "Сноуборд 162 см", "https://www.avito.ru/x", 9000, "9 000", "", None, None))
    print("self-test ok")


def main() -> None:
    parser = argparse.ArgumentParser(description="Монитор новых объявлений Авито в Telegram")
    parser.add_argument("--once", action="store_true", help="Один проход и выход")
    parser.add_argument("--self-test", action="store_true", help="Проверить разбор выдачи без сети")
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(message)s",
        datefmt="%H:%M:%S",
    )
    if args.self_test:
        self_test()
        return

    load_env(ENV_PATH)
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("Впиши TELEGRAM_BOT_TOKEN в .env. Токен даёт @BotFather командой /newbot.")
    interval, watches = load_watches(WATCHES_PATH)
    cookie = os.environ.get("AVITO_COOKIE", "").strip()
    conn = connect()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip() or meta_get(conn, "chat_id")
    telegram = Telegram(token, chat_id)
    me = None
    for attempt in range(5):
        try:
            me = telegram.call("getMe")
            break
        except (RuntimeError, urllib.error.URLError, TimeoutError) as error:
            log.warning("Telegram недоступен, попытка %s: %s", attempt + 1, error)
            time.sleep(3)
    if not me:
        raise SystemExit("Не удалось связаться с Telegram")
    log.info("Бот @%s", me["result"].get("username"))
    saved_offset = meta_get(conn, "tg_offset")
    if saved_offset.isdigit():
        telegram.offset = int(saved_offset)

    if not telegram.chat_id:
        log.info("Напиши боту /start в Telegram, чтобы привязать чат")
    paused = meta_get(conn, "paused") == "1"
    telegram.paused = paused
    telegram.quiet = meta_get(conn, "quiet") == "1"
    fail_streak = 0
    told_block = False
    next_check = 0.0
    if telegram.chat_id:
        telegram.send("Три кнопки: добавить поиск, мои поиски, проверить сейчас.")

    while True:
        try:
            action = telegram.poll(conn, watches, interval)
        except (RuntimeError, urllib.error.URLError, TimeoutError) as error:
            log.warning("Telegram недоступен: %s", error)
            action = None
        if action == "pause":
            paused = True
            telegram.paused = True
            meta_set(conn, "paused", "1")
        elif action == "resume":
            paused = False
            telegram.paused = False
            meta_set(conn, "paused", "0")
            next_check = 0.0
        elif action == "added" or action == "check":
            next_check = 0.0
        elif action == "status" and telegram.chat_id:
            telegram.send(status_text(conn, watches, paused))

        _, fresh = load_watches(WATCHES_PATH)
        watches[:] = fresh
        if meta_get(conn, "force_check") == "1":
            meta_set(conn, "force_check", "0")
            next_check = 0.0
        now = time.time()
        blocked = False
        if telegram.chat_id and not quiet_now(conn):
            flush_held(conn, telegram)
        if not paused and watches and now >= next_check:
            notes = []
            for watch in watches:
                try:
                    note = handle_watch(
                        conn,
                        telegram if telegram.chat_id else None,
                        watch,
                        current_cookie(conn),
                        notify=True,
                    )
                except (urllib.error.URLError, TimeoutError, RuntimeError) as error:
                    note = f"{watch.name}: ошибка запроса ({error})"
                log.info(note)
                notes.append(note)
                blocked = blocked or ("не отдал выдачу" in note)
                if blocked:
                    break
                time.sleep(1)
            meta_set(conn, "last_report", " | ".join(notes)[:1000])
            if blocked:
                fail_streak += 1
                next_check = time.time() + min(600, interval * (2 ** min(fail_streak, 5)))
                if telegram.chat_id and (not told_block or action == "check"):
                    if meta_get(conn, "last_ok", "").isdigit():
                        telegram.send("Авито снова молчит. Нажми «Авито молчит» и пришли свежий cookie из браузера.")
                    else:
                        telegram.send("Авито молчит. Нажми «Авито молчит» и пришли cookie из браузера, где поиск открывается.")
                    told_block = True
            else:
                parsed = notes and not any("не разобрал" in note or "ошибка запроса" in note for note in notes)
                if parsed:
                    fail_streak = 0
                    told_block = False
                    meta_set(conn, "last_ok", str(int(time.time())))
                next_check = time.time() + interval
                if action == "check" and telegram.chat_id:
                    telegram.send("Принял\nПроверил. " + esc(" | ".join(notes)[:500]))

        if args.once:
            return
        time.sleep(2)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nОстановлен.", file=sys.stderr)
