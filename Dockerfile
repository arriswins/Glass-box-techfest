FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 GLASSBOX_HOSTED=1 GLASSBOX_JUDGE_MODE=1 GLASSBOX_ALLOW_LIVE_TRADING=0 GLASSBOX_DB=/data/glassbox.sqlite3
WORKDIR /app
COPY requirements.txt /
RUN pip install --no-cache-dir -r /requirements.txt && useradd -u 10001 -m glassbox && mkdir -p /data && chown glassbox:glassbox /data /app
COPY --chown=glassbox:glassbox . /app
USER glassbox
EXPOSE 8013
CMD ["python","-m","uvicorn","server:app","--host","0.0.0.0","--port","8013","--workers","1"]
