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

# --- KONFIGURACE PRO DOROST ---
NAZEV_TABULKY = "IMPORT - Atletika.cz"
ROCNIKY_HLEDANI = ["08", "09"]  # Dorost pro rok 2026 jsou ročníky 2009 a 2010? NEBO 09/10?
# POZOR: V zadání jsi měl "09", "10".
# Pro sezónu 2026 (hala):
# Dorostenci/ky = narození 2009 a 2010.
# (V roce 2026 jim bude 16 a 17 let).
# Pokud chceš i starší (např. 08 už jsou junioři?), nechám 09 a 10.
ROCNIKY_HLEDANI = ["09", "10"]

# Seznam disciplín (včetně Trojskoku pro Dorost)
DISCIPLINY = {
    "60m": "60 m",
    "200m": "200 m",
    "400m": "400 m",
    "800m": "800 m",
    "DÁLKA": "Dálka",
    "VÝŠKA": "Výška",
    "TROJSKOK": "Trojskok",
    "TYČ": "Tyč"
}

# Definice skoků (proklikáváme kategorie, řazení NE)
SKOKY = ["DÁLKA", "VÝŠKA", "TROJSKOK", "TYČ"]

# Kategorie pro proklikávání (jen skoky) - stejný seznam, web to má fixní
KATEGORIE_CHLAPCI = [
    "Muži", "Muži 20-22 let", "Junioři", "Dorostenci", "Žáci", "Ml. žáci", "Veteráni"
]
KATEGORIE_DIVKY = [
    "Ženy", "Ženy 20-22 let", "Juniorky", "Dorostenky", "Žákyně", "Ml. žákyně", "Veteránky"
]

def parse_czech_date(date_str):
    try: return datetime.strptime(str(date_str).strip(), "%d.%m.%Y")
    except: return None

def clean_time(t):
    try: return float(str(t).replace('=', '').replace(',', '.').strip())
    except: return 0.0

def determine_category(row):
    """
    Rozděluje na DOROSTENCI / DOROSTENKY.
    """
    disc_text = str(row.get("Disciplína", "")).upper().strip()

    # 1. Hledání celých slov
    if "DOROSTENKY" in disc_text or "JUNIORKY" in disc_text or "ŽENY" in disc_text or "ŽKY" in disc_text:
        return "DOROSTENKY"
    if "DOROSTENCI" in disc_text or "JUNIOŘI" in disc_text or "MUŽI" in disc_text or "ŽCI" in disc_text:
        return "DOROSTENCI"

    # 2. Regex pro zkratky
    female_regex = r"/(Ž|JKY|DKY|ŽKY|ŽKM|U23Z|ELED)(/|$)"
    if re.search(female_regex, disc_text): return "DOROSTENKY"

    male_regex = r"/(M|J|DCI|ŽCI|ŽCM|U23M|ELEH)(/|$)"
    if re.search(male_regex, disc_text): return "DOROSTENCI"

    # Speciální případy
    if "(Ž)" in disc_text: return "DOROSTENKY"
    if "(M)" in disc_text: return "DOROSTENCI"

    return "DOROSTENKY" # Default

def download_all_available_pages(page, rok):
    """
    Stáhne VŠECHNY dostupné stránky (max 10, co web dovolí).
    """
    all_dfs = []

    while True:
        try:
            content = page.content()
            try: tables = pd.read_html(io.StringIO(content))
            except: break

            current_df = None
            for t in tables:
                if "Výkon" in t.columns and "Datum" in t.columns:
                    current_df = t; break

            if current_df is None or current_df.empty: break

            current_df["Zdroj_Rok"] = rok
            all_dfs.append(current_df)

            next_btn = page.locator("a:text-is('›')").first
            if next_btn.is_visible():
                next_btn.click()
                page.wait_for_timeout(500)
            else: break
        except: break

    if all_dfs: return pd.concat(all_dfs, ignore_index=True)
    return pd.DataFrame()

def process_discipline(page, spreadsheet, disc_prefix, disc_search_text):
    print(f"\n🔹 ZPRACOVÁVÁM: {disc_prefix} (hledám '{disc_search_text}')...", flush=True)

    # 1. NASTAVENÍ FILTRU
    try: page.select_option("select#type", label="Halová")
    except: pass
    page.wait_for_timeout(1000)

    page.wait_for_selector("select#discipline", state="attached", timeout=15000)
    page.wait_for_function("document.querySelector('select#discipline').options.length > 50", timeout=15000)
    print(f"   🔍 Načteno options: {len(page.locator('select#discipline option').all())}")

    found_val = None

    # Hledání disciplíny
    for opt in page.locator("select#discipline option").all():
        txt = opt.text_content().strip()
        if disc_search_text.lower() in txt.lower() and "př" not in txt.lower() and "chůze" not in txt.lower():
             found_val = opt.get_attribute("value"); break

    if found_val:
        page.select_option("select#discipline", value=found_val)
    else:
        # Fallback - refresh sezóny
        print(f"   ⚠️ '{disc_search_text}' nenalezena napoprvé. Zkouším refresh sezóny...", flush=True)
        page.select_option("select#season", label="2025")
        page.wait_for_timeout(1000)
        page.select_option("select#season", label="2026")
        page.wait_for_timeout(1000)

        for opt in page.locator("select#discipline option").all():
            txt = opt.text_content().strip()
            if disc_search_text.lower() in txt.lower() and "př" not in txt.lower() and "chůze" not in txt.lower():
                found_val = opt.get_attribute("value"); break
        if found_val: page.select_option("select#discipline", value=found_val)

    if not found_val:
        print(f"❌ Chyba: Disciplína '{disc_search_text}' nenalezena. Přeskakuji.", flush=True)
        return

    # 🔥 PODMÍNĚNÉ ŘAZENÍ DLE VÝKONU (select#sort) 🔥
    try:
        if disc_prefix in SKOKY:
            page.select_option("select#sort", value="0")  # Ne
            print("   👉 Nastaveno řazení: Ne", flush=True)
        else:
            page.select_option("select#sort", value="1")  # Ano
            print("   👉 Nastaveno řazení: Ano", flush=True)

        # LOG (bezpečné ověření)
        v = page.locator("select#sort").input_value()
        v_txt = "Ano" if v == "1" else ("Ne" if v == "0" else v)
        print(f"   🔎 Kontrola řazení (select#sort): value={v} ({v_txt})", flush=True)

    except Exception as e:
        print(f"   ⚠️ Chyba při nastavování řazení: {e}", flush=True)

    page.wait_for_timeout(500)

    raw_data = []

    # --- 2. CYKLUS PŘES ROČNÍKY ---
    for rocnik in ROCNIKY_HLEDANI:

        # ========== SEZÓNA 2026 ==========
        page.select_option("select#season", label="2026")
        page.wait_for_timeout(500)
        page.fill("input#year", rocnik)

        if disc_prefix in SKOKY:
            # Skoky: proklik kategorií
            for cat in (KATEGORIE_CHLAPCI + KATEGORIE_DIVKY):
                try: page.select_option("select#category", label=cat)
                except: continue

                page.click("input[type='submit']")
                page.wait_for_timeout(1000)

                df_26 = download_all_available_pages(page, 2026)
                if not df_26.empty:
                    df_26["Zdroj_Kategorie"] = cat
                    raw_data.append(df_26)
        else:
            # Běhy: jen submit
            page.click("input[type='submit']")
            page.wait_for_timeout(1000)

            df_26 = download_all_available_pages(page, 2026)
            if not df_26.empty: raw_data.append(df_26)

        # ========== SEZÓNA 2025 ==========
        page.select_option("select#season", label="2025")
        page.wait_for_timeout(1500)
        page.fill("input#year", rocnik)

        if disc_prefix in SKOKY:
            # Skoky: proklik kategorií
            for cat in (KATEGORIE_CHLAPCI + KATEGORIE_DIVKY):
                try: page.select_option("select#category", label=cat)
                except: continue

                page.click("input[type='submit']")
                page.wait_for_timeout(1000)

                df_25 = download_all_available_pages(page, 2025)
                if not df_25.empty:
                    df_25["Zdroj_Kategorie"] = cat
                    raw_data.append(df_25)
        else:
            # Běhy: jen submit
            page.click("input[type='submit']")
            page.wait_for_timeout(1000)

            df_25 = download_all_available_pages(page, 2025)
            if not df_25.empty: raw_data.append(df_25)

    # --- 3. ZPRACOVÁNÍ A FILTRACE ---
    if not raw_data:
        print(f"   ⚠️ Žádná data pro {disc_prefix}.", flush=True)
        return

    full_df = pd.concat(raw_data, ignore_index=True)
    full_df["Datum_Obj"] = full_df["Datum"].apply(parse_czech_date)

    # Filtr: Prosinec 2025 + Celý rok 2026
    def is_mcr_valid(d):
        if d is None: return False
        if d.year == 2025 and d.month == 12: return True
        if d.year == 2026: return True
        return False

    original_count = len(full_df)
    full_df = full_df[full_df["Datum_Obj"].apply(is_mcr_valid)].copy()

    if original_count > len(full_df):
        print(f"   ✂️ Vyfiltrováno {original_count - len(full_df)} starých výkonů.", flush=True)

    # Formátování ročníku
    rocnik_col = "Roč." if "Roč." in full_df.columns else "Ročník"
    if rocnik_col in full_df.columns:
         full_df[rocnik_col] = full_df[rocnik_col].astype(str).apply(
             lambda x: x.strip().zfill(2)[-2:] if x.strip() else ""
         )

    full_df["Cilovy_List"] = full_df.apply(determine_category, axis=1)

    # 🔥 FINÁLNÍ TŘÍDĚNÍ V PANDAS 🔥
    if "Výkon" in full_df.columns:
        full_df["Sort"] = full_df["Výkon"].apply(clean_time)

        if disc_prefix in SKOKY:
            # Skoky -> Největší výkon nahoře
            full_df = full_df.sort_values(by="Sort", ascending=False)
        else:
            # Běhy -> Nejnižší čas nahoře
            full_df = full_df.sort_values(by="Sort", ascending=True)

        del full_df["Sort"]

    for c in ["Datum_Obj", "Zdroj_Rok", "Zdroj_Kategorie"]:
        if c in full_df.columns: del full_df[c]

    # Uložení
    for gender_label in ["DOROSTENCI", "DOROSTENKY"]:
        sheet_name = f"{disc_prefix}_{gender_label}"
        data = full_df[full_df["Cilovy_List"] == gender_label].copy()

        if "Cilovy_List" in data.columns: del data["Cilovy_List"]
        data = data.fillna("")

        if not data.empty:
            try:
                try: ws = spreadsheet.worksheet(sheet_name)
                except: ws = spreadsheet.add_worksheet(title=sheet_name, rows=1000, cols=20)

                ws.clear()
                ws.update(range_name="A1", values=[data.columns.tolist()] + data.values.tolist())

                ws.update_acell("J1", f"Aktualizace: {datetime.now().strftime('%d.%m.%Y - %H:%M:%S')}")
                print(f"   ✅ Uloženo: {sheet_name} ({len(data)} řádků)", flush=True)
            except Exception as e: print(f"   ❌ Chyba zápisu {sheet_name}: {e}", flush=True)
        else:
            print(f"   ⚠️ {sheet_name}: Prázdné (po filtraci).", flush=True)

def run():
    print(f"🚀 START: Import DOROST (Běhy=Ano, Skoky=Ne)", flush=True)

    creds_json = os.environ.get("GOOGLE_CREDENTIALS")
    if not creds_json:
         if os.path.exists("credentials.json"):
             with open("credentials.json") as f: creds_json = f.read()
         else: raise ValueError("Chybí klíč!")

    creds = ServiceAccountCredentials.from_json_keyfile_dict(json.loads(creds_json), ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"])
    client = gspread.authorize(creds)

    try: spreadsheet = client.open(NAZEV_TABULKY)
    except: print(f"❌ Tabulka '{NAZEV_TABULKY}' neexistuje!", flush=True); return

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.goto("https://online.atletika.cz/kalendar/rozsirene-hledani/")
        page.wait_for_timeout(3000)

        for prefix, search_text in DISCIPLINY.items():
            process_discipline(page, spreadsheet, prefix, search_text)

        browser.close()

    print("\n🏁 VŠECHNO HOTOVO.", flush=True)

if __name__ == "__main__":
    run()
