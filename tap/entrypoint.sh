#!/bin/sh
# Certificado del tap: el de SERVER_HOST (Let's Encrypt, contenedor cert) si existe; si no, uno autofirmado ECDSA de
# 13 días, que los clientes fijan por su huella (GET /certificate.sha256 por TCP en el mismo puerto). Los navegadores
# solo aceptan esa huella con certificados de 14 días o menos: se rehace en cada arranque.
set -e
if [ -n "$SERVER_HOST" ] && [ -f "/certs/$SERVER_HOST.crt" ]; then
  export TAP_CERT="/certs/$SERVER_HOST.crt" TAP_KEY="/certs/$SERVER_HOST.key"
else
  mkdir -p /tap
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 13 -subj /CN=moq-tap \
    -addext "subjectAltName=DNS:moq-tap,DNS:localhost,IP:127.0.0.1" -keyout /tap/key.pem -out /tap/cert.pem 2>/dev/null
  export TAP_CERT=/tap/cert.pem TAP_KEY=/tap/key.pem TAP_FINGERPRINT=1
fi
exec python -u /app/api.py
