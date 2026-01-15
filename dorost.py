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
NAZEV_TABULKY = "IMPORT - Atletika.cz"
ROCNIKY_HLEDANI = ["09", "10"] 

DISCIPLINY = {
    "60m": "60 m",
    "200m": "200 m",
    "400m": "400 m",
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

def determine_category(row):
    disc_text = str(row.get("Disciplína", "")).upper().strip()
    
    # --- DEFINICE (včetně lomítek uprostřed i na konci) ---
    MALE_KEYWORDS = [
        "/M/", "/M", "MUŽI", "(M)",
        "/J/", "/J", "JUNIOŘI", 
        "/DCI/", "/DCI", "DOROSTENCI", "DCI",
        "/ŽCI/", "/ŽCI", "ŽCI",
        "/ŽCM/", "/ŽCM", "ŽCM",
        "/U23M/", "/U23M", "U23M",
        "/ELEH/", "/ELEH", "ELEH"
    ]
    
    FEMALE_KEYWORDS = [
        "/Ž/", "/Ž", "/ŽENY/", "/ŽENY", "ŽENY", "(Ž)",
        "/JKY/", "/JKY", "JUNIORKY",
        "/DKY/", "/DKY", "DOROSTENKY", "DKY",
        "/ŽKY/", "/ŽKY", "ŽKY",
        "/ŽKM/", "/ŽKM", "ŽKM",
        "/U23Z/", "/U23Z", "U23Z",
        "/ELED/", "/ELED", "ELED"
    ]

    for kw in MALE_KEYWORDS: 
        if kw in disc_text: return "DOROSTENCI"
        
    for kw in FEMALE_KEYWORDS: 
        if kw in disc_text: return "DOROSTENKY"

    return "DOROSTENKY"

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

    if not found_val: return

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

    # 4. ZPRACOVÁNÍ
    if not raw_data: return

    full_df = pd.concat(raw_data, ignore_index=True)
    
    # Formátování ročníku
    rocnik_col = "Roč." if "Roč." in full_df.columns else "Ročník"
    if rocnik_col in full_df.columns:
        full_df[rocnik_col] = full_df[rocnik_col].astype(str).apply(
            lambda x: x.strip().zfill(2)[-2:] if x.strip() else ""
        )

    # --- DEBUG: ANNA CEROVSKÁ ---
    if disc_prefix == "200m":
        print("   🔎 Hledám Annu Cerovskou v stažených datech...")
        anna = full_df[full_df["Jméno"].astype(str).str.contains("Cerovská", case=False, na=False)]
        if not anna.empty:
            print("   ✅ ANNA NALEZENA V RAW DATECH!")
            print(anna[["Jméno", "Disciplína", "Výkon"]].to_string())
            
            # Test kategorie přímo pro Annu
            for idx, row in anna.iterrows():
                kat = determine_category(row)
                print(f"   👉 Kategorie určená skriptem: {kat} (z textu '{row['Disciplína']}')")
        else:
            print("   ❌ ANNA NENÍ V RAW DATECH (Pandas ji nenačetl nebo Playwright nestáhl).")
    # ----------------------------

    full_df["Cilovy_List"] = full_df.apply(determine_category, axis=1)
    
    if "Výkon" in full_df.columns:
        full_df["Sort"] = full_df["Výkon"].apply(clean_time)
        if disc_prefix in ["DÁLKA", "VÝŠKA", "KOULE"]:
            full_df = full_df.sort_values(by="Sort", ascending=False)
        else:
            full_df = full_df.sort_values(by="Sort", ascending=True)
        del full_df["Sort"]
    
    for c in ["Datum_Obj", "Zdroj_Rok"]: 
        if c in full_df.columns: del full_df[c]

    # Uložení
    for gender_label in ["DOROSTENCI", "DOROSTENKY"]:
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
                print(f"   ✅ Uloženo: {sheet_name} ({len(data)} řádků)")
            except Exception as e: print(f"   ❌ Chyba zápisu {sheet_name}: {e}")

def run():
    print(f"🚀 START: DEBUGGING ANNA CEROVSKÁ")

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

if __name__ == "__main__":
    run()
