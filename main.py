import os
import json
import pandas as pd
import io
from playwright.sync_api import sync_playwright
import gspread
from oauth2client.service_account import ServiceAccountCredentials

# --- KONFIGURACE ---
NAZEV_TABULKY = "IMPORT - Atletika.cz - 60m - 2011_a_mladší"
# Zkuste variantu s mezerou i bez, pro jistotu hledáme substring
DISCIPLINA_HLEDANA = "60" 

def run():
    print("🚀 START: Super-jednoduchý test (2026 / 11)")

    # 1. Login
    creds_json = os.environ.get("GOOGLE_CREDENTIALS")
    if not creds_json: 
        print("❌ Chybí GOOGLE_CREDENTIALS"); return
    
    creds = ServiceAccountCredentials.from_json_keyfile_dict(json.loads(creds_json), ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"])
    client = gspread.authorize(creds)
    try:
        sh = client.open(NAZEV_TABULKY)
        print(f"✅ Tabulka '{NAZEV_TABULKY}' nalezena.")
    except:
        print(f"❌ Tabulka '{NAZEV_TABULKY}' NENALEZENA!"); return

    # 2. Web
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        
        print("🌍 Jdu na web...")
        page.goto("https://online.atletika.cz/kalendar/rozsirene-hledani/")
        
        # Filtry
        print("   Nastavuji filtry: 2026, Vše, 60m, Ročník 11...")
        page.select_option("select#season", label="2026")
        page.select_option("select#category", label="Vše") # Důležité!
        
        # Disciplína - najít 60m
        options = page.locator("select#discipline option").all()
        found_val = None
        for opt in options:
            txt = opt.text_content().strip()
            if "60 m" in txt or "60m" in txt: # Hledáme cokoliv s 60m
                # Pozor na 60 m př. - musíme to odlišit. 
                # Pro test vezmeme první shodu co obsahuje "60 m" a není překážek
                if "př" not in txt and "60 m" in txt:
                    found_val = opt.get_attribute("value")
                    print(f"   Nalezená disciplína: {txt}")
                    break
        
        if found_val:
            page.select_option("select#discipline", value=found_val)
        else:
            print("❌ Disciplína 60m nenalezena v menu!")
            return

        # Ročník 11
        try: page.fill("input[name*='BirthYear']", "11")
        except: page.fill("input#txtBirthYear", "11")
        
        # Odeslat
        print("   Odesílám formulář...")
        page.click("input[type='submit']")
        page.wait_for_timeout(2000) # Čekáme déle
        
        # 3. Čtení
        print("   Čtu tabulku...")
        content = page.content()
        
        # Debug: Uložíme kus HTML do logu, kdyby tabulka nebyla
        # print(content[:500]) 

        try:
            dfs = pd.read_html(io.StringIO(content))
            final_df = None
            for df in dfs:
                if "Výkon" in df.columns:
                    final_df = df
                    break
            
            if final_df is not None:
                print(f"✅ Mám data! {len(final_df)} řádků.")
                print(final_df.head()) # Vypíše první řádky do logu
                
                # Uložit do listu ŽÁCI (jen pro test, přepíšeme vše)
                sh.worksheet("ŽÁCI").clear()
                sh.worksheet("ŽÁCI").update("A1", [final_df.columns.tolist()] + final_df.fillna("").astype(str).values.tolist())
                print("✅ Uloženo do Google Sheets (list ŽÁCI).")
            else:
                print("⚠️ Tabulka s výkonem nenalezena na stránce výsledků.")
                
        except Exception as e:
            print(f"❌ Chyba parsování tabulky: {e}")

        browser.close()

if __name__ == "__main__":
    run()
