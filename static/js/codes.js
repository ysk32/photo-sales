// A08 コードの印刷。紙に出たと確かめるまで、離れる時に警告する。
const button = document.getElementById("print");
const printed = document.getElementById("printed");
const live = document.getElementById("print-live");
let safe = false;

document.getElementById("print-actions").hidden = false;
button.addEventListener("click", () => window.print());
// 印刷を取り消した時もafterprintは起きるので、紙に出たかは人に確かめてもらう
window.addEventListener("afterprint", () => {
  if (safe) return;
  printed.hidden = false;
  live.textContent = "全部のページが出たか確かめてから、「紙かPDFを確認した」を押してください。";
});
printed.addEventListener("click", () => {
  safe = true;
  printed.hidden = true;
  button.focus();
  live.textContent = "この画面を閉じても大丈夫です。";
});
window.addEventListener("beforeunload", (event) => {
  if (!safe) event.preventDefault();
});
