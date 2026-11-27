"""A2A 传进来的文件：存盘、下载链接（防内网跳板）、导入成数据集。

导入走和网页上传相同的解析路径（api/datasets.py · upload）：网格 → Tecplot →
常规表格 → 已保存的格式适配器。需要现场生成解析器的格式，A2A 下没有人确认，
直接报"不支持"。图片不当表格导入，而是作为本轮附图交给智能体看。
"""
from __future__ import annotations

import base64
import ipaddress
import mimetypes
import socket
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import Dataset
from ..services import storage

MAX_FILE_BYTES = 200 * 1024 * 1024        # 与网页上传一致
DOWNLOAD_TIMEOUT_S = 60.0
NATIVE_EXTS = {".csv", ".tsv", ".xlsx", ".xls", ".parquet", ".json"}


class FileInputError(Exception):
    pass


def _ext_for(filename: str, media_type: str) -> str:
    ext = Path(filename or "").suffix.lower()
    if ext:
        return ext
    guess = mimetypes.guess_extension((media_type or "").split(";")[0].strip()) or ""
    return {".htm": ".csv", ".txt": ".csv", ".jpe": ".jpg"}.get(guess, guess)


def save_raw(owner_id: int, item: Dict[str, Any]) -> Dict[str, Any]:
    """base64 内容落盘到用户 tmp/，返回只含相对路径的条目（可安全写进库）。"""
    raw = item.get("raw") or ""
    try:
        data = base64.b64decode(raw, validate=False)
    except Exception as e:  # noqa: BLE001
        raise FileInputError(f"文件 {item.get('filename') or ''} 的 base64 内容无法解码：{e}") from e
    if not data:
        raise FileInputError(f"文件 {item.get('filename') or ''} 是空的")
    if len(data) > MAX_FILE_BYTES:
        raise FileInputError("文件太大（上限 200 MB）")
    name = item.get("filename") or "upload"
    ext = _ext_for(name, item.get("media_type") or "")
    path = storage.new_file(storage.user_dir(owner_id, "tmp"), stem=Path(name).stem or "a2a", suffix=ext or ".bin")
    path.write_bytes(data)
    return {"path": storage.to_rel(path), "filename": name if Path(name).suffix else f"{name}{ext}",
            "media_type": item.get("media_type") or ""}


def _check_public_host(host: str) -> None:
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as e:
        raise FileInputError(f"无法解析文件链接的域名 {host}") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            raise FileInputError(
                f"文件链接指向内网地址（{host}），已拒绝。如果调用方就在内网，请管理员在 A2A 设置里允许内网链接。")


async def download(owner_id: int, item: Dict[str, Any], *, allow_private: bool) -> Dict[str, Any]:
    import httpx

    url = str(item.get("url") or "")
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise FileInputError(f"只支持 http/https 文件链接：{url[:120]}")
    redirects = 0
    async with httpx.AsyncClient(timeout=DOWNLOAD_TIMEOUT_S, follow_redirects=False) as client:
        while True:
            if not allow_private:
                _check_public_host(urlparse(url).hostname or "")
            async with client.stream("GET", url) as r:
                if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location") and redirects < 3:
                    redirects += 1
                    url = str(httpx.URL(url).join(r.headers["location"]))
                    continue
                if r.status_code != 200:
                    raise FileInputError(f"下载文件失败（HTTP {r.status_code}）：{url[:120]}")
                chunks: List[bytes] = []
                size = 0
                async for chunk in r.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_FILE_BYTES:
                        raise FileInputError("文件太大（上限 200 MB）")
                    chunks.append(chunk)
                media = item.get("media_type") or r.headers.get("content-type", "").split(";")[0]
                break
    name = item.get("filename") or Path(urlparse(url).path).name or "download"
    return save_raw(owner_id, {"raw": base64.b64encode(b"".join(chunks)).decode(), "filename": name,
                               "media_type": media})


def is_image(filename: str, media_type: str) -> bool:
    from ..services.image_parser import IMAGE_EXTS
    return _ext_for(filename, media_type) in IMAGE_EXTS or (media_type or "").startswith("image/")


async def ingest(session: AsyncSession, owner_id: int, saved: Dict[str, Any]) -> List[Dataset]:
    """把已存盘的文件导入成数据集（可能多个：多工作表 Excel、多区网格）。"""
    from ..services.datasets import (
        MESH_EXTS, ingest_mesh_upload, ingest_tecplot_upload, ingest_upload, looks_like_tecplot,
        mesh_reader_available, save_temp_upload,
    )
    from ..services.format_adapter import stage_upload, try_saved_adapter

    path = storage.resolve_owned(saved["path"], owner_id)
    data = path.read_bytes()
    filename = saved.get("filename") or path.name
    ext = Path(filename).suffix.lower()

    if ext in MESH_EXTS and mesh_reader_available():
        return await ingest_mesh_upload(session, owner_id=owner_id, src_path=save_temp_upload(data, filename),
                                        original_filename=filename, display_name=None, description="A2A 传入")
    if looks_like_tecplot(data):
        try:
            return await ingest_tecplot_upload(session, owner_id=owner_id, src_path=save_temp_upload(data, filename),
                                               original_filename=filename, display_name=None, description="A2A 传入")
        except Exception:  # noqa: BLE001
            pass
    if ext in NATIVE_EXTS or not ext:
        try:
            return await ingest_upload(session, owner_id=owner_id,
                                       src_path=save_temp_upload(data, filename if ext else f"{filename}.csv"),
                                       original_filename=filename, display_name=None, description="A2A 传入")
        except Exception:  # noqa: BLE001
            pass
    staged = stage_upload(data, filename, owner_id=owner_id)
    res = await try_saved_adapter(session, owner_id=owner_id, extension=ext, file_path=staged)
    if res:
        from ..api.datasets import _ingest_parsed
        ds = await _ingest_parsed(session, owner_id=owner_id, parsed_parquet_path=Path(res["result_path"]),
                                  original_filename=filename, display_name=None,
                                  description=f"A2A 传入，经格式适配器「{res['adapter_name']}」解析")
        try:
            staged.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass
        return [ds]
    try:
        staged.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        pass
    raise FileInputError(
        f"无法解析文件 {filename}（{ext or '无扩展名'}）。支持 CSV / TSV / Excel / Parquet / JSON / Tecplot / "
        "VTK 等网格格式；其他格式请先在网页端导入一次并保存解析器。")


def split_inputs(files: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """→ (数据文件, 最后一张图片)"""
    data_files: List[Dict[str, Any]] = []
    image: Optional[Dict[str, Any]] = None
    for f in files:
        if is_image(f.get("filename") or "", f.get("media_type") or ""):
            image = f
        else:
            data_files.append(f)
    return data_files, image
