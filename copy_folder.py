from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path


APP_TITLE = "文件夹镜像快照复制"
ERROR_ICON = 0x10

REPOSITORY_NAME = "repository"
SNAPSHOT_FORMAT = "%Y%m%d_%H%M%S_%f"
ROBOCOPY_ERROR_CODE = 8
ROBOCOPY_THREADS = 8
LOCK_STALE_SECONDS = 6 * 60 * 60
PROCESS_REUSE_TOLERANCE_SECONDS = 5

FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
FILE_ATTRIBUTE_HIDDEN = getattr(stat, "FILE_ATTRIBUTE_HIDDEN", 0x2)
FILE_ATTRIBUTE_SYSTEM = getattr(stat, "FILE_ATTRIBUTE_SYSTEM", 0x4)
FILE_ATTRIBUTE_OFFLINE = getattr(stat, "FILE_ATTRIBUTE_OFFLINE", 0x1000)
FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x00040000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x00400000
FILE_ATTRIBUTE_PINNED = 0x00080000
FILE_ATTRIBUTE_UNPINNED = 0x00100000
FILE_ATTRIBUTE_CLOUD_UNAVAILABLE = (
    FILE_ATTRIBUTE_OFFLINE
    | FILE_ATTRIBUTE_RECALL_ON_OPEN
    | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
)
IO_REPARSE_TAG_SYMLINK = 0xA000000C
IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003
CLOUD_REPARSE_TAG_SUFFIX = 0x1A

KEEP_NEWEST_SNAPSHOTS = 6
KEEP_HOURLY_HOURS = 24
KEEP_DAILY_DAYS = 31
KEEP_MONTHLY_MONTHS = 12
KEEP_LOG_DAYS = 90
TEMP_BUILD_PREFIX = ".b_"
OFFICE_LOCK_PREFIX = "~$"


@dataclass
class TaskPaths:
    source: Path
    destination: Path
    repository: Path
    set_root: Path
    snapshots: Path
    manifests: Path
    logs: Path
    links: Path
    lock: Path


@dataclass
class SnapshotInfo:
    snapshot_id: str
    path: Path
    created_at: datetime


@dataclass
class SnapshotStats:
    dirs: int = 0
    files: int = 0
    copied: int = 0
    hardlinked: int = 0
    hardlink_fallback_copied: int = 0
    skipped: int = 0
    cloud_dirs: int = 0
    cloud_skipped: int = 0
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    file_records: list[dict[str, object]] = field(default_factory=list)


@dataclass
class CloudMirrorStats:
    cloud_dirs: int = 0
    dirs: int = 0
    copied: int = 0
    unchanged: int = 0
    skipped: int = 0
    deleted: int = 0
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def parse_lock_pid(lock_text: str) -> int | None:
    for line in lock_text.splitlines():
        if not line.startswith("pid="):
            continue
        try:
            return int(line.split("=", 1)[1].strip())
        except ValueError:
            return None
    return None


def parse_lock_created_at(lock_text: str) -> datetime | None:
    for line in lock_text.splitlines():
        if not line.startswith("created_at="):
            continue
        value = line.split("=", 1)[1].strip()
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def filetime_to_unix_timestamp(low: int, high: int) -> float:
    ticks = (high << 32) + low
    return ticks / 10_000_000 - 11_644_473_600


def process_start_timestamp(pid: int) -> float | None:
    if os.name != "nt" or pid <= 0:
        return None

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.GetProcessTimes.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    kernel32.GetProcessTimes.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    process_query_limited_information = 0x1000
    handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
    if not handle:
        return None

    class FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]

    creation = FILETIME()
    exit_time = FILETIME()
    kernel_time = FILETIME()
    user_time = FILETIME()
    try:
        if not kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_time),
            ctypes.byref(kernel_time),
            ctypes.byref(user_time),
        ):
            return None
        return filetime_to_unix_timestamp(creation.dwLowDateTime, creation.dwHighDateTime)
    finally:
        kernel32.CloseHandle(handle)


def process_is_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True

    if os.name == "nt":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel32.WaitForSingleObject.restype = ctypes.c_uint32
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        process_query_limited_information = 0x1000
        synchronize = 0x00100000
        wait_timeout = 0x00000102

        handle = kernel32.OpenProcess(
            process_query_limited_information | synchronize,
            False,
            pid,
        )
        if not handle:
            return False
        try:
            return kernel32.WaitForSingleObject(handle, 0) == wait_timeout
        finally:
            kernel32.CloseHandle(handle)

    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class TaskLock:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.fd: int | None = None

    def __enter__(self) -> TaskLock:
        mkdir_path(self.path.parent, parents=True, exist_ok=True)
        for _ in range(2):
            try:
                self.fd = os.open(
                    fs_path(self.path),
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                )
                data = (
                    f"pid={os.getpid()}\n"
                    f"created_at={datetime.now().isoformat(timespec='seconds')}\n"
                    f"script={Path(__file__).resolve()}\n"
                )
                os.write(self.fd, data.encode("utf-8"))
                return self
            except FileExistsError:
                if self.is_stale():
                    try:
                        unlink_path(self.path)
                        continue
                    except OSError:
                        pass
                raise RuntimeError(f"检测到已有备份任务正在运行或锁文件未释放：{self.path}")
        raise RuntimeError(f"无法创建锁文件：{self.path}")

    def __exit__(self, exc_type, exc, tb) -> None:  # type: ignore[no-untyped-def]
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        try:
            unlink_path(self.path, missing_ok=True)
        except OSError:
            pass

    def is_stale(self) -> bool:
        try:
            lock_text = read_text_path(self.path, encoding="utf-8", errors="replace")
        except OSError:
            lock_text = ""

        lock_pid = parse_lock_pid(lock_text)
        if lock_pid is not None and not process_is_running(lock_pid):
            return True

        try:
            lock_stat = stat_path(self.path)
        except OSError:
            return False

        if lock_pid is not None:
            process_started_at = process_start_timestamp(lock_pid)
            if (
                process_started_at is not None
                and process_started_at > lock_stat.st_mtime + PROCESS_REUSE_TOLERANCE_SECONDS
            ):
                return True

        lock_created_at = parse_lock_created_at(lock_text)
        if lock_created_at is not None:
            age = (datetime.now() - lock_created_at).total_seconds()
        else:
            age = datetime.now().timestamp() - lock_stat.st_mtime
        return age > LOCK_STALE_SECONDS


def show_error(message: str) -> None:
    try:
        ctypes.windll.user32.MessageBoxW(None, message, APP_TITLE, ERROR_ICON)
    except Exception:
        print(f"{APP_TITLE}: {message}", file=sys.stderr)


def fs_path(path: Path | str) -> str:
    text = os.fspath(path)
    if os.name != "nt":
        return text
    if text.startswith("\\\\?\\"):
        return text
    absolute = os.path.abspath(text)
    if absolute.startswith("\\\\?\\"):
        return absolute
    if absolute.startswith("\\\\"):
        return "\\\\?\\UNC\\" + absolute.lstrip("\\")
    return "\\\\?\\" + absolute


def path_exists(path: Path) -> bool:
    return os.path.exists(fs_path(path))


def path_is_dir(path: Path) -> bool:
    return os.path.isdir(fs_path(path))


def stat_path(path: Path, follow_symlinks: bool = True) -> os.stat_result:
    return os.stat(fs_path(path), follow_symlinks=follow_symlinks)


def mkdir_path(path: Path, parents: bool = False, exist_ok: bool = False) -> None:
    if parents:
        os.makedirs(fs_path(path), exist_ok=exist_ok)
        return
    try:
        os.mkdir(fs_path(path))
    except FileExistsError:
        if not exist_ok:
            raise


def unlink_path(path: Path, missing_ok: bool = False) -> None:
    try:
        os.unlink(fs_path(path))
    except FileNotFoundError:
        if not missing_ok:
            raise


def rename_path(source: Path, destination: Path) -> None:
    os.replace(fs_path(source), fs_path(destination))


def read_text_path(path: Path, encoding: str, errors: str | None = None) -> str:
    kwargs: dict[str, str] = {"encoding": encoding}
    if errors is not None:
        kwargs["errors"] = errors
    with open(fs_path(path), "r", **kwargs) as file:
        return file.read()


def write_text_path(path: Path, text: str, encoding: str) -> None:
    with open(fs_path(path), "w", encoding=encoding) as file:
        file.write(text)


def usage_text() -> str:
    return (
        "用法：\n"
        '  "<python.exe>" copy_folder.py "源文件夹1" "目标最终文件夹1" '
        '"源文件夹2" "目标最终文件夹2" ...\n\n'
        "参数必须成对出现。源路径和目标最终路径都必须是已存在的文件夹。\n"
        "程序会先在目标同级 repository 中生成硬链接快照，再把目标最终文件夹镜像替换为源文件夹内容。\n\n"
        "例如：\n"
        '  "<python.exe>" copy_folder.py "D:\\document\\test\\1" "D:\\document\\to\\1"\n\n'
        "上例会更新 D:\\document\\to\\1，并把历史快照保存到 D:\\document\\to\\repository。"
    )


def norm_abs(path: Path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def resolve_with_existing_parent(path: Path) -> Path:
    return path.parent.resolve() / path.name


def is_same_or_child(path: Path, parent: Path) -> bool:
    path_text = norm_abs(path)
    parent_text = norm_abs(parent)
    try:
        return os.path.commonpath([path_text, parent_text]) == parent_text
    except ValueError:
        return False


def is_drive_root(path: Path) -> bool:
    resolved = path.resolve()
    return resolved.parent == resolved


def timestamp() -> str:
    return datetime.now().strftime(SNAPSHOT_FORMAT)


def safe_slug(value: str) -> str:
    slug = re.sub(r"[^0-9A-Za-z._-]+", "_", value).strip("._-")
    return slug or "folder"


def task_set_id(destination: Path) -> str:
    digest = hashlib.sha1(norm_abs(destination).encode("utf-8")).hexdigest()[:12]
    return f"{safe_slug(destination.name)}_{digest}"


def build_task_paths(source: Path, destination: Path) -> TaskPaths:
    repository = destination.parent / REPOSITORY_NAME
    set_root = repository / "sets" / task_set_id(destination)
    return TaskPaths(
        source=source,
        destination=destination,
        repository=repository,
        set_root=set_root,
        snapshots=set_root / "snapshots",
        manifests=set_root / "manifests",
        logs=set_root / "logs",
        links=set_root / "links",
        lock=set_root / ".copy_folder.lock",
    )


def validate_pairs(args: list[str]) -> list[TaskPaths]:
    errors: list[str] = []
    tasks: list[TaskPaths] = []

    for index in range(0, len(args), 2):
        source = Path(args[index]).expanduser()
        destination = Path(args[index + 1]).expanduser()
        pair_label = f"第 {index // 2 + 1} 组"

        if not path_exists(source):
            errors.append(f"{pair_label}：源路径不存在：{source}")
            continue
        if not path_is_dir(source):
            errors.append(f"{pair_label}：源路径不是文件夹：{source}")
            continue
        if not path_exists(destination):
            errors.append(f"{pair_label}：目标最终路径不存在：{destination}")
            continue
        if not path_is_dir(destination):
            errors.append(f"{pair_label}：目标最终路径不是文件夹：{destination}")
            continue

        source_resolved = source.resolve()
        destination_resolved = destination.resolve()
        repository = resolve_with_existing_parent(destination.parent / REPOSITORY_NAME)

        if norm_abs(source_resolved) == norm_abs(destination_resolved):
            errors.append(f"{pair_label}：源路径和目标路径相同，拒绝执行：{source}")
            continue
        if destination_resolved.name.lower() == REPOSITORY_NAME:
            errors.append(f"{pair_label}：目标最终文件夹不能命名为 {REPOSITORY_NAME}：{destination}")
            continue
        if is_drive_root(destination_resolved):
            errors.append(f"{pair_label}：目标路径不能是磁盘根目录：{destination}")
            continue
        if is_same_or_child(destination_resolved, source_resolved):
            errors.append(f"{pair_label}：目标路径位于源文件夹内部，拒绝执行：{destination}")
            continue
        if is_same_or_child(source_resolved, destination_resolved):
            errors.append(f"{pair_label}：源路径位于目标文件夹内部，拒绝执行：{source}")
            continue
        if is_same_or_child(repository, source_resolved):
            errors.append(f"{pair_label}：repository 位于源文件夹内部，拒绝执行：{repository}")
            continue
        if is_same_or_child(source_resolved, repository):
            errors.append(f"{pair_label}：源路径位于 repository 内部，拒绝执行：{source}")
            continue

        tasks.append(build_task_paths(source_resolved, destination_resolved))

    if errors:
        show_error("发现以下路径问题，已拒绝执行：\n\n" + "\n".join(errors))
        return []

    return tasks


def ensure_task_dirs(task: TaskPaths) -> None:
    for path in (task.snapshots, task.manifests, task.logs, task.links):
        mkdir_path(path, parents=True, exist_ok=True)


def exception_text(exc: BaseException) -> str:
    return "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip()


def record_problem(
    bucket: list[str],
    operation: str,
    source: Path,
    destination: Path | None,
    exc: BaseException | None = None,
    reason: str | None = None,
) -> None:
    lines = [
        f"操作：{operation}",
        f"源路径：{source}",
    ]
    if destination is not None:
        lines.append(f"目标路径：{destination}")
    if reason:
        lines.append(f"原因：{reason}")
    if exc is not None:
        lines.extend([f"异常：{type(exc).__name__}: {exc}", "详细异常：", exception_text(exc)])
    bucket.append("\n".join(lines))


def write_report(
    report_path: Path,
    pair_number: int,
    task: TaskPaths,
    title: str,
    sections: list[tuple[str, list[str] | str]],
    append: bool = False,
) -> Path:
    lines = [
        title,
        f"生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"任务编号：第 {pair_number} 组",
        f"源文件夹：{task.source}",
        f"目标最终文件夹：{task.destination}",
        f"repository：{task.repository}",
        "",
    ]
    for section_title, body in sections:
        lines.append(section_title)
        if isinstance(body, str):
            lines.append(body)
        else:
            for index, item in enumerate(body, start=1):
                lines.extend([f"[{index}]", item, ""])
        lines.append("")
    content = "\n".join(lines)
    if append and path_exists(report_path):
        content = "\n\n" + "=" * 80 + "\n\n" + content
        with open(fs_path(report_path), "a", encoding="utf-8-sig") as file:
            file.write(content)
    else:
        write_text_path(report_path, content, encoding="utf-8-sig")
    return report_path


def latest_report_path(pair_number: int, task: TaskPaths) -> Path:
    return task.destination.parent / f"copy_folder_latest_report_pair{pair_number}.txt"


def cleanup_legacy_reports(task: TaskPaths) -> None:
    try:
        with os.scandir(fs_path(task.destination.parent)) as entries:
            entry_list = list(entries)
    except OSError:
        return

    for entry in entry_list:
        if not entry.name.startswith("copy_errors_") or not entry.name.endswith(".txt"):
            continue
        try:
            if entry.is_file(follow_symlinks=False):
                unlink_path(task.destination.parent / entry.name, missing_ok=True)
        except OSError:
            pass


def is_reparse_point(st_result: os.stat_result) -> bool:
    return bool(file_attributes(st_result) & FILE_ATTRIBUTE_REPARSE_POINT)


def file_attributes(st_result: os.stat_result) -> int:
    return int(getattr(st_result, "st_file_attributes", 0) or 0)


def reparse_tag(st_result: os.stat_result) -> int:
    return int(getattr(st_result, "st_reparse_tag", 0) or 0)


def is_cloud_reparse_tag(tag: int) -> bool:
    return bool(tag) and (tag & 0xFF) == CLOUD_REPARSE_TAG_SUFFIX


def is_cloud_reparse_point(st_result: os.stat_result) -> bool:
    return is_reparse_point(st_result) and is_cloud_reparse_tag(reparse_tag(st_result))


def is_cloud_directory(st_result: os.stat_result) -> bool:
    return stat.S_ISDIR(st_result.st_mode) and is_cloud_reparse_point(st_result)


def has_cloud_unavailable_attributes(st_result: os.stat_result) -> bool:
    return bool(file_attributes(st_result) & FILE_ATTRIBUTE_CLOUD_UNAVAILABLE)


def is_cloud_system_file(st_result: os.stat_result) -> bool:
    attrs = file_attributes(st_result)
    return bool(attrs & FILE_ATTRIBUTE_SYSTEM and attrs & FILE_ATTRIBUTE_HIDDEN)


def is_allowed_cloud_reparse_point(st_result: os.stat_result) -> bool:
    if not is_cloud_reparse_point(st_result):
        return False
    return stat.S_ISDIR(st_result.st_mode) or stat.S_ISREG(st_result.st_mode)


def cloud_skip_reason(st_result: os.stat_result, inside_cloud_tree: bool) -> str | None:
    attrs = file_attributes(st_result)
    if attrs & FILE_ATTRIBUTE_OFFLINE:
        return "OneDrive/云文件仅联机，跳过以避免触发下载"
    if (inside_cloud_tree or is_cloud_reparse_point(st_result)) and attrs & FILE_ATTRIBUTE_RECALL_ON_OPEN:
        return "OneDrive/云文件打开时会召回下载，已跳过"
    if attrs & FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS:
        return "OneDrive/云文件读取内容时会召回下载，已跳过"
    if inside_cloud_tree and is_cloud_system_file(st_result):
        return "OneDrive 系统隐藏元数据文件，已跳过"
    return None


def record_cloud_skip(
    bucket: list[str],
    source: Path,
    destination: Path,
    st_result: os.stat_result,
    reason: str,
) -> None:
    attrs = file_attributes(st_result)
    record_problem(
        bucket,
        "跳过 OneDrive/云文件，避免触发下载或复制云端元数据",
        source,
        destination,
        reason=f"{reason}; attributes=0x{attrs:X}; reparse_tag=0x{reparse_tag(st_result):X}",
    )


def is_office_lock_file(path: Path) -> bool:
    return path.name.startswith(OFFICE_LOCK_PREFIX)


def record_transient_file_skip(
    bucket: list[str],
    source: Path,
    destination: Path,
    exc: BaseException,
) -> None:
    record_problem(
        bucket,
        "跳过临时锁文件",
        source,
        destination,
        exc=exc,
        reason="文件名以 ~$ 开头，通常是 Office 正在打开文档时创建的临时锁文件。",
    )


def rel_to_posix(path: Path) -> str:
    return path.as_posix()


def same_file_metadata(source_stat: os.stat_result, previous_path: Path) -> bool:
    try:
        previous_stat = stat_path(previous_path)
    except OSError:
        return False
    return (
        source_stat.st_size == previous_stat.st_size
        and source_stat.st_mtime_ns == previous_stat.st_mtime_ns
    )


def load_previous_file_index(task: TaskPaths, snapshot_id: str | None) -> dict[str, tuple[int, int]] | None:
    if snapshot_id is None:
        return None
    manifest_path = task.manifests / f"{snapshot_id}.json"
    if not path_exists(manifest_path):
        return None

    try:
        with open(fs_path(manifest_path), "r", encoding="utf-8") as file:
            manifest = json.load(file)
    except Exception:
        return None

    records = manifest.get("files")
    if not isinstance(records, list):
        return None

    index: dict[str, tuple[int, int]] = {}
    for record in records:
        if not isinstance(record, dict):
            continue
        try:
            rel_path = str(record["path"])
            size = int(record["size"])
            mtime_ns = int(record["mtime_ns"])
        except (KeyError, TypeError, ValueError):
            continue
        index[rel_path] = (size, mtime_ns)
    return index


def metadata_matches_previous(
    source_stat: os.stat_result,
    rel_path: Path,
    previous_path: Path | None,
    previous_file_index: dict[str, tuple[int, int]] | None,
) -> bool:
    if previous_file_index is not None:
        previous_metadata = previous_file_index.get(rel_to_posix(rel_path))
        if previous_metadata is None:
            return False
        previous_size, previous_mtime_ns = previous_metadata
        return source_stat.st_size == previous_size and source_stat.st_mtime_ns == previous_mtime_ns

    if previous_path is None:
        return False
    return same_file_metadata(source_stat, previous_path)


def mark_readonly(path: Path) -> None:
    try:
        os.chmod(fs_path(path), stat.S_IREAD)
    except OSError:
        pass


def add_file_record(
    stats: SnapshotStats,
    rel_path: Path,
    copied_path: Path,
    storage: str,
    previous_snapshot: str | None,
) -> None:
    try:
        copied_stat = stat_path(copied_path)
    except OSError:
        return
    stats.file_records.append(
        {
            "path": rel_to_posix(rel_path),
            "size": copied_stat.st_size,
            "mtime_ns": copied_stat.st_mtime_ns,
            "storage": storage,
            "previous_snapshot": previous_snapshot,
        }
    )


def copy_file_for_snapshot(
    source: Path,
    destination: Path,
    rel_path: Path,
    source_stat: os.stat_result,
    previous_path: Path | None,
    previous_snapshot_id: str | None,
    stats: SnapshotStats,
) -> None:
    if previous_path is not None and same_file_metadata(source_stat, previous_path):
        try:
            os.link(fs_path(previous_path), fs_path(destination))
            stats.files += 1
            stats.hardlinked += 1
            add_file_record(stats, rel_path, destination, "hardlink", previous_snapshot_id)
            return
        except Exception as exc:
            record_problem(
                stats.warnings,
                "创建硬链接失败，已降级为普通复制",
                previous_path,
                destination,
                exc=exc,
            )

    try:
        shutil.copy2(fs_path(source), fs_path(destination), follow_symlinks=False)
        stats.files += 1
        if previous_path is not None and same_file_metadata(source_stat, previous_path):
            stats.hardlink_fallback_copied += 1
            storage = "copy_after_hardlink_failed"
        else:
            stats.copied += 1
            storage = "copy"
        add_file_record(stats, rel_path, destination, storage, None)
    except Exception as exc:
        stats.skipped += 1
        if isinstance(exc, PermissionError) and is_office_lock_file(source):
            record_transient_file_skip(stats.warnings, source, destination, exc)
            try:
                unlink_path(destination, missing_ok=True)
            except OSError:
                pass
            return
        record_problem(stats.errors, "复制文件到快照失败", source, destination, exc=exc)
        try:
            unlink_path(destination, missing_ok=True)
        except OSError:
            pass
        return

    try:
        source_after = stat_path(source)
        if (
            source_after.st_size != source_stat.st_size
            or source_after.st_mtime_ns != source_stat.st_mtime_ns
        ):
            record_problem(
                stats.warnings,
                "复制过程中源文件发生变化，快照文件可能对应中间状态",
                source,
                destination,
                reason=(
                    f"复制前 size={source_stat.st_size}, mtime_ns={source_stat.st_mtime_ns}; "
                    f"复制后 size={source_after.st_size}, mtime_ns={source_after.st_mtime_ns}"
                ),
            )
    except Exception as exc:
        record_problem(stats.warnings, "复制后重新读取源文件状态失败", source, destination, exc=exc)


def build_snapshot_tree(
    source_dir: Path,
    snapshot_dir: Path,
    previous_snapshot: Path | None,
    previous_snapshot_id: str | None,
    rel_dir: Path,
    stats: SnapshotStats,
    inside_cloud_tree: bool = False,
) -> None:
    try:
        entries_context = os.scandir(fs_path(source_dir))
    except Exception as exc:
        record_problem(stats.errors, "读取源文件夹内容失败", source_dir, snapshot_dir, exc=exc)
        return

    with entries_context as entries:
        for entry in entries:
            source_item = source_dir / entry.name
            destination_item = snapshot_dir / entry.name
            rel_path = rel_dir / entry.name
            previous_item = previous_snapshot / rel_path if previous_snapshot is not None else None

            try:
                item_stat = entry.stat(follow_symlinks=False)
            except Exception as exc:
                stats.skipped += 1
                record_problem(stats.errors, "读取源路径状态失败", source_item, destination_item, exc=exc)
                continue

            cloud_reason = cloud_skip_reason(item_stat, inside_cloud_tree)
            if stat.S_ISREG(item_stat.st_mode) and cloud_reason is not None:
                stats.skipped += 1
                stats.cloud_skipped += 1
                record_cloud_skip(stats.warnings, source_item, destination_item, item_stat, cloud_reason)
                continue

            if is_reparse_point(item_stat) and not is_allowed_cloud_reparse_point(item_stat):
                stats.skipped += 1
                record_problem(
                    stats.warnings,
                    "跳过重解析点或符号链接，避免递归、链接污染或权限异常",
                    source_item,
                    destination_item,
                )
                continue

            if stat.S_ISDIR(item_stat.st_mode):
                item_inside_cloud_tree = inside_cloud_tree or is_cloud_directory(item_stat)
                try:
                    mkdir_path(destination_item)
                    stats.dirs += 1
                    if is_cloud_directory(item_stat):
                        stats.cloud_dirs += 1
                except Exception as exc:
                    stats.skipped += 1
                    record_problem(stats.errors, "创建快照文件夹失败", source_item, destination_item, exc=exc)
                    continue

                build_snapshot_tree(
                    source_item,
                    destination_item,
                    previous_snapshot,
                    previous_snapshot_id,
                    rel_path,
                    stats,
                    item_inside_cloud_tree,
                )
                if item_inside_cloud_tree:
                    try:
                        os.utime(
                            fs_path(destination_item),
                            ns=(item_stat.st_atime_ns, item_stat.st_mtime_ns),
                            follow_symlinks=False,
                        )
                    except Exception as exc:
                        record_problem(stats.warnings, "复制云文件夹时间戳失败", source_item, destination_item, exc=exc)
                else:
                    try:
                        shutil.copystat(
                            fs_path(source_item),
                            fs_path(destination_item),
                            follow_symlinks=False,
                        )
                    except Exception as exc:
                        record_problem(stats.warnings, "复制文件夹属性失败", source_item, destination_item, exc=exc)
                continue

            if stat.S_ISREG(item_stat.st_mode):
                copy_file_for_snapshot(
                    source_item,
                    destination_item,
                    rel_path,
                    item_stat,
                    previous_item,
                    previous_snapshot_id,
                    stats,
                )
                continue

            stats.skipped += 1
            record_problem(
                stats.warnings,
                "跳过非常规文件类型",
                source_item,
                destination_item,
                reason=f"st_mode={item_stat.st_mode}",
            )


def parse_snapshot_id(snapshot_id: str) -> datetime | None:
    try:
        return datetime.strptime(snapshot_id, SNAPSHOT_FORMAT)
    except ValueError:
        return None


def list_snapshots(task: TaskPaths) -> list[SnapshotInfo]:
    if not path_exists(task.snapshots):
        return []

    snapshots: list[SnapshotInfo] = []
    try:
        with os.scandir(fs_path(task.snapshots)) as entries:
            entry_list = list(entries)
    except OSError:
        return []

    for entry in entry_list:
        if entry.name.startswith("."):
            continue
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        created_at = parse_snapshot_id(entry.name)
        if created_at is None:
            continue
        snapshots.append(SnapshotInfo(entry.name, task.snapshots / entry.name, created_at))
    snapshots.sort(key=lambda item: item.created_at)
    return snapshots


def make_tree_readonly(path: Path) -> None:
    for root, dirs, files in os.walk(fs_path(path)):
        root_path = Path(root)
        for name in files:
            try:
                os.chmod(fs_path(root_path / name), stat.S_IREAD)
            except OSError:
                pass
        for name in dirs:
            try:
                os.chmod(fs_path(root_path / name), stat.S_IREAD)
            except OSError:
                pass
    try:
        os.chmod(fs_path(path), stat.S_IREAD)
    except OSError:
        pass


def clear_readonly_and_retry(func, path, exc_info) -> None:  # type: ignore[no-untyped-def]
    try:
        os.chmod(fs_path(path), stat.S_IWRITE)
        func(path)
    except Exception:
        raise


def remove_tree_safely(path: Path, expected_parent: Path) -> None:
    resolved = path.resolve()
    parent_resolved = expected_parent.resolve()
    if not is_same_or_child(resolved, parent_resolved) or norm_abs(resolved) == norm_abs(parent_resolved):
        raise RuntimeError(f"拒绝删除非预期路径：{path}")
    shutil.rmtree(fs_path(resolved), onerror=clear_readonly_and_retry)


def cleanup_temp_build_artifacts(task: TaskPaths) -> list[str]:
    errors: list[str] = []
    for parent in (task.snapshots, task.manifests):
        if not path_exists(parent):
            continue
        try:
            with os.scandir(fs_path(parent)) as entries:
                entry_list = list(entries)
        except Exception as exc:
            errors.append(f"读取临时构建目录失败：{parent}\n{exception_text(exc)}")
            continue

        for entry in entry_list:
            if not entry.name.startswith(TEMP_BUILD_PREFIX):
                continue
            item_path = parent / entry.name
            try:
                if entry.is_dir(follow_symlinks=False):
                    remove_tree_safely(item_path, parent)
                else:
                    unlink_path(item_path, missing_ok=True)
            except Exception as exc:
                errors.append(f"清理未完成临时构建项失败：{item_path}\n{exception_text(exc)}")
    return errors


def create_manifest(
    task: TaskPaths,
    snapshot_id: str,
    previous_snapshot_id: str | None,
    status: str,
    stats: SnapshotStats,
) -> dict[str, object]:
    return {
        "version": 1,
        "snapshot_id": snapshot_id,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "status": status,
        "source": str(task.source),
        "destination": str(task.destination),
        "repository": str(task.repository),
        "previous_snapshot": previous_snapshot_id,
        "retention_policy": {
            "keep_newest_snapshots": KEEP_NEWEST_SNAPSHOTS,
            "keep_hourly_hours": KEEP_HOURLY_HOURS,
            "keep_daily_days": KEEP_DAILY_DAYS,
            "keep_monthly_months": KEEP_MONTHLY_MONTHS,
            "keep_log_days": KEEP_LOG_DAYS,
        },
        "stats": {
            "dirs": stats.dirs,
            "files": stats.files,
            "copied": stats.copied,
            "hardlinked": stats.hardlinked,
            "hardlink_fallback_copied": stats.hardlink_fallback_copied,
            "skipped": stats.skipped,
            "cloud_dirs": stats.cloud_dirs,
            "cloud_skipped": stats.cloud_skipped,
            "error_count": len(stats.errors),
            "warning_count": len(stats.warnings),
        },
        "errors": stats.errors,
        "warnings": stats.warnings,
        "files": stats.file_records,
    }


def compact_json(data: object) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def pretty_json(data: object) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


def create_snapshot(pair_number: int, task: TaskPaths) -> tuple[str | None, Path | None, str | None]:
    snapshots_before = list_snapshots(task)
    previous = snapshots_before[-1] if snapshots_before else None
    snapshot_id = timestamp()
    temp_snapshot = task.snapshots / f"{TEMP_BUILD_PREFIX}{snapshot_id}"
    final_snapshot = task.snapshots / snapshot_id
    temp_manifest = task.manifests / f"{TEMP_BUILD_PREFIX}{snapshot_id}.json"
    final_manifest = task.manifests / f"{snapshot_id}.json"
    report_path = latest_report_path(pair_number, task)
    stats = SnapshotStats()

    try:
        mkdir_path(temp_snapshot, parents=True)
        build_snapshot_tree(
            task.source,
            temp_snapshot,
            previous.path if previous else None,
            previous.snapshot_id if previous else None,
            Path(),
            stats,
        )
        status = "partial" if stats.errors else "complete"
        manifest = create_manifest(
            task,
            snapshot_id,
            previous.snapshot_id if previous else None,
            status,
            stats,
        )
        write_text_path(temp_manifest, compact_json(manifest), encoding="utf-8")
        make_tree_readonly(temp_snapshot)
        rename_path(temp_snapshot, final_snapshot)
        rename_path(temp_manifest, final_manifest)
    except Exception as exc:
        try:
            if path_exists(temp_snapshot):
                remove_tree_safely(temp_snapshot, task.snapshots)
            unlink_path(temp_manifest, missing_ok=True)
        except Exception:
            pass
        try:
            report = write_report(
                report_path,
                pair_number,
                task,
                f"快照生成失败：{snapshot_id}",
                [("致命错误", exception_text(exc))],
                append=True,
            )
            return None, report, None
        except Exception as report_exc:
            return None, None, f"第 {pair_number} 组快照失败，且错误报告写入失败：{report_exc}"

    log_path = task.logs / f"snapshot_{snapshot_id}.txt"
    log_sections: list[tuple[str, list[str] | str]] = [
        (
            "快照统计",
            pretty_json(
                create_manifest(
                    task,
                    snapshot_id,
                    previous.snapshot_id if previous else None,
                    "partial" if stats.errors else "complete",
                    stats,
                )["stats"]
            ),
        )
    ]
    if stats.errors:
        log_sections.append(("错误", stats.errors))
    if stats.warnings:
        log_sections.append(("警告", stats.warnings))
    try:
        write_report(log_path, pair_number, task, f"快照日志：{snapshot_id}", log_sections)
    except OSError:
        pass

    if stats.errors:
        try:
            report = write_report(
                report_path,
                pair_number,
                task,
                f"快照已生成，但部分文件或文件夹失败：{snapshot_id}",
                [("错误", stats.errors), ("警告", stats.warnings or "无")],
                append=True,
            )
            return snapshot_id, report, None
        except Exception as report_exc:
            return snapshot_id, None, f"第 {pair_number} 组快照错误报告写入失败：{report_exc}"

    return snapshot_id, None, None


def read_log(path: Path) -> str:
    if not path_exists(path):
        return "未找到日志文件。"
    for encoding in ("utf-16", "utf-8-sig", "mbcs", "utf-8"):
        try:
            return read_text_path(path, encoding=encoding, errors="replace")
        except LookupError:
            continue
        except OSError:
            raise
    return read_text_path(path, encoding="utf-8", errors="replace")


def extract_error_summary(log_text: str) -> str:
    lines = log_text.splitlines()
    indexes: set[int] = set()
    for index, line in enumerate(lines):
        upper_line = line.upper()
        if (
            "ERROR" in upper_line
            or "0X" in upper_line
            or "错误" in line
            or "失败" in line
            or "拒绝访问" in line
        ):
            indexes.update(range(max(0, index - 1), min(len(lines), index + 3)))
    if indexes:
        return "\n".join(lines[index] for index in sorted(indexes))
    if lines:
        return "未能自动定位具体 ERROR 行，以下是日志末尾内容：\n" + "\n".join(lines[-80:])
    return "robocopy 没有输出可解析的错误行。"


def path_relative_to(source: Path, parent: Path) -> Path:
    return Path(os.path.relpath(os.fspath(source), os.fspath(parent)))


def ensure_safe_child_path(path: Path, expected_parent: Path) -> None:
    path_text = norm_abs(path)
    parent_text = norm_abs(expected_parent)
    try:
        is_child = os.path.commonpath([path_text, parent_text]) == parent_text
    except ValueError:
        is_child = False
    if not is_child or path_text == parent_text:
        raise RuntimeError(f"拒绝操作非预期路径：{path}")


def remove_path_for_mirror(path: Path, expected_parent: Path) -> None:
    ensure_safe_child_path(path, expected_parent)
    try:
        current_stat = stat_path(path, follow_symlinks=False)
    except FileNotFoundError:
        return

    if stat.S_ISDIR(current_stat.st_mode):
        shutil.rmtree(fs_path(path), onerror=clear_readonly_and_retry)
        return

    try:
        os.chmod(fs_path(path), stat.S_IWRITE)
    except OSError:
        pass
    unlink_path(path, missing_ok=True)


def destination_matches_local_source(source_stat: os.stat_result, destination: Path) -> bool:
    try:
        destination_stat = stat_path(destination, follow_symlinks=False)
    except OSError:
        return False
    if not stat.S_ISREG(destination_stat.st_mode):
        return False
    if has_cloud_unavailable_attributes(destination_stat) or is_reparse_point(destination_stat):
        return False
    return (
        source_stat.st_size == destination_stat.st_size
        and source_stat.st_mtime_ns == destination_stat.st_mtime_ns
    )


def find_cloud_directories(source_root: Path) -> tuple[list[Path], list[str]]:
    cloud_dirs: list[Path] = []
    errors: list[str] = []

    def scan(current: Path) -> None:
        try:
            entries_context = os.scandir(fs_path(current))
        except Exception as exc:
            errors.append(f"查找 OneDrive/云文件夹失败：{current}\n{exception_text(exc)}")
            return

        with entries_context as entries:
            for entry in entries:
                source_item = current / entry.name
                try:
                    item_stat = entry.stat(follow_symlinks=False)
                except Exception as exc:
                    errors.append(f"读取源路径状态失败：{source_item}\n{exception_text(exc)}")
                    continue

                if not stat.S_ISDIR(item_stat.st_mode):
                    continue
                if is_cloud_directory(item_stat):
                    cloud_dirs.append(source_item)
                    continue
                if is_reparse_point(item_stat):
                    continue
                scan(source_item)

    scan(source_root)
    return cloud_dirs, errors


def mirror_cloud_tree(
    source_dir: Path,
    destination_dir: Path,
    destination_root: Path,
    stats: CloudMirrorStats,
    inside_cloud_tree: bool = True,
) -> None:
    try:
        mkdir_path(destination_dir, parents=True, exist_ok=True)
        stats.dirs += 1
    except Exception as exc:
        stats.errors.append(f"创建 OneDrive/云镜像文件夹失败：{destination_dir}\n{exception_text(exc)}")
        return

    try:
        entries_context = os.scandir(fs_path(source_dir))
    except Exception as exc:
        stats.errors.append(f"读取 OneDrive/云源文件夹失败：{source_dir}\n{exception_text(exc)}")
        return

    keep_names: set[str] = set()
    with entries_context as entries:
        for entry in entries:
            source_item = source_dir / entry.name
            destination_item = destination_dir / entry.name

            try:
                item_stat = entry.stat(follow_symlinks=False)
            except Exception as exc:
                stats.errors.append(f"读取 OneDrive/云源路径状态失败：{source_item}\n{exception_text(exc)}")
                continue

            cloud_reason = cloud_skip_reason(item_stat, inside_cloud_tree)
            if stat.S_ISREG(item_stat.st_mode) and cloud_reason is not None:
                stats.skipped += 1
                record_cloud_skip(stats.warnings, source_item, destination_item, item_stat, cloud_reason)
                continue

            if is_reparse_point(item_stat) and not is_allowed_cloud_reparse_point(item_stat):
                stats.skipped += 1
                record_problem(
                    stats.warnings,
                    "跳过 OneDrive/云镜像中的非云重解析点",
                    source_item,
                    destination_item,
                    reason=f"attributes=0x{file_attributes(item_stat):X}; reparse_tag=0x{reparse_tag(item_stat):X}",
                )
                continue

            if stat.S_ISDIR(item_stat.st_mode):
                keep_names.add(entry.name)
                try:
                    existing_stat = stat_path(destination_item, follow_symlinks=False)
                    if not stat.S_ISDIR(existing_stat.st_mode):
                        remove_path_for_mirror(destination_item, destination_root)
                except FileNotFoundError:
                    pass
                except Exception as exc:
                    stats.errors.append(f"准备 OneDrive/云镜像文件夹失败：{destination_item}\n{exception_text(exc)}")
                    continue

                mirror_cloud_tree(
                    source_item,
                    destination_item,
                    destination_root,
                    stats,
                    True,
                )
                try:
                    os.utime(
                        fs_path(destination_item),
                        ns=(item_stat.st_atime_ns, item_stat.st_mtime_ns),
                        follow_symlinks=False,
                    )
                except Exception as exc:
                    record_problem(stats.warnings, "更新 OneDrive/云镜像文件夹时间戳失败", source_item, destination_item, exc=exc)
                continue

            if stat.S_ISREG(item_stat.st_mode):
                keep_names.add(entry.name)
                try:
                    current_stat = stat_path(source_item, follow_symlinks=False)
                    current_reason = cloud_skip_reason(current_stat, inside_cloud_tree)
                    if current_reason is not None:
                        stats.skipped += 1
                        record_cloud_skip(stats.warnings, source_item, destination_item, current_stat, current_reason)
                        continue
                    if destination_matches_local_source(current_stat, destination_item):
                        stats.unchanged += 1
                        continue
                    if path_exists(destination_item):
                        remove_path_for_mirror(destination_item, destination_root)
                    shutil.copy2(fs_path(source_item), fs_path(destination_item), follow_symlinks=False)
                    stats.copied += 1
                except Exception as exc:
                    if isinstance(exc, PermissionError) and is_office_lock_file(source_item):
                        stats.skipped += 1
                        record_transient_file_skip(stats.warnings, source_item, destination_item, exc)
                        continue
                    stats.errors.append(f"复制 OneDrive/云本地文件失败：{source_item} -> {destination_item}\n{exception_text(exc)}")
                continue

            stats.skipped += 1
            record_problem(
                stats.warnings,
                "跳过 OneDrive/云镜像中的非常规文件类型",
                source_item,
                destination_item,
                reason=f"st_mode={item_stat.st_mode}",
            )

    prune_cloud_destination(destination_dir, destination_root, keep_names, stats)


def prune_cloud_destination(
    destination_dir: Path,
    destination_root: Path,
    keep_names: set[str],
    stats: CloudMirrorStats,
) -> None:
    try:
        with os.scandir(fs_path(destination_dir)) as entries:
            entry_list = list(entries)
    except FileNotFoundError:
        return
    except Exception as exc:
        stats.errors.append(f"读取 OneDrive/云镜像目标文件夹失败：{destination_dir}\n{exception_text(exc)}")
        return

    for entry in entry_list:
        if entry.name in keep_names:
            continue
        destination_item = destination_dir / entry.name
        try:
            remove_path_for_mirror(destination_item, destination_root)
            stats.deleted += 1
        except Exception as exc:
            stats.errors.append(f"删除 OneDrive/云镜像陈旧项失败：{destination_item}\n{exception_text(exc)}")


def cloud_mirror_stats_text(stats: CloudMirrorStats) -> str:
    return json.dumps(
        {
            "cloud_dirs": stats.cloud_dirs,
            "dirs": stats.dirs,
            "copied": stats.copied,
            "unchanged": stats.unchanged,
            "skipped": stats.skipped,
            "deleted": stats.deleted,
            "error_count": len(stats.errors),
            "warning_count": len(stats.warnings),
        },
        ensure_ascii=False,
        indent=2,
    )


def mirror_cloud_directories(
    pair_number: int,
    task: TaskPaths,
    cloud_dirs: list[Path],
    discovery_errors: list[str],
    run_id: str,
) -> tuple[Path | None, str | None]:
    stats = CloudMirrorStats(cloud_dirs=len(cloud_dirs), errors=list(discovery_errors))
    report_path = latest_report_path(pair_number, task)

    for source_cloud_dir in cloud_dirs:
        rel_path = path_relative_to(source_cloud_dir, task.source)
        destination_cloud_dir = task.destination / rel_path
        mirror_cloud_tree(source_cloud_dir, destination_cloud_dir, destination_cloud_dir, stats)

    if cloud_dirs or discovery_errors:
        log_path = task.logs / f"cloud_mirror_{run_id}_pair{pair_number}.txt"
        log_sections: list[tuple[str, list[str] | str]] = [
            ("OneDrive/云本地文件镜像统计", cloud_mirror_stats_text(stats)),
        ]
        if stats.errors:
            log_sections.append(("错误", stats.errors))
        if stats.warnings:
            log_sections.append(("警告", stats.warnings))
        try:
            write_report(log_path, pair_number, task, f"OneDrive/云本地文件镜像日志：{run_id}", log_sections)
        except OSError:
            pass

    if not stats.errors:
        return None, None

    try:
        report = write_report(
            report_path,
            pair_number,
            task,
            f"OneDrive/云本地文件镜像出现错误：{run_id}",
            [
                ("OneDrive/云本地文件镜像统计", cloud_mirror_stats_text(stats)),
                ("错误", stats.errors),
                ("警告", stats.warnings or "无"),
            ],
            append=True,
        )
        return report, None
    except Exception as exc:
        return None, f"第 {pair_number} 组 OneDrive/云本地文件镜像错误报告写入失败：{exc}"


def build_robocopy_command(
    source: Path,
    destination: Path,
    log_path: Path,
    excluded_dirs: list[Path] | None = None,
) -> list[str]:
    command = [
        "robocopy",
        str(source),
        str(destination),
        "/MIR",
        "/COPY:DAT",
        "/DCOPY:DAT",
        "/R:0",
        "/W:0",
        f"/MT:{ROBOCOPY_THREADS}",
        "/XJ",
        "/XA:O",
        "/SL",
        "/FP",
        "/NP",
        "/NFL",
        "/NDL",
    ]
    if excluded_dirs:
        command.append("/XD")
        command.extend(str(path) for path in excluded_dirs)
    command.append(f"/UNILOG:{log_path}")
    return command


def mirror_latest(pair_number: int, task: TaskPaths) -> tuple[Path | None, str | None]:
    run_id = timestamp()
    log_path = task.logs / f"robocopy_{run_id}_pair{pair_number}.log"
    report_path = latest_report_path(pair_number, task)
    cloud_dirs, cloud_discovery_errors = find_cloud_directories(task.source)
    command = build_robocopy_command(task.source, task.destination, log_path, cloud_dirs)

    try:
        completed = subprocess.run(
            command,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:
        try:
            report = write_report(
                report_path,
                pair_number,
                task,
                f"目标最终文件夹镜像失败：{run_id}",
                [("启动 robocopy 失败", exception_text(exc))],
                append=True,
            )
            return report, None
        except Exception as report_exc:
            return None, f"第 {pair_number} 组 robocopy 启动失败，且错误报告写入失败：{report_exc}"

    if completed.returncode < ROBOCOPY_ERROR_CODE:
        try:
            unlink_path(log_path, missing_ok=True)
        except OSError:
            pass
        return mirror_cloud_directories(pair_number, task, cloud_dirs, cloud_discovery_errors, run_id)

    try:
        log_text = read_log(log_path)
        report = write_report(
            report_path,
            pair_number,
            task,
            f"目标最终文件夹镜像出现错误：{run_id}",
            [
                (
                    "robocopy 状态",
                    "\n".join(
                        [
                            f"返回码：{completed.returncode}",
                            "返回码大于等于 8，表示至少有复制、删除或访问失败。",
                            "本程序使用 /R:0 /W:0，失败项不会反复重试。",
                        ]
                    ),
                ),
                ("错误摘要", extract_error_summary(log_text)),
                ("完整 robocopy 日志", log_text),
            ],
            append=True,
        )
        return report, None
    except Exception as exc:
        return None, (
            f"第 {pair_number} 组 robocopy 失败，且错误报告写入失败：{exc}\n"
            f"robocopy 日志路径：{log_path}"
        )


def choose_retained_snapshots(snapshots: list[SnapshotInfo], now: datetime) -> set[str]:
    keep: set[str] = set()
    for info in snapshots[-KEEP_NEWEST_SNAPSHOTS:]:
        keep.add(info.snapshot_id)

    bucket_winners: dict[tuple[str, str], SnapshotInfo] = {}
    for info in snapshots:
        age = now - info.created_at
        if age <= timedelta(hours=KEEP_HOURLY_HOURS):
            bucket = ("hour", info.created_at.strftime("%Y%m%d%H"))
        elif age <= timedelta(days=KEEP_DAILY_DAYS):
            bucket = ("day", info.created_at.strftime("%Y%m%d"))
        elif age <= timedelta(days=31 * KEEP_MONTHLY_MONTHS):
            bucket = ("month", info.created_at.strftime("%Y%m"))
        else:
            continue

        current = bucket_winners.get(bucket)
        if current is None or info.created_at > current.created_at:
            bucket_winners[bucket] = info

    keep.update(info.snapshot_id for info in bucket_winners.values())
    return keep


def prune_snapshots(task: TaskPaths) -> list[str]:
    errors: list[str] = []
    snapshots = list_snapshots(task)
    if not snapshots:
        return errors

    keep = choose_retained_snapshots(snapshots, datetime.now())
    for info in snapshots:
        if info.snapshot_id in keep:
            continue
        try:
            remove_tree_safely(info.path, task.snapshots)
        except Exception as exc:
            errors.append(f"删除过期快照失败：{info.path}\n{exception_text(exc)}")
            continue

        for related_path in (
            task.manifests / f"{info.snapshot_id}.json",
            task.logs / f"snapshot_{info.snapshot_id}.txt",
        ):
            try:
                unlink_path(related_path, missing_ok=True)
            except Exception as exc:
                errors.append(f"删除过期快照关联文件失败：{related_path}\n{exception_text(exc)}")
    return errors


def prunable_run_log_created_at(log_name: str) -> datetime | None:
    if log_name.startswith("cloud_mirror_") and log_name.endswith(".txt"):
        run_part = log_name[len("cloud_mirror_") : -len(".txt")]
    elif log_name.startswith("robocopy_") and log_name.endswith(".log"):
        run_part = log_name[len("robocopy_") : -len(".log")]
    else:
        return None

    run_id, separator, _ = run_part.partition("_pair")
    if not separator:
        return None
    return parse_snapshot_id(run_id)


def snapshot_log_id(log_name: str) -> str | None:
    if not log_name.startswith("snapshot_") or not log_name.endswith(".txt"):
        return None

    snapshot_id = log_name[len("snapshot_") : -len(".txt")]
    if parse_snapshot_id(snapshot_id) is None:
        return None
    return snapshot_id


def list_snapshot_ids_for_log_prune(task: TaskPaths) -> tuple[set[str] | None, str | None]:
    if not path_exists(task.snapshots):
        return set(), None

    try:
        with os.scandir(fs_path(task.snapshots)) as entries:
            entry_list = list(entries)
    except OSError as exc:
        return None, f"读取快照文件夹失败：{task.snapshots}\n{exception_text(exc)}"

    snapshot_ids: set[str] = set()
    for entry in entry_list:
        if entry.name.startswith("."):
            continue
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        if parse_snapshot_id(entry.name) is not None:
            snapshot_ids.add(entry.name)
    return snapshot_ids, None


def prune_old_logs(task: TaskPaths, now: datetime) -> list[str]:
    errors: list[str] = []
    if not path_exists(task.logs):
        return errors

    snapshot_ids, snapshot_id_error = list_snapshot_ids_for_log_prune(task)
    if snapshot_id_error is not None:
        errors.append(snapshot_id_error)

    try:
        with os.scandir(fs_path(task.logs)) as entries:
            entry_list = list(entries)
    except OSError as exc:
        return [f"读取日志文件夹失败：{task.logs}\n{exception_text(exc)}"]

    cutoff = now - timedelta(days=KEEP_LOG_DAYS)
    for entry in entry_list:
        try:
            if not entry.is_file(follow_symlinks=False):
                continue
        except OSError:
            continue

        log_path = task.logs / entry.name
        logged_snapshot_id = snapshot_log_id(entry.name)
        if logged_snapshot_id is not None:
            if snapshot_ids is not None and logged_snapshot_id not in snapshot_ids:
                try:
                    unlink_path(log_path, missing_ok=True)
                except Exception as exc:
                    errors.append(f"删除孤儿快照日志失败：{log_path}\n{exception_text(exc)}")
            continue

        created_at = prunable_run_log_created_at(entry.name)
        if created_at is None or created_at >= cutoff:
            continue

        try:
            unlink_path(log_path, missing_ok=True)
        except Exception as exc:
            errors.append(f"删除过期日志失败：{log_path}\n{exception_text(exc)}")
    return errors


def select_snapshot_at_or_before(snapshots: list[SnapshotInfo], target: datetime) -> SnapshotInfo | None:
    before = [info for info in snapshots if info.created_at <= target]
    if before:
        return before[-1]
    if snapshots:
        return min(snapshots, key=lambda info: abs(info.created_at - target))
    return None


def create_shortcut(link_path: Path, target_path: Path) -> None:
    env = os.environ.copy()
    env["COPY_FOLDER_LINK_PATH"] = str(link_path)
    env["COPY_FOLDER_TARGET_PATH"] = str(target_path)
    command = (
        "$shell = New-Object -ComObject WScript.Shell; "
        "$shortcut = $shell.CreateShortcut($env:COPY_FOLDER_LINK_PATH); "
        "$shortcut.TargetPath = $env:COPY_FOLDER_TARGET_PATH; "
        "$shortcut.WorkingDirectory = $env:COPY_FOLDER_TARGET_PATH; "
        "$shortcut.Save()"
    )
    subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        env=env,
    )


def update_snapshot_links(task: TaskPaths) -> list[str]:
    errors: list[str] = []
    snapshots = list_snapshots(task)
    if not snapshots:
        return errors

    now = datetime.now()
    link_targets = {
        "latest.lnk": snapshots[-1],
        "one_hour_ago.lnk": select_snapshot_at_or_before(snapshots, now - timedelta(hours=1)),
        "one_day_ago.lnk": select_snapshot_at_or_before(snapshots, now - timedelta(days=1)),
        "one_month_ago.lnk": select_snapshot_at_or_before(snapshots, now - timedelta(days=31)),
    }

    mkdir_path(task.links, parents=True, exist_ok=True)
    for link_name, snapshot in link_targets.items():
        if snapshot is None:
            continue
        try:
            create_shortcut(task.links / link_name, snapshot.path)
        except Exception as exc:
            errors.append(f"创建快捷方式失败：{task.links / link_name} -> {snapshot.path}\n{exception_text(exc)}")

    index = {
        name: {
            "snapshot_id": snapshot.snapshot_id,
            "target": str(snapshot.path),
            "created_at": snapshot.created_at.isoformat(timespec="seconds"),
        }
        for name, snapshot in link_targets.items()
        if snapshot is not None
    }
    try:
        write_text_path(
            task.links / "link_targets.json",
            compact_json(index),
            encoding="utf-8",
        )
    except Exception as exc:
        errors.append(f"写入快捷方式索引失败：{task.links / 'link_targets.json'}\n{exception_text(exc)}")

    return errors


def write_maintenance_report(pair_number: int, task: TaskPaths, title: str, errors: list[str]) -> Path | None:
    if not errors:
        return None
    report_path = latest_report_path(pair_number, task)
    return write_report(report_path, pair_number, task, title, [("错误", errors)], append=True)


def run_task(pair_number: int, task: TaskPaths) -> tuple[list[Path], list[str]]:
    reports: list[Path] = []
    report_errors: list[str] = []
    latest_report = latest_report_path(pair_number, task)

    cleanup_legacy_reports(task)
    try:
        unlink_path(latest_report, missing_ok=True)
    except OSError:
        pass

    try:
        ensure_task_dirs(task)
    except Exception as exc:
        try:
            reports.append(
                write_report(
                    latest_report,
                    pair_number,
                    task,
                    "repository 初始化失败",
                    [("致命错误", exception_text(exc))],
                    append=True,
                )
            )
        except Exception as report_exc:
            report_errors.append(f"第 {pair_number} 组 repository 初始化失败，且报告写入失败：\n{exception_text(report_exc)}")
        return reports, report_errors

    try:
        with TaskLock(task.lock):
            maintenance_errors = cleanup_temp_build_artifacts(task)
            _, snapshot_report, snapshot_report_error = create_snapshot(pair_number, task)
            if snapshot_report is not None:
                reports.append(snapshot_report)
            if snapshot_report_error is not None:
                report_errors.append(snapshot_report_error)

            mirror_report, mirror_report_error = mirror_latest(pair_number, task)
            if mirror_report is not None:
                reports.append(mirror_report)
            if mirror_report_error is not None:
                report_errors.append(mirror_report_error)

            maintenance_errors.extend(prune_snapshots(task))
            maintenance_errors.extend(prune_old_logs(task, datetime.now()))
            maintenance_errors.extend(update_snapshot_links(task))
            if maintenance_errors:
                try:
                    maintenance_report = write_maintenance_report(
                        pair_number,
                        task,
                        "快照维护出现错误",
                        maintenance_errors,
                    )
                    if maintenance_report is not None:
                        reports.append(maintenance_report)
                except Exception as exc:
                    report_errors.append(f"第 {pair_number} 组维护错误报告写入失败：{exception_text(exc)}")
    except Exception as exc:
        try:
            reports.append(
                write_report(
                    latest_report,
                    pair_number,
                    task,
                    "任务未执行完成",
                    [("致命错误", exception_text(exc))],
                    append=True,
                )
            )
        except Exception as report_exc:
            report_errors.append(f"第 {pair_number} 组任务未执行完成，且报告写入失败：\n{exception_text(report_exc)}")

    return reports, report_errors


def run_copy_jobs(tasks: list[TaskPaths]) -> int:
    reports: list[Path] = []
    report_errors: list[str] = []

    for pair_number, task in enumerate(tasks, start=1):
        task_reports, task_report_errors = run_task(pair_number, task)
        reports.extend(task_reports)
        report_errors.extend(task_report_errors)

    if reports or report_errors:
        if report_errors:
            print("\n".join(report_errors), file=sys.stderr)
        return 2

    return 0


def write_startup_report(tasks: list[TaskPaths], title: str, message: str) -> int:
    for pair_number, task in enumerate(tasks, start=1):
        report_path = latest_report_path(pair_number, task)
        cleanup_legacy_reports(task)
        try:
            unlink_path(report_path, missing_ok=True)
        except OSError:
            pass
        try:
            write_report(report_path, pair_number, task, title, [("错误", message)])
        except Exception as exc:
            print(f"第 {pair_number} 组启动错误报告写入失败：{exception_text(exc)}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)

    if not args:
        show_error("未提供路径参数。\n\n" + usage_text())
        return 1
    if len(args) % 2 != 0:
        show_error("路径参数数量不是偶数，已拒绝执行。\n\n" + usage_text())
        return 1

    tasks = validate_pairs(args)
    if not tasks:
        return 1
    if shutil.which("robocopy") is None:
        return write_startup_report(
            tasks,
            "启动环境错误",
            "未找到 Windows robocopy 命令，无法执行高性能镜像复制。",
        )

    return run_copy_jobs(tasks)


if __name__ == "__main__":
    raise SystemExit(main())
