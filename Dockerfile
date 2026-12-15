FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir fastapi==0.141.1 uvicorn==0.52.1 httpx==0.28.1 cryptography==50.0.0 segno==1.6.6 && mkdir /data /backups && chown 10001 /data /backups
COPY --chown=10001:10001 server.py backup.py bot.py app.html ./
USER 10001
CMD ["uvicorn","server:app","--host","0.0.0.0","--port","8000","--no-access-log"]
