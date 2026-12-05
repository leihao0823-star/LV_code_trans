/* Saved graph value ABI v1. Native C11, no Python or LabVIEW dependency.
 * A context owns all values until sg_dispose; external callbacks share that
 * context. Errors are sticky and must be checked before consuming a result. */
#ifndef LV_SAVED_GRAPH_RUNTIME_V1
#define LV_SAVED_GRAPH_RUNTIME_V1
#include <stdint.h>
#include <stddef.h>
#include <stdlib.h>
#include <string.h>
#include <math.h>
#include <stdio.h>
#include <limits.h>
#include <ctype.h>

typedef struct sg_value sg_value;
typedef struct sg_ctx sg_ctx;
typedef struct { const char *name; sg_value *value; } sg_arg;
typedef sg_value *(*sg_external)(sg_ctx *, const char *, size_t, const sg_arg *, void *);
typedef struct sg_block { struct sg_block *next; } sg_block;
enum { SG_INT=1, SG_REAL, SG_BOOL, SG_STRING, SG_ARRAY, SG_CLUSTER, SG_MAP, SG_VARIANT };
enum { SG_OK=0, SG_TYPE=1, SG_BOUNDS, SG_ALLOCATION, SG_BUDGET, SG_UNSUPPORTED, SG_EXTERNAL, SG_ARGUMENT };
struct sg_value {
    int kind;
    int64_t integer;
    double real;
    size_t length;
    char *text;
    sg_value **items;
    const char **names;
};
struct sg_ctx {
    int status;
    const char *diagnostic;
    const char *location, *failure_location;
    size_t used, limit, steps, step_limit;
    sg_block *blocks;
    sg_external external;
    void *user;
};
static inline void sg_init(sg_ctx *c) {
    memset(c,0,sizeof(*c)); c->limit=256u*1024u*1024u; c->step_limit=10000000u;
}
static inline void sg_dispose(sg_ctx *c) {
    sg_block *p=c->blocks;
    while(p) { sg_block *next=p->next; free(p); p=next; }
    c->blocks=NULL; c->used=0;
}
static inline sg_value *sg_fail(sg_ctx *c,int status,const char *message) {
    if(!c->status) { c->status=status; c->diagnostic=message; c->failure_location=c->location; } return NULL;
}
static inline int sg_tick(sg_ctx *c) {
    if(c->status) return 0;
    if(c->steps++>=c->step_limit) { sg_fail(c,SG_BUDGET,"execution step budget"); return 0; }
    return 1;
}
static inline void *sg_alloc(sg_ctx *c,size_t n) {
    sg_block *b;
    if(c->status) return NULL;
    if(n>SIZE_MAX-sizeof(*b) || c->used>c->limit || n+sizeof(*b)>c->limit-c->used) {
        sg_fail(c,SG_BUDGET,"value allocation budget"); return NULL;
    }
    b=(sg_block *)calloc(1,sizeof(*b)+n);
    if(!b) { sg_fail(c,SG_ALLOCATION,"allocation failed"); return NULL; }
    b->next=c->blocks;c->blocks=b;c->used+=sizeof(*b)+n;return b+1;
}
static inline sg_value *sg_new(sg_ctx *c,int kind) {
    sg_value *v=(sg_value *)sg_alloc(c,sizeof(*v));if(v)v->kind=kind;return v;
}
static inline sg_value *sg_int(sg_ctx *c,int64_t x) {sg_value *v=sg_new(c,SG_INT);if(v)v->integer=x;return v;}
static inline sg_value *sg_real(sg_ctx *c,double x) {sg_value *v=sg_new(c,SG_REAL);if(v)v->real=x;return v;}
static inline sg_value *sg_bool(sg_ctx *c,int x) {sg_value *v=sg_new(c,SG_BOOL);if(v)v->integer=!!x;return v;}
static inline sg_value *sg_string(sg_ctx *c,const char *s,size_t n) {
    sg_value *v=sg_new(c,SG_STRING);char *p=(char *)sg_alloc(c,n+1);
    if(v && p) {if(n)memcpy(p,s,n);p[n]=0;v->text=p;v->length=n;}return v;
}
static inline sg_value *sg_seq(sg_ctx *c,int kind,size_t n,sg_value **items,const char **names) {
    sg_value *v=sg_new(c,kind);
    if(n>SIZE_MAX/sizeof(void *))return sg_fail(c,SG_BUDGET,"sequence size overflow");
    if(!v)return NULL;v->length=n;
    v->items=(sg_value **)sg_alloc(c,n*sizeof(void *));
    if(n && items && v->items)memcpy(v->items,items,n*sizeof(void *));
    if(names) {v->names=(const char **)sg_alloc(c,n*sizeof(void *));if(v->names)memcpy(v->names,names,n*sizeof(void *));}
    return v;
}
static inline int sg_sequence(sg_value *v) {return v && (v->kind==SG_ARRAY||v->kind==SG_CLUSTER||v->kind==SG_MAP||v->kind==SG_VARIANT);}
static inline int64_t sg_i(sg_value *v) {return !v?0:v->kind==SG_REAL?(int64_t)v->real:v->integer;}
static inline double sg_d(sg_value *v) {return !v?0:v->kind==SG_REAL?v->real:(double)v->integer;}
static inline int sg_truth(sg_value *v) {return v && (v->kind==SG_REAL?v->real!=0:v->kind<=SG_BOOL?v->integer!=0:v->length!=0);}
static inline const char *sg_text(sg_value *v) {return v && v->kind==SG_STRING?v->text:"";}
static inline int sg_is(sg_value *v,const char *s) {return v && v->kind==SG_STRING && strlen(s)==v->length && !memcmp(v->text,s,v->length);}
static inline sg_value *sg_at(sg_ctx *c,sg_value *v,int64_t n) {
    if(!v)return sg_fail(c,SG_TYPE,"indexing null");
    if(n<0)n+=(int64_t)v->length;
    if(n<0 || (uint64_t)n>=v->length)return sg_fail(c,SG_BOUNDS,"index out of range");
    if(v->kind==SG_STRING)return sg_string(c,v->text+n,1);
    if(!sg_sequence(v))return sg_fail(c,SG_TYPE,"value is not indexable");
    return v->items[n];
}
static inline sg_value *sg_field(sg_ctx *c,sg_value *v,const char *name) {
    size_t i;
    if (v && v->kind == SG_MAP && !v->names) {
        /* Map literals store alternating keys and values. The last duplicate wins. */
        size_t length = strlen(name);
        if (v->length % 2) return sg_fail(c, SG_TYPE, "incomplete map entry");
        for (i = v->length; i > 0; i -= 2) {
            sg_value *key = v->items[i - 2];
            if (key && key->kind == SG_STRING && key->length == length &&
                !memcmp(key->text, name, length)) return v->items[i - 1];
        }
    }
    if (v && v->names)
        for (i = 0; i < v->length; i++)
            if (v->names[i] && !strcmp(v->names[i], name)) return v->items[i];
    return sg_fail(c,SG_TYPE,"missing named field");
}
static inline sg_value *sg_copy(sg_ctx *c,sg_value *v) {
    size_t i;sg_value *r;if(!sg_sequence(v))return v;
    r=sg_seq(c,v->kind,v->length,NULL,v->names);if(!r||c->status)return NULL;
    for(i=0;i<v->length;i++)r->items[i]=sg_copy(c,v->items[i]);return r;
}
static inline int sg_equal(sg_value *a,sg_value *b) {
    size_t i;if(!a||!b)return a==b;
    if(a->kind<=SG_BOOL && b->kind<=SG_BOOL)return (a->kind==SG_REAL||b->kind==SG_REAL)?sg_d(a)==sg_d(b):a->integer==b->integer;
    if(a->kind==SG_STRING && b->kind==SG_STRING)return a->length==b->length && !memcmp(a->text,b->text,a->length);
    if(sg_sequence(a)&&sg_sequence(b)&&a->length==b->length) {for(i=0;i<a->length;i++)if(!sg_equal(a->items[i],b->items[i]))return 0;return 1;}
    return 0;
}
static inline int sg_compare(sg_value *a,sg_value *b) {
    if(a&&b&&a->kind==SG_STRING&&b->kind==SG_STRING) {size_t n=a->length<b->length?a->length:b->length;int x=memcmp(a->text,b->text,n);return x?x:(a->length>b->length)-(a->length<b->length);}
    if(a&&b&&a->kind!=SG_REAL&&b->kind!=SG_REAL&&a->kind<=SG_BOOL&&b->kind<=SG_BOOL)return (a->integer>b->integer)-(a->integer<b->integer);
    return (sg_d(a)>sg_d(b))-(sg_d(a)<sg_d(b));
}
static inline sg_value *sg_cmp(sg_ctx *c,const char *op,sg_value *a,sg_value *b) {
    size_t i;int yes=0;
    if(!strcmp(op,"=="))yes=sg_equal(a,b);else if(!strcmp(op,"!="))yes=!sg_equal(a,b);
    else if(!strcmp(op,"is"))yes=a==b;else if(!strcmp(op,"is not"))yes=a!=b;
    else if(!strcmp(op,"<"))yes=sg_compare(a,b)<0;else if(!strcmp(op,">"))yes=sg_compare(a,b)>0;
    else if(!strcmp(op,"<="))yes=sg_compare(a,b)<=0;else if(!strcmp(op,">="))yes=sg_compare(a,b)>=0;
    else if(!strcmp(op,"in")||!strcmp(op,"not in")) {if(sg_sequence(b))for(i=0;i<b->length;i++)if(sg_equal(a,b->items[i])){yes=1;break;}if(!strcmp(op,"not in"))yes=!yes;}
    else return sg_fail(c,SG_UNSUPPORTED,"comparison operator");return sg_bool(c,yes);
}
static inline sg_value *sg_concat(sg_ctx *c,sg_value *a,sg_value *b) {
    sg_value *r;if(!a||!b||a->kind!=b->kind)return sg_fail(c,SG_TYPE,"incompatible concatenation");
    if(a->length>SIZE_MAX-b->length)return sg_fail(c,SG_BUDGET,"concatenation overflow");
    if(a->kind==SG_STRING) {char *s=(char *)sg_alloc(c,a->length+b->length+1);if(!s)return NULL;memcpy(s,a->text,a->length);memcpy(s+a->length,b->text,b->length);return sg_string(c,s,a->length+b->length);}
    if(!sg_sequence(a))return sg_fail(c,SG_TYPE,"concatenation requires sequence");
    r=sg_seq(c,SG_ARRAY,a->length+b->length,NULL,NULL);if(!r||c->status)return NULL;
    memcpy(r->items,a->items,a->length*sizeof(void *));memcpy(r->items+a->length,b->items,b->length*sizeof(void *));return r;
}
static inline sg_value *sg_binary(sg_ctx *c,const char *op,sg_value *a,sg_value *b) {
    int64_t x=sg_i(a),y=sg_i(b);double u=sg_d(a),v=sg_d(b);int real=(a&&a->kind==SG_REAL)||(b&&b->kind==SG_REAL);
    if(!strcmp(op,"+")&&a&&(sg_sequence(a)||a->kind==SG_STRING))return sg_concat(c,a,b);
    if(!strcmp(op,"*" )&&a&&(sg_sequence(a)||a->kind==SG_STRING)) {sg_value *r=a->kind==SG_STRING?sg_string(c,"",0):sg_seq(c,a->kind,0,NULL,NULL);int64_t i;for(i=0;i<y&&sg_tick(c);i++)r=sg_concat(c,r,a);return r;}
    if(!strcmp(op,"+"))return real?sg_real(c,u+v):sg_int(c,(int64_t)((uint64_t)x+(uint64_t)y));
    if(!strcmp(op,"-"))return real?sg_real(c,u-v):sg_int(c,(int64_t)((uint64_t)x-(uint64_t)y));
    if(!strcmp(op,"*"))return real?sg_real(c,u*v):sg_int(c,(int64_t)((uint64_t)x*(uint64_t)y));
    if(!strcmp(op,"/")) {if(v==0)return sg_fail(c,SG_TYPE,"division by zero");return sg_real(c,u/v);}
    if(!strcmp(op,"//")||!strcmp(op,"%")) {
        if(v==0)return sg_fail(c,SG_TYPE,"division by zero");
        if(real)return sg_real(c,!strcmp(op,"//")?floor(u/v):u-floor(u/v)*v);
        if(x==INT64_MIN&&y==-1)return sg_fail(c,SG_TYPE,"integer division overflow");
        {int64_t q=x/y,r=x%y;if(r&&((r<0)!=(y<0))){q--;r+=y;}return sg_int(c,!strcmp(op,"//")?q:r);}
    }
    if(!strcmp(op,"**"))return real||y<0?sg_real(c,pow(u,v)):sg_int(c,(int64_t)pow(u,v));
    if(!strcmp(op,"&"))return sg_int(c,x&y);if(!strcmp(op,"|"))return sg_int(c,x|y);if(!strcmp(op,"^"))return sg_int(c,x^y);
    if(!strcmp(op,"<<")||!strcmp(op,">>")) {if(y<0||y>=64)return sg_fail(c,SG_TYPE,"shift width");return sg_int(c,!strcmp(op,"<<")?(int64_t)((uint64_t)x<<y):(x>=0?x>>y:(int64_t)~((~(uint64_t)x)>>y)));}
    return sg_fail(c,SG_UNSUPPORTED,"binary operator");
}
static inline sg_value *sg_unary(sg_ctx *c,const char *op,sg_value *a) {
    if(!strcmp(op,"not"))return sg_bool(c,!sg_truth(a));if(!strcmp(op,"+"))return a;
    if(!strcmp(op,"~"))return sg_int(c,~sg_i(a));if(!strcmp(op,"-"))return a&&a->kind==SG_REAL?sg_real(c,-a->real):sg_int(c,(int64_t)(0-(uint64_t)sg_i(a)));
    return sg_fail(c,SG_UNSUPPORTED,"unary operator");
}
static inline sg_value *sg_slice(sg_ctx *c,sg_value *v,sg_value *start,sg_value *stop,sg_value *step) {
    int64_t n=v?(int64_t)v->length:0,k=step?sg_i(step):1,a=start?sg_i(start):(k<0?n-1:0),b=stop?sg_i(stop):(k<0?-1:n),i;size_t count=0;sg_value *r;
    if(!v || (!sg_sequence(v)&&v->kind!=SG_STRING)||!k)return sg_fail(c,SG_TYPE,"invalid slice");
    if(start&&a<0)a+=n;if(stop&&b<0)b+=n;
    if(k>0){if(a<0)a=0;if(a>n)a=n;if(b<0)b=0;if(b>n)b=n;if(a<b)count=(size_t)((b-a-1)/k+1);}
    else {if(a<0)a=-1;if(a>=n)a=n-1;if(b<0)b=-1;if(b>=n)b=n-1;if(a>b)count=(size_t)((a-b-1)/(-k)+1);}
    r=v->kind==SG_STRING?sg_new(c,SG_STRING):sg_seq(c,v->kind,count,NULL,NULL);if(!r||c->status)return NULL;
    if(v->kind==SG_STRING) {r->text=(char *)sg_alloc(c,count+1);r->length=count;}
    for(i=0;i<(int64_t)count&&!c->status;i++) {if(v->kind==SG_STRING)r->text[i]=v->text[a+i*k];else r->items[i]=v->items[a+i*k];}return r;
}
static inline sg_value *sg_argument(sg_ctx *c,size_t n,const sg_arg *args,size_t position,const char *name) {
    size_t i;sg_value *r=NULL;int found=0;
    for(i=0;i<n;i++)if((!args[i].name&&i==position)||(args[i].name&&!strcmp(args[i].name,name))) {if(found++)return sg_fail(c,SG_ARGUMENT,"duplicate argument");r=args[i].value;}return r;
}
static inline int sg_has_arg(size_t n,const sg_arg *args,size_t pos,const char *name) {
    size_t i;for(i=0;i<n;i++)if((!args[i].name&&i==pos)||(args[i].name&&!strcmp(args[i].name,name)))return 1;return 0;
}
static inline int sg_validate_args(sg_ctx *c,size_t n,const sg_arg *args,size_t count,const char **names) {
    size_t i,j;if(n>count){sg_fail(c,SG_ARGUMENT,"too many arguments");return 0;}
    for(i=0;i<n;i++)if(args[i].name) {for(j=0;j<count;j++)if(!strcmp(args[i].name,names[j]))break;if(j==count){sg_fail(c,SG_ARGUMENT,"unknown argument");return 0;}}return 1;
}
static inline void sg_assign_field(sg_ctx *c,sg_value *v,const char *name,sg_value *x) {
    size_t i;if(v&&v->names)for(i=0;i<v->length;i++)if(!strcmp(v->names[i],name)){v->items[i]=x;return;}sg_fail(c,SG_TYPE,"assignment field missing");
}
static inline void sg_assign_index(sg_ctx *c,sg_value *v,sg_value *index,sg_value *x) {
    int64_t i=sg_i(index);if(v&&i<0)i+=(int64_t)v->length;
    if(!sg_sequence(v)||i<0||(uint64_t)i>=v->length){sg_fail(c,SG_BOUNDS,"assignment index");return;}v->items[i]=x;
}
static inline double sg_round_even(double x) {
    double base=floor(x),fraction=x-base;if(fraction>0.5||(fraction==0.5&&fmod(base,2.0)!=0))base+=1.0;return base;
}
static inline sg_value *sg_narrow(sg_ctx *c,sg_value *v,int width,int sign) {
    uint64_t bits,mask;size_t i;sg_value *r;
    if(width<1||width>64)return sg_fail(c,SG_TYPE,"integer width");
    if(sg_sequence(v)){r=sg_seq(c,SG_ARRAY,v->length,NULL,NULL);if(!r||c->status)return NULL;for(i=0;i<v->length;i++)r->items[i]=sg_narrow(c,v->items[i],width,sign);return r;}
    if(v&&v->kind==SG_REAL) {double x=sg_round_even(v->real),lo=sign?-ldexp(1.0,width-1):0,hi=ldexp(1.0,width-sign)-1;if(isnan(x))x=width==32&&!sign?hi:0;if(x<lo)x=lo;if(x>hi)x=hi;
        if(x>=ldexp(1.0,63))return sg_fail(c,SG_UNSUPPORTED,"unsigned 64-bit real conversion");return sg_int(c,(int64_t)x);}
    bits=(uint64_t)sg_i(v);mask=width==64?UINT64_MAX:((UINT64_C(1)<<width)-1);bits&=mask;
    if(sign&&width<64&&(bits&(UINT64_C(1)<<(width-1))))bits|=~mask;return sg_int(c,(int64_t)bits);
}
static inline sg_value *sg_sgl(sg_ctx *c,sg_value *v) {
    size_t i;sg_value *r;if(!sg_sequence(v))return sg_real(c,(double)(float)sg_d(v));
    r=sg_seq(c,SG_ARRAY,v->length,NULL,NULL);if(!r||c->status)return NULL;for(i=0;i<v->length;i++)r->items[i]=sg_sgl(c,v->items[i]);return r;
}
static inline sg_value *sg_builtin(sg_ctx *,const char *,size_t,const sg_arg *);
static inline sg_value *sg_method(sg_ctx *,sg_value *,const char *,size_t,const sg_arg *);
#endif
