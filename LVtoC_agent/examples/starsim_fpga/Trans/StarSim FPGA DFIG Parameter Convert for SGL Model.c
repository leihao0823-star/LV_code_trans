#include <stdio.h>
#include <stdlib.h>
#include <math.h>

// 定义常量
#define PI 3.14159265358979323846
#define TWO_PI 6.28318530717958647692

// ===== 数据结构定义 =====

// DFIG基本参数结构体
typedef struct {
    double Sn;              // 额定功率
    double Vstator_rms;     // 定子电压
    double Norm_Freq;       // 额定频率
    double Rs;              // 定子电阻 (Ω)
    double Lls;             // 定子漏感
    double Rr;              // 转子电阻 (Ω)
    double Llr;             // 转子漏感
    double Lm;              // 励磁电感
    int pole_pairs;         // 极对数
    double Vrotor_rms;      // 转子电压
} DFIG_Para_t;

// DFIG转换后参数结构体
typedef struct {
    double freq_dt_2;       // Freq (Hz) * dt * 2
    double Wsyn;            // Wsyn (rad/s)
    double Rs;              // 定子电阻 (Ω)
    double Lls;             // 定子漏感
    double Rr;              // 转子电阻 (Ω)
    double Llr;             // 转子漏感
    double Lm;              // 励磁电感
    double Lr;              // 转子总电感
    double dt_2Lr;          // dt / (2 * Lr)
    int p;                  // 极对数
    double p_1_5;           // 1.5 * p
    double f_to_I_ss;       // f to I (ss) - 磁链到电流转换系数
    double f_to_I_sr;       // f to I (sr)
    double f_to_I_rr;       // f to I (rr)
    double p_2pi;           // 2π * p
    double Lm_Wref;         // Lm * Wref
    double Vs_Vr;           // Vs / Vr
} DFIG_Converted_Para_t;

// 2x2矩阵结构体
typedef struct {
    double data[2][2];
} Matrix2x2;

// ===== 矩阵运算函数 =====

/**
 * @brief 计算2x2矩阵的逆矩阵
 * @param mat 输入矩阵
 * @param inv_mat 输出逆矩阵
 * @return 0表示成功，-1表示矩阵奇异
 */
int matrix_inverse_2x2(Matrix2x2* mat, Matrix2x2* inv_mat) {
    // 计算行列式
    double det = mat->data[0][0] * mat->data[1][1] - mat->data[0][1] * mat->data[1][0];
    
    // 检查行列式是否为0
    if (fabs(det) < 1e-15) {
        printf("Error: Matrix is singular, cannot invert\n");
        return -1;
    }
    
    // 计算逆矩阵
    inv_mat->data[0][0] = mat->data[1][1] / det;
    inv_mat->data[0][1] = -mat->data[0][1] / det;
    inv_mat->data[1][0] = -mat->data[1][0] / det;
    inv_mat->data[1][1] = mat->data[0][0] / det;
    
    return 0;
}

/**
 * @brief 打印2x2矩阵
 */
void print_matrix_2x2(Matrix2x2* mat, const char* name) {
    printf("%s = \n", name);
    printf("  [%.6f, %.6f]\n", mat->data[0][0], mat->data[0][1]);
    printf("  [%.6f, %.6f]\n", mat->data[1][0], mat->data[1][1]);
}

// ===== 主要转换函数 =====

/**
 * @brief DFIG参数转换（用于SGL模型）
 * @param dfig_para 输入的DFIG基本参数
 * @param dt 时间步长
 * @param converted_para 输出的转换后参数
 * @return 0表示成功，-1表示失败
 */
int DFIG_Parameter_Convert_for_SGL(DFIG_Para_t* dfig_para, double dt, 
                                    DFIG_Converted_Para_t* converted_para) {
    // 参数有效性检查
    if (dfig_para == NULL || converted_para == NULL) {
        printf("Error: NULL pointer input\n");
        return -1;
    }
    
    if (dt <= 0) {
        printf("Error: dt must be positive, current value: %.10f\n", dt);
        return -1;
    }
    
    // ===== 从DFIG_Para提取参数 =====
    double Sn = dfig_para->Sn;
    double Vstator = dfig_para->Vstator_rms;
    double freq = dfig_para->Norm_Freq;
    double Rs = dfig_para->Rs;
    double Lls = dfig_para->Lls;
    double Rr = dfig_para->Rr;
    double Llr = dfig_para->Llr;
    double Lm = dfig_para->Lm;
    int p = dfig_para->pole_pairs;
    double Vrotor = dfig_para->Vrotor_rms;
    
    // ===== 计算中间参数 =====
    double half_dt = 0.5 * dt;                  // 0.5 * dt
    double Vs_Vr = Sn / Vrotor;                 // Sn / Vrotor
    double Lm_2pi = Lm * TWO_PI;                // Lm * 2π
    double dt_freq = dt * freq;                 // dt * Freq
    double Lm_1_5 = Lm * 1.5;                   // Lm * 1.5
    double Lr = Llr + Lm;                       // Lr = Llr + Lm
    double Wsyn = freq * TWO_PI;                // Wsyn = Freq * 2π (rad/s)
    double Rs_plus_Lm = Rs + Lm;                // Rs + Lm
    double Lm_Wref = Wsyn * Lm;                 // Lm * Wref
    double freq_dt_2 = dt_freq * 2.0;           // Freq * dt * 2
    double inv_Lr = 1.0 / Lr;                   // 1 / Lr
    double dt_2Lr = inv_Lr * half_dt;           // dt / (2 * Lr)
    double p_1_5 = (double)p * 1.5;             // 1.5 * p
    double p_2pi = (double)p * TWO_PI;          // 2π * p
    
    // ===== 构建矩阵并求逆 =====
    // 矩阵结构：
    // [Rs + Lm,    Lm    ]
    // [   Lm,    Llr + Lm]
    
    Matrix2x2 matrix_in;
    matrix_in.data[0][0] = Rs_plus_Lm;  // Rs + Lm
    matrix_in.data[0][1] = Lm;          // Lm
    matrix_in.data[1][0] = Lm;          // Lm
    matrix_in.data[1][1] = Lr;          // Llr + Lm
    
    // 求逆矩阵
    Matrix2x2 inverse_matrix;
    int error = matrix_inverse_2x2(&matrix_in, &inverse_matrix);
    
    if (error != 0) {
        printf("Error: Matrix inversion failed\n");
        return -1;
    }
    
    // 从逆矩阵提取参数
    double f_to_I_ss = inverse_matrix.data[0][0];   // Inverse[0][0]
    double f_to_I_sr = inverse_matrix.data[0][1];   // Inverse[0][1]
    double f_to_I_rr = inverse_matrix.data[1][1];   // Inverse[1][1]
    
    // ===== 填充输出参数 =====
    converted_para->freq_dt_2 = freq_dt_2;
    converted_para->Wsyn = Wsyn;
    converted_para->Rs = Rs;
    converted_para->Lls = Lls;
    converted_para->Rr = Rr;
    converted_para->Llr = Llr;
    converted_para->Lm = Lm;
    converted_para->Lr = Lr;
    converted_para->dt_2Lr = dt_2Lr;
    converted_para->p = p;
    converted_para->p_1_5 = p_1_5;
    converted_para->f_to_I_ss = f_to_I_ss;
    converted_para->f_to_I_sr = f_to_I_sr;
    converted_para->f_to_I_rr = f_to_I_rr;
    converted_para->p_2pi = p_2pi;
    converted_para->Lm_Wref = Lm_Wref;
    converted_para->Vs_Vr = Vs_Vr;
    
    return 0;
}

// ===== 辅助函数 =====

/**
 * @brief 打印DFIG参数
 */
void print_DFIG_Para(DFIG_Para_t* para) {
    printf("DFIG Parameters:\n");
    printf("  Sn (W)             : %.2f\n", para->Sn);
    printf("  Vstator rms (V)    : %.2f\n", para->Vstator_rms);
    printf("  Norm Freq (Hz)     : %.2f\n", para->Norm_Freq);
    printf("  Rs (Ω)             : %.6f\n", para->Rs);
    printf("  Lls (H)            : %.6f\n", para->Lls);
    printf("  Rr (Ω)             : %.6f\n", para->Rr);
    printf("  Llr (H)            : %.6f\n", para->Llr);
    printf("  Lm (H)             : %.6f\n", para->Lm);
    printf("  pole pairs         : %d\n", para->pole_pairs);
    printf("  Vrotor rms (V)     : %.2f\n", para->Vrotor_rms);
}

/**
 * @brief 打印转换后的DFIG参数
 */
void print_DFIG_Converted_Para(DFIG_Converted_Para_t* para) {
    printf("\nDFIG Converted Parameters:\n");
    printf("  Freq (Hz)*dt*2     : %.10f\n", para->freq_dt_2);
    printf("  Wsyn (rad/s)       : %.6f\n", para->Wsyn);
    printf("  Rs (Ω)             : %.6f\n", para->Rs);
    printf("  Lls (H)            : %.6f\n", para->Lls);
    printf("  Rr (Ω)             : %.6f\n", para->Rr);
    printf("  Llr (H)            : %.6f\n", para->Llr);
    printf("  Lm (H)             : %.6f\n", para->Lm);
    printf("  Lr (H)             : %.6f\n", para->Lr);
    printf("  dt/(2*Lr)          : %.10f\n", para->dt_2Lr);
    printf("  p (pole pairs)     : %d\n", para->p);
    printf("  1.5p               : %.6f\n", para->p_1_5);
    printf("  f to I (ss)        : %.10f\n", para->f_to_I_ss);
    printf("  f to I (sr)        : %.10f\n", para->f_to_I_sr);
    printf("  f to I (rr)        : %.10f\n", para->f_to_I_rr);
    printf("  2π*p               : %.6f\n", para->p_2pi);
    printf("  Lm*Wref            : %.6f\n", para->Lm_Wref);
    printf("  Vs/Vr              : %.6f\n", para->Vs_Vr);
}

// ===== 测试示例 =====

int main() {
    printf("========================================\n");
    printf("DFIG Parameter Convert for SGL Model\n");
    printf("========================================\n\n");
    
    // 创建输入参数（使用VI中的默认值）
    DFIG_Para_t dfig_para = {
        .Sn = 1500000.0,           // 1.5 MW
        .Vstator_rms = 690.0,      // 690 V
        .Norm_Freq = 50.0,         // 50 Hz
        .Rs = 0.00635,             // 定子电阻
        .Lls = 0.1285,             // 定子漏感
        .Rr = 0.00453,             // 转子电阻
        .Llr = 0.1173,             // 转子漏感
        .Lm = 2.18,                // 励磁电感
        .pole_pairs = 3,           // 极对数
        .Vrotor_rms = 1900.0       // 转子电压 1900 V
    };
    
    double dt = 0.000003;  // 3微秒
    
    // 打印输入参数
    printf("--- Input Parameters ---\n");
    print_DFIG_Para(&dfig_para);
    printf("  dt (s)             : %.6f\n\n", dt);
    
    // 创建输出参数
    DFIG_Converted_Para_t converted_para;
    
    // 执行转换
    printf("--- Executing Conversion ---\n\n");
    int result = DFIG_Parameter_Convert_for_SGL(&dfig_para, dt, &converted_para);
    
    if (result == 0) {
        // 打印输出参数
        print_DFIG_Converted_Para(&converted_para);
        
        // 打印中间计算矩阵
        printf("\n--- Matrix Calculation ---\n");
        Matrix2x2 mat, inv_mat;
        mat.data[0][0] = dfig_para.Rs + dfig_para.Lm;
        mat.data[0][1] = dfig_para.Lm;
        mat.data[1][0] = dfig_para.Lm;
        mat.data[1][1] = dfig_para.Llr + dfig_para.Lm;
        
        printf("\nOriginal Matrix:\n");
        print_matrix_2x2(&mat, "Matrix");
        
        matrix_inverse_2x2(&mat, &inv_mat);
        printf("\nInverse Matrix:\n");
        print_matrix_2x2(&inv_mat, "Inverse");
        
        printf("\n? Conversion successful!\n");
    } else {
        printf("\n? Conversion failed with error code: %d\n", result);
    }
    
    printf("\n========================================\n");
    return 0;
}