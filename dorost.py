import os
import json
import time
import io
import pandas as pd
from datetime import datetime
from playwright.sync_api import sync_playwright
import gspread
from oauth2client.service_account import ServiceAccountCredentials

# --- KONFIGURACE PRO DOROST (U18) ---
NAZEV_TABULKY = "IMPORT - Atletika.cz"

# Ročníky 2026: Dorost (U18) = 2009, 2010
ROCNIKY_HLEDANI = ["09", "10"] 

# Datumové omezení
DATE_FROM = datetime(2025, 12, 1)
DATE_TO   = datetime(2026, 3, 31)

# Seznam disciplín (Pouze vybrané)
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
    """
    Určuje kategorii POUZE PRO DOROST (09, 10).
    """
    rocnik_str = str(row.get("Ročník", "")).strip()
    try:
        # Očekáváme formát "09", "10"
        if len(rocnik_str) == 2:
            rocnik = int(rocnik_str)
        elif len(rocnik_str) == 4:
             rocnik = int(rocnik_str[2:]) 
        else:
            rocnik = -1
    except:
        return f"CHYBA_ROCNIK_{rocnik_str}"

    # Pokud to není ročník 09 nebo 10, ignorujeme
    if rocnik not in [9, 10]:
        return "MIMO_KATEGORII"

    # Určení pohlaví
    disc_text = str(row.get("Disciplína", "")).upper().strip()
    is_male = False
    
    MALE_KEYWORDS = [
        "ŽCM", "/ŽCM", "ŽCI", "/ŽCI", "MUŽI", "/MUŽI", "/M", "/M/", "(M)",
        "DCI", "DOROSTENCI", "JUNIOŘI", "/J/", "U23M", "/U23M"
    ]
    
    for kw in MALE_KEYWORDS:
        if kw in disc_text:
            is_male = True
            break
            
    return "DOROSTENCI" if is_male else "DOROSTENKY"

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

    # --- 2. CYKLUS PŘES ROČNÍKY (Pouze 09, 10) ---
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
        full_df = pd.DataFrame(columns=["Disciplína", "Výkon", "Vítr", "Poř.", "Jméno", "Ročník", "Oddíl", "Místo", "Datum", "Datum_Obj", "Zdroj_Rok"])
        print(f"   ⚠️ Žádná data stažena pro {disc_prefix}.")
    else:
        full_df = pd.concat(raw_data, ignore_index=True)

    # Ořez na 1.12.2025–31.3.2026
    if "Datum_Obj" not in full_df.columns:
        if "Datum" in full_df.columns:
            full_df["Datum_Obj"] = full_df["Datum"].apply(parse_czech_date)
        else:
            full_df["Datum_Obj"] = None

    if not full_df.empty:
        print(f"   ℹ️ Staženo řádků před filtrem: {len(full_df)}")
        full_df = full_df[full_df["Datum_Obj"].apply(
            lambda d: (d is not None) and (DATE_FROM <= d <= DATE_TO)
        )].copy()
        print(f"   ℹ️ Po datovém filtru: {len(full_df)}")
    
    # Přidání kategorie a DIAGNOSTIKA
    if not full_df.empty:
        full_df["Cilovy_List"] = full_df.apply(determine_category, axis=1)
        
        # --- DIAGNOSTIKA ---
        print("\n   🔍 UKÁZKA DAT (prvních 5 řádků):")
        print(full_df[["Jméno", "Ročník", "Disciplína", "Cilovy_List"]].head(5).to_string())
        
        unique_rocniky = full_df["Ročník"].unique()
        print(f"   🔍 Unikátní ročníky v datech: {unique_rocniky}")
        
        unique_kategorie = full_df["Cilovy_List"].unique()
        print(f"   🔍 Přiřazené kategorie: {unique_kategorie}\n")
        # -------------------

        # Řazení
        if "Výkon" in full_df.columns:
            full_df["Sort"] = full_df["Výkon"].apply(clean_time)
            if disc_prefix in ["DÁLKA", "VÝŠKA", "KOULE"]:
                full_df = full_df.sort_values(by="Sort", ascending=False)
            else:
                full_df = full_df.sort_values(by="Sort", ascending=True)
            del full_df["Sort"]
        
        for c in ["Datum_Obj", "Zdroj_Rok"]: 
            if c in full_df.columns: del full_df[c]
    else:
         full_df["Cilovy_List"] = ""

    # Uložení - Pouze kategorie Dorostu
    TARGET_CATEGORIES = ["DOROSTENCI", "DOROSTENKY"]

    for cat_label in TARGET_CATEGORIES:
        sheet_name = f"{disc_prefix}_{cat_label}"
        
        if not full_df.empty:
            data = full_df[full_df["Cilovy_List"] == cat_label].copy()
            if "Cilovy_List" in data.columns: del data["Cilovy_List"]
            data = data.fillna("")
        else:
            data = pd.DataFrame()

        try:
            try: ws = spreadsheet.worksheet(sheet_name)
            except: ws = spreadsheet.add_worksheet(title=sheet_name, rows=1000, cols=20)
            
            ws.clear()
            
            if not data.empty:
                ws.update(range_name="A1", values=[data.columns.tolist()] + data.values.tolist())
                print(f"   ✅ Uloženo: {sheet_name} ({len(data)} řádků)")
            else:
                header = ["Disciplína", "Výkon", "Vítr", "Poř.", "Jméno", "Ročník", "Oddíl", "Místo", "Datum"]
                ws.update(range_name="A1", values=[header])
                print(f"   ⚠️ {sheet_name}: Prázdné (vytvořen list).")

        except Exception as e: print(f"   ❌ Chyba zápisu {sheet_name}: {e}")

def run():
    print(f"🚀 START: Import POUZE DOROST (09-10) | {DATE_FROM.strftime('%d.%m.%Y')} - {DATE_TO.strftime('%d.%m.%Y')}")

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

    print("\n🏁 VŠECHNO HOTOVO (DOROST).")

if __name__ == "__main__":
    run()
