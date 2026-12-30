# -*- coding: utf-8 -*-
"""ERP 통합BOM을 실시간으로 조회 (사내 API 허브의 공식 조회 integrated-bom-tree). 라인레코더 src/lib/erp.ts 와 같은 호출.

BOM 구조만 있고 단가는 없다 → 단가는 화면이 데이터링크(하루 전) 자료로 붙인다.
KONG_BASE · DATA_API_KEY 는 서버 환경변수에만 둔다 (화면·로그로 내보내지 않음).
"""
import json, time, urllib.error, urllib.request

PLANT = 'PSE'
KINDS = {'query-busy': 'ERP 조회가 몰려 있어요. 잠시 뒤 다시 눌러 주세요', 'act-as-required': '로그인 사용자 정보가 없어요. 허브에서 다시 로그인해 주세요'}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


_open = urllib.request.build_opener(_NoRedirect).open


def fetch(base, key, code, color, user=None):
    if not base or not key:
        raise RuntimeError('이 서버에 ERP 연결(KONG_BASE · DATA_API_KEY)이 설정되지 않았어요')
    head = {'Content-Type': 'application/json', 'apikey': key, **({'X-Erp-Act-As': user} if user else {})}
    body = json.dumps({'queryId': 'integrated-bom-tree', 'params': {'itemCode': code, 'itemColor': color, 'storeCode': PLANT}}).encode()
    for left in (2, 1, 0):   # 몰림(503 query-busy)은 자주 나므로 두 번까지만 다시
        try:
            with _open(urllib.request.Request(base + '/erp-query/integrated-bom-tree', body, head, method='POST'), timeout=65) as r:
                status, text = r.status, r.read().decode('utf-8', 'replace')
        except urllib.error.HTTPError as e:
            status, text = e.code, e.read().decode('utf-8', 'replace')
        except OSError:
            raise RuntimeError('ERP에 연결하지 못했어요 (시간 초과 등)')
        try:
            j = json.loads(text)
        except ValueError:
            raise RuntimeError(f'ERP가 JSON이 아닌 응답을 줬어요 (HTTP {status})')
        if status == 200 and isinstance(j.get('rows'), list):
            return j['rows']
        if j.get('rule') != 'query-busy' or not left:
            raise RuntimeError(KINDS.get(j.get('rule')) or f"ERP 조회 실패: {j.get('message') or status}")
        time.sleep(2)


def flatten(rows):
    """BOM 트리 → 원가 BOM과 같은 모양. 재공은 가공비로 세고 수량을 곱하며 내려가고, 구매 자재에서 멈춘다.
    구매 자재 안의 자재는 원가에 들 때(사급)도 안 들 때도 있어 qty에 넣지 않고 inner로만 알려 준다 (화면이 거짓 차이를 거르는 데 씀)"""
    out, mul, stop = {}, {0: 1.0}, None
    for r in rows:
        lv = r.get('level') or 0
        if not lv:
            continue
        if stop is not None and lv <= stop:
            stop = None
        q = float(r.get('realQty') or 0) * mul.get(lv - 1, 1.0)
        mul[lv] = q
        wip = stop is None and '재공' in (r.get('supplyKindName') or '')
        code, color = (r.get('itemCode') or '').strip(), (r.get('itemColor') or '').strip()
        x = out.setdefault((wip, code, color), {'kind': 'labor' if wip else 'material', 'code': code, 'color': color,
                                                'name': r.get('itemName') or '', 'qty': 0.0, 'inner': 0.0,
                                                'fixed': r.get('routeConfirmed') == 'Y'})   # 재공 공정 확정 여부. 제품의 'BOM 구성확정'은 이 조회에 없다
        x['qty' if stop is None else 'inner'] += q
        if stop is None and not wip:
            stop = lv
    return list(out.values())
