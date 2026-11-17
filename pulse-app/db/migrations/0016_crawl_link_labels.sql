-- Preserve the visible/accessibility label observed on each hyperlink edge.
ALTER TABLE crawl_link ADD COLUMN anchor_text TEXT NOT NULL DEFAULT '';
