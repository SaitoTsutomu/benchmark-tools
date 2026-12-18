import os
import re
import subprocess  # ruff:ignore[suspicious-subprocess-import]
from dataclasses import dataclass
from logging import getLogger
from pathlib import Path
from time import perf_counter

from pydantic import BaseModel, Field
from pydantic_ai import Agent, Tool
from pydantic_ai.capabilities import Thinking
from pydantic_ai.exceptions import AgentRunError, ModelAPIError
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

from core.models import Group, Item, LlmModel, Result

logger = getLogger(__name__)


class AgentResult(BaseModel):
    """出力"""

    code: str = Field(description="コード")


@dataclass(slots=True)
class BenchmarkRunSummary:
    """ベンチマーク実行結果"""

    created_results: int
    failed_requests: int


class BenchmarkExecutionError(Exception):
    """ベンチマーク実行時の業務エラー"""


def normalize_text(value: str) -> str:
    """ホワイトスペースを正規化"""
    return " ".join(value.strip().split())


def strip_code_fence(text: str) -> str:
    """```pythonで始まり```で終わる場合はフェンスを除去する"""
    return re.sub(r"^\s*```python\n(.*?)\n?```\s*$", r"\1", text, flags=re.DOTALL)


def _resolve_api_key(llm_model: LlmModel) -> str:
    key_name = llm_model.api_key_name.strip()
    if not key_name:
        return "_"

    api_key = os.getenv(key_name, "")
    if not api_key:
        msg = f"環境変数 '{key_name}' が未設定のため、モデル '{llm_model.model}' を実行できません"
        raise BenchmarkExecutionError(msg)
    return api_key


def execute_python(code: str) -> str:
    """Pythonコードを実行する"""
    rc, stdout, stderr = run_code(code)
    return f"returncode={rc}\n--- stdout ---\n{stdout}\n--- stderr ---\n{stderr}"


def run_single_benchmark(item: Item, llm_model: LlmModel) -> tuple[str, float, int]:
    """単一ベンチマークを実行し、応答と実行時間を返す"""
    tools: list[Tool] = []
    instructions = "コードだけ出力すること。コード以外禁止。"
    if llm_model.can_execute_python:
        tools.append(execute_python)
        instructions += (
            "「追加したコードのみを回答」と指定された場合を除いて、"
            "作成したPythonコードをツールexecute_pythonで実行しエラーがないかを確認すること。"
            "execute_pythonでは入力データは用意されている。"
            "returncodeが0以外、またはstderrにTracebackがある場合はエラーである。"
            "エラーの場合は原因を修正し、再度execute_pythonで実行すること。エラーがなくなるまで繰り返すこと。"
            "最終回答のコードは、最後にエラーなく実行できたコードと完全に同一にすること。"
        )
    api_key = _resolve_api_key(llm_model)
    provider = OpenAIProvider(llm_model.base_url, api_key=api_key)
    model = OpenAIChatModel(llm_model.model, provider=provider)
    capabilities = [Thinking(effort=llm_model.effort)] if llm_model.effort else []
    agent = Agent(
        model=model,
        tools=tools,
        instructions=instructions,
        capabilities=capabilities,
    )
    start = perf_counter()
    try:
        result = agent.run_sync(item.problem)
    except (ModelAPIError, AgentRunError) as e:
        logger.warning("%s", e)
        raise BenchmarkExecutionError from e
    exec_time = round(perf_counter() - start, 2)
    logger.info("Executed %s %s", item.name, item.title)
    return strip_code_fence(result.output), exec_time, result.usage.tool_calls


def run_code(code: str) -> tuple[int, str, str]:
    """コード実行"""
    # src/dataをマウントしてdockerから使えるようにする
    result = subprocess.run(  # ruff:ignore[subprocess-without-shell-equals-true]
        [  # ruff:ignore[start-process-with-partial-path]
            "docker",
            "run",
            "-i",
            "--rm",
            "-v",
            f"{Path.cwd()}/data:/app/data:ro",
            "--user",
            "1000:1000",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=64m",  # ruff:ignore[hardcoded-temp-file]
            "--network",
            "none",
            "--memory=256m",
            "--cpus=1",
            "--pids-limit=64",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--security-opt=apparmor=docker-default",
            "sandbox",
            "python",
            "-",
        ],
        input=code,
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )
    logger.info("run_code \n--------\n%s\n--------\n", code[:500])
    return result.returncode, result.stdout, result.stderr


def check_judge(answer_code: str, re_output: str, answer: str, result: str) -> bool:
    """判定"""
    if not answer_code and not re_output:
        return answer in normalize_text(result)

    code = result.strip()
    returncode, actual, stderr = run_code(code)
    if returncode or stderr:
        logger.warning("実行エラー %s %s", returncode, stderr)
        return False

    if re_output:
        return all(re.search(s, actual) for s in re_output.splitlines())

    _, expected, _ = run_code(answer_code)
    return actual == expected


def run_group_benchmark(groups: list[Group]) -> BenchmarkRunSummary:
    """テストグループでベンチマークを実行"""
    created_results = 0
    failed_requests = 0

    for group in groups:
        llm_models = LlmModel.objects.filter(group_llm_models__group=group)
        items = Item.objects.filter(group_items__group=group)
        if not items or not llm_models:
            continue

        for item in items:
            answer = normalize_text(item.answer)
            for llm_model in llm_models:
                result = ""
                exec_time = None
                tool_calls = None
                judge = None
                try:
                    result, exec_time, tool_calls = run_single_benchmark(item=item, llm_model=llm_model)
                    judge = check_judge(item.answer_code, item.re_output, answer, result)
                except subprocess.TimeoutExpired as e:
                    logger.warning("%s", e)
                    failed_requests += 1
                except Exception:
                    logger.exception("Error")
                    failed_requests += 1
                Result.objects.create(
                    group=group,
                    item=item,
                    llm_model=llm_model,
                    result=result,
                    exec_time=exec_time,
                    tool_calls=tool_calls,
                    judge=judge,
                )
                created_results += 1

    return BenchmarkRunSummary(created_results=created_results, failed_requests=failed_requests)


def run_group_empty_result(groups: list[Group]) -> list[Result]:
    """テストグループの結果を最低1件にする"""
    results: list[Result] = []
    for group in groups:
        for gr_llm_model in group.group_llm_models.all():
            for gr_item in group.group_items.all():
                if not group.results.filter(llm_model=gr_llm_model.llm_model, item_id=gr_item.item).exists():
                    result = Result(
                        group=group,
                        llm_model=gr_llm_model.llm_model,
                        item=gr_item.item,
                        result="",
                    )
                    results.append(result)
    Result.objects.bulk_create(results)
    return results
