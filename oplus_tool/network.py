from __future__ import annotations
import hashlib
import io
import json
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import requests
from urllib3.exceptions import HTTPError as TransportError
from .common import DATA, valid_url, check_cancel, atomic_json, file_hash

HEADERS={'User-Agent':'OPlusFirmwareTool/1.0','userId':'oplus-ota|00000001','Accept-Encoding':'identity'}
CONTENT_RANGE = re.compile(r'bytes (\d+)-(\d+)/(\d+)', re.IGNORECASE)


def _range(response):
    match = CONTENT_RANGE.fullmatch(response.headers.get('Content-Range', ''))
    if match:
        start, end, total = map(int, match.groups())
        if start <= end < total:
            return start, end, total
    return None


def _content_length(response):
    encoding = response.headers.get('Content-Encoding', 'identity').strip().lower()
    # The official OTA CDN labels its unencoded ZIP bytes as UTF-8.
    if encoding not in ('identity', 'utf-8'):
        raise RuntimeError('服务器对固件传输使用了额外的内容编码，无法核对文件偏移。')
    value = response.headers.get('Content-Length')
    if value is None:
        return None
    if not re.fullmatch(r'[0-9]+', value):
        raise RuntimeError('服务器返回的固件长度无效。')
    return int(value)


def _validator(etag, modified):
    if re.fullmatch(r'"[^"\r\n]*"', etag):
        return 'ETag', etag
    if modified:
        return 'Last-Modified', modified
    return '', ''

class RangeReader(io.RawIOBase):
    """Seekable HTTP reader; refuses servers that ignore Range requests."""
    def __init__(self,url,cancel=None,headers=None):
        super().__init__()
        self.url=valid_url(url)
        self.cancel=cancel
        self.session=requests.Session()
        self.headers=HEADERS | (headers or {})
        self.pos=0;self.transferred=0;self.etag='';self.modified=''
        try:
            if cancel is not None:
                check_cancel(cancel)
            with self.session.get(self.url,headers=self.headers | {'Range':'bytes=0-0'},stream=True,timeout=(8,25)) as r:
                bounds = _range(r)
                if r.status_code != 206 or not bounds or bounds[:2] != (0, 0) or _content_length(r) not in (None, 1):
                    raise RuntimeError(f'服务器不支持正确的 HTTP Range（HTTP {r.status_code}），请完整下载后本地解包。链接过期时请先刷新。')
                self.size = bounds[2]
                self.etag = r.headers.get('ETag', '')
                self.modified = r.headers.get('Last-Modified', '')
                if len(r.raw.read(1))!=1:
                    raise IOError('远程文件探测返回空数据')
                self.transferred+=1
        except BaseException:
            self.session.close();raise
    @property
    def identity(self):
        return self.size, self.etag, self.modified
    def readable(self):return True
    def seekable(self):return True
    def tell(self):return self.pos
    def seek(self,offset,whence=0):
        new=offset if whence==0 else self.pos+offset if whence==1 else self.size+offset if whence==2 else -1
        if new<0:raise ValueError('无效文件偏移')
        self.pos=new;return new
    def read(self,size=-1):
        if self.cancel:check_cancel(self.cancel)
        if size<0:size=self.size-self.pos
        size=min(size,self.size-self.pos)
        if size<=0:return b''
        if size>64*1024*1024:
            raise ValueError('单次远程读取超过 64 MiB，请完整下载后读取此压缩包。')
        start,end=self.pos,self.pos+size-1
        hdr=self.headers | {'Range':f'bytes={start}-{end}'}
        _, validator = _validator(self.etag, self.modified)
        if validator:
            hdr['If-Range'] = validator
        for attempt in range(3):
            try:
                with self.session.get(self.url,headers=hdr,stream=True,timeout=(8,25)) as r:
                    if r.status_code != 206 or _range(r) != (start, end, self.size) or _content_length(r) not in (None, size):
                        raise RuntimeError(f'Range 响应异常/链接失效（HTTP {r.status_code}）。请刷新链接；不会自动下载整个包。')
                    if ((self.etag and r.headers.get('ETag', self.etag) != self.etag)
                            or (self.modified and r.headers.get('Last-Modified', self.modified) != self.modified)):
                        raise RuntimeError('远程固件文件已变化，已停止读取。')
                    chunks=[];remaining=size
                    while remaining:
                        if self.cancel:check_cancel(self.cancel)
                        chunk=r.raw.read(min(1024*1024,remaining))
                        if not chunk:raise IOError('远程数据提前结束')
                        chunks.append(chunk);remaining-=len(chunk);self.transferred+=len(chunk)
                    data=b''.join(chunks)
                self.pos+=size
                return data
            except (requests.RequestException, OSError, TransportError):
                if attempt==2:raise
                if self.cancel is None:
                    time.sleep(.5)
                elif self.cancel.wait(.5):
                    check_cancel(self.cancel)
    def readinto(self,b):
        data=self.read(len(b));b[:len(data)]=data;return len(data)
    def close(self):
        self.session.close();super().close()


@contextmanager
def _download_lock(dest):
    # The lock file stays in the app data directory so every process locks the same file.
    key = hashlib.sha256(os.path.normcase(str(dest.resolve())).encode('utf-8')).hexdigest()
    locks = DATA / 'download-locks'
    locks.mkdir(exist_ok=True)
    with (locks / key).open('a+b') as handle:
        try:
            if os.name == 'nt':
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError('此保存路径已有下载任务正在使用。') from exc
        yield


def _sidecar_info(sidecar):
    try:
        info = json.loads(sidecar.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    if isinstance(info, dict) and all(isinstance(info.get(key, ''), str) for key in ('etag', 'modified')):
        return info
    return {}


def _write_download(url, dest, partial, sidecar, identity, start, validator, has_hash, cancel, progress):
    validator_header, validator_value = validator
    expected_size = identity['size']
    while True:
        check_cancel(cancel)
        headers = HEADERS.copy()
        if start:
            headers['Range'] = f'bytes={start}-'
            if validator_value:
                headers['If-Range'] = validator_value
        with requests.get(url, headers=headers, stream=True, timeout=(8, 30)) as response:
            status = response.status_code
            if status in (401, 403, 404):
                raise RuntimeError(f'下载 HTTP {status}，签名可能失效，请刷新链接后继续。')
            if start and status == 416:
                start = 0
                continue
            response.raise_for_status()
            length = _content_length(response)
            if status == 206 and start:
                bounds = _range(response)
                if not bounds or bounds[0] != start or length not in (None, bounds[1] + 1 - start):
                    raise RuntimeError('断点响应范围不匹配，已停止写入。')
                returned = response.headers.get(validator_header)
                if validator_value and returned != validator_value and (returned is not None or not has_hash):
                    start = 0
                    continue
                total = bounds[2]
                end = bounds[1] + 1
            elif status == 200:
                start = 0
                total = length
                end = expected_size or length
            else:
                raise RuntimeError(f'固件下载返回非预期的 HTTP {status} 响应。')
            if expected_size and total is not None and total != expected_size:
                raise RuntimeError(f'文件大小与查询记录不一致：{total} / {expected_size}')
            total = expected_size or total
            done = start
            then = time.monotonic()
            last = 0
            check_cancel(cancel)
            with partial.open('ab' if start else 'wb') as file:
                if file.tell() != start:
                    raise IOError('断点文件大小已变化，已停止写入。')
                # Opening with wb first prevents new validators being paired with old bytes.
                atomic_json(sidecar, {'identity': identity, 'etag': response.headers.get('ETag', ''),
                                      'modified': response.headers.get('Last-Modified', '')})
                for chunk in response.iter_content(1024 * 1024):
                    check_cancel(cancel)
                    if not chunk:
                        continue
                    done += len(chunk)
                    if end is not None and done > end:
                        raise IOError('收到的固件数据超过预期长度，已停止写入。')
                    file.write(chunk)
                    now = time.monotonic()
                    if now - last > .15:
                        progress(done, total or 0, f'下载 {dest.name} · {(done-start)/max(.01,now-then)/1024/1024:.1f} MiB/s')
                        last = now
            if end is not None and done != end:
                raise IOError(f'下载未完成：{done}/{end}，保留断点。')
            if not done:
                raise IOError('服务器返回了空文件。')
            if total is not None and done < total:
                start = done
                continue
            return done


def download(url, dest, cancel, progress, expected_size=0, md5='', sha256=''):
    url = valid_url(url)
    dest = Path(dest)
    check_cancel(cancel)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with _download_lock(dest):
        return _download(url, dest, cancel, progress, expected_size, md5, sha256)


def _download(url, dest, cancel, progress, expected_size, md5, sha256):
    partial = dest.with_name(dest.name + '.part')
    sidecar = partial.with_name(partial.name + '.json')
    parsed = urlsplit(url)
    legacy_identity = {'host': parsed.hostname, 'path': parsed.path, 'size': expected_size, 'md5': md5, 'sha256': sha256}
    identity = legacy_identity | {'scheme': parsed.scheme, 'port': parsed.port}
    info = _sidecar_info(sidecar)
    validator = _validator(info.get('etag', ''), info.get('modified', ''))
    has_hash = bool(md5 or sha256)
    saved_identity = info.get('identity')
    matches = saved_identity == identity or (has_hash and saved_identity == legacy_identity)
    start = 0
    if matches and (has_hash or validator[1]) and partial.is_file():
        start = partial.stat().st_size
    if has_hash and start == expected_size and start:
        total = start
    else:
        if expected_size and start >= expected_size:
            start = 0
        total = _write_download(url, dest, partial, sidecar, identity, start, validator, has_hash, cancel, progress)
    check_cancel(cancel)
    if sha256 and file_hash(partial,'sha256',cancel,progress).lower()!=sha256.lower():
        raise RuntimeError('SHA256 校验失败；临时文件已保留，请更换文件名重新下载。')
    if md5 and file_hash(partial,'md5',cancel,progress).lower()!=md5.lower():
        raise RuntimeError('MD5 校验失败；临时文件已保留，请更换文件名重新下载。')
    check_cancel(cancel)
    os.replace(partial,dest)
    sidecar.unlink(missing_ok=True)
    progress(total,total,'下载完成'+('，包哈希校验通过' if md5 or sha256 else '（服务器未提供包哈希）'))
    return dest
