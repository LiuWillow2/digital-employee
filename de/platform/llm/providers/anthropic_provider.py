"""Anthropic provider: streaming Messages API with prompt caching of the stable system prefix."""
from __future__ import annotations

import time

from ..errors import (AuthError, ConnectionFailed, ContextTooLong, IncompleteStream, InvalidRequest,
                      Overloaded, QuotaExhausted, RateLimited, ServerError, Timeout)
from ..types import LLMRequest, LLMResponse


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, timeout_s: float = 300):
        import anthropic

        self._anthropic = anthropic
        self.client = anthropic.AsyncAnthropic(timeout=timeout_s, max_retries=0)  # retries live in the gateway

    async def complete(self, req: LLMRequest) -> LLMResponse:
        a = self._anthropic
        t0 = time.monotonic()
        kwargs = dict(
            model=req.model,
            max_tokens=req.max_tokens,
            system=[{"type": "text", "text": req.system, "cache_control": {"type": "ephemeral"}}],
            messages=req.messages,
        )
        if req.tools:
            kwargs["tools"] = req.tools
        try:
            async with self.client.messages.stream(**kwargs) as stream:
                msg = await stream.get_final_message()
        except a.RateLimitError as e:
            ra = None
            try:
                ra = float(e.response.headers.get("retry-after"))
            except Exception:
                pass
            raise RateLimited(str(e), retry_after=ra)
        except a.AuthenticationError as e:
            raise AuthError(str(e), dependency=f"llm:{req.model}")
        except a.PermissionDeniedError as e:
            raise QuotaExhausted(str(e), dependency=f"llm:{req.model}")
        except a.BadRequestError as e:
            m = str(e).lower()
            if "too long" in m or "context" in m and "length" in m:
                raise ContextTooLong(str(e))
            if "credit" in m or "billing" in m:
                raise QuotaExhausted(str(e), dependency=f"llm:{req.model}")
            raise InvalidRequest(str(e))
        except a.APITimeoutError as e:
            raise Timeout(str(e))
        except a.APIConnectionError as e:
            raise ConnectionFailed(str(e))
        except a.APIStatusError as e:
            if e.status_code == 529:
                raise Overloaded(str(e))
            if e.status_code >= 500:
                raise ServerError(str(e))
            raise InvalidRequest(str(e))
        except (a.APIError,) as e:  # stream broke mid-way, etc.
            raise IncompleteStream(str(e))
        if msg.stop_reason is None:
            raise IncompleteStream("stream finished without stop_reason")
        text_parts, calls = [], []
        for b in msg.content:
            if b.type == "text":
                text_parts.append(b.text)
            elif b.type == "tool_use":
                calls.append({"id": b.id, "name": b.name, "args": b.input if isinstance(b.input, dict) else {"_raw": b.input}})
        u = msg.usage
        return LLMResponse(
            text="\n".join(text_parts), tool_calls=calls, stop_reason=msg.stop_reason,
            usage={"input_tokens": (u.input_tokens or 0) + (getattr(u, "cache_read_input_tokens", 0) or 0)
                   + (getattr(u, "cache_creation_input_tokens", 0) or 0),
                   "output_tokens": u.output_tokens or 0,
                   "cache_read": getattr(u, "cache_read_input_tokens", 0) or 0},
            model=req.model, latency_ms=int((time.monotonic() - t0) * 1000))
