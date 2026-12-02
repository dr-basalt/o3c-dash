FROM python:3.12-alpine

WORKDIR /app

RUN apk add --no-cache gcc musl-dev

COPY api/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY api/server.py .
COPY static/ ./static/

EXPOSE 8080

CMD ["python", "server.py"]
