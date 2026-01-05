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
                # Filtr: Pouze prosinec
                df_prosinec = current_df[current_df["Datum_Obj"].apply(lambda d: d is not None and d.month == 12)].copy()
                
                # Pokud narazíme na měsíc menší než 12 (listopad atd.), končíme
                if current_df["Datum_Obj"].apply(lambda d: d is not None and d.month < 12).any():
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
            next_btn = page.locator("a:text-is('›')").first
            if next_btn.is_visible():
                next_btn.click()
                page.wait_for_timeout(800)
                page_num += 1
            else: break
        except: break

    if all_dfs: return pd.concat(all_dfs, ignore_index=True)
    return pd.DataFrame()

def run():
    print(f"🚀 START: Import (Strategie: 2026 -> Hala -> 60m -> Ročník -> 2025)")

    creds_json = os.environ.get("GOOGLE_CREDENTIALS")
    if not creds_json:
         if os.path.exists("credentials.json"):
             with open("credentials.json") as f: creds_json = f.read()
         else: raise ValueError("Chybí klíč!")
             
    creds = ServiceAccountCredentials.from_json_keyfile_dict(json.loads(creds_json), ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"])
    client = gspread.authorize(creds)
    try: sh = client.open(NAZEV_TABULKY)
    except: print(f"❌ Tabulka nenalezena!"); return

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.goto("https://online.atletika.cz/kalendar/rozsirene-hledani/")
        page.wait_for_timeout(3000)

        # --- 1. INICIALIZACE (NASTAVENÍ FILTRŮ NA ROKU 2026) ---
        print("⚙️ Inicializace filtrů...")
        
        # A) HALOVÁ (Jako první - klíčové pro rychlost)
        print("   -> Nastavuji HALOVÁ")
        try: page.select_option("select#type", label="Halová")
        except: pass
        page.wait_for_timeout(2000)

        # B) DISCIPLÍNA (Zkusíme v 2026, jinak trik s 2025)
        print("   -> Nastavuji DISCIPLÍNU (60 m)")
        found_val = None
        for opt in page.locator("select#discipline option").all():
            txt = opt.text_content().strip()
            if DISCIPLINA_NAZEV.lower() in txt.lower() and "př" not in txt.lower():
                found_val = opt.get_attribute("value"); break
        
        if found_val:
            page.select_option("select#discipline", value=found_val)
        else:
            print("   ⚠️ V 2026 nenalezena. Zkouším rychle 2025 pro načtení...")
            page.select_option("select#season", label="2025")
            page.wait_for_timeout(2000)
            for opt in page.locator("select#discipline option").all():
                txt = opt.text_content().strip()
                if DISCIPLINA_NAZEV.lower() in txt.lower() and "př" not in txt.lower():
                    found_val = opt.get_attribute("value"); break
            if found_val: page.select_option("select#discipline", value=found_val)
            # Zpět na 2026 pro start cyklu
            page.select_option("select#season", label="2026")
            page.wait_for_timeout(2000)

        # C) KATEGORIE VŠE - VYNECHÁNO (je tam defaultně)

        raw_data = []

        # --- 2. CYKLUS PŘES ROČNÍKY ---
        for rocnik in ROCNIKY_HLEDANI:
            print(f"\n👤 Zpracovávám ročník {rocnik}...")

            # --- KROK A: ROK 2026 ---
            aktualni_sezona = page.eval_on_selector("select#season", "el => el.options[el.selectedIndex].text").strip()
            if aktualni_sezona != "2026":
                print("   🔄 Přepínám na 2026...")
                page.select_option("select#season", label="2026")
                page.wait_for_timeout(2000)

            print("   📅 2026: Filtruji...")
            page.fill("input#year", rocnik)
            page.click("input[type='submit']")
            page.wait_for_timeout(1000)
            
            df_26 = download_pages(page, 2026, only_december=False)
            if not df_26.empty: raw_data.append(df_26)

            # --- KROK B: ROK 2025 ---
            print("   🔄 Přepínám na 2025...")
            page.select_option("select#season", label="2025")
            page.wait_for_timeout(2000)
            
            print("   📅 2025: Filtruji...")
            page.fill("input#year", rocnik) # Znovu vyplnit (refresh to maže)
            page.click("input[type='submit']")
            page.wait_for_timeout(1000)

            df_25 = download_pages(page, 2025, only_december=True) # Jen prosinec
            if not df_25.empty: raw_data.append(df_25)

        browser.close()

        # --- ZPRACOVÁNÍ ---
        if not raw_data: print("⚠️ Žádná data."); return

        full_df = pd.concat(raw_data, ignore_index=True)
        print(f"\n∑ Celkem: {len(full_df)} řádků. Třídím...")

        full_df["Cilovy_List"] = full_df.apply(determine_gender, axis=1)
        if "Výkon" in full_df.columns:
            full_df["Sort"] = full_df["Výkon"].apply(clean_time)
            full_df = full_df.sort_values(by="Sort", ascending=True)
            del full_df["Sort"]
        
        for c in ["Datum_Obj", "Zdroj_Rok"]: 
            if c in full_df.columns: del full_df[c]

        for list_name in ["ŽÁCI", "ŽÁKYNĚ"]:
            data = full_df[full_df["Cilovy_List"] == list_name].copy()
            del data["Cilovy_List"]
            data = data.fillna("") # Fix pro JSON
            
            if not data.empty:
                try:
                    ws = sh.worksheet(list_name)
                    ws.clear()
                    ws.update(range_name="A1", values=[data.columns.tolist()] + data.values.tolist())
                    print(f"   ✅ {list_name}: {len(data)} řádků.")
                except Exception as e: print(f"   ❌ Chyba {list_name}: {e}")
            else: print(f"   ⚠️ {list_name}: Prázdné.")

    print("\n🏁 Hotovo.")

if __name__ == "__main__":
    run()
