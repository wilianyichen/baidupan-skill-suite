#!/usr/bin/env python3
"""
百度网盘 bypy 命令行工具包装器
解决非交互模式下 token 读取问题
"""

import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from common.bdpan_runtime import (
    bypy_files,
    configure_runtime,
    prepare_bypy_config_dir,
    quiet_bypy,
    safe_error,
)

configure_runtime()


def load_bypy():
    try:
        from bypy import ByPy
    except ModuleNotFoundError:
        print("❌ 当前 Python 环境未安装 bypy")
        print("请先执行：pip install bypy")
        sys.exit(1)
    return ByPy


def new_copy_uploader(base):
    """Keep ByPy's app-relative paths but force newcopy at the final merge.

    In 1.8.9, _upload_file_slices passes overwrite even when upload was
    given newcopy. Do not change the library or other callers globally.
    """
    if not callable(getattr(base, "_combine_file", None)):
        raise RuntimeError("ByPy 分片接口不可用")

    class CopyUploader(base):
        def _combine_file(self, remotepath, ondup="newcopy"):
            return super()._combine_file(remotepath, ondup="newcopy")

    return CopyUploader


def prepare_bypy_token():
    try:
        config_dir = prepare_bypy_config_dir(__file__)
    except (OSError, RuntimeError) as exc:
        print(f"❌ 无法准备授权 ({safe_error(exc)})。请检查 BYPY_TOKEN_FILE 和用户配置目录")
        raise SystemExit(1) from None

    return config_dir

def main():
    if len(sys.argv) < 2 or sys.argv[1] in ("--help", "-h", "help"):
        print("用法：python bypy_cmd.py <command> [args...]")
        print("示例:")
        print("  python bypy_cmd.py info          - 查看网盘信息")
        print("  python bypy_cmd.py list /        - 列出根目录")
        print("  python bypy_cmd.py list -R /apps - 递归列出目录")
        return
    
    command = sys.argv[1]
    args = sys.argv[2:]
    
    try:
        config_dir = prepare_bypy_token()
        ByPy = load_bypy()
        if command == 'upload':
            bp = quiet_bypy(new_copy_uploader(ByPy), configdir=str(config_dir),
                            processes=1, verify=True)
        else:
            bp = quiet_bypy(ByPy, configdir=str(config_dir))
        
        if command == 'info':
            result = quiet_bypy(bp.info)
            if result == 0:
                print("✅ 网盘信息获取成功")
                quota = bp.jsonq[-1] if bp.jsonq else {}
                for key in ("quota", "used"):
                    if type(quota.get(key)) is int:
                        print(f"{key}: {quota[key]}")
            else:
                print("❌ 获取失败")
                raise SystemExit(1)
        
        elif command == 'list':
            path = next((arg for arg in args if arg not in ('-r', '-R')), '/')
            recursive = '-R' in args or '-r' in args
            if recursive:
                # 递归列出
                def list_tree(path='/', indent=0):
                    files = bypy_files(bp, path)
                    for f in files:
                        prefix = '  ' * indent
                        icon = '📁' if f.get('isdir') else '📄'
                        size = f.get('size', 0)
                        size_str = f" ({size/1024/1024:.1f}MB)" if size > 0 and not f.get('isdir') else ''
                        print(f"{prefix}{icon} {f['name']}{size_str}")
                        if f.get('isdir'):
                            list_tree(f"{path}/{f['name']}".replace('//', '/'), indent + 1)
                list_tree(path)
            else:
                files = bypy_files(bp, path)
                for f in files:
                    icon = '📁' if f.get('isdir') else '📄'
                    size = f.get('size', 0)
                    size_str = f" ({size/1024/1024:.1f}MB)" if size > 0 and not f.get('isdir') else ''
                    print(f"{icon} {f['name']}{size_str}")
        
        elif command == 'upload':
            if len(args) < 2:
                print("用法：upload <本地文件> <网盘路径>")
                sys.exit(1)
            local_file = args[0]
            remote_path = args[1]
            if not remote_path.strip() or not local_file.strip():
                raise ValueError("需要明确指定本地和网盘路径")
            result = quiet_bypy(bp.upload, local_file, remote_path, ondup="newcopy")
            if result == 0:
                print("ByPy 返回成功。已请求同名另存，请核对实际落点和内容。")
            else:
                print("❌ 上传失败")
                raise SystemExit(1)
        
        elif command == 'download':
            if len(args) < 2:
                print("用法：download <网盘路径> <本地路径>")
                sys.exit(1)
            remote_path = args[0]
            local_file = args[1]
            if not local_file.strip() or os.path.lexists(local_file):
                print("❌ 请指定尚不存在的本地下载目标")
                raise SystemExit(1)
            result = quiet_bypy(bp.download, remote_path, local_file)
            if result == 0:
                print(f"✅ 下载成功：{remote_path} → {local_file}")
            else:
                print("❌ 下载失败")
                raise SystemExit(1)
        
        elif command == 'search':
            if not args:
                print("用法：search <关键词>")
                sys.exit(1)
            keyword = args[0]
            result = quiet_bypy(bp.search, keyword)
            if result != 0:
                print("❌ 搜索失败")
                raise SystemExit(1)
            matches = bp.jsonq[-1].get("list", []) if bp.jsonq else []
            for item in matches:
                print(item.get("path", ""))

        else:
            print(f"❌ 未知命令：{command}")
            sys.exit(1)
    
    except (RuntimeError, OSError, ValueError, AttributeError) as e:
        print(f"❌ 错误：{safe_error(e)}")
        sys.exit(1)

if __name__ == '__main__':
    main()
