import asyncio
import json
import time

from aiohttp import web


class Fake:
    """Fake OpenAI, Anthropic, and Gemini upstream for tests. Deterministic usage, no network."""

    def __init__(
        self,
        prompt_tokens=1000,
        completion_tokens=500,
        text="Hello from the fake.",
        stream_tokens=None,
        tokens_per_chunk=1,
        chunk_delay=0.0,
        delta_key="content",
        redirect=None,
        fail=None,
        cache_creation_input_tokens=0,
        cache_read_input_tokens=0,
        seed_output_tokens=1,
        thoughts_token_count=0,
        tool_use_prompt_token_count=0,
        cached_content_token_count=0,
    ):
        self.delta_key, self.redirect, self.fail = delta_key, redirect, fail
        self.prompt_tokens, self.completion_tokens, self.text = prompt_tokens, completion_tokens, text
        self.stream_tokens, self.tokens_per_chunk, self.chunk_delay = (
            stream_tokens,
            tokens_per_chunk,
            chunk_delay,
        )
        self.cache_creation_input_tokens = cache_creation_input_tokens
        self.cache_read_input_tokens = cache_read_input_tokens
        self.seed_output_tokens = seed_output_tokens
        self.thoughts_token_count = thoughts_token_count
        self.tool_use_prompt_token_count = tool_use_prompt_token_count
        self.cached_content_token_count = cached_content_token_count
        self.sse_sep = "\n\n"
        self.split_sse_sep = False
        self.requests: list[dict] = []
        self.headers: list[dict] = []
        self.queries: list[dict] = []
        self.paths: list[str] = []
        self.http_status = None
        self.chunks_sent = 0

    @property
    def count(self):
        return len(self.requests)

    def _out_tokens(self):
        return self.stream_tokens if self.stream_tokens is not None else self.completion_tokens

    def _sse_nl(self) -> str:
        return {"\r\n\r\n": "\r\n", "\r\r": "\r"}.get(self.sse_sep, "\n")

    async def _write_sse(self, resp, data: str, event: str | None = None, *, count: bool = True):
        nl = self._sse_nl()
        payload = (f"event: {event}{nl}" if event else "") + f"data: {data}{nl}"
        raw, sep = payload.encode(), self.sse_sep.encode()
        if self.split_sse_sep:
            mid = max(len(sep) // 2, 1)
            await resp.write(raw + sep[:mid])
            if self.chunk_delay:
                await asyncio.sleep(self.chunk_delay)
            await resp.write(sep[mid:])
        else:
            await resp.write(raw + sep)
        if count:
            self.chunks_sent += 1

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_post("/v1/chat/completions", self.chat)
        app.router.add_post("/v1/messages", self.messages)
        app.router.add_route("POST", r"/v1beta/models/{tail:.+}", self.gemini)
        app.router.add_route("POST", r"/v1/models/{tail:.+}", self.gemini)
        return app

    async def _record(self, req: web.Request):
        body = await req.json()
        self.requests.append(body)
        self.headers.append(dict(req.headers))
        self.queries.append(dict(req.query))
        self.paths.append(req.path)
        if self.fail == "reset":
            req.transport.close()
            return None
        if self.fail == "hang":
            await asyncio.sleep(5)
        if self.redirect:
            raise web.HTTPTemporaryRedirect(self.redirect)
        if self.http_status and self.http_status != 200:
            raise web.HTTPInternalServerError(
                text='{"error":{"type":"upstream"}}', content_type="application/json"
            )
        return body

    async def chat(self, req: web.Request):
        body = await self._record(req)
        if body is None:
            return web.Response()
        base = {"id": "chatcmpl-fake", "created": int(time.time()), "model": body.get("model")}
        if not body.get("stream"):
            if self.chunk_delay:
                await asyncio.sleep(self.chunk_delay)
            usage = {
                "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens,
                "total_tokens": self.prompt_tokens + self.completion_tokens,
            }
            msg = {"role": "assistant", "content": self.text}
            return web.json_response(
                {
                    **base,
                    "object": "chat.completion",
                    "usage": usage,
                    "choices": [{"index": 0, "message": msg, "finish_reason": "stop"}],
                }
            )
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(req)
        base["object"] = "chat.completion.chunk"
        n = self._out_tokens()

        async def send(d):
            await self._write_sse(resp, json.dumps(d))

        try:
            await send({**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}}]})
            for i in range(0, n, self.tokens_per_chunk):
                k = min(self.tokens_per_chunk, n - i)
                await send({**base, "choices": [{"index": 0, "delta": {self.delta_key: "tok " * k}}]})
                if self.chunk_delay:
                    await asyncio.sleep(self.chunk_delay)
                if self.fail == "stream_reset" and i >= 20:
                    req.transport.close()
                    return resp
            await send({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
            if (body.get("stream_options") or {}).get("include_usage"):
                await send(
                    {
                        **base,
                        "choices": [],
                        "usage": {
                            "prompt_tokens": self.prompt_tokens,
                            "completion_tokens": n,
                            "total_tokens": self.prompt_tokens + n,
                        },
                    }
                )
            await self._write_sse(resp, "[DONE]", count=False)
        except (ConnectionResetError, RuntimeError):
            pass
        return resp

    def _anthropic_usage(self, output_tokens):
        usage = {"input_tokens": self.prompt_tokens, "output_tokens": output_tokens}
        if self.cache_creation_input_tokens:
            usage["cache_creation_input_tokens"] = self.cache_creation_input_tokens
        if self.cache_read_input_tokens:
            usage["cache_read_input_tokens"] = self.cache_read_input_tokens
        return usage

    async def messages(self, req: web.Request):
        body = await self._record(req)
        if body is None:
            return web.Response()
        out = self.completion_tokens
        msg = {
            "id": "msg_fake",
            "type": "message",
            "role": "assistant",
            "model": body.get("model"),
            "stop_sequence": None,
        }
        if not body.get("stream"):
            if self.chunk_delay:
                await asyncio.sleep(self.chunk_delay)
            return web.json_response(
                {
                    **msg,
                    "content": [{"type": "text", "text": self.text}],
                    "stop_reason": "end_turn",
                    "usage": self._anthropic_usage(out),
                }
            )
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(req)
        n = self._out_tokens()
        start_usage = self._anthropic_usage(self.seed_output_tokens)

        async def ev(name, data):
            await self._write_sse(resp, json.dumps(data), event=name)

        try:
            await ev(
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        **msg,
                        "content": [],
                        "stop_reason": None,
                        "usage": start_usage,
                    },
                },
            )
            await ev(
                "content_block_start",
                {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            )
            for i in range(0, n, self.tokens_per_chunk):
                k = min(self.tokens_per_chunk, n - i)
                await ev(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": "tok " * k},
                    },
                )
                if self.chunk_delay:
                    await asyncio.sleep(self.chunk_delay)
                if self.fail == "stream_reset" and i >= 20:
                    req.transport.close()
                    return resp
            await ev("content_block_stop", {"type": "content_block_stop", "index": 0})
            await ev(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": n},
                },
            )
            await ev("message_stop", {"type": "message_stop"})
        except (ConnectionResetError, RuntimeError):
            pass
        return resp

    def _gemini_usage(self, candidates=None):
        cand = self.completion_tokens if candidates is None else candidates
        usage = {
            "promptTokenCount": self.prompt_tokens,
            "candidatesTokenCount": cand,
            "totalTokenCount": self.prompt_tokens
            + cand
            + self.thoughts_token_count
            + self.tool_use_prompt_token_count,
        }
        usage["thoughtsTokenCount"] = self.thoughts_token_count
        if self.tool_use_prompt_token_count:
            usage["toolUsePromptTokenCount"] = self.tool_use_prompt_token_count
        if self.cached_content_token_count:
            usage["cachedContentTokenCount"] = self.cached_content_token_count
        return usage

    def _gemini_chunk(self, text, usage=None, finish=False):
        cand = {
            "content": {"parts": [{"text": text}], "role": "model"},
            "index": 0,
        }
        if finish:
            cand["finishReason"] = "STOP"
        body = {"candidates": [cand]}
        if usage is not None:
            body["usageMetadata"] = usage
        return body

    async def gemini(self, req: web.Request):
        tail = req.match_info["tail"]
        if tail.endswith(":streamGenerateContent"):
            stream = True
        elif tail.endswith(":generateContent"):
            stream = False
        else:
            raise web.HTTPNotFound()
        body = await self._record(req)
        if body is None:
            return web.Response()
        if not stream:
            if self.chunk_delay:
                await asyncio.sleep(self.chunk_delay)
            return web.json_response(self._gemini_chunk(self.text, self._gemini_usage(), finish=True))
        n = self._out_tokens()
        use_sse = req.query.get("alt") == "sse" or "text/event-stream" in req.headers.get("Accept", "")
        headers = {"Content-Type": "text/event-stream" if use_sse else "application/json"}
        resp = web.StreamResponse(headers=headers)
        await resp.prepare(req)

        async def emit(obj, last=False):
            raw = json.dumps(obj)
            if use_sse:
                await self._write_sse(resp, raw)
            else:
                prefix = b"[\n" if self.chunks_sent == 0 else b",\n"
                await resp.write(prefix + raw.encode() + (b"\n]\n" if last else b""))
                self.chunks_sent += 1

        try:
            steps = list(range(0, n, self.tokens_per_chunk)) or [0]
            for i in steps:
                k = min(self.tokens_per_chunk, max(n - i, 1))
                last = i == steps[-1]
                usage = self._gemini_usage(n) if last else None
                await emit(self._gemini_chunk("tok " * k, usage, finish=last), last=last)
                if self.chunk_delay:
                    await asyncio.sleep(self.chunk_delay)
                if self.fail == "stream_reset" and i >= 20:
                    req.transport.close()
                    return resp
            if use_sse is False and self.chunks_sent == 0:
                await emit(self._gemini_chunk("", self._gemini_usage(n), finish=True), last=True)
        except (ConnectionResetError, RuntimeError):
            pass
        return resp
