# 공장판매가 앱: index.html + 원가 조회 서버(server.py)
# 허브에서는 DATABASE_URL(라인레코더와 같은 사내 DB)의 원가를 읽는다. 원가는 이 PC에서 `python server.py push`로 올린다
FROM python:3.12-slim

WORKDIR /app
RUN pip install --no-cache-dir "psycopg[binary,pool]==3.3.*" "xlrd==2.0.2"
COPY index.html server.py store.py livebom.py ./

ENV HOST=0.0.0.0 PORT=80 PYTHONUNBUFFERED=1
EXPOSE 80

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost/api/info', timeout=2)" || exit 1

CMD ["python", "server.py"]
