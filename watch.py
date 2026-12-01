# -*- coding: utf-8 -*-
"""熬鹰资本 · 实时成交推送（跑在 GitHub Actions 长驻任务里）

数据源：POST https://www.binance.com/bapi/futures/v1/friendly/future/copy-trade/lead-portfolio/order-history
推送：WxPusher（微信）
状态：watchstate.json（存最后处理的 orderTime，避免重复推送）
"""
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone, timedelta

PID = os.environ.get('AYAO_PID', '5075281354358777856')
CST = timezone(timedelta(hours=8))

BAPI = 'https://www.binance.com/bapi/futures/v1'
EP_ORDER = BAPI + '/friendly/future/copy-trade/lead-portfolio/order-history'
WXPUSH_API = 'https://wxpusher.zjiecode.com/api/send/message'
NAME = os.environ.get('AYAO_NAME', '熬鹰资本')
STATE_FILE = os.environ.get('AYAO_STATE', 'watchstate.json')
LOG_FILE = os.environ.get('AYAO_LOG', 'watchlog.txt')

UA = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36',
    'Accept': 'application/json, text/plain, */*',
    'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
    'Content-Type': 'application/json',
    'clienttype': 'web',
    'lang': 'zh-CN',
    'Origin': 'https://www.binance.com',
    'Referer': 'https://www.binance.com/zh-CN/copy-trading/lead-details/' + PID,
}
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

POLL = int(os.environ.get('AYAO_POLL_SEC', '15'))
MAX_HOURS = float(os.environ.get('AYAO_MAX_HOURS', '5.6'))
# ⚠️ 2026-12-01：跟单账户分批平仓时，一笔大单会被拆成几十笔碎片成交（实测 16 分钟 30 笔
#   1000PEPEUSDT 平多），原来每笔推一条 → 微信被刷屏，用户以为"卡住了一直推同一条"。
#   现在同币种同方向在 COALESCE_SEC 秒内的碎片成交合并成 1 条推；窗口内后续的成交不丢，
#   等窗口到期时补一条汇总（"同向 N 笔合并"）。
COALESCE_SEC = int(os.environ.get('AYAO_COALESCE_SEC', '180'))
# 滑动窗口必须有上限：实测 16:45 那次平仓连着 85 笔跨了 48 分钟还没停，
# 按纯滑动会一直不结账 → 用户除了第一条什么都收不到。到顶强制结一次。
COALESCE_MAX = int(os.environ.get('AYAO_COALESCE_MAX', '600'))
DASH = 'https://2047804885-ship-it.github.io/ayao-monitor/market.html'
TOKEN = os.environ.get('WXPUSHER_TOKEN', '').strip()
UID = os.environ.get('WXPUSHER_UID', '').strip()


def log(msg):
    line = '[%s] %s' % (datetime.now(CST).strftime('%m-%d %H:%M:%S'), msg)
    print(line, flush=True)
    try:
        with open(LOG_FILE, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass


def trim_log(keep=300):
    try:
        with open(LOG_FILE, encoding='utf-8') as f:
            lines = f.readlines()
        if len(lines) > keep:
            with open(LOG_FILE, 'w', encoding='utf-8') as f:
                f.writelines(lines[-keep:])
    except Exception:
        pass


def post_json(url, body, timeout=20):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=UA, method='POST')
    with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
        return json.loads(r.read().decode('utf-8', 'ignore'))


def fetch_orders(page_size=20):
    j = post_json(EP_ORDER, {'portfolioId': PID, 'pageNumber': 1, 'pageSize': page_size})
    if str(j.get('code')) not in ('000000', '0', 'None'):
        raise RuntimeError('api code=%s msg=%s' % (j.get('code'), j.get('message')))
    return ((j.get('data') or {}).get('list') or [])


def classify(side, ps):
    """side: BUY/SELL, positionSide: LONG/SHORT -> 开多/平多/开空/平空"""
    ps = (ps or '').upper()
    side = (side or '').upper()
    if ps == 'LONG':
        return ('开多', '🟢') if side == 'BUY' else ('平多', '🔵')
    if ps == 'SHORT':
        return ('开空', '🔴') if side == 'SELL' else ('平空', '🟠')
    return ('成交', '⚪')


def fmt_num(v, nd=2):
    try:
        v = float(v)
    except Exception:
        return str(v)
    return '{:,.{}f}'.format(v, nd)


def fmt_qty(v):
    try:
        v = float(v)
    except Exception:
        return str(v)
    if v >= 1000:
        return '{:,.2f}'.format(v)
    if v >= 1:
        return '{:,.3f}'.format(v).rstrip('0').rstrip('.')
    return '{:.6f}'.format(v).rstrip('0').rstrip('.')


def fmt_price(v):
    """价格按量级选精度：>=100 两位、>=1 三位、<1 六位，去掉尾部 0"""
    try:
        v = float(v)
    except Exception:
        return str(v)
    a = abs(v)
    if a >= 100:
        s = '{:,.2f}'.format(v)
    elif a >= 1:
        s = '{:,.3f}'.format(v)
    else:
        s = '{:.6f}'.format(v)
    if '.' in s:
        s = s.rstrip('0').rstrip('.')
    return s


def build_html(items, title_suffix=''):
    parts = ['<div style="font-family:-apple-system,\'PingFang SC\',sans-serif;font-size:14px;line-height:1.65">',
             '<div style="font-size:16px;font-weight:700;color:#1F2937;margin-bottom:8px">🐼 %s · 最新交易%s</div>' % (NAME, title_suffix)]
    for it in items:
        act, icon = classify(it.get('side'), it.get('positionSide'))
        sym = it.get('symbol') or ''
        base = it.get('baseAsset') or ''
        qty = it.get('executedQty')
        avg = it.get('avgPrice')
        val = (float(qty or 0) * float(avg or 0))
        pnl = float(it.get('totalPnl') or 0)
        ts = int(it.get('orderTime') or it.get('orderUpdateTime') or 0) / 1000.0
        tstr = datetime.fromtimestamp(ts, CST).strftime('%m-%d %H:%M:%S') if ts else ''
        col = {'开多': '#B03A2E', '平多': '#1E7A32', '开空': '#1E7A32', '平空': '#B03A2E'}.get(act, '#333')
        parts.append('<div style="padding:9px 0;border-top:1px solid #EDF0F3">')
        parts.append('<div><b style="color:%s">%s %s</b> <b>%s</b> <span style="color:#6B7280">永续</span></div>'
                     % (col, icon, act, sym))
        parts.append('<div style="color:#374151">均价 <b>%s</b>　数量 <b>%s %s</b></div>'
                     % (fmt_price(avg), fmt_qty(qty), base))
        parts.append('<div style="color:#374151">总价值 <b>%s USDT</b></div>' % fmt_num(val))
        if abs(pnl) > 1e-9:
            pc = '#B03A2E' if pnl > 0 else '#1E7A32'
            parts.append('<div>已实现盈亏 <b style="color:%s">%s USDT</b></div>' % (pc, fmt_num(pnl)))
        parts.append('<div style="color:#9CA3AF;font-size:12px;margin-top:2px">%s</div>' % tstr)
        parts.append('</div>')
    parts.append('<div style="color:#9CA3AF;font-size:11px;margin-top:10px">实时监控 · 每 %d 秒轮询</div>' % POLL)
    parts.append('</div>')
    return ''.join(parts)


def push(items, title_suffix=''):
    if not TOKEN or not UID:
        log('!! 缺少 WXPUSHER_TOKEN / WXPUSHER_UID，跳过推送')
        return False
    acts = [classify(i.get('side'), i.get('positionSide'))[0] + i.get('symbol', '') for i in items]
    # 通知栏标题要能一眼区分：带上「N 笔合并」，否则 30 条长得一模一样
    summary = ('%s %s%s' % (NAME, ' / '.join(acts[:3]), title_suffix))[:95]
    # 链接带币种锚点，不同币种落到不同位置，不再永远是同一页
    url = DASH
    try:
        sym = (items[0].get('symbol') or '').replace('USDT', '').replace('_', '')
        if sym:
            url = DASH + '#' + sym
    except Exception:
        pass
    payload = {
        'appToken': TOKEN,
        'content': build_html(items, title_suffix),
        'summary': summary,
        'contentType': 3,
        'uids': [UID],
        'url': url,
    }
    try:
        req = urllib.request.Request(WXPUSH_API, data=json.dumps(payload).encode(),
                                     headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=20, context=CTX) as r:
            resp = json.loads(r.read().decode('utf-8', 'ignore'))
        ok = resp.get('code') == 1000
        log('push %s: %s %s' % ('OK' if ok else 'FAIL', resp.get('code'), str(resp.get('msg'))[:60]))
        return ok
    except Exception as e:
        log('push ERR %s' % str(e)[:100])
        return False


def load_state():
    try:
        with open(STATE_FILE, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    # seen 在内存里是 set，json 不能直接序列化（首次初始化时最容易踩到）
    if isinstance(st.get('seen'), set):
        st['seen'] = list(st['seen'])
    st['updated'] = datetime.now(CST).strftime('%Y-%m-%d %H:%M:%S')
    st['lastPoll'] = int(time.time() * 1000)
    # 原子写：先写临时文件再替换，避免进程被取消时留下半截 JSON
    tmp = STATE_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, STATE_FILE)


def redispatch_next():
    """本次长驻快结束时，自动触发下一棒，保证 24 小时不断"""
    tok = os.environ.get('GH_TOKEN') or os.environ.get('GITHUB_TOKEN') or ''
    repo = os.environ.get('GITHUB_REPOSITORY') or '2047804885-ship-it/ayao-monitor'
    wf = os.environ.get('AYAO_WORKFLOW', 'watch.yml')
    if not tok:
        log('无 GITHUB_TOKEN，无法自动续跑')
        return False
    url = 'https://api.github.com/repos/%s/actions/workflows/%s/dispatches' % (repo, wf)
    req = urllib.request.Request(url, data=b'{"ref":"main"}', method='POST', headers={
        'Authorization': 'Bearer ' + tok,
        'Accept': 'application/vnd.github+json',
        'User-Agent': 'ayao-watch',
        'Content-Type': 'application/json',
    })
    try:
        with urllib.request.urlopen(req, timeout=20, context=CTX) as r:
            log('已触发下一棒 (HTTP %s)' % r.status)
            return True
    except Exception as e:
        log('续跑失败: %s' % str(e)[:100])
        return False


def key_of(o):
    return '%s|%s|%s|%s' % (o.get('orderTime'), o.get('symbol'), o.get('side'), o.get('executedQty'))


def agg_key(o):
    """聚合键：币种 + 动作（开多/平多/开空/平空）。
    分批平仓的碎片成交全是同一个键，合并成一条推。"""
    return '%s|%s' % (o.get('symbol') or '', classify(o.get('side'), o.get('positionSide'))[0])


def merge_items(items):
    """把同一币种同一方向的多笔碎片成交合成 1 条：
    数量相加、均价按成交量加权、盈亏相加、时间取最后一笔。"""
    qty = 0.0
    val = 0.0
    pnl = 0.0
    last = 0
    for it in items:
        try:
            q = float(it.get('executedQty') or 0)
        except Exception:
            q = 0.0
        try:
            p = float(it.get('avgPrice') or 0)
        except Exception:
            p = 0.0
        try:
            r = float(it.get('totalPnl') or 0)
        except Exception:
            r = 0.0
        qty += q
        val += q * p
        pnl += r
        try:
            last = max(last, int(it.get('orderTime') or it.get('orderUpdateTime') or 0))
        except Exception:
            pass
    m = dict(items[-1])
    m['executedQty'] = qty
    m['avgPrice'] = (val / qty) if qty else 0
    m['totalPnl'] = pnl
    if last:
        m['orderTime'] = last
    return m


def pick_fresh(orders, last_ts, seen, now_ms, window_ms=600000):
    """挑出需要推送的新订单：
    1) orderTime 不早于游标（`>=`：同一毫秒的多笔也要各推一次，靠 seen 去重）
    2) 不在已推集合  3) 发生在最近 window 内（防重启补推历史）
    """
    cutoff = now_ms - window_ms
    fresh = []
    for o in orders:
        ot = int(o.get('orderTime') or 0)
        k = key_of(o)
        if ot >= last_ts and k not in seen and ot > cutoff:
            fresh.append(o)
    fresh.sort(key=lambda x: int(x.get('orderTime') or 0))
    return fresh


def main():
    st = load_state()
    last_ts = int(st.get('lastTs') or 0)
    seen = set(st.get('seen') or [])
    first_run = last_ts == 0

    if first_run:
        orders = fetch_orders(50)
        if orders:
            last_ts = max(int(o.get('orderTime') or 0) for o in orders)
            seen = [key_of(o) for o in orders[:50]]
        save_state({'lastTs': last_ts, 'seen': seen, 'note': 'init'})
        log('首次初始化，游标 = %s（不推送历史）' % last_ts)
        # 启动确认（默认不发，避免每 5.6 小时一次噪音；需要时设 AYAO_STARTUP_MSG=1）
        if TOKEN and UID and os.environ.get('AYAO_STARTUP_MSG') == '1':
            try:
                body = {
                    'appToken': TOKEN,
                    'content': '<div style="font-size:15px">✅ <b>熬鹰实时推送已启动</b><br/>'
                               '<span style="color:#6B7280;font-size:12px">每 %d 秒轮询最新交易，'
                               '有新开/平仓会立即推给你</span></div>' % POLL,
                    'summary': '熬鹰实时推送已启动',
                    'contentType': 3,
                    'uids': [UID],
                }
                req = urllib.request.Request(WXPUSH_API, data=json.dumps(body).encode(),
                                             headers={'Content-Type': 'application/json'})
                urllib.request.urlopen(req, timeout=20, context=CTX).read()
                log('已发送启动确认')
            except Exception as e:
                log('启动确认失败 %s' % str(e)[:80])
        first_run = False

    t0 = time.time()
    last_commit = time.time()
    err_n = 0
    log('开始轮询，间隔 %ds，最长 %.1fh' % (POLL, MAX_HOURS))

    # 断档保护：距上次轮询超过 30 分钟说明中间断过，直接跳到最新，避免一次补推几十条
    try:
        last_poll = int(st.get('lastPoll') or 0)
        newest = fetch_orders(50)
        if newest and last_poll and (time.time() * 1000 - last_poll) > 30 * 60 * 1000:
            nmax = max(int(o.get('orderTime') or 0) for o in newest)
            if nmax > last_ts:
                gap = int((time.time() * 1000 - last_poll) / 60000)
                log('检测到断档 %d 分钟，游标直接跳到最新，跳过历史补推' % gap)
                last_ts = nmax
                seen = [key_of(o) for o in newest[:50]]
                save_state({'lastTs': last_ts, 'seen': seen, 'note': 'gap-skip',
                            'lastPoll': int(time.time() * 1000)})
                if TOKEN and UID:
                    try:
                        body = {'appToken': TOKEN,
                                'content': '<div style="font-size:14px">⚠️ <b>监控有 %d 分钟断档</b><br/>'
                                           '<span style="color:#6B7280;font-size:12px">已跳过断档期间的成交，'
                                           '从现在起恢复正常实时推送</span></div>' % gap,
                                'summary': '监控断档 %d 分钟，已恢复' % gap,
                                'contentType': 3, 'uids': [UID]}
                        req = urllib.request.Request(WXPUSH_API, data=json.dumps(body).encode(),
                                                     headers={'Content-Type': 'application/json'})
                        urllib.request.urlopen(req, timeout=20, context=CTX).read()
                    except Exception:
                        pass
    except Exception as e:
        log('断档检查失败（忽略）: %s' % str(e)[:80])

    # 启动落盘（仅本地，不写 git）
    save_state({'lastTs': last_ts, 'seen': seen, 'note': 'start',
                'coalesce': st.get('coalesce') or {}})

    while time.time() - t0 < MAX_HOURS * 3600:
        try:
            orders = fetch_orders(50)
            err_n = 0
            # 只推「不早于游标」且「发生在最近 10 分钟内」的订单，
            # 这样即使任务重启、状态丢失，也不会把历史订单一次性补推出来
            fresh = pick_fresh(orders, last_ts, seen, time.time() * 1000)
            now_s = time.time()
            co = st.get('coalesce') or {}
            changed = False

            # ---- 按「币种+动作」分组 ----
            groups = {}
            for o in fresh:
                groups.setdefault(agg_key(o), []).append(o)

            immediate = {}   # 每个键的第一批 → 立即推（保证实时）
            summaries = []   # 窗口到期、窗口内积压的碎片 → 推一条汇总（保证不丢）

            for k, items in groups.items():
                slot = co.get(k)
                if slot is None:
                    co[k] = {'firstTs': now_s, 'windowStart': now_s, 'pending': []}
                    immediate[k] = items
                else:
                    slot.setdefault('pending', []).extend(items)
                    # 滑动窗口：只要还在成交就把「停手计时」顺延
                    slot['firstTs'] = now_s
                    ws = float(slot.get('windowStart') or now_s)
                    slot['windowStart'] = ws
                    # 但必须有上限：连续平仓几十分钟时，到点强制结一次账，否则一条都收不到
                    if (now_s - ws) >= COALESCE_MAX or len(slot['pending']) >= 200:
                        summaries.append((k, list(slot['pending'])))
                        log('%s 窗口到顶（%.0f 分钟 / %d 笔）→ 结账推送'
                            % (k, (now_s - ws) / 60.0, len(summaries[-1][1])))
                        co[k] = {'firstTs': now_s, 'windowStart': now_s, 'pending': []}
                    else:
                        log('%s 同向碎片 %d 笔并入窗口（累计 %d），暂不推'
                            % (k, len(items), len(co[k].get('pending') or [])))
                changed = True

            # ---- 本轮没有新成交、但窗口已到期的键，也要结账 ----
            for k in list(co.keys()):
                if k in groups:
                    continue
                slot = co[k]
                pend = slot.get('pending') or []
                if not pend:
                    continue
                ws = float(slot.get('windowStart') or 0)
                if (now_s - float(slot.get('firstTs') or 0) >= COALESCE_SEC
                        or (ws and now_s - ws >= COALESCE_MAX)):
                    summaries.append((k, list(pend)))
                    log('%s 停止成交 → 结账推送 %d 笔' % (k, len(pend)))
                    co[k] = {'firstTs': now_s, 'windowStart': now_s, 'pending': []}
                    changed = True

            # ---- 清理长时间空的窗口 ----
            for k in list(co.keys()):
                if (not co[k].get('pending')) and \
                        now_s - float(co[k].get('firstTs') or 0) > COALESCE_SEC * 3:
                    co.pop(k, None)
                    changed = True

            st['coalesce'] = co

            for k, items in immediate.items():
                items.sort(key=lambda x: int(x.get('orderTime') or 0))
                log('%s 首次成交 %d 笔 → 立即推送' % (k, len(items)))
                for i in range(0, len(items), 5):
                    part = items[i:i + 5]
                    push([merge_items(part)],
                         title_suffix=('（合并 %d 笔）' % len(part)) if len(part) > 1 else '')
                    time.sleep(1.2)

            for k, items in summaries:
                log('%s 窗口到期汇总 %d 笔 → 推送汇总' % (k, len(items)))
                push([merge_items(items)], title_suffix='（同向 %d 笔合并）' % len(items))
                time.sleep(1.2)

            if fresh:
                last_ts = max(int(o.get('orderTime') or 0) for o in fresh)
                seen = [key_of(o) for o in fresh[-50:]]

            if changed or fresh:
                save_state({'lastTs': last_ts, 'seen': seen, 'coalesce': co})
                last_commit = time.time()
        except Exception as e:
            err_n += 1
            log('轮询失败(%d): %s' % (err_n, str(e)[:100]))
            # 币安 bapi 常返回 11012005「系统正忙」，属瞬时错误，快速重试即可，
            # 不要做长退避，否则会把推送延迟拉到几分钟
            time.sleep(min(POLL, 5))

        if time.time() - last_commit > 600:
            save_state({'lastTs': last_ts, 'seen': seen})
            last_commit = time.time()
            log('状态已保存 lastTs=%s' % last_ts)

        time.sleep(POLL)

    save_state({'lastTs': last_ts, 'seen': seen, 'note': 'exit',
                'coalesce': st.get('coalesce') or {}})
    log('本次长驻结束，lastTs=%s，触发下一棒' % last_ts)
    redispatch_next()


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--test-push':
        try:
            orders = fetch_orders(5)[:2]
            ok = push(orders, title_suffix='（链路验证）')
            print('test push (real data):', ok, 'n=', len(orders))
        except Exception as e:
            print('fetch fail:', e)
            ok = push([{'symbol': 'TESTUSDT', 'baseAsset': 'TEST', 'side': 'SELL',
                        'positionSide': 'SHORT', 'executedQty': 8.011, 'avgPrice': 64377.98,
                        'totalPnl': 0, 'orderTime': int(time.time() * 1000)}])
            print('fallback test push:', ok)
        sys.exit(0)
    main()
