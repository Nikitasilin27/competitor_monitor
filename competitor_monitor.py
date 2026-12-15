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
  → поставить дайджест в очередь для отправки в рабочее время Красноярска

Стоимость: 0 ₽/мес (DaData free + GigaChat free + GitHub Actions).

ENV:
  DADATA_TOKEN            — токен DaData (уже есть в проекте)
  TG_BOT_TOKEN            — токен Telegram-бота (уже есть)
  GIGACHAT_CLIENT_ID      — ID клиента GigaChat API (для ИИ-анализа)
  GIGACHAT_CLIENT_SECRET  — секрет клиента GigaChat API (для ИИ-анализа)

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
import textwrap
import time
import uuid
import xml.etree.ElementTree as ET
import datetime as dt
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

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
TG_MSG_LIMIT = 2000  # Запас для символов, занимающих две единицы UTF-16.
TIMEZONE = ZoneInfo("Asia/Krasnoyarsk")
PENDING_KEY = "_pending_messages"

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


# --- state ----------------------------------------------------------------

def load_state() -> dict:
    """Загрузить прошлые снапшоты конкурентов из JSON."""
    if STATE_FILE.exists():
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise ValueError("Некорректный формат competitor_state.json")
        return state
    return {}


def save_state(state: dict) -> None:
    """Сохранить снапшоты в JSON (коммитится в репо через GitHub Actions)."""
    temporary = STATE_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(STATE_FILE)
    print("[*] Состояние мониторинга сохранено")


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
    try:
        suggestions = r.json().get("suggestions") or []
    except (ValueError, AttributeError):
        print(f"    [!] DaData: некорректный ответ для ИНН {inn}")
        return None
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
            return None
        
        fin_data = r2.json()
        
        # Извлекаем выручку и прибыль из последней отчётности
        reports = fin_data if isinstance(fin_data, list) else fin_data.get("reports", [])
        if not reports:
            return None
        
        latest = max(reports, key=lambda report: int(report.get("year") or 0))
        revenue = None
        profit = None
        
        # Ищем показатели в структуре отчётности
        indicators = latest.get("indicators", [])
        for ind in indicators:
            code = str(ind.get("code", ""))
            value = ind.get("value")
            if isinstance(value, str):
                try:
                    value = float(value.replace(" ", "").replace(",", "."))
                except ValueError:
                    continue
            if code == "2110":  # Выручка
                revenue = value
            elif code == "2400":  # Чистая прибыль
                profit = value
        
        return {
            "revenue": revenue,
            "profit": profit,
            "year": latest.get("year"),
        }
        
    except Exception as exc:
        print(f"    [!] ГИР БО для ИНН {inn}: {exc} (пропускаем)")
        return None


def fetch_tenders(company_name: str, company_inn: str) -> list[dict] | None:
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
        if root.find("channel") is None:
            raise ValueError("Ожидалась RSS-лента контрактов")
        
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
                "link": urljoin("https://zakupki.gov.ru", link) if link else "",
            })
    
    except Exception as exc:
        print(f"    [!] Тендеры для {company_name}: {exc} (пропускаем)")
        return None
    
    return results


# --- diff -----------------------------------------------------------------

def detect_changes(old_snap: dict, new_snap: dict) -> list[dict]:
    """Сравнить полученные поля ЕГРЮЛ с последними известными значениями."""
    changes = []
    for field_key, field_name in TRACKED_FIELDS.items():
        old_val = (old_snap.get(field_key) or "").strip()
        new_val = (new_snap.get(field_key) or "").strip()
        if field_key == "founders":
            old_val = "; ".join(sorted(old_val.split("; ")))
            new_val = "; ".join(sorted(new_val.split("; ")))
        if old_val != new_val and new_val:
            changes.append({
                "field": field_name,
                "field_key": field_key,
                "old": old_val,
                "new": new_val,
            })
    return changes


def update_financials(snapshot: dict, fin: dict | None) -> list[dict]:
    """Сравнить сопоставимые годовые отчёты, сохраняя данные при отказе источника."""
    if not fin or not fin.get("year") or all(fin.get(key) is None for key in ("revenue", "profit")):
        return []

    old = snapshot.get("financials")
    year = int(fin["year"])
    if old and year < old["year"]:
        return []

    current = old.copy() if old and year == old["year"] else {"year": year}
    for key in ("revenue", "profit"):
        if fin.get(key) is not None:
            current[key] = fin[key]
    snapshot["financials"] = current
    if not old:
        return []

    changes = []
    if year != old["year"]:
        changes.append({"field": "Год финотчётности", "field_key": "financials",
                        "old": str(old["year"]), "new": str(year)})
    for key, label in (("revenue", "Выручка"), ("profit", "Чистая прибыль")):
        if key in current and (current[key] != old.get(key) or year != old["year"]):
            changes.append({
                "field": label,
                "field_key": "financials",
                "old": format_rubles(old[key]) if key in old else "",
                "new": format_rubles(current[key]),
            })
    return changes


def format_rubles(value: int | float) -> str:
    return f"{value:,.0f} ₽".replace(",", " ")


def update_contracts(snapshot: dict, tenders: list[dict] | None) -> list[dict]:
    """Уведомлять о новых контрактах по реестровому номеру или ссылке."""
    if tenders is None:
        return []

    seen = set(snapshot.get("seen_contracts", []))
    first_check = "seen_contracts" not in snapshot
    changes = []
    for tender in tenders:
        contract_id = tender["registry_number"] or tender["link"]
        if not contract_id or contract_id in seen:
            continue
        seen.add(contract_id)
        if first_check:
            continue

        details = f"№ {tender['registry_number']}" if tender["registry_number"] else ""
        if tender["price"] > 0:
            details = f"{details} · {format_rubles(tender['price'])}".strip(" ·")
        if tender["link"]:
            details = f"{details} {tender['link']}".strip()
        changes.append({"field": "Новый госконтракт", "field_key": "contract",
                        "old": "", "new": details})
    snapshot["seen_contracts"] = sorted(seen)
    return changes


def has_food_okved_change(changes: list[dict]) -> bool:
    """Проверить, сменился ли ОКВЭД на пищевой (префиксы 10, 11)."""
    for ch in changes:
        if ch["field_key"] == "okved":
            new_okved = ch["new"].strip()
            if any(new_okved.startswith(p) for p in FOOD_OKVED_PREFIXES):
                return True
    return False


def format_changes(changes: list[dict]) -> str:
    """Показать исходные и новые значения для дайджеста и ИИ-анализа."""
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

def send_telegram(text: str, token: str, chat_id: str) -> bool:
    """Отправить одно сообщение и проверить подтверждение Telegram."""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        response = requests.post(url, json={
            "chat_id": chat_id,
            "text": text,
            "disable_web_page_preview": True,
        }, timeout=30)
        if response.ok and response.json().get("ok"):
            return True
        print(f"[!] Telegram отклонил отправку (HTTP {response.status_code})")
    except (requests.RequestException, ValueError) as exc:
        print(f"[!] Ошибка отправки в Telegram: {type(exc).__name__}")
    return False


def delivery_is_open(now: dt.datetime | None = None) -> bool:
    local = now.astimezone(TIMEZONE) if now else dt.datetime.now(TIMEZONE)
    return local.weekday() < 5 and 9 <= local.hour < 18


def split_digest(blocks: list[str]) -> list[str]:
    """Собрать сообщения, сохраняя границы блоков и строк где возможно."""
    header = f"📊 Дайджест конкурентов ЭЗК · {dt.datetime.now(TIMEZONE):%d.%m.%Y}"
    messages = []
    current = header
    line_width = TG_MSG_LIMIT - len(header) - 1
    for block in blocks:
        if len(current) + 2 + len(block) <= TG_MSG_LIMIT:
            current += "\n\n" + block
            continue

        if current != header:
            messages.append(current)
            current = header

        for line in block.splitlines():
            for part in textwrap.wrap(line, width=line_width, replace_whitespace=False) or [""]:
                if len(current) + 1 + len(part) > TG_MSG_LIMIT:
                    messages.append(current)
                    current = header
                current += "\n" + part
    if current != header:
        messages.append(current)
    return messages


def collect(env: dict, *, baseline: bool = False) -> None:
    """Сохранить снимки и добавить обнаруженные изменения в очередь."""
    state = load_state()
    initial_state = state.copy()
    blocks = []
    client_id = env.get("GIGACHAT_CLIENT_ID")
    client_secret = env.get("GIGACHAT_CLIENT_SECRET")
    ai = GigaChatClient(client_id, client_secret) if client_id and client_secret else None
    for comp in COMPETITORS:
        inn = comp["inn"]
        old = state.get(inn, {})
        current = old.copy()
        print(f"[*] Проверка: {comp['name']}")

        data = fetch_dadata_party(inn, env["DADATA_TOKEN"])
        changes = []
        if data:
            fields = snapshot_from_dadata(data)
            if any(old.get(key) for key in TRACKED_FIELDS):
                changes.extend(detect_changes(old, fields))
            current.update({key: value for key, value in fields.items() if value})
        changes.extend(update_financials(current, fetch_financials(inn)))
        changes.extend(update_contracts(current, fetch_tenders(comp["name"], inn)))
        if current:
            state[inn] = current

        print(f"    Изменений: {len(changes)}")
        if baseline or not changes:
            continue

        facts = format_changes(changes)
        priority = "🔴 " if comp["priority"] else ""
        block = f"{priority}{comp['name']} ({comp['region']})\n{facts}"
        if has_food_okved_change(changes):
            block += "\n🍞 Конкурент сменил ОКВЭД на пищевой."
        if ai:
            try:
                analysis = ai.interpret(comp["name"], comp["region"], facts)
            except Exception as exc:
                print(f"    [!] ИИ-анализ недоступен: {type(exc).__name__}")
            else:
                if analysis.strip():
                    block += f"\n\nКомментарий GigaChat\n{analysis.strip()}"
        blocks.append(block)

    if blocks:
        state[PENDING_KEY] = state.get(PENDING_KEY, []) + split_digest(blocks)
    if state != initial_state:
        save_state(state)


def deliver(env: dict) -> bool:
    """Доставить очередь в рабочие часы. Успешные части удаляются по одной."""
    state = load_state()
    pending = state.get(PENDING_KEY, [])
    while pending:
        if not delivery_is_open():
            print("[*] Отправка отложена до рабочего окна Красноярска")
            return True
        if not send_telegram(pending[0], env["TG_BOT_TOKEN"], ADMIN_CHAT_ID):
            return False
        pending.pop(0)
        if not pending:
            del state[PENDING_KEY]
        save_state(state)
        print("[*] Сообщение доставлено в Telegram")
    print("[*] Очередь отправки пуста")
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description="ИИ-дайджест конкурентов ЭЗК")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--baseline", action="store_true", help="обновить снимки без рассылки")
    mode.add_argument("--collect", action="store_true", help="проверить источники и заполнить очередь")
    mode.add_argument("--deliver", action="store_true", help="отправить сообщения из очереди")
    args = parser.parse_args()
    env = os.environ
    if not args.deliver:
        collect(env, baseline=args.baseline)
    if not args.baseline and not args.collect and not deliver(env):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
