ALTER TABLE qa.model_calls ADD COLUMN detail text CHECK (length(detail) BETWEEN 1 AND 300);
ALTER TABLE qa.researches ADD COLUMN rejection text CHECK (length(rejection) BETWEEN 1 AND 300);

GRANT UPDATE (detail) ON qa.model_calls TO qa_runner;
GRANT UPDATE (rejection) ON qa.researches TO qa_runner;
