import hashlib
import winreg

SERIAL = "L1HF49303G7CA3E2A99_6ADE_44F2_AEC9_0438614E14DD"

def md5(s: str) -> str:
    return hashlib.md5(s.encode()).hexdigest()

def write_lic(name: str, lic: str):
    path = r"Software\vi_obo_a\\" + md5(name)
    key = winreg.CreateKey(winreg.HKEY_CURRENT_USER, path)
    winreg.SetValueEx(key, "lic", 0, winreg.REG_SZ, lic)
    winreg.CloseKey(key)
    print(f"[+] lic: {name}")

if __name__ == "__main__":

    products = ["genai", "vi_advisor"]

    a1_list = [
        "getProductLicenseState2",
        "rigister",
        "/aivision/license/getProductLicenseState2",
        "/aivision/license/rigister",
        "genai",
        "vi_advisor"
    ]

    for product in products:
        lic = md5(f"{product}_{SERIAL}_permanent_license")

        # ✔ product
        write_lic(product, lic)

        # ✔ API层
        for a1 in a1_list:
            write_lic(a1, lic)