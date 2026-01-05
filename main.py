import os
import json
import time
import io
import pandas as pd
from datetime import datetime
from playwright.sync_api import sync_playwright
import gspread
from oauth2client.service_account import ServiceAccountCredentials

# --- KONFIGURACE ---
NAZEV_TABULKY = "IMPORT - Atletika.cz - 60m - 2011_a_mladší"
DISCIPLINA_NAZEV = "60 m" 
ROCNIKY_HLEDANI = ["11", "12", "13", "14"] 

def parse_czech_date(date_str):
    try:
        return datetime.strptime(str(date_str).strip(), "%d.%m.%Y")
    except:
        return None

def clean_time(t):
    try:
        # Odstraníme = a , nahradíme .
        t = str(t).replace('=', '').replace(',', '.').strip()
        return float(t)
    except:
        return 999.0

def determine_gender(row):
    """
    Rozhodne, zda je to KLUK (ŽÁCI) nebo HOLKA (ŽÁKYNĚ).
    Vychází ze seznamu všech kategorií na Atletika.cz.
    """
    disc_text = str(row.get("Disciplína", "")).upper()
    
    # 1. Seznam pro KLUKY 
    MALE_KEYWORDS = [
        "/M/", "/MUŽI", "MUŽI", "MUŽI 20-22 LET",
        "/J/", "/JUNIOŘI", "JUNIOŘI",
        "/DCI/", "/DOROSTENCI", "DOROSTENCI",
        "/ŽCI/", "/ŽÁCI", "ŽÁCI",
        "/MŽCI/", "/ML. ŽÁCI", "ML. ŽÁCI",
        "/VETERÁNI", "VETERÁNI", "U23M"
    ]
    
    # 2. Seznam pro HOLKY
    FEMALE_KEYWORDS = [
        "/Ž/", "/ŽENY", "ŽENY", "ŽENY 20-22 LET",
        "/JKY/", "/JUNIORKY", "JUNIORKY",
        "/DKY/", "/DOROSTENKY", "DOROSTENKY",
        "/ŽKY/", "/ŽÁKYNĚ", "ŽÁKYNĚ",
        "/MŽKY/", "/ML. ŽÁKYNĚ", "ML. ŽÁKYNĚ",
        "/VETERÁNKY", "VETERÁNKY", "U23Z"
    ]
    
    # KONTROLA
    for kw in MALE_KEYWORDS:
        if kw in disc_text:
            return "ŽÁCI"
            
    for kw in FEMALE_KEYWORDS:
        if kw in disc_text:
            return "ŽÁKYNĚ"
            
    # Default
    return "ŽÁKYNĚ"

def get_data_pagination(page, disciplina, rocnik, rok, only_december=False):
    print(f"   ⬇️ {rok} | Ročník {rocnik} (Kategorie: VŠE)...")
    
    try:
        page.goto("https://online.atletika.cz/kalendar/rozsirene-hledani/")
        
        # --- 1. Filtry s PAUZAMI (aby se stihl načíst rok 2026) ---
        
        # A) Sezóna
        page.select_option("select#season", label=str(rok))
        page.wait_for_timeout(2000) # <--- DŮLEŽITÉ: Čekáme na načtení dat k roku

        # B) Typ (Halová)
        try: 
            page.select_option("select#type", label="Halová")
            page.wait_for_timeout(1000) # <--- Pauza pro jistotu
        except: pass

        # C) Kategorie (Vše)
        page.select_option("select#category", label="Vše") 
        page.wait_for_timeout(2000) # <--- DŮLEŽITÉ: Čekáme, až se načte seznam disciplín
        
        # D) Disciplína
        options = page.locator("select#discipline option").all()
        found_val = None
        for opt in options:
            txt = opt.text_content().strip()
            if disciplina.lower() in txt.lower() and "př" not in txt.lower():
                found_val = opt.get_attribute("value")
                break
        
        if found_val:
            page.select_option("select#discipline", value=found_val)
        else:
            print(f"      ⚠️ Disciplína nenalezena (ani po čekání).")
            return pd.DataFrame()
        
        # E) Ročník
        page.fill("input#year", rocnik)

        # F) Řazení (Ne)
        try: page.select_option("select#order", label="Ne")
        except: pass

        # Odeslat
        page.click("input[type='submit']")
        page.wait_for_timeout(1500)

    except Exception as e:
        print(f"      Chyba filtru: {e}")
        return pd.DataFrame()

    # Stránkování
    all_dfs = []
    page_num = 1
    
    while True:
        try:
            content = page.content()
            tables = pd.read_html(io.StringIO(content))
            
            current_df = None
            for t in tables:
                if "Výkon" in t.columns and "Datum" in t.columns:
                    current_df = t
                    break
            
            if current_df is None or current_df.empty:
                break 

            current_df["Datum_Obj"] = current_df["Datum"].apply(parse_czech_date)
            
            # FILTR PROSINEC
            if only_december:
                df_prosinec = current_df[current_df["Datum_Obj"].apply(lambda d: d is not None and d.month == 12)].copy()
                
                # Stopka, pokud narazíme na starší měsíc
                contains_older = current_df["Datum_Obj"].apply(lambda d: d is not None and d.month < 12).any()
                
                if contains_older:
                    if not df_prosinec.empty:
                        df_prosinec["Zdroj_Rok"] = rok
                        all_dfs.append(df_prosinec)
                    print(f"      🛑 Stop (listopad) na str. {page_num}.")
                    break 
                
                current_df = df_prosinec

            if not current_df.empty:
                current_df["Zdroj_Rok"] = rok
                all_dfs.append(current_df)
            
            # Další stránka
            next_button = page.locator("a:text-is('›')").first
            if next_button.is_visible():
                next_button.click()
                page.wait_for_timeout(1000)
                page_num += 1
            else:
                break

        except Exception as e:
            print(f"      Chyba stránkování: {e}")
            break

    if all_dfs:
        return pd.concat(all_dfs, ignore_index=True)
    return pd.DataFrame()

def run():
    print(f"🚀 START: Import {DISCIPLINA_NAZEV} (2011-2014) - Full Mode (2026 Fix)")

    creds_json = os.environ.get("GOOGLE_CREDENTIALS")
    if not creds_json:
         if os.path.exists("credentials.json"):
             with open("credentials.json") as f: creds_json = f.read()
         else: raise ValueError("Chybí klíč!")
             
    creds = ServiceAccountCredentials.from_json_keyfile_dict(json.loads(creds_json), ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"])
    client = gspread.authorize(creds)
    
    try:
        spreadsheet = client.open(NAZEV_TABULKY)
    except:
        print(f"❌ Tabulka '{NAZEV_TABULKY}' neexistuje!"); return

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        # 1. STAHUJEME VŠE
        raw_data = []

        print("\n--- 2026 (Komplet) ---")
        for rocnik in ROCNIKY_HLEDANI:
            df = get_data_pagination(page, DISCIPLINA_NAZEV, rocnik, 2026, only_december=False)
            if not df.empty: raw_data.append(df)
        
        print("\n--- 2025 (Prosinec) ---")
        for rocnik in ROCNIKY_HLEDANI:
            df = get_data_pagination(page, DISCIPLINA_NAZEV, rocnik, 2025, only_december=True)
            if not df.empty: raw_data.append(df)
        
        browser.close()

        # 2. ZPRACOVÁNÍ
        if not raw_data:
            print("⚠️ Žádná data stažena.")
            return

        full_df = pd.concat(raw_data, ignore_index=True)
        print(f"\n∑ Celkem staženo: {len(full_df)} řádků. Jdu třídit...")

        # Třídění podle pohlaví
        full_df["Cilovy_List"] = full_df.apply(determine_gender, axis=1)

        # Seřadit podle času
        if "Výkon" in full_df.columns:
            full_df["Sort"] = full_df["Výkon"].apply(clean_time)
            full_df = full_df.sort_values(by="Sort", ascending=True)
            del full_df["Sort"]

        # Mazání sloupců
        cols_to_drop = ["Datum_Obj", "Zdroj_Rok"]
        for c in cols_to_drop:
            if c in full_df.columns: del full_df[c]

        # 3. NAHRÁNÍ DO GOOGLE SHEETS
        for list_name in ["ŽÁCI", "ŽÁKYNĚ"]:
            sheet_data = full_df[full_df["Cilovy_List"] == list_name].copy()
            del sheet_data["Cilovy_List"] 

            # DŮLEŽITÉ: Fix NaN
            sheet_data = sheet_data.fillna("")

            if not sheet_data.empty:
                try:
                    sheet = spreadsheet.worksheet(list_name)
                    sheet.clear()
                    sheet.update(range_name="A1", values=[sheet_data.columns.tolist()] + sheet_data.values.tolist())
                    print(f"   ✅ {list_name}: Uloženo {len(sheet_data)} řádků.")
                except Exception as e:
                    print(f"   ❌ Chyba zápisu '{list_name}': {e}")
            else:
                print(f"   ⚠️ {list_name}: Žádná data.")

    print("\n🏁 Hotovo.")

if __name__ == "__main__":
    run()
