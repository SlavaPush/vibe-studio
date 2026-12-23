from uuid import uuid4

from fastapi.responses import JSONResponse

from app.schemas import ApiError

ERRORS = {
    "invalid_credentials": (401, False, "Неверный логин или пароль."),
    "unauthorized": (401, False, "Сеанс не найден или истёк. Войдите по логину и паролю."),
    "access_unavailable": (503, True, "Проверка доступа временно недоступна. Повторите позже."),
    "rate_limited": (429, True, "Слишком много попыток входа. Повторите позже."),
    "forbidden_origin": (403, False, "Запрос с недопустимого адреса отклонён."),
    "forbidden_not_owner": (403, False, "Действие доступно только автору задачи."),
    "forbidden_not_initiator": (403, False, "Отменить запуск может только его инициатор."),
    "file_withheld": (403, False, "Выдача файла запрещена."),
    "not_found": (404, False, "Объект не найден."),
    "version_mismatch": (409, False, "Версия изменилась. Обновите данные и примите решение заново."),
    "decision_not_allowed": (409, False, "Действие недоступно в текущем состоянии."),
    "idempotency_conflict": (409, False, "Идентификатор действия уже использован для другого запроса."),
    "environment_unavailable": (409, True, "Версия среды не подтверждена. Обновите обзор."),
    "preview_pending": (409, True, "Предварительный просмотр ещё не готов."),
    "file_pending": (409, True, "Проверка файла ещё не завершена."),
    "cursor_invalid": (409, False, "Номер события больше последнего. Загрузите историю заново."),
    "file_expired": (410, False, "Срок хранения файла истёк."),
    "validation_error": (422, False, "Запрос не соответствует схеме."),
    "quota_exceeded": (429, True, "Достигнут суточный предел задач или запусков."),
    "model_limit": (429, False, "Исчерпан лимит обращений или токенов QA Studio."),
    "provider_limit": (429, False, "Исчерпан лимит расходов у провайдера модели."),
    "model_configuration": (503, False, "Проверьте ключ и цену выбранной модели."),
    "model_unavailable": (503, False, "Провайдер отклонил обращение к модели."),
    "invalid_response": (502, False, "Ответ модели не прошёл проверку."),
    "outcome_unknown": (409, False, "Исход обращения неизвестен. До сверки повтор запрещён."),
    "call_in_progress": (409, True, "Прежнее обращение к модели ещё может выполняться. Повторите сверку через три минуты после его начала."),
    "internal_error": (500, True, "Внутренняя ошибка. Повторите тот же запрос."),
    "paid_operations_stopped": (503, False, "Новые платные операции остановлены владельцем."),
}


class Error(Exception):
    def __init__(self, code: str, retry_after: int | None = None):
        self.code = code
        self.operation_id = "op_" + uuid4().hex
        self.retry_after = retry_after

    def response(self):
        status, retryable, message = ERRORS[self.code]
        body = ApiError(code=self.code, message=message, retryable=retryable, operation_id=self.operation_id)
        headers = {"Cache-Control": "no-store"}
        if self.retry_after:
            headers["Retry-After"] = str(self.retry_after)
        return JSONResponse(body.model_dump(), status_code=status, headers=headers)
