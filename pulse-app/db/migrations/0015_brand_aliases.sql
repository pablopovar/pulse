ALTER TABLE client_report_config
ADD COLUMN brand_aliases_json TEXT NOT NULL DEFAULT '[]';
