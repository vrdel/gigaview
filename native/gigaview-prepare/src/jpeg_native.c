#include <setjmp.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <jpeglib.h>

struct gp_jpeg_error_mgr {
  struct jpeg_error_mgr pub;
  jmp_buf setjmp_buffer;
  char message[JMSG_LENGTH_MAX];
};

struct gp_jpeg_image {
  unsigned char* data;
  size_t len;
  unsigned int width;
  unsigned int height;
};

static void gp_jpeg_error_exit(j_common_ptr cinfo) {
  struct gp_jpeg_error_mgr* err = (struct gp_jpeg_error_mgr*)cinfo->err;
  (*cinfo->err->format_message)(cinfo, err->message);
  longjmp(err->setjmp_buffer, 1);
}

int gp_jpeg_get_size_file(const char* path, unsigned int* width, unsigned int* height) {
  FILE* file = fopen(path, "rb");
  if (!file) {
    return 0;
  }

  struct jpeg_decompress_struct cinfo;
  struct gp_jpeg_error_mgr jerr;
  memset(&cinfo, 0, sizeof(cinfo));

  cinfo.err = jpeg_std_error(&jerr.pub);
  jerr.pub.error_exit = gp_jpeg_error_exit;

  if (setjmp(jerr.setjmp_buffer)) {
    jpeg_destroy_decompress(&cinfo);
    fclose(file);
    return 0;
  }

  jpeg_create_decompress(&cinfo);
  jpeg_stdio_src(&cinfo, file);
  jpeg_read_header(&cinfo, TRUE);

  *width = cinfo.image_width;
  *height = cinfo.image_height;

  jpeg_destroy_decompress(&cinfo);
  fclose(file);
  return 1;
}

int gp_jpeg_decode_file(const char* path, unsigned int scale_denom, struct gp_jpeg_image* out) {
  FILE* file = fopen(path, "rb");
  if (!file) {
    return 0;
  }

  struct jpeg_decompress_struct cinfo;
  struct gp_jpeg_error_mgr jerr;
  memset(&cinfo, 0, sizeof(cinfo));
  memset(out, 0, sizeof(*out));

  cinfo.err = jpeg_std_error(&jerr.pub);
  jerr.pub.error_exit = gp_jpeg_error_exit;

  if (setjmp(jerr.setjmp_buffer)) {
    jpeg_destroy_decompress(&cinfo);
    fclose(file);
    if (out->data) {
      free(out->data);
      memset(out, 0, sizeof(*out));
    }
    return 0;
  }

  jpeg_create_decompress(&cinfo);
  jpeg_stdio_src(&cinfo, file);
  jpeg_read_header(&cinfo, TRUE);

  cinfo.scale_num = 1;
  cinfo.scale_denom = scale_denom;
  cinfo.out_color_space = JCS_RGB;

  jpeg_start_decompress(&cinfo);

  size_t row_stride = (size_t)cinfo.output_width * (size_t)cinfo.output_components;
  size_t len = row_stride * (size_t)cinfo.output_height;
  unsigned char* data = (unsigned char*)malloc(len);
  if (!data) {
    jpeg_destroy_decompress(&cinfo);
    fclose(file);
    return 0;
  }

  while (cinfo.output_scanline < cinfo.output_height) {
    unsigned char* row = data + (size_t)cinfo.output_scanline * row_stride;
    jpeg_read_scanlines(&cinfo, &row, 1);
  }

  out->data = data;
  out->len = len;
  out->width = cinfo.output_width;
  out->height = cinfo.output_height;

  jpeg_finish_decompress(&cinfo);
  jpeg_destroy_decompress(&cinfo);
  fclose(file);
  return 1;
}

int gp_jpeg_decode_file_into(const char* path,
                             unsigned int scale_denom,
                             unsigned char* data,
                             size_t len,
                             unsigned int* width,
                             unsigned int* height) {
  FILE* file = fopen(path, "rb");
  if (!file) {
    return 0;
  }

  struct jpeg_decompress_struct cinfo;
  struct gp_jpeg_error_mgr jerr;
  memset(&cinfo, 0, sizeof(cinfo));

  cinfo.err = jpeg_std_error(&jerr.pub);
  jerr.pub.error_exit = gp_jpeg_error_exit;

  if (setjmp(jerr.setjmp_buffer)) {
    jpeg_destroy_decompress(&cinfo);
    fclose(file);
    return 0;
  }

  jpeg_create_decompress(&cinfo);
  jpeg_stdio_src(&cinfo, file);
  jpeg_read_header(&cinfo, TRUE);

  cinfo.scale_num = 1;
  cinfo.scale_denom = scale_denom;
  cinfo.out_color_space = JCS_RGB;

  jpeg_start_decompress(&cinfo);

  size_t row_stride = (size_t)cinfo.output_width * (size_t)cinfo.output_components;
  size_t required_len = row_stride * (size_t)cinfo.output_height;
  if (len < required_len) {
    jpeg_destroy_decompress(&cinfo);
    fclose(file);
    return 0;
  }

  while (cinfo.output_scanline < cinfo.output_height) {
    unsigned char* row = data + (size_t)cinfo.output_scanline * row_stride;
    jpeg_read_scanlines(&cinfo, &row, 1);
  }

  *width = cinfo.output_width;
  *height = cinfo.output_height;

  jpeg_finish_decompress(&cinfo);
  jpeg_destroy_decompress(&cinfo);
  fclose(file);
  return 1;
}

int gp_jpeg_encode_rgb_mem(const unsigned char* rgb,
                           unsigned int width,
                           unsigned int height,
                           int quality,
                           unsigned char** out_data,
                           unsigned long* out_len) {
  struct jpeg_compress_struct cinfo;
  struct gp_jpeg_error_mgr jerr;
  memset(&cinfo, 0, sizeof(cinfo));
  *out_data = NULL;
  *out_len = 0;

  cinfo.err = jpeg_std_error(&jerr.pub);
  jerr.pub.error_exit = gp_jpeg_error_exit;

  if (setjmp(jerr.setjmp_buffer)) {
    jpeg_destroy_compress(&cinfo);
    if (*out_data) {
      free(*out_data);
      *out_data = NULL;
      *out_len = 0;
    }
    return 0;
  }

  jpeg_create_compress(&cinfo);
  jpeg_mem_dest(&cinfo, out_data, out_len);

  cinfo.image_width = width;
  cinfo.image_height = height;
  cinfo.input_components = 3;
  cinfo.in_color_space = JCS_RGB;

  jpeg_set_defaults(&cinfo);
  jpeg_set_quality(&cinfo, quality, TRUE);
  jpeg_start_compress(&cinfo, TRUE);

  int row_stride = (int)width * 3;
  while (cinfo.next_scanline < cinfo.image_height) {
    JSAMPROW row = (JSAMPROW)&rgb[(size_t)cinfo.next_scanline * (size_t)row_stride];
    jpeg_write_scanlines(&cinfo, &row, 1);
  }

  jpeg_finish_compress(&cinfo);
  jpeg_destroy_compress(&cinfo);
  return 1;
}

int gp_jpeg_encode_rgb_region_mem(const unsigned char* rgb,
                                  unsigned int src_width,
                                  unsigned int left,
                                  unsigned int top,
                                  unsigned int width,
                                  unsigned int height,
                                  int quality,
                                  unsigned char** out_data,
                                  unsigned long* out_len) {
  struct jpeg_compress_struct cinfo;
  struct gp_jpeg_error_mgr jerr;
  memset(&cinfo, 0, sizeof(cinfo));
  *out_data = NULL;
  *out_len = 0;

  cinfo.err = jpeg_std_error(&jerr.pub);
  jerr.pub.error_exit = gp_jpeg_error_exit;

  if (setjmp(jerr.setjmp_buffer)) {
    jpeg_destroy_compress(&cinfo);
    if (*out_data) {
      free(*out_data);
      *out_data = NULL;
      *out_len = 0;
    }
    return 0;
  }

  jpeg_create_compress(&cinfo);
  jpeg_mem_dest(&cinfo, out_data, out_len);

  cinfo.image_width = width;
  cinfo.image_height = height;
  cinfo.input_components = 3;
  cinfo.in_color_space = JCS_RGB;

  jpeg_set_defaults(&cinfo);
  jpeg_set_quality(&cinfo, quality, TRUE);
  jpeg_start_compress(&cinfo, TRUE);

  size_t src_stride = (size_t)src_width * 3;
  size_t start = ((size_t)top * (size_t)src_width + (size_t)left) * 3;
  while (cinfo.next_scanline < cinfo.image_height) {
    JSAMPROW row = (JSAMPROW)&rgb[start + (size_t)cinfo.next_scanline * src_stride];
    jpeg_write_scanlines(&cinfo, &row, 1);
  }

  jpeg_finish_compress(&cinfo);
  jpeg_destroy_compress(&cinfo);
  return 1;
}

void gp_jpeg_free(void* ptr) {
  free(ptr);
}
