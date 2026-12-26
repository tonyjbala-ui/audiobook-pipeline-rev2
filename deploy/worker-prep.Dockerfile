FROM python:3.11-slim
WORKDIR /opt/audiobook
RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr \
    tesseract-ocr-eng \
    tesseract-ocr-fra \
    tesseract-ocr-deu \
    tesseract-ocr-spa \
    poppler-utils \
    wamerican-large \
    wbritish-large \
    wngerman \
    wspanish \
    wfrench \
    && rm -rf /var/lib/apt/lists/*
# The word lists are the only dictionaries (worker/prep/dicts.py): American
# and British English, German, Spanish and French. The OCR quality gate
# measures the share of a page's words found in a language's list, and
# admission opens the same lists lazily. The matching Tesseract traineddata
# packs share this layer, so a combined -l eng+fra+deu read works without
# downloading anything at runtime.
COPY worker /opt/audiobook/worker
# #126: shared package-contract module (prep worker imports build_manifest).
COPY package_contract /opt/audiobook/package_contract
COPY config/worker-prep.yaml /opt/audiobook/config/worker-prep.yaml
RUN pip install --no-cache-dir -r /opt/audiobook/worker/prep/requirements.txt
ENV PYTHONPATH=/opt/audiobook
ENV PREP_WORKER_CONFIG=/opt/audiobook/config/worker-prep.yaml
CMD ["python", "-m", "worker.prep.worker"]
