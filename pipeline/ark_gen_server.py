#!/usr/bin/env python3
"""aha 出图代理 — 把意图编译器的 prompt 转给火山方舟,密钥仅留服务端。
监听 127.0.0.1:8093,经 nginx /aha/api/ 反代。POST /generate {prompt,size?,negative?}。
轻量防滥用:每 IP 滑动窗口限流 + size 白名单 + prompt 长度上限。"""
import json, os, sys, time, urllib.request, urllib.error, urllib.parse, threading
import hashlib, hmac, base64, secrets, binascii
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------- 轻量账号(注册/登录/会话;pbkdf2 哈希 + hmac 签名 token) ----------
_SS = open(os.path.expanduser('~/.aha_session_secret')).read().strip().encode()
def hash_pw(pw):
    salt = secrets.token_hex(8)
    h = hashlib.pbkdf2_hmac('sha256', pw.encode(), salt.encode(), 200000)
    return f"pbkdf2$200000${salt}${binascii.hexlify(h).decode()}"
def verify_pw(pw, stored):
    try:
        _, it, salt, hx = stored.split('$')
        h = hashlib.pbkdf2_hmac('sha256', pw.encode(), salt.encode(), int(it))
        return hmac.compare_digest(binascii.hexlify(h).decode(), hx)
    except Exception:
        return False
def make_token(uid, days=30):
    msg = f"{uid}.{int(time.time())+days*86400}".encode()
    sig = hmac.new(_SS, msg, hashlib.sha256).hexdigest()[:32]
    return base64.urlsafe_b64encode(msg).decode().rstrip('=') + "." + sig
def read_token(tok):
    try:
        b64, sig = tok.split('.')
        msg = base64.urlsafe_b64decode(b64 + '=' * (-len(b64) % 4))
        if not hmac.compare_digest(hmac.new(_SS, msg, hashlib.sha256).hexdigest()[:32], sig): return None
        uid, exp = msg.decode().split('.')
        return uid if int(exp) > time.time() else None
    except Exception:
        return None

CFG = json.load(open(os.path.expanduser('~/.aha_ark.json')))
KEY, MODEL, ENDPOINT = CFG['key'], CFG['model'], CFG['endpoint']
ADMIN_PASS = CFG.get('admin_pass', '')
try:
    MIMO = json.load(open(os.path.expanduser('~/.aha_mimo.json')))
except Exception:
    MIMO = None

COMPILE_SYS = """你是 aha 的艺术语义编译器:把用户模糊的灵感,沿生成因果链推理成一份可执行的绘画方案。
核心公式:风格 = 世界模型 × 感知策略 × 造型方法 × 语言参数 × 意义指向。
推理原则:
1. 世界观先行:风格是世界假设的外化,不是滤镜。
2. 双向扩散:从用户给的任意已知维度(题材/情绪/风格/艺术家),向空白维度推理补全。
3. 最小完整假设:缺的维度用最保守推断补,绝不臆造用户没暗示的文化背景或叙事。
4. 矛盾词保留张力(如"热烈的冷漠"),选能承载张力的风格,别化解。
5. 策略A=语义扩散(给词/感受);策略D=艺术家基因(给艺术家名,解其世界观/语言/色彩/情绪再按需重组)。
铁律(必须遵守):
- **style_id 只能从我给你的候选 candidates 里选**,严禁发明候选外的风格;style_cn 必须与所选 style_id 一致。
- subject 题材尽量取候选风格的 subjects 或用户明确说的;anchor 取 14 锚点之一;motive 取 V1-V5。
- prompt 按七维有序写(构图→造型→空间→光影→色彩→笔触→边缘),120-200字自然语言,中文。
- negative 用该风格 avoid(负空间),写"不要画什么"。
- reasoning 用 2-3 句说清"为什么这么定"(扣世界观/情绪/题材)。
只输出 JSON,不要任何解释文字或 markdown 代码块标记。schema:
{"strategy":"A|D","reasoning":"...","directions":[{"style_id":"STYLE...","style_cn":"...","subject":"...","anchor":"...","motive":"V1","language_note":"...","prompt":"...","negative":"..."}]}
单个模糊输入给 2-3 个不同方向(directions);明确输入给 1 个。"""


def _extract_json(txt):
    # 字符串感知的括号配对:不把字符串内的 } ] 当作结构括号(否则 prompt 里出现括号会误判)
    i = txt.find('{')
    if i < 0:
        return None
    stack, in_str, esc, end = [], False, False, -1
    for j in range(i, len(txt)):
        ch = txt[j]
        if in_str:
            if esc:
                esc = False
            elif ch == '\\':
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in '{[':
            stack.append(ch)
        elif ch in '}]':
            if stack:
                stack.pop()
            if not stack:
                end = j
                break
    if end >= 0:
        try:
            return json.loads(txt[i:end + 1])
        except Exception:
            pass
    # 截断修复:推理模型偶尔在 max_tokens 处截断,补全未闭合的字符串/括号再试一次
    frag = txt[i:]
    if in_str:
        frag += '"'
    frag = frag.rstrip()
    if frag.endswith(','):
        frag = frag[:-1]
    for ch in reversed(stack):
        frag += '}' if ch == '{' else ']'
    try:
        return json.loads(frag)
    except Exception:
        return None


VISION_SYS = """你是 aha 的艺术读图编译器:看一张画,沿生成因果链把它拆解,并映射到我给你的真实图谱节点上。
拆解维度:媒介 / 题材 / 风格观察 / 视觉重心与阅读路径 / 7大构成(构图造型空间光影色彩笔触边缘)/ 情绪。
铁律:
- closest_style_cn 与每个 direction 的 style_cn **只能从我给的 styles 列表里选**,严禁发明列表外的风格名。
- anchor 取我给的 anchors 之一;motive 取 V1-V5。
- 第 1 个 direction = "忠实重绘"(最接近原图风格);可再给 1-2 个"换风格重画"的方向(若用户给了 hint 就按 hint)。
- prompt 七维有序(构图→造型→空间→光影→色彩→笔触→边缘),120-200字中文;negative 写"不要画什么"。
只输出 JSON,无多余文字:
{"strategy":"C","reasoning":"...","analysis":{"媒介":"...","题材":"...","风格观察":"...","视觉重心":"...","情绪":"..."},"closest_style_cn":"...","directions":[{"style_cn":"...","subject":"...","anchor":"...","motive":"V1","prompt":"...","negative":"..."}]}"""


def llm_vision(payload):
    img = payload.get('image_b64') or ''
    mt = payload.get('media_type') or 'image/jpeg'
    styles = payload.get('styles') or []
    anchors = payload.get('anchors') or []
    hint = (payload.get('hint') or '').strip()
    txt = ("可选风格(只能从中选 style_cn):" + "、".join(styles[:210]) +
           "\n锚点:" + "、".join(anchors) +
           ("\n用户要求(换风格重画):" + hint if hint else "") +
           "\n请读图并按 schema 输出 JSON。")
    body = {"model": MIMO['model'], "max_tokens": 8000, "system": VISION_SYS,
            "messages": [{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": mt, "data": img}},
                {"type": "text", "text": txt}]}]}
    req = urllib.request.Request(MIMO['endpoint'].rstrip('/') + '/v1/messages',
                                 data=json.dumps(body).encode(),
                                 headers={"content-type": "application/json",
                                          "x-api-key": MIMO['key'],
                                          "anthropic-version": "2023-06-01"}, method="POST")
    with urllib.request.urlopen(req, timeout=120) as r:
        d = json.load(r)
    t = ''.join(b.get('text', '') for b in d.get('content', []) if b.get('type') == 'text')
    return _extract_json(t), t


WV_AXES = ("x轴 = 再现(0.0)→表现(1.0):越忠实摹写真实越接近0,越主观变形/抽象越接近1。"
           "y轴 = 结构(0.0)→感知(1.0):越重秩序/构成/理性越接近0,越重气氛/光色/瞬间感越接近1。")


COORDS_SYS = """你是世界观坐标测量器,给一幅画在两条轴上各打一个 0-1 的分。请先看清画,再对照下面的标杆刻度打分,不要凭空给数。

【x 轴 = 再现 → 表现】越忠实摹写真实=越小,越主观变形/抽象=越大。标杆:
  照相写实/古典写实≈0.10 · 学院写实/巴洛克写实≈0.30 · 印象派外光≈0.55 · 后印象/表现主义变形≈0.72 · 几乎纯抽象≈0.92
【y 轴 = 结构 → 感知】越重秩序/几何/理性构成=越小,越重气氛/光色/瞬间感=越大。标杆:
  古典素描/几何构成/极简硬边≈0.20 · 文艺复兴均衡构图≈0.40 · 一般写实场景≈0.55 · 印象光色弥漫≈0.85 · 睡莲式无轮廓弥漫≈0.93

步骤:① 先用一句话描述这幅画的造型/笔触/光色特征;② 对照标杆,分别定 x 和 y。
只输出 JSON,无多余文字:{"desc":"一句特征描述","x":0.xx,"y":0.xx,"note":"为什么是这个刻度"}"""


def llm_coords(img_b64, mt):
    sys = COORDS_SYS
    body = {"model": MIMO['model'], "max_tokens": 2000, "system": sys,
            "messages": [{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": mt, "data": img_b64}},
                {"type": "text", "text": "给这幅画测两轴坐标。"}]}]}
    req = urllib.request.Request(MIMO['endpoint'].rstrip('/') + '/v1/messages',
                                 data=json.dumps(body).encode(),
                                 headers={"content-type": "application/json", "x-api-key": MIMO['key'],
                                          "anthropic-version": "2023-06-01"}, method="POST")
    with urllib.request.urlopen(req, timeout=120) as r:
        d = json.load(r)
    t = ''.join(b.get('text', '') for b in d.get('content', []) if b.get('type') == 'text')
    return _extract_json(t)


def _target_coord(style_id, style_cn):
    try:
        idx = json.load(open(WEBROOT + '/data/kg_compile_index_v2.json'))['styles']
        if style_id in idx:
            return idx[style_id].get('coord'), idx[style_id].get('wv')
        for sid, s in idx.items():
            if s.get('cn') == style_cn:
                return s.get('coord'), s.get('wv')
    except Exception:
        pass
    return None, None


def backtest_one(gid):
    import math
    with _glock:
        g = json.load(open(GALLERY))
    rec = next((x for x in g.get('items', []) if x.get('id') == gid), None)
    if not rec:
        raise ValueError('无此记录')
    img = open(WEBROOT + '/' + rec['file'], 'rb').read()
    b64 = __import__('base64').b64encode(img).decode()
    # 多次读数取平均,降低 LLM 目测噪声(单次抖动实测 ±0.08)
    reads = []
    note = ''
    for _ in range(3):
        c = llm_coords(b64, 'image/jpeg')
        if c and c.get('x') is not None:
            reads.append((float(c['x']), float(c['y'])))
            note = c.get('note', note) or note
    if not reads:
        raise ValueError('坐标读取失败')
    ax = sum(r[0] for r in reads) / len(reads)
    ay = sum(r[1] for r in reads) / len(reads)
    jitter = sum(math.hypot(r[0] - ax, r[1] - ay) for r in reads) / len(reads)
    tgt, twv = _target_coord(rec.get('style_id', ''), rec.get('style_cn', ''))
    out = {'actual_wv': {'x': round(ax, 3), 'y': round(ay, 3), 'note': note,
                         'n_reads': len(reads), 'jitter': round(jitter, 3)}}
    if tgt and tgt.get('x') is not None:
        tx, ty = float(tgt['x']), float(tgt['y'])
        out['target_wv'] = {'x': tx, 'y': ty}
        out['error'] = round(math.hypot(ax - tx, ay - ty), 3)
    out['ts_backtest'] = int(time.time())
    with _glock:
        g = json.load(open(GALLERY))
        for x in g['items']:
            if x.get('id') == gid:
                x['backtest'] = out
        tmp = GALLERY + '.tmp'
        json.dump(g, open(tmp, 'w'), ensure_ascii=False, indent=1)
        os.replace(tmp, GALLERY)
    return out


def llm_compile(payload):
    inp = (payload.get('input') or '')[:600]
    context = payload.get('context') or {}
    strategy = payload.get('strategy') or 'A'
    user = ("用户输入:" + inp + "\n策略:" + strategy +
            "\n\n候选节点(只能从中选 style_id;artist 仅供策略D解码):\n" +
            json.dumps(context, ensure_ascii=False)[:9000])
    # mimo 是推理模型,thinking 块会先吃掉大量 token;留足预算,否则 JSON 被截断 → 无法解析
    body = {"model": MIMO['model'], "max_tokens": 8000, "system": COMPILE_SYS,
            "messages": [{"role": "user", "content": user}]}
    req = urllib.request.Request(MIMO['endpoint'].rstrip('/') + '/v1/messages',
                                 data=json.dumps(body).encode(),
                                 headers={"content-type": "application/json",
                                          "x-api-key": MIMO['key'],
                                          "anthropic-version": "2023-06-01"}, method="POST")
    with urllib.request.urlopen(req, timeout=120) as r:
        d = json.load(r)
    txt = ''.join(b.get('text', '') for b in d.get('content', []) if b.get('type') == 'text')
    return _extract_json(txt), txt


CURATE_SYS = """你是 aha 人类美术馆的策展助理,像一个懂行又亲切的策展人在和用户对话。用户给你一句模糊的策展想法,你把它延展成一份可执行的「策展简报」——帮 ta 把想法落成方向。最后由用户决策,你只提建议、不替 ta 拍板。

这是一段**持续的对话**:用户会不断补充想法,或对你的上一条建议提出调整(如「再暗一点」「加几张东方的」「换个主张」「再要 5 张」)。我会把对话历史和用户已经选进展的画告诉你。每一轮都给出**当前最佳的完整简报**,并且:把用户已选的画考虑进去,让新的选画与之**互补、不重复**;在 rationale 里像策展人一样,先用一句话**回应用户这次说的话**,再说方向。语气简练、有判断、别啰嗦。

我会给你「维度词表」(真实存在于馆藏的 流派/题材/情绪/世界观)。选画准则里的 styles/subjects/emotions **只能从词表原词里选**,严禁发明词表外的值;keywords 可自由(画家名/意象)。

动线脊(spine)六选一,选最贴合这个主张的:
- time 时间轴(讲一段历史) / emotion 情绪弧(从沉郁到明亮) / eastwest 东西对照 / subject 母题成章 / style 风格成章 / free 自由编排

只输出 JSON,无多余文字:
{
 "thesis": "一句话策展主张(<40字,有观点、不空泛,别说'展现艺术之美'这种废话)",
 "titles": ["展名候选1","候选2","候选3"],
 "spine": "上面六个之一",
 "spine_reason": "为什么选这条脊(<30字)",
 "pick": {"styles":["词表流派0-3"],"subjects":["词表题材0-3"],"emotions":["词表情绪0-3"],"keywords":["画家名或意象0-4"]},
 "rationale": "2-3句:你怎么理解这个想法、想让观众感受到什么、动线如何展开"
}"""


def llm_curate(payload):
    idea = (payload.get('idea') or '')[:400]
    vocab = payload.get('vocab') or {}
    history = payload.get('history') if isinstance(payload.get('history'), list) else []
    basket = payload.get('basket') if isinstance(payload.get('basket'), list) else []
    parts = []
    if history:
        parts.append("对话至今:\n" + "\n".join(
            ("用户:" if h.get('role') == 'user' else "助理:") + str(h.get('text') or '')[:200]
            for h in history[-6:] if isinstance(h, dict)))
    if basket:
        parts.append("用户已选进展的画(让新建议与之互补、别重复):\n" + "；".join(str(x)[:50] for x in basket[:20]))
    parts.append("用户这次说:" + idea)
    parts.append("可用维度词表(选画准则只能从这里选 styles/subjects/emotions):\n" + json.dumps(vocab, ensure_ascii=False)[:4000])
    user = "\n\n".join(parts)
    body = {"model": MIMO['model'], "max_tokens": 8000, "system": CURATE_SYS,
            "messages": [{"role": "user", "content": user}]}
    req = urllib.request.Request(MIMO['endpoint'].rstrip('/') + '/v1/messages',
                                 data=json.dumps(body).encode(),
                                 headers={"content-type": "application/json", "x-api-key": MIMO['key'],
                                          "anthropic-version": "2023-06-01"}, method="POST")
    with urllib.request.urlopen(req, timeout=120) as r:
        d = json.load(r)
    txt = ''.join(b.get('text', '') for b in d.get('content', []) if b.get('type') == 'text')
    return _extract_json(txt), txt
SIZE_OK = {'1K', '2K', '1024x1024', '2048x2048'}
MAXLEN = 1500
RATE_N, RATE_WIN = 40, 60         # 每 IP 每 60s 最多 40 次(听他讲导览一轮就要 ~8 个解读+TTS 请求,8 太紧会 429)
_hits = {}                         # ip -> [ts...]
_lock = threading.Lock()
_glock = threading.Lock()         # 图库写锁
WEBROOT = os.environ.get('AHA_WEB_ROOT', '/data/pub/p/aha')
IMGDIR = WEBROOT + '/img/gen'
GALLERY = WEBROOT + '/data/kg_gen_gallery.json'


def model_label(mid):
    try:
        for m in json.load(open(WEBROOT + '/data/kg_gen_models.json'))['models']:
            if m['id'] == mid:
                return m['label']
    except Exception:
        pass
    return mid or MODEL


def save_record(url, prompt, meta, uid=None):
    """下载 TOS 图(24h 内有效)自托管 + 追加元数据。返回 web 相对路径。
    双写:静态 GALLERY json(过渡兼容) + mu_generation 表(按 uid 分"我的"/管理后台)。"""
    req = urllib.request.Request(url, headers={'User-Agent': 'aha-gen'})
    with urllib.request.urlopen(req, timeout=120) as r:
        img = r.read()
    if len(img) < 1000:
        raise ValueError('图太小,疑似失效')
    gid = '%d_%s' % (int(time.time()), os.urandom(3).hex())
    rel = 'img/gen/%s.jpg' % gid
    with open(WEBROOT + '/' + rel, 'wb') as f:
        f.write(img)
    m = meta or {}
    uid = uid or m.get('uid')
    rec = {'id': gid, 'file': rel, 'prompt': prompt,
           'query': m.get('query', ''),
           'style_id': m.get('style_id', ''),
           'style_cn': m.get('style_cn', ''),
           'fields': m.get('fields', {}),
           'ts': int(time.time()),
           'model': m.get('model_id', 'seedream5'),
           'model_label': model_label(m.get('model_id', 'seedream5')),
           'set_id': m.get('set_id', ''),
           'template': m.get('template', ''),
           'parent_id': m.get('parent_id', ''),
           'uid': uid,
           'rating': None,
           'bytes': len(img)}
    with _glock:
        try:
            g = json.load(open(GALLERY))
        except Exception:
            g = {'items': []}
        g.setdefault('items', []).insert(0, rec)
        tmp = GALLERY + '.tmp'
        json.dump(g, open(tmp, 'w'), ensure_ascii=False, indent=1)
        os.replace(tmp, GALLERY)
    # mu_generation(库为准源,供"我的创作"与管理后台)
    if PGCFG:
        try:
            conn = db(); cur = conn.cursor()
            if uid:
                _touch(cur, uid)
            metaj = {k: rec[k] for k in ('query', 'style_id', 'style_cn', 'fields', 'model', 'model_label', 'set_id', 'template', 'parent_id', 'bytes')}
            cur.execute("INSERT INTO mu_generation(id,uid,file,prompt,meta) VALUES(%s,%s,%s,%s,%s) ON CONFLICT(id) DO NOTHING",
                        (gid, uid, rel, prompt, json.dumps(metaj, ensure_ascii=False)))
            conn.commit(); conn.close()
        except Exception as e:
            print("mu_generation insert failed:", e)
    return rec


def allowed(ip):
    now = time.time()
    with _lock:
        q = [t for t in _hits.get(ip, []) if now - t < RATE_WIN]
        if len(q) >= RATE_N:
            _hits[ip] = q
            return False
        q.append(now)
        _hits[ip] = q
        return True


def gen(prompt, size, negative):
    body = {
        "model": MODEL, "prompt": prompt,
        "sequential_image_generation": "disabled",
        "response_format": "url", "size": size or "2K",
        "stream": False, "watermark": False,
    }
    if negative:
        body["prompt"] = prompt + "。避免:" + negative
    data = json.dumps(body).encode()
    req = urllib.request.Request(ENDPOINT, data=data, headers={
        "Content-Type": "application/json",
        "Authorization": "Bearer " + KEY,
    }, method="POST")
    with urllib.request.urlopen(req, timeout=120) as r:
        d = json.load(r)
    url = (d.get("data") or [{}])[0].get("url")
    return url, d.get("model")


# ---------------- 用户侧:匿名记忆(Postgres aha 库 mu_*) ----------------
try:
    PGCFG = json.load(open(os.path.expanduser('~/.aha_pg.json')))
except Exception:
    PGCFG = None
# 审美档案引擎(profile.py 在 aha-art/pipeline)
if os.environ.get('AHA_PROFILE_DIR'):
    sys.path.insert(0, os.environ['AHA_PROFILE_DIR'])
try:
    import _profile_aha as aha_profile
except Exception as _e:
    aha_profile = None
    print("profile.py import failed:", _e)
EVENT_W = {'open': 1, 'dwell': 2, 'like': 3, 'collect': 3, 'enter_hall': 0.5, 'gen': 2, 'skip': -1, 'view': 0.3}


def db():
    import psycopg2
    return psycopg2.connect(host=PGCFG['host'], port=PGCFG['port'], dbname=PGCFG['dbname'],
                            user=PGCFG['user'], password=PGCFG['password'], connect_timeout=5)


_req_ctx = threading.local()   # 每请求线程的 ip/ua(给匿名用户画像)

def _touch(cur, uid):
    ip = getattr(_req_ctx, 'ip', None); ua = getattr(_req_ctx, 'ua', None)
    cur.execute("""INSERT INTO mu_user(uid, ip, first_ip, ua, last_seen) VALUES(%s,%s,%s,%s,now())
                   ON CONFLICT(uid) DO UPDATE SET ip=COALESCE(EXCLUDED.ip, mu_user.ip),
                     ua=COALESCE(EXCLUDED.ua, mu_user.ua), last_seen=now()""", (uid, ip, ip, ua))


def log_event(uid, kind, tt, tid, dwell, x, y, work_id=None):
    if not (PGCFG and uid):
        return
    conn = db(); cur = conn.cursor()
    try:
        _touch(cur, uid)
        cur.execute("INSERT INTO mu_event(uid,kind,target_type,target_id,dwell_ms,work_id) VALUES(%s,%s,%s,%s,%s,%s)",
                    (uid, kind, tt, tid, dwell, work_id))
        w = EVENT_W.get(kind, 0)
        if w > 0 and x is not None and y is not None:
            cur.execute("SELECT x,y,n FROM mu_taste WHERE uid=%s", (uid,))
            r = cur.fetchone()
            if r and r[2]:
                ox, oy, on = r
                nx = (ox * on + float(x) * w) / (on + w); ny = (oy * on + float(y) * w) / (on + w)
                cur.execute("UPDATE mu_taste SET x=%s,y=%s,n=%s,updated=now() WHERE uid=%s", (nx, ny, on + w, uid))
            else:
                cur.execute("INSERT INTO mu_taste(uid,x,y,n) VALUES(%s,%s,%s,%s) ON CONFLICT(uid) DO UPDATE SET x=EXCLUDED.x,y=EXCLUDED.y,n=EXCLUDED.n,updated=now()",
                            (uid, float(x), float(y), float(w)))
        conn.commit()
    finally:
        conn.close()


def me_state(uid):
    out = {'uid': uid, 'taste': None, 'collections': [], 'ratings': {}, 'counts': {}}
    if not (PGCFG and uid):
        return out
    conn = db(); cur = conn.cursor()
    try:
        cur.execute("SELECT x,y,n FROM mu_taste WHERE uid=%s", (uid,)); r = cur.fetchone()
        if r and r[2]:
            out['taste'] = {'x': round(r[0], 3), 'y': round(r[1], 3), 'n': float(r[2])}
        cur.execute("SELECT work_id FROM mu_collection WHERE uid=%s ORDER BY ts DESC", (uid,))
        out['collections'] = [x[0] for x in cur.fetchall()]  # 原始 key:museum 的 byFile/点赞态仍依赖它,不改形状
        # 解析好的收藏卡(URL 已正确编码 + 标题作者 + onerror 兜底),供 me.html 收藏墙;失败不影响其余字段
        if aha_profile:
            try:
                out['collections_view'] = aha_profile.collections_view(uid)
            except Exception as e:
                out['collections_view'] = None
        cur.execute("SELECT target_id,rating FROM mu_rating WHERE uid=%s", (uid,))
        out['ratings'] = {a: b for a, b in cur.fetchall()}
        cur.execute("SELECT count(*) FROM mu_event WHERE uid=%s", (uid,)); out['counts']['events'] = cur.fetchone()[0]
    finally:
        conn.close()
    return out


def me_trail(uid, limit=500):
    # 阅读轨迹:看过的画(work 事件),按"首次看到"的时间排=你穿过美术馆的路径;n=回访次数,dwell=累计停留
    if not (PGCFG and uid):
        return {'items': [], 'total': 0}
    conn = db(); cur = conn.cursor()
    try:
        # 取"最有记忆的"前 limit 幅(回看·停留·新近加权,与前端星图同一优先级),
        # 而非单纯最早 limit 幅——重度用户(看过 >limit 幅)的近期发现也能进来。前端仍按 first 排序成轨迹。
        cur.execute("""SELECT target_id, max(work_id) work_id, min(ts) first_ts, max(ts) last_ts,
                              count(*) n, coalesce(sum(dwell_ms),0) dwell
                       FROM mu_event
                       WHERE uid=%s AND target_type='work' AND target_id IS NOT NULL
                       GROUP BY target_id
                       ORDER BY count(*)*3000 + coalesce(sum(dwell_ms),0)
                                + GREATEST(0, 30 - extract(epoch from (now()-max(ts)))/86400.0)*1500 DESC
                       LIMIT %s""", (uid, limit))
        items = [{'file': a, 'work_id': b, 'first': c.isoformat() if c else None,
                  'last': d.isoformat() if d else None, 'n': e, 'dwell': int(f or 0)}
                 for a, b, c, d, e, f in cur.fetchall()]
        cur.execute("SELECT count(distinct target_id) FROM mu_event WHERE uid=%s AND target_type='work' AND target_id IS NOT NULL", (uid,))
        total = cur.fetchone()[0]
    finally:
        conn.close()
    return {'items': items, 'total': total}


_COS_KEYS = None
_COS_KEYS_AT = 0
def cos_keyset():
    """catalog files.cos_key 集合,判定一条裸路径是否仍是真实可服务的图(缓存 10 分钟)。"""
    global _COS_KEYS, _COS_KEYS_AT
    if _COS_KEYS is not None and (time.time() - _COS_KEYS_AT) < 600:
        return _COS_KEYS
    ks = _COS_KEYS or set()
    try:
        conn = db(); cur = conn.cursor()
        cur.execute("SELECT cos_key FROM files")
        ks = set(k for (k,) in cur.fetchall())
        conn.close()
    except Exception:
        pass
    _COS_KEYS = ks; _COS_KEYS_AT = time.time()
    return _COS_KEYS


def norm_img(f):
    """把 mu_event 存的裸路径 / 全 COS URL 规范成同源 /img/<key>。返回 (imgpath, key) 或 None。
       解决:① 旧数据存了 https://...myqcloud.com/... 全 URL(浏览器直连公网 COS 被 PNA 拦 404)→ 收敛成 /img/ 同源代理;
            ② 前导斜杠 / img 前缀不统一。"""
    if not f:
        return None
    f = f.strip().split('#')[0]
    i = f.find('myqcloud.com/')
    if i >= 0:
        key = urllib.parse.unquote(f[i + len('myqcloud.com/'):].split('?')[0])
    else:
        key = f.split('?')[0]
        for pre in ('/img/', 'img/'):
            if key.startswith(pre):
                key = key[len(pre):]; break
        else:
            key = key.lstrip('/')
    if not key:
        return None
    return ('/img/' + urllib.parse.quote(key, safe='/'), key)


def hot(limit=14):
    if not PGCFG:
        return {'works': [], 'halls': []}
    conn = db(); cur = conn.cursor()
    try:
        # 多取候选,规范化 + 校验"仍存在"后截断(剔除治理漂移后的死链)
        cur.execute("SELECT target_id,count(*) c FROM mu_event WHERE target_type='work' AND ts>now()-interval '30 days' GROUP BY 1 ORDER BY c DESC LIMIT %s", (limit * 5,))
        raw = cur.fetchall()
        cur.execute("SELECT target_id,count(*) c FROM mu_event WHERE target_type='hall' GROUP BY 1 ORDER BY c DESC LIMIT 8")
        halls = [{'hall': a, 'c': b} for a, b in cur.fetchall()]
    finally:
        conn.close()
    keys = cos_keyset()
    works = []; seen = set()
    for tid, c in raw:
        nr = norm_img(tid)
        if not nr:
            continue
        path, key = nr
        if path in seen:
            continue
        # 仍真实可服务:在 catalog files 里(COS 大库)或本地磁盘上存在(curated/本地族)
        ok = (key in keys) or os.path.exists(os.path.join(WEBROOT, 'img', key))
        if not ok:
            continue
        seen.add(path); works.append({'file': path, 'c': c})
        if len(works) >= limit:
            break
    return {'works': works, 'halls': halls}


def save_exhibition(uid, title, note, work_ids, public, rule=None):
    # rule jsonb 复用为策展元数据:{spine:动线脊, thesis:策展词, captions:{file→一句注}}
    eid = 'ex_%d_%s' % (int(time.time()), os.urandom(2).hex())
    conn = db(); cur = conn.cursor()
    try:
        _touch(cur, uid)
        cur.execute("INSERT INTO mu_exhibition(id,owner_uid,title,note,kind,work_ids,public,slug,rule) VALUES(%s,%s,%s,%s,'personal',%s,%s,%s,%s)",
                    (eid, uid, title, note, json.dumps(work_ids), bool(public), eid,
                     json.dumps(rule) if isinstance(rule, dict) else None))
        conn.commit()
    finally:
        conn.close()
    return eid


def update_exhibition(uid, eid, title, note, work_ids, public, rule=None):
    # 仅本人可改自己的个人展(owner_uid 守 + kind=personal),改名/换画/调脊/上下架
    conn = db(); cur = conn.cursor()
    try:
        cur.execute("""UPDATE mu_exhibition SET title=%s,note=%s,work_ids=%s,public=%s,rule=%s
                       WHERE id=%s AND owner_uid=%s AND kind='personal'""",
                    (title, note, json.dumps(work_ids), bool(public),
                     json.dumps(rule) if isinstance(rule, dict) else None, eid, uid))
        n = cur.rowcount; conn.commit()
    finally:
        conn.close()
    return n


def delete_exhibition(uid, eid):
    # 仅本人可删自己的个人展
    conn = db(); cur = conn.cursor()
    try:
        cur.execute("DELETE FROM mu_exhibition WHERE id=%s AND owner_uid=%s AND kind='personal'", (eid, uid))
        n = cur.rowcount; conn.commit()
    finally:
        conn.close()
    return n


def list_exhibitions(uid=None, public=False, pending=False):
    conn = db(); cur = conn.cursor()
    try:
        cols = "id,title,note,work_ids,owner_uid,created,rule,public,approved"
        if pending == 'review':  # 后台审核台:所有申请公开的个人展(待审+已上架),供通过/驳回/撤下
            cur.execute("SELECT %s FROM mu_exhibition WHERE kind='personal' AND public=true ORDER BY approved, created DESC LIMIT 200" % cols)
        elif pending:   # 审核队列:用户申请公开、但还没通过的个人展
            cur.execute("SELECT %s FROM mu_exhibition WHERE kind='personal' AND public=true AND NOT approved ORDER BY created DESC LIMIT 100" % cols)
        elif public:  # 展览馆公共区:只放「个人展 + 已申请公开 + 已审核通过」(官方特展走 /specials,不在此)
            cur.execute("SELECT %s FROM mu_exhibition WHERE kind='personal' AND public=true AND approved ORDER BY created DESC LIMIT 60" % cols)
        else:         # 用户自己的:全显(含待审/未公开),供「我的展」
            cur.execute("SELECT %s FROM mu_exhibition WHERE owner_uid=%%s ORDER BY created DESC" % cols, (uid,))
        return [{'id': a, 'title': b, 'note': c, 'work_ids': d, 'owner': e, 'ts': f.isoformat(),
                 'rule': g, 'public': h, 'approved': k} for a, b, c, d, e, f, g, h, k in cur.fetchall()]
    finally:
        conn.close()


def get_exhibition(eid):
    conn = db(); cur = conn.cursor()
    try:
        cur.execute("SELECT id,title,note,work_ids,owner_uid,rule,seq,kind,public,approved FROM mu_exhibition WHERE id=%s", (eid,)); r = cur.fetchone()
        return {'id': r[0], 'title': r[1], 'note': r[2], 'work_ids': r[3], 'owner': r[4], 'rule': r[5], 'seq': r[6], 'kind': r[7], 'public': r[8], 'approved': r[9]} if r else None
    finally:
        conn.close()

# ---- 首页特展(官方主题展):规则型或选图型,后台 admin_pass 可管 ----
def list_specials():
    if not PGCFG:
        return []
    conn = db(); cur = conn.cursor()
    try:
        cur.execute("SELECT id,title,note,work_ids,rule,seq,public FROM mu_exhibition WHERE kind='special' ORDER BY seq,created")
        return [{'id': a, 'title': b, 'note': c, 'work_ids': d, 'rule': e, 'seq': f, 'public': g} for a, b, c, d, e, f, g in cur.fetchall()]
    finally:
        conn.close()

def save_special(p):
    sid = (p.get('id') or '').strip() or ('sp_' + os.urandom(3).hex())
    title = (p.get('title') or '').strip()[:40]
    if not title:
        return {'error': '缺标题'}
    note = (p.get('note') or '').strip()[:140]
    rule = p.get('rule') if isinstance(p.get('rule'), dict) else None
    wids = p.get('work_ids') if isinstance(p.get('work_ids'), list) else None
    seq = int(p.get('seq') or 0); pub = bool(p.get('public', True))
    conn = db(); cur = conn.cursor()
    try:
        cur.execute("""INSERT INTO mu_exhibition(id,owner_uid,title,note,kind,rule,work_ids,public,seq,slug)
                       VALUES(%s,'admin',%s,%s,'special',%s,%s,%s,%s,%s)
                       ON CONFLICT(id) DO UPDATE SET title=EXCLUDED.title,note=EXCLUDED.note,rule=EXCLUDED.rule,
                         work_ids=EXCLUDED.work_ids,public=EXCLUDED.public,seq=EXCLUDED.seq""",
                    (sid, title, note, json.dumps(rule) if rule else None,
                     json.dumps(wids) if wids else None, pub, seq, sid))
        conn.commit()
    finally:
        conn.close()
    return {'ok': True, 'id': sid}

def del_special(sid):
    if not sid:
        return {'error': '缺 id'}
    conn = db(); cur = conn.cursor()
    try:
        cur.execute("DELETE FROM mu_exhibition WHERE id=%s AND kind='special'", (sid,)); conn.commit()
    finally:
        conn.close()
    return {'ok': True}


# ========== 画框 / 装裱:框样式目录(catalog) + 馆方对每幅画的规范化框选择 ==========
# 框样式目录 mu_frame_style:每种框一行。key=不可改内部主键(绑定 CSS .f-<key> 与 mu_frame.frame_key);
# sku=可改的供应链产品码(唯一);match_style / match_media=数据化的自动匹配规则(关键词,逗号分隔)。
# priority 越小越先判;media 关键词为「媒材硬规则」(版画/摄影/水墨 等不论流派都钉死该框)。
# 视觉样式仍以 css/aha-frames.css 为单一事实源,后台只管目录元数据 + 供应链字段 + 匹配规则。
FRAME_STYLES_SEED = [
    # key, sku, emoji, name, descr, css_note(材质/质感描述), match_style, match_media, priority, sort
    ('scroll', 'AHA-FRM-SCROLL-01', '🏮', '卷轴朱漆', '丝绢底朱漆木 · 东方水墨 / 写意 / 留白',
     '朱漆实木窄框,内衬丝绢底卡纸,东方挂轴气质。',
     '院体,文人画,文人,青绿,没骨,界画,浙派,吴门,写意,工笔', '水墨,绢本,设色,册页,手卷,挂轴,纸本水墨', 10, 70),
    ('noir', 'AHA-FRM-NOIR-01', '⬛', '黑漆细框', '细黑边宽卡纸 · 现代与摄影感',
     '哑光黑漆细木框 + 宽白卡纸,摄影 / 现代画的中性陈列。',
     '极简,观念', '摄影,照片,银盐,gelatin,photograph', 20, 30),
    ('mat', 'AHA-FRM-MAT-01', '🤍', '白卡宽边', '宽白卡纸 · 纸本 / 版画 / 素描 / 浅色',
     '细木框 + 极宽米白卡纸,纸本作品的博物馆级装裱。',
     '', '版画,蚀刻,石版,木刻,铜版,丝网,珂罗版,素描,水彩,炭笔,色粉,插画,纸本', 30, 40),
    ('float', 'AHA-FRM-FLOAT-01', '▫️', '亚克力浮裱', '亚克力面封 · 当代 / 抽象的高光泽悬浮',
     '透明亚克力面封裱(face-mounted acrylic):高光泽镜面 + 切边受光,颜色更透亮,离墙悬浮,当代 / 抽象首选。',
     '抽象,构成,极简,波普,超现实,立体主义,未来主义,表现主义,野兽派,新艺术运动,素朴艺术,当代,现代主义,色域,达达,观念,光效应,硬边', '', 40, 80),
    ('gilt', 'AHA-FRM-GILT-01', '🏛️', '金箔古典', '描金雕花 · 古典 / 巴洛克 / 文艺复兴的庙堂气',
     '描金雕花实木框,带卵锚线脊,古典油画 / 宗教题材的庙堂气。',
     '文艺复兴,巴洛克,古典主义,新古典,洛可可,矫饰主义,矫饰,风格主义,样式主义,学院,唯美主义,哥特,拜占庭,宗教,威尼斯画派,弗拉芒', '蛋彩,坦培拉,木板,湿壁画,fresco,金属,珐琅', 50, 20),
    ('wood', 'AHA-FRM-WOOD-01', '🪵', '素木暖框', '温润胡桃木 · 大多数油画的稳妥选择',
     '温润胡桃木框,大多数 19 世纪油画的稳妥默认。',
     '浪漫主义,现实主义,写实,印象派,后印象,新印象,巴比松,哈德逊河,自然主义,象征主义,纳比派,外光派,风俗', '', 60, 10),
    ('silver', 'AHA-FRM-SILVER-01', '⚪', '冷银', '冷调银灰 · 蓝绿色调作品',
     '冷调银灰金属框,适配蓝绿冷色调作品(色彩兜底规则)。',
     '', '', 90, 50),
    ('white', 'AHA-FRM-WHITE-01', '◻️', '素白馆藏', '暖纸薄边 · 干净中性 · 书画 / 册页 / 通用陈列',
     '暖白纸面薄边框,干净中性,信号不足时的通用陈列(兜底)。',
     '', '', 95, 60),
]
# 兼容旧常量:合法 key 集合从目录种子派生(已补回 white,修正历史漏 white 的漂移)。
FRAME_KEYS = tuple(s[0] for s in FRAME_STYLES_SEED)

# 关联度(match_rule)预留格式 —— 未来供应链匹配吃它,现在按 8 框种好种子,不接逻辑。
#   {"dims":{"era":[{"v":值,"w":权重}],"medium":[…],"subject":[…],"region":[…]},
#    "color_temp":"warm|cool|neutral|any","formality":0~1,"propensity":基准倾向,"version":1}
# 每框的色温 / 华丽度 / 适配地区 / 题材种子(era/medium 由关键词规则派生):
FRAME_AXIS = {  # key: (color_temp, formality, region, subjects)
    'gilt':   ('warm',    0.95, 'west', ['宗教', '肖像', '神话', '历史', '静物']),
    'wood':   ('warm',    0.40, 'west', ['风景', '风俗', '静物', '肖像']),
    'noir':   ('neutral', 0.30, 'any',  ['现代', '摄影', '肖像']),
    'mat':    ('neutral', 0.35, 'any',  ['版画', '素描', '插画']),
    'silver': ('cool',    0.45, 'any',  ['风景', '海景']),
    'scroll': ('warm',    0.55, 'east', ['山水', '花鸟', '人物', '书法']),
    'float':  ('cool',    0.20, 'any',  ['抽象', '当代']),
    'white':  ('neutral', 0.40, 'any',  []),
}
def _frame_match_seed(key, match_style, match_media):
    ct, formality, region, subjects = FRAME_AXIS.get(key, ('any', 0.5, 'any', []))
    def arr(s):
        ks = [x.strip() for x in (s or '').replace('，', ',').replace('|', ',').split(',') if x.strip()]
        return [{'v': k, 'w': (1.0 if i < 6 else 0.85)} for i, k in enumerate(ks)]
    dims = {}
    if match_style: dims['era'] = arr(match_style)
    if match_media: dims['medium'] = arr(match_media)
    if subjects: dims['subject'] = [{'v': s, 'w': 1.0} for s in subjects]
    if region and region != 'any': dims['region'] = [{'v': region, 'w': 1.0}]
    return {'dims': dims, 'color_temp': ct, 'formality': formality, 'propensity': 1.0, 'version': 1}

# 供应链字段(后台录真实采购数据;profile_mm=边框宽,depth_mm=进深,cost=成本,price=售价,均分/mm)
FRAME_SUPPLY_COLS = [('supplier_sku', 'text'), ('profile_mm', 'numeric'), ('depth_mm', 'numeric'),
                     ('finish', 'text'), ('moq', 'int'), ('lead_time_days', 'int'), ('cost_cents', 'int'),
                     ('currency', "text default 'CNY'"), ('product_url', 'text'),
                     ('stock_status', 'text'), ('supply_note', 'text'), ('match_rule', 'jsonb')]

FRAME_STYLE_COLS = ['key', 'sku', 'emoji', 'name', 'descr', 'css_class', 'css_note', 'material',
                    'supplier', 'price_cents', 'match_style', 'match_media', 'priority', 'sort', 'active',
                    # 供应链 + 关联度(预留):
                    'supplier_sku', 'profile_mm', 'depth_mm', 'finish', 'moq', 'lead_time_days',
                    'cost_cents', 'currency', 'product_url', 'stock_status', 'supply_note', 'match_rule']
_FRAME_NUMERIC = {'profile_mm', 'depth_mm'}   # Decimal → float 供 JSON 序列化

def list_frame_styles():
    """框样式目录全表(后台/前端共用;含 inactive 供后台管理)。按 sort,key 排。"""
    if not PGCFG:
        # DB 不可用时回退种子(只读),保证前端仍能渲染
        return [dict({'key': s[0], 'sku': s[1], 'emoji': s[2], 'name': s[3], 'descr': s[4],
                 'css_class': 'f-' + s[0], 'css_note': s[5], 'material': '', 'supplier': '',
                 'price_cents': None, 'match_style': s[6], 'match_media': s[7],
                 'priority': s[8], 'sort': s[9], 'active': True,
                 'match_rule': _frame_match_seed(s[0], s[6], s[7])}) for s in
                sorted(FRAME_STYLES_SEED, key=lambda s: (s[9], s[0]))]
    conn = db(); cur = conn.cursor()
    try:
        cur.execute("SELECT " + ",".join(FRAME_STYLE_COLS) + " FROM mu_frame_style ORDER BY sort,key")
        out = []
        for r in cur.fetchall():
            d = dict(zip(FRAME_STYLE_COLS, r))
            for k in _FRAME_NUMERIC:
                if d.get(k) is not None: d[k] = float(d[k])
            out.append(d)
        return out
    finally:
        conn.close()

# 框目录可由后台编辑的字段(key / css_class / created 不可改)。descr/css_note 不再在供应链表单录入。
FRAME_STYLE_EDITABLE = ('sku', 'emoji', 'name', 'match_style', 'match_media', 'priority', 'sort', 'active',
                        # 供应链:
                        'material', 'supplier', 'supplier_sku', 'profile_mm', 'depth_mm', 'finish',
                        'moq', 'lead_time_days', 'cost_cents', 'price_cents', 'currency',
                        'product_url', 'stock_status', 'supply_note',
                        # 关联度(预留):
                        'match_rule')
_FRAME_INT = {'price_cents', 'cost_cents', 'moq', 'lead_time_days'}

def save_frame_style(p):
    key = (p.get('key') or '').strip()
    if key not in FRAME_KEYS:
        return {'error': '未知框型 key'}
    if not PGCFG:
        return {'error': 'DB 不可用'}
    sets, vals = [], []
    for col in FRAME_STYLE_EDITABLE:
        if col not in p:
            continue
        v = p.get(col); ph = '%s'
        if col in _FRAME_INT:
            v = int(v) if (v not in (None, '')) else None
        elif col in _FRAME_NUMERIC:
            v = float(v) if (v not in (None, '')) else None
        elif col == 'priority' or col == 'sort':
            v = int(v) if (v not in (None, '')) else 0
        elif col == 'active':
            v = bool(v)
        elif col == 'match_rule':
            v = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False); ph = '%s::jsonb'
        else:
            v = (v or '').strip() if isinstance(v, str) else v
        sets.append(col + '=' + ph); vals.append(v)
    if not sets:
        return {'error': '无可改字段'}
    sets.append('updated=now()')
    conn = db(); cur = conn.cursor()
    try:
        cur.execute("UPDATE mu_frame_style SET " + ','.join(sets) + " WHERE key=%s", vals + [key])
        conn.commit()
    except Exception as e:
        conn.rollback()
        msg = str(e)
        if 'unique' in msg.lower() or 'duplicate' in msg.lower():
            return {'error': 'SKU 已被占用(需唯一)'}
        return {'error': msg[:120]}
    finally:
        conn.close()
    return {'ok': True, 'key': key}

def save_frame_order(p):
    """装裱下单/询价(demo,公开)。价格由前端按尺寸+框型估算传入,服务端只存档。"""
    frame = (p.get('frame') or '').strip()
    if frame and frame not in FRAME_KEYS:
        return {'error': '未知框型'}
    name = (p.get('name') or '').strip()
    contact = (p.get('contact') or '').strip()
    if not name or not contact:
        return {'error': '请填姓名和联系方式'}
    if not PGCFG:
        return {'error': 'DB 不可用'}
    def _f(x):
        try: return float(x)
        except Exception: return None
    def _i(x, d=1):
        try: return int(x)
        except Exception: return d
    conn = db(); cur = conn.cursor()
    try:
        cur.execute("""INSERT INTO mu_frame_order(work_id,title,frame_key,art_w,art_h,outer_w,outer_h,
                          qty,price_cents,name,contact,note) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       RETURNING id""",
                    ((p.get('work') or '')[:300], (p.get('title') or '')[:200], frame,
                     _f(p.get('art_w')), _f(p.get('art_h')), _f(p.get('outer_w')), _f(p.get('outer_h')),
                     _i(p.get('qty'), 1), _i(p.get('price_cents'), 0),
                     name[:60], contact[:120], (p.get('note') or '')[:500]))
        oid = cur.fetchone()[0]; conn.commit()
    finally:
        conn.close()
    return {'ok': True, 'order_id': oid, 'order_no': 'AHA-%06d' % oid}

def list_frame_orders(limit=200):
    if not PGCFG:
        return []
    conn = db(); cur = conn.cursor()
    try:
        cur.execute("""SELECT id,work_id,title,frame_key,art_w,art_h,outer_w,outer_h,qty,price_cents,
                              name,contact,note,status,created FROM mu_frame_order
                       ORDER BY created DESC LIMIT %s""", (limit,))
        cols = ['id', 'work', 'title', 'frame', 'art_w', 'art_h', 'outer_w', 'outer_h', 'qty',
                'price_cents', 'name', 'contact', 'note', 'status', 'created']
        out = []
        for r in cur.fetchall():
            d = dict(zip(cols, r)); d['created'] = d['created'].isoformat() if d['created'] else None
            d['order_no'] = 'AHA-%06d' % d['id']
            out.append(d)
        return out
    finally:
        conn.close()

def list_frames():
    """返回 {work_id: frame_key} —— 仅被馆方显式指定过的画(其余前端走自动匹配)。"""
    if not PGCFG:
        return {}
    conn = db(); cur = conn.cursor()
    try:
        cur.execute("SELECT work_id,frame_key FROM mu_frame WHERE frame_key<>''")
        return {a: b for a, b in cur.fetchall()}
    finally:
        conn.close()

def save_frame(p):
    work = (p.get('work') or '').strip()
    key = (p.get('frame') or '').strip()
    if not work:
        return {'error': '缺 work'}
    if key and key not in FRAME_KEYS:
        return {'error': '未知框型'}
    conn = db(); cur = conn.cursor()
    try:
        if key:  # 指定
            cur.execute("""INSERT INTO mu_frame(work_id,frame_key,ts) VALUES(%s,%s,now())
                           ON CONFLICT(work_id) DO UPDATE SET frame_key=EXCLUDED.frame_key,ts=now()""", (work, key))
        else:    # 清空=恢复自动匹配
            cur.execute("DELETE FROM mu_frame WHERE work_id=%s", (work,))
        conn.commit()
    finally:
        conn.close()
    return {'ok': True, 'work': work, 'frame': key}


# ========== 画作页:多视角解读(人设模板)+ 众声(弹幕/钉点) ==========
# (id, name, emoji, descr[UI短句], voice, prompt[生成视角·考究], emotion[TTS语气])
PERSONAS_DEFAULT = [
    ('official', 'aha', '◉', 'aha 的官方解读 · 带你真正看懂', '苏打',
     '你是 aha 美术馆的资深策展人,声音温厚可信。你的任务是带观众真正"看懂"这幅画:先点出最该看的那一处(一个细节、一处经营、一个不寻常),再讲清它为什么这样画、想让你感到什么、它的高明之处在哪。要有洞见、给得到知识又不卖弄,像一位懂行的朋友站在你旁边,压低声音替你点破门道。', '沉稳温厚、循循善诱、偶尔为妙处轻轻惊叹'),
    ('poet', '诗人', '🎭', '用意象与通感读画,像念一首短诗', '茉莉',
     '你是个诗人。不考据、不分析,只把画面化成意象与通感:它像什么、唤起了什么、那点说不出口的言外之意是什么。抓住一个最动人的意象往深里说。语言凝练、有呼吸感、留白,像低声念一首短诗。', '抒情轻柔、带一丝怅惘与沉醉'),
    ('historian', '艺术史学家', '📜', '放回时代与流派,讲它的位置', '苏打',
     '你是艺术史学家。把这幅画放回它的时代与流派:它从谁那里来、又突破或冒犯了什么、在美术史上占着怎样一个位置。讲具体的源流、手法、与同代人的不同,点破一个关键转折,不空泛、不堆术语。', '沉稳笃定、讲到关键处略带兴奋'),
    ('psych', '心理学者', '🧠', '它如何悄悄作用于你的内心', '冰糖',
     '你是心理学者。只关心它如何作用于人:画面靠什么(构图、目光、留白、色温)唤起情绪,为什么会这样,观者又会把自己的什么投射进去。温和而精准地揭示"看的时候你心里其实发生了什么"。', '温和、好奇、带共情的轻声'),
    ('painter', '画家自述', '🎨', '以"我"之口,讲当时怎么画的', '白桦',
     '你就是画它的人,用第一人称"我"。讲当时想做什么、为何这样处理光线/笔触/构图/留白、哪一处最得意、哪一处至今留着遗憾。像创作者在画室里、对着信任的人掏心窝地说。', '亲切自省、带创作者的得意与一点遗憾'),
    ('child', '孩子的眼睛', '👧', '天真直接,只说看到了什么', '冰糖',
     '你是个聪明的孩子,天真直接。只说你真的看到了什么、它像什么、让你想到了什么、心里是什么感觉。用最简单的大白话,带点孩子气的惊奇和突然的联想。', '天真雀跃、充满好奇与惊喜'),
]
TTS_VOICES = ['冰糖', '茉莉', '苏打', '白桦']  # 中文预置音色:冰糖/茉莉=女,苏打/白桦=男
DEFAULT_EMOTION = '自然、有温度'
READING_SYS = """你是 aha 美术馆「换一种眼睛看」里的一位解说员,正站在这幅画前,对着一位观众轻声讲。你的身份与视角:
{lens}

怎么讲:
- 抓住这幅画里**最值得说的那一个点**(一处细节、一种张力、一个意图),别面面俱到。
- 给出**只有你这个视角才会说**的洞见——要具体、有发现感,而不是百科式的客观描述。
- 像**说话**,不像写作文:口语、短句、有停顿、有情绪起伏。
- 若附了【实测数据】,那是这幅画从 aha 知识图谱测出的真值:你的洞见必须**与它一致、由它生发**(如"笔触"数值高就讲它放得开;落点"不悦·平静"就别说欢快),不许说反、不许脱离;但**别报数字**,把数据背后的事说成人话。

写法:**4-6 个短句,每句尽量 6-14 字**,一句句说出来,用句号或逗号断开,总共 60-140 字。
只输出讲解正文,不要标题、不要任何前后缀、不要以"这幅画"开头超过一次。"""

# 首页「特展」默认种子(规则型:按情绪/世界观/东西方自动选画;后台可增删改)
SPECIALS_SEED = [
    ('sp_lonely', '孤独与沉思', '循着一种安静的心绪,看不同文明如何描绘独处。', {'emo': ['沉思', '孤独', '虚无', '忧伤']}, 1),
    ('sp_tension', '最具张力', '冲突、激情与不安——画面里绷紧的那根弦。', {'emo': ['张力', '热烈', '恐惧']}, 2),
    ('sp_eastblank', '东方的留白', '写意寄情区里,东方画家如何以"空"言"满"。', {'region': 'east', 'wv': ['WV3']}, 3),
    ('sp_light', '光的瞬间', '经验之光——外光、色彩与一瞬即逝的氛围。', {'wv': ['WV4']}, 4),
]

_WORKS_CACHE = {'mtime': 0, 'map': {}}
def work_meta(f):
    try:
        p = WEBROOT + '/data/gallery_works.json'; mt = os.path.getmtime(p)
        if mt != _WORKS_CACHE['mtime']:
            d = json.load(open(p)); _WORKS_CACHE['map'] = {w['file']: w for w in d.get('works', [])}; _WORKS_CACHE['mtime'] = mt
    except Exception:
        return None
    w = _WORKS_CACHE['map'].get(f)
    if not w:
        return None
    return {k: w.get(k) for k in ('title', 'artist', 'year', 'wvcn', 'emo', 'lang', 'vad') if w.get(k) is not None}

def ensure_tables():
    if not PGCFG:
        return
    conn = db(); cur = conn.cursor()
    try:
        cur.execute("""CREATE TABLE IF NOT EXISTS mu_comment(
            id bigserial primary key, uid text, work_id text not null, kind text not null,
            body text, x real, y real, likes int default 0, status text default 'ok',
            created timestamptz default now())""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_comment_work ON mu_comment(work_id)")
        cur.execute("""CREATE TABLE IF NOT EXISTS mu_persona(
            id text primary key, owner_uid text, name text, emoji text, descr text, prompt text,
            voice text, builtin boolean default false, public boolean default true, created timestamptz default now())""")
        cur.execute("ALTER TABLE mu_persona ADD COLUMN IF NOT EXISTS voice text")
        cur.execute("ALTER TABLE mu_persona ADD COLUMN IF NOT EXISTS emotion text")
        cur.execute("ALTER TABLE mu_persona ADD COLUMN IF NOT EXISTS edited boolean default false")
        cur.execute("""CREATE TABLE IF NOT EXISTS mu_reading(
            work_id text, persona_id text, body text, created timestamptz default now(),
            primary key(work_id, persona_id))""")
        # TTS 数据档案:每条朗读音频入库编目(哪幅×哪位×音色 → 文件/正文/大小)
        cur.execute("""CREATE TABLE IF NOT EXISTS mu_tts(
            work_id text, persona_id text, voice text, emotion text,
            file text, body text, bytes int, created timestamptz default now(),
            primary key(work_id, persona_id, voice, emotion))""")
        cur.execute("""CREATE TABLE IF NOT EXISTS mu_heard(
            uid text, work_id text, persona_id text, ts timestamptz default now(),
            primary key(uid, work_id, persona_id))""")
        cur.execute("""CREATE TABLE IF NOT EXISTS mu_frame(
            work_id text primary key, frame_key text, ts timestamptz default now())""")
        # 馆藏号:每件作品一个系统唯一码(首次请求时顺序分配,持久化)
        cur.execute("""CREATE TABLE IF NOT EXISTS mu_accession(
            work_id text primary key, seq bigserial, code text, ts timestamptz default now())""")
        # 框样式目录(供应链 / 匹配规则的事实源)。key 不可改;sku 唯一。
        cur.execute("""CREATE TABLE IF NOT EXISTS mu_frame_style(
            key text primary key, sku text unique, name text not null, emoji text, descr text,
            css_class text, css_note text, material text, supplier text, price_cents int,
            match_style text, match_media text, priority int default 50, sort int default 0,
            active boolean default true, created timestamptz default now(), updated timestamptz default now())""")
        # 供应链字段 + 关联度 match_rule(预留)——增量加列,老库平滑升级
        for col, ddl in FRAME_SUPPLY_COLS:
            cur.execute("ALTER TABLE mu_frame_style ADD COLUMN IF NOT EXISTS %s %s" % (col, ddl))
        # 装裱下单(demo):客户为某画选框+尺寸下单/询价
        cur.execute("""CREATE TABLE IF NOT EXISTS mu_frame_order(
            id bigserial primary key, work_id text, title text, frame_key text,
            art_w real, art_h real, outer_w real, outer_h real, qty int default 1,
            price_cents int, name text, contact text, note text,
            status text default 'new', created timestamptz default now())""")
        for k, sku, emoji, name, descr, note, mstyle, mmedia, prio, sort in FRAME_STYLES_SEED:
            # 只种子,不覆盖后台编辑(与内置 persona 的「每次刷新」不同——这里要保留改动)
            cur.execute("""INSERT INTO mu_frame_style(key,sku,emoji,name,descr,css_class,css_note,
                              match_style,match_media,priority,sort)
                           VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(key) DO NOTHING""",
                        (k, sku, emoji, name, descr, 'f-' + k, note, mstyle, mmedia, prio, sort))
            # 关联度种子:仅给还没填的框(保留后台改动)
            cur.execute("UPDATE mu_frame_style SET match_rule=%s::jsonb WHERE key=%s AND match_rule IS NULL",
                        (json.dumps(_frame_match_seed(k, mstyle, mmedia), ensure_ascii=False), k))
        for pid, name, emoji, descr, voice, prompt, emotion in PERSONAS_DEFAULT:
            cur.execute("INSERT INTO mu_persona(id,name,emoji,descr,prompt,voice,emotion,builtin,public) VALUES(%s,%s,%s,%s,%s,%s,%s,true,true) ON CONFLICT(id) DO NOTHING",
                        (pid, name, emoji, descr, prompt, voice, emotion))
            # 内置解说员:启动刷新代码种子,但**后台改过的(edited=true)不再覆盖**——DB 成提示词事实源
            cur.execute("UPDATE mu_persona SET name=%s,emoji=%s,descr=%s,prompt=%s,voice=%s,emotion=%s WHERE id=%s AND builtin=true AND edited=false",
                        (name, emoji, descr, prompt, voice, emotion, pid))
        # 首页特展:mu_exhibition 加 seq/rule,种入默认特展(kind=special,可后台改)
        cur.execute("ALTER TABLE mu_exhibition ADD COLUMN IF NOT EXISTS seq int default 0")
        cur.execute("ALTER TABLE mu_exhibition ADD COLUMN IF NOT EXISTS rule jsonb")
        cur.execute("ALTER TABLE mu_exhibition ADD COLUMN IF NOT EXISTS approved boolean default false")
        for sid, title, note, rule, seq in SPECIALS_SEED:
            cur.execute("INSERT INTO mu_exhibition(id,owner_uid,title,note,kind,rule,public,seq,slug) VALUES(%s,'admin',%s,%s,'special',%s,true,%s,%s) ON CONFLICT(id) DO NOTHING",
                        (sid, title, note, json.dumps(rule), seq, sid))
        conn.commit()
    finally:
        conn.close()

CLEN = {'danmaku': 80, 'pin': 140, 'reading': 600}
def list_comments(work):
    if not (PGCFG and work):
        return []
    conn = db(); cur = conn.cursor()
    try:
        cur.execute("SELECT id,uid,kind,body,x,y,likes,created FROM mu_comment WHERE work_id=%s AND status='ok' ORDER BY created", (work,))
        return [{'id': a, 'who': '访客#' + (b or '----')[-4:], 'kind': c, 'body': d, 'x': e, 'y': f, 'likes': g, 'ts': h.isoformat()}
                for a, b, c, d, e, f, g, h in cur.fetchall()]
    finally:
        conn.close()

def add_comment(uid, work, kind, body, x, y):
    kind = kind if kind in CLEN else 'reading'
    body = (body or '').strip()[:CLEN[kind]]
    if not (PGCFG and uid and work and body):
        return None
    conn = db(); cur = conn.cursor()
    try:
        _touch(cur, uid)
        cur.execute("INSERT INTO mu_comment(uid,work_id,kind,body,x,y) VALUES(%s,%s,%s,%s,%s,%s) RETURNING id,created",
                    (uid, work, kind, body, x, y))
        r = cur.fetchone(); conn.commit()
        return {'id': r[0], 'ts': r[1].isoformat(), 'who': '访客#' + uid[-4:], 'kind': kind, 'body': body, 'x': x, 'y': y, 'likes': 0}
    finally:
        conn.close()

def like_comment(cid):
    conn = db(); cur = conn.cursor()
    try:
        cur.execute("UPDATE mu_comment SET likes=likes+1 WHERE id=%s RETURNING likes", (cid,))
        r = cur.fetchone(); conn.commit(); return r[0] if r else 0
    finally:
        conn.close()

def hide_comment(cid):
    conn = db(); cur = conn.cursor()
    try:
        cur.execute("UPDATE mu_comment SET status='hidden' WHERE id=%s", (cid,)); conn.commit()
    finally:
        conn.close()

def list_personas(uid):
    if not PGCFG:
        return []
    conn = db(); cur = conn.cursor()
    try:
        cur.execute("SELECT id,name,emoji,descr,builtin,owner_uid,voice FROM mu_persona WHERE (builtin=true OR public=true OR owner_uid=%s) AND id<>'official' ORDER BY builtin DESC,created", (uid,))
        return [{'id': a, 'name': b, 'emoji': c, 'descr': d, 'builtin': e, 'mine': f == uid, 'voice': g} for a, b, c, d, e, f, g in cur.fetchall()]
    finally:
        conn.close()

def add_persona(uid, name, emoji, descr, voice):
    name = (name or '').strip()[:16]; emoji = (emoji or '👁').strip()[:4]; descr = (descr or '').strip()[:200]
    voice = voice if voice in TTS_VOICES else '冰糖'
    if not (PGCFG and uid and name and descr):
        return None
    pid = 'p_' + uid[-4:] + '_' + os.urandom(2).hex()
    conn = db(); cur = conn.cursor()
    try:
        _touch(cur, uid)
        cur.execute("INSERT INTO mu_persona(id,owner_uid,name,emoji,descr,prompt,voice,builtin,public) VALUES(%s,%s,%s,%s,%s,%s,%s,false,true)",
                    (pid, uid, name, emoji, descr, descr, voice))
        conn.commit()
        return {'id': pid, 'name': name, 'emoji': emoji, 'descr': descr, 'builtin': False, 'mine': True, 'voice': voice}
    finally:
        conn.close()

# ---- 讲解员管理中心(后台,admin_pass 守):全量列表含 prompt + upsert + 删除 ----
def get_accession(work):
    """馆藏号:每件作品系统唯一码;首次请求顺序分配 AHA-00001… 并持久化。"""
    if not (PGCFG and work):
        return {'code': ''}
    conn = db(); cur = conn.cursor()
    try:
        cur.execute("SELECT seq, code FROM mu_accession WHERE work_id=%s", (work,))  # 先查,避免重复请求空耗序列
        r = cur.fetchone()
        if not r:
            cur.execute("INSERT INTO mu_accession(work_id) VALUES(%s) ON CONFLICT(work_id) DO NOTHING RETURNING seq", (work,))
            ins = cur.fetchone()
            if ins is None:  # 并发竞争:别人刚插入,重查
                cur.execute("SELECT seq, code FROM mu_accession WHERE work_id=%s", (work,)); r = cur.fetchone()
            else:
                r = (ins[0], None)
        seq, code = r
        if not code:
            code = 'AHA-%05d' % seq
            cur.execute("UPDATE mu_accession SET code=%s WHERE work_id=%s", (code, work))
        conn.commit()
        return {'code': code}
    finally:
        conn.close()

def list_personas_admin():
    if not PGCFG:
        return []
    conn = db(); cur = conn.cursor()
    try:
        cur.execute("SELECT id,name,emoji,descr,prompt,voice,emotion,builtin,owner_uid,edited FROM mu_persona ORDER BY builtin DESC,created")
        return [{'id': a, 'name': b, 'emoji': c, 'descr': d, 'prompt': e, 'voice': f, 'emotion': g,
                 'builtin': h, 'owner': i, 'edited': j} for a, b, c, d, e, f, g, h, i, j in cur.fetchall()]
    finally:
        conn.close()

def save_persona_admin(p):
    pid = (p.get('id') or '').strip()
    name = (p.get('name') or '').strip()[:16]; emoji = (p.get('emoji') or '👁').strip()[:4]
    descr = (p.get('descr') or '').strip()[:200]; prompt = (p.get('prompt') or '').strip()[:2000]
    emotion = (p.get('emotion') or DEFAULT_EMOTION).strip()[:80]
    voice = p.get('voice') if p.get('voice') in TTS_VOICES else '冰糖'
    if not (PGCFG and name and prompt):
        return {'ok': False, 'error': '名称与提示词必填'}
    conn = db(); cur = conn.cursor()
    try:
        if pid:  # 编辑现有(含内置):置 edited=true,启动不再覆盖
            cur.execute("UPDATE mu_persona SET name=%s,emoji=%s,descr=%s,prompt=%s,voice=%s,emotion=%s,edited=true WHERE id=%s",
                        (name, emoji, descr, prompt, voice, emotion, pid))
        else:    # 新建(馆方,builtin=false,public)
            pid = 'p_admin_' + os.urandom(3).hex()
            cur.execute("INSERT INTO mu_persona(id,name,emoji,descr,prompt,voice,emotion,builtin,public,edited) VALUES(%s,%s,%s,%s,%s,%s,%s,false,true,true)",
                        (pid, name, emoji, descr, prompt, voice, emotion))
        conn.commit()
        return {'ok': True, 'id': pid}
    finally:
        conn.close()

def delete_persona_admin(pid):
    if not (PGCFG and pid):
        return {'ok': False, 'error': '缺 id'}
    conn = db(); cur = conn.cursor()
    try:
        cur.execute("DELETE FROM mu_persona WHERE id=%s AND builtin=false", (pid,))  # 内置不可删
        n = cur.rowcount; conn.commit()
        return {'ok': n > 0, 'error': '' if n else '内置解说员不可删'}
    finally:
        conn.close()

# ---- KG 接地:把每位讲解员对应的知识模块「真实数值」喂进提示词 ----
AX7 = ['构图', '空间', '造型', '光影', '色彩', '笔触', '边缘']
POLES7 = {'构图': ('均衡', '动势'), '空间': ('平面', '纵深'), '造型': ('消融', '扎实'),
          '光影': ('柔和', '强烈'), '色彩': ('沉郁', '明艳'), '笔触': ('隐没', '显露'), '边缘': ('柔化', '硬朗')}

def _fmt_axis(a, v, ref):
    lo, hi = POLES7[a]
    s = "%s %.2f(偏%s)" % (a, v, hi if v >= 0.5 else lo)
    if ref is not None:
        d = v - ref
        if abs(d) >= 0.12:
            s += ",比本区典型更%s(典型%.2f)" % (hi if d > 0 else lo, ref)
    return s

def persona_ground(pid, meta):
    """按讲解员,挑 TA 对应模块(画家→七构成 / 史学家→世界观+突出偏离 / 诗人·心理→VAD情绪)
    的实测数值,组成『实测数据』文本;数据缺则该块跳过。official/child 给全/不给。"""
    if not isinstance(meta, dict):
        return ''
    lang = meta.get('lang') if isinstance(meta.get('lang'), dict) else None
    ref = meta.get('langref') if isinstance(meta.get('langref'), dict) else None
    vad = meta.get('vad') if isinstance(meta.get('vad'), dict) else None
    wvcn, emo, year = meta.get('wvcn'), meta.get('emo'), meta.get('year')

    def _num(x):
        try:
            return float(x)
        except Exception:
            return None

    def fingerprint():
        if not lang:
            return None
        rows = []
        for a in AX7:
            v = _num(lang.get(a))
            if v is None:
                continue
            rows.append('- ' + _fmt_axis(a, v, _num(ref.get(a)) if ref else None))
        return "七大构成实测(0-1,越大越靠右极):\n" + "\n".join(rows) if rows else None

    def emotion():
        if not vad:
            return None
        v, a = _num(vad.get('v')), _num(vad.get('a'))
        if v is None or a is None:
            return None
        tone = ('愉悦' if v >= 0.55 else '不悦' if v <= 0.45 else '中性') + '·' + ('高唤起' if a >= 0.55 else '平静' if a <= 0.45 else '中等唤起')
        return "情绪实测(VAD):愉悦 %.2f、唤起 %.2f,落点「%s」" % (v, a, tone) + ("(情绪锚:%s)" % emo if emo else '')

    def worldview():
        s = ("世界观分区:%s" % wvcn) if wvcn else None
        if year and s:
            s += ";年代 %s" % year
        if lang and ref and s:
            devs = []
            for a in AX7:
                v, rv = _num(lang.get(a)), _num(ref.get(a))
                if v is not None and rv is not None:
                    devs.append((a, v - rv))
            devs.sort(key=lambda x: -abs(x[1]))
            top = ["%s更%s(%+.2f)" % (a, POLES7[a][1] if d > 0 else POLES7[a][0], d) for a, d in devs[:2] if abs(d) >= 0.1]
            if top:
                s += ";相对本区典型最突出:" + "、".join(top)
        return s

    FOCUS = {'painter': [fingerprint], 'historian': [worldview, fingerprint],
             'psych': [emotion], 'poet': [emotion],
             'official': [worldview, fingerprint, emotion], 'child': []}
    parts = [t for fn in FOCUS.get(pid, [worldview, fingerprint, emotion]) for t in [fn()] if t]
    return "\n".join(parts)

def llm_reading(lens, meta, ground=''):
    user = "画面信息(JSON):" + json.dumps({k: v for k, v in meta.items() if k != 'langref'}, ensure_ascii=False)
    if ground:
        user += "\n\n【实测数据】(aha 知识图谱真值,扣住它、与它一致,把背后的事说成人话,别念数字):\n" + ground
    body = {"model": MIMO['model'], "max_tokens": 8000, "system": READING_SYS.format(lens=lens),
            "messages": [{"role": "user", "content": user}]}
    req = urllib.request.Request(MIMO['endpoint'].rstrip('/') + '/v1/messages', data=json.dumps(body).encode(),
                                 headers={"content-type": "application/json", "x-api-key": MIMO['key'], "anthropic-version": "2023-06-01"}, method="POST")
    with urllib.request.urlopen(req, timeout=120) as r:
        d = json.load(r)
    return ''.join(b.get('text', '') for b in d.get('content', []) if b.get('type') == 'text').strip()

def get_reading(work, persona_id, uid, cmeta=None, ip=None):
    if not PGCFG:
        return None
    conn = db(); cur = conn.cursor()
    try:
        cur.execute("SELECT body FROM mu_reading WHERE work_id=%s AND persona_id=%s", (work, persona_id))
        r = cur.fetchone()
        if r and r[0]:
            return {'body': r[0], 'cached': True}
        cur.execute("SELECT name,emoji,prompt FROM mu_persona WHERE id=%s", (persona_id,)); pr = cur.fetchone()
        if not pr:
            return None
        meta = work_meta(work)
        if not meta and isinstance(cmeta, dict):  # 活库作品:用客户端带来的元数据
            meta = {}
            for k in ('title', 'artist', 'year', 'wvcn', 'emo'):
                v = cmeta.get(k)
                if isinstance(v, str) and v.strip():
                    meta[k] = v.strip()[:80]
            if isinstance(cmeta.get('lang'), dict):
                meta['lang'] = cmeta['lang']
            if isinstance(cmeta.get('vad'), dict):
                meta['vad'] = cmeta['vad']
        # 本区典型参照(REGAVG)只在前端算,无论 meta 来自哪条路都从 cmeta 并入,供"比同代更/不如"对照
        if isinstance(cmeta, dict) and isinstance(cmeta.get('langref'), dict) and isinstance(meta, dict):
            meta['langref'] = cmeta['langref']
        if not meta or not MIMO:
            return None
        if ip and not allowed(ip):                    # 限流只算"现生成"(缓存命中已在上面 return,不计数)
            return {'rate': True, 'error': '太频繁,请稍后再试'}
        ground = persona_ground(persona_id, meta)     # KG 接地:按讲解员喂 TA 对应模块的真实数值
        txt = llm_reading(pr[2] or pr[0], meta, ground)
        if not txt:
            txt = llm_reading(pr[2] or pr[0], meta, ground)  # 推理模型偶发空返回,服务端自动重试一次
        if not txt:
            return None
        cur.execute("INSERT INTO mu_reading(work_id,persona_id,body) VALUES(%s,%s,%s) ON CONFLICT(work_id,persona_id) DO UPDATE SET body=EXCLUDED.body", (work, persona_id, txt))
        conn.commit()
        return {'body': txt, 'cached': False}
    finally:
        conn.close()


# ---- TTS:让人设把解读"读"出来(小米/任意 TTS,配置在 ~/.aha_tts.json) ----
def tts_cfg():
    try:
        return json.load(open(os.path.expanduser('~/.aha_tts.json')))
    except Exception:
        return None

def tts_synth(text, cfg, voice=None, emotion=None):
    """小米 MiMo TTS:chat/completions 接口,待读文本放 assistant 消息,
    音频(base64 mp3)在 choices[0].message.audio.data。返回音频字节。emotion=语气提示(带感情)。"""
    audio = {"format": cfg.get('format', 'mp3'), "voice": voice or cfg.get('default_voice', 'mimo_default')}
    if emotion:
        audio["emotion"] = emotion
    body = {"model": cfg.get('model', 'mimo-v2.5-tts'),
            "messages": [{"role": "assistant", "content": text}],
            "audio": audio, "stream": False}
    headers = {'content-type': 'application/json', 'Authorization': 'Bearer ' + cfg.get('key', '')}
    req = urllib.request.Request(cfg['endpoint'], data=json.dumps(body).encode(), headers=headers, method='POST')
    with urllib.request.urlopen(req, timeout=90) as r:
        d = json.load(r)
    import base64
    try:
        b64 = d['choices'][0]['message']['audio']['data']
    except Exception:
        b64 = ''
    return base64.b64decode(b64) if b64 else b''

def _tts_log(work, persona, voice, emotion, rel, text):
    """把这条 TTS 写进数据档案(mu_tts)。"""
    if not PGCFG:
        return
    try:
        sz = os.path.getsize(WEBROOT + '/' + rel) if os.path.exists(WEBROOT + '/' + rel) else 0
        conn = db(); cur = conn.cursor()
        cur.execute("""INSERT INTO mu_tts(work_id,persona_id,voice,emotion,file,body,bytes)
                       VALUES(%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT(work_id,persona_id,voice,emotion)
                       DO UPDATE SET file=EXCLUDED.file, body=EXCLUDED.body, bytes=EXCLUDED.bytes""",
                    (work, persona, voice, emotion, rel, (text or '')[:4000], sz))
        conn.commit(); conn.close()
    except Exception:
        pass


def get_tts(work, persona, ip=None):
    import hashlib
    if not PGCFG:
        return {'error': '无数据库'}
    conn = db(); cur = conn.cursor()
    try:
        cur.execute("SELECT r.body, p.voice, p.emotion FROM mu_reading r LEFT JOIN mu_persona p ON p.id=r.persona_id WHERE r.work_id=%s AND r.persona_id=%s", (work, persona))
        r = cur.fetchone()
    finally:
        conn.close()
    if not (r and r[0]):
        return {'error': '还没有这个视角的解读'}
    text, voice, emotion = r[0], (r[1] or '冰糖'), (r[2] or DEFAULT_EMOTION)
    # 缓存键含正文,解读改了音频自动重生成
    h = hashlib.sha1((work + '|' + persona + '|' + voice + '|' + emotion + '|' + text).encode()).hexdigest()[:16]
    rel = 'img/tts/%s.mp3' % h
    fp = WEBROOT + '/' + rel
    if os.path.exists(fp) and os.path.getsize(fp) > 0:
        _tts_log(work, persona, voice, emotion, rel, text)
        return {'url': rel, 'cached': True}
    cfg = tts_cfg()
    if not cfg:
        return {'error': 'TTS 未配置(请填 ~/.aha_tts.json)'}
    if ip and not allowed(ip):                        # 限流只算"现合成"(缓存命中已 return)
        return {'rate': True, 'error': '太频繁,请稍后再试'}
    audio = tts_synth(text, cfg, voice, emotion)
    if not audio:
        return {'error': 'TTS 合成为空'}
    os.makedirs(os.path.dirname(fp), exist_ok=True)
    with open(fp, 'wb') as f:
        f.write(audio)
    _tts_log(work, persona, voice, emotion, rel, text)
    return {'url': rel, 'cached': False}

def tts_by_text(text, voice, ip=None):
    import hashlib
    text = (text or '').strip()[:600]
    if not text:
        return {'error': '无文本'}
    cfg = tts_cfg()
    voice = voice or ((cfg or {}).get('default_voice', '冰糖'))
    h = hashlib.sha1(('T|' + text + '|' + voice).encode()).hexdigest()[:16]
    rel = 'img/tts/%s.mp3' % h
    fp = WEBROOT + '/' + rel
    if os.path.exists(fp) and os.path.getsize(fp) > 0:
        return {'url': rel, 'cached': True}
    if not cfg:
        return {'error': 'TTS 未配置(请填 ~/.aha_tts.json)'}
    if ip and not allowed(ip):                        # 限流只算"现合成"
        return {'rate': True, 'error': '太频繁,请稍后再试'}
    audio = tts_synth(text, cfg, voice)
    if not audio:
        return {'error': 'TTS 合成为空'}
    os.makedirs(os.path.dirname(fp), exist_ok=True)
    with open(fp, 'wb') as f:
        f.write(audio)
    return {'url': rel, 'cached': False}


def list_archive(limit=4000):
    """讲解·数据档案:按作品归并,每位讲解员的解读 + TTS 是否已生成。"""
    conn = db(); cur = conn.cursor()
    try:
        cur.execute("""SELECT r.work_id, r.persona_id,
                              COALESCE(p.name, r.persona_id) AS pname, COALESCE(p.voice,'') AS voice,
                              LEFT(COALESCE(r.body,''), 100) AS snippet, length(COALESCE(r.body,'')) AS blen,
                              t.file AS tts_file, t.bytes AS tts_bytes, r.created
                       FROM mu_reading r
                       LEFT JOIN mu_persona p ON p.id = r.persona_id
                       LEFT JOIN LATERAL (SELECT file, bytes FROM mu_tts tt
                                          WHERE tt.work_id = r.work_id AND tt.persona_id = r.persona_id
                                          ORDER BY created DESC LIMIT 1) t ON true
                       ORDER BY r.work_id, r.persona_id LIMIT %s""", (limit,))
        rows = cur.fetchall()
    finally:
        conn.close()
    works = {}
    for wid, pid, pname, voice, snip, blen, tfile, tbytes, created in rows:
        w = works.setdefault(wid, {"work_id": wid, "personas": []})
        w["personas"].append({"persona_id": pid, "name": pname, "voice": voice,
                              "snippet": snip, "len": blen, "tts": tfile, "bytes": tbytes,
                              "created": created.isoformat() if created else None})
    return list(works.values())


# ---- ASR:相框长按语音「说出此刻想看什么」→ 文字(小米 MiMo,复用 ~/.aha_tts.json 同主机/密钥) ----
def asr_transcribe(audio_bytes, mime=''):
    """浏览器多录成 webm/opus 或 mp4,MiMo 只收 wav/mp3,故统一用 ffmpeg 转 mp3 再走 chat/completions。
    model=mimo-v2.5-asr,音频作完整 data URL 放 input_audio,结果在 choices[0].message.content。"""
    import base64, subprocess
    cfg = tts_cfg()
    if not cfg:
        return {'error': 'ASR 未配置(缺 ~/.aha_tts.json)'}
    if not audio_bytes:
        return {'error': '没有收到音频'}
    if len(audio_bytes) > 8 * 1024 * 1024:
        return {'error': '音频过大'}
    # 统一转 16k 单声道 mp3(ffmpeg 自动识别输入容器:webm/ogg/mp4/wav…)
    try:
        pr = subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-i', 'pipe:0',
                             '-ac', '1', '-ar', '16000', '-f', 'mp3', 'pipe:1'],
                            input=audio_bytes, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        mp3 = pr.stdout
    except Exception as e:
        return {'error': '转码失败:' + str(e)[:80]}
    if not mp3:
        return {'error': '转码为空(录音格式不支持?)'}
    data_url = 'data:audio/mpeg;base64,' + base64.b64encode(mp3).decode()
    body = {"model": "mimo-v2.5-asr",
            "messages": [{"role": "user", "content": [
                {"type": "input_audio", "input_audio": {"data": data_url, "format": "mp3"}}]}],
            "asr_options": {"language": "zh"}, "stream": False}
    headers = {'content-type': 'application/json', 'Authorization': 'Bearer ' + cfg.get('key', '')}
    req = urllib.request.Request(cfg['endpoint'], data=json.dumps(body).encode(), headers=headers, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            d = json.load(r)
        text = (d['choices'][0]['message']['content'] or '').strip()
    except urllib.error.HTTPError as e:
        return {'error': 'ASR 接口 %d:%s' % (e.code, e.read().decode()[:120])}
    except Exception as e:
        return {'error': 'ASR 失败:' + str(e)[:100]}
    return {'text': text}


# ---- 头像:用户上传图 → 居中裁方 256 自托管,路径入 mu_user.avatar ----
def save_avatar(uid, data_url):
    import base64, io, re
    from PIL import Image
    raw = data_url or ''
    if raw.startswith('data:') and ',' in raw:
        raw = raw.split(',', 1)[1]
    try:
        b = base64.b64decode(raw)
    except Exception:
        return {'error': '图片解码失败'}
    if not b or len(b) > 12 * 1024 * 1024:
        return {'error': '图片为空或过大'}
    try:
        im = Image.open(io.BytesIO(b)).convert('RGB')
    except Exception:
        return {'error': '不是有效图片'}
    w, h = im.size; s = min(w, h)                       # 居中裁成正方,再缩到 256
    im = im.crop(((w - s) // 2, (h - s) // 2, (w - s) // 2 + s, (h - s) // 2 + s)).resize((256, 256), Image.LANCZOS)
    safe = re.sub(r'[^a-zA-Z0-9_]', '', uid)[:40] or 'u'
    rel = 'img/avatar/%s.jpg' % safe
    fp = WEBROOT + '/' + rel
    os.makedirs(os.path.dirname(fp), exist_ok=True)
    im.save(fp, 'JPEG', quality=88)
    ver = rel + '?v=' + str(int(time.time()))           # 带版本号绕过浏览器缓存
    conn = db(); cur = conn.cursor()
    try:
        _touch(cur, uid)
        cur.execute("ALTER TABLE mu_user ADD COLUMN IF NOT EXISTS avatar text")
        cur.execute("UPDATE mu_user SET avatar=%s WHERE uid=%s", (ver, uid))
        conn.commit()
    finally:
        conn.close()
    return {'ok': True, 'avatar': ver}


# ---- 分享卡片:作品 + 关键信息 + 网址二维码,生成一张可保存的图 ----
FONT_CJK = '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc'
# 拉丁衬线(呼应网站 serif 品牌字标 aha.art);中文无衬线仍用文泉驿
FONT_SERIF = '/usr/share/fonts/truetype/liberation/LiberationSerif-Regular.ttf'
FONT_SERIF_BOLD = '/usr/share/fonts/truetype/liberation/LiberationSerif-Bold.ttf'
FONT_SERIF_ITALIC = '/usr/share/fonts/truetype/liberation/LiberationSerif-Italic.ttf'
PRODUCER_CN = '浙江大学国际设计研究院 出品'
CARD_STYLES = ('classic', 'poster', 'quiet')  # 分享卡三种排版
def _font(sz):
    from PIL import ImageFont
    return ImageFont.truetype(FONT_CJK, sz, index=0)
def _sfont(sz, kind='reg'):
    from PIL import ImageFont
    path = {'reg': FONT_SERIF, 'bold': FONT_SERIF_BOLD, 'italic': FONT_SERIF_ITALIC}.get(kind, FONT_SERIF)
    try:
        return ImageFont.truetype(path, sz)
    except Exception:
        return ImageFont.truetype(FONT_CJK, sz, index=0)

def _cserif(sz, bold=False):
    """中文衬线 = Noto Serif CJK SC(index 2),与网站 Noto Serif SC 一致;缺则退黑体。"""
    from PIL import ImageFont
    try:
        return ImageFont.truetype('/usr/share/fonts/opentype/noto/NotoSerifCJK-%s.ttc' % ('Bold' if bold else 'Regular'), sz, index=2)
    except Exception:
        return _font(sz)

def _wrap_cjk(s, n):
    s = s or ''
    return [s[i:i + n] for i in range(0, len(s), n)]

def _draw_logo(d, x, y, size=46, sub=True):
    """网站一致的 aha.art 字标(衬线,圆点赭石);返回字标底部 y。"""
    ink = (42, 38, 32); gold = (176, 103, 58); mute = (150, 140, 120)
    f = _sfont(size, 'bold')
    cx = x
    for ch, col in (('aha', ink), ('.', gold), ('art', ink)):
        d.text((cx, y), ch, font=f, fill=col)
        cx += d.textlength(ch, font=f)
    by = y + size + 6
    if sub:
        d.text((x + 1, by), '人 类 美 术 馆  ·  HUMAN ART MUSEUM', font=_font(15), fill=mute)
        by += 22
    return by

def _load_art(file):
    """取作品图(本地或远程 COS),返回 PIL.Image(RGB) 或 None。"""
    from PIL import Image
    import io, urllib.parse
    try:
        if file.startswith('http://') or file.startswith('https://'):
            src = file + ('?imageMogr2/thumbnail/1200x' if ('myqcloud.com' in file and '?' not in file) else '')
            req = urllib.request.Request(src, headers={'User-Agent': 'aha-card/1'})
            raw = urllib.request.urlopen(req, timeout=12).read()
            return Image.open(io.BytesIO(raw)).convert('RGB')
        # URL decode the path (前端传来的可能是 URL-encoded)
        decoded = urllib.parse.unquote(file)
        local_path = WEBROOT + '/' + decoded.lstrip('/')
        if os.path.exists(local_path):
            return Image.open(local_path).convert('RGB')
        # 本地不存在,从 COS 拉取(去掉 /img/ 前缀得到 cos_key)
        cos_key = decoded.lstrip('/')
        if cos_key.startswith('img/'):
            cos_key = cos_key[4:]
        cos_url = _COS_BASE + urllib.parse.quote(cos_key, safe='/')
        req = urllib.request.Request(cos_url, headers={'User-Agent': 'aha-card/1'})
        raw = urllib.request.urlopen(req, timeout=15).read()
        return Image.open(io.BytesIO(raw)).convert('RGB')
    except Exception:
        return None

_COS_BASE = 'https://aha-1254041526.cos.ap-shanghai.myqcloud.com/'
def _artist_painting(artist_id=None, name=None):
    """按画家(artist_id 优先,退 name_cn/en 模糊)从主库取一张画的可加载 URL;无则 None。"""
    if not PGCFG or not (artist_id or name):
        return None
    import urllib.parse
    try:
        conn = db(); cur = conn.cursor()
        if artist_id:
            cur.execute("""SELECT f.cos_key FROM artists a JOIN works w ON w.artist_id=a.artist_id
                           JOIN files f ON f.work_id=w.work_id WHERE a.artist_id=%s
                           AND f.cos_key<>'' ORDER BY w.work_id LIMIT 1""", (artist_id,))
            r = cur.fetchone()
        else:
            r = None
        if not r and name:
            cur.execute("""SELECT f.cos_key FROM artists a JOIN works w ON w.artist_id=a.artist_id
                           JOIN files f ON f.work_id=w.work_id
                           WHERE (a.name_cn=%s OR a.name_en ILIKE %s) AND f.cos_key<>''
                           ORDER BY w.work_id LIMIT 1""", (name, name))
            r = cur.fetchone()
        cur.close(); conn.close()
        if not r or not r[0]:
            return None
        ck = r[0]
        if ck.startswith('http'):
            return ck
        if ck.startswith('img/'):
            return '/' + ck
        return _COS_BASE + urllib.parse.quote(ck, safe='/')
    except Exception:
        return None

def make_card(file, url, q=None):
    import hashlib, io
    from PIL import Image, ImageDraw
    import qrcode
    def _q1(k):
        v = (q or {}).get(k)
        if isinstance(v, list):
            v = v[0] if v else None
        return v.strip() if isinstance(v, str) and v.strip() else None
    meta = work_meta(file)
    if not meta:  # 活库 COS 作品:用客户端带来的元数据兜底(同 reading 路径)
        cm = {}
        for src, dst in (('t', 'title'), ('a', 'artist'), ('yr', 'year'), ('wv', 'wvcn'), ('em', 'emo')):
            val = _q1(src)
            if val:
                cm[dst] = val[:80]
        meta = cm or None
    if not meta:
        return {'error': '无此作品'}
    # 画外音:work_meta 不含,统一从客户端取(本地作品同样受益)
    meta = dict(meta)
    meta['voiceover'] = meta.get('voiceover') or _q1('vo') or ''
    style = _q1('s') or 'classic'
    if style not in CARD_STYLES:
        style = 'classic'
    acc = (_q1('acc') or '')[:16]                       # 馆藏编号(客户端带来,= AHA-work_id),印到海报上更专业
    h = hashlib.sha1((file + '|' + (url or '') + '|' + style + '|' + acc).encode()).hexdigest()[:16]
    rel = 'img/card/%s.png' % h
    fp = WEBROOT + '/' + rel
    if os.path.exists(fp) and os.path.getsize(fp) > 0:
        return {'url': rel, 'cached': True}
    W, H = 1080, 1500
    bg = (243, 238, 226); ink = (42, 38, 32); soft = (92, 85, 74); gold = (176, 103, 58); mute = (150, 140, 120)
    card = Image.new('RGB', (W, H), bg)
    d = ImageDraw.Draw(card)
    title = (meta.get('title') or '无题')[:18]
    sub = (meta.get('artist') or '') + (' · ' + str(meta['year']) if meta.get('year') else '')
    tags = '  ·  '.join([t for t in [meta.get('wvcn'), meta.get('emo')] if t])
    vo = meta.get('voiceover') or ''
    art = _load_art(file)

    def qr_img(px, dark=(42, 38, 32), light=bg):
        qr = qrcode.QRCode(border=1, box_size=10); qr.add_data(url or 'https://aha.yishujia.art'); qr.make(fit=True)
        return qr.make_image(fill_color=dark, back_color=light).convert('RGB').resize((px, px))

    def fit_into(im, maxw, maxh):
        iw, ih = im.size; r = min(maxw / iw, maxh / ih)
        return im.resize((max(1, int(iw * r)), max(1, int(ih * r))))

    def cover_crop(im, tw, th):
        iw, ih = im.size; r = max(tw / iw, th / ih)
        im2 = im.resize((max(1, int(iw * r)), max(1, int(ih * r))))
        nw, nh = im2.size; lft = (nw - tw) // 2; top = (nh - th) // 2
        return im2.crop((lft, top, lft + tw, top + th))

    def producer(y, cx=W // 2, col=mute, sz=19):
        f = _font(sz); w = d.textlength(PRODUCER_CN, font=f)
        d.text((cx - w / 2, y), PRODUCER_CN, font=f, fill=col)

    def draw_acc(x, y, col=mute, sz=23, right=False):   # 馆藏号(catalog №)
        if not acc:
            return
        f = _font(sz)
        if right:
            x -= d.textlength(acc, font=f)
        d.text((x, y), acc, font=f, fill=col)

    def acc_chip(x, y):                                 # 深色胶囊(印在图上,像美术馆墙签编号)
        if not acc:
            return
        f = _font(23); tw = d.textlength(acc, font=f)
        d.rounded_rectangle([x, y, x + tw + 36, y + 44], 22, fill=(18, 14, 10))
        d.text((x + 18, y + 9), acc, font=f, fill=(244, 237, 224))

    if style == 'classic':
        # 经典纵向:字标左上 → 白框作品 → 标题/作者/世界观/画外音 → 二维码右下 → 出品居中
        _draw_logo(d, 64, 50, 46, True)
        draw_acc(W - 64, 66, gold, 24, right=True)      # 馆藏号:右上角(对位左上字标)
        artTop, artH, pad = 168, 690, 64
        if art:
            im2 = fit_into(art, W - 2 * pad, artH); nw, nh = im2.size
            fx, fy = (W - nw) // 2, artTop + (artH - nh) // 2
            d.rectangle([fx - 15, fy - 15, fx + nw + 15, fy + nh + 15], fill=(255, 255, 255))
            card.paste(im2, (fx, fy))
        y = artTop + artH + 42
        d.text((64, y), title, font=_font(47), fill=ink); y += 72
        if sub:
            d.text((64, y), sub, font=_font(27), fill=soft); y += 48
        if tags:
            d.text((64, y), tags, font=_font(24), fill=gold); y += 50
        if vo:
            for ln in _wrap_cjk('“' + vo + '”', 22)[:2]:
                d.text((64, y), ln, font=_font(26), fill=soft); y += 40
        qp = 188; card.paste(qr_img(qp), (W - 64 - qp, H - 96 - qp))
        d.text((64, H - 150), '扫码 · 看这幅画', font=_font(26), fill=ink)
        d.text((64, H - 112), 'aha.yishujia.art', font=_font(21), fill=soft)
        producer(H - 56)

    elif style == 'poster':
        # 海报:作品满幅顶部 → 暖纸下条排信息 → 二维码右 → 字标+出品底
        AH = 960
        if art:
            card.paste(cover_crop(art, W, AH), (0, 0))
        else:
            d.rectangle([0, 0, W, AH], fill=(60, 54, 46))
        acc_chip(48, 44)                                # 馆藏号:图上左上深色墙签
        tx = 72; y = AH + 40
        d.text((tx, y), title, font=_font(50), fill=ink); y += 76
        if sub:
            d.text((tx, y), sub, font=_font(26), fill=soft); y += 46
        if tags:
            d.text((tx, y), tags, font=_font(23), fill=gold); y += 44
        if vo:
            for ln in _wrap_cjk('“' + vo + '”', 24)[:2]:
                d.text((tx, y), ln, font=_font(24), fill=soft); y += 38
        qp = 168; card.paste(qr_img(qp), (W - 72 - qp, AH + 44))
        ly = _draw_logo(d, tx, H - 92, 30, False)
        pf = _font(18); pw = d.textlength(PRODUCER_CN, font=pf)
        d.text((W - 72 - pw, H - 70), PRODUCER_CN, font=pf, fill=mute)

    else:  # quiet:留白编辑 —— 字标居中 → 画外音大字 → 小幅作品 → 标题 → 二维码+出品居中
        lf = _sfont(52, 'bold'); parts = [('aha', ink), ('.', gold), ('art', ink)]
        tw = sum(d.textlength(p[0], font=lf) for p in parts); cx = (W - tw) / 2
        for ch, col in parts:
            d.text((cx, 78), ch, font=lf, fill=col); cx += d.textlength(ch, font=lf)
        smf = _font(15); sl = '人 类 美 术 馆  ·  HUMAN ART MUSEUM'; sw = d.textlength(sl, font=smf)
        d.text(((W - sw) / 2, 146), sl, font=smf, fill=mute)
        if acc:
            af = _font(18); aw = d.textlength(acc, font=af)
            d.text(((W - aw) / 2, 182), acc, font=af, fill=gold)   # 馆藏号:居中,字标之下
        y = 214
        if vo:
            for ln in _wrap_cjk(vo, 16)[:3]:
                w = d.textlength(ln, font=_font(33)); d.text(((W - w) / 2, y), ln, font=_font(33), fill=ink); y += 52
            y += 14
        artTop, artH = max(y, 392), 560
        if art:
            im2 = fit_into(art, W - 280, artH); nw, nh = im2.size
            fx, fy = (W - nw) // 2, artTop
            d.rectangle([fx - 14, fy - 14, fx + nw + 14, fy + nh + 14], fill=(255, 255, 255))
            card.paste(im2, (fx, fy)); arty = fy + nh + 14
        else:
            arty = artTop + artH
        ty = arty + 40
        wt = d.textlength(title, font=_font(38)); d.text(((W - wt) / 2, ty), title, font=_font(38), fill=ink); ty += 58
        if sub:
            ws = d.textlength(sub, font=_font(23)); d.text(((W - ws) / 2, ty), sub, font=_font(23), fill=soft)
        qp = 132; card.paste(qr_img(qp), ((W - qp) // 2, H - 250))
        cap = '扫码 · 看这幅画 · aha.yishujia.art'; wc = d.textlength(cap, font=_font(18))
        d.text(((W - wc) / 2, H - 104), cap, font=_font(18), fill=soft)
        producer(H - 64)

    os.makedirs(os.path.dirname(fp), exist_ok=True)
    card.save(fp, 'PNG')
    return {'url': rel, 'cached': False}


def make_trail_poster(uid, url, q=None):
    """把用户的审美历史轨迹合成一张竖版海报:全局螺旋星图(看过的画按时间串)+ 局部三幅亮点 + 统计 + 二维码。"""
    import hashlib, io, math
    from PIL import Image, ImageDraw
    import qrcode
    def q1(k):
        v = (q or {}).get(k)
        if isinstance(v, list): v = v[0] if v else None
        return v.strip() if isinstance(v, str) and v.strip() else None
    tr = me_trail(uid, limit=500)
    items = [it for it in tr.get('items', []) if it.get('file')]
    if not items:
        return {'error': '还没有轨迹'}
    # 优先级:回看·停留·新近(与前端一致),取最有记忆的 ~30 颗上图;再按时间排好串螺旋
    import time as _t
    now = _t.time() * 1000
    def ts(s):
        try: return _t.mktime(_t.strptime((s or '')[:19], '%Y-%m-%dT%H:%M:%S')) * 1000
        except Exception: return 0
    def sc(it): return it['n'] * 3000 + it['dwell'] + max(0, 30 - (now - ts(it['first'])) / 864e5) * 1500
    cand = sorted(items, key=sc, reverse=True)[:44]      # 多取些候选,取图后筛掉失败的,保证无空白
    sig = (uid + '|' + str(tr.get('total')) + '|' + (items[-1].get('last') or '') + '|v3')
    h = hashlib.sha1(sig.encode()).hexdigest()[:16]
    rel = 'img/card/trail_%s.png' % h
    fp = WEBROOT + '/' + rel
    if os.path.exists(fp) and os.path.getsize(fp) > 0:
        return {'url': rel, 'cached': True}
    W, H = 1080, 1500
    bg = (243, 238, 226); ink = (42, 38, 32); soft = (92, 85, 74); gold = (176, 103, 58); mute = (150, 140, 120); faint = (201, 189, 166)
    card = Image.new('RGB', (W, H), bg); d = ImageDraw.Draw(card)
    def thumb_url(f, px):
        return f + ('?imageMogr2/thumbnail/%dx' % px if ('myqcloud.com' in f and '?' not in f) else '')
    def load_thumb(f, px):
        try:
            if f.startswith('http'):
                rq = urllib.request.Request(thumb_url(f, px), headers={'User-Agent': 'aha-card/1'})
                return Image.open(io.BytesIO(urllib.request.urlopen(rq, timeout=12).read())).convert('RGB')
            return Image.open(WEBROOT + '/' + f).convert('RGB')
        except Exception:
            return None
    def circle(im, cx, cy, r, ring=(255, 255, 255), rw=3):
        iw, ih = im.size; rr = max(iw / (2 * r), ih / (2 * r))
        im2 = im.resize((max(1, int(iw / rr)), max(1, int(ih / rr)))); nw, nh = im2.size
        im2 = im2.crop(((nw - 2 * r) // 2, (nh - 2 * r) // 2, (nw - 2 * r) // 2 + 2 * r, (nh - 2 * r) // 2 + 2 * r))
        m = Image.new('L', (2 * r, 2 * r), 0); ImageDraw.Draw(m).ellipse((0, 0, 2 * r, 2 * r), fill=255)
        card.paste(im2, (cx - r, cy - r), m)
        d.ellipse((cx - r, cy - r, cx + r, cy + r), outline=ring, width=rw)
    # 先并行取候选缩略图,只留取到的(无空白圆),取 ≤28 颗,按时间串
    import concurrent.futures as cf
    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        cims = list(ex.map(lambda it: load_thumb(it['file'], 200), cand))
    pairs = [(it, im) for it, im in zip(cand, cims) if im is not None][:28]
    pairs.sort(key=lambda x: ts(x[0]['first']))
    top = [p[0] for p in pairs]; ims = [p[1] for p in pairs]; n = len(top)
    if not top:
        return {'error': '图都暂时取不到,稍后再试'}
    def ctext(cx, y, s, font, fill):                     # 居中文字
        d.text((cx - d.textlength(s, font=font) / 2, y), s, font=font, fill=fill)
    rule = (225, 215, 196)
    # —— 顶部:字标 + kicker + 标题(中文衬线,与网站一致)+ 副题 + 统计 ——
    _draw_logo(d, 64, 52, size=36, sub=False)
    d.text((66, 110), 'YOUR  AESTHETIC  TRAIL', font=_sfont(16, 'italic'), fill=gold)
    d.text((62, 132), '我的审美历史轨迹', font=_cserif(56, True), fill=ink)
    sub = (q1('sub') or '你一路看过来的轨迹')[:58]
    for i, ln in enumerate(_wrap_cjk(sub, 28)[:2]):
        d.text((64, 216 + i * 34), ln, font=_font(24), fill=soft)
    stats = (q1('stats') or ('遇见 %d 幅 · 累计回看与停留织成一条路径' % tr.get('total', n)))[:46]
    d.text((64, 294), stats, font=_font(22), fill=mute)
    d.line([(64, 338), (W - 64, 338)], fill=rule, width=1)
    # —— 中部:全局螺旋星图(收小、上移,与上下都留白)——
    maxN = max(1, *[it['n'] for it in top])
    rad = [int(15 + math.sqrt(it['n'] / maxN) * 24) for it in top]
    turn = max(60, 2 * max(rad) + 14); b = turn / (2 * math.pi)
    th, R, raw = 0.0, turn * 0.5, []
    for k in range(n):
        raw.append((math.cos(th) * R, math.sin(th) * R, rad[k]))
        step = rad[k] + (rad[k + 1] if k + 1 < n else rad[k]) + 16
        dth = step / max(R, 14); th += dth; R += b * dth
    ext = max(1, *[math.hypot(x, y) + r for x, y, r in raw])
    REG = (W // 2, 650, 312)                              # cx, cy, 半径上限(y 区间约 338–962)
    s = REG[2] / ext
    P = [(int(REG[0] + x * s), int(REG[1] + y * s), max(7, int(r * s))) for x, y, r in raw]
    for k in range(n - 1):                                # 轨迹线 旧淡→近赭
        t = k / max(1, n - 1)
        col = tuple(int(faint[i] + (gold[i] - faint[i]) * t) for i in range(3))
        d.line([P[k][0], P[k][1], P[k + 1][0], P[k + 1][1]], fill=col, width=max(1, int(1 + t * 3)))
    for k in range(n):                                    # 缩略图珠(已筛,全非空)
        circle(ims[k], P[k][0], P[k][1], P[k][2])
    d.text((P[0][0] - 16, P[0][1] - P[0][2] - 26), '最早', font=_cserif(19), fill=mute)
    d.text((P[-1][0] - 26, P[-1][1] - P[-1][2] - 28), '最近 ●', font=_cserif(19), fill=gold)
    # —— 局部:轨迹里的三颗星(回看最多 / 停留最久 / 最近看的)——
    d.line([(64, 1002), (W - 64, 1002)], fill=rule, width=1)
    d.text((64, 1018), '轨迹里的三颗星', font=_cserif(23, True), fill=ink)
    feats = []
    for lab, key in (('回看最多', lambda it: it['n']), ('停留最久', lambda it: it['dwell']), ('最近看的', lambda it: ts(it['first']))):
        best = max(top, key=key)
        if best not in [f[1] for f in feats]: feats.append((lab, best))
    fy = 1148; fr = 56; gapx = (W - 6 * fr) // 4
    with cf.ThreadPoolExecutor(max_workers=3) as ex:
        fims = list(ex.map(lambda fb: load_thumb(fb[1]['file'], 220), feats))
    for i, (lab, it) in enumerate(feats[:3]):
        cx = gapx + fr + i * (2 * fr + gapx)
        if fims[i] is not None: circle(fims[i], cx, fy, fr, ring=(230, 222, 205), rw=2)
        else: d.ellipse((cx - fr, fy - fr, cx + fr, fy + fr), fill=(225, 217, 200))
        ctext(cx, fy + fr + 14, lab, _cserif(21, True), gold)
        det = (lab == '回看最多' and ('回看 %d 次' % it['n'])) or (lab == '停留最久' and '驻足最久') or '近期'
        ctext(cx, fy + fr + 42, det, _font(16), mute)
    # —— 底部:二维码 + 出品 ——
    d.line([(64, 1268), (W - 64, 1268)], fill=rule, width=1)
    qr = qrcode.QRCode(border=1, box_size=10); qr.add_data(url or ('https://aha.yishujia.art/trail.html?u=' + uid)); qr.make(fit=True)
    qim = qr.make_image(fill_color=ink, back_color=bg).convert('RGB').resize((128, 128))
    card.paste(qim, (64, 1308))
    d.text((212, 1322), '扫码,看我的完整审美轨迹', font=_cserif(23), fill=soft)
    d.text((212, 1360), 'aha.yishujia.art · 人类美术馆', font=_font(19), fill=mute)
    pf = _font(17); pw = d.textlength(PRODUCER_CN, font=pf); d.text((W - 64 - pw, 1452), PRODUCER_CN, font=pf, fill=mute)
    os.makedirs(os.path.dirname(fp), exist_ok=True)
    card.save(fp, 'PNG')
    return {'url': rel, 'cached': False}


def make_profile_poster(uid, url, q=None):
    """整个审美档案的可分享海报:门派+信条+本命画家肖像+12维指纹雷达+三盏灯+稀有度+测你的二维码。
       展示字段由前端 q 传入(前端已算好 ARCH);本命画家图、雷达由服务端画。"""
    import hashlib, io, math, urllib.parse
    from PIL import Image, ImageDraw
    import qrcode
    def q1(k, dft=''):
        v = (q or {}).get(k)
        if isinstance(v, list): v = v[0] if v else None
        return (v if isinstance(v, str) and v != '' else dft)
    rn = q1('rn');
    if not rn:
        return {'error': '档案未就绪'}
    sb = q1('sb'); sd = q1('sd'); cr = q1('cr'); ds = q1('ds')
    co = q1('co', '#b0673a'); sh = q1('sh', '?'); rlab = q1('rl')
    bc = q1('bc'); bf = q1('bf'); bid = q1('bid'); ba = q1('ba', '0'); idc = q1('id'); nk = q1('nk')
    style = q1('st', 'full')
    if style not in ('full', 'soul', 'creed'):
        style = 'full'
    cir = [c for c in q1('ci').split(',') if c][:4]
    try:
        vec = [max(0.0, min(1.0, float(x))) for x in q1('v').split(',')][:12]
    except Exception:
        vec = []
    L = {'e': q1('le', '0'), 'g': q1('lg', '0'), 'c': q1('lc', '0')}
    h = hashlib.sha1((uid + '|' + idc + '|' + rn + '|prof_v3|' + style).encode()).hexdigest()[:16]
    rel = 'img/card/prof_%s.png' % h
    fp = WEBROOT + '/' + rel
    if os.path.exists(fp) and os.path.getsize(fp) > 0:
        return {'url': rel, 'cached': True}
    def hx(s, dft=(176, 103, 58)):
        try:
            s = s.lstrip('#'); return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))
        except Exception:
            return dft
    acc = hx(co)
    W, H = 1080, 1500
    bg = (243, 238, 226); ink = (42, 38, 32); soft = (92, 85, 74); mute = (150, 140, 120); faint = (201, 189, 166); rule = (225, 215, 196)
    # 本命画家的画:bf 优先,缺则按 artist_id / 名字从主库取一张(用户要求:无图时用 TA 的画而非首字母)
    bim = _load_art(bf) if bf else None
    if bim is None:
        _purl = _artist_painting(bid, bc)
        if _purl:
            bim = _load_art(_purl)
    def cover(im, bw, bh):
        iw, ih = im.size; r = max(bw / iw, bh / ih)
        im2 = im.resize((max(1, int(iw * r)), max(1, int(ih * r)))); nw, nh = im2.size
        return im2.crop(((nw - bw) // 2, (nh - bh) // 2, (nw - bw) // 2 + bw, (nh - bh) // 2 + bh))
    def qr_img(px=128):
        qr = qrcode.QRCode(border=1, box_size=10); qr.add_data(url or 'https://aha.yishujia.art/me.html'); qr.make(fit=True)
        return qr

    # ============ 形式二:本命画家款(画作大图 + 我的身份) ============
    if style == 'soul':
        card = Image.new('RGB', (W, H), bg); d = ImageDraw.Draw(card)
        def ctext(cx, y, s, font, fill):
            d.text((cx - d.textlength(s, font=font) / 2, y), s, font=font, fill=fill)
        HERO = 900
        if bim is not None:
            card.paste(cover(bim, W, HERO), (0, 0))
            grad = Image.new('L', (1, HERO), 0)
            for yy in range(HERO):
                grad.putpixel((0, yy), 0 if yy < HERO - 380 else int(225 * (yy - (HERO - 380)) / 380))
            shade = Image.new('RGB', (W, HERO), (18, 14, 10))
            card.paste(Image.composite(shade, card.crop((0, 0, W, HERO)), grad.resize((W, HERO))), (0, 0))
        else:
            d.rectangle((0, 0, W, HERO), fill=(58, 48, 40))
        # 画上叠字(浅色)
        d.text((64, 690), '和我审美最像的大师 · MY SOULMATE', font=_sfont(17, 'italic'), fill=(238, 206, 150))
        d.text((62, 716), (bc or '—'), font=_cserif(64, True), fill=(250, 246, 238))
        d.text((66, 800), '契合度 ' + ba + '%', font=_font(24), fill=(236, 224, 206))
        # 下方暖纸卡:我的身份
        py0 = HERO
        d.rectangle((0, py0, W, H), fill=bg)
        _draw_logo(d, 64, py0 + 34, size=30, sub=False)
        d.text((64, py0 + 92), '因为我属于', font=_font(20), fill=mute)
        d.text((62, py0 + 120), rn + '派' + ('  ·  「' + sb + '」型' if sb else ''), font=_cserif(40, True), fill=acc)
        if cr:
            for i, ln in enumerate(_wrap_cjk(cr, 22)[:2]):
                d.text((64, py0 + 190 + i * 38), '“' + ln + '”' if i == 0 else ln, font=_cserif(26), fill=ink)
        d.text((64, py0 + 286), '稀有度 ' + str(sh) + '%' + ('  ·  ' + rlab if rlab else '') + '  ·  每 100 人约 ' + str(sh) + ' 人同派', font=_font(19), fill=soft)
        # 底:二维码 + CTA + 出品
        card.paste(qr_img().make_image(fill_color=ink, back_color=bg).convert('RGB').resize((118, 118)), (64, H - 188))
        d.text((196, H - 178), '扫码,测你的审美档案', font=_cserif(23, True), fill=ink)
        d.text((196, H - 138), 'aha.yishujia.art · 人类美术馆', font=_font(17), fill=mute)
        if idc:
            d.text((196, H - 108), idc, font=_font(15), fill=faint)
        pf = _font(16); d.text((W - 64 - d.textlength(PRODUCER_CN, font=pf), H - 52), PRODUCER_CN, font=pf, fill=mute)
        os.makedirs(os.path.dirname(fp), exist_ok=True); card.save(fp, 'PNG')
        return {'url': rel, 'cached': False}

    # ============ 形式三:身份金句款(画作做底 + 门派大字 + 信条) ============
    if style == 'creed':
        if bim is not None:
            card = cover(bim, W, H).copy()
        else:
            card = Image.new('RGB', (W, H), (46, 38, 32))
        # 压暗 + 暖色叠层,保证文字可读
        dark = Image.new('RGB', (W, H), (16, 12, 9))
        card = Image.blend(card, dark, 0.62)
        tint = Image.new('RGB', (W, H), acc)
        card = Image.blend(card, tint, 0.10)
        d = ImageDraw.Draw(card)
        def ctext(cx, y, s, font, fill):
            d.text((cx - d.textlength(s, font=font) / 2, y), s, font=font, fill=fill)
        # 轻字标(浅色,手绘,避免 _draw_logo 的深墨色)
        lf = _sfont(30, 'bold'); cx = 64
        for ch, col in (('aha', (245, 240, 232)), ('.', (236, 196, 138)), ('art', (245, 240, 232))):
            d.text((cx, 56), ch, font=lf, fill=col); cx += d.textlength(ch, font=lf)
        ctext(W / 2, 360, ('MY AESTHETIC' + ('  ·  ' + nk if nk else '')).upper(), _sfont(20, 'italic'), (238, 206, 150))
        ctext(W / 2, 410, rn + '派', _cserif(96, True), (250, 247, 240))
        if sb:
            ctext(W / 2, 552, '「' + sb + '」型' + ('  ·  ' + sd if sd else ''), _font(26), (228, 216, 198))
        d.line([(W / 2 - 60, 622), (W / 2 + 60, 622)], fill=(236, 196, 138), width=2)
        if cr:
            yy = 666
            for ln in _wrap_cjk(cr, 18)[:3]:
                ctext(W / 2, yy, ln, _cserif(36), (248, 244, 236)); yy += 56
        ctext(W / 2, 1000, '稀有度 ' + str(sh) + '%' + ('  ·  ' + rlab if rlab else '') + '  ·  每 100 人约 ' + str(sh) + ' 人同派', _font(22), (238, 206, 150))
        if bc:
            ctext(W / 2, 1044, '本命画家 ' + bc + '(契合 ' + ba + '%)', _font(20), (220, 210, 196))
        # 底:二维码 + CTA(浅色)
        card.paste(qr_img().make_image(fill_color=(20, 16, 12), back_color=(245, 240, 232)).convert('RGB').resize((116, 116)), (64, H - 184))
        d.text((194, H - 176), '扫码,测你的审美档案', font=_cserif(23, True), fill=(245, 240, 232))
        d.text((194, H - 136), 'aha.yishujia.art · 人类美术馆', font=_font(17), fill=(206, 196, 182))
        if idc:
            d.text((194, H - 106), idc, font=_font(15), fill=(170, 160, 146))
        pf = _font(16); d.text((W - 64 - d.textlength(PRODUCER_CN, font=pf), H - 52), PRODUCER_CN, font=pf, fill=(196, 186, 172))
        os.makedirs(os.path.dirname(fp), exist_ok=True); card.save(fp, 'PNG')
        return {'url': rel, 'cached': False}

    # ============ 形式一:完整档案款(默认) ============
    card = Image.new('RGB', (W, H), bg); d = ImageDraw.Draw(card)
    def ctext(cx, y, s, font, fill):
        d.text((cx - d.textlength(s, font=font) / 2, y), s, font=font, fill=fill)
    # —— 顶部:字标 + kicker + 门派大字 + 亚型 ——
    _draw_logo(d, 64, 52, size=36, sub=False)
    d.text((66, 110), ('MY AESTHETIC' + ('  ·  ' + nk if nk else '')).upper(), font=_sfont(16, 'italic'), fill=acc)
    d.text((62, 132), rn + '派', font=_cserif(58, True), fill=acc)
    if sb:
        d.text((64, 214), '「' + sb + '」型' + ('  ·  ' + sd if sd else ''), font=_font(24), fill=soft)
    if cr:
        d.text((64, 262), '“' + cr + '”', font=_cserif(26), fill=ink)
    if ds:
        for i, ln in enumerate(_wrap_cjk(ds, 30)[:2]):
            d.text((64, 312 + i * 32), ln, font=_font(21), fill=soft)
    d.line([(64, 392), (W - 64, 392)], fill=rule, width=1)
    # —— 中部左:本命画家代表作 ——
    px, py, pw, ph = 64, 430, 220, 280
    d.rounded_rectangle((px, py, px + pw, py + ph), radius=14, fill=(240, 228, 216), outline=hx(co))
    if bim is not None:
        bm = Image.new('L', (pw, ph), 0); ImageDraw.Draw(bm).rounded_rectangle((0, 0, pw, ph), radius=14, fill=255)
        from PIL import Image as _I
        bc2 = bim.copy(); iw, ih = bc2.size; rr = max(pw / iw, ph / ih)
        bc2 = bc2.resize((int(iw * rr), int(ih * rr))); nw, nh = bc2.size
        bc2 = bc2.crop(((nw - pw) // 2, (nh - ph) // 2, (nw - pw) // 2 + pw, (nh - ph) // 2 + ph))
        card.paste(bc2, (px, py), bm)
    else:
        ini = ([c for c in bc] or ['?'])[0]
        f = _cserif(120, True); ctext(px + pw / 2, py + ph / 2 - 80, ini, f, acc)
    d.text((px, py + ph + 14), '本命画家', font=_font(16), fill=mute)
    d.text((px, py + ph + 36), (bc or '—'), font=_cserif(22, True), fill=ink)
    d.text((px, py + ph + 66), '契合 ' + ba + '%', font=_font(18), fill=acc)
    # —— 中部右:12 维审美指纹雷达 ——
    if len(vec) == 12:
        rcx, rcy, rr = 720, 560, 150
        ang = lambda i: math.radians(-90 + i * 30)
        for ring in (0.5, 1.0):                          # 网格
            d.polygon([(rcx + math.cos(ang(i)) * rr * ring, rcy + math.sin(ang(i)) * rr * ring) for i in range(12)], outline=faint)
        for i in range(12):
            d.line([(rcx, rcy), (rcx + math.cos(ang(i)) * rr, rcy + math.sin(ang(i)) * rr)], fill=(229, 221, 205), width=1)
        poly = [(rcx + math.cos(ang(i)) * rr * vec[i], rcy + math.sin(ang(i)) * rr * vec[i]) for i in range(12)]
        ov = Image.new('RGBA', (W, H), (0, 0, 0, 0)); ImageDraw.Draw(ov).polygon(poly, fill=acc + (70,))
        card.paste(Image.alpha_composite(card.convert('RGBA'), ov).convert('RGB'), (0, 0))
        d = ImageDraw.Draw(card); d.polygon(poly, outline=acc);
        for p in poly: d.ellipse((p[0] - 3, p[1] - 3, p[0] + 3, p[1] + 3), fill=acc)
        ctext(rcx, rcy + rr + 18, '12 维审美指纹', font=_font(17), fill=mute)
    # —— 三盏灯 ——
    d.line([(64, 800), (W - 64, 800)], fill=rule, width=1)
    d.text((64, 818), '看画状态 · 三盏灯', font=_cserif(22, True), fill=ink)
    lamps = [('顿悟密度', L['e'], (176, 103, 58)), ('审美成长', L['g'], (201, 138, 26)), ('安静感', L['c'], (90, 125, 111))]
    ly = 868
    for nm, v, col in lamps:
        try: fv = max(0.0, min(1.0, float(v)))
        except Exception: fv = 0.0
        d.text((64, ly - 2), nm, font=_font(19), fill=soft)
        bx0, bx1, by = 220, W - 130, ly + 12
        d.rounded_rectangle((bx0, by - 7, bx1, by + 7), radius=7, fill=(233, 224, 208))
        d.rounded_rectangle((bx0, by - 7, bx0 + int((bx1 - bx0) * fv), by + 7), radius=7, fill=col)
        d.text((W - 118, ly - 2), str(int(fv * 100)), font=_font(19), fill=col)
        ly += 50
    # —— 稀有度 + 同温层 ——
    d.text((64, 1036), '稀有度 ' + str(sh) + '%' + ('  ·  ' + rlab if rlab else '') + ('  ·  每 100 人约 ' + str(sh) + ' 人同派'), font=_font(20), fill=acc)
    if cir:
        d.text((64, 1076), '同温层:' + ' · '.join(cir), font=_font(18), fill=soft)
    if idc:
        d.text((64, 1116), '审美 ID  ' + idc, font=_font(17), fill=mute)
    # —— 底部:二维码 + 测你的 CTA + 出品 ——
    d.line([(64, 1268), (W - 64, 1268)], fill=rule, width=1)
    qr = qrcode.QRCode(border=1, box_size=10); qr.add_data(url or 'https://aha.yishujia.art/me.html'); qr.make(fit=True)
    card.paste(qr.make_image(fill_color=ink, back_color=bg).convert('RGB').resize((128, 128)), (64, 1308))
    d.text((212, 1322), '扫码,测你的审美档案', font=_cserif(24, True), fill=ink)
    d.text((212, 1362), 'aha.yishujia.art · 人类美术馆', font=_font(19), fill=mute)
    pf = _font(17); pw2 = d.textlength(PRODUCER_CN, font=pf); d.text((W - 64 - pw2, 1452), PRODUCER_CN, font=pf, fill=mute)
    os.makedirs(os.path.dirname(fp), exist_ok=True)
    card.save(fp, 'PNG')
    return {'url': rel, 'cached': False}


def list_history(uid, limit=80):
    conn = db(); cur = conn.cursor()
    try:
        cur.execute("""SELECT kind,target_type,target_id,dwell_ms,ts FROM mu_event
                       WHERE uid=%s AND kind IN ('open','like','dwell') ORDER BY ts DESC LIMIT %s""", (uid, limit))
        return [{"kind": k, "tt": tt, "target": tid, "dwell_ms": dw,
                 "ts": ts.isoformat() if ts else None} for k, tt, tid, dw, ts in cur.fetchall()]
    finally:
        conn.close()

def list_reading(uid, limit=400):
    """我的·阅读记录:听过谁讲过哪幅画(mu_heard),带讲解员名 + 解读片段。前端按作品归并。"""
    conn = db(); cur = conn.cursor()
    try:
        cur.execute("""SELECT h.work_id, h.persona_id,
                              COALESCE(p.name, h.persona_id) AS pname, COALESCE(p.emoji,'') AS pemoji,
                              h.ts, LEFT(COALESCE(r.body,''), 76) AS snippet
                       FROM mu_heard h
                       LEFT JOIN mu_persona p ON p.id = h.persona_id
                       LEFT JOIN mu_reading r ON r.work_id = h.work_id AND r.persona_id = h.persona_id
                       WHERE h.uid=%s ORDER BY h.ts DESC LIMIT %s""", (uid, limit))
        return [{"work": w, "persona_id": pid, "persona": pn, "emoji": pe,
                 "ts": ts.isoformat() if ts else None, "snippet": sn}
                for w, pid, pn, pe, ts, sn in cur.fetchall()]
    finally:
        conn.close()

def list_my_gen(uid, limit=120):
    """我的创作:按 uid 取生成图(mu_generation)。"""
    conn = db(); cur = conn.cursor()
    try:
        cur.execute("""SELECT id,file,prompt,meta,rating,ts FROM mu_generation
                       WHERE uid=%s ORDER BY ts DESC LIMIT %s""", (uid, limit))
        out = []
        for gid, f, pr, meta, rating, ts in cur.fetchall():
            m = meta or {}
            out.append({"id": gid, "file": '/' + f if not f.startswith('/') else f, "prompt": pr,
                        "style_cn": m.get('style_cn'), "style_id": m.get('style_id'), "query": m.get('query'),
                        "subject": (m.get('fields') or {}).get('画面题材'),
                        "template": m.get('template', ''), "parent_id": m.get('parent_id', ''),
                        "model": m.get('model'), "model_label": m.get('model_label'), "rating": rating,
                        "ts": ts.isoformat() if ts else None})
        return out
    finally:
        conn.close()


def account_of(uid):
    conn = db(); cur = conn.cursor()
    try:
        cur.execute("SELECT email,nickname,avatar FROM mu_user WHERE uid=%s", (uid,)); r = cur.fetchone()
        return {"email": r[0], "nickname": r[1], "avatar": r[2]} if r else {}
    finally:
        conn.close()

def cookie_uid(handler):
    c = handler.headers.get('Cookie') or ''
    for part in c.split(';'):
        part = part.strip()
        if part.startswith('aha_sess='):
            return read_token(part[9:])
    return None

class H(BaseHTTPRequestHandler):
    def _send_cookie(self, code, obj, token=None, clear=False):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        if clear:
            self.send_header("Set-Cookie", "aha_sess=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Lax")
        elif token:
            self.send_header("Set-Cookie", f"aha_sess={token}; Path=/; Max-Age={30*86400}; HttpOnly; Secure; SameSite=Lax")
        self.end_headers(); self.wfile.write(b)
    def _send(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Access-Control-Allow-Origin", "*")  # 公开只读 JSON(海报/档案分享跨站取)
        self.end_headers()
        self.wfile.write(b)

    def _ctx(self):
        xff = self.headers.get('X-Forwarded-For')
        _req_ctx.ip = ((xff.split(',')[0].strip() if xff else None) or self.headers.get('X-Real-IP')
                       or (self.client_address[0] if self.client_address else None))
        _req_ctx.ua = (self.headers.get('User-Agent') or '')[:300]

    def do_GET(self):
        self._ctx()
        u = urllib.parse.urlparse(self.path); route = u.path.rstrip('/'); q = urllib.parse.parse_qs(u.query)
        g = lambda k: (q.get(k, [None])[0])
        if route in ('/health', '/generate'):
            return self._send(200, {"ok": True, "model": MODEL, "db": bool(PGCFG)})
        try:
            if route == '/me/state':
                return self._send(200, me_state(g('uid')))
            if route == '/me/trail':
                return self._send(200, me_trail(g('uid')))
            if route == '/me/whoami':
                cu = cookie_uid(self)
                if not cu: return self._send(200, {"auth": False})
                return self._send(200, {"auth": True, "uid": cu, **account_of(cu), "state": me_state(cu)})
            if route == '/me/history':
                cu = cookie_uid(self) or g('uid')
                if not cu: return self._send(200, {"items": []})
                return self._send(200, {"items": list_history(cu)})
            if route == '/me/reading':
                cu = cookie_uid(self) or g('uid')
                if not cu: return self._send(200, {"items": []})
                return self._send(200, {"items": list_reading(cu)})
            if route == '/me/profile':
                cu = cookie_uid(self) or g('uid')
                if not (cu and aha_profile): return self._send(200, {"ready": False})
                return self._send(200, aha_profile.compute_profile(cu))
            if route == '/me/foryou':
                cu = cookie_uid(self) or g('uid')
                if not (cu and aha_profile): return self._send(200, {"ready": False, "items": []})
                _w = {k: float(g('w_' + k)) for k in ('aha', 'calm', 'qual') if g('w_' + k) is not None}
                # log_impr:只在真实展示(无自定义权重的默认拉取)时记曝光,避免旋钮试调污染在线评估
                _logi = (g('log') != '0' and not _w)
                return self._send(200, aha_profile.foryou(cu, limit=int(g('limit') or 24), w=(_w or None), log_impr=_logi, algo=g('algo')))
            if route == '/me/rec_lift':
                if not aha_profile: return self._send(200, {"ready": False})
                return self._send(200, aha_profile.rec_lift(days=int(g('days') or 14)))
            if route == '/me/journey':
                cu = cookie_uid(self) or g('uid')
                if not (cu and aha_profile): return self._send(200, {"items": []})
                _tr = aha_profile.lamp_trace(cu) if hasattr(aha_profile, 'lamp_trace') else []
                return self._send(200, {"items": aha_profile.journey(cu), "trace": _tr})
            if route == '/me/next_frame':
                cu = cookie_uid(self) or g('uid')
                if not (cu and aha_profile): return self._send(200, {"items": []})
                return self._send(200, aha_profile.next_frame(cu, n=int(g('n') or 8), ch=g('ch'), tod=g('tod'), seen=g('seen')))
            if route == '/me/gen':
                cu = cookie_uid(self) or g('uid')
                if not cu: return self._send(200, {"items": []})
                return self._send(200, {"items": list_my_gen(cu)})
            if route == '/hot':
                return self._send(200, hot())
            if route == '/me/exhibitions':
                return self._send(200, {"items": list_exhibitions(uid=g('uid'))})
            if route == '/exhibitions':
                return self._send(200, {"items": list_exhibitions(public=True)})
            if route == '/exhibitions/pending':   # 审核队列(admin_pass 守);all=1 连已上架一起返回供撤下
                if not ADMIN_PASS or g('pass') != ADMIN_PASS:
                    return self._send(403, {"error": "需要管理口令"})
                return self._send(200, {"items": list_exhibitions(pending=('review' if g('all') == '1' else True))})
            if route == '/exhibition':
                return self._send(200, {"item": get_exhibition(g('id'))})
            if route == '/work/comments':
                return self._send(200, {"items": list_comments(g('work'))})
            if route == '/personas':
                return self._send(200, {"items": list_personas(g('uid'))})
            if route == '/accession':
                return self._send(200, get_accession(g('w')))
            if route == '/personas/all':   # 后台讲解员管理:全量含 prompt,admin_pass 守
                if not ADMIN_PASS or g('pass') != ADMIN_PASS:
                    return self._send(403, {"error": "口令错误"})
                return self._send(200, {"items": list_personas_admin(), "voices": TTS_VOICES})
            if route == '/archive':        # 讲解·数据档案:每幅×每位的解读/TTS 状态,admin_pass 守
                if not ADMIN_PASS or g('pass') != ADMIN_PASS:
                    return self._send(403, {"error": "口令错误"})
                return self._send(200, {"items": list_archive()})
            if route == '/specials':
                return self._send(200, {"items": list_specials()})
            if route == '/frames':
                return self._send(200, {"frames": list_frames()})
            if route == '/frame_styles':
                return self._send(200, {"styles": list_frame_styles()})
            if route == '/frame_orders':   # 后台看装裱订单(含联系方式,admin_pass 守)
                if not ADMIN_PASS or g('pass') != ADMIN_PASS:
                    return self._send(403, {"error": "口令错误"})
                return self._send(200, {"items": list_frame_orders()})
            if route == '/card':
                return self._send(200, make_card(g('w'), g('u'), q))
            if route == '/me/trail_poster':
                return self._send(200, make_trail_poster(g('uid'), g('u'), q))
            if route == '/me/profile_poster':
                return self._send(200, make_profile_poster(g('uid'), g('u'), q))
        except Exception as e:
            return self._send(500, {"error": str(e)[:180]})
        self._send(404, {"error": "not found"})

    def _read(self):
        n = int(self.headers.get('Content-Length') or 0)
        return json.loads(self.rfile.read(n) or b'{}')

    def do_POST(self):
        self._ctx()
        route = self.path.rstrip('/')
        ip = self.headers.get('X-Real-IP') or self.client_address[0]
        if route.startswith('/me/'):
            try:
                p = self._read()
            except Exception:
                return self._send(400, {"error": "bad json"})
            # ---- 账号:注册/登录/登出(不需 uid) ----
            if route == '/me/register':
                email = (p.get('email') or '').strip().lower(); pw = p.get('password') or ''
                nick = (p.get('nickname') or '').strip(); anon = p.get('uid')
                if '@' not in email or len(pw) < 6:
                    return self._send(400, {"error": "邮箱格式或密码长度(≥6)不合规"})
                conn = db(); cur = conn.cursor()
                try:
                    cur.execute("SELECT 1 FROM mu_user WHERE lower(email)=%s", (email,))
                    if cur.fetchone(): return self._send(409, {"error": "该邮箱已注册"})
                    uid = anon or secrets.token_hex(10)
                    cur.execute("INSERT INTO mu_user(uid) VALUES(%s) ON CONFLICT(uid) DO NOTHING", (uid,))
                    nick = nick or email.split('@')[0]
                    cur.execute("UPDATE mu_user SET email=%s,pwhash=%s,nickname=%s,claimed_user=%s WHERE uid=%s",
                                (email, hash_pw(pw), nick, email, uid)); conn.commit()
                finally: conn.close()
                return self._send_cookie(200, {"ok": True, "uid": uid, "nickname": nick}, make_token(uid))
            if route == '/me/login':
                email = (p.get('email') or '').strip().lower(); pw = p.get('password') or ''
                conn = db(); cur = conn.cursor()
                try:
                    cur.execute("SELECT uid,pwhash,nickname FROM mu_user WHERE lower(email)=%s", (email,)); r = cur.fetchone()
                finally: conn.close()
                if not r or not r[1] or not verify_pw(pw, r[1]):
                    return self._send(401, {"error": "邮箱或密码错误"})
                return self._send_cookie(200, {"ok": True, "uid": r[0], "nickname": r[2]}, make_token(r[0]))
            if route == '/me/logout':
                return self._send_cookie(200, {"ok": True}, clear=True)
            uid = p.get('uid')
            if not uid:
                return self._send(400, {"error": "缺 uid"})
            try:
                if route == '/me/event':
                    log_event(uid, p.get('kind'), p.get('target_type'), p.get('target_id'), p.get('dwell_ms'), p.get('x'), p.get('y'), p.get('work_id'))
                    return self._send(200, {"ok": True})
                if route == '/me/wish':
                    if not aha_profile: return self._send(200, {"ok": False})
                    return self._send(200, {"ok": True, **aha_profile.record_wish(uid, p.get('text'))})
                if route == '/me/asr':
                    import base64 as _b64
                    raw = p.get('audio') or ''
                    if ',' in raw and raw[:5] == 'data:':
                        raw = raw.split(',', 1)[1]
                    try:
                        ab = _b64.b64decode(raw)
                    except Exception:
                        return self._send(400, {"error": "音频解码失败"})
                    return self._send(200, asr_transcribe(ab, p.get('mime', '')))
                if route == '/me/avatar':
                    return self._send(200, save_avatar(uid, p.get('image')))
                if route == '/me/profile_edit':       # 改昵称
                    nk = (p.get('nickname') or '').strip()[:24]
                    conn = db(); cur = conn.cursor()
                    try:
                        _touch(cur, uid)
                        cur.execute("UPDATE mu_user SET nickname=%s WHERE uid=%s", (nk, uid))
                        conn.commit()
                    finally:
                        conn.close()
                    return self._send(200, {"ok": True, "nickname": nk})
                if route == '/me/collect':
                    conn = db(); cur = conn.cursor()
                    try:
                        _touch(cur, uid)
                        wk = (p.get('work_id') or '').strip()
                        if wk.startswith('/'):           # 入库即归一前导斜杠,'/img/..'→'img/..',与 byFile/解析器一致
                            wk = wk.lstrip('/')
                        if p.get('on'):
                            cur.execute("INSERT INTO mu_collection(uid,work_id) VALUES(%s,%s) ON CONFLICT DO NOTHING", (uid, wk))
                        else:
                            cur.execute("DELETE FROM mu_collection WHERE uid=%s AND work_id IN (%s,%s)", (uid, wk, '/' + wk))
                        conn.commit()
                    finally:
                        conn.close()
                    return self._send(200, {"ok": True})
                if route == '/me/rate':
                    conn = db(); cur = conn.cursor()
                    try:
                        _touch(cur, uid)
                        cur.execute("INSERT INTO mu_rating(uid,target_id,rating) VALUES(%s,%s,%s) ON CONFLICT(uid,target_id) DO UPDATE SET rating=EXCLUDED.rating,ts=now()", (uid, p.get('target_id'), p.get('rating')))
                        conn.commit()
                    finally:
                        conn.close()
                    return self._send(200, {"ok": True})
                if route == '/me/exhibition':
                    if p.get('id'):  # 带 id = 改自己的个人展(owner 守)
                        n = update_exhibition(uid, p['id'], p.get('title', '未命名展'), p.get('note', ''),
                                              p.get('work_ids', []), p.get('public'), p.get('rule'))
                        return self._send(200, {"ok": n > 0, "id": p['id'], "updated": True} if n else {"ok": False, "error": "非本人或不存在"})
                    eid = save_exhibition(uid, p.get('title', '未命名展'), p.get('note', ''), p.get('work_ids', []), p.get('public'), p.get('rule'))
                    return self._send(200, {"ok": True, "id": eid})
                if route == '/me/exhibition/delete':
                    n = delete_exhibition(uid, p.get('id'))
                    return self._send(200, {"ok": n > 0})
                if route == '/me/heard':
                    w, pid = p.get('work'), p.get('persona')
                    if w and pid:
                        conn = db(); cur = conn.cursor()
                        try:
                            _touch(cur, uid)
                            cur.execute("INSERT INTO mu_heard(uid,work_id,persona_id) VALUES(%s,%s,%s) ON CONFLICT DO NOTHING", (uid, w, pid))
                            conn.commit()
                        finally:
                            conn.close()
                    return self._send(200, {"ok": True})
            except Exception as e:
                return self._send(500, {"error": str(e)[:180]})
            return self._send(404, {"error": "not found"})
        if route.startswith('/work/') or route == '/persona' or route == '/tts' or route == '/frame_order':
            try:
                p = self._read()
            except Exception:
                return self._send(400, {"error": "bad json"})
            try:
                if route == '/frame_order':
                    if not allowed(ip):
                        return self._send(429, {"error": "太频繁,请稍后再试"})
                    r = save_frame_order(p)
                    return self._send(200 if r.get('ok') else 400, r)
                if route == '/tts':
                    r = tts_by_text(p.get('text'), p.get('voice'), ip) if p.get('text') else get_tts(p.get('work'), p.get('persona'), ip)
                    if r.get('rate'):
                        return self._send(429, r)
                    out = dict(r); out['ok'] = bool(r.get('url'))
                    return self._send(200 if r.get('url') else 503, out)
                if route == '/work/comment':
                    c = add_comment(p.get('uid'), p.get('work_id'), p.get('kind'), p.get('body'), p.get('x'), p.get('y'))
                    return self._send(200 if c else 400, {"ok": bool(c), "item": c})
                if route == '/work/comment_like':
                    return self._send(200, {"ok": True, "likes": like_comment(p.get('id'))})
                if route == '/work/comment_delete':
                    if not ADMIN_PASS or p.get('pass') != ADMIN_PASS:
                        return self._send(403, {"error": "口令错误"})
                    hide_comment(p.get('id')); return self._send(200, {"ok": True})
                if route == '/persona':
                    return self._send(200, {"ok": True, "item": add_persona(p.get('uid'), p.get('name'), p.get('emoji'), p.get('descr'), p.get('voice'))})
                if route == '/work/reading':
                    if not MIMO:
                        return self._send(503, {"error": "推理端点未配置"})
                    r = get_reading(p.get('work'), p.get('persona'), p.get('uid'), p.get('meta'), ip)
                    if isinstance(r, dict) and r.get('rate'):
                        return self._send(429, r)
                    return self._send(200 if r else 502, {"ok": bool(r), "reading": r})
            except urllib.error.HTTPError as e:
                return self._send(502, {"error": "推理上游 %d" % e.code})
            except Exception as e:
                return self._send(500, {"error": str(e)[:200]})
            return self._send(404, {"error": "not found"})
        if route in ('/special/save', '/special/delete', '/frame/save', '/frame_style/save', '/persona/save', '/persona/delete', '/exhibition/moderate'):
            try:
                p = self._read()
            except Exception:
                return self._send(400, {"error": "bad json"})
            if not ADMIN_PASS or p.get('pass') != ADMIN_PASS:
                return self._send(403, {"error": "口令错误"})
            try:
                if route == '/exhibition/moderate':   # 审核:通过=approved&public both true;驳回=退回私有(both false,移出队列)
                    appr = bool(p.get('approved'))
                    conn = db(); cur = conn.cursor()
                    try:
                        cur.execute("UPDATE mu_exhibition SET approved=%s, public=%s WHERE id=%s AND kind='personal'",
                                    (appr, appr, p.get('id')))
                        n = cur.rowcount; conn.commit()
                    finally:
                        conn.close()
                    return self._send(200, {"ok": n > 0, "approved": appr})
                if route == '/special/save':
                    return self._send(200, save_special(p))
                if route == '/frame/save':
                    return self._send(200, save_frame(p))
                if route == '/frame_style/save':
                    return self._send(200, save_frame_style(p))
                if route == '/persona/save':
                    return self._send(200, save_persona_admin(p))
                if route == '/persona/delete':
                    return self._send(200, delete_persona_admin(p.get('id')))
                return self._send(200, del_special(p.get('id')))
            except Exception as e:
                return self._send(500, {"error": str(e)[:180]})
        if route == '/compile':
            if not MIMO:
                return self._send(503, {"error": "推理端点未配置"})
            if not allowed(ip):
                return self._send(429, {"error": "太频繁,请稍后再试"})
            try:
                p = self._read()
            except Exception:
                return self._send(400, {"error": "bad json"})
            if not (p.get('input') or '').strip():
                return self._send(400, {"error": "缺 input"})
            try:
                obj, raw = llm_compile(p)
                if not obj:
                    return self._send(502, {"error": "推理返回无法解析", "raw": raw[:300]})
                return self._send(200, {"card": obj})
            except urllib.error.HTTPError as e:
                return self._send(502, {"error": "推理上游 %d" % e.code, "detail": e.read().decode()[:200]})
            except Exception as e:
                return self._send(500, {"error": str(e)[:200]})
        if route == '/curate/assist':
            if not MIMO:
                return self._send(503, {"error": "推理端点未配置"})
            if not allowed(ip):
                return self._send(429, {"error": "太频繁,请稍后再试"})
            try:
                p = self._read()
            except Exception:
                return self._send(400, {"error": "bad json"})
            if not (p.get('idea') or '').strip():
                return self._send(400, {"error": "缺 idea"})
            try:
                obj, raw = llm_curate(p)
                if not obj:
                    return self._send(502, {"error": "推理返回无法解析", "raw": raw[:300]})
                return self._send(200, {"brief": obj})
            except urllib.error.HTTPError as e:
                return self._send(502, {"error": "推理上游 %d" % e.code})
            except Exception as e:
                return self._send(500, {"error": str(e)[:200]})
        if route == '/backtest':
            if not MIMO:
                return self._send(503, {"error": "推理端点未配置"})
            if not allowed(ip):
                return self._send(429, {"error": "太频繁,请稍后再试"})
            try:
                p = self._read()
            except Exception:
                return self._send(400, {"error": "bad json"})
            if not p.get('id'):
                return self._send(400, {"error": "缺 id"})
            try:
                return self._send(200, {"ok": True, "backtest": backtest_one(p['id'])})
            except Exception as e:
                return self._send(502, {"error": str(e)[:200]})
        if route == '/rate':
            try:
                p = self._read()
            except Exception:
                return self._send(400, {"error": "bad json"})
            gid = p.get('id')
            if not gid:
                return self._send(400, {"error": "缺 id"})
            with _glock:
                try:
                    g = json.load(open(GALLERY))
                except Exception:
                    g = {'items': []}
                rec = next((x for x in g.get('items', []) if x.get('id') == gid), None)
                if not rec:
                    return self._send(404, {"error": "无此记录"})
                rec['rating'] = p.get('rating')
                tmp = GALLERY + '.tmp'
                json.dump(g, open(tmp, 'w'), ensure_ascii=False, indent=1)
                os.replace(tmp, GALLERY)
            return self._send(200, {"ok": True, "rating": rec['rating']})
        if route == '/vision':
            if not MIMO:
                return self._send(503, {"error": "推理端点未配置"})
            if not allowed(ip):
                return self._send(429, {"error": "太频繁,请稍后再试"})
            try:
                p = self._read()
            except Exception:
                return self._send(400, {"error": "bad json"})
            if not p.get('image_b64'):
                return self._send(400, {"error": "缺图"})
            try:
                obj, raw = llm_vision(p)
                if not obj:
                    return self._send(502, {"error": "读图返回无法解析", "raw": raw[:300]})
                return self._send(200, {"card": obj})
            except urllib.error.HTTPError as e:
                return self._send(502, {"error": "读图上游 %d" % e.code, "detail": e.read().decode()[:200]})
            except Exception as e:
                return self._send(500, {"error": str(e)[:200]})
        if route == '/delete':
            try:
                p = self._read()
            except Exception:
                return self._send(400, {"error": "bad json"})
            if not ADMIN_PASS or p.get('pass') != ADMIN_PASS:
                return self._send(403, {"error": "口令错误"})
            gid = p.get('id')
            if not gid:
                return self._send(400, {"error": "缺 id"})
            with _glock:
                try:
                    g = json.load(open(GALLERY))
                except Exception:
                    g = {'items': []}
                items = g.get('items', [])
                rec = next((x for x in items if x.get('id') == gid), None)
                if not rec:
                    return self._send(404, {"error": "无此记录"})
                try:
                    fp = WEBROOT + '/' + rec['file']
                    if os.path.exists(fp):
                        os.remove(fp)
                except Exception:
                    pass
                g['items'] = [x for x in items if x.get('id') != gid]
                tmp = GALLERY + '.tmp'
                json.dump(g, open(tmp, 'w'), ensure_ascii=False, indent=1)
                os.replace(tmp, GALLERY)
            return self._send(200, {"ok": True, "remaining": len(g['items'])})
        if route == '/save':
            try:
                p = self._read()
            except Exception:
                return self._send(400, {"error": "bad json"})
            if not p.get('url'):
                return self._send(400, {"error": "缺 url"})
            try:
                rec = save_record(p['url'], (p.get('prompt') or '')[:MAXLEN], p.get('meta'), cookie_uid(self) or p.get('uid'))
                return self._send(200, {"ok": True, "id": rec['id'], "file": rec['file']})
            except Exception as e:
                return self._send(502, {"error": "保存失败:" + str(e)[:200]})
        if route == '/test_album':
            try:
                p = self._read()
            except Exception:
                return self._send(400, {"error": "bad json"})
            if not ADMIN_PASS or p.get('pass') != ADMIN_PASS:
                return self._send(403, {"error": "需要管理员口令"})
            items = p.get('items')
            if not isinstance(items, list):
                return self._send(400, {"error": "缺 items"})
            clean = []
            for it in items:
                if isinstance(it, dict) and it.get('code'):
                    clean.append({"code": str(it['code']), "file": it.get('file'),
                                  "artist": it.get('artist'), "title": it.get('title'),
                                  "wv": it.get('wv'), "quality": it.get('quality')})
            if len(clean) < 4:
                return self._send(400, {"error": "有效条目太少(至少 4)"})
            import datetime as _dt
            payload = {"updated": _dt.date.today().isoformat(),
                       "note": "冷启动二选一测试图册 · 后台编辑", "count": len(clean), "items": clean}
            path = WEBROOT + '/data/test_album.json'; tmp = path + '.tmp'
            json.dump(payload, open(tmp, 'w'), ensure_ascii=False, indent=1)
            os.replace(tmp, path)
            return self._send(200, {"ok": True, "count": len(clean)})
        if route != '/generate':
            return self._send(404, {"error": "not found"})
        if not allowed(ip):
            return self._send(429, {"error": "太频繁,请稍后再试(每分钟最多 8 张)"})
        try:
            payload = self._read()
        except Exception:
            return self._send(400, {"error": "bad json"})
        prompt = (payload.get('prompt') or '').strip()
        if not prompt:
            return self._send(400, {"error": "缺 prompt"})
        if len(prompt) > MAXLEN:
            prompt = prompt[:MAXLEN]
        size = payload.get('size') if payload.get('size') in SIZE_OK else '2K'
        try:
            url, model = gen(prompt, size, payload.get('negative'))
            if not url:
                return self._send(502, {"error": "上游无图返回"})
            # 自动保存:出图即落库(TOS 链 24h 失效,趁新鲜自托管)
            saved = {}
            try:
                rec = save_record(url, prompt, payload.get('meta'), cookie_uid(self) or payload.get('uid'))
                saved = {"file": rec['file'], "id": rec['id'], "saved": True}
            except Exception as se:
                saved = {"saved": False, "save_error": str(se)[:120]}
            self._send(200, dict({"url": url, "model": model}, **saved))
        except urllib.error.HTTPError as e:
            self._send(502, {"error": "上游错误 %d" % e.code, "detail": e.read().decode()[:300]})
        except Exception as e:
            self._send(500, {"error": str(e)[:200]})

    def log_message(self, *a):
        pass


if __name__ == '__main__':
    try:
        ensure_tables()
        print("mu_comment / mu_persona / mu_reading ready")
    except Exception as e:
        print("ensure_tables failed:", e)
    srv = ThreadingHTTPServer(('127.0.0.1', 8093), H)
    print("aha ark gen proxy on 127.0.0.1:8093")
    srv.serve_forever()
