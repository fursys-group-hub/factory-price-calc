# -*- coding: utf-8 -*-
"""공장판매가 앱 서버: index.html + 원가 조회 API.

두 가지로 돈다 (화면은 같다)
- 이 PC: 데이터링크(FGDW)를 바로 조회. 계정은 환경변수 DW_USER · DW_PASSWORD, 없으면 DW_ENV_FILE(기본 .env.local)
- 허브 배포본: 환경변수 DATABASE_URL(라인레코더와 같은 사내 DB)의 fp_ 표를 조회 (store.py). 원가는 이 PC가 올림
- [현재 BOM 확인]만 ERP 실시간 조회 (livebom.py). 환경변수 KONG_BASE · DATA_API_KEY 필요

명령 (이 PC)
  python server.py [포트]          화면 + 데이터링크 조회 (127.0.0.1)
  python server.py export [폴더]   원가 파일 5개(CSV)를 만든다 (기본 다운로드 폴더)
  python server.py push            원가를 뽑아 허브 앱에 바로 올린다. .env.local 의 FP_HUB_SESSION(이 앱에 로그인한 쿠키 __hub_session) 필요
"""
import csv, datetime as dt, json, os, re, sys, time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import livebom

HERE = Path(__file__).resolve().parent
COST = 'sidiz.DM_ERP_시디즈_제품자재비가공비조회_PCO0080_M01'
MASTER = '[group].DM_ERP_사별단품마스터목록_TII0040_M01'
KIND = "제품구분 IN (N'시디즈제품', N'사무의자제품', N'일룸의자제품')"   # 등록가 점검 대상. 화면에서 시디즈=시디즈제품, 관계사=사무의자·일룸의자제품으로 나눈다
# 제품구분 표시: 시디즈 마스터는 제품구분 그대로, 다른 회사(퍼시스·팀스·일룸…) 품목은 '회사·제품구분' — 화면의 복합 주문품에서 기준품으로 쓴다
GRP = "CASE WHEN m.회사=N'시디즈' THEN m.제품구분 ELSE m.회사+N'·'+ISNULL(m.제품구분, N'') END"
# 같은 코드·색상이 여러 회사 마스터에 있으면 시디즈 줄을 먼저
PICK = "ROW_NUMBER() OVER (PARTITION BY 단품코드, 단품색상 ORDER BY CASE WHEN 회사=N'시디즈' THEN 0 ELSE 1 END, 최종변경일시 DESC)"
PRICE = 'sidiz.DM_ERP_시디즈_거래처별단가조회_BPR0020_M01'
FACTOR = 'sidiz.DM_ERP_시디즈_FACTOR관리_PCO0010_M01'   # 수출여부: 1=수출, 그 밖(0·미등록)=내수
PLANT = 'PSE'
PLAN = 'sidiz.DM_ERP_시디즈_일반_생산계획관리_PPI0010_M01'   # 일반 생산관리창. 하루치만 있고 한 달쯤 뒤 납기까지의 출고예정이 들어 있다
ITEM = '[group].[DM_단품마스터+소속법인사별단품마스터]'   # 단품마스터: 회사구분 · 비고 · 기준품 · 첫주문일 (품목마다 소속 회사 한 줄)
AUDIT_TTL = 600   # 초. 원본은 하루 한 번(새벽) 적재


def settings():
    e = {}
    p = Path(os.environ.get('DW_ENV_FILE') or HERE / '.env.local')
    if p.exists():
        for line in p.read_text(encoding='utf-8').splitlines():
            if '=' in line and not line.strip().startswith('#'):
                k, v = line.split('=', 1)
                e[k.strip()] = v.strip()
    e.update({k: v for k, v in os.environ.items() if k.startswith(('DW_', 'FP_'))})
    return e


def connect():
    e = settings()
    if not e.get('DW_USER') or not e.get('DW_PASSWORD'):
        raise RuntimeError('데이터링크 계정(DW_USER, DW_PASSWORD)이 설정되지 않았어요')
    import pyodbc   # 이 PC 전용. 허브 배포본에는 없다
    return pyodbc.connect(
        f"DRIVER={{{e.get('DW_DRIVER', 'SQL Server')}}};SERVER={e.get('DW_HOST', '192.9.201.23')},{e.get('DW_PORT', '1672')};"
        f"DATABASE={e.get('DW_DB', 'fgdw')};UID={e['DW_USER']};PWD={e['DW_PASSWORD']}", timeout=20)


def stream(sql, *args):
    cn = connect()
    try:
        cur = cn.cursor()
        cur.execute(sql, *args)
        while part := cur.fetchmany(5000):
            yield from part
    finally:
        cn.close()


def query(sql, *args):
    cn = connect()
    try:
        cur = cn.cursor()
        cur.execute(sql, *args)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        cn.close()


SUMS = """SUM(CASE WHEN [자재비/가공비]=N'자재비' THEN [자재(가공)비] END) AS material,
  SUM(CASE WHEN [자재비/가공비]=N'가공비' THEN [자재(가공)비] END) AS labor,
  SUM(CASE WHEN [자재비/가공비]=N'자재비' AND ISNULL([자재(가공)단가],0)=0 THEN 1 ELSE 0 END) AS noPrice,
  MAX(ETL적재일시) AS loadedAt"""


def api_cost(q):
    """단품코드(+색상)의 재료비·노무비 합계와 등록가. 색상을 비우면 그 코드의 모든 색상"""
    code, color = need(q, 'code'), q.get('color', '')
    more, args = (' AND [단품(재공)컬러]=?', [color]) if color else ('', [])
    rows = query(f"""SELECT [단품(재공)코드] AS code, [단품(재공)컬러] AS color, MAX([단품(재공)명]) AS name, {SUMS}
        FROM {COST} WHERE 사업장코드=? AND [단품(재공)코드]=?{more}
        GROUP BY [단품(재공)코드], [단품(재공)컬러] ORDER BY 2""", PLANT, code, *args)
    reg = {r['color']: r for r in query(f"""SELECT color, name, registered, std, used, grp FROM (SELECT m.단품색상 AS color, m.단품명칭 AS name,
          m.공장판매가 AS registered, m.표준구분 AS std, m.사용구분 AS used, {GRP} AS grp, {PICK} AS rn FROM {MASTER} m WHERE m.단품코드=?) x WHERE rn=1""", code)}
    rows = [r for r in rows if r['color'] in reg]
    for r in rows:
        m = reg.get(r['color'], {})
        r.update(name=m.get('name') or r['name'], registered=m.get('registered'), std=m.get('std'), used=m.get('used'), grp=m.get('grp'))
    return rows


def api_bom(q):
    """자재·가공비 줄 전체"""
    return query(f"""SELECT 자재코드 AS code, 자재컬러 AS color, 자재명칭 AS name,
          CASE WHEN [자재비/가공비]=N'가공비' THEN 'labor' ELSE 'material' END AS kind,
          소요량 AS qty, [자재(가공)단가] AS price, [자재(가공)비] AS amount, 주거래처 AS vendor
        FROM {COST} WHERE 사업장코드=? AND [단품(재공)코드]=? AND [단품(재공)컬러]=?
        ORDER BY [자재비/가공비] DESC, [자재(가공)비] DESC, 자재코드""", PLANT, need(q, 'code'), need(q, 'color'))


def api_material(q):
    """자재코드의 현재 주거래처 단가 (색상별)"""
    return query(f"""SELECT 자재코드 AS code, 색상 AS color, 자재명 AS name, 거래처명 AS vendor, 자재단가 AS price
        FROM {PRICE} WHERE 사업장코드=? AND 자재코드 IN (?, ?) AND 거래구분=N'주거래' AND 상태=N'사용중'
          AND 확정구분 LIKE N'확정%' AND 통화='KRW' ORDER BY 색상""", PLANT, need(q, 'code'), q['code'] + '-R000') + api_labor(q)


def api_labor(q):
    """재공(가공비) 코드: 원가 BOM에서 그 코드의 가공단가 (가장 많이 쓰인 값). 구매 자재와 코드가 같고 색상만 다를 수 있다"""
    return query(f"""SELECT 자재코드 AS code, 자재컬러 AS color, MAX(자재명칭) AS name, N'원가 BOM 가공비' AS vendor, [자재(가공)단가] AS price, 'labor' AS kind
        FROM {COST} WHERE 사업장코드=? AND 자재코드 IN (?, ?) AND [자재비/가공비]=N'가공비'
        GROUP BY 자재코드, 자재컬러, [자재(가공)단가] ORDER BY 자재컬러, COUNT(*) DESC""", PLANT, q['code'], q['code'] + '-R000')


def api_items(q):
    """기준품 고르기 목록: 단품코드 앞글자로 평택 원가가 있는 제품 (코드·색상·명칭). 브랜드 거르기는 화면에서"""
    return query(f"""SELECT TOP 300 code, color, name, used, grp FROM (SELECT c.k AS code, c.col AS color, m.단품명칭 AS name, m.사용구분 AS used, {GRP} AS grp,
          {PICK.replace('단품코드', 'm.단품코드').replace('단품색상', 'm.단품색상').replace('회사', 'm.회사').replace('최종변경일시', 'm.최종변경일시')} AS rn
        FROM (SELECT DISTINCT [단품(재공)코드] AS k, [단품(재공)컬러] AS col FROM {COST} WHERE 사업장코드=? AND [상품/제품/재공]=N'제품' AND [단품(재공)코드] LIKE ?) c
        JOIN {MASTER} m ON m.단품코드=c.k AND m.단품색상=c.col) x WHERE rn=1
        ORDER BY CASE used WHEN N'사용' THEN 0 WHEN N'개발' THEN 1 ELSE 2 END, code, color""", PLANT, need(q, 'q').upper() + '%')


def api_base(q):
    """주문품 명칭 앞부분(예: 'CHN6200C-팔걸이 제거')에서 기준 단품코드를 찾는다. 없으면 빈 목록"""
    r = query(f"SELECT TOP 1 단품명칭 AS name FROM {MASTER} WHERE 회사=N'시디즈' AND {KIND} AND 단품코드=?", need(q, 'code'))
    guess = (r[0]['name'] or '').split('-')[0].split('(')[0].strip() if r else ''
    if not guess or guess == q['code']:
        return []
    return query(f"""SELECT DISTINCT [단품(재공)코드] AS code, [단품(재공)컬러] AS color FROM {COST}
        WHERE 사업장코드=? AND [단품(재공)코드]=? AND [단품(재공)컬러] IN (SELECT 단품색상 FROM {MASTER} WHERE 회사=N'시디즈' AND {KIND} AND 단품코드=?)
        ORDER BY 2""", PLANT, guess, guess)


_audit = {'at': 0, 'rows': None}


def api_audit(q):
    """사용·개발 중인 평택 생산 단품 전체 (단가는 사용·개발 코드만 관리): 등록 공장판매가 + 현재 원가. 계산은 화면에서 (요율 설정이 화면에 있음)"""
    if _audit['rows'] is None or time.time() - _audit['at'] > AUDIT_TTL:
        rows = query(f"""WITH c AS (SELECT [단품(재공)코드] AS k, [단품(재공)컬러] AS col, {SUMS}
              FROM {COST} WHERE 사업장코드=? GROUP BY [단품(재공)코드], [단품(재공)컬러])
            SELECT m.단품코드 AS code, m.단품색상 AS color, m.단품명칭 AS name, m.표준구분 AS std, m.사용구분 AS used, m.제품구분 AS grp, m.공장판매가 AS registered,
              m.최종변경일시 AS changedAt, f.수출여부 AS export, c.material, c.labor, c.noPrice, c.loadedAt, CASE WHEN c.k IS NULL THEN 0 ELSE 1 END AS hasCost
            FROM {MASTER} m LEFT JOIN c ON c.k=m.단품코드 AND c.col=m.단품색상
              LEFT JOIN {FACTOR} f ON f.생산사업장코드=? AND f.단품코드=m.단품코드 AND f.색상=m.단품색상
            WHERE m.회사=N'시디즈' AND m.{KIND} AND m.사용구분 IN (N'사용', N'개발') AND m.[상/제품구분]=N'제품' AND m.생산지창고=N'시디즈평택'
            ORDER BY m.단품코드, m.단품색상""", PLANT, PLANT)
        _audit.update(at=time.time(), rows=rows)
    return _audit['rows']


def name_code(name):
    """주문품 명칭 맨 앞의 기준 단품코드 (예: 'CHN0020C-비-단종품생산' → CHN0020C). 앞의 [머리말]은 건너뛴다"""
    m = re.match(r'\s*(?:\[[^\]]*\]\s*)?([A-Z][A-Z0-9]{3,})', (name or '').upper())
    return m[1] if m else ''


def pick_ref(r, master):
    """창고 셋팅을 비교할 기준품: 제품명 앞 코드, 마스터에 없으면 단품마스터의 기준품코드. 같은 코드도 색상마다 생산지가 다를 수 있어 평택 생산 → 같은 색상 → 사용 중 → 가장 많은 셋팅 순"""
    for code in (name_code(r['name']), r['baseCode']):
        cols = master.get(code) if code and code != r['code'] else None
        if not cols:
            continue
        key = lambda c: tuple((x['corp'], x['wIn'], x['wOut'], x['wMake'], x['vendor']) for x in cols[c])
        n, sd = Counter(key(c) for c in cols), {c: next((x for x in cols[c] if x['corp'] == '시디즈'), {}) for c in cols}
        best = max(sorted(cols), key=lambda c: (sd[c].get('wMake') == '시디즈평택', c == r['color'], sd[c].get('used') == '사용', n[key(c)]))
        return {'code': code, 'color': best, 'corps': [{k: x[k] for k in ('corp', 'grp', 'wIn', 'wOut', 'wMake', 'vendor')} for x in cols[best]]}
    return None


def api_orders(q=None):
    """주문품 기준정보 점검: 사용·개발 중인 평택 생산 비관리주문품 전체 + 생산관리창의 출고예정(수주). 판정은 화면에서"""
    rows = query(f"""SELECT t.단품코드 AS code, t.단품색상 AS color, t.단품명칭 AS name, t.사용구분 AS used, t.제품구분 AS grp, d.회사 AS owner, d.[비고(단품)] AS remark,
          f.수출여부 AS export, CASE WHEN f.단품코드 IS NULL THEN 0 ELSE 1 END AS factor, p.q AS outQty, p.stock AS stock,
          d.기준품코드 AS baseCode, d.기준품색상 AS baseColor, CONVERT(char(10), d.최초주문일시, 23) AS firstOrder
        FROM {MASTER} t LEFT JOIN {ITEM} d ON d.단품코드=t.단품코드 AND d.단품색상=t.단품색상
          LEFT JOIN {FACTOR} f ON f.생산사업장코드=? AND f.단품코드=t.단품코드 AND f.색상=t.단품색상
          LEFT JOIN (SELECT 품목코드, 색상, SUM([(기간)총출고예정]) AS q, SUM(현재고) AS stock FROM {PLAN} WHERE 사업장=N'시디즈평택공장' GROUP BY 품목코드, 색상) p
            ON p.품목코드=t.단품코드 AND p.색상=t.단품색상
        WHERE t.회사=N'시디즈' AND t.표준구분=N'비관리주문품' AND t.사용구분 IN (N'사용', N'개발') AND t.생산지창고=N'시디즈평택' AND t.[상/제품구분]=N'제품'
        ORDER BY t.단품코드, t.단품색상""", PLANT)
    got = {(r['code'], r['color']): {**r, 'corps': [], 'bad': [], 'nBom': 0} for r in rows}
    codes = sorted({c for c, _ in got})
    master = {}   # 주문품과 기준품의 회사별 줄: {코드: {색상: [줄]}}
    wide = sorted(set(codes) | {c for r in rows for c in (name_code(r['name']), r['baseCode']) if c})
    for i in range(0, len(wide), 500):
        part = wide[i:i + 500]
        for r in query(f"""SELECT 단품코드 AS code, 단품색상 AS color, 회사 AS corp, 사용구분 AS used, 제품구분 AS grp, 입고창고 AS wIn, 출고창고 AS wOut, 생산지창고 AS wMake, 공급업체 AS vendor,
              입고단가 AS pIn, 공장도가 AS pFac, 공장판매가 AS pSell FROM {MASTER} WHERE 단품코드 IN ({','.join('?' * len(part))}) ORDER BY 회사""", *part):
            master.setdefault(r.pop('code'), {}).setdefault(r.pop('color'), []).append({x: float(v) if x[0] == 'p' and v is not None else v for x, v in r.items()})
    for (c, k), r in got.items():
        r['corps'], r['ref'] = master.get(c, {}).get(k, []), pick_ref(r, master)
    for i in range(0, len(codes), 500):
        part = codes[i:i + 500]
        marks = ','.join('?' * len(part))
        for r in query(f"""SELECT [단품(재공)코드] AS ic, [단품(재공)컬러] AS ik, COUNT(*) AS n FROM {COST} WHERE 사업장코드=? AND [단품(재공)코드] IN ({marks})
              GROUP BY [단품(재공)코드], [단품(재공)컬러]""", PLANT, *part):
            if (r['ic'], r['ik']) in got:
                got[r['ic'], r['ik']]['nBom'] = r['n']
        for r in query(f"""SELECT [단품(재공)코드] AS ic, [단품(재공)컬러] AS ik, 자재코드 AS code, 자재컬러 AS color, 자재명칭 AS name, 'material' AS kind, [자재(가공)단가] AS price, 주거래처 AS vendor
            FROM {COST} WHERE 사업장코드=? AND [자재비/가공비]=N'자재비' AND (ISNULL([자재(가공)단가],0)<=1 OR 주거래처 LIKE N'%계정대체%') AND [단품(재공)코드] IN ({marks})""", PLANT, *part):
            k = (r.pop('ic'), r.pop('ik'))
            if k in got:
                got[k]['bad'].append({**r, 'price': None if r['price'] is None else float(r['price'])})
    return list(got.values())


class BadInput(Exception):
    pass


def need(q, k):
    v = q.get(k, '')
    if not v or len(v) > 40:
        raise BadInput(f'{k} 값을 확인해 주세요')
    return v


def api_livebom(q, user):
    """지금 ERP에 등록된 BOM (단가 없음)"""
    e = {**settings(), **os.environ}
    return livebom.flatten(livebom.fetch(e.get('KONG_BASE'), e.get('DATA_API_KEY'), need(q, 'code'), need(q, 'color'), user))


import importlib.util
# 허브: 사내 DB · 이 PC: 데이터링크 · 둘 다 없으면(허브에 DATABASE_URL 미설정) 조회 없이 표 붙여넣기만
MODE = 'db' if os.environ.get('DATABASE_URL') else 'dw' if importlib.util.find_spec('pyodbc') else 'none'
if MODE == 'db':
    import store
    API = {'/api/cost': store.api_cost, '/api/bom': store.api_bom, '/api/material': store.api_material, '/api/base': store.api_base, '/api/audit': store.api_audit, '/api/items': store.api_items, '/api/orders': store.api_orders,
           '/api/quotes': store.api_quotes, '/api/quote': store.api_quote}
elif MODE == 'none':
    API = {}
else:
    API = {'/api/cost': api_cost, '/api/bom': api_bom, '/api/material': api_material, '/api/base': api_base, '/api/audit': api_audit, '/api/items': api_items, '/api/orders': api_orders}


def plain(v):
    if hasattr(v, 'isoformat'):
        return v.isoformat(timespec='minutes')
    return float(v)   # Decimal


class Handler(BaseHTTPRequestHandler):
    def send(self, status, body, ctype):
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, fid):
        got = store.get_file(int(fid)) if fid.isdigit() else None
        if not got:
            return self.reply(404, {'error': '첨부 파일을 찾지 못했어요'})
        name, body = got
        ctype = store.file_type(name)
        self.send_response(200)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        # PDF · 사진만 브라우저에서 바로 열고 나머지는 내려받는다
        self.send_header('Content-Disposition', f"{'attachment' if ctype.endswith('octet-stream') else 'inline'}; filename*=UTF-8''{quote(name)}")
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == '/api/file' and MODE == 'db':
            try:
                return self.send_file(parse_qs(u.query).get('id', [''])[0])
            except Exception as e:
                return self.reply(*fail(e))
        if u.path in ('/', '/index.html'):
            return self.send(200, (HERE / 'index.html').read_bytes(), 'text/html; charset=utf-8')
        if u.path == '/api/info':
            return self.reply(200, {'mode': MODE, **({'data': store.info()} if MODE == 'db' else {})})
        fn = API.get(u.path)
        live = u.path == '/api/livebom'
        if not fn and not live:
            return self.send(404, b'{"error":"not found"}', 'application/json')
        q = {k: v[0].strip().upper() for k, v in parse_qs(u.query).items()}
        try:
            status, out = 200, {'rows': api_livebom(q, self.headers.get('X-Auth-User-Id')) if live else fn(q, need) if MODE == 'db' else fn(q)}
        except Exception as e:
            status, out = fail(e)
        self.reply(status, out)

    def reply(self, status, out):
        self.send(status, json.dumps(out, ensure_ascii=False, default=plain).encode('utf-8'), 'application/json; charset=utf-8')

    def do_POST(self):
        path = urlparse(self.path).path
        if path not in ('/api/upload', '/api/quotes', '/api/file', '/api/check') or MODE != 'db':
            return self.send(404, b'{"error":"not found"}', 'application/json')
        try:
            n = int(self.headers.get('Content-Length') or 0)
            if n > 30_000_000:
                raise BadInput('한 번에 보내는 양이 너무 커요')
            raw, user = self.rfile.read(n), self.headers.get('X-Auth-User-Id')   # 저장한 사람: AI Playground SSO 프록시가 넣어 주는 사용자 (이 PC에서는 없음)
            if path == '/api/file':
                return self.reply(200, store.save_file(parse_qs(urlparse(self.path).query).get('name', [''])[0], raw, user))
            body = json.loads(raw or b'{}')
            status, out = 200, (store.upload(body) if path == '/api/upload' else store.save_check(body, user) if path == '/api/check' else store.save_quote(body, user))
        except ValueError as e:   # json 오류 포함
            status, out = 400, {'error': str(e)}
        except Exception as e:
            status, out = fail(e)
        self.reply(status, out)


def fail(e):
    if isinstance(e, BadInput):
        return 400, {'error': str(e)}
    if isinstance(e, RuntimeError) or type(e).__name__ == 'NoData':
        return 503, {'error': str(e)}
    code = e.args[0] if type(e).__module__.startswith('pyodbc') and e.args else type(e).__name__
    print('조회 오류:', code, file=sys.stderr)   # 접속 정보가 섞일 수 있어 종류만 남긴다
    return 502, {'error': f'원가 조회에 실패했어요 ({code})' + ('. 사내망·등록 IP를 확인해 주세요' if MODE == 'dw' else '')}


DISC_FROM = f'{dt.date.today().year - 4}-01-01'   # 단종 주문품 BOM은 이 날 이후 단종(마스터 변경)된 것만


def base_guess(name):
    # 주문품 명칭 앞부분(예: 'CHN6200C-팔걸이 제거')의 기준 단품코드. 화면의 기준품 찾기와 같은 규칙
    return (name or '').split('-')[0].split('(')[0].strip().upper()


def old_boms(have):
    """위 BOM에 없는 나머지 전부(오래된 단종품 · 재공 안에서만 쓰는 재공, 약 170만 줄): 코드마다 한 줄로 압축. 메모리를 아끼려고 흘려 읽는다"""
    from itertools import groupby
    import store
    num = lambda v: None if v is None else round(float(v), 4)
    got = stream(f"""SELECT [단품(재공)코드], [단품(재공)컬러], 자재코드, ISNULL(자재컬러, N''), 자재명칭,
          CASE WHEN [자재비/가공비]=N'가공비' THEN 'labor' ELSE 'material' END, 소요량, [자재(가공)단가], [자재(가공)비], 주거래처
        FROM {COST} WHERE 사업장코드=? AND [상품/제품/재공] IN (N'제품', N'재공')
        ORDER BY [단품(재공)코드], [단품(재공)컬러], 6 DESC, [자재(가공)비] DESC, 자재코드""", PLANT)
    out = []
    for c, g in groupby(got, key=lambda r: r[0]):
        ls = [[r[1], *r[2:6], num(r[6]), num(r[7]), num(r[8]), r[9]] for r in g if (r[0], r[1]) not in have]
        if ls:
            out.append({'단품코드': c, '내용': store.pack(ls)})
    return out


def export(folder):
    """허브 앱에 올릴 원가 파일 5개 (UTF-8 BOM CSV). 칸 이름은 화면이 읽는 이름이라 바꾸지 않는다"""
    t = time.time()
    day = dt.date.today().strftime('%Y%m%d')
    flag = f"CASE WHEN m.회사=N'시디즈' AND m.{KIND} AND m.사용구분 IN (N'사용', N'개발') AND m.[상/제품구분]=N'제품' AND m.생산지창고=N'시디즈평택' THEN 1 ELSE 0 END"
    items = query(f"""WITH c AS (SELECT [단품(재공)코드] AS k, [단품(재공)컬러] AS col, MAX([단품(재공)명]) AS nm, {SUMS}
          FROM {COST} WHERE 사업장코드=? AND [상품/제품/재공]=N'제품' GROUP BY [단품(재공)코드], [단품(재공)컬러]),
        m AS (SELECT * FROM (SELECT *, {PICK} AS rn FROM {MASTER} WHERE 단품코드 IN (SELECT k FROM c)
                UNION ALL SELECT *, 1 FROM {MASTER} WHERE 회사=N'시디즈' AND {KIND} AND 단품코드 NOT IN (SELECT k FROM c)) x WHERE rn=1)
        SELECT c.k AS 단품코드, c.col AS 색상, ISNULL(m.단품명칭, c.nm) AS 단품명칭, m.표준구분, m.사용구분, m.공장판매가 AS 등록공장판매가,
          CONVERT(char(10), m.최종변경일시, 23) AS 마스터변경일, c.material AS 재료비, c.labor AS 노무비, c.noPrice AS 단가없는자재, 1 AS 원가있음,
          {flag} AS 점검대상, CONVERT(char(16), c.loadedAt, 120) AS 원가기준, {GRP} AS 제품구분
        FROM c JOIN m ON m.단품코드=c.k AND m.단품색상=c.col
        UNION ALL
        SELECT m.단품코드, m.단품색상, m.단품명칭, m.표준구분, m.사용구분, m.공장판매가, CONVERT(char(10), m.최종변경일시, 23), NULL, NULL, NULL, 0, 1, NULL, {GRP} FROM m
        WHERE {flag}=1 AND NOT EXISTS (SELECT 1 FROM {COST} p WHERE p.사업장코드=? AND p.[상품/제품/재공]=N'제품' AND p.[단품(재공)코드]=m.단품코드 AND p.[단품(재공)컬러]=m.단품색상)""", PLANT, PLANT)
    seen, rows = set(), []
    for r in items:   # 사별단품마스터에 같은 코드·색상이 두 줄이면 첫 줄만
        k = (r['단품코드'], r['색상'])
        if k not in seen:
            seen.add(k); rows.append(r)
    items = rows
    exp = {(r['c'], r['k']): r['v'] for r in query(f"SELECT 단품코드 AS c, 색상 AS k, 수출여부 AS v FROM {FACTOR} WHERE 생산사업장코드=?", PLANT)}
    for r in items:
        r['수출여부'] = exp.get((r['단품코드'], r['색상']))
    # BOM 줄: 사용·개발 품목 + 사용·개발 주문품의 기준품 (단종 품목 전체는 170만 줄이라 넣지 않음)
    keep = {r['단품코드'] for r in items if r['사용구분'] in ('사용', '개발')}
    bases = {base_guess(r['단품명칭']) for r in items if r['사용구분'] in ('사용', '개발') and '주문품' in (r['표준구분'] or '')}
    keep |= {b for b in bases if b} & {r['단품코드'] for r in items}
    # + 최근 5년(마스터 변경일 기준) 단종된 주문품: 같은 의뢰가 다시 오면 그 BOM을 복사해 단가를 낸다 (약 10만 줄)
    keep |= {r['단품코드'] for r in items if r['사용구분'] == '단종' and '주문품' in (r['표준구분'] or '')
             and r['제품구분'] in ('시디즈제품', '사무의자제품', '일룸의자제품') and (r['마스터변경일'] or '') >= DISC_FROM}
    keep = sorted(keep)
    lines = []
    for i in range(0, len(keep), 500):
        part = keep[i:i + 500]
        lines += query(f"""SELECT [단품(재공)코드] AS 단품코드, [단품(재공)컬러] AS 색상, 자재코드, 자재컬러, 자재명칭,
              CASE WHEN [자재비/가공비]=N'가공비' THEN N'가공비' ELSE N'자재비' END AS 구분, 소요량, [자재(가공)단가] AS 단가, [자재(가공)비] AS 금액, 주거래처 AS 거래처
            FROM {COST} WHERE 사업장코드=? AND [상품/제품/재공]=N'제품' AND [단품(재공)코드] IN ({','.join('?' * len(part))})""", PLANT, *part)
    # 재공 BOM: 위 BOM에 가공비로 들어 있는 재공(-R000)의 풀린 BOM. 주문품 비교에서 재공째 빼고 더할 때 쓴다
    wips = sorted({r['자재코드'] for r in lines if r['구분'] == '가공비'})
    for i in range(0, len(wips), 500):
        part = wips[i:i + 500]
        lines += query(f"""SELECT [단품(재공)코드] AS 단품코드, [단품(재공)컬러] AS 색상, 자재코드, 자재컬러, 자재명칭,
              CASE WHEN [자재비/가공비]=N'가공비' THEN N'가공비' ELSE N'자재비' END AS 구분, 소요량, [자재(가공)단가] AS 단가, [자재(가공)비] AS 금액, 주거래처 AS 거래처
            FROM {COST} WHERE 사업장코드=? AND [상품/제품/재공]=N'재공' AND [단품(재공)코드] IN ({','.join('?' * len(part))})""", PLANT, *part)
    mats = query(f"""SELECT 자재코드, 색상, 자재명, 거래처명 AS 거래처, 자재단가 AS 단가 FROM {PRICE}
        WHERE 사업장코드=? AND 거래구분=N'주거래' AND 상태=N'사용중' AND 확정구분 LIKE N'확정%' AND 통화='KRW'""", PLANT)
    orders = [{'단품코드': r['code'], '색상': r['color'], '출고예정': r['outQty'], '내용': json.dumps(r, ensure_ascii=False, default=plain)} for r in api_orders()]
    out = Path(folder)
    for kind, data in (('주문품점검', orders), ('품목', items), ('BOM', lines), ('자재단가', mats), ('보관BOM', old_boms({(r['단품코드'], r['색상']) for r in lines}))):
        path = out / f'공장판매가_원가_{kind}_{day}.csv'
        with open(path, 'w', encoding='utf-8-sig', newline='') as f:
            w = csv.writer(f)
            w.writerow(data[0].keys())
            for r in data:
                w.writerow(['' if v is None else (('%.4f' % v).rstrip('0').rstrip('.') if isinstance(v, float) else str(v).replace('\x00', '')) for v in r.values()])
        print(f'{path.name}: {len(data):,}행 · {path.stat().st_size / 1e6:.1f}MB')
    print(f'{time.time() - t:.0f}초 → {out}')
    return day


def push():
    """원가를 뽑아 허브 앱에 올린다 (화면의 [원가 파일 올리기]와 같은 API). 올리는 동안에도 앱은 이전 자료를 보여 준다"""
    import tempfile, urllib.error, urllib.request
    e = settings()
    session, app = e.get('FP_HUB_SESSION'), e.get('FP_APP_URL', 'https://factory-price-calc.app1.hub.fursys.com').rstrip('/')
    if os.environ.get('DATABASE_URL'):   # 사내 DB 주소가 있으면 허브 로그인 없이 DB에 바로 올린다 (매일 예약 실행용: 로그인 만료가 없음)
        import store
        app = '사내 DB'

        def call(body):
            return store.upload(body)
    elif not session:
        sys.exit('.env.local 에 FP_HUB_SESSION= (공장판매가 앱에 로그인한 브라우저의 __hub_session 쿠키 값)을 넣어 주세요')
    else:
        call = None

    def hub_call(body):
        req = urllib.request.Request(app + '/api/upload', json.dumps(body, ensure_ascii=False).encode('utf-8'), method='POST',
                                     headers={'Content-Type': 'application/json', 'Cookie': f'__hub_session={session}'})
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                text = r.read().decode('utf-8')
        except urllib.error.HTTPError as x:
            text = x.read().decode('utf-8', 'replace')
            if x.code in (401, 403):
                sys.exit('허브 로그인이 끝났어요. 앱에 다시 로그인해 __hub_session 값을 .env.local 의 FP_HUB_SESSION 에 새로 넣어 주세요')
        try:
            j = json.loads(text)
        except ValueError:
            sys.exit('앱이 JSON이 아닌 응답을 줬어요 (로그인 화면일 수 있어요). 멈춥니다')
        if not j.get('ok'):
            sys.exit(f"올리기 실패: {j.get('error', j)}")
        return j

    call = call or hub_call
    with tempfile.TemporaryDirectory() as tmp:
        day = export(tmp)
        for kind, name in (('mats', '자재단가'), ('bom', 'BOM'), ('old', '보관BOM'), ('orders', '주문품점검'), ('items', '품목')):   # 품목을 마지막에: 원가 기준 시각이 바뀌는 시점
            with open(Path(tmp) / f'공장판매가_원가_{name}_{day}.csv', encoding='utf-8-sig', newline='') as f:
                rd = csv.reader(f)
                head = next(rd)
                data = list(rd)
            call({'kind': kind, 'step': 'start'})
            for i in range(0, len(data), 5000):
                call({'kind': kind, 'step': 'rows', 'head': head, 'rows': data[i:i + 5000]})
            print(f"{name}: {call({'kind': kind, 'step': 'finish'})['rows']:,}행 올림")
    print('완료 →', app)
    if app == '사내 DB' and store._pool:
        store._pool.close()


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == 'export':
        export(sys.argv[2] if len(sys.argv) > 2 else Path.home() / 'Downloads')
        sys.exit()
    if len(sys.argv) > 1 and sys.argv[1] == 'push':
        push()
        sys.exit()
    port = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get('PORT', 8790))
    print(f'http://localhost:{port} ({"사내 DB" if MODE == "db" else "데이터링크"})')
    ThreadingHTTPServer((os.environ.get('HOST', '127.0.0.1'), port), Handler).serve_forever()
