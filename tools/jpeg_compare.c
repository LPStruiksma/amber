#include <stdio.h>
#include <stdlib.h>
#include <jpeglib.h>
#include <string.h>
int main(int argc, char **argv) {
  if (argc != 3) return 2;
  FILE *files[2]; struct jpeg_decompress_struct j[2]; struct jpeg_error_mgr errors[2]; jvirt_barray_ptr *arrays[2];
  for(int n=0;n<2;n++) {
    files[n]=fopen(argv[n+1],"rb"); if(!files[n]) return 2;
    j[n].err=jpeg_std_error(&errors[n]); jpeg_create_decompress(&j[n]); jpeg_stdio_src(&j[n],files[n]);
    if(jpeg_read_header(&j[n],TRUE)!=JPEG_HEADER_OK) return 2;
    arrays[n]=jpeg_read_coefficients(&j[n]);
  }
  if(j[0].image_width!=j[1].image_width || j[0].image_height!=j[1].image_height || j[0].num_components!=j[1].num_components || j[0].data_precision!=j[1].data_precision || j[0].jpeg_color_space!=j[1].jpeg_color_space) return 1;
  unsigned long long blocks=0,coeffs=0;
  for(int i=0;i<j[0].num_components;i++) {
    jpeg_component_info *a=&j[0].comp_info[i], *b=&j[1].comp_info[i];
    if(a->component_id!=b->component_id || a->h_samp_factor!=b->h_samp_factor || a->v_samp_factor!=b->v_samp_factor || a->width_in_blocks!=b->width_in_blocks || a->height_in_blocks!=b->height_in_blocks || !a->quant_table || !b->quant_table || memcmp(a->quant_table->quantval,b->quant_table->quantval,sizeof(a->quant_table->quantval))) return 1;
    for(JDIMENSION y=0;y<a->height_in_blocks;y++) {
      JBLOCKARRAY x=(*j[0].mem->access_virt_barray)((j_common_ptr)&j[0],arrays[0][i],y,1,FALSE);
      JBLOCKARRAY z=(*j[1].mem->access_virt_barray)((j_common_ptr)&j[1],arrays[1][i],y,1,FALSE);
      for(JDIMENSION k=0;k<a->width_in_blocks;k++) {
        if(memcmp(x[0][k],z[0][k],sizeof(JBLOCK))) return 1;
        blocks++; coeffs+=DCTSIZE2;
      }
    }
  }
  for(int n=0;n<2;n++){jpeg_finish_decompress(&j[n]); if(errors[n].num_warnings) return 2; jpeg_destroy_decompress(&j[n]); fclose(files[n]);}
  printf("blocks=%llu coefficients=%llu equal=yes\n",blocks,coeffs); return 0;
}
