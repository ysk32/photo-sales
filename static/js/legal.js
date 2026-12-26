// A14 公開ページの文面。空の項目に「ひな形を入れる」を付け、埋め残し（【　】）を数えて示す。
for (const template of document.querySelectorAll(".legal-template")) {
  const field = document.getElementById(template.dataset.for);
  if (!field) continue;
  const label = document.querySelector(`label[for="${field.id}"]`).textContent.replace(/[:：（].*$/, "").trim();
  const button = document.createElement("button");
  button.type = "button";
  button.className = "op";
  button.textContent = "ひな形を入れる";
  button.setAttribute("aria-label", `${label}にひな形を入れる`);
  const status = document.createElement("p");
  status.className = "legal-left";
  status.setAttribute("role", "status");
  const box = document.createElement("div");
  box.className = "legal-tools";
  box.append(button, status);
  field.closest(".flex-container, .form-row").after(box);

  const update = () => {
    const left = [...new Set(field.value.match(/【[^】]*】/g) ?? [])];
    button.hidden = field.value.trim() !== "";
    status.textContent = left.length ? `埋める所が残り${left.length}か所: ${left.join("、")}` : "";
  };
  button.addEventListener("click", () => {
    field.value = template.content.textContent.trim();
    field.classList.add("legal-filled");
    update();
    const at = field.value.indexOf("【");
    // 最初に埋める所を選び、そこが見えるようにしてから入力を始める
    field.setSelectionRange(Math.max(at, 0), at < 0 ? 0 : field.value.indexOf("】", at) + 1);
    field.scrollTop = 0;
    field.focus();
  });
  field.addEventListener("input", update);
  update();
}
