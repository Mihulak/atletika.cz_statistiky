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
ROCNIKY_HLEDANI = ["11", "12", "13", "14"] 

# Seznam disciplín
DISCIPLINY = {
    "60m": "60 m",
    "150m": "150 m",
    "300m": "300 m",
    "800m": "800 m",
    "DÁLKA": "Dálka",
    "VÝŠKA": "Výška"
}

# Rozdělení na typy pro rozdílné zpracování
BĚHY = ["60m", "150m", "300m", "800m"]
SKOKY = ["DÁLKA", "VÝŠKA"]

# Seznam kategorií pro detailní "vyzobávání" skoků (aby se obešel limit 10 stránek)
KATEGORIE_LIST = [
    "Muži", "Muži 20-22 let", "Junioři", "Dorostenci", "Žáci", "Ml. žáci", "Veteráni",
    "Ženy", "Ženy 20-22 let", "Juniorky", "Dorostenky", "Žákyně", "Ml. žákyně", "Veteránky"
]

def parse_czech_date(date_str):
    try: return datetime.strptime(str(date_str).strip(), "%d.%m.%Y")
    except: return None

def clean_time(t):
    try: return float(str(t).replace('=', '').replace(',', '.').strip())
    except: return 0.0

def determine_gender(row):
    disc_text = str(row.get("Disciplína", "")).upper().strip()
    
    # Priority check podle názvu disciplíny (často obsahuje kategorii)
    if "DOROSTENKY" in disc_text or "JUNIORKY" in disc_text or "ŽENY" in disc_text or "ŽKY" in disc_text:
        return "ŽÁKYNĚ"
    if "DOROSTENCI" in disc_text or "JUNIOŘI" in disc_text or "MUŽI" in disc_text or "ŽCI" in disc_text:
        return "ŽÁCI"

    female_regex = r"/(Ž|JKY|DKY|ŽKY|ŽKM|U23Z|ELED)(/|$)"
    if re.search(female_regex, disc_text): return "ŽÁKYNĚ"

    male_regex = r"/(M|J|DCI|ŽCI|ŽCM|U23M|ELEH)(/|$)"
    if re.search(male_regex, disc_text): return "ŽÁCI"
    
    if "(Ž)" in disc_text: return "ŽÁKYNĚ"
    if "(M)" in disc_text: return "ŽÁCI"

    return "ŽÁKYNĚ" # Default fallback

def download_all_available_pages(page, rok):
    """ Stáhne max 10 stránek výsledků. """
    all_dfs = []
    
    while True:
        try:
            content = page.content()
            # Pokud stránka neobsahuje tabulku, read_html vyhodí chybu
            try: tables = pd.read_html(io.StringIO(content))
            except ValueError: break # No tables found

            current_df = None
            for t in tables:
                if "Výkon" in t.columns and "Datum" in t.columns:
                    current_df = t; break
            
            if current_df is None or current_df.empty: 
                break 

            current_df["Zdroj_Rok"] = rok
            all_dfs.append(current_df)
            
            # Navigace na další stránku
            next_btn = page.locator("a:text-is('›')").first
            if next_btn.is_visible():
                next_btn.click()
                page.wait_for_timeout(500)
            else: 
                break 
        except Exception: 
            break

    if all_dfs: return pd.concat(all_dfs, ignore_index=True)
    return pd.DataFrame()

def process_runs(page, disc_prefix, disc_search_text):
    """
    Zpracování BĚHŮ:
    - Kategorie: "Vše"
    - Řadit dle výkonu: "Ano" (tím pádem se do 10 stránek vejdou nejlepší časy)
    """
    print(f"   🏃 Zpracovávám běh: {disc_prefix} (Řazení: ANO, Kategorie: Vše)")
    
    # Nastavení řazení na ANO
    try:
        if page.locator("select#order").count() > 0:
             page.select_option("select#order", label="Ano")
    except: pass
    
    # Nastavení kategorie na VŠE (reset)
    try:
        page.select_option("select#category", label="Vše")
    except: pass
    
    raw_data = []
    
    # Procházíme ročníky (11, 12, 13, 14)
    for rocnik in ROCNIKY_HLEDANI:
        # Sezóna 2026
        page.select_option("select#season", label="2026")
        page.wait_for_timeout(300)
        page.fill("input#year", rocnik)
        page.click("input[type='submit']")
        page.wait_for_timeout(800)
        
        df_26 = download_all_available_pages(page, 2026)
        if not df_26.empty: raw_data.append(df_26)

        # Sezóna 2025
        page.select_option("select#season", label="2025")
        page.wait_for_timeout(1000)
        page.fill("input#year", rocnik)
        page.click("input[type='submit']")
        page.wait_for_timeout(800)

        df_25 = download_all_available_pages(page, 2025)
        if not df_25.empty: raw_data.append(df_25)
        
    return raw_data

def process_jumps(page, disc_prefix, disc_search_text):
    """
    Zpracování SKOKŮ:
    - Řadit dle výkonu: "Ne" (chronologicky)
    - Prochází jednotlivé KATEGORIE ("Muži", "Dorostenci"...) zvlášť
      aby se obešel limit 10 stránek.
    """
    print(f"   🦘 Zpracovávám skok: {disc_prefix} (Řazení: NE, Iterace přes kategorie)")

    # Nastavení řazení na NE
    try:
        if page.locator("select#order").count() > 0:
             page.select_option("select#order", label="Ne")
    except: pass
    
    raw_data = []

    # Dvojitý cyklus: Ročník -> Kategorie
    for rocnik in ROCNIKY_HLEDANI:
        for kat in KATEGORIE_LIST:
            # Nastavíme kategorii
            try:
                page.select_option("select#category", label=kat)
            except: 
                # Pokud kategorie v menu není, přeskočíme
                continue
            
            # --- Sezóna 2026 ---
            page.select_option("select#season", label="2026")
            page.wait_for_timeout(300)
            page.fill("input#year", rocnik)
            page.click("input[type='submit']")
            page.wait_for_timeout(600) # Kratší timeout, jedeme rychleji
            
            df_26 = download_all_available_pages(page, 2026)
            if not df_26.empty: raw_data.append(df_26)

            # --- Sezóna 2025 ---
            page.select_option("select#season", label="2025")
            page.wait_for_timeout(800)
            page.fill("input#year", rocnik)
            page.click("input[type='submit']")
            page.wait_for_timeout(600)

            df_25 = download_all_available_pages(page, 2025)
            if not df_25.empty: raw_data.append(df_25)

    return raw_data

def process_discipline(page, spreadsheet, disc_prefix, disc_search_text):
    print(f"\\n🔹 HLAVNÍ LOOP: {disc_prefix} (hledám '{disc_search_text}')...")
    
    # 1. Společné nastavení (Hala + Výběr disciplíny)
    try: page.select_option("select#type", label="Halová")
    except: pass
    page.wait_for_timeout(1000)

    # Najít a vybrat disciplínu
    found_val = None
    for opt in page.locator("select#discipline option").all():
        txt = opt.text_content().strip()
        if disc_search_text.lower() in txt.lower() and "př" not in txt.lower() and "chůze" not in txt.lower():
             found_val = opt.get_attribute("value"); break
    
    if found_val:
        page.select_option("select#discipline", value=found_val)
    else:
        print(f"❌ Chyba: Disciplína '{disc_search_text}' nenalezena.")
        return

    page.wait_for_timeout(1000)

    # 2. Rozvětvení logiky BĚHY vs SKOKY
    if disc_prefix in SKOKY:
        raw_data = process_jumps(page, disc_prefix, disc_search_text)
    else:
        raw_data = process_runs(page, disc_prefix, disc_search_text)

    # --- 3. SPOLEČNÉ ZPRACOVÁNÍ DAT (Filtr + Save) ---
    if not raw_data:
        print(f"   ⚠️ Žádná data pro {disc_prefix}.")
        return

    full_df = pd.concat(raw_data, ignore_index=True)
    full_df["Datum_Obj"] = full_df["Datum"].apply(parse_czech_date)

    # Filtr: Prosinec 2025 a celý rok 2026
    def is_mcr_valid(d):
        if d is None: return False
        if d.year == 2025 and d.month == 12: return True
        if d.year == 2026: return True
        return False

    full_df = full_df[full_df["Datum_Obj"].apply(is_mcr_valid)].copy()
    
    # Rozdělení na ŽÁCI / ŽÁKYNĚ
    full_df["Cilovy_List"] = full_df.apply(determine_gender, axis=1)
    
    # 🔥 FINÁLNÍ TŘÍDĚNÍ V PANDAS 🔥
    if "Výkon" in full_df.columns:
        full_df["Sort"] = full_df["Výkon"].apply(clean_time)
        
        if disc_prefix in SKOKY:
            # Skoky: Největší výkon první (Descending)
            full_df = full_df.sort_values(by="Sort", ascending=False)
        else:
            # Běhy: Nejnižší čas první (Ascending)
            # (Web už to sice seřadil, ale concat to mohl rozházet, pojistka)
            full_df = full_df.sort_values(by="Sort", ascending=True)
            
        del full_df["Sort"]
    
    # Úklid
    for c in ["Datum_Obj", "Zdroj_Rok"]: 
        if c in full_df.columns: del full_df[c]

    # Uložení do Google Sheets
    for gender_label in ["ŽÁCI", "ŽÁKYNĚ"]:
        sheet_name = f"{disc_prefix}_{gender_label}"
        data = full_df[full_df["Cilovy_List"] == gender_label].copy()
        del data["Cilovy_List"]
        data = data.fillna("")
        
        if not data.empty:
            try:
                try: ws = spreadsheet.worksheet(sheet_name)
                except: ws = spreadsheet.add_worksheet(title=sheet_name, rows=2000, cols=20)
                
                ws.clear()
                ws.update(range_name="A1", values=[data.columns.tolist()] + data.values.tolist())
                ws.update_acell("J1", f"Aktualizace: {datetime.now().strftime('%H:%M:%S')}")

                print(f"   ✅ Uloženo: {sheet_name} ({len(data)} řádků)")
            except Exception as e: print(f"   ❌ Chyba zápisu {sheet_name}: {e}")
        else:
            print(f"   ⚠️ {sheet_name}: Prázdné po filtraci.")

def run():
    print(f"🚀 START: Import Atletika.cz (Běhy=Top10/Ano, Skoky=FullScan/Ne)")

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
