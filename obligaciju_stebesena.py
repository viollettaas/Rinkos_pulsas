"""Obligaciju stebesenos puslapis. Jokiu isgalvotu emisiju ar statusu."""
import io
import re
import unicodedata
from datetime import date
import pandas as pd
import streamlit as st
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
        rows.append({'Emitentas': b['Emitentas'], 'ISIN': isin, 'Suma': b['Suma'] if pd.notna(b['Suma']) else extracted_amount, 'Palūkanos': b['Palūkanos'] if pd.notna(b['Palūkanos']) else extracted_interest,
                     'Išpirkimo terminas': b['Išpirkimo terminas'], 'Išregistravimo data': b['Išregistravimo data'],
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
    st.dataframe(table.style.apply(style_row, axis=1), use_container_width=True, hide_index=True, height=500)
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
