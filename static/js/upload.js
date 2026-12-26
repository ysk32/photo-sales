// A05 一括アップロード。行の作成 → 保存先へ直接PUT（同時に4本） → 完了の連絡 → 処理の状態を見に行く。
const PARALLEL = 4;
const TRIES = 3;
const CHUNK_BYTES = 300 * 1024 * 1024; // 署名URLの期限（30分）に収まるよう、1回に頼む量を抑える
const LIST_LIMIT = 50;
const collator = new Intl.Collator("ja", { numeric: true });
const $ = (id) => document.getElementById(id);
const form = $("uploader");

const size = (bytes) =>
  bytes >= 1e9 ? `${(bytes / 1e9).toFixed(1)}GB` : bytes >= 1e6 ? `${Math.round(bytes / 1e6)}MB` : `${Math.max(1, Math.round(bytes / 1e3))}KB`;
const sleep = (ms) => new Promise((done) => setTimeout(done, ms));
const say = (text) => { if ($("live").textContent !== text) $("live").textContent = text; };

class ApiError extends Error {}
class Stopped extends Error {}

function csrf() {
  // 別のタブでログインし直すと値が変わるので、毎回Cookieを見る
  const cookie = document.cookie.match(/(?:^|; )csrftoken=([^;]+)/);
  return cookie ? cookie[1] : form.elements.csrfmiddlewaretoken.value;
}

async function api(url, body) {
  let response;
  try {
    response = await fetch(url, body
      ? { method: "POST", body: JSON.stringify(body), headers: { "Content-Type": "application/json", Accept: "application/json", "X-CSRFToken": csrf() } }
      : { headers: { Accept: "application/json" } });
  } catch {
    throw new ApiError("通信できませんでした");
  }
  const data = await response.json().catch(() => ({}));
  if (response.ok) return data;
  if (response.status === 403) throw new ApiError("ログインが切れました。別のタブでログインし直してから、送り直してください");
  throw new ApiError(data.error || "サーバーで問題が起きました");
}

// items: {file, state: "waiting"|"sending"|"sent"|"failed", loaded, photo, error}
let items = [];
let excluded = [];
let running = false;
let stopping = false;
const requests = new Set();

async function problem(file) {
  if (file.size > Number(form.dataset.maxBytes)) return "大きすぎます";
  let head;
  try {
    head = new Uint8Array(await file.slice(0, 3).arrayBuffer());
  } catch {
    return "読み取れません（フォルダーは中の写真を選んでください）";
  }
  if (head.length === 3 && head[0] === 0xff && head[1] === 0xd8 && head[2] === 0xff) return "";
  if (/\.hei[cf]$/i.test(file.name)) return "HEIC形式です。JPEGに変換してください";
  return "JPEGではありません";
}

async function add(files) {
  if (running) return;
  if (items.every((i) => i.state === "sent")) items = [];
  excluded = [];
  const same = (f) => `${f.name}/${f.size}/${f.lastModified}`;
  const known = new Set(items.map((i) => same(i.file)));
  for (const file of files) {
    if (known.has(same(file))) continue;
    known.add(same(file));
    const reason = await problem(file);
    if (reason) excluded.push({ name: file.name, reason });
    else items.push({ file, state: "waiting", loaded: 0, photo: null, error: "" });
  }
  items.sort((a, b) => collator.compare(a.file.name, b.file.name));
  $("sending").hidden = true;
  show();
  say(items.length ? "" : "送れる写真がありません。JPEGの写真を選んでください。");
}

function fillList(list, rows) {
  list.replaceChildren(...rows.slice(0, LIST_LIMIT).map((r) => {
    const li = document.createElement("li");
    li.textContent = `${r.name}: ${r.reason}`;
    return li;
  }));
  if (rows.length > LIST_LIMIT) {
    const li = document.createElement("li");
    li.textContent = `ほか${rows.length - LIST_LIMIT}件`;
    list.append(li);
  }
}

const total = (rows, key) => rows.reduce((sum, i) => sum + (key ? i[key] : i.file.size), 0);

function show() {
  const fresh = items.filter((i) => i.state === "waiting" && !i.error);
  const unsent = items.filter((i) => i.state === "failed");
  $("excluded").hidden = !excluded.length;
  $("excluded").querySelector("strong").textContent = `次の${excluded.length}件は送れないため、除きました。`;
  fillList($("excluded").querySelector("ul"), excluded);
  $("chosen").hidden = running || !fresh.length || unsent.length > 0;
  $("chosen-count").textContent = `${fresh.length}枚`;
  $("chosen-size").textContent = `合計${size(total(fresh))}`;
  $("drop").hidden = running;
  $("unsent").hidden = running || !unsent.length;
  $("unsent-title").textContent = `${unsent.length}枚を送れていません。`;
  fillList($("unsent-list"), unsent.map((i) => ({ name: i.file.name, reason: i.error })));
}

let drawing = 0;
function draw() {
  drawing = 0;
  const sent = items.filter((i) => i.state === "sent").length;
  const loaded = total(items, "loaded");
  const all = total(items) || 1;
  $("sent-count").textContent = `${sent} / ${items.length}枚`;
  $("sent-size").textContent = `${size(loaded)} / ${size(all)}（${Math.floor((loaded / all) * 100)}%）`;
  $("bar").value = loaded / all;
}
const redraw = () => { drawing ||= requestAnimationFrame(draw); };

function put(item, url) {
  return new Promise((done, fail) => {
    const xhr = new XMLHttpRequest();
    requests.add(xhr);
    xhr.open("PUT", url);
    xhr.setRequestHeader("Content-Type", "image/jpeg");
    xhr.timeout = 15 * 60 * 1000;
    xhr.upload.onprogress = (e) => { item.loaded = Math.min(e.loaded, item.file.size); redraw(); };
    xhr.onload = () => (xhr.status >= 200 && xhr.status < 300 ? done() : fail(new ApiError("保存先に断られました")));
    xhr.onerror = () => fail(new ApiError("送信が途中で切れました"));
    xhr.ontimeout = () => fail(new ApiError("時間がかかりすぎたため止めました"));
    xhr.onabort = () => fail(new Stopped());
    xhr.onloadend = () => requests.delete(xhr);
    xhr.send(item.file);
  });
}

async function start(group) {
  // 同じ名前・大きさの別のファイルが使っている行は、使い回さないよう伝える
  const key = (i) => `${i.file.name}/${i.file.size}`;
  const keys = new Set(group.map(key));
  const using = items.filter((i) => i.photo && !group.includes(i) && keys.has(key(i))).map((i) => i.photo);
  const data = await api(form.dataset.startUrl, {
    album: form.dataset.album, using,
    files: group.map((i) => ({ name: i.file.name, size: i.file.size, ...(i.photo ? { photo: i.photo } : {}) })),
  });
  return data.files.map((f, n) => { group[n].photo = f.photo; return f; });
}

async function send(item, target) {
  for (let turn = 1; ; turn += 1) {
    if (stopping) throw new Stopped();
    try {
      if (!target) [target] = await start([item]);
      if (!target.done) {
        await put(item, target.url);
        const result = await api(form.dataset.completeUrl, { photo: item.photo });
        if (!result.ok) throw new ApiError(result.error);
      }
      item.state = "sent";
      item.loaded = item.file.size;
      item.error = "";
      redraw();
      return;
    } catch (error) {
      item.loaded = 0;
      redraw();
      if (error instanceof Stopped || turn >= TRIES) throw error;
      target = null; // URLの期限切れもあるので、次は取り直す
      await sleep(1000 * 2 ** turn);
    }
  }
}

function fail(item, error) {
  item.state = "failed";
  item.error = error instanceof Stopped ? "送信を止めました" : error instanceof ApiError ? error.message : "送れませんでした";
}

function nextGroup() {
  const group = [];
  let bytes = 0;
  for (const item of items) {
    if (item.state !== "waiting") continue;
    if (group.length && (group.length >= Number(form.dataset.chunk) || bytes + item.file.size > CHUNK_BYTES)) break;
    group.push(item);
    bytes += item.file.size;
  }
  return group;
}

async function run() {
  if (running) return;
  running = true;
  stopping = false;
  $("sending").hidden = false;
  $("sending-hint").hidden = $("stop").hidden = false;
  show();
  redraw();
  say("送信しています。");
  $("stop").focus();
  for (let group = nextGroup(); group.length; group = nextGroup()) {
    let targets;
    try {
      if (stopping) throw new Stopped();
      targets = await start(group);
    } catch (error) {
      group.forEach((i) => fail(i, error));
      continue;
    }
    group.forEach((i) => { i.state = "sending"; });
    const queue = group.map((item, n) => [item, targets[n]]);
    await Promise.all(Array.from({ length: PARALLEL }, async () => {
      for (let next = queue.shift(); next; next = queue.shift()) {
        try { await send(...next); } catch (error) { fail(next[0], error); }
      }
    }));
  }
  running = false;
  $("sending-hint").hidden = $("stop").hidden = true;
  draw();
  show();
  const unsent = items.filter((i) => i.state === "failed").length;
  say(unsent ? `送信が終わりました。${unsent}枚は送れていません。` : "すべて送りました。画像を処理しています。この画面を閉じても、処理は続きます。");
  if (unsent) $("retry").focus();
  watch(!unsent);
}

// --- 処理の状態 ---

let watching = false;
let tell = false; // 状態を文で伝えるか。送れていない写真がある間は、そちらの案内を残す
async function watch(speak) {
  tell = speak;
  if (watching) return;
  watching = true;
  let wait = 1500;
  let before = -1;
  let still = 0;
  let misses = 0;
  for (;;) {
    let counts;
    try {
      counts = await api(form.dataset.statusUrl);
      misses = 0;
    } catch (error) {
      misses += 1;
      if (misses >= 5) { say(`処理の状態を確かめられません。${error.message}`); break; }
      await sleep(5000);
      continue;
    }
    const left = counts.queued + counts.processing;
    if (!running && !left) {
      if (await refresh() && tell) say(`処理が終わりました。公開前${counts.hidden}枚、使えない写真${counts.rejected + counts.failed}枚。`);
      break;
    }
    if (!running && tell) {
      still = left === before ? still + wait : 0;
      say(still > 60000
        ? `処理が進んでいません（残り${left}枚）。画像を処理するプログラム（ワーカー）が動いているか確かめてください。`
        : `画像を処理しています。残り${left}枚。この画面を閉じても、処理は続きます。`);
    }
    before = left;
    await sleep(wait);
    wait = Math.min(wait * 1.3, 8000);
  }
  watching = false;
}

/** 結果の部分だけを新しくする。 */
async function refresh() {
  try {
    const response = await fetch(`${location.pathname}?album=${form.dataset.album}`, { redirect: "error" });
    if (!response.ok) throw new Error();
    const page = new DOMParser().parseFromString(await response.text(), "text/html");
    $("result").replaceWith(document.adoptNode(page.getElementById("result")));
    return true;
  } catch {
    say("処理は終わりました。画面を読み込み直すと、結果を確認できます。");
    return false;
  }
}

if (form) {
  form.hidden = false;
  $("files").addEventListener("change", async (e) => {
    const files = [...e.target.files];
    e.target.value = ""; // 同じファイルをもう一度選べるようにする
    await add(files);
  });
  const drop = $("drop");
  let depth = 0;
  const over = (on) => drop.classList.toggle("is-over", on);
  drop.addEventListener("dragenter", (e) => { e.preventDefault(); depth += 1; over(true); });
  drop.addEventListener("dragleave", () => { depth -= 1; if (!depth) over(false); });
  // 枠の外に落としても、画面が写真に切り替わらないようにする
  for (const type of ["dragover", "drop"]) document.addEventListener(type, (e) => e.preventDefault());
  drop.addEventListener("drop", (e) => { depth = 0; over(false); add([...e.dataTransfer.files]); });
  form.addEventListener("submit", (e) => { e.preventDefault(); run(); });
  $("clear").addEventListener("click", () => { items = []; excluded = []; show(); say(""); $("files").focus(); });
  $("stop").addEventListener("click", () => { stopping = true; requests.forEach((x) => x.abort()); });
  $("retry").addEventListener("click", () => {
    for (const i of items) if (i.state === "failed") Object.assign(i, { state: "waiting", error: "", loaded: 0 });
    run();
  });
  window.addEventListener("beforeunload", (e) => {
    if (running || items.some((i) => i.state === "failed")) e.preventDefault();
  });
  if (Number($("result").dataset.waiting)) watch(true);
}
