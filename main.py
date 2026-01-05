import os
import json
import time
import io
import pandas as pd
from playwright.sync_api import sync_playwright
import gspread
from oauth2client.service_account import ServiceAccountCredentials

# --- KONFIGURACE ---

# (Název tabulky v Google Drive, text kategorie v roletce)
TABULKY_A_KATEGORIE = [
    ("STATISTIKA - Atletika.cz - ML.ŽÁCI",    "Ml. žáci"),
    ("STATISTIKA - Atletika.cz - ML.ŽÁKYNĚ", "Ml. žákyně"),
    ("STATISTIKA - Atletika.cz - ŽÁCI",      "Žáci"),
    ("STATISTIKA - Atletika.cz - ŽÁKYNĚ",    "Žákyně"),
]

# (Text disciplíny v roletce, Název listu v každé tabulce)
DISCIPLINY = [
    ("DÁLKA", "DÁLKA"),
    ("60 M",  "60m"),
    ("150 M", "150m"),
    ("300 M", "300m"),
    ("800 M", "800m"),
    ("VÝŠKA", "VÝŠKA"),
]

def get_data_for_discipline(page, kategorie_text, disciplina_text, target_year):
    """
    Stáhne data pro konkrétní kategorii, disciplínu a ROK.
    """
    print(f"🔄 {kategorie_text} – {disciplina_text} – Rok {target_year}")
    
    # 1. Otevřít stránku
    page.goto("https://online.atletika.cz/statistiky/prubezne-tabulky/")
    
    # 2. Rok - pokus o výběr konkrétního roku
    try:
        # Převedeme na string, kdyby to přišlo jako číslo
        page.select_option("select#season", label=str(target_year))
    except Exception:
        print(f"   ⚠️ Rok {target_year} není v nabídce (nebo chyba výběru). Přeskakuji.")
        return None

    # 3. Typ – Hala
    page.select_option("select#type", label="Hala")
    
    # 4. Kategorie
    page.select_option("select#category", label=kategorie_text)
    # Krátká pauza pro načtení disciplín
    page.wait_for_timeout(1000)

    # 5. Disciplína – přesná shoda podle textu
    options = page.locator("select#discipline option").all()
    found_value = None
    for opt in options:
        opt_text = opt.text_content().strip().upper()
        if opt_text == disciplina_text.upper():
            found_value = opt.get_attribute("value")
            break
    
    if not found_value:
        print(f"   ⚠️ Disciplína '{disciplina_text}' nenalezena v menu!")
        return None

    page.select_option("select#discipline", value=found_value)
    
    # 6. Odeslat formulář
    with page.expect_navigation():
        page.click("input[type='submit']")
    
    page.wait_for_timeout(2000) # Čekání na render tabulky
    html = page.content()
    
    # 7. Pandas parse
    try:
        dfs = pd.read_html(io.StringIO(html))
        final_df = None
        for i, df in enumerate(dfs):
            # Hledáme tabulku, která má sloupec "Výkon"
            if "Výkon" in df.columns:
                final_df = df.fillna("").astype(str)
                break
        
        if final_df is None:
             print("   ⚠️ Tabulka s výkony nenalezena.")
             
        return final_df

    except ValueError:
        print("   ⚠️ Žádné tabulky na stránce (No tables found).")
        return None
    except Exception as e:
        print(f"   Chyba parsování: {e}")
        return None

def run():
    print("🚀 Spouštím hromadný scraper (dual mode: 2025 -> B2, 2026 -> K2)...")
    
    # 1. Přihlašovací údaje z GitHub Secret
    creds_json = os.environ.get("GOOGLE_CREDENTIALS")
    if not creds_json:
        raise ValueError("Chybí tajný klíč GOOGLE_CREDENTIALS!")
    creds_dict = json.loads(creds_json)
    
    scope = [
        "https://spreadsheets.google.com/feeds",
        "https://www.googleapis.com/auth/drive"
    ]
    creds = ServiceAccountCredentials.from_json_keyfile_dict(creds_dict, scope)
    client = gspread.authorize(creds)
    
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        
        # Pro každou tabulku/kategorii
        for nazev_tabulky, kategorie_text in TABULKY_A_KATEGORIE:
            print(f"\n📄 Tabulka: {nazev_tabulky} – Kategorie: {kategorie_text}")
            try:
                spreadsheet = client.open(nazev_tabulky)
            except gspread.exceptions.SpreadsheetNotFound:
                print(f"❌ Tabulka '{nazev_tabulky}' neexistuje nebo není sdílena s robotem.")
                continue
            
            # Pro každou disciplínu
            for disc_text, sheet_name in DISCIPLINY:
                try:
                    sheet = spreadsheet.worksheet(sheet_name)
                except gspread.exceptions.WorksheetNotFound:
                    print(f"   ❌ List '{sheet_name}' neexistuje. Vytvořte ho.")
                    continue

                # Vyčistíme list PŘED oběma importy, aby tam nezůstal starý "bordel"
                sheet.clear()

                # --- AKCE 1: ROK 2025 do B2 ---
                df_25 = get_data_for_discipline(page, kategorie_text, disc_text, target_year=2025)
                if df_25 is not None and not df_25.empty:
                    # [df.columns.tolist()] jsou hlavičky, df.values.tolist() jsou data
                    data_to_write = [df_25.columns.tolist()] + df_25.values.tolist()
                    sheet.update("B2", data_to_write)
                    print(f"   ✅ 2025: uloženo {len(df_25)} řádků do B2.")
                else:
                    print(f"   ⚠️ 2025: žádná data.")

                # Krátká pauza, aby server neblokoval
                time.sleep(1)

                # --- AKCE 2: ROK 2026 do K2 ---
                df_26 = get_data_for_discipline(page, kategorie_text, disc_text, target_year=2026)
                if df_26 is not None and not df_26.empty:
                    data_to_write = [df_26.columns.tolist()] + df_26.values.tolist()
                    sheet.update("K2", data_to_write)
                    print(f"   ✅ 2026: uloženo {len(df_26)} řádků do K2.")
                else:
                    print(f"   ⚠️ 2026: žádná data (možná ještě nezačala sezóna).")
                
                time.sleep(2)  # pauza před další disciplínou

        browser.close()
    
    print("\n🏁 Hotovo – zpracováno.")

if __name__ == "__main__":
    run()