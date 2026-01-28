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
ROCNIKY_HLEDANI = ["09", "10"] 

# Seznam disciplín (včetně Trojskoku pro Dorost)
DISCIPLINY = {
    "60m": "60 m",
    "200m": "200 m",
    "400m": "400 m",
    "800m": "800 m",
    "DÁLKA": "Dálka",
    "VÝŠKA": "Výška",
    "TROJSKOK": "Trojskok"
}

# Definice skoků pro přepínání logiky (Trojskok je technická disc.)
SKOKY = ["DÁLKA", "VÝŠKA", "TROJSKOK", "TYČ"] 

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
    Stáhne VŠECHNY dostupné stránky (max 10).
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

            # Přidáme identifikaci roku
            current_df["Zdroj_Rok"] = rok
            all_dfs.append(current_df)
            
            # Další stránka
            next_btn = page.locator("a:text-is('›')").first
            if next_btn.is_visible():
                next_btn.click()
                page.wait_for_timeout(500)
            else: break
        except: break

    if all_dfs: return pd.concat(all_dfs, ignore_index=True)
    return pd.DataFrame()

def process_discipline(page, spreadsheet, disc_prefix, disc_search_text):
    print(f"\\n🔹 ZPRACOVÁVÁM: {disc_prefix} (hledám '{disc_search_text}')...")
    
    # 1. NASTAVENÍ FILTRU
    try: page.select_option("select#type", label="Halová")
    except: pass
    page.wait_for_timeout(1000)

    found_val = None
    
    # Hledáme v roce 2026
    for opt in page.locator("select#discipline option").all():
        txt = opt.text_content().strip()
        if disc_search_text.lower() in txt.lower() and "př" not in txt.lower() and "chůze" not in txt.lower():
             found_val = opt.get_attribute("value"); break
    
    if found_val:
        page.select_option("select#discipline", value=found_val)
    else:
        # Fallback 2025
        print(f"   ⚠️ '{disc_search_text}' v 2026 nenalezena. Zkouším 2025...")
        page.select_option("select#season", label="2025")
        page.wait_for_timeout(1500)
        page.select_option("select#season", label="2026")
        page.wait_for_timeout(1000)
        
        for opt in page.locator("select#discipline option").all():
            txt = opt.text_content().strip()
            if disc_search_text.lower() in txt.lower() and "př" not in txt.lower() and "chůze" not in txt.lower():
                found_val = opt.get_attribute("value"); break
        if found_val: page.select_option("select#discipline", value=found_val)

    if not found_val:
        print(f"❌ Chyba: Disciplína '{disc_search_text}' nenalezena.")
        return

    # 🔥 PODMÍNĚNÉ ŘAZENÍ DLE VÝKONU 🔥
    target_order = "Ano" # Default pro běhy
    if disc_prefix in SKOKY:
        target_order = "Ne" # Pro skoky CHCEME chronologicky (Ne)
        
    try:
        if page.locator("select#order").count() > 0:
             page.select_option("select#order", label=target_order)
             print(f"   👉 Nastaveno řazení: {target_order}")
        else:
             print("   ⚠️ Warning: Select pro řazení nenalezen.")
    except: print("   ⚠️ Chyba při nastavování řazení.")

    raw_data = []

    # --- 2. CYKLUS PŘES ROČNÍKY ---
    for rocnik in ROCNIKY_HLEDANI:
        # A) 2026 (Stahujeme VŠE)
        page.select_option("select#season", label="2026")
        page.wait_for_timeout(500)
        page.fill("input#year", rocnik)
        page.click("input[type='submit']")
        page.wait_for_timeout(1000)
        
        df_26 = download_all_available_pages(page, 2026)
        if not df_26.empty: raw_data.append(df_26)

        # B) 2025 (Stahujeme VŠE, filtrujeme později)
        page.select_option("select#season", label="2025")
        page.wait_for_timeout(1000)
        page.fill("input#year", rocnik)
        page.click("input[type='submit']")
        page.wait_for_timeout(800)

        df_25 = download_all_available_pages(page, 2025)
        if not df_25.empty: raw_data.append(df_25)

    # --- 3. ZPRACOVÁNÍ A FILTRACE ---
    if not raw_data:
        print(f"   ⚠️ Žádná data pro {disc_prefix}.")
        return

    full_df = pd.concat(raw_data, ignore_index=True)
    full_df["Datum_Obj"] = full_df["Datum"].apply(parse_czech_date)

    # 🔥 HLAVNÍ FILTR PRO MČR (Prosinec 25 + Rok 26) 🔥
    def is_mcr_valid(d):
        if d is None: return False
        if d.year == 2025 and d.month == 12: return True
        if d.year == 2026: return True
        return False

    original_count = len(full_df)
    full_df = full_df[full_df["Datum_Obj"].apply(is_mcr_valid)].copy()
    
    if original_count > len(full_df):
        print(f"   ✂️ Odstraněno {original_count - len(full_df)} starých záznamů.")

    # Formátování ročníku
    rocnik_col = "Roč." if "Roč." in full_df.columns else "Ročník"
    if rocnik_col in full_df.columns:
         full_df[rocnik_col] = full_df[rocnik_col].astype(str).apply(
             lambda x: x.strip().zfill(2)[-2:] if x.strip() else ""
         )

    full_df["Cilovy_List"] = full_df.apply(determine_category, axis=1)
    
    # 🔥 FINÁLNÍ ŘAZENÍ V PANDAS 🔥
    if "Výkon" in full_df.columns:
        full_df["Sort"] = full_df["Výkon"].apply(clean_time)
        
        if disc_prefix in SKOKY:
            # Skoky: Nejlepší výkon první (Descending)
            full_df = full_df.sort_values(by="Sort", ascending=False)
        else:
            # Běhy: Nejnižší čas první (Ascending)
            full_df = full_df.sort_values(by="Sort", ascending=True)
            
        del full_df["Sort"]
    
    for c in ["Datum_Obj", "Zdroj_Rok"]: 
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
                
                ws.update_acell("J1", f"Aktualizace: {datetime.now().strftime('%H:%M:%S')}")
                print(f"   ✅ Uloženo: {sheet_name} ({len(data)} řádků)")
            except Exception as e: print(f"   ❌ Chyba zápisu {sheet_name}: {e}")
        else:
            print(f"   ⚠️ {sheet_name}: Prázdné.")

def run():
    print(f"🚀 START: Import DOROST (Běhy=Ano, Skoky=Ne)")

    creds_json = os.environ.get("GOOGLE_CREDENTIALS")
    if not creds_json:
         if os.path.exists("credentials.json"):
             with open("credentials.json") as f: creds_json = f.read()
         else: raise ValueError("Chybí klíč!")
             
    creds = ServiceAccountCredentials.from_json_keyfile_dict(json.loads(creds_json), ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"])
    client = gspread.authorize(creds)
    
    try: spreadsheet = client.open(NAZEV_TABULKY)
    except: print(f"❌ Tabulka '{NAZEV_TABULKY}' neexistuje!"); return

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.goto("https://online.atletika.cz/kalendar/rozsirene-hledani/")
        page.wait_for_timeout(3000)
        
        for prefix, search_text in DISCIPLINY.items():
            process_discipline(page, spreadsheet, prefix, search_text)
            
        browser.close()

    print("\\n🏁 VŠECHNO HOTOVO.")

if __name__ == "__main__":
    run()
