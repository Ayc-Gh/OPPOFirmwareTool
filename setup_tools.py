"""Restore extraction engines from the pinned tool manifest."""
import argparse
import hashlib
import io
import json
import re
import tarfile
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TOOLS = ROOT / 'tools'
ENGINES = {'ssut': 'payload-dumper-go.exe', 'xishang': 'payload-dumper-xishang.exe'}


def read_manifest(path):
    data = json.loads(path.read_text(encoding='utf-8'))
    for engine in ENGINES:
        asset = data[engine]
        if not asset['url'].startswith('https://github.com/') or not all(
            re.fullmatch(r'[a-f0-9]{64}', asset[key]) for key in ('archive_sha256', 'binary_sha256')
        ):
            raise ValueError(f'{engine} 工具清单中的下载地址或 SHA256 无效')
    return data


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def read_binary(engine, data):
    if engine == 'ssut':
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
            members = [item for item in archive.getmembers() if item.isfile() and item.name.endswith('.exe')]
            if len(members) == 1:
                with archive.extractfile(members[0]) as binary:
                    return binary.read()
    else:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = [item for item in archive.infolist() if not item.is_dir() and item.filename.endswith('.exe')]
            if len(members) == 1:
                return archive.read(members[0])
    raise RuntimeError(f'{engine} 发布档案中未找到唯一的可执行文件')


def main():
    import requests

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--force', action='store_true', help='即使已安装的引擎校验通过，也重新下载')
    args = parser.parse_args()
    manifest = read_manifest(TOOLS / 'versions.json')
    with tempfile.TemporaryDirectory(prefix='engines-', dir=TOOLS) as temp:
        staging = Path(temp)
        for engine, name in ENGINES.items():
            asset = manifest[engine]
            installed = TOOLS / name
            if not args.force and installed.is_file() and sha256(installed.read_bytes()) == asset['binary_sha256']:
                print(f'{engine}: {name} SHA256 已核验')
                continue
            with requests.get(asset['url'], timeout=(10, 120)) as response:
                response.raise_for_status()
                data = response.content
            if sha256(data) != asset['archive_sha256']:
                raise RuntimeError(f'{engine} 下载档案的 SHA256 与清单不一致')
            binary = read_binary(engine, data)
            if sha256(binary) != asset['binary_sha256']:
                raise RuntimeError(f'{name} 的 SHA256 与清单不一致')
            (staging / name).write_bytes(binary)
        for path in staging.iterdir():
            path.replace(TOOLS / path.name)
            print(f'{path.name} 已恢复并通过 SHA256 核验')


if __name__ == '__main__':
    main()
