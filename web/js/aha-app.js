/* aha 人类美术馆 — App 外壳(PWA 元信息 + SW 注册 + 底部标签栏)
   引入: <script src="/js/aha-app.js" defer></script>
   抑制标签栏: <body data-noshell>(深页用,仍吃 PWA/SW) */
(function () {
  'use strict';

  /* ---------- 1. 注入 PWA <head> 元信息(幂等) ---------- */
  function ensureHead() {
    var head = document.head;
    function metaName(name, content) {
      if (head.querySelector('meta[name="' + name + '"]')) return;
      var m = document.createElement('meta');
      m.name = name; m.content = content; head.appendChild(m);
    }
    function link(rel, href, extra) {
      if (head.querySelector('link[rel="' + rel + '"]')) return;
      var l = document.createElement('link');
      l.rel = rel; l.href = href;
      if (extra) Object.keys(extra).forEach(function (k) { l.setAttribute(k, extra[k]); });
      head.appendChild(l);
    }
    // 让 viewport 吃安全区(刘海/底部指示条),标签栏才能正确垫高
    var vp = head.querySelector('meta[name="viewport"]');
    if (vp && !/viewport-fit/.test(vp.content)) vp.content = vp.content + ',viewport-fit=cover';
    metaName('theme-color', '#b0673a');
    metaName('apple-mobile-web-app-capable', 'yes');
    metaName('mobile-web-app-capable', 'yes');
    metaName('apple-mobile-web-app-status-bar-style', 'default');
    metaName('apple-mobile-web-app-title', '人类美术馆');
    link('manifest', '/manifest.webmanifest');
    link('apple-touch-icon', '/icons/apple-touch-icon.png');
    if (!head.querySelector('link[rel="icon"]')) {
      var fi = document.createElement('link');
      fi.rel = 'icon'; fi.type = 'image/png'; fi.href = '/icons/favicon-32.png';
      head.appendChild(fi);
    }
  }

  /* ---------- 2. 注册 Service Worker ---------- */
  function registerSW() {
    if (!('serviceWorker' in navigator)) return;
    if (location.protocol !== 'https:' && location.hostname !== 'localhost') return;
    window.addEventListener('load', function () {
      navigator.serviceWorker.register('/sw.js').catch(function () { /* 静默 */ });
    });
  }

  /* ---------- 3. 底部标签栏 ---------- */
  var TABS = [
    { id: 'museum',  href: '/museum.html',    icon: '🏛', label: '逛馆', match: ['museum', 'gallery', 'index', ''] },
    { id: 'artists', href: '/artists.html',   icon: '🎨', label: '艺术家', match: ['artists', 'kg-artist', 'kg-artist-candidates', 'gallery-live'] },
    { id: 'foryou',  href: '/kg-foryou.html', icon: '✦', label: '为你', match: ['kg-foryou'] },
    { id: 'curate',  href: '/curate.html',    icon: '✎', label: '策展', match: ['curate'] },
    { id: 'me',      href: '/me.html',        icon: '❤', label: '我的', match: ['me'] }
  ];

  function curName() {
    var p = location.pathname.replace(/\/+$/, '');
    var f = p.substring(p.lastIndexOf('/') + 1).replace(/\.html$/i, '');
    return f;
  }

  function buildTabbar() {
    if (document.body.hasAttribute('data-noshell')) return;
    if (document.getElementById('aha-tabbar')) return;

    var css = '\
#aha-tabbar{position:fixed;left:0;right:0;bottom:0;z-index:9998;display:flex;\
  background:rgba(243,238,226,.92);-webkit-backdrop-filter:blur(14px) saturate(1.3);backdrop-filter:blur(14px) saturate(1.3);\
  border-top:1px solid rgba(40,30,15,.13);box-shadow:0 -8px 24px -18px rgba(40,30,15,.6);\
  padding-bottom:env(safe-area-inset-bottom,0px);font-family:"Noto Sans SC",system-ui,sans-serif}\
#aha-tabbar a{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:3px;\
  padding:8px 0 7px;text-decoration:none;color:#8a8170;font-size:11px;letter-spacing:.04em;\
  -webkit-tap-highlight-color:transparent;transition:color .15s}\
#aha-tabbar a .ai{font-size:18px;line-height:1;filter:grayscale(.4);opacity:.75;transition:filter .15s,opacity .15s,transform .15s}\
#aha-tabbar a.on{color:#b0673a;font-weight:600}\
#aha-tabbar a.on .ai{filter:none;opacity:1;transform:translateY(-1px)}\
#aha-tabbar a:active .ai{transform:scale(.9)}\
body.aha-has-tabbar{padding-bottom:calc(60px + env(safe-area-inset-bottom,0px))!important}\
body.aha-has-tabbar .home-fab{display:none!important}\
@media(min-width:880px){#aha-tabbar{display:none}body.aha-has-tabbar{padding-bottom:0!important}}\
@media(pointer:fine){#aha-tabbar{display:none}body.aha-has-tabbar{padding-bottom:0!important}}\
';
    var st = document.createElement('style');
    st.id = 'aha-tabbar-css'; st.textContent = css; document.head.appendChild(st);

    var cur = curName();
    var nav = document.createElement('nav');
    nav.id = 'aha-tabbar';
    nav.setAttribute('aria-label', '主导航');
    TABS.forEach(function (t) {
      var a = document.createElement('a');
      a.href = t.href;
      if (t.match.indexOf(cur) !== -1) a.className = 'on';
      a.innerHTML = '<span class="ai">' + t.icon + '</span><span>' + t.label + '</span>';
      nav.appendChild(a);
    });
    document.body.appendChild(nav);
    document.body.classList.add('aha-has-tabbar');
  }

  /* ---------- 启动 ---------- */
  ensureHead();
  registerSW();
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', buildTabbar);
  } else {
    buildTabbar();
  }
})();
