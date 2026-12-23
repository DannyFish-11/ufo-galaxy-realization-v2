"""把编码任务交给配好的主模型,从回答里取出每个文件的新内容。"""

import logging
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from nodes.common.main_model import ask

logger = logging.getLogger(__name__)

#: 代码块第一行写的是文件路径:``# src/a.py``、``// web/app.ts``
_PATH_COMMENT = re.compile(r"^(?:#|//|--|<!--|/\*)\s*([\w./\\-]+\.\w+)\s*(?:-->|\*/)?\s*$")


@dataclass
class CodeGenerationRequest:
    """代码生成请求"""
    task_type: str  # bug_fix, feature, optimize, refactor, test, document
    description: str
    target_files: List[str] = field(default_factory=list)
    context_code: Dict[str, str] = field(default_factory=dict)  # 文件路径 -> 代码内容
    language: str = "python"
    constraints: List[str] = field(default_factory=list)


@dataclass
class CodeGenerationResult:
    """代码生成结果"""
    success: bool
    code_changes: Dict[str, str] = field(default_factory=dict)  # 文件路径 -> 新代码
    explanation: str = ""
    suggestions: List[str] = field(default_factory=list)
    error: str = ""


class LLMCodeGenerator:
    """把编码任务写成提示词,问你配的主模型,再从回答里取出每个文件的新内容。"""

    async def generate_code(self, request: CodeGenerationRequest) -> CodeGenerationResult:
        """生成代码"""
        try:
            answer = await ask(
                self._build_user_prompt(request), system=self._build_system_prompt(request), temperature=0.2
            )
        except Exception as e:  # noqa: BLE001 — 失败和原因一起交回去
            logger.error("Code generation failed: %s", e)
            return CodeGenerationResult(success=False, error=str(getattr(e, "detail", "") or e))
        return self._parse_response(answer, request)

    def _build_system_prompt(self, request: CodeGenerationRequest) -> str:
        """构建系统提示"""
        return f"""You are an expert {request.language} programmer. Your task is to generate high-quality, production-ready code.

Guidelines:
1. Write clean, readable, and well-documented code
2. Follow best practices and design patterns
3. Include proper error handling
4. Write efficient and optimized code
5. Add type hints where applicable
6. Include docstrings for functions and classes

Output format:
- Return code in markdown code blocks with the file path as a comment at the top
- Separate multiple files with ---
- Include a brief explanation after the code"""
    
    def _build_user_prompt(self, request: CodeGenerationRequest) -> str:
        """构建用户提示"""
        prompt_parts = [
            f"Task Type: {request.task_type}",
            f"Description: {request.description}",
            f"Language: {request.language}"
        ]
        
        if request.target_files:
            prompt_parts.append(f"Target Files: {', '.join(request.target_files)}")
        
        if request.constraints:
            prompt_parts.append(f"Constraints: {', '.join(request.constraints)}")
        
        if request.context_code:
            prompt_parts.append("\nExisting Code Context:")
            for file_path, code in request.context_code.items():
                prompt_parts.append(f"\n--- {file_path} ---\n```{request.language}\n{code}\n```")
        
        return "\n".join(prompt_parts)
    
    def _parse_response(self, response: str, request: CodeGenerationRequest) -> CodeGenerationResult:
        """解析响应"""
        code_changes = {}
        explanation = ""
        
        # 提取代码块
        code_blocks = re.findall(r'```(?:\w+)?\n(.*?)```', response, re.DOTALL)
        
        # 尝试从代码块中提取文件路径
        for i, block in enumerate(code_blocks):
            lines = block.strip().split('\n')
            if lines and _PATH_COMMENT.match(lines[0]):
                # 第一行是文件路径注释(普通注释不算)
                file_path = _PATH_COMMENT.match(lines[0]).group(1)
                code = '\n'.join(lines[1:])
            elif request.target_files and i < len(request.target_files):
                file_path = request.target_files[i]
                code = block.strip()
            else:
                file_path = f"generated_{i}.py"
                code = block.strip()
            
            code_changes[file_path] = code
        
        if not code_changes:
            return CodeGenerationResult(success=False, explanation=response, error=f"模型没给出代码,它说:{response[:300]}")

        # 提取解释（代码块之外的文本）
        explanation_parts = re.split(r'```.*?```', response, flags=re.DOTALL)
        explanation = ' '.join(part.strip() for part in explanation_parts if part.strip())
        
        return CodeGenerationResult(
            success=True,
            code_changes=code_changes,
            explanation=explanation
        )

    async def generate_bug_fix(
        self,
        description: str,
        file_path: str,
        code: str,
        error_message: str = ""
    ) -> CodeGenerationResult:
        """生成 bug 修复代码"""
        request = CodeGenerationRequest(
            task_type="bug_fix",
            description=f"{description}\nError: {error_message}" if error_message else description,
            target_files=[file_path],
            context_code={file_path: code}
        )
        return await self.generate_code(request)
    
    async def generate_feature(
        self,
        description: str,
        target_files: List[str],
        context_code: Optional[Dict[str, str]] = None
    ) -> CodeGenerationResult:
        """生成新功能代码"""
        request = CodeGenerationRequest(
            task_type="feature",
            description=description,
            target_files=target_files,
            context_code=context_code or {}
        )
        return await self.generate_code(request)
    
    async def generate_tests(
        self,
        file_path: str,
        code: str
    ) -> CodeGenerationResult:
        """生成测试代码"""
        request = CodeGenerationRequest(
            task_type="test",
            description=f"Generate comprehensive unit tests for the code in {file_path}",
            target_files=[file_path.replace('.py', '_test.py')],
            context_code={file_path: code}
        )
        return await self.generate_code(request)
    
    async def optimize_code(
        self,
        file_path: str,
        code: str,
        optimization_goals: List[str] = None
    ) -> CodeGenerationResult:
        """优化代码"""
        goals = optimization_goals or ["performance", "readability", "maintainability"]
        request = CodeGenerationRequest(
            task_type="optimize",
            description=f"Optimize the code for: {', '.join(goals)}",
            target_files=[file_path],
            context_code={file_path: code},
            constraints=goals
        )
        return await self.generate_code(request)
    
    async def refactor_code(
        self,
        file_path: str,
        code: str,
        refactoring_type: str = "general"
    ) -> CodeGenerationResult:
        """重构代码"""
        request = CodeGenerationRequest(
            task_type="refactor",
            description=f"Refactor the code ({refactoring_type})",
            target_files=[file_path],
            context_code={file_path: code}
        )
        return await self.generate_code(request)
    
    async def generate_documentation(
        self,
        file_path: str,
        code: str
    ) -> CodeGenerationResult:
        """生成文档"""
        request = CodeGenerationRequest(
            task_type="document",
            description="Generate comprehensive documentation including docstrings, README, and usage examples",
            target_files=[file_path, file_path.replace('.py', '_README.md')],
            context_code={file_path: code}
        )
        return await self.generate_code(request)
    
    async def explain_code(self, code: str) -> str:
        """解释代码"""
        prompt = f"""Please explain the following code in detail:

```python
{code}
```

Include:
1. Overall purpose and functionality
2. Key components and their roles
3. Important algorithms or patterns used
4. Potential issues or improvements"""
        
        return await ask(prompt)
