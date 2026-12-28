-- Старым заявкам оставляем прежний номер, включая открытые черновики.
ALTER TABLE submissions ADD COLUMN series_number INTEGER CHECK (series_number > 0);
CREATE UNIQUE INDEX submission_series ON submissions(type, series_number);
ALTER TABLE submissions ADD COLUMN display_number TEXT GENERATED ALWAYS AS (
    CASE WHEN series_number IS NULL THEN printf('KRB-%04d', id)
         WHEN type='news' THEN printf('KRB-Н-%04d', series_number)
         ELSE printf('KRB-И-%04d', series_number) END
) VIRTUAL;
