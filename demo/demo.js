"use strict";
const el = (id) => document.getElementById(id);
const show = (id, value) => {
  el(id).textContent = value;
};
const cases = document.querySelectorAll("[data-case]");
let scenario = "fail";
let phase = "inspect";
const ipv4 = (s) =>
  s.split(".").length === 4 &&
  s
    .split(".")
    .every((n) => /^(0|[1-9][0-9]{0,2})$/.test(n) && Number(n) <= 255);

function render() {
  const [host, a, b] = ["domain", "current", "backup"].map((id) =>
    el(id).value.trim(),
  );
  const minutes = el("interval").valueAsNumber;
  const alerts = el("alerts").checked;
  el("threshold-row").hidden = !alerts;
  const threshold = el("threshold").valueAsNumber;
  const validName =
    host.includes(".") &&
    !ipv4(host) &&
    /[a-z]/i.test(host) &&
    host
      .split(".")
      .every((part) => /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/i.test(part));
  const error = !validName
    ? "Для примера используйте домен вида media.example.org без пути."
    : !ipv4(a) || !ipv4(b) || a === b
      ? "Укажите два разных IPv4, например 10.0.0.11 и 10.0.0.12."
      : !Number.isInteger(minutes) || minutes < 5 || minutes > 1440
        ? "Введите целое число от 5 до 1440."
        : alerts &&
            (!Number.isInteger(threshold) || threshold < 1 || threshold > 10)
          ? "Введите порог от 1 до 10 проверок."
          : "";
  show("error", error);
  el("invalid").hidden = !error;
  el("result").hidden = Boolean(error);
  cases.forEach((btn) =>
    btn.setAttribute("aria-pressed", btn.dataset.case === scenario),
  );
  if (error) return;
  const done = phase === "done";
  const paused = scenario === "paused";
  const offer = scenario === "fail" && !done;
  const [status, reason, alert] = done
    ? [
        "updated",
        "Замена подтверждена. В модели DNS вернул новый IP, сайт открылся с HA. Устройство может помнить прежний адрес.",
        "DNS обновлён.",
      ]
    : {
        ok: [
          "healthy",
          "Первый IP отвечает. При лимите 1 проверка второго адреса не требуется.",
          "При первой успешной проверке сообщения нет.",
        ],
        fail: [
          "proposed",
          "Первый IP не ответил. Второй прошёл проверку. Решение о замене за вами.",
          "Найдена замена.",
        ],
        down: [
          "no_candidate",
          "Рабочей замены нет. Проверьте доступ к сайту с узла HA и путь страницы. DNS остаётся прежним.",
          "Нужна проверка.",
        ],
        paused: [
          "rollback_failed",
          "Предыдущая попытка записи завершилась сбоем. Откат не подтверждён. Запись для всех доменов роутера остановлена. Сверьте записи и откройте раздел исправлений HA.",
          "Запись остановлена. Проверьте роутер.",
        ],
      }[scenario];
  show("host", host);
  show("status", status);
  show("dns", paused ? "Неизвестен" : done ? b : a);
  show("next", offer ? b : "Нет");
  show("first", a);
  show("second", b);
  show(
    "probe1",
    paused || done
      ? "Нет проверки"
      : scenario === "ok"
        ? "HTTP 200"
        : "Тайм-аут",
  );
  show(
    "probe2",
    paused || scenario === "ok"
      ? "Нет проверки"
      : scenario === "down"
        ? "Тайм-аут"
        : "HTTP 200",
  );
  show("reason", reason);
  const delay = minutes * (threshold - 1);
  const timing =
    paused || done
      ? "Сразу · "
      : scenario === "ok"
        ? ""
        : delay === 0
          ? "При первой проверке · "
          : "При сохранении проблемы через " +
            delay +
            " мин после первой ошибки · ";
  show("notice", alerts ? timing + alert : "Уведомления в HA выключены.");
  el("again").hidden = !done;
  el("result").dataset.status = status;
  for (const id of ["probe1", "probe2"]) {
    const probe = el(id);
    probe.dataset.outcome =
      probe.textContent === "HTTP 200"
        ? "success"
        : probe.textContent === "Тайм-аут"
          ? "timeout"
          : "idle";
  }
  el("apply").hidden = !offer || phase !== "inspect";
  el("review").hidden = !offer || phase !== "review";
  show(
    "diff",
    "Удалить " + a + " · Добавить " + b + ". Автозапись останется выключенной.",
  );
}
function change(nextPhase = "inspect") {
  phase = nextPhase;
  render();
}
cases.forEach(
  (btn) =>
    (btn.onclick = () => {
      scenario = btn.dataset.case;
      change();
    }),
);
el("fields").oninput = () => change();
el("apply").onclick = () => {
  change("review");
  el("confirm").focus();
};
el("cancel").onclick = el("again").onclick = () => {
  change();
  el("apply").focus();
};
el("confirm").onclick = () => {
  change("done");
  el("host").focus();
};
el("reset").onclick = () => {
  document.querySelectorAll("input").forEach((input) => {
    if (input.type === "checkbox") input.checked = false;
    else input.value = input.defaultValue;
  });
  scenario = "fail";
  change();
};
render();
