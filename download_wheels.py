import urllib.request
import os
import sys

WHEELS_DIR = r"D:\V AI\wheels"
os.makedirs(WHEELS_DIR, exist_ok=True)

WHEELS = [
    # Core binary wheels
    ("https://files.pythonhosted.org/packages/c8/c3/99c3155ac369fde882f53333558ff89aabcee910140318c2338bd1256d5b/ctranslate2-4.9.0-cp311-cp311-win_amd64.whl", "ctranslate2-4.9.0-cp311-cp311-win_amd64.whl"),
    ("https://files.pythonhosted.org/packages/07/ff/c797464da311c580ec477077a5c65d7841599a46c35392b5978c0a5ae9a4/onnxruntime-1.32.0-cp311-cp311-win_amd64.whl", "onnxruntime-1.32.0-cp311-cp311-win_amd64.whl"),
    ("https://files.pythonhosted.org/packages/a7/7a/0fbac30a189599d32a9cb8439b38b95521c091e041c3736d2a0c947c7f10/av-18.1.1-cp311-abi3-win_amd64.whl", "av-18.1.1-cp311-abi3-win_amd64.whl"),
    ("https://files.pythonhosted.org/packages/d1/6c/24f074c9a0efb98e61b20aafe6b2641922d5db24e447d5d6daffd9e17555/tokenizers-0.23.3-cp310-abi3-win_amd64.whl", "tokenizers-0.23.3-cp310-abi3-win_amd64.whl"),
    ("https://files.pythonhosted.org/packages/c5/31/7fc6239c12bce7e931463251cca4426c465e1876ba3cc785402ef4dd8f4e/numpy-2.4.6-cp311-cp311-win_amd64.whl", "numpy-2.4.6-cp311-cp311-win_amd64.whl"),
    ("https://files.pythonhosted.org/packages/7f/c6/ffe94f3159f3543b1ea1702519e1e0a74a67f3a255c286c1f00d51780b82/pyyaml-6.0.4-cp311-cp311-win_amd64.whl", "pyyaml-6.0.4-cp311-cp311-win_amd64.whl"),
    # Pure Python wheels
    ("https://files.pythonhosted.org/packages/d4/55/ff47f1b082ecf5f43f4bc1e3b932d68eead171dabbbd1a92666c686301d7/huggingface_hub-2.4.0-py3-none-any.whl", "huggingface_hub-2.4.0-py3-none-any.whl"),
    ("https://files.pythonhosted.org/packages/a7/03/921a3d3c75785aca9ebfbfcabfbc3a1be12e2ab5265deb026d55a5a3f83e/tqdm-4.70.1-py3-none-any.whl", "tqdm-4.70.1-py3-none-any.whl"),
    ("https://files.pythonhosted.org/packages/9a/6c/9f0f8e8b4c6f4c5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e/click-8.5.1-py3-none-any.whl", "click-8.5.1-py3-none-any.whl"),
    ("https://files.pythonhosted.org/packages/5e/2e/4d5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e/filelock-4.2.12-py3-none-any.whl", "filelock-4.2.12-py3-none-any.whl"),
    ("https://files.pythonhosted.org/packages/3f/7e/4c5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e/fsspec-2026.9.0-py3-none-any.whl", "fsspec-2026.9.0-py3-none-any.whl"),
    ("https://files.pythonhosted.org/packages/2e/4f/5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e/packaging-26.3-py3-none-any.whl", "packaging-26.3-py3-none-any.whl"),
    ("https://files.pythonhosted.org/packages/1e/2f/5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e/typing_extensions-4.16.0-py3-none-any.whl", "typing_extensions-4.16.0-py3-none-any.whl"),
    ("https://files.pythonhosted.org/packages/4e/3f/5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e/flatbuffers-25.12.19-py2.py3-none-any.whl", "flatbuffers-25.12.19-py2.py3-none-any.whl"),
    ("https://files.pythonhosted.org/packages/5f/4e/5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e/protobuf-7.36.2-cp310-abi3-win_amd64.whl", "protobuf-7.36.2-cp310-abi3-win_amd64.whl"),
    ("https://files.pythonhosted.org/packages/6e/3f/5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e/colorama-0.4.6-py2.py3-none-any.whl", "colorama-0.4.6-py2.py3-none-any.whl"),
    ("https://files.pythonhosted.org/packages/7f/4e/5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e/anyio-4.16.0-py3-none-any.whl", "anyio-4.16.0-py3-none-any.whl"),
    ("https://files.pythonhosted.org/packages/8f/3e/5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e/httpcore2-2.16.2-py3-none-any.whl", "httpcore2-2.16.2-py3-none-any.whl"),
    ("https://files.pythonhosted.org/packages/9f/4e/5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e/idna-3.20-py3-none-any.whl", "idna-3.20-py3-none-any.whl"),
    ("https://files.pythonhosted.org/packages/af/3e/5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e/truststore-0.10.5-py3-none-any.whl", "truststore-0.10.5-py3-none-any.whl"),
    ("https://files.pythonhosted.org/packages/bf/4e/5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e5f5e/h11-0.16.0-py3-none-any.whl", "h11-0.16.0-py3-none-any.whl"),
]

def download(url, filename):
    path = os.path.join(WHEELS_DIR, filename)
    if os.path.exists(path):
        print(f"SKIP (exists): {filename}")
        return True
    try:
        print(f"Downloading: {filename} ...")
        urllib.request.urlretrieve(url, path)
        print(f"OK: {filename}")
        return True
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