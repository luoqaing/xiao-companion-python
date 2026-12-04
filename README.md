# 晓教育伴学助手 · Python 问答服务

面向高校学生咨询场景的 **本地原型**。服务将问题路由至普通问答、资料检索、课表查询和组合回答，提供会话、引用、SSE 流式输出、请求幂等及用量治理。仓库中的学生、资料和课表均为虚构演示数据。

> **状态：**可在本地运行；学校统一身份、教务系统、Redis/Milvus 实例及真实模型尚未完成联调。请勿用演示身份处理真实学生信息。

## 功能

| 模块 | 当前实现 |
| --- | --- |
| 问答 | 四路径规则路由；资料引用；演示课表 Tool；可选 OpenAI 兼容模型 |
| 会话 | SQLite 持久化、幂等请求、并发续问控制、断线结果查询、反馈与删除 |
| 模型流 | SSE 增量转发；仅完整结果提交后发送 `done`；中断时标记失败 |
| 治理 | 每日请求限制、Token 预占与结算、抽取式历史摘要、Prompt 版本与回滚 |
| 接入适配器 | OAuth 2.0 令牌内省、教务课表、Milvus BM25、Redis 限流 |

## 项目结构

```text
app/         问答服务、数据存储、模型流和接入适配器
web/         本地演示页面
data/        虚构演示知识资料
tests/       单元与接口测试
examples/    集成接口与配置样例（均为占位数据）
docs/        集成契约与治理说明
```

## 快速开始

要求 Python 3.10+。演示模式只使用标准库，无需安装第三方依赖。

```bash
python -m app.server
```

打开 <http://127.0.0.1:8765>，可以试问：

- `选课规则是什么？`
- `我的课表是什么？`
- `根据选课规则看我的课表`

服务默认仅监听 `127.0.0.1`。演示数据保存在 `data/demo.sqlite3`，该文件已被 `.gitignore` 排除。页面中的 `X-Demo-Student` 仅用于模拟隔离，**不是生产身份认证**。

### 可选模型配置

设置以下环境变量后，服务会向 OpenAI 兼容聊天完成接口发送 `stream=true` 请求：

| 变量 | 用途 |
| --- | --- |
| `LLM_API_URL` | HTTPS 聊天完成接口地址 |
| `LLM_API_KEY` | 模型密钥；仅放在本机环境变量中 |
| `LLM_MODEL` | 模型名称 |
| `APP_DAILY_TOKEN_LIMIT` | 每名演示学生每日 Token 上限，默认 `30000` |

未配置模型时，服务返回标注清楚的演示答案。Token 预占基于字符数估算；当模型提供用量时按 `usage.total_tokens` 结算，否则按预占量计费。

## 集成模式

集成模式需要配置学校令牌内省、只读课表接口、Milvus、Redis 和模型服务。先安装 `requirements-integrated.txt`，再参考 [配置样例](examples/integrated.env.example) 与 [集成契约](docs/集成模式.md) 设置环境变量，并将 `APP_MODE` 设为 `integrated`。缺少配置时服务会拒绝启动，不会回退到演示身份。

当前集成适配器仅通过模拟上游验证；不提供学校真实凭据或部署配置。Java 会话模块位于独立仓库，尚未接入本服务请求链。

## 常用接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/health` | 健康检查 |
| `POST` | `/api/conversations` | 新建会话 |
| `GET` | `/api/conversations/{id}` | 查询会话与消息 |
| `POST` | `/api/conversations/{id}/messages:stream` | 提问；携带 `Idempotency-Key: UUID`，接收 SSE |
| `GET` | `/api/generations/{id}` | 查询生成终态 |
| `GET` | `/api/quota`、`/api/token-quota` | 查询请求和 Token 额度 |

完整接口与治理边界见 [治理说明](docs/治理功能说明.md)。

## 测试

```bash
python -m unittest discover -s tests -v
```

当前 25 项测试覆盖路由、幂等、访问隔离、额度、Prompt 版本、摘要及上游流中断。测试使用临时 SQLite 和模拟上游，不代表已完成真实校园系统联调。

## 安全与数据

- 不要提交真实访问令牌、学生信息或运行数据库。
- 公开的 `examples/` 与 `data/knowledge.json` 仅含虚构样例。
- 本仓库是原型；正式上线还需身份和资料权限联调、密钥管理、监控审计及安全评审。
