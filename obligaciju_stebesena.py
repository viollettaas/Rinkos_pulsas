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
    'isregistravimo data': 'Išregistravimo data',
    'paskutine prekybos diena': 'Paskutinė prekybos diena',
    'delistingavimo data': 'Išregistravimo data',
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


def _terms_from_html(html, url):
    raw = {}
    for label, value in _label_value_pairs(BeautifulSoup(html or '', 'html.parser')):
        key = TERM_LABELS.get(norm(label))
        if key and key not in raw:
            raw[key] = value
    if not raw:
        return {}
    out = {'Šaltinis': url}
    if 'Suma' in raw:
        out['Suma'] = _parse_amount(raw['Suma'])
    if out.get('Suma') is None and 'Kiekis, vnt' in raw and 'Nominalas' in raw:
        qty, nom = _parse_amount(raw['Kiekis, vnt']), _parse_amount(raw['Nominalas'])
        if qty and nom:
            out['Suma'] = qty * nom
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


def load_bond_terms(isins, use_selenium_fallback=True):
    """Grąžina ({isin: sąlygos}, {isin: klaida})."""
    now = time.time()
    isins = sorted(set(isins))
    terms = {i: _TERMS_CACHE[i][1] for i in isins if i in _TERMS_CACHE and now - _TERMS_CACHE[i][0] < _TERMS_TTL_SEC}
    todo = [i for i in isins if i not in terms]
    errors = {}
    if todo:
        with ThreadPoolExecutor(max_workers=6) as pool:
            for isin, (t, err) in zip(todo, pool.map(fetch_bond_terms, todo)):
                if t:
                    terms[isin] = t
                    _TERMS_CACHE[isin] = (now, t)
                else:
                    errors[isin] = err
    if errors and use_selenium_fallback:
        sel_terms, sel_errors = fetch_bond_terms_selenium(list(errors))
        for isin, t in sel_terms.items():
            terms[isin] = t
            _TERMS_CACHE[isin] = (now, t)
            errors.pop(isin, None)
        for isin, err in sel_errors.items():
            errors[isin] = errors[isin] + ' | ' + err
    return terms, errors


def category(text):
    t = norm(text)
    if re.search(r'neispirk|neivykdytas ispirk|nesumoket|pradelst', t):
        return 'Galimas neįvykdytas mokėjimas'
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

def render_bonds_page(report_result=None):
    st.title('Obligacijų stebėsena')
    st.caption('Emisijų ISIN iš Supabase market_issuers (Nasdaq statistika); naujienos iš market_news (CRIB). Klasifikacija preliminari.')
    years = list(range(date.today().year, 2023, -1))
    chosen = st.selectbox('Metai (pagal pranešimo / įvykio datą)', ['Visi metai'] + years, index=1 if years else 0)
    mode = st.radio('Rodikliai', ['Pasirinktų metų įvykiai', 'Dabartinė būklė'], horizontal=True)
    try:
        raw = load_issuer_df(source="nasdaq_statistics", market="VLN")
    except Exception as exc:
        st.error(f"Nepavyko nuskaityti Supabase market_issuers: {exc}")
        return
    bonds = get_bonds(raw)
    if bonds.empty:
        st.info('Supabase market_issuers lentelėje nerasta obligacijų emisijų su LT arba XS ISIN. Patikrinkite Nasdaq statistikos atnaujinimą.')
        return
    try:
        news = load_news_df('crib', date(2024,1,1), date.today())
    except Exception as exc:
        st.warning(f'CRIB duomenų nepavyko gauti: {exc}')
        news = pd.DataFrame()
    with st.spinner('Nuskaitomos emisijų sąlygos iš Nasdaq Baltic...'):
        terms, term_errors = load_bond_terms(tuple(bonds['ISIN']))
    with st.expander(f'Nasdaq emisijų duomenys: gauta {len(terms)} iš {len(bonds)}' + (f', nepavyko {len(term_errors)}' if term_errors else ''), expanded=bool(term_errors) and not terms):
        if term_errors:
            st.dataframe(pd.DataFrame([{'ISIN': k, 'Priežastis': v} for k, v in sorted(term_errors.items())]), hide_index=True, use_container_width=True)
        if st.button('Nuskaityti Nasdaq duomenis iš naujo'):
            _TERMS_CACHE.clear()
            st.rerun()
    events = link_events(bonds, news)
    rows = []
    for _, b in bonds.iterrows():
        isin = b['ISIN']
        all_ev = sorted(events[isin], key=lambda e: e['date'] if pd.notna(e['date']) else pd.Timestamp.min, reverse=True)
        selected = [e for e in all_ev if chosen == 'Visi metai' or (pd.notna(e['date']) and e['date'].year == chosen)]
        if chosen != 'Visi metai' and not selected and mode == 'Pasirinktų metų įvykiai':
            continue
        relevant = all_ev if mode == 'Dabartinė būklė' else selected
        cats = [e['category'] for e in relevant]
        if any(c == 'Galimas neįvykdytas mokėjimas' for c in cats):
            status = '🔴 Tikrinti galimą neįvykdymą'
        elif any(c == 'Termino / sąlygų pakeitimas' for c in cats):
            status = '🟡 Keistos sąlygos'
        elif any(c.startswith('Pranešimas apie') for c in cats):
            status = '🔵 Išpirkimo pranešimas (tikrinti)'
        else:
            status = '⚪ Nepatvirtinta'
        extracted_amount = next((e['amount'] for e in all_ev if e.get('amount') is not None), None)
        extracted_interest = next((e['interest'] for e in all_ev if e.get('interest')), None)
        history = '\n'.join(f"{e['date'].strftime('%Y-%m-%d') if pd.notna(e['date']) else '?'} | {e['category']} | {e['title']} | {e['url']}" for e in selected)
        t = terms.get(isin) or {}

        def pick(*values):
            for v in values:
                if v is not None and not (isinstance(v, float) and pd.isna(v)) and v is not pd.NaT:
                    return v
            return None

        # Prioritetas: Nasdaq instrumento puslapis -> market_issuers -> CRIB tekstas
        rows.append({'Emitentas': b['Emitentas'], 'ISIN': isin,
                     'Suma': pick(t.get('Suma'), b['Suma'] if pd.notna(b['Suma']) else None, extracted_amount),
                     'Palūkanos': pick(t.get('Palūkanos'), b['Palūkanos'] if pd.notna(b['Palūkanos']) else None, extracted_interest),
                     'Išpirkimo terminas': pick(t.get('Išpirkimo terminas'), b['Išpirkimo terminas'] if pd.notna(b['Išpirkimo terminas']) else None),
                     'Išregistravimo data': pick(t.get('Išregistravimo data'), t.get('Paskutinė prekybos diena'),
                                                 b['Išregistravimo data'] if pd.notna(b['Išregistravimo data']) else None),
                     'Kitas atkarpos mokėjimas': t.get('Kitas atkarpos mokėjimas'),
                     'Kategorija': ', '.join(dict.fromkeys(e['category'] for e in selected)),
                     'Įvykiai (naujausi pirmiausia)': history, 'Statusas': status,
                     'Įvykių skaičius': len(selected)})
    table = pd.DataFrame(rows)
    if table.empty:
        st.info('Pasirinktais metais susietų emisijų įvykių nerasta.')
        return
    a,b,c,d = st.columns(4)
    a.metric('Emisijų lentelėje', len(table))
    b.metric('Su įvykiais', int((table['Įvykių skaičius'] > 0).sum()))
    c.metric('Galimo neįvykdymo signalai', int(table['Statusas'].str.contains('🔴', regex=False).sum()))
    d.metric('Patvirtinti išpirkimai / neįvykdymai', 'Nėra patikimo patvirtinimo')
    st.caption('Suma ir palūkanos pildomos tik kai aiškiai atpažintos pranešime; ne visi pranešimai turi šiuos duomenis. Skaičiai rodo tik susietus CRIB signalus, ne visos rinkos išpirkimų statistiką. Patvirtinti išpirkimai ir neįvykdymai neskaičiuojami be papildomo šaltinio patikros.')
    search = st.text_input('Ieškoti pagal emitentą arba ISIN')
    if search:
        table = table[table['Emitentas'].astype(str).str.contains(search, case=False, regex=False) | table['ISIN'].str.contains(search, case=False, regex=False)]
    def style_row(row):
        s = row['Statusas']
        color = '#f9d6d5' if '🔴' in s else '#fff0bc' if '🟡' in s else '#dcecff' if '🔵' in s else ''
        return [f'background-color: {color}; color: #17212b' if color else '' for _ in row]
    for col in ('Išpirkimo terminas', 'Išregistravimo data', 'Kitas atkarpos mokėjimas'):
        table[col] = pd.to_datetime(table[col], errors='coerce').dt.date
    table['Suma'] = pd.to_numeric(table['Suma'], errors='coerce')
    st.dataframe(table.style.apply(style_row, axis=1).format({'Suma': lambda v: '' if pd.isna(v) else f'{v:,.0f} EUR'.replace(',', ' ')}, na_rep=''),
                 use_container_width=True, hide_index=True, height=500)
    st.download_button('Eksportuoti CSV', table.to_csv(index=False).encode('utf-8-sig'), 'obligaciju_stebesena.csv', 'text/csv')
    st.subheader('Vienos emisijos įvykių istorija')
    selected_isin = st.selectbox('ISIN', table['ISIN'].tolist())
    for e in sorted(events[selected_isin], key=lambda x: x['date'] if pd.notna(x['date']) else pd.Timestamp.min, reverse=True):
        if chosen != 'Visi metai' and (pd.isna(e['date']) or e['date'].year != chosen):
            continue
        with st.expander(f"{e['date'].strftime('%Y-%m-%d') if pd.notna(e['date']) else '?'} | {e['category']} | {e['title'][:90]}"):
            st.write(e['text'][:5000])
            if e['url'].startswith(('https://','http://')):
                st.link_button('Atidaryti pranešimą', e['url'])
