/* Synthetic P01 demo only: libjpeg coefficient-domain entropy optimization.
 * stdin is the generated ordinary JPEG; stdout is a new candidate.
 * Not a general-purpose JPEG classifier or production validator. */
#include <stdio.h>
#include <jpeglib.h>

int main(void) {
    struct jpeg_decompress_struct src;
    struct jpeg_compress_struct dst;
    struct jpeg_error_mgr src_err, dst_err;
    jvirt_barray_ptr *coefficients;
    jpeg_saved_marker_ptr marker;

    src.err = jpeg_std_error(&src_err);
    jpeg_create_decompress(&src);
    jpeg_stdio_src(&src, stdin);
    /* The preview validates the allowed APP markers before encoding. */
    for (int app = 0; app <= 2; app++)
        jpeg_save_markers(&src, JPEG_APP0 + app, 0xFFFF);
    if (jpeg_read_header(&src, TRUE) != JPEG_HEADER_OK)
        return 2;
    coefficients = jpeg_read_coefficients(&src);

    dst.err = jpeg_std_error(&dst_err);
    jpeg_create_compress(&dst);
    jpeg_stdio_dest(&dst, stdout);
    jpeg_copy_critical_parameters(&src, &dst);
    dst.optimize_coding = TRUE;
    /* Preserve raw JFIF/EXIF/ICC and their order; do not generate duplicates. */
    dst.write_JFIF_header = FALSE;
    dst.write_Adobe_marker = FALSE;
    jpeg_write_coefficients(&dst, coefficients);
    for (marker = src.marker_list; marker; marker = marker->next)
        jpeg_write_marker(&dst, marker->marker, marker->data, marker->data_length);
    jpeg_finish_compress(&dst);
    jpeg_finish_decompress(&src);
    jpeg_destroy_compress(&dst);
    jpeg_destroy_decompress(&src);
    return (src_err.num_warnings || dst_err.num_warnings) ? 2 : 0;
}
