"""Field layouts preserved by the VI's own VCTP or built-in MeasureData table."""

from xml.etree import ElementTree as ET


class SavedAggregateLayouts:
    def __init__(self, main_xml):
        self.main_xml = main_xml
        self._classes = None

    def class_fields(self, owner):
        if self._classes is None:
            self._classes = self._read_classes()
        layouts = self._classes.get(owner.casefold(), [])
        if layouts and all(fields == layouts[0] for fields in layouts):
            return layouts[0]
        return None

    def _read_classes(self):
        from .._vendor.lvkit.parser.type_mapping import parse_vctp_types

        result = {}
        if self.main_xml is None:
            return result
        root = ET.parse(self.main_xml).getroot()
        types = None
        for index, descriptor in enumerate(root.findall('.//VCTP/Section/TypeDesc')):
            if descriptor.get('Type') != 'TypeDef':
                continue
            labels = [label.get('Text', '') for label in descriptor.findall('Label')]
            if len(labels) < 2:
                continue
            owner, control = labels[-2:]
            nested = descriptor.find("TypeDesc[@Nested='True']")
            if not owner.casefold().endswith('.lvclass') or nested is None or nested.get('Type') != 'Cluster':
                continue
            canonical = 'class private data' in nested.get('Label', '').casefold()
            if control.casefold() != owner[:-8].casefold() + '.ctl' and not (canonical and control.casefold().endswith('.ctl')):
                continue
            if types is None:
                types = parse_vctp_types(self.main_xml)
            layout = types.get(index)
            if layout is None or not layout.fields or len(layout.fields) != len(nested.findall('TypeDesc')):
                continue
            key = ':'.join(labels[:-1]).casefold()
            result.setdefault(key, []).append(layout.fields)
        return result


def waveform_layout(lv_type):
    from .._vendor.lvkit.measure_data import measure_data_value_type

    flavor = lv_type.measure_flavor if lv_type is not None else None
    if flavor in ('Float32Waveform', 'Float64Waveform'):
        return measure_data_value_type(flavor)
    return None
