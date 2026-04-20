FROM python:3.12-slim

WORKDIR /app

RUN pip install --no-cache-dir \
    fastapi==0.115.5 \
    uvicorn[standard]==0.32.1 \
    httpx==0.27.2 \
    PyJWT==2.10.1 \
    python-multipart==0.0.17 \
    pydantic==2.10.3

COPY main.py .

EXPOSE 8780

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8780"]
