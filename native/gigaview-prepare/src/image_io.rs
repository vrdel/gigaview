use std::ffi::CString;
use std::os::raw::{c_char, c_int, c_uint, c_ulong, c_void};
use std::path::Path;
use std::slice;

use anyhow::{anyhow, bail, Context, Result};
use image::io::Reader as ImageReader;
use image::{DynamicImage, GenericImageView, RgbImage};

extern "C" {
    fn gp_jpeg_get_size_file(path: *const c_char, width: *mut c_uint, height: *mut c_uint)
        -> c_int;
    fn gp_jpeg_decode_file_into(
        path: *const c_char,
        scale_denom: c_uint,
        data: *mut u8,
        len: usize,
        width: *mut c_uint,
        height: *mut c_uint,
    ) -> c_int;
    fn gp_jpeg_encode_rgb_region_mem(
        rgb: *const u8,
        src_width: c_uint,
        left: c_uint,
        top: c_uint,
        width: c_uint,
        height: c_uint,
        quality: c_int,
        out_data: *mut *mut u8,
        out_len: *mut c_ulong,
    ) -> c_int;
    fn gp_jpeg_free(ptr: *mut c_void);
}

pub fn image_dimensions(path: &str) -> Result<(u32, u32)> {
    if is_jpeg_path(path) {
        jpeg_dimensions(path)
    } else {
        let image =
            open_image_no_limits(path).with_context(|| format!("could not decode {path}"))?;
        Ok(image.dimensions())
    }
}

pub fn load_rgb_image(path: &str) -> Result<RgbImage> {
    if is_jpeg_path(path) {
        return decode_jpeg_native_scaled(path, 1);
    }

    Ok(open_image_no_limits(path)
        .with_context(|| format!("could not decode {path}"))?
        .to_rgb8())
}

pub fn load_jpeg_native_downscaled(path: &str, scale: i32) -> Result<Option<RgbImage>> {
    if !is_jpeg_path(path) {
        return Ok(None);
    }

    let Some(scale_denom) = native_jpeg_scale_denom(scale) else {
        return Ok(None);
    };

    decode_jpeg_native_scaled(path, scale_denom).map(Some)
}

pub fn encode_jpeg_region_native(
    image: &RgbImage,
    left: u32,
    top: u32,
    width: u32,
    height: u32,
    jpeg_quality: u8,
) -> Result<Vec<u8>> {
    let mut out_data = std::ptr::null_mut();
    let mut out_len: c_ulong = 0;
    let ok = unsafe {
        gp_jpeg_encode_rgb_region_mem(
            image.as_raw().as_ptr(),
            image.width(),
            left,
            top,
            width,
            height,
            jpeg_quality as c_int,
            &mut out_data,
            &mut out_len,
        )
    };
    if ok == 0 {
        bail!("native JPEG tile encoding failed");
    }

    let bytes = unsafe {
        let slice = slice::from_raw_parts(out_data, out_len as usize);
        let bytes = slice.to_vec();
        gp_jpeg_free(out_data.cast());
        bytes
    };
    Ok(bytes)
}

pub fn resize_nearest(src: &RgbImage, width: u32, height: u32) -> RgbImage {
    let src_width = src.width() as usize;
    let src_height = src.height() as usize;
    let width = width as usize;
    let height = height as usize;
    let src_data = src.as_raw();
    let mut dst_data = vec![0; width * height * 3];

    for y in 0..height {
        let src_y = y * src_height / height;
        for x in 0..width {
            let src_x = x * src_width / width;
            let src_offset = (src_y * src_width + src_x) * 3;
            let dst_offset = (y * width + x) * 3;
            dst_data[dst_offset..dst_offset + 3]
                .copy_from_slice(&src_data[src_offset..src_offset + 3]);
        }
    }

    RgbImage::from_raw(width as u32, height as u32, dst_data)
        .expect("nearest-neighbor resize produced invalid RGB buffer")
}

fn open_image_no_limits(path: &str) -> Result<DynamicImage> {
    let mut reader =
        ImageReader::open(path).with_context(|| format!("could not open image file {path}"))?;
    reader.no_limits();
    reader.decode().map_err(Into::into)
}

fn jpeg_dimensions(path: &str) -> Result<(u32, u32)> {
    let path = CString::new(path).context("image path contains an interior NUL byte")?;
    let mut width = 0;
    let mut height = 0;
    let ok = unsafe { gp_jpeg_get_size_file(path.as_ptr(), &mut width, &mut height) };
    if ok == 0 {
        bail!("could not read JPEG dimensions");
    }
    Ok((width, height))
}

fn decode_jpeg_native_scaled(path: &str, scale_denom: u32) -> Result<RgbImage> {
    let (expected_width, expected_height) = jpeg_dimensions(path)?;
    let expected_width = ceil_div_u32(expected_width, scale_denom).max(1);
    let expected_height = ceil_div_u32(expected_height, scale_denom).max(1);
    let len = expected_width as usize * expected_height as usize * 3;
    let mut data = vec![0; len];

    let path = CString::new(path).context("image path contains an interior NUL byte")?;
    let mut width = 0;
    let mut height = 0;
    let ok = unsafe {
        gp_jpeg_decode_file_into(
            path.as_ptr(),
            scale_denom,
            data.as_mut_ptr(),
            data.len(),
            &mut width,
            &mut height,
        )
    };
    if ok == 0 {
        bail!("could not decode JPEG with native libjpeg");
    }

    let actual_len = width as usize * height as usize * 3;
    data.truncate(actual_len);

    RgbImage::from_raw(width, height, data)
        .ok_or_else(|| anyhow!("native JPEG decoder returned invalid RGB dimensions"))
}

fn native_jpeg_scale_denom(scale: i32) -> Option<u32> {
    match scale {
        0..=3 => Some(1u32 << scale),
        _ => None,
    }
}

pub fn is_jpeg_path(path: &str) -> bool {
    matches!(
        Path::new(path)
            .extension()
            .and_then(|ext| ext.to_str())
            .map(|ext| ext.to_ascii_lowercase()),
        Some(ext) if ext == "jpg" || ext == "jpeg"
    )
}

fn ceil_div_u32(a: u32, b: u32) -> u32 {
    (a + b - 1) / b
}
