FROM python:3.14-slim-trixie

WORKDIR /app

COPY controllers/ /app/controllers
COPY requirements.txt /app/requirements.txt

RUN pip install --no-cache-dir -r requirements.txt

CMD ["kopf", "run", "--standalone", "--all-namespaces", "controllers/main.py"]
