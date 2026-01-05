import os
import json
import time
import io
import pandas as pd
from datetime import datetime
from playwright.sync_api import sync_playwright
import gspread
from oauth2client.service_account import ServiceAccountCredentials

# --- KONFIGURACE TESTU ---
NAZEV_TABULKY = "IMPORT - Atletika.cz - 60m - 2011_a_mladší"
DISCIPLINA_NAZEV = "60 m"
ROCNIKY_HLEDANI = ["11"]  # JENOM JEDEN ROČNÍK PRO TEST

# ... (funkce parse_czech_date, clean_time, determine_gender, get_data_pagination zůstávají STEJNÉ jako v předchozím dlouhém kódu) ...
# Zkopírujte si je z předchozí odpovědi, nebo sem mám dát celý kód znovu?
# Pro jistotu dávám CELÝ kód zkrácený pro test:

def parse_czech_date(date_str):
    try: return datetime.strptime(str(date_str).strip(), "%d.%m.%Y")
    except: return None

def clean_time(t):
    try: return float(str(t).replace('=', '').replace(',', '.').strip())
    except: return 999.0

def determine_gender(row):
    disc_text = str(row.get("Disciplína", "")).upper()
    male_indicators = ["/M/", "/ŽCI", "/DCI", "/J/", "ŽCI", "MUŽI"]
    for ind in male_indicators:
        if ind in disc_text: return "ŽÁCI"
    return "ŽÁKYNĚ"

def get_data_pagination(page, disciplina, rocnik, rok, only_december=False):
    print(f"   ⬇️ {rok} | Ročník {rocnik} (Kategorie: VŠE)...")
    try:
        page.goto("https://online.atletika.cz/kalendar/rozsirene-hledani/")
        page.select_option("select#season", label=str(rok))
        try: page.select_option("select#type", label="Halová")
        except: pass
        page.select_option("select#category", label="Vše")
        
        options = page.locator("select#discipline option").all()
        found_val = None
        for opt in options:
            if disciplina.lower() in opt.text_content().strip().lower():
                found_val = opt.get_attribute("value")
                break
        if found_val: page.select_option("select#discipline", value=found_val)
        
        try: page.fill("input[name*='BirthYear']", rocnik)
        except: 
            try: page.fill("input#txtBirthYear", rocnik)
            except: pass
        
        try: page.select_option("select#order", label="Ne")
        except: pass

        page.click("input[type='submit']")
        page.wait_for_timeout(1000)

    except Exception: return pd.DataFrame()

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
                df_prosinec = current_df[current_df["Datum_Obj"].apply(lambda d: d and d.month == 12)].copy()
                if current_df["Datum_Obj"].apply(lambda d: d and d.month < 12).any():
                    if not df_prosinec.empty:
                        df_prosinec["Zdroj_Rok"] = rok
                        all_dfs.append(df_prosinec)
                    break 
                current_df = df_prosinec

            if not current_df.empty:
                current_df["Zdroj_Rok"] = rok
                all_dfs.append(current_df)
            
            next_button = page.locator("a:text-is('›')").first
            if next_button.is_visible():
                next_button.click()
                page.wait_for_timeout(800)
            else: break
        except: break

    return pd.concat(all_dfs, ignore_index=True) if all_dfs else pd.DataFrame()

def run():
    print(f"🚀 TEST START: Jen 2025 (Prosinec) + Ročník 11")

    creds_json = os.environ.get("GOOGLE_CREDENTIALS")
    if not creds_json:
         if os.path.exists("credentials.json"):
             with open("credentials.json") as f: creds_json = f.read()
         else: raise ValueError("Chybí klíč!")
    creds = ServiceAccountCredentials.from_json_keyfile_dict(json.loads(creds_json), ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"])
    client = gspread.authorize(creds)
    spreadsheet = client.open(NAZEV_TABULKY)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        raw_data = []

        # --- JEN TATO ČÁST PRO TEST ---
        # Rok 2026 (Komplet) -> VYPNUTO
        # for rocnik in ROCNIKY_HLE
