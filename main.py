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
DISCIPLINA_NAZEV = "60 m"  # Text v roletce (zkuste případně "60m", kdyby nenašel)
ROCNIKY_HLEDANI = ["11", "12", "13", "14"] 

# Rozdělení do listů (Tabů) v Google Sheets
KATEGORIE_MAPA = {
    "ŽÁCI":   ["Žáci", "Ml. žáci"],
    "ŽÁKYNĚ": ["Žákyně", "Ml. žákyně"]
}

def parse_czech_date(date_str):
    """Převede datum '15.12.2025' na objekt datetime."""
    try:
        # Odstraníme případné mezery
        return datetime.strptime(str(date_str).strip(), "%d.%m.%Y")
    except:
        return None

def clean_time(t):
    """Převede čas (např. '08.25') na číslo (8.25) pro řazení."""
    try:
        t = str(t).replace('=', '').strip() # Odstraní =PB a podobné
        return float(t.replace(',', '.'))
    except:
        return 999.0

def get_data_pagination(page, kategorie, disciplina, rocnik, rok, only_december=False):
    """
    Stahuje data s procházením stránek.
    only_december=True -> Zastaví se, jakmile narazí na listopad (měsíc < 12).
    """
    print(f"   ⬇️ {rok} | {kategorie} | Roč. {rocnik} ...")
    
    # 1. Nastavení filtru
    try:
        page.goto("https://online.atletika.cz/kalendar/rozsirene-hledani/")
        
        # Sezóna
        page.select_option("select#season", label=str(rok))
        
        # Typ = Halová
        # (Zkusíme podle labelu, pokud selže, museli bychom zjistit value)
        try:
            page.select_option("select#type", label="Halová")
        except:
            print("      ⚠️ Nenalezen typ 'Halová', zkouším 'Hala'...")
            try: page.select_option("select#type", label="Hala")
            except: pass

        # Kategorie
        page.select_option("select#category", label=kategorie)
        
        # Disciplína (hledáme v selectu)
        options = page.locator("select#discipline option").all()
        found_val = None
        for opt in options:
            txt = opt.text_content().strip().lower()
            # Hledáme, jestli text optionu obsahuje "60 m"
            if disciplina.lower() in txt:
                found_val = opt.get_attribute("value")
                break
        
        if found_val:
            page.select_option("select#discipline", value=found_val)
        else:
            print(f"      ⚠️ Disciplína '{disciplina}' nenalezena v menu!")
            return pd.DataFrame() # Prázdný
        
        # Ročník
        # Zkoušíme různé selektory pro input ročníku
        try:
            # Nejčastější ASP.NET name konvence
            page.fill("input[name*='BirthYear']", rocnik)
        except:
            try:
                # Podle ID
                page.fill("input#txtBirthYear", rocnik)
            except:
                print("      ⚠️ Nepodařilo se vyplnit ročník (input nenalezen).")

        # Řadit dle výkonu: NE (aby byly seřazené podle data)
        try:
            page.select_option("select#order", label="Ne")
        except:
            pass

        # Odeslat formulář
        page.click("input[type='submit']")
        page.wait_for_timeout(1000)

    except Exception as e:
        print(f"      Chyba nastavení filtru: {e}")
        return pd.DataFrame()

    # 2. Smyčka přes stránky
    all_dfs = []
    page_num = 1
    
    while True:
        try:
            content = page.content()
            tables = pd.read_html(io.StringIO(content))
            
            # Najít tabulku s výsledky
            current_df = None
            for t in tables:
                if "Výkon" in t.columns and "Datum" in t.columns:
                    current_df = t
                    break
            
            if current_df is None or current_df.empty:
                print(f"      Strana {page_num}: Žádná tabulka / prázdno.")
                break 

            # Přidat pomocný sloupec s datem (objekt)
            current_df["Datum_Obj"] = current_df["Datum"].apply(parse_czech_date)
            
            # --- FILTR PROSINEC (pokud je aktivní) ---
            if only_december:
                # Bereme jen řádky, kde měsíc == 12
                # (Zahrneme i None, abychom omylem nesmazali chybná data, nebo je radši vyhodíme? Radši vyhodíme.)
                
                df_prosinec = current_df[current_df["Datum_Obj"].apply(lambda d: d is not None and d.month == 12)].copy()
                
                # Kontrola: Je tam něco staršího než prosinec? (listopad atd.)
                contains_older = current_df["Datum_Obj"].apply(lambda d: d is not None and d.month < 12).any()
                
                if contains_older:
                    print(f"      🛑 Nalezen listopad (nebo starší) na str. {page_num}. Končím tento rok.")
                    # Uložíme to, co jsme našli z prosince, a končíme
                    if not df_prosinec.empty:
                        df_prosinec["Zdroj_Rok"] = rok
                        all_dfs.append(df_prosinec)
                    break 
                
                # Pokud jsou všechna data OK (prosinec), použijeme je a jedeme dál
                current_df = df_prosinec

            # Přidání dat do hlavního listu
            if not current_df.empty:
                current_df["Zdroj_Rok"] = rok
                all_dfs.append(current_df)
                print(f"      Strana {page_num}: načteno {len(current_df)} řádků.")
            
            # 3. Kliknutí na Další (›)
            # Hledáme odkaz s textem "›"
            next_button = page.locator("a:text-is('›')").first
            
            if next_button.is_visible():
                next_button.click()
                page.wait_for_timeout(1000) # Čekání na načtení
                page_num += 1
            else:
                # Konec stránek
                break

        except Exception as e:
            print(f"      Chyba při čtení stránky: {e}")
            break

    if all_dfs:
        return pd.concat(all_dfs, ignore_index=True)
    return pd.DataFrame()

def run():
    print(f"🚀 START: Import {DISCIPLINA_NAZEV} (2011+)")

    # 1. Přihlášení (GitHub Secrets)
    creds_json = os.environ.get("GOOGLE_CREDENTIALS")
    if not creds_json:
         # Lokální fallback (pokud testujete u sebe)
         if os.path.exists("credentials.json"):
             with open("credentials.json") as f: creds_json = f.read()
         else:
             raise ValueError("Chybí GOOGLE_CREDENTIALS!")
             
    creds = ServiceAccountCredentials.from_json_keyfile_dict(json.loads(creds_json), [
        "https://spreadsheets.google.com/feeds",
        "https://www.googleapis.com/auth/drive"
    ])
    client = gspread.authorize(creds)
    
    try:
        spreadsheet = client.open(NAZEV_TABULKY)
    except gspread.exceptions.SpreadsheetNotFound:
        print(f"❌ Tabulka '{NAZEV_TABULKY}' neexistuje!")
        return

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        # Pro každou kartu (ŽÁCI / ŽÁKYNĚ)
        for nazev_listu, kategorie_list in KATEGORIE_MAPA.items():
            print(f"\n📂 Zpracovávám list: {nazev_listu}")
            master_data = []

            # A) Rok 2026 (KOMPLETNÍ)
            print("   --- Sezóna 2026 (vše) ---")
            for rocnik in ROCNIKY_HLEDANI:
                for kat in kategorie_list:
                    df = get_data_pagination(page, kat, DISCIPLINA_NAZEV, rocnik, 2026, only_december=False)
                    if not df.empty: master_data.append(df)
            
            # B) Rok 2025 (JEN PROSINEC)
            print("   --- Sezóna 2025 (jen prosinec) ---")
            for rocnik in ROCNIKY_HLEDANI:
                for kat in kategorie_list:
                    df = get_data_pagination(page, kat, DISCIPLINA_NAZEV, rocnik, 2025, only_december=True)
                    if not df.empty: master_data.append(df)

            # Uložení
            if master_data:
                final_df = pd.concat(master_data, ignore_index=True)
                
                # Vyčištění a řazení
                if "Výkon" in final_df.columns:
                    final_df["Sort"] = final_df["Výkon"].apply(clean_time)
                    final_df = final_df.sort_values(by="Sort", ascending=True)
                    del final_df["Sort"]
                
                # Odstranit pomocné sloupce
                cols_to_drop = ["Datum_Obj", "Zdroj_Rok", "Kategorie_Zdroj"]
                for c in cols_to_drop:
                    if c in final_df.columns: del final_df[c]

                try:
                    sheet = spreadsheet.worksheet(nazev_listu)
                    sheet.clear()
                    sheet.update("A1", [final_df.columns.tolist()] + final_df.values.tolist())
                    print(f"   ✅ ÚSPĚCH: Uloženo {len(final_df)} řádků do '{nazev_listu}'.")
                except gspread.exceptions.WorksheetNotFound:
                    print(f"   ❌ List '{nazev_listu}' neexistuje! Vytvořte ho.")
            else:
                print(f"   ⚠️ Žádná data pro '{nazev_listu}'.")

        browser.close()

    print("\n🏁 Hotovo.")

if __name__ == "__main__":
    run()
