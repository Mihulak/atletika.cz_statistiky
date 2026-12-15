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

# Kategorie pro proklikávání (jen skoky)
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

def wait_for_page_ready(page, timeout=8000, settle_ms=200):
    """
    Dynamicky počká na načtení dokumentu a ustálení obsahu celé stránky/tabulky.
    Při překročení timeoutu nespadne, aby skript mohl bezpečně pokračovat.
    """
    try:
        page.wait_for_load_state("domcontentloaded", timeout=timeout)
        page.wait_for_function("document.readyState === 'complete'", timeout=timeout)
    except Exception:
        pass

    deadline = time.monotonic() + (timeout / 1000.0)
    last_sig = None
    stable_since = None

    while time.monotonic() < deadline:
        try:
            sig = page.evaluate(
                """() => {
                    const tables = Array.from(document.querySelectorAll('table'));
                    const target = tables.find(t => {
                        const txt = t.innerText || '';
                        return txt.includes('Výkon') && txt.includes('Datum');
                    });
                    const bodyLen = (document.body && document.body.innerText) ? document.body.innerText.length : 0;
                    const tblLen = target ? (target.innerText || '').length : 0;
                    const rowsCount = target ? target.querySelectorAll('tr').length : 0;
                    return `${document.readyState}|${bodyLen}|${rowsCount}|${tblLen}`;
                }"""
            )
        except Exception:
            sig = None

        now = time.monotonic()
        if sig is not None and sig == last_sig:
            if stable_since is None:
                stable_since = now
            elif (now - stable_since) * 1000 >= settle_ms:
                return
        else:
            last_sig = sig
            stable_since = None

        time.sleep(0.05)

def parse_czech_date(date_str):
    try:
        return datetime.strptime(str(date_str).strip(), "%d.%m.%Y")
    except:
        return None

def clean_time(t):
    try:
        return float(str(t).replace('=', '').replace(',', '.').strip())
    except:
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
                next_btn.click()
                wait_for_page_ready(page, timeout=6000, settle_ms=150)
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

def process_discipline(page, spreadsheet, disc_prefix, disc_search_text):
    log(f"🔹 ZPRACOVÁVÁM: {disc_prefix} (hledám '{disc_search_text}')...")

    # 1. ROČNÍK ATLETA jako první (bez čekání, sám nespouští filtr)
    page.fill("input#year", ROCNIKY_HLEDANI[0])
    log(f"   ✍️ Vyplněn úvodní ročník atleta: {ROCNIKY_HLEDANI[0]}")

    # 2. HALOVÁ
    try:
        page.select_option("select#type", label="Halová")
        log("   🏟️ Nastaven typ: Halová")
    except Exception as e:
        log(f"   ⚠️ Chyba při nastavení Halová: {e}")
    wait_for_page_ready(page, timeout=6000, settle_ms=150)

    # 3. DISCIPLÍNA
    log("   ⏳ Čekám na select#discipline...")
    page.wait_for_selector("select#discipline", state="attached", timeout=45000)
    page.wait_for_function("document.querySelector('select#discipline').options.length > 50", timeout=15000)
    opts_count = len(page.locator("select#discipline option").all())
    log(f"   🔍 Načteno options: {opts_count}")

    found_val = None
    for opt in page.locator("select#discipline option").all():
        txt = opt.text_content().strip()
        if disc_search_text.lower() in txt.lower() and "př" not in txt.lower() and "chůze" not in txt.lower():
            found_val = opt.get_attribute("value")
            break

    if found_val:
        page.select_option("select#discipline", value=found_val)
        log(f"   🎯 Vybrána disciplína '{disc_search_text}' (value={found_val})")
    else:
        log(f"   ⚠️ '{disc_search_text}' nenalezena napoprvé. Zkouším znovu bez přepínání sezóny...")
        wait_for_page_ready(page, timeout=5000, settle_ms=150)
#        # Pro rok 2027 případně odkomentovat:
#        # page.select_option("select#season", label="2027")
#        # wait_for_page_ready(page, timeout=6000, settle_ms=150)

        for opt in page.locator("select#discipline option").all():
            txt = opt.text_content().strip()
            if disc_search_text.lower() in txt.lower() and "př" not in txt.lower() and "chůze" not in txt.lower():
                found_val = opt.get_attribute("value")
                break
        if found_val:
            page.select_option("select#discipline", value=found_val)
            log(f"   🎯 Vybrána disciplína při 2. pokusu (value={found_val})")

    if not found_val:
        log(f"❌ Chyba: Disciplína '{disc_search_text}' nenalezena. Přeskakuji.")
        return

    # 4. ŘAZENÍ
    try:
        if disc_prefix in SKOKY:
            page.select_option("select#sort", value="0")  # Ne
            log("   👉 Nastaveno řazení: Ne")
        else:
            page.select_option("select#sort", value="1")  # Ano
            log("   👉 Nastaveno řazení: Ano")

        v = page.locator("select#sort").input_value()
        v_txt = "Ano" if v == "1" else ("Ne" if v == "0" else v)
        log(f"   🔎 Kontrola řazení (select#sort): value={v} ({v_txt})")

    except Exception as e:
        log(f"   ⚠️ Chyba při nastavování řazení (select#sort): {e}")

    wait_for_page_ready(page, timeout=5000, settle_ms=150)

    raw_data = []

    # --- 2. CYKLUS PŘES ROČNÍKY ---
    for idx, rocnik in enumerate(ROCNIKY_HLEDANI):
        page.fill("input#year", rocnik)
        log(f"   📅 Ročník atleta: {rocnik} (idx={idx})")

        if disc_prefix in SKOKY:
            all_cats = KATEGORIE_CHLAPCI + KATEGORIE_DIVKY
            for c_idx, cat in enumerate(all_cats, start=1):
                log(f"   🏷️ [{rocnik} | {c_idx}/{len(all_cats)}] Kategorie: {cat}")
                try:
                    page.select_option("select#category", label=cat)
                except Exception as e:
                    log(f"   ⚠️ Kategorie '{cat}' se nepodařila nastavit (2026/{rocnik}): {e}")
                    continue

                page.click("input[type='submit']")
                wait_for_page_ready(page, timeout=7000, settle_ms=150)

                df_26 = download_all_available_pages(page, 2026, ctx=f"{disc_prefix}/{rocnik}/{cat}")
                if not df_26.empty:
                    df_26["Zdroj_Kategorie"] = cat
                    raw_data.append(df_26)
        else:
            if idx > 0:
                log(f"   🖱️ Klikám FILTRUJ pro ročník {rocnik}...")
                page.click("input[type='submit']")
                wait_for_page_ready(page, timeout=7000, settle_ms=150)

            df_26 = download_all_available_pages(page, 2026, ctx=f"{disc_prefix}/{rocnik}")
            if not df_26.empty:
                raw_data.append(df_26)

    # --- 3. ZPRACOVÁNÍ A FILTRACE ---
    if not raw_data:
        log(f"   ⚠️ Žádná data pro {disc_prefix}.")
        return

    full_df = pd.concat(raw_data, ignore_index=True)
    full_df["Datum_Obj"] = full_df["Datum"].apply(parse_czech_date)

    # Filtr: Prosinec 2026 + Celý rok 2027
    def is_mcr_valid(d):
        if d is None:
            return False
        if d.year == 2026 and d.month == 12:
            return True
        if d.year == 2027:
            return True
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

    for gender_label in ["ŽÁCI", "ŽÁKYNĚ"]:
        sheet_name = f"{disc_prefix}_{gender_label}"
        data = full_df[full_df["Cilovy_List"] == gender_label].copy()
        del data["Cilovy_List"]
        data = data.fillna("")

        if not data.empty:
            try:
                try:
                    ws = spreadsheet.worksheet(sheet_name)
                except:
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
    except:
        log(f"❌ Tabulka '{NAZEV_TABULKY}' neexistuje!")
        return

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        log("🌐 Otevírám stránku...")
        page.goto("https://online.atletika.cz/kalendar/rozsirene-hledani/")
        wait_for_page_ready(page, timeout=10000)

        for prefix, search_text in DISCIPLINY.items():
            process_discipline(page, spreadsheet, prefix, search_text)

        browser.close()

    log("🏁 VŠECHNO HOTOVO.")

if __name__ == "__main__":
    run()
