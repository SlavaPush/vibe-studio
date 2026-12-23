CHAT_REPLY = "chat-reply"
MISSING = "missing"
RETRY_MISSING = "retry_missing"
INTERRUPTED = "interrupted"
REGISTRY_CHANGED = "Изменилась запись среды в реестре."
INSTANCE_CHANGED = "Изменился instance среды."
COMMIT_CHANGED = "Версия среды отличается от ожидаемой."
UNCONFIRMED = "Не удалось подтвердить версию среды."
UNAVAILABLE = "Среда не подтвердила готовность за 2 минуты ожидания."
EMPTY = "Набор обязательных сценариев пуст."
DIFFERENT_RESULTS = "Попытки дали разные результаты."
DIFFERENT_FAILURES = "Попытки завершились разными нарушениями."
NO_ASSERTION = "Нарушение повторилось, но в отчёте нет assertion_id."
REPEATED = "Ошибка повторилась в двух попытках, дефект не подтверждён."
NO_CHAT_RETRY = "Повтор chat-reply выполняется только после нарушения критерия, второе сообщение не отправлено."


def required(checks):
    return [check["scenario_id"] for check in checks if check["selection"] == "required"]


def available(checks, selected, generated, known):
    return {
        check["scenario_id"] for check in checks if check["selection"] == "required" and (
            check["scenario_id"] == selected and generated or check["has_test"] and check["scenario_id"] in known
        )
    }


def union(*groups):
    return list(dict.fromkeys(reason for group in groups for reason in group))


def version(observations, expected):
    stale = []
    if any(item["commit"] and item["commit"] != expected for item in observations):
        stale.append(COMMIT_CHANGED)
    if len({item["instance"] for item in observations if item["instance"]}) > 1:
        stale.append(INSTANCE_CHANGED)
    unconfirmed = [UNCONFIRMED] if any(item.get("error") or not item["commit"] for item in observations) else []
    return stale, unconfirmed


def stops(attempt):
    return attempt["result"] == "stale" or not {UNCONFIRMED, UNAVAILABLE}.isdisjoint(attempt["reasons"])


def retry_allowed(scenario, attempt):
    if attempt["status"] != "finished" or attempt["number"] != 1 or attempt["result"] not in ("failed", "blocked") \
            or stops(attempt):
        return False
    return scenario != CHAT_REPLY or (
        attempt["result"] == "failed" and attempt["category"] == "assertion" and bool(attempt["assertion_id"])
    )


def single(attempt):
    result = attempt["result"]
    if result == "failed":
        result = "blocked"
    elif result == "blocked" and attempt["omission"]:
        result = attempt["omission"]
    category = attempt["category"]
    return result, "unknown" if category == "assertion" else category


def signature(attempt):
    if attempt["result"] != "failed":
        return (attempt["result"],)
    assertion = attempt["assertion_id"] if attempt["category"] == "assertion" else None
    return "failed", attempt["category"], assertion or None


def outcome(scenario, result, category, flaky, reasons):
    return {"scenario_id": scenario, "result": result, "category": category, "flaky": flaky, "reasons": reasons}


def scenario_result(scenario, attempts, *, finished, present=True, blocking=True):
    done = sorted((item for item in attempts if item["status"] == "finished"), key=lambda item: item["number"])
    if not done:
        if not finished:
            return None
        if present:
            return outcome(scenario, MISSING, None, False, [MISSING])
        if blocking:
            return outcome(scenario, MISSING, None, False, [MISSING, f"Нет теста: {scenario}."])
        return outcome(scenario, MISSING, None, False, [f"Нет теста, проверка не обязательна: {scenario}."])
    first, last = done[0], done[-1]
    if len(done) == 1:
        retry = retry_allowed(scenario, first)
        if retry and not finished:
            return None
        note = []
        if retry:
            note = [RETRY_MISSING]
        elif scenario == CHAT_REPLY and first["result"] in ("failed", "blocked") and not stops(first):
            note = [NO_CHAT_RETRY]
        return outcome(scenario, *single(first), False, union(first["reasons"], note))
    reasons = union(first["reasons"], last["reasons"])
    different = signature(first) != signature(last)
    if any(item["result"] == "stale" for item in done):
        return outcome(scenario, "stale", "environment", different, reasons)
    if any(stops(item) or INTERRUPTED in item["reasons"] for item in done):
        return outcome(scenario, "blocked", "environment", different, reasons)
    if different:
        note = DIFFERENT_FAILURES if first["result"] == last["result"] == "failed" else DIFFERENT_RESULTS
        return outcome(scenario, "blocked", "unknown", True, union(reasons, [note]))
    if first["result"] == "passed":
        return outcome(scenario, "passed", None, False, reasons)
    if first["result"] == "failed":
        if first["category"] == "assertion" and first["assertion_id"]:
            confirmed = f"Утверждение {first['assertion_id']} нарушено в двух попытках."
            return outcome(scenario, "failed", "product", False, union(reasons, [confirmed]))
        note = NO_ASSERTION if first["category"] == "assertion" else REPEATED
        return outcome(scenario, "blocked", single(first)[1], False, union(reasons, [note]))
    omission = first["omission"] if first["omission"] == last["omission"] else None
    category = first["category"] if first["category"] == last["category"] else "unknown"
    return outcome(scenario, omission or "blocked", category, False, reasons)


def results(checks, attempts, *, finished, present, blocking):
    rows = []
    for scenario in required(checks):
        own = [item for item in attempts if item["scenario_id"] == scenario]
        row = scenario_result(scenario, own, finished=finished, present=scenario in present,
                              blocking=scenario in blocking)
        if row:
            rows.append(row)
    return rows


def conclude(checks, attempts, *, present, blocking, observations, expected):
    rows = results(checks, attempts, finished=True, present=present, blocking=blocking)
    tried = {item["scenario_id"] for item in attempts}
    considered = [row for row in rows if row["scenario_id"] in present or row["scenario_id"] in blocking
                  or row["scenario_id"] in tried]
    stale, unconfirmed = version(observations, expected)
    reasons = union(stale, unconfirmed, [] if considered else [EMPTY],
                    *(row["reasons"] for row in rows if row["result"] != "passed"))
    values = {row["result"] for row in considered}
    if stale or "stale" in values:
        return "stale", reasons
    if not considered or unconfirmed or values - {"passed", "failed"} or any(row["flaky"] for row in considered):
        return "blocked", reasons
    return "fail" if "failed" in values else "pass", reasons
