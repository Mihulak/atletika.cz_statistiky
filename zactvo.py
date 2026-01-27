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

def parse_czech_date(date_str):
    try: return datetime.strptime(str(date_str).strip(), "%d.%m.%Y")
    except: return None

def clean_time(t):
    try: return float(str(t).replace('=', '').replace(',', '.').strip())
    except: return 999.0

def determine_gender(row):
    disc_text = str(row.get("Disciplína", "")).upper().strip()
    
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

    return "ŽÁKYNĚ"

def download_all_available_pages(page, rok):
    """
    Stáhne VŠECHNY dostupné stránky (max 10, co web dovolí).
    Neřeší datumy, neukončuje předčasně. Prostě "Scrape Everything".
    """
    all_dfs = []
    page_num = 1
    
    while True:
        try:
            # print(f"      ... stahuji stranu {page_num}") # Debug
            content = page.content()
            tables = pd.read_html(io.StringIO(content))
            current_df = None
            
            # Najdeme správnou tabulku
            for t in tables:
                if "Výkon" in t.columns and "Datum" in t.columns:
                    current_df = t; break
            
            # Pokud tabulka není nebo je prázdná, končíme
            if current_df is None or current_df.empty: 
                break 

            # Přidáme identifikaci roku (pro debug nebo jistotu)
            current_df["Zdroj_Rok"] = rok
            all_dfs.append(current_df)
            
            # Zkusíme kliknout na "další" (šipka doprava)
            next_btn = page.locator("a:text-is('›')").first
            if next_btn.is_visible():
                next_btn.click()
                page.wait_for_timeout(500) # Krátká pauza na načtení
                page_num += 1
            else: 
                break # Konec stránek
        except: 
            break

    if all_dfs: return pd.concat(all_dfs, ignore_index=True)
    return pd.DataFrame()

def process_discipline(page, spreadsheet, disc_prefix, disc_search_text):
    print(f"\\n🔹 ZPRACOVÁVÁM: {disc_prefix} (hledám '{disc_search_text}')...")
    
    # 1. NASTAVENÍ FILTRU
    try: page.select_option("select#type", label="Halová")
    except: pass
    page.wait_for_timeout(1000)

    found_val = None
    
    # Hledání disciplíny v 2026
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
        page.wait_for_timeout(2000)
        for opt in page.locator("select#discipline option").all():
            txt = opt.text_content().strip()
            if disc_search_text.lower() in txt.lower() and "př" not in txt.lower() and "chůze" not in txt.lower():
                found_val = opt.get_attribute("value"); break
        if found_val: page.select_option("select#discipline", value=found_val)
        page.select_option("select#season", label="2026")
        page.wait_for_timeout(2000)

    if not found_val:
        print(f"❌ Chyba: Disciplína '{disc_search_text}' nenalezena. Přeskakuji.")
        return

    # 🔥 ZAPNUTÍ ŘAZENÍ DLE VÝKONU 🔥
    try:
        if page.locator("select#order").count() > 0:
             page.select_option("select#order", label="Ano")
        else:
             page.locator("select:has(option:text-is('Ano'))").last.select_option(label="Ano")
    except: print("   ⚠️ Warning: Nepodařilo se nastavit řazení.")

    raw_data = []

    # --- 2. CYKLUS PŘES ROČNÍKY ---
    for rocnik in ROCNIKY_HLEDANI:
        # A) SEZÓNA 2026
        page.select_option("select#season", label="2026")
        page.wait_for_timeout(500)
        page.fill("input#year", rocnik)
        page.click("input[type='submit']")
        page.wait_for_timeout(1000)
        
        # Stáhneme VŠE (bez kontroly data uvnitř)
        df_26 = download_all_available_pages(page, 2026)
        if not df_26.empty: raw_data.append(df_26)

        # B) SEZÓNA 2025
        page.select_option("select#season", label="2025")
        page.wait_for_timeout(1500)
        page.fill("input#year", rocnik)
        page.click("input[type='submit']")
        page.wait_for_timeout(1000)

        # Stáhneme VŠE (bez kontroly data uvnitř)
        # Pozn: Tady stáhneme i Leden 2025, Únor 2025... vyfiltrujeme to až dole.
        df_25 = download_all_available_pages(page, 2025)
        if not df_25.empty: raw_data.append(df_25)

    # --- 3. ZPRACOVÁNÍ A FILTRACE (MČR FILTR) ---
    if not raw_data:
        print(f"   ⚠️ Žádná data pro {disc_prefix}.")
        return

    full_df = pd.concat(raw_data, ignore_index=True)
    full_df["Datum_Obj"] = full_df["Datum"].apply(parse_czech_date)

    # 🔥 HLAVNÍ FILTR PRO MČR 🔥
    # Chceme: Prosinec 2025 NEBO Rok 2026
    # (Předpokládáme, že "Sezóna 2026" v atletice zahrnuje pozdní 2025, ale pro jistotu filtrujeme striktně)
    def is_mcr_valid(d):
        if d is None: return False
        # Prosinec 2025
        if d.year == 2025 and d.month == 12: return True
        # Celý rok 2026 (resp. zatím leden, únor...)
        if d.year == 2026: return True
        return False

    original_count = len(full_df)
    full_df = full_df[full_df["Datum_Obj"].apply(is_mcr_valid)].copy()
    filtered_count = len(full_df)
    
    if original_count > filtered_count:
        print(f"   ✂️ Vyfiltrováno {original_count - filtered_count} starých výkonů (mimo Dec 25 - 26).")

    # Doplnění kategorií a řazení
    full_df["Cilovy_List"] = full_df.apply(determine_gender, axis=1)
    
    if "Výkon" in full_df.columns:
        full_df["Sort"] = full_df["Výkon"].apply(clean_time)
        if disc_prefix in ["DÁLKA", "VÝŠKA", "KOULE"]:
            full_df = full_df.sort_values(by="Sort", ascending=False)
        else:
            full_df = full_df.sort_values(by="Sort", ascending=True)
        del full_df["Sort"]
    
    # Úklid pomocných sloupců
    for c in ["Datum_Obj", "Zdroj_Rok"]: 
        if c in full_df.columns: del full_df[c]

    # Uložení (Přepsání listu - Clean Slate)
    for gender_label in ["ŽÁCI", "ŽÁKYNĚ"]:
        sheet_name = f"{disc_prefix}_{gender_label}"
        data = full_df[full_df["Cilovy_List"] == gender_label].copy()
        del data["Cilovy_List"]
        data = data.fillna("")
        
        if not data.empty:
            try:
                try: ws = spreadsheet.worksheet(sheet_name)
                except: ws = spreadsheet.add_worksheet(title=sheet_name, rows=1000, cols=20)
                
                ws.clear()
                ws.update(range_name="A1", values=[data.columns.tolist()] + data.values.tolist())
                
                # Timestamp
                ws.update_acell("K1", "=NOW()")
                cached_time = ws.acell("K1").value
                ws.update_acell("J1", f"Aktualizace: {cached_time}")
                ws.update_acell("K1", "")

                print(f"   ✅ Uloženo: {sheet_name} ({len(data)} řádků)")
            except Exception as e: print(f"   ❌ Chyba zápisu {sheet_name}: {e}")
        else:
            print(f"   ⚠️ {sheet_name}: Prázdné (po filtraci).")

def run():
    print(f"🚀 START: Hromadný Import - ŽACTVO (Top List + MČR Filter)")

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
