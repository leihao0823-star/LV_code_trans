#ifndef LV_SAVED_GRAPH_ARRAYS_V1
#define LV_SAVED_GRAPH_ARRAYS_V1

static inline size_t sg_matrix_width(sg_ctx *c, sg_value *matrix) {
    size_t width = 0;
    if (!matrix || matrix->kind != SG_ARRAY) {
        sg_fail(c, SG_TYPE, "expected a matrix");
        return 0;
    }
    for (size_t i = 0; i < matrix->length && sg_tick(c); i++) {
        sg_value *row = matrix->items[i];
        if (!row || row->kind != SG_ARRAY || (i && row->length != width)) {
            sg_fail(c, SG_TYPE, "expected rectangular matrix rows");
            return 0;
        }
        width = row->length;
    }
    return width;
}

static inline sg_value *sg_decimate_lane(sg_ctx *c, sg_value *array, int64_t lane, int64_t count) {
    if (!array || array->kind != SG_ARRAY || count <= 0 || lane < 0 || lane >= count)
        return sg_fail(c, SG_TYPE, "invalid Decimate 1D Array lane");
    size_t length = (size_t)(array->length / (uint64_t)count);
    sg_value *result = sg_seq(c, SG_ARRAY, length, NULL, NULL);
    if (!result || c->status) return NULL;
    for (size_t i = 0; i < length && sg_tick(c); i++)
        result->items[i] = array->items[i * (size_t)count + (size_t)lane];
    return result;
}

static inline sg_value *sg_interleave_arrays(sg_ctx *c, sg_value *lanes) {
    if (!lanes || lanes->kind != SG_ARRAY || !lanes->length)
        return sg_fail(c, SG_TYPE, "expected Interleave 1D Array inputs");
    size_t rows = SIZE_MAX;
    for (size_t lane = 0; lane < lanes->length && sg_tick(c); lane++) {
        sg_value *array = lanes->items[lane];
        if (!array || array->kind != SG_ARRAY) return sg_fail(c, SG_TYPE, "expected Interleave 1D Array lane");
        if (array->length < rows) rows = array->length;
    }
    if (c->status) return NULL;
    if (rows > SIZE_MAX / lanes->length) return sg_fail(c, SG_BUDGET, "interleaved array length");
    sg_value *result = sg_seq(c, SG_ARRAY, rows * lanes->length, NULL, NULL);
    if (!result || c->status) return NULL;
    for (size_t index = 0; index < result->length && sg_tick(c); index++)
        result->items[index] = lanes->items[index % lanes->length]->items[index / lanes->length];
    return result;
}

static inline sg_value *sg_transpose_matrix(sg_ctx *c, sg_value *matrix) {
    size_t columns = sg_matrix_width(c, matrix);
    sg_value *result = sg_seq(c, SG_ARRAY, columns, NULL, NULL);
    if (c->status) return NULL;
    for (size_t j = 0; j < columns && sg_tick(c); j++) {
        sg_value *row = sg_seq(c, SG_ARRAY, matrix->length, NULL, NULL);
        if (c->status) return NULL;
        result->items[j] = row;
        for (size_t i = 0; i < matrix->length && sg_tick(c); i++)
            row->items[i] = matrix->items[i]->items[j];
    }
    return result;
}

static inline sg_value *sg_insert_columns(sg_ctx *c, sg_value *matrix, int64_t index, sg_value *parts, sg_value *zero) {
    size_t width = sg_matrix_width(c, matrix);
    if (c->status) return NULL;
    if (!sg_sequence(parts)) return sg_fail(c, SG_TYPE, "column insertion parts");
    if (index < 0 || (uint64_t)index > width) return sg_copy(c, matrix);
    size_t at = (size_t)index;
    for (size_t p = 0; p < parts->length && sg_tick(c); p++) {
        sg_value *part = parts->items[p], *block = sg_at(c, part, 0);
        int64_t rank = sg_i(sg_at(c, part, 1));
        if (!block || block->kind != SG_ARRAY || (rank != 1 && rank != 2))
            return sg_fail(c, SG_TYPE, "column insertion rank");
        size_t added = rank == 1 ? 1 : sg_matrix_width(c, block);
        if (c->status || added > SIZE_MAX - width) return sg_fail(c, SG_BUDGET, "column insertion width");
        size_t height = matrix->length ? matrix->length : (added ? block->length : 0);
        sg_value *result = sg_seq(c, SG_ARRAY, height, NULL, NULL);
        if (c->status) return NULL;
        for (size_t i = 0; i < height && sg_tick(c); i++) {
            sg_value *original = i < matrix->length ? matrix->items[i] : NULL;
            sg_value *row = sg_seq(c, SG_ARRAY, width + added, NULL, NULL);
            if (c->status) return NULL;
            result->items[i] = row;
            for (size_t j = 0; j < row->length && sg_tick(c); j++) {
                if (j >= at && j - at < added) {
                    row->items[j] = i >= block->length ? zero :
                        rank == 1 ? block->items[i] : block->items[i]->items[j - at];
                } else {
                    row->items[j] = original ? original->items[j < at ? j : j - added] : zero;
                }
            }
        }
        matrix = result;
        width += added;
        at += added;
    }
    return matrix;
}

static inline sg_value *sg_subset_axes(sg_ctx *c, sg_value *array, sg_value *spans, size_t depth) {
    if (!sg_tick(c)) return NULL;
    if (!array || array->kind != SG_ARRAY || !sg_sequence(spans) || depth >= spans->length)
        return sg_fail(c, SG_TYPE, "array subset shape");
    sg_value *span = spans->items[depth], *length = sg_at(c, span, 1);
    int64_t index = sg_i(sg_at(c, span, 0)), n = sg_i(length);
    if (c->status) return NULL;
    size_t start = index < 0 ? 0 : (uint64_t)index > array->length ? array->length : (size_t)index;
    size_t count = array->length - start;
    if (length && n < 0) count = 0;
    else if (length && (uint64_t)n < count) count = (size_t)n;
    sg_value *result = sg_seq(c, SG_ARRAY, count, NULL, NULL);
    if (c->status) return NULL;
    for (size_t i = 0; i < count && sg_tick(c); i++) {
        sg_value *item = array->items[start + i];
        result->items[i] = depth + 1 == spans->length ? item : sg_subset_axes(c, item, spans, depth + 1);
    }
    return result;
}

static inline sg_value *sg_array_sizes(sg_ctx *c, sg_value *array, int64_t rank) {
    if (rank < 1 || !array || array->kind != SG_ARRAY) return sg_fail(c, SG_TYPE, "array size");
    if (rank == 1) return sg_int(c, (int64_t)array->length);
    sg_value *result = sg_seq(c, SG_ARRAY, (size_t)rank, NULL, NULL);
    if (c->status) return NULL;
    for (int64_t i = 0; i < rank && sg_tick(c); i++) {
        if (array && array->kind != SG_ARRAY) return sg_fail(c, SG_TYPE, "array size rank");
        result->items[i] = sg_int(c, array ? (int64_t)array->length : 0);
        array = array && array->length ? array->items[0] : NULL;
    }
    return result;
}

static inline void sg_replace_axes(sg_ctx *c, sg_value *out, sg_value *value, sg_value *offsets,
                                   size_t depth, size_t leading) {
    if (!sg_tick(c)) return;
    if (!out || out->kind != SG_ARRAY) { sg_fail(c, SG_TYPE, "array replacement rank"); return; }
    int64_t index = sg_i(offsets->items[depth]);
    if (index < 0 || (uint64_t)index >= out->length) return;
    size_t at = (size_t)index;
    if (depth < leading) {
        if (depth + 1 == offsets->length) out->items[at] = value;
        else sg_replace_axes(c, out->items[at], value, offsets, depth + 1, leading);
    } else {
        if (!value || value->kind != SG_ARRAY) { sg_fail(c, SG_TYPE, "array replacement block"); return; }
        size_t count = out->length - at;
        if (count > value->length) count = value->length;
        for (size_t i = 0; i < count && sg_tick(c); i++) {
            if (depth + 1 == offsets->length) out->items[at + i] = value->items[i];
            else sg_replace_axes(c, out->items[at + i], value->items[i], offsets, depth + 1, leading);
        }
    }
}
#endif
