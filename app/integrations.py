"""Replaceable school-system adapters. Integrated mode fails closed on missing config."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Mapping

from .core import AppError, route_question, search_knowledge


IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")


def _identifier(value: object, field: str) -> str:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise AppError(502, "UPSTREAM_DATA_INVALID", f"{field} 格式错误")
    return value


def _https(url: str, label: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
        raise ValueError(f"{label} 必须是 HTTPS 地址，且不能包含账号密码")
    return url.rstrip("/")


def _request_json(
    url: str, *, method: str = "GET", data: bytes | None = None,
    headers: Mapping[str, str] | None = None, timeout: int = 8, opener=None
) -> dict:
    request = urllib.request.Request(url, data=data, headers=dict(headers or {}), method=method)
    try:
        with (opener or urllib.request.urlopen)(request, timeout=timeout) as response:
            payload = response.read(1_000_001)
        if len(payload) > 1_000_000:
            raise AppError(502, "UPSTREAM_DATA_INVALID", "上游响应过大")
        result = json.loads(payload)
    except AppError:
        raise
    except (urllib.error.URLError, ValueError, UnicodeDecodeError) as error:
        raise AppError(502, "UPSTREAM_UNAVAILABLE", "上游服务暂不可用") from error
    if not isinstance(result, dict):
        raise AppError(502, "UPSTREAM_DATA_INVALID", "上游返回格式错误")
    return result


@dataclass(frozen=True)
class Principal:
    student_id: str
    school_id: str
    cohort: str


class DemoIdentity:
    def resolve(self, headers: Mapping[str, str]) -> Principal:
        student_id = headers.get("X-Demo-Student", "demo-2026")
        if not IDENTIFIER.fullmatch(student_id):
            raise AppError(400, "INVALID_DEMO_STUDENT", "演示学生标识格式错误")
        return Principal(student_id, "demo", "2026")


class IntrospectionIdentity:
    """RFC 7662 opaque access-token introspection; no unsigned JWT parsing."""

    def __init__(self, url: str, client_id: str, client_secret: str, audience: str,
                 school_id: str, required_scope: str = "companion.read", opener=None):
        self.url = _https(url, "SSO_INTROSPECTION_URL")
        if not all((client_id, client_secret, audience, school_id, required_scope)):
            raise ValueError("学校认证配置不完整")
        self.client_id = client_id
        self.client_secret = client_secret
        self.audience = audience
        self.school_id = _identifier(school_id, "school_id")
        self.required_scope = required_scope
        self.opener = opener

    def resolve(self, headers: Mapping[str, str]) -> Principal:
        authorization = headers.get("Authorization", "")
        if not authorization.startswith("Bearer ") or not authorization[7:].strip():
            raise AppError(401, "AUTH_REQUIRED", "请提供学校访问令牌")
        token = authorization[7:].strip()
        if len(token) > 8192:
            raise AppError(401, "AUTH_INVALID", "访问令牌无效")
        basic = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
        body = urllib.parse.urlencode({"token": token, "token_type_hint": "access_token"}).encode()
        claims = _request_json(
            self.url, method="POST", data=body,
            headers={"Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded",
                     "Accept": "application/json"}, timeout=5, opener=self.opener,
        )
        audience = claims.get("aud")
        audiences = [audience] if isinstance(audience, str) else audience
        scopes = claims.get("scope", "").split() if isinstance(claims.get("scope"), str) else []
        if (claims.get("active") is not True or not isinstance(audiences, list)
                or self.audience not in audiences or self.required_scope not in scopes):
            raise AppError(401, "AUTH_INVALID", "学校访问令牌无效或权限不足")
        if "exp" in claims and (not isinstance(claims["exp"], (int, float)) or claims["exp"] <= time.time()):
            raise AppError(401, "AUTH_INVALID", "学校访问令牌已过期")
        student_id = _identifier(claims.get("student_id") or claims.get("sub"), "student_id")
        cohort = _identifier(claims.get("cohort"), "cohort")
        return Principal(student_id, self.school_id, cohort)


class DemoTimetable:
    def get(self, principal: Principal) -> dict:
        return {
            "source": "演示课表（模拟数据）", "updatedAt": "演示数据",
            "courses": [
                {"name": "Python 程序设计（演示）", "time": "周一 09:00–10:40", "location": "演示楼 A101"},
                {"name": "高等数学（演示）", "time": "周三 14:00–15:40", "location": "演示楼 B202"},
            ],
        }


class AcademicTimetable:
    """Read-only contract: GET /students/{trusted-id}/timetable."""

    def __init__(self, base_url: str, service_token: str, opener=None):
        self.base_url = _https(base_url, "TIMETABLE_BASE_URL")
        if not service_token:
            raise ValueError("TIMETABLE_SERVICE_TOKEN 未配置")
        self.service_token = service_token
        self.opener = opener

    def get(self, principal: Principal) -> dict:
        student_id = _identifier(principal.student_id, "student_id")
        url = f"{self.base_url}/students/{urllib.parse.quote(student_id)}/timetable"
        result = _request_json(
            url, headers={"Authorization": f"Bearer {self.service_token}", "Accept": "application/json"},
            timeout=5, opener=self.opener,
        )
        courses = result.get("courses")
        if not isinstance(courses, list) or len(courses) > 100:
            raise AppError(502, "TIMETABLE_DATA_INVALID", "课表返回格式错误")
        clean = []
        for course in courses:
            if not isinstance(course, dict) or not all(
                isinstance(course.get(field), str) and len(course[field]) <= 200
                for field in ("name", "time", "location")
            ):
                raise AppError(502, "TIMETABLE_DATA_INVALID", "课表返回格式错误")
            clean.append({field: course[field] for field in ("name", "time", "location")})
        return {"source": "学校教务课表接口", "updatedAt": str(result.get("updatedAt", "未知")),
                "courses": clean}


class DemoKnowledge:
    def search(self, question: str, principal: Principal) -> list[dict]:
        return search_knowledge(question, cohort=principal.cohort)


class MilvusKnowledge:
    """Milvus BM25 REST search against a pre-created, ACL-tagged collection."""

    def __init__(self, base_url: str, token: str, collection: str, opener=None):
        self.base_url = _https(base_url, "MILVUS_BASE_URL")
        if not token:
            raise ValueError("MILVUS_TOKEN 未配置")
        self.token = token
        self.collection = _identifier(collection, "collection")
        self.opener = opener

    def search(self, question: str, principal: Principal) -> list[dict]:
        school = _identifier(principal.school_id, "school_id")
        cohort = _identifier(principal.cohort, "cohort")
        # Validated identifiers prevent filter expression injection. Post-filter again below.
        expression = f'school_id == "{school}" and status == "published" and (cohort == "{cohort}" or cohort == "all")'
        body = json.dumps({
            "collectionName": self.collection, "data": [question], "annsField": "sparse",
            "limit": 5, "filter": expression,
            "outputFields": ["document_id", "title", "version", "section", "text", "school_id", "cohort", "status"],
            "searchParams": {"params": {}},
        }, ensure_ascii=False).encode("utf-8")
        result = _request_json(
            f"{self.base_url}/v2/vectordb/entities/search", method="POST", data=body,
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
            timeout=8, opener=self.opener,
        )
        if result.get("code") != 0 or not isinstance(result.get("data"), list):
            raise AppError(502, "MILVUS_SEARCH_FAILED", "知识检索暂不可用")
        documents = []
        for hit in result["data"]:
            if not isinstance(hit, dict):
                continue
            if hit.get("school_id") != school or hit.get("status") != "published" or hit.get("cohort") not in (cohort, "all"):
                continue
            if not all(isinstance(hit.get(key), str) for key in ("document_id", "title", "version", "section", "text")):
                continue
            documents.append({
                "id": hit["document_id"], "title": hit["title"], "version": hit["version"],
                "section": hit["section"], "content": hit["text"],
            })
        return documents[:3]


class RedisLimiter:
    """Atomic fixed-window limit; SQLite remains the durable idempotency/quota source."""

    SCRIPT = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
if count > tonumber(ARGV[2]) then return 0 end
return count
"""

    def __init__(self, client, limit: int = 20, window_seconds: int = 60):
        self.client = client
        self.limit = limit
        self.window_seconds = window_seconds

    @classmethod
    def from_url(cls, url: str, limit: int = 20):
        if not url.startswith("rediss://"):
            raise ValueError("REDIS_URL 必须使用 rediss://")
        try:
            import redis  # Optional deployment dependency.
        except ImportError as error:
            raise RuntimeError("集成模式需要安装 redis 包") from error
        client = redis.Redis.from_url(url, socket_timeout=3, socket_connect_timeout=3)
        client.ping()
        return cls(client, limit=limit)

    def allow(self, principal: Principal) -> None:
        digest = hashlib.sha256(f"{principal.school_id}:{principal.student_id}".encode()).hexdigest()
        slot = int(time.time() // self.window_seconds)
        key = f"companion:rate:{digest}:{slot}"
        try:
            result = self.client.eval(self.SCRIPT, 1, key, self.window_seconds + 2, self.limit)
        except Exception as error:
            raise AppError(503, "RATE_LIMIT_UNAVAILABLE", "请求限流服务暂不可用") from error
        if result == 0:
            raise AppError(429, "RATE_LIMIT_REACHED", "提问过于频繁，请稍后再试")


@dataclass
class Evidence:
    route: str
    text: str
    citations: list[dict]
    fallback: str | None = None


def prepare_evidence(question: str, principal: Principal, knowledge, timetable) -> Evidence:
    route = route_question(question)
    parts = []
    citations = []
    if route in ("RAG", "RAG_TOOL"):
        for document in knowledge.search(question, principal):
            citations.append({
                "id": document["id"], "title": document["title"], "version": document["version"],
                "section": document["section"],
                "source": "演示资料" if principal.school_id == "demo" else "知识库",
            })
            parts.append(f"[{document['title']} · {document['section']}] {document['content']}")
    if route in ("TOOL", "RAG_TOOL"):
        parts.append("课表：" + json.dumps(timetable.get(principal), ensure_ascii=False))
    fallback = None
    if route in ("RAG", "RAG_TOOL") and not citations:
        fallback = (
            "演示资料中没有找到可引用的内容，无法判断相关规定。"
            if principal.school_id == "demo" else
            "没有找到可引用的正式资料，无法判断相关规定。请联系学校相关部门核实。"
        )
    return Evidence(route, "\n".join(parts), citations, fallback)


@dataclass
class Runtime:
    mode: str
    identity: object
    knowledge: object
    timetable: object
    limiter: object | None

    @classmethod
    def demo(cls):
        return cls("demo", DemoIdentity(), DemoKnowledge(), DemoTimetable(), None)

    @classmethod
    def integrated_from_env(cls):
        names = (
            "SSO_INTROSPECTION_URL", "SSO_CLIENT_ID", "SSO_CLIENT_SECRET", "SSO_AUDIENCE", "SCHOOL_ID",
            "TIMETABLE_BASE_URL", "TIMETABLE_SERVICE_TOKEN", "MILVUS_BASE_URL", "MILVUS_TOKEN",
            "MILVUS_COLLECTION", "REDIS_URL", "LLM_API_URL", "LLM_API_KEY", "LLM_MODEL",
        )
        missing = [name for name in names if not os.getenv(name)]
        if missing:
            raise ValueError("集成模式缺少配置：" + ", ".join(missing))
        return cls(
            "integrated",
            IntrospectionIdentity(os.environ["SSO_INTROSPECTION_URL"], os.environ["SSO_CLIENT_ID"],
                                  os.environ["SSO_CLIENT_SECRET"], os.environ["SSO_AUDIENCE"],
                                  os.environ["SCHOOL_ID"]),
            MilvusKnowledge(os.environ["MILVUS_BASE_URL"], os.environ["MILVUS_TOKEN"],
                            os.environ["MILVUS_COLLECTION"]),
            AcademicTimetable(os.environ["TIMETABLE_BASE_URL"], os.environ["TIMETABLE_SERVICE_TOKEN"]),
            RedisLimiter.from_url(os.environ["REDIS_URL"]),
        )
