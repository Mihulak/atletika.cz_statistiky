import os
import json
import pandas as pd
import io
from playwright.sync_api import sync_playwright
import gspread
from oauth2client.service_account import ServiceAccountCredentials

NAZEV_TABULKY = "IMPORT - Atletika.cz - 60m - 2011_a_mladší"

def clean_time(t):
    try: return float(str(t).replace('=', '').replace(',', '.').strip())
    except: return 999.0

def determine_gender(row):
    """
    Klíčová funkce pro třídění.
    Vrací 'ŽÁCI' (kluci) nebo 'ŽÁKYNĚ' (holky).
    """
    disc_text = str(row.get("Disciplína", "")).upper()
    
    # Texty, které znamenají KLUKA
    # M = Muži, Žci = Žáci, Dci = Dorostenci, J = Junioři, U23M
    male_indicators = ["/M/", "/ŽCI", "/DCI", "/J/", "ŽCI", "MUŽI", "DCI"]
    
    for ind in male_indicators:
        if ind in disc_text:
            return "ŽÁCI"
            
    # Pokud tam není nic z toho, předpokládáme HOLKU
    # (Ž, Žky, Dky, Jky...)
    return "ŽÁKYNĚ"

def run():
    print("🚀 START: Test třídění (2026 / 11 -> Karty)")

    creds_json = os.environ.get("GOOGLE_CREDENTIALS")
    if not creds_json: print("❌ Chybí klíč"); return
    
    creds = ServiceAccountCredentials.from_json_keyfile_dict(json.loads(creds_json), ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"])
    client = gspread.authorize(creds)
    try:
        sh = client.open(NAZEV_TABULKY)
        print("✅ Tabulka OK.")
    except:
        print("❌ Tabulka NENALEZENA!"); return

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        
        print("🌍 Web...")
        page.goto("https://online.atletika.cz/kalendar/rozsirene-hledani/")
        
        # Filtry 2026, Vše, 60m, Ročník 11
        page.select_option("select#season", label="2026")
        page.select_option("select#category", label="Vše")
        
        options = page.locator("select#discipline option").all()
        found_val = None
        for opt in options:
            txt = opt.text_content().strip()
            if "60 m" in txt and "př" not in txt:
                found_val = opt.get_attribute("value")
                break
        if found_val: page.select_option("select#discipline", value=found_val)
        else: print("❌ 60m nenalezeno"); return

        # Ročník 11
        page.fill("input#year", "11") 
        page.click("input[type='submit']")
        page.wait_for_timeout(3000)
        
        content = page.content()
        browser.close()

        # Zpracování
        try:
            dfs = pd.read_html(io.StringIO(content))
            final_df = None
            for df in dfs:
                if "Výkon" in df.columns: final_df = df; break
            
            if final_df is not None:
                print(f"✅ Staženo {len(final_df)} řádků. Jdu třídit...")
                
                # 1. Přidat sloupec s určením listu
                final_df["Cilovy_List"] = final_df.apply(determine_gender, axis=1)
                
                # 2. Seřadit podle času
                final_df["Sort"] = final_df["Výkon"].apply(clean_time)
                final_df = final_df.sort_values(by="Sort", ascending=True)
                del final_df["Sort"]

                # 3. Rozdělit a nahrát
                for list_name in ["ŽÁCI", "ŽÁKYNĚ"]:
                    # Vyfiltrujeme jen kluky nebo holky
                    df_subset = final_df[final_df["Cilovy_List"] == list_name].copy()
                    
                    # Smažeme pomocný sloupec, ať ho nemáme v Excelu
                    del df_subset["Cilovy_List"]
                    
                    if not df_subset.empty:
                        print(f"   📤 {list_name}: Nahrávám {len(df_subset)} řádků...")
                        try:
                            ws = sh.worksheet(list_name)
                            ws.clear()
                            ws.update("A1", [df_subset.columns.tolist()] + df_subset.fillna("").astype(str).values.tolist())
                            print(f"      ✅ Hotovo.")
                        except:
                            print(f"      ❌ Chyba: List '{list_name}' neexistuje.")
                    else:
                        print(f"   ⚠️ {list_name}: Žádná data (divné, pokud jsme stáhli 2026).")
            else:
                print("⚠️ Tabulka nenalezena.")
                
        except Exception as e:
            print(f"❌ Chyba: {e}")

if __name__ == "__main__":
    run()
