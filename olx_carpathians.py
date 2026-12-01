#!/usr/bin/env python3
"""
Мониторинг OLX: посуточная аренда домов/коттеджей/срубов в Карпатах.
Новые подходящие объявления отправляются в Telegram-группу.

Только стандартная библиотека Python 3.9+.

Запуск:
  python olx_carpathians.py --dry-run     # показать подходящие, ничего не отправлять и не сохранять
  python olx_carpathians.py               # боевой режим (нужны TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)
"""
import argparse
import datetime as dt
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# ───────────────────────── НАСТРОЙКИ ─────────────────────────
def _env(name, default):
    v = os.environ.get(name)
    return type(default)(v) if v not in (None, "") else default

BUDGET_MAX = _env("BUDGET_MAX", 70000)        # грн за всё проживание
BUDGET_SOFT = _env("BUDGET_SOFT", 50000)      # ниже — «в бюджете», выше — «верхняя граница»
NIGHTS_MIN = _env("NIGHTS_MIN", 7)
NIGHTS_MAX = _env("NIGHTS_MAX", 10)
MIN_SLEEPS = _env("MIN_SLEEPS", 5)            # 2 взрослых + 3 детей
MIN_ROOMS = _env("MIN_ROOMS", 2)
CHECKIN = "2026-12-24"
STOP_AFTER = _env("STOP_AFTER", "2026-12-24") # после этой даты уведомления прекращаются
FX = {"UAH": 1.0, "USD": _env("FX_USD", 42.0), "EUR": _env("FX_EUR", 48.0)}

MAX_PAGES = _env("MAX_PAGES", 25)
MAX_SEND_PER_RUN = _env("MAX_SEND_PER_RUN", 40)
BACKLOG_B = _env("BACKLOG_B", 20)  # сколько вариантов без упоминания резервного питания слать на первом запуске
REGIONS = ["if", "zak"]  # Ивано-Франковская, Закарпатская
BASE = "https://www.olx.ua/uk/zhytlo-podobovo/podobovo-pohodynno-budynky/{region}/"

# Равнинные города/не Карпаты — отбрасываем
EXCLUDE_CITIES = {
    "Івано-Франківськ", "Калуш", "Коломия", "Бурштин", "Галич", "Тлумач",
    "Берегове", "Ізки", "Ужгород", "Мукачево", "Хуст", "Іршава", "Виноградів",
    "Чоп", "Дийда", "Велятино", "Чинадієво", "Перечин", "Шаян",
}
# Желательные места — бонус к рейтингу (первые в выдаче)
PRIORITY = {
    "Поляниця (Буковель)": 5, "Поляниця": 5, "Яремче": 5, "Татарів": 5,
    "Ворохта": 4, "Микуличин": 4, "Яблуниця": 4, "Дземброня": 4, "Ямна": 3,
    "Дора": 3, "Ворохта": 4, "Слобода": 2, "Космач": 2, "Верховина": 2,
    "Ясіня": 2, "Пилипець": 2, "Синевирська Поляна": 2,
}

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seen.json")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

# ───────────────────────── РЕГУЛЯРКИ ─────────────────────────
RE_POWER = re.compile(
    r"генератор|інвертор|інвертер|інверторн|инвертор|дбж|\bups\b|"
    r"(?:безперебійн|бесперебойн)\w*\s+(?:\w+\s+)?(?:електр|электр|живлен|питан|харчув|світл|свет)|"
    r"джерел\w*\s+безперебійн|"
    r"резервн\w*\s+(?:живлен|електро|электро|джерел|харчув|світл|свет|питан)|"
    r"автономн\w*\s+(?:живлен|електро|электро|світл|свет|питан)|"
    r"ecoflow|bluetti|електростанці|электростанци|акумуляторн\w+\s+станц|павербанк|"
    r"без\s+світла\s+не\s+залиш|світло\s+(?:є\s+)?завжди|свет\s+всегда",
    re.I)
RE_HEAT_AUTO = re.compile(
    r"автономн\w*\s+(?:опален|отоплен)|індивідуальн\w+\s+опален|индивидуальн\w+\s+отоплен|"
    r"(?:газов|твердопаливн|електро|электро|власн)\w*\s+(?:котел|котёл)|котел|котёл", re.I)
RE_HEAT_OTHER = re.compile(r"камін|камин|\bпіч\w*|\bпеч[ьи]|тепл\w+\s+(?:підлог|пол)", re.I)
RE_KITCHEN = re.compile(r"кухн|кухон", re.I)
RE_PER_PERSON = re.compile(
    r"(?:з|за|від|с|от)\s*(?:особи|людини|ос\.|чол\.|человека|персоны)|"
    r"/\s*(?:особ|люд|чол|чел)|грн\.?\s*/\s*ос", re.I)

COOK = {"stove", "hob", "oven", "multi-cooking"}
INFRA = {
    "restaurant_cafe_bar": "кафе/бар", "supermarket_shop": "магазин", "market": "рынок",
    "park": "парк", "playground": "детская площадка", "farmacy": "аптека",
    "mountain-skiing": "горнолыжка", "entertaining": "развлечения",
}


# ───────────────────────── СЕТЬ ─────────────────────────
def http_get(url, tries=4):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA, "Accept-Language": "uk-UA,uk;q=0.9",
                "Accept": "text/html,application/xhtml+xml"})
            with urllib.request.urlopen(req, timeout=40) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:  # noqa
            last = e
            time.sleep(3 * (i + 1))
    raise RuntimeError(f"GET {url}: {last}")


def parse_listing(page_html):
    m = re.search(r'window\.__PRERENDERED_STATE__\s*=\s*"(.*?)";\s*\n?\s*window', page_html, re.S)
    if not m:
        raise RuntimeError("не найден __PRERENDERED_STATE__ (OLX изменил страницу или заблокировал запрос)")
    data = json.loads(json.loads('"' + m.group(1) + '"'))
    return data["listing"]["listing"]


def fetch_all():
    ads, errors = {}, 0
    for region in REGIONS:
        page, total = 1, 1
        while page <= min(total, MAX_PAGES):
            url = BASE.format(region=region) + "?" + urllib.parse.urlencode(
                {"page": page, "search[order]": "created_at:desc"})
            try:
                L = parse_listing(http_get(url))
            except Exception as e:  # noqa
                print(f"[warn] {region} p{page}: {e}", file=sys.stderr)
                errors += 1
                break
            total = L.get("totalPages") or 1
            for a in L.get("ads", []):
                ads[a["id"]] = a
            page += 1
            time.sleep(1.0)
    return ads, errors


# ───────────────────────── ОЦЕНКА ─────────────────────────
def pdict(ad):
    out = {}
    for p in ad.get("params", []):
        out[p["key"]] = p
    return out


def num(x):
    m = re.search(r"\d+", str(x or ""))
    return int(m.group()) if m else None


def evaluate(ad):
    """Вернёт dict с описанием, если объявление подходит, иначе None."""
    loc = ad.get("location") or {}
    city = loc.get("cityName") or ""
    if city in EXCLUDE_CITIES:
        return None
    if not ad.get("isActive", True):
        return None

    P = pdict(ad)
    text = re.sub(r"<[^>]+>", " ", f"{ad.get('title','')} {ad.get('description','')}")
    notes, warns = [], []

    # --- кухня (обязательно)
    appl = set((P.get("appliances_2") or {}).get("normalizedValue") or [])
    cook = appl & COOK
    if cook:
        kitchen = "плита/варочная" + (", холодильник" if "fridge" in appl else "")
    elif RE_KITCHEN.search(text):
        kitchen = "упомянута в описании"
    else:
        return None

    # --- вместимость
    sleeps = num((P.get("sleep_places") or {}).get("normalizedValue"))
    rooms = num((P.get("number_of_rooms") or {}).get("normalizedValue"))
    m = re.search(r"(?:на|до|вмістить|розрахован\w*\s+на)\s*(\d{1,2})\s*(?:осіб|чол|людей|гост|мест|місц)", text, re.I)
    if sleeps is None and m:
        sleeps = int(m.group(1))
    if sleeps is not None and sleeps < MIN_SLEEPS:
        return None
    if rooms is not None and rooms < MIN_ROOMS:
        return None
    min_nights = num((P.get("minimum_rental_days") or {}).get("normalizedValue")) or 1
    if min_nights > NIGHTS_MAX:
        return None
    if min_nights > NIGHTS_MIN:
        warns.append(f"минимум {min_nights} ночей")

    # --- цена
    price = (ad.get("price") or {}).get("regularPrice") or {}
    val, cur = price.get("value"), price.get("currencyCode") or "UAH"
    per_night = None
    price_txt = (ad.get("price") or {}).get("displayValue") or "цена не указана"
    per_person = bool(RE_PER_PERSON.search(text)) or bool(RE_PER_PERSON.search(price_txt))
    if val:
        per_night = val * FX.get(cur, 1.0)
        if per_person:
            per_night *= 5
            warns.append("похоже, цена за человека — посчитано на 5 чел.")
        elif per_night < 1200 and (sleeps or 0) >= 6:
            per_person = True
            per_night *= 5
            warns.append("очень низкая цена — вероятно, за человека; посчитано на 5 чел.")
        if per_night * NIGHTS_MIN > BUDGET_MAX:
            return None
    else:
        warns.append("цена не указана")
    t7 = per_night * NIGHTS_MIN if per_night else None
    t10 = per_night * NIGHTS_MAX if per_night else None
    if t7 is not None and t10 > BUDGET_MAX:
        warns.append(f"{NIGHTS_MAX} ночей выйдет дороже {BUDGET_MAX//1000} тыс.")
    zone = ""
    if t7 is not None:
        zone = "в бюджете" if t7 <= BUDGET_SOFT else "верхняя граница бюджета"

    # --- отопление
    comfort = set((P.get("comfort_2") or {}).get("normalizedValue") or [])
    if "heating_system" in comfort or RE_HEAT_AUTO.search(text):
        heat, heat_ok = "автономное отопление", True
    elif RE_HEAT_OTHER.search(text) or "heated_floors" in comfort:
        heat, heat_ok = "печь/камин/тёплые полы — уточнить, автономное ли", False
    else:
        heat, heat_ok = "не указано — уточнить", False

    # --- резервное питание (только по тексту)
    mp = RE_POWER.search(text)
    power = mp.group(0).strip() if mp else None

    # --- инфраструктура
    infra_set = set((P.get("infrastructure4_500_m") or {}).get("normalizedValue") or [])
    infra = [INFRA[k] for k in INFRA if k in infra_set]
    infra_score = len(infra_set & {"restaurant_cafe_bar", "supermarket_shop", "park", "playground"})

    # --- дети
    add = set((P.get("additional_2") or {}).get("normalizedValue") or [])
    kids = "with_children" in add
    if P.get("additional_2") and not kids:
        warns.append("не отмечено «можно с детьми»")

    score = (PRIORITY.get(city, 0) + (4 if heat_ok else 0) + (5 if power else 0)
             + infra_score + (1 if kids else 0))
    if t7 is not None and t7 <= BUDGET_SOFT:
        score += 2
    if not loc.get("cityName"):
        return None
    return dict(
        id=ad["id"], url=ad["url"], title=ad.get("title", "").strip(), city=city,
        region=loc.get("regionName", ""), price_txt=price_txt, per_night=per_night,
        t7=t7, t10=t10, zone=zone, sleeps=sleeps, rooms=rooms, kitchen=kitchen,
        heat=heat, heat_ok=heat_ok, power=power, infra=infra, kids=kids,
        warns=warns, score=score, min_nights=min_nights,
        type=(P.get("property_type_houses") or {}).get("value", ""),
        dist=(P.get("city_distance") or {}).get("value", ""),
    )


# ───────────────────────── СООБЩЕНИЕ ─────────────────────────
def fmt_money(x):
    return f"{int(round(x, -2)):,}".replace(",", " ")


def render(r):
    e = html.escape
    L = []
    L.append(f"🏡 <b>{e(r['title'][:120])}</b>")
    L.append(f"📍 {e(r['city'])} ({e(r['region'])})" + (f" · {e(r['type'])}" if r["type"] else ""))
    if r["per_night"]:
        L.append(f"💰 {e(r['price_txt'])}/ночь → {NIGHTS_MIN} н.: <b>{fmt_money(r['t7'])} ₴</b>, "
                 f"{NIGHTS_MAX} н.: <b>{fmt_money(r['t10'])} ₴</b> ({e(r['zone'])})")
    else:
        L.append("💰 цена не указана")
    cap = []
    if r["sleeps"]:
        cap.append(f"спальных мест: {r['sleeps']}+" if r["sleeps"] >= 6 else f"спальных мест: {r['sleeps']}")
    if r["rooms"]:
        cap.append(f"комнат: {r['rooms']}")
    if cap:
        L.append("🛏 " + ", ".join(cap))
    L.append(f"✅ Кухня: {e(r['kitchen'])}")
    L.append(("✅ " if r["heat_ok"] else "⚠️ ") + "Отопление: " + e(r["heat"]))
    if r["power"]:
        L.append(f"✅ Резервное питание: упомянуто («{e(r['power'])}») — уточните детали")
    else:
        L.append("⚠️ Резервное питание: в объявлении не указано — спросить хозяина")
    if r["infra"]:
        L.append("🏪 До 500 м: " + ", ".join(r["infra"]))
    else:
        L.append("🏪 Инфраструктура рядом не указана")
    for w in r["warns"]:
        L.append(f"❗ {e(w)}")
    L.append(f"🔗 {r['url']}")
    L.append("<i>Свободные даты с 24.12 и итоговую цену на праздники уточняйте у хозяина.</i>")
    return "\n".join(L)


def tg_send(token, chat, text):
    data = urllib.parse.urlencode({
        "chat_id": chat, "text": text, "parse_mode": "HTML",
        "disable_web_page_preview": "false"}).encode()
    for i in range(4):
        try:
            with urllib.request.urlopen(
                    urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data),
                    timeout=30) as r:
                return json.loads(r.read())["ok"]
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            if e.code == 429:
                time.sleep(int((re.search(r'retry_after":\s*(\d+)', body) or [0, 5])[1]) + 1)
                continue
            print(f"[tg] HTTP {e.code}: {body}", file=sys.stderr)
            return False
        except Exception as e:  # noqa
            print(f"[tg] {e}", file=sys.stderr)
            time.sleep(3)
    return False


# ───────────────────────── MAIN ─────────────────────────
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa
        return {"seen": {}, "last_alert": ""}


def save_state(st):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1, sort_keys=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    today = dt.date.today().isoformat()
    if today > STOP_AFTER and not args.dry_run:
        print("Дата заезда прошла — мониторинг выключен.")
        return 0

    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not args.dry_run and not (token and chat):
        print("Нужны TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID", file=sys.stderr)
        return 2

    st = load_state()
    ads, errors = fetch_all()
    print(f"Загружено объявлений: {len(ads)}, ошибок страниц: {errors}")
    if not ads:
        if not args.dry_run and st.get("last_alert") != today:
            tg_send(token, chat, "⚠️ Мониторинг OLX (Карпаты): не удалось загрузить выдачу — "
                                 "возможно, OLX блокирует запросы. Проверьте GitHub Actions.")
            st["last_alert"] = today
            save_state(st)
        return 1

    matches = [r for r in (evaluate(a) for a in ads.values()) if r]
    matches.sort(key=lambda r: -r["score"])
    # Ярус C: ни автономное отопление, ни резервное питание не подтверждены — не шлём.
    matches = [r for r in matches if r["heat_ok"] or r["power"]]
    first_run = not st["seen"]
    new = [r for r in matches if str(r["id"]) not in st["seen"]]
    # Ярус B (отопление есть, про питание не сказано): на первом запуске — только топ-N, остальное молча в архив
    tier_a = [r for r in new if r["power"]]
    tier_b = [r for r in new if not r["power"]]
    silent = []
    if first_run and len(tier_b) > BACKLOG_B:
        silent, tier_b = tier_b[BACKLOG_B:], tier_b[:BACKLOG_B]
    new = sorted(tier_a + tier_b, key=lambda r: -r["score"])
    print(f"Подходят: {len(matches)}, новых: {len(new)}")

    if args.dry_run:
        for r in new[:int(os.environ.get("SHOW", 10))]:
            print("-" * 60)
            print(re.sub(r"<[^>]+>", "", html.unescape(render(r))))
        return 0

    sent = 0
    for r in new[:MAX_SEND_PER_RUN]:
        if tg_send(token, chat, render(r)):
            st["seen"][str(r["id"])] = {"t": today, "p": r["per_night"]}
            sent += 1
            time.sleep(1.2)
    for r in silent:
        st["seen"][str(r["id"])] = {"t": today, "p": r["per_night"]}
    if sent:
        tg_send(token, chat, f"Найдено новых вариантов: {sent}" +
                (f" (ещё {len(new) - sent} придут в следующий запуск)" if len(new) > sent else ""))
    # чистим из state объявления, которых давно нет в выдаче
    live = {str(i) for i in ads}
    st["seen"] = {k: v for k, v in st["seen"].items() if k in live or v["t"] >= (dt.date.today() - dt.timedelta(days=14)).isoformat()}
    save_state(st)
    print(f"Отправлено: {sent}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
