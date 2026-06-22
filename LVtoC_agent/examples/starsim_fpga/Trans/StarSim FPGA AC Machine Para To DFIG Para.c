#include <stdio.h>
#include <stdlib.h>
#include <math.h>

// 定义常量
#define PI 3.14159265358979323846
#define TWO_PI 6.28318530717958647692

// 数据结构定义
typedef struct {
    double* data;
    int size;
} Array1D;

typedef struct {
    double** data;
    int rows;
    int cols;
} Array2D;

/**
 * @brief AC电机参数转DFIG参数转换函数（修改版）
 * @param para 输入的AC电机参数数组（至少需要9个元素）
 * @param inverse_matrix 输入的逆矩阵（至少需要2行2列）
 * @param dt 时间步长（当前版本未使用）
 * @param para_out 输出的DFIG参数数组
 * @return 0表示成功，-1表示失败
 */
int AC_Machine_Para_To_DFIG_Para(Array1D* para, Array2D* inverse_matrix, 
                                  double dt, Array1D* para_out)
{
    // 参数有效性检查
    if (para == NULL || inverse_matrix == NULL || para_out == NULL) {
        printf("Error: NULL pointer input\n");
        return -1;
    }
    
    if (para->data == NULL || inverse_matrix->data == NULL) {
        printf("Error: NULL data pointer\n");
        return -1;
    }
    
    // 检查Para数组大小（至少需要9个元素：索引0-8）
    if (para->size < 9) {
        printf("Error: Para array size must be at least 9, current size: %d\n", para->size);
        return -1;
    }
    
    // 检查逆矩阵大小（至少需要2行2列）
    if (inverse_matrix->rows < 2 || inverse_matrix->cols < 2) {
        printf("Error: Inverse matrix size must be at least 2x2\n");
        return -1;
    }
    
    // ===== 从Para数组提取参数 =====
    double para_0 = para->data[0];           // Para[0]
    double para_6 = para->data[6];           // Para[6]
    double para_7 = para->data[7];           // Para[7]
    double para_8 = para->data[8];           // Para[8]
    
    // 提取子集 Para[1:5]（索引1到5，共5个元素）
    double para_subset[5];
    for (int i = 0; i < 5; i++) {
        para_subset[i] = para->data[i + 1];
    }
    
    // ===== 从逆矩阵提取参数 =====
    // UID0565 = Inverse_Matrix[0][:]
    // UID056E = Inverse_Matrix[1][:]
    // UID059A = UID0565[0] = Inverse_Matrix[0][0]
    // UID05A0 = UID0565[1] = Inverse_Matrix[0][1]
    // UID0580 = UID056E[1] = Inverse_Matrix[1][1]
    
    double inv_mat_0_0 = inverse_matrix->data[0][0];  // Inverse_Matrix[0][0]
    double inv_mat_0_1 = inverse_matrix->data[0][1];  // Inverse_Matrix[0][1]
    double inv_mat_1_1 = inverse_matrix->data[1][1];  // Inverse_Matrix[1][1]
    
    // ===== 参数计算 =====
    double inverse_param = 1.0 / para_6;           // 1 / Para[6]
    double angular_freq = para_8 * TWO_PI;         // Para[8] * 2π
    double freq_converted = para_0 * TWO_PI;       // Para[0] * 2π
    double scale_factor = para_8 * 1.5;            // Para[8] * 1.5
    
    // ===== 构建输出参数数组 =====
    // 输出数组结构（根据build_array顺序）：
    // [Para[0], Para[0]*2π, Para[1:5], 0, 0, Para[8], Para[8]*1.5, 
    //  inv[0][0], inv[0][1], inv[1][1], Para[8]*2π, 1/Para[6], Para[7]]
    
    int out_size = 1 + 1 + 5 + 2 + 1 + 1 + 3 + 1 + 1 + 1;  // 总共17个元素
    para_out->data = (double*)malloc(out_size * sizeof(double));
    if (para_out->data == NULL) {
        printf("Error: Memory allocation failed\n");
        return -1;
    }
    
    int idx = 0;
    
    // 按照build_array的顺序填充
    para_out->data[idx++] = para_0;              // 0: Para[0]
    para_out->data[idx++] = freq_converted;      // 1: Para[0] * 2π
    
    // 2-6: Para[1:5] 子集
    for (int i = 0; i < 5; i++) {
        para_out->data[idx++] = para_subset[i];
    }
    
    para_out->data[idx++] = 0.0;                 // 7: 填充0
    para_out->data[idx++] = 0.0;                 // 8: 填充0
    para_out->data[idx++] = para_8;              // 9: Para[8]
    para_out->data[idx++] = scale_factor;        // 10: Para[8] * 1.5
    para_out->data[idx++] = inv_mat_0_0;         // 11: Inverse_Matrix[0][0]
    para_out->data[idx++] = inv_mat_0_1;         // 12: Inverse_Matrix[0][1]
    para_out->data[idx++] = inv_mat_1_1;         // 13: Inverse_Matrix[1][1]
    para_out->data[idx++] = angular_freq;        // 14: Para[8] * 2π
    para_out->data[idx++] = inverse_param;       // 15: 1 / Para[6]
    para_out->data[idx++] = para_7;              // 16: Para[7]
    
    para_out->size = idx;
    
    // 注意：dt参数在原始VI中定义了但未在计算中使用
    
    return 0;
}


// ===== 辅助函数 =====

/**
 * @brief 创建一维数组
 */
Array1D create_array1d(int size) {
    Array1D arr;
    arr.data = (double*)malloc(size * sizeof(double));
    arr.size = size;
    return arr;
}

/**
 * @brief 创建二维数组
 */
Array2D create_array2d(int rows, int cols) {
    Array2D arr;
    arr.rows = rows;
    arr.cols = cols;
    arr.data = (double**)malloc(rows * sizeof(double*));
    for (int i = 0; i < rows; i++) {
        arr.data[i] = (double*)malloc(cols * sizeof(double));
    }
    return arr;
}

/**
 * @brief 释放一维数组
 */
void free_array1d(Array1D* arr) {
    if (arr->data != NULL) {
        free(arr->data);
        arr->data = NULL;
    }
    arr->size = 0;
}

/**
 * @brief 释放二维数组
 */
void free_array2d(Array2D* arr) {
    if (arr->data != NULL) {
        for (int i = 0; i < arr->rows; i++) {
            if (arr->data[i] != NULL) {
                free(arr->data[i]);
            }
        }
        free(arr->data);
        arr->data = NULL;
    }
    arr->rows = 0;
    arr->cols = 0;
}

/**
 * @brief 打印一维数组
 */
void print_array1d(Array1D* arr, const char* name) {
    printf("%s[%d] = [", name, arr->size);
    for (int i = 0; i < arr->size && i < 10; i++) {
        printf("%.6f", arr->data[i]);
        if (i < arr->size - 1) printf(", ");
    }
    if (arr->size > 10) printf(", ...");
    printf("]\n");
}

/**
 * @brief 打印二维数组
 */
void print_array2d(Array2D* arr, const char* name) {
    printf("%s[%d x %d] = \n", name, arr->rows, arr->cols);
    for (int i = 0; i < arr->rows && i < 3; i++) {
        printf("  [");
        for (int j = 0; j < arr->cols && j < 5; j++) {
            printf("%.6f", arr->data[i][j]);
            if (j < arr->cols - 1) printf(", ");
        }
        printf("]\n");
    }
}

// ===== 测试示例 =====

int main() {
    printf("========================================\n");
    printf("AC Machine Para To DFIG Para Conversion\n");
    printf("Version: Modified (Clear Index)\n");
    printf("========================================\n\n");
    
    // 创建输入参数（至少9个元素）
    Array1D para = create_array1d(10);
    printf("Creating Para array with test data...\n");
    for (int i = 0; i < para.size; i++) {
        para.data[i] = (i + 1) * 1.0;  // [1.0, 2.0, 3.0, ..., 10.0]
    }
    
    // 创建逆矩阵（至少2x2）
    Array2D inverse_matrix = create_array2d(2, 2);
    printf("Creating Inverse Matrix with test data...\n");
    inverse_matrix.data[0][0] = 0.5;     // cos(60°)
    inverse_matrix.data[0][1] = 0.866;   // sin(60°)
    inverse_matrix.data[1][0] = -0.866;  // -sin(60°)
    inverse_matrix.data[1][1] = 0.5;     // cos(60°)
    
    // 时间步长
    double dt = 0.0001;
    
    // 创建输出参数
    Array1D para_out;
    para_out.data = NULL;
    para_out.size = 0;
    
    // 打印输入
    printf("\n--- Input Parameters ---\n");
    print_array1d(&para, "Para");
    print_array2d(&inverse_matrix, "Inverse Matrix");
    printf("dt = %.6f\n", dt);
    
    // 执行转换
    printf("\n--- Executing Conversion ---\n");
    int result = AC_Machine_Para_To_DFIG_Para(&para, &inverse_matrix, dt, &para_out);
    
    if (result == 0) {
        printf("\n--- Output Parameters ---\n");
        print_array1d(&para_out, "Para_out");
        
        // 打印关键参数
        printf("\n--- Key Calculated Values ---\n");
        printf("Para[0] = %.6f\n", para.data[0]);
        printf("Para[6] = %.6f\n", para.data[6]);
        printf("Para[7] = %.6f\n", para.data[7]);
        printf("Para[8] = %.6f\n", para.data[8]);
        printf("1/Para[6] = %.6f\n", 1.0 / para.data[6]);
        printf("Para[0] * 2π = %.6f\n", para.data[0] * TWO_PI);
        printf("Para[8] * 2π = %.6f\n", para.data[8] * TWO_PI);
        printf("Para[8] * 1.5 = %.6f\n", para.data[8] * 1.5);
        
        printf("\n? Conversion successful!\n");
    } else {
        printf("\n? Conversion failed with error code: %d\n", result);
    }
    
    // 释放内存
    free_array1d(&para);
    free_array2d(&inverse_matrix);
    free_array1d(&para_out);
    
    printf("\n========================================\n");
    return 0;
}
