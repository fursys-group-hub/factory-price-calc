# -*- coding: utf-8 -*-
"""허브 배포본의 원가 저장소: 라인레코더와 같은 사내 DB(DATABASE_URL)의 fp_ 표.

데이터링크는 이 PC에서만 열리므로, 이 PC가 뽑은 원가(server.py export 와 같은 칸)를 올려 두고 모두가 같이 본다.
조회 결과 모양은 server.py 의 데이터링크 조회(api_*)와 같다 → 화면은 어느 쪽이든 그대로.
"""
import base64, json, os, re, zlib

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

# 칸 이름(올리는 CSV 머리글) → DB 칸, 형식. 머리글은 server.py export 와 같아야 한다
KINDS = {
    'items': ('fp_items', [('단품코드', 'code', 'text'), ('색상', 'color', 'text'), ('단품명칭', 'name', 'text'),
                           ('표준구분', 'std', 'text'), ('사용구분', 'used', 'text'), ('등록공장판매가', 'registered', 'float8'),
                           ('마스터변경일', 'changed_at', 'text'), ('재료비', 'material', 'float8'), ('노무비', 'labor', 'float8'),
                           ('단가없는자재', 'no_price', 'int'), ('원가있음', 'has_cost', 'int'), ('점검대상', 'audit', 'int'),
                           ('원가기준', 'loaded_at', 'text'), ('제품구분', 'grp', 'text'), ('수출여부', 'is_export', 'text')], ['code']),
    'bom': ('fp_bom', [('단품코드', 'item_code', 'text'), ('색상', 'item_color', 'text'), ('자재코드', 'code', 'text'),
                       ('자재컬러', 'color', 'text'), ('자재명칭', 'name', 'text'), ('구분', 'kind', 'text'),
                       ('소요량', 'qty', 'float8'), ('단가', 'price', 'float8'), ('금액', 'amount', 'float8'), ('거래처', 'vendor', 'text')], ['item_code, item_color']),
    'mats': ('fp_mats', [('자재코드', 'code', 'text'), ('색상', 'color', 'text'), ('자재명', 'name', 'text'),
                         ('거래처', 'vendor', 'text'), ('단가', 'price', 'float8')], ['code']),
    # 오래된 단종품 · 나머지 재공의 BOM: 줄로 풀면 170만 줄이라 코드마다 한 줄로 압축해 둔다 (pack/unpack)
    'old': ('fp_bom_old', [('단품코드', 'item_code', 'text'), ('내용', 'body', 'text')], ['item_code']),
    # 주문품 기준정보 점검: 품목마다 server.py api_orders 한 줄을 JSON 그대로
    'orders': ('fp_orders', [('단품코드', 'code', 'text'), ('색상', 'color', 'text'), ('출고예정', 'out_qty', 'float8'), ('내용', 'body', 'text')], ['code, color']),
}
KIND_NAME = {'items': '품목', 'bom': 'BOM', 'mats': '자재단가', 'old': '보관 BOM', 'orders': '주문품 점검'}
LINE = ('itemColor', 'code', 'color', 'name', 'kind', 'qty', 'price', 'amount', 'vendor')


def pack(lines):
    return base64.b64encode(zlib.compress(json.dumps(lines, ensure_ascii=False, separators=(',', ':')).encode('utf-8'), 9)).decode()


def unpack(body):
    return [dict(zip(LINE, r)) for r in json.loads(zlib.decompress(base64.b64decode(body)))]


class NoData(Exception):
    pass


def ready():
    return bool(os.environ.get('DATABASE_URL'))


_pool = None


def connect():
    """접속은 모아 두고 다시 쓴다 (라인레코더 pg Pool과 같은 방식). 요청마다 새로 붙으면 풀러 접속이 가끔 15초씩 멈춘다"""
    global _pool
    if _pool is None:
        _pool = ConnectionPool(os.environ['DATABASE_URL'], min_size=1, max_size=2, kwargs={'connect_timeout': 15},
                               check=ConnectionPool.check_connection, open=True)
    return _pool.connection()


def rows(sql, *args):
    try:
        with connect() as cn:
            cur = cn.execute(sql, args)
            cols = [d.name for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]
    except psycopg.errors.UndefinedTable:
        raise NoData('원가 자료가 아직 없어요. 위 [원가 파일 올리기]로 올려 주세요')


HEAD = '''code, color, name, material, labor, no_price AS "noPrice", loaded_at AS "loadedAt", registered, std, used, grp'''


def api_cost(q, need):
    code, color = need(q, 'code'), q.get('color', '')
    return rows(f"SELECT {HEAD} FROM fp_items WHERE code=%s AND has_cost=1 AND (%s='' OR color=%s) ORDER BY color", code, color, color)


def api_bom(q, need):
    code, color = need(q, 'code'), need(q, 'color')
    got = rows("""SELECT code, coalesce(color, '') AS color, name, CASE WHEN kind='가공비' THEN 'labor' ELSE 'material' END AS kind, qty, price, amount, vendor
        FROM fp_bom WHERE item_code=%s AND item_color=%s ORDER BY kind DESC, amount DESC NULLS LAST, code""", code, color)
    if not got:
        got = [r for o in rows("SELECT body FROM fp_bom_old WHERE item_code=%s", code) for r in unpack(o['body']) if r.pop('itemColor') == color]
    if not got and rows("SELECT 1 FROM fp_items WHERE code=%s AND color=%s AND has_cost=1", code, color):
        raise NoData('BOM이 없는 품목이에요. 원가 자료에 BOM이 등록되어 있지 않아요')
    return got


def api_material(q, need):
    code = need(q, 'code')
    got = rows("SELECT code, color, name, vendor, price FROM fp_mats WHERE code IN (%s, %s) ORDER BY color", code, code + '-R000') + \
        rows("""SELECT code, color, max(name) AS name, '원가 BOM 가공비' AS vendor, price, 'labor' AS kind FROM fp_bom
            WHERE code IN (%s, %s) AND kind='가공비' GROUP BY code, color, price ORDER BY color, count(*) DESC""", code, code + '-R000')   # 같은 코드에 구매 자재(XX)와 도장 등 재공(WW)이 함께 있을 수 있어 둘 다 준다
    # 단종품이나 다른 재공 안에서만 쓰는 재공: 재공 BOM의 자기 가공비 줄
    seen = {r['color'] for r in got if r.get('kind') == 'labor'}
    for o in rows("SELECT item_code, body FROM fp_bom_old WHERE item_code IN (%s, %s)", code, code + '-R000'):
        got += [{**{k: r[k] for k in ('code', 'color', 'name', 'price', 'kind')}, 'vendor': '원가 BOM 가공비'} for r in unpack(o['body'])
                if r['kind'] == 'labor' and (r['code'], r['color']) == (o['item_code'], r['itemColor']) and r['color'] not in seen]
    return got


def api_items(q, need):
    """기준품 고르기 목록: 단품코드 앞글자로 (원가 있는 제품). 브랜드 거르기는 화면에서"""
    return rows("""SELECT code, color, name, used, grp FROM fp_items WHERE has_cost=1 AND code LIKE %s
        ORDER BY CASE used WHEN '사용' THEN 0 WHEN '개발' THEN 1 ELSE 2 END, code, color LIMIT 300""", need(q, 'q').upper().replace('%', '') + '%')


def api_base(q, need):
    code = need(q, 'code')
    r = rows("SELECT name FROM fp_items WHERE code=%s LIMIT 1", code)
    guess = (r[0]['name'] or '').split('-')[0].split('(')[0].strip().upper() if r else ''
    if not guess or guess == code:
        return []
    return rows("SELECT code, color FROM fp_items WHERE code=%s AND has_cost=1 ORDER BY color", guess)


def api_audit(q, need):
    return rows(f"""SELECT {HEAD}, changed_at AS "changedAt", is_export AS "export", has_cost AS "hasCost" FROM fp_items WHERE audit=1 ORDER BY code, color""")


def _checks_table(cn):
    cn.execute("""CREATE TABLE IF NOT EXISTS fp_checks (code text, color text, bom_ok boolean NOT NULL DEFAULT false, done boolean NOT NULL DEFAULT false,
        sent_on text, memo text, sig text, saved_by text, saved_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (code, color))""")
    cn.execute("ALTER TABLE fp_checks ADD COLUMN IF NOT EXISTS done_on text, ADD COLUMN IF NOT EXISTS auto boolean NOT NULL DEFAULT false")   # 완료한 날 · 이상 없어 자동 완료인가


TODAY = "to_char(now() AT TIME ZONE 'Asia/Seoul', 'YYYY-MM-DD')"


# ── 수주 이력: 출고가 끝나면 생산관리창에서 사라지므로, 매일 원가를 올릴 때 수주된 주문품을 쌓아 둔다 ──
def _log_table(cn):
    cn.execute("""CREATE TABLE IF NOT EXISTS fp_ordlog (code text, color text, first_on text NOT NULL, last_on text NOT NULL, qtys jsonb NOT NULL,
        body text NOT NULL, red boolean, PRIMARY KEY (code, color))""")   # qtys = [[날짜, 출고예정], …] 수량이 바뀐 날만, 빠진 날은 0. body = 마지막 수주 때의 기준정보, red = 마지막으로 본 BOM 미확정 여부


def log_orders(cn):
    _log_table(cn)
    _plan_table(cn)
    day = cn.execute(f'SELECT {TODAY}').fetchone()[0]
    now = {(c, k): (q, b) for c, k, q, b in cn.execute('SELECT code, color, out_qty, body FROM fp_orders WHERE out_qty > 0')}
    if not now:   # 생산관리창 자료가 비어 온 날은 모두 출고된 것으로 잘못 적지 않는다
        return
    red = (cn.execute('SELECT red FROM fp_plan').fetchone() or ({},))[0]
    old = {(c, k): q for c, k, q in cn.execute('SELECT code, color, qtys FROM fp_ordlog')}
    for key, (q, body) in now.items():
        qtys = [x for x in old.get(key, []) if x[0] != day]
        if not qtys or qtys[-1][1] != q:
            qtys.append([day, q])
        cn.execute("""INSERT INTO fp_ordlog VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (code, color) DO UPDATE
            SET last_on=excluded.last_on, qtys=excluded.qtys, body=excluded.body, red=coalesce(excluded.red, fp_ordlog.red)""", (*key, day, day, Jsonb(qtys), body, red.get('|'.join(key))))
    for key, qtys in old.items():
        if key not in now and qtys[-1][1]:
            cn.execute('UPDATE fp_ordlog SET qtys=%s WHERE code=%s AND color=%s', (Jsonb([x for x in qtys if x[0] != day] + [[day, 0]]), *key))


# ── BOM 구성확정: 일반 생산관리창 엑셀(grd_list00_*.xls)에서 품목코드 칸이 붉은색이면 미확정. 데이터링크에는 이 값이 없어 파일로 받는다 ──
def _plan_table(cn):
    cn.execute("""CREATE TABLE IF NOT EXISTS fp_plan (id int PRIMARY KEY DEFAULT 1 CHECK (id=1), at text NOT NULL, red jsonb NOT NULL,
        saved_by text, saved_at timestamptz NOT NULL DEFAULT now())""")


def read_plan(raw):
    """{품목코드|색상: 붉은색인가}"""
    import xlrd
    try:
        book = xlrd.open_workbook(file_contents=raw, formatting_info=True)
    except Exception:
        raise ValueError('엑셀(.xls)을 읽지 못했어요. 일반 생산관리창에서 내려받은 파일 그대로 올려 주세요')
    sh = book.sheet_by_index(0)
    head = [str(sh.cell_value(0, c)).replace('\n', '').replace(' ', '') for c in range(sh.ncols)] if sh.nrows else []
    if any(h not in head for h in ('품목코드', '색상', '포장라인', '재고구분')):
        raise ValueError('일반 생산관리창 파일이 아니에요 (품목코드 · 색상 · 포장라인 · 재고구분 칸이 있어야 해요)')
    ci, ki, out = head.index('품목코드'), head.index('색상'), {}
    for r in range(1, sh.nrows):
        code, color = (str(sh.cell_value(r, c)).strip() for c in (ci, ki))
        if code and code != '품목코드':
            bg = book.xf_list[sh.cell_xf_index(r, ci)].background
            out[f'{code}|{color}'] = bool(bg.fill_pattern) and book.colour_map.get(bg.pattern_colour_index) == (255, 0, 0)
    if not out:
        raise ValueError('파일에 품목이 없어요')
    return out


def save_plan(name, raw, user):
    m = re.search(r'(\d{4})(\d\d)(\d\d)(\d\d)(\d\d)\d\d', name)
    if not m:
        raise ValueError('파일 이름에 내려받은 시각이 없어요. 이름을 바꾸지 않은 파일(grd_list00_날짜시각.xls)로 올려 주세요')
    at, red = '{}-{}-{} {}:{}'.format(*m.groups()), read_plan(raw)
    with connect() as cn:
        _plan_table(cn)
        old = cn.execute('SELECT at FROM fp_plan').fetchone()
        if old and old[0] > at:
            raise ValueError(f'더 새로운 파일({old[0]})이 이미 올라가 있어요. 고른 파일은 {at} 것이에요')
        cn.execute("""INSERT INTO fp_plan (at, red, saved_by) VALUES (%s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET at=excluded.at, red=excluded.red, saved_by=excluded.saved_by, saved_at=now()""", (at, Jsonb(red), user))
        _log_table(cn)
        cn.execute("UPDATE fp_ordlog SET red=(%s::jsonb->>(code || '|' || color))::boolean WHERE %s::jsonb ? (code || '|' || color)", (Jsonb(red), Jsonb(red)))
    return {'ok': True, 'at': at, 'n': len(red), 'red': sum(red.values())}


# ── 재공 BOM 확정: ERP 실시간 조회(livebom) 결과를 품목마다 최신 한 줄로 남겨 모두가 같이 본다 ──
def _wip_table(cn):
    cn.execute("""CREATE TABLE IF NOT EXISTS fp_wip (code text, color text, n int NOT NULL, unfixed jsonb NOT NULL, at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (code, color))""")


def save_wip(code, color, lines):
    """n = 재공 수 (ERP에 BOM이 없으면 -1), unfixed = 확정 안 된 재공"""
    wip = [r for r in lines if r['kind'] == 'labor']
    n, un = len(wip) if lines else -1, [{k: r[k] for k in ('code', 'color', 'name')} for r in wip if not r['fixed']]
    with connect() as cn:
        _wip_table(cn)
        at = cn.execute("""INSERT INTO fp_wip (code, color, n, unfixed) VALUES (%s, %s, %s, %s)
            ON CONFLICT (code, color) DO UPDATE SET n=excluded.n, unfixed=excluded.unfixed, at=now()
            RETURNING to_char(at AT TIME ZONE 'Asia/Seoul', 'YYYY-MM-DD HH24:MI')""", (code, color, n, Jsonb(un))).fetchone()[0]
    return {'ok': True, 'wipN': n, 'wipOpen': un, 'wipAt': at}


def api_orders(q, need):
    """주문품 기준정보 점검 목록 + 점검자가 남긴 것 (BOM 확정 확인 · 단가 문서 상신일 · 완료 · 메모). sig = 완료를 누를 때의 값, 뒤에 값이 바뀌면 화면이 다시 표시한다"""
    with connect() as cn:
        _checks_table(cn)
        _plan_table(cn)
        _wip_table(cn)
        _log_table(cn)
        at, red = cn.execute('SELECT at, red FROM fp_plan').fetchone() or (None, {})
    # 지금 목록 + 지난 수주 가운데 단종 등으로 목록에서 빠진 것(마지막 수주 때 내용)
    got = rows("""SELECT o.code, o.color, o.body, l.first_on AS "firstOn", l.last_on AS "lastOn", l.qtys, l.red AS "lastRed", coalesce(c.bom_ok, false) AS "bomOk", coalesce(c.done, false) AS done,
        coalesce(c.auto, false) AS auto, coalesce(c.done_on, to_char(c.saved_at AT TIME ZONE 'Asia/Seoul', 'YYYY-MM-DD')) AS "doneOn", c.sent_on AS "sentOn", c.memo, c.sig,
        c.saved_by AS "savedBy", to_char(c.saved_at AT TIME ZONE 'Asia/Seoul', 'YYYY-MM-DD HH24:MI') AS "savedAt",
        w.n AS "wipN", w.unfixed AS "wipOpen", to_char(w.at AT TIME ZONE 'Asia/Seoul', 'YYYY-MM-DD HH24:MI') AS "wipAt", o.gone
        FROM (SELECT code, color, body, false AS gone FROM fp_orders
              UNION ALL SELECT code, color, body, true FROM fp_ordlog g WHERE NOT EXISTS (SELECT 1 FROM fp_orders x WHERE x.code=g.code AND x.color=g.color)) o
        LEFT JOIN fp_ordlog l ON l.code=o.code AND l.color=o.color LEFT JOIN fp_checks c ON c.code=o.code AND c.color=o.color
        LEFT JOIN fp_wip w ON w.code=o.code AND w.color=o.color ORDER BY o.code, o.color""")
    out = []
    for r in got:
        gone, last = r.pop('gone'), r.pop('lastRed')
        # bomRed: 생산관리창 파일에서 붉은색인가. 지금 파일에 없으면 마지막으로 본 값, 본 적 없으면 None
        out.append({**json.loads(r.pop('body')), **r, **({'outQty': None} if gone else {}), 'planAt': at, 'bomRed': red.get(f"{r['code']}|{r['color']}", last)})
    return out


def save_check(body, user):
    code, color = str(body.get('code') or '').strip(), str(body.get('color') or '').strip()
    if not code or not color:
        raise ValueError('단품코드와 색상을 확인해 주세요')
    with connect() as cn:
        _checks_table(cn)
        at, auto, on = cn.execute(f"""INSERT INTO fp_checks (code, color, bom_ok, done, sent_on, memo, sig, saved_by, done_on) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, {TODAY})
            ON CONFLICT (code, color) DO UPDATE SET bom_ok=excluded.bom_ok, done=excluded.done, sent_on=excluded.sent_on, memo=excluded.memo, sig=excluded.sig, saved_by=excluded.saved_by, saved_at=now(),
              auto=excluded.done AND fp_checks.done AND fp_checks.auto AND fp_checks.sig=excluded.sig,
              done_on=CASE WHEN fp_checks.done AND fp_checks.sig=excluded.sig THEN fp_checks.done_on ELSE excluded.done_on END
            RETURNING to_char(saved_at AT TIME ZONE 'Asia/Seoul', 'YYYY-MM-DD HH24:MI'), auto, done_on""",
                        (code, color, bool(body.get('bomOk')), bool(body.get('done')), str(body.get('sentOn') or '')[:10] or None, str(body.get('memo') or '')[:500], str(body.get('sig') or '')[:5000], user)).fetchone()
    return {'ok': True, 'savedAt': at, 'savedBy': user, 'auto': auto, 'doneOn': on}


def save_auto(body):
    """이상 없는 품목을 완료로 남긴다 (판정은 화면). 이미 완료면 값(sig)만 새로 하고 완료한 날 · 메모 · 저장한 사람은 그대로"""
    got = [(str(r['code']), str(r['color']), str(r['sig'])[:5000]) for r in body.get('rows') or []]
    with connect() as cn:
        _checks_table(cn)
        day = cn.execute(f'SELECT {TODAY}').fetchone()[0]
        for r in got:
            cn.execute("""INSERT INTO fp_checks (code, color, done, auto, sig, done_on) VALUES (%s, %s, true, true, %s, %s)
                ON CONFLICT (code, color) DO UPDATE SET done=true, sig=excluded.sig, auto=NOT fp_checks.done OR fp_checks.auto,
                  done_on=CASE WHEN fp_checks.done THEN fp_checks.done_on ELSE excluded.done_on END""", (*r, day))
    return {'ok': True, 'n': len(got), 'doneOn': day}


def info():
    try:
        got = rows("SELECT kind, n, loaded_at AS \"loadedAt\", to_char(uploaded_at AT TIME ZONE 'Asia/Seoul', 'YYYY-MM-DD HH24:MI') AS \"uploadedAt\" FROM fp_meta")
    except NoData:
        got = []
    return {r['kind']: r for r in got}


def _val(v, typ):
    if v is None or v == '':
        return None
    return float(v) if typ == 'float8' else int(float(v)) if typ == 'int' else v.replace('\x00', '')


def upload(body):
    """올리기는 3단계: start(임시 표) → rows(여러 번) → finish(바꿔치기). 바꿔치기 전까지 기존 자료를 그대로 본다"""
    kind, step = body.get('kind'), body.get('step')
    if kind not in KINDS or step not in ('start', 'rows', 'finish'):
        raise ValueError('kind·step 값을 확인해 주세요')
    table, cols, idx = KINDS[kind]
    new = table + '_new'
    with connect() as cn:
        if step == 'start':
            cn.execute(f"DROP TABLE IF EXISTS {new}")
            cn.execute(f"CREATE TABLE {new} ({', '.join(f'{c} {t}' for _, c, t in cols)})")
            return {'ok': True}
        if step == 'rows':
            head = body.get('head') or []
            miss = [h for h, _, _ in cols if h not in head]
            if miss:
                raise ValueError(f'{KIND_NAME[kind]} 파일에 칸이 없어요: {", ".join(miss)}')
            pos = [head.index(h) for h, _, _ in cols]
            data = body.get('rows') or []
            with cn.cursor().copy(f"COPY {new} ({', '.join(c for _, c, _ in cols)}) FROM STDIN") as cp:
                for r in data:
                    cp.write_row([_val(r[i] if i < len(r) else None, t) for i, (_, _, t) in zip(pos, cols)])
            return {'ok': True, 'rows': len(data)}
        n = cn.execute(f"SELECT count(*) FROM {new}").fetchone()[0]
        if not n:
            raise ValueError(f'{KIND_NAME[kind]} 자료가 비어 있어요')
        loaded = cn.execute(f"SELECT max(loaded_at) FROM {new}").fetchone()[0] if kind == 'items' else None
        cn.execute(f"DROP TABLE IF EXISTS {table}")
        cn.execute(f"ALTER TABLE {new} RENAME TO {table}")
        for i, c in enumerate(idx):
            cn.execute(f"CREATE INDEX {table}_i{i} ON {table} ({c})")
        if kind == 'orders':
            log_orders(cn)
        cn.execute("""CREATE TABLE IF NOT EXISTS fp_meta (kind text PRIMARY KEY, n int, loaded_at text, uploaded_at timestamptz)""")
        cn.execute("""INSERT INTO fp_meta VALUES (%s, %s, %s, now()) ON CONFLICT (kind)
            DO UPDATE SET n=excluded.n, loaded_at=coalesce(excluded.loaded_at, fp_meta.loaded_at), uploaded_at=now()""", (kind, n, loaded))
        return {'ok': True, 'rows': n}


# ── 주문품 단가 점검 기록: 의뢰번호로 나중에 찾아본다. 같은 의뢰를 다시 저장하면 새 줄로 쌓인다 (이력) ──
QUOTE_COLS = [('reqNo', 'req_no'), ('reqId', 'req_id'), ('reqText', 'req_text'), ('kind', 'kind'), ('brand', 'brand'),
              ('afterCode', 'after_code'), ('afterColor', 'after_color'), ('baseCode', 'base_code'), ('baseColor', 'base_color'),
              ('price', 'price'), ('exportPrice', 'export_price'), ('domesticPrice', 'domestic_price'), ('quote', 'quote'),
              ('changes', 'changes')]
LIST = """id, to_char(saved_at AT TIME ZONE 'Asia/Seoul', 'YYYY-MM-DD HH24:MI') AS "savedAt", saved_by AS "savedBy",
    req_no AS "reqNo", req_id AS "reqId", req_text AS "reqText", kind, brand, after_code AS "afterCode", after_color AS "afterColor",
    base_code AS "baseCode", base_color AS "baseColor", price, export_price AS "exportPrice", domestic_price AS "domesticPrice",
    quote, changes, (data->>'snapshot') IS NOT NULL AS "hasSnap",
    jsonb_array_length(coalesce(data->'files', '[]'::jsonb)) AS "nFiles" """


def _quotes_table(cn):
    cn.execute("""CREATE TABLE IF NOT EXISTS fp_quotes (id bigserial PRIMARY KEY, saved_at timestamptz NOT NULL DEFAULT now(), saved_by text,
        req_no text NOT NULL, req_text text, kind text, brand text, after_code text, after_color text, base_code text, base_color text,
        price float8, export_price float8, domestic_price float8, quote float8, changes text, data jsonb)""")
    cn.execute("ALTER TABLE fp_quotes ADD COLUMN IF NOT EXISTS req_id text")   # 한 의뢰번호에 ID 여러 개


# 견적서 첨부: 파일은 fp_files, 기록에는 data.files = [{id, name, size}] 만 남긴다
FILE_MAX = 10_000_000
FILE_TYPES = {'pdf': 'application/pdf', 'png': 'image/png', 'jpg': 'image/jpeg', 'jpeg': 'image/jpeg', 'gif': 'image/gif', 'webp': 'image/webp',
              **{x: 'application/octet-stream' for x in ('xlsx', 'xls', 'csv', 'docx', 'doc', 'hwp', 'hwpx', 'msg', 'eml', 'zip')}}


def _files_table(cn):
    cn.execute("""CREATE TABLE IF NOT EXISTS fp_files (id bigserial PRIMARY KEY, saved_at timestamptz NOT NULL DEFAULT now(), saved_by text,
        name text NOT NULL, size int NOT NULL, body bytea NOT NULL)""")


def file_type(name):
    return FILE_TYPES.get(name.rsplit('.', 1)[-1].lower()) if '.' in name else None


def save_file(name, body, user):
    name = ''.join(c for c in name if c.isprintable() and c not in '/\\')[-150:].strip()
    if not file_type(name):
        raise ValueError('넣을 수 없는 파일 형식이에요 (PDF · 사진 · 엑셀 · 워드 · 한글 · 메일 · ZIP)')
    if not body or len(body) > FILE_MAX:
        raise ValueError('파일은 하나에 10MB까지 넣을 수 있어요')
    with connect() as cn:
        _files_table(cn)
        new = cn.execute('INSERT INTO fp_files (saved_by, name, size, body) VALUES (%s, %s, %s, %s) RETURNING id', (user, name, len(body), body)).fetchone()[0]
    return {'id': new, 'name': name, 'size': len(body)}


def get_file(fid):
    with connect() as cn:
        _files_table(cn)
        return cn.execute('SELECT name, body FROM fp_files WHERE id=%s', (fid,)).fetchone()


def api_quotes(q, need):
    with connect() as cn:
        _quotes_table(cn)
        word = '%' + q.get('q', '').replace('%', '') + '%'
        bare = '%' + ''.join(c for c in q.get('q', '') if c not in '%- ') + '%'   # 의뢰번호·코드는 - 와 띄어쓰기 없이도 찾는다 (F20261201596 = F2026-12-01-596)
        cur = cn.execute(f"""SELECT {LIST} FROM fp_quotes
            WHERE replace(replace(req_no, '-', ''), ' ', '') ILIKE %s OR req_id ILIKE %s OR req_text ILIKE %s
               OR replace(after_code, '-', '') ILIKE %s OR replace(base_code, '-', '') ILIKE %s
            ORDER BY saved_at DESC LIMIT 300""", (bare, word, word, bare, bare))
        cols = [d.name for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def api_quote(q, need):
    got = rows(f"SELECT {LIST}, data FROM fp_quotes WHERE id=%s", int(need(q, 'id')))
    if not got:
        raise NoData('그 기록을 찾지 못했어요')
    return got


def save_quote(body, user):
    if not str(body.get('reqNo') or '').strip():
        raise ValueError('의뢰번호를 넣어 주세요')
    vals = [body.get(k) for k, _ in QUOTE_COLS]
    data, drop = body.get('data') or {}, [int(i) for i in body.get('dropFiles') or []]
    with connect() as cn:
        _quotes_table(cn)
        _files_table(cn)
        # 같은 의뢰번호 + ID(- · 띄어쓰기 · 대소문자 무시)는 한 줄만: 이전 기록을 지우고 최신으로 남긴다
        gone = cn.execute("""DELETE FROM fp_quotes WHERE upper(regexp_replace(coalesce(req_no, ''), '[[:space:]-]', '', 'g')) = upper(regexp_replace(coalesce(%s, ''), '[[:space:]-]', '', 'g'))
            AND upper(regexp_replace(coalesce(req_id, ''), '[[:space:]-]', '', 'g')) = upper(regexp_replace(coalesce(%s, ''), '[[:space:]-]', '', 'g'))
            RETURNING data->'files'""", [body.get('reqNo'), body.get('reqId')]).fetchall()
        # 이전 기록의 첨부는 화면에서 지운 것만 빼고 이어받는다 (새로 산정해 덮어써도 견적서가 사라지지 않게)
        files = data.get('files') or []
        for (old,) in gone:
            files += [f for f in old or [] if f['id'] not in drop and f['id'] not in [x['id'] for x in files]]
        data['files'] = files
        new = cn.execute(f"""INSERT INTO fp_quotes (saved_by, {', '.join(c for _, c in QUOTE_COLS)}, data)
            VALUES (%s, {', '.join(['%s'] * len(QUOTE_COLS))}, %s) RETURNING id""",
                         [user] + vals + [Jsonb(data)]).fetchone()[0]
        if drop:   # 지운 첨부는 다른 기록이 쓰지 않을 때만 실제로 지운다
            cn.execute("""DELETE FROM fp_files f WHERE id = ANY(%s) AND NOT EXISTS (SELECT 1 FROM fp_quotes q
                WHERE q.data->'files' @> jsonb_build_array(jsonb_build_object('id', f.id)))""", (drop,))
    return {'ok': True, 'id': new, 'replaced': len(gone), 'files': files}
