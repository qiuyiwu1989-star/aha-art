/* aha 人工智能美术馆 · 口味大脑(纯前端 localStorage)
   exhibition 写入(看/喜欢),ai-museum 读取(为你精选 / 为你生成)。
   与 aha-mem.js(window.AHA,匿名 uid + 后端行为流)并存:AHA 记后端,AITaste 本地即时算口味。 */
(function () {
  var KEY = 'aha_ai_taste';
  function load() { try { return JSON.parse(localStorage.getItem(KEY)) || {}; } catch (e) { return {}; } }
  function save(o) { try { localStorage.setItem(KEY, JSON.stringify(o)); } catch (e) {} }

  // 母题关键词 → 母题名(用作品名+卡片说明匹配)
  var MOTIFS = [
    ['乌篷|渔港|泊岸|扁舟|小船|船', '舟船水岸'],
    ['拱桥|石桥|桥洞|桥', '小桥流水'],
    ['睡莲|荷叶|荷塘|荷', '荷塘清影'],
    ['古巷|街巷|巷|廊|弄', '古巷光影'],
    ['薄雾|晨雾|烟雨|霭|雾', '烟雨晨雾'],
    ['园林|亭台|亭|锦鲤', '园林深处'],
    ['麦浪|田野|原野|夜云|星', '田野星夜'],
    ['垂柳|柳', '柳岸人家'],
    ['雪后|断桥|雪', '雪后江南'],
    ['白墙|黛瓦|马头墙|粉墙|屋檐|檐', '粉墙黛瓦'],
    ['水乡|水岸|临水|河埠|水面|倒影|波光', '水乡人家']
  ];
  function motifOf(text) {
    text = text || '';
    for (var i = 0; i < MOTIFS.length; i++) { if (new RegExp(MOTIFS[i][0]).test(text)) return MOTIFS[i][1]; }
    return null;
  }
  // 母题 → 一句可生成的立意
  var SUBJ = {
    '舟船水岸': '乌篷船泊在水岸边的黄昏,远处粉墙黛瓦',
    '小桥流水': '小桥流水人家,石桥横跨,垂柳拂水',
    '荷塘清影': '荷塘深处,睡莲含苞,木廊桥隐入水汽',
    '古巷光影': '古巷深处,光影斑驳地洒在白墙青石上',
    '烟雨晨雾': '烟雨水乡的清晨,薄雾笼罩着白墙黛瓦',
    '园林深处': '月下的江南园林,亭台倒映水面,锦鲤游弋',
    '田野星夜': '夜色下起伏的田野与旋动的夜空',
    '柳岸人家': '垂柳拂水的河岸,屋舍临水而立',
    '雪后江南': '雪后的江南水乡,断桥与素墙',
    '粉墙黛瓦': '粉墙黛瓦与马头墙,光线轻抚旧砖',
    '水乡人家': '临水而居的水乡人家,倒影荡漾'
  };

  function bump(o) { // o:{styles:[], hall:'', text:'', weight:1}
    var t = load(); t.style = t.style || {}; t.hall = t.hall || {}; t.motif = t.motif || {};
    var w = o.weight || 1;
    (o.styles || []).forEach(function (s) { if (s) t.style[s] = (t.style[s] || 0) + w; });
    if (o.hall) t.hall[o.hall] = (t.hall[o.hall] || 0) + w;
    var m = motifOf(o.text); if (m) t.motif[m] = (t.motif[m] || 0) + w;
    t.n = (t.n || 0) + w; save(t);
  }
  function like(id, on, o) {
    var t = load(); t.liked = t.liked || {};
    if (on) { t.liked[id] = 1; save(t); bump(Object.assign({ weight: 3 }, o || {})); }
    else { delete t.liked[id]; save(t); }
  }
  function isLiked(id) { return !!(load().liked || {})[id]; }
  function likedIds() { return Object.keys(load().liked || {}); }

  function top(obj, k) { return Object.keys(obj || {}).sort(function (a, b) { return obj[b] - obj[a]; }).slice(0, k); }
  function read() {
    var t = load();
    return { n: t.n || 0, likes: Object.keys(t.liked || {}).length,
      styles: top(t.style, 5), halls: top(t.hall, 4), motifs: top(t.motif, 4), raw: t };
  }
  // 把口味风格映射到 ai-cocreate 的 4 种画法(按口味强弱顺序,取最强能归类的那个)
  function styleBucket(s) {
    s = s || '';
    if (/水墨|写意|文人|留白/.test(s)) return '写意水墨意趣';
    if (/古典|写实|学院/.test(s)) return '古典写实油画';
    if (/表现|野兽|梵高|强烈/.test(s)) return '表现主义';
    if (/印象|点彩|外光/.test(s)) return '印象派油画';
    return null;
  }
  function cocreateStyle(styles) {
    styles = styles || [];
    for (var i = 0; i < styles.length; i++) { var b = styleBucket(styles[i]); if (b) return b; }
    return '印象派油画';
  }
  function brief() {
    var r = read();
    var m = r.motifs[0];
    return { subject: (m && SUBJ[m]) || '烟雨水乡的清晨,薄雾笼罩着白墙黛瓦', motif: m || null, style: cocreateStyle(r.styles) };
  }
  // 给一件作品打"合你口味"分(用于为你精选)
  function score(w, r) {
    r = r || read(); var sc = 0;
    (w.style || []).forEach(function (s) { if (r.styles.indexOf(s) >= 0) sc += 2; });
    if (r.halls.indexOf(w.board) >= 0) sc += 1.5;
    var m = motifOf((w.name || '') + ' ' + (w.caption || '')); if (m && r.motifs.indexOf(m) >= 0) sc += 2;
    return sc;
  }

  window.AITaste = { bump: bump, like: like, isLiked: isLiked, likedIds: likedIds,
    read: read, brief: brief, score: score, motifOf: motifOf, cocreateStyle: cocreateStyle };
})();
