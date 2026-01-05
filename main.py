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
    """
    Rozšířená detekce pohlaví včetně zkratek pro mladší žactvo (Žcm/Žkm).
    """
    disc_text = str(row.get("Disciplína", "")).upper()
    
    # KLÍČOVÁ SLOVA PRO KLUKY
    # Žcm = Mladší žáci, Žci = Starší žáci, Dci = Dorostenci, J = Junioři, M = Muži
    # H = Hoši, Elévové
    MALE = [
        "/ŽCM", "ŽCM",          # Mladší žáci (TOHLE CHYBĚLO)
        "/ŽCI", "ŽCI",          # Starší žáci
        "/MŽCI", "MŽCI",        # Alternativa ml. žáci
        "/M/", "/MUŽI", "MUŽI", # Muži
        "/DCI", "DOROSTENCI",   # Dorostenci
        "/J/", "JUNIOŘI",       # Junioři
        "/H/", "HOŠI",          # Hoši
        "/ELCI", "ELÉVOVÉ",     # Elévové
        "/U23M", "U23M"
    ]
    
    # KLÍČOVÁ SLOVA PRO HOLKY
    # Žkm = Mladší žákyně, Žky = Starší žákyně, Dky = Dorostenky...
    FEMALE = [
        "/ŽKM", "ŽKM",          # Mladší žákyně (TOHLE CHYBĚLO)
        "/ŽKY", "ŽKY",          # Starší žákyně
        "/MŽKY", "MŽKY",        # Alternativa ml. žákyně
        "/Ž/", "/ŽENY", "ŽENY", # Ženy
        "/DKY", "DOROSTENKY",   # Dorostenky
        "/JKY", "JUNIORKY",     # Juniorky
        "/D/", "DÍVKY",         # Dívky
        "/ELKY", "ELÉVKY",      # Elévky
        "/U23Z", "U23Z"
    ]

    # 1. Kontrola KLUKŮ
    for kw in MALE: 
        if kw in disc_text: return "ŽÁCI"
        
    # 2. Kontrola HOLEK
    for kw in FEMALE: 
        if kw in disc_text: return "ŽÁKYNĚ"
        
    # Default (pokud se nepodaří určit, spadne sem)
    # Většinou to jsou holky, pokud tam není explicitně mužský znak, ale u 'Open' závodů to může být zrádné.
    return "ŽÁKYNĚ"

def download_pages(page, rok, only_december=False):
    all_dfs = []
    page_num = 1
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
                page_num += 1
            else: break
        except: break

    if all_dfs: return pd.concat(all_dfs, ignore_index=True)
    return pd.DataFrame()

def process_discipline(page, spreadsheet, disc_prefix, disc_search_text):
    print(f"\n🔹 ZPRACOVÁVÁM: {disc_prefix} (hledám '{disc_search_text}')...")
    
    # --- 1. INICIALIZACE FILTRŮ (Safe Mode) ---
    try: page.select_option("select#type", label="Halová")
    except: pass
    page.wait_for_timeout(1500)

    found_val = None
    
    # Hledáme v aktuálním roce (2026)
    for opt in page.locator("select#discipline option").all():
        txt = opt.text_content().strip()
        if disc_search_text.lower() in txt.lower() and "př" not in txt.lower() and "chůze" not in txt.lower():
             found_val = opt.get_attribute("value"); break
    
    if found_val:
        page.select_option("select#discipline", value=found_val)
    else:
        print(f"   ⚠️ '{disc_search_text}' v 2026 nenalezena. Zkouším 2025...")
        page.select_option("select#season", label="2025")
        page.wait_for_timeout(2000)
        for opt in page.locator("select#discipline option").all():
            txt = opt.text_content().strip()
            if disc_search_text.lower() in txt.lower() and "př" not in txt.lower() and "chůze" not in txt.lower():
                found_val = opt.get_attribute("value"); break
        if found_val: page.select_option("select#discipline", value=found_val)
        
        # Návrat na 2026
        page.select_option("select#season", label="2026")
        page.wait_for_timeout(2000)

    if not found_val:
        print(f"❌ Chyba: Disciplína '{disc_search_text}' nenalezena. Přeskakuji.")
        return

    raw_data = []

    # --- 2. CYKLUS PŘES ROČNÍKY ---
    for rocnik in ROCNIKY_HLEDANI:
        # 2026
        page.select_option("select#season", label="2026")
        page.wait_for_timeout(500)
        page.fill("input#year", rocnik)
        page.click("input[type='submit']")
        page.wait_for_timeout(800)
        
        df_26 = download_pages(page, 2026, only_december=False)
        if not df_26.empty: raw_data.append(df_26)

        # 2025
        page.select_option("select#season", label="2025")
        page.wait_for_timeout(1500)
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
    full_df["Cilovy_List"] = full_df.apply(determine_gender, axis=1)
    
    # Řazení
    if "Výkon" in full_df.columns:
        full_df["Sort"] = full_df["Výkon"].apply(clean_time)
        # Technické disciplíny (Větší = Lepší)
        if disc_prefix in ["DÁLKA", "VÝŠKA", "KOULE"]:
            full_df = full_df.sort_values(by="Sort", ascending=False)
        # Běhy (Menší = Lepší)
        else:
            full_df = full_df.sort_values(by="Sort", ascending=True)
        del full_df["Sort"]
    
    for c in ["Datum_Obj", "Zdroj_Rok"]: 
        if c in full_df.columns: del full_df[c]

    # Uložení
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
                print(f"   ✅ Uloženo: {sheet_name} ({len(data)} řádků)")
            except Exception as e: print(f"   ❌ Chyba zápisu {sheet_name}: {e}")
        else:
            print(f"   ⚠️ {sheet_name}: Prázdné.")

def run():
    print(f"🚀 START: Hromadný Import - OPRAVENÉ TŘÍDĚNÍ (Žcm/Žkm)")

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
