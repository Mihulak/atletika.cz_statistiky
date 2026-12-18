import os
import json
import time
import io
import re
import pandas as pd
from datetime import datetime
from playwright.sync_api import sync_playwright
import gspread
from oauth2client.service_account import ServiceAccountCredentials

# --- KONFIGURACE ---
NAZEV_TABULKY = "IMPORT - Atletika.cz"
NAZEV_LISTU_OVLADANI = "OVLÁDÁNÍ"
ROCNIKY_HLEDANI = ["12", "13", "14", "15"]

# Seznam disciplín (v novém pořadí: dálka, běhy, výška)
DISCIPLINY = {
    "DÁLKA": "Dálka",
    "60m": "60 m",
    "150m": "150 m",
    "300m": "300 m",
    "800m": "800 m",
    "VÝŠKA": "Výška"
}

# Definice, co jsou skoky (pro přepínání řazení)
SKOKY = ["DÁLKA", "VÝŠKA"]

# Kategorie pro proklikávání
KATEGORIE_CHLAPCI = [
    "Muži",
    "Muži 20-22 let",
    "Junioři",
    "Dorostenci",
    "Žáci",
    "Ml. žáci",
    "Veteráni"
]

KATEGORIE_DIVKY = [
    "Ženy",
    "Ženy 20-22 let",
    "Juniorky",
    "Dorostenky",
    "Žákyně",
    "Ml. žákyně",
    "Veteránky"
]

def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)

def parse_bool(val):
    if isinstance(val, bool):
        return val
    if val is None:
        return False
    s = str(val).strip().lower()
    return s in {"true", "1", "ano", "yes", "x", "✓", "✔"}

def load_control_settings(spreadsheet):
    """
    Načte z listu OVLÁDÁNÍ nastavení pro jednotlivé disciplíny:
    vrátí slovník { "DÁLKA": {"ŽÁCI": True, "ŽÁKYNĚ": False}, ... }
    Při USE_CONTROL_SHEET=false ignoruje list OVLÁDÁNÍ a zapne vše.
    """
    default_settings = {
        prefix: {"ŽÁCI": True, "ŽÁKYNĚ": True}
        for prefix in DISCIPLINY
    }

    use_control = os.environ.get("USE_CONTROL_SHEET", "true").strip().lower() in {"1", "true", "yes", "ano"}
    if not use_control:
        log("🤖 Automatický běh (USE_CONTROL_SHEET=false): ignoruje se karta OVLÁDÁNÍ, stahuje se vše.")
        return default_settings

    try:
        ws = spreadsheet.worksheet(NAZEV_LISTU_OVLADANI)
    except Exception as e:
        log(f"⚠️ List '{NAZEV_LISTU_OVLADANI}' nenalezen ({e}). Použiji výchozí nastavení (vše zapnuto).")
        return default_settings

    try:
        rows = ws.get_all_records()
    except Exception as e:
        log(f"⚠️ Nepodařilo se přečíst řádky z '{NAZEV_LISTU_OVLADANI}' ({e}). Použiji výchozí nastavení.")
        return default_settings

    if not rows:
        log(f"⚠️ List '{NAZEV_LISTU_OVLADANI}' je prázdný. Použiji výchozí nastavení.")
        return default_settings

    settings = {
        prefix: {"ŽÁCI": False, "ŽÁKYNĚ": False}
        for prefix in DISCIPLINY
    }

    # Mapování názvů disciplín (včetně případných variant v tabulce)
    alias_map = {}
    for prefix, search_text in DISCIPLINY.items():
        alias_map[prefix.strip().lower()] = prefix
        alias_map[search_text.strip().lower()] = prefix
        alias_map[search_text.replace(" ", "").strip().lower()] = prefix

    for row in rows:
        # Najdi sloupec disciplíny (např. 'Disciplína', 'Disciplina', 'Název' nebo první hodnotu)
        disc_raw = None
        for key in ["Disciplína", "Disciplina", "disciplína", "disciplina", "Název", "název"]:
            if key in row and str(row[key]).strip():
                disc_raw = str(row[key]).strip()
                break
        if disc_raw is None and row:
            first_key = next(iter(row))
            disc_raw = str(row[first_key]).strip()

        if not disc_raw:
            continue

        prefix = alias_map.get(disc_raw.lower())
        if not prefix:
            continue

        # Najdi sloupce pro ŽÁCI a ŽÁKYNĚ (bez ohledu na velikost písmen / diakritiku)
        zaci_val = False
        zakyn_val = False
        for k, v in row.items():
            k_norm = str(k).strip().lower()
            if k_norm in {"žáci", "zaci", "chlapci", "muži", "muzi"}:
                zaci_val = parse_bool(v)
            elif k_norm in {"žákyně", "zakyně", "zakyn", "dívky", "divky", "ženy", "zeny"}:
                zakyn_val = parse_bool(v)

        settings[prefix] = {"ŽÁCI": zaci_val, "ŽÁKYNĚ": zakyn_val}

    log(f"🎛️ Načteno nastavení z listu '{NAZEV_LISTU_OVLADANI}':")
    for prefix in DISCIPLINY:
        s = settings[prefix]
        log(f"   • {prefix}: ŽÁCI={'ANO' if s['ŽÁCI'] else 'NE'}, ŽÁKYNĚ={'ANO' if s['ŽÁKYNĚ'] else 'NE'}")

    return settings

def get_page_signature(page):
    try:
        return page.evaluate(
            """() => {
                const tables = Array.from(document.querySelectorAll('table'));
                const target = tables.find(t => {
                    const txt = t.innerText || '';
                    return txt.includes('Výkon') && txt.includes('Datum');
                });
                const bodyLen = (document.body && document.body.innerText) ? document.body.innerText.length : 0;
                const tblLen = target ? (target.innerText || '').length : 0;
                const rowsCount = target ? target.querySelectorAll('tr').length : 0;
                const firstRow = target && target.rows.length > 1 ? (target.rows[1].innerText || '').trim() : '';
                return `${document.readyState}|${bodyLen}|${rowsCount}|${tblLen}|${firstRow}`;
            }"""
        )
    except Exception:
        return None

def wait_for_page_ready(page, timeout=8000, settle_ms=100, prev_sig=None):
    """
    Dynamicky počká na reakci/načtení nové stránky (pokud se změnil podpis)
    a následné ustálení obsahu celé stránky/tabulky.
    """
    deadline = time.monotonic() + (timeout / 1000.0)
    change_grace_deadline = time.monotonic() + min(0.6, timeout / 1000.0)
    saw_change = False

    if prev_sig is None:
        saw_change = True
    else:
        while time.monotonic() < change_grace_deadline:
            cur = get_page_signature(page)
            if cur is not None and cur != prev_sig:
                saw_change = True
                break
            time.sleep(0.03)

    try:
        page.wait_for_load_state("domcontentloaded", timeout=max(500, int((deadline - time.monotonic()) * 1000)))
        page.wait_for_function("document.readyState === 'complete'", timeout=max(500, int((deadline - time.monotonic()) * 1000)))
    except Exception:
        pass

    last_sig = None
    stable_since = None

    while time.monotonic() < deadline:
        sig = get_page_signature(page)
        now = time.monotonic()

        if sig is not None and (saw_change or sig != prev_sig):
            if sig == last_sig:
                if stable_since is None:
                    stable_since = now
                elif (now - stable_since) * 1000 >= settle_ms:
                    return get_page_signature(page)
            else:
                last_sig = sig
                stable_since = None

        time.sleep(0.04)

    return get_page_signature(page)

def parse_czech_date(date_str):
    try:
        return datetime.strptime(str(date_str).strip(), "%d.%m.%Y")
    except Exception:
        return None

def clean_time(t):
    try:
        return float(str(t).replace('=', '').replace(',', '.').strip())
    except Exception:
        return 0.0

def determine_gender(row):
    disc_text = str(row.get("Disciplína", "")).upper().strip()

    if "DOROSTENKY" in disc_text or "JUNIORKY" in disc_text or "ŽENY" in disc_text or "ŽKY" in disc_text:
        return "ŽÁKYNĚ"
    if "DOROSTENCI" in disc_text or "JUNIOŘI" in disc_text or "MUŽI" in disc_text or "ŽCI" in disc_text:
        return "ŽÁCI"

    female_regex = r"/(Ž|JKY|DKY|ŽKY|ŽKM|U23Z|ELED)(/|$)"
    if re.search(female_regex, disc_text):
        return "ŽÁKYNĚ"

    male_regex = r"/(M|J|DCI|ŽCI|ŽCM|U23M|ELEH)(/|$)"
    if re.search(male_regex, disc_text):
        return "ŽÁCI"

    if "(Ž)" in disc_text:
        return "ŽÁKYNĚ"
    if "(M)" in disc_text:
        return "ŽÁCI"

    return "ŽÁKYNĚ"

def download_all_available_pages(page, rok, ctx=""):
    """
    Stáhne VŠECHNY dostupné stránky (max 10, co web dovolí) s detailním logováním.
    """
    all_dfs = []
    page_num = 0

    while True:
        page_num += 1
        try:
            content = page.content()
            try:
                tables = pd.read_html(io.StringIO(content))
            except Exception as e:
                log(f"   ⚠️ {ctx} str.{page_num}: read_html bez tabulky ({e})")
                break

            current_df = None
            for t in tables:
                if "Výkon" in t.columns and "Datum" in t.columns:
                    current_df = t
                    break

            if current_df is None or current_df.empty:
                log(f"   ℹ️ {ctx} str.{page_num}: prázdná/chybějící tabulka")
                break

            current_df["Zdroj_Rok"] = rok
            all_dfs.append(current_df)
            log(f"   📄 {ctx} str.{page_num}: načteno {len(current_df)} řádků")

            next_btn = page.locator("a:text-is('›')").first
            if next_btn.is_visible():
                before_sig = get_page_signature(page)
                next_btn.click()
                wait_for_page_ready(page, timeout=7000, settle_ms=100, prev_sig=before_sig)
            else:
                break
        except Exception as e:
            log(f"   ❌ {ctx} str.{page_num}: výjimka v download_all_available_pages: {e}")
            break

    if all_dfs:
        merged = pd.concat(all_dfs, ignore_index=True)
        log(f"   📦 {ctx}: celkem spojeno {len(merged)} řádků přes {len(all_dfs)} str.")
        return merged
    return pd.DataFrame()

def process_discipline(page, spreadsheet, disc_prefix, disc_search_text, enabled_genders):
    active_genders = [g for g, enabled in enabled_genders.items() if enabled]
    if not active_genders:
        log(f"⏭️ Přeskakuji {disc_prefix} (v listu '{NAZEV_LISTU_OVLADANI}' není zaškrtnuté žádné pohlaví).")
        return

    log(f"🔹 ZPRACOVÁVÁM: {disc_prefix} (hledám '{disc_search_text}', pohlaví: {', '.join(active_genders)})...")

    # 1. ROČNÍK ATLETA jako první (přepíše jakoukoli předchozí hodnotu)
    page.fill("input#year", ROCNIKY_HLEDANI[0])
    log(f"   ✍️ Vyplněn úvodní ročník atleta: {ROCNIKY_HLEDANI[0]}")

    # 2. HALOVÁ (přepne jen pokud ještě není vybrána)
    try:
        cur_type = (page.locator("select#type option:checked").text_content() or "").strip()
        if cur_type.lower() != "halová":
            before_sig = get_page_signature(page)
            page.select_option("select#type", label="Halová")
            wait_for_page_ready(page, timeout=8000, settle_ms=100, prev_sig=before_sig)
            log("   🏟️ Nastaven typ: Halová")
        else:
            log("   🏟️ Typ 'Halová' už je nastaven")
    except Exception as e:
        log(f"   ⚠️ Chyba při nastavení Halová: {e}")

    # 3. DISCIPLÍNA
    log("   ⏳ Čekám na select#discipline...")
    page.wait_for_selector("select#discipline", state="attached", timeout=45000)
    page.wait_for_function("document.querySelector('select#discipline').options.length > 50", timeout=15000)
    opts_count = len(page.locator("select#discipline option").all())
    log(f"   🔍 Načteno options: {opts_count}")

    found_val = None
    for opt in page.locator("select#discipline option").all():
        txt = (opt.text_content() or "").strip()
        if disc_search_text.lower() in txt.lower() and "př" not in txt.lower() and "chůze" not in txt.lower():
            found_val = opt.get_attribute("value")
            break

    if not found_val:
        log(f"   ⚠️ '{disc_search_text}' nenalezena napoprvé. Zkouším znovu...")
        wait_for_page_ready(page, timeout=6000, settle_ms=100)
        for opt in page.locator("select#discipline option").all():
            txt = (opt.text_content() or "").strip()
            if disc_search_text.lower() in txt.lower() and "př" not in txt.lower() and "chůze" not in txt.lower():
                found_val = opt.get_attribute("value")
                break

    if not found_val:
        log(f"❌ Chyba: Disciplína '{disc_search_text}' nenalezena. Přeskakuji.")
        return

    cur_disc_val = page.locator("select#discipline").input_value()
    if cur_disc_val != found_val:
        before_sig = get_page_signature(page)
        page.select_option("select#discipline", value=found_val)
        wait_for_page_ready(page, timeout=8000, settle_ms=100, prev_sig=before_sig)
        log(f"   🎯 Vybrána disciplína '{disc_search_text}' (value={found_val})")
    else:
        log(f"   🎯 Disciplína '{disc_search_text}' (value={found_val}) už je vybrána")

    # 4. ŘAZENÍ
    try:
        target_sort = "0" if disc_prefix in SKOKY else "1"
        cur_sort = page.locator("select#sort").input_value()
        if cur_sort != target_sort:
            before_sig = get_page_signature(page)
            page.select_option("select#sort", value=target_sort)
            wait_for_page_ready(page, timeout=8000, settle_ms=100, prev_sig=before_sig)
            log(f"   👉 Nastaveno řazení: {'Ne' if target_sort == '0' else 'Ano'}")
        else:
            log(f"   👉 Řazení {'Ne' if target_sort == '0' else 'Ano'} už je nastaveno")

        v = page.locator("select#sort").input_value()
        v_txt = "Ano" if v == "1" else ("Ne" if v == "0" else v)
        log(f"   🔎 Kontrola řazení (select#sort): value={v} ({v_txt})")
    except Exception as e:
        log(f"   ⚠️ Chyba při nastavování řazení (select#sort): {e}")

    raw_data = []

    cats_to_check = []
    if enabled_genders.get("ŽÁCI"):
        cats_to_check.extend(KATEGORIE_CHLAPCI)
    if enabled_genders.get("ŽÁKYNĚ"):
        cats_to_check.extend(KATEGORIE_DIVKY)

    # --- 2. CYKLUS PŘES ROČNÍKY A VYBRANÉ KATEGORIE ---
    for idx, rocnik in enumerate(ROCNIKY_HLEDANI):
        page.fill("input#year", rocnik)
        log(f"   📅 Ročník atleta: {rocnik} (idx={idx})")

        for c_idx, cat in enumerate(cats_to_check, start=1):
            log(f"   🏷️ [{rocnik} | {c_idx}/{len(cats_to_check)}] Kategorie: {cat}")
            try:
                cur_cat = (page.locator("select#category option:checked").text_content() or "").strip()
                if cur_cat != cat:
                    before_cat = get_page_signature(page)
                    page.select_option("select#category", label=cat)
                    wait_for_page_ready(page, timeout=8000, settle_ms=100, prev_sig=before_cat)
            except Exception as e:
                log(f"   ⚠️ Kategorie '{cat}' se nepodařila nastavit (2026/{rocnik}): {e}")
                continue

            before_submit = get_page_signature(page)
            page.click("input[type='submit']")
            wait_for_page_ready(page, timeout=8000, settle_ms=100, prev_sig=before_submit)

            df_26 = download_all_available_pages(page, 2026, ctx=f"{disc_prefix}/{rocnik}/{cat}")
            if not df_26.empty:
                df_26["Zdroj_Kategorie"] = cat
                raw_data.append(df_26)

    # --- 3. ZPRACOVÁNÍ A FILTRACE ---
    if not raw_data:
        log(f"   ⚠️ Žádná data pro {disc_prefix}.")
        return

    full_df = pd.concat(raw_data, ignore_index=True)
    full_df["Datum_Obj"] = full_df["Datum"].apply(parse_czech_date)

    # Filtr: Prosinec 2026 (+ rok 2027 zatím zakomentovaný)
    def is_mcr_valid(d):
        if d is None:
            return False
        if d.year == 2026 and d.month == 12:
            return True
        # if d.year == 2027:
        #     return True
        return False

    original_count = len(full_df)
    full_df = full_df[full_df["Datum_Obj"].apply(is_mcr_valid)].copy()

    if original_count > len(full_df):
        log(f"   ✂️ Vyfiltrováno {original_count - len(full_df)} starých výkonů.")

    full_df["Cilovy_List"] = full_df.apply(determine_gender, axis=1)

    if "Výkon" in full_df.columns:
        full_df["Sort"] = full_df["Výkon"].apply(clean_time)

        if disc_prefix in SKOKY:
            full_df = full_df.sort_values(by="Sort", ascending=False)
        else:
            full_df = full_df.sort_values(by="Sort", ascending=True)

        del full_df["Sort"]

    for c in ["Datum_Obj", "Zdroj_Rok", "Zdroj_Kategorie"]:
        if c in full_df.columns:
            del full_df[c]

    for gender_label in active_genders:
        sheet_name = f"{disc_prefix}_{gender_label}"
        data = full_df[full_df["Cilovy_List"] == gender_label].copy()
        if "Cilovy_List" in data.columns:
            del data["Cilovy_List"]
        data = data.fillna("")

        if not data.empty:
            try:
                try:
                    ws = spreadsheet.worksheet(sheet_name)
                except Exception:
                    ws = spreadsheet.add_worksheet(title=sheet_name, rows=2000, cols=20)

                ws.clear()
                ws.update(range_name="A1", values=[data.columns.tolist()] + data.values.tolist())
                ws.update_acell("J1", f"Aktualizace: {datetime.now().strftime('%d.%m.%Y - %H:%M:%S')}")
                log(f"   ✅ Uloženo: {sheet_name} ({len(data)} řádků)")
            except Exception as e:
                log(f"   ❌ Chyba zápisu {sheet_name}: {e}")
        else:
            log(f"   ⚠️ {sheet_name}: Prázdné (po filtraci).")

def run():
    log("🚀 START: Import (Běhy=Ano, Skoky=Ne)")

    creds_json = os.environ.get("GOOGLE_CREDENTIALS")
    if not creds_json:
        if os.path.exists("credentials.json"):
            with open("credentials.json") as f:
                creds_json = f.read()
        else:
            raise ValueError("Chybí klíč!")

    creds = ServiceAccountCredentials.from_json_keyfile_dict(
        json.loads(creds_json),
        ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
    )
    client = gspread.authorize(creds)

    try:
        spreadsheet = client.open(NAZEV_TABULKY)
    except Exception:
        log(f"❌ Tabulka '{NAZEV_TABULKY}' neexistuje!")
        return

    control_settings = load_control_settings(spreadsheet)

    only_disc = os.environ.get("ONLY_DISCIPLINE", "").strip()
    disciplines_to_run = DISCIPLINY
    if only_disc:
        if only_disc in DISCIPLINY:
            disciplines_to_run = {only_disc: DISCIPLINY[only_disc]}
            log(f"🎯 Omezeno na disciplínu z prostředí: {only_disc}")
        else:
            log(f"⚠️ Neznámá disciplína ONLY_DISCIPLINE='{only_disc}', běžím vše.")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        def route_handler(route):
            if route.request.resource_type in {"image", "media", "font"}:
                route.abort()
            else:
                route.continue_()

        page.route("**/*", route_handler)

        log("🌐 Otevírám stránku...")
        page.goto("https://online.atletika.cz/kalendar/rozsirene-hledani/")
        wait_for_page_ready(page, timeout=10000, settle_ms=150)

        for prefix, search_text in disciplines_to_run.items():
            process_discipline(
                page,
                spreadsheet,
                prefix,
                search_text,
                control_settings.get(prefix, {"ŽÁCI": True, "ŽÁKYNĚ": True})
            )

        browser.close()

    log("🏁 VŠECHNO HOTOVO.")

if __name__ == "__main__":
    run()
