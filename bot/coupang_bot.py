"""Coupang chegirmalarini (avto moy, avto qismlar, brend kiyim, oyoq kiyim)
Telegram guruhiga kuniga 3 marta tashlaydigan bot.

Faqat Python standart kutubxonasi ishlatiladi.
Muhit o'zgaruvchilari: APIFY_TOKEN, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID.
"""

import argparse
import datetime
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

# ===== SOZLAMALAR (shu yerni o'zgartirsangiz bo'ladi) =====
# (postdagi nomi, Coupang'da qidiriladigan so'zlar — koreyscha).
# Har kuni har bo'limdan navbatdagi bitta so'z olinadi, shuning uchun mahsulotlar almashib turadi.
# So'zlar ko'p bo'lsa, bir xil qidiruv kamroq qaytadi va yangi mahsulotlar ko'proq chiqadi.
KEYWORDS = [
    ("🛢 Avto moy", ["엔진오일", "합성 엔진오일", "엔진오일 5W30", "미션오일", "디젤 엔진오일",
                    "엔진오일 0W20", "가솔린 엔진오일", "모빌원 엔진오일", "쉘 엔진오일", "캐스트롤 엔진오일"]),
    ("🔧 Avto ehtiyot qismlar", ["자동차 부품", "와이퍼", "자동차 배터리", "에어필터", "브레이크 패드",
                                "자동차 전구", "차량용 에어컨 필터", "오일필터", "점화플러그", "자동차 LED 전구"]),
    ("👕 Brend kiyim", ["나이키 의류", "아디다스 의류", "노스페이스", "뉴발란스 의류", "푸마 의류",
                       "언더아머", "나이키 후드티", "아디다스 트레이닝복", "노스페이스 패딩", "리복 의류"]),
    ("👟 Oyoq kiyim", ["운동화", "나이키 운동화", "아디다스 운동화", "뉴발란스 운동화", "러닝화",
                      "스니커즈", "컨버스", "반스 운동화", "아식스 운동화", "푸마 운동화"]),
]
REPEAT_DAYS = 10          # bir mahsulot shuncha kun ichida qayta yuborilmaydi
HISTORY_PATH = "data/posted.json"
PER_KEYWORD = 12          # har bir so'zdan nechta mahsulot olinadi (bepul $5 limit uchun)
SLOTS = {"morning": 5, "noon": 10, "evening": 5}   # 08:00, 12:00, 18:00
SLOT_HOURS = {"morning": 8, "noon": 12, "evening": 18}  # Koreya vaqti
LATE_LIMIT_HOURS = 3      # GitHub shundan ko'p kechiksa, o'sha vaqt o'tkazib yuboriladi
MAX_FETCH_ATTEMPTS = 8    # Apify ishlamasa, kuniga shuncha martadan ko'p urinmaydi
POOL_PATH = "data/pool.json"
# ===========================================================
TOTAL = sum(SLOTS.values())
PAUSE_SECONDS = 4
# timeout=280: dastur 300 s lik kutish chegarasidan oldin to'xtab, topganini qaytaradi
APIFY_URL = (
    "https://api.apify.com/v2/acts/piotrv1001~coupang-listings-scraper/"
    "run-sync-get-dataset-items?timeout=280"
)
# asosiy qidiruvchi ishlamay qolsa (masalan, HTTP 429) — boshqa ishlab chiquvchining qidiruvchisi
BACKUP_URL = (
    "https://api.apify.com/v2/acts/memo23~coupang-scraper/"
    "run-sync-get-dataset-items?timeout=280"
)
TITLE_MAX = 300
IMAGE_KEYS = ("image", "imageUrl", "imageURL", "thumbnail", "productImage")
PRICE_KEYS = ("price", "salePrice", "finalPrice")


def to_number(v):
    """45, "45%", "21,900원" -> raqam; bo'sh yoki noto'g'ri qiymat -> None."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return v
    # faqat birinchi raqamni olamiz: "21,900원 (10g당 1,234원)" -> 21900
    m = re.search(r"\d[\d,]*(?:\.\d+)?", str(v))
    if not m:
        return None
    n = float(m.group().replace(",", ""))
    return int(n) if n.is_integer() else n


def _price(item):
    for key in PRICE_KEYS:
        p = to_number(item.get(key))
        if p:
            return p
    return None


def _discount(item):
    d = to_number(item.get("discountPercentage"))
    if d and d < 1:          # 0.27 ko'rinishida kelsa — 27%
        d = round(d * 100)
    if d:
        return d
    # chegirma foizi berilmagan bo'lsa — narxlardan hisoblaymiz
    price, old = _price(item), to_number(item.get("listPrice"))
    if price and old and old > price:
        return round(100 * (1 - price / old))
    return 0


def pick_top(items, n):
    """Chegirma foizi bo'yicha kamayish tartibida, takrorsiz, eng yaxshi n ta."""
    seen = set()
    unique = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if not item.get("title") and not item.get("url"):
            continue
        key = item.get("productId") or item.get("url") or item.get("title")
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    unique.sort(key=_discount, reverse=True)
    return unique[:n]


def find_image(item):
    for key in IMAGE_KEYS:
        v = item.get(key)
        if isinstance(v, str):
            if v.startswith("//"):
                v = "https:" + v
            if v.startswith(("http://", "https://")):
                return v
    return None


def _won(n):
    return f"{int(round(n)):,}₩"


def format_caption(item):
    raw_title = str(item.get("title") or "Mahsulot")
    if len(raw_title) > TITLE_MAX:
        raw_title = raw_title[: TITLE_MAX - 1] + "…"
    title = html.escape(raw_title)
    url = html.escape(str(item.get("url") or ""), quote=True)
    discount = _discount(item)

    price = _price(item)
    old = to_number(item.get("listPrice"))

    head = f"🔥 <b>-{int(round(discount))}%</b>  {title}" if discount > 0 else f"🔥 {title}"
    lines = [head]
    if item.get("_category"):
        lines.insert(0, f"<i>{html.escape(str(item['_category']))}</i>")
    if price:
        if old and old > price:
            lines.append(f"<s>{_won(old)}</s>  →  <b>{_won(price)}</b>")
        else:
            lines.append(f"<b>{_won(price)}</b>")
    if url:
        lines.append(f'🛒 <a href="{url}">Coupang\'da ko\'rish</a>')
    return "\n".join(lines)


class HttpError(RuntimeError):
    def __init__(self, code, body):
        super().__init__(f"HTTP {code}: {body[:300]}")
        self.code = code
        self.body = body

    def params(self):
        try:
            return json.loads(self.body).get("parameters") or {}
        except (ValueError, AttributeError):
            return {}


def _post_json(url, payload, headers=None, timeout=60):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise HttpError(e.code, e.read().decode("utf-8", "replace")[:500]) from None


def explain_failure(token, error, lines=6):
    """Muvaffaqiyatsiz Apify run'ining aniq sababi (holati va log oxiri); topilmasa bo'sh matn."""
    found = re.search(r"run ID: (\w+)", str(error))
    if not found:
        return ""
    base = f"https://api.apify.com/v2/actor-runs/{found.group(1)}"

    def get(url):
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read().decode("utf-8", "replace")

    try:
        run = json.loads(get(base)).get("data") or {}
        tail = [ln[:300] for ln in get(base + "/log").splitlines() if ln.strip()][-lines:]
    except Exception as e:
        return f"Apify logi o'qilmadi: {e}"
    head = f"Apify: {run.get('status')} — {run.get('statusMessage') or 'izohsiz'}"
    return "\n".join([head, *tail])


def _run_actor(url, token, payload):
    data = _post_json(url, payload, headers={"Authorization": f"Bearer {token}"},
                      timeout=330)  # Apify o'zi 300 s da 408 qaytaradi
    if not isinstance(data, list):
        raise RuntimeError(f"Apify kutilmagan javob qaytardi: {str(data)[:200]}")
    return [normalize(i) for i in data if isinstance(i, dict)]


def fetch_keyword(token, keyword, max_results=PER_KEYWORD):
    """Coupang'da kalit so'z bo'yicha qidiradi (token sarlavhada, URL'da emas).
    Asosiy qidiruvchi ishlamasa, zaxirasi bilan urinib ko'radi."""
    try:
        return _run_actor(APIFY_URL, token, {"searchTerms": [keyword], "maxResults": max_results})
    except Exception as e:
        print(f"  '{keyword}': asosiy qidiruvchi ishlamadi, zaxirasi sinab ko'riladi. {e}")
        reason = explain_failure(token, e)
        if reason:
            print(reason)
    try:
        return _run_actor(BACKUP_URL, token, {"searchQueries": [keyword], "maxItems": max_results})
    except Exception as e:
        raise RuntimeError(f"zaxira ham ishlamadi: {e}\n{explain_failure(token, e)}".strip()) from None


def normalize(item):
    """haketa/coupang-scraper maydonlarini bot ishlatadigan nomlarga o'tkazadi."""
    out = dict(item)
    for src, dst in (("salesPrice", "price"), ("currentPrice", "price"),
                     ("originalPrice", "listPrice"), ("basePrice", "listPrice"),
                     ("productUrl", "url"), ("discountRate", "discountPercentage"),
                     ("discountPercent", "discountPercentage")):
        if out.get(src) is not None and out.get(dst) is None:
            out[dst] = out[src]
    images = out.get("images")
    if isinstance(images, str):
        try:
            images = json.loads(images)
        except ValueError:
            images = None
    if isinstance(images, list) and images and isinstance(images[0], str):
        out.setdefault("image", images[0])
    return out


def keywords_for(day):
    """Shu kun uchun har bo'limdan bitta so'z: [(nomi, so'z), ...]."""
    n = datetime.date.fromisoformat(day).toordinal()
    return [(label, kws[n % len(kws)]) for label, kws in KEYWORDS]


def collect(token, day=None):
    """Har bir kalit so'z bo'yicha qidiradi; {nomi: [mahsulotlar]} qaytaradi."""
    by_cat, errors = {}, []
    for label, keyword in keywords_for(day or today_kst()):
        try:
            items = fetch_keyword(token, keyword)
        except Exception as e:
            print(f"  '{keyword}' qidirilmadi: {e}")
            errors.append(keyword)
            continue
        for item in items:
            if isinstance(item, dict):
                item["_category"] = label
        by_cat[label] = items
        print(f"  {label}: {len(items)} ta mahsulot")
    if not by_cat:
        raise RuntimeError("hech bir kalit so'z bo'yicha ma'lumot olinmadi")
    return by_cat


def _key(item):
    pid = item.get("productId") or item.get("id")
    if pid:
        return str(pid)
    url = str(item.get("url") or "").split("?")[0]
    return url or str(item.get("title") or "")


def load_history(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def recent_keys(hist, today, days=REPEAT_DAYS):
    cutoff = (datetime.date.fromisoformat(today) - datetime.timedelta(days=days)).isoformat()
    return {k for k, d in hist.items() if isinstance(d, str) and d > cutoff}


def save_history(path, hist, today, days=REPEAT_DAYS):
    keep = recent_keys(hist, today, days)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({k: hist[k] for k in sorted(keep)}, f, ensure_ascii=False, indent=1)


def build_queue(by_cat, total=TOTAL, exclude=frozenset()):
    """Har bo'limdan navbatma-navbat eng katta chegirmani oladi (aralash), takrorsiz.
    exclude — yaqinda yuborilgan mahsulotlar kaliti, ular tashlab ketiladi."""
    lists = [[i for i in pick_top(items, len(items)) if _discount(i) > 0]
             for items in by_cat.values()]
    queue, seen = [], set(exclude)
    while len(queue) < total and any(lists):
        for lst in lists:
            while lst:
                item = lst.pop(0)
                if _key(item) not in seen:
                    seen.add(_key(item))
                    queue.append(item)
                    break
            if len(queue) >= total:
                break
    return queue


KST = datetime.timezone(datetime.timedelta(hours=9))


def now_kst():
    return datetime.datetime.now(KST)


def today_kst():
    return now_kst().date().isoformat()


def due_slot(now):
    """Hozir qaysi post vaqti: soati kelgan va LATE_LIMIT_HOURS dan ko'p o'tmagan vaqt.
    Hech biri bo'lmasa — None (masalan, kechasi)."""
    best = None
    for slot, hour in sorted(SLOT_HOURS.items(), key=lambda kv: kv[1]):
        start = now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if start <= now < start + datetime.timedelta(hours=LATE_LIMIT_HOURS):
            best = slot
    return best


def load_pool(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("queue"), list):
            return data
    except (OSError, ValueError):
        pass
    return None


def save_pool(path, date, queue, done=(), fetch_attempts=0, fetched=True):
    """fetched=False — bugun Apify'dan ma'lumot hali olinmagan (keyingi safar yana uriniladi)."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    data = {"date": date, "fetched": fetched, "done": list(done),
            "fetch_attempts": fetch_attempts, "queue": queue}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)


def tg_call(bot_token, method, payload):
    url = f"https://api.telegram.org/bot{bot_token}/{method}"
    for attempt in (1, 2):
        try:
            data = _post_json(url, payload, timeout=30)
            break
        except HttpError as e:
            params = e.params()
            if e.code == 429 and attempt == 1:
                time.sleep(int(params.get("retry_after", 5)) + 1)
                continue
            if params.get("migrate_to_chat_id"):
                raise RuntimeError(
                    "Guruh superguruhga aylangan. Yangi ID: "
                    f"{params['migrate_to_chat_id']} — uni TELEGRAM_CHAT_ID ga qo'ying"
                ) from None
            raise
    if not data.get("ok"):
        raise RuntimeError(data.get("description", "Telegram xatosi"))
    return data


def send_item(bot_token, chat_id, item):
    caption = format_caption(item)
    image = find_image(item)
    if image:
        try:
            tg_call(bot_token, "sendPhoto",
                    {"chat_id": chat_id, "photo": image, "caption": caption, "parse_mode": "HTML"})
            return True
        except Exception as e:  # rasm yaroqsiz bo'lsa — matn bilan yuboramiz
            print(f"  rasm yuborilmadi ({e}), matn bilan yuborilmoqda")
    try:
        tg_call(bot_token, "sendMessage",
                {"chat_id": chat_id, "text": caption, "parse_mode": "HTML"})
        return True
    except Exception as e:
        print(f"  xabar yuborilmadi: {e}")
        return False


def main(argv=None):
    parser = argparse.ArgumentParser(description="Coupang chegirmalar → Telegram")
    parser.add_argument("--slot", choices=["auto", *SLOTS], default="auto",
                        help="auto=hozirgi vaqtga qarab; morning=08:00, noon=12:00, evening=18:00")
    parser.add_argument("--dry-run", action="store_true", help="faqat ko'rsatadi, yubormaydi")
    parser.add_argument("--pool", default=POOL_PATH)
    parser.add_argument("--history", default=HISTORY_PATH)
    args = parser.parse_args(argv)

    if os.environ.get("GITHUB_EVENT_NAME") == "schedule":
        args.slot = "auto"   # jadval bo'yicha ishga tushganda vaqtni doim bot o'zi aniqlaydi
    now = now_kst()
    today = now.date().isoformat()
    slot = args.slot
    if slot == "auto":
        slot = due_slot(now)
        if slot is None:
            print(f"Hozir ({now:%H:%M} Koreya) post vaqti emas.")
            return 0

    pool = load_pool(args.pool)
    if pool and pool.get("date") == today:
        done = list(pool.get("done") or [])
        attempts = int(pool.get("fetch_attempts") or 0)
        fetched = pool.get("fetched") is True   # eski formatdagi fayl — qayta qidiriladi
        queue = pool["queue"] if fetched else None
    else:
        done, attempts, queue = [], 0, None

    if args.slot == "auto" and slot in done:
        print(f"'{slot}' vaqti bugun allaqachon yuborilgan.")
        return 0
    print(f"Vaqt: {slot} ({now:%H:%M} Koreya)")

    apify = os.environ.get("APIFY_TOKEN", "").strip()
    bot = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    missing = [n for n, v in (("APIFY_TOKEN", apify), ("TELEGRAM_BOT_TOKEN", bot),
                              ("TELEGRAM_CHAT_ID", chat)) if not v]
    if args.dry_run:
        missing = [m for m in missing if m == "APIFY_TOKEN"]
    if missing:
        print("XATO: GitHub Secrets'da yo'q: " + ", ".join(missing))
        return 1

    history = load_history(args.history)
    if queue is None:
        # bugun hali qidirilmagan (yoki avvalgi urinish xato bo'lgan)
        if attempts >= MAX_FETCH_ATTEMPTS:
            print(f"Apify bugun {attempts} marta ishlamadi, ertaga qayta uriniladi.")
            return 0  # xato xati har 30 daqiqada kelavermasligi uchun
        print("Coupang'dan bugungi chegirmalar qidirilmoqda...")
        attempts += 1
        try:
            queue = build_queue(collect(apify, today), exclude=recent_keys(history, today))
        except Exception as e:
            print(f"XATO: Apify'dan ma'lumot olinmadi: {e}")
            if not args.dry_run:
                save_pool(args.pool, today, [], done, attempts, fetched=False)
            return 1
        print(f"Bugun uchun {len(queue)} ta chegirmali mahsulot tanlandi.")
        if not queue:
            print("XATO: bugun chegirmali mahsulot topilmadi, hech narsa yuborilmadi.")
            if not args.dry_run:
                save_pool(args.pool, today, [], done + [slot], attempts)
            return 1

    take, rest = queue[: SLOTS[slot]], queue[SLOTS[slot]:]
    if not take:
        print("Bugungi chegirmalar tugadi, bu safar yuboriladigan narsa yo'q.")
        if not args.dry_run and slot not in done:
            save_pool(args.pool, today, [], done + [slot], attempts)
        return 0

    if args.dry_run:
        for i, item in enumerate(take, 1):
            print(f"--- {i} ---\n{format_caption(item)}\nrasm: {find_image(item)}")
        return 0

    sent = 0
    for i, item in enumerate(take, 1):
        print(f"{i}/{len(take)} yuborilmoqda...")
        if send_item(bot, chat, item):
            sent += 1
            history[_key(item)] = today
        if i < len(take):
            time.sleep(PAUSE_SECONDS)
    if slot not in done:
        done.append(slot)
    save_pool(args.pool, today, rest, done, attempts)
    save_history(args.history, history, today)
    print(f"Tayyor: {sent}/{len(take)} ta post yuborildi. Keyingi vaqtlar uchun {len(rest)} ta qoldi.")
    return 0 if sent else 1


if __name__ == "__main__":
    sys.exit(main())
