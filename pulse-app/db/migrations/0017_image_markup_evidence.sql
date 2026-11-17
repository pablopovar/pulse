-- Preserve the image markup observed in the fetched HTML without claiming
-- that markup dimensions equal the intrinsic or rendered asset dimensions.
ALTER TABLE crawl_page ADD COLUMN images_json TEXT NOT NULL DEFAULT '[]';
