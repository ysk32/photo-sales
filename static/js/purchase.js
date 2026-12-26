// B07・B09・B10の補助。これが動かなくても、注文と保存と印刷はできる。
(() => {
  "use strict";

  // B07: 二重送信を防ぐ。disabledにはせず、押しても送らないようにする（戻った時に解除できる）
  const form = document.querySelector("form[data-once]");
  if (form) {
    const button = form.querySelector("[data-busy]");
    const status = form.querySelector("[data-busy-status]");
    const label = button.textContent;
    let timer;
    const release = () => {
      clearTimeout(timer);
      delete form.dataset.sent;
      button.removeAttribute("aria-disabled");
      button.textContent = label;
      status.textContent = "";
    };
    form.addEventListener("submit", (event) => {
      if (form.dataset.sent) return event.preventDefault();
      form.dataset.sent = "1";
      button.setAttribute("aria-disabled", "true");
      button.textContent = status.textContent = button.dataset.busy;
      timer = setTimeout(release, 20000);
    });
    // 支払い画面から「戻る」で戻った時
    window.addEventListener("pageshow", release);

    const [first, second] = [form.elements.email, form.elements.email2];
    const error = document.getElementById("email2-error");
    const clean = (input) => input.value.normalize("NFKC").replace(/\s/g, "").replace(/。/g, ".").toLowerCase();
    const compare = () => {
      const differs = Boolean(clean(first) && clean(second) && clean(first) !== clean(second));
      error.textContent = differs ? "2つのメールアドレスが違います。見比べて、違うほうを直してください。" : "";
      if (differs) second.setAttribute("aria-invalid", "true");
      else second.removeAttribute("aria-invalid");
    };
    first.addEventListener("change", compare);
    second.addEventListener("change", compare);
  }

  // B06: 「戻る」で支払う前の表示がそのまま出た時は、取り直す
  window.addEventListener("pageshow", (event) => {
    if (event.persisted && document.querySelector("[data-refresh-on-back]")) location.reload();
  });

  // B09: 保存を始めても画面が変わらないので、始めたことを押した行に残し、読み上げにも伝える
  const saved = document.querySelector("[data-save-status]");
  document.querySelectorAll("form[data-save]").forEach((item) =>
    item.addEventListener("submit", () => {
      item.closest("li").querySelector("[data-saved]").hidden = false;
      saved.textContent = `写真${item.dataset.save}の保存を始めました。`;
    }),
  );

  // B10: 宛名は画面の中だけで写し、送らない
  const name = document.getElementById("receipt-name");
  if (name) {
    const suffix = document.getElementById("receipt-suffix");
    const show = () => {
      document.querySelector("[data-receipt-name]").textContent = name.value;
      document.querySelector("[data-receipt-suffix]").textContent = suffix.value;
    };
    name.addEventListener("input", show);
    suffix.addEventListener("change", show);
    show();
    const print = document.querySelector("[data-print]");
    print.hidden = false;
    print.addEventListener("click", () => window.print());
  }
})();
