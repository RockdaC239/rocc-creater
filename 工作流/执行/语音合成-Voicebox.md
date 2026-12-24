# 语音合成（TTS）执行文档 — Voicebox

Rocksea Creator 项目需要文字转语音时，默认调用本机 Voicebox 服务，包括旁白、配音与其他合成语音素材。

## 服务配置

DeepSeek Harness 使用项目内的配置 bundle `工具/集成/dsh-voicebox-mcp/`，已安装到本机 desktop profile。MCP 条目使用 `serverName: voicebox`，连接 `http://127.0.0.1:17493/mcp/`，请求头 `X-Voicebox-Client-Id: deepseek-harness`。修改该目录后重新启用 bundle，使连接按新配置重建。

Codex 用户级 MCP 配置：

```toml
[mcp_servers.voicebox]
url = "http://127.0.0.1:17493/mcp/"
http_headers = { "X-Voicebox-Client-Id" = "codex" }
```

服务使用 Streamable HTTP。本机 MCP 入口会将无尾斜杠的路径重定向至上述地址。新 Codex 会话加载该配置。

## 执行与核验

1. 调用 `voicebox_health` 检查 TTS 就绪状态。调用 `voicebox_list_profiles`、`voicebox_list_voices`、`voicebox_list_languages` 确认适用的音色、引擎与语言，按本期需求或用户指定音色选择。
2. 需要直接试听时调用 `voicebox_speak`，传入文本、所选 profile 及适用语言；该工具会在本机播放，并返回 generation ID。
3. 制作剪辑所需音频文件时，使用同一 Voicebox 服务公布的 OpenAI 兼容接口 `POST http://127.0.0.1:17493/v1/audio/speech`。通过 `voicebox_capabilities` 确认当前模型与输出格式，使用选定的 voice、model、input 和 response_format 参数，将返回音频保存至本期项目的工作目录（优先 WAV）。
4. 保留合成原稿，记录音色、模型、语言、音频文件及用途。核对音频可解码、时长与文字内容，试听发音、断句和音量后用于剪辑。
5. 服务未就绪或合成失败时，记录阻塞并保留已生成素材，恢复后继续。

连接核验（2026-12-22）：MCP 初始化、工具列表和 `voicebox_health` 调用成功，TTS 已就绪，Qwen TTS 1.7B 与 Kokoro 已加载；DeepSeek Harness 连接已按 `deepseek-harness` 客户端标识登记，`cove` 音色可用。实际合成文件与听审随首次制作任务核验。
