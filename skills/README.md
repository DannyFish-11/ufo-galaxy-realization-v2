# Galaxy 技能系统

## 加一样本事：放一份文件就行

不改代码、不重启，存盘后下一句话就能用。数据目录是 `$GALAXY_DATA_DIR`（没设就是仓库里的 `data/`）。

**技能（会做一件事的方法）** —— `<数据目录>/skills/<名字>/SKILL.md`，格式与 Claude / OpenClaw 的 SKILL.md 相同：

```markdown
---
name: weekly-report
description: 写周报。对方说「写周报」「这周做了什么」时用
---
1. 用 memory__recall 查这周聊过、做过的事
2. 按「完成 / 进行中 / 下周」三段写，每条一行
```

平时只有 `description` 那一句在模型眼前；它要用时才拿到全文，再用自己手里的工具照着做。文件夹里可以放别的文件，
正文里写清怎么用即可。正文里的命令是**示例**，不会被自动执行；真要跑命令走 shell 节点，照常要你点头。

**工具（接一个外部程序）** —— `<数据目录>/mcp.json`，格式与 Claude Desktop / Cursor 的配置相同，网上现成的
MCP 服务器说明可以直接抄进来：

```json
{ "mcpServers": { "notes": { "command": "npx", "args": ["-y", "某个-mcp-服务器"], "env": {} } } }
```

改了会重起，删了会停掉，加 `"disabled": true` 先关着。远程的写 `"url"`（要带的钥匙写进 `"headers"`；没写钥匙又要登录的，第一次会打开浏览器让你登录）。

> 技能和 MCP 服务器都是别人写的程序和指令，装之前先看一眼内容。

下面是第三种：带 Python 处理函数的技能，适合必须写代码才做得到的事。

## 创建带处理函数的技能

### 1. 创建技能目录

```
my-skill/
├── skill.json      # 技能定义 (必需)
└── handler.py      # 处理函数 (必需)
```

### 2. 编写 skill.json

```json
{
    "id": "my-skill",
    "name": "我的技能",
    "description": "技能描述",
    "version": "1.0.0",
    "author": "作者",
    "tags": ["tag1", "tag2"],
    "parameters": [
        {
            "name": "param1",
            "type": "string",
            "description": "参数描述",
            "required": true
        }
    ],
    "handler_file": "handler.py",
    "handler_function": "execute"
}
```

### 3. 编写 handler.py

```python
async def execute(param1: str) -> dict:
    """
    技能处理函数
    
    Args:
        param1: 参数
    
    Returns:
        结果
    """
    return {
        "result": f"处理完成: {param1}"
    }
```

## 加载技能

> ⚠️ **端点前缀是 `/api/v1/protocols/`，不是 `/api/v1/skill/`。**
> 本节原先写的 `/api/v1/skill/*` 从未存在过 —— 声明它们的 `core/api_loader.py`
> 是一份未挂载的重复实现（定义了 `APIRouter()`，但全仓没有任何 `include_router()`
> 引用它），照着敲只会 404。该模块已删除；真正提供这些端点的是
> `core/routes/protocols.py`（由 `core/api_routes.py` 挂载），两者底层调用的都是
> 同一个 `core.skill_loader`。

### 通过 API 加载

```bash
# 加载技能
curl -X POST http://localhost:8080/api/v1/protocols/skills/load \
  -H "Content-Type: application/json" \
  -d '{"path": "/path/to/my-skill"}'
```

### 列出已加载的技能

```bash
curl http://localhost:8080/api/v1/protocols/skills

# 只读概览（含统计）
curl http://localhost:8080/api/v1/system/skills
```

### 执行技能

```bash
curl -X POST http://localhost:8080/api/v1/protocols/skills/my-skill/execute \
  -H "Content-Type: application/json" \
  -d '{"params": {"param1": "value1"}}'
```

### 重载 / 卸载技能

```bash
curl -X POST   http://localhost:8080/api/v1/protocols/skills/my-skill/reload
curl -X DELETE http://localhost:8080/api/v1/protocols/skills/my-skill
```

> 以上路径与参数请以 `core/routes/protocols.py` 为准 —— 仓库有一条守卫测试
> （`tests/test_no_orphan_api_router_in_core.py`）保证 `core/` 下不再出现
> "定义了路由却没挂载"的第二份实现。

## 示例

查看 `skills/examples/hello_skill/` 目录中的示例技能。
