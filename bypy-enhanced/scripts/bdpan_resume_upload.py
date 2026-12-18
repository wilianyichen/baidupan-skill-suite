"""Fail-closed single-file upload, with optional protected crash checkpoints.

The resumable session is sealed for the current user. Store no OAuth
tokens. A checkpoint proves only per-part acknowledgements, never cloud recovery.
"""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import time
import uuid
from contextlib import nullcontext

import requests

from bdpan_download import DownloadError, _check
from bdpan_protection import StateError, StateProtector, sync_parent
from bdpan_resume_download import _read, _save, _regular, _lock
from bdpan_transfer import _remote, _local_dir, _name

PART = 4 * 1024**2
XPAN = 'https://pan.baidu.com/rest/2.0/xpan/file'
PCS = 'https://c.pcs.baidu.com/rest/2.0/pcs/superfile2'


LABEL = "bdpan-upload-v2"


def _move(src, dst, token):
    # Use the existing per-item filemanager response checks, with global ondup=fail.
    from common import bdpan_runtime
    root = Path(bdpan_runtime.__file__).resolve().parents[1]
    source = root / 'baidupan-apply/scripts/bdpan_apply.py'
    spec = importlib.util.spec_from_file_location('bdpan_publish_api', source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    api = module.RemoteMutator(token)
    try:
        return api.move_remote_no_overwrite(src, dst)
    finally:
        api.close()


def _hash(source):
    _local_dir(source.parent)
    attrs = _regular(source)
    _check(attrs.st_size > 0, 'empty', '此分片入口不支持零字节文件')
    digest = hashlib.sha256()
    blocks = []
    with source.open('rb') as f:
        _regular(source, f)
        for part in iter(lambda: f.read(PART), b''):
            digest.update(part)
            blocks.append(hashlib.md5(part).hexdigest())
        end = _regular(source, f)
        _check(os.path.samestat(attrs, end) and f.tell() == end.st_size == attrs.st_size
               and end.st_mtime_ns == attrs.st_mtime_ns, 'changed', '计算摘要时文件发生变化')
    return digest.hexdigest(), blocks, attrs.st_size


def _post(client, method, token, body, chunk=None):
    params = {'method': method, 'access_token': token}
    if chunk is not None:
        params.update(body)
        r = client.post(PCS, params=params, files={'file': ('data', chunk)},
                        timeout=(15, 100), allow_redirects=False)
    else:
        if method == 'precreate':
            params['clienttype'] = '0'
        r = client.post(XPAN, params=params, data=body, timeout=(15, 60),
                        headers={'User-Agent': 'netdisk;P2SP;3.0.20.80'}, allow_redirects=False)
    with r:
        _check(r.status_code == 200, r.status_code, method+' 请求未确认，停止')
        obj = r.json()
    _check(isinstance(obj, dict), 'format', '非预期响应')
    errno = obj.get('errno', 0 if chunk is not None else None)
    if type(errno) is not int or errno or obj.get('error_code'):
        code = errno or obj.get('error_code')
        raise DownloadError(code if type(code) is int else 'api', method+' 未确认，保留现场')
    return obj


def _absent(rows, path):
    return not any(row['path'].casefold() == path.casefold() for row in rows)


def _part(client, token, params, chunk, retries):
    # Only tmpfile for the same session, index and body, never precreate/create/move.
    for attempt in range(3):
        try:
            return _post(client,'upload',token,params,chunk)
        except (requests.ConnectionError, requests.Timeout) as exc:
            if isinstance(exc, requests.exceptions.SSLError) or attempt==2:
                raise
            retries.append(int(params['partseq']))
            print('unconfirmed part', params['partseq'], type(exc).__name__,
                  'retry',attempt+1,file=sys.stderr,flush=True)
            time.sleep(2**attempt)


def _match(rows, path, size, fid):
    hits = [r for r in rows if r['path'] == path]
    return (len(hits) == 1 and hits[0].get('isdir') in (0, '0') and
            int(hits[0]['size']) == size and int(hits[0]['fs_id']) == fid)


def send(src, dest, list_files, get_token, state=None, expected=None, *, progress=None):
    """Report only durable, pausable part boundaries, before create or move.

    A callback may raise to stop. Even the final part still needs publication.
    """
    source = Path(src).absolute()
    protector = None
    _check(progress is None or (state is not None and callable(progress)),
           'state', '进度回调需要持久断点')
    _remote(dest)
    for p in dest.split('/')[1:]:
        _name(p)
    if state is not None:
        state = Path(state)
        _check(state.is_absolute() and state != source and not state.name.endswith('.lock'),
               'state', '使用独立绝对路径保存断点')
        _name(state.name)
        lock = state.with_name(state.name + '.lock')
        _check(source != lock, 'state', '锁文件与源文件冲突')
        protector = StateProtector(LABEL, state, source, lock)
        _local_dir(state.parent, True)
        if os.path.lexists(lock):
            _regular(lock)
        guard = lock.open('a+b')
    else:
        guard = nullcontext()
    with guard as handle:
        if state:
            _regular(lock, handle)
            _lock(handle)
        return _send(source, dest, list_files, get_token, state, expected, protector, progress)


def _send(source, dest, list_files, get_token, state, expected, protector, progress):
    parent = dest.rpartition('/')[0] or '/'
    digest, blocks, size = _hash(source)
    _check(expected is None or digest == expected.lower(), 'sha256', '源摘要与预期不符')
    identity = dict(source=str(source), dest=dest, sha256=digest, size=size, part_size=PART)
    record = None
    if state and os.path.lexists(state):
        record = _read(state)
        _check(type(record.get('version')) is int and record['version'] == 2
               and type(record.get('committed')) is int and isinstance(record.get('sealed'),str),
               'state', '不支持的断点版本或格式')
        job = json.loads(protector.open(record['sealed']))
        _check(type(job.get('committed')) is int and job['identity'] == identity and record['committed'] == job['committed']
               and job['phase'] == record['phase'], 'state', '源文件、目标或断点不匹配')
    else:
        job = dict(identity=identity, nonce=uuid.uuid4().hex, committed=0, phase='new',
                   local_mtime=int(_regular(source).st_mtime_ns // 10**9))
    stage = parent.rstrip('/')+'/.bdpan-stage-'+job['nonce']
    start = job['committed']
    _check(0 <= start <= size and (start % PART == 0 or start == size),
           'state', '断点位置非法')

    def persist(phase):
        nonlocal record
        job['phase'] = phase
        if state:
            sealed = protector.seal(json.dumps(job, ensure_ascii=False).encode('utf-8'))
            record = _save(state, record, dict(version=2, phase=phase, committed=job['committed'],
                                               sealed=sealed))
            sync_parent(state)

    rows = list_files(parent)
    sent = 0
    retries = []
    def finish():
        return {'status':'uploaded', 'path':dest, 'bytes':size, 'sha256':digest,
                'verification':'metadata', 'content_verified':False,
                'resumed_from':start, 'transferred':sent, 'part_size':PART,
                'confirmed_parts':len(blocks), 'retried_parts':retries}
    if job['phase'] in ('moving','done'):
        _check(_absent(rows, stage) and _match(rows,dest,size,job['fid']),
               'uncertain', '上次提交未确认或目标已变，停止并核对暂存与目标')
        if job['phase'] != 'done':
            job.pop('session',None)
            persist('done')
        return finish()
    _check(_absent(rows,dest), 'exists', '目标已存在或重名，未覆盖，未确认内容')
    _check(job['phase'] != 'creating', 'uncertain', '上次合并结果未知，请核对暂存，禁止重复提交')
    common = dict(path=stage, size=str(size), isdir='0', rtype='0',
                  block_list=json.dumps(blocks, separators=(',',':')))
    # Older checkpoints did not provide local_mtime at precreate. Keep both calls consistent.
    if 'local_mtime' in job:
        _check(type(job['local_mtime']) is int, 'state', '上传断点的源时间无效')
        common['local_mtime'] = str(job['local_mtime'])
    token = get_token()
    with requests.Session() as client:
        client.trust_env = False
        if job['phase'] in ('new','parts'):
            _check(_absent(rows,stage), 'exists', '临时目标已存在，先核对')
        if job['phase'] == 'new':
            init = _post(client,'precreate',token,dict(common,autoinit='1'))
            kind = init.get('return_type')
            _check(isinstance(init.get('uploadid'),str) and init['uploadid'].strip()
                   and ('return_type' not in init or (type(kind) is int and kind == 1)),
                   'precreate', '未取得可核验的上传会话')
            job['session'] = init['uploadid']
            persist('parts')
        if job['phase'] == 'parts':
            if progress is not None:
                progress('parts', start, size)
            with source.open('rb') as f:
                _regular(source,f)
                f.seek(start)
                for i in range((start+PART-1)//PART,len(blocks)):
                    chunk = f.read(PART)
                    _check(hashlib.md5(chunk).hexdigest()==blocks[i], 'changed', '本地分片已变化')
                    resp = _part(client,token,
                                 dict(type='tmpfile',path=stage,uploadid=job['session'],partseq=str(i)),chunk,retries)
                    _check(str(resp.get('md5','')).lower()==blocks[i], 'md5', '分片回执校验失败')
                    sent += len(chunk)
                    job['committed'] += len(chunk)
                    persist('parts')
                    if progress is not None:
                        progress('parts', job['committed'], size)
                    else:
                        print('part',i,'confirmed',job['committed'],file=sys.stderr,flush=True)
            _check(job['committed']==size and _hash(source)[0]==digest, 'changed','源文件在上传期间发生变化')
            persist('creating')
            obj = _post(client,'create',token,dict(common,uploadid=job['session']))
            _check(obj.get('path')==stage and obj.get('size')==size and int(obj.get('fs_id',0))>0,
                   'create','暂存响应不完整，先核对')
            job['fid']=int(obj['fs_id'])
            job.pop('session',None)
            persist('ready')
    _check(job['phase']=='ready','state','上传状态异常')
    rows = list_files(parent)
    _check(_absent(rows,dest) and _match(rows,stage,size,job['fid']),
           'conflict', '已暂存，目标冲突或暂存未核实，未替换')
    persist('moving')
    moved = _move(stage,dest,get_token())
    _check(moved.get('status')=='moved','publish','未确认发布，请核对目录')
    rows = list_files(parent)
    _check(_absent(rows,stage) and _match(rows,dest,size,job['fid']),
           'publish','目标元数据不一致，先核对')
    persist('done')
    return finish()


def cli(argv, list_files, get_token):
    parser = argparse.ArgumentParser(prog='bdpan_enhanced.py '+argv[0])
    parser.add_argument('local')
    parser.add_argument('remote',help='必须提供网盘绝对路径，同名立即停止')
    parser.add_argument('--sha256')
    parser.add_argument('--state',type=Path,required=argv[0]=='resume-upload',
                        help='独立绝对路径，复用此参数恢复。Windows 使用 DPAPI，Linux 需配置 BDPAN_STATE_KEY_FILE。')
    args=parser.parse_args(argv[1:])
    try:
        dest=args.remote
        if dest.endswith('/'):
            dest+=Path(args.local).name
        out=send(args.local,dest,list_files,get_token,args.state,args.sha256)
        print(json.dumps(out,ensure_ascii=False))
        return 0
    except DownloadError as e:
        print(str(e),file=sys.stderr)
    except StateError as e:
        print('断点保护失败 (' + str(e) + ')。请用 doctor 检查 Windows DPAPI 或 Linux '
              'BDPAN_STATE_KEY_FILE，保留原断点并核对状态。', file=sys.stderr)
    except Exception as e:
        print('上传停止，保留现场，未确认前勿重复提交 ('+type(e).__name__+')',file=sys.stderr)
    return 1
