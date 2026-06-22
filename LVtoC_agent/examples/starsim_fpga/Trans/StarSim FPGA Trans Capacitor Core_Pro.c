#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdbool.h>
#include <math.h>

/* ========================================================================== */
/*                                宏定义与枚举                                  */
/* ========================================================================== */

#define MAX_ARRAY_SIZE   100
#define MAX_NAME_LENGTH  128
#define MAX_VALUES       10

/**
 * @brief 系统运行状态码
 */
typedef enum {
    CAP_CORE_SUCCESS        = 0,
    CAP_CORE_ERR_OVERFLOW   = -1,   /**< 数组空间不足 (MAX_ARRAY_SIZE) */
    CAP_CORE_ERR_INVALID    = -2,   /**< 输入参数非法 */
    CAP_CORE_ERR_DIV_ZERO   = -3    /**< 电流/电阻参数导致的除零错误 */
} CapCoreStatus_t;

/* ========================================================================== */
/*                                数据结构定义                                  */
/* ========================================================================== */

typedef struct {
    int type;
    int edge_index;
    int from_node;
    int to_node;
    bool tree_edge;
    double values[MAX_VALUES];
    int value_count;
    char component_name[MAX_NAME_LENGTH];
} CircuitElement;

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
} LCIsInfo;

typedef struct {
    char name[MAX_NAME_LENGTH];
    char type[MAX_NAME_LENGTH];
    int edge_index[MAX_ARRAY_SIZE];
    int edge_index_count;
    char terminal_name[MAX_NAME_LENGTH];
} ModelLogEntry;

typedef struct {
    int edge_index;
    int connection_index;
    int ammeter_index;
    ModelLogEntry model_log_array[MAX_ARRAY_SIZE];
    int model_log_count;
    int voltmeter_index;
    // ... 其他仪表位置暂略（保持兼容性）
    int virtual_switch_index;
} ProcessInfo_Pro;

typedef struct {
    CircuitElement components[MAX_ARRAY_SIZE];
    int component_count;
    // ... 其他信息 (Machine, Ammeter, Transformer, CBridge 等)
    // 保持原有数组结构兼容性，仅列出核心使用的字段
    LCIsInfo lc_is_info[MAX_ARRAY_SIZE];
    int lc_info_count;
    double dt;
} SystemInfo_Pro;

/* ========================================================================== */
/*                                辅助私有函数                                  */
/* ========================================================================== */

/**
 * @brief 原子化地在系统结构体中添加一个电路元件
 * @private
 */
static inline CapCoreStatus_t _AddSystemComponent(
    SystemInfo_Pro* sys,
    const char* name,
    int edge_idx,
    int from,
    int to,
    int type,
    double value
) {
    if (sys->component_count >= MAX_ARRAY_SIZE) return CAP_CORE_ERR_OVERFLOW;

    CircuitElement* comp = &sys->components[sys->component_count];
    comp->type = type;
    comp->edge_index = edge_idx;
    comp->from_node = from;
    comp->to_node = to;
    comp->tree_edge = false;
    comp->value_count = (type == 5) ? 1 : 0; // 类型 5 为电阻
    
    if (comp->value_count > 0) {
        comp->values[0] = value;
    }

    strncpy(comp->component_name, name, MAX_NAME_LENGTH - 1);
    comp->component_name[MAX_NAME_LENGTH - 1] = '\0';

    sys->component_count++;
    return CAP_CORE_SUCCESS;
}

/* ========================================================================== */
/*                                核心导出函数                                  */
/* ========================================================================== */

/**
 * @brief StarSim FPGA 电容核心处理函数 (性能优化版)
 * 
 * 优化点：
 * 1. 采用原地更新 (In-place update)，消除了 TB 级/KB 级的 memcpy。
 * 2. 增强边界检查，确保不会越界修改 SystemInfo。
 * 3. 引入状态码机制。
 * 
 * @param[in] name          元件名称
 * @param[in] from_node     起始节点
 * @param[in] to_node       终止节点
 * @param[in] rc_dt_c       等效电阻值 (1/G)
 * @param[in] c_par         电容值
 * @param[in] is_init       初始电流
 * @param[in,out] pInfo     处理流程信息结构体 (原地修改)
 * @param[in,out] sInfo     系统信息结构体内 (原地修改)
 * @return CapCoreStatus_t  CAP_CORE_SUCCESS 表示成功，其他为错误码
 */
CapCoreStatus_t StarSim_FPGA_Trans_Capacitor_Core_Pro(
    const char* name,
    int from_node,
    int to_node,
    double rc_dt_c,
    double c_par,
    double is_init,
    ProcessInfo_Pro* pInfo,
    SystemInfo_Pro* sInfo
) {
    /* 1. 输入参数合法性检查 */
    if (!name || !pInfo || !sInfo) return CAP_CORE_ERR_INVALID;
    if (rc_dt_c < 1e-18) return CAP_CORE_ERR_DIV_ZERO; // 防止除零

    /* 2. 资源容量预检查 (需要 2 个组件空位和 1 个 LCIs 空位) */
    if (sInfo->component_count + 2 > MAX_ARRAY_SIZE || 
        sInfo->lc_info_count + 1 > MAX_ARRAY_SIZE) {
        return CAP_CORE_ERR_OVERFLOW;
    }

    /* 3. 电导计算 (G = 1 / R_equiv) */
    double G = 1.0 / rc_dt_c;
    int current_edge = pInfo->edge_index;

    /* 4. 添加第一个元件：等效电阻 (类型 5) */
    _AddSystemComponent(sInfo, name, current_edge, from_node, to_node, 5, rc_dt_c);
    
    /* 5. 添加第二个元件：电容模型 (类型 21) */
    _AddSystemComponent(sInfo, name, current_edge + 1, from_node, to_node, 21, 0.0);

    /* 6. 更新 L/C 信息项 */
    LCIsInfo* lc_info = &sInfo->lc_is_info[sInfo->lc_info_count];
    lc_info->original_type = 2; // 类型 2 表示电容
    lc_info->edge_index    = current_edge + 1;
    lc_info->from_node     = from_node;
    lc_info->to_node       = to_node;
    lc_info->is_index      = 0;
    lc_info->from_index    = 0;
    lc_info->to_index      = 1;
    lc_info->G             = G;
    lc_info->is_init       = is_init;
    lc_info->L_par         = 0.0;
    lc_info->C_par         = c_par;
    lc_info->Vs_off_init   = 0.0;

    sInfo->lc_info_count++;

    /* 7. 更新流程逻辑索引 */
    pInfo->edge_index = current_edge + 2;

    return CAP_CORE_SUCCESS;
}
