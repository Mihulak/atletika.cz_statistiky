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
ROCNIKY_HLEDANI = ["07", "08"]  # <--- ZMĚNA NA JUNIORY (2007, 2008)

DISCIPLINY = {
    "60m": "60 m",
    "200m": "200 m",
    "400m": "400 m",
    "800m": "800 m",
    "DÁLKA": "Dálka",
    "VÝŠKA": "Výška",
    "TROJSKOK": "Trojskok"
}

def parse_czech_date(date_str):
    try: return datetime.strptime(str(date_str).strip(), "%d.%m.%Y")
    except: return None

def clean_time(t):
    try: return float(str(t).replace('=', '').replace(',', '.').strip())
    except: return 999.0

def determine_category(row):
    """
    LOGIKA PRO JUNIORY:
    Stále používá REGEX pro bezpečné rozlišení pohlaví.
    Vrací "JUNIOŘI" nebo "JUNIORKY".
    """
    disc_text = str(row.get("Disciplína", "")).upper().strip()
    
    # 1. Hledání dlouhých názvů (bezpečná slova)
    if "DOROSTENKY" in disc_text or "JUNIORKY" in disc_text or "ŽENY" in disc_text or "ŽKY" in disc_text:
        return "JUNIORKY"
    if "DOROSTENCI" in disc_text or "JUNIOŘI" in disc_text or "MUŽI" in disc_text or "ŽCI" in disc_text:
        return "JUNIOŘI"

    # 2. PŘÍSNÁ LOGIKA ZKRATEK (REGEX)
    
    # --- KATEGORIE PRO HOLKY ---
    # Pokud najdeme znaky ženské kategorie, je to Juniorka (protože ročník je 07/08)
    female_regex = r"/(Ž|JKY|DKY|ŽKY|ŽKM|U23Z|ELED)(/|$)"
    if re.search(female_regex, disc_text):
        return "JUNIORKY"

    # --- KATEGORIE PRO KLUKY ---
    # Pokud najdeme znaky mužské kategorie (včetně M, J), je to Junior (protože ročník je 07/08)
    male_regex = r"/(M|J|DCI|ŽCI|ŽCM|U23M|ELEH)(/|$)"
    if re.search(male_regex, disc_text):
        return "JUNIOŘI"
    
    # Speciální případ závorek
    if "(Ž)" in disc_text: return "JUNIORKY"
    if "(M)" in disc_text: return "JUNIOŘI"

    # 3. Default (safety net)
    return "JUNIORKY"

def download_pages(page, rok, only_december=False):
    all_dfs = []
    
    while True:
        try:
            content = page.content()
            tables = pd.read_html(io.StringIO(content))
            current_df = None
            for t in tables:
                if "Výkon" in t.columns and "Datum" in t.columns:
                    current_df = t; break
            
            if current_df is None or current_df.empty: break 

            current_df["Datum_Obj"] = current_df["Datum"].apply(parse_czech_date)
            
            if only_december:
                df_prosinec = current_df[current_df["Datum_Obj"].apply(lambda d: d is not None and d.month == 12)].copy()
                if current_df["Datum_Obj"].apply(lambda d: d is not None and d.month < 12).any():
                    if not df_prosinec.empty:
                        df_prosinec["Zdroj_Rok"] = rok 
                        all_dfs.append(df_prosinec)
                    break 
                current_df = df_prosinec

            if not current_df.empty:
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
    print(f"\n🔹 ZPRACOVÁVÁM: {disc_prefix} (hledám '{disc_search_text}')...")
    
    # 1. NASTAVENÍ FILTRU
    try: page.select_option("select#type", label="Halová")
    except: pass
    page.wait_for_timeout(1000)

    # 2. VÝBĚR DISCIPLÍNY
    found_val = None
    for opt in page.locator("select#discipline option").all():
        txt = opt.text_content().strip()
        if disc_search_text.lower() in txt.lower() and "př" not in txt.lower() and "chůze" not in txt.lower():
             found_val = opt.get_attribute("value"); break
    
    if found_val:
        page.select_option("select#discipline", value=found_val)
    else:
        # Fallback
        page.select_option("select#season", label="2025")
        page.wait_for_timeout(1500)
        for opt in page.locator("select#discipline option").all():
            txt = opt.text_content().strip()
            if disc_search_text.lower() in txt.lower() and "př" not in txt.lower() and "chůze" not in txt.lower():
                found_val = opt.get_attribute("value"); break
        if found_val: page.select_option("select#discipline", value=found_val)
        page.select_option("select#season", label="2026")
        page.wait_for_timeout(1500)

    if not found_val:
        print(f"❌ Chyba: Disciplína '{disc_search_text}' nenalezena.")
        return

    raw_data = []

    # 3. STAHUJEME DATA
    for rocnik in ROCNIKY_HLEDANI:
        # A) 2026
        page.select_option("select#season", label="2026")
        page.wait_for_timeout(500)
        page.fill("input#year", rocnik)
        page.click("input[type='submit']")
        page.wait_for_timeout(800)
        
        df_26 = download_pages(page, 2026, only_december=False)
        if not df_26.empty: raw_data.append(df_26)

        # B) 2025
        page.select_option("select#season", label="2025")
        page.wait_for_timeout(1000)
        page.fill("input#year", rocnik)
        page.click("input[type='submit']")
        page.wait_for_timeout(800)

        df_25 = download_pages(page, 2025, only_december=True)
        if not df_25.empty: raw_data.append(df_25)

    # --- 3. ZPRACOVÁNÍ A ULOŽENÍ ---
    if not raw_data:
        print(f"   ⚠️ Žádná data pro {disc_prefix}.")
        return

    full_df = pd.concat(raw_data, ignore_index=True)

    # Formátování ročníku (Pokud existuje sloupec Roč./Ročník)
    rocnik_col = "Roč." if "Roč." in full_df.columns else "Ročník"
    if rocnik_col in full_df.columns:
         full_df[rocnik_col] = full_df[rocnik_col].astype(str).apply(
             lambda x: x.strip().zfill(2)[-2:] if x.strip() else ""
         )

    full_df["Cilovy_List"] = full_df.apply(determine_category, axis=1) # Funkce se jmenuje determine_category
    
    # Řazení
    if "Výkon" in full_df.columns:
        full_df["Sort"] = full_df["Výkon"].apply(clean_time)
        # Junioři mají TROJSKOK
        if disc_prefix in ["DÁLKA", "VÝŠKA", "KOULE", "TROJSKOK"]:
            full_df = full_df.sort_values(by="Sort", ascending=False)
        else:
            full_df = full_df.sort_values(by="Sort", ascending=True)
        del full_df["Sort"]
    
    for c in ["Datum_Obj", "Zdroj_Rok"]: 
        if c in full_df.columns: del full_df[c]

    # Uložení - KATEGORIE PRO JUNIORY
    for gender_label in ["JUNIOŘI", "JUNIORKY"]:
        sheet_name = f"{disc_prefix}_{gender_label}"
        data = full_df[full_df["Cilovy_List"] == gender_label].copy()
        
        if "Cilovy_List" in data.columns: del data["Cilovy_List"]
        data = data.fillna("")
        
        if not data.empty:
            try:
                try: ws = spreadsheet.worksheet(sheet_name)
                except: ws = spreadsheet.add_worksheet(title=sheet_name, rows=1000, cols=20)
                
                ws.clear()
                # 1. ZÁPIS HLAVNÍCH DAT
                ws.update(range_name="A1", values=[data.columns.tolist()] + data.values.tolist())
                
                # --- 2. ZÁPIS ČASU ---
                ws.update_acell("K1", "=NOW()")
                # time.sleep(1) # Pro jistotu
                cached_time = ws.acell("K1").value
                ws.update_acell("J1", f"Aktualizace: {cached_time}")
                ws.update_acell("K1", "") # Úklid

                print(f"   ✅ Uloženo: {sheet_name} ({len(data)} řádků) | Čas: {cached_time}")
            except Exception as e: print(f"   ❌ Chyba zápisu {sheet_name}: {e}")
        else:
            print(f"   ⚠️ {sheet_name}: Prázdné.")

def run():
    print(f"🚀 START: Import JUNIORS (07/08) - Regex Fix + Trojskok")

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

    print("\n🏁 VŠECHNO HOTOVO.")

if __name__ == "__main__":
    run()
