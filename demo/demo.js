"use strict";
const el = (id) => document.getElementById(id);
const show = (id, value) => {
  el(id).textContent = value;
};
const cases = document.querySelectorAll("[data-case]");
let scenario = "history";
let phase = "inspect";
const ipv4 = (s) =>
  s.split(".").length === 4 &&
  s
    .split(".")
    .every((n) => /^(0|[1-9][0-9]{0,2})$/.test(n) && Number(n) <= 255);

function timeline(minutes, threshold, alerts) {
  const list = el("timeline");
  list.hidden = !alerts;
  list.replaceChildren();
  if (!alerts) return;
  const events = [
    [threshold - 1, "Проблема · рабочей замены нет"],
    [2 * threshold - 1, "Доступна разовая замена"],
    [3 * threshold - 1, "Замена снова недоступна"],
    [3 * threshold, "Основной IP снова отвечает"],
  ];
  for (const [step, message] of events) {
    const total = 9 * 60 + step * minutes;
    const days = Math.floor(total / 1440);
    const time = [Math.floor(total / 60) % 24, total % 60]
      .map((n) => String(n).padStart(2, "0"))
      .join(":");
    const row = document.createElement("li");
    const stamp = document.createElement("strong");
    stamp.textContent = time + (days ? " (+" + days + " дн.)" : "");
    row.append(stamp, document.createTextNode(message));
    list.append(row);
  }
}

function render() {
  const [rawHost, current, backup] = ["domain", "current", "backup"].map((id) =>
    el(id).value.trim(),
  );
  const host = rawHost.toLowerCase().replace(/\.$/, "");
  const source = el("source").value;
  const publicOnly = source === "public";
  const a = publicOnly ? "192.0.2.11" : current;
  const b = publicOnly ? "192.0.2.12" : backup;
  el("addresses").hidden = publicOnly;
  const minutes = el("interval").valueAsNumber;
  const alerts = el("alerts").checked;
  el("threshold-row").hidden = !alerts;
  const threshold = el("threshold").valueAsNumber;
  const validName =
    host.includes(".") &&
    !/\.\d+$/.test(host) &&
    /[a-z]/i.test(host) &&
    host
      .split(".")
      .every((part) => /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/i.test(part));
  const privateName = /\.(local|lan|internal|home\.arpa)$/.test(host);
  show(
    "privacy",
    source === "manual"
      ? "HA использует ваш список без публичного поиска."
      : publicOnly || source === "mixed"
        ? "В HA Google и Cloudflare могут получить имя " +
          (validName && !privateName ? host : "сайта") +
          ". " +
          (publicOnly
            ? "В демо использованы вымышленные IP."
            : "Сначала проверяются ручные IP.")
        : "",
  );
  const error =
    privateName && source !== "manual"
      ? "Для внутреннего имени выберите «Только вручную»."
      : !validName
        ? "Для примера используйте домен вида media.example.org без пути."
        : !ipv4(a) || !ipv4(b) || a === b
          ? "Укажите два разных IPv4, например 10.0.0.11 и 10.0.0.12."
          : !Number.isInteger(minutes) || minutes < 5 || minutes > 1440
            ? "Введите целое число от 5 до 1440."
            : alerts &&
                (!Number.isInteger(threshold) ||
                  threshold < 1 ||
                  threshold > 10)
              ? "Введите порог от 1 до 10 проверок."
              : "";
  show("error", error);
  el("invalid").hidden = !error;
  el("result").hidden = Boolean(error);
  cases.forEach((btn) =>
    btn.setAttribute("aria-pressed", btn.dataset.case === scenario),
  );
  if (error) return;
  const past = scenario === "history";
  el("history-panel").hidden = !past;
  const reserve = scenario === "reserve";
  const incident = scenario === "incident";
  const tested = phase === "tested";
  el("test-reserve").hidden = !reserve || source !== "manual" || tested;
  el("timeline").hidden = true;
  const automatic = phase === "auto";
  const done = phase === "done" || (automatic && scenario === "fail");
  const auth = scenario === "auth";
  const checking = phase === "inspect";
  const paused = scenario === "paused";
  const offer = scenario === "fail" && !done;
  const [status, reason, alert] = done
    ? [
        "updated",
        "Замена подтверждена. В модели DNS вернул новый IP, сайт открылся с HA. Устройство может помнить прежний адрес.",
        (automatic ? "Автозапись" : "Разовая замена") +
          " · тайм-аут страницы. DNS проверен, настройки сохранены.",
      ]
    : {
        history: [
          "healthy",
          "В 08:00 сайт снова доступен. В HA откройте «Настроить → Последнее изменение DNS».",
          "",
        ],
        reserve: [
          "healthy",
          source !== "manual"
            ? "Проверка запаса доступна только при источнике «Только вручную» и лимите 1."
            : tested
              ? "На запасном IP страница открылась, но файл вернул HTTP 404. Проверьте путь к файлу. Основной адрес и статус датчика не изменились."
              : "Основной адрес работает. Запустите ручную проверку второго IP без изменения DNS.",
          "Проверка запаса не вызывает оповещений.",
        ],
        incident: [
          "healthy",
          "Пример с 09:00. Сначала недоступны оба адреса. Затем запасной появляется и исчезает. Каждая ситуация держится ровно до порога оповещения. На следующей проверке основной IP восстанавливается.",
          "Сообщения за один сбой",
        ],
        ok: [
          "healthy",
          "С HA сайт доступен. Если на устройстве он не открывается, проверьте кэш, частный DNS и IPv6.",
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
        auth: [
          "invalid_auth",
          "Роутер отклонил вход. В HA откройте запрос повторной авторизации. После проверки входа и чтения обновится только этот домен. Если автозапись была включена, она возобновится с учётом блокировок.",
          "Нужна повторная авторизация.",
        ],
        paused: [
          "rollback_failed",
          "Предыдущая попытка записи завершилась сбоем. Откат не подтверждён. Запись для всех доменов роутера остановлена. Сверьте записи и откройте раздел исправлений HA.",
          "Запись остановлена. Проверьте роутер.",
        ],
      }[scenario];
  show("host", host);
  show("status", status);
  show("dns", paused || auth ? "Неизвестен" : done ? b : a);
  show("next", offer ? b : "Нет");
  show("first", a);
  show("second", b);
  show(
    "probe1",
    paused || auth || done
      ? "Нет проверки"
      : scenario === "ok" || reserve || incident
        ? "HTTP 200"
        : "Тайм-аут",
  );
  show(
    "probe2",
    tested
      ? "Файл · HTTP 404"
      : paused || auth || reserve || incident || scenario === "ok"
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
  const blocked = past || auth || paused || reserve || incident;
  const canAuto = scenario === "fail" || scenario === "ok";
  el("decisions").hidden = !checking || blocked;
  el("automatic").hidden = el("warning").hidden = !canAuto;
  el("again").hidden = checking || phase === "review" || tested;
  el("recover").hidden = !auth;
  show(
    "mode",
    blocked
      ? "Пример для уже добавленного домена."
      : checking
        ? "Просмотр без записи. Уведомления при просмотре не отправляются."
        : automatic
          ? "Автозапись включена в демо."
          : "Наблюдение · автозапись выключена.",
  );
  if (alerts && checking && !blocked)
    show("notice", "После добавления · " + el("notice").textContent);
  if (reserve) {
    show("mode", "Проверка с узла HA · без записи на роутере");
    show("notice", "Ручная проверка запаса не меняет счётчик уведомлений.");
  }
  if (incident) {
    show("mode", "Вверху показан итог после восстановления.");
    show(
      "notice",
      alerts
        ? "Уведомления за один сбой"
        : "Включите уведомления в форме, чтобы увидеть время сообщений.",
    );
    timeline(minutes, threshold, alerts);
  }
  if (past) {
    show("dns", b);
    show("probe1", "Нет проверки");
    show(
      "mode",
      el("history-type").value === "rollback"
        ? "После успешной проверки счётчик снова равен нулю."
        : "Пример для домена с автозаписью.",
    );
    const message = renderHistory(a, b);
    show(
      "notice",
      alerts
        ? "Пример уведомления · " + message
        : "Включите уведомления в форме, чтобы увидеть пример сообщения.",
    );
  }
  el("result").dataset.status = status;
  for (const id of ["probe1", "probe2"]) {
    const probe = el(id);
    probe.dataset.outcome =
      probe.textContent === "HTTP 200"
        ? "success"
        : probe.textContent === "Тайм-аут" || probe.textContent.includes("404")
          ? "timeout"
          : "idle";
  }
  el("apply").hidden = !offer || phase !== "observe";
  el("review").hidden = !offer || phase !== "review";
  show(
    "diff",
    "Удалить " + a + " · Добавить " + b + ". Автозапись останется выключенной.",
  );
}
function renderHistory(a, b) {
  const kind = el("history-type").value;
  const log = el("history-log");
  log.replaceChildren();
  function entry(title, route, detail, reverted = false) {
    const item = document.createElement("div");
    if (reverted) item.className = "reverted";
    for (const [tag, text] of [
      ["strong", title],
      ["samp", route],
      ["span", detail],
    ]) {
      const line = document.createElement(tag);
      line.textContent = text;
      item.append(line);
    }
    log.append(item);
  }
  const reason =
    kind === "policy"
      ? "Исправный IP исчез из списка. Включено следование списку."
      : "Тайм-аут страницы.";
  const success = reason + " DNS проверен, настройки сохранены.";
  const rollback =
    "Тайм-аут страницы. Ответ DNS не совпал с ожидаемым. Откат подтверждён. Откатов подряд — 3.";
  if (kind === "rollback") {
    entry(
      "06:30 · Последняя попытка",
      b + " → " + a,
      "Автозапись · " + rollback + " Остался " + b + ".",
      true,
    );
  }
  entry(
    "03:15 · Последнее сохранение",
    a + " → " + b,
    "Автозапись · " + success,
  );
  return "Автозапись · " + (kind === "rollback" ? rollback : success);
}
el("history-type").onchange = () => change();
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
el("test-reserve").onclick = () => {
  change("tested");
  el("host").focus();
};
el("apply").onclick = () => {
  change("review");
  el("confirm").focus();
};
el("recover").onclick = () => {
  scenario = "ok";
  change("observe");
  el("host").focus();
};
el("monitor").onclick = () => {
  change("observe");
  el(el("apply").hidden ? "host" : "apply").focus();
};
el("automatic").onclick = () => {
  change("auto");
  el("host").focus();
};
el("again").onclick = () => {
  change();
  el("host").focus();
};
el("cancel").onclick = () => {
  change("observe");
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
  el("source").value = "manual";
  el("history-type").value = "timeout";
  scenario = "history";
  change();
};
render();
