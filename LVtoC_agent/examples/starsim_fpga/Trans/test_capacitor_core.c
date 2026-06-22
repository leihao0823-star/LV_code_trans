#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <math.h>
#include <assert.h>
#include "StarSim FPGA Trans Capacitor Core.c"

/**
 * @brief 简单的单元测试框架
 */
void test_normal_operation() {
    printf("Running test_normal_operation...\n");

    ProcessInfo pIn, pOut;
    SystemInfo sIn, sOut;

    // 初始化模拟环境
    init_process_info(&pIn);
    init_system_info(&sIn);

    pIn.edge_index = 10;
    sIn.component_count = 5;
    sIn.lc_info_count = 2;

    const char* comp_name = "C_Test";
    double rc_dt_c = 0.005; // R = 0.005
    double c_par = 0.0001;  // C = 100uF
    double is_init = 1.0;

    // 执行核心逻辑
    star_sim_fpga_trans_capacitor_core(
        comp_name, 1, 2, rc_dt_c, c_par, is_init,
        &pIn, &sIn, &pOut, &sOut
    );

    // 验证 Edge Index 增长 (Resistor + Capacitor = 2 edges)
    assert(pOut.edge_index == 12);

    // 验证组件计数 (增加了 2 个)
    assert(sOut.component_count == 7);
    
    // 验证 LC 信息计数 (增加了 1 个)
    assert(sOut.lc_info_count == 3);

    // 验证电导计算 G = 1/R
    double expected_G = 1.0 / rc_dt_c;
    assert(fabs(sOut.lc_is_info[2].G - expected_G) < 1e-9);
    assert(sOut.lc_is_info[2].C_par == c_par);

    printf("test_normal_operation passed!\n");
}

void test_boundary_condition() {
    printf("Running test_boundary_condition...\n");

    ProcessInfo pIn, pOut;
    SystemInfo sIn, sOut;

    init_process_info(&pIn);
    init_system_info(&sIn);

    // 填满组件数组
    sIn.component_count = MAX_ARRAY_SIZE - 1;

    star_sim_fpga_trans_capacitor_core(
        "Boundary_Test", 1, 2, 0.001, 0.001, 0.0,
        &pIn, &sIn, &pOut, &sOut
    );

    // 验证是否处理了越界保护（原代码应该只能存入一个组件或忽略后续）
    // 在 Pro 版中我们将强化此逻辑
    printf("Boundary check finished (Original behavior observed).\n");
}

int main() {
    test_normal_operation();
    test_boundary_condition();
    printf("\nAll baseline tests finished.\n");
    return 0;
}
