#!/usr/bin/env python3
import gzip
import os
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

# ========== НАСТРОЙКИ ИСТОЧНИКОВ ==========
URL_MAIN = "https://epg.team/7.2.xml.gz"
OUT_MAIN = "IPTV/epg.xml.gz"
URL_EPG7 = "https://iptvx.one/EPG"
OUT_EPG7 = "IPTV/epg7.xml.gz"

MIN_FILE_SIZE = 10 * 1024
MAX_FILE_SIZE = 100 * 1024 * 1024  # Ограничение GitHub на обычный файл
ATTEMPTS = 3
MIN_ACTIVE_CHANNELS = 100
MIN_FUTURE_HOURS = 12


def parse_date(value):
    value = value.strip()
    if len(value) == 14:
        value += " +0000"  # XMLTV: без зоны подразумевается UTC
    return datetime.strptime(value, "%Y%m%d%H%M%S %z").astimezone(timezone.utc)


def inspect_epg(path):
    now = datetime.now(timezone.utc)
    channels = set()
    active = set()
    programmes = invalid = 0
    first = last = None

    with gzip.open(path, "rb") as gz:
        parser = ET.iterparse(gz, events=("start", "end"))
        _, root = next(parser)
        if root.tag != "tv":
            raise ValueError(f"Не XMLTV: корневой элемент {root.tag!r}")
        for event, elem in parser:
            if event != "end":
                continue
            if elem.tag == "channel":
                cid = elem.get("id")
                if cid:
                    channels.add(cid)
                root.clear()
            elif elem.tag == "programme":
                programmes += 1
                try:
                    cid = elem.attrib["channel"]
                    start = parse_date(elem.attrib["start"])
                    stop = parse_date(elem.attrib["stop"])
                    if not cid or stop <= start:
                        raise ValueError("Некорректный интервал")
                except (KeyError, ValueError):
                    invalid += 1
                else:
                    first = start if first is None else min(first, start)
                    last = stop if last is None else max(last, stop)
                    if start <= now < stop:
                        active.add(cid)
                root.clear()
        # Дочитываем GZIP до конца для проверки контрольной суммы.
        while gz.read(1024 * 1024):
            pass

    return {
        "channels": len(channels), "programmes": programmes,
        "active": len(active & channels), "invalid": invalid,
        "first": first, "last": last,
    }


def validate(stats):
    if not stats["channels"] or not stats["programmes"]:
        raise ValueError("В XMLTV нет каналов или передач")
    if stats["active"] < MIN_ACTIVE_CHANNELS:
        raise ValueError(f"Мало каналов с текущей программой: {stats['active']}")
    if not stats["last"] or stats["last"] < datetime.now(timezone.utc) + timedelta(hours=MIN_FUTURE_HOURS):
        raise ValueError(f"Программа заканчивается менее чем через {MIN_FUTURE_HOURS} ч")
    # Отдельные ошибочные даты показываем в отчёте; они не учитываются
    # при проверке актуальности. Остальной XML должен быть корректным.


def fmt_date(value):
    if value is None:
        return "—"
    msk = timezone(timedelta(hours=3))
    return value.astimezone(msk).strftime("%d.%m.%Y %H:%M")


def download(url, out_file, name):
    dest = Path(out_file)
    dest.parent.mkdir(parents=True, exist_ok=True)
    error = ""
    for attempt in range(1, ATTEMPTS + 1):
        temp = None
        try:
            print(f"📥 {name}: попытка {attempt}/{ATTEMPTS}: {url}", flush=True)
            with requests.get(url, stream=True, timeout=(15, 60)) as response:
                response.raise_for_status()
                with tempfile.NamedTemporaryFile(dir=dest.parent, prefix=dest.name + ".", suffix=".tmp", delete=False) as f:
                    temp = Path(f.name)
                    size = 0
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        if chunk:
                            size += len(chunk)
                            if size > MAX_FILE_SIZE:
                                raise ValueError("Файл превышает лимит GitHub (100 МиБ)")
                            f.write(chunk)
                if size < MIN_FILE_SIZE:
                    raise ValueError(f"Слишком маленький файл: {size} байт")
            stats = inspect_epg(temp)
            validate(stats)
            os.replace(temp, dest)
            print(f"✅ {name}: {size} байт, каналов {stats['channels']}, актуальных {stats['active']}, до {fmt_date(stats['last'])} МСК", flush=True)
            return {"ok": True, "attempts": attempt, "stats": stats, "error": "", "old": False}
        except Exception as exc:
            if isinstance(exc, requests.exceptions.HTTPError) and exc.response is not None:
                error = f"HTTP {exc.response.status_code}"
            else:
                error = f"{type(exc).__name__}: {exc}"
            print(f"⚠️ {name}: {error}", flush=True)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
        if attempt < ATTEMPTS:
            time.sleep(15 * attempt)

    stats = None
    old = dest.is_file()
    if old:
        try:
            stats = inspect_epg(dest)
        except Exception as exc:
            print(f"⚠️ Старый файл не удалось проверить: {exc}", flush=True)
    print(f"❌ {name}: не обновлён; {'старый файл сохранён' if old else 'старого файла нет'}", flush=True)
    print(f"::error title={name}::{error.replace(chr(10), ' ').replace(chr(13), ' ')}", flush=True)
    return {"ok": False, "attempts": ATTEMPTS, "stats": stats, "error": error, "old": old}


def report(results):
    lines = ["## 📊 Отчёт обновления EPG", "",
             "| Источник | Статус | Попыток | Каналов | Передач | Актуальных каналов | Начало (МСК) | Конец (МСК) | Ошибок дат |",
             "|---|---|---:|---:|---:|---:|---|---|---:|"]
    for key, name, result in results:
        stats = result["stats"] or {}
        status = "✅ Проверен и скачан" if result["ok"] else ("❌ Старый файл" if result["old"] else "❌ Файла нет")
        lines.append(f"| {name} | {status} | {result['attempts']} | {stats.get('channels', '—')} | {stats.get('programmes', '—')} | {stats.get('active', '—')} | {fmt_date(stats.get('first'))} | {fmt_date(stats.get('last'))} | {stats.get('invalid', '—')} |")
    successful = sum(result["ok"] for _, _, result in results)
    lines += ["", f"**Успешно скачано и проверено: {successful} из {len(results)}.**"]
    for key, name, result in results:
        if not result["ok"]:
            lines.append(f"- {name}: {result['error']}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    print("\n".join(lines), flush=True)
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as f:
            for key, _, result in results:
                f.write(f"{key}_ok={str(result['ok']).lower()}\n")
    return 0 if successful == len(results) else 1


def main():
    print("🚀 Запуск обновления EPG...", flush=True)
    results = [
        ("main", "EPG основной", download(URL_MAIN, OUT_MAIN, "EPG основной")),
        ("epg7", "EPG7", download(URL_EPG7, OUT_EPG7, "EPG7")),
    ]
    return report(results)


if __name__ == "__main__":
    sys.exit(main())
