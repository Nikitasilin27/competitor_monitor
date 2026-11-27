#!/usr/bin/env python3
"""
competitor_monitor.py — еженедельный ИИ-дайджест конкурентов ЭЗК.

Следит за 5 конкурентами типографии через открытые источники:
  1. ЕГРЮЛ (через DaData findById/party) — смена директора, адреса,
     ОКВЭД, статуса, учредителей.
  2. ГИР БО ФНС — годовая финотчётность (выручка/прибыль), опционально.

Каждый прогон:
  → снять текущий снапшот по каждому конкуренту
  → сравнить с прошлым снапшотом (competitor_state.json)
  → найденные изменения прогнать через GigaChat (интерпретация + тренд)
  → отправить дайджест в Telegram-чат администрации

Стоимость: 0 ₽/мес (DaData free + GigaChat free + GitHub Actions).

ENV (обязательные):
  DADATA_TOKEN            — токен DaData (уже есть в проекте)
  TG_BOT_TOKEN            — токен Telegram-бота (уже есть)
  GIGACHAT_CLIENT_ID      — ID клиента GigaChat API
  GIGACHAT_CLIENT_SECRET  — секрет клиента GigaChat API

ENV (опциональные):
  ADMIN_CHAT_ID           — ID чата администрации (дефолт: -1002375937915)

Запуск:
  python competitor_monitor.py              # боевой прогон
  python competitor_monitor.py --baseline   # первый прогон: записать состояние без ИИ
"""

import argparse
import json
import os
import pathlib
import re
import time
import uuid
import xml.etree.ElementTree as ET
import datetime as dt
from html import unescape

import requests
import urllib3

# Отключаем предупреждения SSL для GigaChat (сертификат Сбера иногда ругается)
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


# --- config ---------------------------------------------------------------

# Конкуренты ЭЗК. priority=True — выделяются в дайджесте, идут первыми.
COMPETITORS = [
    {"inn": "2466197846", "name": "УФАБРИКА",    "region": "Красноярск", "priority": True},
    {"inn": "2466108973", "name": "ФЛЕКСОПРИНТ", "region": "Красноярск", "priority": False},
    {"inn": "1901093595", "name": "ЭЛАСТИКА",    "region": "Абакан",     "priority": False},
    {"inn": "2465364004", "name": "ПАПИРУС",     "region": "Красноярск", "priority": False},
    {"inn": "3812084793", "name": "АСТРУМ",      "region": "Иркутск",    "priority": False},
]

STATE_FILE = pathlib.Path("competitor_state.json")
ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID", "-1002375937915")
TG_MSG_LIMIT = 4096  # макс. длина одного сообщения Telegram

DADATA_PARTY_URL = "https://suggestions.dadata.ru/suggestions/api/4_1/rs/findById/party"
GIGACHAT_OAUTH_URL = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"
GIGACHAT_CHAT_URL = "https://gigachat.devices.sberbank.ru/api/v1/chat/completions"

# Поля ЕГРЮЛ, изменения по которым отслеживаем
TRACKED_FIELDS = {
    "director":   "Директор",
    "address":    "Юридический адрес",
    "okved":      "Основной ОКВЭД",
    "status":     "Статус компании",
    "reg_date":   "Дата регистрации",
    "founders":   "Учредители",
}

# Пищевые ОКВЭД — ключевой сегмент ЭЗК (префиксы 10, 11)
FOOD_OKVED_PREFIXES = ("10", "11")


# --- env ------------------------------------------------------------------

def read_env() -> dict:
    """Считать обязательные env-переменные; падаем с понятным сообщением."""
    keys = ("DADATA_TOKEN", "TG_BOT_TOKEN", "GIGACHAT_CLIENT_ID", "GIGACHAT_CLIENT_SECRET")
    env = {k: os.environ.get(k, "") for k in keys}
    missing = [k for k, v in env.items() if not v]
    if missing:
        raise EnvironmentError(f"Не заданы env-переменные: {', '.join(missing)}")
    return env


# --- state ----------------------------------------------------------------

def load_state() -> dict:
    """Загрузить прошлые снапшоты конкурентов из JSON."""
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, IOError):
            print("[!] competitor_state.json повреждён — начинаем с чистого листа")
    return {}


def save_state(state: dict) -> None:
    """Сохранить снапшоты в JSON (коммитится в репо через GitHub Actions)."""
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"[*] competitor_state.json сохранён: {len(state)} конкурентов")


# --- sources --------------------------------------------------------------

def _http_post_with_retry(url: str, *, headers: dict, json_body: dict | None = None,
                          data: dict | None = None, auth=None,
                          verify: bool = True, timeout: int = 30,
                          retries: int = 3) -> requests.Response | None:
    """POST с экспоненциальным backoff. Возвращает Response или None."""
    for attempt in range(retries):
        try:
            r = requests.post(
                url, headers=headers, json=json_body, data=data,
                auth=auth, verify=verify, timeout=timeout,
            )
            r.raise_for_status()
            return r
        except Exception as exc:
            wait = 2 ** attempt
            print(f"    [!] HTTP POST (попытка {attempt+1}/{retries}): {exc} — ждём {wait}с")
            time.sleep(wait)
    return None


def fetch_dadata_party(inn: str, token: str) -> dict | None:
    """Получить карточку компании из DaData по ИНН.
    Возвращает data-объект или None при ошибке/пустом ответе."""
    headers = {
        "Authorization": f"Token {token}",
        "Content-Type": "application/json",
    }
    r = _http_post_with_retry(
        DADATA_PARTY_URL, headers=headers, json_body={"query": inn},
    )
    if r is None:
        print(f"    [!] DaData: пропускаем ИНН {inn} после 3 неудачных попыток")
        return None
    suggestions = r.json().get("suggestions") or []
    if not suggestions:
        print(f"    [!] DaData: пусто для ИНН {inn}")
        return None
    return suggestions[0].get("data", {})


def snapshot_from_dadata(data: dict) -> dict:
    """Вытащить из DaData-карточки отслеживаемые поля в плоский словарь."""
    management = data.get("management") or {}
    state_obj = data.get("state") or {}
    address_obj = data.get("address") or {}

    # Учредители: DaData free отдаёт не всегда — берём что есть
    founders = data.get("founders") or []
    founders_str = "; ".join(
        (f.get("name") or f.get("fio") or "")
        + (f" ({f.get('inn')})" if f.get("inn") else "")
        for f in founders
    ).strip() if founders else ""

    reg_date = ""
    if state_obj.get("registration_date"):
        try:
            reg_date = dt.datetime.fromtimestamp(
                state_obj["registration_date"] / 1000, dt.timezone.utc
            ).date().isoformat()
        except (ValueError, OSError):
            pass

    return {
        "director": management.get("name") or "",
        "address":  address_obj.get("value") or "",
        "okved":    data.get("okved") or "",
        "status":   state_obj.get("status") or "",
        "reg_date": reg_date,
        "founders": founders_str,
    }


def fetch_financials(inn: str) -> dict | None:
    """Получить финотчётность из ГИР БО ФНС (выручка/прибыль за последний год).
    Публичный эндпоинт хрупкий — при любой ошибке возвращаем None."""
    try:
        # Шаг 1: Найти организацию по ИНН
        search_url = f"https://bo.nalog.gov.ru/bo-webservices/orgs/search?query={inn}"
        r = requests.get(search_url, timeout=20, verify=False)
        if not r.ok:
            return None
        
        data = r.json()
        orgs = data if isinstance(data, list) else data.get("orgs", [])
        if not orgs:
            return None
        
        org_id = orgs[0].get("orgId") or orgs[0].get("id")
        if not org_id:
            return None
        
        # Шаг 2: Получить финотчётность
        fin_url = f"https://bo.nalog.gov.ru/bo-webservices/orgs/{org_id}/accounting"
        r2 = requests.get(fin_url, timeout=20, verify=False)
        if not r2.ok:
            return {"found": True, "revenue": None, "profit": None}
        
        fin_data = r2.json()
        
        # Извлекаем выручку и прибыль из последней отчётности
        reports = fin_data if isinstance(fin_data, list) else fin_data.get("reports", [])
        if not reports:
            return {"found": True, "revenue": None, "profit": None}
        
        latest = reports[0]
        revenue = None
        profit = None
        
        # Ищем показатели в структуре отчётности
        indicators = latest.get("indicators", [])
        for ind in indicators:
            code = ind.get("code", "")
            value = ind.get("value")
            if code == "4110":  # Выручка
                revenue = value
            elif code == "2400":  # Чистая прибыль
                profit = value
        
        return {
            "found": True,
            "revenue": revenue,
            "profit": profit,
            "year": latest.get("year"),
        }
        
    except Exception as exc:
        print(f"    [!] ГИР БО для ИНН {inn}: {exc} (пропускаем)")
        return None


def fetch_tenders(company_name: str, company_inn: str) -> list[dict]:
    """Поиск госконтрактов через zakupki.gov.ru (RSS-лента).
    Возвращает список контрактов за последний месяц."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept-Language": "ru-RU,ru;q=0.9",
    }
    
    results = []
    
    try:
        # RSS-поиск по названию компании
        url = "https://zakupki.gov.ru/epz/contract/search/rss.html"
        r = requests.get(
            url,
            params={"searchString": company_name},
            headers=headers,
            timeout=20,
            verify=False,
        )
        r.raise_for_status()
        
        # Парсим RSS XML
        root = ET.fromstring(r.content)
        
        cutoff = dt.datetime.now() - dt.timedelta(days=30)  # только за последний месяц
        
        for item in root.findall(".//item"):
            title = item.findtext("title", "")
            link = item.findtext("link", "")
            pub_date_str = item.findtext("pubDate", "")
            desc_html = item.findtext("description", "")
            
            # Парсим дату
            pub_date = None
            if pub_date_str:
                try:
                    # Формат: "Thu, 27 Nov 2026 12:00:00 GMT"
                    pub_date = dt.datetime.strptime(
                        pub_date_str[:25], "%a, %d %b %Y %H:%M:%S"
                    )
                except ValueError:
                    pass
            
            # Фильтр по дате
            if pub_date and pub_date < cutoff:
                continue
            
            # Извлекаем данные из HTML-описания
            desc = re.sub(r"<[^>]+>", " ", desc_html)
            desc = re.sub(r"\s+", " ", desc).strip()
            
            # Цена контракта
            price_match = re.search(r"Цена контракта:\s*([\d\s,]+)", desc)
            price = 0.0
            if price_match:
                try:
                    price = float(
                        price_match.group(1).strip()
                        .replace(" ", "").replace(",", ".")
                    )
                except ValueError:
                    pass
            
            # Статус
            status_match = re.search(r"Статус контракта:\s*(\S+)", desc)
            status = status_match.group(1) if status_match else ""
            
            # Реестровый номер
            reg_num_match = re.search(r"№\s*(\d+)", title)
            registry_number = reg_num_match.group(1) if reg_num_match else ""
            
            # Проверяем ИНН поставщика в описании
            inn_match = re.search(rf"ИНН[:\s]+{company_inn}", desc)
            if not inn_match:
                # Контракт может быть с другой компанией с похожим названием
                continue
            
            results.append({
                "registry_number": registry_number,
                "price": price,
                "status": status,
                "date": pub_date_str,
                "link": f"https://zakupki.gov.ru{link}",
            })
    
    except Exception as exc:
        print(f"    [!] Тендеры для {company_name}: {exc} (пропускаем)")
        return []
    
    return results


def format_tenders_summary(tenders: list[dict]) -> str:
    """Краткая сводка по тендерам для дайджеста."""
    if not tenders:
        return ""
    
    total_price = sum(t.get("price", 0) for t in tenders)
    count = len(tenders)
    
    if total_price > 0:
        return (
            f"\n🏛️ <b>Госконтракты (за месяц):</b> {count} на сумму "
            f"{total_price:,.0f} ₽".replace(",", " ")
        )
    else:
        return f"\n🏛️ <b>Госконтракты (за месяц):</b> {count}"


def format_financials_summary(fin: dict | None) -> str:
    """Краткая сводка по финданным для дайджеста."""
    if not fin or not fin.get("found"):
        return ""
    
    revenue = fin.get("revenue")
    profit = fin.get("profit")
    year = fin.get("year")
    
    parts = []
    if revenue is not None:
        parts.append(f"Выручка: {revenue:,.0f} ₽".replace(",", " "))
    if profit is not None:
        parts.append(f"Прибыль: {profit:,.0f} ₽".replace(",", " "))
    
    if not parts:
        return ""
    
    year_str = f" ({year})" if year else ""
    return f"\n💰 <b>Финданные{year_str}:</b> " + ", ".join(parts)


# --- diff -----------------------------------------------------------------

def detect_changes(old_snap: dict, new_snap: dict) -> list[dict]:
    """Сравнить два снапшота и вернуть список изменений."""
    changes = []
    for field_key, field_name in TRACKED_FIELDS.items():
        old_val = (old_snap.get(field_key) or "").strip()
        new_val = (new_snap.get(field_key) or "").strip()
        if old_val != new_val and new_val:
            changes.append({
                "field": field_name,
                "field_key": field_key,
                "old": old_val,
                "new": new_val,
            })
    return changes


def has_food_okved_change(changes: list[dict]) -> bool:
    """Проверить, сменился ли ОКВЭД на пищевой (префиксы 10, 11)."""
    for ch in changes:
        if ch["field_key"] == "okved":
            new_okved = ch["new"].strip()
            if any(new_okved.startswith(p) for p in FOOD_OKVED_PREFIXES):
                return True
    return False


def format_changes_for_ai(changes: list[dict]) -> str:
    """Список изменений → текст для промпта ИИ."""
    lines = []
    for ch in changes:
        if ch["old"]:
            lines.append(f"- {ch['field']}: было «{ch['old']}» → стало «{ch['new']}»")
        else:
            lines.append(f"- {ch['field']}: «{ch['new']}»")
    return "\n".join(lines)


# --- ai -------------------------------------------------------------------

class GigaChatClient:
    """Минимальный клиент GigaChat API (бесплатный тир)."""

    def __init__(self, client_id: str, client_secret: str):
        self.client_id = client_id
        self.client_secret = client_secret
        self._token: str | None = None
        self._token_expires: float = 0

    def _get_token(self) -> str:
        """OAuth2-токен; кэшируем до истечения."""
        if self._token and time.time() < self._token_expires:
            return self._token

        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "RqUID": str(uuid.uuid4()),
        }
        data = {"scope": "GIGACHAT_API_PERS"}
        r = requests.post(
            GIGACHAT_OAUTH_URL,
            headers=headers,
            data=data,
            auth=(self.client_id, self.client_secret),
            timeout=30,
            verify=False,
        )
        r.raise_for_status()
        payload = r.json()
        self._token = payload["access_token"]
        # expires_at в миллисекундах; отнимаем 60с запаса
        self._token_expires = payload.get("expires_at", 0) / 1000 - 60
        return self._token

    def interpret(self, name: str, region: str, changes_text: str) -> str:
        """Отправить изменения конкурента в ИИ, получить интерпретацию."""
        token = self._get_token()
        prompt = (
            f"Ты — бизнес-аналитик типографии «ЭЗК» (этикетка и бумажная упаковка, "
            f"Красноярский край). Проанализируй изменения конкурента за неделю.\n\n"
            f"Конкурент: {name} ({region})\n"
            f"Изменения:\n{changes_text}\n\n"
            f"Ответь строго в формате:\n"
            f"1. Резюме: 1-2 предложения, что произошло.\n"
            f"2. Угроза: 🟢 низкая / 🟡 средняя / 🔴 высокая.\n"
            f"3. Тренд: одним предложением — куда движется конкурент.\n"
            f"4. Рекомендация: что делать отделу продаж ЭЗК (если применимо)."
        )
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
        }
        payload = {
            "model": "GigaChat",
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.3,
        }
        r = requests.post(
            GIGACHAT_CHAT_URL,
            headers=headers,
            json=payload,
            timeout=90,
            verify=False,
        )
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"]


# --- outputs --------------------------------------------------------------

def send_telegram(text: str, tg_token: str, chat_id: str) -> bool:
    """Отправить одно сообщение в Telegram (HTML)."""
    url = f"https://api.telegram.org/bot{tg_token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        r = requests.post(url, json=payload, timeout=30)
        if not r.ok:
            print(f"    [!] Telegram: {r.status_code} {r.text[:200]}")
            return False
        return True
    except Exception as exc:
        print(f"    [!] Telegram: {exc}")
        return False


def send_telegram_chunks(text: str, tg_token: str, chat_id: str) -> bool:
    """Разбить длинный текст на части по TG_MSG_LIMIT и отправить по порядку."""
    if len(text) <= TG_MSG_LIMIT:
        return send_telegram(text, tg_token, chat_id)

    # Разбиваем по разделителям конкурентов (горизонтальная линия)
    separator = "─" * 30
    parts = text.split(separator)

    chunks: list[str] = []
    current = ""
    for part in parts:
        candidate = current + separator + part if current else part
        if len(candidate) > TG_MSG_LIMIT and current:
            chunks.append(current.rstrip())
            current = part
        else:
            current = candidate
    if current.strip():
        chunks.append(current.rstrip())

    ok = True
    for i, chunk in enumerate(chunks, 1):
        print(f"    [*] Отправка части {i}/{len(chunks)}...")
        if not send_telegram(chunk, tg_token, chat_id):
            ok = False
        time.sleep(0.3)
    return ok


def get_week_label() -> str:
    """Метка текущей недели: '24–30 ноября 2026'."""
    today = dt.date.today()
    week_start = today - dt.timedelta(days=today.weekday())
    week_end = week_start + dt.timedelta(days=6)
    months = [
        "января", "февраля", "марта", "апреля", "мая", "июня",
        "июля", "августа", "сентября", "октября", "ноября", "декабря",
    ]
    return (
        f"{week_start.day} {months[week_start.month - 1]} – "
        f"{week_end.day} {months[week_end.month - 1]} {week_end.year}"
    )


def format_competitor_block(comp: dict, body_text: str, changes_count: int) -> str:
    """Один блок конкурента для дайджеста."""
    marker = "🔴 " if comp["priority"] else ""
    name_line = f"{marker}<b>{comp['name']}</b> ({comp['region']})"
    events_line = f"Изменений за неделю: {changes_count}"
    return f"{name_line}\n{events_line}\n{body_text}"


def build_digest(blocks: list[str], week_label: str, changed_count: int, total: int) -> str:
    """Собрать итоговый дайджест из блоков конкурентов + футер."""
    header = (
        f"📊 <b>ДАЙДЖЕСТ КОНКУРЕНТОВ ЭЗК</b>\n"
        f"Неделя: {week_label}\n"
        f"{'─' * 30}"
    )
    footer = f"\n{'─' * 30}\n📈 Итого: изменений у {changed_count} из {total} конкурентов"
    body = "\n\n".join(blocks)
    return header + "\n\n" + body + footer


# --- main -----------------------------------------------------------------

def run_baseline(env: dict) -> None:
    """--baseline: первый прогон, записываем снапшоты без ИИ."""
    print("[*] РЕЖИМ BASELINE: фиксируем текущее состояние конкурентов")
    state = {}
    for comp in COMPETITORS:
        inn = comp["inn"]
        print(f"[*] {comp['name']} (ИНН {inn})...")
        data = fetch_dadata_party(inn, env["DADATA_TOKEN"])
        if data:
            state[inn] = snapshot_from_dadata(data)
            print(f"    ✓ снапшот записан")
        else:
            print(f"    ✗ данные не получены")
        time.sleep(0.3)  # мягкий rate-limit

    save_state(state)

    # Уведомляем в Telegram о завершении baseline
    msg = (
        f"📋 <b>Базовая линия конкурентов установлена</b>\n"
        f"Записано снапшотов: {len(state)} из {len(COMPETITORS)}\n"
        f"Следующий прогон сравнит данные с текущим состоянием."
    )
    ok = send_telegram(msg, env["TG_BOT_TOKEN"], ADMIN_CHAT_ID)
    if ok:
        print("[*] Уведомление о baseline отправлено в Telegram")
    else:
        print("[!] Telegram-уведомление не отправлено (проверь токен/чат)")

    print("[*] Baseline завершён.")


def run_normal(env: dict) -> None:
    """Боевой прогон: дифф → ИИ → Telegram."""
    print("[*] Запуск еженедельного мониторинга конкурентов...")
    state = load_state()

    if not state:
        print("[!] Состояние пустое — выполняю baseline вместо боевого прогона")
        run_baseline(env)
        return

    gigachat = GigaChatClient(env["GIGACHAT_CLIENT_ID"], env["GIGACHAT_CLIENT_SECRET"])
    blocks: list[str] = []
    new_state: dict[str, dict] = {}
    changed_count = 0

    for comp in COMPETITORS:
        inn = comp["inn"]
        print(f"[*] {comp['name']} (ИНН {inn})...")

        # 1. Получаем текущие данные из DaData
        data = fetch_dadata_party(inn, env["DADATA_TOKEN"])
        if not data:
            blocks.append(
                format_competitor_block(
                    comp, "⚠️ Не удалось получить данные из DaData", 0
                )
            )
            new_state[inn] = state.get(inn, {})
            time.sleep(0.5)
            continue

        new_snap = snapshot_from_dadata(data)
        new_state[inn] = new_snap

        # 2. Определяем изменения
        old_snap = state.get(inn, {})
        changes = detect_changes(old_snap, new_snap)

        if not changes:
            print(f"    Изменений нет")
            body = "🟢 Изменений нет. Стабильное состояние."
        else:
            changed_count += 1
            print(f"    Изменений: {len(changes)}")

            # Приоритетное событие: переход на пищевой ОКВЭД
            food_flag = has_food_okved_change(changes)
            if food_flag:
                print(f"    🔴 ПРИОРИТЕТ: смена ОКВЭД на пищевой!")

            changes_text = format_changes_for_ai(changes)

            # 3. ИИ-интерпретация через GigaChat
            try:
                ai_text = gigachat.interpret(comp["name"], comp["region"], changes_text)
            except Exception as exc:
                print(f"    [!] GigaChat ошибка: {exc}")
                ai_text = (
                    f"⚠️ ИИ-анализ недоступен\n\n"
                    f"Сырые изменения:\n{changes_text}"
                )

            if food_flag:
                ai_text = "🍞 <b>Пищевой сегмент!</b> Конкурент сменил ОКВЭД на пищевой.\n\n" + ai_text

            body = ai_text

        # 4. Пробуем финданные (не критично если не получится)
        fin = fetch_financials(inn)
        fin_summary = format_financials_summary(fin)
        if fin_summary:
            print(f"    Финданные: найдены")
            body += fin_summary
        else:
            print(f"    Финданные: недоступны (ок)")

        # 5. Проверяем тендеры на zakupki.gov.ru
        tenders = fetch_tenders(comp["name"], inn)
        tenders_summary = format_tenders_summary(tenders)
        if tenders_summary:
            print(f"    Тендеры: {len(tenders)} за месяц")
            body += tenders_summary
        else:
            print(f"    Тендеры: не найдены")

        blocks.append(format_competitor_block(comp, body, len(changes)))
        time.sleep(0.5)  # мягкий rate-limit между конкурентами

    # 5. Собираем и отправляем дайджест
    week_label = get_week_label()
    digest = build_digest(blocks, week_label, changed_count, len(COMPETITORS))

    ok = send_telegram_chunks(digest, env["TG_BOT_TOKEN"], ADMIN_CHAT_ID)
    if ok:
        print("[*] Дайджест отправлен в Telegram")
    else:
        print("[!] Дайджест НЕ отправлен — проверь токен/чат")

    # 6. Сохраняем новое состояние
    save_state(new_state)
    print("[*] Завершено")


def main() -> None:
    parser = argparse.ArgumentParser(description="ИИ-дайджест конкурентов ЭЗК")
    parser.add_argument(
        "--baseline", action="store_true",
        help="первый прогон: записать состояние без ИИ",
    )
    args = parser.parse_args()

    env = read_env()

    if args.baseline:
        run_baseline(env)
    else:
        run_normal(env)


if __name__ == "__main__":
    main()
