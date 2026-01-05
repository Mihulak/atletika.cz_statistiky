import os
import json
import pandas as pd
import io
from playwright.sync_api import sync_playwright
import gspread
from oauth2client.service_account import ServiceAccountCredentials

NAZEV_TABULKY = "IMPORT - Atletika.cz - 60m - 2011_a_mladší"

def run():
    print("🚀 START: Test s opraveným selektorem (id='year')")

    creds_json = os.environ.get("GOOGLE_CREDENTIALS")
    if not creds_json: print("❌ Chybí klíč"); return
    
    creds = ServiceAccountCredentials.from_json_keyfile_dict(json.loads(creds_json), ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"])
    client = gspread.authorize(creds)
    try:
        sh = client.open(NAZEV_TABULKY)
        print(f"✅ Tabulka OK.")
    except:
        print(f"❌ Tabulka NENALEZENA!"); return

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        
        print("🌍 Web...")
        page.goto("https://online.atletika.cz/kalendar/rozsirene-hledani/")
        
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

        # --- ZDE JE TA OPRAVA ---
        print("   Vyplňuji ročník 11 do input#year...")
        page.fill("input#year", "11") 
        # ------------------------
        
        page.click("input[type='submit']")
        page.wait_for_timeout(3000) 
        
        content = page.content()
        try:
            dfs = pd.read_html(io.StringIO(content))
            final_df = None
            for df in dfs:
                if "Výkon" in df.columns: final_df = df; break
            
            if final_df is not None:
                print(f"✅ Mám data! {len(final_df)} řádků.")
                print(final_df.head(3))
                sh.worksheet("ŽÁCI").clear()
                sh.worksheet("ŽÁCI").update("A1", [final_df.columns.tolist()] + final_df.fillna("").astype(str).values.tolist())
                print("✅ Uloženo.")
            else:
                print("⚠️ Tabulka nenalezena.")
                
        except Exception as e:
            print(f"❌ Chyba: {e}")

        browser.close()

if __name__ == "__main__":
    run()
