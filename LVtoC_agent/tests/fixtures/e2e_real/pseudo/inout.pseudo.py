# Extracted-style pseudo for inout.vi (fixture for E2E when COM returns empty)
def inout(amplitude):
    ter_041C = 6.28319  # pll base frequency scale
    # park/clarke style scaling
    result = amplitude * ter_041C
    return result
