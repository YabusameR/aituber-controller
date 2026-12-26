// AITuber アバターページ: /avatar/events（SSE）を受けて、口パク・表情・字幕・音声再生をする。
// 描画は Ikiビューア（iframe、window.ikiCue 経由）か、素材が無い時の簡易アバター（canvas）。

const q = new URLSearchParams(location.search);
const $ = (id) => document.getElementById(id);
const debugOn = q.has("debug");
if (q.get("bg")) document.body.style.background = q.get("bg");

// テスト・デバッグ用に状態を外から見られるようにしておく
const state = (window.__avatar = {
  renderer: "",
  connected: false,
  events: 0,
  lastEvent: "",
  expression: "normal",
  mouth: 0,
  subtitle: "",
  playing: false,
  audioBlocked: false,
  media: {}, // v1.4 BGM・曲 {channel: {id, volume, playing}}
  errors: [],
});

function debug() {
  if (!debugOn) return;
  const d = $("debug");
  d.hidden = false;
  d.textContent = [
    `描画: ${state.renderer}`,
    `接続: ${state.connected ? "OK" : "切断中（自動で再接続）"}`,
    `イベント: ${state.events}（最後: ${state.lastEvent}）`,
    `表情: ${state.expression}  口: ${state.mouth.toFixed(2)}  再生中: ${state.playing}`,
    state.audioBlocked ? "音声: ブラウザに止められている（クリックで有効化）" : "",
    state.newsCard ? `カード: ${state.newsCard}` : "",
    state.ticker && state.ticker.enabled ? `ティッカー: ${state.ticker.count}件 ${state.ticker.speed}px/秒 ${state.ticker.mode}` : "",
    ...Object.entries(state.media).map(([ch, m]) => `${ch}: ${m.id} 音量${m.volume} ${m.playing ? "再生中" : "待ち"}`),
    ...state.errors.slice(-3),
  ].filter(Boolean).join("\n");
}

function logError(msg) {
  console.warn(msg);
  state.errors.push(msg);
  debug();
}

// ------------------------------------------------------------------ 簡易アバター（canvas）

function createPlaceholder() {
  const cv = document.createElement("canvas");
  $("stage").appendChild(cv);
  const ctx = cv.getContext("2d");
  let mouth = 0, expr = "normal";
  let blinkAt = performance.now() + 2000, blinkT = -1;
  const gaze = { x: 0, y: 0, tx: 0, ty: 0, next: 0 };
  const COLORS = { normal: "#ffe0c2", happy: "#ffd9c4", surprised: "#ffe6cc", sad: "#e8dccf", angry: "#ffc9b8" };

  function resize() {
    const r = devicePixelRatio || 1;
    cv.width = Math.round(cv.clientWidth * r);
    cv.height = Math.round(cv.clientHeight * r);
  }
  addEventListener("resize", resize);
  resize();

  function blink(now) {
    if (blinkT < 0 && now >= blinkAt) blinkT = now;
    if (blinkT < 0) return 1;
    const t = now - blinkT;
    if (t < 90) return 1 - t / 90;
    if (t < 130) return 0;
    if (t < 300) return (t - 130) / 170;
    blinkT = -1;
    blinkAt = now + 2200 + Math.random() * 3300;
    return 1;
  }

  function draw(now) {
    const w = cv.width, h = cv.height;
    ctx.clearRect(0, 0, w, h);
    const s = Math.min(w, h) / 600;
    const breath = Math.sin((now / 4000) * Math.PI * 2);
    if (now > gaze.next) {
      gaze.tx = (Math.random() * 2 - 1) * 0.6;
      gaze.ty = (Math.random() * 2 - 1) * 0.3;
      gaze.next = now + 1500 + Math.random() * 3000;
    }
    gaze.x += (gaze.tx - gaze.x) * 0.08;
    gaze.y += (gaze.ty - gaze.y) * 0.08;
    const cx = w / 2 + gaze.x * 6 * s, cy = h * 0.46 + breath * 4 * s;
    const tilt = Math.sin(now / 2700) * 0.03 + gaze.x * 0.04;

    // 体
    ctx.fillStyle = "#5b7bb5";
    ctx.beginPath();
    ctx.ellipse(w / 2, h * 0.46 + 250 * s + breath * 2 * s, 170 * s, 110 * s, 0, Math.PI, 0);
    ctx.fill();

    ctx.save();
    ctx.translate(cx, cy);
    ctx.rotate(tilt);
    // 顔
    ctx.fillStyle = COLORS[expr] || COLORS.normal;
    ctx.strokeStyle = "#5a4636";
    ctx.lineWidth = 5 * s;
    ctx.beginPath();
    ctx.arc(0, 0, 150 * s, 0, Math.PI * 2);
    ctx.fill();
    ctx.stroke();
    // ほお
    if (expr === "happy") {
      ctx.fillStyle = "rgba(255,120,120,0.35)";
      for (const sx of [-1, 1]) {
        ctx.beginPath();
        ctx.ellipse(sx * 85 * s, 35 * s, 24 * s, 14 * s, 0, 0, Math.PI * 2);
        ctx.fill();
      }
    }
    // 目
    const open = blink(now) * (expr === "sad" ? 0.6 : expr === "angry" ? 0.7 : 1);
    const eyeH = (expr === "surprised" ? 30 : 22) * s;
    ctx.fillStyle = "#2b2420";
    for (const sx of [-1, 1]) {
      const ex = sx * 52 * s + gaze.x * 8 * s, ey = -20 * s + gaze.y * -6 * s;
      if (expr === "happy" && open > 0.5) {
        ctx.beginPath();
        ctx.arc(ex, ey + 6 * s, 16 * s, Math.PI * 1.1, Math.PI * 1.9);
        ctx.stroke();
      } else {
        ctx.beginPath();
        ctx.ellipse(ex, ey, 13 * s, Math.max(1.5 * s, eyeH * open), 0, 0, Math.PI * 2);
        ctx.fill();
      }
      // まゆ
      const by = -62 * s - (expr === "surprised" ? 14 * s : 0);
      const ang = expr === "angry" ? 0.35 * sx : expr === "sad" ? -0.3 * sx : 0;
      ctx.save();
      ctx.translate(sx * 52 * s, by);
      ctx.rotate(ang);
      ctx.fillRect(-20 * s, -3 * s, 40 * s, 6 * s);
      ctx.restore();
    }
    // 口
    const mw = 34 * s, mh = 4 * s + mouth * 34 * s;
    ctx.fillStyle = "#7a2c2c";
    ctx.beginPath();
    if (mouth < 0.06 && (expr === "happy" || expr === "sad")) {
      ctx.arc(0, (expr === "happy" ? 50 : 80) * s, 26 * s,
        expr === "happy" ? Math.PI * 0.15 : Math.PI * 1.15, expr === "happy" ? Math.PI * 0.85 : Math.PI * 1.85);
      ctx.stroke();
    } else {
      ctx.ellipse(0, 65 * s, mw * (expr === "surprised" ? 0.7 : 1), mh, 0, 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.restore();
    requestAnimationFrame(draw);
  }
  requestAnimationFrame(draw);

  return {
    kind: "placeholder",
    setMouth(v) { mouth = v; },
    setExpression(name) { expr = name || "normal"; },
  };
}

// ------------------------------------------------------------------ Ikiビューア（iframe）

async function createIki(info) {
  const frame = document.createElement("iframe");
  frame.src = info.iki_url;
  frame.setAttribute("allowtransparency", "true");
  $("stage").appendChild(frame);
  const t0 = performance.now();
  while (!(frame.contentWindow && frame.contentWindow.__ikiCueReady && frame.contentWindow.ikiCue)) {
    if (performance.now() - t0 > 20000) {
      frame.remove();
      throw new Error("Ikiビューアの読み込みが20秒で終わらない（window.ikiCue が無い）");
    }
    await new Promise((r) => setTimeout(r, 100));
  }
  const cue = frame.contentWindow.ikiCue;
  const map = info.expression_map || {};
  const motions = info.expression_motion || {};
  return {
    kind: "iki",
    cue,
    setMouth(v) { cue.setMouth(v); },
    setExpression(name) {
      const id = Object.prototype.hasOwnProperty.call(map, name) ? map[name] : "";
      if (id && !cue.expressions.includes(id)) {
        logError(`表情 "${id}"（${name}）がモデルにない。config の avatar_expression_map を確認`);
        return;
      }
      cue.setExpression(id || null);
      const m = motions[name];
      if (m && cue.motions.includes(m)) cue.playMotion(m, 0);
    },
  };
}

// ------------------------------------------------------------------ 字幕

let info = {};
function showSubtitle(text) {
  state.subtitle = text;
  if (!info.subtitle) return;
  $("subtitle-text").textContent = text;
  $("subtitle").hidden = !text;
}

// ------------------------------------------------------------------ 要約カード（v1.6）
// news_card {id, title, summary, source, position} で出し、news_card_clear {id} で消す（フェード）。
// position: "bottom"＝字幕の上（#bottom-stack の中なので重ならない） / "top-right"＝右上。

state.newsCard = null; // 表示中のカード id（テスト・デバッグ用）
let cardHideTimer = 0;
const CARD_FADE_MS = 450;

function placeCard(position) {
  const el = $("news-card");
  const top = position === "top-right";
  el.classList.toggle("pos-top-right", top);
  el.classList.toggle("pos-bottom", !top);
  if (top) {
    if (el.parentElement !== document.body) document.body.insertBefore(el, $("unlock"));
  } else if (el.parentElement !== $("bottom-stack")) {
    $("bottom-stack").insertBefore(el, $("subtitle"));
  }
}

function showCard(d) {
  const el = $("news-card");
  clearTimeout(cardHideTimer);
  const replacing = !el.hidden && state.newsCard && state.newsCard !== d.id;
  const fill = () => {
    placeCard(d.position);
    $("news-card-title").textContent = d.title || "";
    $("news-card-summary").textContent = d.summary || "";
    $("news-card-source").textContent = d.source ? `出典: ${d.source}` : "";
    el.hidden = false;
    void el.offsetWidth; // hidden を外した直後に transition を効かせる
    el.classList.add("show");
  };
  state.newsCard = d.id;
  if (replacing) {
    // 別のカードに差し替え: 一度フェードアウトしてから
    el.classList.remove("show");
    cardHideTimer = setTimeout(fill, CARD_FADE_MS);
  } else {
    fill();
  }
}

function hideCard(id) {
  if (id && state.newsCard && id !== state.newsCard) return; // 古いカードの消去は無視
  const el = $("news-card");
  state.newsCard = null;
  clearTimeout(cardHideTimer);
  el.classList.remove("show");
  cardHideTimer = setTimeout(() => { if (!state.newsCard) el.hidden = true; }, CARD_FADE_MS);
}

// ------------------------------------------------------------------ ティッカー（v1.12）
// hello の ticker {enabled, messages, speed_px_sec} で設定する。文を「　◆　」でつないだ1本を、
// 右端から入れて左端へ抜けたらまた右端から流す（requestAnimationFrame、speed_px_sec ピクセル／秒）。
// 無効・メッセージ0件ならバーを隠し、bottom-stack も従来の位置に戻す（body.ticker-on を外す）。
// prefers-reduced-motion では流さず、1件ずつ静止表示で切り替える。

const TICKER_SEP = "　◆　";
const TICKER_STATIC_MS = 8000;
const TICKER_SPEED_DEFAULT = 90;
const reduceMotion = matchMedia("(prefers-reduced-motion: reduce)");
const ticker = { key: "", messages: [], speed: TICKER_SPEED_DEFAULT, x: 0, last: 0, raf: 0, timer: 0, index: 0 };
state.ticker = { enabled: false, count: 0, speed: TICKER_SPEED_DEFAULT, mode: "" }; // テスト・デバッグ用

function tickerStop() {
  cancelAnimationFrame(ticker.raf);
  clearInterval(ticker.timer);
  ticker.raf = 0;
  ticker.timer = 0;
}

function tickerStep(now) {
  const el = $("ticker"), track = $("ticker-track");
  // タブが裏に回って rAF が止まっていた分は飛ばさない（最大0.25秒ぶんだけ進める）
  const dt = ticker.last ? Math.min((now - ticker.last) / 1000, 0.25) : 0;
  ticker.last = now;
  ticker.x -= ticker.speed * dt;
  if (ticker.x < -track.offsetWidth) ticker.x = el.clientWidth; // 左へ抜けきったら右端から
  track.style.transform = `translateX(${ticker.x.toFixed(1)}px)`;
  ticker.raf = requestAnimationFrame(tickerStep);
}

function tickerStart() {
  tickerStop();
  const el = $("ticker"), track = $("ticker-track");
  const span = document.createElement("span");
  track.replaceChildren(span);
  if (reduceMotion.matches) {
    el.classList.add("static");
    track.style.transform = "";
    ticker.index = 0;
    const next = () => {
      span.textContent = ticker.messages[ticker.index % ticker.messages.length];
      ticker.index++;
    };
    next();
    if (ticker.messages.length > 1) ticker.timer = setInterval(next, TICKER_STATIC_MS);
    state.ticker.mode = "static";
  } else {
    el.classList.remove("static");
    span.textContent = ticker.messages.join(TICKER_SEP);
    ticker.x = el.clientWidth;
    ticker.last = 0;
    track.style.transform = `translateX(${ticker.x}px)`;
    ticker.raf = requestAnimationFrame(tickerStep);
    state.ticker.mode = "scroll";
  }
}

function setTicker(t) {
  const enabled = !!(t && t.enabled !== false);
  const messages = enabled && t && Array.isArray(t.messages)
    ? t.messages.map((m) => String(m ?? "").trim()).filter(Boolean)
    : [];
  const speed = Number(t && t.speed_px_sec) > 0 ? Number(t.speed_px_sec) : TICKER_SPEED_DEFAULT;
  const el = $("ticker");
  if (!messages.length) {
    tickerStop();
    ticker.key = "";
    el.hidden = true;
    $("ticker-track").replaceChildren();
    document.body.classList.remove("ticker-on");
    state.ticker = { enabled: false, count: 0, speed, mode: "" };
    return;
  }
  el.hidden = false;
  document.body.classList.add("ticker-on");
  state.ticker.enabled = true;
  state.ticker.count = messages.length;
  state.ticker.speed = speed;
  ticker.speed = speed;
  const key = JSON.stringify(messages);
  if (key === ticker.key) return; // 再接続で同じ文なら、流れている途中から続ける
  ticker.key = key;
  ticker.messages = messages;
  tickerStart();
}

reduceMotion.addEventListener("change", () => { if (ticker.key) tickerStart(); });

// ------------------------------------------------------------------ 口パクと音声

// 再生待ちの文（ページ側で音声を鳴らす場合は、前の文が鳴り終わってから次を鳴らす）
const clips = [];
let current = null; // {id, env, fps, clock(): 秒, audio}
let mouthSmooth = 0;
let idleTimer = 0;

function envelopeAt(c, t) {
  const v = c.env;
  if (!v || !v.length) return 0;
  const i = Math.floor(t * c.fps);
  if (i < 0 || i >= v.length) return 0;
  // 隣と線形補間
  const f = t * c.fps - i;
  return v[i] * (1 - f) + (v[i + 1] ?? 0) * f;
}

function startClip(c) {
  // ここで idleTimer は止めない（idle の「再生が終わるのを待つ」見回りを殺さないため）
  current = c;
  showSubtitle(c.text);
  if (c.url) {
    const audio = new Audio(c.url);
    c.audio = audio;
    c.clock = () => audio.currentTime;
    audio.addEventListener("ended", () => finishClip(c));
    audio.addEventListener("error", () => {
      if (c.done) return; // 片付けで src を外した時にも error が来るので無視
      logError(`音声を読めない: ${c.url}`);
      finishClip(c);
    });
    state.playing = true;
    audio.play().then(() => {
      state.audioBlocked = false;
      $("unlock").hidden = true;
    }).catch((e) => {
      if (e && e.name === "NotAllowedError") {
        // 普通のブラウザは操作するまで音を出させない（OBSのブラウザソースでは出ない想定）
        state.audioBlocked = true;
        $("unlock").hidden = false;
        // 音なしでも口と字幕は時計で進める
        const t0 = performance.now();
        c.clock = () => (performance.now() - t0) / 1000;
        setTimeout(() => finishClip(c), c.duration * 1000);
      } else {
        logError(`再生エラー: ${e}`);
        finishClip(c);
      }
      debug();
    });
  } else {
    // 音はコントローラー側で鳴っている（audio_output=local）。口は時計で合わせる
    const t0 = performance.now();
    c.clock = () => (performance.now() - t0) / 1000;
    state.playing = true;
  }
}

function finishClip(c) {
  if (c.done) return;
  c.done = true;
  if (c.audio) { c.audio.pause(); c.audio.removeAttribute("src"); }
  if (current === c) current = null;
  state.playing = false;
  if (clips.length) startClip(clips.shift());
}

function stopAll() {
  clips.length = 0;
  if (current) finishClip(current);
}

// ------------------------------------------------------------------ BGM・曲（v1.4）
// コントローラーが media_play / media_stop / media_volume を送る。Web Audio の GainNode でフェード・ダッキング。
// 曲が最後まで行ったら POST /media/ended で知らせる（次のBGM・アイドルトーク再開のため）。

const media = { ctx: null, ch: {} }; // ch[channel] = {id, channel, audio, gain, volume, done, blocked}

function mediaCtx() {
  if (media.ctx === null) {
    try { media.ctx = new (window.AudioContext || window.webkitAudioContext)(); }
    catch (e) { media.ctx = false; logError(`Web Audio を使えない（フェードなしで鳴らす）: ${e}`); }
  }
  return media.ctx || null;
}

function mediaState(ch) {
  if (ch.done) delete state.media[ch.channel];
  else state.media[ch.channel] = { id: ch.id, volume: ch.volume, playing: !ch.blocked };
}

function rampTo(ch, volume, sec) {
  ch.volume = volume;
  const ctx = media.ctx;
  if (ch.gain && ctx) {
    const g = ch.gain.gain, t = ctx.currentTime;
    g.cancelScheduledValues(t);
    g.setValueAtTime(g.value, t);
    g.linearRampToValueAtTime(volume, t + Math.max(0.02, sec || 0));
  } else {
    ch.audio.volume = Math.min(1, Math.max(0, volume));
  }
  mediaState(ch);
}

function mediaRelease(ch) {
  try { ch.audio.pause(); ch.audio.removeAttribute("src"); ch.audio.load(); } catch (e) { /* 片付けの失敗は無視 */ }
  try { if (ch.node) ch.node.disconnect(); if (ch.gain) ch.gain.disconnect(); } catch (e) { /* 同上 */ }
}

function mediaEnded(ch) {
  if (ch.done) return;
  ch.done = true;
  if (media.ch[ch.channel] === ch) delete media.ch[ch.channel];
  mediaState(ch);
  mediaRelease(ch);
  fetch("/media/ended", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ channel: ch.channel, id: ch.id }),
  }).catch((e) => logError(`/media/ended を送れない: ${e}`));
}

function mediaStart(ch, volume, fade) {
  const ctx = media.ctx;
  if (ctx && ctx.state === "suspended") ctx.resume().catch(() => {});
  ch.audio.play().then(() => {
    ch.blocked = false;
    if (ctx && ctx.state === "suspended") { ch.blocked = true; state.audioBlocked = true; $("unlock").hidden = false; }
    rampTo(ch, volume, fade);
  }).catch((e) => {
    if (e && e.name === "NotAllowedError") {
      ch.blocked = true; ch.pendingVolume = volume;
      state.audioBlocked = true;
      $("unlock").hidden = false;
      mediaState(ch);
    } else {
      logError(`${ch.channel} の再生エラー: ${e}`);
      mediaEnded(ch);
    }
  });
}

function mediaPlay(d) {
  const old = media.ch[d.channel];
  if (old && old.id === d.id) return; // 同じ物（hello の再送など）
  if (old) mediaStop({ channel: d.channel, id: old.id, fade_sec: 0.5 });
  const audio = new Audio();
  audio.preload = "auto";
  audio.loop = !!d.loop; // BGMは bgm_switch_sec の間ループ（切り替えはコントローラーが送る）
  const ch = { id: d.id, channel: d.channel, audio, gain: null, node: null, volume: 0, done: false, blocked: false };
  const ctx = mediaCtx();
  if (ctx) {
    ch.node = ctx.createMediaElementSource(audio);
    ch.gain = ctx.createGain();
    ch.gain.gain.value = 0;
    ch.node.connect(ch.gain).connect(ctx.destination);
  } else {
    audio.volume = 0;
  }
  media.ch[d.channel] = ch;
  audio.addEventListener("ended", () => mediaEnded(ch));
  audio.addEventListener("error", () => {
    if (ch.done) return;
    logError(`音源を読めない: ${d.url}`);
    mediaEnded(ch);
  });
  if (d.offset > 1) {
    // 再接続（ページの読み込み直し）の時は、曲の途中から
    audio.addEventListener("loadedmetadata", () => {
      if (isFinite(audio.duration) && d.offset < audio.duration) audio.currentTime = d.offset;
    }, { once: true });
  }
  audio.src = d.url;
  mediaState(ch);
  mediaStart(ch, d.volume ?? 0.5, d.fade_sec ?? 1.5);
}

function mediaStop(d) {
  const ch = media.ch[d.channel];
  if (!ch || (d.id && ch.id !== d.id)) return;
  delete media.ch[d.channel];
  ch.done = true;
  mediaState(ch);
  const fade = d.fade_sec ?? 1.5;
  if (ch.gain && media.ctx && !ch.blocked) {
    const g = ch.gain.gain, t = media.ctx.currentTime;
    g.cancelScheduledValues(t);
    g.setValueAtTime(g.value, t);
    g.linearRampToValueAtTime(0, t + Math.max(0.02, fade));
    setTimeout(() => mediaRelease(ch), fade * 1000 + 100);
  } else {
    mediaRelease(ch);
  }
}

function mediaVolume(d) {
  const ch = media.ch[d.channel];
  if (!ch || (d.id && ch.id !== d.id)) return;
  if (ch.blocked) { ch.pendingVolume = d.volume; return; }
  rampTo(ch, d.volume, d.fade_sec ?? 0.5);
}

function mediaSync(m) {
  // hello（接続・再接続）: コントローラー側の今の状態に合わせる
  for (const channel of ["bgm", "song"]) {
    const want = m[channel];
    const have = media.ch[channel];
    if (want && (!have || have.id !== want.id)) mediaPlay({ ...want, channel, fade_sec: 1.0 });
    else if (!want && have) mediaStop({ channel, id: have.id, fade_sec: 0.5 });
  }
}

$("unlock").addEventListener("click", () => {
  $("unlock").hidden = true;
  state.audioBlocked = false;
  // 一度クリックすれば以後は鳴る。今の文は無音のまま時計で進める
  const ctx = mediaCtx();
  if (ctx && ctx.state === "suspended") ctx.resume().catch(() => {});
  for (const ch of Object.values(media.ch)) {
    if (ch.blocked) mediaStart(ch, ch.pendingVolume ?? ch.volume, 1.0);
  }
});

let renderer = null;
function frame() {
  let target = 0;
  if (current && current.clock) {
    const t = current.clock();
    target = envelopeAt(current, t);
    if (!current.url && t > current.duration + 0.05) finishClip(current);
  }
  // 開くときは速く、閉じるときは少しゆっくり（パクパクしすぎない）
  const k = target > mouthSmooth ? 0.6 : 0.3;
  mouthSmooth += (target - mouthSmooth) * k;
  if (mouthSmooth < 0.01) mouthSmooth = 0;
  state.mouth = mouthSmooth;
  state.current = current ? current.id : null;
  state.queued = clips.length;
  state.audioTime = current && current.audio ? current.audio.currentTime : null;
  state.audioEnded = current && current.audio ? current.audio.ended : null;
  if (renderer) renderer.setMouth(mouthSmooth);
  if (debugOn) debug();
  requestAnimationFrame(frame);
}

// ------------------------------------------------------------------ イベント

function setExpression(name) {
  state.expression = name;
  if (renderer) renderer.setExpression(name);
}

const handlers = {
  hello(d) {
    if (d.expression) setExpression(d.expression);
    if (d.media) mediaSync(d.media);
    if (d.news_card) { if (d.news_card.id !== state.newsCard) showCard(d.news_card); }
    else if ("news_card" in d && state.newsCard) hideCard(null);
    if ("ticker" in d) setTicker(d.ticker);
  },
  news_card(d) { showCard(d); },
  news_card_clear(d) { hideCard(d.id); },
  media_play(d) { mediaPlay(d); },
  media_stop(d) { mediaStop(d); },
  media_volume(d) { mediaVolume(d); },
  expression(d) {
    clearTimeout(idleTimer);
    setExpression(d.name || "normal");
  },
  speak_start(d) {
    const c = {
      id: d.id,
      text: d.text,
      url: d.audio_url,
      env: (d.envelope && d.envelope.values) || [],
      fps: (d.envelope && d.envelope.fps) || 50,
      duration: d.duration || 0,
    };
    if (c.url && (current || clips.length)) clips.push(c);
    else {
      if (current) finishClip(current);
      startClip(c);
    }
  },
  speak_end(d) {
    if (d.interrupted) stopAll();
    else if (current && !current.url && current.id === d.id) finishClip(current);
  },
  idle() {
    const hold = (info.expression_hold_sec ?? 1.5) * 1000;
    const wait = () => {
      if (current || clips.length) { idleTimer = setTimeout(wait, 200); return; }
      if (info.subtitle_clear_on_end) showSubtitle("");
      idleTimer = setTimeout(() => {
        if (!current && !clips.length) setExpression("normal");
      }, hold);
    };
    clearTimeout(idleTimer);
    wait();
  },
};

function connect() {
  const es = new EventSource("/avatar/events");
  es.onopen = () => { state.connected = true; debug(); };
  es.onerror = () => { state.connected = false; debug(); }; // EventSource が自動で繋ぎ直す
  for (const name of Object.keys(handlers)) {
    es.addEventListener(name, (ev) => {
      state.events++;
      state.lastEvent = name;
      try { handlers[name](JSON.parse(ev.data)); }
      catch (e) { logError(`${name} の処理でエラー: ${e}`); }
    });
  }
}

// ------------------------------------------------------------------ 起動

try {
  info = await (await fetch("/avatar/info")).json();
} catch (e) {
  logError(`/avatar/info を読めない: ${e}`);
}
if (q.get("renderer")) info.renderer = q.get("renderer");
if (info.renderer === "iki") {
  try {
    renderer = await createIki(info);
  } catch (e) {
    logError(`${e.message || e} → 簡易アバターで表示します`);
  }
}
if (!renderer) renderer = createPlaceholder();
state.renderer = renderer.kind;
renderer.setExpression(state.expression);
connect();
requestAnimationFrame(frame);
debug();
window.__avatarReady = true;
