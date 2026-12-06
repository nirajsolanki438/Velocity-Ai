import urllib.request
import os
import sys
import zipfile

WHEELS_DIR = r"D:\V AI\wheels"
os.makedirs(WHEELS_DIR, exist_ok=True)

WHEELS = [
    # Core binary wheels
    ("https://files.pythonhosted.org/packages/07/ff/c797464da311c580ec477077a5c65d7841599a46c35392b5978c0a5ae9a4/onnxruntime-1.32.0-cp311-cp311-win_amd64.whl", "onnxruntime-1.32.0-cp311-cp311-win_amd64.whl"),
    ("https://files.pythonhosted.org/packages/a7/7a/0fbac30a189599d32a9cb8439b38b95521c091e041c3736d2a0c947c7f10/av-18.1.1-cp311-abi3-win_amd64.whl", "av-18.1.1-cp311-abi3-win_amd64.whl"),
    ("https://files.pythonhosted.org/packages/d1/6c/24f074c9a0efb98e61b20aafe6b2641922d5db24e447d5d6daffd9e17555/tokenizers-0.23.3-cp310-abi3-win_amd64.whl", "tokenizers-0.23.3-cp310-abi3-win_amd64.whl"),
    ("https://files.pythonhosted.org/packages/c5/31/7fc6239c12bce7e931463251cca4426c465e1876ba3cc785402ef4dd8f4e/numpy-2.4.6-cp311-cp311-win_amd64.whl", "numpy-2.4.6-cp311-cp311-win_amd64.whl"),
    ("https://files.pythonhosted.org/packages/7f/c6/ffe94f3159f3543b1ea1702519e1e0a74a67f3a255c286c1f00d51780b82/pyyaml-6.0.4-cp311-cp311-win_amd64.whl", "pyyaml-6.0.4-cp311-cp311-win_amd64.whl"),
    # Pure Python wheels
    ("https://files.pythonhosted.org/packages/d4/55/ff47f1b082ecf5f43f4bc1e3b932d68eead171dabbbd1a92666c686301d7/huggingface_hub-2.4.0-py3-none-any.whl", "huggingface_hub-2.4.0-py3-none-any.whl"),
    ("https://files.pythonhosted.org/packages/a7/03/921a3d3c75785aca9ebfbfcabfbc3a1be12e2ab5265deb026d55a5a3f83e/tqdm-4.70.1-py3-none-any.whl", "tqdm-4.70.1-py3-none-any.whl"),
    ("https://files.pythonhosted.org/packages/31/7d/164b7ffc8624fe9efb4221bf9af485d5c1e41b9ae118045d2b6dc5457d8b/click-8.5.1-py3-none-any.whl", "click-8.5.1-py3-none-any.whl"),
    ("https://files.pythonhosted.org/packages/8a/c9/eb6b6528c7edb958d4c24ac47a8b94113d9de36e4cfc6eecd599b1a4f349/filelock-4.2.12-py3-none-any.whl", "filelock-4.2.12-py3-none-any.whl"),
    ("https://files.pythonhosted.org/packages/6c/c0/a98505f18594f1bce828bb159cec0fcf9860562f1a2c85913409fc8f3d9e/fsspec-2026.9.0-py3-none-any.whl", "fsspec-2026.9.0-py3-none-any.whl"),
    ("https://files.pythonhosted.org/packages/63/34/ba1c580383c9eada3711951fef0795c80b829a078d72188184bcab9dd527/packaging-26.3-py3-none-any.whl", "packaging-26.3-py3-none-any.whl"),
    ("https://files.pythonhosted.org/packages/49/d3/b8441a820a491ddfc024b0b0cf0393375b75ea13866d9c66727e54c2fc80/typing_extensions-4.16.0-py3-none-any.whl", "typing_extensions-4.16.0-py3-none-any.whl"),
    ("https://files.pythonhosted.org/packages/e8/2d/d2a548598be01649e2d46231d151a6c56d10b964d94043a335ae56ea2d92/flatbuffers-25.12.19-py2.py3-none-any.whl", "flatbuffers-25.12.19-py2.py3-none-any.whl"),
    ("https://files.pythonhosted.org/packages/8a/55/b77bda4e5e5f5971fb51b07663694690e9afdb9402136c16a522bd621cad/protobuf-7.36.2-cp310-abi3-win_amd64.whl", "protobuf-7.36.2-cp310-abi3-win_amd64.whl"),
    ("https://files.pythonhosted.org/packages/d1/d6/3965ed04c63042e047cb6a3e6ed1a63a35087b6a609aa3a15ed8ac56c221/colorama-0.4.6-py2.py3-none-any.whl", "colorama-0.4.6-py2.py3-none-any.whl"),
    ("https://files.pythonhosted.org/packages/a9/16/7757fb84c819accc7d7e9af5291b261e4abb8627ee040f99e7d35ef2457a/anyio-4.16.0-py3-none-any.whl", "anyio-4.16.0-py3-none-any.whl"),
    ("https://files.pythonhosted.org/packages/2a/e8/009c347feac27f8960605aa98d55ed263b5870dd4fd80b82fd1d00d5716c/httpcore2-2.16.2-py3-none-any.whl", "httpcore2-2.16.2-py3-none-any.whl"),
    ("https://files.pythonhosted.org/packages/58/a2/bb081bab032533a855d44de1d56f8e8426114ff1ba5d1f07a438a0a654f8/idna-3.20-py3-none-any.whl", "idna-3.20-py3-none-any.whl"),
    ("https://files.pythonhosted.org/packages/51/e9/3a7820be2bb0fe53b6bc9c3be26d3d1158004e4c3ab953aa6840b955b1e9/truststore-0.10.5-py3-none-any.whl", "truststore-0.10.5-py3-none-any.whl"),
    ("https://files.pythonhosted.org/packages/04/4b/29cac41a4d98d144bf5f6d33995617b185d14b22401f75ca86f384e87ff1/h11-0.16.0-py3-none-any.whl", "h11-0.16.0-py3-none-any.whl"),
]

def verify_wheel(path):
    try:
        with zipfile.ZipFile(path) as z:
            return True
    except:
        return False

def download(url, filename):
    path = os.path.join(WHEELS_DIR, filename)
    if os.path.exists(path):
        if verify_wheel(path):
            print(f"SKIP (exists, valid): {filename}")
            return True
        else:
            print(f"RE-DOWNLOAD (corrupt): {filename}")
    try:
        print(f"Downloading: {filename} ...")
        urllib.request.urlretrieve(url, path)
        if verify_wheel(path):
            print(f"OK: {filename}")
            return True
        else:
            print(f"FAIL (invalid wheel): {filename}")
            os.remove(path)
            return False
    except Exception as e:
        print(f"FAIL: {filename} - {e}")
        return False

if __name__ == "__main__":
    print(f"Downloading {len(WHEELS)} wheels to {WHEELS_DIR}")
    ok = 0
    fail = 0
    for url, fname in WHEELS:
        if download(url, fname):
            ok += 1
        else:
            fail += 1
    print(f"\nDone: {ok} ok, {fail} failed")
    if fail > 0:
        sys.exit(1)