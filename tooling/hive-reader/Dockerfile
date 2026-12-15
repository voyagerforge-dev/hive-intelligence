# hive-reader on vLLM's own serving image. vLLM, torch, transformers, FastAPI, uvicorn, httpx,
# Pillow and nvidia-ml-py all come from the pinned base, so this file adds no package and
# the image changes only when the digest below or the app does.
FROM vllm/vllm-openai:v0.35.0@sha256:626d4b152473e627bf5e90e91e4e37a654e9e3701c27926e89acec55a6cc3c56

# Run time is offline: the models come from the volume, fetched once by `fetch-models` at
# the commits pinned in hive_reader/models.py.
ENV HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1 \
    HIVE_READER_HUB_CACHE=/models/hub \
    HOME=/tmp/hive-reader \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# DeBERTa-v3 tokenizers require sentencepiece and protobuf if falling back from tokenizer.json.
RUN python3 -c "import sentencepiece, google.protobuf" 2>/dev/null \
    || pip install --no-cache-dir "sentencepiece>=0.2,<1" "protobuf>=4,<7"

# A fresh named volume copies the ownership of the folder it mounts over, so the
# unprivileged user can write the models into it.
RUN groupadd --gid 1001 hive-reader \
    && useradd --uid 1001 --gid 1001 --no-create-home --shell /usr/sbin/nologin hive-reader \
    && mkdir -p /models/hub \
    && chown -R 1001:1001 /models

COPY hive_reader /opt/hive-reader/hive_reader
WORKDIR /opt/hive-reader
USER 1001:1001
EXPOSE 5002
ENTRYPOINT ["python3", "-m", "hive_reader"]
CMD ["serve"]
