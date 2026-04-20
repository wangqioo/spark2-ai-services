# Spark2 AI Services

NVIDIA DGX Spark 上部署的 AI 服务集合，包含文档解析、大语言模型和语音识别三大核心能力。

## 服务架构

| 服务 | 端口 | 技术栈 | 说明 |
|------|------|--------|------|
| OpenClaw LLM Engine | 8081 | llama.cpp + Qwen2.5-VL-3B | 多模态大语言模型 |
| OpenClaw ASR Engine | 8082 | whisper.cpp + ggml-base | 语音识别服务 |
| FunASR HTTP Bridge | 8094 | Python + Docker | WebSocket→HTTP 协议桥 |
| MinerU Parser | - | MinerU pipeline | PDF/文档高精度解析 |

## 目录结构

```
spark2-ai-services/
├── services/               # 服务代码与 systemd 配置
│   ├── openclaw-llm.service    # LLM 服务 (systemd)
│   ├── openclaw-asr.service    # ASR 服务 (systemd)
│   ├── funasr-bridge.service   # FunASR Bridge (systemd)
│   ├── funasr_http_bridge.py   # FunASR HTTP 桥接服务
│   ├── diarize_server.py       # 说话人分离服务
│   └── qwen_proxy.py           # Qwen API 代理
├── scripts/
│   └── mineru-parse.sh         # MinerU 文档解析启动脚本
├── config/
│   └── mineru.json             # MinerU 配置（已脱敏）
└── ui/
    └── mineru-ui.html          # MinerU Web UI
```

## 硬件环境

- 设备: NVIDIA DGX Spark (aarch64)
- GPU: 集成 GPU，显存约 8-10 GB 可用
- 内存: 约 60+ GB
- 系统: Ubuntu + NVIDIA DGX OS 7.2.3

## 服务管理

```bash
# 查看服务状态
systemctl status openclaw-llm
systemctl status openclaw-asr
systemctl status funasr-bridge

# 启动/停止服务
sudo systemctl start openclaw-llm
sudo systemctl stop openclaw-llm

# 解析 PDF
./scripts/mineru-parse.sh input.pdf output_dir [txt|ocr]
```

## 模型依赖

- LLM: `Qwen2.5-VL-3B-Instruct-Q4_K_M.gguf` + `mmproj-BF16.gguf`
- ASR: `ggml-base.bin` (Whisper)
- MinerU: OpenDataLab/PDF-Extract-Kit-1.0（约 10 个 PP-OCR 相关子模型）
