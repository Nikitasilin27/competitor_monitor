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

import os
import json
import time
import pathlib
import datetime as dt
import requests
import urllib3

# Отключаем предупреждения SSL для GigaChat (их сертификат иногда ругается)
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ---------------------------------------------------------------- config

# Конкуренты ЭЗК. priority=True — выделяются в дайджесте (болевые).
COMPETITORS = [
    {"inn": "2466108973", "name": "ФЛЕКСОПРИНТ", "region": "Красноярск", "priority": False},
    {"inn": "2466197846", "name": "УФАБРИКА",    "region": "Красноярск", "priority": True},
    {"inn": "1901093595", "name": "ЭЛАСТИКА",    "region": "Абакан",     "priority": False},
    {"inn": "2465364004", "name": "ПАПИРУС",     "region": "Красноярск", "priority": False},
    {"inn": "3812084793", "name": "АСТРУМ",      "region": "Иркутск",    "priority": False},
]

STATE = pathlib.Path("competitor_state.json")   # снапшоты конкурентов; коммитится в репо
ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID", "-1002375937915")

DADATA_PARTY_URL = "https://suggestions.dadata.ru/suggestions/api/4_1/rs/findById/party"
GIGACHAT_OAUTH_URL = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"
GIGACHAT_CHAT_URL = "https://gigachat.devices.sberbank.ru/api/v1/chat/completions"

# Поля ЕГРЮЛ, изменения по которым отслеживаем (ключ в state → человекочитаемое имя)
TRACKED_FIELDS = {
    "director":   "Директор",
    "address":    "Юридический адрес",
    "okved":      "Основной ОКВЭД",
    "status":     "Статус компании",
    "reg_date":   "Дата регистрации",
    "founders":   "Учредители",
}


# ---------------------------------------------------------------- env

def _read_env() -> dict:
    """Считать обязательные env-переменные; падаем с понятным сообщением."""
    keys = ("DADATA_TOKEN", "TG_BOT_TOKEN", "GIGACHAT_CLIENT_ID", "GIGACHAT_CLIENT_SECRET")
    env = {k: os.environ.get(k, "") for k in keys}
    missing = [k for k, v in env.items() if not v]
    if missing:
        raise EnvironmentError(f"Не заданы env-переменные: {', '.join(missing)}")
    return env


# ---------------------------------------------------------------- state

def load_state() -> dict:
    """Загрузить прошлые снапшоты конкурентов из JSON."""
    if STATE.exists():
        try:
            return json.loads(STATE.read_text())
        except (json.JSONDecodeError, IOError):
            print("[!] competitor_state.json повреждён — начинаем с чистого листа")
    return {}


def save_state(state: dict):
    """Сохранить снапшоты в JSON (коммитится в репо через GitHub Actions)."""
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2))
    print(f"[*] competitor_state.json сохранён: {len(state)} конкурентов")


# ---------------------------------------------------------------- data sources

def fetch_dadata_party(inn: str, token: str) -> dict | None:
    """Получить карточку компании из DaData (find-party по ИНН).
    Возвращает data-объект или None при ошибке/пустом ответе."""
    headers = {
        "Authorization": f"Token {token}",
        "Content-Type": "application/json",
    }
    for attempt in range(3):
        try:
            r = requests.post(
                DADATA_PARTY_URL,
                headers=headers,
                json={"query": inn},
                timeout=30,
            )
            r.raise_for_status()
            suggestions = r.json().get("suggestions") or []
            if not suggestions:
                print(f"    [!] DaData: пусто для ИНН {inn}")
                return None
            return suggestions[0].get("data", {})
        except Exception as exc:
            wait = 2 ** attempt
            print(f"    [!] DaData (попытка {attempt+1}/3) ИНН {inn}: {exc} — ждём {wait}с")
            time.sleep(wait)
    print(f"    [!] DaData: пропускаем ИНН {inn} после 3 неудачных попыток")
    return None


def snapshot_from_dadata(data: dict) -> dict:
    """Вытащить из DaData-карточки только отслеживаемые поля в плоский словарь."""
    management = data.get("management") or {}
    state_obj = data.get("state") or {}
    address_obj = data.get("address") or {}

    # Учредители: DaData free отдаёт не всегда — берём что есть
    founders = data.get("founders") or []
    founders_str = "; ".join(
        (f.get("name") or f.get("fio") or "") + (f" ({f.get('inn')})" if f.get("inn") else "")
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
        "address": address_obj.get("value") or "",
        "okved": data.get("okved") or "",
        "status": state_obj.get("status") or "",
        "reg_date": reg_date,
        "founders": founders_str,
    }


def fetch_financials(inn: str) -> dict | None:
    """Попытка получить финотчётность из ГИР БО ФНС.
    ВНИМАНИЕ: публичный эндпоинт хрупкий. При любой ошибке возвращаем None
    и НЕ роняем пайплайн. В дайджесте напишем 'финданные недоступны'."""
    try:
        # Публичный поиск организации по ИНН на bo.nalog.gov.ru
        url = f"https://bo.nalog.gov.ru/bo-webservices/orgs/search?query={inn}"
        r = requests.get(url, timeout=20, verify=False)
        if not r.ok:
            return None
        data = r.json()
        # Структура ответа может меняться — берём первую организацию если есть
        orgs = data if isinstance(data, list) else data.get("orgs", [])
        if not orgs:
            return None
        # Здесь можно достать выручку/прибыль если структура известна.
        # Для MVP возвращаем только факт наличия записи.
        return {"found": True, "raw": str(orgs[0])[:200]}
    except Exception as exc:
        print(f"    [!] ГИР БО для ИНН {inn}: {exc} (пропускаем)")
        return None


# ---------------------------------------------------------------- diff

def detect_changes(old_snap: dict, new_snap: dict) -> list[dict]:
    """Сравнить два снапшота и вернуть список изменений."""
    changes = []
    for field_key, field_name in TRACKED_FIELDS.items():
        old_val = (old_snap.get(field_key) or "").strip()
        new_val = (new_snap.get(field_key) or "").strip()
        if old_val != new_val and new_val:
            changes.append({
                "field": field_name,
                "old": old_val,
                "new": new_val,
            })
    return changes


def format_changes_for_ai(changes: list[dict]) -> str:
    """Список изменений → текст для промпта ИИ."""
    lines = []
    for ch in changes:
        if ch["old"]:
            lines.append(f"- {ch['field']}: было «{ch['old']}» → стало «{ch['new']}»")
        else:
            lines.append(f"- {ch['field']}: «{ch['new']}»")
    return "\n".join(lines)


# ---------------------------------------------------------------- AI (GigaChat)

class GigaChatClient:
    """Минимальный клиент GigaChat API (бесплатный тир)."""

    def __init__(self, client_id: str, client_secret: str):
        self.client_id = client_id
        self.client_secret = client_secret
        self._token = None
        self._token_expires = 0

    def _get_token(self) -> str:
        """OAuth2-токен; кэшируем до истечения."""
        if self._token and time.time() < self._token_expires:
            return self._token

        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "RqUID": "f0a1b2c3-d4e5-6789-abcd-ef0123456789",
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

    def interpret(self, competitor_name: str, competitor_region: str,
                  changes_text: str) -> str:
        """Отправить изменения конкурента в ИИ, получить интерпретацию."""
        token = self._get_token()
        prompt = (
            f"Ты — бизнес-аналитик типографии «ЭЗК» (этикетка и бумажная упаковка, "
            f"Красноярский край). Проанализируй изменения конкурента за неделю.\n\n"
            f"Конкурент: {competitor_name} ({competitor_region})\n"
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


# ---------------------------------------------------------------- outputs

def send_telegram(text: str, tg_token: str, chat_id: str) -> bool:
    """Отправить сообщение в Telegram (HTML). Возвращает True при успехе."""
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


def build_digest(competitor_blocks: list[str], week_label: str) -> str:
    """Собрать итоговый дайджест из блоков конкурентов."""
    header = (
        f"📊 <b>ДАЙДЖЕСТ КОНКУРЕНТОВ ЭЗК</b>\n"
        f"Неделя: {week_label}\n"
        f"{'─' * 30}"
    )
    return header + "\n\n" + "\n\n".join(competitor_blocks)


def format_competitor_block(comp: dict, ai_text: str, changes_count: int) -> str:
    """Один блок конкурента для дайджеста."""
    marker = "🔴 " if comp["priority"] else ""
    name_line = f"{marker}<b>{comp['name']}</b> ({comp['region']})"
    events_line = f"Изменений за неделю: {changes_count}"
    return f"{name_line}\n{events_line}\n{ai_text}"


# ---------------------------------------------------------------- main

def get_week_label() -> str:
    """Метка текущей недели: '18–24 ноября 2026'."""
    today = dt.date.today()
    week_start = today - dt.timedelta(days=today.weekday())
    week_end = week_start + dt.timedelta(days=6)
    months = ["января", "февраля", "марта", "апреля", "мая", "июня",
              "июля", "августа", "сентября", "октября", "ноября", "декабря"]
    return (f"{week_start.day} {months[week_start.month-1]} – "
            f"{week_end.day} {months[week_end.month-1]} {week_end.year}")


def run_baseline(env: dict):
    """--baseline: первый прогон. Записываем снапшоты без ИИ и Telegram."""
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
        time.sleep(0.3)
    save_state(state)
    print("[*] Baseline завершён. Следующий запуск будет сравнивать с этим состоянием.")


def run_normal(env: dict):
    """Боевой прогон: дифф → ИИ → Telegram."""
    print("[*] Запуск еженедельного мониторинга конкурентов...")
    state = load_state()
    is_first = len(state) == 0

    if is_first:
        print("[!] Состояние пустое — выполняю baseline вместо боевого прогона")
        run_baseline(env)
        return

    gigachat = GigaChatClient(env["GIGACHAT_CLIENT_ID"], env["GIGACHAT_CLIENT_SECRET"])
    blocks = []
    new_state = {}

    for comp in COMPETITORS:
        inn = comp["inn"]
        print(f"[*] {comp['name']} (ИНН {inn})...")

        # 1. Получаем текущие данные
        data = fetch_dadata_party(inn, env["DADATA_TOKEN"])
        if not data:
            blocks.append(f"<b>{comp['name']}</b>\n⚠️ Не удалось получить данные")
            new_state[inn] = state.get(inn, {})
            continue

        new_snap = snapshot_from_dadata(data)
        new_state[inn] = new_snap

        # 2. Определяем изменения
        old_snap = state.get(inn, {})
        changes = detect_changes(old_snap, new_snap)

        if not changes:
            print(f"    Изменений нет")
            status = "🟢 Изменений нет. Стабильное состояние."
            blocks.append(format_competitor_block(comp, status, 0))
        else:
            print(f"    Изменений: {len(changes)}")
            changes_text = format_changes_for_ai(changes)
            try:
                ai_text = gigachat.interpret(comp["name"], comp["region"], changes_text)
                blocks.append(format_competitor_block(comp, ai_text, len(changes)))
            except Exception as exc:
                print(f"    [!] GigaChat ошибка: {exc}")
                fallback = f"Изменения: {changes_text}"
                blocks.append(format_competitor_block(comp, fallback, len(changes)))

        # 3. Пробуем финданные (не критично если не получится)
        fin = fetch_financials(inn)
        if fin:
            print(f"    Финданные: найдены")
        else:
            print(f"    Финданные: недоступны (ок для MVP)")

        time.sleep(0.5)  # мягкий rate-limit между конкурентами

    # 4. Отправляем дайджест
    week_label = get_week_label()
    digest = build_digest(blocks, week_label)
    ok = send_telegram(digest, env["TG_BOT_TOKEN"], ADMIN_CHAT_ID)
    if ok:
        print("[*] Дайджест отправлен в Telegram")
    else:
        print("[!] Дайджест НЕ отправлен — проверь токен/чат")

    # 5. Сохраняем новое состояние
    save_state(new_state)
    print("[*] Завершено")


def main():
    import argparse
    parser = argparse.ArgumentParser(description="ИИ-дайджест конкурентов ЭЗК")
    parser.add_argument("--baseline", action="store_true",
                        help="первый прогон: записать состояние без ИИ")
    args = parser.parse_args()

    env = _read_env()

    if args.baseline:
        run_baseline(env)
    else:
        run_normal(env)


if __name__ == "__main__":
    main()