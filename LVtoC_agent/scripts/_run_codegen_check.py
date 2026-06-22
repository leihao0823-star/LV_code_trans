"""Quick codegen verification for DFIG + fromSnfnVtoRL."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lv_trans.codegen.viscript import _translate_named_unbundle
from tests.test_codegen_dfig_sgl import _generate

line = (
    "_,ter_06A4,ter_06A9=vicluster.NamedUnbundle(dfig_para,"
    '["Sn","Vstator rms (V)","Norm Freq (Hz)"])'
)
print("unbundle:", _translate_named_unbundle(line))

for name in [
    "StarSim FPGA fromSnfnVtoRL",
    "StarSim FPGA DFIG Parameter Convert for SGL Model",
]:
    src = _generate(name)
    print("===", name, "===")
    print(src)
