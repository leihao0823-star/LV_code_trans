#include <stdio.h>
#include <string.h>
#include <stdbool.h>

/* ========================= 数据结构 ========================= */

typedef struct {
    double v[3];   // A=0 B=1 C=2
} ThreePhase_t;

typedef enum {
    CONN_FALSE = 0,
    CONN_Y,
    CONN_YG,
    CONN_YN,
    CONN_D1,
    CONN_D11
} ConnectionType_t;

/* ========================= 工具函数 ========================= */

static inline void set3(double *dst, double val)
{
    for (int i = 0; i < 3; ++i) dst[i] = val;
}

/* ========================= 连接解析 ========================= */

ConnectionType_t get_connection_type(const char *s)
{
    if (!s) return CONN_FALSE;

    if (strcmp(s, "Y") == 0)   return CONN_Y;
    if (strcmp(s, "Yg") == 0)  return CONN_YG;
    if (strcmp(s, "Yn") == 0)  return CONN_YN;
    if (strcmp(s, "D1") == 0)  return CONN_D1;
    if (strcmp(s, "D11") == 0) return CONN_D11;

    return CONN_FALSE;
}

/* ========================= Y连接 ========================= */

static void process_y(
    ConnectionType_t type,
    int index_in,
    const ThreePhase_t *internal,
    const double *y_in,
    double y_n,
    double *ap,
    double *am,
    double *y_out,
    int *index_out)
{
    int idx;

    switch (type) {
        case CONN_Y:
            idx = index_in + 1;
            y_out[0] = y_in[0];
            y_out[1] = idx;
            *index_out = idx;
            break;

        case CONN_YG:
            idx = 0;
            y_out[0] = y_in[0];
            y_out[1] = 0.0;
            *index_out = index_in;
            break;

        case CONN_YN:
            idx = (int)y_n;
            y_out[0] = y_in[0];
            *index_out = index_in;
            break;

        default:
            idx = 0;
            break;
    }

    for (int i = 0; i < 3; ++i) {
        ap[i] = internal->v[i];
        am[i] = idx;
    }
}

/* ========================= D连接 ========================= */

static void process_d(
    ConnectionType_t type,
    int index_in,
    const ThreePhase_t *abc,
    const ThreePhase_t *internal,
    const double *y_in,
    double *ap,
    double *am,
    double *y_out,
    int *index_out)
{
    // 映射表：{plus来源, minus来源}
    static const int D1_map[3][2] = {
        {0, 1}, // A+:A(int), A-:B(abc)
        {1, 2},
        {2, 0}
    };

    static const int D11_map[3][2] = {
        {0, 2},
        {1, 0},
        {2, 1}
    };

    const int (*map)[2] = (type == CONN_D1) ? D1_map : D11_map;

    for (int i = 0; i < 3; ++i) {
        ap[i] = internal->v[ map[i][0] ];
        am[i] = abc->v[ map[i][1] ];
    }

    // Y点透传（统一1个double，避免错误）
    y_out[0] = y_in[0];
    *index_out = index_in;
}

/* ========================= 主函数 ========================= */

void starSim_fpga_get_3phase_transformer_terminals(
    const char *conn_str,
    int idx_in,
    const ThreePhase_t *abc,
    const ThreePhase_t *internal,
    const double *y_in,
    double y_n,
    double *ap,
    double *am,
    double *y_out,
    int *idx_out)
{
    ConnectionType_t type = get_connection_type(conn_str);

    switch (type) {
        case CONN_Y:
        case CONN_YG:
        case CONN_YN:
            process_y(type, idx_in, internal,
                      y_in, y_n,
                      ap, am, y_out, idx_out);
            break;

        case CONN_D1:
        case CONN_D11:
            process_d(type, idx_in, abc, internal,
                      y_in,
                      ap, am, y_out, idx_out);
            break;

        default:
            set3(ap, 0.0);
            set3(am, 0.0);
            y_out[0] = y_in[0];
            *idx_out = idx_in;
            break;
    }
}

/* ========================= 示例 ========================= */

int main(void)
{
    const char *conn = "D1";
    int idx_in = 1;

    ThreePhase_t abc = {{100, 110, 120}};
    ThreePhase_t internal = {{10, 11, 12}};

    double y_in[1] = {0.0};
    double y_out[1];

    double ap[3], am[3];
    int idx_out;

    starSim_fpga_get_3phase_transformer_terminals(
        conn, idx_in,
        &abc, &internal,
        y_in, 0.0,
        ap, am,
        y_out, &idx_out);

    printf("Conn: %s\n", conn);
    printf("Index Out: %d\n", idx_out);
    printf("ABC+: %.2f %.2f %.2f\n", ap[0], ap[1], ap[2]);
    printf("ABC-: %.2f %.2f %.2f\n", am[0], am[1], am[2]);

    return 0;
}