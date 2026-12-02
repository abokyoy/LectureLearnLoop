# 2026-11-10 设置页自备 Key · Ollama 槽位双协议自适应

## 事故（用户实弹，账号 aboykoy / 5b22ff93dcc5）

用户在设置页把「我的模型」配成 Ollama：隧道地址 `https://locator-smile-dare-mic.trycloudflare.com/v1`、模型 `qwen36-ud-q4_k_xl`、填了 API Key。做知识点提取时报错：

> DeepSeek API调用失败: HTTP 402

看起来跟 Ollama 毫无关系，用户不知道真正失败的是自己配的自备端点。

## 根因（代码 + 隧道实测事实）

1. **配置本身没问题**：查 `user_llm_config` 表实锤 provider=Ollama、enabled=1、api_key 非空，均已正确落库。
2. **`OllamaProvider` 只认 Ollama 原生 `/api/generate` 协议**：把用户填的整个 `.../v1` 地址当作接口本身直接 POST（原生 `{"model","prompt","stream"}` 报文），不认 `/chat/completions` 路径形态，也不会带 `Authorization` 头（`ollama_api_key` 此前是从未被读取的死键）。
3. **直连隧道实测**：`POST /api/generate`→404（隧道后面根本不是 Ollama 原生接口，是 OpenAI 兼容网关）；`POST /v1/chat/completions`→401 `Invalid API key`（路径对，缺鉴权头）。自备端点必然调用失败。
4. **失败后按设计自动回落系统 DeepSeek Key**（`_call_billed`），而系统 DeepSeek Key 恰好欠费（HTTP 402 = 余额不足），用户看到的就是这条回落链最后一环的报错，真实故障点被完全掩盖。
5. **`llm_calls` 日志里查不到这次 Ollama 失败记录的原因**：`OllamaProvider.call` 兜底 `except Exception` 分支写 `status_code = getattr(e, 'response', {}).get('status_code', 0)`——`requests` 的 `HTTPError.response` 是 `Response` 对象不是 `dict`，`.get()` 直接抛 `AttributeError`，异常在 `end_llm_call` 落盘前二次抛出，这条 Ollama 记录永久丢失，只剩回落后 DeepSeek 的日志。

## 修复（方案 A：一个槽位自动识别两种协议，`llm_provider_factory.py`）

- 新增 `OllamaProvider._resolve_endpoint()`：按 `ollama_api_url` 路径判断——
  - 含 `/v1` 或以 `/chat/completions` 结尾 → **OpenAI 兼容模式**：`messages` 报文、`choices[0].message.content` 取文本、`usage` 取 `prompt_tokens/completion_tokens`、配置了 `ollama_api_key` 就带 `Authorization: Bearer <key>`；
  - 裸主机名或以 `/api/generate` 结尾 → **保持原生行为不变**（`{"model","prompt","stream"}` 报文 + `data["response"]` 取文本，不回归）。
- 修正 `except Exception` 分支的状态码提取：改用 `getattr(resp, "status_code", 0)`（取属性，不再对 Response 对象取字典键），保证 HTTP 错误能被 `end_llm_call` 正常留痕。

## 验证

- 新增 `server/tests/test_ollama_provider.py`，10 条断言（协议识别 5 条 + OpenAI 报文/鉴权/原生不回归/no-key 不带鉴权头 4 条 + HTTP 错误不再吞异常 1 条），全部通过；
- 与既有 `test_thinking_cost.py` 同批回归：24 passed，无破坏；
- **真机实弹**：直连用户库中存的真实隧道地址 + Key 调用 `OllamaProvider`，正确识别为 `openai` 模式，请求打到 `.../v1/chat/completions`，模型真实返回「收到」，不再回落系统 DeepSeek Key。

## 已知限制 / 待办

- 系统 DeepSeek Key 目前余额不足（HTTP 402），意味着任何"回落到系统 Key"的兜底路径当前都不通；本次只修了「自备端点协议不匹配」这个直接故障点，系统 Key 充值是独立事项，需用户自行处理。
- 报错文案本身仍只显示最后一跳（回落链末端）的失败原因，未把"自备端点失败原因 + 回落失败原因"合并展示给用户；本轮按最小改动原则未动文案拼接逻辑，登记为后续可选优化。

## 二修（当天下午，用户实弹仍报错后追查）

用户 16:22 重新提取仍失败。实锤链（`server/logs/llm_calls_20261110.jsonl`）：协议自适应已生效（请求真实打到 `/v1/chat/completions` 并被网关受理），但 4535 字的提取 prompt 让远程量化模型 121 秒未吐完 → 命中旧 **120s 默认超时** → 回落 DeepSeek → 又是 402。进实测发现更硬的限制：非流式请求生成期间零字节回传，**trycloudflare 边缘节点 ~60s 空闲即掉线（RemoteDisconnected @58.5s）**，光放宽超时治不了本。

修复（`llm_provider_factory.py` OllamaProvider，同批测试先红后绿）：

1. OpenAI 兼容模式改 **SSE 流式请求**（`stream:true` + `stream_options.include_usage`），逐片累计 `delta.content`、末尾 usage 帧取 token 用量（网关不支持 usage 帧时文本照常、用量归 0，不报错）；逐 token 回传保活连接，实测同规格提取 prompt **186.6s 完整返回 JSON 知识点**；
2. 默认超时 120s → **300s**（流式下为单块读间隔上限，双保险）；
3. 原生 `/api/generate` 模式保持非流式不回归（本机快，无隧道空闲问题）。

验证：`test_ollama_provider.py` 扩至 13 条（新增流式报文/SSE 累计/无 usage 帧/超时默认值/透传），同批回归 27 passed；真机实弹同款大 prompt OK；16:50 重启 9992 后新代码生效。

## 三修（当天下午，流式改完后中文全乱码）

用户实弹：提取成功 7 个知识点，但标题/描述全是 `è„å»` 式乱码。根因是二轮流式改造的直接副作用：网关 SSE 响应 `Content-Type: text/event-stream` 不带 charset，`requests` 按 RFC 默认 ISO-8859-1 解码，`iter_lines(decode_unicode=True)` 逐行把 UTF-8 字节解错；旧测试桩直接回放 str 列表、抽象掉了编码层，所以单测全绿但真机全坏。

修（TDD 先红后绿）：
- 测试桩镜像真实行为（`_Resp.encoding` + bytes 往返解码，`_sse_chunks` 改 `ensure_ascii=False`），新增 test_10b 中文乱码断言——先跑出与用户界面同款乱码（红灯）再修；
- `llm_provider_factory.py` openai 分支 `iter_lines` 前显式 `response.encoding = "utf-8"`；
- 验证：test_ollama_provider.py 14 passed，同批回归 `test_thinking_cost.py` + `test_credits_system.py` 共 36 passed；真机隧道中文提问实弹返回「脏读是指一个事务读取了…」、乱码特征字符检测通过；9992 重启（旧 PID 69600 → 新 PID 67252 @17:12，health 200、路由指纹全过）。
- 已入库的乱码知识点需用户删除后重新提取即可恢复。

## 变更文件

- `server/llm_provider_factory.py`（`OllamaProvider` 双协议自适应 + 状态码提取修复；二修：OpenAI 模式流式化 + 默认超时 300s；三修：流式响应强制 UTF-8 编码）
- `server/tests/test_ollama_provider.py`（新增，初轮 10 条断言；二修后 13 条；三修后 14 条含中文乱码回归钉）
- `docs/掉坑笔记/掉坑笔记.md`（新增「自备Key协议错配轮」「隧道慢模型非流式掉线轮」「流式改完中文乱码轮」条目）
