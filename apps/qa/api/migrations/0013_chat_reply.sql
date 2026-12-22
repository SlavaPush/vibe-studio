ALTER TABLE qa.attempts
  ADD COLUMN chat_sent integer CHECK (chat_sent IN (0, 1)),
  ADD COLUMN chat_model text CHECK (length(chat_model) BETWEEN 1 AND 100),
  ADD COLUMN chat_response_ms bigint CHECK (chat_response_ms >= 0);

GRANT UPDATE (chat_sent, chat_model, chat_response_ms) ON qa.attempts TO qa_runner;
GRANT SELECT (chat_sent, chat_model, chat_response_ms) ON qa.attempts TO qa_api;
