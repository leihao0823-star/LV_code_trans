"""Bind saved queue terminal slots to the packaged runtime."""


def _element_identity(typ):
    if typ is None:
        return ()
    if typ.kind == "array":
        return ("array", typ.dimensions, _element_identity(typ.element_type))
    if typ.kind == "cluster":
        return ("cluster", typ.typedef_name, tuple((f.name, _element_identity(f.type)) for f in typ.fields or ()))
    if typ.classname:
        return ("class", typ.classname)
    if typ.ref_type:
        return ("refnum", typ.ref_type, _element_identity(typ.element_type))
    return (typ.underlying_type, typ.typedef_name, typ.measure_flavor) if typ.typedef_name or typ.measure_flavor else typ.underlying_type


def generate_queue(node, ctx, default_expression):
    from .._vendor import ast_compat as ast
    from .._vendor.lvkit.codegen.nodes.queue_ops import QueueOp, _emit_call
    from .._vendor.lvkit.codegen.fragment import CodeFragment

    ports = {t.index: t for t in node.terminals}

    def input_value(index, default):
        selected = ports.get(index)
        value = ctx.resolve(selected.id) if selected else None
        if value is None and selected and ctx.is_wired(selected.id):
            raise ValueError("Unresolved wired queue input at " + selected.id)
        return default if value is None else value

    def call(function, values, outputs):
        statements, bindings = _emit_call(node, ctx, function, values, outputs)
        return CodeFragment(statements=statements, bindings=bindings,
                            imports={"from .queue_runtime import " + function})

    operation = QueueOp(node.prim_id)
    error = input_value(3, "None")
    error_out = (ports.get(11), "error_out")
    if operation == QueueOp.OBTAIN:
        output = ports.get(8)
        data = ports.get(1)
        typ = output.lv_type.element_type if output and output.lv_type else None
        if typ is None and data is not None:
            typ = data.lv_type
        if typ is None:
            raise ValueError("Obtain Queue lacks a saved element type")
        return call("obtain_queue", [input_value(0, "''"), input_value(4, "-1"),
                                     input_value(2, "True"), repr(_element_identity(typ)), error],
                    [(output, "queue"), (ports.get(10), "created"), error_out])

    queue = input_value(0, "None")
    if operation == QueueOp.RELEASE:
        return call("release_queue", [queue, input_value(2, "False"), error],
                    [(ports.get(8), "queue_name"), (ports.get(9), "remaining_elements"), error_out])
    if operation == QueueOp.GET_STATUS:
        status = ctx.make_output_var("queue_status", node.id, terminal_id=node.id)
        expression = "{} = get_queue_status({}, {}, {})".format(status, queue, input_value(1, "False"), error)
        fragment = CodeFragment(statements=ast.parse(expression).body,
                                imports={"from .queue_runtime import get_queue_status"})
        output_names = {4: "max_size", 5: "elements", 6: "name", 7: "n_elements",
                        9: "pending_remove", 10: "pending_insert", 11: "error"}
        fragment.bindings.update({ports[i].id: status + "." + name for i, name in output_names.items() if i in ports})
    elif operation == QueueOp.DEQUEUE:
        payload = ports.get(9)
        typ = payload.lv_type if payload else None
        if typ is not None and typ.underlying_type in ("Refnum", "Picture") and not typ.classname:
            default = "None"
        else:
            default = default_expression(typ) if typ is not None else "None"
        fragment = call("dequeue_element", [queue, input_value(2, "-1"), default, error],
                        [(payload, "element"), (ports.get(10), "timed_out"), error_out])
        if "_front." in default:
            fragment.imports.add("from . import graph_runtime as _front")
    else:
        fragment = call("enqueue_element", [queue, input_value(1, "None"), input_value(2, "-1"),
                                            repr(operation == QueueOp.ENQUEUE_OPPOSITE_END), error],
                        [(ports.get(10), "timed_out"), error_out])
    if 8 in ports:
        fragment.bindings[ports[8].id] = queue
    return fragment
