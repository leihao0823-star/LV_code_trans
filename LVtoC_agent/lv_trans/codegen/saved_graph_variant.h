/* Bounded native LabVIEW 2020 Variant decoder. Unsupported schemas fail closed. */
#ifndef LV_SAVED_GRAPH_VARIANT_V1
#define LV_SAVED_GRAPH_VARIANT_V1
typedef struct { const unsigned char *data; size_t size, at; int invalid; } sg_reader;
typedef struct sg_layout { int code; const char *label; size_t count; uint32_t extent; struct sg_layout **children; } sg_layout;
static inline sg_value *sg_error(sg_ctx *,int);
static inline sg_value *sg_triplet(sg_ctx *,sg_value *,sg_value *,sg_value *);
static inline int sg_encoding_size(const char *);
static inline sg_value *sg_from_bits(sg_ctx *,uint64_t,const char *);
static inline const unsigned char *sg_take(sg_reader *r,size_t size) {
    const unsigned char *p;if(r->invalid||size>r->size-r->at){r->invalid=1;return NULL;}p=r->data+r->at;r->at+=size;return p;
}
static inline uint64_t sg_read_number(sg_reader *r,size_t size,int little) {
    const unsigned char *p=sg_take(r,size);uint64_t result=0;size_t i;if(!p)return 0;
    for(i=0;i<size;i++)result=(result<<8)|p[little?size-i-1:i];return result;
}
static inline uint32_t sg_compact(sg_reader *r) {uint32_t x=(uint32_t)sg_read_number(r,2,0);return x&0x8000?((x&0x7fff)<<16)|(uint32_t)sg_read_number(r,2,0):x;}
static inline sg_reader sg_descriptor(sg_reader *r,int inner) {
    size_t start=r->at,size=sg_compact(r),used=r->at-start+(inner?4:0);sg_reader result={NULL,0,0,0};
    if(r->invalid||size<used+2){r->invalid=1;result.invalid=1;return result;}result.size=size-used;result.data=sg_take(r,result.size);result.invalid=r->invalid;return result;
}
static inline const char *sg_primitive_name(int code) {
    switch(code){case 2:return "NumInt16";case 3:return "NumInt32";case 5:return "NumUInt8";case 6:return "NumUInt16";case 7:return "NumUInt32";case 9:return "NumFloat32";case 0x21:return "Boolean";default:return NULL;}
}
static inline sg_layout *sg_layout_parse(sg_ctx *,sg_reader,sg_reader *,size_t,unsigned char *,int);
static inline sg_layout *sg_layout_index(sg_ctx *c,size_t index,sg_reader *table,size_t count,unsigned char *active,int depth) {
    sg_layout *layout;if(index>=count||active[index]||depth>64){sg_fail(c,SG_TYPE,"Variant descriptor reference");return NULL;}
    active[index]=1;layout=sg_layout_parse(c,table[index],table,count,active,depth+1);active[index]=0;return layout;
}
static inline sg_layout *sg_layout_parse(sg_ctx *c,sg_reader reader,sg_reader *table,size_t count,unsigned char *active,int depth) {
    int flags=(int)sg_read_number(&reader,1,0),code=(int)sg_read_number(&reader,1,0);sg_layout *r;size_t i,n;
    if(reader.invalid||depth>64){sg_fail(c,SG_TYPE,"Variant descriptor depth or truncation");return NULL;}
    if(code==0xf1){sg_reader inner;if(flags){sg_fail(c,SG_UNSUPPORTED,"Variant typedef flags");return NULL;}(void)sg_read_number(&reader,4,0);n=(size_t)sg_read_number(&reader,4,0);if(n>reader.size-reader.at){sg_fail(c,SG_TYPE,"Variant typedef path");return NULL;}
        for(i=0;i<n&&!reader.invalid;i++){size_t bytes=(size_t)sg_read_number(&reader,1,0);(void)sg_take(&reader,bytes);}inner=sg_descriptor(&reader,1);r=sg_layout_parse(c,inner,table,count,active,depth+1);
        if(reader.invalid||reader.size-reader.at>1||(reader.size>reader.at&&reader.data[reader.at]))sg_fail(c,SG_TYPE,"Variant typedef tail");return r;}
    r=(sg_layout *)sg_alloc(c,sizeof(*r));if(!r)return NULL;r->code=code;r->extent=UINT32_MAX;
    if(code==0x40){if(sg_read_number(&reader,2,0)!=1){sg_fail(c,SG_UNSUPPORTED,"Variant array rank");return NULL;}r->extent=(uint32_t)sg_read_number(&reader,4,0);r->count=1;r->children=(sg_layout **)sg_alloc(c,sizeof(void *));if(!r->children)return NULL;r->children[0]=sg_layout_index(c,sg_compact(&reader),table,count,active,depth);}
    else if(code==0x50){r->count=sg_compact(&reader);if(!r->count||r->count>(reader.size-reader.at)/2){sg_fail(c,SG_TYPE,"Variant cluster count");return NULL;}r->children=(sg_layout **)sg_alloc(c,r->count*sizeof(void *));if(!r->children)return NULL;for(i=0;i<r->count&&!c->status;i++)r->children[i]=sg_layout_index(c,sg_compact(&reader),table,count,active,depth);}
    else if(sg_primitive_name(code)){if(code!=0x21&&sg_read_number(&reader,1,0)!=0){sg_fail(c,SG_UNSUPPORTED,"Variant numeric options");return NULL;}}
    else {sg_fail(c,SG_UNSUPPORTED,"Variant descriptor type");return NULL;}
    if(flags!=0&&flags!=0x40){sg_fail(c,SG_UNSUPPORTED,"Variant descriptor flags");return NULL;}
    if(flags&0x40){const unsigned char *label;char *s;n=(size_t)sg_read_number(&reader,1,0);label=sg_take(&reader,n);s=(char *)sg_alloc(c,n+1);if(!s||!label)return NULL;for(i=0;i<n;i++)if(label[i]>127){sg_fail(c,SG_UNSUPPORTED,"Variant non-ASCII label");return NULL;}memcpy(s,label,n);r->label=s;}
    if(reader.invalid||reader.size-reader.at>1||(reader.size>reader.at&&reader.data[reader.at]))sg_fail(c,SG_TYPE,"Variant descriptor tail");return r;
}
static inline sg_value *sg_layout_schema(sg_ctx *c,sg_layout *layout,int depth) {
    sg_value *values[4],*children;size_t i;if(!layout||c->status||depth>64)return sg_fail(c,SG_TYPE,"Variant schema depth");
    values[1]=layout->label?sg_string(c,layout->label,strlen(layout->label)):NULL;
    if(layout->code==0x40){values[0]=sg_string(c,"array",5);values[2]=sg_int(c,1);values[3]=sg_layout_schema(c,layout->children[0],depth+1);return sg_seq(c,SG_CLUSTER,4,values,NULL);}
    if(layout->code==0x50){values[0]=sg_string(c,"cluster",7);children=sg_seq(c,SG_CLUSTER,layout->count,NULL,NULL);if(!children||c->status)return NULL;for(i=0;i<layout->count;i++)children->items[i]=sg_layout_schema(c,layout->children[i],depth+1);values[2]=children;}
    else {const char *name=sg_primitive_name(layout->code);values[0]=sg_string(c,"primitive",9);values[2]=sg_string(c,name,strlen(name));}return sg_seq(c,SG_CLUSTER,3,values,NULL);
}
static inline sg_value *sg_layout_type_name(sg_ctx *c,sg_layout *layout) {
    const char *name;if(!layout||c->status)return NULL;
    if(layout->code==0x50)return sg_string(c,"Cluster",7);
    if(layout->code==0x40)return sg_concat(c,sg_layout_type_name(c,layout->children[0]),sg_string(c,"[]",2));
    switch(layout->code){case 2:name="I16";break;case 3:name="I32";break;case 5:name="U8";break;case 6:name="U16";break;case 7:name="U32";break;case 9:name="SGL";break;default:name="Boolean";}return sg_string(c,name,strlen(name));
}
static inline sg_value *sg_layout_value(sg_ctx *c,sg_layout *layout,sg_reader *reader,int depth) {
    sg_value *r;size_t i,count;const char *name;if(!layout||c->status||reader->invalid)return NULL;if(depth>64)return sg_fail(c,SG_TYPE,"Variant value depth");
    if(layout->code==0x40||layout->code==0x50){count=layout->code==0x50?layout->count:(size_t)sg_read_number(reader,4,0);if(layout->code==0x40&&(count>reader->size-reader->at||(layout->extent!=UINT32_MAX&&layout->extent!=count))){reader->invalid=1;return NULL;}r=sg_seq(c,SG_ARRAY,count,NULL,NULL);if(!r||c->status)return NULL;for(i=0;i<count&&!reader->invalid&&sg_tick(c);i++)r->items[i]=sg_layout_value(c,layout->children[layout->code==0x40?0:i],reader,depth+1);return r;}
    name=sg_primitive_name(layout->code);{uint64_t bits=sg_read_number(reader,(size_t)sg_encoding_size(name),0);if(layout->code==0x21&&bits>1){reader->invalid=1;return NULL;}return sg_from_bits(c,bits,name);}
}
static inline sg_value *sg_native_variant(sg_ctx *c,sg_reader *reader) {
    uint32_t version=(uint32_t)sg_read_number(reader,4,0);size_t count=(size_t)sg_read_number(reader,4,0),i,root;sg_reader *table;sg_layout *layout;unsigned char *active;sg_value *values[6],*descriptors;
    const char *names[]={"type_name","value","version","type_descriptors","remainder","schema"};
    if(reader->invalid)return NULL;if(version!=0x20008000)return sg_fail(c,SG_UNSUPPORTED,"Variant version");
    if(!count||count>(reader->size-reader->at)/4){reader->invalid=1;return NULL;}
    table=(sg_reader *)sg_alloc(c,count*sizeof(*table));active=(unsigned char *)sg_alloc(c,count);descriptors=sg_seq(c,SG_CLUSTER,count,NULL,NULL);if(c->status)return NULL;
    for(i=0;i<count&&!reader->invalid;i++){size_t start=reader->at;table[i]=sg_descriptor(reader,0);descriptors->items[i]=sg_string(c,(const char *)reader->data+start,reader->at-start);}if(reader->invalid)return NULL;
    if(sg_compact(reader)!=1)return sg_fail(c,SG_UNSUPPORTED,"Variant value marker");root=sg_compact(reader);layout=sg_layout_index(c,root,table,count,active,0);if(!layout||c->status)return NULL;
    values[0]=sg_layout_type_name(c,layout);values[1]=sg_layout_value(c,layout,reader,0);values[2]=sg_int(c,version);values[3]=descriptors;
    if(sg_read_number(reader,4,0)!=0)return sg_fail(c,SG_UNSUPPORTED,"Variant attributes");if(reader->invalid)return NULL;
    values[4]=sg_string(c,(const char *)reader->data+reader->at,reader->size-reader->at);values[5]=sg_layout_schema(c,layout,0);return sg_seq(c,SG_VARIANT,6,values,names);
}
static inline sg_value *sg_unflatten_value(sg_ctx *c,sg_reader *reader,sg_value *schema,int little,int sized,int depth) {
    sg_value *kind=sg_at(c,schema,0),*detail=sg_at(c,schema,1),*r;size_t i,count;const char *name;
    if(c->status||reader->invalid)return NULL;if(depth>64)return sg_fail(c,SG_TYPE,"Unflatten depth");
    if(sg_is(kind,"cluster")){if(!sg_sequence(detail))return sg_fail(c,SG_TYPE,"Unflatten cluster schema");r=sg_seq(c,SG_CLUSTER,detail->length,NULL,NULL);if(c->status)return NULL;r->names=(const char **)sg_alloc(c,r->length*sizeof(char *));if(c->status)return NULL;for(i=0;i<r->length&&!reader->invalid&&!c->status;i++){sg_value *pair=detail->items[i];r->names[i]=sg_text(sg_at(c,pair,0));r->items[i]=sg_unflatten_value(c,reader,sg_at(c,pair,1),little,sized,depth+1);}return r;}
    if(sg_is(kind,"array")){if(!sized)return sg_fail(c,SG_UNSUPPORTED,"Unflatten array without length");count=(size_t)sg_read_number(reader,4,little);if(count>reader->size-reader->at){reader->invalid=1;return NULL;}r=sg_seq(c,SG_ARRAY,count,NULL,NULL);if(c->status)return NULL;for(i=0;i<count&&!reader->invalid&&sg_tick(c);i++)r->items[i]=sg_unflatten_value(c,reader,detail,little,sized,depth+1);return r;}
    name=sg_text(detail);if(!strcmp(name,"Variant")||!strcmp(name,"LVVariant")){if(little)return sg_fail(c,SG_UNSUPPORTED,"Variant byte order");return sg_native_variant(c,reader);}
    if(!strcmp(name,"String")){const unsigned char *p;count=sized?(size_t)sg_read_number(reader,4,little):reader->size-reader->at;p=sg_take(reader,count);return p?sg_string(c,(const char *)p,count):NULL;}
    count=(size_t)sg_encoding_size(name);if(!count||count>8)return sg_fail(c,SG_UNSUPPORTED,"Unflatten scalar type");return sg_from_bits(c,sg_read_number(reader,count,little),name);
}
static inline sg_value *sg_unflatten(sg_ctx *c,size_t n,const sg_arg *args) {
    sg_value *text=n?args[0].value:NULL,*schema=n>1?args[1].value:NULL,*error=n>4?args[4].value:NULL,*prototype=n>5?args[5].value:NULL,*value;int order=n>2?(int)sg_i(args[2].value):0,sized=n>3?sg_truth(args[3].value):1;sg_reader reader;
    if(!error)error=sg_error(c,0);if(sg_truth(sg_at(c,error,0)))return sg_triplet(c,error,sg_copy(c,prototype),text);
    if(!text||text->kind!=SG_STRING)return sg_fail(c,SG_TYPE,"Unflatten string input");if(order<0||order>2)return sg_fail(c,SG_UNSUPPORTED,"Unflatten byte order");
    reader.data=(unsigned char *)text->text;reader.size=text->length;reader.at=0;reader.invalid=0;
    value=sg_unflatten_value(c,&reader,schema,order!=0,sized,0);
    if(reader.invalid||c->status==SG_TYPE){c->status=0;c->diagnostic=NULL;return sg_triplet(c,sg_error(c,74),sg_copy(c,prototype),text);}
    return sg_triplet(c,error,value,sg_string(c,text->text+reader.at,text->length-reader.at));
}
#endif
