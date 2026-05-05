#!/usr/bin/env python3
"""
Drew AI multi-shop sentiment dashboard builder · v3
- Additional data fields (churn, trend, silent-failure rate, primary user, etc.)
- Asterisks on heuristic/auto-derived metrics
- Debug mode: every metric carries definition + step-by-step calculation
"""
import pandas as pd
import re
import json
import html
from pathlib import Path
from datetime import datetime, timedelta

DATAMART = Path('/Users/nikhilbhardwaj/PycharmProjects/Drew-Ai/drew_ai_datamart.csv')
SHOP_IDS = Path('/Users/nikhilbhardwaj/PycharmProjects/Drew-Ai/drew_ai_Shop_ids_names.csv')
SHOP_REF = Path('/Users/nikhilbhardwaj/PycharmProjects/Drew-Ai/shop_reference_master.csv')
INTERCOM = Path('/Users/nikhilbhardwaj/PycharmProjects/Drew-Ai/intercom_users.csv')
ADOPTION_CACHE = Path('/Users/nikhilbhardwaj/Desktop/drew-ai-all-shops/shop_adoption_cache.json')
OUT = Path('/Users/nikhilbhardwaj/Desktop/drew-ai-all-shops')
OUT.mkdir(parents=True, exist_ok=True)
(OUT / 'shops').mkdir(exist_ok=True)

TEST_RX = re.compile(r'test|demo|sample|staging|sandbox|dummy|dev-|-dev|tryout|playground', re.I)
INT_RX = re.compile(r'@datadrew\.(io|com)|vikas\+8080|asanisha@amazon', re.I)

# Known churn events from #alerts-mantle Slack channel (last 30d)
CHURN_DATA = {
    '56530993330': {'status': 'unsubscribed', 'date': '2026-04-20', 'plan': 'Pro Monthly ($149)', 'ltv': 149, 'source': 'Mantle alerts'},
    # YourMedicals, Allter, AgeLab.no, etc — shop_ids unknown unless we map Shopify domain to shop_id
    # Add more as we resolve domain↔shop_id mapping
}

# Manual overrides for shops missing from the shop_ids_names mapping
MANUAL_NAMES = {
    '56530993330': "Little's Coffee",
}

# ============================================================================
# Scoring rubric — now includes interrupted/busy + silent-response signals
# ============================================================================
def score_thread(queries, responses, status, response_lengths):
    """Apply the tiered rubric. Returns (score, signals_fired, positive_total, negative_total, signal_detail).
    signal_detail is a list of dicts showing which pattern matched for each signal."""
    base = 5
    pos, neg = 0, 0
    signals = []
    detail = []  # for debug mode: why each signal fired

    n = len(queries)
    queries = [str(q) if pd.notna(q) else '' for q in queries]
    responses = [str(r) if pd.notna(r) else '' for r in responses]
    all_resp = '\n'.join(responses)
    all_q = '\n'.join(queries)

    # SP1: insight-level output (broadened — catches comma-formatted numbers, bold-label structure)
    num_rx = re.compile(
        r'\d+\.?\d*%'
        r'|[\$₹€£]\s?[\d,]+\.?\d*'
        r'|\b\d{1,3}(,\d{3})+(\.\d+)?\b'
        r'|\b\d+(\.\d+)?\s*(customers?|orders?|products?|days?|sessions?|visits?|impressions?|clicks?|conversions?|users?|reach|frequency|cpm|cpc|atc|ctr|aov|roas|spend)\b'
        r'|\b\d+(\.\d+)?[xX]\b',
        re.I)
    insight_rx = re.compile(
        r'top \d+'
        r'|best[- ]performing|biggest driver|key (finding|insight|takeaway)'
        r'|most (effective|common|purchased|active|popular)'
        r'|revenue (contribution|driver|breakdown)'
        r"|what (worked|happened|drove|changed|caused|i can see|'s working)"
        r'|the winners?|the losers?'
        r'|responsible for|drove the|driving (the )?lift'
        r'|outperform|underperform|stood out'
        r'|(up|down|grew|fell|increased|decreased|dropped)\s+(by\s+)?\d+\.?\d*%',
        re.I)
    num_count = len(num_rx.findall(all_resp))
    has_number = num_count >= 1
    has_substantial_numbers = num_count >= 2  # for ack-only detection — distinguishes "data" from "I'll fetch the last 7 days"
    has_insight_phrase = bool(insight_rx.search(all_resp))
    pipe_table = all_resp.count('|') > 6 and '---' in all_resp
    bold_labels = len(re.findall(r'\*\*[^*\n]+?:\*\*', all_resp))
    md_headers = len(re.findall(r'^#{2,4}\s+\S', all_resp, re.M))
    strong_structure = pipe_table or bold_labels >= 4 or md_headers >= 3
    mild_structure = pipe_table or bold_labels >= 2 or md_headers >= 2
    if has_number and (has_insight_phrase or strong_structure) and len(all_resp) > 300:
        pos += 1
        signals.append('SP1')
        why = 'insight phrase' if has_insight_phrase else f'structured ({bold_labels} bold-labels, {md_headers} headers, {all_resp.count("|")} pipes)'
        detail.append({'code': 'SP1', 'weight': 1, 'reason': f'Numeric finding + {why} ({len(all_resp)} chars)'})
    if mild_structure and len(all_resp) > 200:
        pos += 1
        signals.append('MP1')
        detail.append({'code': 'MP1', 'weight': 1, 'reason': f'Structured response ({bold_labels} bold-labels, {md_headers} headers, {all_resp.count("|")} pipes)'})

    # MP2: ≥3 coherent queries
    if n >= 3:
        pos += 1
        signals.append('MP2')
        detail.append({'code': 'MP2', 'weight': 1, 'reason': f'{n} queries in thread (≥3)'})

    # MP4: refinement in follow-up
    refine_rx = re.compile(r'\b(also|filter|compare|what about|can you (show|include|add|filter|break)|now show|break (it|this) down|can you (also|now)|filter by|split by)\b', re.I)
    if n >= 2:
        for i, q in enumerate(queries[1:], start=2):
            m = refine_rx.search(q)
            if m:
                pos += 1
                signals.append('MP4')
                detail.append({'code': 'MP4', 'weight': 1, 'reason': f'Q{i} refines: "{m.group(0)}" in "{q[:60]}..."'})
                break

    # MP3: final drill-down
    if n >= 2:
        final = queries[-1].lower()
        m = re.search(r'\b(by |filter|specifically|show me the|just the|only the)\b', final)
        if m and len(final) < 200:
            pos += 1
            signals.append('MP3')
            detail.append({'code': 'MP3', 'weight': 1, 'reason': f'Final query contains "{m.group(0).strip()}"'})

    # SN1: corrective pushback
    sn1 = re.compile(r"(are off|numbers (are )?wrong|that'?s (wrong|not right)|not what|according to .*(shopify|google|meta|klaviyo)|incorrect|doesn'?t match)", re.I)
    m = sn1.search(all_q)
    if m:
        neg += 1
        signals.append('SN1')
        detail.append({'code': 'SN1', 'weight': -1, 'reason': f'Corrective pushback: "{m.group(0)}"'})

    # SN2: prescriptive escalation
    sn2 = re.compile(r"(Steps:\s|I need (you )?to (calculate|find|do|query)|shop_id \d|First,.*Second,|Step 1:|1\.\s+First)", re.I)
    for i, q in enumerate(queries, start=1):
        m = sn2.search(q)
        if m and len(q) > 180:
            neg += 1
            signals.append('SN2')
            detail.append({'code': 'SN2', 'weight': -1, 'reason': f'Q{i} prescriptive: "{m.group(0)}" (prompt {len(q)} chars)'})
            break

    # SN3: hard error (thread status = error)
    if status == 'error':
        neg += 1
        signals.append('SN3')
        detail.append({'code': 'SN3', 'weight': -1, 'reason': 'Thread status = error'})

    # SN4: delivery failure (consolidated — interrupted, busy, silent response, or soft-failed)
    if status != 'error':
        sn4_reasons = []
        if status == 'interrupted':
            sn4_reasons.append('thread interrupted (user stopped generation)')
        elif status == 'busy':
            sn4_reasons.append('thread stuck in busy state')

        zero_resp_count = sum(1 for rl in response_lengths if pd.isna(rl) or rl == 0)
        if zero_resp_count > 0:
            sn4_reasons.append(f'{zero_resp_count}/{n} queries got empty response')

        sn5_rx = re.compile(
            r"i'?m missing (two|three|key|some|the|a |critical)"
            r"|i (can'?t|cannot)\s+(yet|currently)?\s*(access|pull|fetch|retrieve|get|provide|return|tell|show|grade|determine|label|run|query)"
            r"|\b(429|rate[- ]?limited|too many requests)\b"
            r"|(warehouse|database) query (didn'?t|did not|failed|returned (no|nothing|empty))"
            r"|(api|integration) (call|request|endpoint) (failed|errored|timed? out|isn'?t (returning|available))"
            r"|didn'?t return (results?|data|anything|values?)"
            r"|unable to (access|pull|fetch|retrieve|run|query|determine)"
            r"|is (only|not) returning|is currently rate"
            r"|doesn'?t return (the |any )?(data|results|metrics)",
            re.I)
        m = sn5_rx.search(all_resp)
        if m:
            sn4_reasons.append(f'soft-failed: "{m.group(0)}"')

        if sn4_reasons:
            neg += 1
            signals.append('SN4')
            detail.append({'code': 'SN4', 'weight': -1, 'reason': 'Delivery failure — ' + '; '.join(sn4_reasons)})

    # SN6: acknowledgment-only — Drew said "let me gather data" and never delivered
    # Triggers on short responses dominated by promise language with no actual numbers
    # IMPORTANT: use response_lengths (the ORIGINAL pre-truncation length stored in datamart),
    # NOT len(all_resp) — the CSV truncates ai_response to ~503 chars, so a real 5000-char
    # response would look like an "ack" if we measured the truncated text.
    if status not in ('error', 'interrupted', 'busy') and not has_substantial_numbers:
        ack_rx = re.compile(
            r"let me (gather|fetch|query|create|analyze|investigate|delegate|compute|pull|run|start|check|look|put together|build)"
            r"|i'?ll (help|analyze|conduct|perform|fetch|get|gather|investigate|pull|delegate|create|start|look|check|do|find|build|put|try|run|query)",
            re.I)
        valid_lengths = [float(rl) for rl in response_lengths if pd.notna(rl)]
        avg_real_len = (sum(valid_lengths) / len(valid_lengths)) if valid_lengths else 0
        if avg_real_len < 400 and ack_rx.search(all_resp):
            neg += 1
            signals.append('SN6')
            detail.append({'code': 'SN6', 'weight': -1, 'reason': f'Acknowledgment-only ({n}q, avg {int(avg_real_len)} chars/resp, no data delivered)'})

    score = max(1, min(10, base + pos - neg))
    return score, signals, pos, neg, detail

# ============================================================================
# Load + filter data
# ============================================================================
print('Loading datamart...')
df = pd.read_csv(DATAMART)
ids_raw = pd.read_csv(SHOP_IDS, header=None, names=['shop_id', 'name'], dtype=str, encoding='latin-1')
ids_map = dict(zip(ids_raw['shop_id'], ids_raw['name']))
ids_map.update(MANUAL_NAMES)

before = len(df)
df = df[~df['shop_name'].astype(str).apply(lambda s: bool(TEST_RX.search(s)))]
df = df[~df['user_email'].astype(str).apply(lambda s: bool(INT_RX.search(s)))]
df['thread_created_at'] = pd.to_datetime(df['thread_created_at'])
df['response_length'] = pd.to_numeric(df['response_length'], errors='coerce').fillna(0)
print(f'Rows: {before} → {len(df)} after filter')

# ----- Shop metadata (Intercom + myshopify domain map) ------------------------
print('Loading intercom + shop reference for metadata enrichment...')
intercom_df = pd.read_csv(INTERCOM, low_memory=False, dtype={'shop_id': str})
intercom_cols = ['shop_id', 'shop_month_revenue', 'shop_month_orders', 'shop_customer_count',
                 'shop_order_count', 'shop_product_count', 'shop_datadrew_plan_name',
                 'shop_datadrew_plan_amount', 'shop_plan_display_name',
                 'shop_scheduled_reports_enabled', 'shop_rfm_klaviyo_sync_enabled',
                 'shop_google_ads_integrations', 'shop_facebook_ads_integrations',
                 'shop_google_analytics_integrations', 'shop_drew_ai_query_count',
                 'shop_drew_ai_total_cost_usd', 'shop_reverse_trial_status', 'subscription',
                 'shopify_domain']
intercom_cols = [c for c in intercom_cols if c in intercom_df.columns]
intercom_shop = (intercom_df[intercom_df['shop_id'].notna()][intercom_cols]
                 .drop_duplicates(subset='shop_id').set_index('shop_id'))
INTERCOM_META = {str(sid).split('.')[0]: row.to_dict() for sid, row in intercom_shop.iterrows()}

shop_ref = pd.read_csv(SHOP_REF, dtype={'shop_id': str}) if SHOP_REF.exists() else pd.DataFrame()
DOMAIN_MAP, CURRENCY_MAP = {}, {}
if len(shop_ref) and 'myshopify_domain' in shop_ref.columns:
    DOMAIN_MAP = dict(zip(shop_ref['shop_id'].astype(str), shop_ref['myshopify_domain']))
    if 'currency' in shop_ref.columns:
        CURRENCY_MAP = dict(zip(shop_ref['shop_id'].astype(str), shop_ref['currency']))

# ----- Mixpanel adoption cache ------------------------------------------------
ADOPTION = {}
if ADOPTION_CACHE.exists():
    ADOPTION = json.loads(ADOPTION_CACHE.read_text()).get('shops', {})
    print(f'Loaded adoption cache for {len(ADOPTION)} shops')

def build_shop_meta(shop_id):
    """Merge Intercom + Mixpanel adoption data for one shop."""
    sid = str(shop_id).split('.')[0]
    ic = INTERCOM_META.get(sid, {})
    domain = DOMAIN_MAP.get(sid) or ic.get('shopify_domain') or ''
    mp = ADOPTION.get(domain, {}) if domain else {}
    def _num(v, default=0):
        try:
            if pd.isna(v): return default
            return float(v)
        except Exception:
            return default
    def _str(v, default='—'):
        if v is None or (isinstance(v, float) and pd.isna(v)) or str(v).strip() in ('', 'nan'):
            return default
        return str(v)
    return {
        'domain': domain,
        'currency':            CURRENCY_MAP.get(sid, ''),
        # ----- Customer -----
        'gmv_monthly':         _num(ic.get('shop_month_revenue')),
        'orders_monthly':      _num(ic.get('shop_month_orders')),
        'customer_count':      _num(ic.get('shop_customer_count')),
        'order_count_total':   _num(ic.get('shop_order_count')),
        'product_count':       _num(ic.get('shop_product_count')),
        'datadrew_plan':       _str(ic.get('shop_datadrew_plan_name'), 'free'),
        'datadrew_amount':     _num(ic.get('shop_datadrew_plan_amount')),
        'shopify_plan':        _str(ic.get('shop_plan_display_name')),
        'reverse_trial':       _str(ic.get('shop_reverse_trial_status'), ''),
        'subscription':        _str(ic.get('subscription'), ''),
        # ----- Integrations -----
        'int_google_ads':      int(_num(ic.get('shop_google_ads_integrations')) > 0),
        'int_facebook_ads':    int(_num(ic.get('shop_facebook_ads_integrations')) > 0),
        'int_ga':              int(_num(ic.get('shop_google_analytics_integrations')) > 0),
        'int_klaviyo_rfm':     int(_num(ic.get('shop_rfm_klaviyo_sync_enabled')) > 0),
        'int_scheduled':       int(_num(ic.get('shop_scheduled_reports_enabled')) > 0),
        # ----- Adoption (Mixpanel 90d) -----
        'mp_messages':         int(mp.get('mp_messages', 0)),
        'mp_reports':          int(mp.get('mp_reports', 0)),
        'mp_automations':      int(mp.get('mp_automations_created', 0)),
        'mp_automation_runs':  int(mp.get('mp_automation_runs', 0)),
        'mp_thread_shared':    int(mp.get('mp_thread_shared', 0)),
        'mp_attachments':      int(mp.get('mp_attachments', 0)),
        'mp_feedback_votes':   int(mp.get('mp_feedback_votes', 0)),
        'mp_gen_stopped':      int(mp.get('mp_gen_stopped', 0)),
        # ----- Drew AI lifetime (from Intercom) -----
        'lifetime_queries':    int(_num(ic.get('shop_drew_ai_query_count'))),
        'lifetime_cost_usd':   _num(ic.get('shop_drew_ai_total_cost_usd')),
    }

TODAY = pd.Timestamp.now(tz='UTC')

# ============================================================================
# Process each shop
# ============================================================================
shops = []
for shop_id, sdf in df.groupby('shop_id'):
    sdf = sdf.sort_values('thread_created_at')
    shop_id = str(shop_id)
    name = ids_map.get(shop_id)
    confidence_name = True
    if not name or str(name).strip() == '' or str(name) == shop_id or str(name) == 'nan':
        name = f'Unknown ({shop_id})'
        confidence_name = False

    threads = []
    for tid, tdf in sdf.groupby('thread_id', sort=False):
        tdf = tdf.sort_values('thread_created_at')
        qs = tdf['user_query'].tolist()
        rs = tdf['ai_response'].tolist()
        rls = tdf['response_length'].tolist()
        status = tdf['thread_status'].iloc[0]
        score, signals, pos, neg, detail = score_thread(qs, rs, status, rls)
        threads.append({
            'thread_id': tid,
            'ts': tdf['thread_created_at'].iloc[0],
            'user': tdf['user_email'].iloc[0] if pd.notna(tdf['user_email'].iloc[0]) else '(unknown)',
            'queries': qs,
            'n': len(qs),
            'status': status,
            'score': score,
            'signals': signals,
            'pos': pos,
            'neg': neg,
            'detail': detail,
            'avg_resp_len': round(sum(rls) / len(rls)) if rls else 0,
            'topic': str(qs[0])[:100] if qs else '',
        })

    threads.sort(key=lambda t: t['ts'])

    total_q = sum(t['n'] for t in threads)
    scores = [t['score'] for t in threads]
    weighted = sum(t['score'] * t['n'] for t in threads) / total_q if total_q else 0
    mean = sum(scores) / len(scores) if scores else 0

    prom = sum(t['n'] for t in threads if t['score'] >= 8)
    pas = sum(t['n'] for t in threads if 6 <= t['score'] <= 7)
    det = sum(t['n'] for t in threads if t['score'] <= 5)
    nps = round((prom/total_q - det/total_q) * 100) if total_q else 0

    weeks_active = sdf['thread_created_at'].dt.to_period('W').nunique()
    error_threads = sum(1 for t in threads if t['status'] == 'error')
    interrupted_threads = sum(1 for t in threads if t['status'] == 'interrupted')
    busy_threads = sum(1 for t in threads if t['status'] == 'busy')
    silent_queries = int((sdf['response_length'] == 0).sum())

    # Primary user (most queries)
    user_counts = sdf['user_email'].value_counts()
    primary_user = user_counts.index[0] if len(user_counts) else '(unknown)'
    primary_user_pct = round(user_counts.iloc[0] / len(sdf) * 100) if len(user_counts) else 0

    # Agency detection: primary user's email domain vs shop name
    primary_domain = str(primary_user).split('@')[-1] if '@' in str(primary_user) else ''
    is_agency = False
    if primary_domain and not confidence_name:
        pass  # can't tell without shop domain
    elif primary_domain and confidence_name:
        # Rough heuristic: if primary domain doesn't contain a chunk of the shop name, probably agency
        name_tokens = re.sub(r'[^a-z]', '', name.lower())
        if len(name_tokens) >= 4 and name_tokens[:4] not in primary_domain.lower():
            is_agency = True  # heuristic — asterisk this

    # Recent trend: last 2 weeks vs prior 2 weeks
    two_wk_ago = TODAY - timedelta(weeks=2)
    four_wk_ago = TODAY - timedelta(weeks=4)
    recent_threads = [t for t in threads if t['ts'] >= two_wk_ago]
    prior_threads = [t for t in threads if four_wk_ago <= t['ts'] < two_wk_ago]
    recent_mean = sum(t['score'] for t in recent_threads) / len(recent_threads) if recent_threads else None
    prior_mean = sum(t['score'] for t in prior_threads) / len(prior_threads) if prior_threads else None
    if recent_mean is None and prior_mean is None:
        trend = 'no recent data'
        trend_delta = None
    elif recent_mean is None:
        trend = 'went silent'
        trend_delta = None
    elif prior_mean is None:
        trend = 'new activity'
        trend_delta = None
    else:
        d = recent_mean - prior_mean
        if d >= 0.5:
            trend = 'improving'
        elif d <= -0.5:
            trend = 'declining'
        else:
            trend = 'stable'
        trend_delta = round(d, 2)

    last_score = threads[-1]['score'] if threads else 0
    peak = max(threads, key=lambda t: (t['score'], t['n'])) if threads else None
    worst = min(threads, key=lambda t: (t['score'], -t['n'])) if threads else None

    # Failure-pattern aggregation for threads scoring below 7 (passive + detractor)
    SN_LABEL = {'SN1': 'pushback', 'SN2': 'scripted', 'SN3': 'error',
                'SN4': 'delivery-fail', 'SN6': 'ack-only'}
    low_threads = [t for t in threads if t['score'] < 7]
    reason_counter = {}
    low_examples = {}  # label -> first matching topic (for tooltip)
    for t in low_threads:
        sn_in = [s for s in t['signals'] if s.startswith('SN')]
        if sn_in:
            for s in sn_in:
                lbl = SN_LABEL.get(s, s)
                reason_counter[lbl] = reason_counter.get(lbl, 0) + 1
                low_examples.setdefault(lbl, t['topic'][:60])
        else:
            reason_counter['shallow'] = reason_counter.get('shallow', 0) + 1
            low_examples.setdefault('shallow', t['topic'][:60])
    sorted_reasons = sorted(reason_counter.items(), key=lambda x: -x[1])
    low_reasons_short = ' · '.join(f'{l} ×{c}' for l, c in sorted_reasons[:3])
    low_reasons_full  = ', '.join(f'{l} ×{c}' for l, c in sorted_reasons)
    low_examples_str  = ' | '.join(f'{l}: "{low_examples[l]}…"' for l, _ in sorted_reasons)

    # Churn status
    churn = CHURN_DATA.get(shop_id, {'status': 'unknown'})

    # Days since last activity
    last_seen = sdf['thread_created_at'].max()
    days_inactive = (TODAY - last_seen).days

    # Auto-dormant detection
    if churn['status'] == 'unknown' and days_inactive > 21:
        churn_status_display = 'dormant*'
    elif churn['status'] == 'unknown':
        churn_status_display = 'active'
    else:
        churn_status_display = churn['status']

    shops.append({
        'shop_id': shop_id,
        'name': name,
        'confidence_name': confidence_name,
        'slug': re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')[:50] or shop_id,
        'total_queries': total_q,
        'total_threads': len(threads),
        'avg_queries_per_thread': round(total_q / len(threads), 2) if threads else 0,
        'users': user_counts.to_dict(),
        'users_count': len(user_counts),
        'primary_user': primary_user,
        'primary_user_pct': primary_user_pct,
        'is_agency': is_agency,
        'weeks_active': weeks_active,
        'first_seen': sdf['thread_created_at'].min(),
        'last_seen': last_seen,
        'days_inactive': days_inactive,
        'mean': round(mean, 2),
        'weighted': round(weighted, 2),
        'nps': nps,
        'prom': prom, 'pas': pas, 'det': det,
        'errors': error_threads,
        'interrupted': interrupted_threads,
        'busy': busy_threads,
        'silent_queries': silent_queries,
        'silent_rate': round(silent_queries / total_q * 100, 1) if total_q else 0,
        'peak_score': peak['score'] if peak else 0,
        'worst_score': worst['score'] if worst else 0,
        'peak_topic': peak['topic'] if peak else '',
        'worst_topic': worst['topic'] if worst else '',
        'last_score': last_score,
        'trend': trend,
        'trend_delta': trend_delta,
        'low_score_count': len(low_threads),
        'low_reasons_short': low_reasons_short,
        'low_reasons_full': low_reasons_full,
        'low_reasons_examples': low_examples_str,
        'low_reasons_dict': reason_counter,
        'recent_mean': round(recent_mean, 2) if recent_mean is not None else None,
        'prior_mean': round(prior_mean, 2) if prior_mean is not None else None,
        'recent_count': len(recent_threads),
        'prior_count': len(prior_threads),
        'avg_response_length': round(sdf['response_length'].mean()),
        'churn_status': churn_status_display,
        'churn_detail': churn,
        'threads': threads,
        'meta': build_shop_meta(shop_id),
    })

shops.sort(key=lambda s: s['total_queries'], reverse=True)
print(f'Processed {len(shops)} shops')

# ============================================================================
# Metric definitions (for debug mode)
# ============================================================================
METRIC_DEFS = {
    'mean': {
        'name': 'Mean Score',
        'formula': 'mean(thread.score for thread in threads)',
        'definition': 'Simple arithmetic average of all thread scores for this shop. Each thread scored 1–10 via the tiered rubric.',
        'confidence': 'heuristic',
        'caveat': 'Scores are auto-generated via regex/pattern matching — may differ from human scoring by ±1. Asterisk indicates this.',
    },
    'weighted': {
        'name': 'Query-weighted Score',
        'formula': 'sum(thread.score × thread.n_queries) / total_queries',
        'definition': 'Weighted average — longer threads (more queries) count more. Tends to give credit to deep engagement.',
        'confidence': 'heuristic',
        'caveat': 'Same caveat as Mean — auto-scored.',
    },
    'nps': {
        'name': 'Reaction NPS',
        'formula': '(promoter_queries / total_queries − detractor_queries / total_queries) × 100',
        'definition': 'NPS-style metric. Promoter = queries in threads scored 8–10. Passive = 6–7. Detractor = 0–5. Calculated on queries not threads (so long good threads move the needle more).',
        'confidence': 'heuristic',
        'caveat': 'Depends on auto-scoring accuracy + the 8/6/0 bucketing choice. Range: −100 to +100.',
    },
    'total_queries': {
        'name': 'Total Queries',
        'formula': 'COUNT(rows WHERE shop_id = X)',
        'definition': 'Total number of individual user messages sent to Drew AI in this shop, across all threads.',
        'confidence': 'factual',
        'caveat': 'Direct row count from datamart — no heuristics.',
    },
    'total_threads': {
        'name': 'Threads',
        'formula': 'COUNT(DISTINCT thread_id WHERE shop_id = X)',
        'definition': 'Number of distinct conversation threads started by this shop.',
        'confidence': 'factual',
    },
    'avg_queries_per_thread': {
        'name': 'Avg queries per thread',
        'formula': 'total_queries / total_threads',
        'definition': 'Proxy for engagement depth. Higher = user goes deeper in each conversation. Platform average is ~4.4.',
        'confidence': 'factual',
    },
    'users_count': {
        'name': 'Users',
        'formula': 'COUNT(DISTINCT user_email WHERE shop_id = X)',
        'definition': 'Unique user accounts that queried Drew AI from this shop.',
        'confidence': 'factual',
    },
    'weeks_active': {
        'name': 'Weeks active',
        'formula': 'COUNT(DISTINCT ISO_WEEK(thread_created_at))',
        'definition': 'Calendar weeks where at least one thread was started. Gaps don\'t reduce the count.',
        'confidence': 'factual',
        'caveat': 'Uses ISO week (Mon–Sun). A thread on Sunday + one on Monday = 2 weeks.',
    },
    'errors': {
        'name': 'Errored threads',
        'formula': 'COUNT(threads WHERE status = "error")',
        'definition': 'Threads where Drew AI returned an error status (not including interrupted/busy).',
        'confidence': 'factual',
    },
    'silent_rate': {
        'name': 'Silent response rate',
        'formula': 'COUNT(queries WHERE response_length = 0) / total_queries × 100',
        'definition': 'Percentage of queries where Drew returned an empty response (no text at all). Platform-wide is ~3%.',
        'confidence': 'factual',
        'caveat': 'A non-error status with 0-length response = silent failure. Worth flagging to product.',
    },
    'peak_score': {
        'name': 'Peak score',
        'formula': 'max(thread.score for thread in threads)',
        'definition': 'The best-scoring single thread for this shop. Shows what Drew can do when it works for them.',
        'confidence': 'heuristic',
    },
    'worst_score': {
        'name': 'Worst score',
        'formula': 'min(thread.score for thread in threads)',
        'definition': 'The lowest-scoring single thread. Shows the failure mode.',
        'confidence': 'heuristic',
    },
    'last_score': {
        'name': 'Last thread score',
        'formula': 'score of thread with max(thread_created_at)',
        'definition': 'Score of the most recent thread. Leading indicator — are they currently happy or currently frustrated?',
        'confidence': 'heuristic',
    },
    'trend': {
        'name': 'Recent trend',
        'formula': 'mean(last 14d scores) − mean(prior 14d scores). ≥0.5 → improving. ≤−0.5 → declining.',
        'definition': 'Sentiment direction over time. Requires at least 1 thread in each period.',
        'confidence': 'heuristic',
        'caveat': 'Small sample sizes are common — trend can flip on a single thread.',
    },
    'low_reasons': {
        'name': 'Low-score patterns',
        'formula': 'For threads with score < 7, count negative signals (SN1–SN6) per shop; threads with no SN signal (just a low positive count) → "shallow".',
        'definition': 'Failure-mode breakdown for sub-7 threads. Hover the cell for example topics. Labels: pushback (user said "wrong"), scripted (user wrote step-by-step prompt), error (hard fail), delivery-fail (interrupted/busy/silent/soft-fail), ack-only (Drew promised but never delivered), shallow (no insight, no structure — score floor came from baseline 5).',
        'confidence': 'heuristic',
        'caveat': 'Same auto-scoring caveat as Mean/NPS. A thread can fire multiple SN codes — counts can exceed thread count.',
    },
    'primary_user': {
        'name': 'Primary user',
        'formula': 'user_email with MAX(COUNT(queries)) per shop',
        'definition': 'The individual account that sent the most queries for this shop.',
        'confidence': 'factual',
    },
    'is_agency': {
        'name': 'Agency-operated?',
        'formula': 'Primary user\'s email domain does not overlap with shop name tokens',
        'definition': 'Heuristic: if the daily user\'s @domain doesn\'t match the shop\'s name (e.g. brand-hackers.co using wearelittles shop), it\'s likely an agency running the account.',
        'confidence': 'heuristic',
        'caveat': 'Only reliable when shop name is resolved. Agency accounts have different retention dynamics.',
    },
    'churn_status': {
        'name': 'Churn status',
        'formula': 'Cross-reference with Mantle #alerts-mantle Slack channel',
        'definition': 'unsubscribed/uninstalled from Mantle. dormant* = no queries for 21+ days (inferred). active = queried within last 21d. unknown = no churn data available.',
        'confidence': 'mixed',
        'caveat': 'Explicit unsubscribe/uninstall events only covered for shops I could map. "dormant*" is inferred from inactivity — not confirmed churn.',
    },
    'days_inactive': {
        'name': 'Days since last query',
        'formula': '(today − max(thread_created_at)).days',
        'definition': 'Days since the last Drew AI query from this shop.',
        'confidence': 'factual',
    },
    'avg_response_length': {
        'name': 'Avg response length',
        'formula': 'mean(response_length across all queries)',
        'definition': 'Character count of Drew\'s responses averaged across queries. Higher = more substantive answers (tables, lists, explanations).',
        'confidence': 'factual',
        'caveat': 'Not the same as quality — a long wrong answer is worse than a short right one. Interpret with score.',
    },
}

# ============================================================================
# HTML templates
# ============================================================================
COMMON_CSS = """
* { box-sizing: border-box; margin: 0; padding: 0; }
html, body { background: #0b0d12; color: #e7ebf3; font-family: -apple-system, BlinkMacSystemFont, "Inter", "SF Pro Display", "Segoe UI", sans-serif; font-size: 14px; line-height: 1.5; -webkit-font-smoothing: antialiased; }
.wrap { max-width: 1500px; margin: 0 auto; padding: 28px 32px 80px; }
h1 { font-size: 24px; font-weight: 600; letter-spacing: -0.01em; }
h2 { font-size: 16px; font-weight: 600; margin-bottom: 14px; color: #f3f5fa; }
h3 { font-size: 13px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.06em; color: #8b93a7; margin-bottom: 10px; }
a { color: #5fb8ff; text-decoration: none; }
a:hover { text-decoration: underline; }
.muted { color: #8b93a7; }
.small { font-size: 12px; }
.micro { font-size: 11px; }
.mono { font-family: ui-monospace, "SF Mono", Menlo, monospace; }
.card { background: #11151e; border: 1px solid #1a1f2b; border-radius: 12px; padding: 20px; margin-bottom: 14px; }
.card.caveat { background: rgba(234,179,8,0.04); border-color: rgba(234,179,8,0.22); }
.header { display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: 22px; padding-bottom: 18px; border-bottom: 1px solid #1a1f2b; gap: 20px; }
table { width: 100%; border-collapse: collapse; font-size: 13px; }
th { text-align: left; padding: 10px 12px; color: #8b93a7; font-weight: 500; font-size: 11px; text-transform: uppercase; letter-spacing: 0.05em; border-bottom: 1px solid #1a1f2b; cursor: pointer; user-select: none; position: relative; }
th:hover { color: #e7ebf3; }
td { padding: 11px 12px; border-bottom: 1px solid #151a24; vertical-align: top; }
tr.row:hover { background: #161b26; cursor: pointer; }
td.num { text-align: right; font-variant-numeric: tabular-nums; }
.score-pill { display: inline-flex; align-items: center; justify-content: center; min-width: 38px; padding: 3px 10px; border-radius: 8px; font-weight: 600; font-size: 12.5px; font-variant-numeric: tabular-nums; }
.s10,.s9,.s8 { background: rgba(52,211,153,0.15); color: #34d399; }
.s7,.s6 { background: rgba(96,165,250,0.15); color: #60a5fa; }
.s5,.s4 { background: rgba(251,146,60,0.15); color: #fb923c; }
.s3,.s2,.s1 { background: rgba(248,113,113,0.17); color: #f87171; }
.nps-pill { display: inline-block; padding: 3px 10px; border-radius: 8px; font-weight: 600; font-size: 12px; font-variant-numeric: tabular-nums; }
.nps-good { background: rgba(52,211,153,0.15); color: #34d399; }
.nps-mid { background: rgba(251,146,60,0.15); color: #fb923c; }
.nps-bad { background: rgba(248,113,113,0.17); color: #f87171; }
.badge { display: inline-block; padding: 2px 8px; border-radius: 6px; font-size: 11px; font-weight: 500; background: #1a1f2b; color: #8b93a7; }
.badge.err { background: rgba(248,113,113,0.15); color: #f87171; }
.badge.warn { background: rgba(251,146,60,0.15); color: #fb923c; }
.badge.ok { background: rgba(52,211,153,0.15); color: #34d399; }
.badge.churned { background: rgba(168,85,247,0.18); color: #c084fc; }
.badge.dormant { background: rgba(107,116,135,0.25); color: #b9c0d0; }
.trend-up { color: #34d399; } .trend-down { color: #f87171; } .trend-flat { color: #8b93a7; }
.asterisk { color: #fbbf24; margin-left: 2px; cursor: help; font-weight: bold; }

/* Debug mode */
.debug-toggle { display: inline-flex; align-items: center; gap: 8px; padding: 8px 14px; border-radius: 8px; background: #1a1f2b; color: #8b93a7; cursor: pointer; font-size: 12px; user-select: none; border: 1px solid #1a1f2b; }
.debug-toggle:hover { color: #e7ebf3; }
.debug-toggle.on { background: rgba(251,191,36,0.15); color: #fbbf24; border-color: rgba(251,191,36,0.35); }
.debug-toggle .dot { width: 8px; height: 8px; border-radius: 50%; background: #3a4252; }
.debug-toggle.on .dot { background: #fbbf24; box-shadow: 0 0 8px rgba(251,191,36,0.5); }
.debuggable { position: relative; }
body.debug .debuggable { cursor: help; outline: 1px dashed rgba(251,191,36,0.3); outline-offset: 2px; border-radius: 4px; }
body.debug .debuggable:hover { outline-color: #fbbf24; background: rgba(251,191,36,0.04); }
body.debug .debuggable::after { content: '?'; position: absolute; top: -6px; right: -6px; width: 16px; height: 16px; border-radius: 50%; background: #fbbf24; color: #0b0d12; font-size: 10px; font-weight: 700; display: flex; align-items: center; justify-content: center; }

/* Debug panel */
.debug-panel { position: fixed; top: 0; right: 0; width: 480px; height: 100vh; background: #11151e; border-left: 1px solid rgba(251,191,36,0.35); padding: 22px; overflow-y: auto; z-index: 1000; transform: translateX(100%); transition: transform 0.2s; box-shadow: -10px 0 40px rgba(0,0,0,0.5); }
.debug-panel.open { transform: translateX(0); }
.debug-panel .close { position: absolute; top: 12px; right: 14px; background: transparent; border: none; color: #8b93a7; font-size: 22px; cursor: pointer; }
.debug-panel h3 { color: #fbbf24; font-size: 11px; text-transform: uppercase; letter-spacing: 0.08em; margin-bottom: 6px; }
.debug-panel h2 { font-size: 18px; color: #f3f5fa; margin-bottom: 16px; margin-top: 4px; }
.debug-panel .def-block { margin-bottom: 16px; padding-bottom: 14px; border-bottom: 1px solid #1a1f2b; }
.debug-panel .def-block:last-child { border-bottom: none; }
.debug-panel .def-label { font-size: 10px; text-transform: uppercase; letter-spacing: 0.08em; color: #8b93a7; margin-bottom: 4px; }
.debug-panel .formula { font-family: ui-monospace, "SF Mono", Menlo, monospace; font-size: 12.5px; background: #0e1219; padding: 10px 12px; border-radius: 6px; color: #c4cee0; overflow-x: auto; border-left: 2px solid #fbbf24; }
.debug-panel .calc-step { font-family: ui-monospace, Menlo, monospace; font-size: 11.5px; color: #b9c0d0; padding: 3px 0; }
.debug-panel .value { font-size: 24px; font-weight: 600; color: #fbbf24; font-variant-numeric: tabular-nums; }
.debug-panel .caveat-box { background: rgba(248,113,113,0.08); border-left: 2px solid #f87171; padding: 10px 12px; border-radius: 4px; font-size: 12.5px; color: #fbb1b1; margin-top: 6px; }

footer { margin-top: 40px; padding-top: 20px; border-top: 1px solid #1a1f2b; text-align: center; color: #6b7487; font-size: 11px; }
"""

# Shared JS for debug mode
DEBUG_JS = """
const METRIC_DEFS = __METRIC_DEFS__;
const metricData = __METRIC_DATA__;

function toggleDebug() {
  const btn = document.getElementById('debugBtn');
  const on = document.body.classList.toggle('debug');
  btn.classList.toggle('on', on);
  document.getElementById('debugState').textContent = on ? 'ON' : 'OFF';
  if (!on) closePanel();
}
function openPanel(metricKey) {
  if (!document.body.classList.contains('debug')) return;
  const def = METRIC_DEFS[metricKey];
  if (!def) return;
  const data = metricData[metricKey] || {};
  const panel = document.getElementById('debugPanel');
  const confidenceColor = {'factual':'#34d399','heuristic':'#fb923c','mixed':'#fbbf24'}[def.confidence] || '#8b93a7';
  panel.innerHTML = `
    <button class="close" onclick="closePanel()">×</button>
    <h3>Metric definition</h3>
    <h2>${def.name}</h2>
    <div class="def-block">
      <div class="def-label">Confidence</div>
      <div style="color:${confidenceColor}; font-weight:600; text-transform:uppercase; letter-spacing:0.05em; font-size:11px">${def.confidence}</div>
    </div>
    <div class="def-block">
      <div class="def-label">Definition</div>
      <div>${def.definition}</div>
    </div>
    <div class="def-block">
      <div class="def-label">Formula</div>
      <div class="formula">${def.formula}</div>
    </div>
    ${data.value !== undefined ? `
    <div class="def-block">
      <div class="def-label">This shop's value</div>
      <div class="value">${data.value}</div>
    </div>` : ''}
    ${data.steps && data.steps.length ? `
    <div class="def-block">
      <div class="def-label">Calculation steps</div>
      ${data.steps.map(s => '<div class="calc-step">' + s + '</div>').join('')}
    </div>` : ''}
    ${def.caveat ? `<div class="caveat-box"><strong>Caveat:</strong> ${def.caveat}</div>` : ''}
  `;
  panel.classList.add('open');
}
function closePanel() { document.getElementById('debugPanel').classList.remove('open'); }
document.addEventListener('click', (e) => {
  const el = e.target.closest('.debuggable');
  if (el && document.body.classList.contains('debug')) {
    e.stopPropagation();
    openPanel(el.dataset.metric);
  }
});
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') closePanel();
  if (e.key === 'd' && !e.target.matches('input,textarea')) toggleDebug();
});
"""

def nps_class(n):
    if n >= 10: return 'nps-good'
    if n >= -20: return 'nps-mid'
    return 'nps-bad'

def trend_marker(trend, delta):
    if trend == 'improving': return f'<span class="trend-up">↑ +{delta}</span>'
    if trend == 'declining': return f'<span class="trend-down">↓ {delta}</span>'
    if trend == 'stable' and delta is not None: return f'<span class="trend-flat">→ {delta:+.1f}</span>'
    if trend == 'new activity': return '<span class="trend-up">● new</span>'
    if trend == 'went silent': return '<span class="trend-down">— silent</span>'
    return '<span class="muted">—</span>'

def churn_badge(status):
    if status == 'unsubscribed': return '<span class="badge churned">unsubscribed</span>'
    if status == 'uninstalled': return '<span class="badge churned">uninstalled</span>'
    if status == 'dormant*': return '<span class="badge dormant">dormant*</span>'
    if status == 'active': return '<span class="badge ok">active</span>'
    return '<span class="badge">unknown</span>'

# ============================================================================
# INDEX page
# ============================================================================
def build_index():
    rows_html = []
    for s in shops:
        slug = s['slug']
        has_detail = s['total_queries'] >= 3
        link = f'shops/{slug}.html' if has_detail else ''
        onclick = f'''onclick="window.location='{link}'"''' if link else ''
        name_asterisk = '<span class="asterisk" title="Shop name not in mapping file — derived from ID">*</span>' if not s['confidence_name'] else ''
        mean_asterisk = '<span class="asterisk" title="Auto-scored (heuristic)">*</span>'

        rows_html.append(f'''
        <tr class="row" data-queries="{s['total_queries']}" data-threads="{s['total_threads']}" data-mean="{s['mean']}" data-weighted="{s['weighted']}" data-nps="{s['nps']}" data-users="{s['users_count']}" data-weeks="{s['weeks_active']}" data-last="{s['last_score']}" data-inactive="{s['days_inactive']}" data-name="{html.escape(s['name']).lower()}" data-churn="{s['churn_status']}" data-errors="{s['errors']}" data-silent="{s['silent_queries']}" data-prom="{s['prom']}" data-det="{s['det']}" data-trend="{s['trend']}" data-lowcount="{s['low_score_count']}" {onclick}>
          <td>
            <strong>{html.escape(s['name'])}</strong>{name_asterisk}
            {' <span class="badge">minimal data</span>' if not has_detail else ''}
            {churn_badge(s['churn_status'])}
            {' <span class="badge err">errors</span>' if s['errors'] else ''}
            <div class="micro muted" style="margin-top:2px">{html.escape(s['primary_user'][:32])} · {s['primary_user_pct']}%{'<span class="asterisk" title="Likely agency — primary user domain ≠ shop name">* agency</span>' if s['is_agency'] else ''}</div>
          </td>
          <td class="num mono">{s['total_queries']}</td>
          <td class="num mono">{s['total_threads']}</td>
          <td class="num mono">{s['avg_queries_per_thread']}</td>
          <td class="num mono">{s['users_count']}</td>
          <td class="num mono">{s['weeks_active']}</td>
          <td class="num"><span class="score-pill s{int(s['mean'])}">{s['mean']:.1f}</span>{mean_asterisk}</td>
          <td class="num"><span class="nps-pill {nps_class(s['nps'])}">{s['nps']:+d}</span>{mean_asterisk}</td>
          <td class="num"><span class="score-pill s{s['last_score']}">{s['last_score']}</span></td>
          <td class="num">{trend_marker(s['trend'], s['trend_delta'])}</td>
          <td class="low-reasons" title="{html.escape(s['low_reasons_examples']) if s['low_score_count'] else ''}">{f'<span class="low-count">{s["low_score_count"]}</span> <span class="low-text">{html.escape(s["low_reasons_short"])}</span>' if s['low_score_count'] else '<span class="muted">—</span>'}</td>
          <td class="small muted">{s['first_seen'].strftime('%b %d')} → {s['last_seen'].strftime('%b %d')}</td>
          <td class="small muted">{s['days_inactive']}d</td>
        </tr>
        ''')

    total_queries = sum(s['total_queries'] for s in shops)
    total_threads = sum(s['total_threads'] for s in shops)
    total_users_all = sum(s['users_count'] for s in shops)
    total_shops = len(shops)
    active_shops = len([s for s in shops if s['total_queries'] >= 3])
    total_errors = sum(s['errors'] for s in shops)
    total_silent = sum(s['silent_queries'] for s in shops)
    total_prom = sum(s['prom'] for s in shops)
    total_det = sum(s['det'] for s in shops)
    overall_nps = round((total_prom/total_queries - total_det/total_queries) * 100) if total_queries else 0
    overall_mean = round(sum(s['mean'] * s['total_queries'] for s in shops) / total_queries, 2) if total_queries else 0
    churned_count = len([s for s in shops if s['churn_status'] in ('unsubscribed', 'uninstalled')])
    dormant_count = len([s for s in shops if s['churn_status'] == 'dormant*'])

    # Metric data for debug panel (aggregate-level)
    debug_data = {
        'mean': {
            'value': f'{overall_mean:.2f} / 10',
            'steps': [f'Aggregate across {total_shops} shops:',
                     f'sum(shop.mean × shop.queries) = {sum(s["mean"] * s["total_queries"] for s in shops):.1f}',
                     f'total_queries = {total_queries}',
                     f'result = {sum(s["mean"] * s["total_queries"] for s in shops):.1f} / {total_queries} = {overall_mean:.2f}']
        },
        'nps': {
            'value': f'{overall_nps:+d}',
            'steps': [f'Aggregated across all {total_shops} shops:',
                     f'promoter_queries = {total_prom}', f'detractor_queries = {total_det}', f'total = {total_queries}',
                     f'result = ({total_prom} − {total_det}) / {total_queries} × 100 = {overall_nps}']
        },
        'total_queries': {'value': total_queries, 'steps': [f'SELECT COUNT(*) FROM datamart WHERE shop_id IS NOT NULL AND not test/demo → {total_queries}']},
        'total_threads': {'value': total_threads, 'steps': [f'SELECT COUNT(DISTINCT thread_id) → {total_threads}']},
        'churn_status': {'value': f'{churned_count} churned · {dormant_count} dormant*',
                        'steps': [f'Unsubscribed or uninstalled (from Mantle): {churned_count}',
                                 f'No queries in 21+ days (inferred): {dormant_count}',
                                 f'Active: {total_shops - churned_count - dormant_count}']},
    }

    meta_json = json.dumps({'METRIC_DEFS': METRIC_DEFS, 'metric_data': debug_data})

    return f'''<!DOCTYPE html>
<html lang="en"><head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>Drew AI — All Shops Sentiment</title>
<style>{COMMON_CSS}
.kpi-grid {{ display:grid; grid-template-columns: repeat(7,1fr); gap:12px; margin-bottom:22px; }}
.kpi {{ background:#11151e; border:1px solid #1a1f2b; border-radius:12px; padding:14px 16px; }}
.kpi .lbl {{ font-size:10px; text-transform:uppercase; letter-spacing:0.06em; color:#8b93a7; margin-bottom:6px; }}
.kpi .val {{ font-size:22px; font-weight:600; letter-spacing:-0.01em; }}
.kpi .sub {{ font-size:10px; color:#6b7487; margin-top:2px; }}
.search-bar {{ background:#11151e; border:1px solid #1a1f2b; border-radius:10px; padding:10px 14px; color:#e7ebf3; font-size:14px; width:260px; margin-right:10px; }}
.search-bar:focus {{ outline:none; border-color:#fb923c; }}
.filter-bar {{ display:flex; align-items:center; flex-wrap:wrap; gap:6px 4px; margin-bottom:18px; padding:12px 14px; background:#0e1219; border:1px solid #1a1f2b; border-radius:12px; }}
.filter-bar .search-bar {{ margin-right:6px; }}
.filter-chip {{ display:inline-block; padding:6px 12px; border-radius:999px; background:#1a1f2b; color:#8b93a7; font-size:12px; margin-right:8px; margin-bottom:4px; cursor:pointer; user-select:none; border:1px solid #1a1f2b; }}
.filter-chip.active {{ background:rgba(251,146,60,0.12); color:#fb923c; border-color:rgba(251,146,60,0.35); }}
.filter-chip:hover {{ color:#e7ebf3; }}
th.sort-asc::after {{ content:" ↑"; }}
th.sort-desc::after {{ content:" ↓"; }}
.low-reasons {{ font-size:11px; color:#cbd1de; max-width:230px; line-height:1.35; }}
.low-reasons .low-count {{ display:inline-block; min-width:20px; padding:1px 6px; border-radius:6px; background:rgba(248,113,113,0.12); color:#fca5a5; font-weight:600; margin-right:6px; font-variant-numeric:tabular-nums; }}
.low-reasons .low-text {{ color:#9ba3b6; }}
</style>
</head><body><div class="wrap">

<div class="header">
  <div>
    <h1>Drew AI — All Shops Sentiment</h1>
    <p class="muted" style="margin-top:4px">Every shop that queried Drew AI · scored with tiered rubric · click a row for full analysis.</p>
    <p class="micro muted" style="margin-top:6px">Metrics marked with <span class="asterisk">*</span> are auto-derived (heuristic). Toggle <strong style="color:#fbbf24">Debug mode</strong> to see definitions and calculation steps for any metric.</p>
  </div>
  <div style="text-align:right">
    <div class="debug-toggle" id="debugBtn" onclick="toggleDebug()">
      <span class="dot"></span>
      <span>Debug mode: <span id="debugState">OFF</span></span>
      <span class="micro muted">· press D</span>
    </div>
    <div class="muted small" style="margin-top:10px">
      <div>Datamart: <span class="mono" style="color:#e7ebf3">drew_ai_datamart.csv</span></div>
      <div>Generated {datetime.now().strftime('%Y-%m-%d %H:%M')}</div>
    </div>
  </div>
</div>

<div class="filter-bar">
  <input class="search-bar" id="search" placeholder="Search shop name…" autocomplete="off">
  <span class="filter-chip active" data-filter="all">All {total_shops}</span>
  <span class="filter-chip" data-filter="active">≥3 queries ({active_shops})</span>
  <span class="filter-chip" data-filter="power">≥20 queries ({len([s for s in shops if s['total_queries']>=20])})</span>
  <span class="filter-chip" data-filter="detractor">NPS &lt; 0 ({len([s for s in shops if s['nps']<0 and s['total_queries']>=3])})</span>
  <span class="filter-chip" data-filter="promoter">NPS ≥ 20 ({len([s for s in shops if s['nps']>=20 and s['total_queries']>=3])})</span>
  <span class="filter-chip" data-filter="errors">Has errors ({len([s for s in shops if s['errors']>0])})</span>
  <span class="filter-chip" data-filter="churned">Churned ({churned_count})</span>
  <span class="filter-chip" data-filter="dormant">Dormant* ({dormant_count})</span>
  <span class="filter-chip" data-filter="improving">Improving ({len([s for s in shops if s['trend']=='improving'])})</span>
  <span class="filter-chip" data-filter="declining">Declining ({len([s for s in shops if s['trend']=='declining'])})</span>
</div>

<div class="kpi-grid">
  <div class="kpi debuggable" data-metric="total_queries"><div class="lbl">Total shops</div><div class="val" id="kpi-shops">{total_shops}</div><div class="sub"><span id="kpi-active">{active_shops}</span> with ≥3 queries</div></div>
  <div class="kpi debuggable" data-metric="total_queries"><div class="lbl">Total queries</div><div class="val" id="kpi-queries">{total_queries:,}</div></div>
  <div class="kpi debuggable" data-metric="total_threads"><div class="lbl">Total threads</div><div class="val" id="kpi-threads">{total_threads:,}</div></div>
  <div class="kpi"><div class="lbl">Unique users</div><div class="val" id="kpi-users">{total_users_all}</div><div class="sub">across <span id="kpi-users-sub">all shops</span></div></div>
  <div class="kpi debuggable" data-metric="mean"><div class="lbl">Avg score<span class="asterisk">*</span></div><div class="val" id="kpi-mean" style="color:#fb923c">{overall_mean:.2f}</div><div class="sub">query-weighted</div></div>
  <div class="kpi debuggable" data-metric="nps"><div class="lbl">Overall NPS<span class="asterisk">*</span></div><div class="val" id="kpi-nps" style="color:{'#34d399' if overall_nps>=10 else '#fb923c' if overall_nps>=-20 else '#f87171'}">{overall_nps:+d}</div></div>
  <div class="kpi debuggable" data-metric="churn_status"><div class="lbl">Churn</div><div class="val" id="kpi-churn" style="color:#c084fc">{churned_count}</div><div class="sub">+ <span id="kpi-dormant">{dormant_count}</span> dormant* · <span id="kpi-errors">{total_errors}</span> errors · <span id="kpi-silent">{total_silent}</span> silent</div></div>
</div>

<div class="card">
  <table id="shops-table">
    <thead><tr>
      <th data-sort="name">Shop / primary user</th>
      <th class="num debuggable" data-sort="queries" data-metric="total_queries">Q's</th>
      <th class="num debuggable" data-sort="threads" data-metric="total_threads">Threads</th>
      <th class="num debuggable" data-sort="avgq" data-metric="avg_queries_per_thread">Avg q/t</th>
      <th class="num debuggable" data-sort="users" data-metric="users_count">Users</th>
      <th class="num debuggable" data-sort="weeks" data-metric="weeks_active">Weeks</th>
      <th class="num debuggable" data-sort="mean" data-metric="mean">Mean*</th>
      <th class="num sort-desc debuggable" data-sort="nps" data-metric="nps">NPS*</th>
      <th class="num debuggable" data-sort="last" data-metric="last_score">Last*</th>
      <th class="num debuggable" data-sort="trend" data-metric="trend">Trend*</th>
      <th class="debuggable" data-sort="lowreasons" data-metric="low_reasons">Low-score patterns*</th>
      <th data-sort="first">Date range</th>
      <th class="num debuggable" data-sort="inactive" data-metric="days_inactive">Inactive</th>
    </tr></thead>
    <tbody>{''.join(rows_html)}</tbody>
  </table>
</div>

<div id="debugPanel" class="debug-panel"></div>

<footer>
  Source: Drew AI datamart · sentiment auto-scored via tiered rubric (SP/MP/MN/SN signals, 5-baseline, cap [1,10]) · test/demo shops excluded per CLAUDE.md rules.
  <div style="margin-top:6px; color:#fbbf24">⚠ Metrics marked <span class="asterisk">*</span> are heuristic. Toggle debug mode to see definitions and calculation steps.</div>
</footer>

<script>
{DEBUG_JS.replace('__METRIC_DEFS__', json.dumps(METRIC_DEFS)).replace('__METRIC_DATA__', json.dumps(debug_data))}

const table = document.getElementById('shops-table');
const tbody = table.querySelector('tbody');
const rows = Array.from(tbody.querySelectorAll('tr'));
const search = document.getElementById('search');

search.addEventListener('input', filterRows);
const allChip = document.querySelector('.filter-chip[data-filter="all"]');
document.querySelectorAll('.filter-chip').forEach(c => c.addEventListener('click', () => {{
  if (c.dataset.filter === 'all') {{
    document.querySelectorAll('.filter-chip').forEach(x => x.classList.remove('active'));
    allChip.classList.add('active');
  }} else {{
    c.classList.toggle('active');
    const anyOther = Array.from(document.querySelectorAll('.filter-chip'))
      .some(x => x.dataset.filter !== 'all' && x.classList.contains('active'));
    if (anyOther) allChip.classList.remove('active');
    else allChip.classList.add('active');
  }}
  filterRows();
}}));

function rowMatches(r, f) {{
  const queries = +r.dataset.queries;
  const nps = +r.dataset.nps;
  const churn = r.dataset.churn;
  const trend = r.dataset.trend;
  if (f === 'active')    return queries >= 3;
  if (f === 'power')     return queries >= 20;
  if (f === 'detractor') return nps < 0 && queries >= 3;
  if (f === 'promoter')  return nps >= 20 && queries >= 3;
  if (f === 'errors')    return +r.dataset.errors > 0;
  if (f === 'churned')   return ['unsubscribed','uninstalled'].includes(churn);
  if (f === 'dormant')   return churn === 'dormant*';
  if (f === 'improving') return trend === 'improving';
  if (f === 'declining') return trend === 'declining';
  return true;
}}

function filterRows() {{
  const q = search.value.toLowerCase();
  const activeFilters = Array.from(document.querySelectorAll('.filter-chip.active'))
    .map(c => c.dataset.filter).filter(f => f !== 'all');
  const visible = [];
  rows.forEach(r => {{
    const nameOk = !q || r.dataset.name.includes(q);
    // AND semantics: row must pass every active filter
    const filterOk = activeFilters.every(f => rowMatches(r, f));
    const show = nameOk && filterOk;
    r.style.display = show ? '' : 'none';
    if (show) visible.push(r);
  }});
  updateKPIs(visible);
}}

function updateKPIs(visible) {{
  const fmt = n => n.toLocaleString('en-US');
  let queries=0, threads=0, users=0, errors=0, silent=0, prom=0, det=0, churned=0, dormant=0, active=0, weightedMean=0;
  visible.forEach(r => {{
    const q = +r.dataset.queries;
    queries  += q;
    threads  += +r.dataset.threads;
    users    += +r.dataset.users;
    errors   += +r.dataset.errors;
    silent   += +r.dataset.silent;
    prom     += +r.dataset.prom;
    det      += +r.dataset.det;
    weightedMean += (+r.dataset.mean) * q;
    if (q >= 3) active++;
    if (['unsubscribed','uninstalled'].includes(r.dataset.churn)) churned++;
    if (r.dataset.churn === 'dormant*') dormant++;
  }});
  const shops = visible.length;
  const mean = queries ? weightedMean / queries : 0;
  const nps = queries ? Math.round((prom/queries - det/queries) * 100) : 0;
  document.getElementById('kpi-shops').textContent   = fmt(shops);
  document.getElementById('kpi-active').textContent  = fmt(active);
  document.getElementById('kpi-queries').textContent = fmt(queries);
  document.getElementById('kpi-threads').textContent = fmt(threads);
  document.getElementById('kpi-users').textContent   = fmt(users);
  document.getElementById('kpi-users-sub').textContent = shops === rows.length ? 'all shops' : shops + ' shop' + (shops===1?'':'s');
  document.getElementById('kpi-mean').textContent    = mean.toFixed(2);
  const npsEl = document.getElementById('kpi-nps');
  npsEl.textContent = (nps>=0?'+':'') + nps;
  npsEl.style.color = nps >= 10 ? '#34d399' : nps >= -20 ? '#fb923c' : '#f87171';
  document.getElementById('kpi-churn').textContent   = fmt(churned);
  document.getElementById('kpi-dormant').textContent = fmt(dormant);
  document.getElementById('kpi-errors').textContent  = fmt(errors);
  document.getElementById('kpi-silent').textContent  = fmt(silent);
}}

let sortKey = 'nps', sortDir = 'desc';
document.querySelectorAll('th[data-sort]').forEach(th => {{
  th.addEventListener('click', (e) => {{
    if (e.target.closest('.debuggable') && document.body.classList.contains('debug')) return;
    const key = th.dataset.sort;
    if (sortKey === key) sortDir = (sortDir === 'asc' ? 'desc' : 'asc');
    else {{ sortKey = key; sortDir = 'desc'; }}
    document.querySelectorAll('th').forEach(x => x.classList.remove('sort-asc','sort-desc'));
    th.classList.add('sort-' + sortDir);
    rows.sort((a,b) => {{
      if (key==='name') {{
        const r = a.dataset.name.localeCompare(b.dataset.name);
        return sortDir==='asc' ? r : -r;
      }}
      if (key==='trend') {{
        const order = {{'trend-up':3,'trend-flat':2,'trend-down':1}};
        const av = Object.keys(order).find(c => a.querySelector('.'+c)) || '';
        const bv = Object.keys(order).find(c => b.querySelector('.'+c)) || '';
        const delta = (order[av]||0) - (order[bv]||0);
        return sortDir==='asc' ? delta : -delta;
      }}
      const dsKey = {{queries:'queries',threads:null,avgq:null,users:'users',weeks:'weeks',mean:'mean',nps:'nps',last:'last',inactive:'inactive',first:null,lowreasons:'lowcount'}}[key];
      let av, bv;
      if (dsKey) {{
        av = parseFloat(a.dataset[dsKey]) || 0;
        bv = parseFloat(b.dataset[dsKey]) || 0;
      }} else {{
        const idx = {{queries:1,threads:2,avgq:3,users:4,weeks:5,mean:6,nps:7,last:8,inactive:12,first:11}}[key];
        av = parseFloat(a.children[idx].innerText.replace(/[^\\d.\\-]/g,''))||0;
        bv = parseFloat(b.children[idx].innerText.replace(/[^\\d.\\-]/g,''))||0;
      }}
      return sortDir==='asc' ? av-bv : bv-av;
    }});
    rows.forEach(r => tbody.appendChild(r));
  }});
}});
document.querySelector('th[data-sort="queries"]').click();
</script>
</div></body></html>
'''

# ============================================================================
# PER-SHOP page
# ============================================================================
CURRENCY_PREFIX = {'USD': '$', 'EUR': '€', 'GBP': '£', 'INR': '₹', 'AUD': 'A$', 'CAD': 'C$', 'SGD': 'S$'}

def fmt_money(amount, currency=''):
    if not amount or amount <= 0: return '—'
    prefix = CURRENCY_PREFIX.get(currency, currency + ' ' if currency else '$')
    if amount >= 1_000_000: return f"{prefix}{amount/1_000_000:.2f}M"
    if amount >= 1_000:     return f"{prefix}{amount/1_000:.1f}K"
    return f"{prefix}{amount:,.0f}"

def fmt_int(n):
    n = int(n or 0)
    if n >= 1_000_000: return f"{n/1_000_000:.2f}M"
    if n >= 1_000:     return f"{n/1_000:.1f}K"
    return f"{n:,}"

def render_meta_cards(s):
    m = s['meta']
    cur = m['currency']
    # Customer row
    plan = m['datadrew_plan']
    plan_amt = m['datadrew_amount']
    plan_display = plan.title() if plan and plan != '—' else 'Free'
    plan_amt_str = f" · ${plan_amt:,.0f}/mo" if plan_amt > 0 else ''
    sub_badge = ''
    if m['subscription'] == 'CANCELLED': sub_badge = ' <span class="badge churned">cancelled</span>'
    elif m['subscription'] == 'UNINSTALLED': sub_badge = ' <span class="badge churned">uninstalled</span>'
    elif m['subscription'] and m['subscription'] != '—': sub_badge = f' <span class="badge ok">{html.escape(m["subscription"].lower())}</span>'
    reverse_trial_badge = f' <span class="badge">trial: {html.escape(m["reverse_trial"])}</span>' if m['reverse_trial'] and m['reverse_trial'] != '—' else ''

    integrations = []
    if m['int_facebook_ads']: integrations.append('Meta Ads')
    if m['int_google_ads']: integrations.append('Google Ads')
    if m['int_ga']: integrations.append('GA4')
    if m['int_klaviyo_rfm']: integrations.append('Klaviyo')
    integ_str = ' · '.join(f'<span class="badge ok">{i}</span>' for i in integrations) if integrations else '<span class="muted small">none connected</span>'

    gmv_str = fmt_money(m['gmv_monthly'], cur)
    orders_str = fmt_int(m['orders_monthly']) + ' orders' if m['orders_monthly'] > 0 else ''

    # Adoption row
    adopt_tiles = [
        ('Messages (90d)',    fmt_int(m['mp_messages']),                      'drew_ai_message_sent from Mixpanel'),
        ('File uploads',      fmt_int(m['mp_attachments']),                   f"has_attachments=true · {(m['mp_attachments']/m['mp_messages']*100):.1f}% of msgs" if m['mp_messages'] else 'Context/files attached'),
        ('Reports downloaded', fmt_int(m['mp_reports']),                      'drew_ai_report_downloaded (HTML export)'),
        ('Automations',        f"{m['mp_automations']} · {m['mp_automation_runs']} runs" if m['mp_automations'] or m['mp_automation_runs'] else '0',   'created · triggered'),
        ('Threads shared',     fmt_int(m['mp_thread_shared']),                'drew_ai_thread_shared'),
        ('Generation stops',   fmt_int(m['mp_gen_stopped']),                  'User pressed Stop (frustration signal)'),
    ]
    adopt_html = ''.join(
        f'<div class="kpi"><div class="lbl" title="{html.escape(tooltip)}">{lbl}</div>'
        f'<div class="val" style="font-size:20px">{val}</div></div>'
        for lbl, val, tooltip in adopt_tiles
    )

    lifetime_note = ''
    if m['lifetime_queries'] or m['lifetime_cost_usd']:
        lifetime_note = f'<div class="micro muted" style="margin-top:6px">Lifetime: {m["lifetime_queries"]:,} queries · ${m["lifetime_cost_usd"]:.2f} in model costs (Intercom)</div>'

    return f'''
<div class="card" style="margin-bottom:14px">
  <h2 style="margin-bottom:10px">Customer</h2>
  <div style="display:grid; grid-template-columns: repeat(4, 1fr); gap:14px">
    <div>
      <div class="lbl-mini">Monthly GMV</div>
      <div class="meta-val">{gmv_str}</div>
      <div class="micro muted">{orders_str}</div>
    </div>
    <div>
      <div class="lbl-mini">DataDrew plan</div>
      <div class="meta-val" style="color:#c084fc">{html.escape(plan_display)}{plan_amt_str}</div>
      <div class="micro muted">{sub_badge}{reverse_trial_badge}</div>
    </div>
    <div>
      <div class="lbl-mini">Shopify plan</div>
      <div class="meta-val" style="font-size:16px">{html.escape(m['shopify_plan'])}</div>
      <div class="micro muted">{fmt_int(m['customer_count'])} customers · {fmt_int(m['product_count'])} products</div>
    </div>
    <div>
      <div class="lbl-mini">Integrations connected</div>
      <div style="margin-top:4px">{integ_str}</div>
    </div>
  </div>
</div>

<div class="card" style="margin-bottom:22px">
  <h2 style="margin-bottom:10px">Platform adoption <span class="micro muted" style="font-weight:400">· last 90 days from Mixpanel</span></h2>
  <div class="kpi-grid" style="grid-template-columns: repeat(6, 1fr); margin-bottom:0">
    {adopt_html}
  </div>
  {lifetime_note}
</div>
'''

def build_shop_page(s):
    threads_json = json.dumps([{
        'n': i+1,
        'date': t['ts'].strftime('%b %d'),
        'time': t['ts'].strftime('%H:%M'),
        'user': t['user'].split('@')[0] if t['user'] else 'unknown',
        'queries': t['n'],
        'topic': t['topic'],
        'score': t['score'],
        'signals': t['signals'],
        'detail': t['detail'],
        'pos': t['pos'], 'neg': t['neg'],
        'status': t['status'],
        'avg_resp_len': t['avg_resp_len'],
        'q': [str(q)[:500] for q in t['queries']],
    } for i, t in enumerate(s['threads'])])

    # Per-shop metric data for debug panel
    score_calcs = '; '.join(f'T{i+1}={t["score"]}' for i, t in enumerate(s['threads'])) if len(s['threads']) <= 14 else f'T1..T{len(s["threads"])} scores summed'
    mean_calc_steps = [
        f'14 thread scores: {score_calcs}',
        f'sum = {sum(t["score"] for t in s["threads"])}',
        f'count = {len(s["threads"])}',
        f'result = {sum(t["score"] for t in s["threads"])} / {len(s["threads"])} = {s["mean"]:.2f}',
    ]
    nps_calc_steps = [
        f'Promoter queries (score 8-10): {s["prom"]}',
        f'Passive queries (score 6-7): {s["pas"]}',
        f'Detractor queries (score 0-5): {s["det"]}',
        f'Total queries: {s["total_queries"]}',
        f'NPS = ({s["prom"]} / {s["total_queries"]}) − ({s["det"]} / {s["total_queries"]}) × 100 = {s["nps"]:+d}',
    ]
    trend_calc_steps = [
        f'Recent 14d: {s["recent_count"]} threads, mean {s["recent_mean"] if s["recent_mean"] is not None else "—"}',
        f'Prior 14d: {s["prior_count"]} threads, mean {s["prior_mean"] if s["prior_mean"] is not None else "—"}',
        f'Delta: {s["trend_delta"] if s["trend_delta"] is not None else "N/A"} → {s["trend"]}',
    ]
    churn_steps = [f'Lookup shop_id {s["shop_id"]} in Mantle churn data:']
    if s['churn_detail'].get('status') not in (None, 'unknown'):
        churn_steps.append(f'Found: {s["churn_detail"]["status"]} on {s["churn_detail"].get("date","?")} from plan {s["churn_detail"].get("plan","?")}')
    else:
        churn_steps.append(f'Not in Mantle data.')
        churn_steps.append(f'Fallback: days_inactive = {s["days_inactive"]}')
        churn_steps.append(f'> 21d inactive → "dormant*" (inferred)' if s['days_inactive'] > 21 else f'≤ 21d → "active"')

    shop_debug_data = {
        'mean': {'value': f'{s["mean"]:.2f} / 10', 'steps': mean_calc_steps},
        'weighted': {'value': f'{s["weighted"]:.2f} / 10', 'steps': [
            f'sum(score × queries) = {sum(t["score"]*t["n"] for t in s["threads"])}',
            f'total queries = {s["total_queries"]}',
            f'weighted = {sum(t["score"]*t["n"] for t in s["threads"])} / {s["total_queries"]} = {s["weighted"]:.2f}',
        ]},
        'nps': {'value': f'{s["nps"]:+d}', 'steps': nps_calc_steps},
        'total_queries': {'value': s['total_queries'], 'steps': [f'COUNT(rows WHERE shop_id = {s["shop_id"]}) = {s["total_queries"]}']},
        'total_threads': {'value': s['total_threads'], 'steps': [f'COUNT(DISTINCT thread_id) = {s["total_threads"]}']},
        'avg_queries_per_thread': {'value': s['avg_queries_per_thread'], 'steps': [f'{s["total_queries"]} queries / {s["total_threads"]} threads = {s["avg_queries_per_thread"]}']},
        'users_count': {'value': s['users_count'], 'steps': [f'Distinct user_email values: {s["users_count"]}', 'Top users: ' + ', '.join(f'{u.split("@")[0]} ({c})' for u, c in list(s['users'].items())[:3])]},
        'weeks_active': {'value': s['weeks_active'], 'steps': [f'{s["weeks_active"]} distinct ISO weeks from {s["first_seen"].strftime("%b %d")} to {s["last_seen"].strftime("%b %d")}']},
        'peak_score': {'value': s['peak_score'], 'steps': [f'Best thread score: {s["peak_score"]}', f'Topic: "{s["peak_topic"][:80]}"']},
        'worst_score': {'value': s['worst_score'], 'steps': [f'Worst thread score: {s["worst_score"]}', f'Topic: "{s["worst_topic"][:80]}"']},
        'last_score': {'value': s['last_score'], 'steps': [f'Most recent thread score: {s["last_score"]}']},
        'trend': {'value': s['trend'], 'steps': trend_calc_steps},
        'errors': {'value': f'{s["errors"]} errors, {s["interrupted"]} interrupted, {s["busy"]} busy, {s["silent_queries"]} silent queries',
                  'steps': [f'COUNT(threads WHERE status=error) = {s["errors"]}',
                           f'COUNT(threads WHERE status=interrupted) = {s["interrupted"]}',
                           f'COUNT(threads WHERE status=busy) = {s["busy"]}',
                           f'COUNT(queries WHERE response_length=0) = {s["silent_queries"]} ({s["silent_rate"]:.1f}%)']},
        'silent_rate': {'value': f'{s["silent_rate"]:.1f}%', 'steps': [f'{s["silent_queries"]} silent / {s["total_queries"]} total = {s["silent_rate"]:.1f}%']},
        'primary_user': {'value': s['primary_user'], 'steps': [
            f'Top user by query count: {s["primary_user"]}',
            f'Queries: {int(s["primary_user_pct"]*s["total_queries"]/100)} of {s["total_queries"]} ({s["primary_user_pct"]}%)',
            'Agency?: ' + ('YES (domain mismatch)' if s['is_agency'] else 'No or unknown'),
        ]},
        'is_agency': {'value': 'Yes' if s['is_agency'] else 'No', 'steps': [
            f'Primary user: {s["primary_user"]}',
            f'Shop name: {s["name"]}',
            'Heuristic: domain match check' if s['confidence_name'] else 'Cannot determine — shop name unresolved',
        ]},
        'churn_status': {'value': s['churn_status'], 'steps': churn_steps},
        'days_inactive': {'value': f'{s["days_inactive"]}d', 'steps': [f'Today − last_seen ({s["last_seen"].strftime("%Y-%m-%d")}) = {s["days_inactive"]}d']},
        'avg_response_length': {'value': f'{s["avg_response_length"]} chars', 'steps': [f'Mean of response_length across {s["total_queries"]} queries = {s["avg_response_length"]}']},
    }

    name_ast = '<span class="asterisk" title="Not in shop_ids_names — derived from ID">*</span>' if not s['confidence_name'] else ''
    agency_ast = '<span class="asterisk" title="Heuristic: primary user domain ≠ shop name">*</span>' if s['is_agency'] else ''

    return f'''<!DOCTYPE html>
<html lang="en"><head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>{html.escape(s['name'])} — Drew AI Analysis</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
<style>{COMMON_CSS}
.kpi-grid {{ display:grid; grid-template-columns: repeat(6,1fr); gap:12px; margin-bottom:14px; }}
.kpi {{ background:#11151e; border:1px solid #1a1f2b; border-radius:12px; padding:14px 16px; }}
.kpi .lbl {{ font-size:10px; text-transform:uppercase; letter-spacing:0.06em; color:#8b93a7; margin-bottom:6px; }}
.kpi .val {{ font-size:24px; font-weight:600; letter-spacing:-0.02em; }}
.kpi .sub {{ font-size:10px; color:#6b7487; margin-top:2px; }}
.lbl-mini {{ font-size:10px; text-transform:uppercase; letter-spacing:0.06em; color:#8b93a7; margin-bottom:4px; }}
.meta-val {{ font-size:18px; font-weight:600; letter-spacing:-0.01em; }}
div.row {{ display:grid; grid-template-columns:1.6fr 1fr; gap:14px; margin-bottom:14px; }}
.chart-wrap {{ position:relative; height:260px; }}
.caret {{ display:inline-block; width:10px; color:#6b7487; transition:transform 0.15s; margin-right:4px; }}
tr.expanded .caret {{ transform:rotate(90deg); }}
tr.detail-row td {{ border-bottom:1px solid #1a1f2b; padding:14px 18px 16px 38px; font-size:12.5px; color:#b9c0d0; background:#0e1219; }}
tr.detail-row .q {{ margin:5px 0; padding-left:14px; border-left:2px solid #2a3142; }}
tr.detail-row .signal-reason {{ margin-top:10px; padding-top:10px; border-top:1px dashed #1a1f2b; font-size:11.5px; color:#8b93a7; }}
tr.detail-row .signal-reason span {{ display:inline-block; margin-right:12px; }}
tr.detail-row.hidden {{ display:none; }}
.signal-chip {{ display:inline-block; padding:2px 7px; border-radius:4px; font-size:10px; font-weight:600; margin:2px 3px 2px 0; font-family:ui-monospace,monospace; }}
.sig-pos {{ background:rgba(52,211,153,0.15); color:#34d399; }}
.sig-neg {{ background:rgba(248,113,113,0.17); color:#f87171; }}
.back-link {{ color:#8b93a7; font-size:13px; display:inline-block; margin-bottom:10px; }}
.back-link:hover {{ color:#e7ebf3; }}
</style>
</head><body><div class="wrap">

<a href="../index.html" class="back-link">← All shops</a>

<div class="header">
  <div>
    <h1>{html.escape(s['name'])}{name_ast}</h1>
    <p class="muted" style="margin-top:4px">shop_id <span class="mono">{s['shop_id']}</span> · {churn_badge(s['churn_status'])}{' · ' + html.escape(s['primary_user']) + ' (' + str(s['primary_user_pct']) + '%)' + agency_ast if s['primary_user'] else ''}</p>
  </div>
  <div style="text-align:right">
    <div class="debug-toggle" id="debugBtn" onclick="toggleDebug()">
      <span class="dot"></span>
      <span>Debug: <span id="debugState">OFF</span></span>
      <span class="micro muted">· D</span>
    </div>
    <div class="muted small" style="margin-top:10px">
      <div>{s['first_seen'].strftime('%b %d, %Y')} → {s['last_seen'].strftime('%b %d, %Y')}</div>
      <div>{s['total_queries']} queries · {s['total_threads']} threads · {s['weeks_active']} weeks</div>
    </div>
  </div>
</div>

{render_meta_cards(s)}

<div class="kpi-grid">
  <div class="kpi debuggable" data-metric="mean"><div class="lbl">Mean<span class="asterisk">*</span></div><div class="val" style="color:{'#34d399' if s['mean']>=7 else '#fb923c' if s['mean']>=5 else '#f87171'}">{s['mean']:.2f}</div><div class="sub">{s['total_threads']} threads</div></div>
  <div class="kpi debuggable" data-metric="weighted"><div class="lbl">Weighted<span class="asterisk">*</span></div><div class="val" style="color:{'#34d399' if s['weighted']>=7 else '#fb923c' if s['weighted']>=5 else '#f87171'}">{s['weighted']:.2f}</div><div class="sub">by query count</div></div>
  <div class="kpi debuggable" data-metric="nps"><div class="lbl">NPS<span class="asterisk">*</span></div><div class="val" style="color:{'#34d399' if s['nps']>=10 else '#fb923c' if s['nps']>=-20 else '#f87171'}">{s['nps']:+d}</div><div class="sub">{s['prom']}p / {s['pas']}ps / {s['det']}d</div></div>
  <div class="kpi debuggable" data-metric="trend"><div class="lbl">Trend<span class="asterisk">*</span></div><div class="val" style="font-size:18px">{trend_marker(s['trend'], s['trend_delta'])}</div><div class="sub">last 2 wks vs prior</div></div>
  <div class="kpi debuggable" data-metric="last_score"><div class="lbl">Last thread<span class="asterisk">*</span></div><div class="val"><span class="score-pill s{s['last_score']}">{s['last_score']}</span></div><div class="sub">most recent</div></div>
  <div class="kpi debuggable" data-metric="errors"><div class="lbl">Reliability</div><div class="val" style="color:{'#f87171' if (s['errors']+s['silent_queries'])>0 else '#34d399'}">{s['errors']}/{s['silent_queries']}</div><div class="sub">err / silent</div></div>
</div>

<div class="kpi-grid" style="grid-template-columns: repeat(6, 1fr); margin-bottom:22px">
  <div class="kpi debuggable" data-metric="total_queries"><div class="lbl">Queries</div><div class="val">{s['total_queries']}</div></div>
  <div class="kpi debuggable" data-metric="avg_queries_per_thread"><div class="lbl">Avg q/thread</div><div class="val">{s['avg_queries_per_thread']}</div><div class="sub">platform avg 4.4</div></div>
  <div class="kpi debuggable" data-metric="users_count"><div class="lbl">Users</div><div class="val">{s['users_count']}</div></div>
  <div class="kpi debuggable" data-metric="weeks_active"><div class="lbl">Weeks active</div><div class="val">{s['weeks_active']}</div></div>
  <div class="kpi debuggable" data-metric="days_inactive"><div class="lbl">Inactive</div><div class="val">{s['days_inactive']}<span style="font-size:13px;color:#6b7487">d</span></div></div>
  <div class="kpi debuggable" data-metric="avg_response_length"><div class="lbl">Avg resp len</div><div class="val">{s['avg_response_length']}</div><div class="sub">chars</div></div>
</div>

<div class="row">
  <div class="card">
    <h2>Sentiment trend</h2>
    <div class="chart-wrap"><canvas id="trendChart"></canvas></div>
  </div>
  <div class="card">
    <h2>Reaction distribution</h2>
    <div class="chart-wrap"><canvas id="npsChart"></canvas></div>
  </div>
</div>

<div class="card">
  <h2>Thread-by-thread · click any row to expand queries + signal reasoning</h2>
  <table>
    <thead><tr>
      <th style="width:4%"></th><th style="width:4%">#</th>
      <th style="width:11%">When</th><th style="width:12%">User</th>
      <th style="width:5%" class="num">Q's</th>
      <th>Topic (first query)</th>
      <th style="width:7%" class="num">Score</th>
      <th style="width:22%">Signals</th>
    </tr></thead>
    <tbody id="threadBody"></tbody>
  </table>
</div>

<div class="card caveat">
  <h2 style="color:#fbbf24">Scoring rubric (auto-applied to every thread)</h2>
  <p class="small muted" style="margin-bottom:10px">Baseline 5 (neutral). Signals add/subtract · cap [1,10]. Automated pattern matching on query text + AI response heuristics. Click any signal chip in the thread table to see which regex matched.</p>
  <div style="display:grid; grid-template-columns:1fr 1fr; gap:18px">
    <div>
      <h3 style="color:#34d399">Positive</h3>
      <table style="font-size:12.5px">
        <tr><td style="padding:5px 8px;color:#86efac"><span class="mono">SP1 +1</span></td><td style="padding:5px 8px">Insight-level output (numbers + insight phrase / structured response)</td></tr>
        <tr><td style="padding:5px 8px;color:#86efac"><span class="mono">MP1 +1</span></td><td style="padding:5px 8px">Structured response (tables, bold-label rows, or markdown headers)</td></tr>
        <tr><td style="padding:5px 8px;color:#86efac"><span class="mono">MP2 +1</span></td><td style="padding:5px 8px">≥3 coherent queries</td></tr>
        <tr><td style="padding:5px 8px;color:#86efac"><span class="mono">MP3 +1</span></td><td style="padding:5px 8px">Final query is specific drill-down</td></tr>
        <tr><td style="padding:5px 8px;color:#86efac"><span class="mono">MP4 +1</span></td><td style="padding:5px 8px">Follow-up refines (filter/compare/also)</td></tr>
      </table>
    </div>
    <div>
      <h3 style="color:#f87171">Negative</h3>
      <table style="font-size:12.5px">
        <tr><td style="padding:5px 8px;color:#fca5a5"><span class="mono">SN1 −1</span></td><td style="padding:5px 8px">Corrective pushback ("wrong", "off", "not what")</td></tr>
        <tr><td style="padding:5px 8px;color:#fca5a5"><span class="mono">SN2 −1</span></td><td style="padding:5px 8px">Prescriptive escalation (Steps:, shop_id)</td></tr>
        <tr><td style="padding:5px 8px;color:#fca5a5"><span class="mono">SN3 −1</span></td><td style="padding:5px 8px">Thread errored (hard failure)</td></tr>
        <tr><td style="padding:5px 8px;color:#fca5a5"><span class="mono">SN4 −1</span></td><td style="padding:5px 8px">Delivery failure (interrupted / busy / silent / soft-failed: "I can't / rate-limited")</td></tr>
        <tr><td style="padding:5px 8px;color:#fca5a5"><span class="mono">SN6 −1</span></td><td style="padding:5px 8px">Acknowledgment-only ("Let me gather data..." with no delivery)</td></tr>
      </table>
    </div>
  </div>
</div>

<div id="debugPanel" class="debug-panel"></div>

<footer><a href="../index.html">← Back to all shops</a> · Source: Drew AI datamart · Press <kbd>D</kbd> for debug mode</footer>

<script>
{DEBUG_JS.replace('__METRIC_DEFS__', json.dumps(METRIC_DEFS)).replace('__METRIC_DATA__', json.dumps(shop_debug_data))}

const threads = {threads_json};
const tbody = document.getElementById('threadBody');
threads.forEach(t => {{
  const tr = document.createElement('tr');
  tr.className = 'row';
  const sigHtml = t.signals.map(sg => {{
    const pos = ['SP1','SP2','SP3','MP1','MP2','MP3','MP4'].some(p => sg.startsWith(p));
    return '<span class="signal-chip ' + (pos?'sig-pos':'sig-neg') + '">' + sg + '</span>';
  }}).join('');
  tr.innerHTML = `
    <td><span class="caret">▶</span></td>
    <td class="mono muted">${{t.n}}</td>
    <td>${{t.date}} <span class="micro muted">${{t.time}}</span></td>
    <td class="small"><span class="badge">${{t.user.substring(0,18)}}</span></td>
    <td class="num mono">${{t.queries}}</td>
    <td class="small">${{t.topic.replace(/</g,'&lt;')}} ${{t.status==='error'?'<span class="badge err">ERROR</span>':t.status==='interrupted'?'<span class="badge warn">INTR</span>':t.status==='busy'?'<span class="badge warn">BUSY</span>':''}}</td>
    <td class="num"><span class="score-pill s${{t.score}}">${{t.score}}</span></td>
    <td>${{sigHtml || '<span class="muted micro">—</span>'}}</td>
  `;
  tbody.appendChild(tr);
  const dr = document.createElement('tr');
  dr.className = 'detail-row hidden';
  const reasons = t.detail.map(d => `<span><span class="signal-chip ${{d.weight>0?'sig-pos':'sig-neg'}}">${{d.code}} ${{d.weight>0?'+':''}}${{d.weight}}</span> ${{d.reason.replace(/</g,'&lt;')}}</span>`).join('');
  dr.innerHTML = `
    <td colspan="8">
      ${{t.q.map(q => '<div class="q">'+q.replace(/</g,'&lt;')+'</div>').join('')}}
      ${{reasons ? '<div class="signal-reason"><strong style="color:#fbbf24">Why these signals fired:</strong><br>' + reasons + '</div>' : ''}}
      <div class="signal-reason"><strong>Score calc:</strong> 5 (baseline) + ${{t.pos}} (positives) − ${{t.neg}} (negatives) = ${{t.score}} ${{t.avg_resp_len?' · avg response length ' + t.avg_resp_len + ' chars':''}}</div>
    </td>`;
  tbody.appendChild(dr);
  tr.addEventListener('click', () => {{ tr.classList.toggle('expanded'); dr.classList.toggle('hidden'); }});
}});

Chart.defaults.color = '#8b93a7';
Chart.defaults.font.family = '-apple-system,BlinkMacSystemFont,"Inter",sans-serif';
Chart.defaults.font.size = 11;
Chart.defaults.borderColor = '#1a1f2b';
const scoreColor = s => s>=8?'#34d399':s>=6?'#60a5fa':s>=4?'#fb923c':'#f87171';

new Chart(document.getElementById('trendChart'), {{
  type:'line',
  data:{{ labels: threads.map(t => `#${{t.n}} ${{t.date}}`),
    datasets:[{{ label:'Score', data: threads.map(t=>t.score),
      borderColor:'#fb923c', borderWidth:2.5, tension:0.35,
      pointRadius:5, pointBackgroundColor: threads.map(t=>scoreColor(t.score)),
      pointBorderColor:'#0b0d12', pointBorderWidth:2, fill:true,
      backgroundColor:'rgba(251,146,60,0.12)' }}]
  }},
  options:{{ responsive:true, maintainAspectRatio:false,
    scales:{{ y:{{min:0, max:10, ticks:{{stepSize:2}}, grid:{{color:'#1a1f2b'}}}}, x:{{grid:{{display:false}}}} }},
    plugins:{{ legend:{{display:false}},
      tooltip:{{ backgroundColor:'#1a1f2b', padding:10,
        callbacks:{{ afterLabel:(ctx)=>{{ const t=threads[ctx.dataIndex]; return t.user+' · '+t.queries+'q · '+t.signals.join(','); }} }} }} }}
  }}
}});

new Chart(document.getElementById('npsChart'), {{
  type:'doughnut',
  data:{{ labels:['Promoters (8-10)','Passives (6-7)','Detractors (0-5)'],
    datasets:[{{ data:[{s['prom']},{s['pas']},{s['det']}],
      backgroundColor:['#34d399','#60a5fa','#f87171'], borderColor:'#0b0d12', borderWidth:3 }}] }},
  options:{{ responsive:true, maintainAspectRatio:false, cutout:'68%',
    plugins:{{ legend:{{position:'bottom',labels:{{padding:10,font:{{size:11}},boxWidth:10,boxHeight:10}}}},
      tooltip:{{backgroundColor:'#1a1f2b',padding:10,
        callbacks:{{label:ctx=>`${{ctx.label}}: ${{ctx.parsed}} queries (${{({s['total_queries']} ? (ctx.parsed/{s['total_queries']}*100).toFixed(0) : 0)}}%)`}} }} }}
  }},
  plugins:[{{ id:'center', afterDraw(chart) {{
    const {{ctx,chartArea:{{width,height,top,left}}}} = chart;
    ctx.save();
    ctx.fillStyle = '{'#34d399' if s['nps']>=10 else '#fb923c' if s['nps']>=-20 else '#f87171'}';
    ctx.font = 'bold 28px -apple-system'; ctx.textAlign = 'center';
    ctx.fillText('{s['nps']:+d}', left+width/2, top+height/2-2);
    ctx.fillStyle = '#8b93a7'; ctx.font = '10px -apple-system';
    ctx.fillText('NPS', left+width/2, top+height/2+16);
    ctx.restore();
  }} }}]
}});
</script>
</div></body></html>
'''

# ============================================================================
# Write files
# ============================================================================
print('Writing index.html...')
(OUT / 'index.html').write_text(build_index())

print(f'Writing {len([s for s in shops if s["total_queries"] >= 3])} per-shop pages...')
for s in shops:
    if s['total_queries'] < 3:
        continue
    path = OUT / 'shops' / f"{s['slug']}.html"
    path.write_text(build_shop_page(s))

print(f'Done. Open {OUT}/index.html')
print(f'Churned shops: {len([s for s in shops if s["churn_status"] in ("unsubscribed","uninstalled")])}')
print(f'Dormant shops (21+d inactive): {len([s for s in shops if s["churn_status"] == "dormant*"])}')
print(f'Active shops: {len([s for s in shops if s["churn_status"] == "active"])}')
