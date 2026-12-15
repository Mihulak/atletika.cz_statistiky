import os
import json
import time
import io
import re
import pandas as pd
from datetime import datetime
from playwright.sync_api import sync_playwright
import gspread
from oauth2client.service_account import ServiceAccountCredentials

# --- KONFIGURACE ---
NAZEV_TABULKY = "IMPORT - Atletika.cz"
ROCNIKY_HLEDANI = ["12", "13", "14", "15"]

# Seznam disciplín (v novém pořadí: dálka, běhy, výška)
DISCIPLINY = {
    "DÁLKA": "Dálka",
    "60m": "60 m",
    "150m": "150 m",
    "300m": "300 m",
    "800m": "800 m",
    "VÝŠKA": "Výška"
}

# Definice, co jsou skoky (pro přepínání řazení)
SKOKY = ["DÁLKA", "VÝŠKA"]

# Kategorie pro proklikávání (jen skoky)
KATEGORIE_CHLAPCI = [
    "Muži",
    "Muži 20-22 let",
    "Junioři",
    "Dorostenci",
    "Žáci",
    "Ml. žáci",
    "Veteráni"
]

KATEGORIE_DIVKY = [
    "Ženy",
    "Ženy 20-22 let",
    "Juniorky",
    "Dorostenky",
    "Žákyně",
    "Ml. žákyně",
    "Veteránky"
]

def parse_czech_date(date_str):
    try:
        return datetime.strptime(str(date_str).strip(), "%d.%m.%Y")
    except:
        return None

def clean_time(t):
    try:
        return float(str(t).replace('=', '').replace(',', '.').strip())
    except:
        return 0.0

def determine_gender(row):
    disc_text = str(row.get("Disciplína", "")).upper().strip()

    if "DOROSTENKY" in disc_text or "JUNIORKY" in disc_text or "ŽENY" in disc_text or "ŽKY" in disc_text:
        return "ŽÁKYNĚ"
    if "DOROSTENCI" in disc_text or "JUNIOŘI" in disc_text or "MUŽI" in disc_text or "ŽCI" in disc_text:
        return "ŽÁCI"

    female_regex = r"/(Ž|JKY|DKY|ŽKY|ŽKM|U23Z|ELED)(/|$)"
    if re.search(female_regex, disc_text):
        return "ŽÁKYNĚ"

    male_regex = r"/(M|J|DCI|ŽCI|ŽCM|U23M|ELEH)(/|$)"
    if re.search(male_regex, disc_text):
        return "ŽÁCI"

    if "(Ž)" in disc_text:
        return "ŽÁKYNĚ"
    if "(M)" in disc_text:
        return "ŽÁCI"

    return "ŽÁKYNĚ"

def download_all_available_pages(page, rok):
    """
    Stáhne VŠECHNY dostupné stránky (max 10, co web dovolí).
    """
    all_dfs = []

    while True:
        try:
            content = page.content()
            try:
                tables = pd.read_html(io.StringIO(content))
            except:
                break

            current_df = None

            # Najdeme správnou tabulku
            for t in tables:
                if "Výkon" in t.columns and "Datum" in t.columns:
                    current_df = t
                    break

            if current_df is None or current_df.empty:
                break

            current_df["Zdroj_Rok"] = rok
            all_dfs.append(current_df)

            next_btn = page.locator("a:text-is('›')").first
            if next_btn.is_visible():
                next_btn.click()
                page.wait_for_timeout(500)
            else:
                break
        except:
            break

    if all_dfs:
        return pd.concat(all_dfs, ignore_index=True)
    return pd.DataFrame()

def process_discipline(page, spreadsheet, disc_prefix, disc_search_text):
    print(f"\n🔹 ZPRACOVÁVÁM: {disc_prefix} (hledám '{disc_search_text}')...")

    # 1. ROČNÍK ATLETA jako první (bez čekání, sám nespouští filtr)
    page.fill("input#year", ROCNIKY_HLEDANI[0])

    # 2. HALOVÁ
    try:
        page.select_option("select#type", label="Halová")
    except:
        pass
    page.wait_for_timeout(1000)

    # 3. DISCIPLÍNA
    page.wait_for_selector("select#discipline", state="attached", timeout=45000)
    page.wait_for_function("document.querySelector('select#discipline').options.length > 50", timeout=15000)
    print(f"   🔍 Načteno options: {len(page.locator('select#discipline option').all())}")

    found_val = None

    # Hledání disciplíny
    for opt in page.locator("select#discipline option").all():
        txt = opt.text_content().strip()
        if disc_search_text.lower() in txt.lower() and "př" not in txt.lower() and "chůze" not in txt.lower():
            found_val = opt.get_attribute("value")
            break

    if found_val:
        page.select_option("select#discipline", value=found_val)
    else:
        # Bez přepínání sezóny tam/zpět – jen krátké dočkání a opakování hledání
        print(f"   ⚠️ '{disc_search_text}' nenalezena napoprvé. Zkouším znovu bez přepínání sezóny...")
        page.wait_for_timeout(1000)
#        # Pro rok 2027 případně odkomentovat:
#        # page.select_option("select#season", label="2027")
#        # page.wait_for_timeout(1000)

        for opt in page.locator("select#discipline option").all():
            txt = opt.text_content().strip()
            if disc_search_text.lower() in txt.lower() and "př" not in txt.lower() and "chůze" not in txt.lower():
                found_val = opt.get_attribute("value")
                break
        if found_val:
            page.select_option("select#discipline", value=found_val)

    if not found_val:
        print(f"❌ Chyba: Disciplína '{disc_search_text}' nenalezena. Přeskakuji.")
        return

    # 4. ŘAZENÍ
    # Na webu je to <select id="sort" name="sort">, Ano=1, Ne=0
    try:
        if disc_prefix in SKOKY:
            page.select_option("select#sort", value="0")  # Ne
            print("   👉 Nastaveno řazení: Ne")
        else:
            page.select_option("select#sort", value="1")  # Ano
            print("   👉 Nastaveno řazení: Ano")

        # LOG (bezpečné ověření, pouze čtení)
        v = page.locator("select#sort").input_value()
        v_txt = "Ano" if v == "1" else ("Ne" if v == "0" else v)
        print(f"   🔎 Kontrola řazení (select#sort): value={v} ({v_txt})")

    except Exception as e:
        print(f"   ⚠️ Chyba při nastavování řazení (select#sort): {e}")

    page.wait_for_timeout(500)

    raw_data = []

    # --- 2. CYKLUS PŘES ROČNÍKY ---
    for rocnik in ROCNIKY_HLEDANI:

        # ========== SEZÓNA 2027 ==========
#        page.select_option("select#season", label="2027")
#        page.wait_for_timeout(500)
#        page.fill("input#year", rocnik)
#
#        if disc_prefix in SKOKY:
#            # Skoky: proklik kategorií (chlapi + holky)
#            for cat in (KATEGORIE_CHLAPCI + KATEGORIE_DIVKY):
#                try:
#                    page.select_option("select#category", label=cat)
#                except:
#                    print(f"   ⚠️ Kategorie '{cat}' se nepodařila nastavit (2027/{rocnik}).")
#                    continue
#
#                page.click("input[type='submit']")
#                page.wait_for_timeout(1000)
#
#                df_27 = download_all_available_pages(page, 2027)
#                if not df_27.empty:
#                    df_27["Zdroj_Kategorie"] = cat
#                    raw_data.append(df_27)
#        else:
#            # Běhy: beze změny
#            page.click("input[type='submit']")
#            page.wait_for_timeout(1000)
#
#            df_27 = download_all_available_pages(page, 2027)
#            if not df_27.empty:
#                raw_data.append(df_27)

        # ========== SEZÓNA 2026 ==========
        page.fill("input#year", rocnik)

        if disc_prefix in SKOKY:
            # Skoky: proklik kategorií (chlapi + holky)
            for cat in (KATEGORIE_CHLAPCI + KATEGORIE_DIVKY):
                try:
                    page.select_option("select#category", label=cat)
                except:
                    print(f"   ⚠️ Kategorie '{cat}' se nepodařila nastavit (2026/{rocnik}).")
                    continue

                page.click("input[type='submit']")
                page.wait_for_timeout(1000)

                df_26 = download_all_available_pages(page, 2026)
                if not df_26.empty:
                    df_26["Zdroj_Kategorie"] = cat
                    raw_data.append(df_26)
       else:
            # Běhy: u prvního ročníku (idx == 0, tedy "12") už filtr proběhl změnou boxů,
            # proto FILTRUJ mačkáme až od dalšího ročníku ("13", "14", "15")
            if idx > 0:
                page.click("input[type='submit']")
                page.wait_for_timeout(1000)

            df_26 = download_all_available_pages(page, 2026)
            if not df_26.empty:
                raw_data.append(df_26)

    # --- 3. ZPRACOVÁNÍ A FILTRACE ---
    if not raw_data:
        print(f"   ⚠️ Žádná data pro {disc_prefix}.")
        return

    full_df = pd.concat(raw_data, ignore_index=True)
    full_df["Datum_Obj"] = full_df["Datum"].apply(parse_czech_date)

    # Filtr: Prosinec 2026 + Celý rok 2027
    def is_mcr_valid(d):
        if d is None:
            return False
        if d.year == 2026 and d.month == 12:
            return True
        if d.year == 2027:
            return True
        return False

    original_count = len(full_df)
    full_df = full_df[full_df["Datum_Obj"].apply(is_mcr_valid)].copy()

    if original_count > len(full_df):
        print(f"   ✂️ Vyfiltrováno {original_count - len(full_df)} starých výkonů.")

    full_df["Cilovy_List"] = full_df.apply(determine_gender, axis=1)

    # 🔥 FINÁLNÍ TŘÍDĚNÍ V PANDAS 🔥
    if "Výkon" in full_df.columns:
        full_df["Sort"] = full_df["Výkon"].apply(clean_time)

        if disc_prefix in SKOKY:
            # Skoky -> Největší výkon nahoře
            full_df = full_df.sort_values(by="Sort", ascending=False)
        else:
            # Běhy -> Nejnižší čas nahoře
            full_df = full_df.sort_values(by="Sort", ascending=True)

        del full_df["Sort"]

    for c in ["Datum_Obj", "Zdroj_Rok", "Zdroj_Kategorie"]:
        if c in full_df.columns:
            del full_df[c]

    # Uložení
    for gender_label in ["ŽÁCI", "ŽÁKYNĚ"]:
        sheet_name = f"{disc_prefix}_{gender_label}"
        data = full_df[full_df["Cilovy_List"] == gender_label].copy()
        del data["Cilovy_List"]
        data = data.fillna("")

        if not data.empty:
            try:
                try:
                    ws = spreadsheet.worksheet(sheet_name)
                except:
                    ws = spreadsheet.add_worksheet(title=sheet_name, rows=2000, cols=20)

                ws.clear()
                ws.update(range_name="A1", values=[data.columns.tolist()] + data.values.tolist())

                ws.update_acell("J1", f"Aktualizace: {datetime.now().strftime('%d.%m.%Y - %H:%M:%S')}")
                print(f"   ✅ Uloženo: {sheet_name} ({len(data)} řádků)")
            except Exception as e:
                print(f"   ❌ Chyba zápisu {sheet_name}: {e}")
        else:
            print(f"   ⚠️ {sheet_name}: Prázdné (po filtraci).")

def run():
    print(f"🚀 START: Import (Běhy=Ano, Skoky=Ne)")

    creds_json = os.environ.get("GOOGLE_CREDENTIALS")
    if not creds_json:
        if os.path.exists("credentials.json"):
            with open("credentials.json") as f:
                creds_json = f.read()
        else:
            raise ValueError("Chybí klíč!")

    creds = ServiceAccountCredentials.from_json_keyfile_dict(
        json.loads(creds_json),
        ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
    )
    client = gspread.authorize(creds)

    try:
        spreadsheet = client.open(NAZEV_TABULKY)
    except:
        print(f"❌ Tabulka '{NAZEV_TABULKY}' neexistuje!")
        return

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
