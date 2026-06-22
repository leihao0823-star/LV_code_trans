#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdbool.h>

/* ===================== 宏定义 ===================== */
#define MAX_ARRAY_SIZE 100
#define MAX_NAME_LENGTH 128
#define MAX_VALUES 10

/* ===================== 数据结构定义 ===================== */

/**
 * @brief 电路元件结构体（对应Component）
 */
typedef struct {
    int type;                               // 元件类型
    int edge_index;                         // 边索引
    int from_node;                          // 起始节点
    int to_node;                            // 终止节点
    bool tree_edge;                         // 是否为树边
    double values[MAX_VALUES];              // 元件参数值数组
    int value_count;                        // 参数个数
    char component_name[MAX_NAME_LENGTH];   // 元件名称
} CircuitElement;

/**
 * @brief L/C电流源信息结构体（对应L and C Is Info）
 */
typedef struct {
    int original_type;                      // 原始类型
    int edge_index;                         // 边索引
    int from_node;                          // 起始节点
    int to_node;                            // 终止节点
    int is_index;                           // 电流源索引
    int from_index;                         // 起始索引
    int to_index;                           // 终止索引
    double G;                               // 电导
    double is_init;                         // 初始电流
    double L_par;                           // 电感参数
    double C_par;                           // 电容参数
    double Vs_off_init;                     // 电压源偏移初始值
} LCIsInfo;

/**
 * @brief 开关电流源信息结构体（对应Switch Is Info）
 */
typedef struct {
    int original_type;
    int edge_index;
    int from_node;
    int to_node;
    int is_index;
    int from_index;
    int to_index;
    double G;
    double is_init;
    double L_par;
    double C_par;
    double Vs_off_init;
} SwitchIsInfo;

/**
 * @brief 模型日志条目结构体（修正：对应ModelLogArray）
 */
typedef struct {
    char name[MAX_NAME_LENGTH];             // Name
    char type[MAX_NAME_LENGTH];             // Type
    int edge_index[MAX_ARRAY_SIZE];         // EdgeIndex数组
    int edge_index_count;                   // EdgeIndex数量
    char terminal_name[MAX_NAME_LENGTH];    // Terminal name
} ModelLogEntry;

/**
 * @brief 机器初始状态结构体
 */
typedef struct {
    double x[MAX_ARRAY_SIZE];               // 状态变量数组
    double dx_dt[MAX_ARRAY_SIZE];           // 状态变量导数数组
    int x_count;                            // 状态变量数量
} InitialState;

/**
 * @brief 机器信息结构体（对应MachineInfo）
 */
typedef struct {
    int type;                               // 机器类型
    int edge_index[MAX_ARRAY_SIZE];         // 边索引数组
    int is_index[MAX_ARRAY_SIZE];           // 电流源索引数组
    int meas_index[MAX_ARRAY_SIZE];         // 测量索引数组
    int mach_input_index[MAX_ARRAY_SIZE];   // 机器输入索引数组
    double para[MAX_ARRAY_SIZE];            // 参数数组
    double vs_is_initial_values[MAX_ARRAY_SIZE]; // Vs/Is初始值数组
    InitialState initial_state;             // 初始状态
    int mechanical_input;                   // 机械输入
    double phil_to_i[MAX_ARRAY_SIZE];       // Phi到I转换数组
    int edge_index_count;
    int is_index_count;
    int meas_index_count;
    int mach_input_index_count;
    int para_count;
    int vs_is_count;
    int phil_to_i_count;
} MachineInfo;

/**
 * @brief 电流表结构体（对应Ammeters）
 */
typedef struct {
    int type;
    int edge_index;
    int from_node;
    int to_node;
    bool tree_edge;
    double values[MAX_VALUES];
    int value_count;
    char component_name[MAX_NAME_LENGTH];
} Ammeter;

/**
 * @brief 电压表结构体（对应Voltmeters）
 */
typedef struct {
    int P;                                  // 正极节点
    int N;                                  // 负极节点
    char component_name[MAX_NAME_LENGTH];   // 元件名称
} Voltmeter;

/**
 * @brief 变压器结构体（对应Transformer）
 */
typedef struct {
    double V1;                              // 原边电压
    double V2;                              // 副边电压
    int node_1_plus;                        // 原边正节点（1+）
    int node_1_minus;                       // 原边负节点（1-）
    int node_2_plus;                        // 副边正节点（2+）
    int node_2_minus;                       // 副边负节点（2-）
} Transformer;

/**
 * @brief 三绕组变压器结构体（对应3W Transformers）
 */
typedef struct {
    double V1;                              // 第1绕组电压
    double V2;                              // 第2绕组电压
    double V3;                              // 第3绕组电压
    int node_1_plus;                        // 第1绕组正节点
    int node_1_minus;                       // 第1绕组负节点
    int node_2_plus;                        // 第2绕组正节点
    int node_2_minus;                       // 第2绕组负节点
    int node_3_plus;                        // 第3绕组正节点
    int node_3_minus;                       // 第3绕组负节点
} ThreeWindingTransformer;

/**
 * @brief YYg变压器结构体
 */
typedef struct {
    int id;                                 // 变压器ID
    int node;                               // 连接节点
} YYgTrans;

/**
 * @brief 3YYg变压器集合结构体（对应3YYg）
 */
typedef struct {
    YYgTrans yyg_1[MAX_ARRAY_SIZE];         // 第一种YYg变压器
    int yyg_1_count;
    YYgTrans yyg_2_3[MAX_ARRAY_SIZE];       // 第2/3种YYg变压器
    int yyg_2_3_count;
    YYgTrans yn[MAX_ARRAY_SIZE];            // Yn变压器
    int yn_count;
} YYgTransformers;

/**
 * @brief 电源结构体（对应S）
 */
typedef struct {
    int type;
    int index1[MAX_ARRAY_SIZE];
    int index2[MAX_ARRAY_SIZE];
    int index3[MAX_ARRAY_SIZE];
    char string[MAX_NAME_LENGTH];
    int type_ii;
    int index4[MAX_ARRAY_SIZE];
    int index1_count;
    int index2_count;
    int index3_count;
    int index4_count;
} Source;

/**
 * @brief Coef系数结构体（修正：Coef数组中的元素）
 */
typedef struct {
    double c[MAX_ARRAY_SIZE];               // c数组
    int c_count;                            // c数组数量
} CoefEntry;

/**
 * @brief 桥接信息结构体（对应Bridge）
 */
typedef struct {
    char bridge_name[MAX_NAME_LENGTH];
    int bridge_type;
    int num_of_bridges;
    double vc_init;
    bool keep_vc_at_vc_init;
    double dt;
    double dt_div_2c;
    bool enable_idc;
} Bridge;

/**
 * @brief C桥信息结构体（修正：对应CBridgesInfo）
 */
typedef struct {
    char names[MAX_ARRAY_SIZE][MAX_NAME_LENGTH]; // 名称数组
    int vi_index[MAX_ARRAY_SIZE];           // VI索引数组
    CoefEntry coef[MAX_ARRAY_SIZE];         // Coef结构体数组（修正）
    Bridge bridge;                          // 桥接信息
    int names_count;
    int vi_index_count;
    int coef_count;                         // Coef数组数量
} CBridgeInfo;

/**
 * @brief 多绕组变压器结构体（对应MultiWindingTrans）
 */
typedef struct {
    int windings;                           // 绕组数量
    double v_rate[MAX_ARRAY_SIZE];          // 额定电压数组
    int nodes[MAX_ARRAY_SIZE];              // 节点数组
    int v_rate_count;
    int nodes_count;
} MultiWindingTrans;

/**
 * @brief 电流表信息结构体
 */
typedef struct {
    char names[MAX_ARRAY_SIZE][MAX_NAME_LENGTH];
    int current_index[MAX_ARRAY_SIZE];
    int count;
} AmmeterInfo;

/**
 * @brief 电压表信息结构体
 */
typedef struct {
    char names[MAX_ARRAY_SIZE][MAX_NAME_LENGTH];
    int voltage_index[MAX_ARRAY_SIZE];
    int count;
} VoltmeterInfo;

/**
 * @brief 三相电压电流表信息结构体
 */
typedef struct {
    char names[MAX_ARRAY_SIZE][MAX_NAME_LENGTH];
    int voltage_index[MAX_ARRAY_SIZE];
    int current_index[MAX_ARRAY_SIZE];
    int count;
} ThreePhaseVoltAmmeterInfo;

/**
 * @brief 测量位置集合结构体
 */
typedef struct {
    AmmeterInfo ammeters;
    VoltmeterInfo voltmeters;
    ThreePhaseVoltAmmeterInfo three_phase_meters;
} MeterPositionSet;

/**
 * @brief 处理信息结构体（修正：ModelLogArray是结构体数组）
 */
typedef struct {
    int edge_index;
    int connection_index;
    int ammeter_index;
    ModelLogEntry model_log_array[MAX_ARRAY_SIZE]; // 修正：结构体数组
    int model_log_count;
    int voltmeter_index;
    MeterPositionSet meter_position;
    int virtual_switch_index;
} ProcessInfo;

/**
 * @brief 系统信息结构体
 */
typedef struct {
    CircuitElement components[MAX_ARRAY_SIZE];
    int component_count;
    
    MachineInfo machine_info[MAX_ARRAY_SIZE];
    int machine_info_count;
    
    Ammeter ammeters[MAX_ARRAY_SIZE];
    int ammeter_count;
    
    int circuit_index[MAX_ARRAY_SIZE];
    int circuit_index_count;
    
    int switch_index[MAX_ARRAY_SIZE];
    int switch_index_count;
    
    Voltmeter voltmeters[MAX_ARRAY_SIZE];
    int voltmeter_count;
    
    double numeric;
    
    SwitchIsInfo switch_is_info[MAX_ARRAY_SIZE];
    int switch_is_info_count;
    
    LCIsInfo lc_is_info[MAX_ARRAY_SIZE];
    int lc_info_count;
    
    double dt;
    
    Transformer transformers[MAX_ARRAY_SIZE];
    int transformer_count;
    
    CircuitElement trans_legs[MAX_ARRAY_SIZE];
    int trans_leg_count;
    
    ThreeWindingTransformer three_w_transformers[MAX_ARRAY_SIZE];
    int three_w_trans_count;
    
    YYgTransformers yyg_transformers;       // 3YYg结构
    
    Source sources[MAX_ARRAY_SIZE];
    int source_count;
    
    CBridgeInfo c_bridges[MAX_ARRAY_SIZE];  // 修正后的CBridgeInfo
    int c_bridge_count;
    
    MultiWindingTrans multi_winding_trans[MAX_ARRAY_SIZE];
    int multi_winding_trans_count;
} SystemInfo;

/* ===================== 函数声明 ===================== */

void star_sim_trans_components_bundle(
    const char* component_name,
    int current_edge_index,
    double* values,
    int value_count,
    bool* tree_edge,
    int from,
    int to,
    int type,
    int* next_edge_index,
    CircuitElement* circuit_element
);

void star_sim_fpga_trans_capacitor_core(
    const char* name,
    int from_node,
    int to_node,
    double rc_dt_c,
    double c_par,
    double is_init,
    ProcessInfo* process_info_in,
    SystemInfo* system_info_in,
    ProcessInfo* process_info_out,
    SystemInfo* system_info_out
);

/* ===================== 函数实现 ===================== */

void star_sim_trans_components_bundle(
    const char* component_name,
    int current_edge_index,
    double* values,
    int value_count,
    bool* tree_edge,
    int from,
    int to,
    int type,
    int* next_edge_index,
    CircuitElement* circuit_element
) {
    *next_edge_index = current_edge_index + 1;
    
    circuit_element->type = type;
    circuit_element->edge_index = current_edge_index;
    circuit_element->from_node = from;
    circuit_element->to_node = to;
    
    if (tree_edge != NULL) {
        circuit_element->tree_edge = *tree_edge;
    } else {
        circuit_element->tree_edge = false;
    }
    
    circuit_element->value_count = value_count;
    
    for (int i = 0; i < value_count && i < MAX_VALUES; i++) {
        circuit_element->values[i] = values[i];
    }
    
    strncpy(circuit_element->component_name, component_name, MAX_NAME_LENGTH - 1);
    circuit_element->component_name[MAX_NAME_LENGTH - 1] = '\0';
}

void star_sim_fpga_trans_capacitor_core(
    const char* name,
    int from_node,
    int to_node,
    double rc_dt_c,
    double c_par,
    double is_init,
    ProcessInfo* process_info_in,
    SystemInfo* system_info_in,
    ProcessInfo* process_info_out,
    SystemInfo* system_info_out
) {
    int current_edge_index = process_info_in->edge_index;
    double G = 1.0 / rc_dt_c;
    
    double resistance_values[1] = {rc_dt_c};
    CircuitElement resistance_element;
    int next_edge_index1;
    
    star_sim_trans_components_bundle(
        name, current_edge_index, resistance_values, 1, NULL,
        from_node, to_node, 5, &next_edge_index1, &resistance_element
    );
    
    CircuitElement capacitor_element;
    int next_edge_index2;
    
    star_sim_trans_components_bundle(
        name, next_edge_index1, NULL, 0, NULL,
        from_node, to_node, 21, &next_edge_index2, &capacitor_element
    );
    
    memcpy(process_info_out, process_info_in, sizeof(ProcessInfo));
    process_info_out->edge_index = next_edge_index2;
    
    memcpy(system_info_out, system_info_in, sizeof(SystemInfo));
    
    int comp_idx = system_info_out->component_count;
    if (comp_idx < MAX_ARRAY_SIZE) {
        system_info_out->components[comp_idx] = resistance_element;
        system_info_out->component_count++;
        comp_idx++;
    }
    
    if (comp_idx < MAX_ARRAY_SIZE) {
        system_info_out->components[comp_idx] = capacitor_element;
        system_info_out->component_count++;
    }
    
    int lc_idx = system_info_out->lc_info_count;
    if (lc_idx < MAX_ARRAY_SIZE) {
        system_info_out->lc_is_info[lc_idx].original_type = 2;
        system_info_out->lc_is_info[lc_idx].edge_index = capacitor_element.edge_index;
        system_info_out->lc_is_info[lc_idx].from_node = capacitor_element.from_node;
        system_info_out->lc_is_info[lc_idx].to_node = capacitor_element.to_node;
        system_info_out->lc_is_info[lc_idx].is_index = 0;
        system_info_out->lc_is_info[lc_idx].from_index = 0;
        system_info_out->lc_is_info[lc_idx].to_index = 1;
        system_info_out->lc_is_info[lc_idx].G = G;
        system_info_out->lc_is_info[lc_idx].is_init = is_init;
        system_info_out->lc_is_info[lc_idx].L_par = 0.0;
        system_info_out->lc_is_info[lc_idx].C_par = c_par;
        system_info_out->lc_is_info[lc_idx].Vs_off_init = 0.0;
        system_info_out->lc_info_count++;
    }
}

/* ===================== 辅助函数 ===================== */

void init_process_info(ProcessInfo* info) {
    memset(info, 0, sizeof(ProcessInfo));
    info->edge_index = 0;
    info->connection_index = 0;
    info->ammeter_index = 0;
    info->voltmeter_index = 0;
    info->virtual_switch_index = -50000;
    info->model_log_count = 0;
    info->meter_position.ammeters.count = 0;
    info->meter_position.voltmeters.count = 0;
    info->meter_position.three_phase_meters.count = 0;
}

void init_system_info(SystemInfo* info) {
    memset(info, 0, sizeof(SystemInfo));
    info->component_count = 0;
    info->machine_info_count = 0;
    info->ammeter_count = 0;
    info->circuit_index_count = 0;
    info->switch_index_count = 0;
    info->voltmeter_count = 0;
    info->numeric = 0.0;
    info->switch_is_info_count = 0;
    info->lc_info_count = 0;
    info->dt = 0.0;
    info->transformer_count = 0;
    info->trans_leg_count = 0;
    info->three_w_trans_count = 0;
    info->source_count = 0;
    info->c_bridge_count = 0;
    info->multi_winding_trans_count = 0;
    info->yyg_transformers.yyg_1_count = 0;
    info->yyg_transformers.yyg_2_3_count = 0;
    info->yyg_transformers.yn_count = 0;
}

/* ===================== 打印函数 ===================== */

void print_circuit_element(CircuitElement* element) {
    printf("    元件: %s, 类型: %d, 边: %d, 节点: %d->%d\n", 
           element->component_name, element->type, element->edge_index, 
           element->from_node, element->to_node);
}

void print_lc_is_info(LCIsInfo* info) {
    printf("    类型: %d, 边: %d, 节点: %d->%d\n", 
           info->original_type, info->edge_index, info->from_node, info->to_node);
    printf("    电导G: %.2f S, 初始电流: %.3f A, 电容C: %.6f F\n",
           info->G, info->is_init, info->C_par);
}

void print_model_log(ModelLogEntry* log) {
    printf("    Name: %s, Type: %s, Terminal: %s\n", 
           log->name, log->type, log->terminal_name);
    printf("    EdgeIndex数量: %d\n", log->edge_index_count);
}

void print_c_bridge_info(CBridgeInfo* cbi) {
    printf("    名称数量: %d, VI索引数量: %d, Coef数量: %d\n",
           cbi->names_count, cbi->vi_index_count, cbi->coef_count);
    if (cbi->coef_count > 0) {
        printf("    Coef[0].c数量: %d\n", cbi->coef[0].c_count);
        if (cbi->coef[0].c_count > 0) {
            printf("    Coef[0].c[0] = %.6f\n", cbi->coef[0].c[0]);
        }
    }
    printf("    Bridge名称: %s, 类型: %d, 数量: %d\n",
           cbi->bridge.bridge_name, cbi->bridge.bridge_type, cbi->bridge.num_of_bridges);
}

void print_yyg_transformers(YYgTransformers* yyg) {
    printf("    YYg_1数量: %d, YYg_2_3数量: %d, Yn数量: %d\n",
           yyg->yyg_1_count, yyg->yyg_2_3_count, yyg->yn_count);
}

/* ===================== 测试函数 ===================== */

int main() {
    printf("========== StarSim FPGA Trans Capacitor Core 测试 ==========\n\n");
    
    const char* name = "Capacitor_Bank_1";
    int from_node = 10;
    int to_node = 20;
    double rc_dt_c = 0.001;
    double c_par = 0.0001;
    double is_init = 0.5;
    
    ProcessInfo process_info_in;
    init_process_info(&process_info_in);
    process_info_in.edge_index = 5;
    
    // 测试ModelLogArray（结构体数组）
    process_info_in.model_log_count = 2;
    strcpy(process_info_in.model_log_array[0].name, "Model_1");
    strcpy(process_info_in.model_log_array[0].type, "Capacitor");
    strcpy(process_info_in.model_log_array[0].terminal_name, "T1");
    process_info_in.model_log_array[0].edge_index[0] = 1;
    process_info_in.model_log_array[0].edge_index_count = 1;
    
    strcpy(process_info_in.model_log_array[1].name, "Model_2");
    strcpy(process_info_in.model_log_array[1].type, "Resistor");
    strcpy(process_info_in.model_log_array[1].terminal_name, "T2");
    process_info_in.model_log_array[1].edge_index_count = 0;
    
    SystemInfo system_info_in;
    init_system_info(&system_info_in);
    system_info_in.dt = 0.0001;
    system_info_in.numeric = 100.0;
    
    // 测试CBridgeInfo（修正后的结构）
    system_info_in.c_bridge_count = 1;
    strcpy(system_info_in.c_bridges[0].names[0], "Bridge_1");
    system_info_in.c_bridges[0].names_count = 1;
    system_info_in.c_bridges[0].vi_index[0] = 10;
    system_info_in.c_bridges[0].vi_index_count = 1;
    
    // 测试Coef数组（结构体数组，每个元素包含c数组）
    system_info_in.c_bridges[0].coef_count = 1;
    system_info_in.c_bridges[0].coef[0].c[0] = 0.5;
    system_info_in.c_bridges[0].coef[0].c[1] = 0.3;
    system_info_in.c_bridges[0].coef[0].c_count = 2;
    
    strcpy(system_info_in.c_bridges[0].bridge.bridge_name, "MainBridge");
    system_info_in.c_bridges[0].bridge.bridge_type = 1;
    system_info_in.c_bridges[0].bridge.num_of_bridges = 12;
    system_info_in.c_bridges[0].bridge.vc_init = 100.0;
    system_info_in.c_bridges[0].bridge.keep_vc_at_vc_init = false;
    system_info_in.c_bridges[0].bridge.dt = 0.0001;
    system_info_in.c_bridges[0].bridge.dt_div_2c = 0.00005;
    system_info_in.c_bridges[0].bridge.enable_idc = false;
    
    // 测试3YYg结构
    system_info_in.yyg_transformers.yyg_1_count = 2;
    system_info_in.yyg_transformers.yyg_1[0].id = 1;
    system_info_in.yyg_transformers.yyg_1[0].node = 100;
    system_info_in.yyg_transformers.yyg_1[1].id = 2;
    system_info_in.yyg_transformers.yyg_1[1].node = 200;
    
    system_info_in.yyg_transformers.yyg_2_3_count = 1;
    system_info_in.yyg_transformers.yyg_2_3[0].id = 3;
    system_info_in.yyg_transformers.yyg_2_3[0].node = 300;
    
    system_info_in.yyg_transformers.yn_count = 1;
    system_info_in.yyg_transformers.yn[0].id = 4;
    system_info_in.yyg_transformers.yn[0].node = 400;
    
    system_info_in.component_count = 2;
    system_info_in.lc_info_count = 1;
    
    ProcessInfo process_info_out;
    SystemInfo system_info_out;
    
    printf("【输入参数】\n");
    printf("  元件名称: %s\n", name);
    printf("  节点连接: %d -> %d\n", from_node, to_node);
    printf("  电阻参数 Rc: %.6f Ω\n", rc_dt_c);
    printf("  电容参数 C: %.6f F (%.2f μF)\n\n", c_par, c_par * 1000000);
    
    printf("【ModelLogArray测试】（结构体数组）\n");
    for (int i = 0; i < process_info_in.model_log_count; i++) {
        printf("  日志 %d:\n", i + 1);
        print_model_log(&process_info_in.model_log_array[i]);
    }
    
    printf("\n【CBridgeInfo测试】（修正Coef结构）\n");
    for (int i = 0; i < system_info_in.c_bridge_count; i++) {
        printf("  C桥 %d:\n", i + 1);
        print_c_bridge_info(&system_info_in.c_bridges[i]);
    }
    
    printf("\n【3YYg结构测试】\n");
    print_yyg_transformers(&system_info_in.yyg_transformers);
    
    // 调用核心函数
    star_sim_fpga_trans_capacitor_core(
        name, from_node, to_node, rc_dt_c, c_par, is_init,
        &process_info_in, &system_info_in,
        &process_info_out, &system_info_out
    );
    
    printf("\n\n========== 处理结果 ==========\n\n");
    
    printf("【Process Info更新】\n");
    printf("  新边索引: %d (原: %d)\n", 
           process_info_out.edge_index, process_info_in.edge_index);
    printf("  ModelLogArray数量: %d (保持不变)\n", process_info_out.model_log_count);
    
    printf("\n【新增元件】\n");
    for (int i = system_info_in.component_count; i < system_info_out.component_count; i++) {
        printf("  元件 %d:\n", i - system_info_in.component_count + 1);
        print_circuit_element(&system_info_out.components[i]);
    }
    
    printf("\n【新增L/C信息】\n");
    for (int i = system_info_in.lc_info_count; i < system_info_out.lc_info_count; i++) {
        printf("  L/C信息 %d:\n", i - system_info_in.lc_info_count + 1);
        print_lc_is_info(&system_info_out.lc_is_info[i]);
    }
    
    printf("\n【数据传递验证】\n");
    
    // 验证ModelLogArray传递
    bool log_correct = true;
    for (int i = 0; i < process_info_in.model_log_count; i++) {
        if (strcmp(process_info_out.model_log_array[i].name, process_info_in.model_log_array[i].name) != 0) {
            log_correct = false;
            break;
        }
    }
    printf("  ModelLogArray: %s\n", log_correct ? "? 正确" : "? 错误");
    
    // 验证CBridgeInfo传递
    bool cbridge_correct = (system_info_out.c_bridge_count == system_info_in.c_bridge_count) &&
                           (system_info_out.c_bridges[0].coef[0].c_count == system_info_in.c_bridges[0].coef[0].c_count);
    printf("  CBridgeInfo: %s\n", cbridge_correct ? "? 正确" : "? 错误");
    
    // 验证3YYg传递
    bool yyg_correct = (system_info_out.yyg_transformers.yyg_1_count == system_info_in.yyg_transformers.yyg_1_count) &&
                        (system_info_out.yyg_transformers.yyg_2_3_count == system_info_in.yyg_transformers.yyg_2_3_count) &&
                        (system_info_out.yyg_transformers.yn_count == system_info_in.yyg_transformers.yn_count);
    printf("  3YYg结构: %s\n", yyg_correct ? "? 正确" : "? 错误");
    
    // 验证电导计算
    printf("\n【电导计算验证】\n");
    double expected_G = 1.0 / rc_dt_c;
    int new_lc_idx = system_info_out.lc_info_count - 1;
    printf("  预期G: %.6f S, 实际G: %.6f S\n", expected_G, system_info_out.lc_is_info[new_lc_idx].G);
    printf("  结果: %s\n", 
           (fabs(system_info_out.lc_is_info[new_lc_idx].G - expected_G) < 1e-9) ? "? 正确" : "? 错误");
    
    printf("\n【系统最终状态】\n");
    printf("  总元件数: %d\n", system_info_out.component_count);
    printf("  总L/C信息数: %d\n", system_info_out.lc_info_count);
    
    printf("\n========== 测试完成 ==========\n");
    
    return 0;
}