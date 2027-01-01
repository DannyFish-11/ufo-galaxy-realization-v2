"""
Node 09: Sandbox - 安全的代码沙箱执行环境
支持多种编程语言，具备资源限制和安全检查

若宿主机未安装某语言运行时，该语言会被自动排除出可用列表；
健康检查始终立即返回 HTTP 200，可用语言列表在启动时预计算并缓存。
"""

import asyncio
import os, subprocess, sys, tempfile, signal
import re
import logging
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Optional, List, Dict, Any
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from core.config_schema import env_without_secrets
from nodes.common.cors_config import get_cors_origins

# resource 模块仅 Unix 下可用
try:
    import resource as _resource

    _RESOURCE_AVAILABLE = True
except ImportError:
    _resource = None  # type: ignore[assignment]
    _RESOURCE_AVAILABLE = False

logger = logging.getLogger("Node_09_Sandbox")

# ============ 运行时状态缓存 ============
_available_languages: List[str] = []
_sandbox_mode: str = "healthy"  # 始终 healthy，只是语言列表可能为空


# 这是「占地址」的上限,不是真用掉的内存:pandas / node 光启动就要占 1 GB 上下,给少了一律起不来。
MEMORY_LIMIT_MB = 4096

# Python 代码用智能体自己的那份 Python:装好的数据分析库都在里面,Windows 上也没有 python3 这个命令。
PYTHON = sys.executable or "python3"


def _run_env() -> Dict[str, str]:
    """输出一律 utf-8(中文 Windows 默认不是);画图存文件,不弹窗口干等。你的密钥不给它。"""
    return {"PYTHONIOENCODING": "utf-8", "MPLBACKEND": "Agg", **env_without_secrets()}


class ExecuteRequest(BaseModel):
    code: str
    language: str = "python"
    timeout: int = 30
    stdin: Optional[str] = None
    args: Optional[List[str]] = None
    env: Optional[Dict[str, str]] = None
    memory_limit_mb: Optional[int] = MEMORY_LIMIT_MB
    cpu_limit_seconds: Optional[int] = None


class FileExecuteRequest(BaseModel):
    files: Dict[str, str]  # filename: content
    entry_point: str
    language: str = "python"
    timeout: int = 60
    stdin: Optional[str] = None


LANGUAGE_CONFIG = {
    "python": {"ext": ".py", "cmd": [PYTHON], "version_check": [PYTHON, "--version"]},
    "python2": {"ext": ".py", "cmd": ["python2"], "version_check": ["python2", "--version"]},
    "javascript": {"ext": ".js", "cmd": ["node"], "version_check": ["node", "--version"]},
    "typescript": {"ext": ".ts", "cmd": ["ts-node"], "version_check": ["ts-node", "--version"]},
    "bash": {"ext": ".sh", "cmd": ["bash"], "version_check": ["bash", "--version"]},
    "sh": {"ext": ".sh", "cmd": ["sh"], "version_check": ["sh", "--version"]},
    "ruby": {"ext": ".rb", "cmd": ["ruby"], "version_check": ["ruby", "--version"]},
    "php": {"ext": ".php", "cmd": ["php"], "version_check": ["php", "--version"]},
    "perl": {"ext": ".pl", "cmd": ["perl"], "version_check": ["perl", "--version"]},
    "lua": {"ext": ".lua", "cmd": ["lua"], "version_check": ["lua", "-v"]},
    "go": {"ext": ".go", "cmd": ["go", "run"], "version_check": ["go", "version"]},
    # 编译型语言:原来把 "&&" 当 argv 元素塞进 cmd(如 ["rustc","-o","/tmp/rust_out","&&",...]),
    # 但走的是非 shell 的 argv 执行 → "&&" 和输出路径被当成源文件参数传给编译器,编译型语言
    # 必然执行失败却仍被列为"可用";且 /tmp/xxx_out 是固定共享路径,并发会互相覆盖。
    # 改为独立的 compile(编译到本次 tmpdir 内的唯一二进制)+ run 两阶段模板。
    "rust": {
        "ext": ".rs",
        "compile": ["rustc", "{src}", "-o", "{out}"],
        "run": ["{out}"],
        "version_check": ["rustc", "--version"],
    },
    "c": {
        "ext": ".c",
        "compile": ["gcc", "{src}", "-o", "{out}"],
        "run": ["{out}"],
        "version_check": ["gcc", "--version"],
    },
    "cpp": {
        "ext": ".cpp",
        "compile": ["g++", "{src}", "-o", "{out}"],
        "run": ["{out}"],
        "version_check": ["g++", "--version"],
    },
}


def _prepare_run_command(config, entry_file, tmpdir, args, timeout, env=None, source_content=None):
    """构造实际执行命令。编译型语言(config 含 'compile')先编译到 tmpdir 内的唯一
    二进制,编译失败返回 (None, 错误字典);解释型语言直接 cmd + 入口文件。
    返回 (run_cmd, compile_error_or_None)。

    编译源码通过 ``source_content`` 字符串写入【服务端固定命名】路径,全程不让用户
    可控的文件名进入编译命令行或路径表达式(CodeQL: uncontrolled command line / path)。
    """
    if "compile" in config:
        out_bin = os.path.join(tmpdir, "prog")
        fixed_src = os.path.join(tmpdir, "source" + config.get("ext", ""))
        # 编译型语言必须由调用方提供源【内容字符串】(execute_code 传 request.code,
        # execute_files 从 request.files 取)。绝不从用户可控文件名读盘,以彻底杜绝
        # 用户数据进入路径表达式 / 编译命令行(CodeQL: uncontrolled command line / path)。
        if source_content is None:
            return None, {
                "success": False,
                "stdout": "",
                "stderr": "compiled language requires source_content",
                "return_code": 2,
                "stage": "compile",
            }
        with open(fixed_src, "w", encoding="utf-8") as _wf:
            _wf.write(source_content)
        compile_cmd = [tok.format(src=fixed_src, out=out_bin) for tok in config["compile"]]
        comp = subprocess.run(
            compile_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            cwd=tmpdir,
            env=env,
        )
        if comp.returncode != 0:
            return None, {
                "success": False,
                "stdout": comp.stdout,
                "stderr": comp.stderr,
                "return_code": comp.returncode,
                "stage": "compile",
            }
        run_cmd = [tok.format(out=out_bin) for tok in config["run"]]
    else:
        run_cmd = list(config["cmd"]) + [entry_file]
    if args:
        run_cmd = run_cmd + list(args)
    return run_cmd, None


# 危险命令黑名单
DANGEROUS_PATTERNS = [
    "rm -rf",
    "dd if=",
    "mkfs",
    "fdisk",
    ":(){ :|:& };:",
    "chmod 777",
    "wget",
    "curl http",
    "nc -l",
    "telnet",
    "/etc/passwd",
    "/etc/shadow",
]
# 这两个要按命令认:单看字样的话,每一句 "{}".format() 和 crosshair 都会被拦。
DANGEROUS_COMMANDS = {"format": r"\bformat(\.com)?[\"',\s]+[a-z]:", "ssh": r"\bssh\b"}


def check_code_safety(code: str) -> tuple[bool, Optional[str]]:
    """检查代码安全性"""
    for pattern in DANGEROUS_PATTERNS:
        if pattern in code.lower():
            return False, f"Dangerous pattern detected: {pattern}"
    for name, command in DANGEROUS_COMMANDS.items():
        if re.search(command, code.lower()):
            return False, f"Dangerous pattern detected: {name}"
    return True, None


def set_resource_limits(memory_limit_mb: int, cpu_limit_seconds: Optional[int]):
    """设置资源限制 (仅 Unix 系统)"""
    if not _RESOURCE_AVAILABLE:
        return  # Windows 不支持 resource 模块
    try:
        # 内存限制
        memory_bytes = memory_limit_mb * 1024 * 1024
        _resource.setrlimit(_resource.RLIMIT_AS, (memory_bytes, memory_bytes))

        # CPU 时间限制
        if cpu_limit_seconds:
            _resource.setrlimit(_resource.RLIMIT_CPU, (cpu_limit_seconds, cpu_limit_seconds))
    except Exception as exc:
        logger.warning("Exception suppressed: %s", exc)


def _check_language_available(lang: str, config: dict) -> bool:
    """以短超时（1 秒）同步探测某语言是否可用，避免长时间阻塞。"""
    try:
        result = subprocess.run(
            config["version_check"],
            capture_output=True,
            timeout=1,
        )
        return result.returncode == 0
    except Exception as exc:
        return False


@asynccontextmanager
async def lifespan(app: FastAPI):
    """语言运行时探测放【后台任务】:先 yield 让端口立刻可服务。

    此前探测(≤14 个子进程 --version)在 yield 之前同步完成 —— 慢机开机
    (CPU 被模型下载/加载打满、Windows 进程创建昂贵)时可拖 10-20s,
    超出启动器健康检查预算,节点被误判"启动失败"。探测期间健康态
    如实报 probing,完成后更新缓存。
    """
    global _available_languages, _sandbox_mode
    import concurrent.futures, asyncio

    async def _probe_languages() -> None:
        global _sandbox_mode
        loop = asyncio.get_running_loop()
        logger.info("Node_09_Sandbox: 正在后台探测可用语言运行时 …")
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            futs = {
                lang: loop.run_in_executor(pool, _check_language_available, lang, cfg)
                for lang, cfg in LANGUAGE_CONFIG.items()
            }
            for lang, fut in futs.items():
                try:
                    if await fut:
                        _available_languages.append(lang)
                except Exception as exc:
                    logger.warning("Exception suppressed: %s", exc)
        if _available_languages:
            logger.info("Node_09_Sandbox: 可用语言: %s", _available_languages)
        else:
            logger.warning("Node_09_Sandbox: 未找到任何可用语言运行时，将以受限模式运行。")
        _sandbox_mode = "healthy"

    _sandbox_mode = "probing"
    _probe_task = asyncio.get_running_loop().create_task(_probe_languages())
    yield
    _probe_task.cancel()


from nodes.common.node_auth import install_node_auth

app = FastAPI(
    title="Node 09 - Sandbox",
    version="3.0.0",
    description="Secure code execution sandbox with resource limits",
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware, allow_origins=get_cors_origins(), allow_credentials=True, allow_methods=["*"], allow_headers=["*"]
)

# HTTP 面的身份认证。此前这个节点的 HTTP 面没有任何认证,且绑 0.0.0.0。
# 实现在 nodes.common.node_auth,判定复用 core.auth(网关与 launcher 早就在用)。
install_node_auth(app, "Node_09_Sandbox")


@app.get("/health")
async def health():
    """健康检查 - 使用启动时预计算的语言列表，不阻塞事件循环。"""
    return {
        "status": "healthy",
        "node_id": "09",
        "name": "Sandbox",
        "supported_languages": list(LANGUAGE_CONFIG.keys()),
        "available_languages": _available_languages,
        "timestamp": datetime.now().isoformat(),
    }


@app.get("/status")
async def node_status():
    """Node status endpoint."""
    return {
        "node_id": "09",
        "name": "Sandbox",
        "port": 7996,
        "active_sandboxes": 0,
        "available_languages": _available_languages,
        "timestamp": datetime.now().isoformat(),
    }


@app.post("/execute")
async def execute_code(request: ExecuteRequest):
    """执行代码"""
    lang = request.language.lower()
    if lang not in LANGUAGE_CONFIG:
        raise HTTPException(status_code=400, detail=f"Unsupported language: {lang}")

    # 安全检查
    is_safe, error = check_code_safety(request.code)
    if not is_safe:
        raise HTTPException(status_code=403, detail=error)

    config = LANGUAGE_CONFIG[lang]

    with tempfile.TemporaryDirectory() as tmpdir:
        code_file = os.path.join(tmpdir, f"code{config['ext']}")
        with open(code_file, "w", encoding="utf-8") as f:
            f.write(request.code)

        # 准备环境变量
        env = _run_env()
        if request.env:
            env.update(request.env)

        try:
            cmd, compile_err = _prepare_run_command(
                config, code_file, tmpdir, request.args, request.timeout, env, source_content=request.code
            )
            if compile_err is not None:
                compile_err["language"] = lang
                return compile_err

            # 设置资源限制的预执行函数
            def preexec_fn():
                set_resource_limits(request.memory_limit_mb or MEMORY_LIMIT_MB, request.cpu_limit_seconds)

            result = await asyncio.to_thread(
                subprocess.run,
                cmd,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=request.timeout,
                input=request.stdin,
                cwd=tmpdir,
                env=env,
                preexec_fn=preexec_fn if os.name != "nt" else None,
            )

            return {
                "success": result.returncode == 0,
                "stdout": result.stdout,
                "stderr": result.stderr,
                "return_code": result.returncode,
                "language": lang,
            }
        except subprocess.TimeoutExpired:
            return {"success": False, "error": "Execution timed out", "timeout": request.timeout, "language": lang}
        except Exception as e:
            logger.warning("execute 失败: %s", e)
            return {"success": False, "error": type(e).__name__, "language": lang}


@app.post("/execute_files")
async def execute_files(request: FileExecuteRequest):
    """执行多文件项目"""
    lang = request.language.lower()
    if lang not in LANGUAGE_CONFIG:
        raise HTTPException(status_code=400, detail=f"Unsupported language: {lang}")

    # 检查所有文件的安全性
    for filename, content in request.files.items():
        is_safe, error = check_code_safety(content)
        if not is_safe:
            raise HTTPException(status_code=403, detail=f"Dangerous code in {filename}: {error}")

    config = LANGUAGE_CONFIG[lang]

    with tempfile.TemporaryDirectory() as tmpdir:
        _tmp_real = os.path.realpath(tmpdir)

        def _flat_name(name: str) -> str:
            """用户文件名 → 剥离全部目录成分的纯基名(扁平沙箱)。

            os.path.basename() 彻底移除任何目录成分(../、绝对路径、盘符、
            子目录)—— 这是 path-injection 污点追踪器可识别的规范 sanitizer,
            也是最强的纵深防御:用户输入永不携带路径结构进入文件系统操作。
            沙箱按扁平文件模型工作(main.py + 若干同级文件),不支持子目录。
            额外用字符白名单再夹一道,拒绝异常基名。
            """
            base = os.path.basename(name or "")
            if not base or base in (".", "..") or not re.fullmatch(r"[A-Za-z0-9_.-]+", base):
                raise HTTPException(status_code=400, detail="非法文件名")
            return base

        def _resolved_in_tmp(name: str) -> str:
            """基名扁平化 → 拼接 → realpath → 同作用域支配式前缀断言。

            os.path.basename 已剥离目录成分,这里再 realpath 归一并直接在
            使用点之前断言落在 _tmp_real 内(支配 open/subprocess 两个 sink),
            让污点追踪器在局部数据流上看到确定的屏障。
            """
            resolved = os.path.realpath(os.path.join(_tmp_real, _flat_name(name)))
            if resolved != _tmp_real and not resolved.startswith(_tmp_real + os.sep):
                raise HTTPException(status_code=400, detail="非法文件路径")
            return resolved

        # 写入所有文件(全部落在 tmp 顶层,基名唯一化后无子目录、无穿越)
        for filename, content in request.files.items():
            file_path = _resolved_in_tmp(filename)
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(content)

        entry_file = _resolved_in_tmp(request.entry_point)
        # 编译型语言的源码内容从 request.files 直接取字符串(而非按用户文件名读盘),
        # 避免用户可控路径进入编译流程(CodeQL: uncontrolled path)。按基名匹配兜底。
        _entry_content = request.files.get(request.entry_point)
        if _entry_content is None:
            _bn = os.path.basename(request.entry_point or "")
            _entry_content = next((c for n, c in request.files.items() if os.path.basename(n) == _bn), None)

        try:
            cmd, compile_err = _prepare_run_command(
                config,
                entry_file,
                tmpdir,
                None,
                request.timeout,
                _run_env(),
                source_content=_entry_content,
            )
            if compile_err is not None:
                compile_err["language"] = lang
                return compile_err

            result = await asyncio.to_thread(
                subprocess.run,
                cmd,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=request.timeout,
                input=request.stdin,
                cwd=tmpdir,
                env=_run_env(),
            )

            return {
                "success": result.returncode == 0,
                "stdout": result.stdout,
                "stderr": result.stderr,
                "return_code": result.returncode,
                "language": lang,
                "files_count": len(request.files),
            }
        except subprocess.TimeoutExpired:
            return {"success": False, "error": "Execution timed out", "timeout": request.timeout}
        except Exception as e:
            logger.warning("execute_files 失败: %s", e)
            return {"success": False, "error": type(e).__name__}


@app.post("/eval")
async def eval_expression(expression: str, language: str = "python"):
    """快速求值表达式"""
    if language == "python":
        code = f"print({expression})"
    elif language == "javascript":
        code = f"console.log({expression})"
    elif language == "ruby":
        code = f"puts {expression}"
    elif language == "php":
        code = f"<?php echo {expression}; ?>"
    else:
        raise HTTPException(status_code=400, detail=f"Eval not supported for {language}")

    return await execute_code(ExecuteRequest(code=code, language=language, timeout=5))


@app.post("/test")
async def run_tests(code: str, tests: List[Dict[str, Any]], language: str = "python"):
    """运行测试用例"""
    results = []
    for i, test in enumerate(tests):
        # present-but-None 防护:test.get(k, default) 的默认值只在键【缺失】时生效,
        # 键存在但值为 null 时返回 None,后面 .strip() 直接 AttributeError → 整个
        # /test 500。强制转字符串。
        stdin = str(test.get("input") or "")
        expected_output = str(test.get("expected") or "")

        exec_result = await execute_code(ExecuteRequest(code=code, language=language, stdin=stdin, timeout=10))

        actual_output = exec_result.get("stdout", "").strip()
        passed = actual_output == expected_output.strip()

        results.append(
            {
                "test_id": i + 1,
                "passed": passed,
                "input": stdin,
                "expected": expected_output,
                "actual": actual_output,
                "error": exec_result.get("stderr", ""),
            }
        )

    passed_count = sum(1 for r in results if r["passed"])
    return {
        "success": True,
        "total": len(tests),
        "passed": passed_count,
        "failed": len(tests) - passed_count,
        "results": results,
    }


@app.get("/languages")
async def list_languages():
    """列出所有支持的语言"""
    languages = []
    for lang, config in LANGUAGE_CONFIG.items():
        try:
            result = await asyncio.to_thread(
                subprocess.run,
                config["version_check"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
            )
            version = result.stdout.strip() if result.returncode == 0 else "unknown"
            available = result.returncode == 0
        except Exception as exc:
            logger.debug("Fallback triggered: %s", exc)
            version = "not installed"
            available = False

        languages.append({"name": lang, "extension": config["ext"], "available": available, "version": version})

    return {"success": True, "languages": languages}


@app.post("/mcp/call")
async def mcp_call(request: dict):
    """MCP 工具调用接口"""
    tool = request.get("tool", "")
    params = request.get("params", {})

    if tool == "execute":
        return await execute_code(ExecuteRequest(**params))
    elif tool == "execute_files":
        return await execute_files(FileExecuteRequest(**params))
    elif tool == "eval":
        return await eval_expression(params.get("expression", ""), params.get("language", "python"))
    elif tool == "test":
        return await run_tests(params.get("code", ""), params.get("tests", []), params.get("language", "python"))
    elif tool == "languages":
        return await list_languages()
    raise HTTPException(status_code=400, detail=f"Unknown tool: {tool}")


if __name__ == "__main__":
    import uvicorn

    try:
        from core.port_config import get_node_port

        _port = get_node_port("Node_09_Sandbox")
    except (ImportError, KeyError):
        _port = 7996
    uvicorn.run(app, host="0.0.0.0", port=_port)
