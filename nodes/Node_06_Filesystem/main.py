"""
Node 06: Filesystem - 文件系统操作
====================================
提供文件读写、目录管理、文件搜索、压缩解压功能
"""

import logging  # auto: ensure module logger is defined
logger = logging.getLogger(__name__)

import os
import io
import shutil
import zipfile
import tarfile
import hashlib
import mimetypes
from datetime import datetime
from typing import List, Optional
from pathlib import Path
from fastapi import FastAPI, HTTPException, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from core.fs_walk import iter_tree_files
from nodes.common.cors_config import get_cors_origins

from nodes.common.node_auth import install_node_auth

app = FastAPI(title="Node 06 - Filesystem", version="2.0.0")
app.add_middleware(CORSMiddleware, allow_origins=get_cors_origins(), allow_credentials=True, allow_methods=["*"], allow_headers=["*"])

# HTTP 面的身份认证。此前这个节点的 HTTP 面没有任何认证,且绑 0.0.0.0。
# 实现在 nodes.common.node_auth,判定复用 core.auth(网关与 launcher 早就在用)。
install_node_auth(app, "Node_06_Filesystem")

# 基础目录（从环境变量读取）
BASE_DIR = os.getenv("FILESYSTEM_BASE_DIR") or os.path.expanduser("~")
os.makedirs(BASE_DIR, exist_ok=True)

class FileInfo(BaseModel):
    name: str
    path: str
    type: str  # file, directory
    size: int
    modified_at: datetime
    created_at: datetime
    mime_type: Optional[str] = None
    permissions: str

class FilesystemManager:
    def __init__(self):
        self.base_dir = Path(BASE_DIR).resolve()
        self.allowed_extensions = os.getenv("FILESYSTEM_ALLOWED_EXTENSIONS", "*").split(",")
        self.max_file_size = int(os.getenv("FILESYSTEM_MAX_FILE_SIZE", "104857600"))  # 100MB

    def _resolve_path(self, path: str) -> Path:
        """解析并验证路径"""
        # 本来就在根目录里的绝对路径照原样用;别的开头的「/」按根目录算
        given = Path(os.path.expanduser(path))
        if given.is_absolute() and given.resolve().is_relative_to(self.base_dir):
            full_path = given.resolve()
        else:
            full_path = (self.base_dir / path.lstrip("/")).resolve()

        # 安全检查:必须落在 base_dir 内。原来用无分隔符的 str.startswith 前缀判断,
        # base=/data/fs 时 /data/fs_evil/... 会被误判为"在内部" → 沙箱逃逸(可读写/
        # 删除外部文件)。改用按路径分量的 relative_to 判定,兄弟同前缀目录不再命中。
        try:
            full_path.relative_to(self.base_dir)
        except ValueError:
            raise HTTPException(status_code=403, detail="Access denied: path outside base directory")

        return full_path

    def _not_found(self, what: str, full_path: Path) -> HTTPException:
        """找不到时照实说按哪个路径找的:这个节点只在自己的根目录里操作,「/a/b」也按根目录下的 a/b 算(第 12 轮真跑:
        模型给了一个真实存在的绝对路径,节点回一句「Path not found」,看不出是根目录不同)。"""
        return HTTPException(
            status_code=404,
            detail=f"{what} not found: {full_path}(这个节点只在 {self.base_dir} 里操作,路径都按它算,"
            f"开头的「/」也一样;根目录由 FILESYSTEM_BASE_DIR 定)",
        )

    def _get_file_info(self, path: Path) -> FileInfo:
        """获取文件信息"""
        stat = path.stat()
        mime_type, _ = mimetypes.guess_type(str(path))

        return FileInfo(
            name=path.name,
            path=str(path.relative_to(self.base_dir)),
            type="directory" if path.is_dir() else "file",
            size=stat.st_size,
            modified_at=datetime.fromtimestamp(stat.st_mtime),
            created_at=datetime.fromtimestamp(stat.st_ctime),
            mime_type=mime_type,
            permissions=oct(stat.st_mode)[-3:]
        )

    def list_directory(self, path: str = "") -> List[FileInfo]:
        """列出目录内容"""
        full_path = self._resolve_path(path)

        if not full_path.exists():
            raise self._not_found("Path", full_path)

        if not full_path.is_dir():
            raise HTTPException(status_code=400, detail="Path is not a directory")

        items = []
        for item in full_path.iterdir():
            try:
                items.append(self._get_file_info(item))
            except Exception as exc:
                logger.warning("Exception suppressed: %s", exc)

        return sorted(items, key=lambda x: (x.type != "directory", x.name.lower()))

    def read_file(self, path: str) -> bytes:
        """读取文件"""
        full_path = self._resolve_path(path)

        if not full_path.exists():
            raise self._not_found("File", full_path)

        if full_path.is_dir():
            raise HTTPException(status_code=400, detail="Path is a directory")

        with open(full_path, 'rb') as f:
            return f.read()

    @staticmethod
    def _keep_existing(full_path: Path, overwrite: bool) -> None:
        if full_path.exists() and not overwrite:
            raise HTTPException(status_code=409, detail=f"{full_path} 已经有了,没有动它;确定要覆盖就传 overwrite=true")

    def write_file(self, path: str, content: bytes, append: bool = False, overwrite: bool = False) -> FileInfo:
        """写入文件"""
        full_path = self._resolve_path(path)
        self._keep_existing(full_path, append or overwrite)

        # 检查文件大小限制
        if len(content) > self.max_file_size:
            raise HTTPException(status_code=413, detail=f"File too large, max size: {self.max_file_size} bytes")

        # 创建父目录
        full_path.parent.mkdir(parents=True, exist_ok=True)

        mode = 'ab' if append else 'wb'
        with open(full_path, mode) as f:
            f.write(content)

        return self._get_file_info(full_path)

    def delete_file(self, path: str) -> bool:
        """删除文件或目录"""
        full_path = self._resolve_path(path)

        if not full_path.exists():
            raise self._not_found("Path", full_path)

        if full_path.is_dir():
            shutil.rmtree(full_path)
        else:
            full_path.unlink()

        return True

    def create_directory(self, path: str) -> FileInfo:
        """创建目录"""
        full_path = self._resolve_path(path)
        full_path.mkdir(parents=True, exist_ok=True)
        return self._get_file_info(full_path)

    def move_file(self, source: str, destination: str, overwrite: bool = False) -> FileInfo:
        """移动/重命名文件"""
        src_path = self._resolve_path(source)
        dst_path = self._resolve_path(destination)

        if not src_path.exists():
            raise self._not_found("Source", src_path)
        self._keep_existing(dst_path, overwrite)

        dst_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src_path), str(dst_path))

        return self._get_file_info(dst_path)

    def copy_file(self, source: str, destination: str, overwrite: bool = False) -> FileInfo:
        """复制文件"""
        src_path = self._resolve_path(source)
        dst_path = self._resolve_path(destination)

        if not src_path.exists():
            raise self._not_found("Source", src_path)
        self._keep_existing(dst_path, overwrite)

        dst_path.parent.mkdir(parents=True, exist_ok=True)

        if src_path.is_dir():
            shutil.copytree(str(src_path), str(dst_path))
        else:
            shutil.copy2(str(src_path), str(dst_path))

        return self._get_file_info(dst_path)

    def search_files(self, pattern: str, path: str = "") -> List[FileInfo]:
        """搜索文件"""
        full_path = self._resolve_path(path)
        results = []

        for item in iter_tree_files(full_path, f"*{pattern}*", include_dirs=True, skip_hidden=True):
            try:
                results.append(self._get_file_info(item))
            except Exception as exc:
                logger.warning("Exception suppressed: %s", exc)

        return results

    def get_file_hash(self, path: str, algorithm: str = "sha256") -> str:
        """计算文件哈希"""
        full_path = self._resolve_path(path)

        if not full_path.exists() or full_path.is_dir():
            raise HTTPException(status_code=400, detail="Invalid file path")

        hash_obj = hashlib.new(algorithm)
        with open(full_path, 'rb') as f:
            for chunk in iter(lambda: f.read(8192), b""):
                hash_obj.update(chunk)

        return hash_obj.hexdigest()

    def compress_files(self, paths: List[str], output_path: str, format: str = "zip") -> FileInfo:
        """压缩文件"""
        output_full_path = self._resolve_path(output_path)
        output_full_path.parent.mkdir(parents=True, exist_ok=True)

        if format == "zip":
            with zipfile.ZipFile(output_full_path, 'w', zipfile.ZIP_DEFLATED) as zf:
                for path in paths:
                    full_path = self._resolve_path(path)
                    if full_path.is_dir():
                        for file_path in full_path.rglob("*"):
                            if file_path.is_file():
                                zf.write(file_path, file_path.relative_to(self.base_dir))
                    else:
                        zf.write(full_path, full_path.relative_to(self.base_dir))
        elif format == "tar.gz":
            with tarfile.open(output_full_path, "w:gz") as tf:
                for path in paths:
                    full_path = self._resolve_path(path)
                    tf.add(full_path, full_path.relative_to(self.base_dir))
        else:
            raise HTTPException(status_code=400, detail=f"Unsupported format: {format}")

        return self._get_file_info(output_full_path)

    def extract_archive(self, archive_path: str, output_path: str = "") -> FileInfo:
        """解压文件"""
        archive_full_path = self._resolve_path(archive_path)
        output_full_path = self._resolve_path(output_path) if output_path else archive_full_path.parent

        if not archive_full_path.exists():
            raise self._not_found("Archive", archive_full_path)

        # 无过滤的 extractall 存在归档成员路径穿越(zip-slip / tar-slip):成员名
        # 形如 "../../etc/cron.d/x" 或含绝对路径/符号链接时会写到 output_dir 之外。
        # 逐成员校验解析后的目标必须落在 output_dir 内,越界即拒绝。
        dest = output_full_path.resolve()

        def _safe_target(member_name: str) -> Path:
            target = (dest / member_name).resolve()
            try:
                target.relative_to(dest)
            except ValueError:
                raise HTTPException(status_code=403, detail=f"Archive member escapes target dir: {member_name}")
            return target

        if zipfile.is_zipfile(archive_full_path):
            with zipfile.ZipFile(archive_full_path, 'r') as zf:
                for name in zf.namelist():
                    _safe_target(name)
                zf.extractall(dest)
        elif tarfile.is_tarfile(archive_full_path):
            with tarfile.open(archive_full_path, "r:*") as tf:
                for member in tf.getmembers():
                    # 拒绝穿越,同时拒绝指向外部的符号/硬链接
                    _safe_target(member.name)
                    if member.issym() or member.islnk():
                        _safe_target(member.linkname)
                tf.extractall(dest)
        else:
            raise HTTPException(status_code=400, detail="Unknown archive format")

        return self._get_file_info(output_full_path)

# 全局文件系统管理器
fs_manager = FilesystemManager()

# ============ API 端点 ============

@app.get("/health")
async def health():
    return {
        "status": "healthy",
        "node_id": "06",
        "name": "Filesystem",
        "base_dir": str(fs_manager.base_dir),
        "timestamp": datetime.now().isoformat()
    }

@app.get("/status")
async def node_status():
    """Node status endpoint."""
    return {
        "node_id": "06",
        "name": "Filesystem",
        "port": 8006,
        "base_path": str(fs_manager.base_dir),
        "timestamp": datetime.now().isoformat()
    }

@app.get("/list")
async def list_directory(path: str = ""):
    """列出目录内容"""
    return fs_manager.list_directory(path)

@app.get("/read/{path:path}")
async def read_file(path: str):
    """读取文件"""
    content = fs_manager.read_file(path)
    mime_type, _ = mimetypes.guess_type(path)

    if mime_type and mime_type.startswith("text/"):
        return {"content": content.decode('utf-8', errors='ignore')}

    return StreamingResponse(io.BytesIO(content), media_type=mime_type or "application/octet-stream")

class WriteFileRequest(BaseModel):
    path: str
    content: str
    append: bool = False
    overwrite: bool = False

@app.post("/write")
async def write_file(request: WriteFileRequest):
    """写入文件"""
    return fs_manager.write_file(request.path, request.content.encode(), request.append, request.overwrite)

@app.post("/upload")
async def upload_file(path: str = "", file: UploadFile = File(...)):
    """上传文件"""
    content = await file.read()
    file_path = os.path.join(path, file.filename) if path else file.filename
    return fs_manager.write_file(file_path, content)

@app.delete("/delete/{path:path}")
async def delete_file(path: str):
    """删除文件或目录"""
    return {"success": fs_manager.delete_file(path)}

@app.post("/mkdir")
async def create_directory(path: str):
    """创建目录"""
    return fs_manager.create_directory(path)

class MoveRequest(BaseModel):
    source: str
    destination: str
    overwrite: bool = False

@app.post("/move")
async def move_file(request: MoveRequest):
    """移动/重命名文件"""
    return fs_manager.move_file(request.source, request.destination, request.overwrite)

@app.post("/copy")
async def copy_file(request: MoveRequest):
    """复制文件"""
    return fs_manager.copy_file(request.source, request.destination, request.overwrite)

@app.get("/search")
async def search_files(pattern: str, path: str = ""):
    """搜索文件"""
    return fs_manager.search_files(pattern, path)

@app.get("/hash/{path:path}")
async def get_file_hash(path: str, algorithm: str = "sha256"):
    """获取文件哈希"""
    return {"hash": fs_manager.get_file_hash(path, algorithm)}

class CompressRequest(BaseModel):
    paths: List[str]
    output_path: str
    format: str = "zip"

@app.post("/compress")
async def compress_files(request: CompressRequest):
    """压缩文件"""
    return fs_manager.compress_files(request.paths, request.output_path, request.format)

@app.post("/extract")
async def extract_archive(archive_path: str, output_path: str = ""):
    """解压文件"""
    return fs_manager.extract_archive(archive_path, output_path)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8006)
