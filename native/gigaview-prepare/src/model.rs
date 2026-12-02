use crate::url::GigaviewUrl;

pub const TILE_SIZE: u32 = 256;

#[derive(Clone, Debug)]
pub struct FileEntry {
    pub file_id: i64,
    pub url: GigaviewUrl,
    pub size_bytes: i64,
    pub mtime_ns: i64,
    pub width: u32,
    pub height: u32,
    pub image_format: String,
}

impl FileEntry {
    pub fn thumbnail_scale(&self) -> i32 {
        let mut s = self.width.max(self.height);
        let mut scale = 0;
        while s > TILE_SIZE {
            s /= 2;
            scale += 1;
        }
        scale
    }

    pub fn has_same_source_metadata(&self, other: &Self) -> bool {
        self.size_bytes == other.size_bytes
            && self.mtime_ns == other.mtime_ns
            && self.width == other.width
            && self.height == other.height
            && self.image_format == other.image_format
    }
}
