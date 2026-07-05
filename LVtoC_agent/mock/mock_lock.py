import hashlib
import winreg

SERIAL = "07E1311_OB1E165807A9E773A2_CDCA_4D9B_A0F9_03384C72B44E"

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