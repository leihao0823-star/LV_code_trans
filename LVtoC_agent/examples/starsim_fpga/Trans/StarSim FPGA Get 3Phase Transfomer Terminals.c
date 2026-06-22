#include <stdio.h>
#include <string.h>
#include <stdbool.h>

/* 三相数据结构 */
typedef struct {
    double A;
    double B;
    double C;
} ThreePhase_t;

/* 变压器连接类型枚举 */
typedef enum {
    CONN_FALSE = 0,  // 默认/无效连接
    CONN_Y,          // 星形连接
    CONN_Yg,         // 星形接地连接
    CONN_Yn,         // 星形中性点连接
    CONN_D1,         // 三角形连接1
    CONN_D11         // 三角形连接11
} ConnectionType_t;

/* 函数声明 */
ConnectionType_t get_connection_type(const char* connection_str);
void process_y_connection(const ThreePhase_t* internal_abc, 
                          const char* connection_str,
                          int connection_index,
                          const double* y_point_in,
                          double y_n,
                          double* abc_plus,
                          double* abc_minus,
                          double* y_point_out,
                          int* connection_out);
void process_d1_connection(const ThreePhase_t* abc,
                           const ThreePhase_t* internal_abc,
                           const char* connection_str,
                           int connection_index,
                           const double* y_point_in,
                           double* abc_plus,
                           double* abc_minus,
                           double* y_point_out,
                           int* connection_out);

/* 主处理函数 */
void starSim_fpga_get_3phase_transformer_terminals(
    const char* connection_str,           // 连接类型字符串
    int connection_index_in,              // 连接索引输入
    const ThreePhase_t* abc,              // ABC三相输入
    const ThreePhase_t* internal_abc,     // 内部ABC
    const double* y_or_yg_point_in,       // Y或Yg点输入
    double y_n,                           // Yn参数
    double* abc_plus,                     // ABC+输出 (大小为3)
    double* abc_minus,                    // ABC-输出 (大小为3)
    double* y_or_yg_point_out,            // Y或Yg点输出
    int* connection_out)                  // 连接索引输出
{
    ConnectionType_t conn_type = get_connection_type(connection_str);
    
    switch (conn_type) {
        case CONN_FALSE:
            // 默认情况：不做处理，直接传递
            memset(abc_plus, 0, 3 * sizeof(double));
            memset(abc_minus, 0, 3 * sizeof(double));
            memcpy(y_or_yg_point_out, y_or_yg_point_in, 
                   sizeof(double)); // 假设输入数组大小
            *connection_out = connection_index_in;
            break;
            
        case CONN_Y:
        case CONN_Yg:
        case CONN_Yn:
            // Y系列连接处理
            process_y_connection(internal_abc, connection_str, connection_index_in,
                               y_or_yg_point_in, y_n,
                               abc_plus, abc_minus, y_or_yg_point_out,
                               connection_out);
            break;
            
        case CONN_D1:
        case CONN_D11:
            // D系列连接处理
            process_d1_connection(abc, internal_abc, connection_str,
                                connection_index_in, y_or_yg_point_in,
                                abc_plus, abc_minus, y_or_yg_point_out,
                                connection_out);
            break;
            
        default:
            // 未知连接类型
            memset(abc_plus, 0, 3 * sizeof(double));
            memset(abc_minus, 0, 3 * sizeof(double));
            *connection_out = connection_index_in;
            break;
    }
}

/* 解析连接类型字符串 */
ConnectionType_t get_connection_type(const char* connection_str)
{
    if (strcmp(connection_str, "Y") == 0) {
        return CONN_Y;
    } else if (strcmp(connection_str, "Yg") == 0) {
        return CONN_Yg;
    } else if (strcmp(connection_str, "Yn") == 0) {
        return CONN_Yn;
    } else if (strcmp(connection_str, "D1") == 0) {
        return CONN_D1;
    } else if (strcmp(connection_str, "D11") == 0) {
        return CONN_D11;
    } else {
        return CONN_FALSE;
    }
}

/* 处理Y系列连接（Y、Yg、Yn） */
void process_y_connection(const ThreePhase_t* internal_abc,
                          const char* connection_str,
                          int connection_index,
                          const double* y_point_in,
                          double y_n,
                          double* abc_plus,
                          double* abc_minus,
                          double* y_point_out,
                          int* connection_out)
{
    bool is_y_connection = (strcmp(connection_str, "Y") == 0);
    int adjusted_index = connection_index + 1;
    
    // 将三相簇转换为数组
    double internal_array[3] = {
        internal_abc->A,
        internal_abc->B,
        internal_abc->C
    };
    
    // 根据连接类型处理Y点
    int index_for_output;
    double temp_y_point[10]; // 假设足够大的缓冲区
    
    if (strcmp(connection_str, "Yg") == 0) {
        // Yg连接：添加接地标记
        temp_y_point[0] = y_point_in[0];
        temp_y_point[1] = 0.0;
        memcpy(y_point_out, temp_y_point, 2 * sizeof(double));
        index_for_output = 0;
    } else if (strcmp(connection_str, "Y") == 0) {
        // Y连接：使用调整后的索引
        temp_y_point[0] = y_point_in[0];
        temp_y_point[1] = adjusted_index;
        memcpy(y_point_out, temp_y_point, 2 * sizeof(double));
        index_for_output = adjusted_index;
    } else {
        // Yn连接：直接传递
        memcpy(y_point_out, y_point_in, sizeof(double));
        index_for_output = y_n; // 使用Yn参数
    }
    
    // For循环：处理三相输出（修正）
    for (int i = 0; i < 3; i++) {
        abc_minus[i] = index_for_output;        // ABC-输出索引值
        abc_plus[i] = internal_array[i];        // ABC+输出内部ABC数组
    }
    
    // 连接索引输出（使用选择逻辑）
    *connection_out = is_y_connection ? adjusted_index : connection_index;
}



/* 处理D系列连接（D1、D11） */
void process_d1_connection(const ThreePhase_t* abc,
                           const ThreePhase_t* internal_abc,
                           const char* connection_str,
                           int connection_index,
                           const double* y_point_in,
                           double* abc_plus,
                           double* abc_minus,
                           double* y_point_out,
                           int* connection_out)
{
    bool is_d1_connection = (strcmp(connection_str, "D1") == 0);
    
    // 将内部ABC转换为数组
    double internal_array[3] = {
        internal_abc->A,
        internal_abc->B,
        internal_abc->C
    };
    
    // 直接传递Y点
    memcpy(y_or_yg_point_out, y_point_in, sizeof(double));
    *connection_out = connection_index;
    
    // For循环：根据相位索引选择不同的输出组合
    for (int i = 0; i < 3; i++) {
        if (is_d1_connection) {
            // D1连接的相序处理
            switch (i) {
                case 0:  // A相
                    abc_plus[i] = internal_array[0];  // A
                    abc_minus[i] = abc->B; // B
                    break;
                case 1:  // B相
                    abc_plus[i] = internal_array[1];  // B
                    abc_minus[i] = abc->C; // C
                    break;
                case 2:  // C相
                    abc_plus[i] = internal_array[2];  // C
                    abc_minus[i] = abc->A; // A
                    break;
            }
        } else {
            // D11连接的相序处理（反向）
            switch (i) {
                case 0:  // A相
                    abc_plus[i] = internal_array[1];  // B
                    abc_minus[i] = abc->C; // C
                    break;
                case 1:  // B相
                    abc_plus[i] = internal_array[2];  // C
                    abc_minus[i] = abc->A; // A
                    break;
                case 2:  // C相
                    abc_plus[i] = internal_array[0];  // A
                    abc_minus[i] = abc->B; // B
                    break;
            }
        }
    }
}

/* 使用示例 */
int main(void)
{
    // 输入数据
    const char* connection = "Y";
    int connection_index_in = 1;
    ThreePhase_t abc = {100.0, 110.0, 120.0};
    ThreePhase_t internal_abc = {10.0, 11.0, 12.0};
    double y_point_in[10] = {0.0};
    double y_n = 0.0;
    
    // 输出数据
    double abc_plus[3] = {0};
    double abc_minus[3] = {0};
    double y_point_out[10] = {0};
    int connection_out = 0;
    
    // 调用处理函数
    starSim_fpga_get_3phase_transformer_terminals(
        connection,
        connection_index_in,
        &abc,
        &internal_abc,
        y_point_in,
        y_n,
        abc_plus,
        abc_minus,
        y_point_out,
        &connection_out
    );
    
    // 打印结果
    printf("Connection: %s\n", connection);
    printf("Connection Index Out: %d\n", connection_out);
    printf("ABC+: [%.2f, %.2f, %.2f]\n", abc_plus[0], abc_plus[1], abc_plus[2]);
    printf("ABC-: [%.2f, %.2f, %.2f]\n", abc_minus[0], abc_minus[1], abc_minus[2]);
    
    return 0;
}