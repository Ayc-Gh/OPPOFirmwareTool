"""Query a current public OTA and verify only its init_boot using both engines."""

import json
import sys
import tempfile
import threading
from pathlib import Path

from oplus_tool import tracker
from oplus_tool.common import HOME, atomic_json, file_hash
from oplus_tool.engine import extract
from oplus_tool.payload import inspect


def main():
    cancel = threading.Event()
    options = tracker.QueryOptions('PHY110', 'cn', '', suffixes='F')
    channel, config = next((channel, cfg) for channel, cfg in tracker.build_queries(options)
                           if channel == '正式版' and cfg.mode == 'manual')
    print(f'查询 {config.ota_version} 的公开固件', flush=True)
    result = tracker.upstream.query_update(config)
    if not result.success or result.response_code != 200:
        print(f'当前查询未取得可验证的公开固件（接口 {result.response_code}）', file=sys.stderr)
        return 1
    records = tracker.normalize_result(result, config, channel, options)
    package = max((record for record in records if record.kind == '全量包'), key=lambda record: record.size, default=None)
    if package is None:
        print('当前查询未返回全量包', file=sys.stderr)
        return 1

    print(f'读取 {package.ota} 的远程 payload 清单', flush=True)
    source = tracker.resolve_url(package.url, cancel=cancel)
    info = inspect(source, cancel)
    partition = next((part for part in info.partitions if part.name == 'init_boot'), None)
    if info.is_delta or not partition or not partition.sha256:
        print('当前固件缺少可独立提取并核验的 init_boot', file=sys.stderr)
        return 1
    root = HOME / 'verification'
    root.mkdir(exist_ok=True)
    output = Path(tempfile.mkdtemp(prefix='online-', dir=root))

    results = []
    for choice in ('ssut', 'xishang'):
        print(f'使用 {choice} 按需提取 init_boot', flush=True)
        destination = output / choice
        extract(info, ['init_boot'], destination, '', cancel, lambda *_: None, lambda *_: None, choice)
        image = destination / 'init_boot.img'
        digest = file_hash(image)
        if digest != partition.sha256:
            print(f'{choice} 输出 SHA256 与清单不一致', file=sys.stderr)
            return 1
        results.append({'engine': choice, 'size': image.stat().st_size, 'sha256': digest})

    report = {'firmware': package.version, 'ota': package.ota, 'package_size': package.size,
              'partition': partition.name, 'manifest_sha256': partition.sha256, 'results': results}
    report_path = output / 'real-extraction.json'
    atomic_json(report_path, report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(report_path)
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception as exc:
        # HTTP and upstream engine errors can include a signed download URL.
        print(f'在线解包验证失败（{type(exc).__name__}）', file=sys.stderr)
        raise SystemExit(1) from None
