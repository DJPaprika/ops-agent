"""只读工具和接入器共用的文件边界。受信目录必须由服务账号独占写入。"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import IO

LOG_TYPES = frozenset({".log", ".txt", ".jsonl", ".ndjson", ".csv", ".json"})


def is_link(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def safe_root(path: Path) -> Path:
    """先检查原始目录链，避免先 resolve 把链接变成可信根。"""
    path = Path(os.path.abspath(path.expanduser()))
    for part in reversed([path, *path.parents]):
        if is_link(part):
            raise PermissionError("根目录包含链接或重解析点")
    return path


def _relative_name(root: Path) -> Path:
    if root.name == "ingested" and root.parent.name == "logs":
        return Path("logs", "ingested")
    return Path(root.name)


def resolve_allowed_path(file_path: str | Path, allowed_roots: list[Path]) -> Path:
    if not isinstance(file_path, (str, Path)) or not str(file_path).strip():
        raise ValueError("路径不能为空")
    name = str(file_path).strip()
    raw = Path(name)
    if ("\x00" in name or ".." in raw.parts or name.startswith(("\\", "//"))
            or ":" in name[len(raw.drive):] or (raw.drive and not raw.is_absolute())):
        raise PermissionError("不允许的路径")
    roots = [safe_root(r) for r in allowed_roots]
    if not roots:
        raise PermissionError("没有可用的日志目录")
    if raw.is_absolute():
        candidates = [(r, raw) for r in roots if raw.is_relative_to(r)]
    else:
        # 首选带根标识的展示路径，裸文件名只有唯一命中时才能跨根查找。
        candidates = [
            (r, r / raw.relative_to(_relative_name(r)))
            for r in roots if raw.is_relative_to(_relative_name(r))
        ] or [(r, r / raw) for r in roots]

    matches = []
    for root, path in candidates:
        current = root
        for part in path.relative_to(root).parts:
            current /= part
            if is_link(current):
                raise PermissionError("不允许链接或重解析点")
        if path.exists():
            if not path.resolve(strict=True).is_relative_to(root.resolve(strict=True)):
                raise PermissionError("文件越界")
            if path not in matches:
                matches.append(path)
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise ValueError("多个允许目录存在同名文件，请指定根目录")
    if candidates:
        raise FileNotFoundError("文件或目录不存在")
    raise PermissionError("路径不在允许的根目录内")


def display_path(resolved: Path, allowed_roots: list[Path]) -> str:
    for root in allowed_roots:
        if resolved.is_relative_to(root):
            return (_relative_name(root) / resolved.relative_to(root)).as_posix()
    raise PermissionError("不能展示越界路径")


def _open_fd(root: Path, rel: Path, flags: int) -> int:
    """POSIX 用目录描述符逐层打开；Windows 对打开前后的文件身份再校验。"""
    if os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW"):
        dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        directory = os.open(root.anchor, dir_flags)
        try:
            for part in (*root.parts[1:], *rel.parts[:-1]):
                child = os.open(part, dir_flags, dir_fd=directory)
                os.close(directory)
                directory = child
            return os.open(rel.name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
        finally:
            os.close(directory)
    return os.open(root / rel, flags | getattr(os, "O_BINARY", 0), 0o600)


def _checked_fd(path: Path, root: Path, *, append: bool) -> int:
    if path.suffix.lower() not in LOG_TYPES or path == root:
        raise PermissionError("仅支持允许的日志文件类型")
    if any(part.startswith(".") or part.endswith((" ", ".")) or ":" in part
           for part in path.relative_to(root).parts):
        raise PermissionError("拒绝特殊文件名")
    if is_link(path):
        raise PermissionError("不允许打开链接")
    if path.exists():
        info = path.lstat()
        if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_HIDDEN:
            raise PermissionError("拒绝读取隐藏文件")
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise PermissionError("仅支持无硬链接的普通文件")
    flags = (os.O_APPEND | os.O_CREAT | os.O_WRONLY) if append else os.O_RDONLY
    fd = _open_fd(root, path.relative_to(root), flags)
    try:
        actual = os.fstat(fd)
        if (not stat.S_ISREG(actual.st_mode) or actual.st_nlink != 1
                or not os.path.samestat(actual, path.lstat())
                or not path.resolve(strict=True).is_relative_to(safe_root(root).resolve(strict=True))):
            raise PermissionError("文件身份已改变")
        return fd
    except BaseException:
        os.close(fd)
        raise


def open_allowed_binary(path: Path, allowed_roots: list[Path]) -> IO[bytes]:
    resolved = resolve_allowed_path(path, allowed_roots)
    root = next(r for r in allowed_roots if resolved.is_relative_to(r))
    f = os.fdopen(_checked_fd(resolved, root, append=False), "rb")
    try:
        if b"\x00" in f.read(4096):
            raise PermissionError("拒绝读取二进制文件")
        f.seek(0)
        return f
    except BaseException:
        f.close()
        raise


def open_allowed_text(path: Path, allowed_roots: list[Path], *, newline: str | None = None) -> IO[str]:
    import io
    return io.TextIOWrapper(open_allowed_binary(path, allowed_roots), encoding="utf-8-sig",
                            errors="replace", newline=newline)


def append_alerts(directory: Path, filename: str, data: bytes) -> None:
    root = safe_root(directory)
    if Path(filename).name != filename or not filename.endswith(".jsonl"):
        raise PermissionError("接入文件名无效")
    root.mkdir(parents=True, exist_ok=True)
    with os.fdopen(_checked_fd(root / filename, root, append=True), "ab") as handle:
        handle.write(data)
