"""Local WorkBuddy disk cleanup runner. Requires Python 3.10+ on Windows."""
import argparse
import csv
import ctypes
from ctypes import wintypes
from collections import deque
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time
import uuid
from datetime import datetime

BASE = Path(__file__).resolve().parent


def storage_root(base=None):
    base = base or BASE
    workbuddy = base.parent.parent
    if base.parent.name.casefold() == "skills" and workbuddy.name.casefold() == ".workbuddy":
        return workbuddy / "disk-cleanup-data"
    return base


def run_roots(base=None):
    base = base or BASE
    return tuple(dict.fromkeys((storage_root(base) / "runs", base / "runs")))


def run_directory(run_id, base=None):
    roots = run_roots(base)
    return next((root / run_id for root in roots if (root / run_id / "run.json").is_file()),
                roots[0] / run_id)
DAY = 86400
REPARSE = 0x400
ACTIONS = {
    "recycle": "清空回收站",
    "recycle-review": "经 Windows 确认后清空回收站",
    "uninstall": "用应用的卸载入口处理",
    "migrate": "迁移到已核实的目标位置",
    "app-clean": "用应用的存储管理处理",
    "system": "打开相关 Windows 设置",
    # v1.6.0：应用数据默认保留；先查看再决定。
    "keep": "保留（本轮跳过）",
    "review": "建议先查看内容",
}


def timestamp():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def dump(path, value):
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def load(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


@contextmanager
def run_lock(directory):
    lock = directory / ".lock"
    try:
        with lock.open("x", encoding="utf-8") as handle:
            handle.write(timestamp())
    except FileExistsError as exc:
        raise ValueError("本次任务正在处理或上次处理中断，请先核对执行记录。") from exc
    try:
        yield
    finally:
        lock.unlink()


def is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & REPARSE)


def disk_rows():
    drives = ctypes.windll.kernel32.GetLogicalDrives()
    rows = []
    for i in range(26):
        drive = chr(65 + i)
        root = drive + ":\\"
        if drives & (1 << i) and ctypes.windll.kernel32.GetDriveTypeW(root) == 3:
            try:
                usage = shutil.disk_usage(root)
                rows.append({"disk": drive, "total": usage.total, "free": usage.free})
            except OSError as exc:
                rows.append({"disk": drive, "error": str(exc)})
    return rows


def sample(disks):
    return {"time": timestamp(), "volumes": [row for row in disk_rows() if row["disk"] in disks]}


def file_identity(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_nlink]


def ordinary_path(path):
    for part in (*reversed(path.parents), path):
        if is_link(part.lstat()):
            raise OSError(f"路径含重解析点：{part}")


# ---- 清理的兜底：优先回收站 + 删除清单 + 审计日志 ----

FO_DELETE = 3
FOF_SILENT = 0x0004
FOF_NOCONFIRMATION = 0x0010
FOF_ALLOWUNDO = 0x0040
FOF_NOCONFIRMMKDIR = 0x0200
FOF_NOERRORUI = 0x0400

# 超过这个体积不走回收站：回收站装不下时 Windows 会改为永久删除，
# 与其让系统悄悄换语义，不如我们主动永久删除并留下完整清单。
RECYCLE_MAX_BYTES = 5 * 1024 ** 3
MANIFEST_CHILD_LIMIT = 200
# v1.5.8：Windows 回收站对超长路径不可靠；超过该长度只做诊断，不擅自换成永久删除。
RECYCLE_PATH_LIMIT = 240
# v1.5.8：能力开关。任一置 False 即退回旧行为，便于灰度与回滚。
ENABLE_GAME_PATCH = True      # 游戏旧补丁：识别 + 受控清理（需样本验收）
ENABLE_CONTAINER_STORES = True  # Docker / Windows 容器 / WSL 存储盘点
ENABLE_CONTAINER_RESET = False  # 容器重置：默认关闭，仅在有已验证非交互入口时打开
ENABLE_APP_CONTENT = True     # v1.6.0：应用数据内容分级 + 下载目录细分


class SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT),
                ("pFrom", wintypes.LPCWSTR), ("pTo", wintypes.LPCWSTR),
                ("fFlags", ctypes.c_uint16), ("fAnyOperationsAborted", wintypes.BOOL),
                ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]


def move_to_recycle_bin(path):
    """把整个目录移入回收站（可在资源管理器按原位置还原）。

    只在路径不超长时尝试；任何失败都返回 False，由调用方降级为
    "永久删除 + 删除清单"，不会因为回收站不可用就静默跳过清理。
    """
    if os.name != "nt":
        return False
    source = str(Path(path).resolve())
    if not source or len(source) >= 259:
        return False
    buffer = ctypes.create_unicode_buffer(len(source) + 2)
    buffer.value = source
    operation = SHFILEOPSTRUCTW()
    operation.wFunc = FO_DELETE
    operation.pFrom = ctypes.cast(buffer, wintypes.LPCWSTR)
    operation.fFlags = (FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT
                        | FOF_NOERRORUI | FOF_NOCONFIRMMKDIR)
    try:
        code = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(operation))
    except (OSError, AttributeError):
        return False
    return code == 0 and not operation.fAnyOperationsAborted and not Path(source).exists()


def _safe_slug(text, limit=48):
    slug = re.sub(r'[\\/:*?"<>|\s]+', "_", str(text or "")).strip("._")
    return slug[:limit] or "item"


def _top_level_listing(path):
    """记录待删目录的顶层内容，作为"到底删了什么"的最小可追溯凭据。"""
    children, total, truncated = [], 0, False
    try:
        with os.scandir(path) as entries:
            for index, entry in enumerate(entries):
                if index >= MANIFEST_CHILD_LIMIT:
                    truncated = True
                    break
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    children.append({"name": entry.name, "error": str(exc)})
                    continue
                is_dir = stat.S_ISDIR(info.st_mode)
                size = 0 if is_dir else info.st_size
                total += size
                children.append({
                    "name": entry.name, "type": "dir" if is_dir else "file", "bytes": size,
                    "mtime": datetime.fromtimestamp(info.st_mtime).isoformat(timespec="seconds"),
                })
    except OSError as exc:
        children.append({"error": str(exc)})
    return children, total, truncated


def prepare_delete_manifest(run_dir, state, row, note=""):
    """删除前先把清单落盘：即使中途崩溃或事后有疑问，也能查到删了哪些内容。"""
    path = str(row.get("path") or "")
    children, total, truncated = _top_level_listing(path) if path else ([], 0, False)
    record = {
        "time": timestamp(), "runId": state.get("runId"),
        "path": path, "name": row.get("name"), "bytes": row.get("bytes") or 0,
        "topLevelCount": len(children), "topLevelBytes": total, "truncated": truncated,
        "children": children,
        "evidence": {"purpose": row.get("purpose"), "staleLevel": row.get("staleLevel"),
                     "oldVersion": bool(row.get("oldVersion")), "note": str(note)[:500]},
        "execution": {"phase": "prepared"},
    }
    folder = Path(run_dir) / "delete-manifests"
    folder.mkdir(parents=True, exist_ok=True)
    manifest = folder / (f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-"
                         f"{_safe_slug(Path(path).name)}.json")
    dump(manifest, record)
    return manifest


def finish_delete_manifest(manifest, method, result, note=""):
    """补齐执行结果，并追加一行审计日志（跨轮次可查，失败不影响清理本身）。"""
    try:
        record = load(manifest)
    except (OSError, ValueError):
        return
    record["execution"] = {"phase": "done", "method": method, "result": result,
                           "note": str(note)[:500], "time": timestamp()}
    try:
        dump(manifest, record)
        audit = storage_root() / "audit"
        audit.mkdir(parents=True, exist_ok=True)
        line = {key: record.get(key) for key in ("time", "runId", "path", "bytes")}
        line.update({"method": method, "result": result, "manifest": str(manifest)})
        with (audit / "deletions.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(line, ensure_ascii=False) + "\n")
    except OSError:
        pass


def walk_files(root):
    pending = deque([root])
    while pending:
        folder = pending.popleft()
        with os.scandir(folder) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                if is_link(info):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    pending.append(Path(entry.path))
                elif stat.S_ISREG(info.st_mode):
                    yield Path(entry.path), info


def basic_plan(disks):
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        return [], ["当前用户的 LOCALAPPDATA 不可用。"]
    candidates, notes = [], []
    if "#!sandbox." in local.casefold():
        return [], ["当前运行环境重定向了本地应用数据。基础清理需由 WorkBuddy 的本机用户会话运行。"]
    rules = [
        ("DirectX 着色器缓存", Path(local) / "D3DSCache", True, re.compile(r".+")),
        ("资源管理器缩略图缓存", Path(local) / "Microsoft/Windows/Explorer", False,
         re.compile(r"thumbcache_[a-z0-9_]+\.db", re.I)),
    ]
    cutoff = time.time() - 7 * DAY
    for name, root, recursive, match in rules:
        if root.drive[:1].upper() not in disks:
            continue
        try:
            ordinary_path(root)
            if recursive:
                entries = walk_files(root)
            else:
                entries = ((path, path.lstat()) for path in root.iterdir())
            for path, info in entries:
                if (stat.S_ISREG(info.st_mode) and not is_link(info) and info.st_nlink == 1
                        and info.st_size and info.st_mtime < cutoff and match.fullmatch(path.name)):
                    candidates.append((name, path, file_identity(info)))
        except FileNotFoundError:
            continue
        except OSError as exc:
            notes.append(f"{name}：{exc}")
    return candidates, notes


def remove_known_file(path, expected):
    """Validate and mark the opened file for deletion using the same Windows handle."""
    import msvcrt

    ordinary_path(path)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                          wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    open_file.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    set_info = kernel.SetFileInformationByHandle
    set_info.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    set_info.restype = wintypes.BOOL
    handle = open_file(str(path), 0x10080, 0x1, None, 3, 0, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY)
    except Exception:
        close(handle)
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or is_link(info) or file_identity(info) != expected:
            raise OSError("文件已变化，留到下轮排查。")
        disposition = wintypes.BOOL(True)
        if not set_info(handle, 4, ctypes.byref(disposition), ctypes.sizeof(disposition)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        os.close(fd)


def execute_basic(disks):
    planned, notes = basic_plan(disks)
    before = sample(disks)
    groups = {}
    for name, path, identity in planned:
        key = (path.drive[0].upper(), name)
        group = groups.setdefault(key, {"disk": key[0], "name": name, "done": 0,
                                        "removed": 0, "skipped": 0, "examples": []})
        try:
            remove_known_file(path, identity)
            group["done"] += 1
            group["removed"] += identity[2]
        except OSError as exc:
            group["skipped"] += 1
            if len(group["examples"]) < 5:
                group["examples"].append(f"{path.name}：{exc}")
    return {"before": before, "after": sample(disks), "groups": list(groups.values()), "notes": notes}


def add_entry(drive, path, info):
    directory = stat.S_ISDIR(info.st_mode)
    return {"id": uuid.uuid4().hex, "disk": drive, "path": str(path), "name": path.name,
            "bytes": 0 if directory else info.st_size,
            "coverage": "目录逻辑大小" if directory else "文件逻辑大小",
            "directory": directory, "links": 0, "errors": 0, "pending": directory}


def inspect_volume(drive, seconds, root=None):
    """扫描一个卷。seconds<=0 表示不限时，完整遍历到结束（真·全盘扫描）。"""
    rows, queue, warnings = [], deque(), []
    identities = set()
    deadline = time.monotonic() + seconds if seconds and seconds > 0 else None
    try:
        root = root or Path(drive + ":\\")
        ordinary_path(root)
        for path in root.iterdir():
            if deadline and time.monotonic() >= deadline:
                warnings.append("根目录项过多，已按扫描预算停止列举。")
                break
            try:
                info = path.lstat()
                if is_link(info) or path.name.casefold() == "$recycle.bin":
                    continue
                if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                    continue
                row = add_entry(drive, path, info)
                rows.append(row)
                if row["directory"]:
                    queue.append((row, deque([path])))
                elif info.st_nlink > 1:
                    key = (info.st_dev, info.st_ino)
                    if key in identities:
                        row["bytes"] = 0
                        row["links"] += 1
                    identities.add(key)
            except OSError as exc:
                warnings.append(f"{path}：{exc}")
    except OSError as exc:
        warnings.append(str(exc))
    while queue and (deadline is None or time.monotonic() < deadline):
        row, pending = queue.popleft()
        path = pending.popleft()
        try:
            ordinary_path(path)
            with os.scandir(path) as entries:
                for entry in entries:
                    if deadline and time.monotonic() >= deadline:
                        row["interrupted"] = True
                        break
                    try:
                        info = entry.stat(follow_symlinks=False)
                        if is_link(info):
                            row["links"] += 1
                        elif stat.S_ISDIR(info.st_mode):
                            pending.append(Path(entry.path))
                        elif stat.S_ISREG(info.st_mode):
                            if info.st_nlink > 1:
                                key = (info.st_dev, info.st_ino)
                                if key in identities:
                                    row["links"] += 1
                                    continue
                                identities.add(key)
                            row["bytes"] += info.st_size
                    except OSError:
                        row["errors"] += 1
        except OSError:
            row["errors"] += 1
        if pending:
            queue.append((row, pending))
        else:
            row["pending"] = bool(row.pop("interrupted", False))
    return rows, warnings


def query_native_recycle(drive):
    class QueryInfo(ctypes.Structure):
        _pack_ = 8
        _fields_ = [("cbSize", wintypes.DWORD), ("size", ctypes.c_longlong),
                    ("items", ctypes.c_longlong)]

    query = ctypes.windll.shell32.SHQueryRecycleBinW
    query.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(QueryInfo)]
    query.restype = ctypes.c_long
    info = QueryInfo()
    info.cbSize = ctypes.sizeof(info)
    status = query(drive + ":\\", ctypes.byref(info))
    if status < 0:
        raise OSError(f"Windows 回收站查询返回 0x{status & 0xffffffff:08x}")
    return {"bytes": info.size, "count": info.items}


def recycle_bin(drive):
    try:
        result = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()),
                                 "--native-recycle-query", drive], capture_output=True,
                                text=True, encoding="utf-8", timeout=8, check=False)
    except subprocess.TimeoutExpired as exc:
        raise OSError("Windows 回收站查询超时。") from exc
    if result.returncode:
        raise OSError(result.stderr.strip() or "Windows 回收站查询不可用。")
    return json.loads(result.stdout)


def empty_recycle(drive):
    empty = ctypes.windll.shell32.SHEmptyRecycleBinW
    empty.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.DWORD]
    empty.restype = ctypes.c_long
    status = empty(None, drive + ":\\", 7)
    if status < 0:
        raise OSError(f"Windows 回收站操作返回 0x{status & 0xffffffff:08x}")


def recycle_inventory(drive, sid, *, read_metadata=False):
    folder = Path(drive + ":\\$Recycle.Bin") / sid
    ordinary_path(folder)
    names = []
    item_count = 0
    recorded_bytes = 0
    deadline = time.monotonic() + (3 if read_metadata else 20)
    with os.scandir(folder) as entries:
        for path in entries:
            if time.monotonic() >= deadline:
                if read_metadata:
                    return None, item_count, recorded_bytes
                raise OSError("回收站明细核验未完成。")
            prefix = path.name[:2].upper()
            if prefix not in ("$I", "$R"):
                continue
            info = path.stat(follow_symlinks=False)
            if not read_metadata:
                if prefix == "$I":
                    item_count += 1
                names.append((path.name, *file_identity(info)))
            elif prefix == "$I" and stat.S_ISREG(info.st_mode) and not is_link(info):
                with open(path.path, "rb") as handle:
                    header = handle.read(16)
                if len(header) == 16 and int.from_bytes(header[:8], "little") in (1, 2):
                    item_count += 1
                    recorded_bytes += int.from_bytes(header[8:16], "little")
    content = json.dumps([sid, sorted(names)], ensure_ascii=False).encode()
    return hashlib.sha256(content).hexdigest(), item_count, recorded_bytes


def account_sid():
    output = subprocess.check_output(["whoami.exe", "/user", "/fo", "csv", "/nh"], text=True,
                                     errors="replace")
    sid = next(csv.reader(output.strip().splitlines()))[-1]
    if not re.fullmatch(r"S-\d+(?:-\d+)+", sid):
        raise OSError("无法识别当前用户的回收站范围。")
    return sid


def recycle_review(row):
    return {"id": row["id"], "action": "recycle-review", "estimate": None,
            "recommendation": "请在 Windows 回收站按原位置查看本盘内容。核实范围后处理。",
            "impact": "清空后，文件无法从回收站还原。",
            "target": f"在资源管理器的回收站里核实原位置为 {row['disk']} 盘的项目，仅处理该盘的内容。"}


def deep_scan(disks, seconds):
    found, proposed, warnings = [], [], []
    for disk in disks:
        rows, errors = inspect_volume(disk, seconds)
        found.extend(rows)
        warnings.extend(errors)
        try:
            info = recycle_bin(disk)
        except OSError as exc:
            warnings.append(f"{disk} 盘回收站：{exc}")
            try:
                fingerprint, item_count, recorded_bytes = recycle_inventory(disk, account_sid(), read_metadata=True)
                row = {"id": uuid.uuid4().hex, "disk": disk, "name": "回收站",
                       "path": disk + ":\\$Recycle.Bin", "bytes": recorded_bytes,
                       "coverage": f"当前用户的回收站元数据 · 已读 {item_count} 项 · 等待系统核实",
                       "errors": 0, "links": 0, "pending": fingerprint is None}
                found.append(row)
                if item_count:
                    proposed.append(recycle_review(row))
            except (OSError, subprocess.SubprocessError) as read_error:
                warnings.append(f"{disk} 盘回收站元数据不可读：{read_error}")
            continue
        row = {"id": uuid.uuid4().hex, "disk": disk, "name": "回收站", "path": disk + ":\\$Recycle.Bin",
               "bytes": info["bytes"], "coverage": f"Windows 读数 · {info['count']} 项",
               "errors": 0, "links": 0, "pending": False}
        found.append(row)
        if not info["count"]:
            continue
        try:
            fingerprint, count, _ = recycle_inventory(disk, account_sid())
            if count != info["count"]:
                raise OSError("系统条目数与当前用户条目数不一致，请在回收站里核实。")
            row["fingerprint"] = fingerprint
        except (OSError, subprocess.SubprocessError) as exc:
            warnings.append(f"{disk} 盘回收站待核实：{exc}")
            proposed.append(recycle_review(row))
            continue
        proposed.append({"id": row["id"], "action": "recycle", "estimate": info["bytes"],
                         "observed": info, "recommendation": "先查看有无需要还原的文件。确认都不再需要后清空。",
                         "impact": "清空此盘当前用户的回收站后，内容无法从回收站还原。"})
    proposed.sort(key=lambda item: -(item["estimate"] or 0))
    return sorted(found, key=lambda row: (row["disk"], -row["bytes"])), proposed, warnings


SYSTEM_TOP = {"windows", "program files", "program files (x86)", "programdata",
              "$recycle.bin", "system volume information", "$winreagent", "$sysreset",
              "recovery", "boot", "efi", "documents and settings", "$windows.~bt",
              "$windows.~ws", "perflogs"}
USER_DIRS = {"downloads", "documents", "desktop", "pictures", "videos", "music",
             "onedrive", "下载", "文档", "桌面", "图片", "视频", "音乐"}
BIG_FILE_EXT = {".iso", ".img", ".zip", ".rar", ".7z", ".tar", ".gz", ".xz",
                ".mp4", ".mkv", ".mov", ".avi", ".wmv", ".flv", ".vhd", ".vhdx",
                ".vmdk", ".vdi", ".mdf", ".bak", ".dmp"}
# 英文目录/文件名 → 中文含义。用于页面直接解释"这是什么"，避免用户只看到一堆英文。
# 键统一小写匹配；同一名字在不同语境下含义相近，取最通用的解释。
NAME_GLOSSARY = {
    # 系统与用户目录
    "windows": "Windows 系统目录（系统核心文件，不能搬）",
    "users": "用户账户目录（每个账户的桌面/文档/应用数据都在这里）",
    "program files": "64 位软件安装目录（搬走软件会打不开）",
    "program files (x86)": "32 位软件安装目录（搬走软件会打不开）",
    "programdata": "程序公共数据目录（多个软件共用的配置与缓存）",
    "system volume information": "系统卷信息（还原点与索引，系统专用）",
    "$recycle.bin": "回收站（删除的文件先放这里）",
    "$winreagent": "Windows 更新残留（更新后遗留的临时文件）",
    "recovery": "系统恢复分区数据",
    "perflogs": "性能日志（系统性能记录）",
    "pagefile.sys": "虚拟内存文件（内存不够时系统用它顶替）",
    "swapfile.sys": "交换文件（配合虚拟内存的辅助文件）",
    "hiberfil.sys": "休眠文件（保存休眠时的内存状态）",
    "appdata": "应用数据（软件保存的配置、缓存和用户数据）",
    "local": "本地应用数据（只在本机用，通常最大）",
    "roaming": "漫游应用数据（可随账户同步）",
    "locallow": "低权限应用数据（旧程序常用）",
    "temp": "临时文件（可安全清理）",
    "tmp": "临时文件（可安全清理）",
    "cache": "缓存（应用可重建，通常可清）",
    "caches": "缓存（应用可重建，通常可清）",
    "logs": "日志文件（运行记录，一般可清）",
    "log": "日志文件（运行记录，一般可清）",
    "backup": "备份数据",
    "backups": "备份数据",
    "downloads": "下载（浏览器/软件下载的文件）",
    "documents": "文档",
    "desktop": "桌面",
    "pictures": "图片",
    "videos": "视频",
    "music": "音乐",
    "onedrive": "OneDrive 云同步目录",
    "public": "公共账户目录（所有用户共享）",
    "default": "系统默认用户模板",
    # 开发相关
    "node_modules": "Node.js 依赖包（可删，重新 npm install 会重建）",
    ".git": "Git 版本库（删了会丢失提交历史）",
    ".svn": "SVN 版本库",
    "dist": "构建产物（可删，重新构建会生成）",
    "build": "构建产物（可删，重新构建会生成）",
    "out": "输出目录（编译/构建结果）",
    "outputs": "输出目录（生成的结果文件）",
    "target": "编译产物（Rust/Java 等构建输出）",
    "bin": "可执行程序目录",
    "obj": "编译中间文件（可删，会重新生成）",
    "src": "源代码目录",
    "source": "源代码目录",
    "lib": "依赖库目录",
    "vendor": "第三方依赖（项目自带的外部库）",
    "assets": "静态资源（图片/字体/样式等）",
    "static": "静态资源（不随程序变化的前端文件）",
    "frontend": "前端代码（页面与交互）",
    "backend": "后端代码（服务端逻辑）",
    "fixtures": "测试固定数据（单元测试用的样本）",
    "tests": "测试代码",
    "test": "测试代码/测试数据",
    "spec": "测试用例",
    "docs": "文档",
    "scripts": "脚本（自动化命令）",
    "config": "配置文件",
    "settings": "设置文件",
    "data": "数据文件（程序运行的数据）",
    "db": "数据库文件",
    "database": "数据库文件",
    "session": "会话数据（登录状态等临时信息）",
    "pending": "待处理数据（尚未完成的队列）",
    "installer.exe": "安装程序（装完可删）",
    "installer": "安装程序（装完可删）",
    "msi": "Windows 安装包（装完可删）",
    "exe": "可执行程序",
    "python": "Python 运行环境",
    "pip": "Python 包管理器缓存（可清，会重新下载）",
    "venv": "Python 虚拟环境（可删重建）",
    ".venv": "Python 虚拟环境（可删重建）",
    "mingw64": "MinGW 编译工具链（C/C++ 编译器）",
    "cmake": "CMake 构建工具文件",
    "gradle": "Gradle 构建缓存（可清，会重新下载）",
    "maven": "Maven 依赖缓存（可清，会重新下载）",
    "npm": "npm 包缓存（可清，会重新下载）",
    "npm-cache": "npm 包缓存（可清，会重新下载）",
    "yarn": "Yarn 包缓存（可清，会重新下载）",
    "pnpm": "pnpm 包缓存（可清，会重新下载）",
    "cargo": "Rust 包缓存（可清，会重新下载）",
    "rustup": "Rust 工具链",
    "nuget": "NuGet 包缓存（.NET）",
    # 常见应用/厂商
    "microsoft": "微软（Office/Edge/VS 等微软软件的数据）",
    "nvidia": "NVIDIA 显卡驱动与缓存",
    "tencent": "腾讯（QQ/微信/游戏等数据）",
    "steam": "Steam 客户端（游戏平台；游戏本体在 steamapps 里，单独计算）",
    "epic games": "Epic 游戏平台",
    "doubao": "豆包（字节跳动 AI 助手）",
    "kingsoft": "金山（WPS 等办公软件）",
    "quark": "夸克（浏览器/网盘）",
    "quarkclouddrive": "夸克网盘",
    "codex": "Codex（AI 编程工具）",
    "zcode": "ZCode（AI 编程工具）",
    "trae cn": "Trae 国内版（AI 编程工具）",
    "wemeet": "腾讯会议",
    "edge": "Microsoft Edge 浏览器",
    "docker": "Docker 容器数据（镜像与容器，可清理无用镜像）",
    "user data": "用户数据（软件保存的个人数据）",
    "msi center": "微星 MSI Center（主板/笔记本控制软件）",
    "soft": "软件目录",
    "program": "程序目录",
    "programs": "程序目录",
    "app": "应用目录",
    "apps": "应用目录",
    "tools": "工具软件目录",
    "utils": "工具软件目录",
    "plugins": "插件目录",
    "extensions": "扩展插件",
    "skins": "皮肤/主题",
    "themes": "主题",
    "fonts": "字体文件",
    "driver": "驱动程序",
    "drivers": "驱动程序",
    "update": "更新包（安装后一般可删）",
    "updates": "更新包（安装后一般可删）",
    "installer_download": "安装包下载目录",
    "temp files": "临时文件（可安全清理）",
    "inetpub": "IIS 网站根目录（Windows 自带的 Web 服务）",
    "onedrivetemp": "OneDrive 临时文件（同步中的缓存）",
    "swdist": "Windows 分发包数据",
    "assembly": ".NET 程序集缓存",
    "catroot": "驱动签名目录（系统专用的数字签名库）",
    "driverstore": "驱动仓库（系统安装过的所有驱动）",
    "winsxs": "组件存储（系统更新留下的旧版本组件）",
    "syswow64": "32 位兼容层（让 32 位程序能在 64 位系统跑）",
    "system32": "系统核心程序（不能动）",
    "servicing": "系统维护组件",
    "winevt": "Windows 事件日志",
    "softwaredistribution": "Windows 更新缓存（可清理）",
    "deliveryoptimization": "更新分发缓存（可清理）",
    "prefetch": "预读文件（加速程序启动，可清）",
    "crashdumps": "崩溃转储（程序崩溃时的记录，可清）",
    "wer": "错误报告缓存（可清）",
    "explorer": "资源管理器缓存（缩略图/图标）",
    "d3dscache": "DirectX 着色器缓存（可清，会重建）",
    # 常见软件（英文名 → 中文说明）
    "qq": "QQ（腾讯即时通讯）",
    "qqnt": "QQ NT 版（新版 QQ 客户端）",
    "weixin": "微信（腾讯）",
    "xwechat": "微信新版客户端数据",
    "xwechat_files": "微信聊天文件与图片",
    "wps": "WPS Office（金山办公）",
    "wps office": "WPS Office（金山办公）",
    "chrome": "Google Chrome 浏览器",
    "google": "Google（Chrome/更新器等）",
    "googleupdater": "Chrome 更新程序缓存",
    "edgecore": "Edge 浏览器内核",
    "edgeupdate": "Edge 更新程序缓存",
    "edgewebview": "Edge WebView（内嵌网页组件）",
    "obsidian": "Obsidian 笔记软件",
    "workbuddy": "WorkBuddy（当前这个 AI 助手）",
    "codebuddy cn": "CodeBuddy 国内版（AI 编程工具）",
    "qoder cn": "Qoder 国内版（AI 编程工具）",
    "qodercn": "Qoder 国内版（AI 编程工具）",
    "comate": "Comate（百度 AI 编程助手）",
    "dify": "Dify（AI 应用开发平台）",
    "openai": "OpenAI（Codex 等工具）",
    "qianwen": "通义千问",
    "qianwenapp": "通义千问客户端",
    "minimax code": "MiniMax Code（AI 编程工具）",
    "baidunetdisk": "百度网盘",
    "telegram desktop": "Telegram 桌面版",
    "sharex": "ShareX（截图/录屏工具）",
    "dockerdesktop": "Docker Desktop（容器工具）",
    "epicgameslauncher": "Epic 游戏启动器",
    "epic online services": "Epic 在线服务组件",
    "steamapps": "Steam 游戏安装目录",
    "launcher": "启动器",
    "saved": "存档（游戏/软件保存的进度）",
    "game": "游戏数据",
    "patch": "补丁/更新文件",
    "tool": "工具",
    "package": "软件包",
    "wsl": "Windows 子系统 Linux（WSL）",
    "wslsettings": "WSL 设置",
    "ollama": "Ollama（本地大模型运行工具）",
    "comfyui": "ComfyUI（AI 绘图工作流）",
    "comfyui_windows_portable_nvidia_cu126.7z": "ComfyUI 便携版压缩包（可删或移走）",
    "ffmpeg": "FFmpeg（音视频处理工具）",
    "node": "Node.js 运行环境",
    "git": "Git 版本控制工具",
    "powershell": "PowerShell（命令行工具）",
    "openssl-win64": "OpenSSL 加密库",
    "libreoffice": "LibreOffice 办公套件",
    "dotnet": ".NET 运行环境",
    "microsoft visual studio": "Visual Studio 开发工具",
    "visualstudio": "Visual Studio 开发工具",
    "windows kits": "Windows SDK 开发工具包",
    "windows defender": "Windows Defender 杀毒组件",
    "windows defender advanced threat protection": "Windows Defender 高级威胁防护",
    "systemapps": "系统应用（Windows 自带）",
    "systemresources": "系统资源文件（不能删）",
    "package cache": "安装包缓存（VS/系统安装器留下，可清）",
    "administrator": "管理员账户目录",
    "dnf": "DNF 游戏（地下城与勇士）",
    "naraka": "永劫无间（游戏）",
    "qqspeed_launcher": "QQ飞车启动器",
    "shaders": "着色器（游戏图形渲染缓存）",
    "sounds": "音效文件",
    "userdata": "用户数据",
    "releasephysx27": "PhysX 物理引擎运行库",
    "releasephysx27_64": "PhysX 物理引擎运行库（64 位）",
    "archives": "归档（备份/历史版本）",
    "sub": "字幕文件",
    "coldstart": "冷启动数据（首次启动的初始化文件）",
    "evidence": "证据/记录数据",
    "rc1-delivery": "候选发布交付物",
    "test-deploy": "测试部署",
    "sandbox": "沙盒（隔离测试环境）",
    "hub": "中心仓库",
    "shared": "共享数据",
    "share": "共享数据",
    "accounts": "账户信息",
    "toolchain": "工具链",
    "webstorage": "网页存储数据",
    "cacheddata": "缓存数据",
    "modulardata": "模块数据",
    "partitions": "分区数据",
    "htmlcache": "网页缓存",
    "screenshots": "截图",
    "binaries": "二进制程序文件",
    "blobs": "二进制大对象（缓存/存储块）",
    "projects": "项目目录",
    "traces": "追踪记录（调试/性能日志）",
    "huggingface": "HuggingFace 模型缓存",
    "pypoetry": "Poetry（Python 依赖管理）缓存",
    "uv": "uv（Python 包管理器）缓存",
    ".pnpm-store": "pnpm 包缓存（可清，会重新下载）",
    "packages": "软件包目录",
    ".qq_dl_tmp": "QQ 下载临时文件（可清）",
    "system.vhd": "系统虚拟硬盘文件",
    "data1.vfs": "游戏数据包",
    "res.vfs": "游戏资源包",
}
# 文件后缀的通用中文解释（目录名里带后缀时兜底说明）
EXT_GLOSSARY = {
    ".dll": "动态链接库（程序运行需要的组件）",
    ".exe": "可执行程序",
    ".sys": "系统驱动文件",
    ".log": "日志文件（运行记录）",
    ".tmp": "临时文件（一般可删）",
    ".dat": "数据文件（程序私有格式）",
    ".db": "数据库文件",
    ".bak": "备份文件",
    ".dmp": "崩溃转储（可删）",
    ".iso": "光盘镜像文件（可删除或移走）",
    ".zip": "压缩包",
    ".rar": "压缩包",
    ".msi": "Windows 安装包",
    ".marker": "分区标记文件（系统用于识别分区）",
}


# 「为什么不在这里直接清」：按应用给出具体原因，避免用户以为工具偷懒。
# 键为 APP_TABLE/用途标签里出现的中文名片段，取不到时用 DEFAULT_WHY。
WHY_NOT_DIRECT = {
    "微信": "微信的图片、视频和文件由应用独占管理，直接删目录会让聊天记录里的内容显示损坏。请用微信「设置 → 存储空间」清理。",
    "WeChat": "微信的图片、视频和文件由应用独占管理，直接删目录会让聊天记录损坏。请在微信内清理。",
    "QQ": "QQ 的聊天记录与接收文件同理，请在 QQ 设置里清理，否则历史消息里的图片会打不开。",
    "WPS": "自动备份和云文档缓存删掉后，未保存的文档无法恢复。请用 WPS 内的清理入口。",
    "豆包": "清缓存不影响账号；但要保留聊天记录，请先在应用内确认已云同步。",
    "Doubao": "清缓存不影响账号；但要保留聊天记录，请先在应用内确认已云同步。",
    "HuggingFace": "模型权重删掉后，下次运行会重新下载，需要网络和等待时间。",
    "huggingface": "模型权重删掉后，下次运行会重新下载，需要网络和等待时间。",
    "Docker": "容器和镜像由 Docker 自己管理，直接删会让容器无法启动。请用 docker system prune 清理。",
    "Edge": "浏览器配置与历史记录混在同一目录，直接删会丢书签。请在浏览器内清理缓存。",
    "Chrome": "浏览器配置与历史记录混在同一目录，直接删会丢书签。请在浏览器内清理缓存。",
    "Steam": "游戏本体与存档由 Steam 管理，请在客户端里卸载或移动安装目录。",
    "NVIDIA": "显卡驱动的着色器缓存由驱动管理，删了会重建；不建议手工处理。",
    "腾讯会议": "会议录制与本地缓存混合存放，请在应用内清理以免丢录制。",
    "企业微信": "企业微信的聊天文件与审批附件由服务端同步，请在应用内清理。",
    "通义千问": "清缓存不影响账号对话；如要保留本地记录请先在应用内确认同步。",
    "Qianwen": "清缓存不影响账号对话；如要保留本地记录请先在应用内确认同步。",
}
DEFAULT_WHY = ("该目录由应用自己管理，工具直接删可能让应用找不到数据或丢历史记录。"
               "建议在应用设置里清理缓存，或先备份再处理。")


def is_container_path(path):
    """是否为"容器目录"：盘根、或 C:\\Users\\<用户名> 这类应下钻而非整体处理的目录。"""
    parts = [p for p in str(path or "").replace("/", "\\").split("\\") if p]
    if len(parts) < 2:
        return True
    if len(parts) == 3 and parts[1].casefold() == "users":
        return True
    return False


def why_not_direct(label, name=""):
    """给出"为什么不在这里直接清理"的具体原因。"""
    for key, text in WHY_NOT_DIRECT.items():
        hay = f"{label or ''} {name or ''}"
        if key and key.casefold() in hay.casefold():
            return text
    return DEFAULT_WHY


def zh_name(name):
    """给英文目录/文件名一个中文解释；中文名或未收录的返回空串。"""
    key = str(name or "").strip().casefold()
    if not key:
        return ""
    if key in NAME_GLOSSARY:
        return NAME_GLOSSARY[key]
    # 去掉扩展名再试一次（installer.exe → installer）
    stem, dot, ext = key.rpartition(".")
    if dot and stem and stem in NAME_GLOSSARY:
        return NAME_GLOSSARY[stem]
    # 仍未收录：按文件后缀给通用解释，至少让人知道这是什么东西
    if dot:
        suffix = "." + ext
        if suffix in EXT_GLOSSARY:
            return EXT_GLOSSARY[suffix]
    return ""


USER_MIN = 256 * 1024 ** 2
FOLDER_MIN = 200 * 1024 ** 2
# 生成"待你决定"建议的最小体积：深度下钻能看到所有 ≥200MB 的目录，
# 但小于 1GB 的零碎项不值得单独搬迁，只在"全部发现"展示，避免决策页被几百条小项淹没。
PROPOSAL_MIN = 1024 ** 3
CACHE_PROPOSAL_MIN = 64 * 1024 ** 2
# 应用识别表：键为路径中出现的目录名片段（小写），值为展示名。
# 命中后该类目录判定为 migrate-app，提示搬迁后需在应用内改存储位置。
APP_TABLE = {
    # 腾讯系
    "wegame": "WeGame", "tencent": "腾讯", "qq": "QQ", "tim": "TIM",
    "qq飞车": "QQ飞车", "qq游戏": "QQ游戏", "wechat": "微信", "微信": "微信",
    "xwechat": "微信", "wechat files": "微信文件", "xwechat_files": "微信文件",
    "wechatfiles": "微信文件", "tencent files": "QQ/微信文件", "mobilefile": "手机文件",
    "qqmusic": "QQ音乐", "qqlive": "腾讯视频", "tencent meeting": "腾讯会议",
    "wemeet": "腾讯会议", "企业微信": "企业微信", "wecom": "企业微信", "wxwork": "企业微信",
    # 游戏平台与游戏
    "steam": "Steam", "steamapps": "Steam", "epic": "Epic Games", "origin": "Origin",
    "battle.net": "暴雪战网", "blizzard": "暴雪战网", "riot": "拳头游戏", "gog galaxy": "GOG",
    "ubisoft": "育碧", "honkai": "米哈游（崩坏/星穹铁道）", "genshin": "原神",
    "yuanshen": "原神", "mihoyo": "米哈游", "hoyoverse": "米哈游", "star rail": "星穹铁道",
    "naraka": "永劫无间", "netease": "网易游戏", "网易": "网易游戏",
    "bilibili": "哔哩哔哩", "bili": "哔哩哔哩", "mihoyo launcher": "米哈游启动器",
    # 办公 / 通讯 / AI
    "dingtalk": "钉钉", "钉钉": "钉钉", "feishu": "飞书", "lark": "飞书", "飞书": "飞书",
    "workbuddy": "WorkBuddy", ".workbuddy": "WorkBuddy", "slack": "Slack",
    "discord": "Discord", "telegram": "Telegram", "outlook": "Outlook",
    "doubao": "豆包", "豆包": "豆包", "qianwen": "通义千问", "通义千问": "通义千问",
    "tongyi": "通义千问", "huggingface": "Hugging Face", "cursor": "Cursor",
    "windsurf": "Windsurf", "trae": "Trae", "claude": "Claude",
    "microsoft office": "Office", "office": "Office", "wps": "WPS Office", "kingsoft": "WPS Office",
    "adobe": "Adobe", "autodesk": "Autodesk", "notion": "Notion", "obsidian": "Obsidian",
    # 浏览器
    "chrome": "Chrome", "google": "Google", "microsoft edge": "Edge", "edge": "Edge",
    "firefox": "Firefox", "chromium": "Chromium", "opera": "Opera", "360browser": "360浏览器",
    # 开发工具 / 运行时
    "jetbrains": "JetBrains", "intellij": "IntelliJ IDEA", "pycharm": "PyCharm",
    "webstorm": "WebStorm", "goland": "GoLand", "vscode": "VS Code",
    "visual studio code": "VS Code", "visual studio": "Visual Studio",
    "nodejs": "Node.js", "npm": "npm", "yarn": "Yarn", "pnpm": "pnpm",
    "cargo": "Rust", "rustup": "Rust", "rust": "Rust", "python": "Python",
    "pip": "pip", "conda": "Conda", "anaconda": "Anaconda", "docker": "Docker",
    "vmware": "VMware", "virtualbox": "VirtualBox", "android": "Android SDK",
    "gradle": "Gradle", "maven": "Maven", "xcode": "Xcode", "git": "Git",
    # 影音 / 云盘 / 下载
    "cloudmusic": "网易云音乐", "网易云": "网易云音乐", "spotify": "Spotify",
    "iqiyi": "爱奇艺", "youku": "优酷", "kugou": "酷狗音乐", "kuwo": "酷我音乐",
    "baidunetdisk": "百度网盘", "baidu": "百度网盘", "aliyun": "阿里云盘",
    "dropbox": "Dropbox", "onedrive": "OneDrive", "google drive": "Google Drive",
    "xunlei": "迅雷", "thunder": "迅雷", "qbittorrent": "qBittorrent",
}
# 缓存目录名片段：命中判定为 cache，只给"用应用内清理"建议，绝不自动删除。
CACHE_HINTS = {
    "temp": "临时文件", "tmp": "临时文件", "cache": "缓存", "caches": "缓存",
    "cachestorage": "缓存", "code cache": "编译缓存", "gpucache": "GPU 缓存",
    "shadercache": "着色器缓存", "crashpad": "崩溃报告", "crashes": "崩溃报告",
    "npm-cache": "npm 缓存", "_cacache": "npm 缓存", "pip-cache": "pip 缓存",
    "__pycache__": "Python 缓存", "thumbcache": "缩略图缓存", "derivatedata": "派生数据",
    "gpu cache": "GPU 缓存", "cache2": "浏览器磁盘缓存",
    # v1.5.8：按"所属应用 + 路径结构"补充的有证据缓存（只在应用数据区生效）。
    "dxcache": "DirectX 着色器缓存", "glcache": "OpenGL 着色器缓存",
    "uv-cache": "uv 包缓存", "uvcache": "uv 包缓存",
}
# v1.5.8：子串匹配的缓存目录名（更新器下载残留等），必须同时位于应用数据区。
CACHE_TOKENS = ("-updater", "updater-", "update_download", "update download")
# 这些名字太通用，只在"应用数据区 + 无项目特征"时才认定为缓存，避免把用户自建项目当成缓存。
CACHE_RISKY_NAMES = {"uv", "electron", "browsers", "cache"}
PROJECT_MARKERS = ("package.json", ".git", "pyproject.toml", "Cargo.toml", "go.mod")
# 用户主目录下需重点下钻的应用数据目录（这些通常不在 AppData 内）。
USER_APP_DIRS = ("wechat files", "xwechat_files", "tencent files", "downloads",
                 "documents", "desktop", "pictures", "videos", "music", "onedrive",
                 ".workbuddy", ".vscode", ".gradle", ".m2", ".npm", ".cache")
MIGRATION_ROOT = "磁盘清理迁移"

# ── 目录用途识别：靠子目录特征标记与目录自身命名，判断一个大目录"大概是做啥的" ──
# 每项：(标记名, 展示用途)。命中任一即认定用途；可多重命中。
PURPOSE_MARKERS = {
    ".git": "Git 代码仓库", ".obsidian": "Obsidian 笔记库", ".workbuddy": "WorkBuddy 工作区",
    ".vscode": "VS Code 工作区", ".idea": "JetBrains 项目",
    "package.json": "Node 项目", "node_modules": "Node 依赖",
    "venv": "Python 虚拟环境", ".venv": "Python 虚拟环境",
    "pyproject.toml": "Python 项目", "requirements.txt": "Python 项目",
    "Cargo.toml": "Rust 项目", "go.mod": "Go 项目",
    "dist": "构建产物", "build": "构建产物", "target": "编译产物",
    "backup": "备份数据", "backup-040-data": "备份数据",
}

# 目录名本身能透露的用途（子串匹配，小写）。
PURPOSE_NAME_HINTS = (
    ("下载", "下载/暂存"), ("download", "下载/暂存"), ("卡拉米", "下载/暂存"),
    ("备份", "备份数据"), ("backup", "备份数据"), ("history", "历史归档"),
    ("视频", "视频工程"), ("video", "视频工程"), ("vedio", "视频工程"),
    ("wiki", "知识库"), ("知识", "知识库"), ("obsidian", "笔记库"),
    ("workspace", "开发工作区"), ("lab", "实验项目"), ("test", "测试项目"),
    ("candidate", "测试项目"), ("总库", "资料总库"),
)


def _dir_mtime(path):
    """目录最后修改时间（YYYY-MM-DD），读取失败返回空串。"""
    try:
        import datetime as _dt
        return _dt.datetime.fromtimestamp(Path(path).stat().st_mtime).strftime("%Y-%m-%d")
    except OSError:
        return ""


def purpose_of(path, *, deep=True):
    """识别一个目录的用途。返回 (用途标签, 依据)。只读顶层与少量子层，不递归全树。"""
    p = Path(path)
    tags, evidence = [], []
    name = p.name.casefold()
    for hint, label in PURPOSE_NAME_HINTS:
        if hint in name and label not in tags:
            tags.append(label)
    # 时间戳命名的目录（如 2026-08-20-23-12-04）视为会话/历史产物
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}[-_]\d{2}-\d{2}-\d{2}", p.name):
        if "会话工作区" not in tags:
            tags.append("会话工作区")
    # 系统级容器（Users/ProgramData/Program Files/Windows）本身不是"某个项目"，
    # 其内部碰巧有 .workbuddy / package.json 也不代表整个目录是该用途，必须跳过标记识别，
    # 否则会把整个用户目录误判成可搬迁的应用工作区。
    container = p.name.casefold() in {"users", "programdata", "program files",
                                      "program files (x86)", "windows"}
    if deep and p.is_dir() and not container:
        try:
            direct = {e.name for e in p.iterdir()}
        except OSError:
            direct = set()
        for marker, label in PURPOSE_MARKERS.items():
            if marker in direct and label not in tags:
                tags.append(label)
                evidence.append(marker)
        # 再下钻一层非隐藏子目录，捕捉"项目容器"里某个子项目的技术栈。
        if not tags:
            try:
                subs = [e for e in p.iterdir() if e.is_dir() and not e.name.startswith(".")]
            except OSError:
                subs = []
            for sub in subs[:10]:
                try:
                    subnames = {e.name for e in sub.iterdir()}
                except OSError:
                    continue
                for marker, label in PURPOSE_MARKERS.items():
                    if marker in subnames and label not in tags:
                        tags.append(label)
                        evidence.append(marker)
    if not tags:
        return "一般数据目录", "未发现明确特征"
    return " + ".join(tags[:3]), ("特征：" + ", ".join(evidence[:4])) if evidence else "目录名"


def deep_inspect_topdirs(state, seconds):
    """对所有目标盘的顶层大目录做用途识别，生成可搬迁/需确认的候选项。

    注意：inspect_volume 已递归算出每个顶层目录的合计大小，但只输出顶层；
    这里对每个顶层目录补充用途识别与建议，不重复做全树遍历。
    """
    notes = []
    disks = {r["disk"]: r for r in disk_rows() if "free" in r}
    known = {r["path"].casefold(): r for r in state["found"]}
    for disk in state["targets"]:
        if disk not in disks:
            continue
        for row in list(state["found"]):
            if row["disk"] != disk or not row.get("directory"):
                continue
            size = row.get("bytes") or 0
            if size < PROPOSAL_MIN:
                continue
            top = Path(row["path"]).name.casefold()
            # 系统保留目录、标准用户目录、回收站等交给原有逻辑，不重复处理
            # "users"/"programdata" 等系统容器也不应作为可搬迁/可清理项
            skip_tops = SYSTEM_TOP | USER_DIRS | {"$recycle.bin", "users", "programdata"}
            if top in skip_tops or managed_path(row["path"]):
                continue
            # 下钻发现的大目录过去一律跳过，导致 某个项目盘下的 71G/34G/26G 等
            # 大目录既不显示也不可处理。这里改为纳入候选：只要祖先没有被整体
            # 作为可处理项（迁移/删除），就给这一层目录生成建议。
            if row.get("discovered"):
                path_lower = str(row.get("path") or "").rstrip("\\").casefold()
                actionable_paths = set()
                for candidate in state["found"]:
                    if candidate.get("kind") != "migrate-user":
                        continue
                    parent_path = str(candidate.get("path") or "").rstrip("\\").casefold()
                    if parent_path and parent_path != path_lower:
                        actionable_paths.add(parent_path)
                if any(path_lower.startswith(other + "\\") for other in actionable_paths):
                    continue
            # 已经被识别为应用/用户/缓存并生成建议的，不重复
            if any(p["id"] == row["id"] for p in state["proposals"]):
                continue
            label, basis = purpose_of(row["path"])
            mtime = _dir_mtime(row["path"])
            row["kind"] = "migrate-user"
            row["kindName"] = label
            row["purpose"] = label
            row["purposeBasis"] = basis
            row["modified"] = mtime
            rid = row["id"]
            # 是否包含当前工作区/脚本自身：不禁止搬迁（用户可决定），但必须在提示里讲清
            # "需先在应用内切换工作区再搬"，否则搬走正在运行的目录会破坏会话。
            try:
                import os as _os
                src = Path(row["path"]).resolve()
                bases = [Path.cwd().resolve(), Path(__file__).resolve()]
                ws = _os.environ.get("DISK_CLEANUP_WORKSPACE", "")
                if ws:
                    bases.append(Path(ws).resolve())
                # 只有"这个目录本身就是工作区/脚本所在处"才算在用；
                # 过去用 src in base.parents 会把整个祖先盘都算成在用，
                # 导致 某个项目盘下 71G 的独立软件目录也被误挡。
                in_use = any(src == base for base in bases)
            except OSError:
                in_use = False
            row["inUse"] = in_use
            # 用户主目录容器（C:\Users\<用户名>）与包含当前工作区的目录，
            # 都不是"可整体处理"的对象：前者应下钻到子目录，后者误删会破坏会话。
            if is_container_path(row["path"]) or in_use:
                row["kind"] = "observe"
                row["kindName"] = "容器目录（仅展示，建议逐项处理）"
                continue
            # 目标盘：排除源盘，优先非系统盘，再按可用空间（统一 pick_target_disk）
            target = pick_target_disk(list(disks.values()), disk)
            if target and target["free"] >= size:
                dst = make_target_path(disk, target["disk"], row["path"])
                rec = (f"[{label}] {row['name']}（{size/1024**3:.1f} GiB，{basis}）"
                       f"从 {disk} 盘迁到 {target['disk']} 盘；最后修改 {mtime or '未知'}。")
                impact = ("这是" + label + "。搬迁保留完整目录结构与路径名。"
                          + ("注意：该目录包含当前正在使用的工作区或工具自身，搬迁前必须先在应用内把工作区/存储位置切走，"
                             "否则会搬走正在运行的会话导致工具异常。" if in_use else "")
                          + "若目录内含应用数据，搬迁后请到该应用设置里重新指定路径；纯用户数据通常无需改动。")
                state["proposals"].append({
                    "id": rid, "action": "migrate", "estimate": size, "auto": True,
                    "recommendation": rec, "impact": impact,
                    "target": f"目标位置：{dst}（{target['disk']} 盘当前可用 {target['free']/1024**3:.1f} GiB）",
                    "targetPath": dst, "sourceDisk": disk, "targetDisk": target["disk"],
                    "needAppReset": False,
                })
            else:
                # 大目录搬不动（没有足够空间的承接盘）时过去直接标 observe，
                # 用户根本看不到这个选项。这里改为生成一条"直接清理"建议，
                # 并如实说明无法搬迁的原因；是否删除由用户决定。
                row["kind"] = "migrate-user"
                row["kindName"] = label
                reason = (f"该目录 {size/1024**3:.1f} GiB，其他盘可用空间不足，无法整体搬迁。"
                          "若确认不再需要，可直接清理真正腾出空间；删前请核对内容。")
                if _may_delete(row):
                    state["proposals"].append({
                        "id": rid, "action": "delete", "estimate": size, "auto": True,
                        "recommendation": f"直接清理 {row['name']}（{size/1024**3:.1f} GiB），真正腾出 {disk} 盘空间。",
                        "impact": reason, "targetDisks": [], "needAppReset": False,
                    })
                    row["actionHint"] = reason
                else:
                    row["kind"] = "observe"
                    row["actionHint"] = reason + "（该目录受保护，不支持直接清理。）"
        notes.append(f"{disk} 盘：已对顶层大目录做用途识别。")
    return notes


def match_app(text):
    low = str(text).casefold()
    # 规整化分隔符，令 "microsoft vs code" / "visual studio code" 等都能命中
    compact = re.sub(r"[\s._\-]+", "", low)
    for key, name in APP_TABLE.items():
        if key in low or re.sub(r"[\s._\-]+", "", key) in compact:
            return name
    return ""


def managed_path(path):
    """Protect OS paths and application-managed storage from raw directory moves."""
    parts = tuple(part.casefold() for part in Path(path).parts)
    return (len(parts) < 2 or parts[1] in SYSTEM_TOP or parts[1].startswith("$")
            or "appdata" in parts[1:] or ".workbuddy" in parts[1:])


def can_migrate(row):
    path = Path(row["path"]) if row.get("path") else None
    if (path is None or not path.is_absolute() or managed_path(path) or is_container_path(path)
            or not row.get("directory") or path.drive[:1].upper() != row.get("disk")
            or row.get("inUse") or row.get("pending") or row.get("errors") or row.get("links")):
        return False
    source = path
    bases = [Path.cwd(), Path(__file__).parent]
    workspace = os.environ.get("DISK_CLEANUP_WORKSPACE")
    if workspace:
        bases.append(Path(workspace))
    return not any(source == base or source in base.parents or base in source.parents for base in bases)


def classify_path(path):
    """返回 (类别, 名称)。类别：system / migrate-app / migrate-user / cache / skip。

    判定顺序：先认具体应用/用户数据/缓存（层级可深），再判断是否处于系统保留顶层。
    缓存单独成类，只提示用应用内清理，绝不自动删除。
    """
    parts = [p.casefold() for p in Path(path).parts]
    head = parts[1] if len(parts) > 1 else ""
    tail = parts[-1] if parts else ""
    if head in ("program files", "program files (x86)"):
        return "installed-app", match_app(" ".join(parts))
    if head in SYSTEM_TOP - {"programdata"} or tail in ("pagefile.sys", "hiberfil.sys", "swapfile.sys"):
        return "system", ""
    # 缓存：仅识别应用数据区内部的缓存子目录，避免误判系统 Temp 根。
    in_appdata = any(seg in ("appdata", "programdata", ".cache") for seg in parts)
    matched = CACHE_HINTS.get(tail)
    if not matched and in_appdata:
        # 只认"紧邻父目录"是缓存目录，避免祖先命中把整棵子树都标成缓存。
        if len(parts) >= 2 and parts[-2] in CACHE_HINTS:
            matched = CACHE_HINTS[parts[-2]]
        elif any(token in tail for token in CACHE_TOKENS):
            matched = "更新下载残留"
    if matched and tail in CACHE_RISKY_NAMES:
        # uv / electron / browsers / cache 这类通用名：必须位于应用数据区，
        # 且自身不是用户自建项目（有 package.json/.git 等特征）。
        try:
            if (not in_appdata
                    or any((Path(path) / marker).exists() for marker in PROJECT_MARKERS)):
                matched = None
        except OSError:
            matched = None
    if matched:
        owner = match_app(" ".join(parts))
        return "cache", f"{owner + ' · ' if owner else ''}{matched}"
    if managed_path(path):
        return "app-data", match_app(" ".join(parts))
    app = match_app(" ".join(parts))
    if app and len(parts) > 2:
        return "migrate-app", app
    if in_appdata and len(parts) > 4:
        # 未收录的应用用其目录名展示，避免笼统写"应用数据"
        return "migrate-app", match_app(path) or (Path(path).name or "应用数据")
    if any(seg in USER_DIRS for seg in parts) or head == "users":
        return "migrate-user", ""
    if Path(path).suffix.casefold() in BIG_FILE_EXT:
        return "migrate-user", ""
    return "skip", ""


def make_target_path(source, target_disk, path):
    """按源盘与源路径生成唯一目标路径。目标绝对路径只由脚本生成，不信任页面传入值。"""
    rel = Path(path)
    parts = [p for p in rel.parts[1:]]
    name = ("_".join(parts) or rel.name or "data")[:100]
    base = Path(str(target_disk).upper() + ":\\") / MIGRATION_ROOT / (source.upper() + "_" + name)
    dst = base
    seq = 2
    while dst.exists():
        dst = Path(str(base) + f"_{seq}")
        seq += 1
        if seq > 50:
            raise ValueError("目标位置重复过多，无法生成唯一路径。")
    return str(dst)


def is_system_disk(disk):
    """该盘是否系统盘（存在 Windows 目录或为启动卷）。"""
    try:
        if (Path(disk + ":\\Windows")).is_dir():
            return True
        # 备用：系统目录所在盘符
        system_root = os.environ.get("SystemRoot", "")
        if system_root[:2].upper() == disk.upper() + ":":
            return True
    except OSError:
        pass
    return False


def pick_target_disk(candidates, source):
    """从候选盘里挑搬迁目标：排除源盘，优先非系统盘，再按可用空间降序。

    系统盘（通常是 C）即便可用空间很大也不作为默认目标——它承载系统与临时文件，
    搬入大目录会挤压系统余量。若除系统盘外别无选择，才退回系统盘。
    """
    rows = [r for r in candidates if "free" in r and r.get("disk") and r["disk"] != source]
    if not rows:
        return None
    non_system = [r for r in rows if not is_system_disk(r["disk"])]
    pool = non_system or rows
    return max(pool, key=lambda r: r["free"])


def _migration_target(state, source, path):
    """在合适目标盘上生成唯一目标路径（优先非系统盘）。"""
    target = pick_target_disk(disk_rows(), source)
    if not target:
        return None, None
    try:
        return make_target_path(source, target["disk"], path), target
    except ValueError:
        return None, None


def _can_delete_manual(row):
    """是否允许用户手动选择清理：在 _can_delete 的硬边界之外，
    只额外放开"证据较强（staleLevel=high）的旧项目副本"。

    medium（测试/日志/备份，与主线内容不同）和 low（证据不足）都不放开，
    只能搬迁或保留；系统目录、软件安装目录、笔记库/总库始终不开放。"""
    if _can_delete(row):
        return True
    if not row or not can_migrate(row) or row.get("kind") != "migrate-user":
        return False
    purpose = str(row.get("purpose") or "")
    is_old_project = bool(re.search(r"Git|工作区|项目", purpose))
    return is_old_project and row.get("staleLevel") == "high"


def _may_delete(row):
    """删除权限的唯一判据。

    生成动作白名单、校验用户决策、执行删除这三个位置必须都调用它；
    只要有一处仍写 _can_delete，就会出现"页面能选、提交被拒"或反过来的权限漂移。
    """
    return _can_delete(row) or _can_delete_manual(row)


def _can_delete(row):
    """该条目是否允许"直接清理（永久删除）"。

    严格限制：只对 migrate 类用户/应用数据目录开放；系统目录、软件安装目录、
    盘根、用户主目录容器、回收站等一律不允许。宁可少开，不可误删。
    """
    if not row or not can_migrate(row):
        return False
    # v1.5.8：游戏旧补丁是唯一在"软件安装目录"内开放的清理对象。
    # 必须放在 kind 前置判断之前，否则 game-patch 永远到不了这里。
    if row.get("kind") == "game-patch":
        return bool(ENABLE_GAME_PATCH) and game_patch_still_valid(row)
    if row.get("kind") not in ("migrate-app", "migrate-user"):
        return False
    if re.search(r"Git|工作区|项目|笔记库|总库|虚拟环境", row.get("purpose") or ""):
        return False
    path = str(row.get("path") or "").rstrip("\\")
    if not path:
        return False
    # 不允许删盘根本身；盘根下的目录（含 盘根下的目录 这种 2 段）是合法对象，
    # 但盘根下的系统级容器会在下面按名字再排除。
    parts = [p for p in path.replace("/", "\\").split("\\") if p]
    if len(parts) < 2:
        return False
    leaf = parts[-1].casefold()
    if leaf in SYSTEM_TOP or leaf in {"users", "programdata"} or leaf in USER_DIRS:
        return False
    if leaf.startswith("$"):
        return False
    # 路径中只要出现系统/软件安装目录，就整条链拒绝（例如 E:\Program Files (x86)\某游戏）——
    # 这类目录属于"已安装软件"，正确做法是卸载或搬迁，而不是直接删。
    chain = [seg.casefold() for seg in parts]
    if any(seg in {"windows", "program files", "program files (x86)", "programdata",
                   "system volume information", "recovery"} for seg in chain[:-1]):
        return False
    # 盘符必须有效
    if not re.match(r"^[A-Za-z]:", path):
        return False
    # 当前工作区/脚本自身所在目录绝不允许删除
    try:
        src = Path(path).resolve()
        bases = [Path.cwd().resolve(), Path(__file__).resolve().parent]
        ws = os.environ.get("DISK_CLEANUP_WORKSPACE", "")
        if ws:
            bases.append(Path(ws).resolve())
        if any(src == base or src in base.parents or base in src.parents for base in bases):
            return False
    except OSError:
        return False
    return True


SOFTWARE_NAME_HINTS = (
    "wechat", "weixin", "微信", "qq", "chrome", "edge", "browser",
    "baidu", "netdisk", "网盘", "doubao", "豆包", "trae", "workbuddy",
    "secrets", "密钥", "token", "studio", "drive", "cloud",
    "cache", "venv", "node_modules", "sdk", "tool", "工具",
    "sd-webui", "catpaw", "quark", "moon",
)


def looks_like_software_data(row):
    """名字含软件/缓存/环境特征时，不作为默认永久删除对象。"""
    name = str(row.get("name") or "").casefold()
    return any(word in name for word in SOFTWARE_NAME_HINTS)


def _proposal_summary(p, row, action):
    """v1.5.9：卡片上的一行结论；完整依据与影响在页面折叠区展示。"""
    name = str((row or {}).get("name") or "").strip() or "该项"
    size_gb = (p.get("estimate") or 0) / 1024 ** 3
    if action == "migrate":
        return f"搬到其它盘（{size_gb:.2f} GiB），搬完需在应用里改存储位置"
    if action == "delete":
        return f"清理 {name}（{size_gb:.2f} GiB），优先回收站、可还原"
    if action == "game-patch":
        return f"清理 {name} 的旧更新包（{size_gb:.2f} GiB）"
    if action == "uninstall":
        return f"卸载 {name}（调用官方卸载程序）"
    if action == "app-clean":
        return f"在应用内清理 {name}，脚本不代删"
    if action in ("recycle", "recycle-review"):
        return "清空回收站（可还原；清空后才真正释放）"
    if action == "system":
        return f"{name}：只打开官方入口，不改配置"
    return name


# ── v1.6.0：应用数据按内容性质分级。默认保留，不把用户数据当缓存。 ──
APP_CONTENT_PROFILES = [
    (("xwechat_files", "wechat", "weixin", "微信"), {
        "kind": "userdata", "label": "微信聊天文件", "migratable": True, "appClean": True,
        "note": "这里可能包含微信聊天图片、语音和接收的文件；删掉后微信里就看不到这些内容。",
        "entry": "微信 › 设置 › 文件管理"}),
    (("tencent files", "qq"), {
        "kind": "userdata", "label": "QQ 聊天文件", "migratable": True, "appClean": True,
        "note": "这里可能包含 QQ 聊天图片和接收的文件；删掉后聊天里就看不到。",
        "entry": "QQ › 设置 › 文件管理"}),
    (("baidunetdisk", "百度网盘"), {
        "kind": "sync", "label": "百度网盘同步目录", "migratable": False, "appClean": False,
        "cloud": True,
        "note": "这是网盘的同步/下载目录；删除本地文件可能同步删除云端文件，默认保留。"}),
    (("doubao", "豆包"), {
        "kind": "session", "label": "豆包数据", "migratable": False, "appClean": False,
        "note": "只凭目录名能确认它属于豆包；具体内容需要下钻确认，默认保留。"}),
    (("workbuddy",), {
        "kind": "workspace", "label": "WorkBuddy 工作区", "migratable": False, "appClean": False,
        "note": "这是 WorkBuddy 的工作区/会话数据，删了会丢历史记录，默认保留。"}),
]
DOWNLOAD_NAME_HINTS = ("下载", "download", "卡拉米", "暂存")
# 这些子目录名可以确认是"缓存"，可以单独建议清理
CONFIRMED_CACHE_DIRS = {"cache", "caches", "cache2", "code cache", "gpucache", "shadercache",
                        "dxcache", "glcache", "crashpad", "crashes", "tmp", "temp",
                        "update_download", "cachestorage", "logs", "log"}


def content_profile(name, path_text=""):
    """按名称/路径判断内容性质：userdata / sync / session / workspace / downloads / None。

    只按**目录名**判断；路径只能用长度 ≥6 的整段目录名匹配，
    避免临时目录名里偶然含 "qq" 之类短词造成误判。
    """
    low = str(name or "").casefold()
    segments = {seg.casefold() for seg in str(path_text or "").replace("/", "\\").split("\\") if seg}
    for keys, info in APP_CONTENT_PROFILES:
        for key in keys:
            if key in low or (len(key) >= 6 and key in segments):
                return dict(info)
    if any(hint in low for hint in DOWNLOAD_NAME_HINTS):
        return {"kind": "downloads", "label": "下载/暂存目录", "migratable": False,
                "appClean": False,
                "note": "这是下载/暂存目录，里面可能有安装包、素材或正在用的项目；建议先查看具体文件。"}
    return None


def action_texts(row, action, disposition=None):
    """动作 → 文案的唯一来源：一句话判断、一句后果、一句收益。"""
    name = str((row or {}).get("name") or "该项")
    size_gb = ((row or {}).get("bytes") or 0) / 1024 ** 3
    prof = content_profile((row or {}).get("name"), (row or {}).get("path")) or {}
    if action == "keep":
        return {"summary": f"保留 {name}，本轮跳过",
                "consequence": "不删除、不移动，什么都不变。",
                "effect": "本轮不处理"}
    if action == "review":
        return {"summary": f"先看看 {name} 里是什么（{size_gb:.2f} GiB）",
                "consequence": "只读列出内容，不会删任何东西。",
                "effect": "本轮不处理，看清单后再决定"}
    if action == "migrate":
        if prof.get("kind") in ("userdata", "session", "sync", "workspace"):
            return {"summary": f"搬到其它盘（{size_gb:.2f} GiB）",
                    "consequence": "搬完要到应用设置里改存储位置，否则应用可能找不到数据。",
                    "effect": f"源盘腾出约 {size_gb:.2f} GiB"}
        return {"summary": f"搬到其它盘（{size_gb:.2f} GiB）",
                "consequence": "只换位置、不删文件。",
                "effect": f"源盘腾出约 {size_gb:.2f} GiB"}
    if action == "app-clean":
        entry = prof.get("entry") or "应用内的存储管理"
        return {"summary": f"打开「{entry}」，由你自己挑要清的内容",
                "consequence": "只打开设置页，脚本不删任何文件。",
                "effect": "取决于你在应用里清多少"}
    if action in ("delete", "game-patch"):
        if disposition == "permanent":
            return {"summary": f"永久删除 {name}（{size_gb:.2f} GiB）",
                    "consequence": "无法从回收站恢复，删了就没了。",
                    "effect": f"释放约 {size_gb:.2f} GiB"}
        return {"summary": f"移到回收站：{name}（{size_gb:.2f} GiB）",
                "consequence": "可以先在回收站还原；清空回收站后才真正腾出空间。",
                "effect": f"清空回收站后释放约 {size_gb:.2f} GiB"}
    if action in ("recycle", "recycle-review"):
        return {"summary": "清空回收站",
                "consequence": "清空后无法再还原。",
                "effect": "释放回收站占用"}
    if action == "uninstall":
        return {"summary": f"卸载 {name}",
                "consequence": "只移除程序本体和登记，不动文档、存档和配置。",
                "effect": "释放该软件占用"}
    if action == "system":
        return {"summary": f"{name}：打开官方入口",
                "consequence": "只打开设置，脚本不改任何配置。",
                "effect": "以你实际操作为准"}
    return {"summary": name, "consequence": "", "effect": ""}


def finalize_proposals(state):
    """为每条建议生成后端权威的动作白名单与目标盘候选（幂等）。AI 只给建议，权限由此处决定。"""
    disks = sorted(r["disk"] for r in disk_rows() if "free" in r)
    rows = {r["id"]: r for r in state.get("found", [])}
    state["proposals"] = [p for p in state.get("proposals", []) if p.get("id") in rows
                          and (p["action"] != "migrate" or can_migrate(rows[p["id"]]))]
    # 扫描阶段可能把下钻的普通目录直接判为 delete；这里统一复核：
    # 名字像软件/缓存/环境的，降级为跳过，交用户手动确认，避免误删要重装的目录。
    for p in state["proposals"]:
        row = rows.get(p.get("id"), {})
        if p.get("action") == "delete" and looks_like_software_data(row):
            p["action"] = "migrate"
            p["recommendation"] = (f"该目录 {row.get('name')} 可能是软件或可重建环境，"
                                   f"已改为默认跳过；确认无用后可手动选择搬迁或清理。")
    for p in state.get("proposals", []):
        action = p.get("action")
        row = rows.get(p.get("id"), {})
        # v1.6.0：应用数据/下载目录默认保留，先看再决定。
        prof = content_profile(row.get("name"), row.get("path"))
        kind = (prof or {}).get("kind", "")
        p["contentKind"] = kind
        p["contentLabel"] = (prof or {}).get("label", "")
        p["contentNote"] = (prof or {}).get("note", "")
        p["cloudSync"] = bool((prof or {}).get("cloud"))
        if kind in ("userdata", "sync", "session", "workspace", "downloads") \
                and action in ("migrate", "delete", "app-clean"):
            action = "review" if kind == "downloads" else "keep"
            p["action"] = action
            p["targetDisks"] = []
            p["targetDisk"] = None
            p["needAppReset"] = False
            p["lookInside"] = kind == "downloads"
        if action == "migrate":
            # 统一纠正迁移提醒：只有应用数据目录才需要改存储位置；
            # 下载目录、项目目录、普通用户数据搬迁后一般无需改动。
            p["needAppReset"] = row.get("kind") == "migrate-app"
            src = (row.get("disk") or "").upper()
            targets = [d for d in disks if d != src]
            p["targetDisks"] = targets
            allowed = ["migrate"] if targets else []
            # 应用数据可选用应用内存储管理（不自动删除）作为替代方案
            if row.get("kind") == "migrate-app":
                allowed.append("app-clean")
            # 用户明确要求：可搬迁项也允许用户主动选择"直接清理"（永久删除）。
            # 仅对 migrate 类（用户数据/应用数据）且不在系统保护名单内的目录开放；
            # 默认动作仍是搬迁，必须用户主动切换——绝不默认选中删除。
            if _may_delete(row):
                allowed.append("delete")
            # 用户要的是真正腾出空间，不是把东西换个盘。对普通用户数据目录
            # （下载、暂存、一般数据），若硬边界 _can_delete 允许删除，默认推荐"直接清理"；
            # 应用数据仍推荐搬迁或应用内清理，避免删掉正在用的软件数据。
            # 旧项目副本（只有 _can_delete_manual 放行）不默认删：默认仍是搬迁，
            # 删除只作为可选项，必须用户自己切换，避免误点删掉整个代码仓库。
            # 名字含已知应用关键词的（微信/QQ/浏览器/网盘等）即使被标为一般数据也不默认删。
            default_delete = (_can_delete(row) and not looks_like_software_data(row))
            if "delete" in allowed and row.get("kind") == "migrate-user" and default_delete:
                action = "delete"
                p["action"] = "delete"
                p["targetDisks"] = []
                p["targetPath"] = None
                p["needAppReset"] = False
                source_disk = (row.get("disk") or "").upper()
                p["recommendation"] = (f"直接清理 {row.get('name')}（{(row.get('bytes') or 0)/1024**3:.1f} GiB），"
                                       f"腾出 {source_disk} 盘空间；优先移入回收站可还原，"
                                       f"清空回收站后才真正释放，请确认无用后再选。")
                p["impact"] = ("将清理整个目录：优先移入回收站（可在回收站按原位置还原），"
                               "移入回收站不会立即释放空间，清空回收站后才真正腾出；"
                               "体积超过回收站上限或回收站不可用时直接永久删除，立即释放，"
                               "并自动留存删除清单（含顶层文件列表）与审计日志。"
                               "仅限已确认不再需要的数据；代码仓库、正在使用的软件数据不在可删范围内。")
            elif "app-clean" in allowed and row.get("kind") == "migrate-app":
                # 应用数据：不搬也不删整个目录，优先建议应用内清理缓存
                action = "app-clean"
                p["action"] = "app-clean"
        elif action in ("keep", "review"):
            # 用户数据默认保留；只有确认支持迁移/有应用内入口时才额外给动作。
            allowed = [action]
            if (prof or {}).get("migratable"):
                allowed.append("migrate")
                p["needAppReset"] = True
                p["targetDisks"] = [d for d in disks if d != (row.get("disk") or "").upper()]
            if (prof or {}).get("appClean"):
                allowed.append("app-clean")
        elif action == "delete":
            # 扫描阶段直接生成的删除项：复核白名单后才允许删除，避免漏掉校验。
            # 复核不通过时降级为"可搬迁"，不能让用户看到"建议删除"却只给跳过。
            if _may_delete(row):
                allowed = ["delete"]
            elif can_migrate(row):
                action = "migrate"
                p["action"] = "migrate"
                p["needAppReset"] = row.get("kind") == "migrate-app"
                p["targetDisks"] = [d for d in disks if d != (row.get("disk") or "").upper()]
                p["targetPath"] = None
                allowed = ["migrate"] + (["app-clean"] if row.get("kind") == "migrate-app" else [])
                p["recommendation"] = (f"{row.get('name')} 的删除证据不足，本轮默认不清理，"
                                       f"改为可搬迁；确认确实无用后再单独处理。")
            else:
                p["drop"] = True
                allowed = []
        elif action in ("app-clean", "uninstall", "system", "read-space", "recycle",
                        "recycle-review", "game-patch", "reset"):
            # 卸载必须带可信的卸载方案（注册表登记或 Steam 清单），否则不给这个选项。
            if action == "uninstall" and not p.get("uninstall"):
                p["drop"] = True
                allowed = []
            elif action == "game-patch" and not _may_delete(row):
                # 页面与执行共用同一判据：补丁证据不成立时本轮只展示占用，不给任何动作。
                p["drop"] = True
                allowed = []
                row["actionHint"] = "补丁证据已变化（文件缺失/大小改变/疑似在下载），本轮只展示占用。"
            elif action == "reset" and not (ENABLE_CONTAINER_RESET and p.get("resetPlan")):
                allowed = ["skip"]
            else:
                allowed = [action]
        else:
            allowed = []
        if "skip" not in allowed:
            allowed.append("skip")
        p["allowedActions"] = allowed
        p["recommendedAction"] = action
        texts = {}
        for act in allowed:
            if act in ("delete", "game-patch"):
                texts[act] = {"recycle": action_texts(row, act, "recycle"),
                              "permanent": action_texts(row, act, "permanent")}
            else:
                texts[act] = action_texts(row, act)
        p["texts"] = texts
        p["summary"] = ((texts.get(action) or {}).get("summary")
                        or _proposal_summary(p, row, action))
        # 推荐目标盘优先非系统盘（下拉仍列出全部盘，用户可自行决定）
        pref = next((d for d in (p.get("targetDisks") or []) if not is_system_disk(d)), None)
        p["recommendedTargetDisk"] = p.get("targetDisk") or pref or (
            p["targetDisks"][0] if p.get("targetDisks") else None)

    # 复核后既不能安全删除、也不能搬迁的项退出本轮清单，避免页面留下"只能跳过"的死行。
    state["proposals"] = [p for p in state.get("proposals", []) if not p.pop("drop", False)]

    # 可删项只保留"最外层"：若某可删目录的祖先目录也可删，则收回子项的删除权限，
    # 避免父目录与子目录同时出现在可删列表里造成误删与重复计算。
    deletable = [(p["id"], str(rows.get(p["id"], {}).get("path") or "").rstrip("\\").casefold())
                 for p in state.get("proposals", []) if "delete" in (p.get("allowedActions") or [])]
    delete_paths = [path for _, path in deletable if path]
    for pid, path in deletable:
        if not path:
            continue
        if any(path != other and path.startswith(other + "\\") for other in delete_paths):
            prop = next(p for p in state["proposals"] if p["id"] == pid)
            prop["allowedActions"] = [a for a in prop["allowedActions"] if a != "delete"]

    # 可搬迁项只保留"最外层"：父目录迁移会把子目录一起搬走，子目录单独列出会重复计数、
    # 也让用户误以为是多份重复数据。这里把有祖先迁移项的子项降级为"仅展示"，并说明原因。
    migrate = [(p["id"], str(rows.get(p["id"], {}).get("path") or "").rstrip("\\").casefold())
               for p in state.get("proposals", []) if p.get("action") == "migrate"]
    migrate_paths = [path for _, path in migrate if path]
    for pid, path in migrate:
        if not path:
            continue
        if any(path != other and path.startswith(other + "\\") for other in migrate_paths):
            prop = next(p for p in state["proposals"] if p["id"] == pid)
            prop["allowedActions"] = ["skip"]
            prop["recommendedAction"] = "skip"
            prop["containedIn"] = "已包含在上级目录的迁移中，无需单独处理"
            row = rows.get(pid)
            if row is not None:
                row["actionHint"] = "已包含在上级目录的迁移中，无需单独处理。"


def decisions_digest(decisions):
    return hashlib.sha256(json.dumps(decisions, sort_keys=True).encode()).hexdigest()


def validate_decisions(state, decisions):
    """校验并规范化用户决策。返回非跳过项 [{id, action, targetDisk?, targetPath?}]。"""
    props = {p["id"]: p for p in state.get("proposals", [])}
    rows = {r["id"]: r for r in state.get("found", [])}
    volumes = state["created"]["volumes"] if state.get("simulation") else disk_rows()
    free = {r["disk"]: r["free"] for r in volumes if "free" in r}
    if not isinstance(decisions, list) or not decisions or len(decisions) > len(props):
        raise ValueError("决策列表无效。")
    out, seen, targets = [], set(), []
    need_by_disk = {}
    for item in decisions:
        if not isinstance(item, dict):
            raise ValueError("决策项格式无效。")
        pid = item.get("id")
        if pid in seen or pid not in props or pid not in rows:
            raise ValueError("决策项不属于本轮建议，或重复。")
        seen.add(pid)
        prop, row = props[pid], rows[pid]
        action = item.get("action")
        if action == "uninstall" and prop.get("auto"):
            raise ValueError("历史自动卸载建议已停用，请在 Windows 已安装应用中重新核实。")
        if state.get("simulation") and action not in ("app-clean", "skip", "delete",
                                                     "game-patch", "reset", "keep", "review"):
            raise ValueError("演示轮次只接受模拟的应用清理选项。")
        allowed = prop.get("allowedActions") or [prop.get("action"), "skip"]
        if action not in allowed:
            raise ValueError(f"{row.get('name')} 不支持该处理方式。")
        if action == "skip":
            continue
        normalized = {"id": pid, "action": action}
        if action in ("delete", "game-patch"):
            # 永久删除必须由用户二次确认（页面弹窗确认后回传 confirmDelete）。
            if not item.get("confirmDelete"):
                raise ValueError(f"{row.get('name')} 的删除未确认，已拒绝。")
            if not _may_delete(row):
                raise ValueError(f"{row.get('name')} 不允许直接删除。")
            # v1.5.8：处置方式随回执一起锁定。缺少该字段（旧回执）时**只允许可还原的回收站**，
            # 不再沿用"回收站失败或超限就转永久删除"的隐式行为。
            disposition = item.get("disposition") or ""
            if disposition not in ("", "recycle", "permanent"):
                raise ValueError(f"{row.get('name')} 的清理方式无效。")
            if not disposition:
                disposition = "recycle"
                normalized["legacyRecycleOnly"] = True
            normalized["disposition"] = disposition
            if action == "game-patch":
                if not ENABLE_GAME_PATCH or row.get("kind") != "game-patch":
                    raise ValueError(f"{row.get('name')} 未启用补丁清理。")
                if not game_patch_still_valid(row):
                    raise ValueError(f"{row.get('name')} 的补丁证据已变化，请重新排查。")
        if action == "reset":
            if not ENABLE_CONTAINER_RESET:
                raise ValueError(f"{row.get('name')} 当前版本只支持打开管理入口，不做自动重置。")
            if row.get("kind") != "container-store" or not prop.get("resetPlan"):
                raise ValueError(f"{row.get('name')} 没有经过验证的重置入口。")
            if not item.get("confirmReset"):
                raise ValueError(f"{row.get('name')} 的重置未确认，已拒绝。")
        if action == "uninstall":
            # 代跑卸载必须用户明确确认，且方案来自注册表/Steam 清单，不能由页面自带命令。
            if not item.get("confirmUninstall"):
                raise ValueError(f"{row.get('name')} 的卸载未确认，已拒绝。")
            plan = prop.get("uninstall") or {}
            if plan.get("method") not in ("msi", "exe", "steam", "manual"):
                raise ValueError(f"{row.get('name')} 没有可用的卸载登记，请手动卸载。")
        if action == "migrate":
            if not can_migrate(row):
                raise ValueError(f"{row.get('name')} 不符合目录迁移条件。")
            src = (row.get("disk") or "").upper()
            target = str(item.get("targetDisk") or "").upper()
            if (target not in (prop.get("targetDisks") or []) or target == src
                    or target not in free):
                raise ValueError(f"{row.get('name')} 的目标盘无效。")
            need_by_disk[target] = need_by_disk.get(target, 0) + (row.get("bytes") or 0)
            # 目标绝对路径由脚本重新生成，绝不采用页面值
            destination = make_target_path(src, target, row["path"])
            src_path = Path(row["path"])
            dst_path = Path(destination)
            if (dst_path == src_path or dst_path in src_path.parents
                    or src_path in dst_path.parents):
                raise ValueError(f"{row.get('name')} 的源与目标重叠，未通过校验。")
            for other in targets:
                o = Path(other)
                if dst_path == o or dst_path in o.parents or o in dst_path.parents:
                    raise ValueError("本轮有多个迁移目标重叠，请调整目标盘后重试。")
            targets.append(destination)
            normalized["targetDisk"] = target
            normalized["targetPath"] = destination
        out.append(normalized)
    for disk, need in need_by_disk.items():
        if free.get(disk, 0) < need:
            raise ValueError(f"{disk} 盘可用空间不足以承接本轮全部迁移，请分散目标盘或减少勾选。")
    return out


def build_composition(state, src_disk, units):
    """把已扫描的目录按用途归类，回答「磁盘空间到底去哪了」。units 为 (path, bytes, kind, name)。"""
    labels = {"system": "系统与保留", "app": "应用与游戏", "user": "用户文档",
              "cache": "应用缓存与临时", "other": "其他未分类"}
    buckets = {k: {"bytes": 0, "items": 0, "samples": []} for k in labels}
    # 顶层大目录的用途标签（由 deep_inspect_topdirs 补写），给未分类项一个合理归属，
    # 避免 D/E 盘整盘落到"其他未分类"造成误解。
    purpose_by_path = {r["path"].casefold(): (r.get("purpose") or "") for r in state.get("found", [])}
    for path, size, kind, name in units:
        purpose = purpose_by_path.get(str(path).casefold(), "")
        if kind in ("system",):
            key = "system"
        elif kind == "cache" or "缓存" in purpose:
            key = "cache"
        elif kind in ("migrate-app", "installed-app", "app-data") or any(t in purpose for t in
                ("Git", "Node", "Python", "项目", "工作区", "笔记", "编译", "构建")):
            key = "app"
        elif kind in ("migrate-user",) or any(t in purpose for t in
                ("下载", "备份", "资料", "文档", "视频", "归档", "知识")):
            key = "user"
        else:
            key = "other"
        bucket = buckets[key]
        bucket["bytes"] += size
        bucket["items"] += 1
        if len(bucket["samples"]) < 6 and size >= FOLDER_MIN:
            bucket["samples"].append({"name": name or Path(path).name, "path": str(path), "bytes": size})
    total = sum(b["bytes"] for b in buckets.values())
    categories = [{"key": k, "label": labels[k], "bytes": b["bytes"], "items": b["items"],
                   "samples": sorted(b["samples"], key=lambda s: -s["bytes"])}
                  for k, b in buckets.items()]
    return {"disk": src_disk, "scannedBytes": total, "categories": categories,
                            "note": "按目录用途归类统计（逻辑大小，含硬链接去重）；仅列识别到的部分。"}


# ── v1.5.8 环境能力：只盘点有实据的对象；默认只给管理入口，不自动重置 ──
GAME_PATCH_PLATFORMS = {
    "naraka": ("永劫无间", "网易游戏 › 游戏库 › 永劫无间 › 设置 › 修复/清理"),
    "永劫": ("永劫无间", "网易游戏 › 游戏库 › 永劫无间 › 设置 › 修复/清理"),
    "qqspeed": ("QQ飞车", "WeGame › 游戏库 › QQ飞车 › 右侧「…」› 修复/清理更新缓存"),
    "飞车": ("QQ飞车", "WeGame › 游戏库 › QQ飞车 › 右侧「…」› 修复/清理更新缓存"),
}


def _app_platform(text):
    low = str(text or "").casefold()
    for key, value in GAME_PATCH_PLATFORMS.items():
        if key in low:
            return value
    return None


def _wsl_distros():
    """从注册表读已注册 WSL 发行版及其虚拟磁盘位置。"""
    entries = []
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Lxss") as root:
            index = 0
            while True:
                try:
                    name = winreg.EnumKey(root, index)
                except OSError:
                    break
                index += 1
                try:
                    with winreg.OpenKey(root, name) as key:
                        distro = winreg.QueryValueEx(key, "DistributionName")[0]
                        base = winreg.QueryValueEx(key, "BasePath")[0]
                except OSError:
                    continue
                base = str(base).replace("\\\\?\\", "")
                entries.append((str(distro), Path(base) / "ext4.vhdx"))
    except OSError:
        return entries
    return entries


def add_environment_proposals(state):
    """登记游戏旧补丁、Docker/容器存储、WSL 磁盘；按证据决定开放哪种动作。"""
    if not (ENABLE_CONTAINER_STORES or ENABLE_GAME_PATCH):
        return
    known = {str(r.get("path", "")).casefold().rstrip("\\") for r in state.get("found", [])}
    # 未读取说明：扫描时拒绝访问的子项如实标注，不当作"没有"。
    for row in state.get("found", []):
        errors = int(row.get("errors") or 0)
        if errors and "未读取" not in str(row.get("coverage") or ""):
            row["coverage"] = f"{row.get('coverage') or '目录逻辑大小'} · {errors} 项未读取（拒绝访问）"

    def add_row(path, size, name, kind, purpose, extra=None):
        key = str(path).casefold().rstrip("\\")
        if key in known:
            return None
        m = re.match(r"^([A-Za-z]):", str(path))
        row = {"id": uuid.uuid4().hex, "disk": (m.group(1).upper() if m else ""),
               "path": str(path), "name": name, "bytes": size, "kind": kind,
               "kindName": purpose, "purpose": purpose, "coverage": "按实据识别",
               "directory": True, "links": 0, "errors": 0, "pending": False,
               "discovered": True}
        row.update(extra or {})
        state["found"].append(row)
        known.add(key)
        return row

    if ENABLE_GAME_PATCH:
        for app_row in [r for r in state.get("found", []) if r.get("kind") == "installed-app"]:
            root = Path(str(app_row.get("path") or ""))
            if not root.is_dir():
                continue
            for patch in detect_game_patch(root):
                platform = _app_platform(app_row.get("name") or "") or _app_platform(root.name)
                if not platform:
                    # 认不出平台：只展示占用与依据，不生成可执行动作。
                    add_row(patch["path"], patch["bytes"], Path(patch["path"]).name,
                            "game-patch", "疑似游戏更新包（未识别平台）",
                            {"patchFiles": patch["files"], "coverage": "补丁清单已读取"})
                    continue
                game, entry = platform
                row = add_row(patch["path"], patch["bytes"], Path(patch["path"]).name,
                              "game-patch", f"{game} 旧更新包",
                              {"patchFiles": patch["files"], "platform": game,
                               "coverage": f"补丁清单 {len(patch['files'])} 个文件"})
                if row is None:
                    continue
                state["proposals"].append({
                    "id": row["id"], "action": "game-patch", "estimate": patch["bytes"],
                    "evidence": (f"目录内 {len(patch['files'])} 个文件全部是更新包"
                                 "（.yjwjp / patch_*.exe 等），且没有下载中的临时文件"),
                    "recommendation": (f"{game} 的旧更新包，占 {patch['bytes']/1024**3:.2f} GiB；"
                                       "更新安装完成后可清理，客户端需要时会重新下载。"),
                    "impact": "只删更新包，不动游戏本体与存档；清理后下次更新可能需要重新下载。",
                    "entry": entry, "auto": False,
                    "allowedActions": ["game-patch", "skip"],
                })

    if ENABLE_CONTAINER_STORES:
        local = Path(os.environ.get("LOCALAPPDATA") or "")
        programdata = Path(os.environ.get("ProgramData") or r"C:\ProgramData")
        docker_dir = local / "Docker"
        if docker_dir.is_dir():
            for vhdx in (docker_dir / "wsl" / "disk").glob("*.vhdx"):
                try:
                    size = vhdx.stat().st_size
                except OSError:
                    continue
                row = add_row(vhdx, size, vhdx.name, "container-store",
                              "Docker 数据盘（Linux 容器）", {"coverage": "数据盘文件大小"})
                if not row:
                    continue
                state["proposals"].append({
                    "id": row["id"], "action": "system", "estimate": None,
                    "estimateNote": "这里只统计逻辑大小；硬链接/稀疏/压缩会让实际释放明显更小，故不计入预计收益。",
                    "recommendation": (f"Docker 的 Linux 容器数据盘占 {size/1024**3:.2f} GiB；"
                                       "如需回收，先在 Docker 里清理不用的镜像/容器。"),
                    "impact": ("直接删除该文件等于清空全部镜像、容器和数据卷，Docker 会重建空环境；"
                               "本版本不代做，只打开官方管理入口。"),
                    "target": "打开 Docker Desktop › Troubleshoot › Clean / purge data",
                    "auto": False,
                })
        cbase = programdata / "Microsoft" / "Windows" / "Containers"
        for folder, label in (("Layers", "Windows 容器镜像层"),
                              ("ContainerStorages", "Windows 容器存储"),
                              ("Snapshots", "Windows 容器快照")):
            target_dir = cbase / folder
            if not target_dir.is_dir():
                continue
            try:
                size, _ = _dir_bytes(target_dir)
            except OSError:
                size = 0
            if not size:
                continue
            row = add_row(target_dir, size, folder, "container-store", label,
                          {"coverage": "目录逻辑大小（含硬链接/压缩，实际释放可能小于此值）"})
            if not row:
                continue
            state["proposals"].append({
                "id": row["id"], "action": "system", "estimate": None,
                "estimateNote": "这里只统计逻辑大小；硬链接/稀疏/压缩会让实际释放明显更小，故不计入预计收益。",
                "recommendation": f"{label} 占 {size/1024**3:.2f} GiB（按目录逻辑大小统计）。",
                "impact": ("这是 Docker 自己管理的存储，不能靠删目录处理；"
                           "逻辑大小通常远大于实际占用。请在 Docker 里清理或重置。"),
                "target": "打开 Docker Desktop › Troubleshoot › Clean / purge data",
                "auto": False,
            })
        for distro, vhdx in _wsl_distros():
            try:
                if not vhdx.is_file():
                    continue
                size = vhdx.stat().st_size
            except OSError:
                continue
            row = add_row(vhdx, size, f"{distro} · ext4.vhdx", "container-store",
                          f"WSL 发行版磁盘：{distro}", {"wslDistro": distro,
                                                       "coverage": "虚拟磁盘文件大小"})
            if not row:
                continue
            state["proposals"].append({
                "id": row["id"], "action": "system", "estimate": None,
                "estimateNote": "这里只统计逻辑大小；硬链接/稀疏/压缩会让实际释放明显更小，故不计入预计收益。",
                "recommendation": (f"WSL 发行版「{distro}」的整个 Linux 文件系统在这个文件里，"
                                   f"占 {size/1024**3:.2f} GiB。"),
                "impact": ("里面可能有你的项目、数据库和用户文件；删除或重置会整体丢失。"
                           "只能由你在 WSL 里自行管理，本工具不会删除它。"),
                "target": f"确认发行版后运行：wsl --shutdown；wsl --manage {distro} --set-sparse true（仅压缩稀疏，不删数据）",
                "auto": False,
            })


def _has_project_marker(path):
    try:
        return any((Path(path) / marker).exists() for marker in PROJECT_MARKERS)
    except OSError:
        return False


def add_app_content_proposals(state):
    """v1.6.0：应用数据按证据细分。

    - 已确认的缓存子目录（名字就是 cache/tmp/log 等）单独成建议，可清；
    - 会话 / 同步 / 工作区 / 归属不明的父目录默认保留；
    - 下载目录列出占用最大的子项，并标出可能正在使用的项目。
    """
    if not ENABLE_APP_CONTENT:
        return
    rows = {r["id"]: r for r in state.get("found", [])}
    known = {str(r.get("path", "")).casefold().rstrip("\\") for r in state.get("found", [])}
    extra = []
    for p in list(state.get("proposals", [])):
        row = rows.get(p.get("id"))
        if not row:
            continue
        prof = content_profile(row.get("name"), row.get("path"))
        kind = (prof or {}).get("kind", "")
        if kind not in ("userdata", "sync", "session", "workspace", "downloads"):
            continue
        root = Path(str(row.get("path") or ""))
        if not root.is_dir():
            continue
        children = []
        try:
            with os.scandir(root) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        children.append((entry.name, entry.path))
                    if len(children) >= 60:
                        break
        except OSError:
            continue
        if kind == "downloads":
            sized = []
            for name, child_path in children:
                try:
                    size, _ = _dir_bytes(child_path, limit_files=20000)
                except OSError:
                    continue
                sized.append({"name": name, "path": child_path, "bytes": size})
            sized.sort(key=lambda item: -item["bytes"])
            row["topChildren"] = sized[:6]
            row["inUseHint"] = any(_has_project_marker(item["path"]) for item in sized[:6])
            continue
        for name, child_path in children:
            key = child_path.casefold().rstrip("\\")
            if key in known or name.casefold() not in CONFIRMED_CACHE_DIRS:
                continue
            try:
                size, _ = _dir_bytes(child_path)
            except OSError:
                continue
            if size < 8 * 1024 ** 2:
                continue
            label = (prof or {}).get("label") or "应用"
            child = {"id": uuid.uuid4().hex, "disk": row.get("disk"), "path": child_path,
                     "name": name, "bytes": size, "directory": True, "kind": "cache",
                     "kindName": f"{label} · 缓存", "purpose": f"{label} 的缓存子目录",
                     "coverage": "按目录名确认是缓存", "links": 0, "errors": 0,
                     "pending": False, "discovered": True}
            state["found"].append(child)
            known.add(key)
            extra.append({"id": child["id"], "action": "app-clean", "estimate": size,
                          "recommendation": f"已确认是缓存：{name}（{size/1024**3:.2f} GiB）。",
                          "impact": "只清这个缓存子目录，不动会话、同步文件和工作区。",
                          "auto": False})
    state["proposals"].extend(extra)


def auto_plan(state, seconds):
    """扫描完成后深度下钻应用/缓存目录，生成可迁移、可清理建议与占用构成。不依赖外部手写清单。"""
    notes = []
    disks = [r for r in disk_rows() if "free" in r]
    if not disks:
        return notes
    src_disk = min((d["disk"] for d in disks if d["disk"] in state["targets"]),
                   key=lambda d: next(x["free"] / x["total"] for x in disks if x["disk"] == d),
                   default=None)
    if not src_disk:
        return notes
    known = {row["path"].casefold(): row for row in state["found"]}
    candidates = {}       # 可迁移 / 可清理候选
    top_rows = {row["path"].casefold().rstrip("\\"): row for row in state["found"]
                if Path(row["path"]).parent == Path(Path(row["path"]).anchor)}
    refined_units = {}

    def put(path, size, kind, name, observed=None):
        key = str(path).casefold()
        if key in known:
            row = known[key]
        elif key in candidates:
            return
        else:
            # 盘符从实际路径推导（取首字母，不带冒号），不能写死 src_disk——
            # 否则 C 盘下钻出的应用被记成 "C:" 或错记到 D 盘。
            m = re.match(r"^([A-Za-z]):", str(path))
            disk = m.group(1).upper() if m else src_disk
            row = {**(observed or {}), "id": uuid.uuid4().hex, "disk": disk, "path": str(path),
                   "name": Path(path).name, "bytes": size, "coverage": "自动识别",
                   "directory": observed["directory"] if observed else Path(path).is_dir(),
                   "discovered": True}
            # 登记到"全部发现"，让下钻结果在页面可见；同一路径只登记一次。
            if not any(r.get("path", "").casefold() == key for r in state["found"]):
                state["found"].append(row)
        row["kind"] = kind
        row["kindName"] = name
        candidates[key] = (row, size, kind, name)

    def register_discovered(path, size, kind, name):
        """登记一个够大但不可自动处理的子目录到"全部发现"，附用途说明，供用户查看。"""
        key = str(path).casefold().rstrip("\\")
        if key in known or any(r.get("path", "").casefold().rstrip("\\") == key
                               for r in state["found"]):
            return
        m = re.match(r"^([A-Za-z]):", str(path))
        disk = m.group(1).upper() if m else src_disk
        label, basis = purpose_of(path, deep=False)
        # 列出直接子目录名（最多5个），让"里面是什么"一眼可见
        children_hint = []
        try:
            if Path(path).is_dir():
                children_hint = [e.name for e in Path(path).iterdir()
                                 if e.is_dir() and not e.name.startswith(".")][:5]
        except OSError:
            pass
        state["found"].append({"id": uuid.uuid4().hex, "disk": disk, "path": str(path),
                               "name": Path(path).name, "bytes": size,
                               "coverage": "深度下钻", "directory": Path(path).is_dir(),
                               "links": 0, "errors": 0, "pending": False,
                               "discovered": True, "kind": kind, "kindName": name,
                               "purpose": label, "purposeBasis": basis,
                               "childrenHint": children_hint})

    def scan_folder(folder):
        """下钻一个目录，把直接子项作为归类单元；返回子项 (path, size, kind, name)。"""
        try:
            if not folder.is_dir() or is_link(folder.lstat()):
                return []
            disk = folder.drive[:1].upper()
            children, warnings = inspect_volume(disk, seconds, folder)
        except OSError:
            return []
        key = str(folder).casefold().rstrip("\\")
        refined_done.add(key)
        out = []
        for child in children:
            size = child["bytes"]
            if not size:
                continue
            kind, name = classify_path(child["path"])
            out.append((child["path"], size, kind, name))
            if ((kind == "cache" and size >= CACHE_PROPOSAL_MIN)
                    or (size >= PROPOSAL_MIN and kind in ("migrate-app", "migrate-user")
                        and can_migrate(child))):
                put(Path(child["path"]), size, kind, name, child)
            elif size >= FOLDER_MIN:
                register_discovered(child["path"], size, kind, name)
        if key in top_rows and out and not warnings:
            refined_units[key] = out
        return out

    refined_done = set()

    def probe_cache(folder):
        try:
            ordinary_path(folder)
            rows, _ = inspect_volume(folder.drive[:1].upper(), seconds, folder)
        except OSError:
            return
        size = sum(row["bytes"] for row in rows)
        if size >= CACHE_PROPOSAL_MIN:
            kind, label = classify_path(folder)
            put(folder, size, kind, label)

    def scan_browser_caches(local):
        for browser_root in (local / "Google/Chrome/User Data", local / "Microsoft/Edge/User Data"):
            try:
                ordinary_path(browser_root)
                profiles = list(browser_root.iterdir())
            except OSError:
                continue
            for profile in profiles:
                if profile.name != "Default" and not re.fullmatch(r"Profile \d+", profile.name):
                    continue
                for cache_name in ("Cache", "Code Cache", "GPUCache"):
                    probe_cache(profile / cache_name)

    def scan_application_caches(appdata):
        try:
            ordinary_path(appdata)
            folders = list(appdata.iterdir())
        except OSError:
            return
        for folder in folders:
            if not match_app(folder.name):
                continue
            for cache_name in ("Cache", "Code Cache", "GPUCache", "ShaderCache"):
                probe_cache(folder / cache_name)

    # 2) 用户目录：对每个目标盘的每个用户账户下钻 AppData 三处 + 常用主目录。
    #    不能只扫最紧张盘——否则最紧张盘是 D 时，C 盘的微信/Docker/豆包等应用数据会全部漏掉。
    for drill_disk in state["targets"]:
        users_root = Path(drill_disk + ":\\Users")
        if not users_root.is_dir():
            continue
        try:
            for user in users_root.iterdir():
                if user.name.casefold() in ("public", "default", "default user", "all users"):
                    continue
                for sub in ("AppData/Local", "AppData/Roaming", "AppData/LocalLow"):
                    appdata = user / sub
                    scan_folder(appdata)
                    scan_application_caches(appdata)
                scan_browser_caches(user / "AppData/Local")
                for sub in USER_APP_DIRS:
                    folder = user / sub
                    if folder.is_dir():
                        scan_folder(folder)
        except OSError as exc:
            notes.append(f"{drill_disk} 盘用户目录枚举受限：{exc}")

    # 3) Program Files / ProgramData：逐应用下钻，识别安装目录与缓存。
    #    同样对所有目标盘下钻，避免非最紧张盘上的应用数据被漏掉。
    #    scan_folder 会把达到阈值的 migrate-app/cache 子目录登记为候选。
    for drill_disk in state["targets"]:
        for top in ("Program Files", "Program Files (x86)", "ProgramData"):
            root = Path(drill_disk + ":\\") / top
            if root.is_dir():
                scan_folder(root)

    # 4) 所有目标盘的所有顶层大目录都下钻细分——深度清理不是只针对某一盘。
    #    用户选了哪些盘，就对哪些盘逐一深入，避免 D/E 盘只剩顶层容器、看不到里面是什么。
    for row in top_rows.values():
        if row["disk"] not in state["targets"] or not row.get("directory"):
            continue
        size = row.get("bytes") or 0
        if size < FOLDER_MIN:
            continue
        prefix = str(row["path"]).casefold().rstrip("\\")
        if prefix in refined_done:
            continue
        if classify_path(row["path"])[0] != "system":
            scan_folder(Path(row["path"]))

    # 4.5) 先给顶层大目录打用途标签，再生成占用构成——否则用途标签晚于构成写入，
    #      会导致 D/E 盘整盘落进"其他未分类"。此步必须在 build_composition 之前。
    notes.extend(deep_inspect_topdirs(state, seconds))
    units_by_disk = {disk: [] for disk in state["targets"]}
    for key, row in top_rows.items():
        kind, name = classify_path(row["path"])
        size = row["bytes"]
        children = refined_units.get(key, [])
        children_size = sum(item[1] for item in children)
        if children_size <= size:
            units_by_disk[row["disk"]].extend(children)
            size -= children_size
        if size:
            units_by_disk[row["disk"]].append((row["path"], size, kind, name))
    state["compositions"] = [build_composition(state, disk, units_by_disk[disk]) for disk in state["targets"]]
    state["composition"] = next(comp for comp in state["compositions"] if comp["disk"] == src_disk)

    # 5) 缓存：只提示用应用内清理，绝不自动删除。
    cache_rows = [(r, s, n) for r, s, k, n in candidates.values() if k == "cache"]
    for row, size, name in sorted(cache_rows, key=lambda item: -item[1]):
        state["proposals"].append({
            "id": row["id"], "action": "app-clean", "estimate": size, "auto": True,
            "recommendation": f"发现 {name}（约 {size / 1024**3:.2f} GiB）。建议在该应用内执行清理，或用系统磁盘清理处理。",
            "impact": "缓存删除后应用首次运行会重建，可能变慢；本工具不会自动删除，请在应用内确认后操作。",
            "target": "在对应应用的设置→存储/缓存中执行清理；浏览器可用其自带的清除浏览数据功能。",
            "needAppReset": False,
            "whyNotDirect": why_not_direct(name, row.get("kindName") or ""),
        })

    # 6) 可迁移项：需有空白盘承接，且空间足够。
    migrate_rows = [(r, s, k, n) for r, s, k, n in candidates.values() if k in ("migrate-app", "migrate-user")]
    for row, size, kind, name in sorted(migrate_rows, key=lambda item: -item[1]):
        if not can_migrate(row):
            continue
        source_disk = row["disk"]
        dst, target = _migration_target(state, source_disk, row["path"])
        if not dst:
            notes.append(f"未找到可承接 {row['name']} 的空白盘，已跳过迁移建议。")
            continue
        if target["free"] < size:
            notes.append(f"{target['disk']} 盘剩余不足，无法承接 {row['name']}。")
            continue
        app = name if kind == "migrate-app" else ""
        if kind == "migrate-app" and app:
            note = (f"这是 {app} 的数据或安装目录。搬迁后必须在该应用的设置里修改存储位置"
                    f"（如 WeGame/Steam 的存储位置、微信的文件管理路径），否则应用可能找不到数据。")
        else:
            note = "这是用户数据，搬迁通常无需改应用设置；路径已整体保留到目标盘。"
        state["proposals"].append({
            "id": row["id"], "action": "migrate", "estimate": size,
            "recommendation": f"把 {row['name']}（{size / 1024**3:.1f} GiB）从 {source_disk} 盘迁移到 {target['disk']} 盘的空白位置，腾出源盘空间。",
            "impact": note,
            "target": f"目标位置：{dst}（{target['disk']} 盘当前可用 {target['free'] / 1024**3:.1f} GiB）",
            "targetPath": dst, "sourceDisk": source_disk, "targetDisk": target["disk"], "auto": True,
            "needAppReset": bool(app),
        })

    for disk in state["targets"]:
        root = Path(disk + ":\\")
        for label, fname, advice in (
                ("虚拟内存文件 pagefile.sys", "pagefile.sys",
                 "在系统属性→高级→性能→高级→虚拟内存里改为固定较小值或由系统管理；改动需重启后生效。"),
                ("休眠文件 hiberfil.sys", "hiberfil.sys",
                 "若不用休眠，管理员命令行执行 powercfg /h off 可整文件释放；会同时关闭快速启动。")):
            f = root / fname
            try:
                size = f.lstat().st_size if f.exists() else 0
            except OSError:
                size = 0
            if not size:
                continue
            rid = uuid.uuid4().hex
            state["found"].append({"id": rid, "disk": disk, "path": str(f), "name": label,
                                   "bytes": size, "coverage": "系统文件", "directory": False,
                                   "links": 0, "errors": 0, "pending": False})
            state["proposals"].append({
                "id": rid, "action": "system", "estimate": size,
                "recommendation": f"{label} 占 {size / 1024**3:.1f} GiB，可按需回收。",
                "impact": "系统级改动，请确认使用场景后操作；改动前建议记录原设置。",
                "target": advice, "auto": True,
            })
    windows = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    disk = windows.drive[:1].upper()
    component_store = windows / "WinSxS"
    if disk in state["targets"] and component_store.is_dir():
        row = next((r for r in state["found"] if Path(r["path"]) == component_store), None)
        if row is None:
            row = {"id": uuid.uuid4().hex, "disk": disk, "path": str(component_store),
                   "name": "Windows 组件存储", "bytes": 0, "coverage": "系统组件存储 · 大小待测",
                   "directory": True, "links": 0, "errors": 0, "pending": False}
            state["found"].append(row)
        state["proposals"].append({
            "id": row["id"], "action": "system", "estimate": None,
            "recommendation": "使用 Windows 存储设置查看可清理的更新文件。",
            "impact": "可清理内容和范围以 Windows 显示为准。",
            "target": "在设置 → 系统 → 存储 → 临时文件查看 Windows 更新清理。",
            "auto": True,
        })
    # 全局去重：下钻与路径识别可能把同一路径登记多次（大小写/来源不同），
    # 保留 bytes 最大的一条，并同步删掉指向被合并行的建议。
    dedup_found(state)
    add_environment_proposals(state)
    add_app_content_proposals(state)
    state["proposals"].sort(key=lambda p: -(p.get("estimate") or 0))
    notes.append(f"已自动生成 {len(state['proposals'])} 条建议（含迁移、系统项、回收站与大目录用途识别）。")
    return notes


def dedup_found(state):
    """按规范化路径去重 state['found']，并清理指向被删行的建议。"""
    keep = {}
    for row in state.get("found", []):
        key = str(row.get("path", "")).casefold().rstrip("\\")
        cur = keep.get(key)
        # 保留信息更全的一条：优先字节数大的，其次字段多的
        if cur is None or (row.get("bytes") or 0) > (cur.get("bytes") or 0):
            keep[key] = row
    state["found"] = list(keep.values())
    valid = {r["id"] for r in state["found"]}
    # 同一 id 只保留一条建议：优先带 sourceDisk/targetDisk（新版用途识别）或 estimate 更大的
    by_id = {}
    for p in state.get("proposals", []):
        if p.get("id") not in valid:
            continue
        cur = by_id.get(p["id"])
        score = (1 if p.get("targetDisk") else 0, p.get("estimate") or 0)
        cur_score = (1 if cur.get("targetDisk") else 0, cur.get("estimate") or 0) if cur else (-1, -1)
        if cur is None or score > cur_score:
            by_id[p["id"]] = p
    state["proposals"] = list(by_id.values())


def write_page(path, template, state, history_link):
    payload = json.dumps({**state, "historyLink": history_link}, ensure_ascii=False).replace("<", "\\u003c")
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(template.replace("<!--RUN-DATA-->", payload, 1), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def emit(run_dir, state, *, publish=False):
    if state.get("simulation"):
        publish = False
    root = storage_root()
    state["archived"] = (root / "disk_cleanup_decision.legacy.html").is_file()
    if state.get("mode") == "deep" and "deep" not in state and not state.get("simulation"):
        finalize_proposals(state)
    # 给所有英文目录/文件名补中文解释，页面直接展示，避免满屏英文看不懂。
    for row in state.get("found", []):
        if not row.get("nameZh"):
            row["nameZh"] = zh_name(row.get("name"))
    dump(run_dir / "run.json", state)
    template = (BASE / "disk_cleanup_template.html").read_text(encoding="utf-8-sig")
    write_page(run_dir / "disk_cleanup_decision.html", template, state,
               "../../disk_cleanup_decision.legacy.html")
    if publish:
        root.mkdir(parents=True, exist_ok=True)
        write_page(root / "disk_cleanup_decision.html", template, state,
                   "disk_cleanup_decision.legacy.html")


def create_run(args, disks):
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
    directory = run_roots()[0] / run_id
    state = {"runId": run_id, "mode": args.command, "targets": disks, "created": sample(disks),
             "revision": uuid.uuid4().hex, "proposals": [], "found": [], "warnings": []}
    if args.command in ("scan", "deep"):
        found, proposals, warnings = deep_scan(disks, args.seconds)
        state.update(found=found, proposals=proposals if args.command == "deep" else [],
                     warnings=warnings, scanTime=timestamp(),
                     scanFull=(args.seconds <= 0))
        if args.command == "deep":
            warnings.extend(auto_plan(state, args.seconds))
        add_application_usage(state)
        annotate_found(state, 8 if args.command == "scan" else EXPLAIN_TOTAL_SECONDS)
        if args.command == "deep":
            add_installed_app_proposals(state)
            add_decision_evidence(state)
            find_duplicate_groups(state)
            compare_project_families(state)
    if args.command in ("basic", "deep"):
        state["basic"] = execute_basic(disks)
    directory.mkdir(parents=True, exist_ok=True)
    emit(directory, state, publish=args.command in ("scan", "deep"))
    report = write_report(directory, state, publish=False) if args.command == "basic" else None
    print(json.dumps({"run": str(directory / "run.json"),
                      "html": str(directory / "disk_cleanup_decision.html"),
                      "report": (report or {}).get("html"),
                      "basic": state.get("basic"), "decisions": len(state["proposals"])},
                     ensure_ascii=False))


def create_batch_demo():
    """Generate a selectable plan without scanning real disks or using real paths."""
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
    directory = run_roots()[0] / run_id
    rows = [{"id": f"demo-{index}", "disk": "C", "name": name,
             "path": f"C:\\磁盘清理演示\\{name}", "bytes": index * 1024**2,
             "directory": True, "coverage": "演示数据"}
            for index, name in enumerate(("演示缓存 A", "演示缓存 B", "演示缓存 C"), 1)]
    proposals = [{"id": row["id"], "action": "app-clean", "estimate": row["bytes"],
                  "recommendation": row["name"], "impact": "虚拟数据，无实际磁盘操作。",
                  "target": "由演示流程模拟处理", "allowedActions": ["app-clean", "skip"],
                  "recommendedAction": "app-clean"} for row in rows]
    state = {"runId": run_id, "revision": uuid.uuid4().hex, "mode": "deep", "simulation": True,
             "targets": ["C"], "created": {"time": timestamp(),
                                           "volumes": [{"disk": "C", "total": 100 * 1024**3, "free": 32 * 1024**3}]},
             "proposals": proposals, "found": rows, "warnings": ["演示模式，磁盘数据为虚拟样例。"]}
    directory.mkdir(parents=True)
    emit(directory, state)
    print(json.dumps({"runId": run_id, "runFile": str(directory / "run.json"), "simulation": True},
                     ensure_ascii=False))


def add_application_usage(state):
    from app_usage import usage_review

    try:
        state["applications"] = sorted(usage_review(), key=lambda app: app["name"].casefold())
    except OSError:
        state["applications"] = []
        state["warnings"].append("本次读取 Windows 应用盘点时遇到权限或系统错误。")


def _git_evidence(path):
    """只读检查目录是否含未提交/未推送内容，作为"是否还在用"的证据。"""
    try:
        if not (Path(path) / ".git").exists():
            return None
    except OSError:
        return None

    def git(*args):
        try:
            result = subprocess.run(["git", "-C", path, *args], capture_output=True,
                                    text=True, timeout=6, errors="replace")
            return result.returncode == 0, (result.stdout or "").strip()
        except (OSError, subprocess.SubprocessError):
            return False, ""

    ok, status = git("status", "--porcelain")
    if not ok:
        return None
    if status:
        return f"Git 仓库有 {len(status.splitlines())} 项未提交改动，删除会丢失，建议保留"
    ok, ahead = git("rev-list", "--count", "@{u}..HEAD")
    if ok and ahead.isdigit() and int(ahead) > 0:
        return f"Git 仓库干净，但有 {ahead} 个提交未推送，建议保留"
    return "Git 仓库干净且无未推送提交，可考虑迁移而非删除"


RECENT_DAYS = 7
EXPLAIN_INSIDE_MIN = 512 * 1024 ** 2
EXPLAIN_INSIDE_LIMIT = 40
EXPLAIN_INSIDE_SECONDS = 0.4
EXPLAIN_TOTAL_SECONDS = 20
# 下钻：只给大目录建两层树，节点数受限，避免为了展示再扫一遍全盘
TREE_MIN_BYTES = 1024 ** 3
TREE_ROWS = 12
TREE_SECONDS = 1.0
TREE_CHILDREN = 12
TREE_NEST_MIN = 256 * 1024 ** 2
TREE_NEST_COUNT = 3
TREE_KIDS = 8

GAME_HINTS = ("game", "游戏", "dnf", "naraka", "永劫", "飞车", "wegame", "steam", "epic")
GAME_LABELS = {
    "dnf": "《地下城与勇士》游戏客户端（腾讯）",
    "地下城与勇士": "《地下城与勇士》游戏客户端（腾讯）",
    "naraka": "《永劫无间》游戏客户端（网易）",
    "永劫无间": "《永劫无间》游戏客户端（网易）",
    "qq飞车": "《QQ飞车》游戏客户端（腾讯）",
    "飞车": "《QQ飞车》游戏客户端（腾讯）",
}
# 启动器托管的游戏：注册表里查不到卸载登记，但平台那边一定有卸载入口。
# 文案要指名道姓，不能只说"去启动器里卸"——用户不知道该打开哪个。
GAME_PLATFORMS = {
    "dnf": ("WeGame", "打开 WeGame › 左侧「游戏库」› 找到该游戏 › 右键「卸载」"),
    "地下城与勇士": ("WeGame", "打开 WeGame › 左侧「游戏库」› 找到该游戏 › 右键「卸载」"),
    "naraka": ("网易游戏 / Steam（看你在哪买的）",
               "网易端：打开网易游戏平台 › 我的游戏 › 卸载；Steam 端：库 › 右键 › 管理 › 卸载"),
    "永劫无间": ("网易游戏 / Steam（看你在哪买的）",
                 "网易端：打开网易游戏平台 › 我的游戏 › 卸载；Steam 端：库 › 右键 › 管理 › 卸载"),
    "qq飞车": ("WeGame", "打开 WeGame › 左侧「游戏库」› 找到该游戏 › 右键「卸载」"),
    "飞车": ("WeGame", "打开 WeGame › 左侧「游戏库」› 找到该游戏 › 右键「卸载」"),
}
# 游戏目录里常见的自带卸载器（只在安装目录根层认，避免误跑组件目录里的卸载器）
LOCAL_UNINSTALLERS = ("uninstall.exe", "uninst.exe", "unins000.exe")


def _local_uninstaller(location, depth=2):
    """安装目录里的自带卸载程序。返回 (路径, 是否在根层)。
    根层的才敢代跑；一层子目录里的只用来提示，避免误跑启动器或组件卸载器。"""
    root = Path(str(location or ""))
    if not str(root) or not root.is_dir():
        return "", False
    for name in LOCAL_UNINSTALLERS:
        candidate = root / name
        if candidate.is_file():
            return str(candidate), True
    if depth < 2:
        return "", False
    skip = ("launcher", "redist", "directx", "vcredist", "tgp", "dotnet", "common")
    try:
        children = sorted(root.iterdir())
    except OSError:
        return "", False
    for child in children:
        if not child.is_dir() or any(word in child.name.casefold() for word in skip):
            continue
        for name in LOCAL_UNINSTALLERS:
            candidate = child / name
            if candidate.is_file():
                return str(candidate), False
    return "", False


def _key_path(path):
    return str(path or "").replace("/", "\\").rstrip("\\").casefold()


def _is_appdata(path):
    return "\\appdata\\" in _key_path(path)


def installed_app_index():
    """从注册表读已安装软件：名称、安装位置、发行方、安装日期。读不到就返回空。"""
    try:
        from app_usage import installed_entries
    except ImportError:
        return []
    items = []
    try:
        for values in installed_entries():
            name = str(values.get("DisplayName") or "").strip()
            location = str(values.get("InstallLocation") or "").strip().strip('"')
            if not name or not re.match(r"^[A-Za-z]:", location):
                continue
            items.append({"name": name, "path": _key_path(location),
                          "publisher": str(values.get("Publisher") or "").strip(),
                          "installDate": str(values.get("InstallDate") or "").strip()})
    except OSError:
        return []
    items.sort(key=lambda item: -len(item["path"]))
    return items


# ── 卸载执行：只调用软件自己登记的卸载程序，绝不直接删目录 ──────────────────────
# 这些是系统组件、运行库、驱动：即使注册表里有卸载串，也不代跑，避免把系统搞坏。
UNINSTALL_GUARDED = (
    "microsoft visual c++", "visual c++ redistributable", "microsoft .net", ".net runtime",
    "windows driver", "driver package", "realtek", "nvidia", "amd radeon", "intel(r)",
    "microsoft edge", "microsoft windows", "windows software development kit", "windows sdk",
    "security update", "hotfix", "microsoft update", "windows defender", "antivirus",
    "microsoft visual studio installer",
)
MSI_GUID_RE = re.compile(
    r"\{[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\}")
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"


def _split_command(text):
    """把 UninstallString 拆成 argv：尊重引号，保留带空格的路径，展开 %ProgramFiles% 这类变量。"""
    text = os.path.expandvars(str(text or "").strip())
    tokens, buf, quoted = [], [], False
    for char in text:
        if char == '"':
            quoted = not quoted
        elif char in " \t" and not quoted:
            if buf:
                tokens.append("".join(buf))
                buf = []
        else:
            buf.append(char)
    if buf:
        tokens.append("".join(buf))
    return tokens


def _uninstall_index():
    """注册表卸载登记：安装位置 → 名称、卸载串、静默串、MSI 产品码。"""
    try:
        from app_usage import installed_records
    except ImportError:
        return []
    items = []
    seen = set()
    for record in installed_records():
        values = record["values"]
        location = os.path.expandvars(str(values.get("InstallLocation") or "").strip().strip('"'))
        if not re.match(r"^[A-Za-z]:", location):
            continue
        name = str(values.get("DisplayName") or "").strip()
        key = (name.casefold(), _key_path(location))
        if key in seen:            # 同一软件在 HKCU/HKLM、32/64 位视图里重复登记，只留一条
            continue
        seen.add(key)
        items.append({
            "path": _key_path(location), "location": location,
            "name": name,
            "publisher": str(values.get("Publisher") or "").strip(),
            "version": str(values.get("DisplayVersion") or "").strip(),
            "hive": record["hive"], "view": record["view"], "subkey": record["subkey"],
            "command": str(values.get("UninstallString") or "").strip(),
            "quiet": str(values.get("QuietUninstallString") or "").strip(),
            "msi": str(values.get("WindowsInstaller") or "").strip().casefold() in ("1", "true"),
            "product": str(values.get("ProductCode") or "").strip(),
        })
    # 路径越长越精确；同路径优先机器级（HKLM）与 64 位视图，卸载权限更完整
    items.sort(key=lambda item: (-len(item["path"]), item["hive"] != "HKLM", item["view"] != 0x0100))
    return items


def _is_system_executable(path):
    """Windows 目录里的可执行文件不当卸载器（msiexec 单独处理）。"""
    try:
        system = Path(os.environ.get("SystemRoot", r"C:\Windows")).resolve()
        resolved = Path(path).resolve()
    except OSError:
        return False
    return system in resolved.parents


def uninstall_plan(row, index, steam=None):
    """给一个已安装目录生成卸载方案；没有把握就返回 None（宁可不给，也不乱跑命令）。"""
    location = _key_path(row.get("path"))
    if not location:
        return None
    record = next((item for item in index if item["path"] == location), None)
    if record is not None:
        name = record["name"]
        if any(word in f"{name} {record['publisher']}".casefold() for word in UNINSTALL_GUARDED):
            return None
        command, quiet = record["command"], record["quiet"]
        method, product = "", ""
        if record["msi"] or command.casefold().startswith("msiexec"):
            product = record["product"] or (MSI_GUID_RE.search(command).group(0)
                                            if MSI_GUID_RE.search(command) else "")
            if not product:
                return None
            method = "msi"
        elif command:
            tokens = _split_command(command)
            exe = Path(tokens[0]) if tokens else None
            if not exe or not exe.is_file() or _is_system_executable(exe):
                return None
            method = "exe"
        else:
            return None
        return {
            "name": name, "publisher": record["publisher"], "version": record["version"],
            "installLocation": record["location"], "hive": record["hive"],
            "view": record["view"], "subkey": record["subkey"],
            "method": method, "productCode": product,
            "silentAvailable": bool(quiet) or method == "msi",
            "needsAdmin": record["hive"] == "HKLM",
            "source": "注册表卸载登记",
        }
    # Steam 游戏：注册表里没有，走 Steam 自己的卸载入口
    steam = steam or {}
    match = next(((key, value) for key, value in steam.items()
                  if location == key or location.startswith(key + "\\")), None)
    if match and match[1].get("appid"):
        key, value = match
        if not Path(str(row.get("path"))).is_dir():
            return None
        return {
            "name": value.get("name") or row.get("name"), "publisher": "Steam",
            "version": "", "installLocation": str(row.get("path")),
            "method": "steam", "appid": str(value["appid"]), "productCode": "",
            "silentAvailable": False, "needsAdmin": False, "source": "Steam 清单",
        }
    # 游戏类但没有可调用的卸载程序（启动器托管）：只给正确做法，不代跑、也不建议删目录
    game = _game_label(row.get("name"))
    if game and str(row.get("name") or "").casefold() not in ("steam", "epic games", "wegame"):
        platform, entry = (GAME_PLATFORMS.get(str(row.get("name") or "").casefold().strip())
                           or GAME_PLATFORMS.get(game)
                           or ("它的官方启动器", "在启动器里找到该游戏 › 卸载"))
        local, at_root = _local_uninstaller(row.get("path"))
        hint = (f"这台游戏由 {platform} 管理，Windows 的卸载登记里没有它，所以我不能替你点。"
                f"正确做法：{entry}。直接删目录会残留注册表、反作弊和运行库。")
        if local:
            hint += (f" 它自己还带了一个卸载器（{local}），你也可以直接双击它，"
                     f"在向导里看清是卸载游戏本体再确认；"
                     f"{'' if at_root else '不过优先用平台那边的入口，平台会一并清掉反作弊和运行库。'}")
        return {
            "name": game, "publisher": "", "version": "",
            "installLocation": str(row.get("path")), "method": "manual",
            "productCode": "", "silentAvailable": False, "needsAdmin": False,
            "source": "启动器托管", "platform": platform, "entry": entry,
            "localUninstaller": local, "hint": hint,
        }
    return None


def _registry_values(plan):
    """按方案里的原始登记重新读取注册表，不采用页面或存档里的命令文本。"""
    import winreg
    hive = winreg.HKEY_LOCAL_MACHINE if plan.get("hive") == "HKLM" else winreg.HKEY_CURRENT_USER
    with winreg.OpenKey(hive, UNINSTALL_KEY + "\\" + str(plan.get("subkey")),
                        0, winreg.KEY_READ | int(plan.get("view") or 0)) as key:
        return dict(winreg.EnumValue(key, i)[:2] for i in range(winreg.QueryInfoKey(key)[1]))


def _registry_gone(plan):
    import winreg
    hive = winreg.HKEY_LOCAL_MACHINE if plan.get("hive") == "HKLM" else winreg.HKEY_CURRENT_USER
    try:
        with winreg.OpenKey(hive, UNINSTALL_KEY + "\\" + str(plan.get("subkey")),
                            0, winreg.KEY_READ | int(plan.get("view") or 0)):
            return False
    except FileNotFoundError:
        return True
    except OSError:
        return None


def uninstall_target(plan):
    """执行前复核：登记还在、名称没变、卸载程序存在。返回 (argv, 是否静默)。"""
    if not plan or plan.get("method") not in ("msi", "exe"):
        raise ValueError("这条记录没有可用的卸载登记，请在 Windows 设置里手动卸载。")
    try:
        values = _registry_values(plan)
    except OSError:
        raise ValueError("注册表里已找不到这条安装登记，可能已经卸载或升级，请重新扫描。")
    name = str(values.get("DisplayName") or "").strip()
    if name.casefold() != str(plan.get("name") or "").casefold():
        raise ValueError("安装登记的名称已变化，为安全起见请重新扫描后再决定。")
    command = str(values.get("UninstallString") or "").strip()
    quiet = str(values.get("QuietUninstallString") or "").strip()
    product = str(values.get("ProductCode") or "").strip() or str(plan.get("productCode") or "")
    if plan["method"] == "msi":
        product = product or (MSI_GUID_RE.search(command).group(0)
                              if MSI_GUID_RE.search(command) else "")
        if not product:
            raise ValueError("找不到 MSI 产品码，无法调用系统安装服务卸载。")
        return ["msiexec.exe", "/x", product, "/qn", "/norestart"], True
    if quiet:
        tokens = _split_command(quiet)
        silent = True
    else:
        tokens = _split_command(command)
        silent = False
    if not tokens:
        raise ValueError("卸载命令为空，无法执行。")
    exe = Path(tokens[0])
    if not exe.is_file():
        raise ValueError(f"卸载程序不存在：{exe}")
    if _is_system_executable(exe):
        raise ValueError("卸载程序位于系统目录，已拒绝代为执行。")
    return tokens, silent


class _SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("fMask", ctypes.c_ulong), ("hwnd", wintypes.HWND),
        ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR),
        ("lpParameters", wintypes.LPCWSTR), ("lpDirectory", wintypes.LPCWSTR),
        ("nShow", ctypes.c_int), ("hInstApp", ctypes.c_void_p), ("lpIDList", ctypes.c_void_p),
        ("lpClass", wintypes.LPCWSTR), ("hkeyClass", ctypes.c_void_p),
        ("dwHotKey", wintypes.DWORD), ("hIcon", ctypes.c_void_p), ("hProcess", ctypes.c_void_p),
    ]


def _shell_execute(exe, params, *, admin=False, wait_ms=60000):
    """用 ShellExecuteEx 启动卸载程序：支持 UAC 提权、正确处理带空格的参数。"""
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_SHELLEXECUTEINFOW)]
    shell32.ShellExecuteExW.restype = wintypes.BOOL
    info = _SHELLEXECUTEINFOW()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = 0x00000040 | 0x00000400          # NOCLOSEPROCESS | FLAG_NO_UI
    info.lpVerb = "runas" if admin else "open"
    info.lpFile = str(exe)
    info.lpParameters = params or None
    info.nShow = 1
    if not shell32.ShellExecuteExW(ctypes.byref(info)):
        error = ctypes.get_last_error()
        if error == 1223:
            raise ValueError("你取消了管理员授权，卸载没有执行。")
        raise OSError(f"无法启动卸载程序（系统错误 {error}）")
    if not info.hProcess:
        return None, False
    try:
        waited = kernel32.WaitForSingleObject(info.hProcess, int(wait_ms))
        code = wintypes.DWORD()
        kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(code))
        return int(code.value), waited == 258
    finally:
        kernel32.CloseHandle(info.hProcess)


def _running_under(location):
    """有没有进程正从这个目录运行；有就不能卸载。"""
    try:
        from app_usage import running_executables
        running = running_executables()
    except (ImportError, OSError):
        return ""
    root = Path(str(location or ""))
    if not str(root):
        return ""
    for exe in running:
        if root == exe.parent or root in exe.parents:
            return exe.name
    return ""


def _uninstall_state(plan):
    """卸载是否完成：注册表登记是否消失、安装目录是否还在。
    注册表读不到时 gone 为 None，此时只能靠目录是否存在判断。"""
    gone = _registry_gone(plan)
    location = str(plan.get("installLocation") or "")
    exists = bool(location) and Path(location).exists()
    return gone, exists


def _uninstall_done(gone, exists, has_path):
    if gone is True:
        return True
    return bool(has_path) and not exists


def execute_uninstall(plan, timeout=300):
    """调用官方卸载程序并复核结果；绝不为了"删干净"去删目录。"""
    if not plan or not plan.get("method"):
        raise ValueError("这条记录没有可用的卸载登记，请在 Windows 设置里手动卸载。")
    name = str(plan.get("name") or "该软件")
    if plan.get("method") == "manual":
        # 启动器托管的游戏：系统里没有可调用的卸载程序，我不代跑，只把正确入口说清。
        return {"status": "待你手动完成", "statusKey": "manual",
                "note": plan.get("hint") or "请在它的官方入口卸载，不要直接删目录。"}
    if plan["method"] == "steam":
        appid = str(plan.get("appid") or "")
        if not appid.isdigit():
            raise ValueError("Steam 应用编号无效，请在 Steam 里手动卸载。")
        _shell_execute(f"steam://uninstall/{appid}", None, wait_ms=1500)
        target = Path(str(plan.get("installLocation") or ""))
        deadline = time.monotonic() + min(timeout, 180)
        while time.monotonic() < deadline:
            if not target.exists():
                return {"status": "完成", "statusKey": "done",
                        "note": f"已通过 Steam 卸载 {name}，安装目录已移除。"}
            time.sleep(3)
        return {"status": "待你确认", "statusKey": "pending", "note": (
            f"已打开 Steam 的卸载确认窗口，请在 Steam 里点「卸载」完成；"
            f"目录 {target} 仍在，说明还没执行。")}
    busy = _running_under(plan.get("installLocation"))
    if busy:
        raise ValueError(f"{name} 正在运行（{busy}），请先退出该程序再卸载。")
    # v1.5.8：卸载前先量一次安装目录，执行后再量一次，分别报告"目录减少"与"登记是否移除"。
    location = str(plan.get("installLocation") or "")
    before_bytes = _dir_bytes(location)[0] if location and Path(location).is_dir() else 0
    try:
        tokens, silent = uninstall_target(plan)
    except ValueError as exc:
        # v1.6.1：登记可能已被上一轮（同名重试）或其它卸载器移除。
        # 按现场判断，不能一律当作"拒绝代跑"，否则会把已经成功的卸载报成失败。
        still_there = bool(location) and Path(location).is_dir() and _dir_bytes(location)[0] > 0
        if not still_there:
            note = ("该软件的卸载登记已不存在，安装目录也已清空；"
                    "按「已完成（此前已卸载）」登记，不需要再操作。")
            _audit_uninstall(plan, "完成", note, "静默", None)
            return {"status": "完成", "statusKey": "done", "note": note,
                    "beforeBytes": before_bytes, "afterBytes": 0, "reducedBytes": before_bytes,
                    "registryGone": True}
        raise ValueError(
            f"{exc} 但安装目录仍在（{location}）。请到「设置 › 应用」手动卸载，"
            "或修复安装后再卸载。")
    exe = tokens[0]
    if not Path(exe).is_absolute():
        exe = shutil.which(exe) or exe
    params = subprocess.list2cmdline(tokens[1:])
    deadline = time.monotonic() + max(UNINSTALL_POLL_MIN_SECONDS, timeout)
    code, timed_out = _shell_execute(
        exe, params, admin=bool(plan.get("needsAdmin")),
        wait_ms=min(120000, max(30000, timeout * 1000 // 2)))
    has_path = bool(plan.get("installLocation"))
    gone, exists = _uninstall_state(plan)
    while not _uninstall_done(gone, exists, has_path) and time.monotonic() < deadline:
        time.sleep(3)
        gone, exists = _uninstall_state(plan)
    mode = "静默" if silent else "向导"
    after_bytes = _dir_bytes(location)[0] if location and Path(location).is_dir() else 0
    reduced = max(0, before_bytes - after_bytes)
    evidence = {"beforeBytes": before_bytes, "afterBytes": after_bytes,
                "reducedBytes": reduced, "registryGone": bool(gone)}
    size_text = f"安装目录减少 {reduced/1024**3:.2f} GiB"
    if _uninstall_done(gone, exists, has_path):
        left = "" if not exists else (
            f" 安装目录仍有残留（{location}），确认无用后可单独清理。")
        note = (f"已调用官方卸载程序（{mode}）：卸载登记已移除，{size_text}。{left}"
                f" 文档、存档和应用配置保留未动。")
        if timed_out:
            note = f"已调用官方卸载程序（{mode}）：卸载登记已移除，{size_text}。{left}"
        _audit_uninstall(plan, "完成", note, mode, code)
        return {"status": "完成", "statusKey": "done", "note": note, **evidence}
    if not exists:
        note = (f"已调用官方卸载程序（{mode}）：安装目录已删除（{size_text}），"
                f"但卸载登记仍在，待确认。")
        _audit_uninstall(plan, "部分完成", note, mode, code)
        return {"status": "部分完成", "statusKey": "partial", "note": note, **evidence}
    if reduced:
        note = (f"已调用官方卸载程序（{mode}，退出码 {code}）：{size_text}，"
                f"剩余 {after_bytes/1024**3:.2f} GiB 未清理。"
                f"可能还在卸载中，或需要你在弹出的窗口里继续确认；"
                f"确认剩余目录无用后可在本任务里继续处理。")
        _audit_uninstall(plan, "部分完成", note, mode, code)
        return {"status": "部分完成", "statusKey": "partial", "note": note, **evidence}
    note = (f"已调用官方卸载程序（{mode}，退出码 {code}），安装目录大小未变化："
            f"{location}。可能仍在等待你在弹出的窗口里确认，完成后请回到本对话复核。")
    _audit_uninstall(plan, "待你确认", note, mode, code)
    return {"status": "待你确认", "statusKey": "pending", "note": note, **evidence}


def _audit_uninstall(plan, result, note, mode, code):
    try:
        audit = storage_root() / "audit"
        audit.mkdir(parents=True, exist_ok=True)
        line = {"time": timestamp(), "name": plan.get("name"),
                "publisher": plan.get("publisher"), "method": plan.get("method"),
                "mode": mode, "exitCode": code, "result": result,
                "installLocation": plan.get("installLocation"), "note": str(note)[:300]}
        with (audit / "uninstalls.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(line, ensure_ascii=False) + "\n")
    except OSError:
        pass


def steam_app_index():
    """读 Steam 库清单：安装目录 → 名称 + 最后启动时间。拿不到就返回空。"""
    index = {}
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
            steam = Path(str(winreg.QueryValueEx(key, "SteamPath")[0]).replace("/", "\\"))
    except (OSError, ValueError, IndexError):
        return index
    libraries = [steam]
    try:
        text = (steam / "steamapps" / "libraryfolders.vdf").read_text(
            encoding="utf-8", errors="ignore")
        for value in re.findall(r'"path"\s+"([^"]+)"', text):
            if re.match(r"^[A-Za-z]:", value):
                libraries.append(Path(value.replace("\\\\", "\\")))
    except OSError:
        pass
    for library in dict.fromkeys(libraries):
        try:
            manifests = list((library / "steamapps").glob("appmanifest_*.acf"))
        except OSError:
            continue
        for manifest in manifests:
            try:
                text = manifest.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            fields = dict(re.findall(r'"([^"]+)"\s+"([^"]*)"', text))
            name = fields.get("name") or ""
            folder = fields.get("installdir") or ""
            if not name or not folder:
                continue
            last = fields.get("LastPlayed") or "0"
            path = library / "steamapps" / "common" / folder
            index[_key_path(path)] = {
                "name": name,
                "lastPlayed": int(last) if last.isdigit() else 0,
                "appid": manifest.stem.split("_")[-1],
            }
    return index


def _launch_index():
    """Windows 启动记录（UserAssist）→ 目录最后启动时间。只覆盖通过资源管理器启动的程序。"""
    try:
        from app_usage import last_recorded_launches
        launches = last_recorded_launches()
    except (ImportError, OSError):
        return {}
    mapping = {}
    for path, stamp in launches.items():
        current = Path(path)
        for _ in range(2):          # exe 所在目录、上一级（通常就是安装目录）
            current = current.parent
            if len(current.parts) < 3:
                break
            key = _key_path(current)
            mapping[key] = max(mapping.get(key, 0), stamp)
    return mapping


def _app_index(state):
    """安装位置索引：注册表安装信息 + 应用盘点里的可执行文件路径。"""
    items = installed_app_index()
    for app in state.get("applications") or []:
        raw = str(app.get("path") or "")
        if not re.match(r"^[A-Za-z]:", raw):
            continue
        current = Path(raw)
        if current.suffix:
            current = current.parent
        for _ in range(2):
            parts = [part for part in str(current).replace("/", "\\").split("\\") if part]
            if len(parts) < 3:      # 盘根、盘根这类过宽的容器不参与匹配
                break
            items.append({"name": str(app.get("name") or ""),
                          "publisher": str(app.get("publisher") or ""),
                          "path": _key_path(current), "installDate": ""})
            current = current.parent
    items.sort(key=lambda item: -len(item["path"]))
    return items


def _match_app(path, apps):
    key = _key_path(path)
    for app in apps:
        base = app.get("path") or ""
        if base and (key == base or key.startswith(base + "\\")):
            return app
    return None


def _looks_like_game(row, app=None):
    app = app or {}
    text = " ".join(str(value or "") for value in (
        row.get("name"), row.get("path"), app.get("name"), app.get("publisher"))).casefold()
    return any(word in text for word in GAME_HINTS)


def _game_label(name):
    low = str(name or "").casefold()
    for key, label in GAME_LABELS.items():
        if key in low:
            return label
    return ""


def _what_is(row, app, steam_app):
    name = str(row.get("name") or "")
    if steam_app:
        return f"{steam_app['name']}（Steam 应用）"
    game = _game_label(name)
    if game:
        return game
    if app and app.get("name"):
        publisher = f"，{app['publisher']}" if app.get("publisher") else ""
        kind = "游戏" if _looks_like_game(row, app) else "软件"
        return f"{app['name']}{publisher} —— {kind}的安装/数据目录"
    purpose = str(row.get("purpose") or "")
    if purpose and purpose != "一般数据目录":
        return purpose
    glossary = NAME_GLOSSARY.get(name.casefold())
    if glossary:
        return glossary
    return (f"「{name}」：未登记的目录（不是通过安装程序装的，"
            f"可能是便携软件、解压出来的工具或手动整理的数据）")


def _change_hint(row, app, steam_app):
    name = str(row.get("name") or "").casefold()
    if steam_app:
        return "直接删目录会破坏 Steam 安装；应该在 Steam 里卸载，重装要重新下载。"
    if name in SYSTEM_TOP:
        return ("系统或软件安装容器，不能整体删、也不能整体搬；"
                "要处理请展开到下面具体的软件/游戏，逐个卸载或搬迁。")
    if name == "steam":
        return ("Steam 客户端：卸载前先确认游戏库位置；卸载客户端不会删账号，"
                "但 steamapps 里的游戏可能一起被删。")
    if name in SYSTEM_FEATURES:
        return SYSTEM_FEATURES[name]
    if name == "users":
        return ("用户账户容器，不能整体删、也不能整体搬；"
                "要处理请进入具体账户的桌面/文档/下载或应用数据目录。")
    if _is_appdata(row.get("path")):
        return "这是应用数据（配置/缓存），不是安装目录；不要整体删，清理请在对应软件里做。"
    if _looks_like_game(row, app):
        return ("直接删目录会让游戏打不开、也无法正常卸载；应走卸载入口。"
                "重装要重新下载，账号数据通常在服务器、不会丢。")
    if app and app.get("name"):
        return "直接删目录会让软件打不开、也无法正常卸载；应走卸载入口，之后可以重装。"
    purpose = str(row.get("purpose") or "")
    kind = str(row.get("kind") or "")
    if kind == "cache" or "缓存" in purpose:
        return "可删，应用会重新生成；删后第一次启动可能变慢。"
    if "下载" in purpose:
        return "删了要重新下载；确认里面没有还要用的安装包或文件。"
    if "备份" in purpose:
        return "删掉这份备份就没了；确认另一份可用、或确实不需要再动。"
    if "笔记" in purpose or "资料" in purpose or "知识" in purpose:
        return "删了不可恢复；建议先搬迁或另做备份。"
    if re.search(r"Git|项目|工作区|源码", purpose):
        return "删除会丢失源码和提交历史；搬迁后需要在编辑器里重新打开。"
    if "视频" in purpose:
        return "工程文件删了不可恢复；确认成片已导出、素材另有备份再动。"
    if kind == "system" or "系统" in purpose:
        return "系统目录，不要删也不要搬；删了系统可能起不来。"
    return "用途还没确认，建议先搬迁或保留；确认真实内容后再决定。"


def _last_used(row, app, steam_app, launches, now):
    key = _key_path(row.get("path"))
    stamp, source = 0, ""
    if steam_app and steam_app.get("lastPlayed"):
        stamp, source = steam_app["lastPlayed"], "Steam 启动记录"
    if (launches.get(key) or 0) > stamp:
        stamp, source = launches[key], "Windows 启动记录"
    if stamp:
        days = max(0, int((now - stamp) // DAY))
        return {"days": days, "date": time.strftime("%Y-%m-%d", time.localtime(stamp)),
                "source": source, "kind": "launch",
                "text": f"{days} 天前启动（{source}）"}
    if app and re.fullmatch(r"\d{8}", str(app.get("installDate") or "")):
        raw = app["installDate"]
        date = f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"
        return {"days": None, "date": date, "source": "安装信息", "kind": "install",
                "text": f"安装于 {date}（注册表只有安装时间，没有使用时间）"}
    modified = str(row.get("modified") or "")
    if modified:
        return {"days": None, "date": modified, "source": "文件改动", "kind": "activity",
                "text": f"最近有文件改动 {modified}（不代表用过）"}
    return {"days": None, "date": "", "source": "", "kind": "unknown",
            "text": "系统没有使用记录，无法判断"}


def _inside_items(row, deadline):
    """列出一级子目录的大小与占比，用有限预算，避免为了解释再扫一遍全盘。"""
    path = Path(str(row.get("path") or ""))
    try:
        if not path.is_dir() or is_link(path.lstat()):
            return []
    except OSError:
        return []
    budget = min(EXPLAIN_INSIDE_SECONDS, max(0.05, deadline - time.monotonic()))
    if budget <= 0:
        return []
    try:
        children, _ = inspect_volume(path.drive[:1].upper(), budget, path)
    except OSError:
        return []
    total = row.get("bytes") or sum(child.get("bytes") or 0 for child in children)
    items = [{"name": child["name"], "bytes": child.get("bytes") or 0,
              "share": round((child.get("bytes") or 0) / total, 3) if total else 0,
              "partial": bool(child.get("pending"))}
             for child in children if (child.get("bytes") or 0) > 0]
    items.sort(key=lambda item: -item["bytes"])
    return items[:5]


def _no_action_reason(row):
    if str(row.get("name") or "").casefold() in SYSTEM_TOP:
        return "系统或软件安装容器，仅展示；具体软件/游戏会单独列出。"
    if str(row.get("name") or "").casefold() in SYSTEM_FEATURES:
        return "系统功能/开发工具，仅展示；要关闭请走 Windows 功能或它自己的安装程序。"
    if _is_appdata(row.get("path")):
        return "应用数据目录（不是安装目录）：不要整体删；清理请在对应软件的设置里做。"
    if row.get("kind") == "installed-app":
        return "已安装软件：确认不用了请走卸载入口，不要直接删目录。"
    if row.get("pending") or row.get("errors"):
        return "扫描未完成或部分不可读，无法安全处理，仅展示。"
    if (row.get("bytes") or 0) < PROPOSAL_MIN:
        return "未达到处理门槛（小于 1 GiB），仅展示。"
    return "未识别为可搬迁/可清理类型，仅展示；可展开看里面是什么。"


def _children_of(path, disk, seconds):
    """列一层的子项（含文件）与大小，限时扫描，读不完标 partial。"""
    try:
        rows, _ = inspect_volume((disk or "").upper(), seconds, Path(path))
    except (OSError, ValueError):
        return []
    items = [{"name": row["name"], "bytes": row.get("bytes") or 0,
              "dir": bool(row.get("directory")), "partial": bool(row.get("pending"))}
             for row in rows if (row.get("bytes") or 0) > 0]
    items.sort(key=lambda item: -item["bytes"])
    return items


def build_tree(row, deadline):
    """两层目录树：大目录里到底谁占的。只读、限时、限节点数，不再全盘扫。"""
    total = row.get("bytes") or 0
    budget = min(TREE_SECONDS, max(0.1, deadline - time.monotonic()))
    items = _children_of(row["path"], row.get("disk"), budget)[:TREE_CHILDREN]
    for item in items:
        item["share"] = min(1.0, round(item["bytes"] / total, 3)) if total else 0
    for item in [i for i in items if i["dir"] and i["bytes"] >= TREE_NEST_MIN][:TREE_NEST_COUNT]:
        remaining = deadline - time.monotonic()
        if remaining <= 0.2:
            break
        kids = _children_of(Path(row["path"]) / item["name"], row.get("disk"),
                            min(0.6, remaining / 3))[:TREE_KIDS]
        for kid in kids:
            kid["share"] = min(1.0, round(kid["bytes"] / item["bytes"], 3)) if item["bytes"] else 0
        item["kids"] = kids
    return items


def annotate_found(state, total_seconds=EXPLAIN_TOTAL_SECONDS):
    """给每个扫描项补上「是什么 / 里面有什么 / 动了会怎样 / 多久没用」。"""
    apps = _app_index(state)
    steam = steam_app_index()
    launches = _launch_index()
    now = time.time()
    rows = [row for row in state.get("found", []) if row.get("path")]
    rows.sort(key=lambda row: -(row.get("bytes") or 0))
    deadline = time.monotonic() + max(2, total_seconds)
    tree_deadline = time.monotonic() + max(3, total_seconds * 0.8)
    budgeted = 0
    tree_rows = 0
    proposal_ids = {prop.get("id") for prop in state.get("proposals", [])}
    for row in rows:
        path = str(row.get("path") or "")
        appdata = _is_appdata(path)
        app = None if appdata else _match_app(path, apps)
        steam_app = None if appdata else steam.get(_key_path(path))
        row["explain"] = {
            "what": _what_is(row, app, steam_app),
            "inside": [],
            "ifChange": _change_hint(row, app, steam_app),
        }
        used = _last_used(row, app, steam_app, launches, now)
        row["lastUsed"] = used
        row["recent"] = used.get("kind") == "launch" and (used.get("days") or 0) <= RECENT_DAYS
        # 大目录先往下看一眼：两层树，回答"这 100 GiB 到底是谁占的"；
        # 树已经算过就直接复用，"里面"不必再扫一遍。
        tree = []
        if (row.get("directory") and (row.get("bytes") or 0) >= TREE_MIN_BYTES
                and tree_rows < TREE_ROWS and time.monotonic() < tree_deadline):
            tree = build_tree(row, tree_deadline)
            tree_rows += 1
            if tree:
                row["tree"] = tree
        if (row.get("directory") and (row.get("bytes") or 0) >= EXPLAIN_INSIDE_MIN
                and budgeted < EXPLAIN_INSIDE_LIMIT and time.monotonic() < deadline):
            row["explain"]["inside"] = (
                [{key: item.get(key) for key in ("name", "bytes", "share", "partial")}
                 for item in tree[:5]] if tree else _inside_items(row, deadline))
            budgeted += 1
        if row["id"] not in proposal_ids and row.get("kind") != "system":
            row.setdefault("actionHint", _no_action_reason(row))


GENERIC_APP_NAMES = {"microsoft", "tencent", "epic games", "windows kits", "wsl",
                     "program files", "program files (x86)", "common files"}
SYSTEM_FEATURES = {
    "wsl": "Windows 的 Linux 子系统（系统功能），不要删目录；要在“启用或关闭 Windows 功能”里关闭。",
    "windows kits": "Windows SDK 开发工具包，属于开发环境；不需要时用它的安装程序卸载。",
}


def add_installed_app_proposals(state, index=None):
    """把已安装的软件/游戏摆上待办：附带官方卸载方案，能代跑；不直接删目录。"""
    apps = _app_index(state)
    index = _uninstall_index() if index is None else index
    steam = steam_app_index()
    existing = {prop.get("id") for prop in state.get("proposals", [])}
    added = 0
    for row in state.get("found", []):
        if row.get("kind") != "installed-app" or row.get("id") in existing:
            continue
        if (row.get("bytes") or 0) < 512 * 1024 ** 2:
            continue
        location = _key_path(row.get("path"))
        if not location:
            continue
        if str(row.get("name") or "").casefold() in GENERIC_APP_NAMES:
            continue
        parts = [part for part in str(row.get("path") or "").replace("/", "\\").split("\\") if part]
        if len(parts) <= 2:          # Program Files 容器本身不生成卸载建议
            continue
        used = row.get("lastUsed") or {}
        if used.get("kind") == "launch" and (used.get("days") if used.get("days") is not None else 999) <= RECENT_DAYS:
            continue
        plan = uninstall_plan(row, index, steam)
        if not plan:
            # 找不到可信的卸载登记：不给"卸载"按钮，只在全部发现里说明清楚。
            if str(row.get("name") or "").casefold() == "steam":
                row.setdefault("actionHint", "Steam 客户端：游戏在 Steam 里管理；"
                                             "不建议卸载客户端，会连带影响已装游戏。")
            else:
                row.setdefault("actionHint", "系统里没有可用的卸载登记，只能手动卸载："
                                             "Windows 设置 › 应用 › 已安装的应用。")
            continue
        explain = row.get("explain") or {}
        size = (row.get("bytes") or 0) / 1024 ** 3
        publisher = f"，{plan['publisher']}" if plan.get("publisher") else ""
        version = (f" {plan['version']}" if plan.get("version")
                   and plan["version"] not in plan["name"] else "")
        if plan["method"] == "manual":
            platform_name = plan.get("platform") or "它的官方启动器"
            mode = f"由 {platform_name} 托管，只能给你正确做法"
            impact = plan.get("hint") or "请用官方卸载入口处理，不要直接删目录。"
            summary = (f"{plan['name']}，{size:.1f} GiB。由 {platform_name} 托管，"
                       f"系统里没有可代跑的卸载程序，需要在那边卸载。")
        else:
            mode = ("静默完成，无需你操作" if plan["silentAvailable"]
                    else ("打开 Steam 的卸载确认窗口" if plan["method"] == "steam"
                          else "打开官方卸载向导，需要你点确认"))
            impact = ((explain.get("ifChange") or "直接删目录会导致软件无法正常卸载。")
                      + " 卸载只移除程序本体和注册表登记；你的文档、存档和应用配置会保留。")
            summary = (f"{plan['name']}{version}{publisher}，{size:.1f} GiB。"
                       f"由它的官方卸载程序完成（{mode}），不直接删目录。")
        state["proposals"].append({
            "id": row["id"], "action": "uninstall", "auto": False, "estimate": row["bytes"],
            "recommendation": summary,
            "impact": impact,
            "target": "Windows 设置 › 应用 › 已安装的应用；找到该软件后点卸载",
            "uninstall": plan,
        })
        existing.add(row["id"])
        added += 1
    return added


def _last_used_evidence(state, row):
    """按目录名/路径匹配应用盘点，给出最后使用时间证据。"""
    name = str(row.get("name") or "").casefold()
    path = str(row.get("path") or "").casefold()
    for app in state.get("applications") or []:
        app_name = str(app.get("name") or "").casefold()
        if not app_name or len(app_name) < 3:
            continue
        if app_name in path or app_name in name or (len(name) >= 3 and name in app_name):
            days = app.get("recordedDays")
            if days is not None:
                return f"Windows 记录上次使用在 {days} 天前"
            return "Windows 无最近启动记录，可能长期未用（也可能只在后台运行）"
    return None


def _sample_fingerprints(root, limit=40):
    """采样目录中最多 limit 个文件的指纹。只读、跳过符号链接，控制开销。"""
    fingerprints = set()
    total = 0
    try:
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = [d for d in dirnames
                           if not (Path(dirpath) / d).is_symlink()]
            for name in filenames:
                total += 1
                if len(fingerprints) >= limit:
                    continue
                path = Path(dirpath) / name
                try:
                    if path.is_symlink():
                        continue
                    size = path.stat().st_size
                    digest = hashlib.blake2b(digest_size=8)
                    digest.update(str(size).encode("ascii"))
                    with path.open("rb") as handle:
                        digest.update(handle.read(8192))
                        if size > 16384:
                            handle.seek(-8192, os.SEEK_END)
                            digest.update(handle.read(8192))
                    fingerprints.add(digest.digest())
                except OSError:
                    continue
            if len(fingerprints) >= limit and total >= limit * 4:
                break
    except OSError:
        pass
    return total, fingerprints


def _latest_file_date(path, max_files=4000):
    """返回目录内最新文件的日期 YYYY-MM-DD（跳过 node_modules/.git），只读。"""
    newest = 0
    count = 0
    for root, dirs, files in os.walk(path, followlinks=False):
        dirs[:] = [d for d in dirs if d.casefold() not in ("node_modules", ".git")]
        for name in files:
            try:
                modified = os.stat(os.path.join(root, name)).st_mtime
                if modified > newest:
                    newest = modified
            except OSError:
                continue
            count += 1
        if count >= max_files:
            break
    from datetime import datetime
    return datetime.fromtimestamp(newest).strftime("%Y-%m-%d") if newest else None


def _family_key(name):
    """把 FoxWrite-V041-Workspace / FoxWrite-IflyTek-Test 归为同一家族 FoxWrite。"""
    parts = re.split(r"[-_\s]+", str(name).strip())
    if not parts or len(parts[0]) < 3:
        return None
    key = parts[0].casefold()
    # desktop / cache 这类通用名不构成"同类项目"，避免误判新旧
    if key in {"desktop", "cache", "temp", "tmp", "appdata", "backup", "test", "www"}:
        return None
    return key


def _git_last_commit(path, timeout=5):
    """只读查询目录 git 最后提交时间 YYYY-MM-DD；非 git 或无提交返回 None。"""
    if not (Path(path) / ".git").exists():
        return None
    try:
        result = subprocess.run(["git", "-C", str(path), "log", "-1", "--format=%ci"],
                                capture_output=True, text=True, timeout=timeout, errors="replace")
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()[:10]
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _classify_stale_role(row, newest_row, sample_limit=40):
    """根据内容相似度 + git 活跃度 + 目录结构，给出旧版本的证据和分档结论。

    返回 (level, evidence)：level 为 high/medium/low，evidence 是可直接展示的依据。
    """
    path = str(row.get("path") or "")
    newest_path = str(newest_row.get("path") or "")
    _, fp_old = _sample_fingerprints(path, sample_limit)
    _, fp_new = _sample_fingerprints(newest_path, sample_limit)
    union = len(fp_old | fp_new)
    ratio = len(fp_old & fp_new) / union if union else 0
    git_date = _git_last_commit(path)
    newest_git = _git_last_commit(newest_path)
    try:
        top_items = [p.name.casefold() for p in list(Path(path).iterdir())[:12]]
    except OSError:
        top_items = []
    has_test_marks = any(k in top_items for k in ("evidence", "fixtures", "program", "stub-mode.txt"))
    has_backup = any("backup" in item for item in top_items)

    evidence = [f"内容采样与主线相似度 {int(ratio*100)}%"]
    if git_date:
        evidence.append(f"git 最后提交 {git_date}")
    else:
        evidence.append("git 不活跃或无提交记录")
    if newest_git:
        evidence.append(f"主线 git 活跃至 {newest_git}")
    if has_test_marks:
        evidence.append("目录是测试证据/日志（evidence、fixtures）")
    if has_backup:
        evidence.append("含备份数据目录")
    # 目录结构与主线相似（同名文件多）也是旧副本的佐证
    try:
        newest_top = {p.name.casefold() for p in list(Path(newest_path).iterdir())[:12]}
        common_top = len(set(top_items) & newest_top)
        if common_top >= 5:
            evidence.append(f"顶层结构有 {common_top} 项与主线同名")
    except OSError:
        common_top = 0

    # 相似度较高、且主线 git 明显更新鲜 → 最可能是被取代的旧副本
    if ratio >= 0.2 and newest_git and (not git_date or git_date < newest_git):
        return "high", "；".join(evidence) + "。较像被主线取代的旧副本，可优先考虑迁移或删除"
    # 内容是测试/日志/备份，与主线不同 → 独立数据，删前需确认结论已归档
    if has_test_marks or has_backup or ratio < 0.1:
        return "medium", "；".join(evidence) + "。与主线内容不同，更像独立测试或备份数据，确认无用后再删"
    return "low", "；".join(evidence) + "。证据不足，建议保留或先迁移"


def compare_project_families(state, stale_days=14):
    """对比同类项目的新旧程度，标记旧版本。只标注、不自动删除。"""
    rows = {r["id"]: r for r in state.get("found", [])}
    families = {}
    for prop in state.get("proposals", []):
        if prop.get("action") not in ("migrate", "app-clean", "delete"):
            continue
        row = rows.get(prop.get("id"))
        if not row or not row.get("directory"):
            continue
        key = _family_key(row.get("name"))
        if not key or (row.get("bytes") or 0) < 64 * 1024**2:
            continue
        families.setdefault(key, []).append((prop, row))

    now = time.time()
    compared = []
    for key, items in families.items():
        if len(items) < 2:
            continue
        dated = []
        for prop, row in items:
            latest = _latest_file_date(str(row.get("path") or ""))
            dated.append({"prop": prop, "row": row, "date": latest})
        dated.sort(key=lambda x: x["date"] or "", reverse=True)
        newest = dated[0]
        for item in dated[1:]:
            date = item["date"]
            days = None
            if date:
                try:
                    from datetime import datetime
                    days = int((now - datetime.strptime(date, "%Y-%m-%d").timestamp()) / DAY)
                except (ValueError, OSError):
                    days = None
            if days is None or days < stale_days:
                continue
            prop = item["prop"]
            level, detail = _classify_stale_role(item["row"], newest["row"])
            note = (f"同组「{key}」中最新的是 {newest['row'].get('name')}（{newest['date'] or '未知'}），"
                    f"这一项最后改动 {date}（约 {days} 天前）。{detail}。删除不可逆，请核实后再决定。")
            compared.append({"family": key, "name": item["row"].get("name"),
                             "path": item["row"].get("path"), "date": date,
                             "days": days, "newer": newest["row"].get("name"),
                             "level": level, "note": note})
    # 幂等：重新生成页面时清空旧标记，避免提示重复叠加
    for prop in state.get("proposals", []):
        prop["staleHints"] = []
    for row in state.get("found", []):
        row.pop("oldVersion", None)
        row.pop("staleLevel", None)
    for item in compared:
        next(p for p in state["proposals"]
             if str((rows.get(p.get("id")) or {}).get("path") or "").casefold()
             == str(item["path"] or "").casefold()).setdefault("staleHints", []).append(item["note"])
        for row in state.get("found", []):
            if str(row.get("path") or "").casefold() == str(item["path"] or "").casefold():
                row["oldVersion"] = True
                row["staleLevel"] = item["level"]
    state["staleProjects"] = compared


def find_duplicate_groups(state, sample_limit=40, max_dirs=30):
    """对大目录做采样比对，找出内容高度相似的目录组（疑似重复，需用户核实）。"""
    rows = {r["id"]: r for r in state.get("found", [])}
    candidates = []
    for prop in state.get("proposals", []):
        if prop.get("action") != "migrate" or prop.get("containedIn"):
            continue
        row = rows.get(prop.get("id"))
        if row and row.get("directory") and (row.get("bytes") or 0) >= 64 * 1024**2:
            candidates.append((prop, row))
    candidates = candidates[:max_dirs]
    fingerprints = {}
    for prop, row in candidates:
        _, fp = _sample_fingerprints(str(row.get("path") or ""), sample_limit)
        if fp:
            fingerprints[prop["id"]] = fp

    groups = []
    ids = list(fingerprints)
    for index, first in enumerate(ids):
        for second in ids[index + 1:]:
            path_a = str(rows[first].get("path") or "").rstrip("\\").casefold()
            path_b = str(rows[second].get("path") or "").rstrip("\\").casefold()
            if path_a.startswith(path_b + "\\") or path_b.startswith(path_a + "\\"):
                continue
            set_a, set_b = fingerprints[first], fingerprints[second]
            common = len(set_a & set_b)
            union = len(set_a | set_b)
            ratio = common / union if union else 0
            if common >= 2 and ratio >= 0.5:
                row_a, row_b = rows[first], rows[second]
                note = (f"与 {row_b.get('path')} 有 {common} 个采样文件内容相同"
                        f"（相似度约 {int(ratio*100)}%），可能是不同版本或备份，请核实后再决定")
                groups.append({
                    "a": row_a.get("path"), "b": row_b.get("path"),
                    "matched": common, "sampled": max(len(set_a), len(set_b)),
                    "ratio": round(ratio, 2), "note": note,
                })
                note_b = (f"与 {row_a.get('path')} 有 {common} 个采样文件内容相同"
                          f"（相似度约 {int(ratio*100)}%），请核实后再决定")
                next(p for p in state["proposals"] if p["id"] == first).setdefault(
                    "duplicateHints", []).append(note)
                next(p for p in state["proposals"] if p["id"] == second).setdefault(
                    "duplicateHints", []).append(note_b)
    state["duplicateGroups"] = groups
    if groups:
        state.setdefault("warnings", []).append(
            "内容查重采用采样比对，只作线索提示，不能替代逐文件核实。")


def add_decision_evidence(state):
    """给每条建议附上判断依据：Git 状态、最后使用时间、最后修改时间。"""
    rows = {r["id"]: r for r in state.get("found", [])}
    for prop in state.get("proposals", []):
        row = rows.get(prop.get("id"))
        if not row or not row.get("directory"):
            continue
        evidence = []
        git_ev = _git_evidence(str(row.get("path") or ""))
        if git_ev:
            evidence.append(git_ev)
        used_ev = (row.get("lastUsed") or {}).get("text") or _last_used_evidence(state, row)
        if used_ev:
            evidence.append(used_ev)
        modified = row.get("modified")
        if modified:
            evidence.append("最后修改 " + str(modified))
        if evidence:
            prop["evidence"] = evidence
            prop["impact"] = (prop.get("impact") or "") + " 判断依据：" + "；".join(evidence) + "。"


def add_review(state, source):
    if "deep" in state or state["mode"] != "deep":
        raise ValueError("只有尚未执行深度选择的深度任务可以更新建议。")
    found = {row["id"]: row for row in state["found"]}
    current = {p["id"]: p for p in state["proposals"]}
    for candidate in load(source):
        row = found[candidate["id"]]
        action = candidate["action"]
        if (action not in ACTIONS or action in ("recycle", "recycle-review") or row["id"] in current
                or row["path"].casefold().endswith("\\$recycle.bin")):
            raise ValueError("请使用未重复的扫描条目和支持的处理方式。")
        entry = {"id": row["id"], "action": action, "estimate": None}
        for field in ("recommendation", "impact", "target"):
            text = candidate[field]
            if not isinstance(text, str) or not text.strip() or len(text) > 600:
                raise ValueError(f"{field} 需要提供具体说明。")
            entry[field] = text.strip()
        current[row["id"]] = entry
    state["revision"] = uuid.uuid4().hex
    state["proposals"] = list(current.values())


def drill(state, item_id, seconds):
    if "deep" in state:
        raise ValueError("已提交的方案请在新一轮排查。")
    row = next(item for item in state["found"] if item["id"] == item_id)
    if not row.get("directory"):
        raise ValueError("只有目录支持进一步排查。")
    if row.get("drilled"):
        raise ValueError("该目录本轮已细分，可继续检查其子目录。")
    found, warnings = inspect_volume(row["disk"], seconds, Path(row["path"]))
    row["drilled"] = True
    state["found"].extend(found)
    state["warnings"].extend(warnings)
    state["found"].sort(key=lambda item: (item["disk"], -item["bytes"]))
    state["revision"] = uuid.uuid4().hex


def migrate_target(state, row, proposal):
    """把 row.path 真实迁移到 proposal.targetPath，robocopy /MOVE 后校验。"""
    if not can_migrate(row):
        raise OSError("源路径受保护、扫描不完整或不符合目录迁移条件。")
    source = Path(row["path"])
    raw_dst = proposal.get("targetPath")
    if not raw_dst or not isinstance(raw_dst, str):
        raise OSError("本条缺少有效的目标位置，未执行迁移。")
    destination = Path(raw_dst)
    allowed = {d["disk"] + ":\\" for d in disk_rows() if "free" in d}
    if destination.drive[:1].upper() + ":\\" not in allowed:
        raise OSError("目标盘不是本机固定盘，未执行迁移。")
    if row["disk"].upper() + ":\\" == destination.drive[:1].upper() + ":\\":
        raise OSError("目标与源在同一盘，无法腾出空间，未执行迁移。")
    if not source.exists():
        raise OSError("源路径已不存在，跳过迁移。")
    ordinary_path(source)
    if source.resolve() == destination.resolve() or source in destination.parents or destination in source.parents:
        raise OSError("源与目标路径重叠，未执行迁移。")
    free = next((d["free"] for d in disk_rows()
                 if "free" in d and d["disk"] + ":\\" == destination.drive[:1].upper() + ":\\"), 0)
    need = row.get("bytes") or 0
    if need and free < need:
        raise OSError(f"目标盘可用 {free / 1024**3:.1f} GiB 小于需迁移 {need / 1024**3:.1f} GiB，未执行。")
    destination.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["robocopy.exe", str(source), str(destination), "/MOVE", "/E", "/XJ", "/XJD",
           "/R:1", "/W:1", "/MT:16", "/NJH", "/NJS", "/NP", "/NFL", "/NDL"]
    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                            errors="replace", timeout=7 * 24 * 3600)
    if result.returncode >= 8:
        raise OSError(f"robocopy 返回 {result.returncode}，迁移可能不完整，请核对源与目标。")
    if source.exists():
        raise OSError("复制后源目录仍存在，可能有未迁移的文件，请核对。")
    if not destination.exists():
        raise OSError("目标位置未生成，迁移失败。")
    return str(destination)


# ── v1.5.8 执行侧工具：只做诊断与就地删除，不把失败升级成别的手段 ──
def _free_of(disk):
    """读某一盘当前可用字节数；读不到返回 0。"""
    try:
        for row in disk_rows():
            if str(row.get("disk") or "").upper() == str(disk or "").upper() and "free" in row:
                return int(row["free"])
    except Exception:
        return 0
    return 0


def _dir_bytes(root, limit_files=200000):
    """统计目录当前占用（逻辑值）。返回 (bytes, truncated)。"""
    total, seen, truncated = 0, 0, False
    for dirpath, _dirnames, filenames in os.walk(str(root), onerror=lambda exc: None):
        for name in filenames:
            try:
                total += os.lstat(os.path.join(dirpath, name)).st_size
            except OSError:
                continue
            seen += 1
            if seen >= limit_files:
                return total, True
    return total, truncated


def _is_reparse(entry):
    try:
        return bool(entry.stat(follow_symlinks=False).st_file_attributes & REPARSE)
    except (OSError, AttributeError):
        return False


def _remove_tree_no_follow(root):
    """删除目录，但不跟随联接点/符号链接：只移除链接本身，指向的外部数据保持完好。

    只做一次尝试。失败立即返回原因和剩余情况，不换成其它删除手段。
    返回 (ok, reason, links)。
    """
    links, failures, dirs = 0, [], []
    stack = [str(root)]
    while stack:
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError as exc:
            failures.append(f"{current}: {exc}")
            continue
        for entry in entries:
            try:
                if _is_reparse(entry) or entry.is_symlink():
                    links += 1
                    if entry.is_dir(follow_symlinks=False):
                        os.rmdir(entry.path)      # 联接点按链接移除，不进目标
                    else:
                        os.unlink(entry.path)
                elif entry.is_dir(follow_symlinks=False):
                    dirs.append(entry.path)
                    stack.append(entry.path)
                else:
                    os.unlink(entry.path)
            except OSError as exc:
                failures.append(f"{entry.path}: {exc}")
    for directory in reversed(dirs):
        try:
            os.rmdir(directory)
        except OSError as exc:
            failures.append(f"{directory}: {exc}")
    try:
        os.rmdir(str(root))
    except OSError as exc:
        failures.append(f"{root}: {exc}")
    ok = not Path(root).exists()
    return ok, "" if ok else ("；".join(failures[:3]) or "目录仍然存在"), links


PATCH_FILE_EXT = {".yjwjp", ".patch", ".pkg", ".diff", ".delta"}
PATCH_EXE_RE = re.compile(r"patch[_-]?\d+[_-]?\d+", re.I)
GAME_PATCH_DIRS = {"patch", "patchdata", "updatefile", "updatefiles", "downloading"}
PATCH_BUSY_RE = re.compile(r"\.(part|tmp|download|crdownload|!ut)$", re.I)
GAME_PATCH_MIN_BYTES = 256 * 1024 ** 2
# 卸载等待下限（测试可调小；生产保持 60s，避免卸载器刚启动就判失败）
UNINSTALL_POLL_MIN_SECONDS = 60


def game_patch_still_valid(row):
    """执行前复核补丁清单：文件仍在、大小未变、目录里没有下载中的临时文件，
    并且目录内没有出现非补丁文件（防止目录已被游戏改作他用）。"""
    files = row.get("patchFiles") or []
    root = Path(str(row.get("path") or ""))
    if not files or not root.is_dir():
        return False
    recorded = {str(item.get("name") or "") for item in files}
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                if not entry.is_file():
                    return False
                if PATCH_BUSY_RE.search(entry.name):
                    return False
                if entry.name not in recorded:
                    return False
    except OSError:
        return False
    for item in files:
        candidate = root / str(item.get("name") or "")
        try:
            info = candidate.stat()
        except OSError:
            return False
        if not stat.S_ISREG(info.st_mode) or info.st_size != item.get("bytes"):
            return False
    return True


def detect_game_patch(install_root):
    """在一个已安装游戏目录里找"打完的旧更新包"子目录。

    只返回证据：目录、匹配文件清单、总大小。是否可清理由 _may_delete 与样本验收决定。
    """
    found = []
    root = Path(str(install_root or ""))
    if not root.is_dir():
        return found
    try:
        candidates = [d for d in root.iterdir()
                      if d.is_dir() and not _is_reparse_dir(d)
                      and d.name.casefold() in GAME_PATCH_DIRS]
    except OSError:
        return found
    for directory in candidates:
        files, total, ok = [], 0, True
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if not entry.is_file():
                        continue
                    name = entry.name
                    if PATCH_BUSY_RE.search(name):
                        continue          # 下载中的临时文件：说明正在更新，仍可识别，后续由复核拦下
                    suffix = Path(name).suffix.casefold()
                    if not (suffix in PATCH_FILE_EXT
                            or (suffix == ".exe" and PATCH_EXE_RE.search(name))):
                        ok = False
                        break
                    info = entry.stat()
                    files.append({"name": name, "bytes": info.st_size})
                    total += info.st_size
        except OSError:
            continue
        if ok and files and total >= GAME_PATCH_MIN_BYTES:
            found.append({"path": str(directory), "files": files, "bytes": total})
    return found


def _is_reparse_dir(path):
    try:
        info = Path(path).lstat()
        return bool(getattr(info, "st_file_attributes", 0) & REPARSE)
    except OSError:
        return True


def apply_selection(directory, state, source):
    choice = load(source)
    fields = [state.get(k) for k in ("runId", "revision", "proposals", "found")]
    expected = hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()
    if choice.get("reviewDigest") != expected:
        raise ValueError("回执缺少或校验值不匹配，请从原对话重新打开本轮工作台。")
    if "deep" in state or state.get("finalizedAt") or state["mode"] != "deep":
        raise ValueError("该次深度选择已经提交，或任务类型不符。")
    if choice.get("runId") != state["runId"] or choice.get("revision") != state["revision"]:
        raise ValueError("所选方案版本或条目无效，请打开本轮最新页面。")

    proposals = {p["id"]: p for p in state["proposals"]}
    rows = {row["id"]: row for row in state["found"]}
    # 新协议：decisions 含用户最终动作/目标盘；旧协议：ids 沿用建议预置动作。
    if "decisions" in choice:
        decisions = choice["decisions"]
        if choice.get("decisionDigest") != decisions_digest(decisions):
            raise ValueError("决策校验值不匹配，请从原对话重新打开本轮工作台。")
        if not isinstance(decisions, list) or not decisions or len(decisions) != len(set(
                d.get("id") for d in decisions if isinstance(d, dict))):
            raise ValueError("决策条目无效或重复。")
        validated = validate_decisions(state, decisions)
        ids = [d["id"] for d in decisions if isinstance(d, dict) and d.get("action") != "skip"]
    else:
        ids = choice.get("ids")
        if (not isinstance(ids, list) or not ids or len(set(ids)) != len(ids)
                or not set(ids) <= proposals.keys()):
            raise ValueError("所选编号不在本轮建议中，请打开本轮最新页面。")
        # 旧协议用建议预置动作；同样经过白名单与目标盘校验，确保安全不降级。
        legacy = [{"id": key, "action": proposals[key]["action"],
                   **({"targetDisk": proposals[key]["targetDisk"]}
                      if proposals[key].get("targetDisk") else {})} for key in ids]
        validated = validate_decisions(state, legacy)

    planned = [(proposals[d["id"]], rows[d["id"]], d) for d in validated]
    plans = [(Path(rows[key]["path"]), rows[key].get("name") or rows[key]["path"]) for key in ids]
    for i, (a, name_a) in enumerate(plans):
        for b, name_b in plans[i + 1:]:
            if a == b or a in b.parents or b in a.parents:
                raise ValueError(
                    f"本轮选择含重叠目标：{name_a}（{a}）与 {name_b}（{b}）"
                    "是同一路径或父子目录，请返回页面只保留其中一项。"
                )
    before = task_sample(state)
    entries = []
    for proposal, row, decision in planned:
        action = decision["action"]
        entry = {"id": row["id"], "name": row["name"], "disk": row["disk"], "action": action}
        if state.get("simulation"):
            entry.update(status="完成", statusKey="done", note="模拟处理完成，磁盘数据为虚拟样例。")
        elif action in ("keep", "review"):
            entry.update(status="本轮跳过", statusKey="skipped",
                         note="按你的选择保留，未做任何改动。")
        elif action == "recycle":
            try:
                if (recycle_bin(row["disk"]) != proposal["observed"]
                        or recycle_inventory(row["disk"], account_sid())[0] != row["fingerprint"]):
                    raise OSError("回收站内容已变化，需要重新排查。")
                free_before = _free_of(row["disk"])
                empty_recycle(row["disk"])
                remaining = recycle_bin(row["disk"])
                free_after = _free_of(row["disk"])
                gained = max(0, free_after - free_before)
                entry.update(status="完成" if not remaining["count"] else "有残留",
                             statusKey="done" if not remaining["count"] else "partial",
                             scannedBytes=proposal.get("estimate") or 0,
                             freedBytes=gained,
                             note=(f"复核剩余 {remaining['count']} 项；"
                                   f"该盘可用空间 +{gained/1024**3:.2f} GiB"
                                   f"（同时段其它程序写入会带来少量噪声）"))
            except Exception as exc:
                entry.update(status="未确认完成", statusKey="failed", note=str(exc))
        elif action == "migrate":
            try:
                effective = {**proposal, "targetPath": decision["targetPath"],
                             "targetDisk": decision["targetDisk"]}
                moved = migrate_target(state, row, effective)
                entry.update(status="完成", statusKey="done",
                             note=f"已迁移到 {moved}。" + proposal.get("impact", ""))
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                entry.update(status="未确认完成", statusKey="failed", note=str(exc))
        elif action in ("delete", "game-patch"):
            # 按回执里用户选定的处置方式执行：回收站就是回收站，失败保留原文件，
            # 绝不因为"删不干净"而擅自升级成永久删除。
            manifest = None
            target = None
            before_bytes = 0
            try:
                target = Path(row["path"])
                if not _may_delete(row):
                    raise ValueError("该目录不在允许直接清理的范围内。")
                if not target.exists():
                    # 断点续跑：上一轮可能已经处理过，按"已处理"记账，不重复报失败。
                    entry.update(status="完成", statusKey="done", method="already-gone",
                                 scannedBytes=row.get("bytes") or 0, freedBytes=0,
                                 note="目录已不存在，按「已处理」登记（可能是上一轮已完成或你手动移走了）。")
                    entries.append(entry)
                    continue
                ordinary_path(target)
                if action == "game-patch" and not game_patch_still_valid(row):
                    raise ValueError("补丁文件已变化或可能正在更新，本轮未处理；请重新排查后再决定。")
                disposition = decision.get("disposition") or "legacy"
                before_bytes, _ = _dir_bytes(target)
                manifest = prepare_delete_manifest(
                    directory, state, row, note=proposal.get("recommendation") or "")
                if disposition == "recycle":
                    if len(str(target)) > RECYCLE_PATH_LIMIT:
                        raise OSError(
                            f"路径长度 {len(str(target))} 超过 {RECYCLE_PATH_LIMIT} 字符，"
                            "Windows 回收站无法可靠处理；已保留原文件，未改为永久删除。"
                            "如确认不再需要，可改选「永久删除」。")
                    if before_bytes > RECYCLE_MAX_BYTES:
                        raise OSError(
                            f"体积 {before_bytes/1024**3:.2f} GiB 超过回收站可靠上限 "
                            f"{RECYCLE_MAX_BYTES/1024**3:.0f} GiB；已保留原文件，未改为永久删除。"
                            "确认不再需要时可改选「永久删除」。")
                    if not move_to_recycle_bin(target):
                        raise OSError("回收站操作失败，已保留原文件（未改为永久删除）。")
                    method = "recycle"
                    note = "已移入回收站，可按原位置还原；清空回收站后才真正释放空间"
                elif disposition == "permanent":
                    ok, reason, links = _remove_tree_no_follow(target)
                    if not ok:
                        raise OSError(f"永久删除未完成：{reason}")
                    method = "permanent"
                    note = ("已永久删除、不可恢复；删除清单已存档"
                            + (f"；联接点/符号链接 {links} 个仅移除链接本身" if links else ""))
                else:
                    # 旧回执（没有 disposition）：保持 v1.5.7 的行为，先回收站、不可用才永久删。
                    if before_bytes <= RECYCLE_MAX_BYTES and move_to_recycle_bin(target):
                        method = "recycle"
                        note = "已移入回收站，可按原位置还原；清空回收站后才真正释放空间"
                    else:
                        ok, reason, links = _remove_tree_no_follow(target)
                        if not ok:
                            raise OSError(f"删除未完成：{reason}")
                        method = "permanent"
                        note = "已永久删除、不可恢复（旧回执未指定处置方式）"
                finish_delete_manifest(manifest, method, "完成", note)
                entry.update(status="完成", statusKey="done", manifest=str(manifest), method=method,
                             scannedBytes=before_bytes, freedBytes=before_bytes,
                             note=f"{note}（原占用 {before_bytes/1024**3:.2f} GiB）。清单：{manifest}")
            except (OSError, ValueError) as exc:
                left = 0
                try:
                    if target is not None and target.exists():
                        left, _ = _dir_bytes(target)
                except OSError:
                    left = 0
                removed = max(0, before_bytes - left)
                if manifest:
                    finish_delete_manifest(manifest, "partial" if removed else "failed",
                                           "部分完成" if removed else "未完成", str(exc))
                if removed:
                    entry.update(status="部分完成", statusKey="partial", manifest=str(manifest or ""),
                                 scannedBytes=before_bytes, removedBytes=removed, leftBytes=left,
                                 note=f"已删除 {removed/1024**3:.2f} GiB，剩余 {left/1024**3:.2f} GiB：{exc}")
                else:
                    entry.update(status="未确认完成", statusKey="failed",
                                 scannedBytes=before_bytes, leftBytes=left, note=str(exc))
        elif action == "uninstall":
            # 代跑官方卸载程序：先把方案再核一遍，再执行；失败不重试、不删目录。
            try:
                result = execute_uninstall(proposal.get("uninstall") or {})
                entry.update(status=result["status"], statusKey=result.get("statusKey", "done"),
                             note=result["note"])
                for key in ("beforeBytes", "afterBytes", "reducedBytes", "registryGone"):
                    if key in result:
                        entry[key] = result[key]
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                entry.update(status="未确认完成", statusKey="failed", note=str(exc))
        else:
            entry.update(status="待 WorkBuddy 打开指定入口", statusKey="manual",
                         note=proposal["target"])
        entries.append(entry)
    deep = {"before": before, "selected": ids, "entries": entries,
            "after": task_sample(state)}
    state["deep"] = deep
    state["decisions"] = choice.get("decisions")
    emit(directory, state)


def verify(state, receipt):
    if "deep" not in state or state.get("finalizedAt"):
        raise ValueError("该任务尚未提交深度选择。")
    if receipt:
        entries = {row["id"]: row for row in state["deep"]["entries"]
                   if row["action"] != "recycle"}
        for result in load(receipt):
            if result.get("id") not in entries:
                raise ValueError("回填的执行项编号不在本轮可回填项目中。")
            row = entries[result["id"]]
            if result.get("status") not in ("完成", "部分完成", "跳过", "未完成"):
                raise ValueError("回填状态无效。")
            row.update(status=result["status"], note=str(result.get("note", ""))[:600])
    state["deep"].setdefault("reviews", []).append(task_sample(state))


def task_sample(state):
    if state.get("simulation"):
        return {**state["created"], "time": timestamp()}
    return sample(state["targets"])


def batch_records(state):
    records = [batch["deep"] for batch in state.get("batchHistory", [])]
    return records + ([state["deep"]] if "deep" in state else [])


def available_proposals(state):
    """Exclude handled items and their ancestors/descendants from the next selection."""
    selected = {item for batch in batch_records(state) for item in batch.get("selected", [])}
    paths = {row["id"]: Path(row["path"]) for row in state["found"]}
    handled = [paths[item] for item in selected if item in paths]
    return [proposal for proposal in state["proposals"]
            if proposal["id"] in paths and proposal["id"] not in selected
            and not any(parent == paths[proposal["id"]]
                        or parent in paths[proposal["id"]].parents
                        or paths[proposal["id"]] in parent.parents for parent in handled)]


def batch_progress(state):
    deep = state.get("deep")
    pending = [entry["id"] for entry in (deep or {}).get("entries", [])
               if str(entry.get("status", "")).startswith("待 WorkBuddy")]
    phase = "finished" if state.get("finalizedAt") else "awaiting_selection"
    if deep and phase != "finished":
        phase = "awaiting_manual" if pending else "ready" if deep.get("reviews") else "awaiting_verification"
    return {"runId": state["runId"], "revision": state["revision"],
            "batch": len(state.get("batchHistory", [])) + 1, "phase": phase,
            "remainingCount": len(available_proposals(state)), "pendingManual": pending,
            "simulation": bool(state.get("simulation"))}


def advance_batch(directory, state):
    if batch_progress(state)["phase"] != "ready":
        raise ValueError("本批须先处理并复核，才能进入下一批。")
    remaining = available_proposals(state)
    if not remaining:
        raise ValueError("没有剩余可处理项，请结束本次任务。")
    state.setdefault("initialProposals", state["proposals"])
    state.setdefault("batchHistory", []).append({
        "revision": state["revision"], "deep": state.pop("deep"),
        "decisions": state.pop("decisions", None),
    })
    state.update(proposals=remaining, revision=uuid.uuid4().hex)
    emit(directory, state, publish=True)


def finalize_run(directory, state, *, leave_remaining=False):
    progress = batch_progress(state)
    if leave_remaining and progress["phase"] == "awaiting_selection":
        state["finishReason"] = "no-selection"
    elif progress["phase"] not in ("ready", "finished"):
        raise ValueError("本批须先处理并复核，才能结束本次任务。")
    report = write_report(directory, state, publish=not state.get("simulation"))
    if not state.get("finalizedAt"):
        state["finalizedAt"] = timestamp()
        dump(directory / "run.json", state)
    return {**report, "batches": len(batch_records(state)), "simulation": progress["simulation"]}


REPORT_SVG = "清理成果报告.svg"
REPORT_HTML = "清理成果报告.html"
ACTION_LABEL = {"recycle": "清空回收站", "recycle-review": "清空回收站", "migrate": "迁移目录",
                "delete": "永久删除",
                "uninstall": "卸载应用", "app-clean": "应用内清理", "system": "系统调整",
                "read-space": "读取空间"}
STATUS_COLOR = {"完成": "#0f766e", "有残留": "#b45309", "未确认完成": "#b91c1c",
                "待你手动完成": "#b45309",
                "待 WorkBuddy 打开指定入口": "#1d4ed8"}


def _gb(value):
    return f"{value / 1024 ** 3:.2f}"


# v1.5.9：小于 50 MiB 的差值属于采样噪声（其它程序同时写盘），报告里显示为"无变化"而不是负数。
REPORT_NOISE_BYTES = 50 * 1024 ** 2


def _denoise(value):
    try:
        value = value or 0
    except TypeError:
        return 0
    return 0 if abs(value) < REPORT_NOISE_BYTES else value


def _signed_gb(value):
    return f"{value / 1024 ** 3:+.2f}"


def _cut(text, limit):
    text = str(text)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _volumes(sample_value):
    return {v["disk"]: v for v in (sample_value or {}).get("volumes", []) if "free" in v}


def _round_sample(state):
    """本轮收尾的实际读数：优先最后一次复核，其次执行后，最后基础清理后。"""
    records = batch_records(state)
    deep = records[-1] if records else {}
    if deep.get("reviews"):
        return deep["reviews"][-1]
    if deep.get("after"):
        return deep["after"]
    if (state.get("basic") or {}).get("after"):
        return state["basic"]["after"]
    return state.get("created")


def report_time(value):
    try:
        return datetime.fromisoformat(value).astimezone()
    except (TypeError, ValueError):
        return None


def daily_totals(state, directory, final):
    cutoff = report_time(final.get("time"))
    totals = {}
    if cutoff is None:
        return totals, ""
    if state.get("simulation"):
        return totals, cutoff.date().isoformat()
    others = [state]
    seen = {directory.name}
    for path in (p for root in run_roots() for p in root.glob("*/run.json")):
        if path.parent.name in seen:
            continue
        try:
            other = load(path)
        except (OSError, ValueError):
            continue
        if isinstance(other, dict) and not other.get("simulation"):
            others.append(other)
            seen.add(path.parent.name)
    for other in others:
        basic = other.get("basic") or {}
        samples = [(basic.get("before"), basic.get("after"))] if any(
            group.get("done") for group in basic.get("groups", [])) else []
        samples.extend((batch.get("before"), batch["reviews"][-1])
                       for batch in batch_records(other) if batch.get("entries") and batch.get("reviews"))
        for before, after in samples:
            finished = report_time((after or {}).get("time"))
            if finished is None or finished.date() != cutoff.date() or finished > cutoff:
                continue
            start, end = _volumes(before), _volumes(after)
            for disk in start.keys() & end.keys():
                totals[disk] = totals.get(disk, 0) + end[disk]["free"] - start[disk]["free"]
    return totals, cutoff.date().isoformat()


def _status_key(entry):
    """统一状态口径：新记录用 statusKey，旧记录按文字回退，保证旧报告仍可读。"""
    key = str(entry.get("statusKey") or "")
    if key:
        return key
    status = str(entry.get("status") or "")
    if status == "完成":
        return "done"
    if status in ("有残留", "部分完成"):
        return "partial"
    if status == "未确认完成":
        return "failed"
    if status in ("本轮跳过", "已提供入口"):
        return "skipped"
    if status.startswith("待"):
        return "manual"
    return "other"


def report_data(state, directory):
    final = _round_sample(state)
    start = state.get("created") or final
    batches = batch_records(state)
    daily, report_date = daily_totals(state, directory, final)
    start_vol, final_vol = _volumes(start), _volumes(final)
    disks = [d for d in state.get("targets", []) if d in final_vol]
    this_round = _denoise(sum(final_vol[d]["free"] - start_vol.get(d, final_vol[d])["free"]
                              for d in disks))
    entries = [entry for batch in batches for entry in batch.get("entries", [])]
    selected = {item for batch in batches for item in batch.get("selected", [])}
    found = {row["id"]: row for row in state.get("found", [])}
    pending = [{"name": found.get(p["id"], {}).get("name") or p.get("recommendation", "未命名项目"),
                "action": ACTION_LABEL.get(p["action"], p["action"])}
               for p in state.get("initialProposals", state.get("proposals", [])) if p["id"] not in selected]
    basic_done = sum(int(g.get("done") or 0) for g in (state.get("basic") or {}).get("groups", []))
    basic_bytes = sum(int(g.get("removed") or 0) for g in (state.get("basic") or {}).get("groups", []))
    return {
        "runId": state.get("runId", ""), "mode": state.get("mode", ""),
        "start": str(start.get("time", ""))[:10], "end": str((final or {}).get("time", ""))[:16].replace("T", " "),
        "disks": disks, "start_vol": start_vol,
        "final_vol": final_vol, "this_round": this_round,
        "report_date": report_date, "daily": sum(daily.values()), "entries": entries, "pending": pending,
        "batches": len(batches), "simulation": bool(state.get("simulation")),
        "finish_reason": state.get("finishReason"),
        "basic_done": basic_done, "basic_bytes": basic_bytes,
        "basic_groups": [g for g in (state.get("basic") or {}).get("groups", []) if g.get("done")],
        "done": sum(1 for e in entries if _status_key(e) == "done"),
        "partial": sum(1 for e in entries if _status_key(e) == "partial"),
        "warn": sum(1 for e in entries if _status_key(e) in ("partial", "failed")),
        "manual": sum(1 for e in entries if _status_key(e) in ("manual", "pending")),
        "skipped": sum(1 for e in entries if _status_key(e) == "skipped"),
        "scannedLogical": sum(int(e.get("scannedBytes") or 0) for e in entries),
        "executedBytes": sum(int(e.get("freedBytes") or e.get("removedBytes") or 0)
                             for e in entries),
    }


def render_report(data):
    big = _signed_gb(_denoise(data["daily"]))
    big_width = len(big) * 49
    sub = f"{data['report_date']} · 截至本报告的清理实测合计"
    kind = "今日累计净变化"
    title = "磁盘清理演示报告" if data["simulation"] else (
        "基础清理成果报告" if data["mode"] == "basic" else "磁盘清理成果报告")
    receipt_caption = f'{data["batches"]} 批处理结果' if data["batches"] else (
        "本次未提交深度清理" if data["finish_reason"] == "no-selection" else "逐项执行结果")
    measurement_note = ("本图使用演示数据，未操作真实磁盘。" if data["simulation"] else
                        "本轮为任务开始至最后一批复核的可用空间差，可能包含后台写入影响；"
                        "±0.05 GiB 以内视为无变化。")
    meta = f"本次任务 {data['start']} → {data['end']} 复核　·　今日累计按复核日期归集"

    cards = []
    for i, disk in enumerate(data["disks"][:3]):
        x = 88 + i * 482
        after = data["final_vol"][disk]
        base_free = data["start_vol"].get(disk, after)["free"]
        delta = _denoise(after["free"] - base_free)
        ratio = after["free"] / after["total"] if after.get("total") else 0
        color = "#0f766e" if delta >= 0 else "#b91c1c"
        bar = "#b91c1c" if ratio < 0.15 else ("#b45309" if ratio < 0.30 else "#14b8a6")
        cards.append(f'''  <rect x="{x}" y="470" width="458" height="110" rx="14" fill="#fbfdff" stroke="#e7edf4"/>
  <text x="{x + 22}" y="502" font-size="18" font-weight="800" fill="#16223a">{disk} 盘</text>
  <text x="{x + 436}" y="502" font-size="16" font-weight="800" fill="{color}" text-anchor="end">{_signed_gb(delta)} GiB</text>
  <text x="{x + 22}" y="532" font-size="13" fill="#5b6b84">起始 {_gb(base_free)} → 当前 {_gb(after["free"])} GiB</text>
  <rect x="{x + 22}" y="548" width="414" height="8" rx="4" fill="#e6edf5"/>
  <rect x="{x + 22}" y="548" width="{max(4, round(414 * ratio))}" height="8" rx="4" fill="{bar}"/>
  <text x="{x + 22}" y="574" font-size="11.5" fill="#8492a6">当前可用占比 {ratio * 100:.0f}%</text>''')

    rows = []
    for i, entry in enumerate(data["entries"][:6]):
        y = 692 + i * 26
        dot = STATUS_COLOR.get(entry.get("status"), "#64748b")
        rows.append(f'''  <circle cx="86" cy="{y - 5}" r="4" fill="{dot}"/>
  <text x="102" y="{y}" font-size="13.5" fill="#334155">{_cut(entry.get("name", "未命名项目"), 22)}</text>
  <text x="352" y="{y}" font-size="12.5" fill="#8492a6">{entry.get("disk", "")} 盘 · {ACTION_LABEL.get(entry.get("action"), entry.get("action", ""))}</text>
  <text x="556" y="{y}" font-size="12.5" font-weight="600" fill="{dot}">{_cut(entry.get("status", ""), 12)}</text>''')
    if len(data["entries"]) > 6:
        rows.append(f'  <text x="102" y="{692 + 6 * 26}" font-size="12" fill="#8492a6">'
                    f'另有 {len(data["entries"]) - 6} 项，见本轮工作台</text>')
    for group in data["basic_groups"][:max(0, 6 - len(data["entries"]))]:
        y = 692 + len(rows) * 26
        rows.append(f'''  <circle cx="86" cy="{y - 5}" r="4" fill="#0f766e"/>
  <text x="102" y="{y}" font-size="13.5" fill="#334155">基础清理 · {_cut(group.get("name", ""), 15)}</text>
  <text x="352" y="{y}" font-size="12.5" fill="#8492a6">{group.get("disk", "")} 盘 · {group.get("done", 0)} 个文件</text>
  <text x="556" y="{y}" font-size="12.5" font-weight="600" fill="#0f766e">{_gb(group.get("removed", 0))} GiB</text>''')
    if not rows:
        rows.append('  <text x="86" y="700" font-size="13" fill="#8492a6">本轮没有产生需要执行的项目，'
                    '基础清理结果见上方统计。</text>')

    pending = []
    for i, item in enumerate(data["pending"][:5]):
        y = 692 + i * 26
        pending.append(f'''  <circle cx="1054" cy="{y - 5}" r="4" fill="#cbd5e1"/>
  <text x="1070" y="{y}" font-size="13" fill="#475569">{_cut(item["name"], 17)}</text>
  <text x="1330" y="{y}" font-size="12" fill="#8492a6">{item["action"]}</text>''')
    if len(data["pending"]) > 5:
        pending.append(f'  <text x="1070" y="{692 + 5 * 26}" font-size="12" fill="#8492a6">'
                       f'另有 {len(data["pending"]) - 5} 项未处理</text>')
    if not pending:
        pending.append('  <text x="1054" y="700" font-size="13" fill="#0f766e">本轮建议已全部处理，无遗留项。</text>')

    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="1600" height="940" viewBox="0 0 1600 940" font-family="Microsoft YaHei, PingFang SC, Segoe UI, sans-serif">
  <defs>
    <linearGradient id="top" x1="0" y1="0" x2="1" y2="0">
      <stop offset="0" stop-color="#1e3a8a"/><stop offset=".5" stop-color="#155e75"/><stop offset="1" stop-color="#0f766e"/>
    </linearGradient>
  </defs>
  <rect width="1600" height="940" fill="#eef2f8"/>
  <rect x="16" y="16" width="1568" height="908" rx="28" fill="#ffffff"/>
  <rect x="16" y="16" width="1568" height="8" rx="4" fill="url(#top)"/>

  <text x="56" y="80" font-size="30" font-weight="800" fill="#16223a">{title}</text>
  <text x="56" y="112" font-size="13" fill="#8492a6">{meta}</text>
  <rect x="1364" y="62" width="180" height="34" rx="17" fill="#f0fdfa" stroke="#99f6e4"/>
  <circle cx="1384" cy="79" r="5" fill="#0d9488"/>
  <text x="1398" y="84" font-size="12.5" font-weight="700" fill="#0f766e">本轮已完成</text>
  <line x1="56" y1="132" x2="1544" y2="132" stroke="#eef2f7" stroke-width="1.5"/>

  <rect x="56" y="152" width="700" height="240" rx="20" fill="#ecfdf5" stroke="#99f6e4" stroke-width="1.5"/>
  <text x="88" y="196" font-size="13.5" font-weight="700" fill="#0d9488">{kind}</text>
  <text x="86" y="292" font-size="82" font-weight="800" fill="#0f766e" letter-spacing="-3">{big}</text>
  <text x="{86 + big_width}" y="292" font-size="30" font-weight="700" fill="#0f766e">GiB</text>
  <line x1="88" y1="316" x2="724" y2="316" stroke="#99f6e4" stroke-width="1.5" stroke-dasharray="4 4"/>
  <text x="88" y="352" font-size="14" font-weight="700" fill="#43536b">{sub}</text>

  <rect x="776" y="152" width="768" height="240" rx="20" fill="#f8fafc" stroke="#e7edf4"/>
  <text x="804" y="192" font-size="15" font-weight="800" fill="#16223a">本轮成果</text>
  <line x1="804" y1="206" x2="1516" y2="206" stroke="#eef2f7" stroke-width="1.5"/>
  <text x="804" y="268" font-size="34" font-weight="800" fill="#0f766e">{_signed_gb(_denoise(data["this_round"]))}</text>
  <text x="804" y="296" font-size="13" fill="#5b6b84">本次任务净变化 GiB</text>
  <text x="1004" y="268" font-size="34" font-weight="800" fill="#16223a">{data["done"]}</text>
  <text x="1004" y="296" font-size="13" fill="#5b6b84">已完成项目</text>
  <text x="1204" y="268" font-size="34" font-weight="800" fill="#b45309">{data["warn"] + data["manual"]}</text>
  <text x="1204" y="296" font-size="13" fill="#5b6b84">待处理 / 需你操作</text>
  <text x="1404" y="268" font-size="34" font-weight="800" fill="#16223a">{len(data["pending"])}</text>
  <text x="1404" y="296" font-size="13" fill="#5b6b84">本轮未处理</text>
  <line x1="804" y1="322" x2="1516" y2="322" stroke="#eef2f7" stroke-width="1.5"/>
  <text x="804" y="352" font-size="13" fill="#5b6b84">基础清理处理 {data["basic_done"]} 个缓存文件，文件逻辑大小 {_gb(data["basic_bytes"])} GiB</text>

  <rect x="56" y="412" width="1488" height="200" rx="20" fill="#ffffff" stroke="#e7edf4"/>
  <text x="88" y="450" font-size="15" font-weight="800" fill="#16223a">各盘可用空间对比</text>
  <text x="1512" y="450" font-size="12" fill="#8492a6" text-anchor="end">灰底为容量，青色为当前可用</text>
{"".join(cards)}

  <rect x="56" y="632" width="940" height="200" rx="20" fill="#ffffff" stroke="#e7edf4"/>
  <text x="86" y="672" font-size="15" font-weight="800" fill="#16223a">本轮回执</text>
  <text x="966" y="672" font-size="12" fill="#8492a6" text-anchor="end">{receipt_caption}</text>
{"".join(rows)}

  <rect x="1024" y="632" width="520" height="200" rx="20" fill="#ffffff" stroke="#e7edf4"/>
  <text x="1054" y="672" font-size="15" font-weight="800" fill="#16223a">本轮未处理</text>
  <text x="1514" y="672" font-size="12" fill="#8492a6" text-anchor="end">可下一轮继续</text>
{"".join(pending)}

  <line x1="56" y1="860" x2="1544" y2="860" stroke="#eef2f7" stroke-width="1.5"/>
  <text x="56" y="890" font-size="12" fill="#8492a6">{measurement_note}</text>
  <text x="1544" y="890" font-size="12" fill="#8492a6" text-anchor="end">途有引力 · 磁盘体检与清理</text>
</svg>
'''


def write_report(directory, state, *, publish=True):
    data = report_data(state, directory)
    svg = render_report(data)
    (directory / REPORT_SVG).write_text(svg, encoding="utf-8")
    hint = (f"{data['report_date']} 今日累计净变化 {_signed_gb(_denoise(data['daily']))} GiB"
            f" · 本次任务 {_signed_gb(_denoise(data['this_round']))} GiB")
    html = f'''<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8"><title>清理成果报告</title>
<style>html,body{{margin:0;padding:0}}body{{background:#eef2f8;min-height:100vh;display:flex;align-items:flex-start;justify-content:center;padding:24px 16px 40px;font-family:"Microsoft YaHei",sans-serif}}
.wrap{{width:1280px;max-width:100%}}.wrap img{{width:100%;height:auto;display:block;border-radius:26px;box-shadow:0 18px 50px rgba(20,32,56,.16)}}
.hint{{margin:14px 2px 0;font-size:12px;color:#8492a6;text-align:center}}</style></head>
<body><div class="wrap"><img src="{REPORT_SVG}" alt="磁盘清理成果报告"><p class="hint">{hint}</p></div></body></html>'''
    (directory / REPORT_HTML).write_text(html, encoding="utf-8")
    if publish and not state.get("simulation"):
        root = storage_root()
        root.mkdir(parents=True, exist_ok=True)
        (root / REPORT_SVG).write_text(svg, encoding="utf-8")
        (root / REPORT_HTML).write_text(html, encoding="utf-8")
    return {"svg": str(directory / REPORT_SVG), "html": str(directory / REPORT_HTML)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["drives", "scan", "basic", "deep", "drill", "recommend",
                                            "apply", "verify", "report", "demo"])
    parser.add_argument("--drives", nargs="+", help="目标盘，例如 C D")
    parser.add_argument("--seconds", type=int, default=0,
                        help="每盘扫描预算秒数；0 表示不限时完整扫描（默认，真·全盘）")
    parser.add_argument("--run", type=Path, help="本轮 run.json 路径")
    parser.add_argument("--input", type=Path, help="建议、选择或复核回填 JSON")
    parser.add_argument("--id", help="需要细分的目录条目 ID")
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("该脚本运行于 Windows。")
    if args.command == "drives":
        print(json.dumps(disk_rows(), ensure_ascii=False))
        return
    if args.command == "demo":
        create_batch_demo()
        return
    if args.command in ("basic", "deep", "scan"):
        available = [r["disk"] for r in disk_rows() if "free" in r]
        disks = [v.upper().removesuffix(":") for v in (args.drives or available)]
        disks = list(dict.fromkeys(disks))
        if not disks or not set(disks).issubset(available) or args.seconds < 0:
            parser.error("请选择可用的本机固定盘，扫描预算须为非负整数（0 表示完整扫描）。")
        create_run(args, disks)
        return
    if not args.run or (args.command in ("apply", "recommend") and not args.input):
        parser.error("请提供 --run 与此操作要求的 --input。")
    if args.command == "drill" and (not args.id or args.seconds < 0):
        parser.error("细分排查请提供 --id 和非负扫描预算（0 表示完整细分）。")
    run_path = args.run.resolve()
    if run_path.name != "run.json" or run_path.parent.parent not in run_roots():
        parser.error("请选择此工作台生成的本轮 run.json。")
    with run_lock(run_path.parent):
        state = load(run_path)
        if args.command == "report":
            if not batch_records(state) and "basic" not in state:
                parser.error("该轮只做了扫描，没有可汇总的清理结果。")
            print(write_report(run_path.parent, state, publish=bool(state.get("finalizedAt"))
                               or state["mode"] == "basic")["html"])
            return
        if args.command in ("drill", "recommend") and (state.get("batchHistory") or state.get("simulation")):
            parser.error("这是续批或演示轮次，请使用工作台给出的当前候选项。")
        if args.command == "apply":
            apply_selection(run_path.parent, state, args.input)
        elif args.command == "recommend":
            add_review(state, args.input)
        elif args.command == "drill":
            drill(state, args.id, args.seconds)
        else:
            verify(state, args.input)
        emit(run_path.parent, state, publish=True)
        print(run_path.parent / "disk_cleanup_decision.html")
        if args.command == "verify":
            print(write_report(run_path.parent, state, publish=False)["html"])


if __name__ == "__main__":
    args = sys.argv[1:]
    if len(args) == 2 and args[0] == "--native-recycle-query" and re.fullmatch("[A-Z]", args[1]):
        sys.stderr.reconfigure(encoding="utf-8")
        try:
            print(json.dumps(query_native_recycle(args[1])))
        except OSError as exc:
            sys.exit(str(exc))
    else:
        main()

