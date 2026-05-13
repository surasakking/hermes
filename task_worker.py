#!/usr/bin/env python3
# =============================================================================
# Airport Task Worker — OpenClaw AI Platform
# AIF Group & Lao Post | vmi3072032 | May 2026
# =============================================================================
# Path: ~/.hermes/profiles/airport/workers/task_worker.py
#
# Role: Airport (L2) — Data / Dev layer
#   - รับ task จาก Redis q:airport:tasks
#   - Execute API calls ไป LaoPost / PostX / Laotel
#   - Format ผลเป็น English (Thaosuk แปลเอง)
#   - Push result กลับ Redis q:thaosuk:results (หรือ reply_to ที่ระบุ)
#
# Orchestrator chain: Hermes (L0) → [Sinual/Lyra (L1)] → Airport (L2) → API
# ห้าม call API โดยตรงจาก Thaosuk — ต้องผ่าน Redis task queue เท่านั้น
#
# Tasks supported:
#   tracking   — PostX API /api/tracking-upu/{no}
#   pricing    — LaoPost API POST /api/orders/preview
#   offices    — LaoPost API GET /api/offices?q=getAll
#   members    — LaoPost API GET /api/members?search={phone}
#   otp        — PostX API POST /api/register-phone
#   sms        — Laotel API POST /api/sms_center/submit_sms
#   postcode   — LaoPost API GET /api/postcodes
# =============================================================================

import os
import math
import json
import time
import redis
import logging
import requests
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

REDIS_HOST     = "127.0.0.1"
REDIS_PORT     = 6379
REDIS_PASSWORD = os.environ.get("REDIS_PASSWORD", "")
REDIS_DB       = 0

TASK_QUEUE     = "q:airport:tasks"
DEFAULT_REPLY  = "q:thaosuk:results"

POSTX_BASE     = "https://postx.aifgrouplaos.com/api"
LAOPOST_BASE   = "https://laopost.aifgrouplaos.com/api"
LAOTEL_SMS_URL = "https://apicenter.laotel.com:9443/api/sms_center/submit_sms"

LAOPOST_LOGIN  = {
    "username": os.environ.get("LAOPOST_USERNAME", "thaosuk"),
    "password": os.environ.get("LAOPOST_PASSWORD", ""),
}

TOKEN_FILE     = os.path.expanduser("~/.hermes/postx_token.txt")
LOG_FILE       = os.path.expanduser(
    "~/.hermes/profiles/airport/logs/task_worker.log"
)

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [Airport] %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("airport")

# ---------------------------------------------------------------------------
# Redis
# ---------------------------------------------------------------------------

def get_redis() -> redis.Redis:
    return redis.Redis(
        host=REDIS_HOST,
        port=REDIS_PORT,
        password=REDIS_PASSWORD,
        db=REDIS_DB,
        decode_responses=True,
    )

# ---------------------------------------------------------------------------
# Token helpers
# ---------------------------------------------------------------------------

def get_postx_token() -> str:
    """Read PostX bearer token from file. Raise if missing."""
    if not os.path.exists(TOKEN_FILE):
        raise FileNotFoundError(f"PostX token file not found: {TOKEN_FILE}")
    token = open(TOKEN_FILE).read().strip()
    if not token:
        raise ValueError("PostX token file is empty")
    return token


def get_laopost_token(r: redis.Redis) -> str:
    """
    Return LaoPost Bearer token.
    Cache in Redis cs:cache:laopost_token TTL=23hr.
    Login credential: thaosuk / P@ssw0rd (from env / LAOPOST_LOGIN)
    """
    cache_key = "cs:cache:laopost_token"
    cached = r.get(cache_key)
    if cached:
        log.debug("LaoPost token: cache hit")
        return cached

    log.info("LaoPost token: cache miss — logging in")
    resp = requests.post(
        f"{LAOPOST_BASE}/auth/login",
        json=LAOPOST_LOGIN,
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()

    # Response structure: { data: { token: "..." } }
    token = (data.get("data") or {}).get("token") or data.get("token")
    if not token:
        raise ValueError(f"Login response missing token: {json.dumps(data)[:200]}")

    r.setex(cache_key, 82800, token)  # 23hr TTL
    log.info("LaoPost token: cached (TTL=23hr)")
    return token

# ---------------------------------------------------------------------------
# UPU tables (tracking)
# ---------------------------------------------------------------------------

UPU_EMOJI: dict[str, str] = {
    "EMA": "📮", "EMB": "🏢", "EXA": "🛃", "EXB": "⏳", "EXC": "✅",
    "EMC": "✈️", "EMJ": "🛬", "EMK": "✈️",
    "EMD": "🛬", "EDB": "🛃", "EME": "⏳", "EDC": "✅",
    "EMF": "🚛", "EDD": "🔄", "EDE": "📦",
    "EMG": "🏪", "EDG": "🚚", "EDH": "📬", "EMH": "⚠️",
    "EMI": "✅",
    "EDA": "🔀", "EDF": "🔙", "EDX": "🔙",
    "EXD": "🚫", "EXX": "🚫",
}

UPU_NAME: dict[str, str] = {
    "EMA": "Posted",
    "EMB": "Outward office",
    "EXA": "Export customs check",
    "EXB": "Held — export customs",
    "EXC": "Released — export customs",
    "EMC": "Departed origin",
    "EMJ": "Transit office arrived",
    "EMK": "Transit office departed",
    "EMD": "Arrived destination",
    "EDB": "Import customs check",
    "EME": "Held — import customs",
    "EDC": "Released — import customs",
    "EMF": "Departed inward office",
    "EDD": "Sorting centre — in",
    "EDE": "Sorting centre — out",
    "EMG": "Arrived delivery office",
    "EDG": "Out for delivery",
    "EDH": "At pickup point",
    "EMH": "Delivery unsuccessful",
    "EMI": "Delivered",
    "EDA": "Missent / Redirected",
    "EDF": "Returned to sender (transit)",
    "EDX": "Returned to sender (final)",
    "EXD": "Detained by export customs",
    "EXX": "Seized by export customs",
}

# IMPC / location code → (city, country_code)
LOC_MAP: dict[str, tuple[str, str]] = {
    "VIENTIANE": ("Vientiane", "LA"), "LAVTEA": ("Vientiane", "LA"),
    "13000": ("Vientiane", "LA"),     "13001": ("Vientiane", "LA"),
    "13002": ("Vientiane", "LA"),
    "LALUAA": ("Luang Prabang", "LA"),
    "LASAVA": ("Savannakhet", "LA"),  "LAPKSA": ("Pakse", "LA"),
    "THBKKC": ("Bangkok", "TH"),      "THBKKA": ("Bangkok", "TH"),
    "JPTYOA": ("Tokyo", "JP"),        "JPNRTA": ("Narita", "JP"),
    "CNSHAA": ("Shanghai", "CN"),     "CNGZNA": ("Guangzhou", "CN"),
    "CNPEKA": ("Beijing", "CN"),
    "KRICNA": ("Incheon", "KR"),
    "SGSLCA": ("Singapore", "SG"),
    "TWTPEX": ("Taipei", "TW"),       "TWTPEA": ("Taipei", "TW"),
    "HKHKGA": ("Hong Kong", "HK"),
    "VNHANA": ("Hanoi", "VN"),        "VNSGNA": ("Ho Chi Minh", "VN"),
    "MYKULA": ("Kuala Lumpur", "MY"),
    "USNYCA": ("New York", "US"),     "USLANA": ("Los Angeles", "US"),
    "GBLONA": ("London", "GB"),
    "DEFRA":  ("Frankfurt", "DE"),
    "FRPARA": ("Paris", "FR"),
    "AEDXBA": ("Dubai", "AE"),
    "AUSYDA": ("Sydney", "AU"),       "AUMELA": ("Melbourne", "AU"),
}

FLAG: dict[str, str] = {
    "TH": "🇹🇭", "LA": "🇱🇦", "KH": "🇰🇭", "VN": "🇻🇳", "MM": "🇲🇲",
    "MY": "🇲🇾", "SG": "🇸🇬", "JP": "🇯🇵", "CN": "🇨🇳", "KR": "🇰🇷",
    "US": "🇺🇸", "GB": "🇬🇧", "DE": "🇩🇪", "FR": "🇫🇷", "AU": "🇦🇺",
    "AE": "🇦🇪", "TW": "🇹🇼", "HK": "🇭🇰", "IN": "🇮🇳", "ID": "🇮🇩",
    "PH": "🇵🇭", "SA": "🇸🇦", "QA": "🇶🇦", "RU": "🇷🇺", "BR": "🇧🇷",
    "CA": "🇨🇦", "IT": "🇮🇹", "ES": "🇪🇸", "NL": "🇳🇱", "CH": "🇨🇭",
    "SE": "🇸🇪", "NO": "🇳🇴", "BE": "🇧🇪", "AT": "🇦🇹", "PL": "🇵🇱",
}

COUNTRY_NAME: dict[str, str] = {
    "THAILAND": "Thailand",
    "LAO PEOPLE'S DEMOCRATIC REPUBLIC": "Lao PDR",
    "LAO PDR": "Lao PDR",
    "LAOS": "Lao PDR",
    "CHINA": "China",
    "JAPAN": "Japan",
    "KOREA": "South Korea",
    "SINGAPORE": "Singapore",
    "MALAYSIA": "Malaysia",
    "VIETNAM": "Vietnam",
    "UNITED STATES": "USA",
    "UNITED KINGDOM": "UK",
    "GERMANY": "Germany",
    "FRANCE": "France",
    "AUSTRALIA": "Australia",
}

COUNTRY_FLAG: dict[str, str] = {
    "THAILAND": "🇹🇭", "THAILAND (TH)": "🇹🇭", "THAILAND (THA)": "🇹🇭",
    "LAO PEOPLE'S DEMOCRATIC REPUBLIC": "🇱🇦", "LAO PDR": "🇱🇦",
    "LAO PEOPLE'S DEMOCRATIC REPUBLIC (LA)": "🇱🇦",
    "LAOS": "🇱🇦", "CHINA": "🇨🇳", "CHINA (CN)": "🇨🇳",
    "JAPAN": "🇯🇵", "JAPAN (JP)": "🇯🇵",
    "KOREA": "🇰🇷", "SOUTH KOREA": "🇰🇷", "KOREA (KR)": "🇰🇷", "KOREA (REP.)": "🇰🇷", "KOREA, REPUBLIC OF": "🇰🇷",
    "SINGAPORE": "🇸🇬", "SINGAPORE (SG)": "🇸🇬",
    "MALAYSIA": "🇲🇾", "MALAYSIA (MY)": "🇲🇾",
    "VIETNAM": "🇻🇳", "VIET NAM": "🇻🇳", "VIETNAM (VN)": "🇻🇳",
    "UNITED STATES": "🇺🇸", "UNITED STATES OF AMERICA": "🇺🇸", "USA": "🇺🇸",
    "UNITED KINGDOM": "🇬🇧", "UK": "🇬🇧",
    "GERMANY": "🇩🇪", "FRANCE": "🇫🇷", "AUSTRALIA": "🇦🇺",
}

# ---------------------------------------------------------------------------
# Tracking helpers
# ---------------------------------------------------------------------------

def format_date_en(dt_str: str) -> str:
    """'2026-04-21 15:10:00' → '04/21 15:10'"""
    try:
        dt = datetime.strptime(dt_str, "%Y-%m-%d %H:%M:%S")
        return dt.strftime("%m/%d %H:%M")
    except Exception:
        return dt_str[:10]


def resolve_location(code: str) -> tuple[str, str]:
    """
    Return (city, country_code) from IMPC/postal code.
    Postal prefix (2-letter ISO) used as fallback for flag.
    """
    code_up = code.upper().strip()
    if code_up in LOC_MAP:
        return LOC_MAP[code_up]
    # Postal code prefix (e.g. "TH60150" → "TH")
    for iso in FLAG:
        if code_up.startswith(iso):
            return (code, iso)
    return (code, "")


def get_status_phrases(events: list[dict]) -> dict:
    """
    Compute staleness and return stale_phrase + staleness dict.
    Uses only eventCd and eventDt — never eventNameLa / eventLocationLa.
    """
    if not events:
        return {"status": "UNKNOWN", "days": 0, "phrase": ""}

    latest = events[0]
    code   = latest.get("eventCd", "")
    dt_str = latest.get("eventDt", "")

    try:
        last_dt = datetime.strptime(dt_str, "%Y-%m-%d %H:%M:%S")
        days = (datetime.now() - last_dt).days
    except Exception:
        days = 0

    if code == "EMI":
        return {"status": "DELIVERED", "days": days, "phrase": ""}

    if code in ("EXD", "EXX", "EDA"):
        phrase = "Your parcel has encountered an exception. Would you like us to connect you with our support team?"
        return {"status": "EXCEPTION", "days": days, "phrase": phrase}

    if code in ("EDF", "EDX"):
        phrase = "Your parcel is being returned to the sender."
        return {"status": "RETURNED", "days": days, "phrase": phrase}

    if code == "EMH":
        phrase = (
            "Our courier attempted delivery but was unsuccessful. "
            "Would you like to arrange a redelivery or collect it "
            "at your nearest Lao Post branch?"
        )
        return {"status": "FAILED_DELIVERY", "days": days, "phrase": phrase}

    if days > 7:
        phrase = f"No movement for {days} days. We strongly recommend escalating to our support team."
        return {"status": "STALE_CRITICAL", "days": days, "phrase": phrase}

    if days >= 3:
        phrase = f"No movement for {days} days. Would you like our team to follow up?"
        return {"status": "STALE_WARNING", "days": days, "phrase": phrase}

    return {"status": "ACTIVE", "days": days, "phrase": ""}



# ---------------------------------------------------------------------------
# LLM-based UPU status translation via local Ollama
# ---------------------------------------------------------------------------

def translate_upu_names(event_codes: list[str], upu_names: list[str], lang: str) -> dict[str, str]:
    """
    Translate UPU event names via OpenRouter Gemini Flash.
    Falls back to English on error.
    """
    import os, re as _re
    log.info(f"translate_upu_names: lang={lang} codes={event_codes}")
    if lang == "en" or not event_codes:
        return dict(zip(event_codes, upu_names))

    api_key = os.environ.get("OPENROUTER_API_KEY", "")
    if not api_key:
        return dict(zip(event_codes, upu_names))

    import json as _json
    input_json = _json.dumps(dict(zip(event_codes, upu_names)), ensure_ascii=False)
    prompt = (f"You are a translator. Translate ONLY the values (not keys) to language code '{lang}'.\n"
              f"Input JSON: {input_json}\n"
              f"Output: same JSON structure with translated values. Pure target language script only.")
    try:
        resp = requests.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={"model": "google/gemini-2.5-flash", "max_tokens": 300,
                  "messages": [{"role": "user", "content": prompt}]},
            timeout=10,
        )
        resp.raise_for_status()
        text = resp.json()["choices"][0]["message"]["content"].strip()
        text = _re.sub(r"```json|```", "", text).strip()
        result = json.loads(text)
        import re as _re2
        return {k: _re2.sub(r'^[A-Z]{2,3}[\d]*:\s*', '', v) for k, v in result.items()}
    except Exception as e:
        log.warning(f"translate_upu_names failed: {e}")
        return dict(zip(event_codes, upu_names))


def format_tracking(
    tracking_no: str,
    origin_raw: str,
    destination_raw: str,
    events: list[dict],
    lang: str = "en",
) -> str:
    """
    Build the WhatsApp-formatted tracking string in the requested language.
    lang: BCP-47 code e.g. "lo", "th", "en", "zh"
    """
    sep = "───────────────"

    origin_up  = origin_raw.upper()
    dest_up    = destination_raw.upper()
    # Fuzzy match — ลอง exact ก่อน แล้ว prefix match
    def _get_flag(key):
        if key in COUNTRY_FLAG:
            return COUNTRY_FLAG[key]
        for k, v in COUNTRY_FLAG.items():
            if key.startswith(k) or k.startswith(key):
                return v
        # fallback: ดึง ISO code จาก "(XX)" ท้าย
        import re
        m = re.search(r'\(([A-Z]{2})\)$', key)
        if m:
            return FLAG.get(m.group(1), "🌐")
        return "🌐"

    def _get_name(key, raw):
        if key in COUNTRY_NAME:
            return COUNTRY_NAME[key]
        for k, v in COUNTRY_NAME.items():
            if key.startswith(k):
                return v
        # ตัด "(XX)" ออก
        import re
        return re.sub(r'\s*\([A-Z]{2,3}\)$', '', raw).title()

    origin_fl  = _get_flag(origin_up)
    dest_fl    = _get_flag(dest_up)
    origin_nm  = _get_name(origin_up, origin_raw)
    dest_nm    = _get_name(dest_up, destination_raw)

    # Translate UPU names if needed
    all_codes = [ev.get("eventCd", "") for ev in events]
    all_names = [UPU_NAME.get(ev.get("eventCd", ""), ev.get("eventName", "")) for ev in events]
    name_map = translate_upu_names(all_codes, all_names, lang)

    lines = [
        f"📦 {tracking_no}",
        f"{origin_fl} {origin_nm}  ➜  {dest_fl} {dest_nm}",
        sep,
    ]

    # Latest status block
    staleness = get_status_phrases(events)
    if events:
        latest   = events[0]
        ev_code  = latest.get("eventCd", "")
        ev_emoji = UPU_EMOJI.get(ev_code, "📦")
        ev_name  = name_map.get(ev_code) or UPU_NAME.get(ev_code, latest.get("eventName", "Update"))
        lines.append(f"\n{ev_emoji} {ev_name}")
        if staleness["phrase"]:
            lines.append(staleness["phrase"])

    lines.append(f"\n{sep}")

    # Event list (newest first, max 8)
    for ev in events[:8]:
        ev_code = ev.get("eventCd", "")
        # CRITICAL: use eventName (English), never eventNameLa
        ev_name = name_map.get(ev_code) or UPU_NAME.get(ev_code) or ev.get("eventName", "Update")
        ev_emoji = UPU_EMOJI.get(ev_code, "📦")
        ev_dt   = format_date_en(ev.get("eventDt", ""))
        # CRITICAL: use eventLocation (IMPC code), never eventLocationLa
        loc_code = ev.get("eventLocation", "")
        city, cc = resolve_location(loc_code)
        flag_str = FLAG.get(cc, "🌐")

        lines.append(f"{ev_emoji} *{ev_dt}*  {ev_name}")
        lines.append(f"{flag_str} {city}")

    return "\n".join(lines)

# ---------------------------------------------------------------------------
# handle_tracking
# ---------------------------------------------------------------------------

def handle_tracking(task: dict, r: redis.Redis) -> dict:
    """
    GET PostX /api/tracking-upu/{tracking_no}
    Cache result in cs:cache:tracking:{no} TTL=3600s
    """
    tracking_no = task.get("tracking_no", "").strip().upper()
    # Default lang จาก reply_to profile
    reply_to = task.get("reply_to", "")
    default_lang = "lo" if "thaosuk" in reply_to else "en"
    lang = task.get("lang", default_lang).lower()
    if not tracking_no:
        return {"status": "error", "error": "tracking_no missing"}

    cache_key = f"cs:cache:tracking:{tracking_no}:{lang}"

    # Cache hit
    cached_raw = r.get(cache_key)
    if cached_raw:
        log.info(f"tracking {tracking_no}: cache hit")
        try:
            cached = json.loads(cached_raw)
            # ถ้า cache มี events ให้ reformat ด้วย lang ที่ถูกต้อง
            if cached.get("events"):
                cached["formatted"] = format_tracking(
                    tracking_no,
                    cached.get("origin", ""),
                    cached.get("destination", ""),
                    cached["events"],
                    lang=lang,
                )
            return cached
        except json.JSONDecodeError:
            pass  # cache corrupt — fall through

    # Cache miss → call PostX API
    log.info(f"tracking {tracking_no}: calling PostX API")
    token = get_postx_token()
    url   = f"{POSTX_BASE}/tracking-upu/{tracking_no}"

    try:
        resp = requests.get(
            url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=20,
        )
        resp.raise_for_status()
        data = resp.json().get("data", {})
    except requests.RequestException as e:
        log.error(f"PostX API error: {e}")
        return {"status": "error", "error": str(e), "tracking_no": tracking_no}

    if not data:
        return {
            "status": "not_found",
            "tracking_no": tracking_no,
            "formatted": f"📦 {tracking_no}\n\nNo tracking information found.",
        }

    origin      = data.get("originCountryName", "Unknown")
    destination = data.get("destinationCountryName", "Unknown")
    # CRITICAL: use trackingUpuEvent list; take eventName (EN) + eventLocation only
    events = sorted(
        [
            {
                "eventCd":       ev.get("eventCd", ""),
                "eventName":     ev.get("eventName", ""),
                "eventLocation": ev.get("eventLocation", ""),
                "eventDt":       ev.get("eventDt", ""),
            }
            for ev in (data.get("trackingUpuEvent") or [])
        ],
        key=lambda e: e.get("eventDt", ""),
        reverse=True,
    )

    formatted  = format_tracking(tracking_no, origin, destination, events, lang=lang)
    staleness  = get_status_phrases(events)
    latest_cd  = events[0].get("eventCd", "") if events else ""

    result = {
        "status":           "ok",
        "source":           "api",
        "tracking_no":      tracking_no,
        "origin":           origin,
        "destination":      destination,
        "formatted":        formatted,
        "stale_phrase":     staleness["phrase"],
        "staleness":        {"status": staleness["status"], "days": staleness["days"]},
        "latest_event_code": latest_cd,
        "events":           events,
    }

    r.setex(cache_key, 3600, json.dumps(result, ensure_ascii=False))
    log.info(f"tracking {tracking_no}: done ({latest_cd}, {staleness['status']}, lang={lang})")
    return result

# ---------------------------------------------------------------------------
# handle_pricing
# ---------------------------------------------------------------------------

def handle_pricing(task: dict, r: redis.Redis) -> dict:
    """
    POST LaoPost /api/orders/preview
    Cache key: cs:cache:pricing:{serviceId}:{countryId}:{weight} TTL=3600s
    Body: { serviceId, countryId, weight, isDomestic, quantity, height, width, length }
    """
    service_id  = int(task.get("serviceId", 1))
    country_id  = int(task.get("countryId", 0))
    weight      = float(task.get("weight", 1))
    is_domestic = bool(task.get("isDomestic", False))
    quantity    = int(task.get("quantity", 1))
    height      = float(task.get("height", 0))
    width       = float(task.get("width", 0))
    length      = float(task.get("length", 0))

    cache_key = f"cs:cache:pricing:{service_id}:{country_id}:{weight}:{is_domestic}"
    cached_raw = r.get(cache_key)
    if cached_raw:
        log.info(f"pricing: cache hit {cache_key}")
        try:
            return json.loads(cached_raw)
        except json.JSONDecodeError:
            pass

    log.info(f"pricing: calling API svc={service_id} country={country_id} wt={weight}kg")
    lp_token = get_laopost_token(r)

    body = {
        "serviceId":  service_id,
        "countryId":  country_id,
        "weight":     weight,
        "isDomestic": is_domestic,
        "quantity":   quantity,
        "height":     height,
        "width":      width,
        "length":     length,
    }

    try:
        resp = requests.post(
            f"{LAOPOST_BASE}/orders/preview",
            json=body,
            headers={"Authorization": f"Bearer {lp_token}"},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as e:
        log.error(f"Pricing API error: {e}")
        return {"status": "error", "error": str(e)}

    # Build human-readable formatted string (English)
    direction = "domestic" if is_domestic else f"international (country_id={country_id})"
    _d        = data.get("data") or {}
    price_raw = _d.get("totalServicePrice") or _d.get("servicePrice") or "N/A"
    currency  = _d.get("currency", "LAK")

    formatted = (
        f"📦 Pricing — Service #{service_id}\n"
        f"Weight: {weight} kg  |  {direction}\n"
        f"───────────────\n"
        f"💰 Total: {price_raw} {currency}\n"
        f"Quantity: {quantity}"
    )

    result = {
        "status":    "ok",
        "source":    "api",
        "formatted": formatted,
        "price":     price_raw,
        "currency":  currency,
        "raw":       data,
    }

    r.setex(cache_key, 3600, json.dumps(result, ensure_ascii=False))
    log.info(f"pricing: done price={price_raw} {currency}")
    return result

# ---------------------------------------------------------------------------
# handle_offices
# ---------------------------------------------------------------------------

def handle_offices(task: dict, r: redis.Redis) -> dict:
    """
    GET LaoPost /api/offices?q=getAll
    Cache: cs:cache:offices:all TTL=86400s (24hr)
    Optional filter by province_id in task.
    """
    province_id = task.get("province_id", "")
    cache_key   = f"cs:cache:offices:{province_id or 'all'}"

    _cached_offices = None
    cached_raw = r.get(cache_key)
    if cached_raw:
        log.info(f"offices: cache hit ({cache_key})")
        try:
            _cached_offices = json.loads(cached_raw).get("offices", [])
        except json.JSONDecodeError:
            pass



    if _cached_offices is None:
        log.info("offices: calling API")
        lp_token = get_laopost_token(r)
        try:
            _offices_url = f"{LAOPOST_BASE}/offices?q=getAll"
            if province_id:
                _offices_url += f"&provinceId={province_id}"
            resp = requests.get(
                _offices_url,
                headers={"Authorization": f"Bearer {lp_token}"},
                timeout=15,
            )
            resp.raise_for_status()
            data = resp.json()
        except requests.RequestException as e:
            log.error(f"Offices API error: {e}")
            return {"status": "error", "error": str(e)}

        _raw_list = data.get("data") or []
        _cached_offices = _raw_list.get("rows") if isinstance(_raw_list, dict) else _raw_list if isinstance(_raw_list, list) else []

        # Save to cache (unsorted)
        _cache_result = {"status": "ok", "source": "api", "count": len(_cached_offices), "offices": _cached_offices, "formatted": ""}
        r.setex(cache_key, 86400, json.dumps(_cache_result, ensure_ascii=False))
        log.info(f"offices: cached {len(_cached_offices)} offices")

    offices = _cached_offices

    # Filter by province if requested
    if province_id and isinstance(offices, list):
        offices = [o for o in offices
                   if str(o.get("provinceId", "")) == str(province_id)]

    # GPS-based sorting — ถ้ามี lat/lng ให้เรียงตามระยะทาง
    # NOTE: sort หลัง cache load เสมอ — ไม่ save sorted result ลง cache
    lat = task.get("lat") or task.get("latitude")
    lng = task.get("lng") or task.get("longitude")

    def _haversine(lat1, lng1, lat2, lng2):
        R = 6371000  # meters
        p = math.pi / 180
        a = math.sin((lat2-lat1)*p/2)**2 + math.cos(lat1*p)*math.cos(lat2*p)*math.sin((lng2-lng1)*p/2)**2
        return 2 * R * math.asin(math.sqrt(a))

    if lat and lng:
        try:
            lat, lng = float(lat), float(lng)
            def _dist(o):
                olat = o.get("latitude") or o.get("lat")
                olng = o.get("longitude") or o.get("lng")
                if olat and olng:
                    return _haversine(lat, lng, float(olat), float(olng))
                return 999999
            offices = sorted(offices, key=_dist)
            # Filter ตามรัศมี (default 5km) — ถ้าไม่มีผลในรัศมี fallback top5
            radius_m = float(task.get("radius", 5000))
            in_radius = [o for o in offices if _dist(o) <= radius_m]
            offices = in_radius if in_radius else offices[:5]
        except Exception:
            pass


    # Format offices
    # - ไม่มี GPS → แสดงทั้งหมด (ไม่ตัด)
    # - มี GPS → offices ถูก filter รัศมีแล้ว แสดงทั้งหมดที่ filter ได้
    display = offices
    lines = ["🏣 Lao Post Offices", "───────────────"]
    for o in display:
        name = o.get("name") or o.get("officeName") or "Office"
        addr = o.get("address") or o.get("district") or ""
        phone = o.get("phone") or ""
        # แสดงระยะทางถ้ามี GPS
        dist_str = ""
        if lat and lng:
            olat = o.get("latitude") or o.get("lat")
            olng = o.get("longitude") or o.get("lng")
            if olat and olng:
                d = _haversine(lat, lng, float(olat), float(olng))
                dist_str = f" ({d/1000:.1f} km)" if d >= 1000 else f" ({int(d)} m)"
        lines.append(f"• {name}{dist_str}")
        if addr:
            lines.append(f"  📍 {addr}")
        if phone:
            lines.append(f"  📞 {phone}")
        # Google Maps link ถ้ามีพิกัด
        olat = o.get("latitude") or o.get("lat")
        olng = o.get("longitude") or o.get("lng")
        if olat and olng:
            lines.append(f"  🗺️ https://maps.google.com/?q={olat},{olng}")

    # ไม่แสดง "...and more" — แสดงครบทุกสาขาที่ filter แล้ว

    result = {
        "status":    "ok",
        "source":    "api",
        "count":     len(offices),
        "formatted": "\n".join(lines),
        "offices":   offices,
    }

    r.setex(cache_key, 86400, json.dumps(result, ensure_ascii=False))
    log.info(f"offices: done count={len(offices)}")
    return result

# ---------------------------------------------------------------------------
# handle_members
# ---------------------------------------------------------------------------

def handle_members(task: dict, r: redis.Redis) -> dict:
    """
    GET LaoPost /api/members?search={phone}
    Cache: cs:cache:member:{phone} TTL=3600s
    """
    phone     = str(task.get("phone", "")).strip()
    if not phone:
        return {"status": "error", "error": "phone missing"}

    cache_key = f"cs:cache:member:{phone}"
    cached_raw = r.hgetall(cache_key)
    if cached_raw:
        log.info(f"members {phone}: cache hit")
        return {"status": "ok", "source": "cache", "profile": cached_raw,
                "formatted": _format_member(cached_raw)}

    log.info(f"members {phone}: calling API")
    lp_token = get_laopost_token(r)

    try:
        resp = requests.get(
            f"{LAOPOST_BASE}/members",
            params={"search": phone},
            headers={"Authorization": f"Bearer {lp_token}"},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as e:
        log.error(f"Members API error: {e}")
        return {"status": "error", "error": str(e)}

    rows = (data.get("data") or {}).get("rows") or []

    if not rows:
        return {
            "status":    "not_found",
            "phone":     phone,
            "formatted": f"No member found for phone: {phone}",
        }

    m = rows[0]
    profile = {
        "customer_id":   str(m.get("id", "")),
        "first_name":    m.get("firstName") or "",
        "last_name":     m.get("lastName") or "",
        "type":          m.get("type") or "INDIVIDUAL",
        "company_name":  m.get("companyName") or "",
        "phone":         m.get("phone") or phone,
        "postcode":      m.get("postcode") or "",
        "province_name": m.get("state") or "",
        "district_name": m.get("address1") or "",
        "village":       m.get("address2") or "",
        "source":        "laopost",
        "verified":      "true",
        "cached_at":     str(int(time.time())),
    }

    r.hset(cache_key, mapping=profile)
    r.expire(cache_key, 3600)

    result = {
        "status":    "ok",
        "source":    "api",
        "profile":   profile,
        "formatted": _format_member(profile),
    }
    log.info(f"members {phone}: found id={profile['customer_id']}")
    return result


def _format_member(p: dict) -> str:
    name = f"{p.get('first_name','')} {p.get('last_name','')}".strip() or "N/A"
    company = p.get("company_name", "")
    lines = [
        "👤 Member Profile",
        "───────────────",
        f"Name:    {name}",
        f"Phone:   {p.get('phone', 'N/A')}",
        f"Type:    {p.get('type', 'N/A')}",
    ]
    if company:
        lines.append(f"Company: {company}")
    if p.get("province_name"):
        lines.append(f"Province: {p['province_name']}")
    if p.get("postcode"):
        lines.append(f"Postcode: {p['postcode']}")
    return "\n".join(lines)

# ---------------------------------------------------------------------------
# handle_otp
# ---------------------------------------------------------------------------

def handle_otp(task: dict, r: redis.Redis) -> dict:
    """
    POST PostX /api/register-phone
    Body: { phone: "2091442424" }
    No auth required.
    """
    phone = str(task.get("phone", "")).strip()
    if not phone:
        return {"status": "error", "error": "phone missing"}

    log.info(f"otp: register-phone {phone}")
    try:
        resp = requests.post(
            f"{POSTX_BASE}/register-phone",
            json={"phone": phone},
            timeout=15,
        )
        data = resp.json()
    except requests.RequestException as e:
        log.error(f"OTP API error: {e}")
        return {"status": "error", "error": str(e)}

    success = resp.status_code == 200 and not data.get("error")
    formatted = (
        f"📱 OTP Sent\nPhone: {phone}\nStatus: {'Success' if success else 'Failed'}"
    )

    return {
        "status":    "ok" if success else "error",
        "phone":     phone,
        "formatted": formatted,
        "raw":       data,
    }

# ---------------------------------------------------------------------------
# handle_sms
# ---------------------------------------------------------------------------

def handle_sms(task: dict, r: redis.Redis) -> dict:
    """
    POST Laotel /api/sms_center/submit_sms
    Body: { transaction_id, header, phoneNumber, message }
    NOTE: Must be called from backend (Airport) — CORS blocked in browser.
    """
    payload = {
        "transaction_id": task.get("transaction_id", ""),
        "header":         task.get("header", "PostX"),
        "phoneNumber":    task.get("phoneNumber", ""),
        "message":        task.get("message", ""),
    }

    if not payload["phoneNumber"] or not payload["message"]:
        return {"status": "error", "error": "phoneNumber or message missing"}

    log.info(f"sms: sending to {payload['phoneNumber']}")
    try:
        resp = requests.post(
            LAOTEL_SMS_URL,
            json=payload,
            timeout=20,
        )
        data = resp.json()
    except requests.RequestException as e:
        log.error(f"SMS API error: {e}")
        return {"status": "error", "error": str(e)}

    success = resp.status_code == 200
    formatted = (
        f"💬 SMS Sent\n"
        f"To: {payload['phoneNumber']}\n"
        f"Status: {'Success' if success else 'Failed'}\n"
        f"Header: {payload['header']}"
    )

    return {
        "status":    "ok" if success else "error",
        "phoneNumber": payload["phoneNumber"],
        "formatted": formatted,
        "raw":       data,
    }

# ---------------------------------------------------------------------------
# handle_postcode
# ---------------------------------------------------------------------------

def handle_postcode(task: dict, r: redis.Redis) -> dict:
    """
    GET LaoPost /api/postcodes
    Cache: cs:cache:postcode:{province_id}:{district_id} TTL=86400s (24hr)
    Optional filter: province_id, district_id, village in task.
    """
    province_id = str(task.get("province_id", "")).strip()
    district_id = str(task.get("district_id", "")).strip()
    village     = str(task.get("village", "")).strip()
    cache_key   = f"cs:cache:postcode:{province_id}:{district_id}"

    cached_raw = r.get(cache_key)
    if cached_raw:
        log.info(f"postcode: cache hit ({cache_key})")
        try:
            return json.loads(cached_raw)
        except json.JSONDecodeError:
            pass

    log.info(f"postcode: calling API prov={province_id} dist={district_id}")
    lp_token = get_laopost_token(r)

    params = {}
    if province_id:
        params["provinceId"] = province_id
    if district_id:
        params["districtId"] = district_id

    try:
        resp = requests.get(
            f"{LAOPOST_BASE}/postcodes",
            params=params,
            headers={"Authorization": f"Bearer {lp_token}"},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as e:
        log.error(f"Postcode API error: {e}")
        return {"status": "error", "error": str(e)}

    rows = (data.get("data") or {}).get("rows") or data.get("data") or []

    # Optional: filter by village name
    if village and isinstance(rows, list):
        v_lower = village.lower()
        rows = [r_ for r_ in rows
                if v_lower in (r_.get("village") or "").lower()
                or v_lower in (r_.get("villageLa") or "").lower()]

    # Format top results
    lines = ["📮 Postcode Lookup", "───────────────"]
    for pc in rows[:5]:
        code = pc.get("postcode") or pc.get("code") or "N/A"
        # district / province อาจเป็น nested object
        dist_raw = pc.get("district") or {}
        prov_raw = pc.get("province") or {}
        dist = dist_raw.get("nameEn") or dist_raw.get("name") or (dist_raw if isinstance(dist_raw, str) else "")
        prov = prov_raw.get("nameEn") or prov_raw.get("name") or (prov_raw if isinstance(prov_raw, str) else "")
        lines.append(f"• {code}  {dist}, {prov}".rstrip(", "))

    if not rows:
        lines.append("No postcodes found for the given area.")

    result = {
        "status":    "ok",
        "source":    "api",
        "count":     len(rows),
        "formatted": "\n".join(lines),
        "postcodes": rows[:20],
    }

    r.setex(cache_key, 86400, json.dumps(result, ensure_ascii=False))
    log.info(f"postcode: done count={len(rows)}")
    return result

# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# handle_services
# ---------------------------------------------------------------------------

def handle_services(task: dict, r: redis.Redis) -> dict:
    """
    GET LaoPost /api/services
    Cache: cs:cache:services:{domestic} TTL=86400s
    task: { domestic: true/false/null }
    """
    domestic = task.get("domestic")
    cache_key = f"cs:cache:services:{domestic}"

    cached_raw = r.get(cache_key)
    if cached_raw:
        log.info(f"services: cache hit ({cache_key})")
        try:
            return json.loads(cached_raw)
        except json.JSONDecodeError:
            pass

    log.info(f"services: calling API domestic={domestic}")
    lp_token = get_laopost_token(r)
    all_rows = []


    for page in [1, 2, 3]:
        try:
            resp = requests.get(
                f"{LAOPOST_BASE}/services",
                params={"page": page},
                headers={"Authorization": f"Bearer {lp_token}"},
                timeout=15,
            )
            resp.raise_for_status()
            data = resp.json()
            rows = (data.get("data") or {}).get("rows") or []
            if not rows:
                break
            all_rows.extend(rows)
            if not (data.get("data") or {}).get("nextPage"):
                break
        except requests.RequestException as e:
            log.error(f"Services API error: {e}")
            return {"status": "error", "error": str(e)}

    if domestic is not None:
        all_rows = [s for s in all_rows if s.get("domestic") == domestic]

    lines = ["📋 ບໍລິການໄປສະນີລາວ", "───────────────"]
    for s in all_rows:
        dom_label = "ພາຍໃນ" if s.get("domestic") else "ຕ່າງປະເທດ"
        name = s.get("name", "").split(" - ")[0].strip()
        lines.append(f"• {name} (ID:{s['id']}) — {dom_label}")

    result = {
        "status":    "ok",
        "source":    "api",
        "count":     len(all_rows),
        "formatted": "\n".join(lines),
        "services":  [{"id": s["id"], "name": s["name"],
                       "code": s.get("code", ""),
                       "domestic": s.get("domestic", False)} for s in all_rows],
    }

    r.setex(cache_key, 86400, json.dumps(result, ensure_ascii=False))
    log.info(f"services: done count={len(all_rows)}")
    return result


# ---------------------------------------------------------------------------
# handle_detect_location
# ---------------------------------------------------------------------------

def handle_detect_location(task: dict, r: redis.Redis) -> dict:
    """
    ตรวจว่าชื่อสถานที่อยู่ในลาวหรือไม่ โดย search postcode API
    task: { place_name: "ປາກເຊ" }
    """
    place = str(task.get("place_name", "")).strip().lower()
    if not place:
        return {"status": "error", "error": "place_name missing"}

    # ดึง postcode cache
    # ดึง postcode cache ทั้งหมด (157 records, 16 pages)
    cache_key = "cs:cache:postcode:all"
    cached_raw = r.get(cache_key)
    if not cached_raw:
        lp_token = get_laopost_token(r)
        all_rows = []
        try:
            for page in range(1, 20):
                resp = requests.get(
                    f"{LAOPOST_BASE}/postcodes",
                    params={"page": page},
                    headers={"Authorization": f"Bearer {lp_token}"},
                    timeout=15,
                )
                resp.raise_for_status()
                data = resp.json().get("data", {})
                rows = data.get("rows", [])
                if not rows:
                    break
                all_rows.extend(rows)
                if not data.get("nextPage"):
                    break
            cache_data = {"status": "ok", "postcodes": all_rows}
            r.setex(cache_key, 86400, json.dumps(cache_data, ensure_ascii=False))
            log.info(f"detect_location: cached {len(all_rows)} postcodes")
        except Exception as e:
            return {"status": "error", "error": str(e)}
    else:
        cache_data = json.loads(cached_raw)

    postcodes = cache_data.get("postcodes", [])

    for pc in postcodes:
        dist = pc.get("district") or {}
        prov = pc.get("province") or {}
        dist_en = (dist.get("nameEn") or "").lower()
        dist_lo = (dist.get("name") or "").lower()
        prov_en = (prov.get("nameEn") or "").lower()
        prov_lo = (prov.get("name") or "").lower()
        prov_id = prov.get("id") or dist.get("provinceId")

        for name in [dist_en, dist_lo, prov_en, prov_lo]:
            if name and (place in name or name in place):
                return {
                    "status":        "ok",
                    "is_domestic":   True,
                    "province_id":   str(prov_id or ""),
                    "province_name": prov.get("nameEn") or prov.get("name") or "",
                    "district_name": dist.get("nameEn") or dist.get("name") or "",
                    "confidence":    "high",
                    "formatted":     f"✅ {task.get('place_name')} ຢູ່ໃນລາວ (isDomestic=true)",
                }

    return {
        "status":        "ok",
        "is_domestic":   False,
        "province_id":   "",
        "province_name": "",
        "confidence":    "low",
        "formatted":     f"🌐 {task.get('place_name')} ບໍ່ພົບໃນລາວ (isDomestic=false)",
    }


HANDLERS = {
    "tracking":        handle_tracking,
    "pricing":         handle_pricing,
    "offices":         handle_offices,
    "members":         handle_members,
    "otp":             handle_otp,
    "sms":             handle_sms,
    "postcode":        handle_postcode,
    "services":        handle_services,
    "detect_location": handle_detect_location,
}


def process_task(raw: str, r: redis.Redis) -> None:
    """Parse task JSON, route to handler, push result to reply_to queue."""
    try:
        task = json.loads(raw)
    except json.JSONDecodeError as e:
        log.error(f"Invalid task JSON: {e}  raw={raw[:100]}")
        return

    task_name  = task.get("task", "")
    session_id = task.get("session_id", "")
    case_id    = task.get("case_id", "")
    reply_to   = task.get("reply_to", DEFAULT_REPLY)

    log.info(f"Task received: {task_name} session={session_id} case={case_id}")

    handler = HANDLERS.get(task_name)
    if not handler:
        result = {
            "status":  "error",
            "error":   f"Unknown task: {task_name}",
            "task":    task_name,
        }
    else:
        try:
            result = handler(task, r)
        except Exception as e:
            log.exception(f"Handler error: {task_name}: {e}")
            result = {
                "status":  "error",
                "error":   str(e),
                "task":    task_name,
            }

    result["task"]       = task_name
    result["session_id"] = session_id
    result["case_id"]    = case_id
    result["replied_at"] = str(int(time.time()))

    payload = json.dumps(result, ensure_ascii=False)
    r.lpush(reply_to, payload)
    log.info(f"Result pushed → {reply_to}  status={result.get('status')}")

# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def main() -> None:
    log.info("Airport Task Worker starting — OpenClaw AI Platform")
    log.info(f"Listening on Redis {REDIS_HOST}:{REDIS_PORT} queue={TASK_QUEUE}")

    r = get_redis()
    try:
        r.ping()
        log.info("Redis connection OK")
    except redis.ConnectionError as e:
        log.critical(f"Cannot connect to Redis: {e}")
        raise SystemExit(1)

    while True:
        try:
            # Blocking pop — wait up to 5s then loop (allows graceful shutdown)
            item = r.brpop(TASK_QUEUE, timeout=5)
            if item is None:
                continue
            _, raw = item
            process_task(raw, r)
        except redis.ConnectionError as e:
            log.error(f"Redis disconnected: {e} — retrying in 5s")
            time.sleep(5)
            r = get_redis()
        except KeyboardInterrupt:
            log.info("Shutting down Airport worker")
            break
        except Exception as e:
            log.exception(f"Unexpected error in main loop: {e}")
            time.sleep(1)


if __name__ == "__main__":
    main()
