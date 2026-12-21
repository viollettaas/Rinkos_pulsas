# -*- coding: utf-8 -*-
"""Obligacijų stebėsenos duomenys Supabase.

Lentelės (sukuriamos su obligaciju_db.sql):
  bond_issues            – emisijų sąrašas ir sąlygos (iš Nasdaq Baltic), 1 eilutė = 1 ISIN
  bond_status_overrides  – rankiniu būdu nustatytas emisijos statusas
  bond_event_overrides   – CRIB pranešimai, rankiniu būdu atsieti nuo konkrečios emisijos

Visos funkcijos „tylios“: jei lentelės dar nėra ar Supabase nepasiekiamas,
grąžina tuščią rezultatą ir klaidos tekstą, kad puslapis veiktų ir be DB.
"""
from datetime import date, datetime, timezone

import pandas as pd

from supabase_cache import _http_client, _supabase_headers, _supabase_rest_url

TABLE_ISSUES = 'bond_issues'
TABLE_STATUS = 'bond_status_overrides'
TABLE_EVENTS = 'bond_event_overrides'

# Nasdaq emisijos puslapio laukas -> bond_issues stulpelis
TERM_TO_DB = {
    'Suma': 'amount',
    'Kiekis, vnt': 'quantity',
    'Nominalas': 'nominal',
    'Palūkanos': 'coupon_rate',
    'Išpirkimo terminas': 'maturity_date',
    'Paskutinė prekybos diena': 'last_trading_date',
    'Listingavimo pradžia': 'listing_date',
    'Kitas atkarpos mokėjimas': 'next_coupon_date',
    'Rinka': 'home_market',
    'Šaltinis': 'source_url',
}
DATE_COLS = {'maturity_date', 'deregistration_date', 'last_trading_date', 'listing_date', 'next_coupon_date'}
NUM_COLS = {'amount', 'quantity', 'nominal', 'coupon_rate'}


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _missing_table(resp) -> bool:
    txt = (resp.text or '').lower()
    return resp.status_code == 404 or 'pgrst205' in txt or ('relation' in txt and 'does not exist' in txt)


def _err(resp, table):
    if _missing_table(resp):
        return f'Supabase lentelės „{table}“ nėra – paleiskite obligaciju_db.sql Supabase SQL Editor lange.'
    return f'Supabase {table}: {resp.status_code} {resp.text[:300]}'


def _select_all(table, select='*', page_size=1000):
    rows, offset = [], 0
    with _http_client() as client:
        while True:
            resp = client.get(_supabase_rest_url(table), headers={**_supabase_headers(), 'Range-Unit': 'items',
                                                                   'Range': f'{offset}-{offset + page_size - 1}'},
                              params={'select': select})
            if resp.status_code not in (200, 206):
                return rows, _err(resp, table)
            chunk = resp.json() or []
            rows.extend(chunk)
            if len(chunk) < page_size:
                return rows, ''
            offset += page_size


def _upsert(table, rows, on_conflict):
    if not rows:
        return ''
    with _http_client() as client:
        for i in range(0, len(rows), 500):
            resp = client.post(_supabase_rest_url(table),
                               headers={**_supabase_headers(), 'Prefer': 'resolution=merge-duplicates,return=minimal'},
                               params={'on_conflict': on_conflict}, json=rows[i:i + 500])
            if resp.status_code not in (200, 201, 204):
                return _err(resp, table)
    return ''


def _delete(table, filters):
    with _http_client() as client:
        resp = client.delete(_supabase_rest_url(table), headers=_supabase_headers(), params=filters)
    return '' if resp.status_code in (200, 204) else _err(resp, table)


def _json_value(col, v):
    if v is None or (isinstance(v, float) and pd.isna(v)) or v is pd.NaT:
        return None
    if col in DATE_COLS:
        ts = pd.to_datetime(v, errors='coerce')
        return None if pd.isna(ts) else ts.date().isoformat()
    if col in NUM_COLS:
        if isinstance(v, str):
            v = v.replace('%', '').replace(',', '.').replace(' ', '').strip()
        try:
            return float(v)
        except (TypeError, ValueError):
            return None
    return str(v)


# ------------------------------------------------------------
# bond_issues
# ------------------------------------------------------------
def load_bond_issues():
    """Grąžina ({isin: eilutė}, klaida)."""
    rows, err = _select_all(TABLE_ISSUES)
    return {r['isin']: r for r in rows if r.get('isin')}, err


def db_row_to_terms(row):
    """bond_issues eilutė -> tas pats žodynas, kurį grąžina Nasdaq nuskaitymas."""
    out = {}
    for term_key, col in TERM_TO_DB.items():
        v = row.get(col)
        if v is None:
            continue
        if col in DATE_COLS:
            v = pd.to_datetime(v, errors='coerce')
        elif col == 'coupon_rate':
            v = f'{float(v):g} %'
        elif col in NUM_COLS:
            v = float(v)
        out[term_key] = v
    return out


def save_bond_terms(terms_by_isin):
    """Įrašo Nasdaq emisijų puslapių duomenis (tik tuos laukus, kurie nuskaityti)."""
    now = _now_iso()
    rows = []
    for isin, t in terms_by_isin.items():
        row = {'isin': isin, 'terms_fetched_at': now, 'updated_at': now}
        for term_key, col in TERM_TO_DB.items():
            row[col] = _json_value(col, t.get(term_key))
        rows.append(row)
    return _upsert(TABLE_ISSUES, rows, 'isin')


def save_bond_list(df):
    """Įrašo Nasdaq obligacijų sąrašo informaciją (pavadinimas, trumpinys, sąrašas, emitentas)."""
    if df is None or df.empty:
        return ''
    now = _now_iso()
    rows = [{'isin': r['ISIN'], 'bond_name': r.get('Emisija') or None, 'ticker': r.get('Trumpinys') or None,
             'list_section': r.get('Sąrašas') or None, 'issuer': r.get('Emitentas') or None,
             'last_seen_in_list_at': now, 'updated_at': now} for _, r in df.iterrows()]
    return _upsert(TABLE_ISSUES, rows, 'isin')


def save_csd_info(info_by_isin):
    """Įrašo Nasdaq CSD duomenis: išregistravimo datą, statusą, emitentą."""
    now = _now_iso()
    rows = [{'isin': isin,
             'deregistration_date': _json_value('deregistration_date', i.get('Išregistravimo data')),
             'csd_status': i.get('CSD statusas'), 'csd_issuer': i.get('CSD emitentas'),
             'csd_fetched_at': now, 'updated_at': now} for isin, i in info_by_isin.items()]
    return _upsert(TABLE_ISSUES, rows, 'isin')


def db_row_to_csd(row):
    if not row or not row.get('csd_fetched_at'):
        return None
    return {'Išregistravimo data': pd.to_datetime(row.get('deregistration_date'), errors='coerce'),
            'CSD statusas': row.get('csd_status'), 'CSD emitentas': row.get('csd_issuer')}


# ------------------------------------------------------------
# Rankiniai statusai
# ------------------------------------------------------------
def load_status_overrides():
    rows, err = _select_all(TABLE_STATUS)
    return {r['isin']: r for r in rows if r.get('isin')}, err


def save_status_override(isin, status, note=''):
    return _upsert(TABLE_STATUS, [{'isin': isin, 'status': status, 'note': note or None, 'updated_at': _now_iso()}], 'isin')


def delete_status_override(isin):
    return _delete(TABLE_STATUS, {'isin': f'eq.{isin}'})


# ------------------------------------------------------------
# Rankiniu būdu atsieti pranešimai
# ------------------------------------------------------------
def load_event_exclusions():
    """Grąžina ({(isin, event_key)}, klaida)."""
    rows, err = _select_all(TABLE_EVENTS)
    return {(r['isin'], r['event_key']) for r in rows if r.get('excluded', True)}, err


def exclude_event(isin, event_key, title=''):
    return _upsert(TABLE_EVENTS, [{'isin': isin, 'event_key': event_key, 'title': (title or '')[:500],
                                   'excluded': True, 'updated_at': _now_iso()}], 'isin,event_key')


def restore_event(isin, event_key):
    return _delete(TABLE_EVENTS, {'isin': f'eq.{isin}', 'event_key': f'eq.{event_key}'})
