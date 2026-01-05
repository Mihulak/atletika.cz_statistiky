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

# Seznam disciplín: "PREFIX_PRO_TABULKU": "TEXT_NA_WEBU"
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
    disc_text = str(row.get("Disciplína", "")).upper()
    MALE = ["/M/", "/MUŽI", "MUŽI", "/J/", "JUNIOŘI", "/DCI/", "DOROSTENCI", "/ŽCI/", "/ŽÁCI", "ŽÁCI", "/MŽCI/", "ML. ŽÁCI", "/VETERÁNI", "U23M"]
    FEMALE = ["/Ž/", "/ŽENY", "ŽENY", "/JKY/", "JUNIORKY", "/DKY/", "DOROSTENKY", "/ŽKY/", "/ŽÁKYNĚ", "ŽÁKYNĚ", "/MŽKY/", "ML. ŽÁKYNĚ", "/VETERÁNKY", "U23Z"]
    for kw in MALE: 
        if kw in disc_text: return "ŽÁCI"
    for kw in FEMALE: 
        if kw in disc_text: return "ŽÁKYNĚ"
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
                    # print(f"      🛑 Stop (listopad) na str. {page_num}.") # Pro přehlednost vypnuto
                    break 
                current_df = df_prosinec

            if not current_df.empty:
                current_df["Zdroj_Rok"] = rok
                all_dfs.append(current_df)
            
            next_btn = page.locator("a:text-is('›')").first
            if next_btn.is_visible():
                next_btn.click()
                page.wait_for_timeout(500) # Zrychleno pro hromadný běh
                page_num += 1
            else: break
        except: break

    if all_dfs: return pd.concat(all_dfs, ignore_index=True)
    return pd.DataFrame()

def process_discipline(page, spreadsheet, disc_prefix, disc_search_text):
    print(f"\n🔹 ZPRACOVÁVÁM: {disc_prefix} (hledám '{disc_search_text}')...")
    
    # --- 1. INICIALIZACE FILTRŮ (Safe Mode) ---
    # Nejdřív Halová (zrychlení)
    try: page.select_option("select#type", label="Halová")
    except: pass
    page.wait_for_timeout(1500)

    # Nastavení disciplíny (Trik 2026 -> 2025 -> 2026)
    found_val = None
    
    # Zkusíme v aktuálním roce (asi 2026)
    for opt in page.locator("select#discipline option").all():
        txt = opt.text_content().strip()
        # Hledáme přesnou shodu nebo "obsahuje" (ale bez překážek)
        if disc_search_text.lower() in txt.lower() and "př" not in txt.lower() and "chůze" not in txt.lower():
             # Extra kontrola pro "Výška" vs "Tyč" atd.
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
        print(f"❌ Chyba: Disciplína '{disc_search_text}' nenalezena ani v jednom roce. Přeskakuji.")
        return

    raw_data = []

    # --- 2. CYKLUS PŘES ROČNÍKY ---
    for rocnik in ROCNIKY_HLEDANI:
        # --- KROK A: 2026 ---
        page.select_option("select#season", label="2026")
        page.wait_for_timeout(500)
        page.fill("input#year", rocnik)
        page.click("input[type='submit']")
        page.wait_for_timeout(800)
        
        df_26 = download_pages(page, 2026, only_december=False)
        if not df_26.empty: raw_data.append(df_26)

        # --- KROK B: 2025 ---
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
    
    # Řazení (Výkon) - Pozor, technické disciplíny (Dálka/Výška) mají taky čísla, funguje to stejně
    if "Výkon" in full_df.columns:
        full_df["Sort"] = full_df["Výkon"].apply(clean_time)
        # Pro běhy chceme nejmenší čas (Ascending)
        # Pro techniky (Dálka, Výška) chceme největší výkon (Descending)
        # Ale pozor: clean_time vrací float. 
        # Rozhodování podle disciplíny:
        if disc_prefix in ["DÁLKA", "VÝŠKA", "KOULE"]:
            full_df = full_df.sort_values(by="Sort", ascending=False)
        else:
            full_df = full_df.sort_values(by="Sort", ascending=True)
        del full_df["Sort"]
    
    for c in ["Datum_Obj", "Zdroj_Rok"]: 
        if c in full_df.columns: del full_df[c]

    # Uložení do listů (např. "60m_ŽÁCI")
    for gender_label in ["ŽÁCI", "ŽÁKYNĚ"]:
        # Vytvoříme název listu: "60m_ŽÁCI"
        sheet_name = f"{disc_prefix}_{gender_label}"
        
        data = full_df[full_df["Cilovy_List"] == gender_label].copy()
        del data["Cilovy_List"]
        data = data.fillna("")
        
        if not data.empty:
            try:
                # Zkusíme otevřít nebo vytvořit list
                try: ws = spreadsheet.worksheet(sheet_name)
                except: ws = spreadsheet.add_worksheet(title=sheet_name, rows=1000, cols=20)
                
                ws.clear()
                ws.update(range_name="A1", values=[data.columns.tolist()] + data.values.tolist())
                print(f"   ✅ Uloženo: {sheet_name} ({len(data)} řádků)")
            except Exception as e: print(f"   ❌ Chyba zápisu {sheet_name}: {e}")
        else:
            print(f"   ⚠️ {sheet_name}: Prázdné.")

def run():
    print(f"🚀 START: Hromadný Import - Všechny disciplíny")

    creds_json = os.environ.get("GOOGLE_CREDENTIALS")
    if not creds_json:
         if os.path.exists("credentials.json"):
             with open("credentials.json") as f: creds_json = f.read()
         else: raise ValueError("Chybí klíč!")
             
    creds = ServiceAccountCredentials.from_json_keyfile_dict(json.loads(creds_json), ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"])
    client = gspread.authorize(creds)
    
    try: spreadsheet = client.open(NAZEV_TABULKY)
    except: print(f"❌ Tabulka '{NAZEV_TABULKY}' neexistuje! (Vytvořte ji prosím ručně)"); return

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.goto("https://online.atletika.cz/kalendar/rozsirene-hledani/")
        page.wait_for_timeout(3000)
        
        # Projdeme všechny definované disciplíny
        for prefix, search_text in DISCIPLINY.items():
            process_discipline(page, spreadsheet, prefix, search_text)
            
        browser.close()

    print("\n🏁 VŠECHNO HOTOVO.")

if __name__ == "__main__":
    run()
