// 見る・選ぶ画面の補助。なくても、コードの入力と写真の選択はできる
(() => {
  const $ = (id) => document.getElementById(id);

  // B01: QRコードの /#コード を読み、履歴に残さないようURLから消してから送る
  const codeForm = $("code-form");
  if (codeForm) {
    const readHash = () => {
      let code = location.hash.slice(1);
      if (!code) return;
      history.replaceState(null, "", location.pathname);
      try { code = decodeURIComponent(code); } catch { /* 読めた形のまま使う */ }
      // 本文への移動（#main）など、コードでないものは送らない
      if (code.replace(/[^0-9a-z]/gi, "").length !== 10) return;
      $("code").value = code;
      codeForm.requestSubmit();
    };
    readHash();
    addEventListener("hashchange", readHash);

    const wait = $("wait");
    if (wait) {
      const end = Date.now() + Number(wait.dataset.wait) * 1000;
      const timer = setInterval(() => {
        const left = Math.ceil((end - Date.now()) / 1000);
        if (left > 0) { wait.textContent = left; return; }
        clearInterval(timer);
        $("code-help").hidden = true;
        $("wait-done").textContent = "もう一度お試しいただけます。";
      }, 500);
    }
  }

  // 「戻る」で前の表示がそのまま出た時は、選択の状態を取り直す
  addEventListener("pageshow", (e) => {
    if (e.persisted && document.querySelector("[data-refresh-on-back]")) location.reload();
  });

  // 選べなかった時の知らせ
  const failed = (e) => {
    const box = $("select-error");
    if (!box) return;
    box.textContent = e.detail.xhr?.status === 404
      ? "この写真の公開は終わりました。ページを読み込み直してください。"
      : "通信できず、選択を変えられませんでした。もう一度押してください。";
    box.scrollIntoView({ block: "center" });
  };
  document.addEventListener("htmx:responseError", failed);
  document.addEventListener("htmx:sendError", failed);
  document.addEventListener("htmx:beforeRequest", () => { const b = $("select-error"); if (b) b.textContent = ""; });

  // B04: 左右キーとスワイプ
  const stage = $("stage");
  if (stage) {
    const go = (rel) => document.querySelector(`.neighbours a[rel="${rel}"]`)?.click();
    addEventListener("keydown", (e) => {
      if (e.altKey || e.ctrlKey || e.metaKey || e.shiftKey) return;
      if (e.key === "ArrowLeft") go("prev");
      if (e.key === "ArrowRight") go("next");
    });
    let start = null;
    const zoomed = () => (window.visualViewport?.scale ?? 1) > 1.05;
    stage.addEventListener("touchstart", (e) => {
      const t = e.touches[0];
      // 画面の端はブラウザの「戻る」に、2本指は拡大に使う
      start = e.touches.length === 1 && !zoomed() && t.clientX > 24 && t.clientX < innerWidth - 24
        ? [t.clientX, t.clientY] : null;
    }, { passive: true });
    stage.addEventListener("touchend", (e) => {
      if (!start || zoomed()) return;
      const dx = e.changedTouches[0].clientX - start[0], dy = e.changedTouches[0].clientY - start[1];
      start = null;
      if (Math.abs(dx) > 50 && Math.abs(dx) > Math.abs(dy) * 2) go(dx > 0 ? "prev" : "next");
    });
    stage.addEventListener("touchcancel", () => { start = null; });
  }
})();
