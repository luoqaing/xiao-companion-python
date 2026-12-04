"""Local-only HTTP/SSE server for the first vertical slice."""

from __future__ import annotations

import json
import os
import re
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from .core import AppError, ROOT, Store, answer_question
from .integrations import Runtime, prepare_evidence
from .model_stream import stream_chat


WEB = ROOT / "web"
STORE: Store | None = None
RUNTIME: Runtime = Runtime.demo()


class Handler(BaseHTTPRequestHandler):
    server_version = "LearningCompanionDemo/0.1"

    def log_message(self, format: str, *args: object) -> None:
        # Do not include request bodies or model credentials in access logs.
        super().log_message(format, *args)

    @property
    def store(self) -> Store:
        assert STORE is not None
        return STORE

    def _principal(self):
        principal = getattr(self, "_cached_principal", None)
        if principal is None:
            principal = RUNTIME.identity.resolve(self.headers)
            self._cached_principal = principal
        return principal

    def _student(self) -> str:
        return self._principal().student_id

    def _json_body(self) -> dict:
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise AppError(400, "INVALID_BODY", "请求体长度错误")
        if size < 0 or size > 16_384:
            raise AppError(413, "BODY_TOO_LARGE", "请求体过大")
        try:
            value = json.loads(self.rfile.read(size))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise AppError(400, "INVALID_JSON", "请求体必须是 JSON")
        if not isinstance(value, dict):
            raise AppError(400, "INVALID_JSON", "请求体必须是 JSON 对象")
        return value

    def _send_json(self, status: int, value: dict | list) -> None:
        payload = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _error(self, error: AppError) -> None:
        self._send_json(error.status, {"error": {"code": error.code, "message": error.message}})

    def _static(self, path: str) -> None:
        if RUNTIME.mode != "demo":
            raise AppError(404, "NOT_FOUND", "集成模式前端由学校网关提供")
        relative = "index.html" if path == "/" else path.lstrip("/")
        target = (WEB / relative).resolve()
        if not target.is_relative_to(WEB.resolve()) or not target.is_file():
            raise AppError(404, "NOT_FOUND", "页面不存在")
        content_type = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "text/javascript; charset=utf-8",
        }.get(target.suffix, "application/octet-stream")
        payload = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        try:
            if path == "/health":
                self._send_json(200, {"status": "ok", "mode": RUNTIME.mode})
            elif path == "/api/quota":
                self._send_json(200, self.store.quota(self._student()))
            elif path == "/api/token-quota":
                self._send_json(200,self.store.token_quota(self._student()))
            elif path == "/api/conversations":
                self._send_json(200, {"items": self.store.list_conversations(self._student())})
            elif match := re.fullmatch(r"/api/conversations/([0-9a-f-]{36})", path):
                self._send_json(200, self.store.get_conversation(self._student(), match.group(1)))
            elif match := re.fullmatch(r"/api/generations/([0-9a-f-]{36})", path):
                self._send_json(200, self.store.get_generation(self._student(), match.group(1)))
            elif path.startswith("/api/"):
                raise AppError(404, "NOT_FOUND", "接口不存在")
            else:
                self._static(path)
        except AppError as error:
            self._error(error)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            if path == "/api/conversations":
                self._send_json(201, self.store.create_conversation(self._student()))
                return
            feedback_match = re.fullmatch(r"/api/messages/([0-9]+)/feedback", path)
            if feedback_match:
                body = self._json_body()
                self._send_json(200, self.store.save_feedback(
                    self._student(), int(feedback_match.group(1)), body.get("value")
                ))
                return
            match = re.fullmatch(r"/api/conversations/([0-9a-f-]{36})/messages:stream", path)
            if match is None:
                raise AppError(404, "NOT_FOUND", "接口不存在")
            principal = self._principal()
            student = principal.student_id
            body = self._json_body()
            request_id = self.headers.get("Idempotency-Key") or body.get("clientRequestId")
            run, created = self.store.begin_generation(
                student, match.group(1), request_id, body.get("question")
            )
            if not created:
                if run["status"] == "RUNNING":
                    self._send_json(202, {"generationId": run["id"], "status": "RUNNING"})
                    return
                if run["status"] == "FAILED":
                    self._send_json(409, {"generationId": run["id"], "status": "FAILED",
                                          "error": {"code": run["error_code"]}})
                    return
                result = self.store.get_generation(student, run["id"])
            else:
                try:
                    live_model = RUNTIME.mode == "integrated" or all(
                        os.getenv(name) for name in ("LLM_API_URL", "LLM_API_KEY", "LLM_MODEL")
                    )
                    if live_model:
                        if RUNTIME.limiter is not None:
                            RUNTIME.limiter.allow(principal)
                        history = self.store.recent_messages(student, match.group(1))
                        evidence = prepare_evidence(
                            run["question"], principal, RUNTIME.knowledge, RUNTIME.timetable
                        )
                        self._stream_live(run, evidence, history)
                        return
                    history = self.store.recent_messages(student, match.group(1))
                    answer = answer_question(run["question"], student, history)
                    result = self.store.finish_generation(
                        run["id"], answer.route, answer.text, answer.citations
                    )
                except AppError as error:
                    self.store.fail_generation(run["id"], error.code)
                    raise
                except Exception:
                    self.store.fail_generation(run["id"], "INTERNAL_ERROR")
                    raise
            self._stream_result(result)
        except AppError as error:
            self._error(error)
        except Exception:
            self._error(AppError(500, "INTERNAL_ERROR", "服务暂时不可用"))

    def do_DELETE(self) -> None:
        path = urlparse(self.path).path
        try:
            match = re.fullmatch(r"/api/conversations/([0-9a-f-]{36})", path)
            if match is None:
                raise AppError(404, "NOT_FOUND", "接口不存在")
            self.store.delete_conversation(self._student(), match.group(1))
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
        except AppError as error:
            self._error(error)
        except Exception:
            self._error(AppError(500, "INTERNAL_ERROR", "服务暂时不可用"))

    def _stream_result(self, result: dict) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        sequence = 0

        def event(name: str, data: dict) -> None:
            nonlocal sequence
            sequence += 1
            line = f"id: {sequence}\nevent: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
            self.wfile.write(line.encode("utf-8"))
            self.wfile.flush()

        try:
            event("meta", {"generationId": result["id"], "status": result["status"]})
            event("route", {"path": result["route"]})
            for citation in result["citations"]:
                event("citation", citation)
            text = result["answer"] or ""
            for index in range(0, len(text), 24):
                event("delta", {"text": text[index:index + 24]})
            event("done", {"generationId": result["id"]})
        except (BrokenPipeError, ConnectionResetError):
            # The saved answer remains available through GET /api/generations/{id}.
            return

    def _stream_live(self, run: dict, evidence, history: list[dict]) -> None:
        """Relay upstream deltas; only emit done after the answer commits."""
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        sequence = 0
        disconnected = False
        usage=[None]
        reserved=False

        def event(name: str, data: dict) -> None:
            nonlocal sequence, disconnected
            if disconnected:
                return
            sequence += 1
            line = f"id: {sequence}\nevent: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
            try:
                self.wfile.write(line.encode("utf-8"))
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                disconnected = True

        try:
            reservation=min(100000,1024+sum(len(item.get("content","")) for item in history)//2+len(run["question"]+evidence.text)//2+256)
            self.store.reserve_tokens(run["student_id"],run["id"],reservation)
            reserved=True
            event("meta", {"generationId": run["id"], "status": "RUNNING"})
            event("route", {"path": evidence.route})
            for citation in evidence.citations:
                event("citation", citation)
            prompt=self.store.prompt_for_generation(run["id"])
            chunks = [evidence.fallback] if evidence.fallback else stream_chat(
                run["question"], evidence.text, history,
                policy=prompt["body"],on_usage=lambda value: usage.__setitem__(0,value)
            )
            answer_parts = []
            length = 0
            for chunk in chunks:
                length += len(chunk)
                if length > 16_000:
                    raise AppError(502, "MODEL_OUTPUT_TOO_LONG", "模型回答超过长度限制")
                answer_parts.append(chunk)
                event("delta", {"text": chunk})
            answer = "".join(answer_parts)
            self.store.finish_generation(run["id"], evidence.route, answer, evidence.citations)
            self.store.settle_tokens(run["id"],usage[0] if not evidence.fallback else 0)
            event("done", {"generationId": run["id"]})
        except AppError as error:
            self.store.fail_generation(run["id"], error.code)
            if reserved:self.store.release_tokens(run["id"])
            event("error", {"code": error.code, "message": error.message})
        except Exception:
            self.store.fail_generation(run["id"], "INTERNAL_ERROR")
            if reserved:self.store.release_tokens(run["id"])
            event("error", {"code": "INTERNAL_ERROR", "message": "回答暂时不可用"})


def main() -> None:
    global STORE, RUNTIME
    mode = os.getenv("APP_MODE", "demo")
    if mode == "demo":
        RUNTIME = Runtime.demo()
    elif mode == "integrated":
        try:
            RUNTIME = Runtime.integrated_from_env()
        except (ValueError, RuntimeError) as error:
            raise SystemExit(str(error)) from error
    else:
        raise SystemExit("APP_MODE 只能是 demo 或 integrated")
    STORE = Store()
    host = os.getenv("APP_HOST", "127.0.0.1")
    if host != "127.0.0.1":
        raise SystemExit("当前服务只能监听 127.0.0.1，外部流量应由学校网关转发。")
    port = int(os.getenv("APP_PORT", "8765"))
    with ThreadingHTTPServer((host, port), Handler) as server:
        print(f"晓教育伴学助手 {mode} 服务：http://{host}:{port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
