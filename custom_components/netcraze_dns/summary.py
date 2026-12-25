"""Short, bounded messages built exclusively from known checks and reason codes."""

_REASON = {
    "ok": ("проверка пройдена", "check passed"),
    "timeout": ("тайм-аут", "timeout"),
    "tls_error": ("ошибка TLS", "TLS error"),
    "connection_error": ("ошибка соединения", "connection error"),
    "empty_body": ("пустой ответ", "empty response"),
    "marker_missing": ("контрольный текст не найден", "required text not found"),
    "excluded": ("адрес в исключениях", "address excluded"),
    "protected": ("защищённая запись", "protected record"),
    "dns_error": ("ошибка запроса DNS", "DNS query failed"),
    "dns_mismatch": ("ответ DNS не совпал с записью", "DNS answer did not match"),
    "no_addresses": ("нет адресов для проверки", "no addresses to check"),
    "limit": ("уменьшение лимита", "lower address limit"),
    "follow": ("IP исчез из списка", "IP left the candidate list"),
    "add": ("найден дополнительный IP", "additional IP found"),
    "changed_externally": (
        "запись изменилась во время проверки",
        "record changed during check",
    ),
    "save_failed": ("не удалось подтвердить сохранение", "save could not be confirmed"),
    "write_failed": ("ошибка изменения или сохранения", "update or save failed"),
    "order_changed": (
        "роутер изменил порядок адресов",
        "router changed the address order",
    ),
    "updated": ("замена проверена и сохранена", "change verified and saved"),
    "rollback_failed": ("откат не подтверждён", "rollback not confirmed"),
    "invalid_auth": ("роутер отклонил вход", "router rejected login"),
    "journal_error": ("журнал записи недоступен", "write journal unavailable"),
    "exclusion_error": ("не удалось проверить исключения", "exclusion lookup failed"),
    "router_error": ("ошибка доступа к роутеру", "router access failed"),
}
_ACTION = {
    "healthy": (
        "Замена не нужна. С HA сайт доступен. На устройстве проверьте кэш, частный DNS и IPv6.",
        "Reachable from HA. Check the device cache, private DNS and IPv6.",
    ),
    "proposed": ("Проверьте предложенные адреса.", "Review the proposed addresses."),
    "updated": (
        "Проверьте сайт на устройстве. В кэше ещё может быть прежний IP.",
        "Check the site on the device. It may cache the previous IP.",
    ),
    "no_candidate": (
        "Проверьте сеть HA, путь и список адресов.",
        "Check the HA network, path and candidates.",
    ),
    "protected": (
        "Сверьте ручной список и лимит адресов.",
        "Review manual addresses and the address limit.",
    ),
    "invalid_auth": (
        "Пройдите повторную авторизацию для этого домена в HA.",
        "Reauthenticate this entry in HA.",
    ),
    "dns_mismatch": (
        "Сверьте профиль DNS и строгий режим.",
        "Check the DNS profile and strict mode.",
    ),
    "changed_externally": (
        "Повторите проверку после завершения правок.",
        "Check again after edits are complete.",
    ),
    "rolled_back": (
        "Прежние записи восстановлены. Проверьте DNS и доступность сайта.",
        "Previous records restored. Check DNS and website access.",
    ),
    "check_failed": (
        "Проверьте подключение, DNS и журнал HA.",
        "Check connectivity, DNS and HA logs.",
    ),
}


_HINTS = {
    "marker_missing": (
        "Сверьте контрольный текст в первых 64 КиБ страницы.",
        "Check the required text in the first 64 KiB of the page.",
    ),
    "tls_error": (
        "Проверьте сертификат сайта, имя и время на узле HA.",
        "Check the site certificate, hostname and HA clock.",
    ),
    "excluded": (
        "Сверьте исключения и добавьте разрешённый IP.",
        "Review exclusions and add an allowed address.",
    ),
    "redirect": (
        "Укажите конечный путь без перенаправлений.",
        "Use the final path without redirects.",
    ),
    "asset": (
        "Проверьте путь к файлу и его доступность без входа.",
        "Check the asset path and anonymous access.",
    ),
    "no_addresses": (
        "Задайте IPv4 вручную или проверьте публичный поиск.",
        "Add manual IPv4 addresses or check public discovery.",
    ),
}


def explanation(item, ru):
    reason = item.get("reason", "router_error")
    label = (
        f"HTTP {item['http_status']}"
        if reason == "http_status"
        else _REASON[reason][0 if ru else 1]
    )
    if item.get("stage") == "asset":
        return ("Файл — " if ru else "Asset — ") + label
    return label


def describe(data, ru):
    if data.get("writes_paused") and data.get("reason") != "journal_error":
        return (
            "Запись приостановлена. Откройте «Исправления» в HA."
            if ru
            else "Writes paused. Open Repairs in HA."
        )
    if data.get("strict_retry_paused"):
        return (
            "Повтор замены остановлен. Сверьте строгий режим DNS."
            if ru
            else "Retry paused. Check strict DNS mode."
        )
    if data.get("dns_status") == "error" and data["status"] == "proposed":
        return (
            "Ответ DNS недоступен. Перед подтверждением проверьте DNS роутера."
            if ru
            else "DNS query failed. Check router DNS before confirming."
        )
    if data.get("reason") == "exclusion_error":
        return (
            "Проверьте DNS исключённых доменов."
            if ru
            else "Check DNS for excluded domains."
        )
    if data.get("discovery_incomplete") and data["status"] == "proposed":
        return (
            "Публичный поиск неполный. Повторите проверку перед заменой."
            if ru
            else "Public lookup incomplete. Check again before replacing records."
        )
    if data.get("discovery_incomplete") and data["status"] == "healthy":
        return (
            "Публичный поиск неполный. Доступные IP сохранены."
            if ru
            else "Public lookup incomplete. Reachable IPs kept."
        )
    if data["status"] in ("no_candidate", "proposed"):
        reason = data.get("reason")
        if data.get("http_status") in range(300, 400):
            reason = "redirect"
        elif data.get("http_status") in (401, 403):
            return (
                "Выберите ресурс, доступный без входа."
                if ru
                else "Choose a resource accessible without login."
            )
        elif data.get("http_status") == 404:
            return (
                "Проверьте путь к странице или файлу (404)."
                if ru
                else "Check the page or asset path (404)."
            )
        elif data.get("stage") == "asset" and reason != "tls_error":
            reason = "asset"
        if reason in _HINTS:
            return _HINTS[reason][0 if ru else 1]
    return _ACTION.get(data["status"], _ACTION["check_failed"])[0 if ru else 1]


def details(data, ru):
    roles = {
        "reserve": "запасной" if ru else "reserve",
        "current": "сейчас" if ru else "current",
        "candidate": "кандидат" if ru else "candidate",
        "verify": "после записи" if ru else "after write",
    }
    lines = []
    for check in data.get("_checks", []):
        suffix = f" (×{check['attempts']})" if check["attempts"] > 1 else ""
        lines.append(
            f"- {check['ip']} · {roles[check['role']]} · {explanation(check, ru)}{suffix}"
        )
    return "\n".join(lines) or "—"


def dns_text(data, ru):
    if data.get("dns_ips"):
        return ", ".join(data["dns_ips"])
    return {
        "empty": ("нет A-записей", "no A records"),
        "error": ("ошибка запроса", "query failed"),
        "not_checked": ("нет актуальной проверки", "not checked"),
    }[data["dns_status"]][0 if ru else 1]


_RESERVE_HINTS = {
    "ready": (
        "Запасной IP прошёл проверку с узла HA. Перед заменой адрес проверяется заново.",
        "The reserve passed from HA. It will be checked again before switching.",
    ),
    "missing": (
        "Нет другого разрешённого IPv4. Проверьте ручной список и исключения.",
        "No other allowed IPv4. Review the manual list and exclusions.",
    ),
    "records": (
        "Для проверки нужен один закреплённый IPv4.",
        "Exactly one pinned IPv4 is required.",
    ),
    "primary_failed": (
        "Основной IP не прошёл проверку. Откройте «Проверить без записи» для подбора замены.",
        "The primary failed. Run the read-only check to look for a replacement.",
    ),
    "busy": (
        "Роутер занят другой проверкой. Повторите позже.",
        "Router busy with another check. Try again later.",
    ),
    "timeout": (
        "Проверка не завершилась вовремя. Повторите позже.",
        "The check timed out. Try again later.",
    ),
    "paused": (
        "Запись приостановлена. Откройте «Исправления» в HA.",
        "Writes paused. Open Repairs in HA.",
    ),
    "changed": (
        "Запись изменилась во время проверки. Повторите проверку.",
        "The record changed during the check. Check again.",
    ),
    "unsupported": (
        "Выберите ручной ввод и лимит 1.",
        "Use manual addresses and a limit of one.",
    ),
    "dns_error": (
        "Не удалось запросить DNS роутера. Проверьте его доступность.",
        "Check connectivity to the router DNS server.",
    ),
    "journal_error": (
        "Проверьте доступ HA к журналу записи.",
        "Check HA access to the write journal.",
    ),
    "router_error": (
        "Не удалось прочитать настройки роутера. Проверьте подключение.",
        "Cannot read router settings. Check connectivity.",
    ),
}


def reserve_hint(data, ru):
    status = data["status"]
    if status == "failed":
        return describe(dict(data, status="no_candidate"), ru)
    if status == "exclusion_error":
        return describe(dict(data, reason=status), ru)
    if status in _RESERVE_HINTS:
        return _RESERVE_HINTS[status][0 if ru else 1]
    return describe(data, ru)
