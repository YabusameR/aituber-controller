// わんコメ（OneSDK）で受けたコメントを AITuber コントローラーへ POST する橋渡し。
// - コメント本文はHTMLを含む文字列なので、DOMParserでテキスト化する（img は alt に置換）
// - innerHTML は使わない（表示は textContent のみ）
// - 送信に失敗してもテンプレートの表示は壊さない
(function () {
  'use strict';

  // ===== 設定 =====
  const CONTROLLER_URL = 'http://localhost:18765/comment';
  const HEALTH_URL = 'http://localhost:18765/health';
  // 接続直後に流れてくる過去コメントを読ませないため、起動時刻よりこの秒数以上古いものは送らない
  const SKIP_OLDER_THAN_SEC = 15;
  const POST_TIMEOUT_MS = 3000;

  const startedAt = Date.now();
  const sentIds = new Set();
  let sent = 0;
  let failed = 0;

  const $ = (id) => document.getElementById(id);
  function setText(id, text, cls) {
    const el = $(id);
    if (!el) return;
    el.textContent = text;
    el.className = cls || '';
  }

  // HTML文字列 → テキスト（imgはalt、他のタグは中身だけ）
  function htmlToText(html) {
    if (typeof html !== 'string') return '';
    if (html.indexOf('<') === -1 && html.indexOf('&') === -1) return html.trim();
    const doc = new DOMParser().parseFromString('<body>' + html + '</body>', 'text/html');
    const parts = [];
    const walk = (node) => {
      node.childNodes.forEach((child) => {
        if (child.nodeType === Node.TEXT_NODE) {
          parts.push(child.nodeValue);
        } else if (child.nodeType === Node.ELEMENT_NODE) {
          const tag = child.tagName.toLowerCase();
          if (tag === 'img') parts.push(child.getAttribute('alt') || '');
          else if (tag === 'br') parts.push(' ');
          else if (tag !== 'script' && tag !== 'style') walk(child);
        }
      });
    };
    walk(doc.body);
    return parts.join('').replace(/\s+/g, ' ').trim();
  }

  function toMillis(ts) {
    if (ts === undefined || ts === null || ts === '') return null;
    const n = typeof ts === 'number' ? ts : Number(ts);
    if (!Number.isNaN(n)) return n < 1e12 ? n * 1000 : n;
    const d = Date.parse(ts);
    return Number.isNaN(d) ? null : d;
  }

  // わんコメのコメントオブジェクト → コントローラーの形式
  function toPayload(c) {
    const d = c.data || {};
    return {
      id: String(d.id || c.id || ''),
      name: htmlToText(String(d.displayName || d.name || '')),
      text: htmlToText(String(d.comment || '')),
      service: String(c.service || d.service || ''),
      is_owner: !!d.isOwner,
      is_member: !!d.isMember,
      is_moderator: !!d.isModerator,
      timestamp: toMillis(d.timestamp) || Date.now(),
    };
  }

  async function postJson(url, body) {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), POST_TIMEOUT_MS);
    try {
      const res = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
        signal: ctrl.signal,
      });
      return res;
    } finally {
      clearTimeout(timer);
    }
  }

  async function forward(c) {
    let payload;
    try {
      payload = toPayload(c);
    } catch (e) {
      return;
    }
    if (!payload.text) return;
    if (payload.id) {
      if (sentIds.has(payload.id)) return;
      sentIds.add(payload.id);
      if (sentIds.size > 5000) sentIds.clear();
    }
    if (payload.timestamp < startedAt - SKIP_OLDER_THAN_SEC * 1000) return; // 接続前の過去ログ
    setText('last', payload.name + ': ' + payload.text);
    try {
      const res = await postJson(CONTROLLER_URL, payload);
      sent += 1;
      setText('sent', String(sent));
      setText('ctl-state', res.ok ? '接続OK' : 'HTTP ' + res.status, res.ok ? 'ok' : 'ng');
    } catch (e) {
      failed += 1;
      setText('failed', String(failed));
      setText('ctl-state', '送信できない（起動している？）', 'ng');
      setText('error', String(e && e.message ? e.message : e));
    }
  }

  async function checkHealth() {
    try {
      const res = await fetch(HEALTH_URL);
      setText('ctl-state', res.ok ? '接続OK' : 'HTTP ' + res.status, res.ok ? 'ok' : 'ng');
    } catch (e) {
      setText('ctl-state', '未接続（コントローラーを起動してください）', 'ng');
    }
  }

  function start() {
    // onesdk.js は window.OneSDK を公開する（念のため SDK 名も見る）
    const SDK = window.OneSDK || window.SDK;
    if (!SDK) {
      setText('sdk-state', 'OneSDKが読み込めない（わんコメから開いている？）', 'ng');
      return;
    }
    try {
      SDK.setup({
        permissions: SDK.usePermission([SDK.PERM.COMMENT]),
        mode: 'diff',
      });
      SDK.subscribe({
        action: 'comments',
        callback: (comments) => {
          const list = Array.isArray(comments) ? comments : [comments];
          list.forEach((c) => {
            forward(c).catch(() => {});
          });
        },
      });
      SDK.ready().then(() => {
        SDK.connect();
        setText('sdk-state', '接続OK', 'ok');
      });
    } catch (e) {
      setText('sdk-state', 'OneSDKの初期化に失敗', 'ng');
      setText('error', String(e && e.message ? e.message : e));
    }
  }

  checkHealth();
  setInterval(checkHealth, 10000);
  start();
})();
