FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng tesseract-ocr-hin poppler-utils libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*
ARG WITH_OFFICE=1            # LibreOffice (~400 MB) converts Word/ODT/RTF/Excel uploaded in the claimant chat; use 0 to skip
RUN if [ "$WITH_OFFICE" = "1" ]; then apt-get update && apt-get install -y --no-install-recommends libreoffice-writer libreoffice-calc fonts-noto-core \
    && rm -rf /var/lib/apt/lists/*; fi
WORKDIR /srv/app
COPY requirements.txt requirements-local.txt .
RUN pip install --no-cache-dir -r requirements-local.txt
COPY app ./app
COPY scripts ./scripts
COPY rules ./rules
COPY policies ./policies
COPY static ./static
COPY skills ./skills
COPY evals ./evals
RUN useradd -m starr && mkdir -p /srv/app/data && chown -R starr /srv/app
USER starr
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/health')"
CMD ["uvicorn", "app.main:get_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
