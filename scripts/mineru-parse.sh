#!/bin/bash
# MinerU 启动脚本
# 用法: mineru-parse <input_pdf_or_dir> [output_dir] [method]
# method: txt (默认，文本PDF) | ocr (扫描件)

export MINERU_MODEL_SOURCE=local

INPUT="${1:?Usage: mineru-parse <input> [output_dir] [method]}"
OUTPUT="${2:-$(dirname $INPUT)/mineru_output}"
METHOD="${3:-txt}"

echo "Input : $INPUT"
echo "Output: $OUTPUT"
echo "Method: $METHOD"

/home/wq/mineru-env/bin/mineru \
  -p "$INPUT" \
  -o "$OUTPUT" \
  -b pipeline \
  -m "$METHOD"

