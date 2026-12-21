"""Obligaciju stebesenos puslapis. Jokiu isgalvotu emisiju ar statusu."""
import io
import re
import unicodedata
from datetime import date
import pandas as pd
import streamlit as st
from supabase_cache import load_news_df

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
    # Neigimas / planavimas tikrinamas atskirai, todel statusas nera automatiskai patvirtintas.
    if re.search(r'neispirk|neivykd|nesumoke|pradelst|default', t):
        return 'Galimas neįvykdytas mokėjimas'
    if re.search(r'prates|atidet|nukelt|pakeist.*termin', t):
        return 'Termino / sąlygų pakeitimas'
    if re.search(r'anksciau laiko|isankstin|early redemption', t):
        return 'Pranešimas apie išankstinį išpirkimą'
    if re.search(r'ispirk|redeem|redemption', t):
        return 'Pranešimas apie išpirkimą'
    if re.search(r'palukan|coupon', t):
        return 'Palūkanų pranešimas'
    if re.search(r'emisij|obligacij|bond', t):
        return 'Kitas obligacijų įvykis'
    return 'Kita naujiena'

def link_events(bonds, news):
    events = {i: [] for i in bonds['ISIN']}
    aliases = {i: norm(e) for i, e in zip(bonds['ISIN'], bonds['Emitentas'])}
    for _, n in news.iterrows():
        title = str(n.get('title') or '')
        content = str(n.get('content') or '')
        company = norm(n.get('company') or '')
        text = title + ' ' + content
        codes = {x.upper() for x in ISIN_RE.findall(text)}
        if codes:
            targets = codes & set(events)
        else:
            # Tikslus emitento sutapimas: kai yra kelios emisijos, be ISIN nepriskiriame visoms.
            matches = [i for i, a in aliases.items() if a and company == a]
            targets = set(matches) if len(matches) == 1 and re.search(r'obligacij|ispirk|palukan|bond|emisij', norm(text)) else set()
        for isin in targets:
            events[isin].append({'date': pd.to_datetime(n.get('published_at'), errors='coerce'),
                                 'category': category(text), 'title': title,
                                 'url': str(n.get('url') or ''), 'text': text})
    return events

def render_bonds_page(report_result=None):
    st.title('Obligacijų stebėsena')
    st.caption('Nasdaq CSD / Nasdaq statistikos emisijų duomenys ir CRIB pranešimai. Pranešimų klasifikacija yra preliminari.')
    years = list(range(date.today().year, 2023, -1))
    chosen = st.selectbox('Metai (pagal pranešimo / įvykio datą)', ['Visi metai'] + years, index=1 if years else 0)
    mode = st.radio('Rodikliai', ['Pasirinktų metų įvykiai', 'Dabartinė būklė'], horizontal=True)
    raw = (report_result or {}).get('df_raw') if isinstance(report_result, dict) else None
    upload = st.file_uploader('Emisijų sąrašas (Nasdaq CSD CSV / Excel; jei nėra ataskaitos duomenų)', type=['csv','xlsx'], key='bond_upload')
    if upload is not None:
        try:
            raw = pd.read_csv(upload) if upload.name.lower().endswith('.csv') else pd.read_excel(upload)
        except Exception as exc:
            st.error(f'Nepavyko nuskaityti emisijų failo: {exc}')
            return
    bonds = get_bonds(raw)
    if bonds.empty:
        st.info('Šioje sesijoje nėra obligacijų ISIN sąrašo. Sugeneruokite rinkos ataskaitą arba įkelkite Nasdaq CSD emisijų CSV / Excel failą su ISIN ir emitentu.')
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
        history = '\n'.join(f"{e['date'].strftime('%Y-%m-%d') if pd.notna(e['date']) else '?'} | {e['category']} | {e['title']} | {e['url']}" for e in selected)
        rows.append({'Emitentas': b['Emitentas'], 'ISIN': isin, 'Suma': b['Suma'], 'Palūkanos': b['Palūkanos'],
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
    st.caption('Skaičiai rodo tik susietus CRIB signalus, ne visos rinkos išpirkimų statistiką. Patvirtinti išpirkimai ir neįvykdymai neskaičiuojami be papildomo šaltinio patikros.')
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
