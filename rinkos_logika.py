# -*- coding: utf-8 -*-
"""
rinkos_logika.py

Visa rinkos ataskaitos logika, pritaikyta naudoti su Streamlit.
Šis failas neturi Streamlit UI; jį importuoja app.py.
"""

import os
os.environ["WDM_SSL_VERIFY"] = "0"

import re
import time
import hashlib
import warnings
from html import escape
from difflib import SequenceMatcher
from datetime import datetime, date, timedelta
from io import BytesIO
from supabase_cache import save_news_df, load_news_df, log_scrape, _supabase_headers, _supabase_rest_url, _http_client
import requests
import httpx
import urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
warnings.filterwarnings("ignore", category=UserWarning, module="openpyxl.styles.stylesheet")

import pandas as pd
import matplotlib.pyplot as plt
import matplotlib.colors as mcolors

from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC


NASDAQ_NEWS_URL = "https://nasdaqbaltic.com/statistics/lt/news"

SEGMENTAI = {
    "Akcijos": ["Baltijos Papildomasis sąrašas", "Baltijos Oficialusis sąrašas", "Reguliuojamos rinkos akcijos"],
    "Obligacijos": ["Baltijos skolos VP sąrašas"],
}

IZVALGU_SPALVOS = {
    "🔥 Staigus aktyvumas su didele apimtimi": "#ff6f61",
    "🚨 Didelis poveikis rinkai": "#ff9999",
    "⚠️ Mažas likvidumas + kainos pokytis": "#ffd966",
    "🔍 Didelė apyvarta be kainos pokyčio": "#b4c6e7",
    "🔁 Aktyvumas be kainos pokyčio": "#a9d18e",
}


def extract_dates_from_filename(filename: str):
    m = re.search(r"(\d{8})_(\d{8})", filename or "")
    if not m:
        return None, None
    start_date = datetime.strptime(m.group(1), "%Y%m%d").date()
    end_date = datetime.strptime(m.group(2), "%Y%m%d").date()
    return start_date, end_date


def report_caption_from_filename(filename: str) -> str:
    start_date, end_date = extract_dates_from_filename(filename)
    if start_date and end_date:
        return f"Rinkos apžvalga ({start_date} – {end_date})"
    return "Rinkos apžvalga"


def normalize(text: str) -> str:
    if not isinstance(text, str):
        return ""
    text = text.lower()
    text = re.sub(r"(group|grupė|bankas)", "", text)
    text = re.sub(r"\b(uab|ab|as)\b", "", text)
    text = re.sub(r"[^\w\s]", "", text)
    return text.strip()


def atitinka(pavadinimas: str, antraste: str) -> bool:
    """
    SPECIALUS ATVEJIS AUGA GROUP:
    Jei įmonės pavadinime yra 'auga' ir 'group', atitinka tik jei antraštėje yra 'auga group'.
    """
    if not isinstance(pavadinimas, str) or not isinstance(antraste, str):
        return False

    if re.search(r"\bauga\b", pavadinimas, flags=re.I) and re.search(r"\bgroup\b", pavadinimas, flags=re.I):
        return bool(re.search(r"\bauga\s+group\b", antraste, flags=re.I))

    pavad = normalize(pavadinimas)
    antr = normalize(antraste)
    if not pavad or not antr:
        return False
    if pavad in antr:
        return True
    return SequenceMatcher(None, pavad, antr).ratio() > 0.65


def extract_date_from_url(url: str):
    match = re.search(r"/(\d{4})/(\d{2})/(\d{2})/", url or "")
    if match:
        return datetime.strptime("-".join(match.groups()), "%Y-%m-%d").date()
    return None


def get_inner_text(driver, el):
    try:
        return (driver.execute_script("return arguments[0].innerText || arguments[0].textContent;", el) or "").strip()
    except Exception:
        try:
            return (el.text or "").strip()
        except Exception:
            return ""


def extract_title_and_text_generic(driver, timeout=15):
    """Paimame H1/H2 + pagrindinį tekstą (main/article); jei nepavyksta – didžiausią tekstinį bloką."""
    title, content = "", ""
    try:
        WebDriverWait(driver, timeout).until(lambda d: d.execute_script("return document.readyState") == "complete")
    except Exception:
        pass

    try:
        for sel in ["h1", "header h1", "article h1", "h2", ".title", ".headline"]:
            els = driver.find_elements(By.CSS_SELECTOR, sel)
            if els:
                title = get_inner_text(driver, els[0])
                if title:
                    break
    except Exception:
        pass

    candidates = [
        "article", "main", "section.article", "div.article", "div.article-body",
        "div.article-content", ".content", ".vz-article__content", ".vz-article__body",
        ".nef-message-details", ".notice", ".notice__content", ".page-content", ".content-area",
    ]
    try:
        for sel in candidates:
            els = driver.find_elements(By.CSS_SELECTOR, sel)
            best = ""
            for e in els:
                t = get_inner_text(driver, e)
                if len(t) > len(best):
                    best = t
            if len(best) > 100:
                content = best
                break
    except Exception:
        pass

    if not content:
        try:
            body = driver.find_element(By.TAG_NAME, "body")
            content = get_inner_text(driver, body)
        except Exception:
            content = ""

    def clean_text(t):
        t = re.sub(r"\r", "", t or "")
        t = re.sub(r"[ \t]+", " ", t)
        t = re.sub(r"\n{3,}", "\n\n", t)
        return t.strip()

    return clean_text(title), clean_text(content)


def _init_driver() -> webdriver.Chrome:
    options = Options()
    options.add_argument("--headless=new")
    options.add_argument("--disable-gpu")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--window-size=1600,1200")
    return webdriver.Chrome(options=options)


def _open_new_tab_and_get(driver, url, timeout=25):
    """Atidarome naują skirtuką, paimame (title, content), grįžtame į pagrindinį tabą."""
    try:
        driver.execute_script("window.open('about:blank','_blank');")
        driver.switch_to.window(driver.window_handles[-1])
        driver.get(url)
        t, c = extract_title_and_text_generic(driver, timeout=timeout)
        driver.close()
        driver.switch_to.window(driver.window_handles[0])
        return t, c
    except Exception:
        try:
            driver.get(url)
            t, c = extract_title_and_text_generic(driver, timeout=timeout)
        except Exception:
            t, c = "", ""
        return t, c


def _click_possible_cookie_banners(driver):
    candidates = [
        (By.CSS_SELECTOR, "button#onetrust-accept-btn-handler"),
        (By.XPATH, "//button[contains(translate(., 'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'accept')]"),
        (By.XPATH, "//button[contains(., 'Sutinku')]"),
        (By.XPATH, "//button[contains(., 'Leisti')]"),
        (By.XPATH, "//button[contains(translate(., 'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'allow')]"),
    ]
    for by, sel in candidates:
        try:
            el = WebDriverWait(driver, 3).until(EC.element_to_be_clickable((by, sel)))
            el.click()
            time.sleep(0.5)
        except Exception:
            pass


def _wait_ready(driver, timeout=30):
    WebDriverWait(driver, timeout).until(lambda d: d.execute_script("return document.readyState") == "complete")


def _click_language_lt_real_button(driver, timeout=20) -> bool:
    WebDriverWait(driver, timeout).until(EC.presence_of_element_located((By.CSS_SELECTOR, "nef-navigation")))
    host = WebDriverWait(driver, timeout).until(EC.presence_of_element_located(
        (By.CSS_SELECTOR, 'nef-navigation-button.language-selector[data-language="lt"]')
    ))
    try:
        shadow_root = host.shadow_root
    except Exception:
        shadow_root = driver.execute_script("return arguments[0].shadowRoot", host)
    button = WebDriverWait(driver, timeout).until(
        lambda d: shadow_root.find_element(By.CSS_SELECTOR, "button.nef-c-navigation-button__button")
    )
    driver.execute_script("arguments[0].scrollIntoView({block:'center'});", button)
    try:
        button.click()
    except Exception:
        driver.execute_script("arguments[0].click();", button)
    return True


def scrape_crib_dom_lt(start_date: date, end_date: date, progress=None) -> pd.DataFrame:
    if progress:
        progress("CRIB naujienos: prisijungiama prie CRIB.lt...")
    driver = _init_driver()
    records = []
    try:
        driver.get("https://www.crib.lt/")
        _wait_ready(driver, 35)
        _click_possible_cookie_banners(driver)

        if progress:
            progress("CRIB: perjungiama LT kalba...")
        _click_language_lt_real_button(driver, timeout=20)

        WebDriverWait(driver, 30).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, "nef-table-row.message-row"))
        )

        for _ in range(4):
            driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
            time.sleep(0.8)

        rows = driver.find_elements(By.CSS_SELECTOR, "nef-table-row.message-row")
        if progress:
            progress(f"CRIB: rasta {len(rows)} naujienų eilučių")

        for row in rows:
            try:
                link_el = None
                for sel in ["nef-link[href]", "a.table-link"]:
                    try:
                        link_el = row.find_element(By.CSS_SELECTOR, sel)
                        break
                    except Exception:
                        pass

                headline = ""
                href = None
                if link_el:
                    headline = get_inner_text(driver, link_el)
                    try:
                        href = link_el.get_attribute("href")
                    except Exception:
                        href = None

                cat_el = None
                for sel in [".table-category", "nef-table-cell.table-category"]:
                    try:
                        cat_el = row.find_element(By.CSS_SELECTOR, sel)
                        break
                    except Exception:
                        pass
                category = get_inner_text(driver, cat_el) if cat_el else ""

                cmp_el = None
                for sel in [".table-issuer", ".table-company", "nef-table-cell.table-issuer", "nef-table-cell.table-company"]:
                    try:
                        cmp_el = row.find_element(By.CSS_SELECTOR, sel)
                        break
                    except Exception:
                        pass
                company = get_inner_text(driver, cmp_el) if cmp_el else ""

                dt_el = None
                for sel in [".table-date", "nef-table-cell.table-date"]:
                    try:
                        dt_el = row.find_element(By.CSS_SELECTOR, sel)
                        break
                    except Exception:
                        pass
                if dt_el is None:
                    try:
                        dt_el = row.find_elements(By.CSS_SELECTOR, "nef-table-cell")[0]
                    except Exception:
                        pass

                published_raw = get_inner_text(driver, dt_el) if dt_el else ""
                published_txt = re.sub(r"\s+[A-Za-z]{2,5}$", "", published_raw).strip()

                dt = None
                for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
                    try:
                        dt = datetime.strptime(published_txt, fmt)
                        break
                    except ValueError:
                        continue
                if dt is None:
                    try:
                        dt = pd.to_datetime(published_raw).to_pydatetime()
                    except Exception:
                        continue

                if not (start_date <= dt.date() <= end_date):
                    continue

                if href and href.startswith("/"):
                    href = "https://www.crib.lt" + href

                if href:
                    if "lang=" in href:
                        href = re.sub(r"(\?|&)lang=[a-z]{2}", r"\1lang=lt", href)
                    else:
                        sep = "&" if "?" in href else "?"
                        href = f"{href}{sep}lang=lt"

                label = f"{dt.strftime('%Y-%m-%d %H:%M')} – {headline}" if headline else dt.strftime("%Y-%m-%d %H:%M")
                if href:
                    label = f'<a href="{href}" target="_blank">{label}</a>'

                full_title, full_text = ("", "")
                if href:
                    full_title, full_text = _open_new_tab_and_get(driver, href, timeout=20)

                records.append({
                    "Bendrovė": company,
                    "Kategorija": category,
                    "Naujiena": label,
                    "Published_dt": dt,
                    "Nuoroda": href or "",
                    "Pilna_antraštė": full_title or headline or "",
                    "Pilnas_tekstas": full_text or "",
                })
            except Exception:
                continue
    finally:
        driver.quit()

    df_news = pd.DataFrame(records)
    if df_news.empty:
        return pd.DataFrame(columns=[
            "Bendrovė", "Kategorija", "Naujiena", "Published_dt", "Nuoroda",
            "Pilna_antraštė", "Pilnas_tekstas", "Bendrovė_norm",
        ])

    df_news["Bendrovė_norm"] = (
        df_news["Bendrovė"].astype(str).str.lower()
        .str.replace(" group", "", regex=False)
        .str.replace(" grupė", "", regex=False)
        .str.replace(" bankas", "", regex=False)
        .str.replace(r"\b(uab|ab|as)\b", "", regex=True)
        .str.replace(r"[^\w\s]", "", regex=True)
        .str.strip()
    )
    df_news = df_news.sort_values("Published_dt", ascending=False).reset_index(drop=True)
    return df_news


def vz_scrape_full(start_date, end_date, df_stat: pd.DataFrame, progress=None):
    """VŽ: sąrašas + pilni tekstai. Grąžina (vz_map, vz_df)."""
    if progress:
        progress("VŽ: renkami straipsniai ir pilni tekstai...")
    options = Options()
    options.add_argument("--headless=new")
    options.add_argument("--disable-gpu")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")

    driver = webdriver.Chrome(options=options)
    try:
        driver.get("https://www.vz.lt/")
        time.sleep(1)

        try:
            accept_button = WebDriverWait(driver, 5).until(
                EC.element_to_be_clickable((By.ID, "CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll"))
            )
            accept_button.click()
            time.sleep(1)
        except Exception:
            pass

        try:
            WebDriverWait(driver, 10).until(EC.presence_of_all_elements_located((By.CSS_SELECTOR, "div.articles")))
        except Exception:
            pass

        items = []
        for el in driver.find_elements(By.CSS_SELECTOR, "article.vz-article"):
            try:
                antraste_el = el.find_element(By.CSS_SELECTOR, "div.vz-article__summary--description")
                nuoroda = antraste_el.find_element(By.CSS_SELECTOR, "a").get_attribute("href")
                antraste = antraste_el.text.strip()
                data_url = extract_date_from_url(nuoroda)
                if data_url is not None and start_date <= data_url <= end_date:
                    t, content = _open_new_tab_and_get(driver, nuoroda, timeout=20)
                    if not t:
                        t = antraste
                    items.append({
                        "Antraštė": t.strip(),
                        "Nuoroda": nuoroda,
                        "Data": data_url,
                        "Pilnas_tekstas": content.strip(),
                    })
            except Exception:
                continue
    finally:
        driver.quit()

    vz_df = pd.DataFrame(items)
    if vz_df.empty:
        return {}, pd.DataFrame(columns=["Antraštė", "Nuoroda", "Data", "Pilnas_tekstas"])

    vz_map = {}
    imones = df_stat["Bendrovė"].dropna().unique()
    for imone in imones:
        found = ""
        for _, row in vz_df.iterrows():
            if atitinka(imone, row.get("Antraštė", "")):
                found = f'<a href="{row["Nuoroda"]}" target="_blank">{row["Antraštė"]}</a>'
                break
        vz_map[imone] = found

    return vz_map, vz_df


def _safe_click(driver, by, selector, timeout=10):
    el = WebDriverWait(driver, timeout).until(EC.element_to_be_clickable((by, selector)))
    driver.execute_script("arguments[0].scrollIntoView({block:'center'});", el)
    try:
        el.click()
    except Exception:
        driver.execute_script("arguments[0].click();", el)
    return el


def _try_accept_cookies(driver):
    candidates = [
        (By.ID, "CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll"),
        (By.CSS_SELECTOR, "button#onetrust-accept-btn-handler"),
        (By.XPATH, "//button[contains(., 'Sutinku')]"),
        (By.XPATH, "//button[contains(translate(., 'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'accept')]"),
        (By.XPATH, "//button[contains(translate(., 'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'allow')]"),
    ]
    for by, sel in candidates:
        try:
            _safe_click(driver, by, sel, timeout=3)
            time.sleep(0.6)
            return
        except Exception:
            pass


def _set_date_input(driver, label_text: str, value_yyyy_mm_dd: str):
    xpaths = [
        f"//label[contains(normalize-space(.), '{label_text}')]/following::input[1]",
        f"//*[contains(normalize-space(.), '{label_text}')]/following::input[1]",
    ]
    for xp in xpaths:
        try:
            inp = WebDriverWait(driver, 8).until(EC.presence_of_element_located((By.XPATH, xp)))
            driver.execute_script("arguments[0].scrollIntoView({block:'center'});", inp)
            inp.clear()
            inp.send_keys(value_yyyy_mm_dd)
            return True
        except Exception:
            pass
    return False


def _tick_vilnius_checkbox(driver):
    xps = [
        "//label[contains(., 'Vilnius')]",
        "//*[contains(., 'Vilnius') and (self::label or self::span or self::div)]",
    ]
    for xp in xps:
        try:
            el = WebDriverWait(driver, 10).until(EC.presence_of_element_located((By.XPATH, xp)))
            driver.execute_script("arguments[0].scrollIntoView({block:'center'});", el)
            try:
                el.click()
            except Exception:
                driver.execute_script("arguments[0].click();", el)
            time.sleep(0.3)
            return True
        except Exception:
            pass

    for css in ["input[id*='viln' i]", "input[name*='viln' i]", "input[value*='viln' i]"]:
        try:
            cb = driver.find_element(By.CSS_SELECTOR, css)
            driver.execute_script("arguments[0].scrollIntoView({block:'center'});", cb)
            if not cb.is_selected():
                driver.execute_script("arguments[0].click();", cb)
            return True
        except Exception:
            pass
    return False


def _click_search(driver):
    candidates = [
        (By.XPATH, "//button[contains(., 'Paieška')]"),
        (By.XPATH, "//input[@type='submit' and contains(@value, 'Paieška')]") ,
        (By.CSS_SELECTOR, "button[type='submit']"),
    ]
    for by, sel in candidates:
        try:
            _safe_click(driver, by, sel, timeout=8)
            time.sleep(0.8)
            return True
        except Exception:
            pass
    return False


def _parse_news_rows(driver):
    rows = []
    selectors = ["table tbody tr", "div.table-responsive table tbody tr", ".table tbody tr", "table tr"]
    table_rows = []
    for sel in selectors:
        try:
            els = driver.find_elements(By.CSS_SELECTOR, sel)
            els = [e for e in els if (e.text or "").strip()]
            if len(els) >= 5:
                table_rows = els
                break
        except Exception:
            pass

    if not table_rows:
        return rows

    for tr in table_rows:
        try:
            tds = tr.find_elements(By.CSS_SELECTOR, "td")
            if not tds:
                continue

            link = ""
            title = ""
            try:
                a = tr.find_element(By.CSS_SELECTOR, "a")
                link = a.get_attribute("href") or ""
                title = (a.text or "").strip()
            except Exception:
                title = (tds[0].text if tds else tr.text).strip()

            day_txt = (tds[0].text or "").strip() if len(tds) >= 1 else ""
            time_txt = (tds[1].text or "").strip() if len(tds) >= 2 else ""

            company = ""
            for cand_idx in [3, 4, 5, 2]:
                if len(tds) > cand_idx:
                    company = (tds[cand_idx].text or "").strip()
                    if company:
                        break

            exchange = ""
            lang = ""
            for cand_idx in [6, 7, 5]:
                if len(tds) > cand_idx:
                    maybe = (tds[cand_idx].text or "").strip()
                    if maybe in {"VLN", "RIG", "TAL"}:
                        exchange = maybe
                    if maybe.lower() in {"lt", "lv", "et", "en"}:
                        lang = maybe.lower()

            rows.append({
                "Diena": day_txt,
                "Laikas": time_txt,
                "Nasdaq_antraštė": title,
                "Nasdaq_nuoroda": link,
                "Nasdaq_bendrovė": company,
                "Birža": exchange,
                "Kalba": lang,
            })
        except Exception:
            continue
    return rows


def _nasdaq_dt(row) -> pd.Timestamp:
    d = str(row.get("Diena", "")).strip()
    t = str(row.get("Laikas", "")).strip()
    s = f"{d} {t}".strip()
    return pd.to_datetime(s, errors="coerce")


def scrape_nasdaq_vilnius_news_with_full_text(start_date: date, end_date: date, progress=None) -> pd.DataFrame:
    if progress:
        progress("Nasdaq Baltic: renkami Vilniaus pranešimai ir pilni tekstai...")
    driver = _init_driver()
    try:
        driver.get(NASDAQ_NEWS_URL)
        WebDriverWait(driver, 25).until(lambda d: d.execute_script("return document.readyState") == "complete")
        _try_accept_cookies(driver)

        ok_vln = _tick_vilnius_checkbox(driver)
        if progress and not ok_vln:
            progress("Nasdaq: nepavyko patikimai pažymėti 'Vilnius' varnelės.")

        _set_date_input(driver, "Nuo", start_date.strftime("%Y-%m-%d"))
        _set_date_input(driver, "Iki", end_date.strftime("%Y-%m-%d"))
        _click_search(driver)
        time.sleep(1.2)

        items = _parse_news_rows(driver)
        df_n = pd.DataFrame(items)
        if df_n.empty:
            return pd.DataFrame(columns=[
                "Diena", "Laikas", "Nasdaq_antraštė", "Nasdaq_nuoroda", "Nasdaq_bendrovė", "Birža", "Kalba",
                "Nasdaq_pilna_antraštė", "Nasdaq_pilnas_tekstas", "__dt",
            ])

        df_n["__dt"] = df_n.apply(_nasdaq_dt, axis=1)
        cache = {}
        urls = df_n["Nasdaq_nuoroda"].fillna("").astype(str).unique().tolist()
        urls = [u.strip() for u in urls if u and u.strip().lower().startswith("http")]

        for url in urls:
            try:
                t, c = _open_new_tab_and_get(driver, url, timeout=25)
                cache[url] = (t or "", c or "")
            except Exception:
                cache[url] = ("", "")

        def _get_cached_title(row):
            u = (row.get("Nasdaq_nuoroda") or "").strip()
            t = cache.get(u, ("", ""))[0]
            return t if t else (row.get("Nasdaq_antraštė") or "")

        def _get_cached_text(row):
            u = (row.get("Nasdaq_nuoroda") or "").strip()
            return cache.get(u, ("", ""))[1]

        df_n["Nasdaq_pilna_antraštė"] = df_n.apply(_get_cached_title, axis=1)
        df_n["Nasdaq_pilnas_tekstas"] = df_n.apply(_get_cached_text, axis=1)
        return df_n
    finally:
        driver.quit()


def build_nasdaq_map_for_companies(df_first_north: pd.DataFrame, df_nasdaq_news: pd.DataFrame, max_items=5) -> dict:
    out = {}
    if df_nasdaq_news is None or df_nasdaq_news.empty:
        for b in df_first_north["Bendrovė"].dropna().unique():
            out[b] = ""
        return out

    news = df_nasdaq_news.copy()
    news["__title"] = news["Nasdaq_antraštė"].fillna("").astype(str)
    news["__company"] = news["Nasdaq_bendrovė"].fillna("").astype(str)

    for bendrove in df_first_north["Bendrovė"].dropna().unique():
        hits = []
        for _, r in news.iterrows():
            title = r["__title"]
            comp = r["__company"]
            if atitinka(bendrove, title) or atitinka(bendrove, comp):
                url = (r.get("Nasdaq_nuoroda") or "").strip()
                t = (r.get("Nasdaq_antraštė") or "").strip()
                if not t:
                    continue
                if url:
                    hits.append(f'<a href="{url}" target="_blank">{t}</a>')
                else:
                    hits.append(t)

        seen = set()
        hits_unique = []
        for h in hits:
            key = re.sub(r"\s+", " ", re.sub(r"<.*?>", "", h)).strip().lower()
            if key and key not in seen:
                seen.add(key)
                hits_unique.append(h)
        out[bendrove] = "\n".join(hits_unique[:max_items])
    return out


def _to_num(series: pd.Series) -> pd.Series:
    return pd.to_numeric(series, errors="coerce").fillna(0)


def filter_traded_or_has_news(df_fn: pd.DataFrame) -> pd.DataFrame:
    apyv = _to_num(df_fn.get("Apyvarta", pd.Series([0] * len(df_fn))))
    sand = _to_num(df_fn.get("Sand.", pd.Series([0] * len(df_fn))))
    kiek = _to_num(df_fn.get("Kiekis", pd.Series([0] * len(df_fn))))
    traded = (apyv > 0) | (sand > 0) | (kiek > 0)
    news_txt = df_fn.get("Nasdaq pranešimai", pd.Series([""] * len(df_fn))).fillna("").astype(str).str.strip()
    has_news = news_txt != ""
    return df_fn[traded | has_news].copy()


def spalvinti_pokycio_abs_gradienta(col):
    """
    Pok.% stulpelio spalvinimas tik labiausiai išsiskiriančioms reikšmėms.

    Logika:
    - vidurinės reikšmės tarp Q25 ir Q75 neakcentuojamos;
    - didesni teigiami pokyčiai spalvinami švelniu žaliu gradientu;
    - didesni neigiami pokyčiai spalvinami švelniu raudonu gradientu;
    - gradientas skaičiuojamas pagal konkrečioje lentelėje esančias reikšmes.
    """
    s = pd.Series(col).astype(str)
    s = (
        s.str.replace("−", "-", regex=False)   # unicode minus
         .str.replace("–", "-", regex=False)
         .str.replace("%", "", regex=False)
         .str.replace(",", ".", regex=False)
         .str.strip()
    )
    col_num = pd.to_numeric(s, errors="coerce")
    valid = col_num.dropna()

    if valid.empty:
        return [""] * len(col_num)

    q25 = valid.quantile(0.25)
    q75 = valid.quantile(0.75)
    min_val = valid.min()
    max_val = valid.max()

    def _interp_hex(start_hex, end_hex, intensity):
        intensity = max(0, min(float(intensity), 1))
        start_rgb = mcolors.to_rgb(start_hex)
        end_rgb = mcolors.to_rgb(end_hex)
        rgb = tuple(
            start_rgb[i] + (end_rgb[i] - start_rgb[i]) * intensity
            for i in range(3)
        )
        return mcolors.to_hex(rgb)

    styles = []
    eps = 1e-9

    for v in col_num:
        if pd.isna(v):
            styles.append("")
            continue

        # Vidurinės reikšmės neakcentuojamos.
        if q25 < v < q75:
            styles.append("")
            continue

        if v > 0 and max_val > q75:
            raw = (v - q75) / max(max_val - q75, eps)
            intensity = min(max(raw, 0), 1)
            bg = _interp_hex("#f4fbf4", "#9bd29b", intensity)
            color = "#12351d"

        elif v < 0 and min_val < q25:
            raw = (q25 - v) / max(q25 - min_val, eps)
            intensity = min(max(raw, 0), 1)
            bg = _interp_hex("#fbf4f4", "#e09a9a", intensity)
            color = "#4a1111"

        else:
            styles.append("")
            continue

        font_weight = 500 + int(intensity * 250)
        styles.append(
            f"background-color: {bg} !important; "
            f"color: {color} !important; "
            f"font-weight: {font_weight} !important;"
        )

    return styles
def spalvinti_izvalga(val):
    spalva = IZVALGU_SPALVOS.get(val, "")
    return f"background-color: {spalva}; font-weight: bold" if spalva else ""


def render_lentele(df_: pd.DataFrame, caption: str):
    df_ = df_.copy()
    if "Pok.%" in df_.columns:
        df_ = df_.sort_values(by="Pok.%", key=lambda x: pd.to_numeric(x, errors="coerce").abs(), ascending=False)
    cols = [
        "Trumpinys", "Bendrovė", "Atid.", "Paskutinė kaina", "Pok.%", "Apyvarta", "Kiekis",
        "Sand.", "Kategorija", "Naujiena", "Verslo žinios", "Įžvalgos",
    ]
    for c in cols:
        if c not in df_.columns:
            df_[c] = ""
    df_ = df_[cols].copy()
    # Paliekame Pok.% kaip skaitinį stulpelį, kad Styler.apply galėtų patikimai spalvinti.
    # Rodymo formatavimas daromas žemiau per .format({"Pok.%": "{:.2f}"}).
    df_["Pok.%"] = pd.to_numeric(df_["Pok.%"], errors="coerce")

    return (
        df_.style
        .set_caption(caption)
        .set_table_styles([
            {"selector": "caption", "props": [("caption-side", "top"), ("font-weight", "bold"), ("font-size", "14px"), ("color", "#333"), ("padding", "8px")]},
            {"selector": "th", "props": [("background-color", "#f2f2f2"), ("font-weight", "bold"), ("text-align", "center")]},
            {"selector": "td", "props": [("text-align", "left"), ("font-size", "12px")]},
            {"selector": "tbody tr:nth-child(even) td", "props": [("background-color", "#fafafa")]},
            {"selector": "tbody tr:nth-child(odd) td", "props": [("background-color", "#ffffff")]},
        ])
        .format({"Atid.": "{:.2f}", "Paskutinė kaina": "{:.2f}", "Pok.%": "{:.2f}", "Apyvarta": "{:.2f}", "Kiekis": "{:.0f}", "Sand.": "{:.0f}"})
        .apply(spalvinti_pokycio_abs_gradienta, subset=["Pok.%"])
        .map(spalvinti_izvalga, subset=["Įžvalgos"])
        .hide(axis="index")
        .set_properties(subset=["Naujiena", "Verslo žinios", "Įžvalgos"], **{"white-space": "pre-line"})
    )


def render_first_north(df_: pd.DataFrame, caption: str):
    df_ = df_.copy()
    if "Pok.%" in df_.columns:
        df_ = df_.sort_values(by="Pok.%", key=lambda x: pd.to_numeric(x, errors="coerce").abs(), ascending=False)
    cols = [
        "Trumpinys", "Bendrovė", "Atid.", "Paskutinė kaina", "Pok.%", "Apyvarta", "Kiekis",
        "Sand.", "Sąrašas/segmentas", "Naujiena", "Verslo žinios",
    ]
    for c in cols:
        if c not in df_.columns:
            df_[c] = ""
    df_ = df_[cols].copy()
    # Paliekame Pok.% kaip skaitinį stulpelį, kad Styler.apply galėtų patikimai spalvinti.
    # Rodymo formatavimas daromas žemiau per .format({"Pok.%": "{:.2f}"}).
    df_["Pok.%"] = pd.to_numeric(df_["Pok.%"], errors="coerce")

    return (
        df_.style
        .set_caption(caption)
        .set_table_styles([
            {"selector": "caption", "props": [("caption-side", "top"), ("font-weight", "bold"), ("font-size", "14px"), ("color", "#333"), ("padding", "8px")]},
            {"selector": "th", "props": [("background-color", "#f2f2f2"), ("font-weight", "bold"), ("text-align", "center")]},
            {"selector": "td", "props": [("text-align", "left"), ("font-size", "12px")]},
            {"selector": "tbody tr:nth-child(even) td", "props": [("background-color", "#fafafa")]},
            {"selector": "tbody tr:nth-child(odd) td", "props": [("background-color", "#ffffff")]},
        ])
        .format({"Atid.": "{:.2f}", "Paskutinė kaina": "{:.2f}", "Pok.%": "{:.2f}", "Apyvarta": "{:.2f}", "Kiekis": "{:.0f}", "Sand.": "{:.0f}"})
        .apply(spalvinti_pokycio_abs_gradienta, subset=["Pok.%"])
        .hide(axis="index")
        .set_properties(subset=["Naujiena", "Verslo žinios"], **{"white-space": "pre-line"})
    )


def ivertink_izvalga(row):
    if abs(row.get("Pok.%", 0)) > 3 and row.get("Apyvarta", 0) > 100000 and row.get("Kiekis", 0) > 20000:
        return "🔥 Staigus aktyvumas su didele apimtimi"
    elif abs(row.get("Pok.%", 0)) > 3 and row.get("Apyvarta", 0) > 50000 and row.get("Kiekis", 0) > 10000 and row.get("Sand.", 0) > 50:
        return "🚨 Didelis poveikis rinkai"
    elif abs(row.get("Pok.%", 0)) > 2 and row.get("Apyvarta", 0) < 500 and row.get("Kiekis", 0) < 1000 and row.get("Sand.", 0) <= 5:
        return "⚠️ Mažas likvidumas + kainos pokytis"
    elif abs(row.get("Pok.%", 0)) < 1 and row.get("Apyvarta", 0) > 100000 and row.get("Sand.", 0) > 100:
        return "🔍 Didelė apyvarta be kainos pokyčio"
    elif row.get("Sand.", 0) > 150 and abs(row.get("Pok.%", 0)) < 0.5:
        return "🔁 Aktyvumas be kainos pokyčio"
    return ""


def sujungti_naujienas_keli(df_imones: pd.DataFrame, df_news: pd.DataFrame) -> pd.DataFrame:
    df_out = df_imones.copy()
    df_out["Bendrovė_norm"] = df_out["Bendrovė"].astype(str).map(normalize)
    if df_news is None or df_news.empty:
        df_out["Naujiena"] = ""
        df_out["Kategorija"] = ""
        return df_out

    news_keys = df_news["Bendrovė_norm"].dropna().unique().tolist()
    naujienos_list, kategorijos_list = [], []

    for _, row in df_out.iterrows():
        key = row["Bendrovė_norm"]
        candidates = []
        for nk in news_keys:
            if not nk:
                continue
            if key and (key in nk or nk in key or SequenceMatcher(None, key, nk).ratio() >= 0.80):
                candidates.append(nk)

        if candidates:
            subset = df_news[df_news["Bendrovė_norm"].isin(candidates)].copy()
            joined_news = "\n".join(subset["Naujiena"].tolist())
            seen = set()
            ordered_cats = [c for c in subset["Kategorija"].tolist() if not (c in seen or seen.add(c))]
            joined_cats = ", ".join([c for c in ordered_cats if c])
        else:
            joined_news = ""
            joined_cats = ""

        naujienos_list.append(joined_news)
        kategorijos_list.append(joined_cats)

    df_out["Naujiena"] = naujienos_list
    df_out["Kategorija"] = kategorijos_list
    return df_out


def _news_dedup_key(url: str, title: str, text: str) -> str:
    url = (url or "").strip().lower()
    if url:
        return url
    base = (normalize(title or "") + "||" + normalize((text or "")[:200]))
    return hashlib.sha1(base.encode("utf-8")).hexdigest()


def sudeti_visas_naujienas_distinct(df_imones: pd.DataFrame, df_crib: pd.DataFrame, df_vz_raw: pd.DataFrame, df_nasdaq_raw: pd.DataFrame) -> pd.DataFrame:
    imones_df = df_imones[["Bendrovė"]].dropna().drop_duplicates().copy()
    imones_df["Bendrovė_norm"] = imones_df["Bendrovė"].astype(str).map(normalize)

    crib = df_crib.copy() if df_crib is not None and not df_crib.empty else pd.DataFrame()
    if not crib.empty and "Bendrovė_norm" not in crib.columns:
        crib["Bendrovė_norm"] = crib["Bendrovė"].astype(str).map(normalize)

    vz_raw = df_vz_raw.copy() if df_vz_raw is not None and not df_vz_raw.empty else pd.DataFrame()
    nasdaq_raw = df_nasdaq_raw.copy() if df_nasdaq_raw is not None and not df_nasdaq_raw.empty else pd.DataFrame()

    out_rows = []
    for _, im in imones_df.iterrows():
        bend = im["Bendrovė"]
        key = im["Bendrovė_norm"]
        seen_keys = set()

        if not crib.empty and key:
            nk_list = [nk for nk in crib["Bendrovė_norm"].dropna().unique()
                       if (key in nk or nk in key or SequenceMatcher(None, key, nk).ratio() >= 0.80)]
            if nk_list:
                sub = crib[crib["Bendrovė_norm"].isin(nk_list)].copy().sort_values("Published_dt", ascending=False)
                for _, r in sub.iterrows():
                    t = str(r.get("Pilna_antraštė", "")).strip()
                    txt = str(r.get("Pilnas_tekstas", "")).strip()
                    url = (r.get("Nuoroda", "") or "").strip()
                    k = _news_dedup_key(url, t, txt)
                    if k in seen_keys:
                        continue
                    seen_keys.add(k)
                    label = ""
                    if t:
                        label += f"<strong>{t}</strong>\n"
                    if txt:
                        label += f"{txt}\n"
                    if url:
                        label += f'\nŠaltinis: <a href="{url}" target="_blank">{url}</a>'
                    out_rows.append({"Bendrovė": bend, "Kategorija": r.get("Kategorija", ""), "Data": pd.to_datetime(r.get("Published_dt", None), errors="coerce"), "Turinys": label})

        if not vz_raw.empty:
            matches = vz_raw[vz_raw["Antraštė"].apply(lambda s: atitinka(bend, s))]
            if not matches.empty:
                matches = matches.sort_values("Data", ascending=False)
                for _, r in matches.iterrows():
                    t = str(r.get("Antraštė", "")).strip()
                    txt = str(r.get("Pilnas_tekstas", "")).strip()
                    url = (r.get("Nuoroda", "") or "").strip()
                    k = _news_dedup_key(url, t, txt)
                    if k in seen_keys:
                        continue
                    seen_keys.add(k)
                    label = ""
                    if t:
                        label += f"<strong>{t}</strong>\n"
                    if txt:
                        label += f"{txt}\n"
                    if url:
                        label += f'\nŠaltinis: <a href="{url}" target="_blank">{url}</a>'
                    out_rows.append({"Bendrovė": bend, "Kategorija": "Verslo žinios", "Data": pd.to_datetime(r.get("Data", None), errors="coerce"), "Turinys": label})

        if not nasdaq_raw.empty:
            sub = nasdaq_raw[
                nasdaq_raw["Nasdaq_antraštė"].apply(lambda s: atitinka(bend, str(s))) |
                nasdaq_raw["Nasdaq_bendrovė"].apply(lambda s: atitinka(bend, str(s)))
            ].copy()
            if not sub.empty:
                sub = sub.sort_values("__dt", ascending=False)
                for _, r in sub.iterrows():
                    t = str(r.get("Nasdaq_pilna_antraštė", "") or r.get("Nasdaq_antraštė", "")).strip()
                    txt = str(r.get("Nasdaq_pilnas_tekstas", "")).strip()
                    url = (r.get("Nasdaq_nuoroda", "") or "").strip()
                    k = _news_dedup_key(url, t, txt)
                    if k in seen_keys:
                        continue
                    seen_keys.add(k)
                    label = ""
                    if t:
                        label += f"<strong>{t}</strong>\n"
                    if txt:
                        label += f"{txt}\n"
                    if url:
                        label += f'\nŠaltinis: <a href="{url}" target="_blank">{url}</a>'
                    out_rows.append({"Bendrovė": bend, "Kategorija": "Nasdaq Baltic (Vilnius)", "Data": pd.to_datetime(r.get("__dt", None), errors="coerce"), "Turinys": label})

    df_all = pd.DataFrame(out_rows)
    if not df_all.empty:
        df_all = df_all.sort_values(["Bendrovė", "Data"], ascending=[True, False]).reset_index(drop=True)
        df_all["Data"] = df_all["Data"].apply(lambda x: "" if pd.isna(x) else pd.to_datetime(x).strftime("%Y-%m-%d %H:%M"))
    else:
        df_all = pd.DataFrame(columns=["Bendrovė", "Kategorija", "Data", "Turinys"])
    return df_all


def render_visos_naujienos(df_all: pd.DataFrame, caption="Visos skirtingos naujienos pagal bendrovę"):
    if df_all is None or df_all.empty:
        df_all = pd.DataFrame([{"Bendrovė": "—", "Kategorija": "", "Data": "", "Turinys": "Naujienų nerasta šiame periode."}])
    return (
        df_all.style
        .set_caption(caption)
        .set_table_styles([
            {"selector": "caption", "props": [("caption-side", "top"), ("font-weight", "bold"), ("font-size", "14px"), ("color", "#333"), ("padding", "8px")]},
            {"selector": "th", "props": [("background-color", "#f2f2f2"), ("font-weight", "bold"), ("text-align", "left")]},
            {"selector": "td", "props": [("text-align", "left"), ("font-size", "12px")]},
        ])
        .hide(axis="index")
        .set_properties(subset=["Turinys"], **{"white-space": "pre-line"})
    )


def build_traders_html_section(traders_df: pd.DataFrame, allowed_tickers) -> str:
    """Sukuria pilnos HTML ataskaitos Traders.lt komentarų skyrių."""
    if traders_df is None or traders_df.empty:
        return """
        <section class=\"traders-section\">
            <h1>💬 Traders.lt diskusijos</h1>
            <p class=\"traders-note\">Pasirinktam laikotarpiui ataskaitos bendrovių komentarų nėra.</p>
        </section>
        """

    posts = traders_df.copy()
    posts["published_at"] = pd.to_datetime(posts.get("published_at"), errors="coerce")
    allowed = {str(value).upper() for value in allowed_tickers if pd.notna(value)}
    posts = posts[
        posts["company"].astype(str).str.upper().isin(allowed)
        & posts["published_at"].notna()
    ].sort_values(["company", "published_at"])

    if posts.empty:
        return """
        <section class=\"traders-section\">
            <h1>💬 Traders.lt diskusijos</h1>
            <p class=\"traders-note\">Pasirinktam laikotarpiui ataskaitos bendrovių komentarų nėra.</p>
        </section>
        """

    groups = []
    for ticker, company_posts in posts.groupby("company", sort=True):
        cards = []
        for _, post in company_posts.iterrows():
            meta = str(post.get("title", "")).split("|||")
            topic = meta[0] if meta else str(post.get("title", ""))
            author, status, location, messages = (meta[1:] + ["", "", "", ""])[:4]
            profile = " · ".join(
                str(value) for value in [author, status, location, messages] if str(value).strip()
            )
            moment = post["published_at"].strftime("%Y-%m-%d %H:%M")
            url = escape(str(post.get("url", "")), quote=True)
            topic_html = escape(str(topic))
            heading = (
                f'<a href="{url}" target="_blank" rel="noopener">{topic_html}</a>'
                if url else topic_html
            )
            profile_html = f'<div class="traders-profile">👤 {escape(profile)}</div>' if profile else ""
            content = escape(str(post.get("content", ""))).replace("\n", "<br>")
            cards.append(
                f'<article class="traders-post"><div class="traders-post-head">'
                f'<strong>{moment}</strong> · {heading}</div>{profile_html}'
                f'<div class="traders-content">{content}</div></article>'
            )
        groups.append(
            f'<section class="traders-company"><h2>{escape(str(ticker))} '
            f'<span>({len(company_posts)} komentarai)</span></h2>{"".join(cards)}</section>'
        )

    return (
        '<section class="traders-section"><h1>💬 Traders.lt diskusijos</h1>'
        '<p class="traders-note">Neoficialūs investuotojų komentarai; tai nėra bendrovių pranešimai ar investavimo rekomendacijos.</p>'
        f'{"".join(groups)}</section>'
    )


def build_html_report(styled_akcijos, styled_obligacijos, styled_first_north, styled_visos, traders_html="") -> str:
    return f"""
<!DOCTYPE html>
<html lang="lt">
<head>
    <meta charset="UTF-8">
    <title>Rinkos ataskaita</title>
    <style>
        body {{ font-family: Arial, sans-serif; margin: 20px; }}
        table {{ border-collapse: collapse; width: 100%; margin-bottom: 25px; }}
        th, td {{ border: 1px solid #ddd; padding: 6px; vertical-align: top; }}
        a {{ color: #0645ad; }}
        .traders-section {{ margin-top: 34px; }}
        .traders-section h1 {{ color: #12345a; }}
        .traders-note {{ color: #5c6673; font-size: 13px; }}
        .traders-company {{ margin: 25px 0; }}
        .traders-company h2 {{ color: #12345a; border-bottom: 2px solid #cbd8e6; padding-bottom: 7px; }}
        .traders-company h2 span {{ color: #697586; font-size: 14px; font-weight: normal; }}
        .traders-post {{ border: 1px solid #dce3ea; border-radius: 8px; padding: 14px; margin: 10px 0; }}
        .traders-post-head {{ color: #1e293b; margin-bottom: 6px; }}
        .traders-profile {{ color: #697586; font-size: 13px; margin-bottom: 12px; }}
        .traders-content {{ line-height: 1.55; white-space: normal; }}
    </style>
</head>
<body>
    {styled_akcijos.to_html()}
    <br><hr><br>
    {styled_obligacijos.to_html()}
    <br><hr><br>
    {styled_first_north.to_html()}
    <br><hr><br>
    {styled_visos.to_html()}
    <br><hr><br>
    {traders_html}
</body>
</html>
"""



def _date_from_any(value):
    """Paverčia įvairias datos reikšmes į date arba None."""
    if value is None or pd.isna(value):
        return None
    try:
        return pd.to_datetime(value, errors="coerce").date()
    except Exception:
        return None


def _source_has_successful_scrape_covering(source: str, start_date: date, end_date: date) -> bool:
    """
    Patikrina market_news_scrape_log, ar pasirinktas intervalas jau buvo scrapintas.
    Tai svarbu ir tais atvejais, kai tam laikotarpiui naujienų nebuvo: tada DB įrašų nėra,
    bet logas leidžia nebescrapinti to paties intervalo vėl ir vėl.
    """
    try:
        url = _supabase_rest_url("market_news_scrape_log")
        params = {
            "select": "date_from,date_to,status",
            "source": f"eq.{source}",
            "status": "eq.success",
            "date_from": f"lte.{start_date}",
            "date_to": f"gte.{end_date}",
            "limit": "1",
        }
        with _http_client() as client:
            response = client.get(url, headers=_supabase_headers(), params=params)
            response.raise_for_status()
            data = response.json() or []
        return len(data) > 0
    except Exception:
        # Jei logų patikrinti nepavyko, geriau nesustabdyti ataskaitos ir naudoti atsarginę logiką.
        return False


def _source_has_recent_successful_scrape(source: str, start_date: date, end_date: date, max_age_hours: int = 6) -> bool:
    """
    Patikrina, ar gyvas laikotarpis neseniai jau buvo scrapintas.
    Naudojamas tam, kad spaudžiant tas pačias datas programa neitų scrapinti kiekvieną kartą.

    Reikalinga, kad market_news_scrape_log lentelėje būtų created_at stulpelis
    su Supabase default now(). Jei created_at nėra, funkcija saugiai grąžina False.
    """
    try:
        cutoff = (datetime.now() - timedelta(hours=max_age_hours)).isoformat()
        url = _supabase_rest_url("market_news_scrape_log")
        params = {
            "select": "date_from,date_to,status,created_at",
            "source": f"eq.{source}",
            "status": "eq.success",
            "date_from": f"lte.{start_date}",
            "date_to": f"gte.{end_date}",
            "created_at": f"gte.{cutoff}",
            "order": "created_at.desc",
            "limit": "1",
        }
        with _http_client() as client:
            response = client.get(url, headers=_supabase_headers(), params=params)
            response.raise_for_status()
            data = response.json() or []
        return len(data) > 0
    except Exception:
        return False


def _normalize_cached_news_columns(df_cached: pd.DataFrame, source: str) -> pd.DataFrame:
    """Supabase stulpelius paverčia į seną struktūrą, kurios laukia ataskaitos logika."""
    if df_cached is None or df_cached.empty:
        if source == "crib":
            return pd.DataFrame(columns=[
                "Bendrovė", "Bendrovė_norm", "Kategorija", "Naujiena", "Published_dt",
                "Nuoroda", "Pilna_antraštė", "Pilnas_tekstas",
            ])
        if source == "vz":
            return pd.DataFrame(columns=["Antraštė", "Nuoroda", "Data", "Pilnas_tekstas"])
        if source == "nasdaq":
            return pd.DataFrame(columns=[
                "Nasdaq_bendrovė", "Nasdaq_antraštė", "Nasdaq_pilna_antraštė",
                "Nasdaq_nuoroda", "Nasdaq_pilnas_tekstas", "__dt",
            ])
        return pd.DataFrame()

    df = df_cached.copy()

    if source == "crib" and "source" in df.columns:
        df = df.rename(columns={
            "company": "Bendrovė",
            "company_norm": "Bendrovė_norm",
            "category": "Kategorija",
            "title": "Pilna_antraštė",
            "url": "Nuoroda",
            "published_at": "Published_dt",
            "content": "Pilnas_tekstas",
        })
        df["Published_dt"] = pd.to_datetime(df.get("Published_dt"), errors="coerce")
        df["Naujiena"] = df.apply(
            lambda r: (
                f'<a href="{r.get("Nuoroda", "")}" target="_blank">'
                f'{pd.to_datetime(r.get("Published_dt")).strftime("%Y-%m-%d %H:%M")} – {r.get("Pilna_antraštė", "")}</a>'
                if str(r.get("Nuoroda", "")).strip() and pd.notna(r.get("Published_dt"))
                else str(r.get("Pilna_antraštė", ""))
            ),
            axis=1,
        )
        if "Bendrovė_norm" not in df.columns or df["Bendrovė_norm"].fillna("").eq("").all():
            df["Bendrovė_norm"] = df["Bendrovė"].astype(str).map(normalize)
        return df

    if source == "vz" and "source" in df.columns:
        df = df.rename(columns={
            "title": "Antraštė",
            "url": "Nuoroda",
            "published_at": "Data",
            "content": "Pilnas_tekstas",
        })
        df["Data"] = pd.to_datetime(df.get("Data"), errors="coerce").dt.date
        return df

    if source == "nasdaq" and "source" in df.columns:
        df = df.rename(columns={
            "company": "Nasdaq_bendrovė",
            "title": "Nasdaq_pilna_antraštė",
            "url": "Nasdaq_nuoroda",
            "published_at": "__dt",
            "content": "Nasdaq_pilnas_tekstas",
        })
        df["Nasdaq_antraštė"] = df["Nasdaq_pilna_antraštė"].fillna("")
        df["__dt"] = pd.to_datetime(df.get("__dt"), errors="coerce")
        return df

    return df


def _load_cached_news_normalized(source: str, start_date: date, end_date: date) -> pd.DataFrame:
    cached = load_news_df(source, start_date, end_date)
    return _normalize_cached_news_columns(cached, source)


def _merge_and_dedup_news(existing: pd.DataFrame, fresh: pd.DataFrame, source: str) -> pd.DataFrame:
    frames = [x for x in [existing, fresh] if x is not None and not x.empty]
    if not frames:
        return _normalize_cached_news_columns(pd.DataFrame(), source)
    out = pd.concat(frames, ignore_index=True)
    if source == "crib":
        if "Nuoroda" in out.columns:
            out = out.drop_duplicates(subset=["Nuoroda"], keep="last")
        else:
            out = out.drop_duplicates()
        if "Published_dt" in out.columns:
            out["Published_dt"] = pd.to_datetime(out["Published_dt"], errors="coerce")
            out = out.sort_values("Published_dt", ascending=False)
    elif source == "vz":
        if "Nuoroda" in out.columns:
            out = out.drop_duplicates(subset=["Nuoroda"], keep="last")
        else:
            out = out.drop_duplicates()
        if "Data" in out.columns:
            out["Data"] = pd.to_datetime(out["Data"], errors="coerce").dt.date
            out = out.sort_values("Data", ascending=False)
    return out.reset_index(drop=True)


def _scrape_news_source(source: str, scrape_func, start_date: date, end_date: date, df_stat: pd.DataFrame = None, progress=None) -> pd.DataFrame:
    """Paleidzia atitinkamo saltinio scraperi ir grazina jo DataFrame."""
    if source == "vz":
        _, fresh = scrape_func(start_date, end_date, df_stat, progress=progress)
        return fresh
    return scrape_func(start_date, end_date, progress=progress)




def _vz_scrape_cutoff_date() -> date:
    """VŽ naujienas leidžiame scrapinti tik už paskutines 14 dienų."""
    return date.today() - timedelta(days=14)


def _can_scrape_vz_period(period_start: date, period_end: date) -> bool:
    """True, jei bent dalis periodo patenka į paskutines 14 dienų."""
    return period_end >= _vz_scrape_cutoff_date()

def get_news_with_supabase_cache(source: str, start_date: date, end_date: date, scrape_func=None, df_stat: pd.DataFrame = None, progress=None) -> pd.DataFrame:
    """
    DB-only naujienų logika ataskaitos generavimui.

    Svarbu:
    - Ataskaitos generavimo metu NIEKADA neinama į CRIB ar VŽ scraperius.
    - CRIB/VŽ naujienos imamos tik iš Supabase `market_news` lentelės.
    - Nauji CRIB pranešimai į DB įrašomi tik per atskirą mygtuką
      „Atnaujinti duomenis“ (`crib_update.update_crib_news`).
    - Jei pasirinktam laikotarpiui DB nėra įrašų, grąžinamas tuščias DataFrame,
      o ataskaita tiesiog nerodys naujienų tame periode.

    Parametrai `scrape_func`, `df_stat`, `progress` palikti dėl suderinamumo su
    esamais `generate_report(...)` kvietimais.
    """
    if start_date is None or end_date is None:
        return _normalize_cached_news_columns(pd.DataFrame(), source)

    if progress:
        progress(f"{source.upper()}: naujienos kraunamos iš Supabase DB...")

    cached_raw = load_news_df(source, start_date, end_date)
    return _normalize_cached_news_columns(cached_raw, source)


def build_vz_map_from_df(vz_df: pd.DataFrame, df_stat: pd.DataFrame) -> dict:
    """Sukuria bendrovė -> VŽ nuoroda žemėlapį tiek iš šviežio scrape, tiek iš Supabase struktūros."""
    vz_map = {}
    if vz_df is None or vz_df.empty:
        for imone in df_stat["Bendrovė"].dropna().unique():
            vz_map[imone] = ""
        return vz_map

    title_col = "Antraštė" if "Antraštė" in vz_df.columns else "title"
    url_col = "Nuoroda" if "Nuoroda" in vz_df.columns else "url"

    for imone in df_stat["Bendrovė"].dropna().unique():
        found = ""
        for _, row in vz_df.iterrows():
            title = row.get(title_col, "")
            url = row.get(url_col, "")
            if atitinka(imone, title):
                found = f'<a href="{url}" target="_blank">{title}</a>' if str(url).strip() else str(title)
                break
        vz_map[imone] = found
    return vz_map

def generate_report(excel_file, filename: str, start_date: date = None, end_date: date = None, progress=None) -> dict:
    if progress:
        progress("Statistics: nuskaitomas Excel failas...")

    df = pd.read_excel(excel_file, sheet_name="VLN")

    file_start, file_end = extract_dates_from_filename(filename)
    start_date = start_date or file_start
    end_date = end_date or file_end

    if start_date is None or end_date is None:
        raise ValueError(
            "Nepavyko nustatyti laikotarpio. Pasirinkite datas rankiniu būdu "
            "arba naudokite failo pavadinimą su YYYYMMDD_YYYYMMDD."
        )

    # Antraštė visada pagal realiai pasirinktą / perduotą laikotarpį.
    caption = f"Rinkos apžvalga ({start_date} – {end_date})"

    if progress:
        progress("Tikrinama Supabase naujienų bazė...")

    # CRIB = Nasdaq / emitentų pranešimai iš CRIB. Naudojame DB cache ir scrapiname tik trūkstamą dalį.
    df_news = get_news_with_supabase_cache(
        "crib",
        start_date,
        end_date,
        scrape_crib_dom_lt,
        progress=progress,
    )

    # VŽ straipsniai. Taip pat naudojame DB cache ir scrapiname tik trūkstamą dalį.
    vz_df = get_news_with_supabase_cache(
        "vz",
        start_date,
        end_date,
        vz_scrape_full,
        df_stat=df,
        progress=progress,
    )
    vz_map = build_vz_map_from_df(vz_df, df)

    # Nasdaq Baltic yra atskiras šaltinis First North pranešimams, kurių CRIB dažnai neturi.
    df_nasdaq = get_news_with_supabase_cache("nasdaq", start_date, end_date, progress=progress)

    df_exchange_notices = df_news.copy()
    if df_nasdaq is not None and not df_nasdaq.empty:
        nasdaq_for_table = pd.DataFrame({
            "Bendrovė": df_nasdaq.get("Nasdaq_bendrovė", ""),
            "Bendrovė_norm": df_nasdaq.get("Nasdaq_bendrovė", "").astype(str).map(normalize),
            "Kategorija": "Nasdaq Baltic (įskaitant First North)",
            "Published_dt": df_nasdaq.get("__dt"),
            "Nuoroda": df_nasdaq.get("Nasdaq_nuoroda", ""),
            "Pilna_antraštė": df_nasdaq.get("Nasdaq_pilna_antraštė", ""),
            "Pilnas_tekstas": df_nasdaq.get("Nasdaq_pilnas_tekstas", ""),
        })
        nasdaq_for_table["Naujiena"] = nasdaq_for_table.apply(
            lambda r: (
                f'<a href="{r["Nuoroda"]}" target="_blank">'
                f'{pd.to_datetime(r["Published_dt"]).strftime("%Y-%m-%d %H:%M")} – {r["Pilna_antraštė"]}</a>'
                if str(r["Nuoroda"]).strip() and pd.notna(r["Published_dt"])
                else str(r["Pilna_antraštė"] or "")
            ), axis=1,
        )
        df_exchange_notices = pd.concat([df_exchange_notices, nasdaq_for_table], ignore_index=True, sort=False)

    if progress:
        progress("Formuojamos akcijų, obligacijų ir First North lentelės...")

    segmentai = df["Sąrašas/segmentas"].fillna("").astype(str).str.strip().str.casefold()
    akciju_segmentai = {s.casefold() for s in SEGMENTAI["Akcijos"]}
    df_akcijos = df[segmentai.isin(akciju_segmentai)].copy()
    df_obligacijos = df[df["Sąrašas/segmentas"].isin(SEGMENTAI["Obligacijos"])].copy()

    # Visose pagrindinėse lentelėse rodome CRIB ir Nasdaq Baltic pranešimus.
    df_akcijos = sujungti_naujienas_keli(df_akcijos, df_exchange_notices)
    df_obligacijos = sujungti_naujienas_keli(df_obligacijos, df_exchange_notices)
    df_obligacijos = df_obligacijos[df_obligacijos["Naujiena"] != ""]

    df_akcijos["Verslo žinios"] = df_akcijos["Bendrovė"].map(vz_map).fillna("")
    df_obligacijos["Verslo žinios"] = df_obligacijos["Bendrovė"].map(vz_map).fillna("")

    df_akcijos["Įžvalgos"] = df_akcijos.apply(ivertink_izvalga, axis=1)
    df_obligacijos["Įžvalgos"] = df_obligacijos.apply(ivertink_izvalga, axis=1)

    df_first_north = df[
        df["Sąrašas/segmentas"].astype(str).str.contains("First North", case=False, na=False)
    ].copy()
    df_first_north = sujungti_naujienas_keli(df_first_north, df_exchange_notices)
    df_first_north["Verslo žinios"] = df_first_north["Bendrovė"].map(vz_map).fillna("")
    # First North filtravimo funkcija tikrina šį pagalbinį stulpelį.
    df_first_north["Nasdaq pranešimai"] = df_first_north["Naujiena"].fillna("")
    df_first_north = filter_traded_or_has_news(df_first_north)

    # Bendra visų naujienų lentelė: CRIB + VŽ. Atskiro Nasdaq naujienų šaltinio nebėra.
    df_visos = sudeti_visas_naujienas_distinct(df, df_news, vz_df, df_nasdaq)

    styled_akcijos = render_lentele(df_akcijos, caption)
    styled_obligacijos = render_lentele(df_obligacijos, "Baltijos skolos VP sąrašas (obligacijos)")
    styled_first_north = render_first_north(
        df_first_north,
        f"First North (prekiauta arba yra Nasdaq Baltic / CRIB / VŽ naujienų) ({start_date} – {end_date})",
    )
    styled_visos = render_visos_naujienos(
        df_visos,
        "Visos skirtingos naujienos (Nasdaq Baltic + CRIB + VŽ, pilnas tekstas)",
    )

    # Traders.lt komentarai į pilną HTML pridedami atskiru, nuo pagrindinių
    # naujienų lentelių nepriklausomu skyriumi. Rodomi tik Excel faile esančių
    # emitentų trumpiniai ir tik pasirinktas ataskaitinis laikotarpis.
    try:
        df_traders = load_news_df("traders", start_date, end_date)
    except Exception:
        df_traders = pd.DataFrame()
    traders_html = build_traders_html_section(df_traders, df.get("Trumpinys", pd.Series(dtype=str)))

    html = build_html_report(
        styled_akcijos,
        styled_obligacijos,
        styled_first_north,
        styled_visos,
        traders_html=traders_html,
    )

    return {
        "start_date": start_date,
        "end_date": end_date,
        "df_raw": df,
        "df_akcijos": df_akcijos,
        "df_obligacijos": df_obligacijos,
        "df_first_north": df_first_north,
        "df_visos": df_visos,
        "df_crib": df_news,
        "df_vz": vz_df,
        "df_nasdaq": df_nasdaq,
        "df_traders": df_traders,
        "styled_akcijos": styled_akcijos,
        "styled_obligacijos": styled_obligacijos,
        "styled_first_north": styled_first_north,
        "styled_visos": styled_visos,
        "html": html,
    }


def download_nasdaq_statistics_excel(start_date: date, end_date: date, download_dir="downloads", progress=None):
    """
    Atsisiunčia Nasdaq Baltic statistiką tiesiai iš download endpoint'o, be Selenium.

    SVARBU:
    - Nasdaq statistika nėra saugoma Supabase DB.
    - Kiekvieną kartą ji parsisiunčiama pagal naudotojo pasirinktą start_date / end_date.
    - Grąžinama kaip BytesIO objektas, kad app.py galėtų perduoti į generate_report().
    """
    def log(message):
        if progress:
            progress(message)

    if start_date is None or end_date is None:
        raise ValueError("Reikia nurodyti pradžios ir pabaigos datas.")
    if start_date > end_date:
        raise ValueError("Data 'Nuo' negali būti vėlesnė už datą 'Iki'.")

    start_txt = start_date.strftime("%Y-%m-%d")
    end_txt = end_date.strftime("%Y-%m-%d")

    log(f"Atsisiunčiama Nasdaq Baltic statistika: {start_txt} – {end_txt}...")

    base_url = "https://nasdaqbaltic.com/statistics/lt/statistics/download"
    params = {
        "filter": 1,
        "start": start_txt,
        "end": end_txt,
    }

    try:
        response = requests.get(base_url, params=params, verify=False, timeout=90)
        response.raise_for_status()
    except Exception as e:
        raise RuntimeError(
            "Nepavyko atsisiųsti Nasdaq Baltic statistikos per download endpoint'ą. "
            f"Laikotarpis: {start_txt} – {end_txt}. Klaida: {e}"
        )

    content = response.content or b""
    if len(content) < 1000:
        raise RuntimeError(
            "Nasdaq Baltic grąžino per mažą / tuščią failą. "
            f"Laikotarpis: {start_txt} – {end_txt}. Atsakymo pradžia: {content[:200]!r}"
        )

    excel_file = BytesIO(content)
    filename = f"statistics_{start_date.strftime('%Y%m%d')}_{end_date.strftime('%Y%m%d')}.xlsx"
    excel_file.name = filename
    excel_file.seek(0)

    log(f"Nasdaq statistikos failas atsisiųstas: {filename}")
    return excel_file, filename
