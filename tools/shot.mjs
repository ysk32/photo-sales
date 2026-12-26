// 画面の実表示を撮る。使い方: node tools/shot.mjs 手順.json 出力フォルダー
// 手順: {"base":"http://127.0.0.1:8000","width":390,"height":844,"steps":[
//   {"goto":"/"},{"fill":["#code","..."]},{"click":"button[type=submit]"},{"wait":300},{"shot":"b01"},{"shot":"b01-full","full":true}]}
// 画面からはみ出した要素と、コンソールのエラー（CSP違反を含む）も報告する。
import { createRequire } from "node:module";
import { execSync } from "node:child_process";
import { readFileSync, mkdirSync } from "node:fs";
import { createHmac } from "node:crypto";
// {"totp":["#id_code","秘密の値"]} で、認証アプリの6桁を計算して入れる
function totp(secret) {
  const bits = [...secret].map((c) => "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567".indexOf(c).toString(2).padStart(5, "0")).join("");
  const key = Buffer.from(bits.match(/.{8}/g).map((b) => parseInt(b, 2)));
  const t = Buffer.alloc(8);
  t.writeBigUInt64BE(BigInt(Math.floor(Date.now() / 30000)));
  const h = createHmac("sha1", key).update(t).digest();
  return String((h.readUInt32BE(h[19] & 15) & 0x7fffffff) % 1000000).padStart(6, "0");
}
const root = execSync("npm root -g").toString().trim();
const { chromium } = createRequire(`${root}/x.js`)("playwright");
const plan = JSON.parse(readFileSync(process.argv[2], "utf8"));
const out = process.argv[3] ?? "/tmp/shots";
mkdirSync(out, { recursive: true });
const browser = await chromium.launch();
const page = await browser.newPage({ viewport: { width: plan.width ?? 390, height: plan.height ?? 844 }, deviceScaleFactor: 1.5, locale: "ja-JP", timezoneId: "Asia/Tokyo", baseURL: plan.base ?? "http://127.0.0.1:8000" });
page.on("console", (m) => m.type() === "error" && console.log(`[console] ${page.url()} ${m.text()}`));
page.on("pageerror", (e) => console.log(`[pageerror] ${page.url()} ${e.message}`));
page.on("response", (r) => r.status() >= 500 && console.log(`[${r.status()}] ${r.url()}`));
for (const s of plan.steps) {
  if (s.goto) await page.goto(s.goto, { waitUntil: "networkidle" });
  if (s.fill) await page.fill(...s.fill);
  if (s.totp) await page.fill(s.totp[0], totp(s.totp[1]));
  if (s.select) await page.selectOption(...s.select);
  if (s.files) await page.setInputFiles(...s.files);
  if (s.press) await page.keyboard.press(s.press);
  if (s.click) { await page.click(s.click); await page.waitForLoadState("networkidle"); }
  if (s.wait) await page.waitForTimeout(s.wait);
  if (s.size) await page.setViewportSize({ width: s.size[0], height: s.size[1] });
  if (s.text) console.log(`[text] ${await page.innerText(s.text)}`);
  if (s.shot) {
    await page.screenshot({ path: `${out}/${s.shot}.png`, fullPage: !!s.full });
    const over = await page.evaluate(() => {
      const w = document.documentElement.clientWidth;
      if (document.documentElement.scrollWidth <= w) return [];
      return [...document.querySelectorAll("body *")].filter((e) => e.getBoundingClientRect().right > w + 1).slice(0, 5).map((e) => `${e.tagName}.${e.className}`);
    });
    console.log(`[shot] ${s.shot} ${page.url()}${over.length ? ` はみ出し: ${over}` : ""}`);
  }
}
await browser.close();
