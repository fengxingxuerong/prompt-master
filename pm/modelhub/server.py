"""OpenAI 兼容网关 v1.1.0：ModelHub 模型池对外接口。

新增（相对 v1.0.0，对标竞品优点 OPT-1~6）：
- POST /v1/chat/completions 支持 stream=true（上游 SSE 透传，切换语义：首块前失败自动换模型）
- POST /v1/keys 签发虚拟密钥（vk-…，落盘持久）；GET /v1/keys；PATCH /v1/keys/{key} 启停；DELETE /v1/keys/{key}
- GET /v1/usage 按 agent/model/key/day 聚合用量
- GET /v1/metrics 指标端点（探针友好）
- GET /console 轻量管理控制台（池状态/台账/密钥/对话测试）
- 智能体注册持久化（data/agents.json，重启不丢）

保留 v1.0.0 全部端点与语义。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import queue
import secrets
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

load_dotenv()

from fastapi import FastAPI, Header, HTTPException, Request, Response  # noqa: E402
from fastapi.responses import HTMLResponse, StreamingResponse  # noqa: E402
from pydantic import BaseModel, ConfigDict  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pm.modelhub.agents import get_registry  # noqa: E402
from pm.modelhub.ledger import ledger_stats, query_ledger  # noqa: E402
from pm.modelhub.pool import (  # noqa: E402
    ConfigError,
    GatewayError,
    ModelEntry,
    ModelHub,
    ModelPoolExhaustedError,
)
from pm.modelhub.streaming import stream_upstream  # noqa: E402
from pm.modelhub.usage_store import load_daily, record_call  # noqa: E402
from pm.modelhub.vkeys import get_agent_store, get_vkey_store  # noqa: E402

# ModelHub 网关是**独立的一条发布线**，与产品包版本（pm.__version__）不同源：
# 它跟着 releases/ 的网关验收走（v1.1.x）。以前 1.1.0 这个数在本文件里抄了三遍
# （app / /api/health / 控制台），改一处漏两处的概率比版本号本身对不对更高。
GATEWAY_VERSION = "1.1.0"

app = FastAPI(title="ModelHub Gateway", version=GATEWAY_VERSION)

_hub: ModelHub | None = None


def _hub_instance() -> ModelHub:
    global _hub
    if _hub is None:
        _hub = ModelHub()
    return _hub


def _admin_auth(x_api_key: str | None) -> None:
    """管理操作鉴权：未设 PMH_GATEWAY_TOKEN = 本地开放模式。"""
    expected = (os.getenv("PMH_GATEWAY_TOKEN") or "").strip()
    if not expected:
        return
    # 常量时间比较，同 pm/server.py 的 require_token
    if not x_api_key or not secrets.compare_digest(x_api_key.strip(), expected):
        raise HTTPException(
            status_code=401, detail="缺少或错误的 X-API-Key / Authorization（管理操作）"
        )


def _chat_auth(
    authorization: str | None, x_api_key: str | None
) -> tuple[dict[str, Any] | None, str | None]:
    """对话鉴权：vk- 虚拟密钥（返回归属 agent）或管理员口令直通（返回 None）。

    返回 (vk_record, admin_pass)。vk- 无效/停用 → 401。
    """
    expected = (os.getenv("PMH_GATEWAY_TOKEN") or "").strip()
    key = None
    if x_api_key:
        key = x_api_key.strip()
    elif authorization and authorization.lower().startswith("bearer "):
        key = authorization[7:].strip()
    if key and key.startswith("vk-"):
        rec = get_vkey_store().verify(key)
        if rec is None:
            raise HTTPException(status_code=401, detail="虚拟密钥无效或已停用")
        return rec, None
    # 管理员口令直通
    if not expected:
        return None, "open"
    if key and secrets.compare_digest(key, expected):
        return None, "admin"
    raise HTTPException(status_code=401, detail="缺少或错误的鉴权（vk- 密钥或管理员口令）")


def _key_from_header(authorization: str | None, x_api_key: str | None) -> str | None:
    if x_api_key:
        return x_api_key
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return None


class ChatMessage(BaseModel):
    role: str
    content: Any = ""


class ChatRequest(BaseModel):
    model: str | None = None
    messages: list[ChatMessage]
    agent: str | None = None
    role: str | None = None
    stream: bool = False
    temperature: float | None = None
    # 原来写的是 Field(alias="max_tokens") —— 别名与字段同名，pydantic 每次导入都报
    # "no effect" 警告（噪音会盖住真警告），删掉。extra=allow 是必须的：
    # OpenAI 客户端还会带 user/n/seed 等字段，网关要能原样转发而不是 422。
    max_tokens: int | None = None

    model_config = ConfigDict(extra="allow")


class AgentRegisterRequest(BaseModel):
    name: str
    framework: str = "unknown"
    default_role: str | None = None
    default_model: str | None = None
    description: str = ""


class KeyIssueRequest(BaseModel):
    agent: str
    note: str = ""


class KeyPatchRequest(BaseModel):
    enabled: bool


def _resolve_role_and_messages(
    req: ChatRequest,
) -> tuple[list[dict[str, Any]], str | None, str | None]:
    registry = get_registry()
    agent = (req.agent or "").strip() or None
    role_name = (req.role or "").strip() or None
    if agent:
        a = get_agent_store().get(agent) or {}
        role_name = role_name or a.get("default_role")
    system_prompt: str | None = None
    if role_name:
        try:
            system_prompt = registry.render_system_prompt(role_name)
        except ConfigError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
    messages = [{"role": m.role, "content": m.content} for m in req.messages]
    if system_prompt and not any(m.get("role") == "system" for m in messages):
        messages = [*({"role": "system", "content": system_prompt},), *messages]
    return messages, agent, role_name


def _params_of(req: ChatRequest) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if req.temperature is not None:
        params["temperature"] = req.temperature
    if req.max_tokens is not None:
        params["max_tokens"] = req.max_tokens
    return params


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "service": "modelhub", "version": GATEWAY_VERSION, "time": time.time()}


@app.get("/v1/models")
def list_models(
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> dict[str, Any]:
    try:
        _chat_auth(authorization, x_api_key)
    except HTTPException:
        _admin_auth(_key_from_header(authorization, x_api_key))
    try:
        models = _hub_instance().list_models()
    except ConfigError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    return {
        "object": "list",
        "data": [
            {
                "id": m["name"],
                "object": "model",
                "created": 0,
                "owned_by": m["source"] or "modelhub",
                "priority": m["priority"],
                "family": m["family"],
                "enabled": m["enabled"],
            }
            for m in models
        ],
    }


@app.post("/v1/chat/completions")
def chat_completions(
    req: ChatRequest,
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> Response:
    try:
        vk_rec, _mode = _chat_auth(authorization, x_api_key)
    except HTTPException:
        raise
    vk_agent = (vk_rec or {}).get("agent")
    # 用 vk- 时 agent 以密钥归属为准（防伪造归属）
    if vk_rec is not None and vk_agent:
        req.agent = vk_agent

    messages, agent_resolved, role_name = _resolve_role_and_messages(req)
    params = _params_of(req)
    hub = _hub_instance()

    if req.stream:
        return _stream_response(
            hub,
            req,
            messages,
            agent_resolved,
            role_name,
            params,
            is_disconnected=request.is_disconnected,
        )

    try:
        result = hub.chat(
            messages, model=req.model, agent=agent_resolved, role=role_name, stream=False, **params
        )
    except ConfigError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    except ModelPoolExhaustedError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    except GatewayError as e:
        raise HTTPException(
            status_code=(e.http_status if e.http_status and e.http_status >= 400 else 502),
            detail=str(e),
        ) from e

    record_call(
        model=result["model"],
        agent=agent_resolved or "(unattributed)",
        role=role_name or "",
        success=True,
        latency_ms=result["latency_ms"],
        failovers=result["failovers"],
        content_chars=len(result["content"]),
    )
    cid = "chatcmpl-" + uuid.uuid4().hex[:20]
    return Response(
        content=json.dumps(
            {
                "id": cid,
                "object": "chat.completion",
                "created": int(time.time()),
                "model": result["model"],
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": result["content"]},
                        "finish_reason": result.get("raw_finish_reason") or "stop",
                    }
                ],
                "usage": result.get("usage")
                or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                "modelhub": {
                    "request_id": result["request_id"],
                    "endpoint": result["endpoint"],
                    "failovers": result["failovers"],
                    "latency_ms": result["latency_ms"],
                    "agent": agent_resolved,
                    "role": role_name,
                    "requested_model": req.model,
                    "transient_retried": result.get("transient_retried", False),
                },
            },
            ensure_ascii=False,
        ),
        media_type="application/json",
    )


def _open_frame_pump(gen: Any, request_id: str, closed: Any = None) -> tuple[Any, Any]:
    """起一个守护线程把上游 chunk 泵进**有界**队列，返回 `(queue, closed旗标)`。

    为什么队列必须有界、旗标必须存在（2026-10-31 修泄漏）：客户端断流时 Starlette 会
    close 下游生成器，`GeneratorExit` 不是 `Exception`，旧版走不到 except，于是
    ① 上游 `gen` 从不 close ⇒ socket 不释放；② 泵继续往**无界** `queue.Queue()` 里塞，
    而没人消费 ⇒ 内存随上游产出线性增长。每一条断流都留一个线程 + 一条连接。

    现在：下游一走（`closed.set()`）泵在下一次 put 前就退出；队列满了也退出
    —— 让它"停"比让它"输"重要。

    `closed` 可由调用方预先建好再传入：`sse_gen` 要在**首帧 yield 之前**就握有
    这个旗标，才能把首帧也放进 try/finally（首帧处断流时泵还没起，finally 里
    直接 close 上游即可同步释放，见 `sse_gen`）。
    """
    q: queue.Queue[Any] = queue.Queue(maxsize=64)
    if closed is None:
        closed = threading.Event()
    threading.Thread(
        target=_pump_frames, args=(gen, q, closed), daemon=True, name=f"sse-pump-{request_id}"
    ).start()
    return q, closed


def _pump_frames(gen: Any, q: Any, closed: Any) -> None:
    """泵线程主体：上游异常折成 `"ERR::"` 哨兵，正常/异常都以 `None` 收尾。"""
    try:
        for chunk in gen:
            if closed.is_set():
                break
            try:
                q.put(chunk, timeout=1.0)
            except queue.Full:
                # 下游不消费了（断流 / 极慢）：停泵，绝不无界堆积
                closed.set()
                break
    except Exception as e:  # noqa: BLE001
        with contextlib.suppress(queue.Full):
            q.put_nowait("ERR::" + str(e))
    finally:
        # 泵是上游 gen 的实际迭代者，收尾必须由泵来 close 它：下游线程跨线程
        # close 一个正被泵迭代的生成器只会拿到 ValueError（generator already
        # executing），上游 finally（resp.close()）永远跑不到 —— 这正是断流后
        # socket 泄漏的另一半。先 close 再放 None 哨兵：下游见到哨兵时上游已释放。
        close = getattr(gen, "close", None)
        if callable(close):
            with contextlib.suppress(Exception):
                close()
        with contextlib.suppress(queue.Full):
            q.put_nowait(None)


def _hb_comment() -> bytes:
    return f": keep-alive {int(time.time())}\n\n".encode()


async def _downstream_gone(is_disconnected: Any) -> bool:
    if is_disconnected is None:
        return False
    try:
        return bool(await is_disconnected())
    except Exception:  # noqa: BLE001 - 探测失败不许打死正常流
        return False


def _finalize_sse_stream(
    hub: ModelHub,
    entry: ModelEntry,
    gen: Any,
    closed: threading.Event,
    *,
    ok: bool,
    completed: bool,
    client_gone: bool,
    err_in_stream: str | None,
    content_chars: int,
    request_id: str,
    t0: float,
    agent: str | None,
    role: str | None,
) -> None:
    """SSE 收尾记账：停泵关上游、熔断记账、台账 + 日聚合。

    从 `sse_gen` 的 finally 拆到模块级（复杂度棘轮：断流轮询把 `sse_gen`
    顶到 CC 18、`_stream_response` 顶到 34，超台账 26 与硬顶 28；拆函数
    降复杂度，不抬台账）。行为与原 finally 逐字一致：断流不记成功也不记
    失败（不误伤熔断），台账记 client_disconnected。
    """
    # 断流/正常结束都走这里：先旗标停泵，再关上游生成器（释放 socket）。
    closed.set()
    close = getattr(gen, "close", None)
    if callable(close):
        with contextlib.suppress(Exception):
            close()
    success = ok and completed and not client_gone
    if client_gone or not completed:
        err_in_stream = err_in_stream or "client_disconnected"
    if success:
        hub._mark_success(entry)
    elif not client_gone:
        hub._mark_failure(entry, err_in_stream or "stream error")
    from pm.modelhub.ledger import append_call_event

    append_call_event(
        request_id=request_id,
        model=entry.name,
        endpoint=entry.base_url,
        success=success,
        latency_ms=int((time.time() - t0) * 1000),
        attempts=1,
        failovers=0,
        http_status=200 if success else None,
        error_type=err_in_stream,
        error_msg=err_in_stream,
        agent=agent,
        role=role,
        content_chars=content_chars or None,
    )
    record_call(
        model=entry.name,
        agent=agent or "(unattributed)",
        role=role or "",
        success=success,
        latency_ms=int((time.time() - t0) * 1000),
        failovers=0,
        content_chars=content_chars,
    )


def _stream_response(
    hub: ModelHub,
    req: ChatRequest,
    messages: list[dict[str, Any]],
    agent: str | None,
    role: str | None,
    params: dict[str, Any],
    is_disconnected: Any = None,
) -> StreamingResponse:
    """流式 SSE：按主备链逐个模型尝试；首块前失败自动切下一个。

    降级兑底（竞品 LiteLLM 同款思路）：上游对 stream=true 返回 401/404 等能力性拒绝时
    （实测商汤 Token Plan 同一时刻非流式正常、流式被拒），回退为"非流式请求 + 合成 SSE
    分块"，客户端契约（text/event-stream + data: chunks + [DONE]）不变。
    台账 mode 字段记 degraded=true，可追溯。
    """
    request_id = uuid.uuid4().hex[:12]
    t0 = time.time()

    candidates = hub._ordered_enabled()
    if req.model is not None:
        head = [e for e in candidates if e.name == req.model]
        rest = [e for e in candidates if e.name != req.model]
        candidates = head + rest

    if not candidates:
        raise HTTPException(status_code=502, detail="模型池当前没有可用模型")

    # 用 pool 的容错解析器而不是裸 float()（2026-10-31 修）：`PMH_TIMEOUT=60s` 这类
    # 带单位的写法在 pool.py 里是容错的（回退默认），这里裸 float 会抛 ValueError
    # 且没被捕获 —— 所有 stream 请求直接 500，而非流式请求照常工作，
    # 表现为"只有流式挂了"，极难从症状反推配置。
    from .pool import _timeout_seconds

    timeout = _timeout_seconds()

    def attempt_stream() -> tuple[ModelEntry, bytes, Iterator[bytes]]:
        """依次尝试候选模型；成功后返回 (entry, 首个 chunk, 剩余 chunk 迭代器)。"""
        last_err: GatewayError | None = None
        for idx, entry in enumerate(candidates):
            append_switch = idx > 0
            try:
                _upstream_model, gen = stream_upstream(
                    entry.base_url,
                    entry.api_key,
                    {"model": entry.upstream_model, "messages": messages, **params},
                    timeout,
                )
                # 取第一个 chunk 验证连接真正建立
                first = next(gen, None)
                if first is None:
                    raise GatewayError("流式连接建立但无数据")
                if append_switch and last_err is not None:
                    from pm.modelhub.ledger import append_switch_event

                    append_switch_event(
                        request_id=request_id,
                        from_model=(prev.name if (prev := candidates[idx - 1]) else "?"),
                        to_model=entry.name,
                        reason=(last_err.reason if last_err else "unknown"),
                        detail=f"stream failover #{idx}",
                        failover_index=idx,
                    )
                return entry, first, gen
            except GatewayError as e:
                last_err = e
                hub._mark_failure(entry, f"stream: {type(e).__name__}: {e}")
                continue
        raise ModelPoolExhaustedError(
            f"池内 {len(candidates)} 个模型流式全部失败（尝试顺序：{', '.join(e.name for e in candidates)}）。最后错误：{last_err}"
        )

    try:
        entry, first, gen = attempt_stream()
    except ModelPoolExhaustedError as stream_err:
        # 降级兑底：全部模型流式失败（常见为上游对 stream=true 能力性拒绝）→
        # 改走非流式（带 D-009 重试/切换全语义），把整段正文合成为 SSE 分块。
        try:
            result = hub.chat(
                messages, model=req.model, agent=agent, role=role, stream=False, **params
            )
        except ModelPoolExhaustedError as e:
            from pm.modelhub.ledger import append_call_event

            append_call_event(
                request_id=request_id,
                model="(stream)",
                endpoint="?",
                success=False,
                latency_ms=int((time.time() - t0) * 1000),
                attempts=len(candidates) * 2,
                failovers=max(0, len(candidates) - 1),
                http_status=None,
                error_type="ModelPoolExhaustedError",
                error_msg=f"stream+fallback both failed: {e}"[:300],
                agent=agent,
                role=role,
                content_chars=None,
            )
            raise HTTPException(status_code=502, detail=str(e)) from None
        except GatewayError as e:
            raise HTTPException(
                status_code=(e.http_status if e.http_status and e.http_status >= 400 else 502),
                detail=str(e),
            ) from e
        from pm.modelhub.ledger import append_call_event

        append_call_event(
            request_id=request_id,
            model=result["model"],
            endpoint=result["endpoint"],
            success=True,
            latency_ms=result["latency_ms"],
            attempts=result.get("attempts", 1),
            failovers=result.get("failovers", 0),
            http_status=200,
            error_type=None,
            error_msg=None,
            agent=agent,
            role=role,
            content_chars=len(result["content"]),
        )
        stream_err_text = str(stream_err)[:200]

        cid = "chatcmpl-" + uuid.uuid4().hex[:20]
        chunk = {
            "id": cid,
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": result["model"],
            "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
        }
        body_chunk = {
            "id": cid,
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": result["model"],
            "choices": [
                {"index": 0, "delta": {"content": result["content"]}, "finish_reason": None}
            ],
        }
        _degraded_info = {
            "modelhub": {
                "degraded": True,
                "note": "upstream rejected stream=true; served non-stream + synthesized SSE",
                "last_stream_error": stream_err_text,
                "request_id": request_id,
            }
        }
        done_note = "data: " + json.dumps(_degraded_info, ensure_ascii=False) + "\n\n"

        def synth_gen() -> Iterator[bytes]:
            yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode()
            yield f"data: {json.dumps(body_chunk, ensure_ascii=False)}\n\n".encode()
            yield done_note.encode("utf-8")
            yield b"data: [DONE]\n\n"

        return StreamingResponse(
            synth_gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "X-Modelhub-Request-Id": request_id,
                "X-Modelhub-Degraded": "true",
            },
        )

    def _frame_content_chars(chunk: bytes | str) -> int:
        """数一帧 SSE 里客户端会看到的正文字符数（纯记账用）。

        单独成函数是因为这里原来有个真缺陷：`yield first` 发生在计数循环之前，
        于是**第一帧的正文永远不计** —— 短回答（实测"网关连通"四个字一帧到达）
        在台账里就是 `content_chars=None`，/v1/usage 的 `content_chars_sum` 跟着长期偏 0。
        """
        try:
            if isinstance(chunk, str):
                return 0
            text = chunk.decode("utf-8", errors="replace")
            if not text.startswith("data:") or "[DONE]" in text:
                return 0
            obj = json.loads(text[5:].strip())
        except Exception:  # noqa: BLE001 - 记账解析失败绝不影响转发
            return 0
        return sum(
            len((ch.get("delta") or {}).get("content") or "") for ch in obj.get("choices") or []
        )

    async def sse_gen() -> Any:
        # ⚠️ 必须是 async 生成器（2026-12-13 实测）：同步生成器被 Starlette
        # 丢进线程池迭代，客户端 RST 断流取消不到那个线程——网关把上游整条
        # 流消费完（实测 7.6s）还记 success，泵/旗标那套清理根本没机会跑。
        # 单元测试直接 close() 同步生成器是绿的，真 socket 路径却是漏的。
        # async 后每帧/每秒轮询 is_disconnected，下游一走就停泵关上游；
        # 客户端断流不记模型成功、也不记失败（不误伤熔断），台账记
        # client_disconnected。q.get 是阻塞的，走 to_thread 不堵事件循环。
        ok = True
        completed = False
        client_gone = False
        content_chars = _frame_content_chars(first)
        err_in_stream: str | None = None
        closed = threading.Event()
        HEARTBEAT = float(os.getenv("PMH_HEARTBEAT_SECONDS", "15") or 15)

        try:
            yield first
            q, closed = _open_frame_pump(gen, request_id, closed)
            last_yield = time.monotonic()
            while True:
                if await _downstream_gone(is_disconnected):
                    client_gone = True
                    err_in_stream = "client_disconnected"
                    break
                try:
                    chunk = await asyncio.to_thread(q.get, True, min(HEARTBEAT, 1.0))
                except queue.Empty:
                    if time.monotonic() - last_yield >= HEARTBEAT:
                        yield _hb_comment()
                        last_yield = time.monotonic()
                    continue
                if chunk is None:
                    completed = True
                    break
                if isinstance(chunk, str):
                    # 泵线程用 str 只承载一种东西：上游异常的 "ERR::" 哨兵。
                    if chunk.startswith("ERR::"):
                        raise RuntimeError(chunk[5:])
                    continue
                content_chars += _frame_content_chars(chunk)
                yield chunk
                last_yield = time.monotonic()
        except (asyncio.CancelledError, GeneratorExit):
            client_gone = True
            err_in_stream = err_in_stream or "client_disconnected"
            raise
        except Exception as e:  # noqa: BLE001
            ok = False
            err_in_stream = f"{type(e).__name__}: {e}"[:200]
            yield (
                "data: "
                + json.dumps(
                    {"error": {"message": f"stream interrupted: {err_in_stream}"}},
                    ensure_ascii=False,
                )
                + "\n\n"
            ).encode("utf-8")
        finally:
            _finalize_sse_stream(
                hub,
                entry,
                gen,
                closed,
                ok=ok,
                completed=completed,
                client_gone=client_gone,
                err_in_stream=err_in_stream,
                content_chars=content_chars,
                request_id=request_id,
                t0=t0,
                agent=agent,
                role=role,
            )

    # ⚠️ 这个 return 曾经丢过一版（sse_gen 定义完函数就结束了 → stream=true 拿到 None，
    # 而 pytest 全绿：SSE 通道在流水线里零覆盖）。回归见 tests/test_modelhub_stream_contract.py
    return StreamingResponse(
        sse_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "X-Modelhub-Request-Id": request_id,
        },
    )


# ---------------- 虚拟密钥（OPT-2） ----------------


@app.get("/v1/keys")
def list_keys(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    _admin_auth(_key_from_header(authorization, x_api_key))
    return {"keys": get_vkey_store().list()}


@app.post("/v1/keys")
def issue_key(
    req: KeyIssueRequest,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    _admin_auth(_key_from_header(authorization, x_api_key))
    try:
        rec = get_vkey_store().issue(req.agent, note=req.note)
    except ConfigError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    return {"ok": True, "key": rec}


@app.patch("/v1/keys/{key}")
def patch_key(
    key: str,
    req: KeyPatchRequest,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    _admin_auth(_key_from_header(authorization, x_api_key))
    try:
        rec = get_vkey_store().set_enabled(key, req.enabled)
    except ConfigError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    return {"ok": True, "key": rec}


@app.delete("/v1/keys/{key}")
def delete_key(
    key: str,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    _admin_auth(_key_from_header(authorization, x_api_key))
    ok = get_vkey_store().delete(key)
    if not ok:
        raise HTTPException(status_code=404, detail="虚拟密钥不存在")
    return {"ok": True, "removed": key[:10] + "…"}


# ---------------- 智能体（持久化版） ----------------


@app.get("/v1/agents")
def list_agents(
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> dict[str, Any]:
    try:
        _chat_auth(authorization, x_api_key)
    except HTTPException:
        _admin_auth(_key_from_header(authorization, x_api_key))
    return {"agents": get_agent_store().list(), "persisted": True}


@app.post("/v1/agents")
def register_agent(
    req: AgentRegisterRequest,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> dict[str, Any]:
    _admin_auth(_key_from_header(authorization, x_api_key))
    default_role = (req.default_role or "").strip()
    if default_role:
        try:
            get_registry().get_role(default_role)
        except ConfigError as e:
            # 注册表那句"未知角色：X。可用角色：…"正是运维要看的话，别让它变成 500
            raise HTTPException(status_code=422, detail=str(e)) from e
    agent = get_agent_store().register(
        req.name,
        framework=req.framework,
        default_role=default_role or None,
        default_model=req.default_model,
        description=req.description,
    )
    return {"ok": True, "agent": agent, "persisted": True}


@app.delete("/v1/agents/{name}")
def unregister_agent(
    name: str,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> dict[str, Any]:
    _admin_auth(_key_from_header(authorization, x_api_key))
    ok = get_agent_store().unregister(name)
    if not ok:
        raise HTTPException(status_code=404, detail=f"智能体 {name} 未注册")
    return {"ok": True, "removed": name}


# ---------------- 用量与指标（OPT-3 / OPT-6） ----------------


@app.get("/v1/usage")
def usage(
    agent: str | None = None,
    model: str | None = None,
    since: str | None = None,
    until: str | None = None,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> dict[str, Any]:
    try:
        _chat_auth(authorization, x_api_key)
    except HTTPException:
        _admin_auth(_key_from_header(authorization, x_api_key))
    rows = query_ledger(type="call", model=model, since=since, until=until, limit=2000)
    agg: dict[str, Any] = {}
    for r in rows:
        if agent and r.get("agent") != agent:
            continue
        a = r.get("agent") or "(unattributed)"
        m = r.get("model") or "?"
        k1 = agg.setdefault(a, {})
        k2 = k1.setdefault(
            m,
            {
                "calls": 0,
                "success": 0,
                "latency_ms_sum": 0,
                "content_chars_sum": 0,
                "failovers_sum": 0,
                "days": {},
            },
        )
        k2["calls"] += 1
        if r.get("success"):
            k2["success"] += 1
        k2["latency_ms_sum"] += int(r.get("latency_ms") or 0)
        k2["content_chars_sum"] += int(r.get("content_chars") or 0)
        k2["failovers_sum"] += int(r.get("failovers") or 0)
        day = (r.get("ts") or "")[:10]
        k2["days"][day] = k2["days"].get(day, 0) + 1
    total_calls = sum(v["calls"] for a in agg.values() for v in a.values())
    total_success = sum(v["success"] for a in agg.values() for v in a.values())
    persistent = load_daily()
    return {
        "window": {"since": since, "until": until, "note": "最近 2000 条 call 事件聚合"},
        "persistent_daily": persistent,
        "totals": {
            "calls": total_calls,
            "success": total_success,
            "success_rate": round(total_success / total_calls, 4) if total_calls else None,
        },
        "by_agent": agg,
    }


@app.get("/v1/metrics")
def metrics(
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> dict[str, Any]:
    stats = ledger_stats()
    pool = _hub_instance().status()
    models = {}
    for m in pool["models"]:
        models[m["name"]] = {
            "circuit": m["circuit"],
            "consecutive_failures": m["consecutive_failures"],
            "enabled": m["enabled"],
        }
    calls = stats.get("calls") or 0
    ok = stats.get("success") or 0
    return {
        "ts": time.time(),
        "modelhub_calls_total": calls,
        "modelhub_calls_success": ok,
        "modelhub_calls_failed": stats.get("failed") or 0,
        "modelhub_success_rate": round(ok / calls, 4) if calls else None,
        "modelhub_switches_total": stats.get("switches") or 0,
        "modelhub_pool_models": len(pool["models"]),
        "modelhub_pool_circuits_open": sum(1 for m in pool["models"] if m["circuit"] != "closed"),
        "modelhub_by_model": stats.get("by_model") or {},
        "modelhub_circuits": models,
    }


@app.get("/v1/pool/status")
def pool_status(
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> dict[str, Any]:
    try:
        _chat_auth(authorization, x_api_key)
    except HTTPException:
        _admin_auth(_key_from_header(authorization, x_api_key))
    return _hub_instance().status()


@app.get("/v1/ledger")
def ledger(
    model: str | None = None,
    success: str | None = None,
    type: str | None = None,
    since: str | None = None,
    until: str | None = None,
    request_id: str | None = None,
    limit: int = 200,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> dict[str, Any]:
    try:
        _chat_auth(authorization, x_api_key)
    except HTTPException:
        _admin_auth(_key_from_header(authorization, x_api_key))
    succ: bool | None = None
    if success is not None:
        succ = success.lower() in ("1", "true", "yes")
    rows = query_ledger(
        model=model,
        success=succ,
        type=type,
        since=since,
        until=until,
        request_id=request_id,
        limit=min(max(1, limit), 2000),
    )
    return {"count": len(rows), "rows": rows}


@app.get("/v1/ledger/stats")
def ledger_stats_api(
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> dict[str, Any]:
    try:
        _chat_auth(authorization, x_api_key)
    except HTTPException:
        _admin_auth(_key_from_header(authorization, x_api_key))
    return ledger_stats()


@app.get("/v1/roles")
def list_roles(
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> dict[str, Any]:
    try:
        _chat_auth(authorization, x_api_key)
    except HTTPException:
        _admin_auth(_key_from_header(authorization, x_api_key))
    registry: Any
    try:
        registry = get_registry()
        names = registry.role_names()
    except ConfigError as e:
        # 构造注册表本身就会抛（角色文件不可读/形状不对）—— 只把 role_names() 包进
        # try 的话这句话到不了客户端，503 也就白写
        raise HTTPException(status_code=503, detail=str(e)) from e
    return {"roles": names, "note": "角色系统提示词固定在 config/roles.json，模型切换不影响"}


@app.get("/")
def root() -> dict[str, Any]:
    return {
        "service": "ModelHub Gateway",
        "version": GATEWAY_VERSION,
        "routes": [
            "GET /v1/models",
            "POST /v1/chat/completions（stream 可选）",
            "GET /v1/pool/status",
            "GET /v1/ledger",
            "GET /v1/ledger/stats",
            "GET /v1/usage",
            "GET /v1/metrics",
            "GET /v1/roles",
            "GET|POST /v1/keys  PATCH|DELETE /v1/keys/{key}",
            "GET|POST /v1/agents  DELETE /v1/agents/{name}",
            "GET /console",
            "GET /api/health",
        ],
        "agent_quickstart": {
            "base_url": "http://127.0.0.1:8687/v1",
            "note": "OpenAI 兼容；model 可省略（自动主备链）；支持 stream=true",
        },
    }


@app.get("/console", response_class=HTMLResponse)
def console() -> HTMLResponse:
    from .console import CONSOLE_HTML

    return HTMLResponse(CONSOLE_HTML)
