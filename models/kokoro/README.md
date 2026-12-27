# Kokoro voice model files

Riva synthesises speech locally with Kokoro-82M ONNX. The weights are not
committed to this repository. Download them from the `kokoro-onnx` model
release:

```bash
curl -L -o models/kokoro/kokoro-v1.0.onnx \
  https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx
curl -L -o models/kokoro/voices-v1.0.bin \
  https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin
```

Expected files:

| File | Size |
|---|---|
| `kokoro-v1.0.onnx` | ~311 MB |
| `voices-v1.0.bin` | ~27 MB |

Riva's default voices are `af_heart` (English) and `ff_siwis` (French); both
are contained in `voices-v1.0.bin`.
