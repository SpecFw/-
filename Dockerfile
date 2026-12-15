FROM python:3.12-slim AS viewer
ADD --checksum=sha256:5c387457cd03cc2e7b9c9b1ed642e8148d1ba44c3b8e5b5b771526feb24b61b9 https://registry.npmjs.org/pdfjs-dist/-/pdfjs-dist-5.4.624.tgz /pdfjs.tgz
RUN tar xzf /pdfjs.tgz package/legacy/build/pdf.min.mjs package/legacy/build/pdf.worker.min.mjs package/LICENSE

FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir fastapi==0.141.1 uvicorn==0.52.1 httpx==0.28.1 cryptography==50.0.0 segno==1.6.6 && mkdir /data /backups && chown 10001 /data /backups
COPY --chown=10001:10001 server.py backup.py bot.py app.html ./
COPY --from=viewer /package/legacy/build/ /app/pdfjs/
COPY --from=viewer /package/LICENSE /app/pdfjs/LICENSE
USER 10001
CMD ["uvicorn","server:app","--host","0.0.0.0","--port","8000","--no-access-log"]
