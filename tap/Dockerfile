# Tap del inspector de MoQ (docs/inspection.md): proxy WebTransport transparente que decodifica lo que reenvía
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends openssl && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir aioquic==1.9.3 aiohttp==3.14.5
WORKDIR /app
COPY *.py entrypoint.sh /app/
RUN chmod +x /app/entrypoint.sh
EXPOSE 4434/udp 4434/tcp
ENTRYPOINT ["/app/entrypoint.sh"]
