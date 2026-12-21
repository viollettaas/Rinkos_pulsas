"""Obligaciju stebesenos puslapis. Jokiu isgalvotu emisiju ar statusu."""
import io
import re
import unicodedata
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import pandas as pd
import requests
import streamlit as st
import urllib3
from bs4 import BeautifulSoup
from supabase_cache import load_news_df
from issuer_cache import load_issuer_df
import obligaciju_db as bdb

ISIN_RE = re.compile(r'\b(?:LT|XS)[A-Z0-9]{10}\b', re.I)

def norm(s):
    s = unicodedata.normalize('NFKD', str(s or ''))
    s = ''.join(c for c in s if not unicodedata.combining(c)).lower()
    return re.sub(r'[^a-z0-9]+', ' ', s).strip()

def field(df, names):
    mapping = {norm(c): c for c in df.columns}
    for n in names:
        if norm(n) in mapping:
            return df[mapping[norm(n)]]
    return pd.Series([None] * len(df), index=df.index)

def get_bonds(df):
    if df is None or df.empty:
        return pd.DataFrame()
    df = df.copy()
    segment = field(df, ['Sąrašas/segmentas', 'segment', 'security type', 'VP tipas'])
    if segment.notna().any():
        mask = segment.astype(str).str.contains('skolos|oblig|debt|bond', case=False, regex=True, na=False)
        df = df[mask].copy()
    isin = field(df, ['ISIN', 'ISIN kodas', 'ISIN code', 'Emisijos ISIN'])
    issuer = field(df, ['Emitentas', 'Issuer', 'Bendrovė', 'Company', 'Emitento pavadinimas'])
    out = pd.DataFrame({'ISIN': isin.astype('string').str.strip().str.upper(), 'Emitentas': issuer.astype('string').str.strip()})
    out['Suma'] = field(df, ['Emisijos suma', 'Suma', 'Volume of issue', 'Emisijos dydis'])
    out['Palūkanos'] = field(df, ['Palūkanų norma', 'Interest rate', 'Palūkanos'])
    out['Išpirkimo terminas'] = pd.to_datetime(field(df, ['Išpirkimo terminas', 'Maturity', 'Maturity date']), errors='coerce')
    out['Išregistravimo data'] = pd.to_datetime(field(df, ['Išregistravimo data', 'De-registration date']), errors='coerce')
    out['CSD statusas'] = field(df, ['Statusas', 'Security status', 'VP statusas'])
    out = out[out['ISIN'].str.fullmatch(r'(LT|XS)[A-Z0-9]{10}', na=False)].copy()
    return out.drop_duplicates('ISIN', keep='last').reset_index(drop=True)

# ------------------------------------------------------------
# Emisijos duomenys iš Nasdaq Baltic instrumento puslapio
# https://nasdaqbaltic.com/statistics/lt/instrument/<ISIN>/security
# ------------------------------------------------------------
NASDAQ_SECURITY_URL = 'https://nasdaqbaltic.com/statistics/lt/instrument/{isin}/security'
_HTTP_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
    'Accept-Language': 'lt-LT,lt;q=0.9,en;q=0.8',
}

# Etiketė puslapyje (normalizuota) -> mūsų laukas
TERM_LABELS = {
    'emisijos dydis vnt': 'Kiekis, vnt',
    'nominali': 'Nominalas',
    'nominali verte': 'Nominalas',
    'emisijos dydis': 'Suma',
    'listingavimo pradzios data': 'Listingavimo pradžia',
    'ispirkimo data': 'Išpirkimo terminas',
    'atkarpa': 'Palūkanos',
    'kitos atkarpos mokejimo data': 'Kitas atkarpos mokėjimas',
}


def _parse_amount(value):
    """'350 000 000 EUR' -> 350000000.0"""
    t = str(value or '').replace('\u00a0', ' ')
    m = re.search(r'\d[\d ]*(?:[.,]\d+)?', t)
    if not m:
        return None
    num = m.group(0).replace(' ', '').replace(',', '.')
    try:
        return float(num)
    except ValueError:
        return None


def _parse_date(value):
    """'2030.05.15' / '2030-05-15' -> Timestamp"""
    m = re.search(r'(\d{4})[.\-/](\d{2})[.\-/](\d{2})', str(value or ''))
    return pd.Timestamp(f'{m.group(1)}-{m.group(2)}-{m.group(3)}') if m else pd.NaT


def _label_value_pairs(soup):
    """Ištraukia (etiketė, reikšmė) poras iš lentelių eilučių ir <dl>."""
    pairs = []
    for tr in soup.find_all('tr'):
        cells = [c.get_text(' ', strip=True) for c in tr.find_all(['th', 'td'])]
        cells = [c for c in cells if c]
        if len(cells) >= 2:
            pairs.append((cells[0], cells[-1]))
    for dl in soup.find_all('dl'):
        for dt in dl.find_all('dt'):
            dd = dt.find_next_sibling('dd')
            if dd:
                pairs.append((dt.get_text(' ', strip=True), dd.get_text(' ', strip=True)))
    return pairs


MARKET_RE = re.compile(r'^\s*(Vilnius|Ryga|Riga|Talinas|Tallinn)\s*\|\s*(.+)$', re.I)


def _terms_from_html(html, url):
    raw = {}
    soup = BeautifulSoup(html or '', 'html.parser')
    market = None
    for p_el in soup.find_all('p'):
        m = MARKET_RE.match(p_el.get_text(' ', strip=True))
        if m:
            market = m.group(1).capitalize()
            break
    for label, value in _label_value_pairs(soup):
        key = TERM_LABELS.get(norm(label))
        if key and key not in raw:
            raw[key] = value
    if not raw:
        return {}
    out = {'Šaltinis': url, 'Rinka': market}
    if 'Suma' in raw:
        out['Suma'] = _parse_amount(raw['Suma'])
    if out.get('Suma') is None and 'Kiekis, vnt' in raw and 'Nominalas' in raw:
        qty, nom = _parse_amount(raw['Kiekis, vnt']), _parse_amount(raw['Nominalas'])
        if qty and nom:
            out['Suma'] = qty * nom
    for key in ('Kiekis, vnt', 'Nominalas'):
        if key in raw:
            out[key] = _parse_amount(raw[key])
    if 'Palūkanos' in raw:
        rate = _parse_amount(raw['Palūkanos'])
        out['Palūkanos'] = f'{rate:g} %' if rate is not None else raw['Palūkanos']
    for key in ('Išpirkimo terminas', 'Išregistravimo data', 'Paskutinė prekybos diena',
                'Listingavimo pradžia', 'Kitas atkarpos mokėjimas'):
        if key in raw:
            out[key] = _parse_date(raw[key])
    return out


def fetch_bond_terms(isin):
    """Per requests. Grąžina (sąlygos, klaidos_aprašas)."""
    url = NASDAQ_SECURITY_URL.format(isin=isin)
    try:
        try:
            r = requests.get(url, headers=_HTTP_HEADERS, timeout=25)
        except requests.exceptions.SSLError:
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
            r = requests.get(url, headers=_HTTP_HEADERS, timeout=25, verify=False)
    except Exception as exc:
        return {}, f'requests klaida: {type(exc).__name__}: {exc}'[:200]
    if r.status_code != 200:
        return {}, f'HTTP {r.status_code}'
    terms = _terms_from_html(r.text, url)
    if not terms:
        return {}, f'HTTP 200, bet lentelė nerasta (atsakymo ilgis {len(r.text)})'
    return terms, ''


def fetch_bond_terms_selenium(isins):
    """Atsarginis būdas per naršyklę (Chromium yra packages.txt)."""
    results, errors = {}, {}
    try:
        from rinkos_logika import _init_driver
        driver = _init_driver()
    except Exception as exc:
        return results, {i: f'Selenium nepasileido: {exc}'[:200] for i in isins}
    try:
        for isin in isins:
            url = NASDAQ_SECURITY_URL.format(isin=isin)
            try:
                driver.get(url)
                terms = _terms_from_html(driver.page_source, url)
                if terms:
                    results[isin] = terms
                else:
                    errors[isin] = 'Selenium: lentelė nerasta'
            except Exception as exc:
                errors[isin] = f'Selenium klaida: {exc}'[:200]
    finally:
        try:
            driver.quit()
        except Exception:
            pass
    return results, errors


# Proceso lygio talpykla: saugomos TIK sėkmingai gautos sąlygos (nesėkmės nekešuojamos).
_TERMS_CACHE = {}
_TERMS_TTL_SEC = 12 * 3600


DB_REFRESH_SEC = 24 * 3600   # kas kiek laiko emisijos sąlygos iš naujo tikrinamos Nasdaq


def load_bond_terms(isins, db_issues=None, use_selenium_fallback=True, force=False):
    """Emisijų sąlygos: pirmiausia iš Supabase (jei šviežios), kitaip iš Nasdaq ir įrašoma į Supabase.

    Grąžina (sąlygos {isin: dict}, klaidos {isin: tekstas}, db_klaida).
    Jei Nasdaq nepasiekiamas, naudojami paskutiniai DB duomenys.
    """
    now = time.time()
    db_issues = db_issues or {}
    isins = sorted(set(isins))
    terms, errors = {}, {}
    for i in isins:
        if force:
            break
        if i in _TERMS_CACHE and now - _TERMS_CACHE[i][0] < _TERMS_TTL_SEC:
            terms[i] = _TERMS_CACHE[i][1]
            continue
        row = db_issues.get(i) or {}
        fetched = pd.to_datetime(row.get('terms_fetched_at'), errors='coerce', utc=True)
        if pd.notna(fetched) and (pd.Timestamp.now(tz='UTC') - fetched).total_seconds() < DB_REFRESH_SEC:
            terms[i] = bdb.db_row_to_terms(row)
            _TERMS_CACHE[i] = (now, terms[i])
    todo = [i for i in isins if i not in terms]
    fresh = {}
    if todo:
        with ThreadPoolExecutor(max_workers=6) as pool:
            for isin, (t, err) in zip(todo, pool.map(fetch_bond_terms, todo)):
                if t:
                    fresh[isin] = t
                else:
                    errors[isin] = err
    if errors and use_selenium_fallback:
        sel_terms, sel_errors = fetch_bond_terms_selenium(list(errors))
        for isin, t in sel_terms.items():
            fresh[isin] = t
            errors.pop(isin, None)
        for isin, err in sel_errors.items():
            errors[isin] = errors[isin] + ' | ' + err
    for isin, t in fresh.items():
        terms[isin] = t
        _TERMS_CACHE[isin] = (now, t)
    db_error = bdb.save_bond_terms(fresh) if fresh else ''
    # Nasdaq nepavyko – imame senesnius DB duomenis, jei jų yra
    for isin in list(errors):
        row = db_issues.get(isin)
        if row and row.get('terms_fetched_at'):
            terms[isin] = bdb.db_row_to_terms(row)
            errors[isin] += f" (naudojami DB duomenys nuo {str(row['terms_fetched_at'])[:10]})"
    return terms, errors, db_error


# ------------------------------------------------------------
# Nasdaq CSD (Lietuva): išregistravimo data ir statusas
# https://nasdaqcsd.com/statistics/lithuania/en/security/<ISIN>
# ------------------------------------------------------------
NASDAQ_CSD_URL = 'https://nasdaqcsd.com/statistics/lithuania/en/security/{isin}'
CSD_REFRESH_SEC = 24 * 3600
_CSD_CACHE = {}


def parse_csd_html(html):
    """Ištraukia 'Security name', 'Issuer', 'Deregistration date' iš CSD puslapio teksto."""
    strings = list(BeautifulSoup(html or '', 'html.parser').stripped_strings)
    values = {}
    for idx, txt in enumerate(strings[:-1]):
        if txt in ('Security name', 'Issuer', 'Deregistration date', 'Maturity', 'ISIN') and txt not in values:
            values[txt] = strings[idx + 1]
    if not values.get('ISIN') and not values.get('Security name'):
        return None
    name = values.get('Security name', '')
    return {'Išregistravimo data': pd.to_datetime(values.get('Deregistration date'), errors='coerce'),
            'CSD statusas': 'Neaktyvus' if re.search(r'\(\s*inactive\s*\)', name, re.I) else 'Aktyvus',
            'CSD emitentas': values.get('Issuer') or None}


def fetch_csd_info(isin):
    url = NASDAQ_CSD_URL.format(isin=isin)
    try:
        r = requests.get(url, headers=_HTTP_HEADERS, timeout=25)
    except Exception as exc:
        return None, f'CSD: {type(exc).__name__}'
    if r.status_code != 200:
        return None, f'CSD: HTTP {r.status_code}'
    info = parse_csd_html(r.text)
    return (info, '') if info else (None, 'CSD: duomenų puslapyje nerasta')


def load_csd_info(isins, db_issues=None, force=False):
    """Tik LT ISIN (Lietuvos CSD). Neaktyvios emisijos iš naujo nebetikrinamos.

    Grąžina (info {isin: dict}, klaidos {isin: tekstas}, db_klaida).
    """
    now = time.time()
    db_issues = db_issues or {}
    info, errors, todo = {}, {}, []
    for i in sorted({x for x in isins if str(x).startswith('LT')}):
        if not force and i in _CSD_CACHE and now - _CSD_CACHE[i][0] < CSD_REFRESH_SEC:
            info[i] = _CSD_CACHE[i][1]
            continue
        cached = bdb.db_row_to_csd(db_issues.get(i))
        fetched = pd.to_datetime((db_issues.get(i) or {}).get('csd_fetched_at'), errors='coerce', utc=True)
        fresh = pd.notna(fetched) and (pd.Timestamp.now(tz='UTC') - fetched).total_seconds() < CSD_REFRESH_SEC
        if cached and not force and (fresh or cached.get('CSD statusas') == 'Neaktyvus'):
            info[i] = cached
            _CSD_CACHE[i] = (now, cached)
        else:
            todo.append(i)
    fetched_now = {}
    if todo:
        with ThreadPoolExecutor(max_workers=6) as pool:
            for isin, (res, err) in zip(todo, pool.map(fetch_csd_info, todo)):
                if res:
                    fetched_now[isin] = res
                else:
                    errors[isin] = err
                    cached = bdb.db_row_to_csd(db_issues.get(isin))
                    if cached:
                        info[isin] = cached
    for isin, res in fetched_now.items():
        info[isin] = res
        _CSD_CACHE[isin] = (now, res)
    db_error = bdb.save_csd_info(fetched_now) if fetched_now else ''
    return info, errors, db_error


# ------------------------------------------------------------
# Visų obligacijų sąrašas iš https://nasdaqbaltic.com/statistics/lt/bonds
# ------------------------------------------------------------
NASDAQ_BONDS_URL = 'https://nasdaqbaltic.com/statistics/lt/bonds'
INSTRUMENT_HREF_RE = re.compile(r'/instrument/([A-Z]{2}[A-Z0-9]{9}[0-9])/', re.I)
_BOND_LIST_CACHE = {'ts': 0, 'df': None}


def _short_issuer_name(bond_name):
    """'Civinity 10% 4Y' -> 'Civinity'; 'Vytis Reno Loans 28Y' -> 'Vytis Reno Loans'."""
    name = re.split(r'\s+(?=\d+(?:[.,]\d+)?\s*%|\d+(?:[.,]\d+)?Y\b|\d+min\b(?!\w))', str(bond_name or ''), maxsplit=1)[0]
    name = re.sub(r'\s+(green|bond|obligacijos)$', '', name.strip(), flags=re.I)
    return name.strip() or str(bond_name or '').strip()


def _section_for_table(table):
    """Nustato sąrašą pagal artimiausias ankstesnes h2 antraštes."""
    for h in table.find_all_previous(['h2', 'h1']):
        t = norm(h.get_text(' ', strip=True))
        if 'vyriausyb' in t:
            return 'Vyriausybės obligacijos'
        if 'first north' in t and 'uzsienio' in t:
            return 'First North užsienio'
        if 'first north' in t:
            return 'First North'
        if 'bendrov' in t or 'reguliuojam' in t:
            return 'Reguliuojama rinka'
    return ''


def parse_nasdaq_bond_list(html):
    soup = BeautifulSoup(html or '', 'html.parser')
    rows = []
    for table in soup.find_all('table'):
        section = _section_for_table(table)
        for tr in table.find_all('tr'):
            link = tr.find('a', href=INSTRUMENT_HREF_RE)
            if not link:
                continue
            isin = INSTRUMENT_HREF_RE.search(link['href']).group(1).upper()
            cells = tr.find_all('td')
            ticker = cells[1].get_text(' ', strip=True) if len(cells) > 1 else ''
            bond_name = link.get_text(' ', strip=True)
            row_section = section
            if re.search(r'\b(gov|government)\b', bond_name, re.I):
                row_section = 'Vyriausybės obligacijos'
            rows.append({'ISIN': isin, 'Emisija': bond_name, 'Trumpinys': ticker,
                         'Emitentas': _short_issuer_name(bond_name), 'Sąrašas': row_section})
    df = pd.DataFrame(rows, columns=['ISIN', 'Emisija', 'Trumpinys', 'Emitentas', 'Sąrašas'])
    return df.drop_duplicates('ISIN', keep='first').reset_index(drop=True)


def load_nasdaq_bond_list():
    """Grąžina (DataFrame, klaida). Kešuojama 12 val. tik sėkmės atveju."""
    now = time.time()
    if _BOND_LIST_CACHE['df'] is not None and now - _BOND_LIST_CACHE['ts'] < _TERMS_TTL_SEC:
        return _BOND_LIST_CACHE['df'], ''
    err = ''
    html = ''
    try:
        r = requests.get(NASDAQ_BONDS_URL, headers=_HTTP_HEADERS, timeout=40)
        if r.status_code == 200:
            html = r.text
        else:
            err = f'HTTP {r.status_code}'
    except Exception as exc:
        err = f'requests klaida: {exc}'[:200]
    df = parse_nasdaq_bond_list(html)
    if df.empty:
        try:
            from rinkos_logika import _init_driver
            driver = _init_driver()
            try:
                driver.get(NASDAQ_BONDS_URL)
                time.sleep(2)
                df = parse_nasdaq_bond_list(driver.page_source)
            finally:
                driver.quit()
        except Exception as exc:
            err = (err + ' | ' if err else '') + f'Selenium: {exc}'[:200]
    if df.empty:
        return df, err or 'sąrašas tuščias'
    _BOND_LIST_CACHE.update(ts=now, df=df)
    return df, ''


# Spalvų / statusų reikšmės (naudojama lentelėje, legendoje ir Excel faile).
# Eilės tvarka = prioritetas: pirmas tinkantis statusas laimi.
STATUS_LEGEND = [
    ('🔴', 'Raudona', 'Patvirtintas neįvykdytas išpirkimas arba pradelstas mokėjimas', '#f9d6d5', 'F9D6D5'),
    ('🟠', 'Oranžinė', 'Paskelbta apie galimus mokėjimo sunkumus', '#ffe0c2', 'FFE0C2'),
    ('🟢', 'Žalia', 'Patvirtintas sėkmingas išpirkimas', '#d9f2dd', 'D9F2DD'),
    ('🟡', 'Geltona', 'Pakeistas išpirkimo terminas arba kitos reikšmingos sąlygos', '#fff0bc', 'FFF0BC'),
    ('🔵', 'Mėlyna', 'Naujas pranešimas apie emisiją ar išpirkimą', '#dcecff', 'DCECFF'),
    ('⚪', 'Be spalvos', 'Nėra naujų reikšmingų pranešimų', '', ''),
]
LEGEND_ORDER = ['🔴', '🟠', '🟡', '🔵', '🟢', '⚪']   # rodymo tvarka (kaip nurodyta)
STATUS_TEXT = {
    '🔴': '🔴 Neįvykdytas / pradelstas mokėjimas',
    '🟠': '🟠 Galimi mokėjimo sunkumai',
    '🟢': '🟢 Išpirkta sėkmingai',
    '🟡': '🟡 Pakeistos sąlygos',
    '🔵': '🔵 Naujas pranešimas',
    '⚪': '⚪ Nėra reikšmingų pranešimų',
}
CATEGORY_TO_STATUS = {
    'Neįvykdytas / pradelstas mokėjimas': '🔴',
    'Galimi mokėjimo sunkumai': '🟠',
    'Išpirkimas įvykdytas': '🟢',
    'Termino / sąlygų pakeitimas': '🟡',
}


def status_for_categories(cats):
    found = {CATEGORY_TO_STATUS.get(c, '🔵') for c in cats}
    for emoji, *_ in STATUS_LEGEND:
        if emoji in found:
            return STATUS_TEXT[emoji]
    return STATUS_TEXT['⚪']


MANUAL_MARK = ' ✍️'
WARNING_MARK = '❗ '
REDEMPTION_CATEGORIES = {'Pranešimas apie išpirkimą', 'Pranešimas apie išankstinį išpirkimą', 'Išpirkimas įvykdytas',
                         'Termino / sąlygų pakeitimas', 'Neįvykdytas / pradelstas mokėjimas', 'Galimi mokėjimo sunkumai'}
WARN_DAYS_BEFORE = 30     # įspėti, kai iki išpirkimo liko tiek dienų ir pranešimo nėra
WARN_DAYS_AFTER = 180     # įspėti dar tiek dienų po išpirkimo termino


def event_key(e):
    return e.get('url') or f"{e['date'].strftime('%Y-%m-%d') if pd.notna(e.get('date')) else '?'}|{e.get('title', '')[:200]}"


def maturity_warning(maturity, events, status, today=None):
    """Įspėjimas, kai išpirkimas artėja / suėjo, o pranešimo apie išpirkimą nėra."""
    today = today or pd.Timestamp(date.today())
    maturity = pd.to_datetime(maturity, errors='coerce')
    if pd.isna(maturity) or str(status).startswith('🟢'):
        return ''
    days = (maturity.normalize() - today.normalize()).days
    if days > WARN_DAYS_BEFORE or days < -WARN_DAYS_AFTER:
        return ''
    window_start = maturity - pd.Timedelta(days=120)
    has_notice = any(e['category'] in REDEMPTION_CATEGORIES and pd.notna(e['date']) and e['date'] >= window_start
                     for e in events)
    if has_notice:
        return ''
    if days < 0:
        return f'Išpirkimo terminas suėjo {maturity:%Y-%m-%d} ({-days} d.), pranešimo apie išpirkimą nėra'
    if days == 0:
        return 'Išpirkimo terminas šiandien, pranešimo apie išpirkimą nėra'
    return f'Išpirkimas po {days} d. ({maturity:%Y-%m-%d}), pranešimo apie išpirkimą nėra'


def _status_color(status, excel=False):
    for emoji, _, _, css, xls in STATUS_LEGEND:
        if str(status).startswith(emoji):
            return xls if excel else css
    return ''


def category(text):
    t = norm(text)
    if re.search(r'neispirk|neivyk\w*( \w+){0,3} (ispirk|mokejim|isipareigojim)|nesumoke|pradelst|neatsiskait', t):
        return 'Neįvykdytas / pradelstas mokėjimas'
    if re.search(r'mokejimo sunkum|finansini\w* sunkum|likvidumo (sunkum|problem)|gali nepavykti|gali buti neivykdyt'
                 r'|negaletu|negales laiku|restrukturiz|derybos su obligaciju savinink|nemokum|bankrot', t):
        return 'Galimi mokėjimo sunkumai'
    if re.search(r'ispirko|ispirktos|ispirkt\w* visos|sekmingai ispirk|visiskai ispirk'
                 r'|ispirkimas (buvo )?(sekmingai )?(ivykdytas|baigtas|atliktas|uzbaigtas)'
                 r'|(uzbaige|ivykde|atliko)( \w+){0,3} ispirkim', t):
        return 'Išpirkimas įvykdytas'
    if re.search(r'prates(tas|imas|ti)?|atidetas|nukeltas|pakeistas ispirkimo terminas', t):
        return 'Termino / sąlygų pakeitimas'
    if re.search(r'isankstin|anksciau laiko', t) and re.search(r'ispirk', t):
        return 'Pranešimas apie išankstinį išpirkimą'
    if re.search(r'ispirk|redeem|redemption', t):
        return 'Pranešimas apie išpirkimą'
    if re.search(r'palukan|coupon', t):
        return 'Palūkanų pranešimas'
    return 'Kitas su emisija susijęs pranešimas'

AMOUNT_RE = re.compile(r'(?:emisijos|obligacij[uų]|bendra|nominalioji)[^.;\n]{0,90}?(?:suma|verte|dydis|nominalas)[^.;\n]{0,35}?(\d[\d \u00a0.,]*)(?:\s*)(mln\.?|tukst\.?|milijon[uų])?\s*(?:eur|€)', re.I)
RATE_RE = re.compile(r'(?:metin[eė]s?\s+)?pal[uū]kan[uų]\s+(?:norma|dydis)[^.;\n]{0,55}?(\d{1,2}(?:[,.]\d{1,3})?)\s*%', re.I)

def extract_fields(text):
    amount = None
    interest = None
    m = AMOUNT_RE.search(text)
    if m:
        try:
            v = float(m.group(1).replace(' ', '').replace('\u00a0', '').replace(',', '.'))
            factor = 1000000 if m.group(2) and norm(m.group(2)).startswith(('mln','milijon')) else 1000 if m.group(2) else 1
            amount = v * factor
        except ValueError:
            pass
    m = RATE_RE.search(text)
    if m:
        interest = m.group(1).replace(',', '.') + ' %'
    return amount, interest

def link_events(bonds, news):
    events = {i: [] for i in bonds['ISIN']}
    aliases = {i: norm(e) for i, e in zip(bonds['ISIN'], bonds['Emitentas'])}
    for _, n in news.iterrows():
        title = str(n.get('title') or '')
        content = str(n.get('content') or '')
        company = norm(n.get('company') or '')
        text = title + '. ' + content
        codes = {x.upper() for x in ISIN_RE.findall(text)}
        if codes:
            targets = codes & set(events)
        else:
            matches = [i for i, a in aliases.items() if a and company == a]
            # Be ISIN, jei emitentas turi kelias emisijas, priskyrimas nepatikimas.
            targets = set(matches) if len(matches) == 1 and re.search(r'obligacij|ispirk|palukan|bond|emisij', norm(title)) else set()
        for isin in targets:
            # Keliu ISIN pranesime imamas tik lokalus kontekstas prie konkretaus ISIN.
            if codes:
                sentences = re.split(r'(?<=[.!?])\s+|\n+', text)
                local = ' '.join(x for x in sentences if isin in x.upper())
                if not local:
                    local = title
            else:
                local = text
            amount, interest = extract_fields(local)
            events[isin].append({'date': pd.to_datetime(n.get('published_at'), errors='coerce'),
                                 'category': category(local), 'title': title,
                                 'url': str(n.get('url') or ''), 'text': local,
                                 'amount': amount, 'interest': interest})
    return events

def render_status_legend():
    """Spalvų paaiškinimas virš lentelės."""
    chips = []
    for emoji in LEGEND_ORDER:
        _, name, meaning, css, _ = next(x for x in STATUS_LEGEND if x[0] == emoji)
        bg = css or '#ffffff'
        chips.append(
            f'<div style="display:flex;align-items:center;gap:8px;padding:6px 10px;border-radius:6px;'
            f'background:{bg};border:1px solid #d5dde5;color:#17212b;font-size:0.86rem;">'
            f'<span style="font-size:1rem">{emoji}</span><span><b>{name}</b> – {meaning}</span></div>'
        )
    st.markdown('**Spalvų reikšmės**')
    st.markdown('<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(330px,1fr));gap:6px;margin-bottom:10px;">'
                + ''.join(chips) + '</div>', unsafe_allow_html=True)


def to_excel_bytes(table):
    """Lentelė -> .xlsx su suformatuotomis sumomis, datomis ir užfiksuota antrašte."""
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    df = table.copy()
    row_colors = [_status_color(x, excel=True) for x in df['Statusas']]
    df['Statusas'] = df['Statusas'].astype(str).str.replace(r'^[^\wĄČĘĖĮŠŲŪŽąčęėįšųūž]+\s*', '', regex=True)
    for col in ('Išpirkimo terminas', 'Išregistravimo data', 'Kitas atkarpos mokėjimas'):
        if col in df.columns:
            df[col] = pd.to_datetime(df[col], errors='coerce')
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name='Obligacijos')
        ws = writer.sheets['Obligacijos']
        header_fill = PatternFill('solid', fgColor='1F3B57')
        for cell in ws[1]:
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = header_fill
            cell.alignment = Alignment(wrap_text=True, vertical='center')
        widths = {'Įspėjimas': 45, 'Rankinė pastaba': 35, 'Rankinis statusas': 28, 'Emitentas': 32, 'Emisija': 34, 'ISIN': 15, 'Galioja': 9, 'Sąrašas': 20, 'Suma': 16, 'Palūkanos': 11,
                  'Išpirkimo terminas': 13, 'Išregistravimo data': 13, 'Kitas atkarpos mokėjimas': 13, 'CSD statusas': 12,
                  'Kategorija': 40, 'Įvykiai (naujausi pirmiausia)': 80, 'Statusas': 28, 'Įvykių skaičius': 10}
        for idx, col in enumerate(df.columns, start=1):
            letter = get_column_letter(idx)
            ws.column_dimensions[letter].width = widths.get(col, 15)
            for cell in ws[letter][1:]:
                if col == 'Suma':
                    cell.number_format = '#,##0 "EUR"'
                elif col in ('Išpirkimo terminas', 'Išregistravimo data', 'Kitas atkarpos mokėjimas'):
                    cell.number_format = 'yyyy-mm-dd'
                elif col == 'Įvykiai (naujausi pirmiausia)':
                    cell.alignment = Alignment(wrap_text=True, vertical='top')
        for r_idx, color in enumerate(row_colors, start=2):
            if color:
                fill = PatternFill('solid', fgColor=color)
                for cell in ws[r_idx]:
                    cell.fill = fill
        ws.freeze_panes = 'C2'
        ws.auto_filter.ref = ws.dimensions

        legend = pd.DataFrame([{'Spalva': next(x for x in STATUS_LEGEND if x[0] == e)[1],
                                'Statusas lentelėje': STATUS_TEXT[e][2:],
                                'Reikšmė': next(x for x in STATUS_LEGEND if x[0] == e)[2]} for e in LEGEND_ORDER])
        legend.to_excel(writer, index=False, sheet_name='Spalvų reikšmės')
        ls = writer.sheets['Spalvų reikšmės']
        for cell in ls[1]:
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = header_fill
        for r_idx, e in enumerate(LEGEND_ORDER, start=2):
            color = next(x for x in STATUS_LEGEND if x[0] == e)[4]
            if color:
                for cell in ls[r_idx]:
                    cell.fill = PatternFill('solid', fgColor=color)
        ls.column_dimensions['A'].width = 14
        ls.column_dimensions['B'].width = 34
        ls.column_dimensions['C'].width = 70
    return buf.getvalue()


def render_bonds_page(report_result=None):
    st.title('Obligacijų stebėsena')
    st.caption('Emisijų sąrašas ir sąlygos iš Nasdaq Baltic (statistics/lt/bonds ir emisijų puslapių), papildomai iš Supabase market_issuers; naujienos iš market_news (CRIB). Klasifikacija preliminari.')
    years = list(range(date.today().year, 2023, -1))
    c1, c2 = st.columns([1, 2])
    chosen = c1.selectbox('Metai (pagal pranešimo / įvykio datą)', ['Visi metai'] + years, index=1 if years else 0)
    mode = c2.radio('Rodikliai', ['Pasirinktų metų įvykiai', 'Dabartinė būklė'], horizontal=True)
    f1, f2, f3 = st.columns(3)
    only_with_events = f1.checkbox('Rodyti tik emisijas su įvykiais', value=False)
    only_vilnius = f2.checkbox('Tik Nasdaq Vilnius emisijos', value=True,
                               help='LT ISIN ir XS emisijos, kurių pagrindinė rinka Vilnius. Išjungus rodomos ir Rygos bei Talino emisijos.')
    show_gov = f3.checkbox('Rodyti Vyriausybės obligacijas', value=False)

    # 0) Supabase: išsaugotos emisijos, rankiniai statusai, atsieti pranešimai
    db_issues, db_err = bdb.load_bond_issues()
    overrides, ovr_err = bdb.load_status_overrides()
    exclusions, exc_err = bdb.load_event_exclusions()
    db_errors = [e for e in dict.fromkeys([db_err, ovr_err, exc_err]) if e]
    if db_errors:
        st.warning('Supabase obligacijų lentelės nepasiekiamos – duomenys nebus išsaugoti, rankinis statusas neveiks.\n\n'
                   + '\n\n'.join(db_errors))

    # 1) Nasdaq Baltic obligacijų sąrašas (visos šiuo metu listinguojamos emisijos)
    with st.spinner('Nuskaitomas Nasdaq Baltic obligacijų sąrašas...'):
        nasdaq_list, list_error = load_nasdaq_bond_list()
    if not nasdaq_list.empty and not db_err and st.session_state.get('_bond_list_saved_ts') != _BOND_LIST_CACHE['ts']:
        save_err = bdb.save_bond_list(nasdaq_list)
        if save_err:
            st.warning(save_err)
        else:
            st.session_state['_bond_list_saved_ts'] = _BOND_LIST_CACHE['ts']
            db_issues, _ = bdb.load_bond_issues()
    if list_error:
        if db_issues:
            st.warning(f'Nasdaq obligacijų sąrašo gauti nepavyko ({list_error}); naudojamas Supabase išsaugotas sąrašas.')
            nasdaq_list = pd.DataFrame([{'ISIN': i, 'Emisija': r.get('bond_name') or '', 'Trumpinys': r.get('ticker') or '',
                                         'Emitentas': r.get('issuer') or '', 'Sąrašas': r.get('list_section') or ''}
                                        for i, r in db_issues.items() if r.get('last_seen_in_list_at')])
        else:
            st.warning(f'Nasdaq obligacijų sąrašo gauti nepavyko ({list_error}); rodomos tik market_issuers emisijos.')

    # 2) market_issuers – pilni emitentų pavadinimai ir jau išbrauktos emisijos
    try:
        raw = load_issuer_df(source="nasdaq_statistics", market="VLN")
        db_bonds = get_bonds(raw)
    except Exception as exc:
        st.warning(f"Nepavyko nuskaityti Supabase market_issuers: {exc}")
        db_bonds = pd.DataFrame(columns=['ISIN', 'Emitentas'])
    if db_bonds.empty:
        db_bonds = pd.DataFrame(columns=['ISIN', 'Emitentas', 'Suma', 'Palūkanos', 'Išpirkimo terminas', 'Išregistravimo data'])

    if not nasdaq_list.empty:
        bonds = nasdaq_list.copy()
        if not show_gov:
            bonds = bonds[bonds['Sąrašas'] != 'Vyriausybės obligacijos']
        if only_vilnius:
            bonds = bonds[bonds['ISIN'].str[:2].isin(['LT', 'XS'])]
        # pilnas emitento pavadinimas iš DB, jei ISIN sutampa
        if not db_bonds.empty:
            db_names = dict(zip(db_bonds['ISIN'], db_bonds['Emitentas']))
            bonds['Emitentas'] = [db_names.get(i) if pd.notna(db_names.get(i)) and str(db_names.get(i)).strip() else e
                                  for i, e in zip(bonds['ISIN'], bonds['Emitentas'])]
        # emisijos iš DB, kurių nebėra Nasdaq sąraše (išpirktos / išbrauktos)
        hist = pd.DataFrame([{'ISIN': i, 'Emitentas': r.get('issuer') or '', 'Emisija': r.get('bond_name') or '',
                              'Sąrašas_db': r.get('list_section') or ''} for i, r in db_issues.items()],
                            columns=['ISIN', 'Emitentas', 'Emisija', 'Sąrašas_db'])
        if not show_gov:
            hist = hist[hist['Sąrašas_db'] != 'Vyriausybės obligacijos']
        extra = pd.concat([db_bonds[['ISIN', 'Emitentas']], hist[['ISIN', 'Emitentas', 'Emisija']]], ignore_index=True)
        extra = extra[~extra['ISIN'].isin(nasdaq_list['ISIN'])].drop_duplicates('ISIN', keep='last').copy()
        if only_vilnius and not extra.empty:
            extra = extra[extra['ISIN'].str[:2].isin(['LT', 'XS'])]
        if not extra.empty:
            extra['Sąrašas'] = 'Nebėra Nasdaq sąraše'
            extra['Emisija'] = extra['Emisija'].fillna('') if 'Emisija' in extra.columns else ''
            bonds = pd.concat([bonds, extra[['ISIN', 'Emitentas', 'Emisija', 'Sąrašas']]], ignore_index=True)
    else:
        bonds = db_bonds.copy()
        bonds['Sąrašas'] = ''
        bonds['Emisija'] = ''
    for col in ('Suma', 'Palūkanos', 'Išpirkimo terminas', 'Išregistravimo data'):
        if col not in bonds.columns:
            bonds[col] = None
    bonds = bonds.drop_duplicates('ISIN').reset_index(drop=True)
    if bonds.empty:
        st.info('Obligacijų emisijų nerasta nei Nasdaq Baltic sąraše, nei Supabase market_issuers.')
        return
    try:
        news = load_news_df('crib', date(2024,1,1), date.today())
    except Exception as exc:
        st.warning(f'CRIB duomenų nepavyko gauti: {exc}')
        news = pd.DataFrame()
    with st.spinner('Nuskaitomos emisijų sąlygos iš Nasdaq Baltic...'):
        terms, term_errors, terms_db_err = load_bond_terms(tuple(bonds['ISIN']), db_issues=db_issues,
                                                           force=st.session_state.pop('_force_bond_refresh', False))
    if terms_db_err:
        st.warning(f'Emisijų duomenų į Supabase įrašyti nepavyko: {terms_db_err}')
    with st.spinner('Tikrinama Nasdaq CSD (išregistravimo datos)...'):
        csd, csd_errors, csd_db_err = load_csd_info(tuple(bonds['ISIN']), db_issues=db_issues,
                                                    force=st.session_state.pop('_force_csd_refresh', False))
    if csd_db_err:
        st.warning(f'Nasdaq CSD duomenų į Supabase įrašyti nepavyko: {csd_db_err}')
    with st.expander(f'Nasdaq emisijų duomenys: gauta {len(terms)} iš {len(bonds)}' + (f', nepavyko {len(term_errors)}' if term_errors else ''), expanded=bool(term_errors) and not terms):
        if term_errors:
            st.dataframe(pd.DataFrame([{'ISIN': k, 'Priežastis': v} for k, v in sorted(term_errors.items())]), hide_index=True, use_container_width=True)
        csd_total = sum(1 for i in bonds['ISIN'] if str(i).startswith('LT'))
        st.caption(f'Nasdaq CSD (išregistravimo datos, tik LT ISIN): gauta {len(csd)} iš {csd_total}'
                   + (f', nepavyko {len(csd_errors)}' if csd_errors else '') + '.')
        if csd_errors:
            st.dataframe(pd.DataFrame([{'ISIN': k, 'Priežastis': v} for k, v in sorted(csd_errors.items())]), hide_index=True, use_container_width=True)
        st.caption(f'Duomenys saugomi Supabase lentelėje bond_issues ir iš Nasdaq atnaujinami kas {DB_REFRESH_SEC // 3600} val.')
        if st.button('Nuskaityti Nasdaq duomenis iš naujo'):
            _TERMS_CACHE.clear()
            _BOND_LIST_CACHE.update(ts=0, df=None)
            st.session_state['_force_bond_refresh'] = True
            st.session_state['_force_csd_refresh'] = True
            _CSD_CACHE.clear()
            st.rerun()
    if only_vilnius:
        keep = [not (i.startswith('XS') and (terms.get(i) or {}).get('Rinka') not in (None, 'Vilnius')) for i in bonds['ISIN']]
        bonds = bonds[keep].reset_index(drop=True)
    raw_events = link_events(bonds, news)
    events = {i: [e for e in evs if (i, event_key(e)) not in exclusions] for i, evs in raw_events.items()}
    rows = []
    for _, b in bonds.iterrows():
        isin = b['ISIN']
        all_ev = sorted(events[isin], key=lambda e: e['date'] if pd.notna(e['date']) else pd.Timestamp.min, reverse=True)
        selected = [e for e in all_ev if chosen == 'Visi metai' or (pd.notna(e['date']) and e['date'].year == chosen)]
        if only_with_events and not selected:
            continue
        relevant = all_ev if mode == 'Dabartinė būklė' else selected
        cats = [e['category'] for e in relevant]
        auto_status = status_for_categories(cats)
        manual = overrides.get(isin)
        status = (manual['status'] + MANUAL_MARK) if manual and manual.get('status') else auto_status
        extracted_amount = next((e['amount'] for e in all_ev if e.get('amount') is not None), None)
        extracted_interest = next((e['interest'] for e in all_ev if e.get('interest')), None)
        history = '\n'.join(f"{e['date'].strftime('%Y-%m-%d') if pd.notna(e['date']) else '?'} | {e['category']} | {e['title']} | {e['url']}" for e in selected)
        t = terms.get(isin) or {}
        c = csd.get(isin) or {}
        dereg_value = c.get('Išregistravimo data')
        dereg_value = None if dereg_value is None or pd.isna(dereg_value) else dereg_value
        maturity_value = t.get('Išpirkimo terminas') if t.get('Išpirkimo terminas') is not None else (b['Išpirkimo terminas'] if pd.notna(b['Išpirkimo terminas']) else None)
        warning = '' if dereg_value is not None else maturity_warning(maturity_value, all_ev, status)
        bond_title = b.get('Emisija') or ''

        def pick(*values):
            for v in values:
                if v is not None and not (isinstance(v, float) and pd.isna(v)) and v is not pd.NaT:
                    return v
            return None

        # Prioritetas: Nasdaq instrumento puslapis -> market_issuers -> CRIB tekstas
        rows.append({'Emitentas': b['Emitentas'],
                     'Emisija': (WARNING_MARK + (bond_title or str(b['Emitentas'] or ''))) if warning else bond_title,
                     'ISIN': isin,
                     'Sąrašas': b.get('Sąrašas') or '',
                     'Suma': pick(t.get('Suma'), b['Suma'] if pd.notna(b['Suma']) else None, extracted_amount),
                     'Palūkanos': pick(t.get('Palūkanos'), b['Palūkanos'] if pd.notna(b['Palūkanos']) else None, extracted_interest),
                     'Išpirkimo terminas': pick(t.get('Išpirkimo terminas'), b['Išpirkimo terminas'] if pd.notna(b['Išpirkimo terminas']) else None),
                     'Išregistravimo data': pick(dereg_value, b['Išregistravimo data'] if pd.notna(b['Išregistravimo data']) else None),
                     'CSD statusas': c.get('CSD statusas') or '',
                     'Kitas atkarpos mokėjimas': t.get('Kitas atkarpos mokėjimas'),
                     'Kategorija': ', '.join(dict.fromkeys(e['category'] for e in selected)),
                     'Įvykiai (naujausi pirmiausia)': history, 'Statusas': status,
                     'Įspėjimas': warning,
                     'Rankinis statusas': (manual.get('status') or '') if manual else '',
                     'Rankinė pastaba': (manual.get('note') or '') if manual else '',
                     'Įvykių skaičius': len(selected),
                     '_auto_status': auto_status, '_bond_title': bond_title})
    table = pd.DataFrame(rows)
    if table.empty:
        st.info('Pasirinktais metais susietų emisijų įvykių nerasta.')
        return
    search = st.text_input('Ieškoti pagal emitentą arba ISIN')
    if search:
        table = table[table['Emitentas'].astype(str).str.contains(search, case=False, regex=False) | table['ISIN'].str.contains(search, case=False, regex=False)]

    # Galiojanti emisija: yra Nasdaq sąraše, išpirkimo terminas dar nesuėjęs (arba nežinomas) ir neišregistruota.
    today = pd.Timestamp(date.today())
    maturity = pd.to_datetime(table['Išpirkimo terminas'], errors='coerce')
    dereg = pd.to_datetime(table['Išregistravimo data'], errors='coerce')
    active = ((table['Sąrašas'] != 'Nebėra Nasdaq sąraše')
              & ~table['Statusas'].astype(str).str.startswith('🟢')
              & (table['CSD statusas'] != 'Neaktyvus')
              & (maturity.isna() | (maturity >= today))
              & (dereg.isna() | (dereg >= today)))
    table.insert(table.columns.get_loc('ISIN') + 1, 'Galioja', active.map({True: 'Taip', False: 'Ne'}))

    def issuer_count(df):
        return int(df['Emitentas'].fillna('').astype(str).map(norm).replace('', pd.NA).dropna().nunique())

    m1, m2, m3, m4 = st.columns(4)
    m1.metric('Emitentų', issuer_count(table))
    m2.metric('Emisijų', len(table))
    m3.metric('Emitentų su galiojančiomis emisijomis', issuer_count(table[active]))
    m4.metric('Galiojančių emisijų', int(active.sum()))
    n1, n2, n3, n4 = st.columns(4)
    n1.metric('Emisijų su įvykiais', int((table['Įvykių skaičius'] > 0).sum()))
    n2.metric('Neįvykdymo / sunkumų signalai', int(table['Statusas'].str.startswith(('🔴', '🟠')).sum()))
    n3.metric('❗ Išpirkimas be pranešimo', int((table['Įspėjimas'] != '').sum()),
              help=f'Išpirkimo terminas po ≤{WARN_DAYS_BEFORE} d. arba jau suėjęs (iki {WARN_DAYS_AFTER} d.), o pranešimo apie išpirkimą nerasta.')
    n4.metric('Rankiniu būdu pakeisti statusai ✍️', int(table['Statusas'].str.endswith(MANUAL_MARK).sum()))
    st.caption('❗ prie emisijos pavadinimo – išpirkimas artėja arba suėjo, bet pranešimo apie išpirkimą nėra. ✍️ prie statuso – statusas nustatytas rankiniu būdu. Galiojanti emisija – esanti Nasdaq Baltic sąraše, kurios išpirkimo terminas dar nesuėjęs, kuri neišregistruota Nasdaq CSD ir nepažymėta kaip išpirkta. Išregistravimo data ir CSD statusas imami iš Nasdaq CSD (tik LT ISIN). Skaičiai atitinka lentelę su pritaikytais filtrais ir paieška. Įvykių skaičiai rodo tik susietus CRIB signalus; patvirtinti išpirkimai ir neįvykdymai neskaičiuojami be papildomo šaltinio patikros.')
    render_status_legend()
    def style_row(row):
        color = _status_color(row['Statusas'])
        return [f'background-color: {color}; color: #17212b' if color else '' for _ in row]
    for col in ('Išpirkimo terminas', 'Išregistravimo data', 'Kitas atkarpos mokėjimas'):
        table[col] = pd.to_datetime(table[col], errors='coerce').dt.date
    table['Suma'] = pd.to_numeric(table['Suma'], errors='coerce')
    helper_cols = [c for c in table.columns if c.startswith('_')]
    shown = table.drop(columns=helper_cols)
    can_edit = not ovr_err
    if can_edit:
        st.info('✏️ **Statusą (spalvą) galite keisti tiesiai lentelėje:** stulpelyje **„Rankinis statusas“** pasirinkite spalvą, '
                'stulpelyje **„Rankinė pastaba“** įrašykite priežastį, tada spauskite **„💾 Išsaugoti pakeitimus“** po lentele. '
                'Tuščias „Rankinis statusas“ = automatinis (pagal pranešimus). Pranešimą nuo emisijos atsieti galite apačioje, '
                'skiltyje „Vienos emisijos įvykių istorija“.')
    else:
        st.warning('✏️ Statuso redagavimas neveikia, nes Supabase lentelė bond_status_overrides nepasiekiama. '
                   'Paleiskite obligaciju_db.sql Supabase SQL Editor lange ir perkraukite puslapį.')
    manual_options = [''] + [STATUS_TEXT[e] for e in LEGEND_ORDER]
    editor_key = 'bond_editor_' + str(abs(hash(tuple(shown['ISIN']))))
    edited = st.data_editor(
        shown.style.apply(style_row, axis=1).format({'Suma': lambda v: '' if pd.isna(v) else f'{v:,.0f} EUR'.replace(',', ' ')}, na_rep=''),
        column_config={
            'Rankinis statusas': st.column_config.SelectboxColumn(
                '✏️ Rankinis statusas', options=manual_options, width='medium',
                help='Pasirinkite spalvą/statusą. Tuščia – automatinis statusas pagal pranešimus.'),
            'Rankinė pastaba': st.column_config.TextColumn('✏️ Rankinė pastaba', width='medium',
                                                            help='Pvz., „Išpirkta, patikrinta CSD“.'),
        },
        disabled=[c for c in shown.columns if c not in ('Rankinis statusas', 'Rankinė pastaba')] if can_edit else True,
        use_container_width=True, hide_index=True, height=500, key=editor_key)
    if can_edit:
        before = shown.set_index('ISIN')[['Rankinis statusas', 'Rankinė pastaba']].fillna('')
        after = pd.DataFrame(edited).set_index('ISIN')[['Rankinis statusas', 'Rankinė pastaba']].fillna('')
        changed = [i for i in after.index if tuple(after.loc[i]) != tuple(before.loc[i])]
        if changed:
            st.caption('Pakeista: ' + ', '.join(changed[:10]) + (' ...' if len(changed) > 10 else ''))
        if st.button(f'💾 Išsaugoti pakeitimus ({len(changed)})', disabled=not changed, type='primary'):
            errs = []
            for i in changed:
                new_status, new_note = after.loc[i, 'Rankinis statusas'], after.loc[i, 'Rankinė pastaba']
                if new_status:
                    err = bdb.save_status_override(i, new_status, new_note)
                elif new_note:
                    err = f'{i}: pastaba neišsaugota – pirmiausia pasirinkite rankinį statusą'
                else:
                    err = bdb.delete_status_override(i)
                if err:
                    errs.append(err)
            if errs:
                st.error('\n\n'.join(errs))
            else:
                st.session_state.pop(editor_key, None)
                st.success('Pakeitimai išsaugoti.')
                st.rerun()
    st.download_button('Atsisiųsti Excel', to_excel_bytes(shown), f'obligaciju_stebesena_{date.today():%Y%m%d}.xlsx',
                       'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    st.subheader('Vienos emisijos įvykių istorija')
    if table.empty:
        st.info('Pagal paiešką emisijų nerasta.')
        return
    info = {r['ISIN']: r for _, r in table.iterrows()}

    def isin_label(isin):
        r = info[isin]
        parts = [str(r.get('Emitentas') or '').strip(), str(r.get('Emisija') or '').strip(), isin]
        return ' | '.join(p for p in parts if p)

    selected_isin = st.selectbox('Emisija', table['ISIN'].tolist(), format_func=isin_label)
    r = info[selected_isin]
    st.markdown(f"**Emitentas:** {r.get('Emitentas') or '–'}  \n"
                f"**Emisija:** {r.get('_bond_title') or '–'}  \n"
                f"**ISIN:** {selected_isin}  \n"
                f"**Automatinis statusas:** {r.get('_auto_status')}")
    if r.get('Įspėjimas'):
        st.warning('❗ ' + r['Įspėjimas'])

    # --- Rankinis statusas ---
    manual = overrides.get(selected_isin)
    options = ['Automatinis (pagal pranešimus)'] + [STATUS_TEXT[e] for e in LEGEND_ORDER]
    current = manual['status'] if manual and manual.get('status') in options else options[0]
    with st.form(f'manual_status_{selected_isin}'):
        st.markdown('**Rankinis statusas** ✍️')
        new_status = st.selectbox('Statusas', options, index=options.index(current),
                                  help='Rankinis statusas turi pirmenybę prieš automatinį. „Automatinis“ – grąžina skaičiavimą pagal pranešimus.')
        new_note = st.text_input('Pastaba (pvz., kodėl pakeista)', value=(manual.get('note') or '') if manual else '')
        if manual:
            st.caption(f"Paskutinį kartą keista: {str(manual.get('updated_at') or '')[:16].replace('T', ' ')}")
        submitted = st.form_submit_button('Išsaugoti statusą', disabled=bool(ovr_err))
    if submitted:
        err = (bdb.delete_status_override(selected_isin) if new_status == options[0]
               else bdb.save_status_override(selected_isin, new_status, new_note))
        if err:
            st.error(err)
        else:
            st.success('Statusas išsaugotas.')
            st.rerun()

    # --- Įvykiai (su galimybe atsieti pranešimą nuo šios emisijos) ---
    shown_events = sorted(raw_events[selected_isin], key=lambda x: x['date'] if pd.notna(x['date']) else pd.Timestamp.min, reverse=True)
    if not shown_events:
        st.info('Su šia emisija susietų CRIB pranešimų nėra.')
    for e in shown_events:
        if chosen != 'Visi metai' and (pd.isna(e['date']) or e['date'].year != chosen):
            continue
        key = event_key(e)
        is_excluded = (selected_isin, key) in exclusions
        prefix = '🚫 [atsieta] ' if is_excluded else ''
        with st.expander(f"{prefix}{e['date'].strftime('%Y-%m-%d') if pd.notna(e['date']) else '?'} | {e['category']} | {e['title'][:90]}"):
            st.write(e['text'][:5000])
            b1, b2 = st.columns([1, 2])
            if e['url'].startswith(('https://','http://')):
                b1.link_button('Atidaryti pranešimą', e['url'])
            btn_key = f"evt_{selected_isin}_{abs(hash(key))}"
            if is_excluded:
                if b2.button('↩️ Vėl priskirti šiai emisijai', key=btn_key, disabled=bool(exc_err)):
                    err = bdb.restore_event(selected_isin, key)
                    st.error(err) if err else st.rerun()
            else:
                if b2.button('🚫 Pranešimas ne apie šią emisiją', key=btn_key, disabled=bool(exc_err),
                             help='Pranešimas nebebus skaičiuojamas šios emisijos statusui ir įvykiams.'):
                    err = bdb.exclude_event(selected_isin, key, e['title'])
                    st.error(err) if err else st.rerun()
