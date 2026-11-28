FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY tarifvergleich ./tarifvergleich
ENV TZ=Europe/Berlin TV_CONFIG=/config/config.yaml TV_DB=/data/tarifvergleich.db PYTHONUNBUFFERED=1
VOLUME ["/data"]
EXPOSE 8765
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request;urllib.request.urlopen('http://localhost:8765/healthz')"
CMD ["python", "-m", "tarifvergleich"]
