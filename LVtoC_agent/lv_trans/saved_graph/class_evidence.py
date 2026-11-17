"""Materialize saved class defaults from exact class and private control records."""

from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote
from xml.etree import ElementTree as ET


_ROOT_CLASS = "labview object"
_ROOT_PACKET = bytes(4)


class ClassValueUnavailable(ValueError):
    pass


@dataclass
class _PrivateControl:
    owner: str
    layout: object
    data: object
    links: list
    parent: object


def _default_packet_name(raw):
    from .._vendor.lvkit.parser.vi import read_class_object

    packet = read_class_object(raw)
    if not packet or packet.size != len(raw) or packet.level != 1:
        return None
    start, end = packet.private[0]
    if start != end or any(raw[start - 8:start]):
        return None
    names = []
    cursor, limit = 5, 5 + raw[4]
    if limit > start - 8 or not raw[4] or raw[limit - 1] != 0 or any(raw[limit:start - 8]):
        return None
    while cursor < limit - 1:
        size = raw[cursor]
        cursor += 1
        if not size or cursor + size > limit - 1:
            return None
        names.append(raw[cursor:cursor + size])
        cursor += size
    return tuple(names)


def _inline_private_control(source):
    from .._vendor.lvkit.flattened_typedesc import (
        _NamedBytesIO, _PROPERTY_RE, _find_embedded_rsrc, decode_flattened_ctl_val,
    )
    from .._vendor.lvkit.extractor import _make_read_po
    from .._vendor.pylabview.LVrsrcontainer import VI

    props = _PROPERTY_RE.findall(source.decode("utf-8-sig"))
    if len(props) != 1:
        raise ClassValueUnavailable("private control is not embedded")
    inner = _find_embedded_rsrc(decode_flattened_ctl_val(props[0]))
    if inner is None:
        raise ClassValueUnavailable("embedded private control has no RSRC")
    return VI(_make_read_po(raw_connectors=False), rsrc_fh=_NamedBytesIO(inner, name="private_data.ctl"),
              text_encoding="mac_roman")


def _control_default(control):
    from .._vendor.pylabview.LVheap import OBJ_FIELD_TAGS, SL_CLASS_TAGS
    from .._vendor.pylabview.LVparts import DCO, DSINIT

    panel = control.get_or_raise("FPHb")
    panel.parseData()
    section = panel.sections[panel.active_section_num]
    objects = [node for node in section.objects if node.attribs.get(-2) == SL_CLASS_TAGS.SL__fPDCO]
    if section.parse_failed or len(objects) != 1:
        raise ClassValueUnavailable("private control does not have one saved panel data object")
    heap_values = [node for node in section.objects if node.parent is objects[0]
                   and node.tagEn == OBJ_FIELD_TAGS.OF__DefaultData]
    if heap_values:
        if len(heap_values) != 1 or not isinstance(heap_values[0].content, bytes) or not heap_values[0].content:
            raise ClassValueUnavailable("ambiguous private control default data")
        return heap_values[0].content

    fills = control.get_or_raise("DFDS")
    fills.parseData()
    section = fills.sections[fills.active_section_num]
    initializers = [value for value in section.content if value.td.purpose == "DSInit settings array"]
    if section.parse_failed or len(initializers) != 1 or initializers[0].value[DSINIT.nDCOs].value != 1:
        raise ClassValueUnavailable("private control has no exact data-space initializer")
    tm = control.get_or_raise("TM80")
    table_slot = initializers[0].value[DSINIT.fpdcoTableTMI].value & 0xffffff
    table = fills.getDFForTypeId(tm.getMinTypeId() + table_slot)
    key = next(index for index, field in enumerate(DCO._fields_) if field[0] == "defaultDataTMI")
    if table is None or len(table.value) != 1 or table.value[0].value[key].value < 0:
        raise ClassValueUnavailable("private control has no exact default slot")
    slot = table.value[0].value[key].value & 0xffffff
    entry = tm.getTypeEntry(slot)
    if entry.td is None or entry.td.fullType().name != "Cluster":
        raise ClassValueUnavailable("private data-space default is not a cluster")
    fill = fills.getDFForTypeId(entry.index)
    if fill is None and any(item.index == entry.index for item, _ in fills.getTypeMapWithDefltData()):
        raise ClassValueUnavailable("declared private data-space default is missing")
    return fill.prepareRSRCData() if fill is not None else None


def _read_control(path, source):
    from .._vendor.lvkit.parser.metadata import link_path_refs_from_bytes
    from .._vendor.lvkit.parser.type_mapping import vctp_types_from_root
    from .._vendor.lvkit.structure import _parent_from_item, _parent_from_link_info

    document = ET.fromstring(source)
    if document.tag != "LVClass":
        raise ClassValueUnavailable("not a source class file: " + str(path))
    control = _inline_private_control(source)
    names = control.get_or_raise("LIBN").getContent()
    owner = ":".join(item.decode(control.textEncoding) for item in names)
    if not names or owner.rsplit(":", 1)[-1].casefold() != path.name.casefold():
        raise ClassValueUnavailable("private control has a different owner")
    vctp = control.get_or_raise("VCTP")
    dthp = control.get_or_raise("DTHP")
    descriptor = dthp.getHeapTD(1)
    if descriptor is None or descriptor.fullType().name != "Cluster":
        raise ClassValueUnavailable("private data has no by-value cluster layout")
    xml = ET.Element("RSRC")
    section = ET.SubElement(ET.SubElement(xml, "VCTP"), "Section")
    vctp.exportXMLSectionData(section, vctp.active_section_num, vctp.sections[vctp.active_section_num], "private_data")
    layout = vctp_types_from_root(xml)[descriptor.index]
    if layout.kind != "cluster" or len(layout.fields or ()) != len(descriptor.clients):
        raise ClassValueUnavailable("private control cluster is incomplete")
    item = _parent_from_item(document)
    binary = _parent_from_link_info(document) if item is None else None
    parent = None
    if item is not None:
        name, url = item
        if not url:
            raise ClassValueUnavailable("parent class has no saved path")
        parts = unquote(url).replace("\\", "/").lstrip("/").split("/")
        parent = name + ".lvclass", parts
    elif binary is not None:
        if not binary[2]:
            raise ClassValueUnavailable("parent class has no saved path")
        parent = binary[0] + ".lvclass", binary[2]
    links = []
    for name in ("LIvi", "LIfp", "LIbd"):
        block = control.get(name)
        if block is not None:
            links.extend(link_path_refs_from_bytes(block.getData().getvalue()))
    return _PrivateControl(owner, layout, _control_default(control), links, parent)


class SavedClassValues:
    def __init__(self, vi_path, main_xml, resolve_path, read_source):
        self.vi_path = Path(vi_path)
        self.main_xml = main_xml
        self.resolve_path = resolve_path
        self.read_source = read_source
        self.links = None
        self.controls = {}
        self.failures = {}

    def static_vi_reference(self, qualified_name):
        if not qualified_name:
            return None
        section = ET.parse(self.main_xml).find("./LIvi/Section")
        if section is None:
            raise ValueError("Missing static VI reference link: " + qualified_name)
        paths = set()
        for link in section.findall(".//BSVR"):
            name = ":".join(part.text or "" for part in link.findall("LinkSaveQualName/String"))
            if name == qualified_name:
                paths.add(tuple(part.text or "" for part in link.findall("LinkSavePathRef/String")))
        if len(paths) != 1:
            raise ValueError("Missing or ambiguous static VI reference link: " + qualified_name)
        tokens = paths.pop()
        path = self.resolve_path(self.vi_path, list(tokens))
        if path is None:
            raise ValueError("Unresolved static VI reference link: " + qualified_name)
        self.read_source(path)
        return self.vi_path.name, tokens

    def _vi_links(self):
        from .._vendor.lvkit.parser.metadata import link_path_refs_from_bytes
        from .._vendor.lvkit.parser.models import ParsedDependencyRef

        if self.links is None:
            self.links = []
            root = ET.parse(self.main_xml).getroot()
            for tag in ("LIvi", "LIfp", "LIbd"):
                section = root.find("./" + tag + "/Section")
                if section is None:
                    continue
                name = section.get("File", "")
                if name and Path(name).name == name:
                    self.links.extend(link_path_refs_from_bytes(self.main_xml.with_name(name).read_bytes()))
                for link in section.findall(".//LinkSavePathRef"):
                    parts = [part.text or "" for part in link.findall("String")]
                    if parts:
                        self.links.append(ParsedDependencyRef(parts[-1], parts))
        return self.links

    def default_constant(self, class_type, raw_hex, saved_fields=None):
        from .._vendor.lvkit.text_encoding import decode_labview_text

        if not raw_hex or self.main_xml is None:
            return None
        raw = bytes.fromhex(raw_hex)
        owner = class_type.classname
        if owner.casefold() == _ROOT_CLASS:
            return "{}" if raw == _ROOT_PACKET and not saved_fields else None
        names = _default_packet_name(raw)
        if not names or ":".join(decode_labview_text(name) for name in names).casefold() != owner.casefold():
            return None
        try:
            value = self._value(owner, self.vi_path, self._vi_links())
            if saved_fields is not None:
                from .._vendor.lvkit.codegen.ast_utils import to_var_name

                private, = (control for control in self.controls.values() if control.owner.casefold() == owner.casefold())
                def field_slots(fields):
                    return [(to_var_name(field.name), field.type.underlying_type,
                             field_slots(field.type.fields or [])) for field in fields]

                if field_slots(saved_fields) != field_slots(private.layout.fields or []):
                    raise ClassValueUnavailable("private control and VI field layouts differ")
            return value
        except (ValueError, SyntaxError, ET.ParseError, OSError, KeyError, IndexError) as exc:
            self.failures[owner] = str(exc)
            return None

    def _value(self, owner, caller, links, trail=()):
        if owner.casefold() == _ROOT_CLASS:
            return "{}"
        leaf = owner.rsplit(":", 1)[-1].casefold()
        paths = {self.resolve_path(caller, link.path_tokens) for link in links if link.name.casefold() == leaf}
        paths.discard(None)
        if not paths and caller != self.vi_path:
            return self._value(owner, self.vi_path, self._vi_links(), trail)
        if len(paths) != 1:
            raise ClassValueUnavailable("class has no unique saved path")
        path = paths.pop()
        try:
            return self._levels(owner, path, trail)
        except FileNotFoundError as exc:
            if caller == self.vi_path or exc.filename is None or Path(exc.filename) != path:
                raise
            return self._value(owner, self.vi_path, self._vi_links(), trail)

    def _levels(self, owner, path, trail):
        from .._vendor.lvkit.codegen.ast_utils import to_var_name
        from .._vendor.lvkit.parser.vi import _decode_element, read_class_object
        from .._vendor.lvkit.text_encoding import decode_labview_text
        from .graph_rules import cluster_constant, default_expression, saved_literal

        if path in trail or len(trail) >= 16:
            raise ClassValueUnavailable("recursive private class default")
        if path not in self.controls:
            self.controls[path] = _read_control(path, self.read_source(path))
        control = self.controls[path]
        if control.owner.casefold() != owner.casefold():
            raise ClassValueUnavailable("class file has a different saved qualified name")
        trail += (path,)
        parent_value = None
        if control.parent is not None:
            name, tokens = control.parent
            parent = self.resolve_path(path, tokens)
            if parent is None:
                raise ClassValueUnavailable("parent path is unavailable")
            parent_value = self._levels(name, parent, trail)

        def member(typ):
            if typ.classname:
                return self._value(typ.classname, path, control.links, trail)
            if typ.kind == "cluster":
                return cluster(typ.fields or [])
            if typ.underlying_type == "Refnum":
                return "None"
            return default_expression(typ)

        def cluster(fields):
            names = [to_var_name(field.name) for field in fields]
            return "_front.make_cluster([{}], {!r})".format(", ".join(member(field.type) for field in fields), names)

        def serialized(typ, data):
            if typ.classname:
                packet = read_class_object(data)
                if typ.classname.casefold() == _ROOT_CLASS and packet and packet.size == len(_ROOT_PACKET):
                    return "{}", packet.size
                names = _default_packet_name(data[:packet.size]) if packet else None
                if not names or ":".join(decode_labview_text(name) for name in names).casefold() != typ.classname.casefold():
                    raise ClassValueUnavailable("nested class payload needs a matching saved default packet")
                return self._value(typ.classname, path, control.links, trail), packet.size
            if typ.kind == "cluster":
                names, expressions, cursor = [], [], 0
                for field in typ.fields or []:
                    expression, consumed = serialized(field.type, data[cursor:])
                    cursor += consumed
                    names.append(to_var_name(field.name))
                    expressions.append(expression)
                return "_front.make_cluster([{}], {!r})".format(", ".join(expressions), names), cursor
            shown, consumed, _ = _decode_element(data, typ)
            if shown is None or not consumed:
                raise ClassValueUnavailable("saved private cluster payload has an unavailable field")
            return cluster_constant(typ, saved_literal(shown)), consumed

        if control.data is None:
            value = cluster(control.layout.fields or [])
        else:
            value, consumed = serialized(control.layout, control.data)
            if consumed != len(control.data):
                raise ClassValueUnavailable("saved private cluster payload is incomplete")
        if parent_value is None:
            return "{{{!r}: {}}}".format(owner, value)
        return "_front.extend_class_value({}, {!r}, {})".format(parent_value, owner, value)
