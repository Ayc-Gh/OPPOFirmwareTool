from __future__ import annotations
import re
import time
from zipfile import BadZipFile
from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone, timedelta
from urllib.parse import parse_qs, urlsplit, urljoin
import requests
from vendor.oplus_tracker import tomboy_pro as upstream
from vendor.oplus_tracker import downgrade_query
from .catalog import (
    MANIFEST_EVIDENCE, Package, component_pairs, date_from_version, effective_nvid, major_from_version,
)
from .common import Cancelled, check_cancel, valid_url

REGIONS = [r for r in upstream.REGION_CONFIG if r != 'sg_host']
CHANNELS = ['正式版', '灰度推送', '尝鲜版', '降级包', '定制版', '通道待确认']
PUBLIC_GUID = '0' * 64
CHINA_TIME = timezone(timedelta(hours=8))

@dataclass
class QueryOptions:
    model: str
    region: str
    ota: str
    components: str = ''
    guid: str = ''
    duid: str = ''
    project: str = ''
    serial: str = ''
    nvid: str = ''
    suffixes: str = 'A,C,F,H,J'
    extra_versions: str = ''
    include_custom: bool = False

    @property
    def device_guid(self):
        return self.guid if self.guid != PUBLIC_GUID else ''

    def validate(self):
        if not re.fullmatch(r'[A-Za-z0-9.\-]+', self.model):
            raise ValueError('机型代码无效，请使用例如 PHY110、CPHxxxx 的型号。')
        if self.region not in REGIONS:
            raise ValueError('无法确认固件地区，请在查询参数中选择地区。')
        if self.nvid and not re.fullmatch(r'[0-9]{8}', self.nvid):
            raise ValueError('NVID 必须为 8 位数字。')
        for name in ('guid', 'duid'):
            if getattr(self, name) and not re.fullmatch(r'[0-9a-fA-F]{64}', getattr(self,name)):
                raise ValueError(name.upper() + ' 必须为 64 位十六进制字符。')
        if not re.fullmatch(r'[A-Za-z](?:\s*,\s*[A-Za-z])*', self.suffixes):
            raise ValueError('分支应使用 A,C,F,H,J 这样的逗号分隔字母。')
        if self.ota and not self.ota.startswith(self.model + '_'):
            raise ValueError('完整 OTA 版本与当前机型不一致。')
        if self.components:
            if not self.ota:
                raise ValueError('输入组件基线时，请同时填写对应的源 OTA 版本。')
            component_pairs(self.components)
        for version in re.split(r'[,\n]+', self.extra_versions):
            if version.strip() and not version.strip().startswith(self.model + '_'):
                raise ValueError('补充版本必须属于当前机型：' + version.strip())

def build_queries(options: QueryOptions, baselines=()):
    options.validate()
    seeds = [options.model + '_11.' + s.strip().upper() for s in options.suffixes.split(',')]
    seeds += [v.strip() for v in re.split(r'[,\n]+', options.extra_versions) if v.strip()]
    if options.ota:
        seeds.append(options.ota)
    seeds = list(dict.fromkeys(seeds))
    jobs = []
    for seed in seeds:
        for channel, mode, recruit, pre, genshin in [
            ('正式版','manual',0,'0','0'), ('正式版','client_auto',0,'0','0'),
            ('正式版','server_auto',0,'0','0'), ('灰度推送','taste',1,'0','0'),
            ('尝鲜版','taste',0,'0','0')]:
            ota, model = upstream.process_ota_version(seed, options.region, genshin, pre, None)
            cfg = upstream.QueryConfig(ota, model, options.region, mode, options.device_guid or PUBLIC_GUID,
                                       nvid=options.nvid or None, recruitID=recruit)
            jobs.append((channel,cfg))
        if options.device_guid:
            ota, model = upstream.process_ota_version(seed,options.region,'0','1',None)
            jobs.append(('尝鲜版', upstream.QueryConfig(ota,model,options.region,'taste',options.device_guid,pre='1',nvid=options.nvid or None)))
        if options.include_custom:
            for genshin in ('1','2'):
                ota, model = upstream.process_ota_version(seed,options.region,genshin,'0',None)
                jobs.append(('定制版',upstream.QueryConfig(ota,model,options.region,'manual',options.device_guid or PUBLIC_GUID,genshin=genshin,nvid=options.nvid or None)))
    # Each delta request uses the component set belonging to THAT source OTA.
    # A latest-installed device alone cannot discover historical source->target pairs.
    profiles=[]
    if options.ota and options.components:
        profiles.append({'model':options.model,'region':options.region,'ota':options.ota,
                         'components':options.components,'nvid':options.nvid})
    profiles.extend(baselines)
    seen_profiles=set()
    for profile in profiles:
        if profile.get('model')!=options.model or profile.get('region')!=options.region:continue
        nvid = effective_nvid(options.region, profile.get('nvid'))
        if nvid != effective_nvid(options.region, options.nvid):continue
        ota = field_text(profile.get('ota'))
        components = profile.get('components')
        if not ota.startswith(options.model+'_') or not components:continue
        try:
            canonical = component_pairs(components)
        except ValueError:
            continue
        key = (ota, canonical, nvid)
        if key in seen_profiles:continue
        seen_profiles.add(key)
        ota,model=upstream.process_ota_version(ota,options.region,'0','0',None)
        # Supplying a device GUID switches upstream to v6. Keep the public v3
        # queries as well, so qualification queries do not hide public deltas.
        identities = (options.device_guid, PUBLIC_GUID) if options.device_guid else (PUBLIC_GUID,)
        for guid in identities:
            for channel,mode,recruit in [('正式版','manual',0),('正式版','client_auto',0),('正式版','server_auto',0),('灰度推送','taste',1),('尝鲜版','taste',0)]:
                jobs.append((channel,upstream.QueryConfig(ota,model,options.region,mode,guid,
                               components_input=components,nvid=nvid or None,recruitID=recruit)))
    return jobs

def integer(value):
    try:
        return int(value or 0)
    except (ValueError, TypeError, OverflowError):
        return 0

def mapping(value):
    return value if isinstance(value, dict) else {}

def entries(value):
    return value if isinstance(value, list) else []

def field_text(value, default=''):
    return value.strip() if isinstance(value, str) and value.strip() not in ('', 'N/A', 'Unknown') else default

def first_url(*values):
    for value in values:
        if isinstance(value, str):
            try:
                return valid_url(value)
            except ValueError:
                continue
    return ''

def digest(value, length):
    value = field_text(value)
    return value.lower() if re.fullmatch(f'[a-fA-F0-9]{{{length}}}', value) else ''

def formatted_timestamp(value, milliseconds=False):
    timestamp = integer(value)
    if timestamp <= 0:
        return ''
    try:
        return datetime.fromtimestamp(timestamp / 1000 if milliseconds else timestamp, CHINA_TIME).strftime('%Y-%m-%d %H:%M:%S')
    except (OverflowError, OSError, ValueError):
        return ''

def component_metadata(candidates, url, original_url):
    if len(candidates) == 1:
        return candidates[0]
    # The same component name can occur more than once with different files.
    # Bind hints and hashes to the matching server link before using them.
    for expected in dict.fromkeys((original_url, url)):
        matches = []
        for candidate in candidates:
            packet = mapping(candidate.get('componentPackets'))
            if any(upstream.replace_gauss_url(link) == expected for field in ('manualUrl', 'url', 'autoUrl')
                   if (link := field_text(packet.get(field)))):
                matches.append(candidate)
        if matches:
            return matches[0] if len(matches) == 1 else {}
    return {}

def normalize_result(result, cfg, channel, options):
    data = mapping(result.data)
    raw = mapping(data.get('raw_body'))
    ota_version = field_text(data.get('ota_version'))
    display_version = field_text(data.get('version'))
    os_version = field_text(raw.get('realOsVersion')) or field_text(raw.get('colorOSVersion'))
    requested_channel=channel
    if cfg.genshin!='0':
        channel,release_evidence='定制版','YS / Ovt 专用请求'
    elif raw.get('isGray') is True or str(raw.get('status','')).lower() in ('gray','grayscale','grey'):
        channel,release_evidence='灰度推送','服务器灰度字段'
    elif cfg.pre=='1' or raw.get('isRecruit') is True or 'PRE_' in ota_version:
        channel,release_evidence='尝鲜版','PRE 或服务器招募字段'
    elif raw.get('status')=='published' and raw.get('isRecruit') is False:
        channel,release_evidence='正式版','服务器 published，isRecruit=false'
    else:
        channel,release_evidence='通道待确认',f'请求 {requested_channel}/{cfg.mode}；服务器未提供明确发布性质'
    published = formatted_timestamp(raw.get('publishedTime'), milliseconds=True)
    pub = published or date_from_version(ota_version)
    date_source = '服务器发布时间（UTC+8）' if published else '固件构建时间（非推送日期）' if pub else '服务器未提供'
    recipe = asdict(cfg)
    recipe.pop('guid', None)
    public_query = not cfg.guid or cfg.guid == PUBLIC_GUID
    records = []
    raw_comps = defaultdict(list)
    for component in entries(raw.get('components')):
        name = field_text(mapping(component).get('componentName'))
        if name:
            raw_comps[name].append(component)
    for comp in result.components or []:
        manual_url = first_url(comp.link)
        url = manual_url or first_url(comp.auto_url)
        if not url:
            continue
        original_url = first_url(comp.original_link) if manual_url else url
        name = field_text(comp.name, 'Unknown')
        rc = component_metadata(raw_comps[name], url, original_url or url)
        packet = mapping(rc.get('componentPackets'))
        version = display_version or field_text(comp.version, '未知')
        ota = ota_version or field_text(comp.version, '未知')
        # Server metadata is preferred. Component-query intent alone is not
        # evidence that a returned package is incremental.
        hints = str(packet.get('type', packet.get('packageType',''))).lower()
        base = next((value for key in ('sourceVersion', 'baseVersion', 'fromVersion', 'oldVersion')
                     for fields in (packet, rc, raw) if (value := field_text(fields.get(key)))), '')
        if base or hints in ('0','delta','incremental','diff') or packet.get('isIncremental') is True:
            kind, evidence = '增量包', '服务器包元数据'
            base = base or cfg.ota_version
        elif hints in ('1','full','complete') or packet.get('isIncremental') is False:
            kind, evidence = '全量包', '服务器包元数据'
        elif cfg.components_input:
            kind, evidence = '待核验', '组件查询返回；读取 payload 后确认全量/增量'
            base = cfg.ota_version
        else:
            kind, evidence = '全量包', '无组件基线的全量查询；解包时再次核验 payload'
        comp_pub = pub or date_from_version(ota)
        comp_date_source = date_source if pub else ('固件构建时间（非推送日期）' if comp_pub else '服务器未提供')
        records.append(Package(options.model, options.region, channel, kind, version, ota, name, url,
                               original_url or url,
                               max(0, integer(comp.size)), comp_pub, comp_date_source,
                               major_from_version(os_version or version), base, digest(comp.md5, 32),
                               digest(packet.get('sha256'), 64), recipe=recipe, evidence=evidence,
                               release_evidence=release_evidence, public_query=public_query))

    opex_data = mapping(raw.get('opex'))
    opex_packages = entries(opex_data.get('opexPackage'))
    for pkg in opex_packages:
        pkg = mapping(pkg)
        if pkg.get('code') not in (None, 200, '200'):
            continue
        code = field_text(pkg.get('businessCode'), 'opex')
        info = mapping(pkg.get('info'))
        url = first_url(info.get('manualUrl'), info.get('autoUrl'), pkg.get('url'), pkg.get('autoUrl'))
        if not url:
            continue
        patch_ver = field_text(opex_data.get('opexVersionName')) or f'{display_version} {code}'.strip()
        opex_content = field_text(opex_data.get('content'))
        evidence = f'OPEX 模块补丁 ({code})' + (f' · {opex_content}' if opex_content else '')
        records.append(Package(
            options.model, options.region, channel, '补丁包', patch_ver, ota_version or cfg.ota_version,
            code, url, first_url(pkg.get('originalUrl')) or url,
            max(0, integer(info.get('zipSize') or info.get('imgSize') or pkg.get('size'))),
            pub, date_source, major_from_version(os_version or patch_ver),
            f'适用底包: {display_version or cfg.ota_version}',
            digest(info.get('md5') or pkg.get('md5'), 32),
            digest(info.get('zipHash') or info.get('imgHash') or pkg.get('zipHash'), 64),
            recipe=recipe, evidence=evidence, release_evidence=release_evidence, public_query=public_query,
        ))
    if not opex_packages:
        for opex in result.opex_list or []:
            url = first_url(getattr(opex, 'auto_url', None), getattr(opex, 'link', None))
            if not url:
                continue
            code = field_text(getattr(opex, 'business_code', ''), 'opex')
            patch_ver = field_text(getattr(opex, 'version_name', '')) or f'{display_version} {code}'.strip()
            records.append(Package(
                options.model, options.region, channel, '补丁包', patch_ver, ota_version or cfg.ota_version,
                code, url, first_url(getattr(opex, 'original_link', None)) or url,
                max(0, integer(getattr(opex, 'size', 0))), pub, date_source,
                major_from_version(os_version or patch_ver), f'适用底包: {display_version or cfg.ota_version}',
                digest(getattr(opex, 'md5', ''), 32), digest(getattr(opex, 'zip_hash', ''), 64),
                recipe=recipe, evidence=f'OPEX 模块补丁 ({code})', release_evidence=release_evidence,
                public_query=public_query,
            ))
    return records

def query_all(options, cancel, progress, log, emit, cached=(), baselines=()):
    jobs = build_queries(options,baselines)
    # Previously discovered versions seed subsequent queries, making history grow
    # without claiming the update API is a complete historical index.
    def request_key(cfg):
        fields = asdict(cfg)
        fields['nvid'] = effective_nvid(cfg.region, cfg.nvid)
        return tuple(fields.items())

    seen = {request_key(cfg) for _, cfg in jobs}
    for p in cached:
        if (not p.recipe.get('downgrade') and p.recipe.get('region') == options.region
                and p.matches_target(options.model, options.region, options.nvid)):
            try:
                cfg = replay_config(p, options)
            except ValueError:
                continue
            key=request_key(cfg)
            if key not in seen and len(jobs)<100:
                jobs.append((p.channel,cfg)); seen.add(key)
    total = len(jobs) + (1 if options.duid and options.region in ('cn','cn_cmcc') else 0)
    count, failures, limited, fake_version = 0, 0, 0, None
    inspected, failed_inspections = {}, set()
    for i,(channel,cfg) in enumerate(jobs):
        check_cancel(cancel)
        label='增量候选 / 基线' if cfg.components_input else channel
        progress(i,total,f'查询 {label} · {cfg.ota_version} · {cfg.mode}')
        result = upstream.query_update(cfg)
        check_cancel(cancel)
        if not result.success and result.response_code == 2004 and options.region == 'in' and not cfg.model.endswith('IN'):
            check_cancel(cancel)
            cfg = replace(cfg,model=cfg.model+'IN')
            result = upstream.query_update(cfg)
            check_cancel(cancel)
        if not cfg.components_input and not result.success and result.response_code == 2004 and cfg.mode == 'taste' and fake_version and cfg.ota_version != fake_version:
            check_cancel(cancel)
            cfg = replace(cfg,ota_version=fake_version)
            result = upstream.query_update(cfg)
            check_cancel(cancel)
        if result.success:
            fake = field_text(mapping(result.data).get('fake_ota_version'))
            if fake.startswith(options.model + '_'):
                fake_version = fake
            packages=normalize_result(result,cfg,channel,options)
            for package in packages:
                check_cancel(cancel)
                if package.kind == '补丁包':
                    continue
                # Reuse only successful inspections. A fresh signature for the
                # same artifact must get its own attempt after an earlier error.
                key = (package.sha256, package.md5, package.size) if package.sha256 or package.md5 else package.url
                attempt = (key, package.url)
                if key not in inspected and attempt not in failed_inspections:
                    try:
                        from .payload import inspect
                        inspected[key] = inspect(resolve_url(package.url, cancel=cancel), cancel)
                    except Cancelled:
                        raise
                    except (ValueError, RuntimeError, OSError, EOFError, BadZipFile) as exc:
                        failed_inspections.add(attempt)
                        log(f'{package.component}：未能核验 payload 类型（{type(exc).__name__}）')
                info = inspected.get(key)
                if info:
                    refine_package(package,info)
            if packages:
                emit(packages)
            count += len(packages)
            log(f'{channel} / {cfg.ota_version}：返回 {len(packages)} 个组件包')
            limited=0
        elif result.response_code == 308:
            limited += 1
            log('服务器限流，等待后继续。')
            if limited >= 2:
                log('连续限流，已停止本轮查询；保留已取得的记录。')
                break
            if cancel.wait(5):
                check_cancel(cancel)
        else:
            failures += result.response_code not in (2004,204,2200)
            friendly = {2004:'当前查询无可见更新',204:'设备不在测试名单',2200:'设备不在测试名单'}.get(result.response_code,result.error or '请求失败')
            log(f'{channel} / {cfg.ota_version}：{result.response_code} {friendly[:220]}')
        if cancel.wait(.15):
            check_cancel(cancel)
    if options.region in ('cn','cn_cmcc') and options.duid:
        check_cancel(cancel)
        error = downgrade_input_error(options)
        if error:
            log(f'降级包未查询：{error}')
        else:
            progress(total-1,total,'查询官方降级包')
            result=downgrade_query.query_downgrade(options.ota,options.project,options.serial,options.duid,cmcc=int(options.region=='cn_cmcc'))
            check_cancel(cancel)
            packages=normalize_downgrade(result,options)
            if packages:
                emit(packages)
            count+=len(packages)
            log(f'降级包：{len(packages)} 个；{result.get("error") or "查询成功"}')
    elif options.region in ('cn','cn_cmcc'):
        log('降级包未查询：缺少真实 DUID，可在“查询参数”补填（拨号 *#6776# 查看）。')
    if not options.device_guid:
        log('未提供 GUID：已查询公开 taste 通道，PRE 受限尝鲜查询需在参数中补填真实 GUID。')
    delta_bases={cfg.ota_version for _,cfg in jobs if cfg.components_input}
    if delta_bases:
        log(f'本轮按 {len(delta_bases)} 个匹配组件基线查询增量；无结果只表示这些基线当前没有可见返回，不代表机型没有历史增量包。')
    progress(total,total,f'查询完成：本轮返回 {count} 条包记录（含重复）；网络或服务器异常 {failures} 次。')
    return count

def refine_package(package, info):
    if package.kind == '补丁包':
        return package
    package.kind='增量包' if info.is_delta else '全量包'
    package.evidence=MANIFEST_EVIDENCE
    if info.is_delta:
        manifest_base=info.metadata.get('pre-build-incremental','')
        if package.base_version and manifest_base and manifest_base not in package.base_version:
            package.base_version+=f'（构建 ID: {manifest_base}）'
        else:
            package.base_version=package.base_version or manifest_base or '未标明；必须与 manifest 中基线哈希一致'
    else:package.base_version=''
    display=info.metadata.get('os_version') or ('ColorOS'+info.metadata['display_os_version'] if info.metadata.get('display_os_version') else '') or info.metadata.get('version_name') or info.metadata.get('post-build-incremental','')
    major=major_from_version(display)
    if major!='未知' and not re.search(r'_11\.[A-Z]',display):package.major=major
    if not package.published:
        built = formatted_timestamp(info.metadata.get('post-timestamp'))
        if built:
            package.published = built
            package.date_source='固件构建时间（非推送日期）'
    return package

def normalize_downgrade(result, options):
    records=[]
    for package in entries(mapping(result).get('packages')):
        p = mapping(package)
        url = first_url(p.get('downloadUrl'))
        if not url:
            continue
        ota = field_text(p.get('otaVersion'), '未知')
        version = field_text(p.get('colorosVersion'), ota)
        pub=p.get('publishTime') or p.get('publishedTime')
        if isinstance(pub,(int,float)) or (isinstance(pub,str) and pub.isdigit()):
            pub = formatted_timestamp(pub, milliseconds=integer(pub) > 10**11)
        pub = field_text(pub)
        built = date_from_version(ota) if not pub else ''
        records.append(Package(options.model, options.region, '降级包', '全量包', version, ota, 'System', url, url,
                               max(0, integer(p.get('fileSize'))), pub or built,
                               '服务器发布时间' if pub else '固件构建时间（非推送日期）' if built else '服务器未提供',
                               major_from_version(version), md5=digest(p.get('fileMd5'), 32),
                               sha256=digest(p.get('fileSha256'), 64),
                               recipe={'downgrade':True, 'nvid':options.nvid}, evidence='官方降级接口'))
    return records

def downgrade_input_error(options):
    if options.region not in ('cn', 'cn_cmcc'):
        return '官方降级查询仅支持 CN 和 CN_CMCC 地区。'
    if effective_nvid(options.region, options.nvid) != effective_nvid(options.region, ''):
        return '官方降级接口仅支持当前地区的默认 NV。请切换至匹配的地区和默认 NV。'
    if not re.fullmatch(r'[a-fA-F0-9]{64}', options.duid) or options.duid == PUBLIC_GUID:
        return '官方降级查询需要真实 DUID。'
    if not re.fullmatch(r'[0-9]{5}', options.project) or not options.serial:
        return '官方降级查询需要 5 位项目号及设备 SN。'
    prefix = options.model.upper() + '_11.'
    if not options.ota.upper().startswith(prefix) or options.ota.upper() == prefix:
        return '官方降级查询需要与当前机型匹配的 OTA 版本。'
    return ''

def replay_config(package, options):
    guid = PUBLIC_GUID if package.public_query else options.device_guid or PUBLIC_GUID
    try:
        cfg = upstream.QueryConfig(**(package.recipe | {'guid': guid}))
    except TypeError as exc:
        raise ValueError('此历史固件缺少可用的原查询参数，请重新查询固件。') from exc
    if cfg.pre == '1' and guid == PUBLIC_GUID:
        raise ValueError('重新查询 PRE 尝鲜固件需要真实 GUID。')
    return cfg

def refresh_package(package, options, *, cancel=None):
    if cancel is not None:
        check_cancel(cancel)
    if (not package.matches_target(options.model, options.region, options.nvid)
            or package.recipe.get('region', options.region) != options.region):
        raise ValueError('当前机型、地区或 NV 与固件记录不匹配，请切回原查询目标。')
    if package.recipe.get('downgrade'):
        if error := downgrade_input_error(options):
            raise ValueError(error)
        result=downgrade_query.query_downgrade(options.ota,options.project,options.serial,options.duid,cmcc=int(options.region=='cn_cmcc'))
        if cancel is not None:
            check_cancel(cancel)
        records=normalize_downgrade(result,options)
    else:
        cfg = replay_config(package, options)
        result=upstream.query_update(cfg)
        if cancel is not None:
            check_cancel(cancel)
        if not result.success:
            raise RuntimeError(f'刷新失败，接口 {result.response_code}：{result.error}')
        records=normalize_result(result,cfg,package.channel,options)
    matches = [p for p in records if replace(p, channel=package.channel).same_artifact(package)]
    # Correct an old OPEX classification only for the same identified artifact.
    patches = [p for p in matches if p.kind == '补丁包']
    variants = patches or [p for p in matches if p.kind == package.kind]
    if not variants and package.kind != '补丁包':
        variants = matches
    match = variants[0] if len(variants) == 1 else None
    if not match:
        raise RuntimeError('该版本已不在接口当前返回结果中，无法生成新的签名链接。历史记录已保留。')
    # Keep payload-confirmed classification and baseline identity stable.
    if match.kind != '补丁包' and package.evidence == MANIFEST_EVIDENCE:
        match.kind, match.base_version, match.evidence = package.kind, package.base_version, package.evidence
        if match.major == '未知':
            match.major = package.major
        if not match.published:
            match.published, match.date_source = package.published, package.date_source
    match.md5 = match.md5 or package.md5
    match.sha256 = match.sha256 or package.sha256
    match.size = match.size or package.size
    return match

def resolve_url(url, *, cancel=None):
    if cancel is not None:
        check_cancel(cancel)
    valid_url(url)
    parsed = urlsplit(url)
    route = parsed.path.rsplit('/', 1)[-1]
    if not parsed.query or route not in ('downloadCheck', 'download'):
        return url
    with requests.get(url,headers={'userId':'oplus-ota|00000001','Range':'bytes=0-0'},stream=True,allow_redirects=False,timeout=(8,20)) as r:
        if cancel is not None:
            check_cancel(cancel)
        if r.status_code in (301,302,303,307,308) and r.headers.get('Location'):
            return valid_url(urljoin(url,r.headers['Location']))
        if route == 'download':
            raise RuntimeError('此下载接口要求设备 PKI 授权。普通请求无法解析，请使用设备官方授权获得的可下载链接。')
        if r.status_code>=400:
            raise RuntimeError(f'链接解析 HTTP {r.status_code}；请刷新签名链接。')
        return url

def expiry_text(url):
    q=parse_qs(urlsplit(url).query)
    for key in ('Expires','expires','x-oss-expires'):
        try:
            ts=int(q[key][0])
            if ts<10**9:
                return '签名采用相对有效期，请及时使用'
            dt=datetime.fromtimestamp(ts,CHINA_TIME)
            return dt.strftime('%Y-%m-%d %H:%M:%S UTC+8')+('（已过期）' if ts<time.time() else '')
        except (KeyError,ValueError,OverflowError,OSError):
            pass
    return '服务器未标明；刷新后及时使用'
