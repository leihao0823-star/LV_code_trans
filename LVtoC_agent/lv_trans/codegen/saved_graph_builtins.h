#ifndef LV_SAVED_GRAPH_BUILTINS_V1
#define LV_SAVED_GRAPH_BUILTINS_V1
static inline size_t sg_json_char(char *out, unsigned char ch) {
    const char *hex = "0123456789abcdef";
    char escape;
    switch (ch) {
        case '"': case '\\': escape = (char)ch; break;
        case '\b': escape = 'b'; break;
        case '\f': escape = 'f'; break;
        case '\n': escape = 'n'; break;
        case '\r': escape = 'r'; break;
        case '\t': escape = 't'; break;
        default:
            if (ch < 32) {
                if (out) { memcpy(out, "\\u00", 4); out[4] = hex[ch >> 4]; out[5] = hex[ch & 15]; }
                return 6;
            }
            if (out) *out = (char)ch;
            return 1;
    }
    if (out) { out[0] = '\\'; out[1] = escape; }
    return 2;
}

static inline sg_value *sg_flatten_string_array_json(sg_ctx *c, sg_value *array) {
    size_t i, j, size = 2;
    sg_value *result;
    char *buffer, *out;
    if (!array || array->kind != SG_ARRAY)
        return sg_fail(c, SG_TYPE, "Flatten JSON requires a string array");
    for (i = 0; i < array->length; ++i) {
        sg_value *value = array->items[i];
        if (!value || value->kind != SG_STRING)
            return sg_fail(c, SG_TYPE, "Flatten JSON requires string elements");
        if (size > SIZE_MAX - 4) return sg_fail(c, SG_BUDGET, "JSON size overflow");
        size += 2 + (i != 0);
        for (j = 0; j < value->length; ++j) {
            size_t n = sg_json_char(NULL, (unsigned char)value->text[j]);
            if (n >= SIZE_MAX - size) return sg_fail(c, SG_BUDGET, "JSON size overflow");
            size += n;
        }
    }
    result = sg_new(c, SG_STRING);
    buffer = (char *)sg_alloc(c, size + 1);
    if (!result || !buffer) return NULL;
    out = buffer;
    *out++ = '[';
    for (i = 0; i < array->length; ++i) {
        sg_value *value = array->items[i];
        if (i) *out++ = ',';
        *out++ = '"';
        for (j = 0; j < value->length; ++j)
            out += sg_json_char(out, (unsigned char)value->text[j]);
        *out++ = '"';
    }
    *out++ = ']';
    *out = 0;
    result->text = buffer;
    result->length = size;
    return result;
}

static inline sg_value *sg_pair(sg_ctx *c,sg_value *a,sg_value *b) {sg_value *v[]={a,b};return sg_seq(c,SG_CLUSTER,2,v,NULL);}
static inline sg_value *sg_triplet(sg_ctx *c,sg_value *a,sg_value *b,sg_value *d) {sg_value *v[]={a,b,d};return sg_seq(c,SG_CLUSTER,3,v,NULL);}
static inline sg_value *sg_error(sg_ctx *c,int code) {sg_value *v[]={sg_bool(c,code!=0),sg_int(c,code),sg_string(c,code?"Unflatten From String":"",code?21:0)};const char *names[]={"status","code","source"};return sg_seq(c,SG_CLUSTER,3,v,names);}
static inline sg_value *sg_pos_field(sg_ctx *c,sg_value *v,int64_t i,const char *name) {
    if(v&&v->kind!=SG_MAP&&sg_sequence(v)&&i>=0&&(uint64_t)i<v->length)return v->items[i];return sg_field(c,v,name);
}
static inline sg_value *sg_shape(sg_ctx *c,sg_value *v,sg_value *schema) {
    sg_value *kind=sg_at(c,schema,0),*detail=sg_at(c,schema,1),*r;size_t i;
    if(sg_is(kind,"cluster")) {r=sg_seq(c,SG_CLUSTER,detail->length,NULL,NULL);if(!r||c->status)return NULL;r->names=(const char **)sg_alloc(c,r->length*sizeof(char *));
        for(i=0;i<r->length&&!c->status;i++){
            sg_value *pair=detail->items[i];
            const char *target_name=sg_text(sg_at(c,pair,0));
            const char *source_name=pair->length==3?sg_text(sg_at(c,pair,2)):target_name;
            r->names[i]=target_name;
            r->items[i]=sg_shape(c,sg_pos_field(c,v,(int64_t)i,source_name),sg_at(c,pair,1));
        }return r;}
    if(sg_is(kind,"array")){if(!sg_sequence(v))return sg_fail(c,SG_TYPE,"array coercion");r=sg_seq(c,SG_ARRAY,v->length,NULL,NULL);if(!r||c->status)return NULL;for(i=0;i<v->length;i++)r->items[i]=sg_shape(c,v->items[i],detail);return r;}
    if(!strncmp(sg_text(detail),"NumInt",6))return sg_narrow(c,v,atoi(sg_text(detail)+6),1);
    if(!strncmp(sg_text(detail),"NumUInt",7))return sg_narrow(c,v,atoi(sg_text(detail)+7),0);
    if(sg_is(detail,"NumFloat32"))return sg_sgl(c,v);return v;
}
static inline sg_value *sg_initialize(sg_ctx *c,sg_value *v,sg_value *dims,int64_t level) {
    size_t i;int64_t n;sg_value *r;
    if(level>=(int64_t)dims->length)return sg_copy(c,v);
    n=sg_i(sg_narrow(c,dims->items[level],32,1));if(n<0)n=0;
    r=sg_seq(c,SG_ARRAY,(size_t)n,NULL,NULL);if(!r||c->status)return NULL;
    for(i=0;i<r->length&&sg_tick(c);i++)r->items[i]=sg_initialize(c,v,dims,level+1);return r;
}
static inline int sg_array_shape(sg_ctx *c, sg_value *array, size_t *sizes, size_t rank) {
    size_t i;
    if (!array || array->kind != SG_ARRAY) { sg_fail(c, SG_TYPE, "Build Array rank"); return 0; }
    if (array->length > sizes[0]) sizes[0] = array->length;
    if (rank > 1) for (i = 0; i < array->length; i++) {
        if (!sg_tick(c) || !sg_array_shape(c, array->items[i], sizes + 1, rank - 1)) return 0;
    }
    return 1;
}
static inline sg_value *sg_pad_array(sg_ctx *c, sg_value *array, const size_t *sizes, size_t rank, sg_value *fill) {
    sg_value *result = sg_seq(c, SG_ARRAY, sizes[0], NULL, NULL);
    size_t i;
    if (!result || c->status) return NULL;
    for (i = 0; i < result->length && sg_tick(c); i++) {
        sg_value *item = array && i < array->length ? array->items[i] : NULL;
        result->items[i] = rank > 1 ? sg_pad_array(c, item, sizes + 1, rank - 1, fill)
                                    : array && i < array->length ? item : sg_copy(c, fill);
    }
    return result;
}
static inline sg_value *sg_aggregate_logic(sg_ctx *c, const char *op, const sg_arg *values, size_t count, sg_value *schema) {
    sg_value *kind = sg_at(c, schema, 0), *detail = sg_at(c, schema, 1), *result;
    sg_arg child[2] = {{NULL, NULL}, {NULL, NULL}};
    size_t i, j, length = SIZE_MAX;
    int complement = !strcmp(op, "not") || !strcmp(op, "nand") || !strcmp(op, "nor") || !strcmp(op, "xnor");
    if (!sg_tick(c)) return NULL;
    if (sg_is(kind, "array")) {
        for (j = 0; j < count; j++) {
            sg_value *v = values[j].value;
            if (v && v->kind == SG_ARRAY && v->length < length) length = v->length;
        }
        if (length == SIZE_MAX) return sg_fail(c, SG_TYPE, "Boolean array operand");
        result = sg_seq(c, SG_ARRAY, length, NULL, NULL);
        if (!result || c->status) return NULL;
        for (i = 0; i < length && !c->status; i++) {
            for (j = 0; j < count; j++) {
                sg_value *v = values[j].value;
                child[j].value = v && v->kind == SG_ARRAY ? v->items[i] : v;
            }
            result->items[i] = sg_aggregate_logic(c, op, child, count, detail);
        }
        return result;
    }
    if (sg_is(kind, "cluster")) {
        if (!sg_sequence(detail)) return sg_fail(c, SG_TYPE, "Boolean cluster schema");
        result = sg_seq(c, SG_CLUSTER, detail->length, NULL, NULL);
        if (!result || c->status) return NULL;
        result->names = (const char **)sg_alloc(c, result->length * sizeof(char *));
        if (c->status) return NULL;
        for (i = 0; i < result->length && !c->status; i++) {
            sg_value *pair = detail->items[i];
            const char *name = sg_text(sg_at(c, pair, 0));
            result->names[i] = name;
            for (j = 0; j < count; j++) {
                sg_value *v = values[j].value;
                child[j].value = sg_sequence(v) ? sg_pos_field(c, v, (int64_t)i, name) : v;
            }
            result->items[i] = sg_aggregate_logic(c, op, child, count, sg_at(c, pair, 1));
        }
        return result;
    }
    {
        int boolean = sg_is(kind, "boolean");
        int width = boolean ? 1 : (int)sg_i(sg_at(c, detail, 0));
        int sign = !boolean && sg_truth(sg_at(c, detail, 1));
        uint64_t a = boolean ? (uint64_t)sg_truth(values[0].value)
                             : (uint64_t)sg_i(sg_narrow(c, values[0].value, width, sign));
        if (count == 2) {
            uint64_t b = boolean ? (uint64_t)sg_truth(values[1].value)
                                 : (uint64_t)sg_i(sg_narrow(c, values[1].value, width, sign));
            if (!strcmp(op, "and") || !strcmp(op, "nand")) a &= b;
            else if (!strcmp(op, "or") || !strcmp(op, "nor")) a |= b;
            else a ^= b;
        }
        if (complement) a = ~a;
        return boolean ? sg_bool(c, a & 1) : sg_narrow(c, sg_int(c, (int64_t)a), width, sign);
    }
}
static inline sg_value *sg_numeric_unary(sg_ctx *c, const char *op, sg_value *value, const char *encoding) {
    sg_value *result;
    double number;
    size_t i;
    if (!sg_tick(c)) return NULL;
    if (value && value->kind == SG_ARRAY) {
        result = sg_seq(c, SG_ARRAY, value->length, NULL, NULL);
        if (!result || c->status) return NULL;
        for (i = 0; i < value->length && !c->status; i++)
            result->items[i] = sg_numeric_unary(c, op, value->items[i], encoding);
        return result;
    }
    if ((!strcmp(op, "square") || !strcmp(op, "abs")) &&
        (!strncmp(encoding, "NumInt", 6) || !strncmp(encoding, "NumUInt", 7))) {
        int sign = !strncmp(encoding, "NumInt", 6);
        int width = atoi(encoding + (sign ? 6 : 7));
        uint64_t bits = (uint64_t)sg_i(value);
        uint64_t magnitude = sign && sg_i(value) < 0 ? 0 - bits : bits;
        return sg_narrow(c, sg_int(c, (int64_t)(!strcmp(op, "square") ? bits * bits : magnitude)), width, sign);
    }
    number = sg_d(value);
    if (!strcmp(op, "square")) number *= number;
    else if (!strcmp(op, "sqrt")) number = sqrt(number);
    else if (!strcmp(op, "ceil")) number = ceil(number);
    else if (!strcmp(op, "abs")) number = fabs(number);
    else if (!strcmp(op, "log2")) number = log2(number);
    else if (!strcmp(op, "reciprocal")) number = number == 0.0 ? copysign(INFINITY, number) : 1.0 / number;
    else if (!strcmp(op, "log")) number = log(number);
    else if (!strcmp(op, "log1p")) number = log1p(number);
    else if (!strcmp(op, "exp")) number = exp(number);
    else if (!strcmp(op, "expm1")) number = expm1(number);
    else if (!strcmp(op, "pow10")) number = pow(10.0, number);
    else if (strcmp(op, "to_double")) return sg_fail(c, SG_UNSUPPORTED, "unknown unary operation");
    if (!strcmp(encoding, "NumFloat32")) number = (float)number;
    return sg_real(c, number);
}
static inline sg_value *sg_repr(sg_ctx *c,sg_value *v) {
    char text[128];size_t i;sg_value *r;
    if(!v)return sg_string(c,"None",4);
    if(v->kind==SG_STRING)return v;
    if(v->kind==SG_BOOL)return sg_string(c,v->integer?"True":"False",v->integer?4:5);
    if(v->kind==SG_REAL){snprintf(text,sizeof(text),"%.17g",v->real);return sg_string(c,text,strlen(text));}
    if(v->kind==SG_INT){snprintf(text,sizeof(text),"%lld",(long long)v->integer);return sg_string(c,text,strlen(text));}
    r=sg_string(c,"[",1);for(i=0;i<v->length&&!c->status;i++){if(i)r=sg_concat(c,r,sg_string(c,", ",2));r=sg_concat(c,r,sg_repr(c,v->items[i]));}return sg_concat(c,r,sg_string(c,"]",1));
}
static inline int sg_encoding_size(const char *name) {
    if(!strcmp(name,"Boolean"))return 1;
    if(!strncmp(name,"NumFloat",8))return atoi(name+8)/8;
    if(!strncmp(name,"NumUInt",7))return atoi(name+7)/8;
    if(!strncmp(name,"NumInt",6))return atoi(name+6)/8;return 0;
}
static inline uint64_t sg_numeric_bits(sg_value *v,const char *name) {
    if(!strcmp(name,"NumFloat32")){float f=(float)sg_d(v);uint32_t x;memcpy(&x,&f,4);return x;}
    if(!strcmp(name,"NumFloat64")){double f=sg_d(v);uint64_t x;memcpy(&x,&f,8);return x;}return (uint64_t)sg_i(v);
}
static inline sg_value *sg_from_bits(sg_ctx *c,uint64_t x,const char *name) {
    if(!strcmp(name,"NumFloat32")){uint32_t y=(uint32_t)x;float f;memcpy(&f,&y,4);return sg_real(c,f);}
    if(!strcmp(name,"NumFloat64")){double f;memcpy(&f,&x,8);return sg_real(c,f);}
    if(!strcmp(name,"Boolean"))return sg_bool(c,x!=0);
    return sg_narrow(c,sg_int(c,(int64_t)x),sg_encoding_size(name)*8,!strncmp(name,"NumInt",6));
}
static inline sg_value *sg_type_cast(sg_ctx *c,sg_value *v,sg_value *src,sg_value *dst) {
    const char *s=sg_text(sg_at(c,src,0)),*d=sg_text(sg_at(c,dst,0));int ns=sg_encoding_size(s),nd=sg_encoding_size(d),sa=sg_truth(sg_at(c,src,1)),da=sg_truth(sg_at(c,dst,1));
    size_t count=sa&&v?v->length:1,size,i,j,out;unsigned char *bytes;sg_value *r;
    if(ns<1||ns>8||nd<1||nd>8)return sg_fail(c,SG_UNSUPPORTED,"Type Cast encoding");
    if(count>SIZE_MAX/(size_t)ns)return sg_fail(c,SG_BUDGET,"Type Cast size");size=count*ns;
    bytes=(unsigned char *)sg_alloc(c,size+8);if(!bytes)return NULL;
    for(i=0;i<count;i++){uint64_t x=sg_numeric_bits(sa?sg_at(c,v,(int64_t)i):v,s);for(j=0;j<(size_t)ns;j++)bytes[i*ns+j]=(unsigned char)(x>>(8*(ns-j-1)));}
    out=da?size/nd:1;r=sg_seq(c,SG_ARRAY,out,NULL,NULL);if(!r||c->status)return NULL;
    for(i=0;i<out;i++){uint64_t x=0;for(j=0;j<(size_t)nd;j++)x=(x<<8)|bytes[i*nd+j];r->items[i]=sg_from_bits(c,x,d);}return da?r:r->items[0];
}
static inline sg_value *sg_elementwise(sg_ctx *c, sg_value *a, sg_value *b, const char *operation) {
    int aa = a && a->kind == SG_ARRAY, ba = b && b->kind == SG_ARRAY;
    if (aa || ba) {
        size_t count = aa && ba ? (a->length < b->length ? a->length : b->length) : aa ? a->length : b->length;
        sg_value *result = sg_seq(c, SG_ARRAY, count, NULL, NULL);
        if (c->status) return NULL;
        for (size_t i = 0; i < count && sg_tick(c); ++i) {
            result->items[i] = sg_elementwise(c, aa ? a->items[i] : a, ba ? b->items[i] : b, operation);
        }
        return result;
    }
    if (!strcmp(operation, "eq")) return sg_bool(c, sg_equal(a, b));
    if (!strcmp(operation, "quotient_i32") || !strcmp(operation, "remainder_i32")) {
        int quotient = !strcmp(operation, "quotient_i32");
        if (!sg_i(b)) return quotient ? sg_int(c, 0) : a;
        return sg_narrow(c, sg_binary(c, quotient ? "//" : "%", a, b), 32, 1);
    }
    if (!strcmp(operation, "float_divide")) {
        double x = sg_d(a), y = sg_d(b);
        if (y != 0.0) return sg_real(c, x / y);
        if (isnan(x)) return sg_real(c, x + x);
        if (x == 0.0) return sg_real(c, copysign(NAN, -1.0));
        return sg_real(c, copysign(INFINITY, signbit(x) != signbit(y) ? -1.0 : 1.0));
    }
    return sg_binary(c, operation, a, b);
}
static inline sg_value *sg_method(sg_ctx *c,sg_value *v,const char *name,size_t n,const sg_arg *args) {
    sg_value *a=n?args[0].value:NULL,*b=n>1?args[1].value:NULL,*r;size_t i,j;int64_t width;
    if(!strcmp(name,"index") && v && v->kind==SG_ARRAY && n==1) {
        for(i=0;i<v->length && sg_tick(c);i++) if(sg_equal(v->items[i],a)) return sg_int(c,(int64_t)i);
        return sg_fail(c,SG_BOUNDS,"array index value absent");
    }
    if(!strcmp(name,"append")||!strcmp(name,"extend")) {
        sg_value *tail=!strcmp(name,"append")?sg_seq(c,SG_ARRAY,1,&a,NULL):a;
        r=sg_concat(c,v,tail);if(r&&!c->status){v->length=r->length;v->items=r->items;}return NULL;
    }
    if(!strcmp(name,"encode")||!strcmp(name,"decode")) {if(!sg_is(a,"latin-1"))return sg_fail(c,SG_UNSUPPORTED,"string encoding");return v;}
    if(!v||v->kind!=SG_STRING)return sg_fail(c,SG_TYPE,"string method receiver");
    if(!strcmp(name,"join")) {r=sg_string(c,"",0);if(!sg_sequence(a))return sg_fail(c,SG_TYPE,"join input");for(i=0;i<a->length&&!c->status;i++){if(i)r=sg_concat(c,r,v);r=sg_concat(c,r,a->items[i]);}return r;}
    if(!strcmp(name,"rjust")) {width=sg_i(a);if(width<=(int64_t)v->length)return v;r=sg_string(c,"",0);for(i=v->length;i<(uint64_t)width&&sg_tick(c);i++)r=sg_concat(c,r,b?b:sg_string(c," ",1));return sg_concat(c,r,v);}
    if(!strcmp(name,"replace")) {if(!a||!b||a->kind!=SG_STRING||b->kind!=SG_STRING)return sg_fail(c,SG_TYPE,"replace arguments");r=sg_string(c,"",0);i=0;
        while(i<v->length&&sg_tick(c)){if(a->length&&a->length<=v->length-i&&!memcmp(v->text+i,a->text,a->length)){r=sg_concat(c,r,b);i+=a->length;}else {r=sg_concat(c,r,sg_string(c,v->text+i,1));i++;}}return r;}
    (void)j;return sg_fail(c,SG_UNSUPPORTED,"string or array method");
}
typedef struct { unsigned char set[256]; size_t minimum, maximum; } sg_pattern_unit;
static inline unsigned char sg_escape(const unsigned char *p,size_t n,size_t *i) {
    unsigned char ch;if(++*i>=n)return '\\';ch=p[(*i)++];
    if(ch=='b')return '\b';if(ch=='f')return '\f';if(ch=='n')return '\n';if(ch=='s')return ' ';if(ch=='r')return '\r';if(ch=='t')return '\t';
    if(*i<n&&((ch>='0'&&ch<='9')||(ch>='A'&&ch<='F'))&&((p[*i]>='0'&&p[*i]<='9')||(p[*i]>='A'&&p[*i]<='F'))) {
        unsigned char lo=p[(*i)++];return (unsigned char)((ch<='9'?ch-'0':ch-'A'+10)*16+(lo<='9'?lo-'0':lo-'A'+10));}
    return ch;
}
static inline int sg_range_kind(unsigned char ch) {return ch>='0'&&ch<='9'?0:ch>='a'&&ch<='z'?1:ch>='A'&&ch<='Z'?2:-1;}
static inline int sg_pattern_search(sg_ctx *c,const sg_pattern_unit *units,size_t count,size_t unit,const unsigned char *s,size_t n,size_t at,int end_anchor,size_t *end) {
    size_t length=0;if(!sg_tick(c))return 0;
    if(unit==count){if(end_anchor&&at!=n)return 0;*end=at;return 1;}
    while(at+length<n&&length<units[unit].maximum&&units[unit].set[s[at+length]])length++;
    if(length<units[unit].minimum)return 0;
    for(;;){if(sg_pattern_search(c,units,count,unit+1,s,n,at+length,end_anchor,end))return 1;if(length==units[unit].minimum)break;length--;}
    return 0;
}
static inline sg_value *sg_match_pattern(sg_ctx *c,sg_value *text,sg_value *pattern,sg_value *offset) {
    sg_pattern_unit *units;size_t i=0,j,count=0,start,end=0,at;int anchored=0,end_anchor=0;const unsigned char *p;
    sg_value *out[4];int64_t requested=sg_i(offset);
    if(!text||!pattern||text->kind!=SG_STRING||pattern->kind!=SG_STRING)return sg_fail(c,SG_TYPE,"Match Pattern arguments");
    if(pattern->length>256)return sg_fail(c,SG_UNSUPPORTED,"Match Pattern length exceeds qualified limit");
    units=(sg_pattern_unit *)sg_alloc(c,(pattern->length+1)*sizeof(*units));if(!units)return NULL;p=(unsigned char *)pattern->text;
    if(pattern->length&&p[0]=='^'){anchored=1;i++;}
    while(i<pattern->length){sg_pattern_unit *u=&units[count];unsigned char ch=p[i];u->minimum=u->maximum=1;
        if(ch=='$'&&i+1==pattern->length){end_anchor=1;i++;break;}
        if((ch=='*'||ch=='+'||ch=='?')&&count){u=&units[count-1];if(u->minimum!=1||u->maximum!=1)return sg_fail(c,SG_UNSUPPORTED,"stacked Match Pattern quantifiers");u->minimum=ch=='+'?1:0;u->maximum=ch=='?'?1:SIZE_MAX;i++;continue;}
        if(ch=='['){size_t finish=i+1;int negate=0;while(finish<pattern->length&&p[finish]!=']'){if(p[finish]=='\\'&&finish+1<pattern->length)finish++;finish++;}
            if(finish<pattern->length){i++;if(i<finish&&(p[i]=='~'||p[i]=='^'))negate=p[i++];while(i<finish){ch=p[i]=='\\'?sg_escape(p,finish,&i):p[i++];if(i+1<finish&&p[i]=='-'&&p[i+1]!='\\'&&sg_range_kind(ch)>=0&&sg_range_kind(ch)==sg_range_kind(p[i+1])&&ch<=p[i+1]){unsigned int k;for(k=ch;k<=p[i+1];k++)u->set[k]=1;i+=2;}else u->set[ch]=1;}i++;
                if(negate)for(j=0;j<256;j++)u->set[j]=(unsigned char)(!u->set[j]&&(negate!='^'||(j>=32&&j!=127)));count++;continue;}}
        if(ch=='\\'){ch=sg_escape(p,pattern->length,&i);u->set[ch]=1;}
        else if(ch=='.'){memset(u->set,1,256);u->set['\n']=0;i++;}else {u->set[ch]=1;i++;}count++;
    }
    start=requested<0?0:(uint64_t)requested>text->length?text->length+1:(size_t)requested;
    for(at=start;at<=text->length&&!c->status;at++) {if(sg_pattern_search(c,units,count,0,(unsigned char *)text->text,text->length,at,end_anchor,&end)){
            out[0]=sg_string(c,text->text,at);out[1]=sg_string(c,text->text+at,end-at);out[2]=sg_string(c,text->text+end,text->length-end);out[3]=sg_int(c,(int64_t)end);return sg_seq(c,SG_CLUSTER,4,out,NULL);}if(anchored)break;}
    out[0]=text;out[1]=sg_string(c,"",0);out[2]=sg_string(c,"",0);out[3]=sg_int(c,-1);return sg_seq(c,SG_CLUSTER,4,out,NULL);
}
static inline sg_value *sg_empty_analysis(sg_ctx *c, int code) {
    return sg_pair(c, sg_seq(c, SG_ARRAY, 0, NULL, NULL), sg_int(c, code));
}

static inline sg_value *sg_ramp_pattern(sg_ctx *c, int64_t count, double start, double end,
                                        int exclude_end, int64_t mode) {
    if (count <= (exclude_end ? 0 : 1)) return sg_empty_analysis(c, exclude_end ? -20005 : -20006);
    if (mode != 0 && mode != 1) return sg_empty_analysis(c, -20061);
    if (mode == 1 && (start <= 0 || end <= 0)) return sg_empty_analysis(c, -20140);
    double first = mode == 1 ? log10(start) : start;
    double step = ((mode == 1 ? log10(end) : end) - first) / (count - !exclude_end);
    sg_value *result = sg_seq(c, SG_ARRAY, (size_t)count, NULL, NULL);
    if (c->status) return NULL;
    for (size_t i = 0; i < result->length && sg_tick(c); i++) {
        double value = mode == 1 ? (i ? pow(10.0, first + i * step) : start) : start + i * step;
        result->items[i] = sg_real(c, !exclude_end && i + 1 == result->length ? end : value);
    }
    return sg_pair(c, result, sg_int(c, 0));
}

/* Direct SpecialMatrix_head modes of Create Special Real Matrix.vi. Its other
   saved cases call separate VIs; an unqualified direct mode remains explicit. */
static inline sg_value *sg_special_matrix(sg_ctx *c, int64_t mode, int64_t n, sg_value *x, sg_value *y) {
    if (!x || x->kind != SG_ARRAY || !y || y->kind != SG_ARRAY)
        return sg_fail(c, SG_TYPE, "special matrix vectors");
    if (mode < 0 || mode > 11) return sg_empty_analysis(c, -20061);
    if (mode > 4) return sg_fail(c, SG_UNSUPPORTED, "direct special matrix mode");
    if ((mode == 0 && n <= 0) || (mode >= 1 && mode <= 3 && !x->length) || (mode == 2 && !y->length))
        return sg_empty_analysis(c, -20003);
    if (mode == 4 && x->length < 2) return sg_empty_analysis(c, -20006);
    size_t rows = mode == 0 ? (size_t)n : x->length - (mode == 4);
    size_t columns = mode == 2 ? y->length : rows;
    sg_value *matrix = sg_seq(c, SG_ARRAY, rows, NULL, NULL);
    if (c->status) return NULL;
    for (size_t i = 0; i < rows && sg_tick(c); i++) {
        sg_value *row = sg_seq(c, SG_ARRAY, columns, NULL, NULL);
        if (c->status) return NULL;
        matrix->items[i] = row;
        for (size_t j = 0; j < columns && sg_tick(c); j++) {
            double value;
            switch (mode) {
            case 0: value = i == j; break;
            case 1: value = i == j ? sg_d(x->items[i]) : 0.0; break;
            case 2: value = i >= j ? sg_d(x->items[i - j]) : sg_d(y->items[j - i]); break;
            case 3: value = pow(sg_d(x->items[i]), (double)(columns - 1 - j)); break;
            default: value = i == 0 ? -sg_d(x->items[j + 1]) / sg_d(x->items[0]) : i == j + 1; break;
            }
            row->items[j] = sg_real(c, value);
        }
    }
    return sg_pair(c, matrix, sg_int(c, 0));
}

static inline sg_value *sg_scan_decimal_u8(sg_ctx *c, sg_value *text, sg_value *prefix,
                                           sg_value *suffix, sg_value *fallback) {
    size_t pos, start;
    uint32_t value = 0, limit;
    int negative;
    if (!text || !prefix || !suffix || !fallback || text->kind != SG_STRING ||
        prefix->kind != SG_STRING || suffix->kind != SG_STRING)
        return sg_fail(c, SG_TYPE, "Scan From String arguments");
    if (prefix->length > text->length || memcmp(text->text, prefix->text, prefix->length))
        return fallback;
    pos = prefix->length;
    while (pos < text->length && text->text[pos] && strchr(" \t\r\n\v\f", text->text[pos])) pos++;
    negative = pos < text->length && text->text[pos] == '-';
    if (negative || (pos < text->length && text->text[pos] == '+')) pos++;
    limit = negative ? UINT32_C(2147483648) : INT32_MAX;
    start = pos;
    while (pos < text->length && text->text[pos] >= '0' && text->text[pos] <= '9') {
        unsigned digit = (unsigned)(text->text[pos++] - '0');
        if (value > (limit - digit) / 10) return fallback;
        value = value * 10 + digit;
    }
    if (pos == start || suffix->length > text->length - pos ||
        memcmp(text->text + pos, suffix->text, suffix->length)) return fallback;
    return sg_int(c, negative ? 0 : (value > 255 ? 255 : value));
}

static inline sg_value *sg_builtin(sg_ctx *c,const char *name,size_t n,const sg_arg *args) {
    sg_value *a=n?args[0].value:NULL,*b=n>1?args[1].value:NULL,*d=n>2?args[2].value:NULL,*e=n>3?args[3].value:NULL,*r;
    size_t i,j;int64_t k,offset;const char *fn=name;
    if(!strncmp(fn,"_front.",7))fn+=7;else if(!strncmp(fn,"_num.",5))fn+=5;else if(!strncmp(fn,"_lv.",4))fn+=4;
    if(!strcmp(fn,"_analysis.special_matrix") && n==4) return sg_special_matrix(c,sg_i(a),sg_i(b),d,e);
    if(!strcmp(fn,"_analysis.ramp_pattern") && n==5) return sg_ramp_pattern(c,sg_i(a),sg_d(b),sg_d(d),sg_truth(e),sg_i(args[4].value));
    if(!strcmp(fn,"transpose_matrix")) return sg_transpose_matrix(c,a);
    if(!strcmp(fn,"decimate_lane") && n==3) return sg_decimate_lane(c,a,sg_i(b),sg_i(d));
    if(!strcmp(fn,"interleave_arrays") && n==1) return sg_interleave_arrays(c,a);
    if(!strcmp(fn,"array_cluster") && n==3) {
        if(!a || a->kind!=SG_ARRAY || !b || b->kind!=SG_ARRAY) return sg_fail(c,SG_TYPE,"Array To Cluster schema");
        r=sg_seq(c,SG_CLUSTER,b->length,NULL,NULL);
        if(!r || c->status) return NULL;
        r->names=(const char **)sg_alloc(c,r->length*sizeof(char *));
        if(c->status) return NULL;
        for(i=0;i<r->length && sg_tick(c);i++) {
            r->items[i]=i<a->length ? a->items[i] : d;
            r->names[i]=sg_text(b->items[i]);
        }
        return r;
    }
    if(!strcmp(fn,"quotient_i32") || !strcmp(fn,"remainder_i32")) return sg_elementwise(c,a,b,fn);
    if(!strcmp(fn,"insert_columns")) return sg_insert_columns(c,a,sg_i(b),d,e ? e : sg_int(c,0));
    if(!strcmp(fn,"array_subset_nd")) return sg_subset_axes(c,a,b,0);
    if(!strcmp(fn,"array_size")) return sg_array_sizes(c,a,sg_i(b));
    if(!strcmp(fn,"replace_array_subset")) {
        int64_t rank=sg_i(e);
        if(!sg_sequence(d) || !d->length || rank<0 || (uint64_t)rank>d->length)
            return sg_fail(c, SG_TYPE, "array replacement dimensions");
        r=sg_copy(c,a);
        sg_replace_axes(c,r,b,d,0,d->length-(size_t)rank);
        return r;
    }
    if(!strcmp(fn,"sum")) {
        if(!sg_sequence(a)) return sg_fail(c,SG_TYPE,"sum requires a sequence");
        r=b ? b : sg_int(c,0);
        for(i=0;i<a->length && sg_tick(c);i++) r=sg_binary(c,"+",r,a->items[i]);
        return r;
    }
    if(!strcmp(fn,"SimpleNamespace")){r=sg_seq(c,SG_CLUSTER,n,NULL,NULL);if(!r||c->status)return NULL;r->names=(const char **)sg_alloc(c,n*sizeof(char *));if(c->status)return NULL;for(i=0;i<n;i++){if(!args[i].name)return sg_fail(c,SG_ARGUMENT,"namespace requires names");r->items[i]=args[i].value;r->names[i]=args[i].name;}return r;}
    if(!strcmp(fn,"match_pattern"))return sg_match_pattern(c,a,b,d);
    if(!strcmp(fn,"unflatten"))return sg_unflatten(c,n,args);
    if(!strcmp(fn,"make_cluster")) {if(!sg_sequence(a)||!sg_sequence(b)||a->length!=b->length)return sg_fail(c,SG_TYPE,"cluster schema");r=sg_seq(c,SG_CLUSTER,a->length,a->items,NULL);if(!r||c->status)return NULL;r->names=(const char **)sg_alloc(c,r->length*sizeof(char *));if(c->status)return NULL;for(i=0;i<r->length;i++)r->names[i]=sg_text(b->items[i]);return r;}
    if(!strcmp(fn,"field"))return sg_pos_field(c,a,sg_i(b),sg_text(d));
    if(!strcmp(fn,"cluster_array")){if(!sg_sequence(b))return sg_fail(c,SG_TYPE,"Cluster To Array schema");r=sg_seq(c,SG_ARRAY,b->length,NULL,NULL);if(c->status)return NULL;for(i=0;i<b->length;i++)r->items[i]=sg_pos_field(c,a,(int64_t)i,sg_text(b->items[i]));return r;}
    if(!strcmp(fn,"list")){if(!a)return sg_seq(c,SG_ARRAY,0,NULL,NULL);if(a->kind==SG_STRING){r=sg_seq(c,SG_ARRAY,a->length,NULL,NULL);if(!r||c->status)return NULL;for(i=0;i<a->length;i++)r->items[i]=sg_int(c,(unsigned char)a->text[i]);return r;}if(!sg_sequence(a))return sg_fail(c,SG_TYPE,"sequence conversion");return sg_seq(c,SG_ARRAY,a->length,a->items,NULL);}
    if(!strcmp(fn,"len"))return sg_int(c,a?(int64_t)a->length:0);
    if(!strcmp(fn,"bool"))return sg_bool(c,sg_truth(a));
    if(!strcmp(fn,"Path")&&n==1&&a&&a->kind==SG_STRING)return a;
    if(!strcmp(fn,"str")||!strcmp(fn,"format")){if(b&&b->length)return sg_fail(c,SG_UNSUPPORTED,"format specifier");return sg_repr(c,a);}
    if(!strcmp(fn,"float"))return sg_real(c,a&&a->kind==SG_STRING?strtod(a->text,NULL):sg_d(a));
    if(!strcmp(fn,"int"))return sg_int(c,a&&a->kind==SG_STRING?strtoll(a->text,NULL,10):sg_i(a));
    if(!strcmp(fn,"round"))return sg_int(c,(int64_t)sg_round_even(sg_d(a)));
    if(!strcmp(fn,"sgl"))return sg_sgl(c,a);
    if(!strcmp(fn,"integer_coerce")||!strcmp(fn,"integer_convert")||!strcmp(fn,"integer_bits_value"))return sg_narrow(c,a,(int)sg_i(b),sg_truth(d));
    if(!strcmp(fn,"numeric_cast"))return sg_type_cast(c,a,b,d);
    if(!strcmp(fn,"coerce_shape"))return sg_shape(c,a,b);
    if(!strcmp(fn,"fixed_value")||!strcmp(fn,"fixed_bits")) {
        int width=(int)sg_i(b),ib=(int)sg_i(d),sign=sg_truth(e);double raw=ldexp(sg_d(a),width-ib),lo=-ldexp(1.0,width-1),hi=ldexp(1.0,width-sign)-1;
        if(width<1||width>53||!isfinite(raw))return sg_fail(c,SG_TYPE,"fixed-point width or finite value");if(!sign)lo=0;
        if(!strcmp(fn,"fixed_bits")){if(raw!=floor(raw)||raw<lo||raw>hi)return sg_fail(c,SG_TYPE,"fixed-point cast is not representable");return sg_int(c,(int64_t)raw);}
        if(n!=6)return sg_fail(c,SG_ARGUMENT,"fixed-point modes required");
        if(sg_is(args[4].value,"floor"))raw=floor(raw);else if(sg_is(args[4].value,"nearest_even"))raw=sg_round_even(raw);else return sg_fail(c,SG_UNSUPPORTED,"fixed-point rounding");
        if(sg_is(args[5].value,"saturate")){if(raw<lo)raw=lo;if(raw>hi)raw=hi;}
        else if(sg_is(args[5].value,"wrap")){raw=fmod(raw,ldexp(1.0,width));if(raw<0)raw+=ldexp(1.0,width);if(sign&&raw>hi)raw-=ldexp(1.0,width);}
        else return sg_fail(c,SG_UNSUPPORTED,"fixed-point overflow");return sg_real(c,ldexp(raw,ib-width));
    }
    if(!strcmp(fn,"join_numbers")){int w=(int)sg_i(d);uint64_t mask;if(w<1||w>32)return sg_fail(c,SG_TYPE,"Join Numbers width");mask=(UINT64_C(1)<<w)-1;return sg_int(c,(int64_t)((((uint64_t)sg_i(a)&mask)<<w)|((uint64_t)sg_i(b)&mask)));}
    if(!strcmp(fn,"number_to_bools")){k=sg_i(b);if(k<1||k>64)return sg_fail(c,SG_TYPE,"boolean bit width");r=sg_seq(c,SG_ARRAY,(size_t)k,NULL,NULL);if(!r||c->status)return NULL;for(i=0;i<(size_t)k;i++)r->items[i]=sg_bool(c,((uint64_t)sg_i(a)>>i)&1);return r;}
    if(!strcmp(fn,"bools_to_number")){uint64_t bits=0;k=sg_i(b);if(k<1||k>64||!sg_sequence(a))return sg_fail(c,SG_TYPE,"boolean bit array");for(i=0;i<a->length&&i<(size_t)k;i++)if(sg_truth(a->items[i]))bits|=UINT64_C(1)<<i;return sg_narrow(c,sg_int(c,(int64_t)bits),(int)k,sg_truth(d));}
    if(!strcmp(fn,"range")){int64_t start=n>1?sg_i(a):0,stop=n>1?sg_i(b):sg_i(a),step=n>2?sg_i(d):1,count;if(!step)return sg_fail(c,SG_TYPE,"zero range step");count=(step>0?(stop<=start?0:(stop-start-1)/step+1):(stop>=start?0:(start-stop-1)/(-step)+1));r=sg_seq(c,SG_ARRAY,(size_t)count,NULL,NULL);if(!r||c->status)return NULL;for(i=0;i<r->length&&sg_tick(c);i++)r->items[i]=sg_int(c,start+(int64_t)i*step);return r;}
    if(!strcmp(fn,"enumerate")){if(!a)return sg_fail(c,SG_TYPE,"enumerate null");r=sg_seq(c,SG_ARRAY,a->length,NULL,NULL);if(!r||c->status)return NULL;for(i=0;i<a->length;i++)r->items[i]=sg_pair(c,sg_int(c,(int64_t)i+sg_i(b)),sg_at(c,a,(int64_t)i));return r;}
    if(!strcmp(fn,"concatenate")) {
        r=sg_seq(c,SG_ARRAY,0,NULL,NULL);
        if(!sg_sequence(a))return sg_fail(c,SG_TYPE,"Build Array inputs");
        for(i=0;i<a->length&&!c->status;i++)r=sg_concat(c,r,a->items[i]);
        k=sg_i(b);
        if(k>1&&!c->status) {
            size_t *sizes;
            if ((uint64_t)k > SIZE_MAX / sizeof(size_t)) return sg_fail(c, SG_BUDGET, "Build Array rank");
            sizes=(size_t *)sg_alloc(c,(size_t)k*sizeof(size_t));
            if(!sizes||!sg_array_shape(c,r,sizes,(size_t)k))return NULL;
            return sg_pad_array(c,r,sizes,(size_t)k,d);
        }
        return r;
    }
    if(!strcmp(fn,"aggregate_logic")) {
        sg_arg values[2] = {{NULL, NULL}, {NULL, NULL}};
        if(!sg_sequence(b) || b->length < 1 || b->length > 2) return sg_fail(c, SG_ARGUMENT, "Boolean operand count");
        for(i=0;i<b->length;i++)values[i].value=b->items[i];
        return sg_aggregate_logic(c,sg_text(a),values,b->length,d);
    }
    if(!strcmp(fn,"numeric_unary"))return sg_numeric_unary(c,sg_text(a),b,sg_text(d));
    if(!strcmp(fn,"initialize_array")){if(!sg_sequence(b))return sg_fail(c,SG_TYPE,"array dimensions");return sg_initialize(c,a,b,0);}
    if(!strcmp(fn,"index_array")){k=sg_i(b);return a&&k>=0&&(uint64_t)k<a->length?sg_at(c,a,k):sg_copy(c,d);}
    if(!strcmp(fn,"index_row")){k=sg_i(b);return a&&k>=0&&(uint64_t)k<a->length?sg_copy(c,sg_at(c,a,k)):sg_seq(c,SG_ARRAY,0,NULL,NULL);}
    if(!strcmp(fn,"index_cell")) {
        k=sg_i(b);offset=sg_i(d);
        r=a&&k>=0&&(uint64_t)k<a->length?sg_at(c,a,k):NULL;
        return r&&offset>=0&&(uint64_t)offset<r->length?sg_at(c,r,offset):sg_copy(c,e);
    }
    if(!strcmp(fn,"index_column")) {
        k=sg_i(b);
        if(k<0||!a)return sg_seq(c,SG_ARRAY,0,NULL,NULL);
        for(i=0;i<a->length;i++) {
            sg_value *row=a->items[i];
            if(!row||(uint64_t)k>=row->length)return sg_seq(c,SG_ARRAY,0,NULL,NULL);
        }
        r=sg_seq(c,SG_ARRAY,a->length,NULL,NULL);
        if(!r||c->status)return NULL;
        for(i=0;i<a->length&&sg_tick(c);i++)r->items[i]=sg_at(c,a->items[i],k);
        return r;
    }
    if(!strcmp(fn,"array_subset")){k=sg_i(b);if(k<0)k=0;offset=d?sg_i(d):a?(int64_t)a->length:0;if(offset<0)offset=0;return sg_slice(c,a,sg_int(c,k),sg_int(c,k+offset),NULL);}
    if(!strcmp(fn,"search_array")){k=sg_i(d);if(k<0)k=0;if(!sg_sequence(a))return sg_fail(c,SG_TYPE,"search array");for(i=(size_t)k;i<a->length;i++)if(sg_equal(a->items[i],b))return sg_int(c,(int64_t)i);return sg_int(c,-1);}
    if(!strcmp(fn,"replace_fields")){r=sg_copy(c,a);if(!sg_sequence(b))return sg_fail(c,SG_TYPE,"cluster updates");for(i=0;i<b->length&&!c->status;i++){sg_value *update=b->items[i],*path=sg_at(c,update,0),*v=r,*replacement=sg_at(c,update,1);if(!path||!path->length)return sg_fail(c,SG_TYPE,"empty field path");for(j=0;j<path->length&&!c->status;j++){sg_value *part=path->items[j];k=sg_i(sg_at(c,part,0));if(!sg_sequence(v)||k<0||(uint64_t)k>=v->length)return sg_fail(c,SG_BOUNDS,"cluster update path");if(j+1==path->length)v->items[k]=replacement;else v=v->items[k];}}return r;}
    if(!strcmp(fn,"replace_typed")){r=sg_copy(c,a);offset=0;if(!sg_sequence(r)||!sg_sequence(b))return sg_fail(c,SG_TYPE,"replace array");for(i=0;i<b->length&&!c->status;i++){sg_value *u=b->items[i],*start=sg_at(c,u,0),*replacement=sg_at(c,u,1);int many=sg_truth(sg_at(c,u,2));k=start?sg_i(start):offset;offset=k+1;for(j=0;j<(many&&replacement?replacement->length:1);j++){int64_t index=k+(int64_t)j;if(index>=0&&(uint64_t)index<r->length)r->items[index]=sg_shape(c,many?sg_at(c,replacement,(int64_t)j):replacement,d);}}return r;}
    if(!strcmp(fn,"replace_substring")){sg_value *before,*after,*removed;if(!a||!b||a->kind!=SG_STRING||b->kind!=SG_STRING)return sg_fail(c,SG_TYPE,"replace substring");offset=sg_i(d);if(offset<0)offset=0;if((uint64_t)offset>a->length)offset=(int64_t)a->length;k=e?sg_i(e):(int64_t)b->length;if(k<0)k=0;before=sg_slice(c,a,sg_int(c,0),sg_int(c,offset),NULL);removed=sg_slice(c,a,sg_int(c,offset),sg_int(c,offset+k),NULL);after=sg_slice(c,a,sg_int(c,offset+k),NULL,NULL);return sg_pair(c,removed,sg_concat(c,sg_concat(c,before,b),after));}
    if(!strcmp(fn,"min")||!strcmp(fn,"max")){size_t count=n;sg_value **items=NULL;int maximum=!strcmp(fn,"max");if(n==1&&sg_sequence(a)){count=a->length;items=a->items;}if(!count)return sg_fail(c,SG_ARGUMENT,"empty min/max");r=items?items[0]:a;for(i=1;i<count;i++){sg_value *x=items?items[i]:args[i].value;int cmp=sg_compare(x,r);if(maximum?cmp>0:cmp<0)r=x;}return r;}
    if(!strcmp(fn,"all")){if(!sg_sequence(a))return sg_fail(c,SG_TYPE,"all input");for(i=0;i<a->length;i++)if(!sg_truth(a->items[i]))return sg_bool(c,0);return sg_bool(c,1);}
    if(!strcmp(fn,"sorted")){r=sg_copy(c,a);if(!sg_sequence(r))return sg_fail(c,SG_TYPE,"sorted input");for(i=1;i<r->length;i++){sg_value *x=r->items[i];j=i;while(j&&sg_compare(x,r->items[j-1])<0){r->items[j]=r->items[j-1];j--;}r->items[j]=x;}return r;}
    if(!strcmp(fn,"eq"))return sg_elementwise(c,a,b,"eq");
    if(!strcmp(fn,"float_divide"))return sg_elementwise(c,a,b,"float_divide");
    if(!strcmp(fn,"add"))return sg_elementwise(c,a,b,"+");
    if(!strcmp(fn,"sub"))return sg_elementwise(c,a,b,"-");
    if(!strcmp(fn,"mul"))return sg_elementwise(c,a,b,"*");
    if(!strcmp(fn,"neg"))return sg_elementwise(c,sg_real(c,-1.0),a,"*");
    if(!strcmp(fn,"bytes")){char *s;if(a&&a->kind==SG_STRING)return a;if(!sg_sequence(a))return sg_fail(c,SG_TYPE,"bytes input");s=(char *)sg_alloc(c,a->length+1);if(!s)return NULL;for(i=0;i<a->length;i++){k=sg_i(a->items[i]);if(k<0||k>255)return sg_fail(c,SG_TYPE,"byte out of range");s[i]=(char)k;}return sg_string(c,s,a->length);}
    if(!strcmp(fn,"scan_decimal_u8") && n == 4)
        return sg_scan_decimal_u8(c, a, b, d, args[3].value);
    if(!strcmp(fn,"decimal_number")||!strcmp(fn,"fractional_number")){char *end;double value;int fraction=!strcmp(fn,"fractional_number");offset=sg_i(b);if(offset<0)offset=0;
        if(a&&a->kind==SG_ARRAY){sg_arg nested[5];sg_value *last=sg_int(c,offset);if(n>5)return sg_fail(c,SG_ARGUMENT,"number conversion arguments");memcpy(nested,args,n*sizeof(sg_arg));r=sg_seq(c,SG_ARRAY,a->length,NULL,NULL);if(c->status)return NULL;for(i=0;i<a->length&&!c->status;i++){sg_value *pair;nested[0].value=a->items[i];pair=sg_builtin(c,name,n,nested);r->items[i]=sg_at(c,pair,0);last=sg_at(c,pair,1);}return sg_pair(c,r,last);}
        if(!a||a->kind!=SG_STRING)return sg_fail(c,SG_TYPE,"number text");if((uint64_t)offset>a->length)offset=(int64_t)a->length;value=fraction?strtod(a->text+offset,&end):(double)strtoll(a->text+offset,&end,10);if(end==a->text+offset)return sg_pair(c,d?d:(fraction?sg_real(c,0):sg_int(c,0)),sg_int(c,offset));r=fraction?sg_real(c,value):sg_narrow(c,sg_real(c,value),e?(int)sg_i(e):32,n>4?sg_truth(args[4].value):1);return sg_pair(c,r,sg_int(c,(int64_t)(end-a->text)));}
    if(!strcmp(fn,"flatten_u8")){char byte=(char)sg_i(sg_narrow(c,a,8,0));r=b?b:sg_error(c,0);return sg_pair(c,r,sg_truth(sg_pos_field(c,r,0,"status"))?sg_string(c,"",0):sg_string(c,&byte,1));}
    if(!strcmp(fn,"merge_errors")){sg_value *warning=NULL;if(!sg_sequence(a))return sg_fail(c,SG_TYPE,"merge errors input");for(i=0;i<a->length;i++){sg_value *x=a->items[i];if(!x)continue;if(sg_truth(sg_pos_field(c,x,0,"status")))return x;if(!warning&&sg_i(sg_pos_field(c,x,1,"code")))warning=x;}return warning?warning:sg_error(c,0);}
    if(!strcmp(fn,"flatten_string_array_json")) return sg_flatten_string_array_json(c,a);
    if(!strcmp(fn,"flatten_i32_json")){r=sg_string(c,"[",1);if(!a||a->kind!=SG_ARRAY)return sg_fail(c,SG_TYPE,"Flatten JSON requires I32 array");for(i=0;i<a->length&&!c->status;i++){sg_value *v=a->items[i];if(!v||v->kind!=SG_INT||v->integer<INT32_MIN||v->integer>INT32_MAX)return sg_fail(c,SG_TYPE,"Flatten JSON requires I32 elements");if(i)r=sg_concat(c,r,sg_string(c,",",1));r=sg_concat(c,r,sg_repr(c,v));}return sg_concat(c,r,sg_string(c,"]",1));}
    if(!strcmp(fn,"hls_preprocess")){if(!c->external)return sg_fail(c,SG_EXTERNAL,"HLS external callback is not configured");return c->external(c,"hls_preprocess",n,args,c->user);}
    return sg_fail(c,SG_UNSUPPORTED,name);
}
#endif
