"""Portable implementations of selected saved NI analysis calls."""

import cmath
import math
from contextlib import contextmanager
from contextvars import ContextVar


_EMPTY = -20003
_LENGTH_MISMATCH = -20002
_MATRIX_DIMENSIONS = -20039
_gauss_provider = ContextVar("labview_gauss_provider", default=None)
# LabVIEW 2020 AllCosWinH selectors. Coefficients recovered from native
# unscaled windows over a full period and checked at other input lengths.
_COSINE_WINDOWS = {
    0: (1.0,),
    1: (0.5, 0.5),
    2: (0.54, 0.46),
    3: (0.42323, 0.49755, 0.07922),
    4: (0.4265907136715, 0.4965606190886, 0.0768486672399),
    5: (0.42, 0.5, 0.08),
    6: (0.215578948, 0.41663158, 0.277263158, 0.083578947, 0.006947368),
    7: (0.35875, 0.48829, 0.14128, 0.01168),
    8: (0.2710514006934, 0.4332979392345, 0.2181229995431, 0.065925446388,
        0.0108117420984, 0.0007765848252, 0.0000138872174),
    9: (0.323215218, 0.471492057, 0.17553428, 0.028497078, 0.001261367),
    11: (0.3635819, 0.4891775, 0.1365995, 0.0106411),
}
_ROSSER = (
    (611, 196, -192, 407, -8, -52, -49, 29),
    (196, 899, 113, -192, -71, -43, -8, -44),
    (-192, 113, 899, 196, 61, 49, 8, 52),
    (407, -192, 196, 611, 8, 44, 59, -23),
    (-8, -71, 61, 8, 411, -599, 208, 208),
    (-52, -43, 49, 44, -599, 411, 208, 208),
    (-49, -8, 8, 59, 208, 208, 99, -911),
    (29, -44, 52, -23, 208, 208, -911, 99),
)


def _shape(matrix):
    if not matrix or not matrix[0]:
        return 0, 0
    columns = len(matrix[0])
    if any(len(row) != columns for row in matrix):
        raise ValueError("A LabVIEW matrix must be rectangular")
    return len(matrix), columns


def _dot(x, y):
    return sum(a * b for a, b in zip(x, y))


def matrix_multiply(a, b):
    a_rows, a_cols = _shape(a)
    b_rows, b_cols = _shape(b)
    if not a_rows or not b_cols or a_cols != b_rows:
        return [], _MATRIX_DIMENSIONS
    columns = list(zip(*b))
    return [[_dot(row, column) for column in columns] for row in a], 0


def matrix_vector(a, vector):
    rows, columns = _shape(a)
    if not rows or columns != len(vector or []):
        return [], _MATRIX_DIMENSIONS
    return [_dot(row, vector) for row in a], 0


def dot_product(x, y):
    x, y = x or [], y or []
    if len(x) != len(y):
        return math.nan, _LENGTH_MISMATCH
    return (_dot(x, y), 0) if x else (math.nan, _EMPTY)


def transpose(matrix):
    rows, _ = _shape(matrix)
    return ([list(column) for column in zip(*matrix)], 0) if rows else ([], _EMPTY)


def mean(values):
    return (sum(values) / len(values), 0) if values else (math.nan, _EMPTY)


def sine_pattern(samples, amplitude, phase_degrees, cycles):
    if samples <= 0:
        return [], _EMPTY
    step = 2 * math.pi * cycles / samples
    phase = math.radians(phase_degrees)
    return [amplitude * math.sin(phase + step * i) for i in range(samples)], 0


def ramp_pattern(samples, start, end, exclude_end, mode):
    steps = samples if exclude_end else samples - 1
    if steps <= 0:
        return [], -20005 if exclude_end else -20006
    if mode == 0:
        step = (end - start) / steps
        values = [start + index * step for index in range(samples)]
    elif mode == 1:
        if start <= 0 or end <= 0:
            return [], -20140
        log_start = math.log10(start)
        log_step = (math.log10(end) - log_start) / steps
        values = [start] + [10.0 ** (log_start + index * log_step) for index in range(1, samples)]
    else:
        return [], -20061
    if not exclude_end:
        values[-1] = end
    return values, 0


def convolution(x, y, algorithm):
    if not x or not y:
        return [], _EMPTY
    if algorithm not in (0, 1):
        raise NotImplementedError("Unknown saved NI convolution algorithm: {}".format(algorithm))
    result = [0.0] * (len(x) + len(y) - 1)
    for i, a in enumerate(x):
        for j, b in enumerate(y):
            result[i + j] += a * b
    return result, 0


def _matrix(rows, cols, element):
    return [[float(element(i, j)) for j in range(cols)] for i in range(rows)]


def multiply_polynomials(p, q):
    return convolution(p, q, 0)


def _radix_two_fft(values):
    size = len(values)
    result = list(values)
    reversed_index = 0
    for index in range(1, size):
        bit = size >> 1
        while reversed_index & bit:
            reversed_index ^= bit
            bit >>= 1
        reversed_index ^= bit
        if index < reversed_index:
            result[index], result[reversed_index] = result[reversed_index], result[index]
    width = 2
    while width <= size:
        half = width // 2
        roots = [cmath.exp(-2j * math.pi * offset / width) for offset in range(half)]
        for start in range(0, size, width):
            for offset, root in enumerate(roots):
                low = start + offset
                high = low + half
                right = root * result[high]
                result[low], result[high] = result[low] + right, result[low] - right
        width *= 2
    return result


def _fft(values):
    size = len(values)
    if (size & (size - 1)) == 0:
        return _radix_two_fft(values)
    # Bluestein converts arbitrary-length DFTs to a power-of-two convolution.
    padded = 1 << (2 * size - 2).bit_length()
    chirp = [cmath.exp(-1j * math.pi * (i * i % (2 * size)) / size) for i in range(size)]
    left = [value * factor for value, factor in zip(values, chirp)] + [0j] * (padded - size)
    right = [factor.conjugate() for factor in chirp]
    right += [0j] * (padded - 2 * size + 1) + right[:0:-1]
    product = [(a * b).conjugate() for a, b in zip(_radix_two_fft(left), _radix_two_fft(right))]
    return [value.conjugate() * factor / padded for value, factor in zip(_radix_two_fft(product), chirp)]


def real_fft(samples, fft_size, shift):
    if not samples:
        return [], _EMPTY
    size = fft_size if fft_size > 0 else len(samples)
    values = [complex(x) for x in samples[:size]]
    values.extend([0j] * (size - len(values)))
    spectrum = _fft(values)
    spectrum[0] = complex(spectrum[0].real, 0.0)
    if size % 2 == 0:
        spectrum[size // 2] = complex(spectrum[size // 2].real, 0.0)
    for index in range(1, (size + 1) // 2):
        spectrum[-index] = spectrum[index].conjugate()
    if shift:
        first = (size + 1) // 2
        spectrum = spectrum[first:] + spectrum[:first]
    return spectrum, 0


def general_cosine_window(samples, coefficients):
    if not samples or not coefficients:
        return [], _EMPTY
    size = len(samples)
    if size == 1:
        return list(samples), 0
    signed = [(-1) ** k * coefficient for k, coefficient in enumerate(coefficients)]
    return [sample * sum(coefficient * math.cos(2 * math.pi * k * n / size)
                         for k, coefficient in enumerate(signed))
            for n, sample in enumerate(samples)], 0


def all_cosine_window(samples, window, scale):
    coefficients = _COSINE_WINDOWS.get(window)
    if coefficients is None:
        return [], -20061
    values, status = general_cosine_window(samples, coefficients)
    if scale and len(values) > 1:
        values = [value / coefficients[0] for value in values]
    return values, status


def _seed_step(previous, multiplier, modulus):
    # The saved NI kernel multiplies in signed I32 before taking the remainder.
    product = ((previous * multiplier + (1 << 31)) & 0xffffffff) - (1 << 31)
    return product % modulus if product >= 0 else -((-product) % modulus)


def uniform_white_noise(samples, amplitude, seed, seeds):
    """Advance the Wichmann–Hill state used by the saved NI white kernel."""
    if samples <= 0:
        return [], _EMPTY, seeds
    x, y, z = seeds
    if seed > 0:
        x = seed
        y = (8191 * x) & 16383
        z = (8191 * y) & 16383
    values = []
    for _ in range(samples):
        x = _seed_step(x, 171, 30269)
        y = _seed_step(y, 172, 30307)
        z = _seed_step(z, 170, 30323)
        combined = x * (1.0 / 30269) + y * (1.0 / 30307) + z * (1.0 / 30323)
        values.append((combined - math.floor(combined) - 0.5) * (2.0 * amplitude))
    return values, 0, (x, y, z)


@contextmanager
def use_gauss_provider(provider):
    """Provide the saved NI Gauss kernel, including both in/out state clusters."""
    token = _gauss_provider.set(provider)
    try:
        yield
    finally:
        _gauss_provider.reset(token)


def gauss(samples, deviation, seed, seeds, buffer):
    provider = _gauss_provider.get()
    if provider is None:
        raise RuntimeError("Provide the NI Gauss kernel using use_gauss_provider(...)")
    return provider(samples, deviation, seed, seeds, buffer)


def iir_filter(samples, reverse, forward, input_state, output_state, continue_filtering):
    """Filter one block and return the newest-first input and output histories."""
    input_state = input_state or []
    output_state = output_state or []
    if not samples:
        return [], input_state, output_state, _EMPTY
    if not forward:
        return [], input_state, output_state, -20008

    reverse = reverse or [1.0]
    input_order = len(forward) - 1
    output_order = len(reverse) - 1
    if not continue_filtering:
        input_state, output_state = [], []
    inputs = (list(input_state) + [0.0] * input_order)[:input_order]
    outputs = (list(output_state) + [0.0] * output_order)[:output_order]
    filtered = []
    for sample in samples:
        numerator = forward[0] * sample
        numerator += _dot(forward[1:], inputs)
        numerator -= _dot(reverse[1:], outputs)
        value = _divide_coefficient(numerator, reverse[0])
        filtered.append(value)
        if input_order:
            inputs = [sample] + inputs[:-1]
        if output_order:
            outputs = [value] + outputs[:-1]
    return filtered, inputs, outputs, 0


def fir_filter(samples, coefficients, state, continue_filtering):
    filtered, inputs, _, status = iir_filter(samples, (), coefficients or [1.0], state, (), continue_filtering)
    return filtered, inputs, status


def _inverse_hilbert(n, i, j):
    return ((-1) ** (i + j) * (i + j + 1) * math.comb(n + i, n - j - 1)
            * math.comb(n + j, n - i - 1) * math.comb(i + j, i) ** 2)


def _hadamard(n):
    if n < 2:
        return [], -20128
    base = n
    while base % 2 == 0 and base not in (1, 12, 20):
        base //= 2
    if base == 1:
        matrix = [[1.0]]
    elif base in (12, 20):
        modulus = base - 1
        residues = {i * i % modulus for i in range(1, modulus)}

        def entry(i, j):
            if j == 0 or i == j:
                return 1
            return -1 if i == 0 or (j - i) % modulus in residues else 1

        matrix = _matrix(base, base, entry)
    else:
        return [], -20128
    while len(matrix) < n:
        matrix = [row + row for row in matrix] + [row + [-v for v in row] for row in matrix]
    return matrix, 0


def _divide_coefficient(numerator, denominator):
    if denominator:
        return numerator / denominator
    if not numerator:
        return math.nan
    sign = math.copysign(1.0, numerator) * math.copysign(1.0, denominator)
    return math.copysign(math.inf, sign)


def special_matrix(mode, n, x, y):
    x, y = x or [], y or []
    if mode in (0, 6, 7, 8, 9, 11) and n <= 0:
        return [], _EMPTY
    if mode in (1, 2, 3, 5) and (not x or mode == 2 and not y):
        return [], _EMPTY
    if mode == 0:
        return _matrix(n, n, lambda i, j: i == j), 0
    if mode == 1 and x:
        return _matrix(len(x), len(x), lambda i, j: x[i] if i == j else 0), 0
    if mode == 2 and x and y:
        return _matrix(len(x), len(y), lambda i, j: x[i - j] if i >= j else y[j - i]), 0
    if mode == 3 and x:
        return _matrix(len(x), len(x), lambda i, j: x[i] ** (len(x) - j - 1)), 0
    if mode == 4:
        if len(x) < 2:
            return [], -20006
        size = len(x) - 1
        return _matrix(size, size, lambda i, j: _divide_coefficient(-x[j + 1], x[0]) if i == 0 else i - j == 1), 0
    if mode == 5:
        diagonals = [*x, *y[1:]] if y else [*x, *([0.0] * (len(x) - 1))]
        return _matrix(len(x), len(y) if y else len(x), lambda i, j: diagonals[i + j]), 0
    if mode == 6:
        return _hadamard(n)
    if mode == 7:
        return _matrix(n, n, lambda i, j: abs(i - (n - 1) / 2) if i == j else abs(i - j) == 1), 0
    if mode == 8:
        return _matrix(n, n, lambda i, j: 1 / (i + j + 1)), 0
    if mode == 9:
        return _matrix(n, n, lambda i, j: _inverse_hilbert(n, i, j)), 0
    if mode == 10:
        return [list(map(float, row)) for row in _ROSSER], 0
    if mode == 11:
        return _matrix(n, n, lambda i, j: math.comb(i + j, i)), 0
    return [], -20061


def complex_dot_product(left, right):
    """DotprodCx multiplies its operands; the calling VI conjugates Y upstream."""
    if len(left) == len(right) and left:
        return sum((x * y for x, y in zip(left, right)), 0j), 0
    return complex(math.nan, math.nan), _LENGTH_MISMATCH if len(left) != len(right) else _EMPTY
