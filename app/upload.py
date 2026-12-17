import hashlib
import os
import shutil
import stat
import subprocess
import threading
import uuid
import zipfile
import zlib
from pathlib import Path

from . import db, fonts
from .config import FONT_ROOT, SCAN_EXTENSIONS, STATE_DIR

MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "1024"))
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
SEVENZIP_EXTENSIONS = {".7z", ".rar"}
ARCHIVE_EXTENSIONS = {".zip"} | SEVENZIP_EXTENSIONS
MAX_ARCHIVE_MB = int(os.environ.get("MAX_ARCHIVE_MB", "2048"))
MAX_ARCHIVE_BYTES = MAX_ARCHIVE_MB * 1024 * 1024
MAX_ARCHIVE_ENTRIES = int(os.environ.get("MAX_ARCHIVE_ENTRIES", "2000"))
SEVENZIP_BIN = os.environ.get("SEVENZIP_BIN", "/usr/local/bin/7zz")
TMP_DIR = STATE_DIR / "upload-tmp"
_FINALIZE_LOCK = threading.Lock()


class UploadError(Exception):
    pass


class TooLarge(UploadError):
    pass


class FolderExists(UploadError):
    pass


class FolderNotEmpty(UploadError):
    pass


class ArchiveError(UploadError):
    pass


def is_archive_name(name: str) -> bool:
    return Path(str(name).replace("\\", "/")).suffix.lower() in ARCHIVE_EXTENSIONS


def is_sevenzip_name(name: str) -> bool:
    return Path(str(name).replace("\\", "/")).suffix.lower() in SEVENZIP_EXTENSIONS


def normalize_rel(value: str) -> str:
    if "\x00" in value:
        raise UploadError("路径包含非法字符")
    value = value.replace("\\", "/").strip()
    parts = []
    for part in value.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise UploadError("路径不能包含 ..")
        if len(part) > 255:
            raise UploadError("路径片段过长")
        parts.append(part)
    return "/".join(parts)


def _like(value: str) -> str:
    return value.replace("!", "!!").replace("%", "!%").replace("_", "!_")


def resolve_target(folder: str, name: str) -> tuple[str, Path]:
    base = normalize_rel(folder)
    rel = normalize_rel((base + "/" + name) if base else name)
    if not rel:
        raise UploadError("文件名为空")
    candidate = (FONT_ROOT / rel).resolve()
    try:
        candidate.relative_to(FONT_ROOT)
    except ValueError as exc:
        raise UploadError("目标路径越界") from exc
    if candidate == FONT_ROOT:
        raise UploadError("目标路径无效")
    return rel, candidate


def relative_name(folder: str, rel: str) -> str:
    base = normalize_rel(folder)
    if not base:
        return rel
    prefix = base + "/"
    return rel[len(prefix):] if rel.startswith(prefix) else rel


def create_folder(parent: str, name: str) -> str:
    base = normalize_rel(parent)
    folder = (name or "").strip()
    if not folder:
        raise UploadError("文件夹名称不能为空")
    if "/" in folder or "\\" in folder or "\x00" in folder:
        raise UploadError("文件夹名称不能包含路径分隔符")
    if folder in (".", "..") or folder.startswith("."):
        raise UploadError("文件夹名称无效")
    if len(folder) > 255:
        raise UploadError("文件夹名称过长")
    rel = normalize_rel((base + "/" + folder) if base else folder)
    root = FONT_ROOT.resolve()
    candidate = (root / rel).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise UploadError("目标路径越界") from exc
    if candidate == root:
        raise UploadError("目标路径无效")
    if candidate.exists():
        if candidate.is_dir():
            raise FolderExists("文件夹已存在")
        raise UploadError("同名文件已存在")
    try:
        candidate.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise FolderExists("文件夹已存在") from exc
    except OSError as exc:
        raise UploadError(f"创建文件夹失败：{exc}") from exc
    return rel


def _resolve_folder(path: str) -> tuple[str, Path]:
    rel = normalize_rel(path)
    if not rel:
        raise UploadError("不能删除根目录")
    root = FONT_ROOT.resolve()
    candidate = (root / rel).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise UploadError("目标路径越界") from exc
    if candidate == root:
        raise UploadError("目标路径无效")
    return rel, candidate


def folder_summary(conn, path: str) -> dict:
    rel, target = _resolve_folder(path)
    if not target.exists():
        raise FileNotFoundError(rel)
    if not target.is_dir():
        raise UploadError("目标不是文件夹")
    rows = conn.execute(
        "SELECT rel_path FROM fonts WHERE present=1 AND rel_path LIKE ? ESCAPE '!'",
        (_like(rel) + "/%",),
    ).fetchall()
    db_paths = {row["rel_path"] for row in rows}
    root = FONT_ROOT.resolve()
    disk_files = set()
    subfolders = 0
    for current, dirnames, filenames in os.walk(target, followlinks=False):
        subfolders += len(dirnames)
        for name in filenames:
            full = Path(current) / name
            disk_files.add(full.relative_to(root).as_posix())
    fonts = len(db_paths)
    other_files = len([item for item in disk_files if item not in db_paths])
    return {
        "path": rel,
        "fonts": fonts,
        "subfolders": subfolders,
        "other_files": other_files,
        "empty": len(disk_files) == 0,
    }


def delete_folder(conn, path: str, permanent: bool = False, recursive: bool = False) -> dict:
    from . import recycle

    summary = folder_summary(conn, path)
    rel, target = _resolve_folder(summary["path"])
    if not summary["empty"] and not recursive:
        parts = []
        if summary["fonts"]:
            parts.append(f"{summary['fonts']} 个字体")
        if summary["subfolders"]:
            parts.append(f"{summary['subfolders']} 个子文件夹")
        if summary["other_files"]:
            parts.append(f"{summary['other_files']} 个其他文件")
        detail = "、".join(parts) if parts else "存在内容"
        raise FolderNotEmpty(f"文件夹非空（{detail}），请确认后递归删除")
    rows = conn.execute(
        "SELECT * FROM fonts WHERE present=1 AND rel_path LIKE ? ESCAPE '!' ORDER BY rel_path",
        (_like(rel) + "/%",),
    ).fetchall()
    recycled = 0
    deleted = 0
    for row in rows:
        data = dict(row)
        try:
            result = recycle.delete_font(conn, data, permanent)
        except FileNotFoundError:
            db.delete_font_row(conn, int(data["id"]))
            conn.commit()
            deleted += 1
            continue
        if result.get("mode") == "recycled":
            recycled += 1
        else:
            deleted += 1
    if target.exists():
        shutil.rmtree(target)
    return {
        "status": "deleted",
        "path": rel,
        "mode": "deleted" if permanent else "recycled",
        "fonts": len(rows),
        "recycled": recycled,
        "deleted": deleted,
        "subfolders": summary["subfolders"],
        "other_files": summary["other_files"],
    }


class RenameConflict(UploadError):
    pass


def rename_folder(conn, path: str, raw_name: str) -> dict:
    old_rel, old_target = _resolve_folder(path)
    name = (raw_name or "").strip()
    if not name:
        raise UploadError("文件夹名称不能为空")
    if "/" in name or "\\" in name or "\x00" in name:
        raise UploadError("文件夹名称不能包含路径分隔符")
    if name in (".", "..") or name.startswith("."):
        raise UploadError("文件夹名称无效")
    if len(name) > 255:
        raise UploadError("文件夹名称过长")
    parent = old_rel.rsplit("/", 1)[0] if "/" in old_rel else ""
    new_rel = normalize_rel((parent + "/" + name) if parent else name)
    if new_rel == old_rel:
        return {"status": "unchanged", "old_path": old_rel, "path": old_rel, "name": name, "fonts": 0}
    if not old_target.exists():
        raise FileNotFoundError(old_rel)
    if not old_target.is_dir():
        raise UploadError("目标不是文件夹")
    root = FONT_ROOT.resolve()
    new_target = (root / new_rel).resolve()
    try:
        new_target.relative_to(root)
    except ValueError as exc:
        raise UploadError("目标路径越界") from exc
    if new_target.exists():
        raise RenameConflict("目标文件夹已存在")
    conflict = conn.execute(
        "SELECT 1 FROM fonts WHERE rel_path LIKE ? ESCAPE '!' LIMIT 1",
        (_like(new_rel) + "/%",),
    ).fetchone()
    if conflict is not None:
        raise RenameConflict("目标文件夹已存在")
    rows = conn.execute(
        "SELECT id, rel_path FROM fonts WHERE present=1 AND rel_path LIKE ? ESCAPE '!'",
        (_like(old_rel) + "/%",),
    ).fetchall()
    try:
        os.rename(old_target, new_target)
    except OSError as exc:
        raise UploadError(f"重命名失败：{exc}") from exc
    prefix_len = len(old_rel) + 1
    try:
        for row in rows:
            old_path = row["rel_path"]
            new_path = new_rel + "/" + old_path[prefix_len:]
            conn.execute(
                "UPDATE fonts SET rel_path=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (new_path, int(row["id"])),
            )
        conn.commit()
    except Exception as exc:
        conn.rollback()
        try:
            os.rename(new_target, old_target)
        except OSError:
            fonts.log.exception("failed to roll back folder rename for %s", old_rel)
        raise UploadError("重命名失败：无法更新字体记录") from exc
    return {"status": "renamed", "old_path": old_rel, "path": new_rel, "name": name, "fonts": len(rows)}


def rename_font(conn, data: dict, raw_name: str) -> dict:
    new_name = (raw_name or "").strip()
    if not new_name:
        raise UploadError("文件名不能为空")
    if "/" in new_name or "\\" in new_name or "\x00" in new_name:
        raise UploadError("文件名不能包含路径分隔符")
    if new_name in (".", "..") or new_name.startswith("."):
        raise UploadError("文件名无效")
    if len(new_name) > 255:
        raise UploadError("文件名过长")
    suffix = Path(new_name).suffix.lower()
    if suffix not in SCAN_EXTENSIONS:
        raise UploadError("不支持的字体格式")
    old_rel = data["rel_path"]
    parent = old_rel.rsplit("/", 1)[0] if "/" in old_rel else ""
    new_rel = normalize_rel((parent + "/" + new_name) if parent else new_name)
    if new_rel == old_rel:
        return {"status": "unchanged", "id": int(data["id"]), "rel_path": old_rel, "name": data["name"]}
    old_path = fonts.safe_font_path(old_rel)
    _, new_path = resolve_target(parent, new_name)
    if not old_path.is_file():
        raise FileNotFoundError(old_rel)
    if new_path.exists():
        raise RenameConflict("目标文件名已存在")
    exists = conn.execute(
        "SELECT id FROM fonts WHERE rel_path=? AND id<>?",
        (new_rel, int(data["id"])),
    ).fetchone()
    if exists is not None:
        raise RenameConflict("目标文件名已存在")
    try:
        os.rename(old_path, new_path)
    except OSError as exc:
        raise UploadError(f"重命名失败：{exc}") from exc
    try:
        conn.execute(
            "UPDATE fonts SET rel_path=?, name=?, ext=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (new_rel, new_name, suffix, int(data["id"])),
        )
        conn.commit()
    except Exception as exc:
        conn.rollback()
        try:
            os.rename(new_path, old_path)
        except OSError:
            fonts.log.exception("failed to roll back rename for %s", old_rel)
        raise UploadError("重命名失败：无法更新字体记录") from exc
    return {
        "status": "renamed",
        "id": int(data["id"]),
        "old_rel_path": old_rel,
        "rel_path": new_rel,
        "name": new_name,
        "ext": suffix,
    }


def suggest_name(
    conn,
    folder: str,
    name: str,
    reserved: set[str],
) -> tuple[str, Path]:
    rel, path = resolve_target(folder, name)
    stem = path.stem
    suffix = path.suffix
    parent = path.parent
    for index in range(1, 1000):
        candidate = parent / f"{stem} ({index}){suffix}"
        candidate_rel = candidate.relative_to(FONT_ROOT).as_posix()
        if candidate_rel in reserved:
            continue
        exists = conn.execute(
            "SELECT 1 FROM fonts WHERE rel_path=? AND present=1", (candidate_rel,)
        ).fetchone()
        if exists is None and not candidate.exists():
            return candidate_rel, candidate
    raise UploadError("无法生成可用文件名")


def preflight(conn, folder: str, files: list[dict]) -> list[dict]:
    base = normalize_rel(folder)
    reserved: set[str] = set()
    results = []
    for item in files:
        name = str(item.get("name", ""))
        size = int(item.get("size", 0) or 0)
        entry = {
            "name": name,
            "size": size,
            "status": "ok",
            "archive": False,
            "target_path": None,
            "target_name": None,
            "suggested_path": None,
            "suggested_name": None,
            "existing": None,
            "error": None,
        }
        try:
            if is_archive_name(name):
                clean = normalize_rel(name)
                if size <= 0:
                    raise UploadError("空文件")
                if size > MAX_UPLOAD_BYTES:
                    raise UploadError(f"文件超过 {MAX_UPLOAD_MB} MB 限制")
                entry["archive"] = True
                entry["target_name"] = clean.rsplit("/", 1)[-1]
                results.append(entry)
                continue
            rel, path = resolve_target(base, name)
            entry["target_path"] = rel
            entry["target_name"] = relative_name(base, rel)
            if path.suffix.lower() not in SCAN_EXTENSIONS:
                raise UploadError("不支持的字体格式")
            if size <= 0:
                raise UploadError("空文件")
            existing = conn.execute(
                "SELECT id, rel_path, size, mtime_ns, md5, sha1, sha256 "
                "FROM fonts WHERE rel_path=? AND present=1",
                (rel,),
            ).fetchone()
            conflict = existing is not None or rel in reserved or path.exists()
            if conflict:
                suggested_rel, suggested_path = suggest_name(conn, base, name, reserved)
                entry["status"] = "conflict"
                entry["existing"] = dict(existing) if existing else None
                entry["suggested_path"] = suggested_rel
                entry["suggested_name"] = relative_name(base, suggested_rel)
                reserved.add(suggested_rel)
            else:
                reserved.add(rel)
        except UploadError as exc:
            entry["status"] = "invalid"
            entry["error"] = str(exc)
        results.append(entry)
    return results


async def save_stream(request, folder: str, name: str) -> tuple[Path, int, str, str, str]:
    rel, final = resolve_target(folder, name)
    if final.suffix.lower() not in SCAN_EXTENSIONS:
        raise UploadError("不支持的字体格式")
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    tmp = TMP_DIR / (uuid.uuid4().hex + ".part")
    md5 = hashlib.md5()
    sha1 = hashlib.sha1()
    sha256 = hashlib.sha256()
    size = 0
    try:
        with tmp.open("wb") as handle:
            async for chunk in request.stream():
                if not chunk:
                    continue
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise TooLarge(f"文件超过 {MAX_UPLOAD_MB} MB 限制")
                handle.write(chunk)
                md5.update(chunk)
                sha1.update(chunk)
                sha256.update(chunk)
        if size == 0:
            raise UploadError("空文件")
        return tmp, size, md5.hexdigest(), sha1.hexdigest(), sha256.hexdigest()
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


async def save_archive_stream(request) -> tuple[Path, int]:
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    tmp = TMP_DIR / (uuid.uuid4().hex + ".zip")
    size = 0
    try:
        with tmp.open("wb") as handle:
            async for chunk in request.stream():
                if not chunk:
                    continue
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise TooLarge(f"文件超过 {MAX_UPLOAD_MB} MB 限制")
                handle.write(chunk)
        if size == 0:
            raise UploadError("空文件")
        return tmp, size
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _find_duplicate(conn, size: int, sha256: str, sha1: str) -> dict | None:
    row = conn.execute(
        "SELECT id, rel_path FROM fonts WHERE present=1 AND size=? AND "
        "((sha256 IS NOT NULL AND sha256=?) OR (sha256 IS NULL AND sha1=?)) LIMIT 1",
        (size, sha256, sha1),
    ).fetchone()
    if row is not None:
        return dict(row)
    rows = conn.execute(
        "SELECT id, rel_path FROM fonts WHERE present=1 AND size=? "
        "AND sha256 IS NULL AND sha1 IS NULL",
        (size,),
    ).fetchall()
    for candidate in rows:
        try:
            path = fonts.safe_font_path(candidate["rel_path"])
            md5c, sha1c, sha256c = fonts.hash_file(path)
            db.update_hashes(conn, candidate["id"], md5c, sha1c, sha256c)
            conn.commit()
            if sha256c == sha256:
                return dict(candidate)
        except Exception:
            fonts.log.warning("duplicate check failed: %s", candidate["rel_path"], exc_info=True)
    return None


def finalize(
    tmp: Path,
    folder: str,
    name: str,
    size: int,
    md5: str,
    sha1: str,
    sha256: str,
    auto_rename: bool = False,
) -> dict:
    base = normalize_rel(folder)
    rel, final = resolve_target(base, name)
    renamed_from = None
    with _FINALIZE_LOCK:
        conn = db.connect()
        try:
            duplicate = _find_duplicate(conn, size, sha256, sha1)
            if duplicate is not None:
                tmp.unlink(missing_ok=True)
                return {
                    "status": "skipped_duplicate",
                    "existing_id": duplicate["id"],
                    "existing_path": duplicate["rel_path"],
                    "name": name,
                    "size": size,
                    "sha256": sha256,
                }
            existing = conn.execute(
                "SELECT id, rel_path FROM fonts WHERE rel_path=? AND present=1", (rel,)
            ).fetchone()
            if existing is not None or final.exists():
                suggested_rel, suggested_path = suggest_name(conn, base, name, set())
                if auto_rename:
                    renamed_from = rel
                    rel, final = suggested_rel, suggested_path
                else:
                    tmp.unlink(missing_ok=True)
                    return {
                        "status": "conflict",
                        "existing_path": rel,
                        "suggested_path": suggested_rel,
                        "suggested_name": relative_name(base, suggested_rel),
                        "name": name,
                    }
            final.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.replace(tmp, final)
            except OSError:
                shutil.copyfile(tmp, final)
                tmp.unlink(missing_ok=True)
            try:
                os.chmod(final, 0o644)
            except OSError:
                pass
            stat = final.stat()
            meta = fonts.parse_font(final)
            font_id = db.upsert_font(
                conn,
                {
                    "rel_path": rel,
                    "name": final.name,
                    "ext": final.suffix.lower(),
                    "size": stat.st_size,
                    "mtime_ns": stat.st_mtime_ns,
                    "family": meta.get("family"),
                    "subfamily": meta.get("subfamily"),
                    "full_name": meta.get("full_name"),
                    "version": meta.get("version"),
                    "postscript_name": meta.get("postscript_name"),
                    "face_count": meta.get("face_count", 1),
                    "glyph_count": meta.get("glyph_count"),
                    "units_per_em": meta.get("units_per_em"),
                    "md5": md5,
                    "sha1": sha1,
                    "sha256": sha256,
                    "parse_status": meta.get("status", "ok"),
                    "parse_error": meta.get("error"),
                },
                meta.get("faces", []),
            )
            conn.commit()
            return {
                "status": "uploaded",
                "id": font_id,
                "rel_path": rel,
                "name": final.name,
                "size": stat.st_size,
                "md5": md5,
                "sha1": sha1,
                "sha256": sha256,
                "family": meta.get("family"),
                "version": meta.get("version"),
                "face_count": meta.get("face_count", 1),
                "parse_status": meta.get("status", "ok"),
                "parse_error": meta.get("error"),
                "renamed": renamed_from is not None,
                "renamed_from": renamed_from,
            }
        finally:
            conn.close()


def _decode_zip_name(info: zipfile.ZipInfo) -> str:
    name = info.filename
    if info.flag_bits & 0x800:
        return name
    try:
        raw = name.encode("cp437")
    except UnicodeEncodeError:
        return name
    for encoding in ("utf-8", "gb18030", "big5"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return name


def _zip_entry_is_symlink(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0xFFFF
    return stat.S_ISLNK(mode)


def _commit_archive_entries(entries, base: str, archive_name: str, size: int, preserve: bool) -> dict:
    clean_archive = normalize_rel(archive_name)
    archive_dir = "/".join(clean_archive.split("/")[:-1]) if preserve else ""
    display_name = clean_archive.rsplit("/", 1)[-1]
    items = []
    uploaded = duplicates = renamed = failed = parse_failed = 0
    for clean, staged_path, written, md5_hex, sha1_hex, sha256_hex in entries:
        if preserve:
            target_name = (archive_dir + "/" + clean) if archive_dir else clean
        else:
            target_name = clean.rsplit("/", 1)[-1]
        try:
            result = finalize(
                staged_path,
                base,
                target_name,
                written,
                md5_hex,
                sha1_hex,
                sha256_hex,
                auto_rename=True,
            )
        except Exception as exc:
            result = {"status": "error", "name": target_name, "error": f"{type(exc).__name__}: {exc}"}
        result["source"] = clean
        items.append(result)
        status = result.get("status")
        if status == "uploaded":
            uploaded += 1
            if result.get("renamed"):
                renamed += 1
            if result.get("parse_status") == "error":
                parse_failed += 1
        elif status == "skipped_duplicate":
            duplicates += 1
        else:
            failed += 1
    return {
        "status": "archive",
        "archive": True,
        "name": display_name,
        "size": size,
        "uploaded": uploaded,
        "duplicates": duplicates,
        "renamed": renamed,
        "failed": failed,
        "parse_failed": parse_failed,
        "items": items,
    }


def finalize_archive(
    archive_path: Path,
    folder: str,
    archive_name: str,
    size: int,
    preserve: bool,
) -> dict:
    display_name = str(archive_name).replace("\\", "/").rsplit("/", 1)[-1] or "archive.zip"
    staging = None
    try:
        base = normalize_rel(folder)
        try:
            zf = zipfile.ZipFile(archive_path)
        except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError) as exc:
            raise ArchiveError("压缩包解析失败：不是有效的 zip 文件") from exc
        with zf:
            infos = zf.infolist()
            if len(infos) > MAX_ARCHIVE_ENTRIES:
                raise ArchiveError(f"压缩包文件数超过 {MAX_ARCHIVE_ENTRIES} 个限制")
            entries = []
            total_declared = 0
            for info in infos:
                if info.is_dir() or _zip_entry_is_symlink(info):
                    continue
                decoded = _decode_zip_name(info)
                try:
                    clean = normalize_rel(decoded)
                except UploadError as exc:
                    raise ArchiveError(f"压缩包内路径无效：{exc}") from exc
                if not clean:
                    continue
                parts = clean.split("/")
                if any(part.startswith(".") or part == "__MACOSX" for part in parts):
                    continue
                if Path(clean).suffix.lower() not in SCAN_EXTENSIONS:
                    continue
                if info.flag_bits & 0x1:
                    raise ArchiveError("暂不支持加密的压缩包")
                total_declared += max(0, int(info.file_size or 0))
                if total_declared > MAX_ARCHIVE_BYTES:
                    raise ArchiveError(f"压缩包解压后超过 {MAX_ARCHIVE_MB} MB 限制")
                if info.file_size > 64 * 1024 * 1024 and info.compress_size > 0:
                    if info.file_size / info.compress_size > 200:
                        raise ArchiveError("压缩包压缩比异常，已拒绝解压")
                entries.append((info, clean))
            if not entries:
                raise ArchiveError("压缩包内没有可上传的字体文件")
            TMP_DIR.mkdir(parents=True, exist_ok=True)
            staging = TMP_DIR / ("zip-" + uuid.uuid4().hex)
            staging.mkdir(parents=True, exist_ok=False)
            prepared = []
            total_written = 0
            for index, (info, clean) in enumerate(entries):
                staged_path = staging / f"{index}.bin"
                md5 = hashlib.md5()
                sha1 = hashlib.sha1()
                sha256 = hashlib.sha256()
                written = 0
                try:
                    with zf.open(info) as source, staged_path.open("wb") as target:
                        while True:
                            chunk = source.read(1024 * 1024)
                            if not chunk:
                                break
                            written += len(chunk)
                            total_written += len(chunk)
                            if written > info.file_size or total_written > MAX_ARCHIVE_BYTES:
                                raise ArchiveError(f"压缩包解压后超过 {MAX_ARCHIVE_MB} MB 限制")
                            target.write(chunk)
                            md5.update(chunk)
                            sha1.update(chunk)
                            sha256.update(chunk)
                except ArchiveError:
                    raise
                except (zipfile.BadZipFile, RuntimeError, OSError, EOFError, zlib.error, NotImplementedError) as exc:
                    raise ArchiveError(f"压缩包解析失败：{exc}") from exc
                if written == 0:
                    raise ArchiveError(f"压缩包内文件为空：{clean}")
                prepared.append((clean, staged_path, written, md5.hexdigest(), sha1.hexdigest(), sha256.hexdigest()))
            return _commit_archive_entries(prepared, base, archive_name, size, preserve)
    except UploadError as exc:
        return {"status": "error", "archive": True, "name": display_name, "error": str(exc)}
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)


def _sevenzip_run(args: list[str], timeout: int = 120) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            [SEVENZIP_BIN] + args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise ArchiveError("服务器未安装 7zz 解压组件") from exc
    except subprocess.TimeoutExpired as exc:
        raise ArchiveError("压缩包处理超时") from exc
    stdout = proc.stdout.decode("utf-8", "replace")
    stderr = proc.stderr.decode("utf-8", "replace")
    return proc.returncode, stdout, stderr


def _sevenzip_failure(stdout: str, stderr: str) -> str:
    text = ((stderr or "") + "\n" + (stdout or "")).lower()
    if "password" in text:
        return "暂不支持加密的压缩包"
    return "压缩包解析失败（格式无效或文件已损坏）"


def _parse_sevenzip_listing(text: str) -> list[dict]:
    lines = text.replace("\r\n", "\n").splitlines()
    start = None
    for index, line in enumerate(lines):
        if line.strip() == "----------":
            start = index + 1
            break
    if start is None:
        return []
    entries = []
    block: list[str] = []

    def flush() -> None:
        if not block:
            return
        props = {}
        for item in block:
            if " = " in item:
                key, value = item.split(" = ", 1)
                props[key.strip()] = value.strip()
            elif item.rstrip().endswith(" ="):
                props[item.rsplit("=", 1)[0].strip()] = ""
        if props.get("Path"):
            entries.append(props)
        block.clear()

    for line in lines[start:]:
        if line.strip() == "":
            flush()
        else:
            block.append(line)
    flush()
    return entries


def finalize_sevenzip(
    archive_path: Path,
    folder: str,
    archive_name: str,
    size: int,
    preserve: bool,
) -> dict:
    display_name = str(archive_name).replace("\\", "/").rsplit("/", 1)[-1] or "archive"
    staging = None
    listfile = None
    try:
        base = normalize_rel(folder)
        code, out, err = _sevenzip_run(["l", "-slt", "-bd", "-sccUTF-8", str(archive_path)], timeout=120)
        if code != 0:
            raise ArchiveError(_sevenzip_failure(out, err))
        listing = _parse_sevenzip_listing(out)
        if not listing:
            raise ArchiveError(_sevenzip_failure(out, err))
        if len(listing) > MAX_ARCHIVE_ENTRIES:
            raise ArchiveError(f"压缩包文件数超过 {MAX_ARCHIVE_ENTRIES} 个限制")
        selected = []
        seen_clean = set()
        total_declared = 0
        for props in listing:
            raw_path = props.get("Path", "")
            if not raw_path:
                continue
            norm_raw = raw_path.replace("\\", "/")
            if norm_raw.startswith("/") or (len(norm_raw) > 1 and norm_raw[1] == ":"):
                raise ArchiveError("压缩包内路径无效：不允许绝对路径")
            if "\n" in raw_path or "\r" in raw_path:
                raise ArchiveError("压缩包内路径无效")
            attrs = props.get("Attributes", "")
            attr_parts = attrs.split()
            flags = ""
            mode = ""
            if len(attr_parts) >= 2:
                flags = attr_parts[0]
                mode = attr_parts[1]
            elif len(attr_parts) == 1:
                token = attr_parts[0]
                if token and token[0] in ".-dl":
                    mode = token
                else:
                    flags = token
            is_dir = props.get("Folder") == "+" or "D" in flags or mode.startswith("d")
            is_link = mode.startswith("l") or bool(props.get("Symbolic Link")) or bool(props.get("Hard Link")) or bool(props.get("Copy Link"))
            if is_dir or is_link:
                continue
            try:
                clean = normalize_rel(raw_path)
            except UploadError as exc:
                raise ArchiveError(f"压缩包内路径无效：{exc}") from exc
            if not clean:
                continue
            if any(part.startswith(".") or part == "__MACOSX" for part in clean.split("/")):
                continue
            if Path(clean).suffix.lower() not in SCAN_EXTENSIONS:
                continue
            if props.get("Encrypted") == "+":
                raise ArchiveError("暂不支持加密的压缩包")
            try:
                declared = int(props.get("Size") or 0)
                packed = int(props.get("Packed Size") or 0)
            except ValueError as exc:
                raise ArchiveError("压缩包解析失败：条目大小无效") from exc
            if declared < 0:
                raise ArchiveError("压缩包解析失败：条目大小无效")
            if clean in seen_clean:
                raise ArchiveError("压缩包内存在重复路径")
            seen_clean.add(clean)
            total_declared += declared
            if total_declared > MAX_ARCHIVE_BYTES:
                raise ArchiveError(f"压缩包解压后超过 {MAX_ARCHIVE_MB} MB 限制")
            if declared > 64 * 1024 * 1024 and packed > 0 and declared / packed > 200:
                raise ArchiveError("压缩包压缩比异常，已拒绝解压")
            selected.append((raw_path, clean, declared))
        if not selected:
            raise ArchiveError("压缩包内没有可上传的字体文件")
        TMP_DIR.mkdir(parents=True, exist_ok=True)
        job_id = "7z-" + uuid.uuid4().hex
        staging = TMP_DIR / job_id
        staging.mkdir(parents=True, exist_ok=False)
        listfile = TMP_DIR / (job_id + ".lst")
        listfile.write_text("\n".join(item[0] for item in selected) + "\n", encoding="utf-8")
        code, out, err = _sevenzip_run(
            [
                "x", "-y", "-bd", "-sccUTF-8", "-scsUTF-8", "-spd",
                f"-o{staging}", str(archive_path), "@" + str(listfile),
            ],
            timeout=600,
        )
        if code != 0:
            raise ArchiveError(_sevenzip_failure(out, err))
        extracted = {}
        for root_dir, dirnames, filenames in os.walk(staging, followlinks=False):
            root_path = Path(root_dir)
            for name in dirnames:
                if (root_path / name).is_symlink():
                    raise ArchiveError("压缩包包含不支持的符号链接")
            for name in filenames:
                full = root_path / name
                if full.is_symlink() or not full.is_file():
                    raise ArchiveError("压缩包包含不支持的符号链接")
                rel = full.relative_to(staging).as_posix()
                extracted[rel] = full
        prepared = []
        total_written = 0
        for raw_path, clean, declared in selected:
            staged_path = extracted.get(clean)
            if staged_path is None or not staged_path.is_file():
                raise ArchiveError(f"压缩包解压失败：缺少 {clean}")
            stat_result = staged_path.stat()
            if stat_result.st_size != declared:
                raise ArchiveError(f"压缩包解压失败：{clean} 大小不一致")
            total_written += stat_result.st_size
            if total_written > MAX_ARCHIVE_BYTES:
                raise ArchiveError(f"压缩包解压后超过 {MAX_ARCHIVE_MB} MB 限制")
            md5 = hashlib.md5()
            sha1 = hashlib.sha1()
            sha256 = hashlib.sha256()
            with staged_path.open("rb") as handle:
                while True:
                    chunk = handle.read(1024 * 1024)
                    if not chunk:
                        break
                    md5.update(chunk)
                    sha1.update(chunk)
                    sha256.update(chunk)
            prepared.append((clean, staged_path, stat_result.st_size, md5.hexdigest(), sha1.hexdigest(), sha256.hexdigest()))
        return _commit_archive_entries(prepared, base, archive_name, size, preserve)
    except UploadError as exc:
        return {"status": "error", "archive": True, "name": display_name, "error": str(exc)}
    except Exception as exc:
        fonts.log.exception("7zz archive processing failed")
        return {"status": "error", "archive": True, "name": display_name, "error": f"压缩包处理失败：{type(exc).__name__}: {exc}"}
    finally:
        if listfile is not None:
            listfile.unlink(missing_ok=True)
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
