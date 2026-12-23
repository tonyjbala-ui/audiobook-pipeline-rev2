# OpenAI-compatible TTS API recipe — CPU-only, no GPU/torch.
FROM python:3.11-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/recipe
COPY recipe/openai-tts/requirements.txt /opt/recipe/openai-tts/requirements.txt
RUN pip install --no-cache-dir -r /opt/recipe/openai-tts/requirements.txt
COPY recipe/openai-tts /opt/recipe/openai-tts
COPY recipe/common /opt/recipe/common
ENV PYTHONPATH=/opt/recipe
ENTRYPOINT ["python", "/opt/recipe/openai-tts/run.py"]
