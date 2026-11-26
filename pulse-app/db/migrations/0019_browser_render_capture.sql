ALTER TABLE domain_crawl_policy
    ADD COLUMN render_mode TEXT NOT NULL DEFAULT 'http'
    CHECK(render_mode IN ('http','auto','browser'));

ALTER TABLE resource_outcome
    ADD COLUMN capture_method TEXT NOT NULL DEFAULT 'http';

ALTER TABLE resource_outcome
    ADD COLUMN capture_metadata_json TEXT NOT NULL DEFAULT '{}';
