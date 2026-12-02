FROM python:3.12-alpine

WORKDIR /app

RUN apk add --no-cache gcc musl-dev

COPY api/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY api/server.py .
COPY static/ ./static/

EXPOSE 8080

ENV FORGE_URL=https://forge.fly.ori3com.cloud
ENV FORGE_USER=dr-basalt
ENV FORGE_TOKEN=0f110d999f8ce11532b3af1f7c6f77c07c5a0939

CMD ["python", "server.py"]
