use anyhow::{anyhow, Result};
use rusqlite::{params, Connection};

use crate::image_io::{
    encode_jpeg_region_native, is_jpeg_path, load_jpeg_native_downscaled, load_rgb_image,
    resize_nearest,
};
use crate::model::{FileEntry, TILE_SIZE};

pub struct TileRecord {
    file_id: i64,
    scale: i32,
    x: u32,
    y: u32,
    width: u32,
    height: u32,
    jpeg_bytes: Vec<u8>,
}

pub fn generate_tiles(entry: &FileEntry, jpeg_quality: u8) -> Result<Vec<TileRecord>> {
    let path = entry
        .url
        .stdio_name()
        .ok_or_else(|| anyhow!("only local file URLs are supported for tile generation"))?;
    let is_jpeg = is_jpeg_path(path);
    let mut surface = None;

    let max_scale = entry.thumbnail_scale();
    let mut tiles = Vec::new();
    for scale in 0..=max_scale {
        let target_width = ceil_div_u32(entry.width, pow2_u32(scale)).max(1);
        let target_height = ceil_div_u32(entry.height, pow2_u32(scale)).max(1);

        if is_jpeg {
            if let Some(decoded) = load_jpeg_native_downscaled(path, scale)? {
                surface = Some(decoded);
            }
        }

        if surface.is_none() {
            surface = Some(load_rgb_image(path)?);
        }

        let needs_resize = {
            let image = surface
                .as_ref()
                .expect("tile generation initialized the source image");
            image.width() != target_width || image.height() != target_height
        };
        if needs_resize {
            let image = surface
                .as_ref()
                .expect("tile generation initialized the source image");
            surface = Some(resize_nearest(image, target_width, target_height));
        }

        let surface = surface
            .as_ref()
            .expect("tile generation initialized the source image");
        let tile_count_x = ceil_div_u32(surface.width(), TILE_SIZE);
        let tile_count_y = ceil_div_u32(surface.height(), TILE_SIZE);
        for y in 0..tile_count_y {
            for x in 0..tile_count_x {
                let left = x * TILE_SIZE;
                let top = y * TILE_SIZE;
                let width = (surface.width() - left).min(TILE_SIZE);
                let height = (surface.height() - top).min(TILE_SIZE);
                let jpeg_bytes =
                    encode_jpeg_region_native(&surface, left, top, width, height, jpeg_quality)?;
                tiles.push(TileRecord {
                    file_id: entry.file_id,
                    scale,
                    x,
                    y,
                    width,
                    height,
                    jpeg_bytes,
                });
            }
        }
    }

    Ok(tiles)
}

pub fn store_tiles(conn: &mut Connection, tiles: Vec<TileRecord>) -> Result<usize> {
    let count = tiles.len();
    let tx = conn.transaction()?;
    for tile in tiles {
        store_tile(&tx, tile)?;
    }
    tx.commit()?;
    Ok(count)
}

fn store_tile(conn: &Connection, tile: TileRecord) -> Result<()> {
    conn.execute(
        "
        INSERT INTO tiles (file_id, scale, x, y, width, height, jpeg_bytes)
        VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)
        ON CONFLICT(file_id, scale, x, y) DO UPDATE SET
          width = excluded.width,
          height = excluded.height,
          jpeg_bytes = excluded.jpeg_bytes
        ",
        params![
            tile.file_id,
            tile.scale,
            tile.x as i64,
            tile.y as i64,
            tile.width as i64,
            tile.height as i64,
            tile.jpeg_bytes,
        ],
    )?;
    Ok(())
}

fn pow2_u32(scale: i32) -> u32 {
    1u32 << scale
}

fn ceil_div_u32(a: u32, b: u32) -> u32 {
    (a + b - 1) / b
}
