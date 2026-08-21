"""
Agent: TRDR Screener Collector
Собирает агрегированные кросс-биржевые данные из публичного скринера TRDR.
URL: https://trdr.io/screener/guest (публичный, без логина)

Данные на символ (агрегированные по Binance + Bybit + OKX + др.):
  obd_ratio    — дисбаланс стакана 0-10% (+ = больше bids, - = больше asks)
  obd_total    — суммарная ликвидность стакана вблизи цены ($)
  open_interest— суммарный OI по всем биржам ($)
  funding      — агрегированный фандинг (%)
  liquidations — ликвидации за 24ч кросс-биржевые ($)
  longs_shorts — соотношение лонгов к шортам (агрегированное)

Кэш 15 минут — один fetch на цикл анализа всех пар.
"""

import json
import os
import time

_DIR           = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE_FILE     = os.path.join(_DIR, "data", "trdr_cache.json")
LS_HISTORY_FILE = os.path.join(_DIR, "data", "ls_history.json")
CACHE_TTL      = 900    # 15 минут
TRDR_URL       = "https://trdr.io/screener/guest"


# ─── КЭШИРОВАНИЕ ────────────────────────────────────────────

def _load_cache():
    if not os.path.exists(CACHE_FILE):
        return None
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            c = json.load(f)
        if time.time() - c.get("ts", 0) < CACHE_TTL:
            return c.get("data", {})
    except Exception:
        pass
    return None


def _save_cache(data):
    os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump({"ts": time.time(), "data": data}, f, ensure_ascii=False)


# ─── L/S HISTORY ────────────────────────────────────────────

def _save_ls_history(data):
    """
    Сохраняет снимок L/S Ratio для каждого символа в ls_history.json.
    Формат: {symbol: [{ts, ls}, ...]} — хранит последние 24ч.
    """
    try:
        if os.path.exists(LS_HISTORY_FILE):
            with open(LS_HISTORY_FILE, "r", encoding="utf-8") as f:
                history = json.load(f)
        else:
            history = {}

        now = time.time()
        cutoff = now - 86400  # 24ч

        for sym, d in data.items():
            ls = d.get("longs_shorts")
            if ls is None:
                continue
            entries = history.get(sym, [])
            # Добавляем новый снимок
            entries.append({"ts": now, "ls": ls})
            # Удаляем устаревшие (старше 24ч)
            entries = [e for e in entries if e["ts"] >= cutoff]
            history[sym] = entries

        os.makedirs(os.path.dirname(LS_HISTORY_FILE), exist_ok=True)
        with open(LS_HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(history, f, ensure_ascii=False)
    except Exception as e:
        print(f"  [TRDR] Ошибка сохранения ls_history: {e}")


def _get_ls_trend(symbol, current_ls):
    """
    Вычисляет тренд L/S Ratio: GROWING / FALLING / NEUTRAL.
    Сравнивает текущее значение с 1ч и 4ч назад.
    Возвращает dict: {trend_1h, trend_4h, direction}
    """
    if current_ls is None:
        return None
    try:
        if not os.path.exists(LS_HISTORY_FILE):
            return None
        with open(LS_HISTORY_FILE, "r", encoding="utf-8") as f:
            history = json.load(f)

        entries = history.get(symbol, [])
        if not entries:
            return None

        now = time.time()

        def _find_nearest(target_ago_sec, tolerance_sec=900):
            """Ищет запись ближайшую к target_ago секунд назад."""
            target_ts = now - target_ago_sec
            best = None
            best_diff = float("inf")
            for e in entries:
                diff = abs(e["ts"] - target_ts)
                if diff < best_diff and diff <= tolerance_sec:
                    best_diff = diff
                    best = e
            return best

        def _trend_label(val_old, val_new, threshold=0.04):
            """+4% = GROWING, -4% = FALLING, иначе NEUTRAL."""
            if val_old is None or val_old == 0:
                return "NEUTRAL"
            change = (val_new - val_old) / val_old
            if change >= threshold:
                return "GROWING"
            if change <= -threshold:
                return "FALLING"
            return "NEUTRAL"

        entry_1h = _find_nearest(3600,  tolerance_sec=1200)
        entry_4h = _find_nearest(14400, tolerance_sec=2400)

        trend_1h = _trend_label(entry_1h["ls"] if entry_1h else None, current_ls)
        trend_4h = _trend_label(entry_4h["ls"] if entry_4h else None, current_ls)

        # Общее направление: оба таймфрейма должны совпасть
        if trend_1h == trend_4h and trend_1h != "NEUTRAL":
            direction = trend_1h
        elif trend_1h != "NEUTRAL":
            direction = trend_1h
        else:
            direction = trend_4h

        return {
            "trend_1h":  trend_1h,
            "trend_4h":  trend_4h,
            "direction": direction,
        }
    except Exception:
        return None


# ─── ПАРСИНГ ────────────────────────────────────────────────

def _normalize_symbol(raw):
    """
    Приводит символ TRDR к формату Binance Futures (BTCUSDT).
    BTC/USDT → BTCUSDT
    BTC-USDT-SWAP → BTCUSDT
    BTC-USD-SWAP  → BTCUSD  (для COIN-M — оставляем как есть)
    """
    s = raw.strip().upper()
    s = s.replace("/", "").replace("-", "")
    # Убираем суффиксы контрактных типов
    for suffix in ("SWAP", "PERP", "PERPETUAL", "CON", "FUT"):
        if s.endswith(suffix):
            s = s[:-len(suffix)]
    return s


def _parse_number(s):
    """
    '1.4b' → 1_400_000_000
    '789m' → 789_000_000
    '9.58K' → 9_580
    '18.86' → 18.86
    '-4.03' → -4.03
    """
    if not s or s in ("-", "", "—", "N/A"):
        return None
    s = s.strip().replace(",", "")
    try:
        lower = s.lower()
        if lower.endswith("b"):
            return float(lower[:-1]) * 1_000_000_000
        if lower.endswith("m"):
            return float(lower[:-1]) * 1_000_000
        if lower.endswith("k"):
            return float(lower[:-1]) * 1_000
        return float(s)
    except (ValueError, TypeError):
        return None


def _col_index(headers, *keywords):
    """Находит индекс колонки по ключевым словам (case-insensitive)."""
    for i, h in enumerate(headers):
        hl = h.lower()
        if all(kw in hl for kw in keywords):
            return i
    return None


import re as _re

def _is_symbol_text(s):
    """Проверяет что строка является торговой парой (BTC/USDT, AAVE/USD-SWAP и т.д.)"""
    return bool(_re.match(r'^[A-Z0-9]{2,15}/[A-Z]{2,5}(-[A-Z]+)?$', s.strip()))


def _is_km_number(s):
    """Проверяет что строка — число в формате k/m/b (OI, Volume, Liquidations)"""
    return bool(_re.match(r'^-?[0-9]+\.?[0-9]*[kmb]?$', s.strip(), _re.IGNORECASE)) and \
           any(c in s.lower() for c in 'kmb') or \
           bool(_re.match(r'^[0-9]+$', s.strip()))


def _extract_panel_text(page):
    """
    Извлекает текст из двух панелей скринера TRDR.
    TRDR использует MUI div-структуру (не HTML table).
    Возвращает {'left': str, 'right': str} или None.
    """
    try:
        page.click('text=ACCEPT', timeout=3000)
        page.wait_for_timeout(500)
    except Exception:
        pass

    page.wait_for_timeout(3000)

    # Виртуальный список (MUI) рендерит только видимые строки.
    # Стратегия: сбрасываем в начало, собираем текст на каждом шаге скролла,
    # накапливаем данные пока появляются новые символы.

    GET_TEXT_JS = """
        () => {
            const symPat = /^[A-Z0-9]{2,15}\\/[A-Z]{2,5}(-[A-Z]+)?$/;
            const countSymbols = (t) => (t.match(/[A-Z0-9]{2,15}\\/[A-Z]{2,5}/g) || []).length;
            const all = Array.from(document.querySelectorAll('div'));

            // Стратегия 1: оригинальный поиск по "Table"
            let tableDivs = all.filter(d => {
                const t = d.innerText;
                return t && t.trim().startsWith('Table') && d.children.length === 2;
            });

            // Стратегия 2: ищем крупные div-контейнеры с 5+ торговыми парами
            if (tableDivs.length < 2) {
                const candidates = all
                    .filter(d => countSymbols(d.innerText || '') >= 5)
                    .sort((a, b) => {
                        // Предпочитаем div-ы у которых есть прямые дочерние div-ы с парами
                        const aScore = countSymbols(a.innerText);
                        const bScore = countSymbols(b.innerText);
                        // Штраф если содержит другой кандидат (outer wrapper)
                        const aContainsB = a.contains(b);
                        const bContainsA = b.contains(a);
                        if (aContainsB) return 1;
                        if (bContainsA) return -1;
                        return bScore - aScore;
                    });
                // Берём первые два не-вложенных кандидата
                const nonNested = [];
                for (const c of candidates) {
                    if (nonNested.length >= 2) break;
                    if (!nonNested.some(n => n.contains(c) || c.contains(n))) {
                        nonNested.push(c);
                    }
                }
                if (nonNested.length >= 2) tableDivs = nonNested;
            }

            if (tableDivs.length < 2) return null;

            const getText = (div) => {
                // Если есть второй дочерний элемент (оригинальная структура) — берём его
                if (div.children.length >= 2) return div.children[1].innerText;
                return div.innerText;
            };

            return {
                left:  getText(tableDivs[0]).replace(/\\u200b/g, ''),
                right: getText(tableDivs[1]).replace(/\\u200b/g, ''),
            };
        }
    """

    SCROLL_JS = """
        () => {
            const countSymbols = (t) => (t.match(/[A-Z0-9]{2,15}\\/[A-Z]{2,5}/g) || []).length;
            const all = Array.from(document.querySelectorAll('div'));

            // Стратегия 1: оригинальная
            let tableDivs = all.filter(d => {
                const t = d.innerText;
                return t && t.trim().startsWith('Table') && d.children.length === 2;
            });

            // Стратегия 2: контейнеры с парами
            if (tableDivs.length < 2) {
                const candidates = all
                    .filter(d => countSymbols(d.innerText || '') >= 5)
                    .sort((a, b) => countSymbols(b.innerText) - countSymbols(a.innerText));
                const nonNested = [];
                for (const c of candidates) {
                    if (nonNested.length >= 2) break;
                    if (!nonNested.some(n => n.contains(c) || c.contains(n))) nonNested.push(c);
                }
                if (nonNested.length >= 2) tableDivs = nonNested;
            }

            let scrolled = false;
            tableDivs.forEach(tbl => {
                const el = tbl.children.length >= 2 ? tbl.children[1] : tbl;
                el.scrollTop += 500;
                scrolled = true;
            });
            return scrolled;
        }
    """

    left_acc  = ""
    right_acc = ""
    seen_syms = set()
    no_new_rounds = 0

    for _step in range(40):   # максимум 40 шагов (~ 400-500 символов)
        panels = page.evaluate(GET_TEXT_JS)
        if not panels:
            break

        # Добавляем только новые строки (по символам)
        new_found = False
        for line in panels["left"].split('\n'):
            s = line.strip()
            if _is_symbol_text(s) and s not in seen_syms:
                seen_syms.add(s)
                new_found = True
            left_acc += line + '\n'

        for line in panels["right"].split('\n'):
            right_acc += line + '\n'

        if not new_found:
            no_new_rounds += 1
            if no_new_rounds >= 3:
                break   # три шага подряд без новых символов = конец списка
        else:
            no_new_rounds = 0

        page.evaluate(SCROLL_JS)
        page.wait_for_timeout(250)

    if not left_acc.strip():
        return None
    return {"left": left_acc, "right": right_acc}


def _parse_left_panel(text):
    """
    Парсит левую панель: Symbol, Price, OBD Ratio 0-10%, OBD Total 0-10%, Volume 24h.

    OBD Ratio: float от -200 до +200 (может быть отрицательным).
    OBD Total: k/m форматированное число после OBD Ratio.
    Логика: ищем OBD Ratio по типу (float в диапазоне), не по позиции —
    это устойчиво к разному числу колонок для USDT vs USD пар.
    """
    lines  = [l.strip() for l in text.split('\n') if l.strip()]
    result = {}   # norm_symbol → {obd_ratio, obd_total}

    i = 0
    while i < len(lines):
        if not _is_symbol_text(lines[i]):
            i += 1
            continue

        sym = _normalize_symbol(lines[i])
        i  += 1

        # Пропускаем "Console"
        if i < len(lines) and lines[i] == 'Console':
            i += 1

        # Собираем следующие 2-6 числовых токенов до следующего символа
        tokens = []
        while i < len(lines) and len(tokens) < 7:
            if _is_symbol_text(lines[i]):
                break
            tokens.append(lines[i])
            i += 1

        # Ищем OBD Ratio: float в диапазоне [-200, +200] с десятичной точкой
        obd_ratio  = None
        obd_total  = None
        volume_24h = None
        for j, tok in enumerate(tokens):
            try:
                v = float(tok)
                if -200 <= v <= 200 and '.' in tok:
                    obd_ratio = v
                    # OBD Total — следующий k/m токен
                    obd_total_idx = None
                    for k in range(j + 1, len(tokens)):
                        n = _parse_number(tokens[k])
                        if n is not None and n > 0:
                            obd_total = n
                            obd_total_idx = k
                            break
                    # Volume 24h — следующий k/m токен после OBD Total
                    if obd_total_idx is not None:
                        for k in range(obd_total_idx + 1, len(tokens)):
                            n = _parse_number(tokens[k])
                            if n is not None and n > 0:
                                volume_24h = n
                                break
                    break
            except (ValueError, TypeError):
                pass

        if sym and len(sym) >= 5:
            entry = result.setdefault(sym, {'obd_ratio_list': [], 'obd_total': 0.0, 'volume_24h': None})
            if obd_ratio is not None:
                entry['obd_ratio_list'].append(obd_ratio)
            if obd_total:
                entry['obd_total'] += obd_total
            if volume_24h and (entry['volume_24h'] is None or volume_24h > entry['volume_24h']):
                entry['volume_24h'] = volume_24h

    # Финализируем
    final = {}
    for sym, e in result.items():
        ratios = e['obd_ratio_list']
        final[sym] = {
            'obd_ratio':  round(sum(ratios) / len(ratios), 2) if ratios else None,
            'obd_total':  round(e['obd_total'], 0) if e['obd_total'] else None,
            'volume_24h': round(e['volume_24h'], 0) if e['volume_24h'] else None,
        }
    return final


def _parse_right_panel(text):
    """
    Парсит правую панель: Symbol, Open Interest, Funding Rate, Liquidations 24h, Longs/Shorts.

    Структура чистая: после Symbol + Console идут ровно 3-4 значения.
    OI: первое k/m число.
    Funding: маленький float (-0.1 до +0.1).
    Liquidations: второе k/m число (или 0).
    L/S: опциональный ratio (0.3-10.0).
    """
    lines  = [l.strip() for l in text.split('\n') if l.strip()]
    result = {}

    i = 0
    while i < len(lines):
        if not _is_symbol_text(lines[i]):
            i += 1
            continue

        sym = _normalize_symbol(lines[i])
        i  += 1

        if i < len(lines) and lines[i] == 'Console':
            i += 1

        tokens = []
        while i < len(lines) and len(tokens) < 6:
            if _is_symbol_text(lines[i]):
                break
            tokens.append(lines[i])
            i += 1

        oi          = None
        funding     = None
        liquidations = None
        ls          = None

        for tok in tokens:
            v = _parse_number(tok)
            if v is None:
                continue
            # Funding Rate: абсолютное значение < 0.5 (обычно -0.05 до +0.05)
            if funding is None and abs(v) < 0.5 and '.' in tok:
                funding = v
            # L/S Ratio: между 0.3 и 15.0 с десятичной точкой, после ликвидаций
            elif liquidations is not None and ls is None and 0.3 <= v <= 15.0 and '.' in tok:
                ls = v
            # k/m форматированные: OI или Liquidations
            elif any(c in tok.lower() for c in 'kmb') or (tok.isdigit() and int(tok) == 0):
                if oi is None:
                    oi = v
                elif liquidations is None:
                    liquidations = v

        if sym and len(sym) >= 5:
            entry = result.setdefault(sym, {
                'oi': 0.0, 'funding_list': [], 'liq': 0.0, 'ls_list': []
            })
            if oi:
                entry['oi'] += oi
            if funding is not None:
                entry['funding_list'].append(funding)
            if liquidations:
                entry['liq'] += liquidations
            if ls:
                entry['ls_list'].append(ls)

    final = {}
    for sym, e in result.items():
        funds = e['funding_list']
        ls_l  = e['ls_list']
        final[sym] = {
            'open_interest': round(e['oi'],  0) if e['oi']  else None,
            'funding':       round(sum(funds) / len(funds), 6) if funds else None,
            'liquidations':  round(e['liq'], 0) if e['liq'] else None,
            'longs_shorts':  round(sum(ls_l) / len(ls_l), 3) if ls_l else None,
        }
    return final


def _merge(left, right):
    """Объединяет данные левой и правой панелей по символу."""
    symbols = set(left) | set(right)
    result  = {}
    for sym in symbols:
        l = left.get(sym, {})
        r = right.get(sym, {})
        result[sym] = {
            'obd_ratio':     l.get('obd_ratio'),
            'obd_total':     l.get('obd_total'),
            'volume_24h':    l.get('volume_24h'),
            'open_interest': r.get('open_interest'),
            'funding':       r.get('funding'),
            'liquidations':  r.get('liquidations'),
            'longs_shorts':  r.get('longs_shorts'),
        }
    return result


# ─── ПУБЛИЧНЫЙ API ───────────────────────────────────────────

def collect():
    """
    Главная функция. Возвращает dict:
    {
      "BTCUSDT": {
        "obd_ratio":     18.86,   # + = bids доминируют
        "obd_total":     1.4e9,   # суммарная ликвидность стакана
        "open_interest": 5.33e9,  # кросс-биржевой OI
        "liquidations":  7.09e9,  # ликвидации 24ч кросс-биржевые
        "funding":       0.0001,  # агрегированный фандинг
        "longs_shorts":  2.45,    # L/S ratio
      },
      ...
    }
    Кэш 15 минут — не блокирует цикл анализа.
    """
    cached = _load_cache()
    if cached is not None:
        return cached

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("  [TRDR] Playwright не установлен.")
        print("         Запусти: pip install playwright && playwright install chromium")
        return {}

    data = {}
    try:
        with sync_playwright() as pw:
            # Порядок попыток:
            # 1. Playwright Chromium (работает на Linux-серверах)
            # 2. Системный Chrome (Windows с антивирусом блокирующим скачку)
            # 3. Системный Edge (fallback Windows)
            launch_args = ["--no-sandbox", "--disable-dev-shm-usage"]
            browser = None
            for attempt in [
                dict(headless=True, args=launch_args),                    # bundled Chromium
                dict(channel="chrome",  headless=True, args=launch_args), # system Chrome
                dict(channel="msedge",  headless=True, args=launch_args), # system Edge
            ]:
                try:
                    browser = pw.chromium.launch(**attempt)
                    break
                except Exception:
                    continue
            if browser is None:
                raise RuntimeError(
                    "Не удалось запустить браузер. "
                    "Запусти: playwright install chromium"
                )
            ctx  = browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                )
            )
            page = ctx.new_page()
            page.goto(TRDR_URL, wait_until="domcontentloaded", timeout=30_000)

            panels = _extract_panel_text(page)
            browser.close()

        if panels:
            left  = _parse_left_panel(panels["left"])
            right = _parse_right_panel(panels["right"])
            data  = _merge(left, right)
            _save_ls_history(data)
            for sym, d in data.items():
                trend = _get_ls_trend(sym, d.get("longs_shorts"))
                d["ls_trend"] = trend
            print(f"  [TRDR] {len(data)} символов загружено из скринера")
        else:
            print("  [TRDR] Панели не найдены — сохраняю дамп страницы для диагностики")
            try:
                dump_path = os.path.join(_DIR, "data", "trdr_debug_dump.txt")
                page_text = page.evaluate("() => document.body.innerText")
                os.makedirs(os.path.dirname(dump_path), exist_ok=True)
                with open(dump_path, "w", encoding="utf-8") as f:
                    f.write(page_text[:20000])
                print(f"  [TRDR] Дамп сохранён: {dump_path} (первые 20К символов)")
            except Exception:
                pass

    except Exception as e:
        print(f"  [TRDR] Ошибка загрузки: {e}")
        return {}

    if data:
        _save_cache(data)
    return data


def get_symbol(symbol, trdr_data=None):
    """
    Возвращает TRDR данные для одного символа.
    Если trdr_data не передан — вызывает collect() (из кэша).
    """
    if trdr_data is None:
        trdr_data = collect()
    return trdr_data.get(symbol, {})


if __name__ == "__main__":
    print("Тест TRDR Screener...")
    result = collect()
    for sym in ["BTCUSDT", "ETHUSDT", "SOLUSDT"]:
        d = result.get(sym)
        if d:
            print(f"\n{sym}:")
            print(f"  OBD Ratio:    {d['obd_ratio']}")
            print(f"  OBD Total:    ${d['obd_total']:,.0f}" if d['obd_total'] else "  OBD Total: N/A")
            print(f"  OI:           ${d['open_interest']:,.0f}" if d['open_interest'] else "  OI: N/A")
            print(f"  Liq 24h:      ${d['liquidations']:,.0f}" if d['liquidations'] else "  Liq: N/A")
            print(f"  Funding:      {d['funding']}")
            print(f"  L/S Ratio:    {d['longs_shorts']}")
        else:
            print(f"\n{sym}: нет данных")
